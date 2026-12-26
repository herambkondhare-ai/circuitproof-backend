"""
CircuitProof launcher (run.py)

Starts the FastAPI backend, which also serves the Web Studio.
  local  (default):   http://127.0.0.1:8000, only this computer can reach it
  public (CP_PUBLIC=1): listens on 0.0.0.0, access code + rate limits on; see DEPLOY.md
Settings come from environment variables or a .env file next to this script (see .env.example).
"""

import sys
from pathlib import Path

import uvicorn

ROOT_DIR = Path(__file__).resolve().parent
for p in (ROOT_DIR, ROOT_DIR / "backend" / "app"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import settings  # noqa: E402  (reads .env)

if __name__ == "__main__":
    shown = "127.0.0.1" if settings.HOST in ("0.0.0.0", "::") else settings.HOST
    print("=" * 64)
    print("  CircuitProof", "(PUBLIC mode)" if settings.PUBLIC else "(local mode)")
    print(f"  Studio:   http://{shown}:{settings.PORT}")
    if settings.SHOW_DOCS:
        print(f"  API docs: http://{shown}:{settings.PORT}/docs")
    print(f"  Health:   http://{shown}:{settings.PORT}/api/health")
    if settings.HOST in ("0.0.0.0", "::"):
        print(f"  Listening on every network interface (port {settings.PORT}).")
    if settings.REQUIRE_TOKEN:
        print("  Generation needs the access code in CP_ACCESS_TOKEN.")
    for problem in settings.problems():
        print("  WARNING:", problem)
    print("=" * 64)
    uvicorn.run("backend.app.main:app", host=settings.HOST, port=settings.PORT, reload=False,
                proxy_headers=settings.TRUST_PROXY,
                forwarded_allow_ips="*" if settings.TRUST_PROXY else "127.0.0.1",
                server_header=False, timeout_keep_alive=30)
