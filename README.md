# uidapi

Small Flask API that resolves a Facebook profile reference (URL, username or numeric
UID) into profile metadata, and lists the apps connected to an account whose session
cookies you own.

## Run

```bash
pip install -r requirements.txt
PORT=12000 API_KEY=change-me python fetch.py
```

`uv sync` works too - `pyproject.toml` and `uv.lock` pin the same dependencies.

| Env var | Default | Purpose |
| --- | --- | --- |
| `PORT` | `12000` | Listen port |
| `API_KEY` | empty (auth off) | When set, every data endpoint requires the `X-API-Key` header |
| `FB_COOKIES` | empty | Session cookies (`c_user` + `xs`) used when a request brings none - keep the endpoint private when set |
| `RATE_LIMIT_PER_MIN` | `60` | Per-IP request budget |
| `BATCH_MAX_URLS` | `20` | Max targets per `/batch/profile` call |
| `PROXY_URL` | empty | HTTP(S) proxy for outbound requests (useful when Facebook blocks the host IP) |
| `REQUEST_TIMEOUT` | `20` | Upstream timeout in seconds |

Docker: `docker build -t uidapi . && docker run -p 12000:12000 -e API_KEY=change-me uidapi`

## Endpoints

| Endpoint | Description |
| --- | --- |
| `GET /healthz` | Health probe |
| `GET\|POST /profile` | Look up a profile by `url`, `username` or `uid`; POST body may also carry `cookies` |
| `POST /apps` | Connected/expired/removed apps for an account (`cookies`: `c_user` and `xs`) |
| `POST /batch/profile` | Up to `BATCH_MAX_URLS` lookups (`urls`, `usernames`, `uids`), fetched in parallel |

`profile_pic` and `cover_photo` come back as full-size CDN URLs: Facebook's `ctp=` thumbnail
hint is dropped, so the same link serves the original upload (often 1000-3300 px wide).

```bash
curl "http://localhost:12000/profile?username=zuck"
curl "http://localhost:12000/profile?uid=4"
curl -X POST http://localhost:12000/profile \
  -H 'Content-Type: application/json' \
  -d '{"username":"zuck"}'
curl -X POST http://localhost:12000/apps \
  -H 'Content-Type: application/json' \
  -d '{"cookies":"c_user=...; xs=...; datr=..."}'
```

A profile page without public metadata returns `"status": "partial"`. When Facebook
answers with a login wall, the username is still recovered from the redirect.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest tests -q
```

## Notes

- Cookies are accepted only in POST bodies, never in query strings, and are never logged.
- `url` input is restricted to an allowlist of Facebook hosts, so the API cannot be used
  as an open proxy/SSRF gadget.
- Facebook answers datacenter IPs with a generic HTTP 400 error page; set `PROXY_URL` or
  run the service on a residential network if you see that.
- Only use session cookies for accounts you own. Scraping still has to respect
  Facebook's terms of service.

## Deploy on Vercel

The repo ships a serverless entrypoint at `api/index.py` plus `vercel.json` rewrites, so
Vercel can host the API without extra configuration.

```bash
npm i -g vercel
vercel link          # pick the project (Git integration: just import the repo)
vercel --prod
```

Recommended environment variables in the Vercel project:

| Name | Value | Why |
| --- | --- | --- |
| `API_KEY` | a long random string | the deployment is public; without it every data endpoint is open |
| `REQUEST_TIMEOUT` | `8` | serverless functions have a short wall-clock limit |
| `PROXY_URL` | optional | Facebook answers datacenter IPs (including Vercel's) with a generic HTTP 400 |

Notes for serverless:

- The in-memory rate limiter is per instance, so limits are approximate under scale.
- `/batch/profile` with many targets may exceed the function timeout; keep batches small.
- Anything that needs a logged-in session (`/apps`) still requires the caller to POST their
  own cookies; do not bake cookies into environment variables of a shared deployment.

## Live

Production: <https://uidapi-one.vercel.app> - built on Vercel from `main`, so every push
to that branch deploys automatically.

```bash
curl "https://uidapi-one.vercel.app/healthz"
curl "https://uidapi-one.vercel.app/profile?username=zuck"
curl -X POST https://uidapi-one.vercel.app/batch/profile \
  -H 'Content-Type: application/json' -d '{"uids":["4","5"]}'
```

`/` and `/healthz` stay public. Every data endpoint needs `-H "X-API-Key: <key>"` once
`API_KEY` is set on the deployment.
