"""
Model test bench (backend/eval/run_eval.py)

Runs the fixed test prompts (prompts.json) through one or more models and scores each design, so a model
is chosen by numbers, not reputation. Needs the same setup as the server (KiCad installed, Python packages).

    python backend/eval/run_eval.py --dry-run                # prove the harness works: fake model, no network
    python backend/eval/run_eval.py --prompts 01_stm32_led 08_ldo_only --repeat 1    # smoke test
    python backend/eval/run_eval.py                          # every model in models.json, every prompt
    python backend/eval/run_eval.py --models nemotron-nano --repeat 3

models.json (copy models.example.json) lists each candidate: provider base URL, model id, and the NAME of
the environment variable holding its API key (keys never go in the file and are never printed).

Results go to backend/eval/results/ (gitignored):
    summary.md / summary.csv   one row per model (pass rate, accepted, repairs, time, LLM calls, errors, ERC)
    runs.csv                   one row per (model, prompt, repeat)
    raw/<model>__<prompt>__r<N>.json   everything about one run (checks, history, error, planner log)
    schematics/                the generated .kicad_sch files, to open in KiCad
A rerun skips (model, prompt, repeat) runs already in raw/ (use --fresh to start over, --retry-errors to
redo runs that failed with an error or timeout). Runs whose prompt text or model id changed are redone.
"""

import argparse
import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import sys
import threading
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parent / "app"
sys.path.insert(0, str(APP))
sys.path.insert(0, str(HERE))

import settings  # noqa: E402,F401  (loads .env)
from checks import expect_problems, run_checks  # noqa: E402
from circuitproof_core import CircuitReferee, summarize  # noqa: E402
from generator import SchematicSynthesizer, SymbolLibrary, SynthesisError  # noqa: E402
from knowledge_store import DEFAULT_DB, KnowledgeStore  # noqa: E402
from llm_client import LLMBudgetError, LLMClient  # noqa: E402
from load_components import seed  # noqa: E402
from planner import DesignPlanner, PlanningError, PlanningTimeout  # noqa: E402
from scan_project import run_erc  # noqa: E402
from symbol_index import SymbolIndex  # noqa: E402

RESULTS = HERE / "results"
MODEL_KEYS = {"name", "provider", "base_url", "model", "api_key_env", "thinking", "timeout_s", "max_tokens",
              "enabled", "notes"}
NAME_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ENV_RX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ConfigError(Exception):
    pass


# ------------------------------------------------------------------ config loading and validation
def _read_json(path, what):
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as e:
        raise ConfigError(f"Cannot read {what} {path}: {e}")
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON: {e.msg} at line {e.lineno}, column {e.colno}")


def load_models(path):
    """Validated model list. Structural mistakes raise ConfigError (listing all of them). Models that are fine
    but cannot run right now (placeholder model id, key not set, enabled: false) get a 'skip' reason."""
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"{path} not found. Copy models.example.json to models.json and edit it "
                          f"(Windows: copy backend\\eval\\models.example.json backend\\eval\\models.json).")
    data = _read_json(path, "models file")
    if not isinstance(data, list) or not data:
        raise ConfigError(f"{path} must be a JSON list of model objects, e.g. [{{\"name\": ..., \"base_url\": ..., "
                          f"\"model\": ..., \"api_key_env\": ...}}]")
    problems, seen, models = [], set(), []
    for i, m in enumerate(data, 1):
        where = f"model #{i}"
        if not isinstance(m, dict):
            problems.append(f"{where}: must be an object")
            continue
        name = m.get("name")
        if not isinstance(name, str) or not NAME_RX.match(name):
            problems.append(f"{where}: 'name' must be 1-64 characters of letters, digits, '.', '_' or '-'")
        else:
            where = f"model '{name}'"
            if name in seen:
                problems.append(f"{where}: duplicate name")
            seen.add(name)
        url = m.get("base_url")
        if not isinstance(url, str) or not re.match(r"^https?://\S+$", url):
            problems.append(f"{where}: 'base_url' must start with http:// or https://")
        if not isinstance(m.get("model"), str) or not m.get("model", "").strip():
            problems.append(f"{where}: 'model' (the provider's model id) is missing")
        key_env = m.get("api_key_env", "")
        if not isinstance(key_env, str) or (key_env and not ENV_RX.match(key_env)):
            # never echo the value: people paste the key itself here by mistake
            problems.append(f"{where}: 'api_key_env' must be the NAME of an environment variable (like "
                            f"OPENAI_API_KEY), not the key itself. Set the key with setx, not in this file.")
        for k, typ, desc in (("thinking", bool, "true or false"), ("enabled", bool, "true or false"),
                             ("timeout_s", (int, float), "a number of seconds"),
                             ("max_tokens", int, "a whole number")):
            if k in m and (not isinstance(m[k], typ) or (typ is not bool and isinstance(m[k], bool))):
                problems.append(f"{where}: '{k}' must be {desc}")
        if isinstance(m.get("timeout_s"), (int, float)) and not isinstance(m.get("timeout_s"), bool) \
                and m["timeout_s"] <= 0:
            problems.append(f"{where}: 'timeout_s' must be positive")
        unknown = sorted(set(m) - MODEL_KEYS)
        if unknown:
            print(f"[warn] {where}: ignoring unknown key(s) {', '.join(unknown)}", flush=True)
        models.append(dict(m))
    if problems:
        raise ConfigError(f"{path} has {len(problems)} problem(s):\n  - " + "\n  - ".join(problems))
    for m in models:
        m["skip"] = model_skip_reason(m)
    return models


def is_local(cfg):
    url = cfg.get("base_url", "")
    return cfg.get("provider") == "ollama" or "localhost" in url or "127.0.0.1" in url


def model_skip_reason(cfg):
    if cfg.get("enabled") is False:
        return "enabled is false in models.json"
    if re.search(r"[<>]", cfg["model"]):
        return f"model id is still a placeholder ({cfg['model']}); put the real model id in models.json"
    env = cfg.get("api_key_env", "")
    if env and not os.getenv(env) and not is_local(cfg):
        return (f"environment variable {env} is not set (Windows: setx {env} \"your-key\", then open a NEW "
                f"Command Prompt)")
    if env and os.getenv(env):
        key = os.getenv(env)
        # an example value copied by mistake, or quotes/spaces pasted with the key
        if re.search(r"your|paste|here|real|xxxx|<|>|\.\.\.", key, re.I) or key != key.strip().strip('"\''):
            return (f"{env} still holds example text or stray quotes/spaces ({key[:6]}..., {len(key)} chars). "
                    f"Set the real key: setx {env} \"<key copied from the provider>\", then open a NEW Command Prompt")
    if not env and not is_local(cfg):
        return "api_key_env is empty, but this is not a local (localhost/ollama) model"
    return None


def load_prompts(path):
    data = _read_json(path, "prompts file")
    if not isinstance(data, list) or not data:
        raise ConfigError(f"{path} must be a JSON list of prompts")
    problems, seen = [], set()
    for i, p in enumerate(data, 1):
        if not isinstance(p, dict) or not isinstance(p.get("id"), str) or not NAME_RX.match(p.get("id", "")):
            problems.append(f"prompt #{i}: needs an 'id' made of letters, digits, '.', '_' or '-'")
            continue
        if p["id"] in seen:
            problems.append(f"prompt '{p['id']}': duplicate id")
        seen.add(p["id"])
        if not isinstance(p.get("prompt"), str) or not p["prompt"].strip():
            problems.append(f"prompt '{p['id']}': 'prompt' text is missing")
        problems += [f"prompt '{p['id']}': {e}" for e in expect_problems(p.get("expect"))]
    if problems:
        raise ConfigError(f"{path} has {len(problems)} problem(s):\n  - " + "\n  - ".join(problems))
    return data


def select(items, wanted, key, what, available_file):
    if not wanted:
        return list(items)
    names = [x[key] for x in items]
    unknown = [w for w in wanted if w not in names]
    if unknown:
        raise ConfigError(f"Unknown {what}: {', '.join(unknown)}. Available in {available_file}: {', '.join(names)}")
    return [x for x in items if x[key] in wanted]


# ------------------------------------------------------------------ LLM plumbing
def make_llm(cfg):
    llm = LLMClient()
    llm.provider = cfg.get("provider", "custom")
    llm.base_url = cfg["base_url"]
    llm.model = cfg["model"]
    llm.api_key = os.getenv(cfg.get("api_key_env") or "", "") or ("ollama" if is_local(cfg) else "")
    llm.thinking_off = not cfg.get("thinking", False)
    llm.timeout = float(cfg.get("timeout_s", llm.timeout))
    if cfg.get("max_tokens"):
        llm.max_tokens = int(cfg["max_tokens"])
    llm._client = None
    return llm


def secrets_of(cfg):
    env = cfg.get("api_key_env") or ""
    val = os.getenv(env, "") if env else ""
    return [val] if len(val) >= 6 else []


def redact(text, secrets):
    text = str(text)
    for s in secrets:
        text = text.replace(s, "***")
    return text


class CountingLLM:
    """Wraps an LLM client: counts calls, failed calls and time spent in the model. One per run."""

    def __init__(self, inner):
        self.inner, self.calls, self.failed, self.seconds = inner, 0, 0, 0.0

    def chat(self, *args, **kwargs):
        self.calls += 1
        t0 = time.monotonic()
        try:
            return self.inner.chat(*args, **kwargs)
        except Exception:
            self.failed += 1
            raise
        finally:
            self.seconds += time.monotonic() - t0

    def __getattr__(self, name):
        return getattr(self.inner, name)


class ThreadStdout(io.TextIOBase):
    """sys.stdout replacement: output of a registered thread (the planner's chatty [timing] log) goes to that
    run's buffer, so the console shows one line per run and the log lands in the run's raw JSON."""

    def __init__(self, real):
        self.real, self.buffers = real, {}

    def write(self, s):
        buf = self.buffers.get(threading.get_ident())
        return (buf if buf is not None else self.real).write(s)

    def flush(self):
        self.real.flush()

    @property
    def encoding(self):
        return getattr(self.real, "encoding", "utf-8")

    def isatty(self):
        return False


# ------------------------------------------------------------------ the bench
class Bench:
    """Shared, model-independent pieces: knowledge store, referee, symbol library, symbol index."""

    def __init__(self, out_dir, symbol_dirs=None, only_symbol_dirs=False, db=None, index_cache=None,
                 index_wait_s=900):
        self.out = Path(out_dir)
        (self.out / "schematics").mkdir(parents=True, exist_ok=True)
        self.store = KnowledgeStore(db or os.getenv("CP_DB") or DEFAULT_DB)
        self.referee = CircuitReferee(self.store)
        self.synth = SchematicSynthesizer(str(self.out / "schematics"),
                                          symbol_dirs=symbol_dirs or [os.getenv("CP_SYMBOL_DIR")])
        if only_symbol_dirs:  # dry run: never pick up an installed KiCad library
            self.synth.lib = SymbolLibrary(symbol_dirs)
        seed(self.store, self.synth.lib, quiet=True, only_missing=self.store.count_parts() > 0)
        self.index = SymbolIndex(self.synth.lib.dirs, str(index_cache or APP.parent / "data" / "symbol_index.json"))
        self.index.build_in_background()
        waited = 0
        while not self.index.ready and not self.index.info().get("error") and waited < index_wait_s:
            if waited % 15 == 0:
                print(f"waiting for the KiCad symbol index ({self.index.info()['state']}) ...", flush=True)
            time.sleep(1)
            waited += 1
        if not self.index.ready:
            print("[warn] symbol index not ready; the planner will use the parts catalog only", flush=True)

    def pins_of(self, design, ref):
        c = design.component(ref)
        return self.synth.lib.get(c.lib_id)["pins"] if c else []


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def raw_path(out, model, prompt_id, repeat):
    return Path(out) / "raw" / f"{model}__{prompt_id}__r{repeat}.json"


def load_raw(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def is_current(rec, cfg, prompt):
    return rec and rec.get("prompt_sha") == sha(prompt["prompt"]) and rec.get("model_id") == cfg["model"] \
        and rec.get("base_url") == cfg["base_url"]


def run_one(bench, cfg, llm, prompt, repeat, args, stdout):
    """One (model, prompt, repeat). Never raises: every failure becomes part of the record."""
    secrets = secrets_of(cfg)
    rec = {"model": cfg["name"], "model_id": cfg["model"], "base_url": cfg["base_url"], "prompt": prompt["id"],
           "prompt_sha": sha(prompt["prompt"]), "repeat": repeat, "started": time.strftime("%Y-%m-%d %H:%M:%S"),
           "status": "error", "accepted": False, "verdict": None, "rounds": None, "repair_rounds": None,
           "llm_calls": 0, "llm_failed_calls": 0, "llm_seconds": 0.0, "erc_errors": None, "erc_warnings": None,
           "error": None, "checks": [], "history": [], "parts": [], "schematic": None}
    counting = CountingLLM(llm)
    holder, log = {}, io.StringIO()

    def work():
        if stdout is not None:
            stdout.buffers[threading.get_ident()] = log
        try:
            planner = DesignPlanner(counting, bench.store, bench.synth, bench.referee, index=bench.index)
            holder["plan"] = planner.run(prompt["prompt"], args.rounds, budget_s=args.budget)
        except BaseException as e:  # noqa: BLE001
            holder["exc"] = e
            holder["tb"] = traceback.format_exc()

    t0 = time.monotonic()
    worker = threading.Thread(target=work, daemon=True, name=f"eval-{cfg['name']}-{prompt['id']}")
    worker.start()
    worker.join(args.timeout)
    plan_s = time.monotonic() - t0
    try:
        if worker.is_alive():
            # A hung provider: give up on this run (the thread is abandoned; it is a daemon and has its own planner)
            rec.update(status="timeout", error=f"no result within the {args.timeout:.0f}s per-prompt timeout")
        elif "exc" in holder:
            e = holder["exc"]
            timeout = isinstance(e, (PlanningTimeout, LLMBudgetError))
            rec.update(status="timeout" if timeout else "error",
                       error=redact(f"{type(e).__name__}: {e}", secrets)[:500],
                       history=getattr(e, "history", []) or [])
            if not isinstance(e, (PlanningError, LLMBudgetError)) and type(e).__name__ != "LLMError":
                rec["traceback"] = redact(holder.get("tb", ""), secrets)[-3000:]
            rec["rounds"] = len(rec["history"]) or None
        else:
            plan = holder["plan"]
            design = plan.design
            comps, nets = design.generator_inputs()
            name = f"{prompt['id']}__{cfg['name']}__r{repeat}.kicad_sch"
            path, _ = bench.synth.synthesize(name, comps, nets, open_single_pin_nets=True)
            findings = bench.referee.audit(design, unconnected_pins=bench.synth.last_unconnected, log_mistakes=False,
                                           symbol_pins=bench.synth.symbol_pins(comps), prompt=prompt["prompt"])
            verdict = summarize(findings)["verdict"]
            erc = run_erc(path)
            rec.update(status="ok", accepted=bool(plan.passed and verdict != "FAIL"), verdict=verdict,
                       history=plan.history, rounds=len(plan.history), repair_rounds=max(len(plan.history) - 1, 0),
                       erc_errors=(erc or {}).get("errors"), erc_warnings=(erc or {}).get("warnings"),
                       schematic=os.path.relpath(path, bench.out),
                       parts=[f"{c.reference}:{c.lib_id}" for c in design.components],
                       checks=run_checks(design, findings, prompt["expect"], lambda ref: bench.pins_of(design, ref),
                                         SchematicSynthesizer._match_pins),
                       findings=[f"{f.status} [{f.rule}] {f.message}" for f in findings if f.status != "PASS"][:40])
    except Exception as e:  # noqa: BLE001  synthesis / audit / ERC bug: record it, keep going
        rec.update(status="error", accepted=False, error=redact(f"{type(e).__name__}: {e}", secrets)[:500],
                   traceback=redact(traceback.format_exc(), secrets)[-3000:])
    if not rec["checks"]:
        rec["checks"] = [{"check": " ".join(map(str, c)), "ok": False, "note": "no design"} for c in prompt["expect"]]
    rec.update(seconds=round(time.monotonic() - t0, 2), plan_seconds=round(plan_s, 2), llm_calls=counting.calls,
               llm_failed_calls=counting.failed, llm_seconds=round(counting.seconds, 2),
               log=redact(log.getvalue(), secrets)[-8000:])
    return rec


def run_matrix(bench, models, prompts, args, llm_factory=make_llm):
    """Runs every selected (model, prompt, repeat) that is not already finished. Returns counts."""
    raw_dir = bench.out / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    stdout = None
    if not args.verbose:
        # installed once and left in place: a timed-out (abandoned) run thread keeps logging into its own buffer
        if not isinstance(sys.stdout, ThreadStdout):
            sys.stdout = ThreadStdout(sys.stdout)
        stdout = sys.stdout
    done = skipped = 0
    try:
        for cfg in models:
            if cfg.get("skip"):
                print(f"[skip] {cfg['name']}: {cfg['skip']}", flush=True)
                continue
            try:
                llm = llm_factory(cfg)
                problems = llm.config_problems()
            except Exception as e:  # noqa: BLE001
                problems = [redact(f"{type(e).__name__}: {e}", secrets_of(cfg))]
            if problems:
                print(f"[skip] {cfg['name']}: {'; '.join(problems)}", flush=True)
                cfg["skip"] = "; ".join(problems)
                continue
            streak = 0  # consecutive runs failing with an error (bad key, wrong model id, provider down ...)
            for p in prompts:
                if streak >= args.max_errors > 0:
                    print(f"[stop] {cfg['name']}: {streak} errors in a row; skipping its remaining prompts "
                          f"(fix the cause, then run again with --retry-errors)", flush=True)
                    cfg["skip"] = f"stopped after {streak} errors in a row"
                    break
                for r in range(1, args.repeat + 1):
                    path = raw_path(bench.out, cfg["name"], p["id"], r)
                    old = load_raw(path) if path.is_file() else None
                    if is_current(old, cfg, p) and not (args.retry_errors and old.get("status") != "ok"):
                        skipped += 1
                        continue
                    rec = run_one(bench, cfg, llm, p, r, args, stdout)
                    tmp = path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(rec, indent=1), encoding="utf-8")
                    os.replace(tmp, path)
                    done += 1
                    streak = streak + 1 if rec["status"] == "error" else 0
                    ok = sum(c["ok"] for c in rec["checks"])
                    state = {"ok": "ACCEPTED" if rec["accepted"] else "rejected"}.get(rec["status"],
                                                                                        rec["status"].upper())
                    print(f"{cfg['name']:>20} {p['id']:<22} r{r} {state:9} checks {ok}/{len(rec['checks'])} "
                          f"{rec['seconds']:6.1f}s {rec['llm_calls']:2d} calls  {(rec['error'] or '')[:70]}",
                          flush=True)
                    if args.pause:
                        time.sleep(args.pause)
    except KeyboardInterrupt:
        print("\nInterrupted: finished runs are saved; run the same command again to continue.", flush=True)
    if skipped:
        print(f"({skipped} run(s) already done were skipped; --fresh or --retry-errors to redo)", flush=True)
    return done, skipped


# ------------------------------------------------------------------ reports
def p90(values):
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(0.9 * len(s)) - 1)]


def collect(out, models, prompts):
    """Current raw records for the given models and prompts (stale ones, whose prompt or model changed, are left out)."""
    cfgs = {m["name"]: m for m in models}
    by_id = {p["id"]: p for p in prompts}
    recs = []
    for f in sorted((Path(out) / "raw").glob("*.json")):
        rec = load_raw(f)
        if rec and rec.get("model") in cfgs and rec.get("prompt") in by_id \
                and is_current(rec, cfgs[rec["model"]], by_id[rec["prompt"]]):
            recs.append(rec)
    return recs


def summarize_runs(recs):
    rows = {}
    for r in recs:
        s = rows.setdefault(r["model"], {"model": r["model"], "model_id": r["model_id"], "runs": 0, "prompts": set(),
                                         "checks_ok": 0, "checks": 0, "full_pass": 0, "accepted": 0, "repairs": [],
                                         "times": [], "llm_calls": 0, "llm_failed_calls": 0, "errors": 0,
                                         "timeouts": 0, "erc_errors": 0, "erc_runs": 0})
        ok = sum(c["ok"] for c in r["checks"])
        s["runs"] += 1
        s["prompts"].add(r["prompt"])
        s["checks_ok"] += ok
        s["checks"] += len(r["checks"])
        s["full_pass"] += ok == len(r["checks"]) and r["status"] == "ok"
        s["accepted"] += bool(r["accepted"])
        if r.get("repair_rounds") is not None:
            s["repairs"].append(r["repair_rounds"])
        s["times"].append(r["seconds"])
        s["llm_calls"] += r.get("llm_calls", 0)
        s["llm_failed_calls"] += r.get("llm_failed_calls", 0)
        s["errors"] += r["status"] == "error"
        s["timeouts"] += r["status"] == "timeout"
        if r.get("erc_errors") is not None:
            s["erc_errors"] += r["erc_errors"]
            s["erc_runs"] += 1
    out = []
    for s in rows.values():
        n = s["runs"]
        out.append({
            "model": s["model"], "model_id": s["model_id"], "runs": n, "prompts": len(s["prompts"]),
            "check_pass_rate": round(s["checks_ok"] / max(s["checks"], 1), 4),
            "checks_passed": s["checks_ok"], "checks_total": s["checks"], "full_pass_runs": s["full_pass"],
            "accepted": s["accepted"], "accept_rate": round(s["accepted"] / n, 4),
            "avg_repair_rounds": round(sum(s["repairs"]) / len(s["repairs"]), 2) if s["repairs"] else None,
            "avg_seconds": round(sum(s["times"]) / n, 1), "p90_seconds": round(p90(s["times"]), 1),
            "llm_calls": s["llm_calls"], "llm_calls_per_run": round(s["llm_calls"] / n, 1),
            "llm_failed_calls": s["llm_failed_calls"], "errors": s["errors"], "timeouts": s["timeouts"],
            "erc_errors": s["erc_errors"] if s["erc_runs"] else None, "erc_checked_runs": s["erc_runs"]})
    out.sort(key=lambda s: (-s["check_pass_rate"], -s["accept_rate"], s["avg_seconds"]))
    return out


def _fmt(v, suffix=""):
    return "n/a" if v is None else f"{v}{suffix}"


def write_reports(out, recs, prompts, skipped_models=(), settings_line=""):
    out = Path(out)
    rows = summarize_runs(recs)
    order = [p["id"] for p in prompts]
    lines = ["# CircuitProof model comparison", "",
             f"Generated {time.strftime('%Y-%m-%d %H:%M')}. {settings_line}".strip(), "",
             "| # | Model | Runs (prompts) | Checks passed | Runs passing all checks | Accepted by referee "
             "| Avg repair rounds | Avg s / prompt | p90 s | LLM calls (per run) | Failed LLM calls | Errors "
             "| Timeouts | KiCad ERC errors |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for i, s in enumerate(rows, 1):
        erc = "n/a (no kicad-cli)" if s["erc_errors"] is None else \
            f"{s['erc_errors']} ({s['erc_checked_runs']} checked)"
        lines.append(
            f"| {i} | **{s['model']}** | {s['runs']} ({s['prompts']}) | {100 * s['check_pass_rate']:.0f}% "
            f"({s['checks_passed']}/{s['checks_total']}) | {s['full_pass_runs']}/{s['runs']} | "
            f"{s['accepted']}/{s['runs']} | {_fmt(s['avg_repair_rounds'])} | {s['avg_seconds']} | "
            f"{s['p90_seconds']} | {s['llm_calls']} ({s['llm_calls_per_run']}) | {s['llm_failed_calls']} | "
            f"{s['errors']} | {s['timeouts']} | {erc} |")
    if not rows:
        lines.append("| - | (no finished runs yet) | | | | | | | | | | | | |")
    prompt_sets = {}
    for r in recs:
        prompt_sets.setdefault(r["model"], set()).add(r["prompt"])
    if len({frozenset(v) for v in prompt_sets.values()}) > 1:
        lines += ["", "> **Not comparable yet:** the models ran different prompt sets (see the matrix below). "
                      "Run the same --prompts for every model before choosing."]
    if skipped_models:
        lines += ["", "Skipped models: " + "; ".join(f"{n} ({why})" for n, why in skipped_models)]
    lines += ["", "How to read: *Checks passed* is the share of the reviewer checklist (prompts.json `expect`) the "
              "finished designs pass; a run that errors or times out fails all its checks. *Accepted* means the "
              "referee found no FAIL. Repair rounds count extra model rounds after the first answer (lower is "
              "better). Rows are ranked by checks passed, then accepted, then speed.", ""]
    models = [s["model"] for s in rows]
    if models:
        lines += ["## Per prompt (checks passed; A = accepted, T/O = timeout, ERR = error)", "",
                  "| Prompt | " + " | ".join(models) + " |", "|---|" + "---|" * len(models)]
        cell = {}
        for r in recs:
            c = cell.setdefault((r["prompt"], r["model"]), [0, 0, 0, 0, 0, 0])
            c[0] += sum(x["ok"] for x in r["checks"])
            c[1] += len(r["checks"])
            c[2] += bool(r["accepted"])
            c[3] += r["status"] == "timeout"
            c[4] += r["status"] == "error"
            c[5] += 1
        for pid in order:
            if not any((pid, m) in cell for m in models):
                continue
            parts = []
            for m in models:
                c = cell.get((pid, m))
                if not c:
                    parts.append("-")
                    continue
                tags = (" A" + (f"x{c[2]}" if c[5] > 1 else "") if c[2] else "") + (f" T/Ox{c[3]}" if c[3] else "") \
                    + (f" ERRx{c[4]}" if c[4] else "")
                parts.append(f"{c[0]}/{c[1]}{tags}")
            lines.append(f"| {pid} | " + " | ".join(parts) + " |")
        lines += ["", "## Failed checks and errors", ""]
        for r in sorted(recs, key=lambda r: (r["model"], order.index(r["prompt"]), r["repeat"])):
            bad = [c for c in r["checks"] if not c["ok"]]
            if r["status"] != "ok":
                lines.append(f"- **{r['model']} / {r['prompt']} r{r['repeat']}**: {r['status'].upper()} {r['error']}")
            elif bad:
                lines.append(f"- **{r['model']} / {r['prompt']} r{r['repeat']}**: "
                             + "; ".join(f"{c['check']} ({c['note']})" for c in bad))
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out / "summary.json").write_text(json.dumps(rows, indent=1), encoding="utf-8")
    if rows:
        with open(out / "summary.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    fields = ["model", "model_id", "prompt", "repeat", "status", "accepted", "verdict", "checks_passed",
              "checks_total", "rounds", "repair_rounds", "seconds", "llm_calls", "llm_failed_calls", "llm_seconds",
              "erc_errors", "erc_warnings", "schematic", "error"]
    with open(out / "runs.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in recs:
            w.writerow({**r, "checks_passed": sum(c["ok"] for c in r["checks"]), "checks_total": len(r["checks"])})
    return rows, lines


# ------------------------------------------------------------------ CLI
def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--models", nargs="*", help="model names from models.json (default: all)")
    ap.add_argument("--prompts", nargs="*", help="prompt ids from prompts.json (default: all)")
    ap.add_argument("--repeat", type=int, default=1, help="runs per prompt (models are not deterministic)")
    ap.add_argument("--rounds", type=int, default=5, help="max repair rounds per design")
    ap.add_argument("--budget", type=float, default=240, help="planner time budget per design, seconds")
    ap.add_argument("--timeout", type=float, default=None,
                    help="hard wall-clock limit per prompt, seconds (default: budget + 60)")
    ap.add_argument("--max-errors", type=int, default=3,
                    help="stop a model after this many errors in a row (0 = never)")
    ap.add_argument("--pause", type=float, default=0, help="seconds to wait between runs (rate limits)")
    ap.add_argument("--models-file", default=str(HERE / "models.json"))
    ap.add_argument("--prompts-file", default=str(HERE / "prompts.json"))
    ap.add_argument("--out", default=str(RESULTS), help="results folder (default backend/eval/results)")
    ap.add_argument("--fresh", action="store_true", help="move earlier raw results to results/old_<time>/ first")
    ap.add_argument("--retry-errors", action="store_true", help="redo finished runs that errored or timed out")
    ap.add_argument("--report-only", action="store_true", help="rebuild summary.md from raw/ without running")
    ap.add_argument("--verbose", action="store_true", help="show the planner's log live instead of per-run logs")
    ap.add_argument("--dry-run", action="store_true",
                    help="no network, no KiCad: fake model + generated symbol libraries, checks the harness")
    args = ap.parse_args(argv)
    if args.repeat < 1:
        ap.error("--repeat must be at least 1")
    if args.timeout is None:
        args.timeout = args.budget + 60
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.dry_run:
        import dry_run
        return dry_run.main(["--out", args.out] if args.out != str(RESULTS) else [])
    try:
        prompts = select(load_prompts(args.prompts_file), args.prompts, "id", "prompt id(s)", args.prompts_file)
        all_models = load_models(args.models_file)
        models = select(all_models, args.models, "name", "model name(s)", args.models_file)
    except ConfigError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    if args.fresh and (out / "raw").is_dir():
        old = out / f"old_{time.strftime('%Y%m%d_%H%M%S')}"
        old.mkdir()
        for name in ("raw", "schematics", "summary.md", "summary.csv", "summary.json", "runs.csv"):
            if (out / name).exists():
                shutil.move(str(out / name), str(old / name))
        print(f"Earlier results moved to {old}")
    if not args.report_only:
        runnable = [m for m in models if not m.get("skip")]
        for m in models:
            if m.get("skip"):
                print(f"[skip] {m['name']}: {m['skip']}")
        if not runnable:
            print("ERROR: no runnable model (see the [skip] lines above).", file=sys.stderr)
            return 2
        for m in runnable:  # which key each model will use, without revealing it
            key = os.getenv(m.get("api_key_env") or "", "")
            if key:
                print(f"[key] {m['name']}: {m['api_key_env']} = {key[:6]}... ({len(key)} chars)")
        print(f"{len(runnable)} model(s) x {len(prompts)} prompt(s) x {args.repeat} repeat(s); "
              f"budget {args.budget:.0f}s, timeout {args.timeout:.0f}s per prompt", flush=True)
        try:
            bench = Bench(out)
        except SynthesisError as e:
            print(f"ERROR: {e}\nThe eval needs KiCad's symbol libraries: install KiCad 8+ or set CP_SYMBOL_DIR "
                  f"to its 'symbols' folder.", file=sys.stderr)
            return 2
        run_matrix(bench, runnable, prompts, args)
    recs = collect(out, [m for m in all_models if m.get("enabled") is not False], prompts)
    rows, lines = write_reports(out, recs, prompts, [(m["name"], m["skip"]) for m in models if m.get("skip")],
                                f"{len(prompts)} prompts selected, up to {args.rounds} repair rounds, "
                                f"{args.budget:.0f} s budget per design.")
    print("\n" + "\n".join(lines[4:6 + len(rows)]))
    print(f"\nSummary: {out / 'summary.md'}   per-run rows: {out / 'runs.csv'}   raw: {out / 'raw'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
