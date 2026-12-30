import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any
from urllib.parse import quote

import httpx
import redis.asyncio as redis
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from redis.exceptions import RedisError

VERSION = "0.0.12"

REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_DB = int(os.getenv("REDIS_DB", "0"))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD") or None
# How long a value is served without asking CoinGecko again
CACHE_EXPIRATION_TIME = int(os.getenv("CACHE_EXPIRATION_TIME", "300"))
# How long a value is kept as a fallback for when CoinGecko is unavailable
STALE_EXPIRATION_TIME = int(os.getenv("STALE_EXPIRATION_TIME", "86400"))

COINGECKO_URL = "https://api.coingecko.com/api/v3"
# CoinGecko allows up to 250 ids per request
BATCH_SIZE = 100
MAX_SYMBOLS = 1000

logging.basicConfig(level=logging.INFO)
# httpx logs every request URL at INFO
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("get-crypto-prices")


class UpstreamError(Exception):
    """CoinGecko could not be reached, or did not return usable data."""


class SearchResult(BaseModel):
    id: str
    symbol: str
    name: str
    market_cap_rank: int | None = None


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
    app.state.http = httpx.AsyncClient(base_url=COINGECKO_URL, timeout=10)
    yield
    await app.state.http.aclose()
    await app.state.redis.aclose()


app = FastAPI(
    title="Crypto Prices API",
    description=(
        "Cached cryptocurrency prices from CoinGecko. Coins are identified by CoinGecko id "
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
    try:
        response = await app.state.http.get(path, params=params)
        if response.status_code == 400:
            raise HTTPException(status_code=400, detail="CoinGecko rejected the request: check the currency")
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError) as e:
        logger.error("CoinGecko request to %s failed: %r", path, e)
        raise UpstreamError from e


# Cached values are stored as {"fetched_at": ..., "data": ...} and outlive their
# freshness, so that the last known value can be served during an outage.
# The "v2:" prefix keeps them apart from the entries written by older versions.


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


async def cached(key: str, fetch: Callable[[], Awaitable[Any]]) -> Any:
    [entry] = await cache_get([key])
    if is_fresh(entry):
        return entry["data"]
    try:
        data = await fetch()
    except UpstreamError:
        if entry:
            logger.warning("Serving the last known value of %s", key)
            return entry["data"]
        raise HTTPException(status_code=503, detail="CoinGecko is unavailable")
    await cache_set({key: data})
    return data


def price_key(coin_id: str, currency: str) -> str:
    return f"v2:price:{coin_id}:{currency}"


async def fetch_prices(ids: list[str], currency: str) -> dict[str, dict]:
    """Fetch one batch of prices, and cache them."""
    markets = await coingecko_get(
        "/coins/markets",
        {"vs_currency": currency, "ids": ",".join(ids), "per_page": len(ids), "page": 1},
    )
    prices = {
        coin["id"]: {
            currency: coin["current_price"],
            f"{currency}_24h_change": coin["price_change_percentage_24h"],
            f"{currency}_market_cap": coin["market_cap"],
            "circulating_supply": coin["circulating_supply"],
            "last_updated": coin["last_updated"],
        }
        for coin in markets
        if coin["current_price"] is not None
    }
    if prices:
        await cache_set({price_key(coin_id, currency): price for coin_id, price in prices.items()})
    return prices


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
                "Prices keyed by CoinGecko id. Unknown ids are left out. `stale` is true when CoinGecko "
                "is unavailable and the last known price is returned: check `last_updated`. Ids with no "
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
                            "stale": False,
                        }
                    }
                }
            },
        },
        400: {"description": "No symbols, too many symbols, or an unsupported currency"},
        503: {"description": "CoinGecko is unavailable and no last known price exists, or the cache is down"},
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
    ids = list(dict.fromkeys(s.strip() for s in symbols.split(",") if s.strip()))
    currency = currency.strip().lower()
    if not ids:
        raise HTTPException(status_code=400, detail="No symbols provided")
    if len(ids) > MAX_SYMBOLS:
        raise HTTPException(status_code=400, detail=f"Too many symbols requested (max {MAX_SYMBOLS})")

    entries = dict(zip(ids, await cache_get([price_key(i, currency) for i in ids])))
    prices = {i: {**e["data"], "stale": False} for i, e in entries.items() if is_fresh(e)}

    missing = [i for i in ids if i not in prices]
    batches = [missing[n : n + BATCH_SIZE] for n in range(0, len(missing), BATCH_SIZE)]
    results = await asyncio.gather(*(fetch_prices(b, currency) for b in batches), return_exceptions=True)

    unavailable = []
    for batch, result in zip(batches, results):
        if isinstance(result, UpstreamError):
            for i in batch:
                if entries[i]:
                    prices[i] = {**entries[i]["data"], "stale": True}
                else:
                    unavailable.append(i)
        elif isinstance(result, BaseException):
            raise result
        else:
            prices.update({i: {**price, "stale": False} for i, price in result.items()})

    if unavailable:
        if not prices:
            raise HTTPException(status_code=503, detail="CoinGecko is unavailable")
        # Ids come from the query string, so percent-encode anything unsafe in a header
        response.headers["X-Unavailable-Symbols"] = quote(",".join(unavailable), safe=",")
    return {i: prices[i] for i in ids if i in prices}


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

    return (await cached(f"v2:search:{query}", fetch))[:limit]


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

    return await cached("v2:symbols", fetch)


@app.get("/health", operation_id="health", summary="Check that the cache is reachable")
async def health_check():
    try:
        await app.state.redis.ping()
    except RedisError as e:
        logger.error("Health check failed: %s", e)
        return JSONResponse(status_code=503, content={"status": "unhealthy", "redis": "unavailable"})
    return {"status": "healthy", "redis": "connected"}


LLMS_TXT = """# Crypto Prices API

> Cached cryptocurrency prices from CoinGecko. Read-only, no authentication.

Coins are identified by CoinGecko id (`cosmos`), not by ticker (`ATOM`).

1. Find the id: `GET /search?q=atom`. Several coins can share a ticker, so check `name`.
2. Get prices: `GET /price?symbols=cosmos,bitcoin&currency=usd`.

- Prices can be a few minutes old. `last_updated` is the time of the price.
- `stale: true` means CoinGecko is unavailable and this is the last known price. Say so when you report it.
- An id missing from the `/price` response is unknown, or listed in the `X-Unavailable-Symbols` header.
- Avoid `GET /symbols`: it returns many thousands of ids.

## Docs

- [OpenAPI schema](/openapi.json): every endpoint, parameter and response
"""
