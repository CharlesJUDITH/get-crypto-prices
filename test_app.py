import asyncio
import time
from concurrent.futures import ThreadPoolExecutor

import fakeredis
import httpx
import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError

import app as module


class CoinGecko:
    """Stands in for the CoinGecko API."""

    def __init__(self):
        self.status = 200
        self.headers = {}
        self.history = [[1735689600000, 6.5], [1735693200000, None]]
        self.delay = 0.01
        self.llama_ids = set()
        self.llama_status = 200
        self.fail_ids = set()
        self.calls = []
        self.in_flight = self.max_in_flight = 0

    def llama(self, request):
        if self.llama_status != 200:
            return httpx.Response(self.llama_status)
        asked = request.url.path.rsplit("/", 1)[1].split(",")
        found = [key for key in asked if key.removeprefix("coingecko:") in self.llama_ids]
        if "/percentage/" in request.url.path:
            return httpx.Response(200, json={"coins": {key: 2.5 for key in found}})
        return httpx.Response(200, json={"coins": {key: {"price": 8.0, "timestamp": 1735689600} for key in found}})

    async def __call__(self, request):
        if request.url.host == "coins.llama.fi":
            return self.llama(request)
        self.calls.append(request)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        await asyncio.sleep(self.delay)
        self.in_flight -= 1
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "nope"}, headers=self.headers)
        if request.url.path.endswith("/market_chart"):
            return httpx.Response(200, json={"prices": self.history})
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"coins": [
                {"id": "cosmos", "symbol": "ATOM", "name": "Cosmos Hub", "market_cap_rank": 94, "thumb": "x"},
                {"id": "atom-two", "symbol": "ATOM", "name": "Other", "market_cap_rank": None},
            ]})
        if request.url.path.endswith("/coins/list"):
            return httpx.Response(200, json=[{"id": "cosmos"}, {"id": "bitcoin"}])
        ids = request.url.params["ids"].split(",")
        if self.fail_ids & set(ids):
            return httpx.Response(429)
        return httpx.Response(200, json=[
            {"id": i, "current_price": 7, "price_change_percentage_24h": 1.5, "market_cap": 100,
             "circulating_supply": 10.0, "last_updated": "2025-01-01T00:00:00.000Z"}
            for i in ids if not i.startswith("unknown")
        ])


@pytest.fixture
def gecko():
    return CoinGecko()


@pytest.fixture
def client(gecko):
    with TestClient(module.app) as client:
        module.app.state.redis = fakeredis.FakeAsyncRedis(decode_responses=True)
        module.app.state.http = httpx.AsyncClient(
            transport=httpx.MockTransport(gecko)
        )
        yield client


@pytest.fixture
def expire(monkeypatch):
    def run():
        now = time.time()
        monkeypatch.setattr(module.time, "time", lambda: now + module.CACHE_EXPIRATION_TIME + 1)
    return run


def test_price_uses_one_call_then_the_cache(client, gecko):
    expected = {"cosmos": {
        "usd": 7, "usd_24h_change": 1.5, "usd_market_cap": 100, "circulating_supply": 10.0,
        "last_updated": "2025-01-01T00:00:00.000Z",
        "source": "coingecko", "stale": False,
    }}
    assert client.get("/price?symbols=cosmos").json() == expected
    assert client.get("/price?symbols=cosmos&currency=USD").json() == expected
    assert len(gecko.calls) == 1


def test_expired_price_is_refreshed(client, gecko, expire):
    client.get("/price?symbols=cosmos")
    expire()
    assert client.get("/price?symbols=cosmos").json()["cosmos"]["stale"] is False
    assert len(gecko.calls) == 2


def test_outage_serves_the_last_known_price(client, gecko, expire):
    client.get("/price?symbols=cosmos")
    expire()
    gecko.status = 429
    response = client.get("/price?symbols=cosmos,b%C3%A9")
    assert response.status_code == 200
    assert response.json()["cosmos"]["stale"] is True
    assert list(response.json()) == ["cosmos"]
    assert response.headers["X-Unavailable-Symbols"] == "b%C3%A9"


def test_outage_without_a_known_price_is_503(client, gecko):
    gecko.status = 500
    assert client.get("/price?symbols=cosmos").status_code == 503
    assert client.get("/symbols").status_code == 503


def test_defillama_is_used_before_the_last_known_price(client, gecko, expire):
    client.get("/price?symbols=cosmos,bitcoin")
    expire()
    gecko.status = 429
    gecko.llama_ids = {"cosmos"}
    prices = client.get("/price?symbols=cosmos,bitcoin").json()
    assert prices["cosmos"] == {
        "usd": 8.0, "usd_24h_change": 2.5, "usd_market_cap": None, "circulating_supply": None,
        "last_updated": "2025-01-01T00:00:00.000Z", "source": "defillama", "stale": False,
    }
    assert (prices["bitcoin"]["source"], prices["bitcoin"]["stale"]) == ("coingecko", True)


def test_defillama_is_only_used_for_usd(client, gecko):
    gecko.status = 429
    gecko.llama_ids = {"cosmos"}
    assert client.get("/price?symbols=cosmos&currency=eur").status_code == 503


def test_coingecko_is_left_alone_after_a_failure(client, gecko):
    gecko.status = 429
    gecko.headers = {"Retry-After": "120"}
    client.get("/price?symbols=cosmos")
    ttl = client.portal.call(module.app.state.redis.ttl, module.COOLDOWN_KEY)
    assert 110 < ttl <= 120
    gecko.status = 200
    assert client.get("/price?symbols=cosmos").status_code == 503
    assert len(gecko.calls) == 1
    client.portal.call(module.app.state.redis.delete, module.COOLDOWN_KEY)
    assert client.get("/price?symbols=cosmos").status_code == 200


def test_bad_request_does_not_pause_coingecko(client, gecko):
    gecko.status = 400
    client.get("/price?symbols=cosmos&currency=nope")
    gecko.status = 200
    assert client.get("/price?symbols=cosmos").json()["cosmos"]["source"] == "coingecko"


def test_api_key_goes_to_coingecko_only(client, gecko, monkeypatch):
    monkeypatch.setattr(module, "COINGECKO_HEADERS", {"x-cg-demo-api-key": "k"})
    seen = []
    llama = gecko.llama
    gecko.llama = lambda request: seen.append(request) or llama(request)
    gecko.status = 500
    client.get("/price?symbols=cosmos")
    assert gecko.calls[0].headers["x-cg-demo-api-key"] == "k"
    assert len(seen) == 2 and all("x-cg-demo-api-key" not in r.headers for r in seen)


def test_history(client, gecko):
    url = "/history?symbol=cosmos&days=30"
    assert client.get(url).json() == [{"time": "2025-01-01T00:00:00Z", "price": 6.5}]
    client.get(url)
    assert len(gecko.calls) == 1
    for bad in ("symbol=cosmos&days=366", "symbol=..", "symbol=a/b", "symbol="):
        assert client.get("/history?" + bad).status_code == 422
    gecko.status = 404
    assert client.get("/history?symbol=nope").status_code == 404


def test_unknown_id_is_left_out(client):
    response = client.get("/price?symbols=unknown")
    assert (response.status_code, response.json()) == (200, {})


def test_bad_requests(client, gecko):
    assert client.get("/price?symbols=,").status_code == 400
    assert client.get("/price?symbols=" + ",".join(map(str, range(1001)))).status_code == 400
    gecko.status = 400
    assert client.get("/price?symbols=cosmos&currency=nope").status_code == 400


def test_batches_run_concurrently_and_fail_separately(client, gecko):
    ids = [f"coin{n}" for n in range(250)]
    gecko.fail_ids = {"coin0"}
    response = client.get("/price?symbols=" + ",".join(ids))
    assert list(response.json()) == ids[100:]
    assert response.headers["X-Unavailable-Symbols"].split(",") == ids[:100]
    assert gecko.max_in_flight == 3


def test_search_and_symbols(client, gecko, expire):
    assert client.get("/search?q=ATOM&limit=1").json() == [
        {"id": "cosmos", "symbol": "ATOM", "name": "Cosmos Hub", "market_cap_rank": 94}
    ]
    assert len(client.get("/search?q=atom").json()) == 2
    assert client.get("/symbols").json() == ["cosmos", "bitcoin"]
    assert len(gecko.calls) == 2
    expire()
    gecko.status = 500
    assert client.get("/symbols").json() == ["cosmos", "bitcoin"]


def test_redis_down_is_503(client, monkeypatch):
    async def down(*args, **kwargs):
        raise RedisConnectionError("secret-host refused")
    monkeypatch.setattr(module.app.state.redis, "ping", down)
    monkeypatch.setattr(module.app.state.redis, "mget", down)
    for path in ("/health", "/price?symbols=cosmos"):
        response = client.get(path)
        assert response.status_code == 503
        assert "secret-host" not in response.text


def test_pages(client):
    assert client.get("/health").status_code == 200
    assert "Crypto Prices API" in client.get("/").text
    assert "/search?q=atom" in client.get("/llms.txt").text
    paths = client.get("/openapi.json").json()["paths"]
    assert paths["/price"]["get"]["operationId"] == "get_prices"


def get_all(client, urls):
    with ThreadPoolExecutor(len(urls)) as pool:
        return list(pool.map(client.get, urls))


def test_simultaneous_requests_share_one_call(client, gecko):
    gecko.delay = 0.3
    responses = get_all(client, ["/price?symbols=cosmos"] * 10)
    assert {r.json()["cosmos"]["usd"] for r in responses} == {7}
    assert len(gecko.calls) == 1
    get_all(client, ["/history?symbol=cosmos"] * 10)
    assert len(gecko.calls) == 2


def test_overlapping_requests_only_fetch_what_they_claimed(client, gecko):
    gecko.delay = 0.3
    urls = ["/price?symbols=a,b", "/price?symbols=b,c", "/price?symbols=c,a"]
    assert [list(r.json()) for r in get_all(client, urls)] == [["a", "b"], ["b", "c"], ["c", "a"]]
    fetched = [i for call in gecko.calls for i in call.url.params["ids"].split(",")]
    assert sorted(fetched) == ["a", "b", "c"]


def test_requests_do_not_hang_when_the_shared_call_fails(client, gecko):
    gecko.delay = 0.3
    gecko.status = 500
    assert {r.status_code for r in get_all(client, ["/price?symbols=cosmos"] * 5)} == {503}
    assert len(gecko.calls) == 1
    assert client.portal.call(module.app.state.redis.keys, "v3:lock:*") == []


def call_mcp(client, method, params=None, headers=None):
    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18", **(headers or {})},
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


def call_tool(client, name, **arguments):
    result = call_mcp(client, "tools/call", {"name": name, "arguments": arguments})
    return result.get("isError", False), result.get("structuredContent"), result["content"]


def test_mcp_lists_read_only_tools(client):
    tools = {tool["name"]: tool for tool in call_mcp(client, "tools/list")["tools"]}
    assert set(tools) == {"search_coins", "get_prices", "get_price_history"}
    assert all(tool["description"] and tool["annotations"]["readOnlyHint"] for tool in tools.values())


def test_mcp_search_and_prices(client, gecko):
    _, found, _ = call_tool(client, "search_coins", query="atom", limit=1)
    assert found["result"][0]["id"] == "cosmos"
    _, result, _ = call_tool(client, "get_prices", ids=["cosmos", "unknown"])
    assert result["prices"]["cosmos"]["usd"] == 7
    assert (result["unknown"], result["unavailable"]) == (["unknown"], [])
    # The cache is shared with the HTTP API
    client.get("/price?symbols=cosmos")
    assert len(gecko.calls) == 2


def test_mcp_history_is_summarized(client, gecko):
    gecko.history = [[1735689600000 + n * 3600000, 100 + n] for n in range(2000)]
    gecko.history[777][1] = 1
    _, result, _ = call_tool(client, "get_price_history", id="cosmos", days=90)
    assert (result["first"]["price"], result["last"]["price"], result["change_percent"]) == (100, 2099, 1999)
    assert (result["low"]["price"], result["high"]["price"]) == (1, 2099)
    assert len(result["sample"]) <= module.MAX_HISTORY_POINTS
    assert (result["sample"][0], result["sample"][-1]) == (result["first"], result["last"])


def test_mcp_errors_tell_the_agent_why(client, gecko):
    failed, _, content = call_tool(client, "get_price_history", id="../ping")
    assert failed
    gecko.status = 404
    failed, _, content = call_tool(client, "get_price_history", id="nope")
    assert failed and "Unknown coin id" in content[0]["text"]
    gecko.status = 500
    failed, _, content = call_tool(client, "get_prices", ids=["cosmos"])
    assert failed and "No price source is available" in content[0]["text"]


def test_mcp_refuses_browsers(client):
    response = client.post("/mcp", json={}, headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
