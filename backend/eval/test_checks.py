"""
Offline tests for the eval checklist and config validation:  python backend/eval/test_checks.py
(also runs under pytest). No LLM, no KiCad.
"""

import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "app"))
sys.path.insert(0, str(HERE))

from checks import CHECKS, expect_problems, run_checks  # noqa: E402
from design import parse_design  # noqa: E402
from generator import SchematicSynthesizer  # noqa: E402

TWO = [{"number": "1", "name": "~", "type": "passive"}, {"number": "2", "name": "~", "type": "passive"}]
PINS = {
    "Timer:NE555P": [{"number": n, "name": nm, "type": t} for n, nm, t in (
        ("1", "GND", "power_in"), ("2", "TR", "input"), ("3", "Q", "output"), ("4", "R", "input"),
        ("5", "CV", "input"), ("6", "THR", "input"), ("7", "DIS", "input"), ("8", "VCC", "power_in"))],
    "Transistor_FET:AO3400A": [{"number": "1", "name": "G", "type": "input"},
                               {"number": "2", "name": "S", "type": "passive"},
                               {"number": "3", "name": "D", "type": "passive"}],
    "Motor:Motor_DC": TWO, "Device:R": TWO, "Device:C": TWO, "Device:D": TWO,
    "Device:LED": [{"number": "1", "name": "K", "type": "passive"}, {"number": "2", "name": "A", "type": "passive"}],
}


def comp(ref, lib_id, value=""):
    return {"reference": ref, "lib_id": lib_id, "value": value or lib_id.split(":")[-1]}


def check(design_dict, expect):
    d = parse_design(design_dict)
    libs = {c.reference: c.lib_id for c in d.components}
    return run_checks(d, [], expect, lambda ref: PINS[libs[ref]], SchematicSynthesizer._match_pins)


MOTOR = {"components": [comp("Q1", "Transistor_FET:AO3400A", "AO3400"), comp("M1", "Motor:Motor_DC"),
                        comp("D1", "Device:D", "1N5819"), comp("R1", "Device:R", "100"), comp("R2", "Device:R", "100k")],
         "nets": [{"net": "+5V", "connections": [["M1", "1"], ["D1", "1"]]},
                  {"net": "MOTOR_N", "connections": [["M1", "2"], ["D1", "2"], ["Q1", "D"]]},
                  {"net": "GATE", "connections": [["Q1", "G"], ["R1", "2"], ["R2", "1"]]},
                  {"net": "GPIO", "connections": [["R1", "1"]]},
                  {"net": "GND", "connections": [["Q1", "S"], ["R2", "2"]]}],
         "rails": {"+5V": 5}}

TIMER = {"components": [comp("U1", "Timer:NE555P", "NE555"), comp("C1", "Device:C", "10u"),
                        comp("C2", "Device:C", "10n"), comp("R1", "Device:R", "1k"), comp("D1", "Device:LED")],
         "nets": [{"net": "+9V", "connections": [["U1", "VCC"], ["U1", "R"]]},
                  {"net": "GND", "connections": [["U1", "GND"], ["C1", "2"], ["C2", "2"], ["D1", "K"]]},
                  {"net": "TIMING", "connections": [["U1", "THR"], ["U1", "TR"], ["C1", "1"]]},
                  {"net": "CV", "connections": [["U1", "CV"], ["C2", "1"]]},
                  {"net": "OUT", "connections": [["U1", "Q"], ["R1", "1"]]},
                  {"net": "LED_A", "connections": [["R1", "2"], ["D1", "A"]]}],
         "rails": {"+9V": 9}}

passed = 0


def ok(cond, label):
    global passed
    assert cond, label
    passed += 1
    print(f"  ok  {label}")


def test_new_checks():
    r = check(MOTOR, [["flyback_diode", "Motor"], ["pin_grounded", "AO3400", "S"],
                      ["pin_pulled_down", "AO3400", "G"], ["pin_grounded", "AO3400", "D"]])
    ok([c["ok"] for c in r] == [True, True, True, False], f"MOSFET motor checks: {[c['note'] for c in r]}")
    no_diode = json.loads(json.dumps(MOTOR))
    no_diode["components"] = [c for c in no_diode["components"] if c["reference"] != "D1"]
    for n in no_diode["nets"]:
        n["connections"] = [c for c in n["connections"] if c[0] != "D1"]
    ok(not check(no_diode, [["flyback_diode", "Motor"]])[0]["ok"], "missing flyback diode fails")
    r = check(TIMER, [["pin_grounded", "NE555", "1"], ["pin_pulled_up", "NE555", "4"], ["count", "C", 2],
                      ["led_series_r"]])
    ok(all(c["ok"] for c in r), f"555 checks: {[c['note'] for c in r]}")
    spi = {"components": [comp("R1", "Device:R"), comp("R2", "Device:R")],
           "nets": [{"net": "SPI_SCK", "connections": [["R1", "1"]]}, {"net": "SPI_MISO", "connections": [["R1", "2"]]},
                    {"net": "TC_CS", "connections": [["R2", "1"]]}, {"net": "GND", "connections": [["R2", "2"]]}]}
    ok(check(spi, [["net_count", "SCK|MISO|MOSI|CS", 3]])[0]["ok"], "net_count finds 3 SPI nets")
    ok(not check(spi, [["net_count", "SCK|MISO|MOSI|CS", 4]])[0]["ok"], "net_count wants 4: fails")


def test_expect_validation():
    ok(not expect_problems([["part", "X"], ["decoupled"], ["count", "SW", 3]]), "valid expect list")
    ok(expect_problems([["nope"]]) and "unknown check" in expect_problems([["nope"]])[0], "unknown check name")
    ok(expect_problems([["part"]]), "missing argument")
    ok(expect_problems([["count", "SW", "three"]]), "count needs a number")
    prompts = json.loads((HERE / "prompts.json").read_text(encoding="utf-8"))
    ok(len(prompts) >= 20, f"{len(prompts)} prompts")
    bad = {p["id"]: expect_problems(p["expect"]) for p in prompts if expect_problems(p["expect"])}
    ok(not bad, f"every prompts.json check exists with the right arguments {bad or ''}")
    ok(len({p["id"] for p in prompts}) == len(prompts), "prompt ids are unique")
    used = {e[0] for p in prompts for e in p["expect"]}
    ok(used <= set(CHECKS), "prompts.json uses only known checks")


def test_models_validation():
    import run_eval
    tmp = Path(tempfile.mkdtemp())
    f = tmp / "models.json"
    f.write_text(json.dumps([{"name": "m", "base_url": "https://x/v1", "model": "id", "api_key_env": "sk-abc123-key"}]))
    try:
        run_eval.load_models(f)
        ok(False, "a pasted key is rejected")
    except run_eval.ConfigError as e:
        ok("sk-abc123-key" not in str(e) and "NAME of an environment variable" in str(e),
           "a pasted key is rejected without echoing it")
    os.environ.pop("CP_TEST_UNSET_KEY", None)
    f.write_text(json.dumps([{"name": "m", "base_url": "https://x/v1", "model": "id", "api_key_env": "CP_TEST_UNSET_KEY"},
                             {"name": "local", "base_url": "http://localhost:11434/v1", "model": "llama"}]))
    m = run_eval.load_models(f)
    ok("CP_TEST_UNSET_KEY is not set" in m[0]["skip"] and m[1]["skip"] is None, "missing key skips; local model runs")
    os.environ["CP_TEST_UNSET_KEY"] = "secret-value-123"
    ok(run_eval.redact("bad key secret-value-123!", run_eval.secrets_of(m[0])) == "bad key ***!", "keys are redacted")
    ok(run_eval.p90([1, 2, 3, 4, 5, 6, 7, 8, 9, 10]) == 9 and run_eval.p90([5]) == 5, "p90")


if __name__ == "__main__":
    test_new_checks()
    test_expect_validation()
    test_models_validation()
    print(f"\nAll {passed} eval checks passed")
