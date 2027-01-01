"""No tracks under parts: top-layer copper of other nets stays out of the area between a part's pads (under a
resistor, a switch, a module). Run: python backend/app/pcb_body_test.py"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pcb                                        # noqa: E402
import pcb_service as ps                          # noqa: E402
from footprints import FootprintLibrary           # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
EX = lambda d: os.path.join(HERE, "..", "..", "examples", d, "schematic.kicad_sch")   # noqa: E731
passed = 0


def check(cond, msg):
    global passed
    if not cond:
        raise SystemExit(f"FAIL: {msg}")
    passed += 1
    print(f"  ok  {msg}")


def under_parts(res):
    """Top-layer tracks under a part's body (inside its box, off its pads), other than the nets the router allows
    there: a pad in the middle of the part (a module's ground pad) and GND when it becomes a plane."""
    router, parts, hits = res["router"], res["parts"], []
    zones = getattr(router, "body_zones", None)
    if zones is None:                               # the rule was given up: measure against the same boxes
        zones = [(router.body_box(p), set(), p.ref) for p in parts.values() if router.body_box(p)]
    for box, allowed, ref in zones:
        p = parts[ref]
        pads = [router.pad_cu[(ref, i)].shape for i, pad in enumerate(p.fp.pads)
                if pad.kind != "np_thru_hole" and (ref, i) in router.pad_cu]
        for t in router.tracks:
            if "F.Cu" not in t["cu"].layers or t["net"] in allowed:
                continue
            s = t["cu"].shape
            for k in range(21):
                x, y = s.x1 + (s.x2 - s.x1) * k / 20, s.y1 + (s.y2 - s.y1) * k / 20
                # under the body = inside the box (one router grid step in from its edge) and further from every
                # pad than the clearance plus a grid step; a track leaving its own pad may hug that pad
                if box[0] + .2 < x < box[2] - .2 and box[1] + .2 < y < box[3] - .2 and \
                        all(pcb.distance(pcb.Circle(x, y, 0.01), q) > 0.5 for q in pads):
                    hits.append((ref, t["net"]))
                    break
    return hits


lib = FootprintLibrary()
with tempfile.TemporaryDirectory() as tmp:
    for ex in ("02_esp32_imu", "01_stm32_oled", "03_stm32_flash_sensor"):
        nl = ps.netlist_from_schematic(EX(ex), use_kicad_cli=False)
        res = pcb.generate_pcb(nl, os.path.join(tmp, ex + ".kicad_pcb"), ex, fplib=lib)
        st = res["stats"]
        check(st["routed"] == st["connections"] and st["drc_violations"] == 0, f"{ex}: complete and clean")
        hits = under_parts(res)
        relaxed = any("pass under parts" in n for n in res["notes"])
        check(not hits or relaxed, f"{ex}: no top-layer track under a part ({hits[:4]})")
        check(not relaxed, f"{ex}: completed without giving up the rule")

print(f"\nall {passed} body keep-out checks passed")
