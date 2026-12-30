"""Sheet size: a design that overflows A4 moves to A3 / A2 instead of failing.  python backend/app/sheet_size_test.py"""
import os, shutil, sys, tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from generator import SchematicSynthesizer, SynthesisError, page_bounds

LIBS, OUT = tempfile.mkdtemp(), tempfile.mkdtemp()
Path(LIBS, "Device.kicad_sym").write_text("""(kicad_symbol_lib (version 20241209) (generator "test")
  (symbol "R" (pin_names (offset 0)) (property "Reference" "R" (at 0 0 0))
    (symbol "R_0_1" (rectangle (start -1 -2.5) (end 1 2.5)))
    (symbol "R_1_1"
      (pin passive line (at 0 3.81 270) (length 1.27) (name "~") (number "1"))
      (pin passive line (at 0 -3.81 90) (length 1.27) (name "~") (number "2")))))
""")
passed = 0


def check(cond, label):
    global passed
    assert cond, label
    passed += 1
    print(f"  ok  {label}")


def design(n):
    comps = [{"reference": f"R{i}", "lib_id": "Device:R", "value": "10k", "block": "peripheral"} for i in range(1, n + 1)]
    nets = [{"net": f"N{i}", "connections": [(f"R{i}", "2"), (f"R{i + 1}", "1")]} for i in range(1, n)]
    nets += [{"net": "GND", "connections": [("R1", "1"), (f"R{n}", "2")]}]
    return comps, nets


def paper(path):
    return next(l for l in Path(path).read_text().splitlines() if "(paper" in l).split('"')[1]


def capacity(w, h):
    """How many resistors fit on a sheet, to size the test designs from the real bounds."""
    s = SchematicSynthesizer(OUT, [LIBS])
    s.MIN_X, s.MAX_X, s.MIN_Y, s.MAX_Y, s.ZONES = page_bounds(w, h)
    info, placed = s.lib.get("Device:R"), []
    try:
        while True:
            placed.append(s._place(info, "peripheral", placed)[2])
    except SynthesisError:
        return len(placed)


a4, a3 = capacity(297, 210), capacity(420, 297)
print(f"capacity: A4 {a4} resistors, A3 {a3}")
check(a3 > a4 * 1.8, "A3 holds roughly twice as much as A4")

s = SchematicSynthesizer(OUT, [LIBS])
p, _ = s.synthesize("small.kicad_sch", *design(5))
check(paper(p) == "A4", "a small design stays on A4")

p, _ = s.synthesize("big.kicad_sch", *design(a4 + 10))
check(paper(p) == "A3", "a design too big for A4 moves to A3 instead of failing")

p, _ = s.synthesize("bigger.kicad_sch", *design(a3 + 10))
check(paper(p) == "A2", "a design too big for A3 moves to A2")

p, _ = s.synthesize("small2.kicad_sch", *design(3))
check(paper(p) == "A4", "the next design starts on A4 again")

zones = page_bounds(420, 297)[4]
check(zones["power"][0] == 30 and zones["peripheral"][1] == 420 - 37, "A3 zones span the whole drawing area")
check(page_bounds(297, 210)[4]["mcu"] == (95.0, 180.0), "A4 zones are unchanged")

shutil.rmtree(LIBS); shutil.rmtree(OUT)
print(f"\nall {passed} sheet-size checks passed")
