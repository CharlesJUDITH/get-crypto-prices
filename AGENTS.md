# Working on this repository

- The whole application is in `app.py`, and its tests in `test_app.py`. Run them with `.venv/bin/python -m pytest`. They need neither Redis nor network access.
- Other services use this API. Don't rename or remove fields of the `/price` response.
- Keep CoinGecko calls to one per batch, and async: its rate limit is the reason this project exists.
- Change `v3:` in the cache keys when the format of cached values changes, because Redis outlives a deployment.
- When an endpoint changes, update its MCP tool and `LLMS_TXT` in `app.py`, and the README.
- Edit `requirements.in`, not `requirements.txt`. The README has the command to regenerate it.
- Pushing a git tag publishes the Docker image and the Helm chart. `VERSION` in `app.py`, and `version` and `appVersion` in `charts/get-crypto-prices/Chart.yaml`, must all match the tag.
