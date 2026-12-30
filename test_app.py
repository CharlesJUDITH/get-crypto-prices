import asyncio
import time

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
        self.fail_ids = set()
        self.calls = []
        self.in_flight = self.max_in_flight = 0

    async def __call__(self, request):
        self.calls.append(request.url)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        await asyncio.sleep(0.01)
        self.in_flight -= 1
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "nope"})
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
            base_url=module.COINGECKO_URL, transport=httpx.MockTransport(gecko)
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
        "last_updated": "2025-01-01T00:00:00.000Z", "stale": False,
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
