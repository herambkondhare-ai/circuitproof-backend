"""Ground-plane checks (pcb_pour.py). Run: python backend/app/pcb_pour_test.py"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pcb_pour                                   # noqa: E402
import pcb_service as ps                          # noqa: E402
from generator import parse_sexpr                 # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLE = os.path.join(HERE, "..", "..", "examples", "02_esp32_imu", "schematic.kicad_sch")
passed = 0


def check(cond, msg):
    global passed
    if not cond:
        raise SystemExit(f"FAIL: {msg}")
    passed += 1


def zones(text):
    tree = parse_sexpr(text)
    return [c for c in tree if isinstance(c, list) and c and c[0] == "zone"]


def run(tmp, name):
    nl = ps.netlist_from_schematic(EXAMPLE, use_kicad_cli=False)
    res = ps.make_board(nl, name, tmp)
    with open(os.path.join(tmp, f"{name}.kicad_pcb"), encoding="utf-8") as f:
        return res, f.read()


if not pcb_pour.HAVE_SHAPELY:
    raise SystemExit("pcb_pour_test needs shapely: pip install shapely")

from shapely.geometry import Point, Polygon, box   # noqa: E402

with tempfile.TemporaryDirectory() as tmp:
    res, text = run(tmp, "plane")
    st = res["stats"]
    gp = st["ground_plane"]
    check(gp and gp["filled"] and gp["net"] == "GND", "GND plane is filled")
    check(st["routed"] == st["connections"] and st["drc_violations"] == 0, "board still fully routed and clean")
    check(not [n for n in res["notes"] if "Ground plane" in n], "no ground-plane fallback note")

    zs = zones(text)
    gnd_zones = [z for z in zs if any(isinstance(x, list) and x[:2] == ["net_name", "GND"] for x in z)]
    layers = sorted(str(next(x for x in z if isinstance(x, list) and x[0] == "layer")[1]) for z in gnd_zones)
    check(layers == ["B.Cu", "F.Cu"], f"GND zone on both layers, got {layers}")
    for z in gnd_zones:
        fills = [x for x in z if isinstance(x, list) and x[0] == "filled_polygon"]
        check(fills, "zone has filled polygons")
        fill_flag = next(x for x in z if isinstance(x, list) and x[0] == "fill")
        check(str(fill_flag[1]) == "yes", "zone marked filled")
        connect = next(x for x in z if isinstance(x, list) and x[0] == "connect_pads")
        check(str(connect[1]) == "yes", "solid pad connection (matches the computed fill)")
        for fp in fills:
            pts = next(x for x in fp if isinstance(x, list) and x[0] == "pts")
            poly = Polygon([(float(str(q[1])), float(str(q[2]))) for q in pts[1:]])
            check(poly.is_valid and not poly.interiors, "each filled polygon is simple (fractured, no holes)")

    # GND through the plane: a via per SMD GND pad, almost no GND tracks, every GND pad connected
    check(gp.get("pad_vias", 0) > 0 and not gp.get("gnd_as_tracks"), "GND pads reach the plane through their own vias")
    check(gp.get("gnd_track_mm", 999) < 30, f"GND is not routed as long tracks ({gp.get('gnd_track_mm')} mm)")
    check(not [u for u in res["unrouted"] if u["net"] == "GND"], "every GND pad connected (through the plane)")
    # signal integrity: little bottom-layer track, review present
    si = st["signal_integrity"]
    check(si["bottom_track_mm"] < 20 and si["verdict"] in ("low risk", "review"), "bottom layer kept mostly for the plane")
    # antenna off the board edge: the ESP32 board stays small
    check(st["board_mm"][0] * st["board_mm"][1] < 2500, f"ESP32 board compact ({st['board_mm']})")

    # stitching vias: GND, both layers, never under a part
    stitched = [tuple(map(float, (str(v[1][1]), str(v[1][2])))) for v in parse_sexpr(text)
                if isinstance(v, list) and v and v[0] == "via"]
    check(len(stitched) >= gp["stitching_vias"] > 0, "stitching vias written")

    # the independent checker must also catch a broken fill
    pour = pcb_pour.Pour(net="GND", net_id=1, clearance=0.3, layers={"F.Cu": [[(0, 0), (1000, 0), (1000, 1000), (0, 1000)]]})

    class FakeCu:
        kind, layers, net, owner = "track", ("F.Cu",), 2, ""
        from pcb_geometry import Capsule
        shape = Capsule(10, 10, 20, 10, 0.125)

    class FakeRouter:
        board = (-10, -10, 1010, 1010)

        class index:
            items = [FakeCu()]

    class R:
        edge_clearance = 0.5

    check(pcb_pour.pour_violations(pour, FakeRouter, R), "checker flags copper over another net")

    # without shapely: the old unfilled bottom pour, plus a note
    pcb_pour.HAVE_SHAPELY = False
    try:
        res2, text2 = run(tmp, "noplane")
    finally:
        pcb_pour.HAVE_SHAPELY = True
    gp2 = res2["stats"]["ground_plane"]
    check(gp2 and not gp2["filled"], "no shapely: plane reported unfilled")
    check(any("Ground plane left unfilled" in n for n in res2["notes"]), "no shapely: note explains it")
    z2 = [z for z in zones(text2) if any(isinstance(x, list) and x[:2] == ["net_name", "GND"] for x in z)]
    check(len(z2) == 1 and not any(isinstance(x, list) and x[0] == "filled_polygon" for x in z2[0]),
          "no shapely: one unfilled bottom zone, as before")

print(f"All {passed} ground-plane checks passed")
