"""
Offline tests for footprints.py and the footprint choice in pcb_service.py:  python backend/app/footprints_test.py
No KiCad, no network: footprints are drawn from their names; library loading is tested on small synthetic files.
"""

import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import footprints as F
from footprints import FootprintLibrary, choose_footprint, default_footprint, footprint_from_filters, generate

passed = 0


def check(cond, label):
    global passed
    if not cond:
        raise AssertionError(label)
    passed += 1
    print(f"  ok  {label}")


def near(a, b, tol=0.02):
    return abs(a - b) <= tol


def size(fp):
    x0, y0, x1, y1 = fp.courtyard
    return x1 - x0, y1 - y0


def pad(fp, num):
    return next(p for p in fp.pads if p.num == num)


def contains(outer, inner):
    return outer[0] <= inner[0] + 1e-6 and outer[1] <= inner[1] + 1e-6 and \
        outer[2] >= inner[2] - 1e-6 and outer[3] >= inner[3] - 1e-6


def pads_inside_courtyard(fp):
    x0, y0, x1, y1 = fp.courtyard
    return all(x0 <= p.x - p.extent()[0] + 1e-6 and p.x + p.extent()[0] <= x1 + 1e-6 and
               y0 <= p.y - p.extent()[1] + 1e-6 and p.y + p.extent()[1] <= y1 + 1e-6 for p in fp.pads)


def test_dip_sip():
    fp = generate("Package_DIP:DIP-8_W7.62mm")
    check(fp is not None and fp.source == "generated" and len(fp.pads) == 8, "DIP-8 drawn, 8 pads")
    check(all(p.kind == "thru_hole" and near(p.drill, 0.8) and near(p.w, 1.6) for p in fp.pads), "DIP-8 is THT, 0.8 drill, 1.6 pads")
    check((pad(fp, "1").x, pad(fp, "1").y) == (0, 0) and pad(fp, "1").shape == "rect", "DIP pin 1 square at origin")
    check(near(pad(fp, "4").y, 7.62) and near(pad(fp, "5").x, 7.62) and near(pad(fp, "5").y, 7.62)
          and near(pad(fp, "8").x, 7.62) and near(pad(fp, "8").y, 0), "DIP numbering down the left, up the right")
    w, h = size(fp)
    check(near(w, 9.8, 0.2) and near(h, 10.7, 0.2), f"DIP-8 courtyard ~9.8 x 10.7 mm ({w:.2f} x {h:.2f})")
    check(near(pad(generate("Package_DIP:DIP-28_W15.24mm"), "28").x, 15.24)
          and len(generate("Package_DIP:DIP-28_W15.24mm").pads) == 28, "DIP-28 W15.24")
    check(near(pad(generate("Package_DIP:DIP-16_W10.16mm"), "9").x, 10.16), "DIP-16 W10.16")
    check(near(generate("Package_DIP:DIP-8_W7.62mm_LongPads").pads[0].w, 2.4), "DIP LongPads")
    s = generate("Package_SIP:SIP-8_19x3mm_P2.54mm")
    check(len(s.pads) == 8 and all(p.kind == "thru_hole" for p in s.pads), "SIP-8 THT, 8 pads")
    check(all(near(pad(s, str(i + 1)).x, i * 2.54) and near(pad(s, str(i + 1)).y, 0) for i in range(8)), "SIP-8 2.54 pitch in a row")
    w, h = size(s)
    check(near(w, 19.5, 0.5) and h < 4.0, f"SIP-8 19x3 body ({w:.2f} x {h:.2f})")


def test_lga():
    fp = generate("Package_LGA:Bosch_LGA-8_2.5x2.5mm_P0.65mm_ClockwisePinNumbering")
    check(fp is not None and len(fp.pads) == 8 and all(p.kind == "smd" for p in fp.pads), "Bosch LGA-8 drawn, 8 SMD pads")
    check(fp.pad_numbers() == {str(i) for i in range(1, 9)}, "LGA-8 pads 1..8")
    ys = sorted(pad(fp, str(i)).y for i in range(1, 5))
    check(all(near(b - a, 0.65) for a, b in zip(ys, ys[1:])), "LGA-8 0.65 mm pitch")
    w, h = size(fp)
    check(2.5 <= w <= 3.6 and 2.5 <= h <= 3.6, f"LGA-8 courtyard ~3 x 3 mm ({w:.2f} x {h:.2f})")
    # clockwise (top view): pins 1->4 go down one side, 5->8 come back up the other, pin 1 on the +X side here
    p1, p4, p5 = pad(fp, "1"), pad(fp, "4"), pad(fp, "5")
    check(p1.x > 0 and p1.y < p4.y and p5.x < 0, "LGA-8 numbering is clockwise (mirror of the usual)")
    ccw = generate("Package_LGA:LGA-8_2.5x2.5mm_P0.65mm")
    check(pad(ccw, "1").x < 0, "plain LGA numbers counter-clockwise from the top-left")
    b = generate("Package_LGA:Bosch_LGA-8_2x2.5mm_P0.65mm_ClockwisePinNumbering")
    check(len(b.pads) == 8 and size(b)[0] < size(b)[1], "BMP280 LGA-8 2x2.5")
    l14 = generate("Package_LGA:Bosch_LGA-14_3x2.5mm_P0.5mm")
    check(len(l14.pads) == 14 and len({(p.x, p.y) for p in l14.pads}) == 14, "Bosch LGA-14 3x2.5 (BMI160) 14 distinct pads")
    check(len(generate("Package_DFN_QFN:InvenSense_QFN-24_3x3mm_P0.4mm").pads) == 24, "InvenSense QFN-24 still drawn")
    for f in (fp, b, l14):
        check(_no_pad_overlap(f), f"{f.name.split(':')[1][:30]}: pads do not overlap")


def _no_pad_overlap(fp, gap=0.1):
    smd = [p for p in fp.pads if p.kind != "np_thru_hole"]
    for i, a in enumerate(smd):
        for c in smd[i + 1:]:
            if (a.x, a.y) == (c.x, c.y):
                continue  # KiCad stacks pads that share a land (USB-C A1/B12)
            ax, ay = a.extent()
            cx, cy = c.extent()
            if abs(a.x - c.x) < ax + cx + gap and abs(a.y - c.y) < ay + cy + gap:
                return False
    return True


def test_crystals():
    c = generate("Crystal:Crystal_SMD_3225-4Pin_3.2x2.5mm")
    check(len(c.pads) == 4 and all(p.kind == "smd" for p in c.pads), "3225 4-pin crystal")
    w, h = size(c)
    check(3.4 <= w <= 4.5 and 3.0 <= h <= 3.8, f"3225 courtyard ({w:.2f} x {h:.2f})")
    hc = generate("Crystal:Crystal_SMD_HC49-SD")
    check(len(hc.pads) == 2 and all(p.kind == "smd" for p in hc.pads) and 13 <= size(hc)[0] <= 15, "HC49-SD SMD 2 pads")
    c5 = generate("Crystal:Crystal_SMD_5032-2Pin_5.0x3.2mm")
    check(c5.pad_numbers() == {"1", "2"} and near(pad(c5, "2").x - pad(c5, "1").x, 3.7), "5032-2Pin")
    u = generate("Crystal:Crystal_HC49-U_Vertical")
    check(all(p.kind == "thru_hole" for p in u.pads) and near(pad(u, "2").x - pad(u, "1").x, 4.88), "HC49-U THT 4.88 mm")
    check(generate("Crystal:Crystal_SMD_3215-2Pin_3.2x1.5mm").pad_numbers() == {"1", "2"}, "3215 watch crystal")


def test_connectors():
    j = generate("Connector_BarrelJack:BarrelJack_Horizontal")
    check(j.pad_numbers() == {"1", "2", "3"} and all(p.kind == "thru_hole" for p in j.pads), "barrel jack THT 3 pads")
    check(all(p.slot for p in j.pads) and pad(j, "1").slot == (1.0, 3.0), "barrel jack pads have slotted drills")
    w, h = size(j)
    check(14 <= w <= 17 and 9 <= h <= 12.5, f"barrel jack ~14.5 x 9 body ({w:.2f} x {h:.2f})")
    check(j.edge_side == "left" and j.courtyard[0] < -13.5, "barrel jack opening (-X) must face the edge")

    u = generate(F.USBC_16P)
    nums = {"A1", "A4", "A5", "A6", "A7", "A8", "A9", "A12", "B1", "B4", "B5", "B6", "B7", "B8", "B9", "B12", "S1"}
    check(u.pad_numbers() == nums, "USB-C 16P pad names = symbol pins (A1..B12, S1)")
    check((pad(u, "A1").x, pad(u, "A1").y) == (pad(u, "B12").x, pad(u, "B12").y), "A1/B12 share a land (stacked pads)")
    sig = sorted(p.x for p in u.pads if p.kind == "smd" and near(p.w, 0.3))
    check(len(sig) == 8 and all(near(b - a, 0.5) for a, b in zip(sig, sig[1:])), "USB-C signal pads 0.5 mm pitch")
    check(sum(p.kind == "thru_hole" for p in u.pads) == 4 and sum(p.kind == "np_thru_hole" for p in u.pads) == 2,
          "USB-C 16P: 4 plated shell slots + 2 NPTH pegs")
    check(all(p.slot for p in u.pads if p.kind == "thru_hole"), "USB-C shell pads are slots")
    check(u.edge_side == "bottom", "USB-C opening (+Y) must face the edge")
    w, h = size(u)
    check(9.5 <= w <= 11.5 and 8.5 <= h <= 10.5, f"USB-C courtyard ~10.6 x 9.4 ({w:.2f} x {h:.2f})")
    p6 = generate(F.USBC_6P)
    check({n for n in p6.pad_numbers()} == {"A5", "A9", "A12", "B5", "B9", "B12", "S1"}, "USB-C 6P pad names = symbol pins")
    check(p6.edge_side == "bottom" and _no_pad_overlap(p6) and _no_pad_overlap(u), "USB-C 6P edge side, no overlaps")
    check(generate("Connector_USB:USB_C_Receptacle_GCT_USB4105-xx-A_16P_TopMnt_Horizontal").pad_numbers() == nums,
          "GCT USB4105 16P")
    o = generate("Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical")
    check(len(o.pads) == 4 and all(p.kind == "thru_hole" for p in o.pads), "4-pin OLED module header")


def test_modules():
    e = generate("RF_Module:ESP32-WROOM-32")
    check(e is not None and len(e.pads) == 39 and e.pad_numbers() == {str(i) for i in range(1, 40)},
          "ESP32-WROOM-32: 38 pins + ground pad 39")
    check(all(p.kind == "smd" for p in e.pads), "ESP32 module is SMD")
    left = [pad(e, str(i)) for i in range(1, 15)]
    check(all(near(p.x, -8.75) for p in left) and all(near(b.y - a.y, 1.27) for a, b in zip(left, left[1:])),
          "ESP32 pins 1-14 down the left at 1.27 mm")
    check(all(near(pad(e, str(i)).y, pad(e, "15").y) for i in range(15, 25)), "ESP32 pins 15-24 along the bottom")
    check(near(pad(e, "25").x, 8.75) and pad(e, "38").y < pad(e, "25").y, "ESP32 pins 25-38 up the right")
    check(pad(e, "39").w >= 4 and pad(e, "39").h >= 4, "ESP32 exposed ground pad")
    fx0, fy0, fx1, fy1 = e.full_courtyard or e.courtyard
    w, h = fx1 - fx0, fy1 - fy0
    check(18 <= w <= 20.5 and 25.5 <= h <= 28, f"ESP32 full courtyard ~18 x 25.5 + pads ({w:.2f} x {h:.2f})")
    # the antenna hangs past the board edge: the on-board courtyard stops 1 mm beyond the pads
    check(e.overhang > 3 and e.courtyard[1] > fy0, "ESP32 antenna end allowed off the board")
    top_pad = min(p.y - p.h / 2 for p in e.pads if p.kind != "np_thru_hole")
    check(e.courtyard[1] <= top_pad - 1.0 + 1e-6, "board edge at least 1 mm beyond the ESP32 pads")
    check(e.edge_side == "top" and len(e.keepouts) == 1, "ESP32 antenna end (top) faces the edge, keep-out set")
    k = e.keepouts[0]
    check(contains(e.courtyard, k) and k[2] - k[0] >= 17.5,
          f"on-board part of the antenna keep-out spans the module, inside the courtyard {k}")
    check(all(not (k[0] < p.x < k[2] and k[1] < p.y < k[3]) for p in e.pads), "no pad inside the antenna keep-out")
    check(len(generate("RF_Module:ESP32-WROOM-32D").pads) == 39 and generate("RF_Module:ESP32-WROOM-32E").edge_side == "top",
          "WROOM-32D / 32E")
    s3 = generate("RF_Module:ESP32-S3-WROOM-1")
    check(len(s3.pads) == 41 and s3.edge_side == "top", "ESP32-S3-WROOM-1: 40 pins + pad 41")
    ext = generate("RF_Module:ESP32-WROOM-32U")
    check(ext.edge_side is None and not ext.keepouts and size(ext)[1] < 22, "WROOM-32U (external antenna): no keep-out")
    n = generate("Module:Arduino_Nano")
    check(len(n.pads) == 30 and all(p.kind == "thru_hole" for p in n.pads), "Arduino Nano 2x15 THT")
    check(near(pad(n, "15").y, 35.56) and near(pad(n, "16").x, 15.24) and near(pad(n, "16").y, 35.56)
          and near(pad(n, "30").y, 0), "Nano numbering 1-15 down, 16-30 up, rows 15.24 apart")
    w, h = size(n)
    check(17.5 <= w <= 19.5 and 42 <= h <= 46, f"Nano courtyard ~18 x 43 ({w:.2f} x {h:.2f})")
    d = generate("Display:OLED-128O064D")
    check(d.pad_numbers() == {str(i) for i in range(1, 31)} and size(d)[0] > 26, "OLED-128O064D 30 pads + panel")


def test_small_parts():
    for name, n in (("LED_SMD:LED_0805_2012Metric", 2), ("LED_SMD:LED_1206_3216Metric", 2), ("LED_THT:LED_D3.0mm", 2),
                    ("LED_THT:LED_D5.0mm", 2), ("LED_SMD:LED_Cree-XP", 3), ("Package_TO_SOT_THT:TO-220-3_Vertical", 3),
                    ("Package_TO_SOT_THT:TO-92_Inline", 3), ("Package_TO_SOT_SMD:SOT-23", 3),
                    ("Package_TO_SOT_SMD:SOT-23-5", 5), ("Package_TO_SOT_SMD:SOT-23-6", 6),
                    ("Package_TO_SOT_SMD:SOT-89-3", 3), ("Package_TO_SOT_SMD:SOT-323_SC-70", 3)):
        fp = generate(name)
        check(fp is not None and len(fp.pads) == n and pads_inside_courtyard(fp), f"{name.split(':')[1]}: {n} pads")
    check(all(p.kind == "thru_hole" for p in generate("LED_THT:LED_D5.0mm").pads), "5 mm LED is THT")
    t = generate("Package_TO_SOT_THT:TO-220-3_Vertical")
    check(near(pad(t, "3").x - pad(t, "1").x, 5.08) and near(t.pads[0].drill, 1.1), "TO-220 2.54 pitch, 1.1 drill")
    check(near(pad(generate("Package_TO_SOT_THT:TO-92_Inline"), "3").x, 2.54), "TO-92 1.27 pitch")
    # existing behaviour kept
    check(len(generate("Package_QFP:LQFP-48_7x7mm_P0.5mm").pads) == 48, "LQFP-48 unchanged")
    check(near(pad(generate("Resistor_SMD:R_0805_2012Metric"), "2").x, 0.9125), "R_0805 unchanged")


def test_all_generated_sane():
    names = F.FILTER_CANDIDATES + [F.USBC_16P, F.USBC_6P, "Display:OLED-128O064D", "LED_SMD:LED_Cree-XP"]
    for name in names:
        fp = generate(name)
        check(fp is not None and pads_inside_courtyard(fp) and all(contains(fp.courtyard, k) for k in fp.keepouts),
              f"{name.split(':')[1][:44]}: pads and keep-outs inside courtyard")


def test_choice():
    pins8 = [str(i) for i in range(1, 9)]
    check(default_footprint("Amplifier_Operational:MCP6002-xP", pins8) == "Package_DIP:DIP-8_W7.62mm", "MCP6002-xP -> DIP-8")
    check(default_footprint("Amplifier_Operational:MCP6002-xSN", pins8) == "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "-xSN -> SOIC-8")
    check(default_footprint("Amplifier_Operational:MCP6002-xMS", pins8) == "Package_SO:MSOP-8_3x3mm_P0.65mm", "-xMS -> MSOP-8")
    check(default_footprint("Amplifier_Operational:MCP6001-xOT", list("12345")) == "Package_TO_SOT_SMD:SOT-23-5", "-xOT -> SOT-23-5")
    check(default_footprint("Interface_CAN_LIN:MCP2551-I-P", pins8) == "Package_DIP:DIP-8_W7.62mm", "MCP2551-I-P -> DIP-8")
    check(default_footprint("Device:Crystal_GND23", list("1234")) == "Crystal:Crystal_SMD_3225-4Pin_3.2x2.5mm", "Crystal_GND23 -> 3225 4-pin")
    check(generate(default_footprint("Device:Crystal", ["1", "2"])).pad_numbers() == {"1", "2"}, "Device:Crystal -> 2-pad SMD crystal")
    check(choose_footprint("Device:Crystal", "32.768kHz", ["1", "2"]) == "Crystal:Crystal_SMD_3215-2Pin_3.2x1.5mm", "32.768 kHz -> 3215")
    check(default_footprint("Connector:Barrel_Jack") == "Connector_BarrelJack:BarrelJack_Horizontal", "Barrel_Jack -> BarrelJack_Horizontal")
    check(default_footprint("Connector:Barrel_Jack_Switch") == "Connector_BarrelJack:BarrelJack_Horizontal", "Barrel_Jack_Switch")
    check(default_footprint("Connector:USB_C_Receptacle_PowerOnly_6P") == F.USBC_6P, "USB-C 6P symbol -> 6P footprint")
    check(default_footprint("Connector:USB_C_Receptacle_USB2.0_16P") == F.USBC_16P, "USB-C 16P symbol -> 16P footprint")
    check(default_footprint("Device:LED") == "LED_SMD:LED_0805_2012Metric", "LED -> LED_0805")
    check(generate(default_footprint("Device:LED_Pad")).pad_numbers() == {"1", "2", "3"}, "LED_Pad -> 3-pad LED")
    check(default_footprint("RF_Module:ESP32-WROOM-32E") == "RF_Module:ESP32-WROOM-32", "ESP32 module by name")
    check(default_footprint("RF_Module:ESP32-WROOM-32UE") == "RF_Module:ESP32-WROOM-32U", "WROOM-32UE -> no-antenna footprint")
    check(default_footprint("MCU_Module:Arduino_Nano_v3.x") == "Module:Arduino_Nano", "Arduino Nano by name")
    check(default_footprint("Display:OLED_SSD1306_I2C", list("1234")).endswith("PinHeader_1x04_P2.54mm_Vertical"),
          "4-pin OLED module -> 1x04 header")
    check(default_footprint("Device:R") == "Resistor_SMD:R_0805_2012Metric", "Device:R default unchanged")
    filt = "SOIC*3.9x4.9mm*P1.27mm* DIP*W7.62mm*"
    check(footprint_from_filters(filt, pins8) == "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "ki_fp_filters -> SOIC-8")
    check(footprint_from_filters("BarrelJack*", ["1", "2"]) == "Connector_BarrelJack:BarrelJack_Horizontal", "filters BarrelJack*")
    check(footprint_from_filters("SOIC*3.9x4.9mm*", [str(i) for i in range(1, 15)]) == "", "filters: pad count must cover pins")
    check(choose_footprint("Foo:Unknown8", "", pins8, "DIP*W7.62mm*") == "Package_DIP:DIP-8_W7.62mm", "unknown lib_id uses filters")


def test_service_fill():
    import pcb_service
    net = {"parts": [
        {"ref": "U1", "lib_id": "Amplifier_Operational:MCP6002-xP", "value": "MCP6002", "footprint": "",
         "symbol_footprint": "", "pins": {str(i): {} for i in range(1, 9)}},
        {"ref": "U2", "lib_id": "Foo:Bar", "value": "", "footprint": "", "symbol_footprint": "",
         "pins": {str(i): {} for i in range(1, 9)}},
        {"ref": "U3", "lib_id": "Foo:Baz", "value": "", "footprint": "My:Own", "symbol_footprint": "",
         "pins": {"1": {}}},
        {"ref": "Y1", "lib_id": "Device:Crystal", "value": "32.768kHz", "footprint": "", "symbol_footprint": "",
         "pins": {"1": {}, "2": {}}},
        {"ref": "R1", "lib_id": "Device:R", "value": "10k", "footprint": "", "symbol_footprint": "", "pins": {"1": {}, "2": {}}},
    ], "nets": {}}
    pcb_service.fill_default_footprints(net, {"Foo:Bar": "SOIC*3.9x4.9mm*P1.27mm*"})
    sf = {p["ref"]: p["symbol_footprint"] for p in net["parts"]}
    check(sf["U2"] == "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "service: filters fill a nameless symbol")
    check(sf["U3"] == "" and sf["R1"] == "" and sf["U1"] == "", "service: named parts and plain lib_id defaults untouched")
    check(sf["Y1"] == "Crystal:Crystal_SMD_3215-2Pin_3.2x1.5mm", "service: value refines the crystal")


def test_bench_parts_no_placeholder():
    """Every part of the benchmark schematics resolves to a real (generated) footprint with a pad per used pin."""
    import pcb_service
    files = sorted((HERE.parent / "exports").glob("*.kicad_sch")) + sorted((HERE.parents[1] / "examples").glob("*/schematic.kicad_sch"))
    if not files:
        print("  --  no benchmark schematics found; skipped")
        return
    lib = FootprintLibrary([tempfile.mkdtemp()])
    lib.dirs = []                                   # offline: never pick up an installed KiCad library
    generic, missing, total = [], [], 0
    for f in files:
        net = pcb_service.netlist_from_schematic(str(f), use_kicad_cli=False)
        used = {(r, n) for conns in net["nets"].values() for r, n in conns}
        for p in net["parts"]:
            total += 1
            fp = lib.resolve(p["lib_id"], p.get("symbol_footprint", ""), list(p["pins"]), p.get("footprint", ""))
            if fp.source == "generic":
                generic.append(f"{f.stem}:{p['ref']} {p['lib_id']}")
            miss = [n for n in p["pins"] if (p["ref"], n) in used and n not in fp.pad_numbers()]
            if miss:
                missing.append(f"{f.stem}:{p['ref']} {fp.name} {miss}")
    check(not generic, f"no generic placeholders across {len(files)} schematics / {total} parts {generic[:5]}")
    check(not missing, f"every connected pin has a pad {missing[:5]}")


SYN_ESP = """(footprint "ESP32-WROOM-32" (version 20240108) (layer "F.Cu")
  (fp_rect (start -9.75 -13.5) (end 9.75 13.5) (layer "F.CrtYd"))
  (pad "1" smd rect (at -8.75 -5.26) (size 2 0.9) (layers "F.Cu"))
  (pad "38" smd rect (at 8.75 -5.26) (size 2 0.9) (layers "F.Cu"))
  (pad "15" smd rect (at -5.7 12.5) (size 0.9 2) (layers "F.Cu"))
  (zone (net 0) (net_name "") (layers "*.Cu") (hatch edge 0.5)
    (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed) (copperpour not_allowed) (footprints not_allowed))
    (polygon (pts (xy -9 -12.75) (xy 9 -12.75) (xy 9 -20) (xy -9 -20)))))"""
SYN_ESP_NOZONE = SYN_ESP.split("  (zone")[0] + ")"
SYN_JACK = """(footprint "Jack_3.5mm_Test" (version 20240108) (layer "F.Cu")
  (fp_rect (start -1 -1) (end 6 14) (layer "F.CrtYd"))
  (pad "1" thru_hole oval (at 0 0) (size 1.5 2.5) (drill oval 0.8 1.8) (layers "*.Cu" "*.Mask"))
  (pad "2" thru_hole circle (at 5 0) (size 2 2) (drill 1.2) (layers "*.Cu" "*.Mask"))
  (pad "3" thru_hole circle (at 2.5 2) (size 2 2) (drill 1.2) (layers "*.Cu" "*.Mask")))"""


def test_library_annotation():
    d = tempfile.mkdtemp()
    for lib, name, text in (("RF_Module", "ESP32-WROOM-32", SYN_ESP), ("RF_Module", "ESP32-WROOM-32_NoZone", SYN_ESP_NOZONE),
                            ("Connector_Audio", "Jack_3.5mm_Test", SYN_JACK),
                            ("Package_SO", "SOIC-8_3.9x4.9mm_P1.27mm", SYN_JACK.replace("Jack_3.5mm_Test", "SOIC"))):
        os.makedirs(os.path.join(d, lib + ".pretty"), exist_ok=True)
        with open(os.path.join(d, lib + ".pretty", name + ".kicad_mod"), "w") as f:
            f.write(text)
    lib = FootprintLibrary([d])
    e = lib.load("RF_Module:ESP32-WROOM-32")
    check(e.source == "library" and e.full_courtyard and contains(e.full_courtyard, (-9.0, -20.0, 9.0, -12.75)),
          "library ESP32: keep-out zone read (full courtyard contains it)")
    check(e.edge_side == "top" and e.overhang > 3 and all(contains(e.courtyard, k) for k in e.keepouts),
          "library ESP32: antenna side top, antenna area allowed past the board edge")
    nz = lib.load("RF_Module:ESP32-WROOM-32_NoZone")
    check(nz.edge_side == "top" and (nz.overhang > 0 or (nz.keepouts and nz.keepouts[0][3] < -5.26)),
          "library ESP32 w/o zone: antenna from pad-free end")
    j = lib.load("Connector_Audio:Jack_3.5mm_Test")
    check(j.edge_side == "bottom", "library jack: mouth side from body overhang")
    check(pad(j, "1").slot == (0.8, 1.8) and near(pad(j, "1").drill, 0.8), "library oval drill read as slot")
    s = lib.load("Package_SO:SOIC-8_3.9x4.9mm_P1.27mm")
    check(s.edge_side is None and s.keepouts == [], "ordinary IC: no edge side / keep-out")
    # library first, generated as fallback
    check(lib.resolve("RF_Module:ESP32-WROOM-32E", "RF_Module:ESP32-WROOM-32").source == "library", "library footprint wins")
    check(lib.resolve("RF_Module:ESP32-WROOM-32E", "RF_Module:ESP32-WROOM-32D").source == "generated", "generated fallback")
    old = F.Footprint("X:Y", [], (-1, -1, 1, 1))
    check(old.edge_side is None and old.keepouts == [], "Footprint fields default (old callers unaffected)")


def main():
    print("\nfootprints_test")
    for t in (test_dip_sip, test_lga, test_crystals, test_connectors, test_modules, test_small_parts,
              test_all_generated_sane, test_choice, test_service_fill, test_library_annotation,
              test_bench_parts_no_placeholder):
        print(f"- {t.__name__}")
        t()
    print(f"\n{passed} checks passed")


if __name__ == "__main__":
    main()
