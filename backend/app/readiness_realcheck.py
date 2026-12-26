"""
Run the board-readiness rules on real generated schematics (no KiCad, no LLM):

    cd backend/app && python3 readiness_realcheck.py [-v] [--full] [files...]

Each .kicad_sch is read with sch_import (pins resolved through the symbols embedded in its lib_symbols), turned
into a design.Design with pin NAMES (as the referee sees them), and checked with readiness_rules.all_rules.
For examples/*/schematic.kicad_sch the sibling prompt.txt is used as the request. --full also runs the whole
CircuitReferee.audit with a temporary knowledge store.
"""
import sys
import tempfile
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from design import Component, Design, Net, rail_voltage  # noqa: E402
from sch_import import read_schematic  # noqa: E402
import readiness_rules  # noqa: E402
from circuitproof_core import Finding  # noqa: E402

ROOT = HERE.parent.parent


def default_files():
    return sorted((ROOT / "backend" / "exports").glob("*.kicad_sch")) + sorted((ROOT / "examples").glob("*/schematic.kicad_sch"))


def load(path):
    """-> (design, comp_pins, symbol_pins, rails, prompt)"""
    data = read_schematic(Path(path).read_text(encoding="utf-8"))
    parts = [p for p in data["parts"] if not p["ref"].startswith("#")]
    known = {p["ref"] for p in parts}
    comps = [Component(reference=p["ref"], lib_id=p["lib_id"], value=p["value"], footprint=p["footprint"])
             for p in parts]
    symbol_pins = {p["ref"]: list(p["pins"].values()) for p in parts}

    def pin_label(ref, num):
        pin = next((p for p in symbol_pins.get(ref, []) if p["number"] == num), None)
        return pin["name"] if pin and pin["name"] not in ("", "~") else num

    nets, comp_pins = [], {r: {} for r in known}
    for name, conns in data["nets"].items():
        out = []
        for ref, num in conns:
            if ref not in known:
                continue
            label = pin_label(ref, num)
            if label in comp_pins[ref] and comp_pins[ref][label] != name:
                label = num  # two pins share a name but sit on different nets: fall back to the number
            comp_pins[ref][label] = name
            if [ref, label] not in out:
                out.append([ref, label])
        if out:
            nets.append(Net(net=name, connections=out))
    rails = {}
    for n in nets:
        v = rail_voltage(n.net)
        if v is not None:
            rails[n.net] = v
    design = Design(components=comps, nets=nets, rails=rails)
    prompt_file = Path(path).parent / "prompt.txt"
    prompt = prompt_file.read_text(encoding="utf-8").strip() if Path(path).name == "schematic.kicad_sch" and prompt_file.exists() else None
    return design, comp_pins, symbol_pins, rails, prompt


def run(path, full=False):
    design, comp_pins, symbol_pins, rails, prompt = load(path)
    if full:
        from knowledge_store import KnowledgeStore
        from circuitproof_core import CircuitReferee
        ref = CircuitReferee(KnowledgeStore(tempfile.mktemp(suffix=".db")))
        return ref.audit(design, log_mistakes=False, symbol_pins=symbol_pins, prompt=prompt)
    return readiness_rules.all_rules(design, comp_pins, symbol_pins, rails, prompt, Finding)


def main(argv):
    verbose = "-v" in argv
    full = "--full" in argv
    files = [Path(a) for a in argv if not a.startswith("-")] or default_files()
    totals = Counter()
    for path in files:
        name = path.parent.name if path.name == "schematic.kicad_sch" else path.stem
        findings = run(path, full)
        c = Counter(f.status for f in findings)
        totals.update(c)
        print(f"{name:32s} FAIL {c['FAIL']:2d}  WARN {c['WARN']:2d}  PASS {c['PASS']:2d}")
        for f in findings:
            if verbose or f.status != "PASS":
                print(f"    {f.status:4s} {f.rule:13s} {f.message}")
    print(f"{'TOTAL':32s} FAIL {totals['FAIL']:2d}  WARN {totals['WARN']:2d}  PASS {totals['PASS']:2d}")


if __name__ == "__main__":
    main(sys.argv[1:])
