"""
Copper geometry for the PCB generator (pcb_geometry.py)

Shapes, exact distances between them, and a spatial index, so every clearance decision (router attach points,
track widening, the final DRC) is made on real geometry rather than on the router's grid.

Shapes (all millimetres, board coordinates, Y down):
  Rect(cx, cy, hw, hh)         axis-aligned pad
  Circle(cx, cy, r)            round pad or via
  Capsule(x1, y1, x2, y2, r)   track segment of width 2r (also oval pads)
"""

import math
from dataclasses import dataclass


@dataclass
class Rect:
    cx: float
    cy: float
    hw: float
    hh: float

    def bbox(self):
        return (self.cx - self.hw, self.cy - self.hh, self.cx + self.hw, self.cy + self.hh)


@dataclass
class Circle:
    cx: float
    cy: float
    r: float

    def bbox(self):
        return (self.cx - self.r, self.cy - self.r, self.cx + self.r, self.cy + self.r)


@dataclass
class Capsule:
    x1: float
    y1: float
    x2: float
    y2: float
    r: float

    def bbox(self):
        return (min(self.x1, self.x2) - self.r, min(self.y1, self.y2) - self.r,
                max(self.x1, self.x2) + self.r, max(self.y1, self.y2) + self.r)


# ------------------------------------------------------------------ primitive distances
def pt_seg(px, py, x1, y1, x2, y2):
    dx, dy = x2 - x1, y2 - y1
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / L))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _orient(ax, ay, bx, by, cx, cy):
    v = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)
    return 0 if abs(v) < 1e-12 else (1 if v > 0 else -1)


def _segs_cross(a, b, c, d):
    o1, o2 = _orient(*a, *b, *c), _orient(*a, *b, *d)
    o3, o4 = _orient(*c, *d, *a), _orient(*c, *d, *b)
    return o1 != o2 and o3 != o4 and 0 not in (o1, o2, o3, o4)


def seg_seg(a, b, c, d):
    if _segs_cross(a, b, c, d):
        return 0.0
    return min(pt_seg(*a, *c, *d), pt_seg(*b, *c, *d), pt_seg(*c, *a, *b), pt_seg(*d, *a, *b))


def pt_rect(px, py, r):
    dx = max(abs(px - r.cx) - r.hw, 0.0)
    dy = max(abs(py - r.cy) - r.hh, 0.0)
    return math.hypot(dx, dy)


def seg_rect(a, b, r):
    x0, y0, x1, y1 = r.bbox()
    if x0 <= a[0] <= x1 and y0 <= a[1] <= y1:
        return 0.0
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    best = min(pt_rect(*a, r), pt_rect(*b, r))
    for i in range(4):
        best = min(best, seg_seg(a, b, corners[i], corners[(i + 1) % 4]))
    return best


def distance(s, t):
    """Edge-to-edge distance between two shapes (0 when they touch or overlap)."""
    if isinstance(s, Rect) and isinstance(t, Rect):
        dx = max(abs(s.cx - t.cx) - s.hw - t.hw, 0.0)
        dy = max(abs(s.cy - t.cy) - s.hh - t.hh, 0.0)
        return math.hypot(dx, dy)
    if isinstance(t, Rect):
        s, t = t, s
    if isinstance(s, Rect):
        if isinstance(t, Circle):
            return max(pt_rect(t.cx, t.cy, s) - t.r, 0.0)
        return max(seg_rect((t.x1, t.y1), (t.x2, t.y2), s) - t.r, 0.0)
    a = (s.x1, s.y1, s.x2, s.y2, s.r) if isinstance(s, Capsule) else (s.cx, s.cy, s.cx, s.cy, s.r)
    b = (t.x1, t.y1, t.x2, t.y2, t.r) if isinstance(t, Capsule) else (t.cx, t.cy, t.cx, t.cy, t.r)
    return max(seg_seg(a[:2], a[2:4], b[:2], b[2:4]) - a[4] - b[4], 0.0)


# ------------------------------------------------------------------ copper items + index
@dataclass
class Copper:
    shape: object
    net: int            # 0 = no net
    layers: tuple       # ("F.Cu",), ("B.Cu",) or both
    kind: str           # pad | track | via | hole
    owner: str = ""     # footprint reference for pads
    item: object = None  # back-reference (track dict, via dict, pad)


class CopperIndex:
    def __init__(self, cell=1.0):
        self.cell = cell
        self.items = []
        self._grid = {}

    def _keys(self, bbox):
        c = self.cell
        for gx in range(int(math.floor(bbox[0] / c)), int(math.floor(bbox[2] / c)) + 1):
            for gy in range(int(math.floor(bbox[1] / c)), int(math.floor(bbox[3] / c)) + 1):
                yield gx, gy

    def add(self, cu):
        self.items.append(cu)
        for k in self._keys(cu.shape.bbox()):
            self._grid.setdefault(k, []).append(cu)
        return cu

    def remove(self, cu):
        self.items.remove(cu)
        for k in self._keys(cu.shape.bbox()):
            lst = self._grid.get(k)
            if lst and cu in lst:
                lst.remove(cu)

    def near(self, bbox, margin):
        b = (bbox[0] - margin, bbox[1] - margin, bbox[2] + margin, bbox[3] + margin)
        seen = set()
        for k in self._keys(b):
            for cu in self._grid.get(k, ()):
                if id(cu) not in seen:
                    seen.add(id(cu))
                    yield cu

    def clear(self, shape, net, layers, clearance, ignore=None):
        """True when `shape` (net `net` on `layers`) keeps `clearance` from all other-net copper."""
        for cu in self.near(shape.bbox(), clearance + 0.01):
            if cu is ignore or (cu.net == net and net != 0 and cu.kind != "hole"):
                continue
            if not set(cu.layers) & set(layers) and cu.kind != "hole":
                continue
            if distance(shape, cu.shape) < clearance - 1e-6:
                return False
        return True
