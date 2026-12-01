# Deployment

QueryPilot is built for local or small-team use. Read the limits below before exposing it.

## Authentication is a single shared token

Set `API_TOKEN` and every `/api/*` request except `/api/health` must send
`Authorization: Bearer <token>` (constant-time comparison; the token is never logged). The UI asks for
the token once per browser tab and keeps it in `sessionStorage` only.

This is **one shared secret, not user accounts**: no per-user identity, roles, audit trail or
revocation other than changing the token. If `API_TOKEN` is unset the API is open (fine on localhost).

## Required settings for any hosted instance

| Setting | Value | Why |
|---|---|---|
| `API_TOKEN` | long random string | otherwise anyone can use the API |
| `ALLOW_PATH_CONNECT` | `false` | otherwise visitors can open any SQLite file on the server by path |
| `ALLOW_PRIVATE_NETWORK` | `false` | blocks remote-database targets in private/loopback/metadata ranges (SSRF) |
| `RATE_LIMIT_PER_MIN` | e.g. `60` | per-client limit on heavy endpoints |
| `TRUSTED_PROXIES` | e.g. `127.0.0.1,10.0.0.0/8` | proxies whose `X-Forwarded-For` is trusted for the client address |
| `SQLITE_STATEMENT_TIMEOUT_MS` | `30000` | interrupt any SQLite statement running longer |
| `CORS_ORIGINS` | your origin | the UI is served from the same origin, so keep this tight |

Also:

- **Run one worker.** The rate limiter and the session registry are per process.
- **Sessions.** Each browser tab sends an `X-QP-Session` id; the server keeps a connected database per
  session (LRU of `MAX_SESSIONS`, default 64), so one user switching databases does not switch anyone
  else's. Requests without a session use the server's default database.
- **Concurrency.** Each worker thread has its own SQLite connection, so requests read in parallel.
  `REQUEST_TIMEOUT_S` is also a deadline for the request's database statements: a timed-out request
  stops its SQLite/DuckDB work instead of running on in the background.
- **Connecting by file path** (`PATH_CONNECT_SCOPE`, default `local`) is allowed only from the server's
  own machine unless `API_TOKEN` is set; `ALLOW_PATH_CONNECT=false` disables it entirely (uploads only).
- **Terminate TLS at a reverse proxy** (Caddy, nginx, a cloud load balancer). The bearer token and any
  database password travel in requests. Set `TRUSTED_PROXIES` to the proxy's address or range: the
  rate limiter then takes the client from `X-Forwarded-For`, reading it right to left and stopping at
  the first address that is not a trusted proxy (hops further left are client-supplied and ignored).
  Without it, every client behind the proxy shares one limit. The limiter is in-process: with several
  workers or instances each keeps its own count, so enforce a shared limit at the proxy or gateway
  (e.g. nginx `limit_req`, a cloud WAF) when scaling out.
- Use **read-only database credentials** for remote engines.
- Persist `backend/data` (uploads, saved investigations, history) on a volume.

## Production serving

When `frontend/dist` exists the API server also serves the built UI, with a fallback to `index.html`
for `/app/*` routes. `/api/*` is never shadowed. Disable with `SERVE_FRONTEND=false`; point at another
build with `FRONTEND_DIST`.

```bash
cd frontend && npm ci && npm run build
cd ../backend && pip install -r requirements.txt && python -m seed.generate
API_TOKEN=... ALLOW_PATH_CONNECT=false uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

## Docker

```bash
API_TOKEN=change-me docker compose up --build   # http://localhost:8000
```

The multi-stage `Dockerfile` builds the UI, installs the backend, seeds the demo database, runs as a
non-root user, and exposes `/app/backend/data` as a volume.

**Status:** the Dockerfile and compose file are **unbuilt and untested**. The Docker daemon was not
running when they were written. The same production path (token auth, SPA fallback, built `dist`) was
verified in-process and by `backend/tests/test_auth.py`, not inside a container.

## Not provided

User accounts, SSO, multi-tenant isolation (one connected database per server), distributed rate
limiting, secrets management, backups.
