"""Pure-ASGI hardening: body size cap, request timeout, per-IP rate limit, redacted access log.

Limits are read from settings on every request so they can be changed without a restart in
tests. The timeout answers the client with 504 but cannot kill a synchronous handler that is
already running in the thread pool (ponytail: use a worker process per request if that matters).
"""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import time
from collections import defaultdict, deque

import re

from .config import get_settings
from .database.sqlite_adapter import REQUEST_DEADLINE, SESSION
from .logging_setup import redact

log = logging.getLogger("querypilot.http")

_UPLOAD = "/api/database/upload"  # has its own, larger cap
_SESSION_RE = re.compile(r"[A-Za-z0-9-]{8,64}")
_HEAVY = ("/api/optimize", "/api/copilot", "/api/benchmark", "/api/lab/", "/api/workload/", _UPLOAD)


class _TooLarge(Exception):
    pass


def _networks(spec: str) -> list:
    out = []
    for part in spec.split(","):
        part = part.strip()
        if part:
            try:
                out.append(ipaddress.ip_network(part, strict=False))
            except ValueError:
                log.warning("ignoring invalid TRUSTED_PROXIES entry %r", part)
    return out


def _trusted(addr: str, nets: list) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return any(ip in n for n in nets)


def client_ip(scope, trusted_spec: str) -> str:
    """The client's address for rate limiting.

    Without trusted proxies it is the TCP peer. When the peer is a trusted proxy, walk
    X-Forwarded-For from the right (each proxy appends the address it received from) and take the
    first hop that is not a trusted proxy: values further left are client-supplied and spoofable.
    """
    peer = (scope.get("client") or ("?", 0))[0]
    nets = _networks(trusted_spec) if trusted_spec else []
    if not nets or not _trusted(peer, nets):
        return peer
    xff = b",".join(v for k, v in scope.get("headers") or [] if k.lower() == b"x-forwarded-for").decode("latin-1")
    hops = [h.strip() for h in xff.split(",") if h.strip()]
    for hop in reversed(hops):
        if not _trusted(hop, nets):
            return hop
    return hops[0] if hops else peer


class HardeningMiddleware:
    def __init__(self, app):
        self.app = app
        self._hits: dict[str, deque] = defaultdict(deque)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        cfg = get_settings()
        path = scope["path"]
        started = {"v": False, "status": 0}
        t0 = time.perf_counter()

        async def send_wrap(msg):
            if msg["type"] == "http.response.start":
                started["v"] = True
                started["status"] = msg["status"]
            await send(msg)

        async def reject(status: int, detail: str, headers=()):
            body = json.dumps({"detail": detail}).encode()
            await send_wrap({"type": "http.response.start", "status": status,
                             "headers": [(b"content-type", b"application/json"), *headers]})
            await send_wrap({"type": "http.response.body", "body": body})

        if cfg.api_token and path.startswith("/api/") and path != "/api/health" and scope["method"] != "OPTIONS":
            auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
            scheme, _, supplied = auth.partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(supplied.strip().encode(), cfg.api_token.encode()):
                await reject(401, "Authentication required.", [(b"www-authenticate", b"Bearer")])
                return self._log(scope, started, t0)

        if path.startswith(_HEAVY) and cfg.rate_limit_per_min > 0:
            ip = client_ip(scope, cfg.trusted_proxies)
            q, now = self._hits[ip], time.monotonic()
            while q and now - q[0] > 60:
                q.popleft()
            if len(self._hits) > 10000:              # forget clients idle for a minute (bounded memory)
                for k in [k for k, v in self._hits.items() if not v or now - v[-1] > 60]:
                    del self._hits[k]
                q = self._hits[ip]
            if len(q) >= cfg.rate_limit_per_min:
                wait = int(60 - (now - q[0])) + 1
                await reject(429, "Too many requests. Try again shortly.", [(b"retry-after", str(wait).encode())])
                return self._log(scope, started, t0)
            q.append(now)

        limit = cfg.max_request_mb * 1024 * 1024
        counted = {"n": 0}
        capped = path != _UPLOAD
        length = dict(scope["headers"]).get(b"content-length")
        if capped and length and length.isdigit() and int(length) > limit:
            await reject(413, f"Request body exceeds the {cfg.max_request_mb} MB limit.")
            return self._log(scope, started, t0)

        async def receive_wrap():
            msg = await receive()
            if capped and msg["type"] == "http.request":
                counted["n"] += len(msg.get("body", b""))
                if counted["n"] > limit:
                    raise _TooLarge
            return msg

        sid = dict(scope.get("headers") or []).get(b"x-qp-session", b"").decode("latin-1")
        tokens = [SESSION.set(sid if _SESSION_RE.fullmatch(sid) else None)]
        if cfg.request_timeout_s > 0 and path != _UPLOAD:
            tokens.append(REQUEST_DEADLINE.set(time.perf_counter() + cfg.request_timeout_s))
        try:
            call = self.app(scope, receive_wrap, send_wrap)
            if cfg.request_timeout_s > 0 and path != _UPLOAD:
                await asyncio.wait_for(call, cfg.request_timeout_s)
            else:
                await call
        except _TooLarge:
            if not started["v"]:
                await reject(413, f"Request body exceeds the {cfg.max_request_mb} MB limit.")
        except asyncio.TimeoutError:
            if not started["v"]:
                await reject(504, f"The request exceeded the {cfg.request_timeout_s:g}s time limit.")
        finally:
            for tk in reversed(tokens):
                tk.var.reset(tk)
        self._log(scope, started, t0)

    @staticmethod
    def _log(scope, started, t0):
        qs = redact(scope.get("query_string", b"").decode("latin-1"))
        log.info("request", extra={"fields": {
            "method": scope["method"], "path": scope["path"], "query": qs,
            "status": started["status"], "ms": round((time.perf_counter() - t0) * 1000, 1)}})
