"""
Runtime settings (settings.py)

Everything is read from environment variables. A `.env` file in the repository root (or the path in CP_ENV_FILE)
is loaded first, without overriding variables that are already set. See `.env.example` for every option.

Two modes:
  local  (default)  bound to 127.0.0.1, every tool enabled, no access token needed.
  public (CP_PUBLIC=1) safe to expose on the internet: binds 0.0.0.0, needs CP_ACCESS_TOKEN for anything that
                    spends model credits, rate-limits each client, disables the server-side folder scanner and
                    the shared "record a mistake" form unless CP_ADMIN_TOKEN is sent, hides internal details.
"""

import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent


def _load_env_file():
    path = Path(os.getenv("CP_ENV_FILE") or ROOT_DIR / ".env")
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key, value)


_load_env_file()


def _flag(name, default=False):
    v = os.getenv(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _num(name, default, cast=float):
    try:
        return cast(os.getenv(name, default))
    except (TypeError, ValueError):
        return cast(default)


PUBLIC = _flag("CP_PUBLIC")

# Network. PORT is what Render / Railway / Fly / Hugging Face give a container.
HOST = os.getenv("CP_HOST") or ("0.0.0.0" if PUBLIC else "127.0.0.1")
PORT = _num("CP_PORT", os.getenv("PORT") or 8000, int)
# Behind a reverse proxy (nginx, Render, Cloudflare) the client IP comes from X-Forwarded-For.
TRUST_PROXY = _flag("CP_TRUST_PROXY", PUBLIC)
PROXY_HOPS = max(1, _num("CP_PROXY_HOPS", 1, int))  # proxies in front of the app (Azure / a tunnel: 1)

# Access control. In public mode generation needs CP_ACCESS_TOKEN (sent as header X-CP-Token).
ACCESS_TOKEN = os.getenv("CP_ACCESS_TOKEN", "").strip()
ADMIN_TOKEN = os.getenv("CP_ADMIN_TOKEN", "").strip()
REQUIRE_TOKEN = bool(ACCESS_TOKEN) or (PUBLIC and not _flag("CP_OPEN_ACCESS"))

# Abuse limits (per client IP).
RATE_GENERATE_PER_HOUR = _num("CP_RATE_GENERATE_PER_HOUR", 12 if PUBLIC else 1000, int)
RATE_API_PER_MIN = _num("CP_RATE_API_PER_MIN", 120 if PUBLIC else 10000, int)
MAX_QUEUED_JOBS = _num("CP_MAX_QUEUED_JOBS", 6 if PUBLIC else 50, int)
MAX_ACTIVE_JOBS_PER_CLIENT = _num("CP_MAX_JOBS_PER_CLIENT", 1 if PUBLIC else 10, int)
MAX_UPLOAD_MB = _num("CP_MAX_UPLOAD_MB", 8)
MAX_BODY_KB = _num("CP_MAX_BODY_KB", 512, int)

# Free tries on the server's own model key, counted per UTC day. A negative value means unlimited.
# Public mode: 3 per client IP and 50 for everyone together; local mode: unlimited unless set.
# Callers who send the access code (X-CP-Token = CP_ACCESS_TOKEN / CP_ADMIN_TOKEN) are not counted.
FREE_PER_IP_DAY = _num("CP_FREE_GENERATIONS_PER_IP_DAY", 3 if PUBLIC else -1, int)
FREE_PER_DAY = _num("CP_FREE_GENERATIONS_PER_DAY", 50 if PUBLIC else -1, int)

# Bring your own key: visitors may send their own NVIDIA / Google key (header X-CP-LLM-Key) for their own runs.
# Base URLs are fixed per provider (see byok.py); only the model can be chosen, from a strict character set.
BYOK_ENABLED = _flag("CP_BYOK", True)
BYOK_NVIDIA_MODEL = (os.getenv("CP_BYOK_NVIDIA_MODEL") or
                     (os.getenv("CP_LLM_MODEL") if os.getenv("CP_LLM_PROVIDER", "").lower() == "nvidia" else "")
                     or "nvidia/llama-3.3-nemotron-super-49b-v1").strip()
BYOK_GOOGLE_MODEL = (os.getenv("CP_BYOK_GOOGLE_MODEL") or "gemini-3.8-flash").strip()
BYOK_ALLOW_MODEL = _flag("CP_BYOK_ALLOW_MODEL", True)   # honour X-CP-LLM-Model

# Generated files are deleted after this many hours (0 = keep forever).
EXPORT_TTL_HOURS = _num("CP_EXPORT_TTL_HOURS", 24 if PUBLIC else 0)

# Tools that touch the server's own disk / shared data.
ALLOW_SCAN = _flag("CP_ALLOW_SCAN", not PUBLIC)
ALLOW_MISTAKE_WRITES = _flag("CP_ALLOW_MISTAKE_WRITES", not PUBLIC)
SHOW_DOCS = _flag("CP_SHOW_DOCS", not PUBLIC)

CORS_ORIGINS = [o.strip() for o in os.getenv(
    "CP_CORS_ORIGINS",
    "http://localhost:8000,http://127.0.0.1:8000,http://localhost:5173,http://127.0.0.1:5173,"
    "http://localhost:3000,http://127.0.0.1:3000").split(",") if o.strip()]


def problems():
    """Configuration mistakes that would make a public deployment unsafe or broken."""
    out = []
    if PUBLIC and REQUIRE_TOKEN and not ACCESS_TOKEN:
        out.append("CP_PUBLIC=1 but CP_ACCESS_TOKEN is empty: generation is locked for everyone. Set a token, or "
                   "CP_OPEN_ACCESS=1 to let anyone generate (rate limits still apply).")
    if PUBLIC and not REQUIRE_TOKEN and FREE_PER_IP_DAY < 0 and FREE_PER_DAY < 0:
        out.append("Open public access with unlimited free generations: anyone can spend your model key. Set "
                   "CP_FREE_GENERATIONS_PER_IP_DAY / CP_FREE_GENERATIONS_PER_DAY.")
    if ACCESS_TOKEN and len(ACCESS_TOKEN) < 12:
        out.append("CP_ACCESS_TOKEN is shorter than 12 characters; use a long random value.")
    return out
