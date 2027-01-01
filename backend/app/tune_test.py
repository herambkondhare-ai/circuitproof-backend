"""Tuned knobs: pcb_tuned.json is loaded, clamped to known knobs, and a broken file falls back to the defaults.
Run: python backend/app/tune_test.py"""
import json
import os
import random
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pcb                      # noqa: E402
import tune_pcb                 # noqa: E402

passed = 0


def check(cond, msg):
    global passed
    if not cond:
        raise SystemExit(f"FAIL: {msg}")
    passed += 1
    print(f"  ok  {msg}")


with tempfile.TemporaryDirectory() as tmp:
    f = os.path.join(tmp, "t.json")
    json.dump({"knobs": {"via_mm": 3.5, "part_gap": 1.1, "bogus": 9, "clearance": 0.01}}, open(f, "w"))
    t = pcb.load_tune(f)
    check(t["via_mm"] == 3.5 and t["part_gap"] == 1.1, "tuned knobs are loaded")
    check("bogus" not in t and "clearance" not in t, "unknown keys and design rules are never tuned")
    check(pcb.Rules().part_gap == 1.1 and pcb.Rules().clearance == 0.2, "Rules pick up tuned spacing, not rules")
    open(f, "w").write("{not json")
    check(pcb.load_tune(f) == pcb.TUNE_DEFAULTS, "a broken file falls back to the defaults")
    check(pcb.load_tune(os.path.join(tmp, "missing.json")) == pcb.TUNE_DEFAULTS, "no file: defaults")
pcb.load_tune()

check(set(tune_pcb.RANGES) == set(pcb.TUNE_DEFAULTS), "every knob has a search range")
check(all(lo <= pcb.TUNE_DEFAULTS[k] <= hi for k, (lo, hi) in tune_pcb.RANGES.items()),
      "the defaults lie inside the search ranges")
rng = random.Random(3)
ok = True
for _ in range(200):
    m = tune_pcb.mutate(pcb.TUNE_DEFAULTS, rng, 0.5)
    ok &= all(tune_pcb.RANGES[k][0] <= v <= tune_pcb.RANGES[k][1] for k, v in m.items())
check(ok, "mutations stay inside the ranges")

print(f"\nall {passed} tuning checks passed")
