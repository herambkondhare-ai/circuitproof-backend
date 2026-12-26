# CircuitProof server image: KiCad 9 (symbols, footprints, kicad-cli) + the Python backend.
#   docker build -t circuitproof .
#   docker run -p 8000:8000 --env-file .env -e CP_PUBLIC=1 circuitproof
# Runs on Azure Container Apps (deploy/azure), Render, Railway, Fly.io, Hugging Face Spaces or any Docker host.
FROM kicad/kicad:9.0

USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3-venv python3-pip \
 && rm -rf /var/lib/apt/lists/*

# Fail the build early if this image has no KiCad libraries: CircuitProof cannot draw schematics without them.
RUN test -d /usr/share/kicad/symbols && test -d /usr/share/kicad/footprints

WORKDIR /app
COPY backend/requirements.txt backend/requirements.txt
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r backend/requirements.txt
# LICENS[E]: copied when the file exists, skipped (not an error) when it does not.
COPY run.py README.md DEPLOY.md LICENS[E] ./
COPY backend backend
COPY frontend frontend
COPY examples examples

# No CP_PORT here on purpose: the app listens on CP_PORT, else the platform's PORT, else 8000.
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    CP_PUBLIC=1 \
    CP_HOST=0.0.0.0 \
    CP_SYMBOL_DIR=/usr/share/kicad/symbols \
    CP_FOOTPRINT_DIR=/usr/share/kicad/footprints \
    KICAD_CLI=/usr/bin/kicad-cli

# Build the KiCad symbol index (~21,700 symbols) now, so a fresh container (a cold start on a serverless host)
# loads it in about a second instead of parsing every library. The cache is keyed on the library folder, file
# count and newest mtime, exactly as the server computes it at start, so it is reused at run time.
RUN PYTHONPATH=/app/backend/app python3 -c "\
import os; \
from generator import SymbolLibrary, default_symbol_dirs; \
from symbol_index import SymbolIndex, build_cache; \
path = '/app/backend/data/symbol_index.json'; \
idx = SymbolIndex(SymbolLibrary(default_symbol_dirs([os.getenv('CP_SYMBOL_DIR')])).dirs, path); \
build_cache(idx.dirs, path, idx._stamp()); \
idx.load_or_build(); \
assert idx.ready, idx.error; \
print('symbol index baked:', len(idx.entries), 'symbols')"

RUN useradd --create-home --uid 10001 circuitproof \
 && mkdir -p backend/data backend/exports \
 && chown -R circuitproof:circuitproof /app/backend/data /app/backend/exports
USER 10001

EXPOSE 8000
# Used by Docker / docker compose. Azure Container Apps ignores it and uses its own probes (see DEPLOY.md).
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s \
  CMD python3 -c "import os, urllib.request; p = os.getenv('CP_PORT') or os.getenv('PORT') or '8000'; urllib.request.urlopen('http://127.0.0.1:%s/api/health' % p, timeout=4)"
CMD ["python3", "run.py"]
