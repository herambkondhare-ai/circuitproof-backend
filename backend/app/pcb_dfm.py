"""
Track quality and manufacturability (pcb_dfm.py)

    issues = audit_tracks(router)        # what a PCB reviewer would circle in red
    n = clean_tracks(router)             # fix what can be fixed without rerouting
    dfm = fab_check(router, parts, board, holes, layers)   # against the board house's limits

Reviewer findings (audit_tracks):
  duplicate      two segments covering the same stretch of copper (same net, same layer)
  backtrack      a track that doubles back on itself
  stub           a track end that touches nothing (dangling copper, an antenna)
  overshoot      a track that runs past the pad it ends on
  loop           a net that closes a ring of track (a second, redundant path)
  acute          two segments meeting at less than 90 degrees (acid trap, etched unevenly)
  crossing       two segments of different nets crossing on one layer (a short)
  fragment       a straight run split into several collinear segments (harmless, untidy)
"""

import math
from collections import defaultdict

from pcb_geometry import Capsule, Circle, Rect, distance

EPS = 1e-4

# JLCPCB standard capabilities (no extra cost options), mm
FAB = {
    1: {"min_track": 0.10, "min_space": 0.10, "min_drill": 0.30, "min_annular": 0.13, "hole_to_edge": 0.30,
        "copper_to_edge": 0.30, "min_via_dia": 0.50},
    2: {"min_track": 0.10, "min_space": 0.10, "min_drill": 0.30, "min_annular": 0.13, "hole_to_edge": 0.30,
        "copper_to_edge": 0.30, "min_via_dia": 0.50},
    4: {"min_track": 0.09, "min_space": 0.09, "min_drill": 0.20, "min_annular": 0.13, "hole_to_edge": 0.30,
        "copper_to_edge": 0.30, "min_via_dia": 0.45},
}


def _key(p):
    return (round(p[0], 3), round(p[1], 3))


def _pad_at(router, pt, layer, net):
    """Pads of `net` on `layer` that contain point pt."""
    probe = Circle(pt[0], pt[1], 0.0)
    out = []
    for cu in router.index.near(probe.bbox(), 0.01):
        if cu.kind == "pad" and cu.net == net and layer in cu.layers and distance(probe, cu.shape) <= EPS:
            out.append(cu)
    return out


def _via_at(router, pt, net):
    return [v for v in router.vias if v["net"] == net and math.dist(v["at"], pt) <= 1e-3]


def _angle(a, b, c):
    """Angle at b between b->a and b->c, degrees."""
    v1 = (a[0] - b[0], a[1] - b[1])
    v2 = (c[0] - b[0], c[1] - b[1])
    n1, n2 = math.hypot(*v1), math.hypot(*v2)
    if n1 < EPS or n2 < EPS:
        return 180.0
    cos = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
    return math.degrees(math.acos(cos))


def _collinear_overlap(t, u):
    """Length of overlap when segments t and u lie on one line (same net/layer assumed)."""
    (ax, ay), (bx, by) = t["start"], t["end"]
    (cx, cy), (dx, dy) = u["start"], u["end"]
    L = math.dist((ax, ay), (bx, by))
    if L < EPS:
        return 0.0
    ux, uy = (bx - ax) / L, (by - ay) / L
    for px, py in ((cx, cy), (dx, dy)):
        if abs((px - ax) * uy - (py - ay) * ux) > 1e-3:
            return 0.0
    t1 = (cx - ax) * ux + (cy - ay) * uy
    t2 = (dx - ax) * ux + (dy - ay) * uy
    return max(0.0, min(L, max(t1, t2)) - max(0.0, min(t1, t2)))


def audit_tracks(router):
    """Reviewer findings on the routed copper: {kind: [details]}."""
    names = {v: k for k, v in router.net_ids.items()}
    out = defaultdict(list)
    by = defaultdict(list)                                  # (net, layer) -> tracks
    for t in router.tracks:
        by[(t["net"], t["layer"])].append(t)
    for (net, layer), ts in by.items():
        ends = defaultdict(list)                            # point -> [(track, other end)]
        for t in ts:
            if math.dist(t["start"], t["end"]) < EPS:
                out["zero_length"].append(names[net])
                continue
            ends[_key(t["start"])].append((t, t["end"]))
            ends[_key(t["end"])].append((t, t["start"]))
        for i, t in enumerate(ts):
            for u in ts[i + 1:]:
                ov = _collinear_overlap(t, u)
                if ov > 0.01:
                    same_dir = (u["start"] == t["end"] or u["end"] == t["start"])
                    out["backtrack" if same_dir else "duplicate"].append((names[net], round(ov, 2)))
        for p, lst in ends.items():
            pt = (p[0], p[1])
            if len(lst) == 1:
                t, other = lst[0]
                if not _pad_at(router, pt, layer, net) and not _via_at(router, pt, net):
                    if not _end_connected(router, ts, t, pt):     # counting the track's width
                        out["stub"].append((names[net], pt))
                else:
                    for pad in _pad_at(router, pt, layer, net):
                        sh = pad.shape
                        c = (sh.cx, sh.cy) if not isinstance(sh, Capsule) else ((sh.x1 + sh.x2) / 2,
                                                                                (sh.y1 + sh.y2) / 2)
                        # the track passes the pad centre and leaves the pad on the far side
                        if math.dist(other, c) > 1e-3 and _angle(other, c, pt) < 60 and \
                                math.dist(c, pt) > 0.05 and distance(Circle(*pt, 0.0), sh) <= EPS:
                            beyond = math.dist(other, pt) > math.dist(other, c) + 0.05
                            if beyond:
                                out["overshoot"].append((names[net], pt))
            if len(lst) == 2:
                (t1, a), (t2, b) = lst
                ang = _angle(a, pt, b)
                if ang < 89.0 and not _pad_at(router, pt, layer, net) and not _via_at(router, pt, net):
                    out["acute"].append((names[net], pt, round(ang)))
                if abs(ang - 180) < 0.5:
                    out["fragment"].append((names[net], pt))
    # different nets crossing on one layer
    for layer in router.LAYERS:
        segs = [t for t in router.tracks if t["layer"] == layer]
        for i, t in enumerate(segs):
            ct = Capsule(*t["start"], *t["end"], t["width"] / 2)
            for u in segs[i + 1:]:
                if u["net"] != t["net"] and distance(ct, Capsule(*u["start"], *u["end"], u["width"] / 2)) <= 0:
                    out["crossing"].append((names[t["net"]], names[u["net"]]))
    # loops: a ring of copper in one net (more edges than a tree needs)
    for net in {t["net"] for t in router.tracks}:
        nodes, edges = set(), 0
        parent = {}

        def find(a):
            while parent.setdefault(a, a) != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a
        for t in router.tracks:
            if t["net"] != net or math.dist(t["start"], t["end"]) < EPS:
                continue
            a, b = (_key(t["start"]), t["layer"]), (_key(t["end"]), t["layer"])
            if find(a) == find(b):
                out["loop"].append(names[net])
            parent[find(a)] = find(b)
    return dict(out)


def summarize(issues):
    return {k: len(v) for k, v in issues.items()}


# ------------------------------------------------------------------ clean-up
def _merge_collinear(ts, keep_points):
    """Merge segments of one net/layer that lie on one line and overlap or meet end to end at a free point
    (no pad, via or third track there). Returns the new list."""
    changed = True
    ts = [dict(t) for t in ts if math.dist(t["start"], t["end"]) >= EPS]
    while changed:
        changed = False
        deg = defaultdict(int)
        for t in ts:
            deg[_key(t["start"])] += 1
            deg[_key(t["end"])] += 1
        for i, t in enumerate(ts):
            for j in range(i + 1, len(ts)):
                u = ts[j]
                ov = _collinear_overlap(t, u)
                meet = None
                for p in (t["start"], t["end"]):
                    for q in (u["start"], u["end"]):
                        if _key(p) == _key(q):
                            meet = _key(p)
                if ov <= 0.01:
                    # end to end on one line, at a point nothing else uses: one segment
                    if meet is None or deg[meet] != 2 or meet in keep_points:
                        continue
                    a = t["start"] if _key(t["start"]) != meet else t["end"]
                    b = u["start"] if _key(u["start"]) != meet else u["end"]
                    if abs(_angle(a, meet, b) - 180) > 0.5:
                        continue
                pts = [t["start"], t["end"], u["start"], u["end"]]
                (ax, ay), (bx, by) = t["start"], t["end"]
                L = math.dist((ax, ay), (bx, by))
                if L < EPS:
                    continue
                ux, uy = (bx - ax) / L, (by - ay) / L
                if ov <= 0.01 and any(abs((px - ax) * uy - (py - ay) * ux) > 1e-3 for px, py in pts):
                    continue
                proj = sorted(pts, key=lambda p: (p[0] - ax) * ux + (p[1] - ay) * uy)
                merged = dict(t, start=proj[0], end=proj[-1], width=max(t["width"], u["width"]))
                ts = [x for k, x in enumerate(ts) if k not in (i, j)] + [merged]
                changed = True
                break
            if changed:
                break
    return ts


def clean_tracks(router, parts=None):
    """Tidy the routed copper without rerouting: duplicates and doubled-back tracks merged, collinear pieces joined,
    dangling stubs and redundant loops removed, acute corners chamfered. Each step is checked on its own: a step
    that would cost a connection or break clearance is undone, the others stay. Returns {fix: count}."""
    from pcb import connectivity, drc
    want = {n: sorted(map(sorted, g)) for n, g in connectivity(router).items()}
    base_drc = len(drc(router, router.rules))
    stats = defaultdict(int)
    pad_shapes = [(cu, cu.shape) for cu in router.pad_cu.values()]

    def on_pad(pt, layer, net):
        probe = Circle(pt[0], pt[1], 0.0)
        return any(cu.net == net and layer in cu.layers and distance(probe, sh) <= EPS for cu, sh in pad_shapes)

    def ok():
        return {n: sorted(map(sorted, g)) for n, g in connectivity(router).items()} == want and \
            len(drc(router, router.rules)) <= base_drc

    def step(name, fn):
        saved_t, saved_v = list(router.tracks), list(router.vias)
        n = fn()
        if n and not ok():
            _apply(router, saved_t, saved_v)
            stats["undone_" + name] += 1
        elif n:
            stats[name] += n

    def merge():
        keep = {_key(v["at"]) for v in router.vias}
        by = defaultdict(list)
        for t in router.tracks:
            by[(t["net"], t["layer"])].append(t)
        out = []
        for (net, layer), ts in by.items():
            pad_points = {_key(p) for t in ts for p in (t["start"], t["end"]) if on_pad(p, layer, net)}
            out += _merge_collinear(ts, keep | pad_points)
        n = len(router.tracks) - len(out)
        if n:
            _apply(router, out, router.vias)
        return n

    def stubs():
        keep = {_key(v["at"]) for v in router.vias}
        tracks, n = list(router.tracks), 0
        while True:
            drop = _find_stub(tracks, keep, on_pad, router)
            if drop is None:
                break
            tracks = [t for t in tracks if t is not drop]
            n += 1
        if n:
            _apply(router, tracks, router.vias)
        return n

    def loops():
        n = 0
        for net in sorted({t["net"] for t in router.tracks}):
            while True:
                cyc = _cycle_edges(router, net)
                done = False
                for t in sorted(cyc, key=lambda t: -math.dist(t["start"], t["end"])):
                    trial = [x for x in router.tracks if x is not t]
                    saved = list(router.tracks)
                    _apply(router, trial, router.vias)
                    if {k: sorted(map(sorted, g)) for k, g in connectivity(router).items()} == want:
                        n += 1
                        done = True
                        break
                    _apply(router, saved, router.vias)
                if not done:
                    break
        return n

    step("merged", merge)
    step("stubs_removed", stubs)
    step("loops_removed", loops)
    step("stubs_removed", stubs)          # opening a loop can leave a dead end
    step("merged", merge)
    step("acute_fixed", lambda: _chamfer_acute(router, on_pad))
    return dict(stats)


def _end_connected(router, tracks, t, p):
    """Does track t's end p (with the track's width) touch a pad, via or other track of its net on its layer?"""
    probe = Circle(p[0], p[1], t["width"] / 2)
    for cu in router.index.near(probe.bbox(), 0.01):
        if cu.net == t["net"] and cu.kind in ("pad", "via") and t["layer"] in cu.layers and \
                distance(probe, cu.shape) <= 1e-4:
            return True
    for u in tracks:
        if u is not t and u["net"] == t["net"] and u["layer"] == t["layer"] and \
                distance(probe, Capsule(*u["start"], *u["end"], u["width"] / 2)) <= 1e-4:
            return True
    return False


def _find_stub(tracks, keep, on_pad, router=None):
    """A segment with an end that touches nothing of its net on its layer (counting track width), or None."""
    for t in tracks:
        for p in (t["start"], t["end"]):
            if _key(p) in keep:
                continue
            if router is not None:
                if not _end_connected(router, tracks, t, p):
                    return t
                continue
            if on_pad(p, t["layer"], t["net"]):
                continue
            probe = Circle(p[0], p[1], 0.0)
            if not any(u is not t and u["net"] == t["net"] and u["layer"] == t["layer"] and
                       distance(probe, Capsule(*u["start"], *u["end"], 0.0)) <= 1e-3 for u in tracks):
                return t
    return None


def _apply(router, tracks, vias):
    router.tracks = []
    router.vias = []
    router.rebuild()
    for t in tracks:
        router.add_track([t["start"], t["end"]], t["layer"], t["net"], t.get("conn"))
        router.tracks[-1]["width"] = t["width"]
        cu = router.tracks[-1]["cu"]
        if abs(t["width"] - router.rules.track) > 1e-9:     # keep widened supply tracks' real width
            router.index.remove(cu)
            cu = router.index.add(type(cu)(Capsule(*t["start"], *t["end"], t["width"] / 2), cu.net, cu.layers,
                                           "track", item=router.tracks[-1]))
            router.tracks[-1]["cu"] = cu
            router.stamp(cu)
    for v in vias:
        router.add_via(*v["at"], v["net"], v.get("conn"))


def _cycle_edges(router, net):
    """Track segments of `net` that lie on a cycle (pads and vias join the points they touch)."""
    nodes = {}

    def node(p, layer):
        return nodes.setdefault((_key(p), layer), len(nodes))
    ts = [t for t in router.tracks if t["net"] == net]
    parent = {}

    def find(a):
        while parent.setdefault(a, a) != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a
    # pads and vias: every track end on the same pad / via is the same node
    groups = defaultdict(list)
    for t in ts:
        for p in (t["start"], t["end"]):
            probe = Circle(p[0], p[1], 0.0)
            for cu in router.index.near(probe.bbox(), 0.01):
                if cu.net == net and cu.kind in ("pad", "via") and t["layer"] in cu.layers and \
                        distance(probe, cu.shape) <= EPS:
                    groups[id(cu)].append(node(p, t["layer"]))
    for g in groups.values():
        for a in g[1:]:
            parent[find(a)] = find(g[0])
    on_cycle = []
    for t in ts:
        a, b = find(node(t["start"], t["layer"])), find(node(t["end"], t["layer"]))
        if a == b:
            on_cycle.append(t)
        else:
            parent[a] = b
    return on_cycle


def _chamfer_acute(router, on_pad):
    fixed = 0
    for _ in range(3):
        by_pt = defaultdict(list)
        for t in router.tracks:
            by_pt[(_key(t["start"]), t["layer"], t["net"])].append(("s", t))
            by_pt[(_key(t["end"]), t["layer"], t["net"])].append(("e", t))
        did = False
        for (p, layer, net), lst in by_pt.items():
            if len(lst) != 2 or on_pad(p, layer, net) or any(math.dist(v["at"], p) < 1e-3 for v in router.vias):
                continue
            (s1, t1), (s2, t2) = lst
            a = t1["end"] if s1 == "s" else t1["start"]
            b = t2["end"] if s2 == "s" else t2["start"]
            if _angle(a, p, b) >= 89.0:
                continue
            d = min(0.6, math.dist(a, p) / 2, math.dist(b, p) / 2)
            if d < 0.1:
                continue
            ca = (p[0] + (a[0] - p[0]) * d / math.dist(a, p), p[1] + (a[1] - p[1]) * d / math.dist(a, p))
            cb = (p[0] + (b[0] - p[0]) * d / math.dist(b, p), p[1] + (b[1] - p[1]) * d / math.dist(b, p))
            w = max(t1["width"], t2["width"])
            chord = Capsule(*ca, *cb, w / 2)
            if not router.index.clear(chord, net, (layer,), router.rules.clearance):
                continue
            rest = [t for t in router.tracks if t is not t1 and t is not t2]
            rest += [dict(t1, start=a, end=ca), dict(t2, start=b, end=cb), dict(t1, start=ca, end=cb, width=w)]
            _apply(router, rest, router.vias)
            fixed += 1
            did = True
            break
        if not did:
            break
    return fixed


# ------------------------------------------------------------------ board house limits
def fab_check(router, parts, board, holes, layers, track_issues=None):
    """Check the finished board against JLCPCB's standard (no-extra-cost) capabilities. Returns
    {"house", "ok", "checks": [{"check", "value", "limit", "ok"}]}."""
    lim = FAB.get(layers, FAB[2])
    rules = router.rules
    checks = []

    def add(name, value, limit, ok, unit="mm"):
        checks.append({"check": name, "value": f"{value:.2f} {unit}" if isinstance(value, float) else str(value),
                       "limit": f"{limit:.2f} {unit}" if isinstance(limit, float) else str(limit), "ok": bool(ok)})

    widths = [t["width"] for t in router.tracks] or [rules.track]
    add("narrowest track", min(widths), lim["min_track"], min(widths) >= lim["min_track"] - 1e-9)
    add("track-to-copper clearance", rules.clearance, lim["min_space"], rules.clearance >= lim["min_space"] - 1e-9)
    if router.vias:
        add("via drill", rules.via_drill, lim["min_drill"], rules.via_drill >= lim["min_drill"] - 1e-9)
        ring = (rules.via_size - rules.via_drill) / 2
        add("via annular ring", ring, lim["min_annular"], ring >= lim["min_annular"] - 1e-9)
    small_drill, thin_ring, near_edge = [], [], []
    x0, y0, x1, y1 = board
    for p in parts.values():
        for pd in p.fp.pads:
            if not pd.drill:
                continue
            d = min(getattr(pd, "slot", None) or (pd.drill, pd.drill))
            if d < lim["min_drill"] - 1e-9:
                small_drill.append(f"{p.ref}.{pd.num}")
            if pd.kind == "thru_hole" and (min(pd.w, pd.h) - d) / 2 < lim["min_annular"] - 1e-9:
                thin_ring.append(f"{p.ref}.{pd.num}")
            cx, cy = p.xform(pd.x, pd.y)
            if min(cx - x0, cy - y0, x1 - cx, y1 - cy) - d / 2 < lim["hole_to_edge"] - 1e-9:
                near_edge.append(f"{p.ref}.{pd.num}")
    for hx, hy, r in holes:
        if min(hx - x0, hy - y0, x1 - hx, y1 - hy) - r < lim["hole_to_edge"] - 1e-9:
            near_edge.append("mounting hole")
    add("smallest pad drill", "none below limit" if not small_drill else ", ".join(small_drill[:5]),
        f"{lim['min_drill']:.2f} mm", not small_drill, "")
    add("through-hole annular rings", "all wide enough" if not thin_ring else ", ".join(thin_ring[:5]),
        f"{lim['min_annular']:.2f} mm", not thin_ring, "")
    add("holes away from the board edge", "all clear" if not near_edge else ", ".join(near_edge[:5]),
        f"{lim['hole_to_edge']:.2f} mm", not near_edge, "")
    add("copper to board edge", rules.edge_clearance, lim["copper_to_edge"],
        rules.edge_clearance >= lim["copper_to_edge"] - 1e-9)
    w, h = x1 - x0, y1 - y0
    add("board size", f"{w:.1f} x {h:.1f} mm", "10 x 10 mm minimum", min(w, h) >= 10.0, "")
    if track_issues is not None:
        bad = {k: v for k, v in track_issues.items() if k in ("crossing", "stub", "duplicate", "backtrack", "loop")}
        add("track defects (crossings, stubs, duplicates, loops)", "none" if not bad else
            ", ".join(f"{k} {v}" for k, v in bad.items()), "none", not bad, "")
        acute = track_issues.get("acute", 0)
        add("acute-angle corners (acid traps)", acute, "none ideally", acute == 0, "")
    return {"house": "JLCPCB standard", "layers": layers,
            "ok": all(c["ok"] for c in checks if not c["check"].startswith("acute")), "checks": checks}
