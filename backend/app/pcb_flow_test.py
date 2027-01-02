"""Placement by function: power nets without a voltage in their name, regulators placed between power input and
loads, the placement score, and the ground fallback that must start from the routed board.
Run: python backend/app/pcb_flow_test.py"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pcb                                   # noqa: E402
import pcb_service as ps                     # noqa: E402
from footprints import FootprintLibrary      # noqa: E402

passed = 0


def check(cond, msg):
    global passed
    if not cond:
        raise SystemExit(f"FAIL: {msg}")
    passed += 1
    print(f"  ok  {msg}")


# power nets
for n in ("VBUS", "+VIN", "VBAT", "VCC", "VDD", "V_IN", "VBUS_PROT", "/power/VSYS", "+3V3", "5V", "GND"):
    check(pcb.is_supply(n), f"{n} is a power net")
for n in ("SDA", "VDD_SENSE", "VBUS_DET", "LED_A", "EN", "VIN_ADC", "D+"):
    check(not pcb.is_supply(n), f"{n} is not a power net")

lib = FootprintLibrary()
nl = ps.netlist_from_schematic(os.path.join(HERE, "..", "..", "examples", "02_esp32_imu", "schematic.kicad_sch"),
                               use_kicad_cli=False)
parts, _ = pcb.build_parts(nl, lib)[:2]
regs = sorted(p.ref for p in parts.values() if pcb.is_regulator(p))
check(regs == ["U3"], f"the AMS1117 is recognised as a regulator, nothing else is ({regs})")

# placement score: both placements are scored, and the chosen one is the lower score (or the alternative)
bounds = {"left": 10, "right": 10, "top": 5, "bottom": 5}
for p in parts.values():
    p.placed = False
check(pcb.placement_score(parts, bounds) == 20 * 10, "score of an empty placement is the board area")

with tempfile.TemporaryDirectory() as tmp:
    res = pcb.generate_pcb(nl, os.path.join(tmp, "a.kicad_pcb"), "a", fplib=lib)
    st = res["stats"]
    check(st["routed"] == st["connections"] and st["drc_violations"] == 0, "ESP32 example: complete and clean")
    P = res["parts"]
    d = lambda a, b: ((P[a].x - P[b].x) ** 2 + (P[a].y - P[b].y) ** 2) ** 0.5    # noqa: E731
    check(d("U3", "J1") < 25, f"regulator U3 sits near the power input J1 ({d('U3', 'J1'):.1f} mm)")

    # the board that lost a GND pin when the plane fallback started from the half-finished board
    nl2 = ps.netlist_from_schematic(os.path.join(HERE, "testdata", "esp32_bme280.kicad_sch"), use_kicad_cli=False)
    res2 = pcb.generate_pcb(nl2, os.path.join(tmp, "b.kicad_pcb"), "b", fplib=lib)
    st2 = res2["stats"]
    check(st2["routed"] == st2["connections"], f"ESP32 + BME280: every connection made ({st2['routed']}/"
                                               f"{st2['connections']}, {res2['unrouted']})")

print(f"\nall {passed} placement-flow checks passed")
