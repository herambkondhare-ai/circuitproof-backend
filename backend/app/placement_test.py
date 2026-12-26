"""
Offline placement tests for the PCB generator:  python backend/app/placement_test.py

A synthetic board (STM32 + crystal + decoupling caps, ESP32-style module with an antenna keep-out, USB-C with a
slotted shell, pin header, regulator) is placed, routed and written; the test checks part classification, edge
placement with the right side outward, keep-outs, decap / crystal distances, mounting holes, slots and the SVG.
Footprints with edge_side / keepouts are built here, so this does not depend on footprints.py having them.
"""

import math
import os
import re
import statistics
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pcb
from design import is_ground_net
from footprints import Footprint, FootprintLibrary, Pad, generate
from pcb import SIDE_VEC, Part, Rules, classify, generate_pcb, is_supply, out_of, render_svg
from pcb_geometry import Capsule, Circle, Rect, distance

passed = 0


def check(cond, label):
    global passed
    if not cond:
        raise AssertionError(label)
    passed += 1
    print(f"  ok  {label}")


# ------------------------------------------------------------------ test footprints
def esp_module():
    """18 x 25.5 mm module, pads on three sides, antenna (18 x 6.7 mm keep-out) at the top (-Y)."""
    pads, k = [], 1
    for i in range(14):
        pads.append(Pad(str(k), "smd", "rect", -8.75, -5.26 + i * 1.27, 1.5, 0.9)); k += 1
    for i in range(10):
        pads.append(Pad(str(k), "smd", "rect", -5.715 + i * 1.27, 12.0, 0.9, 1.5)); k += 1
    for i in range(14):
        pads.append(Pad(str(k), "smd", "rect", 8.75, 11.25 - i * 1.27, 1.5, 0.9)); k += 1
    fp = Footprint("Test:ESP32-WROOM-32", pads, (-9.75, -13.0, 9.75, 12.75), source="generated")
    setattr(fp, "edge_side", "top")
    setattr(fp, "keepouts", [(-9.25, -13.0, 9.25, -6.255)])
    return fp


def usb_c():
    """Power-only USB-C receptacle: pads at the back (-Y), plug opening at the bottom (+Y), slotted shell tabs."""
    pads = [Pad(str(i + 1), "smd", "rect", -2.5 + i, -3.0, 0.6, 1.2) for i in range(6)]
    pads.append(Pad("S1", "thru_hole", "oval", -4.3, 0.5, 1.0, 2.1, drill=0.6))
    pads.append(Pad("S1", "thru_hole", "oval", 4.3, 0.5, 1.0, 2.1, drill=0.6))
    for p in pads[-2:]:
        setattr(p, "slot", (0.6, 1.7))
    fp = Footprint("Test:USB_C_PowerOnly", pads, (-5.0, -4.0, 5.0, 4.0), source="generated")
    setattr(fp, "edge_side", "bottom")
    setattr(fp, "keepouts", [])
    return fp


class TestLibrary(FootprintLibrary):
    def __init__(self, custom):
        super().__init__([])
        self.custom = custom

    def resolve(self, lib_id, symbol_footprint="", pin_numbers=(), explicit=""):
        if explicit in self.custom:
            return self.custom[explicit]()
        return super().resolve(lib_id, symbol_footprint, pin_numbers, explicit)


def part(ref, lib_id, footprint, pins, value=""):
    return {"ref": ref, "lib_id": lib_id, "value": value or ref, "footprint": footprint,
            "pins": {str(n): {"name": nm, "type": t} for n, (nm, t) in pins.items()}}


def netlist():
    P, I, O = "power_in", "input", "passive"
    mcu_pins = {1: ("VBAT", P), 9: ("VDDA", P), 24: ("VDD", P), 36: ("VDD", P), 48: ("VDD", P),
                8: ("VSSA", P), 23: ("VSS", P), 35: ("VSS", P), 47: ("VSS", P), 5: ("OSC_IN", I), 6: ("OSC_OUT", O),
                30: ("PA9", O), 31: ("PA10", I), 42: ("PB6", O), 43: ("PB7", O), 10: ("PA0", I)}
    parts = [
        part("U1", "MCU_ST_STM32F1:STM32F103C8Tx", "Package_QFP:LQFP-48_7x7mm_P0.5mm", mcu_pins),
        part("U2", "RF_Module:ESP32-WROOM-32", "Test:ESP", {1: ("GND", P), 2: ("3V3", P), 34: ("RXD0", I),
                                                           35: ("TXD0", O), 3: ("EN", I)}),
        part("U5", "Connector:USB_C_Receptacle_PowerOnly_6P", "Test:USBC",
             {1: ("GND", P), 2: ("VBUS", P), 3: ("CC1", O), 4: ("CC2", O), 5: ("VBUS", P), 6: ("GND", P)}),
        part("U3", "Regulator_Linear:AMS1117-3.3", "Package_TO_SOT_SMD:SOT-223-3_TabPin2",
             {1: ("GND", P), 2: ("VO", P), 3: ("VI", P)}),
        part("Y1", "Device:Crystal_GND24", "Crystal:Crystal_SMD_3225-4Pin_3.2x2.5mm",
             {1: ("1", O), 2: ("2", O), 3: ("3", O), 4: ("4", O)}),
        part("J2", "Connector_Generic:Conn_01x04", "", {1: ("1", O), 2: ("2", O), 3: ("3", O), 4: ("4", O)}),
    ]
    two = {1: ("~", O), 2: ("~", O)}
    for ref in ("C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8"):
        parts.append(part(ref, "Device:C", "", two))
    for ref in ("R1", "R2", "R3", "R4", "R5"):
        parts.append(part(ref, "Device:R", "", two))
    nets = {
        "+3V3": [("U1", "1"), ("U1", "9"), ("U1", "24"), ("U1", "36"), ("U1", "48"), ("U2", "2"), ("U3", "2"),
                 ("C1", "1"), ("C2", "1"), ("C3", "1"), ("C4", "1"), ("C8", "1"), ("J2", "1"), ("R3", "2"),
                 ("R4", "2"), ("R5", "2")],
        "GND": [("U1", "8"), ("U1", "23"), ("U1", "35"), ("U1", "47"), ("U2", "1"), ("U5", "1"), ("U5", "6"),
                ("U3", "1"), ("Y1", "2"), ("Y1", "4"), ("C1", "2"), ("C2", "2"), ("C3", "2"), ("C4", "2"),
                ("C5", "2"), ("C6", "2"), ("C7", "2"), ("C8", "2"), ("J2", "2"), ("R1", "2"), ("R2", "2")],
        "+5V": [("U5", "2"), ("U5", "5"), ("U3", "3"), ("C7", "1")],
        "OSC_IN": [("U1", "5"), ("Y1", "1"), ("C5", "1")],
        "OSC_OUT": [("U1", "6"), ("Y1", "3"), ("C6", "1")],
        "CC1": [("U5", "3"), ("R1", "1")],
        "CC2": [("U5", "4"), ("R2", "1")],
        "ESP_RX": [("U1", "30"), ("U2", "34")],
        "ESP_TX": [("U1", "31"), ("U2", "35")],
        "ESP_EN": [("U2", "3"), ("R5", "1"), ("U1", "10")],
        "SCL": [("U1", "42"), ("J2", "4"), ("R3", "1")],
        "SDA": [("U1", "43"), ("J2", "3"), ("R4", "1")],
    }
    return {"parts": parts, "nets": nets}


def outward_side(p, local_side):
    """Board side a footprint-local side points to after the part's rotation."""
    bx, by = p.xform(*SIDE_VEC[local_side], at=(0, 0))
    return next(s for s, v in SIDE_VEC.items() if abs(v[0] - bx) < 1e-6 and abs(v[1] - by) < 1e-6)


def board_side_value(board, side):
    x0, y0, x1, y1 = board
    return {"left": -x0, "top": -y0, "right": x1, "bottom": y1}[side]


# ------------------------------------------------------------------ tests
def test_classification():
    fp2 = generate("Resistor_SMD:R_0805_2012Metric")
    fp6 = generate("Package_SO:SOIC-8_3.9x4.9mm_P1.27mm")

    def kind(ref, lib_id, fp=fp6, name=None):
        return classify(ref, lib_id, fp.name if name is None else name, len(fp.pads), len([p for p in fp.pads if p.num]))
    check(kind("U3", "Connector:USB_C_Receptacle_PowerOnly_6P") == "connector", "USB-C named U3 is a connector")
    check(kind("B1", "Device:Battery_Cell", fp2) == "connector", "battery named B1 is a connector")
    check(kind("BT1", "Connector:Barrel_Jack") == "connector", "barrel jack is a connector")
    check(kind("XTAL1", "Device:Crystal_GND23") == "crystal", "crystal named XTAL1 is a crystal")
    check(kind("U2", "Device:Crystal_GND24", fp6, "Crystal:Crystal_SMD_3225-4Pin_3.2x2.5mm") == "crystal",
          "crystal named U2 is a crystal")
    check(kind("X1", "Oscillator:ASE-xxxMHz") == "crystal", "oscillator is placed like a crystal")
    check(kind("U1", "RF_Module:ESP32-WROOM-32") == "module", "ESP32 module is an antenna module")
    check(kind("M1", "MyLib:Thing", fp6, "RF_Module:ESP32-WROOM-32D") == "module", "module by footprint library")
    check(kind("R7", "Device:R", fp2) == "passive" and kind("D3", "Device:LED", fp2) == "passive", "R/LED passive")
    check(kind("SW1", "Switch:SW_Push") == "switch", "switch by library")
    check(kind("U4", "MCU_ST_STM32F1:STM32F103C8Tx") == "ic", "MCU is an IC")
    check(kind("Y1", "", fp2, "") == "crystal" and kind("J5", "", fp6, "") == "connector" and
          kind("R1", "", fp2, "") == "passive", "reference letter is the fallback for unknown symbols")
    hole = Footprint("MountingHole:MountingHole_3.2mm_M3", [Pad("", "np_thru_hole", "circle", 0, 0, 3.2, 3.2,
                                                                drill=3.2)], (-3.45, -3.45, 3.45, 3.45))
    check(classify("H1", "Mechanical:MountingHole", hole.name, 1, 0) == "hole", "mounting hole symbol")
    p = Part("U9", "", "Connector:USB_C_Receptacle", fp6, {}, {})
    check(p.kind == "connector" and p.edge_part, "Part.kind uses the lib_id")
    m = Part("U8", "", "RF_Module:ESP32-WROOM-32", esp_module(), {}, {})
    check(m.kind == "ic" and m.edge_part and m.category == "module", "module: kind ic, placed on the edge")


def test_board(tmp):
    lib = TestLibrary({"Test:ESP": esp_module, "Test:USBC": usb_c})
    out = os.path.join(tmp, "place.kicad_pcb")
    res = generate_pcb(netlist(), out, project="placement_test", rules=Rules(), fplib=lib)
    parts, board, holes, router, st = res["parts"], res["board"], res["holes"], res["router"], res["stats"]
    print(f"      board {st['board_mm']} mm, {st['completion_pct']}% routed, profile {st['placement_profile']}, "
          f"{st['seconds']} s")
    check(st["drc_violations"] == 0, "no clearance violations")
    check(st["completion_pct"] == 100.0, f"board routes completely ({st['routed']}/{st['connections']})")
    x0, y0, x1, y1 = board

    def edge_mm(p):
        b = p.courtyard()
        return min(b[0] - x0, b[1] - y0, x1 - b[2], y1 - b[3])

    # ---- edge parts flush with the outline, the right side outward
    esp, usb, hdr = parts["U2"], parts["U5"], parts["J2"]
    side = outward_side(esp, "top")
    check(esp.edge == side, f"ESP32 module sits on the {side} edge with its antenna end outward")
    check(abs(out_of(esp.courtyard(), side) - board_side_value(board, side)) < 0.01,
          "antenna end flush with the board outline")
    side = outward_side(usb, "bottom")
    check(usb.edge == side and abs(out_of(usb.courtyard(), side) - board_side_value(board, side)) < 0.01,
          f"USB-C plug opening faces the {side} edge, flush")
    check(hdr.kind == "connector" and edge_mm(hdr) <= 1.0, f"pin header on the edge ({edge_mm(hdr):.2f} mm)")
    pads_x = {round(hdr.pad_shape(pd).bbox()[0], 3) for pd in hdr.fp.pads}
    vertical_row = len(pads_x) == 1
    check(hdr.edge in (("left", "right") if vertical_row else ("top", "bottom")),
          "header's pin row runs along its edge")
    for p in (esp, usb, hdr):
        for pd in p.fp.pads:
            if pd.kind != "np_thru_hole":
                b = p.pad_shape(pd).bbox()
                assert min(b[0] - x0, b[1] - y0, x1 - b[2], y1 - b[3]) >= Rules().edge_clearance - 1e-6
    check(True, "edge parts' copper keeps the edge clearance")

    # ---- keep-outs: no other part, no copper
    kos = esp.keepout_boxes()
    check(len(kos) == 1, "module keep-out transformed to the board")
    others = [p for p in parts.values() if p is not esp]
    check(not any(pcb._overlap(k, p.courtyard()) for k in kos for p in others), "no part in the antenna keep-out")
    rect = [Rect((k[0] + k[2]) / 2, (k[1] + k[3]) / 2, (k[2] - k[0]) / 2, (k[3] - k[1]) / 2) for k in kos]
    cu = [t["cu"].shape for t in router.tracks] + [v["cu"].shape for v in router.vias]
    cu += [p.pad_shape(pd) for p in others for pd in p.fp.pads]
    check(all(distance(r, s) > 0 for r in rect for s in cu), "no track, via or pad in the antenna keep-out")
    text = open(out, encoding="utf-8").read()
    zone = re.search(r'\(zone \(net 0\) \(net_name ""\) \(layers "F.Cu" "B.Cu"\)[^\n]*"U2 keep-out"(.|\n)*?'
                     r'\(polygon \(pts ([^)]*\)[^)]*\)[^)]*\)[^)]*\))', text)
    check(zone is not None and "(footprints not_allowed)" in text and "(tracks not_allowed)" in text,
          "keep-out written as a rule area in the footprint")
    xy = [tuple(map(float, m)) for m in re.findall(r"\(xy ([\d.-]+) ([\d.-]+)\)", zone.group(2))]
    k = kos[0]
    check(abs(min(x for x, _ in xy) - k[0]) < 1e-3 and abs(max(y for _, y in xy) - k[3]) < 1e-3,
          "rule area in board coordinates")

    # ---- decoupling caps at their supply pin
    ics = [p for p in parts.values() if p.kind == "ic"]
    dists = []
    for c in parts.values():
        nets = set(c.pad_net.values())
        if not c.ref.startswith("C") or len(nets) != 2 or not all(is_supply(n) for n in nets):
            continue
        rail = next(n for n in nets if not is_ground_net(n))
        ci = next(i for i, n in c.pad_net.items() if n == rail)
        q = pcb.router_pad_xy(parts, c.ref, ci)
        d, ic = min((math.dist(q, pcb.router_pad_xy(parts, ic.ref, i)), ic.ref) for ic in ics
                    for i, n in ic.pad_net.items() if n == rail)
        dists.append((round(d, 2), c.ref, ic))
    print("      decap distances:", sorted(dists))
    check(len(dists) == 6, "6 decoupling caps found")
    # 5 caps on +3V3 share 7 supply pins; one ends up beside a crowded pin row, slightly further out
    check(sum(d <= 2.5 for d, _, _ in dists) >= 5, "decoupling caps within 2.5 mm of their supply pin (5 of 6)")
    check(all(d <= 3.2 for d, _, _ in dists), "no decoupling cap further than 3.2 mm")
    check(statistics.median(d for d, _, _ in dists) <= 2.3, "median decap distance <= 2.3 mm")
    for d, ref, ic in dists:                        # rail pad towards the pin: the ground pad is further away
        c = parts[ref]
        rail = next(n for n in set(c.pad_net.values()) if not is_ground_net(n))
        pin = min((pcb.router_pad_xy(parts, ic, i) for i, n in parts[ic].pad_net.items() if n == rail),
                  key=lambda q: math.dist(q, pcb.router_pad_xy(parts, ref, next(i for i, n in c.pad_net.items()
                                                                                    if n == rail))))
        gi = next(i for i, n in c.pad_net.items() if n != rail)
        assert math.dist(pcb.router_pad_xy(parts, ref, gi), pin) > d, f"{ref} ground pad faces the pin"
    check(True, "every decoupling cap has its rail pad (not ground) towards the pin")
    y = parts["Y1"]
    mcu = parts["U1"]
    xd = max(min(math.dist(pcb.router_pad_xy(parts, "Y1", i), pcb.router_pad_xy(parts, "U1", k))
                 for k, m in mcu.pad_net.items() if m == n) for i, n in y.pad_net.items() if not is_supply(n))
    check(xd <= 5.0, f"crystal within 5 mm of the oscillator pins ({xd:.2f} mm)")

    # ---- mounting holes
    check(len(holes) == 4, "4 mounting holes")
    for hx, hy, r in holes:
        assert min(hx - x0, hy - y0, x1 - hx, y1 - hy) >= 3.0, "hole too close to the edge"
        for p in parts.values():
            assert pcb._pt_box(hx, hy, p.courtyard()) >= 3.45, f"hole near {p.ref}"
            assert all(pcb._pt_box(hx, hy, k) >= 3.45 for k in p.keepout_boxes())
        hole = Circle(hx, hy, r)
        assert all(distance(hole, s) >= Rules().clearance for s in
                   [t["cu"].shape for t in router.tracks] + [v["cu"].shape for v in router.vias])
    check(True, "holes clear of courtyards, keep-outs, tracks and vias")
    check(text.count("MountingHole_3.2mm_M3") == 4, "holes written to the board file")

    # ---- slots and the SVG
    check(text.count("(drill oval 0.6 1.7)") == 2, "slotted shell pads written as oval drills")
    hs = usb.hole_shape(usb.fp.pads[-1])
    check(isinstance(hs, Capsule) and abs(math.dist((hs.x1, hs.y1), (hs.x2, hs.y2)) - 1.1) < 1e-6 and
          abs(hs.r - 0.3) < 1e-9, "slot drill shape follows the slot and the part rotation")
    check("<svg" in res["svg"] and "keep-out" in res["svg"], "SVG drawn (oval pads, slots, keep-out)")

    # ---- holes off
    res2 = generate_pcb(netlist(), os.path.join(tmp, "noholes.kicad_pcb"), rules=Rules(mounting_holes=False,
                                                                                        route_time_s=5), fplib=lib)
    check(res2["holes"] == [] and "MountingHole" not in open(os.path.join(tmp, "noholes.kicad_pcb")).read(),
          "rules.mounting_holes=False leaves the holes out")


def test_slot_router_and_svg(tmp):
    """Plated oval pad taller than wide (USB-C shell tab) and an NPTH slot: SVG + router + writer."""
    pads = [Pad("1", "thru_hole", "oval", 0, 0, 1.0, 2.1, drill=0.6), Pad("2", "smd", "rect", 3, 0, 1, 1),
            Pad("", "np_thru_hole", "oval", -3, 0, 1.0, 2.0, drill=1.0)]
    setattr(pads[0], "slot", (0.6, 1.7))
    setattr(pads[2], "slot", (1.0, 2.0))
    fp = Footprint("Test:Tab", pads, (-4, -1.5, 4, 1.5), source="generated")
    p = Part("J1", "", "Connector:Test", fp, {"1": "", "2": ""}, {})
    p.x, p.y, p.rot, p.placed = 105, 105, 90, True
    rules = Rules(mounting_holes=False)
    router = pcb.Router({"J1": p}, {}, (100, 100, 110, 110), rules, [])
    router.reset()
    hole = next(c for c in router.index.items if c.kind == "hole")
    check(isinstance(hole.shape, Capsule) and abs(hole.shape.x2 - hole.shape.x1) > 0.9,
          "NPTH slot is a capsule in the router, turned with the part")
    svg = render_svg({"J1": p}, router, (100, 100, 110, 110), [])
    check(svg.startswith("<svg"), "SVG renders a plated oval pad taller than wide")
    path = os.path.join(tmp, "slot.kicad_pcb")
    pcb.write_kicad_pcb(path, "t", {"J1": p}, router, (100, 100, 110, 110), [], rules)
    t = open(path).read()
    check("(drill oval 0.6 1.7)" in t and "np_thru_hole oval" in t and "(drill oval 1 2)" in t,
          "writer emits (drill oval w h) for plated and NPTH slots")


def test_selftest_pcb(tmp):
    import selftest
    selftest.pcb_checks(tmp)
    check(True, "selftest PCB checks pass")


def main():
    tmp = tempfile.mkdtemp()
    print("\nPlacement tests")
    test_classification()
    test_slot_router_and_svg(tmp)
    test_board(tmp)
    test_selftest_pcb(tmp)
    print(f"\nAll {passed} checks passed.")


if __name__ == "__main__":
    main()
