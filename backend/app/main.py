"""
CircuitProof API + Web Studio (backend/app/main.py)

Run from the repository root:   python run.py
   or:                          uvicorn backend.app.main:app --reload --port 8000
Studio: http://127.0.0.1:8000     API docs: http://127.0.0.1:8000/docs
"""

import os
import re
import secrets
import sys
import tempfile
import threading
import time
from collections import Counter, OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import settings  # noqa: E402  (loads .env before anything reads the environment)
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile  # noqa: E402
from fastapi import Path as PathParam  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402
from starlette.exceptions import HTTPException as StarletteHTTPException  # noqa: E402

from circuitproof_core import CircuitReferee, summarize  # noqa: E402
from design import DesignError, parse_design  # noqa: E402
from generator import SchematicSynthesizer, SynthesisError  # noqa: E402
from knowledge_store import DEFAULT_DB, KnowledgeStore  # noqa: E402
from byok import REFUND_STATUS, free_quota, provider_label, providers_info, scrub, user_llm  # noqa: E402
from llm_client import LLMAuthError, LLMClient, LLMError, redact_secrets  # noqa: E402
from load_components import seed  # noqa: E402
from planner import GEN_BUDGET_S, DesignPlanner, PlanningError, PlanningTimeout  # noqa: E402
from report_exporter import ReportExporter  # noqa: E402
from scan_project import KiCadCliError, find_kicad_cli, run_erc, scan_directory, scan_schematic  # noqa: E402
from symbol_index import SymbolIndex  # noqa: E402
from timing import set_stage, timed, watching  # noqa: E402
from ui_compat import design_input_from_ui, explanation, ui_components, ui_findings, ui_nets  # noqa: E402
from pcb import PCBError  # noqa: E402
from pcb_service import make_board, netlist_from_design, netlist_from_schematic  # noqa: E402
from security import (api_limiter, client_ip, generate_limiter, holds_token, read_upload,  # noqa: E402
                      require_admin, require_token, start_janitor, RateLimiter)

VERSION = "2.1.0"
BACKEND_DIR = APP_DIR.parent
ROOT_DIR = BACKEND_DIR.parent
FRONTEND_DIR = ROOT_DIR / "frontend"
PUBLIC_DIR = FRONTEND_DIR / "public"
DEMO_DIR = BACKEND_DIR / "demo"
EXPORTS_DIR = Path(os.getenv("CP_OUTPUT_DIR") or BACKEND_DIR / "exports")
SCAN_ROOT = Path(os.getenv("CP_SCAN_ROOT") or ROOT_DIR).resolve()
EXPORTS_DIR.mkdir(parents=True, exist_ok=True)

# ------------------------------------------------------------------ engines
store = KnowledgeStore(os.getenv("CP_DB") or DEFAULT_DB)
referee = CircuitReferee(store)
reporter = ReportExporter(str(EXPORTS_DIR))
llm = LLMClient()
if not llm.thinking_off:
    print(f"[CircuitProof] CP_LLM_THINKING is on: reasoning replies can take minutes, so calls may hit the "
          f"{llm.timeout:.0f}s per-call cap (CP_LLM_TIMEOUT) or the {GEN_BUDGET_S:.0f}s generation budget "
          f"(CP_GEN_BUDGET_S). Unset CP_LLM_THINKING for fast generation.")
try:
    synth = SchematicSynthesizer(str(EXPORTS_DIR), symbol_dirs=[os.getenv("CP_SYMBOL_DIR")])
    synth_error = None
except SynthesisError as e:
    synth, synth_error = None, str(e)
symbol_index = SymbolIndex(synth.lib.dirs if synth else [], str(BACKEND_DIR / "data" / "symbol_index.json"))
if synth:
    symbol_index.build_in_background()   # first run takes a little while; later starts load the cache


def erc_check(design):
    """Draw the design to a scratch schematic and run KiCad's ERC on it, so the planner can send real ERC
    errors back to the model. Returns None when kicad-cli is not installed."""
    if not kicad_cli_available():
        return None
    with tempfile.TemporaryDirectory() as tmp:
        try:
            path, _ = synth.synthesize(os.path.join(tmp, "erc_check.kicad_sch"), *design.generator_inputs(),
                                       open_single_pin_nets=True)  # drawn exactly like the delivered schematic
        except SynthesisError as e:
            return [f"[kicad-erc] the schematic could not be drawn: {e}"]
        erc = run_erc(path)
    if erc is None:
        return None
    return [f"[kicad-erc] {i['description']}: {'; '.join(i.get('pins') or [])}"
            for i in erc["items"] if i["severity"] == "error"]


planner = DesignPlanner(llm, store, synth, referee, index=symbol_index, erc_check=erc_check) if synth else None


def planner_for(client):
    """The shared planner for the server's key; a fresh planner (own state and plan cache) for a visitor's key,
    so their client is used for exactly that run and never reaches the shared objects."""
    if client is llm:
        return planner
    return DesignPlanner(client, store, synth, referee, index=symbol_index, erc_check=erc_check)

# First run seeds the knowledge store; later runs only add seed parts that are new (never overwrite edits).
seed(store, synth.lib if synth else None, quiet=True, only_missing=store.count_parts() > 0)

app = FastAPI(title="CircuitProof", version=VERSION,
              description="Compiler and linter for hardware schematics: Nemotron proposes, a deterministic referee "
                          "verifies, and the board is placed and routed automatically.",
              docs_url="/docs" if settings.SHOW_DOCS else None, redoc_url=None,
              openapi_url="/openapi.json" if settings.SHOW_DOCS else None)
app.add_middleware(CORSMiddleware, allow_origins=settings.CORS_ORIGINS, allow_methods=["GET", "POST"],
                   allow_headers=["Content-Type", "X-CP-Token", "X-CP-Admin", "X-CP-LLM-Key",
                                  "X-CP-LLM-Provider", "X-CP-LLM-Model"])

pcb_limiter = RateLimiter(int(os.getenv("CP_RATE_PCB_PER_HOUR", 30 if settings.PUBLIC else 1000)), 3600)
UPLOAD_PATHS = ("/api/audit", "/api/pcb/from-schematic")
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; connect-src 'self'; font-src 'self' data:; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'self'")


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/"):
        try:
            api_limiter.check(client_ip(request))
        except HTTPException as e:
            return JSONResponse({"detail": e.detail}, status_code=429, headers=e.headers)
        size = request.headers.get("content-length")
        limit = (settings.MAX_UPLOAD_MB * 1024 * 1024 + 65536) if path in UPLOAD_PATHS else settings.MAX_BODY_KB * 1024
        if size and size.isdigit() and int(size) > limit:
            return JSONResponse({"detail": "Request body too large"}, status_code=413)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if not path.startswith("/api/files/"):
        response.headers.setdefault("Content-Security-Policy", CSP)
    if settings.PUBLIC and request.url.scheme == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


def public_error(text):
    """In public mode, keep provider URLs, paths and keys out of error messages."""
    text = redact_secrets(text)  # key-shaped strings are removed in every mode
    if not settings.PUBLIC:
        return text
    text = re.sub(r"https?://\S+", "<provider>", text)
    text = re.sub(r"[A-Za-z]:\\\S+|/(?:home|usr|opt|app|srv|var|tmp)/\S+", "<path>", text)
    return text[:600]


start_janitor(EXPORTS_DIR, settings.EXPORT_TTL_HOURS)
for _p in settings.problems():
    print(f"[CircuitProof] WARNING: {_p}")


def safe_name(name):
    return re.sub(r"[^A-Za-z0-9_-]", "_", name or "").strip("_")[:60] or "design"


def unique_name(name):
    """Every run writes its own files: users never overwrite (or guess) each other's downloads."""
    return f"{safe_name(name)[:48]}_{secrets.token_hex(4)}"


def export_path(filename):
    path = EXPORTS_DIR / os.path.basename(filename)
    if path.name.startswith(".") or not path.is_file():
        raise HTTPException(404, f"File '{os.path.basename(filename)}' not found")
    return path


def read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


# ------------------------------------------------------------------ models
class PcbOptions(BaseModel):
    track: Optional[float] = None
    clearance: Optional[float] = None
    power_track: Optional[float] = None
    via_size: Optional[float] = None
    via_drill: Optional[float] = None
    mounting_holes: Optional[bool] = None
    route_time_s: Optional[float] = None
    hole_size: Optional[str] = Field(None, pattern=r"^(M2|M3|none)$",
                                     description="mounting holes: M3 (default), M2, or none")
    layers: Optional[str] = Field(None, pattern=r"^(auto|1|2|4|top)$",
                                  description="auto (simplest that routes cleanly), 1, 2, 4, or top (2 layers, "
                                              "every track on top)")


class PromptGenRequest(BaseModel):
    user_prompt: str = Field(min_length=3, max_length=2000,
                             examples=["Minimal STM32F103C8 board on +3V3 with decoupling and a status LED on PC13"])
    project_name: str = Field("circuitproof_design", max_length=80)
    max_repair_rounds: int = Field(3, ge=0, le=6)
    make_pcb: bool = False
    pcb_options: Optional[PcbOptions] = None


class VerifyRequest(BaseModel):
    components: List[Dict[str, Any]] = Field(max_length=400)
    nets: Optional[List[Dict[str, Any]]] = Field(None, max_length=1000)


class DesignAuditRequest(BaseModel):
    project_name: str = Field("design", max_length=80)
    design: Dict[str, Any]


class PcbRequest(BaseModel):
    project_name: str = Field("circuitproof_board", max_length=80)
    design: Dict[str, Any]
    options: Optional[PcbOptions] = None


class ScanRequest(BaseModel):
    directory: Optional[str] = Field(".", max_length=500)


class MistakeLogRequest(BaseModel):
    violation_text: str = Field(min_length=3, max_length=500)
    fix_text: str = Field("", max_length=1000)


class AnalyticsEvent(BaseModel):
    event_name: str = Field(max_length=64)
    properties: Optional[Dict[str, Any]] = None


# ------------------------------------------------------------------ core API
def kicad_cli_available():
    try:
        find_kicad_cli()
        return True
    except KiCadCliError:
        return False


def free_status(request: Request):
    """Free tries left today on the server's key for this caller (None = unlimited)."""
    status = free_quota.status(client_ip(request))
    if holds_token(request) or not status["limited"]:
        status.update(limited=False, remaining=None, resets_in_s=None)
    status["server_key"] = not llm.config_problems()
    if not status["server_key"] and status["limited"]:
        status["remaining"] = 0
    return status


@app.get("/api/quota")
def quota(request: Request):
    """What this caller can run: free tries left today, and which providers a personal key may be for."""
    return {"free": free_status(request),
            "byok": {"enabled": settings.BYOK_ENABLED, "providers": providers_info(),
                     "headers": ["X-CP-LLM-Key", "X-CP-LLM-Provider", "X-CP-LLM-Model"]},
            "access": {"token_required": settings.REQUIRE_TOKEN}}


@app.get("/healthz", include_in_schema=False)
async def healthz():
    """Liveness probe for the hosting platform. async: answered on the event loop, never queued behind design work
    in the thread pool, and touches nothing (no database, no files) so it stays fast on a tiny, busy CPU."""
    return {"ok": True}


def _background_priority():
    """Lower this worker thread's CPU priority (Linux nice +10), so health checks and progress polls stay quick while
    a design is being generated on a small host. Best effort: no-op where unsupported."""
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
    except (AttributeError, OSError):
        pass


@app.get("/api/health")
def health(request: Request):
    info = llm.info()
    if settings.PUBLIC:
        info = {k: v for k, v in info.items() if k not in ("base_url",)}
    return {
        "status": "online", "service": "CircuitProof", "version": VERSION,
        "llm": info,
        "access": {"public": settings.PUBLIC, "token_required": settings.REQUIRE_TOKEN},
        "free": free_status(request),
        "byok": {"enabled": settings.BYOK_ENABLED, "providers": providers_info()},
        "features": {"pcb": True, "scan": settings.ALLOW_SCAN, "mistake_writes": settings.ALLOW_MISTAKE_WRITES,
                     "docs": settings.SHOW_DOCS},
        "symbols_ready": synth is not None, "symbols_error": public_error(synth_error) if synth_error else None,
        "symbol_index": symbol_index.info(),
        "kicad_cli": kicad_cli_available(),
        "generation": {"busy": generation_lock.locked(), "budget_s": GEN_BUDGET_S,
                       "queued": sum(1 for j in JOBS.values() if j["status"] in ("queued", "running"))},
        "stats": {"total_components": store.count_parts(), "planner_catalog": len(store.catalog())},
        "memory_mb": _memory_mb(),
    }


def _memory_mb():
    """Resident memory of this server process in MB (Linux), or None. Shows how close a small host is to its limit."""
    try:
        with open("/proc/self/status", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024)
    except (OSError, ValueError, IndexError):
        pass
    return None


class Admission:
    """Who pays for one generation: the visitor's own key (user), or the server's key, counted as a free try
    (ticket) unless the caller holds the access code or free tries are unlimited."""

    def __init__(self, request: Request):
        require_token(request)
        self.ip = client_ip(request)
        self.user = user_llm(request)          # 400 on a malformed key / unknown provider / custom endpoint
        self.counted = self.user is None and free_quota.limited and not holds_token(request)
        self.ticket = None
        if self.counted:
            if llm.config_problems():
                raise HTTPException(402, {"code": "server_key_missing",
                                          "message": "This server has no shared AI key. Add your own free API key "
                                                     "(NVIDIA or Google Gemini) under 'AI key' to generate designs."})
            free_quota.check(self.ip)          # refuse early, without using a try

    def charge(self):
        """Rate limit (both kinds of run), then use a free try (server-key runs only)."""
        generate_limiter.check(self.ip)
        if self.counted:
            self.ticket = free_quota.take(self.ip)

    def client(self):
        return self.user.client() if self.user else llm

    @property
    def secret(self):
        return self.user.key if self.user else None


def finish_generation(adm, req, client, locked):
    """Runs one generation for an admitted caller: refunds the free try when the server side failed, and keeps
    the visitor's key out of everything returned. Raises HTTPException like run_generation."""
    try:
        result = run_generation(req, client) if locked else _run_generation(req, client)
    except HTTPException as e:
        if e.status_code in REFUND_STATUS:
            free_quota.refund(adm.ticket)
        if adm.user:
            raise HTTPException(e.status_code, scrub(e.detail, adm.secret), headers=e.headers) from None
        raise
    except BaseException:
        free_quota.refund(adm.ticket)
        raise
    return scrub(result, adm.secret) if adm.user else result


@app.post("/api/generate-from-prompt")
def generate_from_prompt(req: PromptGenRequest, request: Request):
    adm = Admission(request)
    adm.charge()
    return finish_generation(adm, req, adm.client(), locked=True)


# The planner and synthesizer keep per-request state on themselves, so generations run one at a time.
generation_lock = threading.Lock()


def run_generation(req: PromptGenRequest, client=None):
    """The whole prompt -> schematic pipeline. Raises HTTPException on failure."""
    with generation_lock, timed("generation total"):
        return _run_generation(req, client)


def _run_generation(req: PromptGenRequest, client=None):
    """client: the LLMClient for this run (default: the server's). A visitor's client gets its own planner."""
    client = client or llm
    if planner is None:
        raise HTTPException(503, f"KiCad symbol libraries not available: {public_error(synth_error)}")
    name = unique_name(req.project_name)
    try:
        with timed("planner total"):
            plan = planner_for(client).run(req.user_prompt, req.max_repair_rounds)
    except LLMAuthError as e:
        if client.user_key:
            label = provider_label(client.provider)
            raise HTTPException(400, {"code": "user_key_rejected",
                                      "message": f"Your {label} key was rejected by {label} (wrong or expired key, "
                                                 f"or no access to model '{client.model}'). Check it under "
                                                 "'AI key', or remove it to use the free tries."}) from None
        raise HTTPException(502, f"Nemotron request failed: {public_error(client.redact(e))}")
    except LLMError as e:
        what = f"Your {provider_label(client.provider)} model" if client.user_key else "Nemotron"
        raise HTTPException(502, f"{what} request failed: {public_error(client.redact(e))}")
    except PlanningTimeout as e:
        raise HTTPException(504, {"message": str(e), "history": e.history})
    except PlanningError as e:
        raise HTTPException(422, {"message": str(e), "history": e.history})

    set_stage("writing schematic")
    try:
        with timed("synthesis"):
            sch_path, warnings = synth.synthesize(f"{name}.kicad_sch", *plan.design.generator_inputs(),
                                                  open_single_pin_nets=True)
    except SynthesisError as e:
        raise HTTPException(422, {"message": f"Schematic synthesis failed: {e}", "history": plan.history})

    with timed("referee (final)"):
        findings = referee.audit(plan.design, unconnected_pins=synth.last_unconnected, extra_warnings=warnings,
                                 symbol_pins=synth.symbol_pins(plan.design.generator_inputs()[0]),
                                 prompt=req.user_prompt)
    with timed("kicad-cli ERC"):
        erc = run_erc(sch_path)
    with timed("report"):
        report_path = reporter.generate(name, findings, kind="generation", design=plan.design, history=plan.history,
                                        erc=erc, engine=client.info(), files=[os.path.basename(sch_path)])
    pcb = None
    if req.make_pcb:
        set_stage("laying out PCB")
        try:
            with timed("pcb"):
                pcb = run_pcb(netlist_from_design(plan.design, synth.lib), name, req.pcb_options)
        except (PCBError, SynthesisError) as e:
            pcb = {"status": "error", "error": public_error(e)}
        except Exception as e:  # the schematic is still worth returning when the board fails
            print(f"[pcb] {name} crashed: {e!r}")
            pcb = {"status": "error", "error": "PCB layout failed unexpectedly; the schematic is fine."}
    return {
        "pcb": pcb,
        "status": ("verified" if plan.passed and summarize(findings)["verdict"] != "FAIL"
                   and not (erc or {}).get("errors") else "needs_review"),
        "summary": summarize(findings),
        "prompt_processed": req.user_prompt,
        "components": ui_components(plan.design, store),
        "nets": ui_nets(plan.design),
        "design": plan.design.to_dict(),
        "findings": ui_findings(findings),
        "repair_history": plan.history,
        "block_plan": plan.blocks,
        "library_candidates": [{"lib_id": c["lib_id"], "block": c["block"], "desc": c["desc"]} for c in plan.candidates],
        "explanation": explanation(plan.history, plan.passed, client.info(), plan.blocks),
        "kicad_erc": erc,
        "generated_file": os.path.basename(sch_path),
        "generated_report": os.path.basename(report_path),
        "schematic_content": read_text(sch_path),
        "report_content": read_text(report_path),
    }


# ------------------------------------------------------------------ generation jobs (poll instead of one long request)
JOBS = OrderedDict()   # job_id -> job dict, in memory only
JOBS_LOCK = threading.Lock()
MAX_JOBS = 50


def _job_view(job):
    end = job["finished"] or time.time()
    view = {"job_id": job["id"], "status": job["status"], "stage": job["stage"],
            "elapsed_s": round(end - job["created"], 1), "prompt": job["prompt"]}
    if job["status"] == "done":
        view["result"] = job["result"]
    if job["status"] == "error":
        view["error"] = job["error"]
    return view


def _run_job(job, req, adm, client):
    """adm/client: the caller's Admission and the LLMClient for this job only (never stored on the job)."""
    def on_stage(stage):
        job["stage"] = stage

    _background_priority()   # this thread exists only for this job, so the lower priority dies with it
    try:
        with watching(on_stage):
            # Waiting here means another generation is running: the job stays "queued" until it gets its turn.
            with generation_lock:
                job["status"], job["stage"] = "running", "starting"
                with timed("generation total"):
                    result = finish_generation(adm, req, client, locked=False)
        job["result"], job["status"], job["stage"] = result, "done", "done"
    except HTTPException as e:
        job["error"], job["status"] = {"status_code": e.status_code, "detail": e.detail}, "error"
    except Exception as e:  # keep the error visible to the poller instead of losing it in the thread
        print(f"[jobs] {job['id']} crashed: {redact_secrets(repr(e), adm.secret)}")
        detail = ("Internal error (see server log)" if settings.PUBLIC
                  else f"Internal error: {redact_secrets(e, adm.secret)}")
        job["error"], job["status"] = {"status_code": 500, "detail": detail}, "error"
    finally:
        job["finished"] = time.time()


@app.post("/api/generate-jobs", status_code=202)
def start_generate_job(req: PromptGenRequest, request: Request):
    """Start a generation in the background. Poll GET /api/generate-jobs/{job_id} for stage and result."""
    if planner is None:
        raise HTTPException(503, f"KiCad symbol libraries not available: {public_error(synth_error)}")
    adm = Admission(request)
    ip = adm.ip
    with JOBS_LOCK:
        open_jobs = [j for j in JOBS.values() if j["status"] in ("queued", "running")]
        if len(open_jobs) >= settings.MAX_QUEUED_JOBS:
            raise HTTPException(503, "The server is busy with other designs. Try again in a few minutes.",
                                headers={"Retry-After": "60"})
        if sum(1 for j in open_jobs if j["client"] == ip) >= settings.MAX_ACTIVE_JOBS_PER_CLIENT:
            raise HTTPException(429, "You already have a design in progress; wait for it to finish.")
    adm.charge()
    job = {"id": secrets.token_urlsafe(16), "status": "queued", "stage": "queued", "prompt": req.user_prompt,
           "created": time.time(), "finished": None, "result": None, "error": None, "client": ip}
    with JOBS_LOCK:
        JOBS[job["id"]] = job
        finished = [k for k, j in JOBS.items() if j["finished"]]
        for k in finished[:max(0, len(JOBS) - MAX_JOBS)]:
            JOBS.pop(k)
    threading.Thread(target=_run_job, args=(job, req, adm, adm.client()), daemon=True, name=f"job-{job['id']}").start()
    return _job_view(job)


@app.get("/api/generate-jobs/{job_id}")
def generate_job_status(job_id: str = PathParam(..., max_length=64)):
    """status: queued | running | done | error. 'result' (done) is the same JSON as /api/generate-from-prompt;
    'error' (error) has the status_code and detail that endpoint would have returned."""
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "Unknown job id (jobs are kept in memory and reset when the server restarts)")
    return _job_view(job)


def known_symbol_pins(design):
    """KiCad symbol pins for every part whose symbol is installed (lets the referee see unconnected pins)."""
    if synth is None:
        return {}
    out = {}
    for c in design.components:
        try:
            if c.lib_id and synth.lib.has(c.lib_id):
                out[c.reference] = synth.lib.get(c.lib_id)["pins"]
        except Exception:
            pass
    return out


@app.post("/api/verify")
def verify(req: VerifyRequest):
    """Re-run the referee on the design currently shown in the studio."""
    try:
        design = parse_design(design_input_from_ui(req.components, req.nets))
    except DesignError as e:
        raise HTTPException(422, {"message": "Invalid design", "errors": e.errors[:50]})
    findings = referee.audit(design, log_mistakes=settings.ALLOW_MISTAKE_WRITES,
                             symbol_pins=known_symbol_pins(design))
    return {"status": "success", "summary": summarize(findings), "findings": ui_findings(findings)}


@app.post("/api/audit-design")
def audit_design(req: DesignAuditRequest):
    try:
        design = parse_design(req.design)
    except DesignError as e:
        raise HTTPException(422, {"message": "Invalid design", "errors": e.errors[:50]})
    name = unique_name(req.project_name)
    findings = referee.audit(design, log_mistakes=settings.ALLOW_MISTAKE_WRITES,
                             symbol_pins=known_symbol_pins(design))
    report_path = reporter.generate(name, findings, kind="audit", design=design)
    return {"summary": summarize(findings), "findings": ui_findings(findings),
            "components": ui_components(design, store), "nets": ui_nets(design),
            "generated_report": os.path.basename(report_path), "report_content": read_text(report_path)}


async def save_schematic_upload(file, tmp):
    if not (file.filename or "").lower().endswith(".kicad_sch"):
        raise HTTPException(400, "Upload a .kicad_sch file")
    data = await read_upload(file)
    if not data.lstrip().startswith(b"(kicad_sch"):
        raise HTTPException(400, "That file is not a KiCad schematic")
    name = unique_name(os.path.splitext(os.path.basename(file.filename))[0])
    path = os.path.join(tmp, f"{name}.kicad_sch")
    with open(path, "wb") as fh:
        fh.write(data)
    return name, path


@app.post("/api/audit")
async def audit_schematic(request: Request, file: UploadFile = File(...)):
    pcb_limiter.check(client_ip(request))
    with tempfile.TemporaryDirectory() as tmp:
        name, path = await save_schematic_upload(file, tmp)
        try:
            design = scan_schematic(path, store if settings.ALLOW_MISTAKE_WRITES else None, name)
        except KiCadCliError as e:
            raise HTTPException(503, public_error(e))
        erc = run_erc(path)
    findings = referee.audit(design, log_mistakes=settings.ALLOW_MISTAKE_WRITES,
                             symbol_pins=known_symbol_pins(design))
    report_path = reporter.generate(name, findings, kind="audit", design=design, erc=erc)
    return {"summary": summarize(findings), "findings": ui_findings(findings),
            "components": ui_components(design, store), "nets": ui_nets(design), "kicad_erc": erc,
            "generated_report": os.path.basename(report_path), "report_content": read_text(report_path)}


@app.get("/api/symbols/search")
def symbol_search(q: str = Query(..., min_length=2), limit: int = Query(10, ge=1, le=50)):
    """Search every installed KiCad symbol by name, description and keywords."""
    if not symbol_index.ready:
        raise HTTPException(503, "KiCad symbol index is still building; try again in a minute.")
    return {"query": q, "results": symbol_index.search(q, k=limit)}


# ------------------------------------------------------------------ knowledge store views
@app.get("/api/parts")
def parts_catalog():
    return store.catalog()


@app.get("/api/components")
def components(search: str = "", category: str = "",
               limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    return store.list_parts(search=search, category=category, limit=limit, offset=offset)


@app.get("/api/components/categories")
def component_categories():
    return {"categories": store.categories()}


@app.get("/api/components/{component_id}")
def component_detail(component_id: str):
    part = store.get_part(component_id)
    if not part:
        raise HTTPException(404, "Component not found")
    return {"component_id": part["part_id"], **part}


@app.get("/api/recipes")
def recipes():
    """Reference designs that pass the referee (from backend/demo)."""
    import json
    out = []
    for i, path in enumerate(sorted(DEMO_DIR.glob("good_*.json")), 1):
        data = json.loads(read_text(path))
        out.append({"recipe_id": i, "interface_type": "I2C" if "i2c" in path.stem else "Reference",
                    "design_summary": data.get("project_name", path.stem), "circuit": data["design"]})
    return {"recipes": out}


@app.get("/api/mistakes")
def mistakes():
    return {"mistakes": store.list_mistakes()}


@app.post("/api/mistakes")
def log_mistake(req: MistakeLogRequest, request: Request):
    if not settings.ALLOW_MISTAKE_WRITES:
        require_admin(request)   # shared data: on a public server only the admin may write it
    store.log_mistake(req.violation_text.strip(), req.fix_text.strip())
    return {"status": "success"}


@app.post("/api/scan-directory")
def scan_dir(req: ScanRequest, request: Request):
    """Catalog KiCad schematics, restricted to folders inside CP_SCAN_ROOT (the repo by default)."""
    if not settings.ALLOW_SCAN:
        require_admin(request)   # reads the server's own disk: off for the public
    target = (SCAN_ROOT / (req.directory or ".")).resolve()
    if target != SCAN_ROOT and SCAN_ROOT not in target.parents:
        raise HTTPException(403, public_error(f"Only folders inside {SCAN_ROOT} can be scanned "
                                             "(set CP_SCAN_ROOT to change)."))
    if not target.is_dir():
        raise HTTPException(404, f"Directory '{req.directory}' does not exist.")
    results = scan_directory(target, store)
    files = [{"path": str(p.relative_to(target)), "components_extracted": len(d.components) if d else 0,
              "error": err} for p, d, err in results]
    return {"status": "success", "scanned_directory": public_error(str(target)), "schematic_files_found": len(files),
            "total_components_cataloged": sum(f["components_extracted"] for f in files), "files": files}


# ------------------------------------------------------------------ PCB layout
def run_pcb(netlist, name, options=None):
    opts = options.model_dump(exclude_none=True) if hasattr(options, "model_dump") else dict(options or {})
    if settings.PUBLIC:  # routing time is CPU time on a shared server; "auto" layers may try up to 3 layouts
        cap = 12 if str(opts.get("layers", "auto")) == "auto" else 25
        opts["route_time_s"] = min(float(opts.get("route_time_s") or cap), cap)
    cli = None
    if kicad_cli_available():
        cli = find_kicad_cli()
    res = make_board(netlist, name, str(EXPORTS_DIR), opts, cli)
    res["report_content"] = read_text(EXPORTS_DIR / res["files"]["report"])
    return res


@app.post("/api/pcb")
def pcb_from_design(req: PcbRequest, request: Request):
    """Place and route a board for a design (the 'design' object a generation returns, or your own)."""
    pcb_limiter.check(client_ip(request))
    if synth is None:
        raise HTTPException(503, f"KiCad symbol libraries not available: {public_error(synth_error)}")
    try:
        design = parse_design(req.design)
    except DesignError as e:
        raise HTTPException(422, {"message": "Invalid design", "errors": e.errors[:50]})
    if len(design.components) > 150:
        raise HTTPException(422, "Too many components for automatic layout (limit 150)")
    try:
        return run_pcb(netlist_from_design(design, synth.lib), unique_name(req.project_name), req.options)
    except (PCBError, SynthesisError) as e:
        raise HTTPException(422, public_error(e))


@app.post("/api/pcb/from-schematic")
async def pcb_from_schematic(request: Request, file: UploadFile = File(...), options: str = Form("{}")):
    """Upload a .kicad_sch (any CircuitProof output, or a single-sheet KiCad schematic) and get a routed board."""
    import json
    pcb_limiter.check(client_ip(request))
    try:
        opts = PcbOptions(**json.loads(options or "{}"))
    except (ValueError, TypeError):
        raise HTTPException(422, "options must be a JSON object")
    with tempfile.TemporaryDirectory() as tmp:
        name, path = await save_schematic_upload(file, tmp)
        try:
            netlist = netlist_from_schematic(path)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(422, f"Could not read the schematic: {public_error(e)}")
    if not netlist["parts"]:
        raise HTTPException(422, "No placeable parts found in that schematic")
    if len(netlist["parts"]) > 150:
        raise HTTPException(422, "Too many components for automatic layout (limit 150)")
    try:
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(run_pcb, netlist, name, opts)
    except PCBError as e:
        raise HTTPException(422, public_error(e))


# ------------------------------------------------------------------ files
DOWNLOAD_TYPES = {".kicad_sch": "application/octet-stream", ".kicad_pcb": "application/octet-stream",
                  ".md": "text/markdown; charset=utf-8", ".zip": "application/zip", ".svg": "image/svg+xml"}


@app.get("/api/files/{filename}")
def get_file(filename: str = PathParam(..., max_length=120)):
    path = export_path(filename)
    media = DOWNLOAD_TYPES.get(path.suffix.lower())
    if media is None:
        raise HTTPException(404, "File not found")
    resp = FileResponse(path, filename=path.name, media_type=media)
    resp.headers["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'unsafe-inline'"
    return resp


@app.get("/api/schematic/{filename}")
def get_schematic(filename: str, download: bool = False):
    path = export_path(filename)
    if download:
        return FileResponse(path, filename=path.name, media_type="application/octet-stream")
    return PlainTextResponse(read_text(path))


@app.get("/api/report/{filename}")
def get_report(filename: str, download: bool = False):
    path = export_path(filename)
    if download:
        return FileResponse(path, filename=path.name, media_type="text/markdown")
    return PlainTextResponse(read_text(path))


# ------------------------------------------------------------------ local usage counters (in memory only)
USAGE = Counter()


@app.post("/api/analytics")
def record_event(ev: AnalyticsEvent):
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", ev.event_name)[:64]
    if name in USAGE or len(USAGE) < 200:   # a fixed vocabulary; random names cannot grow memory
        USAGE[name] += 1
    return {"status": "ok"}


@app.get("/api/analytics")
def usage_summary():
    return {"total_events": sum(USAGE.values()), "breakdown": dict(USAGE)}


# ------------------------------------------------------------------ static site
PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{title} | CircuitProof</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg"><style>
body{{background:#080B12;color:#F2F6FF;font:14px/1.6 system-ui,sans-serif;max-width:800px;margin:40px auto;padding:0 20px}}
h1,h2{{color:#31D8F5}} a{{color:#3984FF}} .box{{background:#121A2B;border:1px solid #26344A;border-radius:8px;padding:20px;margin-top:20px}}
</style></head><body><a href="/">← Back to CircuitProof Studio</a><h1>{title}</h1><div class="box">{body}</div></body></html>"""


@app.get("/privacy", response_class=HTMLResponse)
def privacy():
    where = ("on this computer (local model)" if llm.info().get("runs_locally")
             else f"to the configured model provider ({llm.provider}) over the internet")
    return PAGE.format(title="Privacy", body=f"""
<h2>What leaves your machine</h2><p>Design prompts are sent {where} to generate a design.
Schematic auditing, the rule referee, the knowledge store and generated files all stay on this machine.</p>
<h2>Your own AI key</h2><p>If you add your own NVIDIA or Google Gemini key in the studio, your browser keeps it
and sends it with your design requests only. The server uses it for that one design, then forgets it: it is
never written to disk, logged or sent anywhere except to the provider you chose.</p>
<h2>Stored data</h2><p>Parts, mistakes and scanned-part statistics are kept in a local SQLite file.
Generated schematics and reports are written to <code>backend/exports/</code>.</p>
<h2>Usage counters</h2><p>The studio counts button events in server memory only. Nothing is written to disk
or sent anywhere, and the counts reset when the server restarts.</p>""")


@app.get("/terms", response_class=HTMLResponse)
def terms():
    return PAGE.format(title="Terms", body="""
<h2>Engineering disclaimer</h2><p>CircuitProof is a hackathon prototype. Its rule checks cover a limited set of
electrical rules, and seed component data is marked as unverified until checked against datasheets.
Review every schematic and the official datasheets before building hardware.</p>
<h2>Your designs</h2><p>Schematics and reports you generate are yours.</p>""")


@app.get("/contact", response_class=HTMLResponse)
def contact():
    return PAGE.format(title="Project & Contact", body="""
<p>CircuitProof is a student hackathon project.</p>
<p>Source code: <a href="https://github.com/Lokesh-Tech09/Nvidia">github.com/Lokesh-Tech09/Nvidia</a></p>
<p>Questions and bug reports: open an issue on the repository.</p>""")


def _public(name, media):
    path = PUBLIC_DIR / name
    if path.is_file():
        return FileResponse(path, media_type=media)
    raise HTTPException(404, f"{name} not found")


@app.get("/favicon.svg")
def favicon_svg():
    return _public("favicon.svg", "image/svg+xml")


@app.get("/favicon.ico")
def favicon_ico():
    path = PUBLIC_DIR / "favicon.svg"
    return FileResponse(path, media_type="image/svg+xml") if path.is_file() else Response(status_code=204)


@app.get("/og-image.jpg")
def og_image():
    return _public("og-image.jpg", "image/jpeg")


@app.get("/robots.txt")
def robots():
    return _public("robots.txt", "text/plain")


@app.get("/sitemap.xml")
def sitemap():
    return _public("sitemap.xml", "application/xml")


@app.get("/", response_class=HTMLResponse)
def studio():
    index = FRONTEND_DIR / "index.html"
    if not index.is_file():
        return HTMLResponse("<h1>CircuitProof API is running</h1><p>frontend/index.html not found. "
                            "API docs: <a href='/docs'>/docs</a></p>")
    return HTMLResponse(read_text(index))


NOT_FOUND = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>404 | CircuitProof</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg"><style>
body{background:#080B12;color:#F2F6FF;font:14px/1.5 system-ui,sans-serif;display:grid;place-items:center;height:100vh;margin:0}
.c{text-align:center;background:#121A2B;border:1px solid #26344A;border-radius:12px;padding:40px;max-width:440px}
.n{font:700 64px ui-monospace,monospace;color:#31D8F5;margin:0} a{color:#3984FF}
</style></head><body><div class="c"><p class="n">404</p><h2>Open circuit</h2>
<p>This page does not exist.</p><a href="/">Return to the studio →</a></div></body></html>"""


@app.exception_handler(StarletteHTTPException)
async def http_errors(request: Request, exc: StarletteHTTPException):
    # API callers always get JSON; browsers get a branded page only for unknown pages.
    if exc.status_code == 404 and not request.url.path.startswith("/api/"):
        return HTMLResponse(NOT_FOUND, status_code=404)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend.app.main:app", host="127.0.0.1", port=8000, reload=False)
