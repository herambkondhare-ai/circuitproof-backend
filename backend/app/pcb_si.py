"""
Signal-integrity review of a routed board (pcb_si.py)

    si = analyze(router, gnd_name)

On a 2-layer board with a ground plane the risks that matter are: signal tracks on the bottom layer, which cut the
plane and force return currents around the cut; top-layer signals that cross such a cut (their return path is
interrupted right there); and long parallel runs of two signals closer than 3x the track width (crosstalk), which
matter most when one of them is a clock or high-speed net. All lengths in mm.
"""

import math
from collections import defaultdict




def _segments(router, layer, nets):
    return [t for t in router.tracks if t["layer"] == layer and t["net"] in nets]


def _cross(a, b):
    """True when segments a and b properly cross (not just touch at an end)."""
    (x1, y1), (x2, y2) = a
    (x3, y3), (x4, y4) = b

    def orient(px, py, qx, qy, rx, ry):
        v = (qx - px) * (ry - py) - (qy - py) * (rx - px)
        return 0 if abs(v) < 1e-9 else (1 if v > 0 else -1)
    o1, o2 = orient(x1, y1, x2, y2, x3, y3), orient(x1, y1, x2, y2, x4, y4)
    o3, o4 = orient(x3, y3, x4, y4, x1, y1), orient(x3, y3, x4, y4, x2, y2)
    return o1 * o2 < 0 and o3 * o4 < 0


def _parallel_overlap(a, b, max_gap):
    """Length over which segments a and b run side by side (within 10 degrees) closer than max_gap (centre to
    centre minus half widths), else 0."""
    (ax1, ay1), (ax2, ay2) = a["start"], a["end"]
    (bx1, by1), (bx2, by2) = b["start"], b["end"]
    la, lb = math.dist((ax1, ay1), (ax2, ay2)), math.dist((bx1, by1), (bx2, by2))
    if la < 0.5 or lb < 0.5:
        return 0.0
    ux, uy = (ax2 - ax1) / la, (ay2 - ay1) / la
    vx, vy = (bx2 - bx1) / lb, (by2 - by1) / lb
    if abs(ux * vy - uy * vx) > math.sin(math.radians(10)):
        return 0.0
    # project b onto a's axis
    t1 = (bx1 - ax1) * ux + (by1 - ay1) * uy
    t2 = (bx2 - ax1) * ux + (by2 - ay1) * uy
    lo, hi = max(0.0, min(t1, t2)), min(la, max(t1, t2))
    if hi - lo <= 0:
        return 0.0
    # perpendicular distance between the axes (b's midpoint of the overlap onto a's line)
    tm = (lo + hi) / 2
    mx, my = ax1 + ux * tm, ay1 + uy * tm
    s = ((mx - bx1) * vx + (my - by1) * vy)
    px, py = bx1 + vx * s, by1 + vy * s
    gap = math.dist((mx, my), (px, py)) - (a["width"] + b["width"]) / 2
    return hi - lo if gap < max_gap else 0.0


def analyze(router, gnd_name=None):
    from pcb import is_fast_net, is_supply
    names = {v: k for k, v in router.net_ids.items()}
    gid = router.net_ids.get(gnd_name) if gnd_name else None
    signal_ids = {i for n, i in router.net_ids.items() if not is_supply(n)}
    non_gnd = {i for i in router.net_ids.values() if i != gid}

    bottom = _segments(router, "B.Cu", non_gnd)
    bottom_by_net = defaultdict(float)
    for t in bottom:
        bottom_by_net[names[t["net"]]] += math.dist(t["start"], t["end"])

    # top-layer signals crossing a bottom-layer track of another net: the plane is cut right under them
    crossings = defaultdict(int)
    tops = _segments(router, "F.Cu", signal_ids)
    for a in tops:
        for b in bottom:
            if b["net"] != a["net"] and _cross((a["start"], a["end"]), (b["start"], b["end"])):
                crossings[names[a["net"]]] += 1

    # parallel runs closer than 3W (edge to edge 2W) between different signal nets on one layer
    coupled = defaultdict(float)
    w = router.rules.track
    for layer in router.LAYERS:
        segs = _segments(router, layer, signal_ids)
        for i, a in enumerate(segs):
            for b in segs[i + 1:]:
                if a["net"] != b["net"]:
                    L = _parallel_overlap(a, b, 2 * w)
                    if L:
                        coupled[tuple(sorted((names[a["net"]], names[b["net"]])))] += L

    pairs = sorted(((round(L, 1), a, b) for (a, b), L in coupled.items() if L >= 3.0), reverse=True)
    fast_pairs = [p for p in pairs if is_fast_net(p[1]) or is_fast_net(p[2])]
    total_bottom = sum(bottom_by_net.values())
    risks = []
    if fast_pairs and fast_pairs[0][0] >= 10:
        risks.append(f"{fast_pairs[0][1]} and {fast_pairs[0][2]} run side by side for {fast_pairs[0][0]} mm")
    fast_cross = {n: c for n, c in crossings.items() if is_fast_net(n)}
    if fast_cross:
        risks.append("fast signals cross a cut in the ground plane: " + ", ".join(sorted(fast_cross)))
    longest = max(bottom_by_net.items(), key=lambda kv: kv[1], default=(None, 0.0))
    if longest[1] >= 20:
        risks.append(f"{longest[0]} runs {round(longest[1], 1)} mm on the bottom layer, cutting the ground plane")
    return {
        "fast_nets": sorted(n for n in router.net_ids if is_fast_net(n)),
        "bottom_track_mm": round(total_bottom, 1),
        "bottom_by_net": {n: round(v, 1) for n, v in sorted(bottom_by_net.items(), key=lambda kv: -kv[1])[:6]},
        "plane_cut_crossings": sum(crossings.values()),
        "crossings_by_net": dict(sorted(crossings.items(), key=lambda kv: -kv[1])[:6]),
        "coupled_pairs": [{"nets": [a, b], "parallel_mm": L, "fast": is_fast_net(a) or is_fast_net(b)}
                          for L, a, b in pairs[:6]],
        "risks": risks,
        "verdict": "low risk" if not risks else "review",
    }
