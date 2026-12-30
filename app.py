import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import quote

import httpx
import redis.asyncio as redis
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from redis.exceptions import RedisError
from starlette.routing import Route

VERSION = "0.0.15"

REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_DB = int(os.getenv("REDIS_DB", "0"))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD") or None
# How long a value is served without asking CoinGecko again
CACHE_EXPIRATION_TIME = int(os.getenv("CACHE_EXPIRATION_TIME", "300"))
# How long a value is kept as a fallback for when CoinGecko is unavailable
STALE_EXPIRATION_TIME = int(os.getenv("STALE_EXPIRATION_TIME", "86400"))

# Optional: without a key, CoinGecko's public rate limit applies
COINGECKO_API_KEY = os.getenv("COINGECKO_API_KEY", "")
# "demo" for a free key, "pro" for a paid one
COINGECKO_API_PLAN = os.getenv("COINGECKO_API_PLAN", "demo")
if COINGECKO_API_PLAN not in ("demo", "pro"):
    raise ValueError("COINGECKO_API_PLAN must be demo or pro")

COINGECKO_URL = f"https://{'pro-api' if COINGECKO_API_KEY and COINGECKO_API_PLAN == 'pro' else 'api'}.coingecko.com/api/v3"
COINGECKO_HEADERS = {f"x-cg-{COINGECKO_API_PLAN}-api-key": COINGECKO_API_KEY} if COINGECKO_API_KEY else {}
DEFILLAMA_URL = "https://coins.llama.fi"
# How long CoinGecko is left alone after it fails, unless it asks for longer
COOLDOWN = 30
MAX_COOLDOWN = 300
COOLDOWN_KEY = "v3:coingecko-cooldown"
# Longer than the slowest fetch: a 10s timeout for each source
LOCK_EXPIRATION_TIME = 25
# CoinGecko allows up to 250 ids per request
BATCH_SIZE = 100
MAX_SYMBOLS = 1000
# Goes into a URL path, so no slashes and not only dots
COIN_ID = r"^[\w.-]*\w[\w.-]*$"

logging.basicConfig(level=logging.INFO)
# httpx logs every request URL at INFO
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("get-crypto-prices")


class UpstreamError(Exception):
    """A price source could not be reached, or did not return usable data."""


class SearchResult(BaseModel):
    id: str
    symbol: str
    name: str
    market_cap_rank: int | None = None


class PricePoint(BaseModel):
    time: datetime
    price: float


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.redis = redis.Redis(
        host=REDIS_HOST,
        port=REDIS_PORT,
        db=REDIS_DB,
        password=REDIS_PASSWORD,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
    )
    app.state.http = httpx.AsyncClient(timeout=10)
    app.state.mcp = mcp.streamable_http_app(
        # Requests from one client can reach different workers, so no session is kept
        stateless_http=True,
        json_response=True,
        # The API is public and served under any host name. Browsers are still refused, by their Origin header.
        transport_security=TransportSecuritySettings(validate_host=False),
    )
    async with mcp.session_manager.run():
        yield
    await app.state.http.aclose()
    await app.state.redis.aclose()


app = FastAPI(
    title="Crypto Prices API",
    description=(
        "Cached cryptocurrency prices from CoinGecko, with DeFiLlama as a fallback. Coins are identified by CoinGecko id "
        "(`cosmos`), not by ticker (`ATOM`): use `/search` to find the id, then `/price`."
    ),
    version=VERSION,
    lifespan=lifespan,
)
templates = Jinja2Templates(directory="templates")


@app.exception_handler(RedisError)
async def redis_unavailable(request: Request, exc: RedisError):
    logger.error("Redis error: %s", exc)
    return JSONResponse(status_code=503, content={"detail": "Cache unavailable"})


async def coingecko_get(path: str, params: dict | None = None) -> Any:
    # Shared by every worker, so that a rate limit is not made worse by more requests
    if await app.state.redis.exists(COOLDOWN_KEY):
        raise UpstreamError
    cooldown = COOLDOWN
    try:
        response = await app.state.http.get(COINGECKO_URL + path, params=params, headers=COINGECKO_HEADERS)
        if response.status_code == 400:
            raise HTTPException(status_code=400, detail="CoinGecko rejected the request: check the currency")
        if response.status_code == 404:
            raise HTTPException(status_code=404, detail="Unknown coin id: find it with /search")
        retry_after = response.headers.get("retry-after", "")
        if retry_after.isdecimal():
            cooldown = min(max(int(retry_after), COOLDOWN), MAX_COOLDOWN)
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError) as e:
        logger.error("CoinGecko request to %s failed, pausing for %ss: %r", path, cooldown, e)
        await app.state.redis.setex(COOLDOWN_KEY, cooldown, 1)
        raise UpstreamError from e


async def defillama_get(path: str, params: dict) -> dict:
    try:
        response = await app.state.http.get(DEFILLAMA_URL + path, params=params)
        response.raise_for_status()
        return response.json()["coins"]
    except (httpx.HTTPError, ValueError, KeyError) as e:
        logger.error("DeFiLlama request failed: %r", e)
        raise UpstreamError from e


# Cached values are stored as {"fetched_at": ..., "data": ...} and outlive their
# freshness, so that the last known value can be served during an outage.
# The "v3:" prefix keeps them apart from the entries written by older versions.


def is_fresh(entry: dict | None) -> bool:
    return entry is not None and time.time() - entry["fetched_at"] < CACHE_EXPIRATION_TIME


async def cache_get(keys: list[str]) -> list[dict | None]:
    return [json.loads(value) if value else None for value in await app.state.redis.mget(keys)]


async def cache_set(items: dict[str, Any]) -> None:
    now = time.time()
    ttl = max(CACHE_EXPIRATION_TIME, STALE_EXPIRATION_TIME)
    async with app.state.redis.pipeline(transaction=False) as pipe:
        for key, data in items.items():
            pipe.setex(key, ttl, json.dumps({"fetched_at": now, "data": data}))
        await pipe.execute()


# When a value expires, the first request to claim it fetches it, and the others wait
# for the result. Locks are in Redis because the requests can be in different workers.


async def claim(keys: list[str]) -> set[str]:
    """Return the keys that this request has to fetch, and then release."""
    async with app.state.redis.pipeline(transaction=False) as pipe:
        for key in keys:
            pipe.set(f"v3:lock:{key}", 1, nx=True, ex=LOCK_EXPIRATION_TIME)
        return {key for key, claimed in zip(keys, await pipe.execute()) if claimed}


async def release(keys: set[str]) -> None:
    if keys:
        await app.state.redis.delete(*(f"v3:lock:{key}" for key in keys))


async def wait_for(keys: list[str]) -> dict[str, Any]:
    """Wait for other requests to fetch these keys. Those that they could not fetch are left out."""
    while True:
        # Read before the entries: once a lock is gone, its entry is already there
        locks = await app.state.redis.mget([f"v3:lock:{key}" for key in keys])
        entries = await cache_get(keys)
        if all(is_fresh(entry) or not lock for entry, lock in zip(entries, locks)):
            return {key: entry["data"] for key, entry in zip(keys, entries) if is_fresh(entry)}
        await asyncio.sleep(0.05)


async def cached(key: str, fetch: Callable[[], Awaitable[Any]]) -> Any:
    [entry] = await cache_get([key])
    if is_fresh(entry):
        return entry["data"]
    claimed = await claim([key])
    try:
        if not claimed and (found := await wait_for([key])):
            return found[key]
        data = await fetch()
        await cache_set({key: data})
        return data
    except UpstreamError:
        if entry:
            logger.warning("Serving the last known value of %s", key)
            return entry["data"]
        raise HTTPException(status_code=503, detail="CoinGecko is unavailable")
    finally:
        await release(claimed)


def price_key(coin_id: str, currency: str) -> str:
    return f"v3:price:{coin_id}:{currency}"


async def coingecko_prices(ids: list[str], currency: str) -> dict[str, dict]:
    markets = await coingecko_get(
        "/coins/markets",
        {"vs_currency": currency, "ids": ",".join(ids), "per_page": len(ids), "page": 1},
    )
    return {
        coin["id"]: {
            currency: coin["current_price"],
            f"{currency}_24h_change": coin["price_change_percentage_24h"],
            f"{currency}_market_cap": coin["market_cap"],
            "circulating_supply": coin["circulating_supply"],
            "last_updated": coin["last_updated"],
            "source": "coingecko",
        }
        for coin in markets
        if coin["current_price"] is not None
    }


async def defillama_prices(ids: list[str]) -> dict[str, dict]:
    """DeFiLlama knows coins by their CoinGecko id, but only has prices in USD."""
    coins = quote(",".join(f"coingecko:{i}" for i in ids), safe=":,")
    prices, changes = await asyncio.gather(
        defillama_get(f"/prices/current/{coins}", {"searchWidth": "1h"}),
        defillama_get(f"/percentage/{coins}", {"period": "24h"}),
        return_exceptions=True,
    )
    if isinstance(prices, BaseException):
        raise prices
    if isinstance(changes, BaseException):
        changes = {}
    return {
        key.removeprefix("coingecko:"): {
            "usd": coin["price"],
            "usd_24h_change": changes.get(key),
            "usd_market_cap": None,
            "circulating_supply": None,
            "last_updated": datetime.fromtimestamp(coin["timestamp"], UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "source": "defillama",
        }
        for key, coin in prices.items()
    }


async def fetch_prices(ids: list[str], currency: str) -> tuple[dict[str, dict], bool]:
    """Fetch one batch of prices and cache them. Also tells whether CoinGecko answered."""
    try:
        prices, complete = await coingecko_prices(ids, currency), True
    except UpstreamError:
        prices, complete = {}, False
        if currency == "usd":
            try:
                prices = await defillama_prices(ids)
            except UpstreamError:
                pass
    if prices:
        await cache_set({price_key(coin_id, currency): price for coin_id, price in prices.items()})
    return prices, complete


async def refresh_prices(ids: list[str], currency: str) -> tuple[dict[str, dict], list[str]]:
    """Fetch prices in batches. Also returns the ids that no source could answer for."""
    batches = [ids[n : n + BATCH_SIZE] for n in range(0, len(ids), BATCH_SIZE)]
    prices, failed = {}, []
    results = await asyncio.gather(*(fetch_prices(batch, currency) for batch in batches))
    for batch, (found, complete) in zip(batches, results):
        prices.update(found)
        if not complete:
            failed += [i for i in batch if i not in found]
    return prices, failed


async def get_prices(symbols: list[str], currency: str) -> tuple[dict[str, dict], list[str]]:
    """Get prices by id, and the ids that no source could answer for."""
    ids = list(dict.fromkeys(s.strip() for s in symbols if s.strip()))
    currency = currency.strip().lower()
    if not ids:
        raise HTTPException(status_code=400, detail="No symbols provided")
    if len(ids) > MAX_SYMBOLS:
        raise HTTPException(status_code=400, detail=f"Too many symbols requested (max {MAX_SYMBOLS})")

    entries = dict(zip(ids, await cache_get([price_key(i, currency) for i in ids])))
    prices = {i: {**e["data"], "stale": False} for i, e in entries.items() if is_fresh(e)}

    unavailable = []
    if missing := [i for i in ids if i not in prices]:
        claimed = await claim([price_key(i, currency) for i in missing])
        try:
            found, failed = await refresh_prices([i for i in missing if price_key(i, currency) in claimed], currency)
        finally:
            await release(claimed)

        # Only wait once our own keys are released, so that two requests can't wait for each other
        if others := [i for i in missing if price_key(i, currency) not in claimed]:
            waited = await wait_for([price_key(i, currency) for i in others])
            found.update({i: waited[price_key(i, currency)] for i in others if price_key(i, currency) in waited})
            retried, still_failed = await refresh_prices([i for i in others if i not in found], currency)
            found.update(retried)
            failed += still_failed

        prices.update({i: {**price, "stale": False} for i, price in found.items()})
        for i in failed:
            if entries[i]:
                prices[i] = {**entries[i]["data"], "stale": True}
            else:
                unavailable.append(i)

    if unavailable and not prices:
        raise HTTPException(status_code=503, detail="No price source is available")
    return {i: prices[i] for i in ids if i in prices}, unavailable


@app.get("/", include_in_schema=False)
async def home(request: Request):
    return templates.TemplateResponse(request, "index.html", {"app_name": app.title})


@app.get("/llms.txt", response_class=PlainTextResponse, include_in_schema=False)
async def llms_txt():
    return LLMS_TXT


@app.get(
    "/price",
    operation_id="get_prices",
    summary="Get current prices",
    response_model=dict[str, dict[str, bool | int | float | str | None]],
    responses={
        200: {
            "description": (
                "Prices keyed by CoinGecko id. Unknown ids are left out. `source` is `defillama` when CoinGecko "
                "is unavailable: market cap and supply are then null. `stale` is true when no source has a "
                "current price and the last known one is returned: check `last_updated`. Ids with no "
                "known price during an outage are listed in the `X-Unavailable-Symbols` header."
            ),
            "content": {
                "application/json": {
                    "example": {
                        "cosmos": {
                            "usd": 7.13,
                            "usd_24h_change": 3.697,
                            "usd_market_cap": 2787000000,
                            "circulating_supply": 390934204.0,
                            "last_updated": "2025-07-29T15:20:00.000Z",
                            "source": "coingecko",
                            "stale": False,
                        }
                    }
                }
            },
        },
        400: {"description": "No symbols, too many symbols, or an unsupported currency"},
        503: {"description": "No source is available and no last known price exists, or the cache is down"},
    },
)
async def get_crypto_prices(
    response: Response,
    symbols: Annotated[
        str,
        Query(description=f"Comma-separated CoinGecko ids, not tickers (max {MAX_SYMBOLS})", examples=["cosmos,bitcoin"]),
    ],
    currency: Annotated[str, Query(description="Currency of the prices, such as usd, eur or btc")] = "usd",
):
    prices, unavailable = await get_prices(symbols.split(","), currency)
    if unavailable:
        # Ids come from the query string, so percent-encode anything unsafe in a header
        response.headers["X-Unavailable-Symbols"] = quote(",".join(unavailable), safe=",")
    return prices


@app.get(
    "/search",
    operation_id="search_coins",
    summary="Find a coin's id from its ticker or name",
    description="Matches are ordered by market cap. Several coins can share a ticker: check `name` before using `id`.",
    response_model=list[SearchResult],
)
async def search_coins(
    q: Annotated[str, Query(min_length=1, max_length=64, description="Ticker or name", examples=["atom"])],
    limit: Annotated[int, Query(ge=1, le=25)] = 5,
):
    query = q.strip().lower()

    async def fetch():
        coins = (await coingecko_get("/search", {"query": query}))["coins"]
        return [{k: coin.get(k) for k in SearchResult.model_fields} for coin in coins[:25]]

    return (await cached(f"v3:search:{query}", fetch))[:limit]


@app.get(
    "/symbols",
    operation_id="list_coin_ids",
    summary="List every coin id",
    description="Returns many thousands of ids. To find one coin, use `/search` instead.",
    response_model=list[str],
)
async def get_crypto_symbols():
    async def fetch():
        return [coin["id"] for coin in await coingecko_get("/coins/list")]

    return await cached("v3:symbols", fetch)


@app.get(
    "/history",
    operation_id="get_price_history",
    summary="Get past prices of one coin",
    description="Oldest first. Points are about 5 minutes apart for 1 day, hourly up to 90 days, then daily.",
    response_model=list[PricePoint],
    responses={
        400: {"description": "Unsupported currency"},
        404: {"description": "Unknown coin id"},
        503: {"description": "CoinGecko is unavailable and this history is not cached, or the cache is down"},
    },
)
async def get_price_history(
    symbol: Annotated[
        str, Query(pattern=COIN_ID, max_length=128, description="One CoinGecko id", examples=["cosmos"])
    ],
    currency: Annotated[str, Query(max_length=16, description="Currency of the prices, such as usd, eur or btc")] = "usd",
    days: Annotated[int, Query(ge=1, le=365)] = 7,
):
    currency = currency.strip().lower()

    async def fetch():
        chart = await coingecko_get(f"/coins/{quote(symbol)}/market_chart", {"vs_currency": currency, "days": days})
        return [
            {"time": datetime.fromtimestamp(ms / 1000, UTC).isoformat(), "price": price}
            for ms, price in chart["prices"]
            if price is not None
        ]

    return await cached(f"v3:history:{symbol}:{currency}:{days}", fetch)


@app.get("/health", operation_id="health", summary="Check that the cache is reachable")
async def health_check():
    try:
        await app.state.redis.ping()
    except RedisError as e:
        logger.error("Health check failed: %s", e)
        return JSONResponse(status_code=503, content={"status": "unhealthy", "redis": "unavailable"})
    return {"status": "healthy", "redis": "connected"}


# The same data as MCP tools, at /mcp

MAX_HISTORY_POINTS = 50

mcp = MCPServer(
    "crypto-prices",
    version=VERSION,
    instructions=(
        "Cryptocurrency prices. Coins are identified by CoinGecko id (cosmos), not by ticker (ATOM): "
        "use search_coins first unless you know the id. Prices can be a few minutes old: last_updated is the time "
        "of the price. When stale is true, tell the user that this is the last known price."
    ),
)
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)
Currency = Annotated[str, Field(max_length=16, description="Currency of the prices, such as usd, eur or btc")]


class McpEndpoint:
    async def __call__(self, scope, receive, send):
        await app.state.mcp(scope, receive, send)


app.router.routes.append(Route("/mcp", endpoint=McpEndpoint()))


@asynccontextmanager
async def tool_errors():
    """Give the agent the reason of an expected failure."""
    try:
        yield
    except HTTPException as e:
        raise ToolError(e.detail) from e
    except RedisError as e:
        logger.error("Redis error: %s", e)
        raise ToolError("Cache unavailable") from e


@mcp.tool(name="search_coins", annotations=READ_ONLY)
async def search_coins_tool(
    query: Annotated[str, Field(min_length=1, max_length=64, description="Ticker or name, such as atom")],
    limit: Annotated[int, Field(ge=1, le=25)] = 5,
) -> list[SearchResult]:
    """Find a coin's id from its ticker or name. Ordered by market cap. Coins can share a ticker: check the name."""
    async with tool_errors():
        return [SearchResult(**coin) for coin in await search_coins(query, limit)]


@mcp.tool(name="get_prices", annotations=READ_ONLY)
async def get_prices_tool(
    ids: Annotated[list[str], Field(min_length=1, max_length=100, description="CoinGecko ids, such as cosmos")],
    currency: Currency = "usd",
) -> dict[str, Any]:
    """Get current prices, 24h change in percent, market cap and circulating supply.

    Ids in unknown do not exist. Ids in unavailable have no price right now because the sources are down.
    """
    async with tool_errors():
        prices, unavailable = await get_prices(ids, currency)
    unknown = [i for i in ids if i.strip() not in prices and i.strip() not in unavailable]
    return {"prices": prices, "unknown": unknown, "unavailable": unavailable}


@mcp.tool(name="get_price_history", annotations=READ_ONLY)
async def get_price_history_tool(
    id: Annotated[str, Field(pattern=COIN_ID, max_length=128, description="One CoinGecko id, such as cosmos")],
    currency: Currency = "usd",
    days: Annotated[int, Field(ge=1, le=365)] = 7,
) -> dict[str, Any]:
    """Get how a coin's price moved over the last days: change in percent, low, high, and a sample of prices.

    To compare coins, call this once for each with the same days.
    """
    async with tool_errors():
        points = await get_price_history(id, currency, days)
    if not points:
        raise ToolError("No history for this coin")
    first, last = points[0], points[-1]
    step = max(1, -(-len(points) // (MAX_HISTORY_POINTS - 1)))
    sample = points[::step]
    if sample[-1] != last:
        sample.append(last)
    return {
        "first": first,
        "last": last,
        "change_percent": round((last["price"] / first["price"] - 1) * 100, 2) if first["price"] else None,
        # From every point, not only the sample
        "low": min(points, key=lambda p: p["price"]),
        "high": max(points, key=lambda p: p["price"]),
        "sample": sample,
    }


LLMS_TXT = """# Crypto Prices API

> Cached cryptocurrency prices from CoinGecko, with DeFiLlama as a fallback. Read-only, no authentication.

Coins are identified by CoinGecko id (`cosmos`), not by ticker (`ATOM`).

1. Find the id: `GET /search?q=atom`. Several coins can share a ticker, so check `name`.
2. Get prices: `GET /price?symbols=cosmos,bitcoin&currency=usd`.
3. Get past prices of one coin: `GET /history?symbol=cosmos&currency=usd&days=7` (up to 365 days).

- Prices can be a few minutes old. `last_updated` is the time of the price.
- `source: defillama` means CoinGecko is unavailable. Market cap and supply are then null, not zero.
- `stale: true` means no source has a current price and this is the last known price. Say so when you report it.
- An id missing from the `/price` response is unknown, or listed in the `X-Unavailable-Symbols` header.
- Avoid `GET /symbols`: it returns many thousands of ids.

## Docs

- MCP server: `/mcp` (streamable HTTP), with tools to search coins, and get prices and history
- [OpenAPI schema](/openapi.json): every endpoint, parameter and response
"""
