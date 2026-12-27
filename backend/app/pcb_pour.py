"""
Ground plane for the PCB generator (pcb_pour.py)

Fills the GND net's copper pour on both layers the way KiCad's zone filler would (solid pad connection), so the
board file and the Gerbers carry a real, filled ground plane without anyone pressing B in KiCad. KiCad 9's command
line cannot refill zones, so the fill has to be computed here.

    pour = compute_pour(router, parts, board, holes, rules, "GND")
    pour.layers   -> {"F.Cu": [polygon points, ...], "B.Cu": [...]}   fractured (no holes), ready for KiCad/Gerber
    pour.stitch   -> [(x, y), ...]   stitching vias, already added to the router as GND vias

Steps per layer: board outline minus edge clearance; minus every other-net pad, track and via grown by the zone
clearance; minus holes, keep-out areas (antenna) and library no-pour zones; minus slivers thinner than the minimum
width; minus islands that touch no GND copper. Stitching vias then tie the two layers together where both have
pour. Needs shapely; without it compute_pour() returns None and the board keeps the old unfilled zone.
"""

from dataclasses import dataclass, field

try:
    from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box
    from shapely.ops import unary_union
    HAVE_SHAPELY = True
except ImportError:          # optional dependency: the board still works, the pour is just left unfilled
    HAVE_SHAPELY = False

from pcb_geometry import Capsule, Circle, Rect, distance

LAYERS = ("F.Cu", "B.Cu")
EPS = 0.03                   # extra margin over the zone clearance: covers arc approximation and coordinate rounding
MIN_WIDTH = 0.25             # thinnest copper the pour keeps (the zone's min_thickness)
STITCH_PITCH = 8.0           # mm between stitching-via candidates (typical 2-layer practice: every 5-10 mm)
MAX_STITCH = 40


@dataclass
class Pour:
    net: str
    net_id: int
    clearance: float
    layers: dict = field(default_factory=dict)   # layer -> list of point lists (each a simple polygon)
    stitch: list = field(default_factory=list)   # (x, y) of stitching vias added
    area_mm2: dict = field(default_factory=dict)
    inner: dict = field(default_factory=dict)     # 4 layers: inner layer -> (net name, [polygon points])


def zone_clearance(rules):
    return rules.clearance + 0.1


def _geom(shape, grow=0.0):
    """pcb_geometry shape -> shapely geometry, grown by `grow` mm."""
    if isinstance(shape, Circle):
        return Point(shape.cx, shape.cy).buffer(shape.r + grow, quad_segs=12)
    if isinstance(shape, Rect):
        r = box(shape.cx - shape.hw, shape.cy - shape.hh, shape.cx + shape.hw, shape.cy + shape.hh)
        return r.buffer(grow, quad_segs=12) if grow > 0 else r
    if isinstance(shape, Capsule):
        if abs(shape.x1 - shape.x2) < 1e-9 and abs(shape.y1 - shape.y2) < 1e-9:
            return Point(shape.x1, shape.y1).buffer(shape.r + grow, quad_segs=12)
        return LineString([(shape.x1, shape.y1), (shape.x2, shape.y2)]).buffer(shape.r + grow, quad_segs=12)
    raise TypeError(f"unknown shape {shape!r}")


def _polys(g):
    if g is None or g.is_empty:
        return []
    if isinstance(g, Polygon):
        return [g]
    if isinstance(g, MultiPolygon):
        return list(g.geoms)
    return [p for p in getattr(g, "geoms", []) if isinstance(p, Polygon) and not p.is_empty]


def _library_no_pour(parts):
    """Library footprint rule areas that forbid copper pour (e.g. 'no copper under the MEMS sensor'), per layer."""
    from pcb import _zone_to_board          # late import: pcb imports this module
    out = {L: [] for L in LAYERS}
    for p in parts.values():
        tree = p.fp.sexpr
        if tree is None:
            continue
        for c in tree:
            if not (isinstance(c, list) and c and c[0] == "zone"):
                continue
            keep = next((x for x in c if isinstance(x, list) and x and x[0] == "keepout"), None)
            if keep is None or not any(isinstance(x, list) and x[:2] == ["copperpour", "not_allowed"] for x in keep):
                continue
            z = _zone_to_board(c, p)
            layers = []
            for x in z:
                if isinstance(x, list) and x and x[0] in ("layer", "layers"):
                    layers += [str(v) for v in x[1:]]
            if any(L in ("*.Cu", "F&B.Cu") for L in layers):
                layers = list(LAYERS)
            poly = next((x for x in z if isinstance(x, list) and x and x[0] == "polygon"), None)
            pts = next((x for x in poly if isinstance(x, list) and x and x[0] == "pts"), None) if poly else None
            if not pts:
                continue
            xy = [(float(str(q[1])), float(str(q[2]))) for q in pts if isinstance(q, list) and q and q[0] == "xy"]
            if len(xy) < 3:
                continue
            g = Polygon(xy).buffer(0)
            for L in layers:
                if L in out:
                    out[L].append(g)
    return out


def _fracture(poly, overlap=0.005):
    """Split a polygon with holes into hole-free pieces (KiCad filled polygons and Gerber regions have no holes).
    Neighbouring pieces overlap by 2*overlap so they stay one connected copper area."""
    todo, done = [poly], []
    while todo:
        g = todo.pop()
        if not g.interiors:
            done.append(g)
            continue
        hole = Polygon(g.interiors[0])
        x = hole.representative_point().x
        minx, miny, maxx, maxy = g.bounds
        for half in (box(minx - 1, miny - 1, x + overlap, maxy + 1), box(x - overlap, miny - 1, maxx + 1, maxy + 1)):
            todo += [p for p in _polys(g.intersection(half)) if p.area > 1e-6]
    return done


def _opening(g, width):
    """Remove copper narrower than `width` (erode, then grow back); never adds area."""
    if g.is_empty:
        return g
    return g.buffer(-width / 2, quad_segs=8).buffer(width / 2, quad_segs=8).intersection(g)


def compute_pour(router, parts, board, holes, rules, net_name, stitch=True, layers=LAYERS):
    """Fill `net_name` on both layers; adds stitching vias to the router. Returns a Pour, or None without shapely."""
    if not HAVE_SHAPELY or net_name not in router.net_ids:
        return None
    gid = router.net_ids[net_name]
    zc = zone_clearance(rules)
    x0, y0, x1, y1 = board
    e = rules.edge_clearance + EPS
    outline = box(x0 + e, y0 + e, x1 - e, y1 - e)
    no_pour = _library_no_pour(parts)

    def raw_fill(L):
        cut, conn = [], []
        for cu in router.index.items:
            if cu.kind == "hole":                       # NPTH holes, keep-out areas, mounting-hole screw heads
                cut.append(_geom(cu.shape, zc + EPS if isinstance(cu.shape, Circle) else EPS))
                continue
            if L not in cu.layers:
                continue
            if cu.net == gid:
                conn.append(_geom(cu.shape))
            else:                                       # other nets and unconnected pads
                cut.append(_geom(cu.shape, zc + EPS))
        cut += [g.buffer(EPS) for g in no_pour[L]]
        fill = outline.difference(unary_union(cut)) if cut else outline
        return _opening(fill, MIN_WIDTH), unary_union(conn) if conn else None

    def keep_connected(fill, conn):
        if conn is None:
            return []
        return [p for p in _polys(fill) if p.intersects(conn)]

    raws = {L: raw_fill(L) for L in layers}
    kept = {L: keep_connected(*raws[L]) for L in layers}

    added = []
    if stitch and len(layers) == 2 and kept["F.Cu"] and kept["B.Cu"]:
        both = unary_union(kept["F.Cu"]).intersection(unary_union(kept["B.Cu"]))
        r = rules.via_size / 2
        # never under a part: a via under a module or IC body can short against its metal underside or exposed pad
        bodies = [box(*p.courtyard()).buffer(0.3) for p in parts.values() if p.fp.pads]
        both = both.difference(unary_union(bodies)) if bodies else both
        minx, miny, maxx, maxy = outline.bounds
        nx, ny = int((maxx - minx) // STITCH_PITCH) + 1, int((maxy - miny) // STITCH_PITCH) + 1
        ox = minx + ((maxx - minx) - (nx - 1) * STITCH_PITCH) / 2
        oy = miny + ((maxy - miny) - (ny - 1) * STITCH_PITCH) / 2
        for j in range(ny):
            for i in range(nx):
                if len(added) >= MAX_STITCH:
                    break
                x, y = ox + i * STITCH_PITCH, oy + j * STITCH_PITCH
                via = Circle(x, y, r)
                if not both.contains(Point(x, y).buffer(r + EPS, quad_segs=8)):
                    continue
                # never inside or right next to a pad (solder wicking), another via, or a track of any net
                bb = via.bbox()
                if any(distance(via, cu.shape) < rules.clearance + 0.15
                       for cu in router.index.near(bb, rules.clearance + 0.2)
                       if cu.kind in ("pad", "via") or (cu.kind == "track" and cu.net != gid)):
                    continue
                router.add_via(x, y, gid, None)
                added.append((x, y))
        if added:                                       # stitching vias are GND copper too: islands they touch count
            raws = {L: raw_fill(L) for L in layers}
            kept = {L: keep_connected(*raws[L]) for L in layers}

    pour = Pour(net=net_name, net_id=gid, clearance=zc, stitch=added)
    for L in layers:
        pieces = []
        for p in kept[L]:
            p = p.simplify(0.005, preserve_topology=True)
            pieces += _fracture(p) if p.interiors else [p]
        pour.layers[L] = [[(round(x, 4), round(y, 4)) for x, y in list(p.exterior.coords)[:-1]]
                          for p in pieces if p.area > 0.05]
        pour.area_mm2[L] = round(sum(p.area for p in kept[L]), 1)
    return pour


def pour_violations(pour, router, rules):
    """Independent check of a finished pour against the router's copper: list of problems (empty = clean)."""
    if pour is None:
        return []
    issues = []
    zc = pour.clearance
    for L, polys in pour.layers.items():
        if not polys:
            continue
        fill = unary_union([Polygon(p) for p in polys])
        for cu in router.index.items:
            if cu.kind != "hole" and (L not in cu.layers or cu.net == pour.net_id):
                continue
            g = _geom(cu.shape)
            need = (zc if cu.kind != "hole" or isinstance(cu.shape, Circle) else 0.0) - 1e-3
            d = fill.distance(g)
            if d < need:
                issues.append({"layer": L, "kind": cu.kind, "owner": cu.owner, "distance": round(d, 4),
                               "required": round(need, 3)})
        x0, y0, x1, y1 = router.board
        bx0, by0, bx1, by1 = fill.bounds
        if min(bx0 - x0, by0 - y0, x1 - bx1, y1 - by1) < rules.edge_clearance - 1e-3:
            issues.append({"layer": L, "kind": "edge"})
    for L, (net, polys) in (pour.inner or {}).items():
        for kind, owner in inner_violations(polys, router.net_ids.get(net), router, zc):
            issues.append({"layer": L, "kind": kind, "owner": owner})
    return issues


def _through(cu):
    """Copper that passes through the inner layers: vias and plated through-hole pads."""
    return cu.kind == "via" or (cu.kind == "pad" and "F.Cu" in cu.layers and "B.Cu" in cu.layers)


def inner_plane(router, board, holes, rules, net_name, layer):
    """Solid plane of `net_name` on an inner layer: the board minus an anti-pad (zone clearance) around every
    other-net via and through-hole pad, every hole and keep-out. Islands touching none of the net's vias or
    through-hole pads are dropped. Returns fractured polygons (lists of points)."""
    if not HAVE_SHAPELY or net_name not in router.net_ids:
        return []
    nid = router.net_ids[net_name]
    zc = zone_clearance(rules)
    x0, y0, x1, y1 = board
    e = rules.edge_clearance + EPS
    outline = box(x0 + e, y0 + e, x1 - e, y1 - e)
    cut, conn = [], []
    for cu in router.index.items:
        if cu.kind == "hole":
            cut.append(_geom(cu.shape, zc + EPS if isinstance(cu.shape, Circle) else EPS))
        elif _through(cu):
            (conn if cu.net == nid else cut).append(_geom(cu.shape) if cu.net == nid else _geom(cu.shape, zc + EPS))
    fill = outline.difference(unary_union(cut)) if cut else outline
    fill = _opening(fill, MIN_WIDTH)
    if not conn:
        return []
    c = unary_union(conn)
    out = []
    for p in _polys(fill):
        if p.intersects(c):
            p = p.simplify(0.005, preserve_topology=True)
            for q in (_fracture(p) if p.interiors else [p]):
                if q.area > 0.05:
                    out.append([(round(x, 4), round(y, 4)) for x, y in list(q.exterior.coords)[:-1]])
    return out


def inner_violations(polys, net_id, router, clearance):
    """Inner plane vs other-net through copper and holes."""
    if not polys:
        return []
    fill = unary_union([Polygon(p) for p in polys])
    bad = []
    for cu in router.index.items:
        if cu.kind == "hole" or (_through(cu) and cu.net != net_id):
            need = (clearance if cu.kind != "hole" or isinstance(cu.shape, Circle) else 0.0) - 1e-3
            if fill.distance(_geom(cu.shape)) < need:
                bad.append((cu.kind, cu.owner))
    return bad
