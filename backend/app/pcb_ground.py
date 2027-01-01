"""
Ground connections for the PCB generator (pcb_ground.py)

With a ground plane, GND is not routed as tracks. Every GND pad goes straight down into the plane:

    n, missed = add_ground_vias(router, parts, rules, gnd_id)   # stub + via next to each SMD GND pad,
                                                               # vias inside large exposed pads
    groups = plane_groups(router, pour, gnd_id)                 # GND pads joined through copper and the plane

Through-hole GND pads touch both plane layers directly. SMD pads get a short stub to a via placed just outside
the pad (never in it: solder would wick down the hole), on the side facing away from the part. Exposed pads of
2.5 mm and more (QFN, module ground pads) get vias inside, as thermal and ground vias. If plane_groups() finds a
GND pad that the plane does not reach, the caller routes GND as tracks instead.
"""

import math

from pcb_geometry import Capsule, Circle, Rect, distance

try:
    from shapely.geometry import Polygon
    from shapely.strtree import STRtree
    HAVE_SHAPELY = True
except ImportError:
    HAVE_SHAPELY = False

BIG_PAD = 2.5          # mm: exposed pads this large get vias inside
VIA_GAP = 0.15         # via edge to its own pad edge (no via in a normal SMD pad)


def _pad_dirs(part, cu):
    """Directions to try for the via: away from the part's centre first, then sideways, then diagonals."""
    sh = cu.shape
    cx, cy = (sh.cx, sh.cy) if not isinstance(sh, Capsule) else ((sh.x1 + sh.x2) / 2, (sh.y1 + sh.y2) / 2)
    vx, vy = cx - part.x, cy - part.y
    n = math.hypot(vx, vy)
    out = []
    if n > 1e-6:
        ux, uy = vx / n, vy / n
        # snap to the nearest axis first (cleaner stubs), then the exact direction
        ax = (1.0 if ux > 0 else -1.0, 0.0) if abs(ux) >= abs(uy) else (0.0, 1.0 if uy > 0 else -1.0)
        out += [ax, (ux, uy)]
    out += [(1, 0), (-1, 0), (0, 1), (0, -1), (0.707, 0.707), (-0.707, 0.707), (0.707, -0.707), (-0.707, -0.707)]
    return list(dict.fromkeys((round(a, 3), round(b, 3)) for a, b in out))


def _half_extent(sh, ux, uy):
    """Distance from the pad centre to its edge along direction (ux, uy)."""
    if isinstance(sh, Circle):
        return sh.r
    if isinstance(sh, Rect):
        tx = sh.hw / abs(ux) if abs(ux) > 1e-9 else float("inf")
        ty = sh.hh / abs(uy) if abs(uy) > 1e-9 else float("inf")
        return min(tx, ty)
    half = math.hypot(sh.x2 - sh.x1, sh.y2 - sh.y1) / 2
    return sh.r + half


def _on_board(router, shape, margin):
    x0, y0, x1, y1 = router.board
    b = shape.bbox()
    return b[0] - x0 >= margin and b[1] - y0 >= margin and x1 - b[2] >= margin and y1 - b[3] >= margin


def _via_ok(router, via, gid, rules, own=None):
    """A GND via here keeps clearance from other nets, sits in no pad (any net) and stays on the board."""
    if not _on_board(router, via, rules.edge_clearance):
        return False
    if not router.index.clear(via, gid, router.LAYERS, rules.clearance):
        return False
    for cu in router.index.near(via.bbox(), VIA_GAP + 0.01):
        if cu is own:
            continue
        if cu.kind == "pad" and distance(via, cu.shape) < VIA_GAP:
            return False
        if cu.kind == "via" and distance(via, cu.shape) < rules.clearance:
            return False
    return True


def _inside_bigger_pad(router, ref, i, cu):
    b = cu.shape.bbox()
    for (r2, j), other in router.pad_cu.items():
        if r2 != ref or j == i or other.net != cu.net:
            continue
        o = other.shape.bbox()
        bigger = (o[2] - o[0]) * (o[3] - o[1]) > (b[2] - b[0]) * (b[3] - b[1]) + 1e-9
        if bigger and o[0] <= b[0] + 1e-6 and o[1] <= b[1] + 1e-6 and o[2] >= b[2] - 1e-6 and o[3] >= b[3] - 1e-6:
            return True
    return False


def add_ground_vias(router, parts, rules, gid):
    """Stub + via (or in-pad vias) for every SMD GND pad. Returns (vias added, [pads that got none])."""
    r = rules.via_size / 2
    added, missed = 0, []
    for (ref, i), cu in sorted(router.pad_cu.items()):
        if cu.net != gid or cu.kind != "pad" or "F.Cu" not in cu.layers or "B.Cu" in cu.layers:
            continue                                   # through-hole pads reach both planes by themselves
        part, sh = parts[ref], cu.shape
        if _inside_bigger_pad(router, ref, i, cu):
            continue                                   # paste sub-pad of an exposed pad: the big pad is enough
        if isinstance(sh, Rect) and min(sh.hw, sh.hh) * 2 >= BIG_PAD:
            # exposed pad: vias inside, on a grid that keeps them off the pad edge
            nx = max(1, min(3, int((sh.hw * 2 - 2 * r - 0.3) // 1.2) + 1))
            ny = max(1, min(3, int((sh.hh * 2 - 2 * r - 0.3) // 1.2) + 1))
            got = 0
            for a in range(nx):
                for b in range(ny):
                    x = sh.cx + (a - (nx - 1) / 2) * 1.2
                    y = sh.cy + (b - (ny - 1) / 2) * 1.2
                    via = Circle(x, y, r)
                    if router.index.clear(via, gid, router.LAYERS, rules.clearance) and \
                            _on_board(router, via, rules.edge_clearance):
                        router.add_via(x, y, gid, None)
                        got += 1
            added += got
            if not got:
                missed.append(f"{ref}.{part.fp.pads[i].num}")
            continue
        placed = False
        for ux, uy in _pad_dirs(part, cu):
            n = math.hypot(ux, uy)
            ux, uy = ux / n, uy / n
            base = _half_extent(sh, ux, uy) + VIA_GAP + r
            for extra in (0.0, 0.3, 0.6, 1.0):
                d = base + extra
                cx = sh.cx if not isinstance(sh, Capsule) else (sh.x1 + sh.x2) / 2
                cy = sh.cy if not isinstance(sh, Capsule) else (sh.y1 + sh.y2) / 2
                x, y = cx + ux * d, cy + uy * d
                via = Circle(x, y, r)
                if not _via_ok(router, via, gid, rules, own=cu):
                    continue
                if any(router.under_body(cx + (x - cx) * t, cy + (y - cy) * t, gid) for t in (0.6, 1.0)) \
                        if hasattr(router, "under_body") else False:
                    continue                           # no stub or via under a part (between its pads)
                w = rules.track
                stub = Capsule(cx, cy, x, y, w / 2)
                if not router.index.clear(stub, gid, ("F.Cu",), rules.clearance):
                    continue
                router.add_track([(cx, cy), (x, y)], "F.Cu", gid, None)
                router.add_via(x, y, gid, None)
                added += 1
                placed = True
                break
            if placed:
                break
        if not placed:
            missed.append(f"{ref}.{part.fp.pads[i].num}")
    return added, missed


def plane_groups(router, pour, gid, polygons=None):
    """GND pads grouped by what joins them: tracks, vias and the plane on either layer.
    Returns [[(ref, pad index), ...], ...]; one group means GND is fully connected."""
    from pcb_pour import _geom
    items = [cu for cu in router.index.items if cu.net == gid and cu.kind in ("pad", "track", "via")]
    pieces = []                                       # (layer, polygon)
    if pour is not None and HAVE_SHAPELY:
        for L, polys in (polygons or pour.layers).items():
            pieces += [(L, Polygon(p) if not hasattr(p, "geom_type") else p) for p in polys]
    n_items = len(items)
    parent = list(range(n_items + len(pieces)))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        parent[find(a)] = find(b)

    # copper touching copper (same layer)
    pos = {id(c): k for k, c in enumerate(items)}
    for k, a in enumerate(items):
        for b in router.index.near(a.shape.bbox(), 0.01):
            j = pos.get(id(b))
            if j is not None and j > k and set(a.layers) & set(b.layers) and distance(a.shape, b.shape) <= 1e-4:
                union(k, j)
    if pieces:
        geoms = [_geom(c.shape) for c in items]
        tree = STRtree([g for _, g in pieces])
        for k, g in enumerate(geoms):
            for j in tree.query(g):
                L, poly = pieces[int(j)]
                present = L in items[k].layers or (L.startswith("In") and "F.Cu" in items[k].layers
                                                   and "B.Cu" in items[k].layers)   # vias / THT pads pass through
                if present and poly.intersects(g):
                    union(k, n_items + int(j))
        # overlapping plane pieces on one layer are one area
        ptree = STRtree([g for _, g in pieces])
        for j, (L, poly) in enumerate(pieces):
            for m in ptree.query(poly):
                m = int(m)
                if m > j and pieces[m][0] == L and poly.intersects(pieces[m][1]):
                    union(n_items + j, n_items + m)
    groups = {}
    for k, c in enumerate(items):
        if c.kind == "pad":
            groups.setdefault(find(k), []).append((c.item[0].ref, c.item[1]))
    return list(groups.values())


def connect_stranded(router, parts, gid, groups, deadline):
    """Route a short track from each group of GND pads the plane does not reach to the nearest grounded copper
    (another GND pad's attach point or any GND via). Returns how many groups were joined."""
    import time
    if len(groups) < 2:
        return 0
    main = max(groups, key=len)
    tgrid, vgrid = router.tgrid, router.vgrid
    joined = 0
    for grp in sorted((g for g in groups if g is not main), key=len, reverse=True):
        if time.monotonic() > deadline:
            break
        passable = [((tgrid[li] == 0) | (tgrid[li] == gid)).ravel().tobytes() for li in (0, 1)]
        via_ok = (((vgrid[0] == 0) | (vgrid[0] == gid)) & ((vgrid[1] == 0) | (vgrid[1] == gid))
                  & ~router.no_via).ravel().tobytes()
        ref, k = grp[0]
        goals = router.attach(parts[ref], k, gid)
        if not goals:
            continue
        sh = router.pad_cu[(ref, k)].shape
        tx, ty = (sh.cx, sh.cy) if not isinstance(sh, Capsule) else ((sh.x1 + sh.x2) / 2, (sh.y1 + sh.y2) / 2)
        sources, tails = {}, {}
        for v in router.vias:                      # every GND via reaches the plane on both layers
            if v["net"] == gid:
                c = router.cell(*v["at"])
                sources[(0, c)] = sources[(1, c)] = 0.0
        near = sorted(main, key=lambda rk: math.dist((tx, ty), _centre(router.pad_cu[rk].shape)))[:6]
        for r2, k2 in near:
            for cell, tail in router.attach(parts[r2], k2, gid).items():
                tails[cell] = tail
                sources[cell] = min(sources.get(cell, 1e9), _tail_len(tail) / router.rules.grid)
        if not sources:
            continue
        path = router.astar(sources, goals, gid, passable, via_ok, tx, ty)
        if path is None:
            continue
        router.commit(path, tails.get(path[0]), goals[path[-1]], gid, ("GND-join", joined))
        joined += 1
    return joined


def _centre(sh):
    return (sh.cx, sh.cy) if not isinstance(sh, Capsule) else ((sh.x1 + sh.x2) / 2, (sh.y1 + sh.y2) / 2)


def _tail_len(tail):
    if not tail:
        return 0.0
    return sum(math.dist(a, b) for a, b in zip(tail, tail[1:]))


def take_ground_tracks(router, gid):
    """Remove the routed GND tracks and vias (the plane replaces them); returns them for restore_chains()."""
    tracks = [t for t in router.tracks if t["net"] == gid]
    vias = [v for v in router.vias if v["net"] == gid]
    router.tracks = [t for t in router.tracks if t["net"] != gid]
    router.vias = [v for v in router.vias if v["net"] != gid]
    router.rebuild()
    return tracks, vias


def _put_back(router, items):
    for it in items:
        if "start" in it:
            router.add_track([it["start"], it["end"]], it["layer"], it["net"], it.get("conn"))
        else:
            router.add_via(*it["at"], it["net"], it.get("conn"))


def restore_chains(router, gid, saved, groups):
    """Put back, for each group of GND pads the plane does not reach, the shortest chain of the original GND
    tracks/vias joining it to a pad of the main group. Returns how many groups were joined."""
    from collections import deque
    tracks, vias = saved
    items = tracks + vias
    if len(groups) < 2 or not items:
        return 0
    main = max(groups, key=len)
    main_set = set(main)
    w = router.rules.track / 2

    def shape(it):
        if "start" in it:
            (x1, y1), (x2, y2) = it["start"], it["end"]
            return Capsule(x1, y1, x2, y2, it.get("width", 2 * w) / 2), (it["layer"],)
        return Circle(*it["at"], router.rules.via_size / 2), router.LAYERS
    geo = [shape(it) for it in items]
    # adjacency between saved items (touching copper on a shared layer)
    adj = [[] for _ in items]
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            (a, la), (b, lb) = geo[i], geo[j]
            if set(la) & set(lb) and distance(a, b) <= 1e-3:
                adj[i].append(j)
                adj[j].append(i)

    def touching(pads):
        out = set()
        for rk in pads:
            cu = router.pad_cu[rk]
            for i, (g, layers) in enumerate(geo):
                if set(layers) & set(cu.layers) and distance(g, cu.shape) <= 1e-3:
                    out.add(i)
        return out
    goal = touching(main_set)
    restored, joined = set(), 0
    for grp in groups:
        if grp is main:
            continue
        start = touching(grp)
        if not start or not goal:
            continue
        prev = {i: None for i in start}
        q, end = deque(start), None
        while q:
            i = q.popleft()
            if i in goal:
                end = i
                break
            for j in adj[i]:
                if j not in prev:
                    prev[j] = i
                    q.append(j)
        if end is None:
            continue
        chain = []
        while end is not None:
            chain.append(end)
            end = prev[end]
        new = [i for i in chain if i not in restored]
        restored.update(new)
        _put_back(router, [items[i] for i in new])
        joined += 1
    return joined


def restore_all(router, saved, keep_out=()):
    tracks, vias = saved
    have_t = {(t["start"], t["end"], t["layer"]) for t in router.tracks}
    have_v = {v["at"] for v in router.vias}
    _put_back(router, [t for t in tracks if (t["start"], t["end"], t["layer"]) not in have_t] +
              [v for v in vias if v["at"] not in have_v])
