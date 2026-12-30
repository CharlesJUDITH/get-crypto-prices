# Crypto prices

A FastAPI application that serves crypto prices from a Redis cache, so that several apps can share one rate limit. Prices come from CoinGecko, then from DeFiLlama if CoinGecko is unavailable (USD only), then from the last known price.

## Run it

```
docker network create prices
docker run -d --name redis --network prices redis:8 --requirepass yourpassword
docker run --network prices -p 8000:8000 -e REDIS_HOST=redis -e REDIS_PASSWORD=yourpassword ghcr.io/charlesjudith/get-crypto-prices:0.0.15
```

### On Kubernetes

The Helm chart includes Redis:

```
helm upgrade --install prices oci://ghcr.io/charlesjudith/charts/get-crypto-prices --set redis.password=yourpassword
```

To keep the password out of the command, put it in a secret under the key `redis-password` and set `redis.existingSecret`. A CoinGecko API key works the same way, with `coingecko.apiKey`, or `coingecko.existingSecret` and the key `api-key`. To use your own Redis, set `redis.enabled=false` and `redis.host`. The other settings are in [values.yaml](charts/get-crypto-prices/values.yaml).

### Settings

| Variable | Default | |
| --- | --- | --- |
| `REDIS_HOST` | `localhost` | |
| `REDIS_PORT` | `6379` | |
| `REDIS_DB` | `0` | |
| `REDIS_PASSWORD` | none | |
| `CACHE_EXPIRATION_TIME` | `300` | Seconds before a price is refreshed |
| `STALE_EXPIRATION_TIME` | `86400` | Seconds a price is kept to be served while no source is available |
| `COINGECKO_API_KEY` | none | Optional, for a higher rate limit |
| `COINGECKO_API_PLAN` | `demo` | `demo` for a free key, `pro` for a paid one |

## Use it

Coins are identified by CoinGecko id, not by ticker. Find the id with `/search?q=atom`, then get the price with `/price?symbols=cosmos&currency=usd`:

```
{"cosmos":{"usd":7.13,"usd_24h_change":3.697,"usd_market_cap":2787000000,"circulating_supply":390934204.0,"last_updated":"2025-07-29T15:20:00.000Z","source":"coingecko","stale":false}}
```

- `source` is `defillama` when CoinGecko is unavailable. Market cap and supply are then `null`.
- `stale` is `true` when no source has a current price and this is the last known one.
- Unknown ids are left out of the response.
- During an outage, ids with no known price are listed in the `X-Unavailable-Symbols` header. If there is no price at all to return, the status is 503.
- After a failure or a rate limit, CoinGecko is left alone for 30 seconds, or for as long as it asks, up to 5 minutes.
- `/history?symbol=cosmos&currency=usd&days=7` returns past prices, for up to 365 days.
- `/health` returns 503 when Redis is unavailable.

The full API documentation is at `/docs`.

## AI agents

There's an MCP server at `/mcp`, with tools to search coins, and get prices and history. To add it to Claude Code:

```
claude mcp add --transport http crypto-prices http://127.0.0.1:8000/mcp
```

It has no authentication, like the rest of the API.

Without MCP, `/llms.txt` explains the API to an agent, and `/openapi.json` describes each endpoint so that it can be loaded as a tool. Agents that work on this repository should read `AGENTS.md`.

## Development

```
uv venv && uv pip install -r requirements-dev.txt
.venv/bin/python -m pytest
.venv/bin/ruff check
```

To update the dependencies: `uv pip compile --upgrade requirements.in --python-version 3.13 --python-platform linux -o requirements.txt`
