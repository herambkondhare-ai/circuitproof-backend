"""
Silkscreen for the PCB generator (pcb_silk.py)

    labels = place_labels(parts, board, holes, vias)   # ref -> Label(x, y, size), board coordinates, upright
    name_at = place_board_name(text, board, parts, holes, labels)
    lines = generated_silk(part)                      # outline + polarity marks for footprints drawn from their name

Reference labels are placed instead of copied from the footprint: each label tries spots around its part (above,
below, sides, corners, then inside a large body) at 1.0, 0.8 and 0.65 mm text, and takes the nearest one that
touches no pad (KiCad: "silkscreen clipped by solder mask"), no hole, no other label or footprint silkscreen
("silkscreen overlap") and stays on the board. Footprints KiCad draws itself keep their own outlines and polarity
marks; footprints CircuitProof generates get an outline that stops short of the pads, a pin-1 dot, a cathode bar
(diodes, LEDs) or a "+" (polarized capacitors).
"""

import math
from dataclasses import dataclass

from pcb_geometry import Capsule, Circle, Rect

PAD_GAP = 0.2        # silkscreen kept this far from exposed copper (pads)
HOLE_GAP = 0.3
SILK_GAP = 0.15      # between a label and other silkscreen
EDGE_GAP = 0.4
SIZES = (1.0, 0.8, 0.65)
CHAR_W = 0.9         # KiCad stroke font: glyph advance as a fraction of the text size (upper case and digits)


@dataclass
class Label:
    x: float
    y: float
    size: float
    ok: bool = True      # False: no free spot existed; placed where it collides least

    @property
    def thickness(self):
        return round(max(0.1, self.size * 0.15), 3)


def text_box(cx, cy, text, size):
    """Bounding box of upright, centred KiCad stroke text."""
    th = max(0.1, size * 0.15)
    w = len(text) * size * CHAR_W + th
    h = size * 1.1 + th
    return (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)


def _bbox(shape):
    return shape.bbox()


def _grow(b, g):
    return (b[0] - g, b[1] - g, b[2] + g, b[3] + g)


def _overlap(a, b):
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def _area(a, b):
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0.0


def footprint_silk_boxes(p):
    """Board-space boxes of a library footprint's own F.SilkS graphics (lines, polygons, circles, arcs)."""
    tree = p.fp.sexpr
    if tree is None:
        return []
    out = []
    for c in tree:
        if not (isinstance(c, list) and c and str(c[0]) in ("fp_line", "fp_poly", "fp_circle", "fp_arc", "fp_rect")):
            continue
        layer = next((x for x in c if isinstance(x, list) and x and x[0] == "layer"), None)
        if layer is None or str(layer[1]) != "F.SilkS":
            continue
        pts = []
        for x in c:
            if isinstance(x, list) and x and x[0] in ("start", "end", "center", "mid"):
                pts.append((float(str(x[1])), float(str(x[2]))))
            if isinstance(x, list) and x and x[0] == "pts":
                pts += [(float(str(q[1])), float(str(q[2]))) for q in x[1:] if isinstance(q, list) and q[0] == "xy"]
        if not pts:
            continue
        if str(c[0]) == "fp_circle" and len(pts) >= 2:      # center + point on the circle
            (cx, cy), (ex, ey) = pts[0], pts[1]
            r = math.hypot(ex - cx, ey - cy)
            pts = [(cx - r, cy - r), (cx + r, cy + r)]
        bp = [p.xform(x, y) for x, y in pts]
        xs, ys = [q[0] for q in bp], [q[1] for q in bp]
        out.append((min(xs) - 0.06, min(ys) - 0.06, max(xs) + 0.06, max(ys) + 0.06))
    return out


def _candidates(p, text, size):
    """(x, y, preference) spots around the part's courtyard, nearest first."""
    x0, y0, x1, y1 = p.courtyard()
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    tb = text_box(0, 0, text, size)
    hw, hh = (tb[2] - tb[0]) / 2, (tb[3] - tb[1]) / 2
    g = 0.15
    spots = [(cx, y0 - g - hh, 0), (cx, y1 + g + hh, 1), (x0 - g - hw, cy, 2), (x1 + g + hw, cy, 3),
             (x0 + hw, y0 - g - hh, 4), (x1 - hw, y0 - g - hh, 4), (x0 + hw, y1 + g + hh, 5), (x1 - hw, y1 + g + hh, 5),
             (x0 - g - hw, y0 - g - hh, 6), (x1 + g + hw, y0 - g - hh, 6),
             (x0 - g - hw, y1 + g + hh, 7), (x1 + g + hw, y1 + g + hh, 7)]
    # further out, for crowded spots
    for k, d in enumerate((1.0, 2.0)):
        spots += [(cx, y0 - g - hh - d, 8 + k), (cx, y1 + g + hh + d, 8 + k),
                  (x0 - g - hw - d, cy, 9 + k), (x1 + g + hw + d, cy, 9 + k)]
    if (x1 - x0) > 2 * hw + 1 and (y1 - y0) > 2 * hh + 1:   # big body (module, IC): its middle is free silkscreen
        spots.append((cx, cy, 3.5))
    return spots


def place_labels(parts, board, holes, vias=(), notes=None):
    """Upright reference labels on free silkscreen. Returns {ref: Label}."""
    bx0, by0, bx1, by1 = board
    inner = (bx0 + EDGE_GAP, by0 + EDGE_GAP, bx1 - EDGE_GAP, by1 - EDGE_GAP)
    pads = []                                     # (box, ref) exposed copper
    for p in parts.values():
        for pd in p.fp.pads:
            if pd.kind == "np_thru_hole":
                pads.append((_grow(_bbox(p.hole_shape(pd)), HOLE_GAP), p.ref))
            else:
                pads.append((_grow(_bbox(p.pad_shape(pd)), PAD_GAP), p.ref))
    for hx, hy, r in holes:
        pads.append(((hx - r - HOLE_GAP, hy - r - HOLE_GAP, hx + r + HOLE_GAP, hy + r + HOLE_GAP), None))
    silk = [(_grow(b, SILK_GAP), p.ref) for p in parts.values() for b in footprint_silk_boxes(p)]
    # vias count as exposed copper: whether they are tented depends on the board house's defaults
    via_boxes = [(v[0] - 0.3 - PAD_GAP, v[1] - 0.3 - PAD_GAP, v[0] + 0.3 + PAD_GAP, v[1] + 0.3 + PAD_GAP) for v in vias]
    courtyards = {p.ref: p.courtyard() for p in parts.values()}

    placed, boxes = {}, []                        # boxes: (box, ref) of labels placed so far
    order = sorted(parts.values(), key=lambda p: -((courtyards[p.ref][2] - courtyards[p.ref][0]) *
                                                   (courtyards[p.ref][3] - courtyards[p.ref][1])))
    for p in order:
        if not [pd for pd in p.fp.pads if pd.num] or p.ref.startswith("#"):
            continue
        free, fallback = None, None             # (cost, Label) with no collision / (overlap, cost, Label)
        for size in SIZES:
            for x, y, pref in _candidates(p, p.ref, size):
                tb = text_box(x, y, p.ref, size)
                inside = tb[0] >= inner[0] and tb[1] >= inner[1] and tb[2] <= inner[2] and tb[3] <= inner[3]
                hard = sum(_area(tb, b) for b, _ in pads) + sum(_area(tb, b) for b, _ in silk) + \
                    sum(_area(tb, b) for b, _ in boxes) + sum(_area(tb, b) for b in via_boxes) + \
                    (0.0 if inside else 100.0)
                cost = pref + sum(0.5 for r, c in courtyards.items() if r != p.ref and _overlap(tb, c))
                if hard == 0:
                    if free is None or cost < free[0]:
                        free = (cost, Label(x, y, size))
                elif fallback is None or (hard, cost) < fallback[:2]:
                    fallback = (hard, cost, Label(x, y, size, ok=False))
            if free:
                break                              # the largest text size with a free spot wins
        best = (None, None, free[1]) if free else fallback
        label = best[2]
        placed[p.ref] = label
        boxes.append((_grow(text_box(label.x, label.y, p.ref, label.size), SILK_GAP), p.ref))
        if not label.ok and notes is not None:
            notes.append(f"{p.ref}: crowded silkscreen; its label sits closer than usual to a pad, via or another label")
    return placed


def place_board_name(text, board, parts, holes, labels, size=0.8):
    """Free spot for the board's name along the bottom (then top) edge, left-justified x and baseline y."""
    bx0, by0, bx1, by1 = board
    obst = []
    for p in parts.values():
        obst.append(p.courtyard())
        for pd in p.fp.pads:
            obst.append(_grow(_bbox(p.pad_shape(pd)), PAD_GAP))
        obst += footprint_silk_boxes(p)
    for hx, hy, r in holes:
        obst.append((hx - r - HOLE_GAP, hy - r - HOLE_GAP, hx + r + HOLE_GAP, hy + r + HOLE_GAP))
    for ref, lb in labels.items():
        obst.append(_grow(text_box(lb.x, lb.y, ref, lb.size), SILK_GAP))
    tb = text_box(0, 0, text, size)
    w, h = tb[2] - tb[0], tb[3] - tb[1]
    for y in (by1 - EDGE_GAP - h / 2, by0 + EDGE_GAP + h / 2):
        x = bx0 + EDGE_GAP + w / 2
        while x + w / 2 <= bx1 - EDGE_GAP:
            box = (x - w / 2, y - h / 2, x + w / 2, y + h / 2)
            if not any(_overlap(box, o) for o in obst):
                return x - w / 2, y + h / 2 - max(0.1, size * 0.15) / 2
            x += 0.5
    return None                                   # nowhere free: leave the name off rather than print over parts


def is_polarized_two_pin(p):
    """'diode' (pad 1 = cathode in KiCad's D_/LED_ footprints and Device:D*/LED symbols), 'cap+' or None."""
    lid, name = (p.lib_id or "").lower(), p.fp.name.lower()
    tail = name.split(":")[-1]
    if lid.startswith(("device:led", "device:d", "diode:")) or tail.startswith(("led_", "d_")):
        return "diode"
    if lid.startswith(("device:c_polarized", "device:cp")) or tail.startswith(("cp_", "c_polarized")):
        return "cap+"
    return None


def generated_silk(p):
    """F.SilkS graphics (footprint-local s-expressions) for a footprint drawn from its name: outline clear of the
    pads, pin-1 dot (3+ pads), cathode bar or '+' (polarized 2-pad parts)."""
    fp = p.fp
    pads = [pd for pd in fp.pads if pd.kind != "np_thru_hole"]
    if not pads:
        return []
    out = []
    stroke = '(stroke (width 0.12) (type solid)) (layer "F.SilkS")'

    def pad_box(pd):
        ang = pd.angle % 180
        hw, hh = (pd.h / 2, pd.w / 2) if abs(ang - 90) < 1e-6 else (pd.w / 2, pd.h / 2)
        return (pd.x - hw, pd.y - hh, pd.x + hw, pd.y + hh)

    keep_out = [_grow(pad_box(pd), PAD_GAP + 0.06) for pd in pads]
    x0, y0, x1, y1 = fp.courtyard
    inset = 0.15
    rect = [(x0 + inset, y0 + inset), (x1 - inset, y0 + inset), (x1 - inset, y1 - inset), (x0 + inset, y1 - inset)]
    for (ax, ay), (bx, by) in zip(rect, rect[1:] + rect[:1]):
        for s, e in _clip_segment((ax, ay), (bx, by), keep_out):
            if math.dist(s, e) >= 0.3:
                out.append(f"(fp_line (start {s[0]:.4f} {s[1]:.4f}) (end {e[0]:.4f} {e[1]:.4f}) {stroke})")

    first = next((pd for pd in pads if pd.num == "1"), None)
    kind = is_polarized_two_pin(p) if len(pads) == 2 else None
    if first is not None and kind:
        b = pad_box(first)
        other = next(pd for pd in pads if pd is not first)
        horizontal = abs(other.x - first.x) >= abs(other.y - first.y)
        if kind == "diode":                   # bar just outside pad 1
            if horizontal:
                xb = b[0] - PAD_GAP - 0.12 if first.x < other.x else b[2] + PAD_GAP + 0.12
                out.append(f"(fp_line (start {xb:.4f} {b[1]:.4f}) (end {xb:.4f} {b[3]:.4f}) "
                           f'(stroke (width 0.2) (type solid)) (layer "F.SilkS"))')
            else:
                yb = b[1] - PAD_GAP - 0.12 if first.y < other.y else b[3] + PAD_GAP + 0.12
                out.append(f"(fp_line (start {b[0]:.4f} {yb:.4f}) (end {b[2]:.4f} {yb:.4f}) "
                           f'(stroke (width 0.2) (type solid)) (layer "F.SilkS"))')
        else:                                 # '+' beside pad 1
            if horizontal:
                cx = b[0] - PAD_GAP - 0.45 if first.x < other.x else b[2] + PAD_GAP + 0.45
                cy = b[1] - 0.1
            else:
                cx = b[0] - 0.1
                cy = b[1] - PAD_GAP - 0.45 if first.y < other.y else b[3] + PAD_GAP + 0.45
            out.append(f"(fp_line (start {cx - 0.3:.4f} {cy:.4f}) (end {cx + 0.3:.4f} {cy:.4f}) {stroke})")
            out.append(f"(fp_line (start {cx:.4f} {cy - 0.3:.4f}) (end {cx:.4f} {cy + 0.3:.4f}) {stroke})")
    elif first is not None and len(pads) > 2:  # pin-1 dot just outside pad 1, on its outer side
        b = pad_box(first)
        ccx = (x0 + x1) / 2
        dx = b[0] - PAD_GAP - 0.25 if first.x <= ccx else b[2] + PAD_GAP + 0.25
        out.append(f"(fp_circle (center {dx:.4f} {first.y:.4f}) (end {dx + 0.12:.4f} {first.y:.4f}) "
                   f'(stroke (width 0.12) (type solid)) (fill solid) (layer "F.SilkS"))')
    return out


def _clip_segment(a, b, boxes):
    """Parts of segment a-b outside every box (axis-aligned segments only, which is all the outline uses)."""
    pieces = [(a, b)]
    for bx in boxes:
        nxt = []
        for s, e in pieces:
            nxt += _cut(s, e, bx)
        pieces = nxt
    return pieces


def _cut(s, e, b):
    (sx, sy), (ex, ey) = s, e
    if abs(sy - ey) < 1e-9:                 # horizontal
        if not (b[1] < sy < b[3]):
            return [(s, e)]
        lo, hi = sorted((sx, ex))
        if b[2] <= lo or b[0] >= hi:
            return [(s, e)]
        out = []
        if b[0] > lo:
            out.append(((lo, sy), (b[0], sy)))
        if b[2] < hi:
            out.append(((b[2], sy), (hi, sy)))
        return out
    if abs(sx - ex) < 1e-9:                 # vertical
        if not (b[0] < sx < b[2]):
            return [(s, e)]
        lo, hi = sorted((sy, ey))
        if b[3] <= lo or b[1] >= hi:
            return [(s, e)]
        out = []
        if b[1] > lo:
            out.append(((sx, lo), (sx, b[1])))
        if b[3] < hi:
            out.append(((sx, b[3]), (sx, hi)))
        return out
    return [(s, e)]


def label_conflicts(parts, board, holes, labels, vias=()):
    """Independent count of what KiCad would flag for the placed labels: overlaps with pads, holes, other labels,
    footprint silkscreen, and labels off the board."""
    issues = []
    bx0, by0, bx1, by1 = board
    boxes = {r: text_box(lb.x, lb.y, r, lb.size) for r, lb in labels.items()}
    for r, tb in boxes.items():
        if tb[0] < bx0 or tb[1] < by0 or tb[2] > bx1 or tb[3] > by1:
            issues.append((r, "off board"))
        for p in parts.values():
            for pd in p.fp.pads:
                sh = p.hole_shape(pd) if pd.kind == "np_thru_hole" else p.pad_shape(pd)
                if _overlap(tb, _bbox(sh)):
                    issues.append((r, f"over pad {p.ref}.{pd.num}"))
            if p.ref != r:
                for b in footprint_silk_boxes(p):
                    if _overlap(tb, b):
                        issues.append((r, f"over {p.ref} silkscreen"))
        for hx, hy, hr in holes:
            if _overlap(tb, (hx - hr, hy - hr, hx + hr, hy + hr)):
                issues.append((r, "over a mounting hole"))
        for vx, vy in vias:
            if _overlap(tb, (vx - 0.3, vy - 0.3, vx + 0.3, vy + 0.3)):
                issues.append((r, "over a via"))
        for r2, tb2 in boxes.items():
            if r < r2 and _overlap(tb, tb2):
                issues.append((r, f"overlaps label {r2}"))
    return issues
