"""Silkscreen checks (pcb_silk.py). Run: python backend/app/pcb_silk_test.py"""

import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pcb                                        # noqa: E402
import pcb_service as ps                          # noqa: E402
from footprints import FootprintLibrary           # noqa: E402
from generator import parse_sexpr                 # noqa: E402
from pcb_silk import (PAD_GAP, generated_silk, is_polarized_two_pin, label_conflicts,  # noqa: E402
                      text_box)

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLES = [os.path.join(HERE, "..", "..", "examples", d, "schematic.kicad_sch")
            for d in ("01_stm32_oled", "02_esp32_imu", "03_stm32_flash_sensor")]
passed = 0


def check(cond, msg):
    global passed
    if not cond:
        raise SystemExit(f"FAIL: {msg}")
    passed += 1


# ---- labels on real boards: free of pads, holes, vias, other labels and the edge
with tempfile.TemporaryDirectory() as tmp:
    for path in EXAMPLES:
        nl = ps.netlist_from_schematic(path, use_kicad_cli=False)
        res = pcb.generate_pcb(nl, os.path.join(tmp, "b.kicad_pcb"), "silk_test", fplib=FootprintLibrary())
        r, parts = res["router"], res["parts"]
        name = os.path.basename(os.path.dirname(path))
        check(set(r.labels) == {p.ref for p in parts.values() if [d for d in p.fp.pads if d.num]},
              f"{name}: every part with pads has a label")
        conf = label_conflicts(parts, res["board"], res["holes"], r.labels, [v["at"] for v in r.vias])
        check(not conf, f"{name}: labels collide with nothing ({conf[:3]})")
        check(all(lb.size >= 0.65 for lb in r.labels.values()), f"{name}: labels stay readable (>= 0.65 mm)")
        with open(os.path.join(tmp, "b.kicad_pcb"), encoding="utf-8") as f:
            text = f.read()
        tree = parse_sexpr(text)
        x0, y0, x1, y1 = res["board"]
        for c in tree:
            if isinstance(c, list) and c and c[0] == "gr_text":
                at = next(x for x in c if isinstance(x, list) and x[0] == "at")
                check(x0 < float(str(at[1])) < x1 and y0 < float(str(at[2])) < y1, f"{name}: board name on the board")
        # every footprint's Reference on F.SilkS is upright (angle 0) unless hidden
        for c in tree:
            if not (isinstance(c, list) and c and c[0] == "footprint"):
                continue
            for x in c:
                if isinstance(x, list) and x and x[0] == "property" and str(x[1]) == "Reference":
                    layer = next(y for y in x if isinstance(y, list) and y[0] == "layer")
                    hidden = any(isinstance(y, list) and y[:2] == ["hide", "yes"] for y in x)
                    if str(layer[1]) == "F.SilkS" and not hidden:
                        at = next(y for y in x if isinstance(y, list) and y[0] == "at")
                        check(len(at) < 4 or float(str(at[3])) == 0.0, f"{name}: {x[2]} label upright")

# ---- text box grows with length and size
a, b = text_box(0, 0, "R1", 1.0), text_box(0, 0, "R100", 1.0)
check(b[2] - b[0] > a[2] - a[0], "longer text, wider box")
check(text_box(0, 0, "R1", 0.8)[3] < a[3], "smaller text, shorter box")

# ---- generated footprints: outline clear of pads, polarity and pin-1 marks
lib = FootprintLibrary(dirs=[os.path.join(HERE, "no-such-library")])     # forces generated footprints


def part(ref, lib_id, fp_name, pins):
    return pcb.Part(ref=ref, value="", lib_id=lib_id, fp=lib.resolve(lib_id, fp_name, pins), pin_names={},
                    pin_types={})


def segs(items):
    out = []
    for g in items:
        if g.startswith("(fp_line"):
            n = list(map(float, re.findall(r"-?\d+\.\d+", g.split("(stroke")[0])))
            out.append(((n[0], n[1]), (n[2], n[3]), "width 0.2" in g))
    return out


def seg_box_gap(s, e, box):
    """Distance from an axis-aligned segment to an axis-aligned box."""
    sx0, sx1 = sorted((s[0], e[0]))
    sy0, sy1 = sorted((s[1], e[1]))
    dx = max(box[0] - sx1, sx0 - box[2], 0)
    dy = max(box[1] - sy1, sy0 - box[3], 0)
    return (dx * dx + dy * dy) ** 0.5


soic = part("U5", "Amplifier_Operational:LM358", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", [str(i) for i in range(1, 9)])
items = generated_silk(soic)
check(any(g.startswith("(fp_circle") for g in items), "SOIC: pin-1 dot")
check(len(segs(items)) >= 2, "SOIC: body outline")
for s, e, _ in segs(items):
    for pd in soic.fp.pads:
        hw, hh = pd.w / 2, pd.h / 2
        gap = seg_box_gap(s, e, (pd.x - hw, pd.y - hh, pd.x + hw, pd.y + hh))
        check(gap >= PAD_GAP - 1e-6, f"SOIC: outline clear of pad {pd.num} ({gap:.3f} mm)")
dot = next(g for g in items if g.startswith("(fp_circle"))
cx = float(re.search(r"center (-?\d+\.\d+)", dot).group(1))
p1 = next(pd for pd in soic.fp.pads if pd.num == "1")
check((cx < p1.x) == (p1.x < 0), "SOIC: pin-1 dot on pin 1's outer side")

led = part("D1", "Device:LED", "LED_SMD:LED_0805_2012Metric", ["1", "2"])
check(is_polarized_two_pin(led) == "diode", "LED recognised as polarized (cathode = pad 1)")
bars = [s for s in segs(generated_silk(led)) if s[2]]
k = next(pd for pd in led.fp.pads if pd.num == "1")
check(bars and all(abs(s[0][0] - k.x) < abs(s[0][0] - (-k.x)) for s in bars), "LED: cathode bar beside pad 1")

cap = part("C9", "Device:C_Polarized", "Capacitor_SMD:CP_Elec_4x5.4", ["1", "2"])
check(is_polarized_two_pin(cap) == "cap+", "polarized capacitor recognised")
plus = segs(generated_silk(cap))
check(sum(1 for s, e, _ in plus if abs(abs(e[0] - s[0]) - 0.6) < 1e-6 or abs(abs(e[1] - s[1]) - 0.6) < 1e-6) >= 2, "polarized cap: '+' mark")

res_ = part("R1", "Device:R", "Resistor_SMD:R_0805_2012Metric", ["1", "2"])
check(is_polarized_two_pin(res_) is None, "resistor: no polarity mark")

print(f"All {passed} silkscreen checks passed")
