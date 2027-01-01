"""Layer choice, 4-layer planes, single-sided output, track clean-up and fabrication checks.
Run: python backend/app/pcb_layers_test.py"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pcb                                        # noqa: E402
import pcb_pour                                   # noqa: E402
import pcb_service as ps                          # noqa: E402
from fabrication import gerber_layers             # noqa: E402
from footprints import FootprintLibrary           # noqa: E402
from generator import parse_sexpr                 # noqa: E402
from pcb_dfm import audit_tracks, fab_check       # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
EX = lambda d: os.path.join(HERE, "..", "..", "examples", d, "schematic.kicad_sch")   # noqa: E731
passed = 0


def check(cond, msg):
    global passed
    if not cond:
        raise SystemExit(f"FAIL: {msg}")
    passed += 1


def zones(path):
    with open(path, encoding="utf-8") as f:
        tree = parse_sexpr(f.read())
    out = []
    for c in tree:
        if isinstance(c, list) and c and c[0] == "zone":
            layer = next((x for x in c if isinstance(x, list) and x[0] == "layer"), None)
            name = next((x for x in c if isinstance(x, list) and x[0] == "net_name"), None)
            if layer and name:
                out.append((str(layer[1]), str(name[1]),
                            sum(1 for x in c if isinstance(x, list) and x[0] == "filled_polygon")))
    return out


if not pcb_pour.HAVE_SHAPELY:
    raise SystemExit("pcb_layers_test needs shapely: pip install shapely")

with tempfile.TemporaryDirectory() as tmp:
    lib = FootprintLibrary()
    nl = ps.netlist_from_schematic(EX("02_esp32_imu"), use_kicad_cli=False)

    # auto: the ESP32 + LED board fits on the top layer; the bottom is left as the ground plane
    res = pcb.generate_pcb(nl, os.path.join(tmp, "auto.kicad_pcb"), "auto", fplib=lib)
    st = res["stats"]
    real_esp32 = (lib.load("RF_Module:ESP32-WROOM-32") or object())
    real_esp32 = getattr(real_esp32, "source", "") == "library"
    check(st["layers"] == 2, f"auto: the ESP32 board needs no 4-layer stack ({st['layer_reason']})")
    # top only when every track fits there without running under a part; on this placement +3V3 would have to
    # pass under the ESP32 module, so one short bottom-layer jump is the cleaner board (both are 2-layer boards)
    check(st["top_only"] or "both sides" in st["layer_reason"], f"auto: top only or a plain 2-layer board "
          f"({st['layer_reason']})")
    check(st["routed"] == st["connections"] and st["drc_violations"] == 0, "auto: complete and clean")
    if st["top_only"]:
        check(not [t for t in res["router"].tracks if t["layer"] == "B.Cu"], "auto: no track on the bottom layer")
        check("unbroken ground plane" in st["layer_reason"], "auto: the reason is stated")
    else:
        check("both sides" in st["layer_reason"], "auto: the reason is stated")
    check(st["fabrication"]["ok"], "auto: passes the board-house check")

    # forced 4 layers: inner GND and power planes, filled, every pad connected
    res4 = pcb.generate_pcb(nl, os.path.join(tmp, "four.kicad_pcb"), "four", rules=pcb.Rules(layers=4), fplib=lib)
    st4 = res4["stats"]
    check(st4["layers"] == 4 and st4["power_plane"], "4 layers: a power plane is chosen")
    z = zones(os.path.join(tmp, "four.kicad_pcb"))
    inner = {L: (n, k) for L, n, k in z if L.startswith("In")}
    check(inner.get("In1.Cu", ("", 0))[0] == "GND" and inner["In1.Cu"][1] > 0, "4 layers: inner 1 is a filled GND plane")
    check(inner.get("In2.Cu", ("", 0))[0] == st4["power_plane"] and inner["In2.Cu"][1] > 0,
          "4 layers: inner 2 is the filled power plane")
    with open(os.path.join(tmp, "four.kicad_pcb"), encoding="utf-8") as f:
        head = f.read(3000)
    check('(1 "In1.Cu"' in head and '(2 "In2.Cu"' in head, "4 layers: inner layers declared in the stack")
    check(st4["routed"] == st4["connections"] and st4["drc_violations"] == 0, "4 layers: complete and clean")
    check(not pcb_pour.pour_violations(res4["router"].pour, res4["router"], res4["router"].rules),
          "4 layers: planes keep clearance from every other-net hole")
    check("In1.Cu" in gerber_layers(4) and "In2.Cu" in gerber_layers(4), "4 layers: inner Gerbers exported")

    # single-sided: no bottom copper, no vias
    res1 = pcb.generate_pcb(nl, os.path.join(tmp, "one.kicad_pcb"), "one", rules=pcb.Rules(layers=1), fplib=lib)
    r1 = res1["router"]
    check(res1["stats"]["layers"] == 1 and not r1.vias, "1 layer: no vias")
    check(not [t for t in r1.tracks if t["layer"] == "B.Cu"], "1 layer: no bottom tracks")
    check({L for L, n, k in zones(os.path.join(tmp, "one.kicad_pcb"))} <= {"F.Cu"}, "1 layer: pour on top only")
    check("B.Cu" not in gerber_layers(1) and "B.Mask" not in gerber_layers(1), "1 layer: no bottom Gerbers")
    check(res1["stats"]["drc_violations"] == 0, "1 layer: clean")

    # options from the web page
    check(ps.rules_from_options({"layers": "4"}).layers == 4, "option layers=4")
    r = ps.rules_from_options({"layers": "top"})
    check(r.layers == 2 and r.top_only, "option layers=top")
    check(ps.rules_from_options({}).layers == 0, "default: choose automatically")

    # track clean-up leaves no defects a reviewer would flag
    q = audit_tracks(res["router"])
    for k in ("crossing", "stub", "duplicate", "backtrack", "loop"):
        check(not q.get(k), f"no {k} after clean-up")

    # the board-house check catches a bad board
    rules = res["router"].rules
    bad = pcb.Rules(**{**rules.to_dict(), "via_drill": 0.2, "via_size": 0.4, "edge_clearance": 0.2})
    res["router"].rules = bad
    fc = fab_check(res["router"], res["parts"], res["board"], res["holes"], 2, {})
    res["router"].rules = rules
    failed = {c["check"] for c in fc["checks"] if not c["ok"]}
    check(not fc["ok"] and {"via drill", "copper to board edge"} <= failed, f"fab check flags small vias and edge ({failed})")

print(f"All {passed} layer / fabrication checks passed")

# mounting holes: 2 on small boards, M2 option smaller, none on request
with tempfile.TemporaryDirectory() as tmp:
    nl = ps.netlist_from_schematic(EX("01_stm32_oled"), use_kicad_cli=False)
    lib = FootprintLibrary()
    a = pcb.generate_pcb(nl, os.path.join(tmp, "m3.kicad_pcb"), "m3", rules=pcb.Rules(layers=2), fplib=lib)
    b = pcb.generate_pcb(nl, os.path.join(tmp, "m2.kicad_pcb"), "m2", rules=pcb.Rules(layers=2, hole_size="M2"), fplib=lib)
    c = pcb.generate_pcb(nl, os.path.join(tmp, "no.kicad_pcb"), "no", rules=pcb.Rules(layers=2, mounting_holes=False),
                         fplib=lib)
    short = min(a["stats"]["board_mm"])
    check(len(a["holes"]) == (2 if short < pcb.Placer.TWO_HOLES_BELOW else 4), f"hole count fits the board ({short} mm)")
    check(all(abs(r - 1.6) < 1e-6 for _, _, r in a["holes"]), "M3 holes are 3.2 mm")
    check(all(abs(r - 1.1) < 1e-6 for _, _, r in b["holes"]), "M2 holes are 2.2 mm")
    check(b["stats"]["board_mm"][0] * b["stats"]["board_mm"][1] <= a["stats"]["board_mm"][0] * a["stats"]["board_mm"][1],
          "M2 board no larger than M3")
    check(not c["holes"], "no holes when switched off")
    with open(os.path.join(tmp, "m2.kicad_pcb"), encoding="utf-8") as f:
        t = f.read()
    check("(drill 2.2)" in t or "MountingHole_2.2mm_M2" in t, "M2 hole written")
    check(ps.rules_from_options({"hole_size": "M2"}).hole_size == "M2", "option hole_size=M2")
    check(not ps.rules_from_options({"hole_size": "none"}).mounting_holes, "option hole_size=none")
print(f"All {passed} checks passed (layers, fabrication, mounting holes)")
