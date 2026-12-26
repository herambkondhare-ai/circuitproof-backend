"""
Dry run of the model test bench (backend/eval/dry_run.py)  --  no network, no API keys, no KiCad needed.

    python backend/eval/dry_run.py          (same as: python backend/eval/run_eval.py --dry-run)

Writes small KiCad-format symbol libraries into a temp folder, then runs the real eval pipeline (planner,
schematic synthesis, referee, checklist, KiCad ERC hook, reports, resume) with two scripted fake models:

  fake-good    answers every prompt with a correct design on the first try
  fake-flaky   round 1 is broken JSON (one repair round), one prompt always fails with a 503,
               one prompt hangs past the per-prompt timeout

and asserts the numbers come out as expected. Results go to backend/eval/results/dry_run/ (emptied first),
so real results are untouched. Exit code 0 = the harness works.
"""

import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import run_eval  # noqa: E402  (also puts backend/app on sys.path)
from llm_client import LLMError  # noqa: E402
from scan_project import KiCadCliError, find_kicad_cli  # noqa: E402


# ------------------------------------------------------------------ tiny KiCad symbol libraries
def write_libs(folder):
    def sym(name, pins, ref="U", box=(7.62, 12.7)):
        body = "".join(f'\t\t\t(pin {t} line (at {x} {y} {a}) (length 2.54) (name "{n}" (effects (font (size 1.27 1.27)))) '
                       f'(number "{num}" (effects (font (size 1.27 1.27)))))\n' for n, num, t, x, y, a in pins)
        return (f'\t(symbol "{name}"\n\t\t(in_bom yes) (on_board yes)\n'
                f'\t\t(property "Reference" "{ref}" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
                f'\t\t(property "Value" "{name}" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
                f'\t\t(symbol "{name}_0_1"\n\t\t\t(rectangle (start -{box[0]} {box[1]}) (end {box[0]} -{box[1]}) '
                f'(stroke (width 0.254) (type default)) (fill (type background)))\n\t\t)\n'
                f'\t\t(symbol "{name}_1_1"\n{body}\t\t)\n\t)\n')

    def side(spec):
        out, yl, yr, xt, xb = [], 10.16, 10.16, -2.54, -2.54
        for n, num, t, s in spec:
            if s == "L":
                out.append((n, num, t, -10.16, round(yl, 2), 0)); yl -= 2.54  # noqa: E702
            elif s == "R":
                out.append((n, num, t, 10.16, round(yr, 2), 180)); yr -= 2.54  # noqa: E702
            elif s == "T":
                out.append((n, num, t, round(xt, 2), 15.24, 270)); xt += 2.54  # noqa: E702
            else:
                out.append((n, num, t, round(xb, 2), -15.24, 90)); xb += 2.54  # noqa: E702
        return out

    def lib(fname, syms):
        Path(folder, fname).write_text('(kicad_symbol_lib\n\t(version 20241209)\n\t(generator "kicad_symbol_editor")\n'
                                       + "".join(syms) + ")\n", encoding="utf-8")

    lib("MCU_ST_STM32F1.kicad_sym", [sym("STM32F103C8Tx", side([
        ("VDD", "24", "power_in", "T"), ("VSS", "23", "power_in", "B"), ("BOOT0", "44", "input", "L"),
        ("NRST", "7", "input", "L"), ("PC13", "2", "bidirectional", "L"), ("PD0", "5", "input", "L"),
        ("PD1", "6", "bidirectional", "L"), ("PA13", "34", "bidirectional", "R"),
        ("PA14", "37", "bidirectional", "R"), ("PB6", "42", "bidirectional", "R"),
        ("PB7", "43", "bidirectional", "R")]))])
    lib("RF_Module.kicad_sym", [sym("ESP32-WROOM-32", side([
        ("3V3", "2", "power_in", "T"), ("GND", "1", "power_in", "B"), ("EN", "3", "input", "L"),
        ("IO0", "25", "bidirectional", "L"), ("IO2", "24", "bidirectional", "L"),
        ("IO21", "33", "bidirectional", "R"), ("IO22", "36", "bidirectional", "R")]))])
    lib("Sensor_Motion.kicad_sym", [sym("MPU-6050", side([
        ("VDD", "13", "power_in", "T"), ("GND", "18", "power_in", "B"), ("SDA", "24", "bidirectional", "L"),
        ("SCL", "23", "input", "L"), ("AD0", "9", "input", "R")]))])
    lib("Regulator_Linear.kicad_sym", [sym("AMS1117-3.3", side([
        ("GND", "1", "power_in", "B"), ("VO", "2", "power_out", "R"), ("VI", "3", "power_in", "L")]))])
    lib("Connector_Generic.kicad_sym", [sym("Conn_01x02", side([
        ("Pin_1", "1", "passive", "L"), ("Pin_2", "2", "passive", "L")]), "J")])
    two = [("~", "1", "passive", 0, 3.81, 270), ("~", "2", "passive", 0, -3.81, 90)]
    small = (1.016, 2.54)
    lib("Device.kicad_sym", [sym("R", two, "R", small), sym("C", two, "C", small), sym("Crystal", two, "Y", small),
                             sym("LED", [("K", "1", "passive", -3.81, 0, 0), ("A", "2", "passive", 3.81, 0, 180)],
                                 "D", (2.54, 1.27))])
    lib("power.kicad_sym", [sym("PWR_FLAG", [("~", "1", "power_out", 0, 0, 90)], "#FLG")])


# ------------------------------------------------------------------ canned designs (what a good model answers)
def C(ref, lib_id, value, block="mcu"):
    return {"reference": ref, "lib_id": lib_id, "value": value, "block": block}


DESIGNS = {
    "01_stm32_led": {
        "components": [C("U1", "MCU_ST_STM32F1:STM32F103C8Tx", "STM32F103C8T6"), C("C1", "Device:C", "100nF"),
                       C("Y1", "Device:Crystal", "8MHz"), C("C2", "Device:C", "22pF"), C("C3", "Device:C", "22pF"),
                       C("R1", "Device:R", "1k", "peripheral"), C("D1", "Device:LED", "LED", "peripheral"),
                       C("R2", "Device:R", "10k")],
        "nets": [{"net": "+3V3", "connections": [["U1", "VDD"], ["C1", "1"]]},
                 {"net": "GND", "connections": [["U1", "VSS"], ["C1", "2"], ["C2", "2"], ["C3", "2"], ["D1", "K"],
                                                ["R2", "2"]]},
                 {"net": "OSC_IN", "connections": [["U1", "PD0"], ["Y1", "1"], ["C2", "1"]]},
                 {"net": "OSC_OUT", "connections": [["U1", "PD1"], ["Y1", "2"], ["C3", "1"]]},
                 {"net": "BOOT0", "connections": [["U1", "BOOT0"], ["R2", "1"]]},
                 {"net": "LED_DRIVE", "connections": [["U1", "PC13"], ["R1", "1"]]},
                 {"net": "LED_A", "connections": [["R1", "2"], ["D1", "A"]]}],
        "rails": {"+3V3": 3.3, "GND": 0}, "buses": []},
    "08_ldo_only": {
        "components": [C("J1", "Connector_Generic:Conn_01x02", "5V in", "power"),
                       C("U1", "Regulator_Linear:AMS1117-3.3", "AMS1117-3.3", "power"),
                       C("C1", "Device:C", "10uF", "power"), C("C2", "Device:C", "10uF", "power"),
                       C("R1", "Device:R", "1k", "peripheral"), C("D1", "Device:LED", "PWR", "peripheral")],
        "nets": [{"net": "+5V", "connections": [["J1", "1"], ["U1", "VI"], ["C1", "1"]]},
                 {"net": "+3V3", "connections": [["U1", "VO"], ["C2", "1"], ["R1", "1"]]},
                 {"net": "LED_A", "connections": [["R1", "2"], ["D1", "A"]]},
                 {"net": "GND", "connections": [["J1", "2"], ["U1", "GND"], ["C1", "2"], ["C2", "2"], ["D1", "K"]]}],
        "rails": {"+5V": 5, "+3V3": 3.3, "GND": 0}, "buses": []},
    "03_esp32_imu": {
        "components": [C("J1", "Connector_Generic:Conn_01x02", "5V in", "power"),
                       C("U2", "Regulator_Linear:AMS1117-3.3", "AMS1117-3.3", "power"),
                       C("C1", "Device:C", "10uF", "power"), C("C2", "Device:C", "10uF", "power"),
                       C("U1", "RF_Module:ESP32-WROOM-32", "ESP32-WROOM-32"), C("C3", "Device:C", "100nF"),
                       C("R3", "Device:R", "10k"), C("C5", "Device:C", "1uF"),
                       C("U3", "Sensor_Motion:MPU-6050", "MPU-6050", "peripheral"),
                       C("C4", "Device:C", "100nF", "peripheral"),
                       C("R1", "Device:R", "4.7k", "peripheral"), C("R2", "Device:R", "4.7k", "peripheral"),
                       C("R4", "Device:R", "1k", "peripheral"), C("D1", "Device:LED", "LED", "peripheral")],
        "nets": [{"net": "+5V", "connections": [["J1", "1"], ["U2", "VI"], ["C1", "1"]]},
                 {"net": "+3V3", "connections": [["U2", "VO"], ["C2", "1"], ["U1", "3V3"], ["C3", "1"], ["R3", "1"],
                                                 ["U3", "VDD"], ["C4", "1"], ["R1", "1"], ["R2", "1"]]},
                 {"net": "GND", "connections": [["J1", "2"], ["U2", "GND"], ["C1", "2"], ["C2", "2"], ["U1", "GND"],
                                                ["C3", "2"], ["C5", "2"], ["U3", "GND"], ["C4", "2"], ["U3", "AD0"],
                                                ["D1", "K"]]},
                 {"net": "EN", "connections": [["U1", "EN"], ["R3", "2"], ["C5", "1"]]},
                 {"net": "I2C_SDA", "connections": [["U1", "IO21"], ["U3", "SDA"], ["R1", "2"]]},
                 {"net": "I2C_SCL", "connections": [["U1", "IO22"], ["U3", "SCL"], ["R2", "2"]]},
                 {"net": "LED_DRIVE", "connections": [["U1", "IO2"], ["R4", "1"]]},
                 {"net": "LED_A", "connections": [["R4", "2"], ["D1", "A"]]}],
        "rails": {"+5V": 5, "+3V3": 3.3, "GND": 0}, "buses": []},
}
DRY_PROMPTS = list(DESIGNS)


class FakeLLM:
    """Scripted stand-in for LLMClient with the same chat() signature. `script` maps prompt id -> behaviour:
    'good' (correct design), 'repair' (broken JSON first, then the design), 'fail' (503 every call),
    'hang' (sleeps far past the timeout, ignoring the deadline, like a stuck provider)."""

    def __init__(self, name, script, prompts, hang_s=8.0):
        self.provider, self.base_url, self.model, self.api_key = "fake", "http://fake.invalid/v1", name, "x"
        self.timeout, self.thinking_off, self.max_tokens = 30.0, True, 4096
        self.script, self.prompts, self.hang_s = script, prompts, hang_s

    def config_problems(self):
        return []

    def chat(self, messages, temperature=0.2, label="call", deadline=None, timeout=None, max_tokens=None):
        user = messages[1]["content"] if len(messages) > 1 else ""
        pid = next((p["id"] for p in self.prompts if p["prompt"] in user), None)
        mode = self.script.get(pid, "good")
        time.sleep(0.02)
        if mode == "fail":
            raise LLMError("fake is busy or rate-limited right now (503 Service Unavailable)")
        if mode == "hang":
            time.sleep(self.hang_s)
            raise LLMError("fake hung")
        if label == "block plan":
            return json.dumps({"blocks": []})
        if mode == "repair" and label.endswith("round 1"):
            return "Sure! Here is the design: {components: [U1 STM32 ..."
        return "```json\n" + json.dumps(DESIGNS[pid]) + "\n```"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Offline dry run of the eval harness")
    ap.add_argument("--out", default=str(HERE / "results" / "dry_run"),
                    help="results folder, emptied first (default backend/eval/results/dry_run)")
    ap.add_argument("--keep-going", action="store_true", help="print problems instead of failing on them")
    a = ap.parse_args(argv)
    work = Path(tempfile.mkdtemp(prefix="cp_eval_dry_"))
    out = Path(a.out)
    if out.is_dir():  # a dry run always starts from nothing, so resume does not skip its runs
        if any(p.name not in ("raw", "schematics", "summary.md", "summary.csv", "summary.json", "runs.csv")
               for p in out.iterdir()):
            sys.exit(f"{out} contains other files; refusing to empty it. Pick another --out.")
        shutil.rmtree(out)
    libs = work / "symbols"
    libs.mkdir()
    write_libs(libs)

    prompts = [p for p in run_eval.load_prompts(HERE / "prompts.json") if p["id"] in DRY_PROMPTS]
    assert len(prompts) == len(DRY_PROMPTS), "dry-run prompt ids are missing from prompts.json"
    models = [{"name": "fake-good", "provider": "fake", "base_url": "http://fake.invalid/v1", "model": "fake-good",
               "api_key_env": "", "script": {}},
              {"name": "fake-flaky", "provider": "fake", "base_url": "http://fake.invalid/v1", "model": "fake-flaky",
               "api_key_env": "", "script": {"01_stm32_led": "repair", "03_esp32_imu": "fail",
                                             "08_ldo_only": "hang"}}]
    args = run_eval.parse_args(["--budget", "60", "--timeout", "4", "--rounds", "3", "--out", str(out)])
    factory = lambda cfg: FakeLLM(cfg["name"], cfg["script"], prompts)  # noqa: E731

    print(f"Dry run in {work}\n")
    bench = run_eval.Bench(out, symbol_dirs=[str(libs)], only_symbol_dirs=True, db=str(work / "kb.sqlite"),
                           index_cache=str(work / "symbol_index.json"))
    t0 = time.monotonic()
    done, skipped = run_eval.run_matrix(bench, models, prompts, args, llm_factory=factory)
    print(f"\nfirst pass: {done} runs in {time.monotonic() - t0:.1f}s")
    done2, skipped2 = run_eval.run_matrix(bench, models, prompts, args, llm_factory=factory)
    print(f"resume pass: {done2} run, {skipped2} skipped")
    args.retry_errors = True
    done3, skipped3 = run_eval.run_matrix(bench, models, prompts, args, llm_factory=factory)
    print(f"--retry-errors pass: {done3} rerun, {skipped3} skipped")
    recs = run_eval.collect(out, models, prompts)
    rows, lines = run_eval.write_reports(out, recs, prompts, [], "Dry run with scripted fake models.")

    by = {r["model"]: r for r in rows}
    problems = []

    def expect(cond, label):
        print(f"  {'ok ' if cond else 'BAD'} {label}")
        if not cond:
            problems.append(label)

    print("\nChecks:")
    expect((done, skipped) == (6, 0), f"first pass ran all 6 runs ({done} ran, {skipped} skipped)")
    expect((done2, skipped2) == (0, 6), f"second pass resumed: 0 ran, 6 skipped ({done2}, {skipped2})")
    expect((done3, skipped3) == (2, 4), f"--retry-errors reran only the 2 failed runs ({done3}, {skipped3})")
    g, f = by.get("fake-good", {}), by.get("fake-flaky", {})
    expect(g.get("check_pass_rate") == 1.0, f"fake-good passes every check ({g.get('check_pass_rate')})")
    expect(g.get("accepted") == 3, f"fake-good: 3/3 designs accepted ({g.get('accepted')})")
    expect(g.get("avg_repair_rounds") == 0, f"fake-good needs no repair rounds ({g.get('avg_repair_rounds')})")
    expect(g.get("errors") == 0 and g.get("timeouts") == 0, "fake-good: no errors or timeouts")
    expect(f.get("errors") == 1, f"fake-flaky: the 503 prompt is an error ({f.get('errors')})")
    expect(f.get("timeouts") == 1, f"fake-flaky: the hanging prompt is a timeout ({f.get('timeouts')})")
    expect(f.get("avg_repair_rounds") == 1, f"fake-flaky: broken JSON costs 1 repair round "
                                            f"({f.get('avg_repair_rounds')})")
    expect(f.get("accepted") == 1, f"fake-flaky: 1/3 accepted ({f.get('accepted')})")
    expect(f.get("llm_failed_calls", 0) >= 1, "failed LLM calls are counted")
    expect(rows and rows[0]["model"] == "fake-good", "fake-good ranks first")
    try:
        find_kicad_cli()
        expect(all(r["erc_checked_runs"] > 0 for r in rows if r["accepted"]), "KiCad ERC ran on the designs")
    except KiCadCliError:
        expect(all(r["erc_errors"] is None for r in rows), "KiCad ERC reported as n/a without kicad-cli")
    for name in ("summary.md", "summary.csv", "summary.json", "runs.csv"):
        expect((out / name).is_file(), f"{name} written")
    expect(len(list((out / "raw").glob("*.json"))) == 6, "6 raw run files")
    expect(len(list((out / "schematics").glob("*.kicad_sch"))) >= 4, "schematics written")
    print("\n" + "\n".join(lines[4:6 + len(rows)]))
    print(f"\nFull report: {out / 'summary.md'}")
    if problems and not a.keep_going:
        print(f"\nDRY RUN FAILED: {len(problems)} problem(s)")
        return 1
    print("\nDRY RUN PASSED" if not problems else f"\n{len(problems)} problem(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
