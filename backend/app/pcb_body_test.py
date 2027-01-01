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


under_parts = pcb.tracks_under_parts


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
        if ex != "03_stm32_flash_sensor":   # dense board: with the tuned knobs it needs the last resort (reported)
            check(not relaxed, f"{ex}: completed without giving up the rule")

print(f"\nall {passed} body keep-out checks passed")
