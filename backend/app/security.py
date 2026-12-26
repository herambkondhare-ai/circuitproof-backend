"""
Request guards for running CircuitProof where other people can reach it (security.py)

- client_ip():        the caller's address (X-Forwarded-For only when CP_TRUST_PROXY=1)
- RateLimiter:        sliding-window limits per client, in memory
- require_token():    FastAPI dependency: X-CP-Token header must match CP_ACCESS_TOKEN when one is required
- require_admin():    FastAPI dependency for endpoints that change shared data
- read_upload():      reads an UploadFile with a hard size cap
- start_janitor():    deletes generated files older than CP_EXPORT_TTL_HOURS
"""

import hmac
import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

import settings


def client_ip(request: Request) -> str:
    if settings.TRUST_PROXY:
        # Each proxy APPENDS the address it saw, so only the last CP_PROXY_HOPS entries are trustworthy: the
        # first entries can be anything a visitor typed (taking the first one let people fake an IP per request).
        hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
        if hops:
            return hops[-min(settings.PROXY_HOPS, len(hops))][:64]
    return (request.client.host if request.client else "unknown")[:64]


class RateLimiter:
    """At most `limit` events per `window_s` seconds for each key."""

    def __init__(self, limit, window_s):
        self.limit, self.window = int(limit), float(window_s)
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()
        self._last_sweep = time.monotonic()

    def check(self, key):
        """Raises 429 when the key is over its limit; otherwise records the hit."""
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.limit:
                retry = int(self.window - (now - q[0])) + 1
                raise HTTPException(429, f"Too many requests. Try again in {retry} s.",
                                    headers={"Retry-After": str(retry)})
            q.append(now)
            if now - self._last_sweep > 300:  # forget idle clients so the table cannot grow forever
                for k in [k for k, v in self._hits.items() if not v or now - v[-1] > self.window]:
                    self._hits.pop(k, None)
                self._last_sweep = now


generate_limiter = RateLimiter(settings.RATE_GENERATE_PER_HOUR, 3600)
api_limiter = RateLimiter(settings.RATE_API_PER_MIN, 60)


def _same(a, b):
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


def token_ok(request: Request) -> bool:
    if not settings.REQUIRE_TOKEN:
        return True
    sent = request.headers.get("x-cp-token", "")  # header only: tokens in URLs end up in proxy logs
    return _same(sent, settings.ACCESS_TOKEN) or _same(sent, settings.ADMIN_TOKEN)


def holds_token(request: Request) -> bool:
    """True when the caller sent a configured access or admin code (trusted users: no free-try counting)."""
    sent = request.headers.get("x-cp-token", "")
    return _same(sent, settings.ACCESS_TOKEN) or _same(sent, settings.ADMIN_TOKEN)


def require_token(request: Request):
    if not token_ok(request):
        raise HTTPException(401, "Access token required. Enter the CircuitProof access code in the studio "
                                 "(sent as header X-CP-Token).")


def require_admin(request: Request):
    if not settings.ADMIN_TOKEN:
        raise HTTPException(403, "This action is disabled on this server.")
    if not _same(request.headers.get("x-cp-admin", ""), settings.ADMIN_TOKEN):
        raise HTTPException(403, "Admin token required (header X-CP-Admin).")


async def read_upload(file, max_mb=None):
    """Whole upload as bytes, refusing anything over the limit without reading it all into memory first."""
    limit = int((max_mb or settings.MAX_UPLOAD_MB) * 1024 * 1024)
    chunks, size = [], 0
    while True:
        chunk = await file.read(1024 * 256)
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, f"File too large (limit {settings.MAX_UPLOAD_MB:g} MB).")
        chunks.append(chunk)
    return b"".join(chunks)


def start_janitor(folder, ttl_hours, keep=(".gitkeep",)):
    """Background thread deleting files in `folder` older than ttl_hours. No-op when ttl_hours <= 0."""
    if ttl_hours <= 0:
        return None

    def sweep():
        while True:
            cutoff = time.time() - ttl_hours * 3600
            try:
                for p in folder.iterdir():
                    if p.is_file() and p.name not in keep and p.stat().st_mtime < cutoff:
                        p.unlink(missing_ok=True)
            except OSError as e:
                print(f"[janitor] {e}")
            time.sleep(600)

    t = threading.Thread(target=sweep, daemon=True, name="export-janitor")
    t.start()
    return t
