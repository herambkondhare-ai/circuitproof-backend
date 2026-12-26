"""
PCB layout benchmark (pcb_bench.py)

Runs the automatic PCB generator on every real schematic in the repo and measures how good the boards are:

    python backend/app/pcb_bench.py                 # all designs -> pcb_bench_results.md, boards in pcb_bench_out/
    python backend/app/pcb_bench.py --jobs 2 --out /tmp/boards hard_3 esp32_test

Each board runs in its own process with a hard time limit, without kicad-cli (built-in schematic reader,
footprints drawn from their names). Besides the generator's own statistics it records layout diagnostics the
numbers alone hide: placeholder footprints, pins with no pad, decoupling-capacitor distance, connector distance
to the board edge, crystal distance, courtyard overlaps, mounting holes, silkscreen on pads, routing detour, and
why each unrouted connection failed (fine-pitch escape, unreachable pad, placeholder footprint, supply net,
congestion). It also re-reads every written .kicad_pcb and re-checks connectivity and clearance from the file
alone, compares each placeholder with the real package size (collisions it would cause), and tests whether the
symbol's ki_fp_filters would have given a drawable footprint.

The results file keeps everything below the line `<!-- analysis -->` when it is rewritten, so hand-written
findings survive a re-run.
"""

import argparse
import glob
import json
import math
import multiprocessing as mp
import os
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

RESULTS = HERE / "pcb_bench_results.md"
MARKER = "<!-- analysis -->"

FINE_PITCH_PAD = 0.6      # pads narrower than this use the router's fine-pitch escape (Router.breakouts)
DECAP_MAX_MM = 3.0        # decoupling cap supply pad -> IC supply pin, centre to centre
CONN_EDGE_MM = 1.0        # connector courtyard further than this from the outline is "not on the edge"
XTAL_MAX_MM = 6.0         # crystal pad -> MCU pin


BOARD_MARGIN = 2.0       # generate_pcb: outline = bounding box of the courtyards + 2 mm

# Real package size (courtyard, mm) and mounting style of the placeholder footprints seen in the designs, matched
# against the footprint name, else the symbol's lib_id. Rough figures from the KiCad libraries / datasheets; used to
# show how far a placeholder is from the part that would really be soldered there.
REAL_PACKAGES = [
    (r"ESP32.?WROOM", (19.0, 26.5), "SMD module, antenna needs ~15x6 mm copper-free keep-out at the board edge"),
    (r"Arduino_Nano", (19.3, 44.0), "THT module (2x15 pins, 15.24 mm rows)"),
    (r"DIP-8|MCP6002-xP", (10.2, 10.7), "THT DIP-8"),
    (r"SIP-8_19x3", (19.5, 3.5), "THT SIP-8"),
    (r"OLED-128O064D", (35.0, 19.0), "OLED glass + FPC"),
    (r"USB_C_Receptacle", (9.5, 8.0), "USB-C receptacle, must overhang the board edge"),
    (r"Barrel_Jack", (9.5, 14.5), "THT barrel jack, must sit on the board edge"),
    (r"LGA-8_2.5x2.5", (3.0, 3.0), "LGA-8 2.5x2.5 mm"),
    (r"Crystal_GND23", (3.7, 3.0), "3225 4-pad crystal"),
    (r"LED_Pad", (3.5, 3.0), "LED with thermal pad"),
    (r"MCP6002-xMS", (3.5, 5.5), "MSOP-8"),
]

# KiCad footprint names the name-based generator can draw; used to test whether a symbol's ki_fp_filters would
# have given a real footprint instead of a placeholder.
CANDIDATE_FOOTPRINTS = [
    "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "Package_SO:SOIC-8_5.3x5.3mm_P1.27mm",
    "Package_SO:SOIC-16_3.9x9.9mm_P1.27mm", "Package_SO:MSOP-8_3x3mm_P0.65mm", "Package_SO:TSSOP-8_3x3mm_P0.65mm",
    "Package_SO:TSSOP-20_4.4x6.5mm_P0.65mm", "Package_QFP:LQFP-48_7x7mm_P0.5mm", "Package_QFP:TQFP-32_7x7mm_P0.8mm",
    "Package_DFN_QFN:QFN-24-1EP_4x4mm_P0.5mm", "Package_DFN_QFN:QFN-48-1EP_7x7mm_P0.5mm",
    "Package_TO_SOT_SMD:SOT-223-3_TabPin2", "Package_TO_SOT_SMD:SOT-23", "Package_TO_SOT_SMD:SOT-23-5",
    "Crystal:Crystal_SMD_3225-4Pin_3.2x2.5mm", "Crystal:Crystal_HC49-U_Vertical", "LED_SMD:LED_0805_2012Metric",
    "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical",
]


def symbol_fp_filters(sch_path):
    """lib_id -> ki_fp_filters of the symbols embedded in the schematic."""
    from generator import _child, _children, parse_sexpr
    with open(sch_path, encoding="utf-8") as f:
        tree = parse_sexpr(f.read())
    out = {}
    for s in _children(_child(tree, "lib_symbols") or [], "symbol"):
        for p in _children(s, "property"):
            if len(p) > 2 and str(p[1]) == "ki_fp_filters":
                out[str(s[1])] = str(p[2])
    return out


def filter_candidate(filters, pin_count):
    """First footprint the generator can draw that matches the symbol's footprint filters (and its pin count)."""
    import fnmatch
    from footprints import generate
    for pat in (filters or "").split():
        for cand in CANDIDATE_FOOTPRINTS:
            name = cand.split(":", 1)[1]
            if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(cand, pat):
                fp = generate(cand)
                if fp is not None and len(fp.pads) == pin_count:
                    return cand
    return ""


def verify_file(path, clearance, edge_clearance):
    """Independent check of the written .kicad_pcb: re-reads the copper from the file (not the router's memory),
    re-derives connectivity per net and checks clearance between different nets and to the board outline."""
    from generator import _child, _children, parse_sexpr
    from pcb_geometry import Capsule, Circle, Rect, distance
    with open(path, encoding="utf-8") as f:
        tree = parse_sexpr(f.read())
    items = []        # (shape, net, layers, kind, owner)
    for fp in _children(tree, "footprint"):
        at = _child(fp, "at")
        X, Y = float(at[1]), float(at[2])
        rot = float(at[3]) if len(at) > 3 else 0.0
        a = math.radians(rot)
        c, s = round(math.cos(a), 9), round(math.sin(a), 9)
        ref = ""
        for p in _children(fp, "property"):
            if str(p[1]) == "Reference":
                ref = str(p[2])
        for pad in _children(fp, "pad"):
            kind, shape = str(pad[2]), str(pad[3])
            if kind == "np_thru_hole":
                continue
            pat, size = _child(pad, "at"), _child(pad, "size")
            px, py = float(pat[1]), float(pat[2])
            ang = float(pat[3]) if len(pat) > 3 else 0.0
            cx, cy = X + px * c + py * s, Y - px * s + py * c       # KiCad: footprint rotation is CCW, Y down
            hw, hh = float(size[1]) / 2, float(size[2]) / 2
            if abs(ang % 180 - 90) < 1e-6:
                hw, hh = hh, hw
            elif abs(ang % 180) > 1e-6:
                hw = hh = math.hypot(hw, hh)
            if shape == "circle":
                sh = Circle(cx, cy, hw)
            elif shape == "oval" and abs(hw - hh) > 1e-6:
                sh = (Capsule(cx - hw + hh, cy, cx + hw - hh, cy, hh) if hw > hh else
                      Capsule(cx, cy - hh + hw, cx, cy + hh - hw, hw))
            else:
                sh = Rect(cx, cy, hw, hh)
            net = _child(pad, "net")
            layers = ("F.Cu", "B.Cu") if kind == "thru_hole" else ("F.Cu",)
            items.append((sh, int(net[1]) if net else 0, layers, "pad", ref))
    for seg in _children(tree, "segment"):
        st, en, w = _child(seg, "start"), _child(seg, "end"), float(_child(seg, "width")[1])
        items.append((Capsule(float(st[1]), float(st[2]), float(en[1]), float(en[2]), w / 2),
                      int(_child(seg, "net")[1]), (str(_child(seg, "layer")[1]),), "track", ""))
    for v in _children(tree, "via"):
        at = _child(v, "at")
        items.append((Circle(float(at[1]), float(at[2]), float(_child(v, "size")[1]) / 2),
                      int(_child(v, "net")[1]), ("F.Cu", "B.Cu"), "via", ""))
    edge = None
    for r in _children(tree, "gr_rect"):
        if str(_child(r, "layer")[1]) == "Edge.Cuts":
            st, en = _child(r, "start"), _child(r, "end")
            edge = (float(st[1]), float(st[2]), float(en[1]), float(en[2]))

    clear, edge_hits, examples = 0, 0, []
    parent = list(range(len(items)))

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k
    boxes = [it[0].bbox() for it in items]
    for i, A in enumerate(items):
        ba = boxes[i]
        if edge and A[3] != "pad":
            if min(ba[0] - edge[0], ba[1] - edge[1], edge[2] - ba[2], edge[3] - ba[3]) < edge_clearance - 1e-3:
                edge_hits += 1
        for j in range(i + 1, len(items)):
            B = items[j]
            bb = boxes[j]
            if ba[0] > bb[2] + clearance or bb[0] > ba[2] + clearance or ba[1] > bb[3] + clearance or \
                    bb[1] > ba[3] + clearance or not set(A[2]) & set(B[2]):
                continue
            d = distance(A[0], B[0])
            if A[1] and A[1] == B[1]:
                if d <= 1e-3:
                    parent[find(i)] = find(j)
                continue
            if A[3] == "pad" and B[3] == "pad" and A[4] == B[4]:
                continue
            if d < clearance - 1e-3:
                clear += 1
                if len(examples) < 3:
                    examples.append(f"{A[3]}{'(' + A[4] + ')' if A[4] else ''} net{A[1]} vs {B[3]}"
                                    f"{'(' + B[4] + ')' if B[4] else ''} net{B[1]}: {d:.3f} mm")
    groups = {}
    for k, it in enumerate(items):
        if it[3] == "pad" and it[1]:
            groups.setdefault(it[1], set()).add(find(k))
    missing = {n: len(g) - 1 for n, g in groups.items() if len(g) > 1}
    return {"clearance": clear, "edge": edge_hits, "missing_links": sum(missing.values()),
            "nets_split": len(missing), "examples": examples}


def real_size(name, lib_id):
    import re
    for pat, size, what in REAL_PACKAGES:
        if re.search(pat, name or "") or re.search(pat, lib_id or ""):
            return size, what
    return None, ""


def designs():
    files = sorted(glob.glob(str(ROOT / "backend" / "exports" / "*.kicad_sch")))
    files += sorted(glob.glob(str(ROOT / "examples" / "*" / "schematic.kicad_sch")))
    out = []
    for f in files:
        p = Path(f)
        name = p.stem if p.parent.name == "exports" else f"ex_{p.parent.name}"
        out.append((name, f))
    return out


# ------------------------------------------------------------------ diagnostics on the generator's own result
def _mst_len(pts):
    if len(pts) < 2:
        return 0.0
    inside, total = [pts[0]], 0.0
    rest = list(pts[1:])
    best = {i: math.dist(pts[0], q) for i, q in enumerate(rest)}
    while best:
        i = min(best, key=best.get)
        total += best.pop(i)
        q = rest[i]
        for j in best:
            best[j] = min(best[j], math.dist(q, rest[j]))
    return total


def diagnose(gen, netlist, filters=None):
    from design import is_ground_net
    from footprints import default_footprint
    from pcb import is_supply, router_pad_xy, _overlap

    parts, router, board, holes = gen["parts"], gen["router"], gen["board"], gen["holes"]
    x0, y0, x1, y1 = board
    d = {}
    filters = filters or {}

    # ---- footprints
    src = {p["ref"]: p for p in netlist["parts"]}
    generic = []
    fp_source = {"named on symbol": 0, "default for lib_id": 0, "placeholder": 0}
    for p in parts.values():
        n = src.get(p.ref, {})
        named = n.get("footprint") or n.get("symbol_footprint") or ""
        if p.fp.source == "generic":
            fp_source["placeholder"] += 1
        elif named:
            fp_source["named on symbol"] += 1
        elif default_footprint(p.lib_id):
            fp_source["default for lib_id"] += 1
        if p.fp.source != "generic":
            continue
        size, what = real_size(named, p.lib_id)
        b = p.fp.courtyard
        cand = filter_candidate(filters.get(p.lib_id, ""), len(n.get("pins", {})))
        generic.append({"ref": p.ref, "lib_id": p.lib_id, "footprint_name": named,
                        "reason": "unknown package name" if named else "no footprint name on symbol",
                        "placeholder_mm": [round(b[2] - b[0], 1), round(b[3] - b[1], 1)],
                        "real_mm": list(size) if size else None, "real": what,
                        "tht": bool(what and "THT" in what), "fp_filters": filters.get(p.lib_id, ""),
                        "filter_candidate": cand})
    d["generic"] = generic
    d["fp_source"] = fp_source
    d["missing_pad_notes"] = [n for n in gen["notes"] if "has no pad for pin" in n]

    # ---- what the layout would look like with the real package: grow each placeholder's courtyard to its real size
    # around the same centre and count collisions / the bounding box growth
    grown = {}
    for g in generic:
        if not g["real_mm"]:
            continue
        p = parts[g["ref"]]
        b = p.courtyard()
        cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
        w, h = g["real_mm"] if p.rot in (0, 180) else g["real_mm"][::-1]
        grown[p.ref] = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
    real_boxes = {p.ref: grown.get(p.ref, p.courtyard()) for p in parts.values()}
    rb = list(real_boxes.items())
    d["real_size_collisions"] = [(a, b) for i, (a, ba) in enumerate(rb) for b, bb in rb[i + 1:]
                                 if (a in grown or b in grown) and _overlap(ba, bb)]
    if grown:
        bx = (min(b[0] for b in real_boxes.values()) - BOARD_MARGIN, min(b[1] for b in real_boxes.values()) - BOARD_MARGIN,
              max(b[2] for b in real_boxes.values()) + BOARD_MARGIN, max(b[3] for b in real_boxes.values()) + BOARD_MARGIN)
        d["real_board_mm_min"] = [round(bx[2] - bx[0], 1), round(bx[3] - bx[1], 1)]
    else:
        d["real_board_mm_min"] = None

    # ---- placement
    boxes = [(p.ref, p.courtyard()) for p in parts.values()]
    overlaps = [(a, b) for i, (a, ba) in enumerate(boxes) for b, bb in boxes[i + 1:] if _overlap(ba, bb)]
    d["courtyard_overlaps"] = overlaps
    area = (x1 - x0) * (y1 - y0)
    d["fill_pct"] = round(100 * sum((b[2] - b[0]) * (b[3] - b[1]) for _, b in boxes) / area, 1) if area else 0
    d["mounting_holes"] = len(holes)

    conns = []
    for p in parts.values():
        if not is_connector(p):
            continue
        b = p.courtyard()
        conns.append({"ref": p.ref, "lib_id": p.lib_id, "placed_as": p.kind,
                      "edge_mm": round(min(b[0] - x0, b[1] - y0, x1 - b[2], y1 - b[3]), 2)})
    d["connectors"] = conns
    d["connectors_off_edge"] = [c for c in conns if c["edge_mm"] > CONN_EDGE_MM]
    # the outline is the courtyards' bounding box + BOARD_MARGIN, so BOARD_MARGIN is the best a connector can get
    d["connectors_not_outermost"] = [c for c in conns if c["edge_mm"] > BOARD_MARGIN + 0.05]

    ics = [p for p in parts.values() if p.kind == "ic"]
    decaps = []
    for p in parts.values():
        nets = set(p.pad_net.values())
        if not p.ref.upper().startswith("C") or len(p.fp.pads) != 2 or len(nets) != 2:
            continue
        if not all(is_supply(n) for n in nets) or not any(is_ground_net(n) for n in nets):
            continue
        rail = next(n for n in nets if not is_ground_net(n))
        ci = next(i for i, n in p.pad_net.items() if n == rail)
        cxy = router_pad_xy(parts, p.ref, ci)
        best = None
        for ic in ics:
            for i, n in ic.pad_net.items():
                if n == rail:
                    dd = math.dist(cxy, router_pad_xy(parts, ic.ref, i))
                    if best is None or dd < best[0]:
                        best = (dd, ic.ref)
        if best:
            decaps.append({"ref": p.ref, "rail": rail, "ic": best[1], "mm": round(best[0], 2)})
    d["decaps"] = decaps
    d["decaps_far"] = [c for c in decaps if c["mm"] > DECAP_MAX_MM]

    xtals = []
    for p in parts.values():
        if not (p.ref.upper().startswith("Y") or "crystal" in p.lib_id.lower()):
            continue
        dist = []
        for i, n in p.pad_net.items():
            if is_supply(n):
                continue
            q = router_pad_xy(parts, p.ref, i)
            dist += [math.dist(q, router_pad_xy(parts, ic.ref, k)) for ic in ics for k, m in ic.pad_net.items() if m == n]
        if dist:
            xtals.append({"ref": p.ref, "mm": round(max(dist), 2)})
    d["crystals"] = xtals
    d["crystals_far"] = [x for x in xtals if x["mm"] > XTAL_MAX_MM]

    # ---- silkscreen: reference text of generated footprints sits just above the courtyard; does it land on a pad?
    silk_on_pad = 0
    pad_boxes = []
    for p in parts.values():
        for pd in p.fp.pads:
            sh = p.pad_shape(pd)
            pad_boxes.append((p.ref, sh.bbox()))
    for p in parts.values():
        if p.fp.sexpr is not None:
            continue
        cx0, cy0, cx1, cy1 = p.fp.courtyard
        tx, ty = p.xform(0, cy0 - 0.8)
        hw, hh = 0.8 * 0.6 * len(p.ref) / 2, 0.4
        if p.rot in (90, 270):
            hw, hh = hh, hw
        tb = (tx - hw, ty - hh, tx + hw, ty + hh)
        if any(r != p.ref and _overlap(tb, b) for r, b in pad_boxes) or not (x0 <= tb[0] and tb[2] <= x1 and
                                                                             y0 <= tb[1] and tb[3] <= y1):
            silk_on_pad += 1
    d["silk_ref_on_pad_or_off_board"] = silk_on_pad
    d["parts_without_silk_outline"] = sum(1 for p in parts.values() if p.fp.sexpr is None)

    # ---- routing quality
    ideal = 0.0
    for n in gen["router"].nets:
        pts = [router_pad_xy(parts, p.ref, i) for p in parts.values() for i, m in p.pad_net.items() if m == n]
        ideal += _mst_len(pts)
    d["mst_mm"] = round(ideal, 1)

    # ---- why each unrouted connection failed
    fine, unreachable = set(), set()
    for p in parts.values():
        for i, pd in enumerate(p.fp.pads):
            sh = router.pad_cu[(p.ref, i)].shape
            b = sh.bbox()
            if min(b[2] - b[0], b[3] - b[1]) < FINE_PITCH_PAD and i in p.pad_net:
                fine.add((p.ref, i))
    causes = {}
    details = []
    for u in gen["unrouted"]:
        net = u["net"]
        pads = [(r, k) for r, k in ((s.split(".", 1)[0], s.split(".", 1)[1]) for g in u["pads"] for s in g)]
        idx = []
        for r, num in pads:
            for i, pd in enumerate(parts[r].fp.pads):
                if pd.num == num and parts[r].pad_net.get(i) == net:
                    idx.append((r, i))
        nid = router.net_ids[net]
        dead = [(r, i) for r, i in idx
                if not router.attach(parts[r], i, nid, router.static_index, router.static_t)]
        unreachable.update(dead)
        # judge by the pads that were left out: every island but the largest one
        islands = sorted(u["pads"], key=len)[:-1]
        left = set()
        for g in islands:
            for s_ in g:
                r, num = s_.split(".", 1)
                left.update((r, i) for i, pd in enumerate(parts[r].fp.pads)
                            if pd.num == num and parts[r].pad_net.get(i) == net)
        if dead:
            cause = "pad unreachable even on an empty board"
        elif any(parts[r].fp.source == "generic" for r, _ in left):
            cause = "placeholder footprint involved"
        elif any(k in fine for k in left):
            cause = "fine-pitch pad (escape/congestion)"
        elif is_supply(net):
            cause = "supply/ground net (congestion)"
        else:
            cause = "congestion (signal net)"
        causes[cause] = causes.get(cause, 0) + u["missing_links"]
        details.append({"net": net, "missing": u["missing_links"], "cause": cause,
                        "left_out": sorted(f"{r}.{parts[r].fp.pads[i].num}" for r, i in left),
                        "ground": bool(is_ground_net(net)), "dead_pads": [f"{r}.{parts[r].fp.pads[i].num}"
                                                                          for r, i in dead]})
    per_net = {}
    for p in parts.values():
        for i, n in p.pad_net.items():
            per_net[n] = per_net.get(n, 0) + 1
    d["gnd_connections"] = sum(c - 1 for n, c in per_net.items() if is_ground_net(n) and c > 1)
    d["supply_connections"] = sum(c - 1 for n, c in per_net.items() if is_supply(n) and c > 1)
    d["unrouted_causes"] = causes
    d["unrouted_detail"] = details
    d["unrouted_ground_links"] = sum(x["missing"] for x in details if x["ground"])
    d["fine_pitch_pads"] = len(fine)

    # ---- classification the placer works with (ref-prefix based) vs what the part is
    mis = []
    for p in parts.values():
        lid = p.lib_id.lower()
        if is_connector(p) and p.kind != "connector":
            mis.append(f"{p.ref} ({p.lib_id}) placed as {p.kind}, is a connector")
        elif ("crystal" in lid or "resonator" in lid) and p.kind != "passive":
            mis.append(f"{p.ref} ({p.lib_id}) placed as {p.kind}, is a crystal")
    d["misclassified"] = mis

    # ---- polarity: diodes/LEDs/polarised caps drawn from their names have no polarity mark
    d["no_polarity_mark"] = [p.ref for p in parts.values() if p.fp.sexpr is None and len(p.fp.pads) <= 3 and
                             any(k in p.lib_id for k in ("LED", "Device:D", "CP", "C_Polarized", "Battery"))]
    # ---- through-hole packages that were drawn as SMD placeholders
    d["tht_as_smd"] = [g["ref"] for g in generic if g["tht"]]
    d["rf_modules"] = [p.ref for p in parts.values() if p.lib_id.startswith("RF_Module")]
    d["rf_module_edge_mm"] = {}
    for r in d["rf_modules"]:
        b = parts[r].courtyard()
        d["rf_module_edge_mm"][r] = round(min(b[0] - x0, b[1] - y0, x1 - b[2], y1 - b[3]), 2)
    d["is_busiest_ic"] = None
    ics_by_pads = sorted((p for p in parts.values() if p.kind == "ic"), key=lambda p: -len(p.fp.pads))
    if ics_by_pads:
        d["is_busiest_ic"] = ics_by_pads[0].ref

    # ---- supply tracks that reached the power width
    names = {v: k for k, v in router.net_ids.items()}
    sup = [t for t in router.tracks if is_supply(names[t["net"]])]
    L = sum(math.dist(t["start"], t["end"]) for t in sup)
    Lw = sum(math.dist(t["start"], t["end"]) for t in sup if t["width"] >= gen["rules"]["power_track"] - 1e-6)
    d["supply_widened_pct"] = round(100 * Lw / L, 1) if L else None
    d["min_board_side_mm"] = round(min(x1 - x0, y1 - y0), 1)
    return d


def is_connector(p):
    lid = p.lib_id
    return p.kind == "connector" or lid.split(":", 1)[0].startswith("Connector") or "Battery" in lid


def netlist_health(netlist):
    """How complete the imported connectivity is (dangling pins make a board look easier than it is)."""
    used = {}
    for conns in netlist["nets"].values():
        if len(conns) < 2:
            continue
        for r, n in conns:
            used.setdefault(r, set()).add(str(n))
    floating, half = [], []
    pins = conn = 0
    for p in netlist["parts"]:
        nums = [n for n in p.get("pins", {})]
        pins += len(nums)
        u = used.get(p["ref"], set())
        conn += len(u)
        if not u:
            floating.append(p["ref"])
        elif len(nums) == 2 and len(u) == 1:
            half.append(p["ref"])
    single = [n for n, c in netlist["nets"].items() if len(c) < 2]
    return {"floating_parts": floating, "half_connected_2pin": half, "single_pin_nets": single,
            "pins": pins, "pins_connected": conn}


def run_one(name, path, out_dir, route_time):
    """Child-process body: returns a JSON-able record."""
    rec = {"name": name, "file": os.path.relpath(path, ROOT)}
    t0 = time.monotonic()
    try:
        import pcb_service
        from pcb_service import make_board, netlist_from_schematic

        captured = {}
        orig = pcb_service.generate_pcb

        def spy(*a, **kw):                 # keep the full result (parts, router) for the diagnostics
            captured["res"] = orig(*a, **kw)
            return captured["res"]
        pcb_service.generate_pcb = spy

        netlist = netlist_from_schematic(path, use_kicad_cli=False)
        rec["parts_in"] = len(netlist["parts"])
        rec["nets_in"] = len(netlist["nets"])
        rec["import_warnings"] = netlist.get("warnings", [])
        os.makedirs(out_dir, exist_ok=True)
        res = make_board(netlist, name, out_dir, options={"route_time_s": route_time}, kicad_cli=None)
        st = res["stats"]
        rec.update({
            "status": res["status"], "parts": st["components"], "nets": st["nets"],
            "board_mm": st["board_mm"], "connections": st["connections"], "routed": st["routed"],
            "completion_pct": st["completion_pct"], "unrouted_nets": [u["net"] for u in res["unrouted"]],
            "vias": st["vias"], "tracks": st["tracks"], "track_mm": st["track_length_mm"],
            "drc": st["drc_violations"], "removed_for_clearance": st["removed_for_clearance"],
            "footprints": st["footprints"], "router_s": st["seconds"], "passes": st["routing_passes"],
            "files": {k: os.path.join(out_dir, v) for k, v in res["files"].items()},
        })
        rec["diag"] = diagnose(captured["res"], netlist, symbol_fp_filters(path))
        rules = captured["res"]["rules"]
        rec["verify"] = verify_file(os.path.join(out_dir, res["files"]["board"]), rules["clearance"],
                                    rules["edge_clearance"])
        rec["diag"]["netlist"] = netlist_health(netlist)
        rec["diag"]["hit_time_budget"] = st["seconds"] >= route_time - 4   # the router stops ~3 s before its deadline
    except Exception as e:  # noqa: BLE001
        rec["error"] = f"{type(e).__name__}: {e}"
        rec["traceback"] = traceback.format_exc()[-2000:]
    rec["runtime_s"] = round(time.monotonic() - t0, 1)
    return rec


def _child(q, *args):
    q.put(json.dumps(run_one(*args), default=str))


def run_limited(name, path, out_dir, route_time, limit):
    ctx = mp.get_context("spawn" if sys.platform == "win32" else "fork")
    q = ctx.Queue()
    proc = ctx.Process(target=_child, args=(q, name, path, out_dir, route_time), daemon=True)
    t0 = time.monotonic()
    proc.start()
    try:
        rec = json.loads(q.get(timeout=limit))
    except Exception:  # noqa: BLE001  queue.Empty -> time limit
        proc.kill()
        rec = {"name": name, "file": os.path.relpath(path, ROOT),
               "error": f"timeout: no result after {limit:.0f} s", "runtime_s": round(time.monotonic() - t0, 1)}
    proc.join(5)
    return rec


# ------------------------------------------------------------------ report
def _fmt_row(r):
    if "error" in r:
        return f"| {r['name']} | ERROR | | | | | | | | | | {r['error'][:60]} |"
    d = r["diag"]
    gen = ", ".join(sorted({g["footprint_name"].split(":")[-1] or g["lib_id"].split(":")[-1] for g in d["generic"]}))
    w, h = r["board_mm"]
    return (f"| {r['name']} | {r['parts']} | {r['nets']} | {len(d['generic'])} | {w:g} x {h:g} | "
            f"{r['completion_pct']}% ({r['routed']}/{r['connections']}) | {len(r['unrouted_nets'])} | {r['vias']} | "
            f"{r['track_mm']:g} | {r['drc']} | {r['runtime_s']} | {gen} |")


def summary(results):
    ok = [r for r in results if "error" not in r]
    lines = []
    if ok:
        conn = sum(r["connections"] for r in ok)
        routed = sum(r["routed"] for r in ok)
        lines += [
            f"- Boards: {len(results)} run, {len(ok)} built, {len(results) - len(ok)} failed; "
            f"{sum(r['completion_pct'] == 100.0 for r in ok)} routed 100%, "
            f"{sum(r['status'] == 'complete' for r in ok)} 'complete' (100% and 0 violations)",
            f"- Connections: {routed}/{conn} routed ({100 * routed / max(conn, 1):.1f}%), mean per-board completion "
            f"{sum(r['completion_pct'] for r in ok) / len(ok):.1f}%",
            f"- Unrouted nets: {sum(len(r['unrouted_nets']) for r in ok)} in total; clearance violations: "
            f"{sum(r['drc'] for r in ok)}; copper removed by the final clearance pass: "
            f"{sum(r['removed_for_clearance'] for r in ok)} items",
            f"- Vias: {sum(r['vias'] for r in ok)}; track: {sum(r['track_mm'] for r in ok):.0f} mm vs "
            f"{sum(r['diag']['mst_mm'] for r in ok):.0f} mm straight-line MST "
            f"(detour x{sum(r['track_mm'] for r in ok) / max(sum(r['diag']['mst_mm'] for r in ok), 1):.2f}, "
            f"includes unrouted MST)",
            f"- Parts: {sum(r['parts'] for r in ok)}; placeholder footprints: "
            f"{sum(len(r['diag']['generic']) for r in ok)} on {sum(bool(r['diag']['generic']) for r in ok)} boards",
            f"- Mean runtime {sum(r['runtime_s'] for r in ok) / len(ok):.1f} s, max {max(r['runtime_s'] for r in ok)} s",
            f"- Imported connectivity: {sum(r['diag']['netlist']['pins_connected'] for r in ok)} of "
            f"{sum(r['diag']['netlist']['pins'] for r in ok)} symbol pins are on a net with 2+ pins "
            f"(the rest are no-connect or dangling in the source schematics)",
        ]
        lines.append(f"- Ground net: {sum(r['diag']['gnd_connections'] for r in ok)} of {conn} connections "
                     f"({100 * sum(r['diag']['gnd_connections'] for r in ok) / max(conn, 1):.0f}%); all supply nets "
                     f"incl. ground: {sum(r['diag']['supply_connections'] for r in ok)} "
                     f"({100 * sum(r['diag']['supply_connections'] for r in ok) / max(conn, 1):.0f}%); "
                     f"{conn / max(sum(r['parts'] for r in ok), 1):.1f} connections per part")
        fs = {}
        for r in ok:
            for k, v in r["diag"]["fp_source"].items():
                fs[k] = fs.get(k, 0) + v
        lines.append("- Footprint source: " + ", ".join(f"{k} {v}" for k, v in fs.items()))
        vf = [r["verify"] for r in ok if "verify" in r]
        lines.append(f"- Independent re-check of the written .kicad_pcb files: {sum(v['clearance'] for v in vf)} "
                     f"clearance violations, {sum(v['edge'] for v in vf)} edge violations, "
                     f"{sum(v['missing_links'] for v in vf)} missing links on {sum(v['nets_split'] for v in vf)} nets "
                     f"(router reported {sum(r['connections'] - r['routed'] for r in ok)})")
        grown = [r for r in ok if r["diag"]["real_board_mm_min"]]
        if grown:
            a0 = sum(r["board_mm"][0] * r["board_mm"][1] for r in grown)
            a1 = sum(r["diag"]["real_board_mm_min"][0] * r["diag"]["real_board_mm_min"][1] for r in grown)
            lines.append(f"- With real package sizes the {len(grown)} boards with placeholders would collide in "
                         f"{sum(bool(r['diag']['real_size_collisions']) for r in grown)} boards "
                         f"({sum(len(r['diag']['real_size_collisions']) for r in grown)} part pairs) and need at "
                         f"least {a1 / a0:.2f}x the board area")
        dd = sorted(c["mm"] for r in ok for c in r["diag"]["decaps"])
        if dd:
            lines.append(f"- Decoupling cap supply pad -> nearest IC pin on its rail: median {dd[len(dd) // 2]} mm, "
                         f"min {dd[0]} mm, max {dd[-1]} mm ({len(dd)} caps)")
        sw = [r["diag"]["supply_widened_pct"] for r in ok if r["diag"]["supply_widened_pct"] is not None]
        if sw:
            lines.append(f"- Supply track length at full power width: mean {sum(sw) / len(sw):.0f}% per board")
    return lines


def causes_table(results):
    ok = [r for r in results if "error" not in r]

    def row(label, boards, count, note=""):
        return f"| {label} | {boards} | {count} | {note} |"
    gen_items = [g for r in ok for g in r["diag"]["generic"]]
    by_reason = {}
    for g in gen_items:
        by_reason[g["reason"]] = by_reason.get(g["reason"], 0) + 1
    cause_links, cause_boards = {}, {}
    for r in ok:
        for c, n in r["diag"]["unrouted_causes"].items():
            cause_links[c] = cause_links.get(c, 0) + n
            cause_boards[c] = cause_boards.get(c, 0) + 1
    out = ["| Cause | Boards | Count | Notes |", "|---|---|---|---|",
           row("Placeholder footprints", sum(bool(r["diag"]["generic"]) for r in ok), len(gen_items),
               "; ".join(f"{k}: {v}" for k, v in sorted(by_reason.items()))),
           row("Placeholders whose symbol's ki_fp_filters name a package the generator can already draw",
               sum(any(g["filter_candidate"] for g in r["diag"]["generic"]) for r in ok),
               sum(1 for g in gen_items if g["filter_candidate"]),
               ", ".join(sorted({g["lib_id"].split(":")[-1] + " -> " + g["filter_candidate"].split(":")[-1]
                                 for g in gen_items if g["filter_candidate"]}))),
           row("Placeholders that would collide with neighbours at the real package size",
               sum(bool(r["diag"]["real_size_collisions"]) for r in ok),
               sum(len(r["diag"]["real_size_collisions"]) for r in ok), "part pairs"),
           row("Pins with no pad on the chosen footprint", sum(bool(r["diag"]["missing_pad_notes"]) for r in ok),
               sum(len(r["diag"]["missing_pad_notes"]) for r in ok), "parts"),
           row("Connectors > %g mm from the board edge" % CONN_EDGE_MM,
               sum(bool(r["diag"]["connectors_off_edge"]) for r in ok),
               f"{sum(len(r['diag']['connectors_off_edge']) for r in ok)} of "
               f"{sum(len(r['diag']['connectors']) for r in ok)}", "connectors"),
           row("Connectors not even on the outermost row (edge distance > %g mm board margin)" % BOARD_MARGIN,
               sum(bool(r["diag"]["connectors_not_outermost"]) for r in ok),
               f"{sum(len(r['diag']['connectors_not_outermost']) for r in ok)} of "
               f"{sum(len(r['diag']['connectors']) for r in ok)}", "connectors"),
           row("Decoupling caps > %g mm from their IC supply pin" % DECAP_MAX_MM,
               sum(bool(r["diag"]["decaps_far"]) for r in ok),
               f"{sum(len(r['diag']['decaps_far']) for r in ok)} of {sum(len(r['diag']['decaps']) for r in ok)}",
               "caps"),
           row("Crystals > %g mm from the MCU" % XTAL_MAX_MM, sum(bool(r["diag"]["crystals_far"]) for r in ok),
               f"{sum(len(r['diag']['crystals_far']) for r in ok)} of {sum(len(r['diag']['crystals']) for r in ok)}",
               "crystals"),
           row("Connectors/USB/battery the placer does not treat as connectors",
               sum(any("connector" in m for m in r["diag"]["misclassified"]) for r in ok),
               sum(sum("connector" in m for m in r["diag"]["misclassified"]) for r in ok), "ref prefix U/B/XTAL"),
           row("Crystals placed as ICs (wide fan-out gap)",
               sum(any("crystal" in m for m in r["diag"]["misclassified"]) for r in ok),
               sum(sum("crystal" in m for m in r["diag"]["misclassified"]) for r in ok), ""),
           row("No mounting holes", sum(r["diag"]["mounting_holes"] == 0 for r in ok), "",
               f"holes need a 35 mm short side; largest short side here "
               f"{max(r['diag']['min_board_side_mm'] for r in ok)} mm"),
           row("THT package (DIP/SIP/module) drawn as an SMD placeholder", sum(bool(r["diag"]["tht_as_smd"]) for r in ok),
               sum(len(r["diag"]["tht_as_smd"]) for r in ok), "parts"),
           row("RF module (ESP32) with no antenna keep-out", sum(bool(r["diag"]["rf_modules"]) for r in ok),
               sum(len(r["diag"]["rf_modules"]) for r in ok),
               "edge distance mm: " + ", ".join(f"{r['name']} {v}" for r in ok
                                                for v in r["diag"]["rf_module_edge_mm"].values())),
           row("Polarised 2-pin parts (LED/diode/CP) with no polarity mark", sum(bool(r["diag"]["no_polarity_mark"]) for r in ok),
               sum(len(r["diag"]["no_polarity_mark"]) for r in ok), "parts"),
           row("Router used its whole time budget", sum(r["diag"]["hit_time_budget"] for r in ok), "",
               "boards"),
           row("Schematic: parts with no connection at all", sum(bool(r["diag"]["netlist"]["floating_parts"]) for r in ok),
               sum(len(r["diag"]["netlist"]["floating_parts"]) for r in ok), "parts (source design incomplete)"),
           row("Schematic: 2-pin parts with one pin open", sum(bool(r["diag"]["netlist"]["half_connected_2pin"]) for r in ok),
               sum(len(r["diag"]["netlist"]["half_connected_2pin"]) for r in ok), "parts"),
           row("Schematic: single-pin nets", sum(bool(r["diag"]["netlist"]["single_pin_nets"]) for r in ok),
               sum(len(r["diag"]["netlist"]["single_pin_nets"]) for r in ok), "nets"),
           row("Courtyard overlaps", sum(bool(r["diag"]["courtyard_overlaps"]) for r in ok),
               sum(len(r["diag"]["courtyard_overlaps"]) for r in ok), "pairs"),
           row("Reference text on another pad / off board", sum(bool(r["diag"]["silk_ref_on_pad_or_off_board"])
                                                                for r in ok),
               sum(r["diag"]["silk_ref_on_pad_or_off_board"] for r in ok), "generated footprints"),
           row("Parts with no silkscreen outline / polarity mark beyond pin-1 dot", len(ok),
               sum(r["diag"]["parts_without_silk_outline"] for r in ok), "all generated footprints")]
    for c in sorted(cause_links, key=lambda c: -cause_links[c]):
        out.append(row(f"Unrouted: {c}", cause_boards[c], cause_links[c], "missing links"))
    out.append(row("Unrouted links on the ground net", sum(r["diag"]["unrouted_ground_links"] > 0 for r in ok),
                   sum(r["diag"]["unrouted_ground_links"] for r in ok), "(subset of the above)"))
    return out


def write_report(results, args):
    head = ["# CircuitProof PCB layout benchmark", "",
            f"Generated by `backend/app/pcb_bench.py` on {time.strftime('%Y-%m-%d %H:%M')}; built-in schematic "
            f"reader (no kicad-cli), no KiCad footprint libraries (footprints drawn from their names), "
            f"route_time_s={args.route_time}, per-board limit {args.limit:.0f} s, jobs={args.jobs}.", "",
            "## Summary", ""] + summary(results)
    head += ["", "## Per board (worst first)", "",
             "| Board | Parts | Nets | Placeholders | Board mm | Routed | Unrouted nets | Vias | Track mm | "
             "Violations | Time s | Placeholder footprints |", "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    order = sorted(results, key=lambda r: (("error" not in r), r.get("completion_pct", -1)))
    head += [_fmt_row(r) for r in order]
    head += ["", "## Causes across all boards (measured)", ""] + causes_table(results)
    head += ["", "## Per-board detail", ""]
    for r in order:
        head.append(f"### {r['name']} ({r['file']})")
        if "error" in r:
            head += ["", "```", r.get("traceback", r["error"]), "```", ""]
            continue
        d = r["diag"]
        head.append("")
        if d["generic"]:
            head.append("- Placeholders: " + "; ".join(f"{g['ref']} {g['lib_id']} -> "
                                                       f"`{g['footprint_name'] or '(none)'}` ({g['reason']})"
                                                       for g in d["generic"]))
        if d["generic"]:
            head.append("- Placeholder vs real size (mm): " + "; ".join(
                f"{g['ref']} {g['placeholder_mm'][0]}x{g['placeholder_mm'][1]} vs "
                f"{(str(g['real_mm'][0]) + 'x' + str(g['real_mm'][1])) if g['real_mm'] else '?'}"
                f"{' (' + g['real'] + ')' if g['real'] else ''}"
                f"{'; filters ' + repr(g['fp_filters']) if g['fp_filters'] else ''}"
                f"{' -> ' + g['filter_candidate'] if g['filter_candidate'] else ''}" for g in d["generic"]))
        if d["real_size_collisions"]:
            head.append(f"- At real size: {len(d['real_size_collisions'])} collisions "
                        f"({', '.join(a + '/' + b for a, b in d['real_size_collisions'][:8])}), board >= "
                        f"{d['real_board_mm_min'][0]} x {d['real_board_mm_min'][1]} mm")
        v = r.get("verify")
        if v and (v["clearance"] or v["edge"] or v["missing_links"]):
            head.append(f"- File re-check: {v['clearance']} clearance, {v['edge']} edge, {v['missing_links']} missing "
                        f"links {v['examples']}")
        if d["missing_pad_notes"]:
            head.append("- " + "; ".join(d["missing_pad_notes"]))
        if d["unrouted_detail"]:
            head.append("- Unrouted: " + "; ".join(
                f"{u['net']} x{u['missing']} [{u['cause']}; left out {','.join(u['left_out'])}"
                f"{('; dead ' + ','.join(u['dead_pads'])) if u['dead_pads'] else ''}]"
                for u in d["unrouted_detail"]))
        if d["connectors"]:
            head.append("- Connector edge distance (mm): " + ", ".join(f"{c['ref']} {c['edge_mm']} ({c['placed_as']})"
                                                                   for c in d["connectors"]))
        if d["decaps_far"]:
            head.append("- Far decoupling: " + ", ".join(f"{c['ref']} ({c['rail']} -> {c['ic']}) {c['mm']} mm"
                                                         for c in d["decaps_far"]))
        if d["crystals"]:
            head.append("- Crystal to MCU: " + ", ".join(f"{x['ref']} {x['mm']} mm" for x in d["crystals"]))
        nh = d["netlist"]
        if nh["floating_parts"] or nh["half_connected_2pin"] or nh["single_pin_nets"]:
            head.append(f"- Schematic gaps: unconnected parts {nh['floating_parts'] or '-'}; one pin open "
                        f"{nh['half_connected_2pin'] or '-'}; single-pin nets {nh['single_pin_nets'] or '-'}")
        if d["misclassified"]:
            head.append("- Placer class: " + "; ".join(d["misclassified"]))
        if d["tht_as_smd"] or d["rf_modules"] or d["no_polarity_mark"]:
            head.append(f"- THT drawn as SMD: {d['tht_as_smd'] or '-'}; RF modules: {d['rf_modules'] or '-'}; "
                        f"no polarity mark: {d['no_polarity_mark'] or '-'}")
        head.append(f"- Fill {d['fill_pct']}% of board area by courtyards; mounting holes {d['mounting_holes']}; "
                    f"fine-pitch pads {d['fine_pitch_pads']}; track {r['track_mm']} mm vs MST {d['mst_mm']} mm; "
                    f"router {r['router_s']} s, {r['passes']} passes")
        if r.get("import_warnings"):
            head.append(f"- Import warnings: {len(r['import_warnings'])} (e.g. {r['import_warnings'][0]})")
        head.append("")
    tail = ""
    if RESULTS.exists():
        old = RESULTS.read_text(encoding="utf-8")
        if MARKER in old:
            tail = old[old.index(MARKER):]
    text = "\n".join(head) + "\n" + (tail or MARKER + "\n")
    Path(args.report).write_text(text, encoding="utf-8")
    with open(os.path.join(args.out, "pcb_bench_results.json"), "w", encoding="utf-8") as f:
        json.dump(results, f, indent=1, default=str)   # raw records next to the boards, not in the repo


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("only", nargs="*", help="board names to run (default: all)")
    ap.add_argument("--out", help="folder for the generated boards (default: backend/app/pcb_bench_out)")
    ap.add_argument("--route-time", type=float, default=20.0, help="router time budget per board (s)")
    ap.add_argument("--limit", type=float, default=120.0, help="hard wall-clock limit per board (s)")
    ap.add_argument("--jobs", type=int, default=1, help="boards in parallel (the router's budget is wall-clock, "
                                                         "so parallel runs on few cores route worse)")
    ap.add_argument("--report", default=str(RESULTS))
    args = ap.parse_args()
    out = args.out = args.out or str(HERE / "pcb_bench_out")
    todo = [(n, p) for n, p in designs() if not args.only or n in args.only]
    print(f"{len(todo)} designs -> {out}")
    jobs = []
    if args.jobs > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(args.jobs) as ex:
            jobs = list(ex.map(lambda t: run_limited(t[0], t[1], os.path.join(out, t[0]), args.route_time,
                                                     args.limit), todo))
    else:
        for n, p in todo:
            jobs.append(run_limited(n, p, os.path.join(out, n), args.route_time, args.limit))
            r = jobs[-1]
            print(f"  {n:32s} " + (r["error"][:70] if "error" in r else
                                    f"{r['completion_pct']:5.1f}%  {r['runtime_s']:5.1f}s"), flush=True)
    print()
    print(f"{'board':32s} {'parts':>5} {'nets':>4} {'gen':>3} {'board mm':>13} {'routed':>13} {'unr':>3} "
          f"{'vias':>4} {'track':>7} {'drc':>3} {'time':>5}")
    for r in sorted(jobs, key=lambda r: (("error" not in r), r.get("completion_pct", -1))):
        if "error" in r:
            print(f"{r['name']:32s} ERROR {r['error'][:80]}")
            continue
        w, h = r["board_mm"]
        print(f"{r['name']:32s} {r['parts']:5d} {r['nets']:4d} {len(r['diag']['generic']):3d} {w:6.1f}x{h:<6.1f} "
              f"{r['completion_pct']:5.1f}% {r['routed']:3d}/{r['connections']:<3d} {len(r['unrouted_nets']):3d} "
              f"{r['vias']:4d} {r['track_mm']:7.1f} {r['drc']:3d} {r['runtime_s']:5.1f}")
    print()
    print("\n".join(summary(jobs)))
    write_report(jobs, args)
    print(f"\nReport: {args.report}\nBoards: {out}")


if __name__ == "__main__":
    main()
