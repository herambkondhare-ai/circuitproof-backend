# Model comparison (backend/eval)

Runs the same circuit prompts through every candidate model and scores each design with the real
CircuitProof pipeline (planner → schematic → referee → checklist → KiCad ERC), so you pick a model by numbers.

| File | What it is |
| --- | --- |
| `run_eval.py` | the bench (`python backend\eval\run_eval.py --help`) |
| `prompts.json` | 24 test prompts, each with an `expect` checklist |
| `checks.py` | the checklist functions `expect` may use (`part`, `count`, `decoupled`, `i2c_pullups`, `crystal_caps`, `led_series_r`, `reg_caps`, `pin_pulled_up`, `pin_pulled_down`, `pin_grounded`, `usb_c_cc`, `opamp_feedback`, `flyback_diode`, `net_count`) |
| `models.example.json` | template for `models.json` (your list of candidate models; gitignored) |
| `dry_run.py` | offline self-check of the bench: fake models, generated symbol libraries, no network |
| `test_checks.py` | tests for the checks and the config validation |
| `results/` | output (gitignored) |

## Run it on Windows (Command Prompt, from the repository root)

**1. Check the bench works** (no keys, no network, ~10 s):

```
python backend\eval\run_eval.py --dry-run
python backend\eval\test_checks.py
```

Both must end with `PASSED` / `passed`.

**2. Store your API keys** (once). Use only the providers you want to compare:

```
setx CP_LLM_API_KEY "nvapi-..."
setx ANTHROPIC_API_KEY "sk-ant-..."
setx OPENAI_API_KEY "sk-..."
setx GEMINI_API_KEY "..."
```

`setx` only affects **new** windows: close this Command Prompt and open a new one. Keys are read from these
variables and are never written to `models.json`, the results or the console.

**3. Create models.json:**

```
copy backend\eval\models.example.json backend\eval\models.json
notepad backend\eval\models.json
```

For each model set `"model"` to the provider's exact model id (entries still containing `<...>` are skipped)
and `"api_key_env"` to the **name** of the variable from step 2. Optional per model: `"thinking": true`,
`"timeout_s": 120` (per call), `"max_tokens": 4096`, `"enabled": false` (keep the entry, don't run it).
`run_eval.py` validates the file and says exactly what is wrong.

**4. Smoke test: 2 prompts, 1 run each** (cheap; shows that each key and model id work):

```
python backend\eval\run_eval.py --prompts 01_stm32_led 08_ldo_only --repeat 1
```

Every model should show `ACCEPTED` or `rejected` lines, not `ERROR`. A `[skip]` line tells you which
key is missing or which model id is still a placeholder.

**5. Full run** (all 24 prompts, every model):

```
python backend\eval\run_eval.py --repeat 1
```

Then, if two models are close, repeat with more samples (models are not deterministic):

```
python backend\eval\run_eval.py --models nemotron-nano claude-sonnet --repeat 3
```

### Cost and rate limits

- One prompt costs 1 to ~7 model calls (block plan, first design, repair rounds). 24 prompts x 1 repeat is
  roughly 50–150 calls per model. Start with `--repeat 1`; raise it only for the finalists.
- `--pause 5` waits 5 s between prompts if a provider rate-limits you (HTTP 429).
- The client sends a duplicate request when a model has not answered within 35 s (`CP_LLM_HEDGE_S`), which
  can double the cost of slow calls. To avoid that during the eval: `set CP_LLM_HEDGE_S=9999` (this window only).
- A model that errors 3 times in a row (bad key, wrong model id) is stopped early (`--max-errors`).

### Interrupting and resuming

Every finished (model, prompt, repeat) is saved at once in `results\raw\`. Press Ctrl+C any time and run the
same command again: finished runs are skipped. Other switches:

- `--retry-errors` re-runs only the runs that ended in an error or timeout (e.g. after fixing a key).
- `--fresh` moves the old results to `results\old_<time>\` and starts over.
- `--report-only` rebuilds the summary from `results\raw\` without calling any model.
- Changing a prompt's text or a model's id/URL automatically re-runs the affected runs.

Limits per prompt: `--budget 240` (planner time budget, seconds; the best design so far is used when it runs
out) and `--timeout` (hard wall-clock limit, default budget + 60 s; a hung provider becomes a `timeout`).
`--rounds 5` is the maximum repair rounds. Use the same settings for every model you compare.

## Reading results\summary.md

One row per model, best first (sorted by checks passed, then accepted, then speed):

| Column | Meaning | Better |
| --- | --- | --- |
| Runs (prompts) | runs counted, and distinct prompts | equal for all models |
| Checks passed | share of the `expect` checklist the designs pass; errors and timeouts fail all their checks | higher |
| Runs passing all checks | designs a reviewer would accept as-is | higher |
| Accepted by referee | designs with no FAIL from CircuitProof's referee | higher |
| Avg repair rounds | extra model rounds after the first answer | lower |
| Avg s / prompt, p90 s | wall time per prompt; p90 = 9 in 10 prompts finish within it | lower |
| LLM calls (per run) | model calls in total and per prompt (≈ cost) | lower |
| Failed LLM calls | calls that errored (busy, timeout, ...) | lower |
| Errors, Timeouts | prompts that produced no design | 0 |
| KiCad ERC errors | errors from KiCad's own ERC on the generated schematics; `n/a` when `kicad-cli` is not found | lower |

Below the table: a per-prompt matrix (which model fails which prompt) and every failed check with the reason.
If the models ran different prompt sets, the summary says so: compare only after running the same prompts.
The summary covers the prompts selected by `--prompts` (all when omitted) and every model in `models.json`.

Other files in `results\`: `summary.csv` (same numbers, for Excel), `runs.csv` (one row per run),
`raw\<model>__<prompt>__r<N>.json` (checks, referee findings, repair history, planner log, error) and
`schematics\*.kicad_sch` (open them in KiCad to look at a design yourself).

**Choosing:** prefer the highest *Checks passed* with zero or few errors/timeouts; among close models, take the
faster one (avg and p90) with fewer LLM calls. Check a few schematics by eye before deciding.

## Adding prompts or checks

Add an object to `prompts.json`: `{"id": "25_name", "prompt": "...", "expect": [["part", "REGEX"], ["decoupled"]]}`.
Only check names from `checks.py` are allowed (the bench refuses to start otherwise). A new check is a function
`(view, findings, *args) -> (ok, note)` added to `CHECKS` in `checks.py`, with a test in `test_checks.py`.
