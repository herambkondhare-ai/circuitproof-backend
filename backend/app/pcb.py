"""
CircuitProof automatic PCB generator (pcb.py)

netlist (parts + nets)  ->  footprints  ->  placement  ->  2-layer routing  ->  DRC  ->  .kicad_pcb + SVG preview

Placement   the busiest IC goes in the middle; other ICs and connectors are placed where they shorten their nets;
            passives go next to the pins they serve (each decoupling capacitor claims its own supply pin).
Routing     grid maze router (A*, 8 directions, 2 layers, vias) with exact-geometry pad entry, routing nets
            several times in different orders and keeping the best result; supply nets are widened afterwards
            wherever clearance allows.
Checking    every copper pair is checked on exact geometry (pads, tracks, vias, board edge, holes); anything
            that would break clearance is removed and left as a ratsnest line, so the written board is
            DRC-clean by construction and the report says exactly what is left to route by hand.

Output follows the KiCad 8 board format (opens in KiCad 8 and 9).
"""

import heapq
import math
import os
import random
import re
import time
import uuid
from dataclasses import dataclass, field, replace
import threading

import numpy as np

from design import is_ground_net, rail_voltage
from footprints import FootprintLibrary, Footprint
from generator import QStr, dump_sexpr, parse_sexpr
from pcb_geometry import Capsule, Circle, Copper, CopperIndex, Rect, distance
from pcb_pour import compute_pour, inner_plane, pour_violations
from pcb_silk import generated_silk, place_board_name, place_labels
from pcb_ground import add_ground_vias, plane_groups, restore_all, restore_chains, take_ground_tracks
from pcb_si import analyze as si_review
from pcb_dfm import audit_tracks, clean_tracks, fab_check, summarize as dfm_summary
import pcb_pour


class PCBError(RuntimeError):
    pass


# ---- routing clock
# Time budgets (route_time_s and every deadline derived from it) count the CPU time this layout has actually used,
# not wall-clock seconds. On a shared server with a fraction of a CPU (Render's free plan gives 0.1 CPU) a wall-clock
# budget let the router do a tenth of the work it does on a laptop and left boards half routed; CPU time gives the
# same result everywhere, only slower where the CPU is slower. ROUTE_WALL_SLACK caps the wait: the clock never runs
# slower than 1/ROUTE_WALL_SLACK of real time, so a starved server still finishes within that many times the budget.
ROUTE_WALL_SLACK = max(1.0, float(os.getenv("CP_ROUTE_WALL_SLACK", "10")))
_clk = threading.local()


def _clock_start():
    _clk.cpu, _clk.wall = time.thread_time(), time.monotonic()


def _clock():
    """Seconds of layout work so far: this thread's CPU time, but at least wall time / ROUTE_WALL_SLACK."""
    if not hasattr(_clk, "cpu"):
        _clock_start()
    return max(time.thread_time() - _clk.cpu, (time.monotonic() - _clk.wall) / ROUTE_WALL_SLACK)


# ---- tunable knobs
# Router and placer costs that are judgement calls rather than rules. tune_pcb.py searches them automatically on
# a set of real boards (score: completeness, DRC, tracks under parts, size, length, vias) and writes the winner to
# pcb_tuned.json next to this file, which is loaded here. Rules (clearances, widths) are never tuned.
TUNE_DEFAULTS = {
    "via_mm": 2.0,          # a via costs like this many mm of track
    "diag": 1.1,            # extra cost factor of a 45-degree step
    "wrong_dir": 1.4,       # cost factor of a step against the layer's preferred direction
    "ripup_penalty": 6.0,   # cost of passing where a ripped-up net wanted to go
    "part_gap": 0.8,        # extra courtyard spacing for passives (mm)
    "ic_gap": 3.0,          # fan-out room around ICs and connectors (mm)
    "bottom_cost": 2.5,     # bottom-layer step cost (keeps the ground plane whole)
    "tight_xtal": 0.3,      # crystal spacing from its pins (mm)
    "supply_bottom": 2.0,   # extra bottom-layer cost factor for power nets: power stays on top, wide, and out of
                            # the ground plane (a long thin supply track on the bottom cuts the plane in two)
}
TUNE = dict(TUNE_DEFAULTS)
_TUNED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pcb_tuned.json")


def load_tune(path=_TUNED_FILE):
    """Apply tuned knobs from pcb_tuned.json (if present); unknown or broken entries are ignored."""
    TUNE.clear()
    TUNE.update(TUNE_DEFAULTS)
    try:
        import json
        with open(path, encoding="utf-8") as f:
            data = json.load(f).get("knobs", {})
        TUNE.update({k: float(v) for k, v in data.items() if k in TUNE_DEFAULTS})
    except (OSError, ValueError, AttributeError):
        pass
    return TUNE


load_tune()


@dataclass
class Rules:
    track: float = 0.25          # signal track width
    power_track: float = 0.5     # supply/ground tracks are widened to this where there is room
    clearance: float = 0.2
    via_size: float = 0.6
    via_drill: float = 0.3
    edge_clearance: float = 0.5
    grid: float = 0.2            # router grid
    part_gap: float = field(default_factory=lambda: TUNE["part_gap"])   # extra courtyard spacing, passives
    ic_gap: float = field(default_factory=lambda: TUNE["ic_gap"])       # fan-out room around ICs, connectors
    mounting_holes: bool = True
    hole_size: str = "M3"         # mounting holes: M3 (3.2 mm) or M2 (2.2 mm)
    ground_plane: bool = True    # fill the GND pour on both layers (needs shapely) and add stitching vias
    bottom_cost: float = field(default_factory=lambda: TUNE["bottom_cost"])  # router cost of bottom-layer track vs top: keeps the bottom ground plane whole
    layers: int = 0              # copper layers: 0 = choose (simplest that works), 1 single-sided, 2, or 4
    top_only: bool = False       # 2 layers with every track on top: the bottom stays an unbroken ground plane
    fast_spacing: float = 0.3    # extra mm other nets keep from clock / high-speed tracks (crosstalk)
    body_keepout: bool = True    # no top-layer track or via under a part's body (between its own pads)
    body_relax: bool = True      # may drop body_keepout as a last resort to complete the board
    route_time_s: float = 20.0
    seed: int = 7

    def to_dict(self):
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


# ------------------------------------------------------------------ part classification
# category -> placement kind: connectors and antenna modules go to the board edge, crystals and passives are
# small parts placed next to the pins they serve, everything else is an IC.
_KIND = {"connector": "connector", "module": "ic", "crystal": "passive", "passive": "passive", "switch": "passive",
         "ic": "ic", "hole": "hole"}
def classify(ref, lib_id, fp_name, pad_count, numbered_pads):
    """Placement category from what the part is (symbol library + footprint library); the reference letter is
    only the fallback for symbols this does not recognise."""
    lid = (lib_id or "").lower()
    lib, _, name = lid.partition(":") if ":" in lid else ("", "", lid)
    fpn = (fp_name or "").lower()
    fplib, _, fname = fpn.partition(":") if ":" in fpn else ("", "", fpn)
    r = (ref or "").upper()
    if not numbered_pads and ("mountinghole" in name or "mountinghole" in fname or fplib.startswith("mountinghole")
                              or (r.startswith("H") and not lid)):
        return "hole"
    if lib.startswith(("rf_module", "mcu_module")) or fplib.startswith(("rf_module", "mcu_module")) or \
            re.search(r"wroom|wrover|esp-0\d|esp-12|esp32-\w*mini|rfm9\d|xbee|_module$", name + " " + fname):
        return "module"
    if lib.startswith(("connector", "battery")) or fplib.startswith(("connector", "battery", "usb")) or \
            name.startswith(("usb_", "battery", "barrel_jack", "audiojack", "jack")) or \
            any(k in name for k in ("usb_c", "usb_b", "usb_a", "micro_usb", "barrel_jack", "battery_cell")) or \
            fname.startswith(("usb_", "barreljack", "batteryholder", "jack_", "pinheader", "pinsocket", "jst_",
                              "terminalblock")):
        return "connector"
    if lib in ("crystal", "oscillator") or name.startswith(("crystal", "resonator", "oscillator")) or \
            fplib in ("crystal", "oscillator") or fname.startswith(("crystal", "resonator", "oscillator")):
        return "crystal"
    if lib.startswith("switch") or fplib.startswith(("button_switch", "switch")):
        return "switch"
    if lib in ("device", "led") or fplib.startswith(("resistor", "capacitor", "inductor", "led_", "diode",
                                                     "fuse", "ferrite")):
        if lib == "device" and pad_count > 4 and not name.startswith(("q_", "led")):
            return "ic"
        return "passive"
    if lib:
        return "ic"
    # unknown symbol library: fall back to the reference letter
    if r.startswith(("J", "P", "CN", "USB", "BT")) and not r.startswith("PS"):
        return "connector"
    if r.startswith(("Y", "XTAL", "X")) and pad_count <= 4:
        return "crystal"
    if r.startswith("SW"):
        return "switch"
    if numbered_pads <= 4 and r[:1] in "RCLDFQ" or r.startswith(("LED", "FB")):
        return "passive"
    return "ic"


@dataclass(eq=False)
class Part:
    ref: str
    value: str
    lib_id: str
    fp: Footprint
    pin_names: dict                      # pad number -> pin name
    pin_types: dict                      # pad number -> KiCad electrical type
    block: str = "peripheral"
    x: float = 0.0
    y: float = 0.0
    rot: int = 0
    placed: bool = False
    pad_net: dict = field(default_factory=dict)   # pad index -> net name
    edge: str = None                     # board side this part sits on (connectors, antenna modules)

    @property
    def category(self):
        key = (self.ref, self.lib_id, self.fp.name, len(self.fp.pads))
        if getattr(self, "_cat_key", None) != key:
            self._cat_key = key
            self._cat = classify(self.ref, self.lib_id, self.fp.name, len(self.fp.pads),
                                 len([p for p in self.fp.pads if p.num]))
        return self._cat

    @property
    def kind(self):
        """Placement kind: connector | ic | passive | hole (crystals are passives, antenna modules ICs)."""
        return _KIND[self.category]

    @property
    def edge_part(self):
        """Must sit on the board edge: connectors, and modules with an antenna (or an explicit edge side)."""
        if self.category == "connector":
            return True
        if self.category == "module":
            return True
        return getattr(self.fp, "edge_side", None) in SIDE_VEC

    def keepout_boxes(self, rot=None, at=None):
        """Keep-out rectangles (board axes) of this footprint: no copper and no other part inside."""
        out = []
        for k in getattr(self.fp, "keepouts", None) or []:
            x0, y0, x1, y1 = (float(v) for v in k[:4])
            pts = [self.xform(x, y, rot, at) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
            out.append((min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)))
        return out

    def xform(self, x, y, rot=None, at=None):
        a = math.radians(self.rot if rot is None else rot)
        c, s = round(math.cos(a), 9), round(math.sin(a), 9)
        X, Y = at or (self.x, self.y)
        return X + x * c + y * s, Y - x * s + y * c

    def pad_shape(self, pad, rot=None, at=None):
        cx, cy = self.xform(pad.x, pad.y, rot, at)
        ang = (pad.angle + (self.rot if rot is None else rot)) % 180
        hw, hh = pad.w / 2, pad.h / 2
        if abs(ang - 90) < 1e-6:
            hw, hh = hh, hw
        elif abs(ang) > 1e-6:                 # odd angle: conservative bounding square
            hw = hh = math.hypot(hw, hh)
        if pad.shape == "circle":
            return Circle(cx, cy, max(hw, hh))
        if pad.shape == "oval" and abs(hw - hh) > 1e-6:
            if hw > hh:
                return Capsule(cx - hw + hh, cy, cx + hw - hh, cy, hh)
            return Capsule(cx, cy - hh + hw, cx, cy + hh - hw, hw)
        return Rect(cx, cy, hw, hh)

    def hole_shape(self, pad, rot=None, at=None):
        """Drill of a pad in board coordinates: Circle, or Capsule for a slot (pad.slot = (w, h) in pad axes)."""
        cx, cy = self.xform(pad.x, pad.y, rot, at)
        slot = getattr(pad, "slot", None)
        if not slot or abs(slot[0] - slot[1]) < 1e-6:
            return Circle(cx, cy, (min(slot) if slot else pad.drill) / 2)
        w, h = slot
        r, half = min(w, h) / 2, abs(w - h) / 2
        a = math.radians(pad.angle + (self.rot if rot is None else rot))
        c, s = math.cos(a), math.sin(a)
        dx, dy = (half * c, -half * s) if w > h else (half * s, half * c)
        return Capsule(cx - dx, cy - dy, cx + dx, cy + dy, r)

    def courtyard(self, rot=None, at=None, gap=0.0):
        x0, y0, x1, y1 = self.fp.courtyard
        pts = [self.xform(x, y, rot, at) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return (min(xs) - gap, min(ys) - gap, max(xs) + gap, max(ys) + gap)


_FAST = re.compile(r"(^|[_/\-\s])(S?CLK|SCK|SCLK|MCLK|BCLK|LRCLK|WCLK|PCLK|XTAL\w*|OSC\w*|XIN|XOUT|X[12]|"
                   r"USB_?D[PMN+\-]?|D[+\-]|DP|DM|MOSI|MISO|COPI|CIPO|SDIO\w*|QSPI\w*|SPI_?\w*|RMII\w*|"
                   r"ETH\w*|HDMI\w*|LVDS\w*|MIPI\w*)($|[_/\-\s\d])", re.I)


def is_fast_net(name):
    """Clock, oscillator and high-speed nets (SPI, USB, SDIO, Ethernet...): routed first, with extra spacing.
    I2C (SCL/SDA, at most 1 MHz) and UART are not."""
    return bool(_FAST.search(name or "")) and not re.search(r"I2C|SCL|SDA", name or "", re.I)


def _overlap(a, b):
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


# power nets without a voltage in their name (VBUS, VIN, VBAT, VCC, VDD...): power all the same for layout
_POWER_NAME = re.compile(r"^\+?(VBUS|VIN|VI|VBAT|VSYS|VCC|VDD|VDDA|VDDIO|VMOT|VMOTOR|VM|VPP|PWR|VPWR|VRAW|RAW|"
                         r"V_IN|V_BAT|V_BUS|V_SYS)(_?(IN|RAW|PROT|FUSED|SW|USB|EXT))?$", re.I)


def is_supply(net):
    if rail_voltage(net) is not None:
        return True
    base = (net or "").rsplit("/", 1)[-1]
    return bool(_POWER_NAME.match(base))


def is_regulator(part):
    """A voltage regulator (linear or switching): power ICs are placed between the power input and their loads,
    after the connectors, instead of among the logic ICs."""
    lib = (part.lib_id or "").lower().split(":")[0]
    if lib.startswith(("regulator", "power_management")):
        return True
    names = {re.sub(r"[^A-Z]", "", (part.pin_names.get(part.fp.pads[i].num) or "").upper())
             for i in part.pad_net}
    power = {"VIN", "VI", "IN", "VOUT", "VO", "OUT", "GND", "ADJ", "EN", "SHDN", "BP", "NR", "PG", "FB", "SW",
             "BST", "BOOT", "NC", "TAB", "PGND", "AGND", "VCC", "VS", "LX"}
    return 0 < len(part.fp.pads) <= 8 and names and names <= power and bool(names & {"VOUT", "VO", "OUT", "SW", "LX"})


# ================================================================== netlist -> parts
def build_parts(netlist, fplib, explicit_footprints=None):
    """netlist: {"parts": [{ref, lib_id, value, footprint, symbol_footprint, pins: {num: {name, type}}, block}],
                 "nets": {name: [(ref, pad_number), ...]}}"""
    parts, notes = {}, []
    for p in netlist["parts"]:
        pins = p.get("pins") or {}
        fp = fplib.resolve(p.get("lib_id", ""), p.get("symbol_footprint", ""), list(pins),
                           (explicit_footprints or {}).get(p["ref"]) or p.get("footprint", ""))
        notes += [f"{p['ref']}: {n}" for n in fp.notes]
        missing = [n for n in pins if n not in fp.pad_numbers()]
        used = {num for conns in netlist["nets"].values() for r, num in conns if r == p["ref"]}
        if missing and used & set(missing):
            notes.append(f"{p['ref']}: footprint {fp.name} has no pad for pin(s) {', '.join(sorted(used & set(missing)))}")
        parts[p["ref"]] = Part(ref=p["ref"], value=p.get("value", ""), lib_id=p.get("lib_id", ""), fp=fp,
                               pin_names={n: v.get("name", "") for n, v in pins.items()},
                               pin_types={n: v.get("type", "") for n, v in pins.items()},
                               block=p.get("block") or "peripheral")
    for net, conns in netlist["nets"].items():
        for ref, num in conns:
            part = parts.get(ref)
            if part is None:
                continue
            for i, pad in enumerate(part.fp.pads):
                if pad.num == str(num):
                    part.pad_net[i] = net
    return parts, notes


# ================================================================== placement
SIDE_VEC = {"top": (0, -1), "bottom": (0, 1), "left": (-1, 0), "right": (1, 0)}
_AX = {"top": (1, -1), "bottom": (1, 1), "left": (0, -1), "right": (0, 1)}   # (axis: 0 = x, 1 = y; outward sign)
BOARD_MARGIN = 2.0          # courtyard -> outline on sides with no edge part (routing room along the edge)


def out_of(box, side):
    """How far `box` (x0, y0, x1, y1) reaches towards `side` (larger = further out)."""
    ax, sg = _AX[side]
    return box[2 + ax] if sg > 0 else -box[ax]


def in_of(box, side):
    """How far the inner face of `box` is towards `side`."""
    ax, sg = _AX[side]
    return box[ax] if sg > 0 else -box[2 + ax]


def _pt_box(px, py, b):
    return math.hypot(max(b[0] - px, 0.0, px - b[2]), max(b[1] - py, 0.0, py - b[3]))


def default_edge_sides(fp):
    """Footprint-local sides a connector without an explicit edge_side may face the board edge with: the side
    of its body away from the pads (USB/jack opening, the end opposite a THT jack's pins); for a symmetric pin
    row, either side parallel to the row."""
    pads = [p for p in fp.pads if p.kind != "np_thru_hole" and p.num] or list(fp.pads)
    if not pads:
        return list(SIDE_VEC)
    px0 = min(p.x - p.extent()[0] for p in pads)
    py0 = min(p.y - p.extent()[1] for p in pads)
    px1 = max(p.x + p.extent()[0] for p in pads)
    py1 = max(p.y + p.extent()[1] for p in pads)
    cx0, cy0, cx1, cy1 = fp.courtyard
    gaps = {"top": py0 - cy0, "bottom": cy1 - py1, "left": px0 - cx0, "right": cx1 - px1}
    hi = max(gaps.values())
    if hi - min(gaps.values()) > 0.5:
        return [s for s, g in gaps.items() if g >= hi - 0.25]
    w, h = px1 - px0, py1 - py0
    if h > w + 0.1:
        return ["left", "right"]
    if w > h + 0.1:
        return ["top", "bottom"]
    return list(SIDE_VEC)


class Placer:
    """Core ICs first (busiest in the middle), then connectors / antenna modules flush on the board edge, then
    crystals and decoupling capacitors right at the pins they serve, then the remaining passives.

    `lines` holds the outline position of every side that has an edge part; nothing else may come closer than
    BOARD_MARGIN to such a side, so the edge parts stay flush with the final outline."""
    TIGHT_DECAP = 0.05       # courtyard spacing for a decoupling cap at its pin (courtyards must not overlap)
    TIGHT_XTAL = property(lambda self: TUNE["tight_xtal"])   # crystal: a little room for its two tracks
    CORRIDOR = 2.0           # escape corridor kept in front of every signal pin of an IC (mm)
    BLOCK_W = 2.0            # decap score: mm a cap may move to keep one more pin corridor clear
    decap = "tight"          # "tight": decaps right at their pin; "ring": outside the IC fan-out ring
    HOLE_R, HOLE_INSET, HOLE_RING = 1.6, 3.5, 3.5    # M3: drill radius, centre -> edge, centre -> courtyards
    TWO_HOLES_BELOW = 35.0    # boards with a shorter side than this get 2 holes (opposite corners), not 4
    power_after = False       # regulators after the connectors (between power input and loads), not with the ICs

    def __init__(self, parts, rules):
        self.parts, self.rules = parts, rules
        spec = HOLE_SPECS.get(getattr(rules, "hole_size", "M3"), HOLE_SPECS["M3"])
        self.HOLE_R, self.HOLE_INSET, self.HOLE_RING = spec[:3]
        self.reg = {}            # ref -> (inflated courtyard, courtyard, keep-out boxes)
        self.claims = {}         # (ref, pad index) -> decoupling caps sitting at that supply pin
        self.lines = {}          # side -> outward coordinate of the outline (sides with edge parts)
        self.margin = BOARD_MARGIN
        self._corr = {}
        self.rng = random.Random(rules.seed)

    # ---- bookkeeping
    @property
    def boxes(self):
        return [(r, v[0]) for r, v in self.reg.items()]

    def gap(self, part):
        return self.rules.ic_gap / 2 if part.kind in ("ic", "connector") else self.rules.part_gap / 2

    def register(self, part):
        self.reg[part.ref] = (part.courtyard(gap=self.gap(part)), part.courtyard(), part.keepout_boxes())

    def put(self, part, at, rot):
        part.x, part.y, part.rot, part.placed = at[0], at[1], rot, True
        self.register(part)

    def shift(self, part, side, d):
        ax, sg = _AX[side]
        if ax == 0:
            part.x = round(part.x + sg * d, 4)
        else:
            part.y = round(part.y + sg * d, 4)
        self.register(part)

    def face(self, part, side, rot=None, at=None):
        """Outward reach of a part towards `side`: its courtyard, or its copper plus the edge clearance."""
        f = out_of(part.courtyard(rot, at), side)
        ec = self.rules.edge_clearance
        for pad in part.fp.pads:
            if pad.kind != "np_thru_hole":
                f = max(f, out_of(part.pad_shape(pad, rot, at).bbox(), side) + ec)
        return f

    def keepout_hit(self, part, raw, mine):
        for r, (_, court, kos) in self.reg.items():
            if r == part.ref:
                continue
            if any(_overlap(raw, k) for k in kos) or any(_overlap(k, court) for k in mine):
                return True
        return False

    def free(self, part, at, rot, tight=None):
        """Room for `part` here? tight=None: inflated courtyards (routing room); tight=g: plain courtyards g apart
        (parts that belong right at a pin)."""
        raw = part.courtyard(rot, at)
        if tight is None:
            box = part.courtyard(rot, at, self.gap(part))
            if any(_overlap(box, v[0]) for r, v in self.reg.items() if r != part.ref):
                return False
        else:
            box = (raw[0] - tight, raw[1] - tight, raw[2] + tight, raw[3] + tight)
            if any(_overlap(box, v[1]) for r, v in self.reg.items() if r != part.ref):
                return False
        for side, L in self.lines.items():
            if out_of(raw, side) > L - self.margin + 1e-9:
                return False
        return not self.keepout_hit(part, raw, part.keepout_boxes(rot, at))

    def pad_xy(self, part, i, rot=None, at=None):
        pad = part.fp.pads[i]
        return part.xform(pad.x, pad.y, rot, at)

    def placed_pads(self, net, skip=None):
        out = []
        for p in self.parts.values():
            if p.placed and p is not skip:
                out += [(p, i) for i, n in p.pad_net.items() if n == net]
        return out

    def cost(self, part, at, rot):
        total = 0.0
        nets = {}
        for i, n in part.pad_net.items():
            nets.setdefault(n, []).append(self.pad_xy(part, i, rot, at))
        for n, own in nets.items():
            pts = own + [self.pad_xy(p, i) for p, i in self.placed_pads(n, part)]
            if len(pts) < 2:
                continue
            xs, ys = [q[0] for q in pts], [q[1] for q in pts]
            w = 0.25 if is_supply(n) else 1.0
            total += w * ((max(xs) - min(xs)) + (max(ys) - min(ys)))
        return total

    # ---- pins of placed ICs
    def pad_side(self, part, i):
        """Side of the part's pad field pad i is on (its escape direction)."""
        bbs = [part.pad_shape(pd).bbox() for pd in part.fp.pads if pd.kind != "np_thru_hole"]
        x0, y0 = min(b[0] for b in bbs), min(b[1] for b in bbs)
        x1, y1 = max(b[2] for b in bbs), max(b[3] for b in bbs)
        b = part.pad_shape(part.fp.pads[i]).bbox()
        d = {"left": b[0] - x0, "right": x1 - b[2], "top": b[1] - y0, "bottom": y1 - b[3]}
        return min(d, key=d.get)

    def corridors(self, ic):
        """(net, box) escape corridors in front of the IC's connected pins."""
        if ic.ref not in self._corr:
            out = []
            for i, n in ic.pad_net.items():
                pd = ic.fp.pads[i]
                if pd.kind == "np_thru_hole":
                    continue
                b = ic.pad_shape(pd).bbox()
                side, L = self.pad_side(ic, i), self.CORRIDOR
                out.append((n, {"left": (b[0] - L, b[1], b[0], b[3]), "right": (b[2], b[1], b[2] + L, b[3]),
                                "top": (b[0], b[1] - L, b[2], b[1]), "bottom": (b[0], b[3], b[2], b[3] + L)}[side]))
            self._corr[ic.ref] = out
        return self._corr[ic.ref]

    def blocked(self, raw, nets):
        """Signal pins of placed ICs whose escape corridor this box would sit in."""
        return sum(1 for p in self.parts.values() if p.placed and p.kind == "ic"
                   for n, b in self.corridors(p) if n not in nets and _overlap(raw, b))

    # ---- ordinary parts: spiral search around the pins they connect to
    def target(self, part):
        """Where an ordinary part wants to be: amid the placed pins of its signal nets, else of its supply rail."""
        signal, rail, gnd = [], [], []
        for i, n in part.pad_net.items():
            pads = self.placed_pads(n, part)
            (signal if not is_supply(n) else gnd if is_ground_net(n) else rail).extend(pads)
        if not signal and rail:          # decoupling cap: at an IC supply pin that has no cap yet
            ics = [(p, i) for p, i in rail if p.kind == "ic"]
            if ics:
                p, i = min(ics, key=lambda pi: (self.claims.get((pi[0].ref, pi[1]), 0),
                                                pi[0].pin_types.get(pi[0].fp.pads[pi[1]].num) != "power_in"))
                self._claim = (p.ref, i)
                return self.pad_xy(p, i)
        pts = [self.pad_xy(p, i) for p, i in (signal or rail or gnd)]
        if pts:
            return sum(q[0] for q in pts) / len(pts), sum(q[1] for q in pts) / len(pts)
        if self.reg:
            xs = [(b[0] + b[2]) / 2 for b, _, _ in self.reg.values()]
            ys = [(b[1] + b[3]) / 2 for b, _, _ in self.reg.values()]
            return sum(xs) / len(xs), sum(ys) / len(ys)
        return 0.0, 0.0

    def power_target(self, part):
        """A regulator's spot: midway between where its input comes from and where its output goes, each net
        counted once (a microcontroller's many supply pins must not outvote the input connector)."""
        cents = []
        for n in set(part.pad_net.values()):
            if is_ground_net(n):
                continue
            pts = [self.pad_xy(p, i) for p, i in self.placed_pads(n, part)]
            if pts:
                cents.append((sum(q[0] for q in pts) / len(pts), sum(q[1] for q in pts) / len(pts)))
        if not cents:
            return None
        return sum(c[0] for c in cents) / len(cents), sum(c[1] for c in cents) / len(cents)

    def place_one(self, part, rots, step, max_r, keep, target=None):
        self._claim = None
        tx, ty = target or self.target(part)
        claim = self._claim
        cx0, cy0, cx1, cy1 = part.courtyard(0, (0, 0))
        # start the spiral so the part's body centre (not its origin) lands on the target
        ox, oy = tx - (cx0 + cx1) / 2, ty - (cy0 + cy1) / 2
        found = []
        r = 0.0
        while r <= max_r and len(found) < keep:
            ring = [(0.0, 0.0)] if r == 0 else [
                (r * math.cos(t), r * math.sin(t))
                for t in np.linspace(0, 2 * math.pi, max(8, int(2 * math.pi * r / step)), endpoint=False)]
            for dx, dy in ring:
                at = (round(ox + dx, 3), round(oy + dy, 3))
                for rot in rots:
                    if self.free(part, at, rot):
                        found.append((self.cost(part, at, rot) + 0.4 * math.hypot(dx, dy), at, rot))
            r += step
        if not found:
            raise PCBError(f"Could not place {part.ref}")
        _, at, rot = min(found, key=lambda f: f[0])
        self.put(part, at, rot)
        if claim:
            self.claims[claim] = self.claims.get(claim, 0) + 1

    # ---- decoupling capacitors: supply pad right in front of the supply pin
    def place_decap(self, part):
        nets = set(part.pad_net.values())
        rail = next((n for n in sorted(nets) if not is_ground_net(n)), None)
        if rail is None or len(part.pad_net) != 2:
            return False
        si = next(i for i, n in part.pad_net.items() if n == rail)
        oi = next(i for i in part.pad_net if i != si)
        pins = [(p, i) for p, i in self.placed_pads(rail, part) if p.kind == "ic"]
        if not pins:
            return False

        def pin_rank(pi):
            p, i = pi
            return (self.claims.get((p.ref, i), 0), p.pin_types.get(p.fp.pads[i].num) != "power_in")
        pins.sort(key=pin_rank)
        fresh = [pi for pi in pins if pin_rank(pi)[0] == pin_rank(pins[0])[0]][:8]
        # an unclaimed pin first; when none of those has room, share a pin with another cap
        return self._decap_at(part, si, oi, nets, fresh) or (len(fresh) < len(pins) and
                                                            self._decap_at(part, si, oi, nets, pins[:12]))

    def _decap_at(self, part, si, oi, nets, pins):
        rail = part.pad_net[si]          # pins of the rail itself may be covered; ground pins need a way out too
        sp, op = part.fp.pads[si], part.fp.pads[oi]
        lats = [0.0] + [s * v for v in (0.3, 0.6, 0.9, 1.3, 1.8, 2.4) for s in (1, -1)]
        best = None
        for p, i in pins:
            side = self.pad_side(p, i)
            n = SIDE_VEC[side]
            t = (-n[1], n[0])
            px, py = self.pad_xy(p, i)
            psh = p.pad_shape(p.fp.pads[i]).bbox()
            half = (psh[2] - psh[0]) / 2 if n[0] else (psh[3] - psh[1]) / 2
            extra = 0.3 * (p.pin_types.get(p.fp.pads[i].num) != "power_in")
            for rot in (0, 90, 180, 270):
                vx, vy = part.xform(op.x - sp.x, op.y - sp.y, rot, (0, 0))
                L = math.hypot(vx, vy) or 1.0
                align = (vx * n[0] + vy * n[1]) / L
                if align < -0.5:                  # ground pad towards the chip: no
                    continue
                sx, sy = part.xform(sp.x, sp.y, rot, (0, 0))
                for lat in lats:
                    o = half + 0.3
                    while o < 5.0:
                        qx, qy = px + n[0] * o + t[0] * lat, py + n[1] * o + t[1] * lat
                        at = (round(qx - sx, 3), round(qy - sy, 3))
                        if self.free(part, at, rot, self.TIGHT_DECAP):
                            break
                        o += 0.1
                    else:
                        continue
                    d = math.hypot(o, lat)
                    score = d + self.BLOCK_W * self.blocked(part.courtyard(rot, at), {rail}) + extra + \
                        (0.0 if align > 0.5 else 0.15)
                    if best is None or score < best[0]:
                        best = (score, d, at, rot, (p.ref, i))
        if best is None or best[1] > 6.0:
            return False
        _, _, at, rot, claim = best
        self.put(part, at, rot)
        self.claims[claim] = self.claims.get(claim, 0) + 1
        return True

    # ---- crystals: next to the oscillator pins
    def place_crystal(self, part):
        sig = {n for n in part.pad_net.values() if not is_supply(n)}
        own = [(i, [self.pad_xy(p, k) for p, k in self.placed_pads(n, part) if p.kind == "ic"])
               for i, n in part.pad_net.items() if n in sig]
        own = [(i, pins) for i, pins in own if pins]
        if not own:
            return False
        pts = [q for _, pins in own for q in pins]
        tx, ty = sum(q[0] for q in pts) / len(pts), sum(q[1] for q in pts) / len(pts)
        cx0, cy0, cx1, cy1 = part.courtyard(0, (0, 0))
        ox, oy = tx - (cx0 + cx1) / 2, ty - (cy0 + cy1) / 2
        nets = set(part.pad_net.values())
        best = None
        r = 0.0
        while r <= 9.0:
            ring = [(0.0, 0.0)] if r == 0 else [
                (r * math.cos(a), r * math.sin(a))
                for a in np.linspace(0, 2 * math.pi, max(8, int(2 * math.pi * r / 0.3)), endpoint=False)]
            for dx, dy in ring:
                at = (round(ox + dx, 3), round(oy + dy, 3))
                for rot in (0, 90, 180, 270):
                    if not self.free(part, at, rot, self.TIGHT_XTAL):
                        continue
                    dmax = max(min(math.dist(self.pad_xy(part, i, rot, at), q) for q in pins) for i, pins in own)
                    score = dmax + 1.0 * self.blocked(part.courtyard(rot, at), sig) + 4.0 * max(0.0, dmax - 4.5)
                    if best is None or score < best[0]:
                        best = (score, dmax, at, rot)
            if best is not None and r > best[1] + 1.0:
                break
            r += 0.3
        if best is None or best[1] > 8.0:
            return False
        self.put(part, best[2], best[3])
        return True

    # ---- connectors and antenna modules: flush with the board edge, opening / antenna outward
    def edge_options(self, part):
        es = getattr(part.fp, "edge_side", None)
        local = [es] if es in SIDE_VEC else default_edge_sides(part.fp)
        out = []
        for rot in (0, 90, 180, 270):
            for ls in local:
                bx, by = part.xform(*SIDE_VEC[ls], rot, (0, 0))
                side = next(s for s, v in SIDE_VEC.items() if abs(v[0] - bx) < 1e-6 and abs(v[1] - by) < 1e-6)
                out.append((side, rot))
        return list(dict.fromkeys(out))

    def outline(self):
        """Outline (side -> outward coordinate) the placed parts call for."""
        est = {}
        for side in SIDE_VEC:
            vals = [self.lines[side]] if side in self.lines else []
            for r, (_, court, _) in self.reg.items():
                p = self.parts[r]
                if p.edge == side:
                    continue
                if p.edge and side in self.lines:
                    vals.append(self.face(p, side))
                else:
                    vals.append(out_of(court, side) + self.margin)
            est[side] = max(vals) if vals else 0.0
        return est

    def _edge_free(self, part, at, rot, side, push):
        ax, sg = _AX[side]
        box, raw = part.courtyard(rot, at, self.gap(part)), part.courtyard(rot, at)
        mine = part.keepout_boxes(rot, at)
        moved = {}
        if push:
            for r in self.reg:
                if self.parts[r].edge == side:
                    moved[r] = tuple(v + (sg * push if k % 2 == ax else 0) for k, v in enumerate(self.reg[r][0]))
        for r, (inf, court, kos) in self.reg.items():
            if _overlap(box, moved.get(r, inf)):
                return False
            if any(_overlap(raw, k) for k in kos) or any(_overlap(k, court) for k in mine):
                return False
            for m, mb in moved.items():
                if r != m and r not in moved and _overlap(mb, inf):
                    return False
        for s2, L2 in self.lines.items():
            if s2 != side and self.face(part, s2, rot, at) > L2 + 1e-9:
                return False
        return True

    def place_edge(self, part, allow_push=False):
        g = self.gap(part)
        before = self.outline()
        cands = []
        for side, rot in self.edge_options(part):
            ax, sg = _AX[side]
            al = 1 - ax
            f0 = self.face(part, side, rot, (0, 0))
            raw0 = part.courtyard(rot, (0, 0))
            i0 = in_of(raw0, side)
            w = raw0[2 + al] - raw0[al]
            others = [(r, v) for r, v in self.reg.items() if self.parts[r].edge != side]
            lo = min(v[1][al] for _, v in others) if others else 0.0
            hi = max(v[1][2 + al] for _, v in others) if others else 0.0
            need = max([self.face(self.parts[r], side) if self.parts[r].edge else out_of(v[1], side) + self.margin
                        for r, v in others], default=-1e9)
            lo_side, hi_side = ("left", "right") if al == 0 else ("top", "bottom")
            for t in np.arange(lo - w - 1.0, hi + 1.0 + 1e-6, 0.5):
                t = float(t)
                span = (t - g, t + w + g)
                M = max([out_of(v[0], side) for _, v in others if v[0][al] < span[1] and v[0][2 + al] > span[0]],
                        default=-1e9)
                E = max(need, M + g - i0 + f0)
                push = 0.0
                if side in self.lines:
                    L = self.lines[side]
                    if E <= L + 1e-9:
                        E = L
                    elif allow_push:
                        push = E - L
                    else:
                        continue
                at = [0.0, 0.0]
                at[ax] = sg * (E - f0)
                at[al] = t - raw0[al]
                at = (round(at[0], 3), round(at[1], 3))
                if not self._edge_free(part, at, rot, side, push):
                    continue
                raw = part.courtyard(rot, at)
                after = dict(before)
                after[side] = E
                for s2 in SIDE_VEC:
                    if s2 != side and s2 not in self.lines:
                        after[s2] = max(after[s2], out_of(raw, s2) + self.margin)
                growth = sum(after.values()) - sum(before.values())
                # keep the corners free for mounting holes
                c_lo, c_hi = -before[lo_side], before[hi_side]
                corner = max(0.0, c_lo + 7.0 - raw[al]) + max(0.0, raw[2 + al] - (c_hi - 7.0))
                cands.append((self.cost(part, at, rot) + 0.6 * growth + 0.3 * corner, at, rot, side, E, push))
        if not cands:
            return self.place_edge(part, True) if not allow_push else False
        _, at, rot, side, E, push = min(cands, key=lambda c: c[0])
        if push:
            for p in self.parts.values():
                if p.edge == side:
                    self.shift(p, side, push)
        self.lines[side] = E
        self.put(part, at, rot)
        part.edge = side
        return True

    def anchor_edge(self, part):
        """The first part on an empty board is an edge part: put its edge side at the top."""
        opts = self.edge_options(part)
        side, rot = next((o for o in opts if o[0] == "top"), opts[0])
        self.put(part, (0.0, 0.0), rot)
        part.edge = side
        self.lines[side] = self.face(part, side)

    def links(self, part):
        nets = set(part.pad_net.values())
        return sum(1 for p in self.parts.values() if p.placed for n in set(p.pad_net.values()) if n in nets
                   and not is_supply(n)) + 0.1 * sum(1 for p in self.parts.values() if p.placed
                                                     for n in set(p.pad_net.values()) if n in nets)

    def run(self):
        todo = [p for p in self.parts.values() if p.kind != "hole"]
        ics = sorted([p for p in todo if p.kind == "ic"], key=lambda p: -len(p.fp.pads))
        first = ics[0] if ics else next(iter(sorted((p for p in todo if p.edge_part),
                                                    key=lambda p: -len(p.fp.pads))), None)
        if first is not None:
            if first.edge_part:
                self.anchor_edge(first)
            else:
                self.put(first, (0.0, 0.0), 0)
        rest = [p for p in todo if p is not first]
        crystals = [p for p in rest if p.category == "crystal" and not p.edge_part]

        def crystals_of(ic):
            """Crystals whose oscillator nets reach `ic`: placed right after it, before other parts take the room."""
            nets = {n for n in ic.pad_net.values() if not is_supply(n)}
            for x in sorted([x for x in crystals if not x.placed and nets & set(x.pad_net.values())],
                            key=lambda x: x.ref):
                if not self.place_crystal(x):
                    self.place_one(x, (0, 90), 0.4, 60, 40)
        if first is not None and first.kind == "ic":
            crystals_of(first)
        power = [p for p in rest if p.kind == "ic" and not p.edge_part and is_regulator(p)] \
            if self.power_after else []
        core = [p for p in rest if p.kind == "ic" and not p.edge_part and p not in power]
        edge = [p for p in rest if p.edge_part]
        small = [p for p in rest if p.kind not in ("ic", "connector") and not p.edge_part]
        small += [p for p in rest if p.kind == "connector" and not p.edge_part]
        while core:
            nxt = max(core, key=self.links)
            core.remove(nxt)
            self.place_one(nxt, (0,), 1.0, 80, 60)
            crystals_of(nxt)
        while edge:
            nxt = max(edge, key=lambda p: (p.category == "module", self.links(p), len(p.fp.pads)))
            edge.remove(nxt)
            if not self.reg:
                self.anchor_edge(nxt)
            elif not self.place_edge(nxt):
                self.place_one(nxt, (0, 90, 180, 270), 1.0, 80, 60)
        # regulators after the connectors: between the power input and the parts they feed (power flows one way)
        for p in sorted(power, key=lambda p: (-self.links(p), p.ref)):
            if not self.reg:
                self.put(p, (0.0, 0.0), 0)
            else:
                self.place_one(p, (0, 90, 180, 270), 0.5, 80, 60, target=self.power_target(p))

        def decoupling(p):
            nets = set(p.pad_net.values())
            return len(nets) == 2 and all(is_supply(n) for n in nets) and any(is_ground_net(n) for n in nets)
        for p in sorted([p for p in small if p.category == "crystal" and not p.placed],
                        key=lambda p: (-self.links(p), p.ref)):
            if not self.place_crystal(p):
                self.place_one(p, (0, 90), 0.4, 60, 40)
        small = [p for p in small if p.category != "crystal"]
        small.sort(key=lambda p: (not decoupling(p), -self.links(p), p.ref))
        for p in small:
            if decoupling(p) and self.decap == "tight" and self.place_decap(p):
                continue
            self.place_one(p, (0, 90), 0.4, 60, 40)

    # ---- outline and mounting holes
    def grow(self, bounds, side, d):
        """Move one side of the outline out by d; edge parts on that side move with it."""
        bounds[side] += d
        if side in self.lines:
            self.lines[side] += d
        for p in self.parts.values():
            if p.edge == side:
                self.shift(p, side, d)

    def _hole_spot(self, b, sx, sy, obstacles, taken):
        ix, cx = (1, -b["left"]) if sx == "left" else (-1, b["right"])     # inward direction, corner coordinate
        jy, cy = (1, -b["top"]) if sy == "top" else (-1, b["bottom"])
        W, H = b["left"] + b["right"], b["top"] + b["bottom"]
        bx, by = cx + ix * self.HOLE_INSET, cy + jy * self.HOLE_INSET
        cands = [(0.0, bx, by)]
        for k in range(1, 40):
            s = 0.5 * k
            if s <= W / 2 - self.HOLE_INSET:
                cands.append((s, bx + ix * s, by))
            if s <= H / 2 - self.HOLE_INSET:
                cands.append((s, bx, by + jy * s))
        for _, x, y in sorted(cands):
            if all(_pt_box(x, y, ob) >= self.HOLE_RING for ob in obstacles) and \
                    all(math.hypot(x - hx, y - hy) >= 2 * self.HOLE_RING for hx, hy in taken):
                return x, y
        return None

    def mounting_holes(self, bounds):
        """M3 holes in the corners (2 on boards under 20 mm), growing the outline until they fit clear of every
        courtyard and keep-out. Returns ([(x, y, r)], bounds)."""
        b = dict(bounds)
        if not self.rules.mounting_holes:
            return [], b
        corners = [("left", "top"), ("right", "bottom"), ("right", "top"), ("left", "bottom")]
        if min(b["left"] + b["right"], b["top"] + b["bottom"]) < self.TWO_HOLES_BELOW:
            corners = corners[:2]
        holes = []
        for _ in range(40):
            obstacles = [v[1] for v in self.reg.values()] + [k for v in self.reg.values() for k in v[2]]
            holes, blocked = [], []
            for sx, sy in corners:
                spot = self._hole_spot(b, sx, sy, obstacles, holes)
                if spot:
                    holes.append(spot)
                else:
                    blocked.append((sx, sy))
            if not blocked:
                break
            for s in {s for c in blocked for s in c}:
                self.grow(b, s, 1.0)
        return [(x, y, self.HOLE_R) for x, y in holes], b


# ================================================================== router
class Router:
    LAYERS = ("F.Cu", "B.Cu")

    def __init__(self, parts, nets, board, rules, holes):
        self.parts, self.rules, self.board, self.holes = parts, rules, board, holes
        self.net_ids = {n: i + 1 for i, n in enumerate(sorted(nets))}
        self.supply_ids = {i for n, i in self.net_ids.items() if is_supply(n) and not is_ground_net(n)}
        self.nets = nets
        self.fast_ids = {self.net_ids[n] for n in nets if is_fast_net(n)}
        g = rules.grid
        self.x0, self.y0, self.x1, self.y1 = board
        self.nx = int(math.ceil((self.x1 - self.x0) / g)) + 1
        self.ny = int(math.ceil((self.y1 - self.y0) / g)) + 1
        self.N = self.nx * self.ny
        xs = self.x0 + np.arange(self.nx) * g
        ys = self.y0 + np.arange(self.ny) * g
        self.GX, self.GY = np.meshgrid(xs, ys)       # [row=y, col=x]

    # ---- grid helpers
    def cell(self, x, y):
        g = self.rules.grid
        return int(round((y - self.y0) / g)) * self.nx + int(round((x - self.x0) / g))

    def xy(self, c):
        g = self.rules.grid
        return self.x0 + (c % self.nx) * g, self.y0 + (c // self.nx) * g

    def _dist(self, shape, win):
        r0, r1, c0, c1 = win
        X, Y = self.GX[r0:r1, c0:c1], self.GY[r0:r1, c0:c1]
        if isinstance(shape, Rect):
            dx = np.maximum(np.abs(X - shape.cx) - shape.hw, 0)
            dy = np.maximum(np.abs(Y - shape.cy) - shape.hh, 0)
            return np.hypot(dx, dy)
        if isinstance(shape, Circle):
            return np.maximum(np.hypot(X - shape.cx, Y - shape.cy) - shape.r, 0)
        x1, y1, x2, y2 = shape.x1, shape.y1, shape.x2, shape.y2
        dx, dy = x2 - x1, y2 - y1
        L = dx * dx + dy * dy
        t = np.zeros_like(X) if L == 0 else np.clip(((X - x1) * dx + (Y - y1) * dy) / L, 0, 1)
        return np.maximum(np.hypot(X - (x1 + t * dx), Y - (y1 + t * dy)) - shape.r, 0)

    def _window(self, bbox, r):
        g = self.rules.grid
        c0 = max(0, int(math.floor((bbox[0] - r - self.x0) / g)))
        c1 = min(self.nx, int(math.ceil((bbox[2] + r - self.x0) / g)) + 1)
        r0 = max(0, int(math.floor((bbox[1] - r - self.y0) / g)))
        r1 = min(self.ny, int(math.ceil((bbox[3] + r - self.y0) / g)) + 1)
        return r0, r1, c0, c1

    def stamp(self, cu):
        """Record copper `cu` in the passability grids of the layers it is on."""
        R = self.rules
        m = 0.04                                         # grid discretisation margin
        rt = R.clearance + R.track / 2 + m               # where another net's track centre may not go
        if cu.kind == "track" and cu.net in self.fast_ids:
            rt += R.fast_spacing                          # clock / high-speed track: keep neighbours further off
        rv = R.clearance + R.via_size / 2 + m            # where another net's via centre may not go
        layers = self.LAYERS if cu.kind == "hole" else cu.layers
        for L in layers:
            li = self.LAYERS.index(L)
            for grid, r in ((self.tgrid[li], rt), (self.vgrid[li], rv)):
                win = self._window(cu.shape.bbox(), r)
                if win[0] >= win[1] or win[2] >= win[3]:
                    continue
                mask = self._dist(cu.shape, win) <= r
                sub = grid[win[0]:win[1], win[2]:win[3]]
                net = -1 if cu.kind == "hole" or not cu.net else cu.net  # unconnected pads block everyone
                hit = mask & (sub != net)
                sub[hit & (sub == 0)] = net
                sub[hit & (sub != net) & (sub != 0)] = -1

    ESCAPE = 0.6             # mm of lane kept free in front of each fine-pitch pin, past its breakout point

    def stamp_escapes(self):
        """Reserve a short lane straight out of every connected fine-pitch pad for that pad's own net, so another
        net cannot run along the pin row and box the pin in (e.g. SDA hugging a QFN and trapping SCL)."""
        R = self.rules
        m = 0.04
        for p in self.parts.values():
            for i, pad in enumerate(p.fp.pads):
                net = self.net_ids.get(p.pad_net.get(i), 0)
                if not net or pad.kind == "np_thru_hole":
                    continue
                b = self.breakouts(p, i)
                if b[0] is None:
                    continue
                sh = self.pad_cu[(p.ref, i)].shape
                (bx, by), cx, cy = b[0], sh.cx, sh.cy
                L = math.hypot(bx - cx, by - cy)
                if L <= 0:
                    continue
                ux, uy = (bx - cx) / L, (by - cy) / L
                ex, ey = bx + ux * self.ESCAPE, by + uy * self.ESCAPE
                lane = Capsule(bx, by, ex, ey, 0.0)
                for L_ in pad.layers:
                    if L_ not in self.LAYERS:
                        continue
                    li = self.LAYERS.index(L_)
                    for grid, r in ((self.tgrid[li], R.clearance + R.track / 2 + m),
                                    (self.vgrid[li], R.clearance + R.via_size / 2 + m)):
                        win = self._window(lane.bbox(), r)
                        if win[0] >= win[1] or win[2] >= win[3]:
                            continue
                        mask = self._dist(lane, win) <= r
                        sub = grid[win[0]:win[1], win[2]:win[3]]
                        sub[mask & (sub == 0)] = net
                        sub[mask & (sub != net) & (sub != 0)] = -1

    def under_body(self, x, y, net):
        """True when (x, y) is under a part's body where `net` may not go (see stamp_bodies)."""
        for box, allowed, _ in getattr(self, "body_zones", ()):
            if box[0] < x < box[2] and box[1] < y < box[3] and net not in allowed:
                return True
        return False

    BODY_OVERHANG = 2.0      # mm a body must extend past its pads before that side counts as body, not margin

    def body_box(self, p):
        """The area under a part's body: the box around its pads (2+ pads). None for single pads and holes."""
        shapes = [self.pad_cu[(p.ref, i)].shape for i, pad in enumerate(p.fp.pads)
                  if pad.kind != "np_thru_hole" and (p.ref, i) in self.pad_cu]
        if len(shapes) < 2:
            return None
        bb = [s.bbox() for s in shapes]
        box = [min(b[0] for b in bb), min(b[1] for b in bb), max(b[2] for b in bb), max(b[3] for b in bb)]
        p._pad_box = tuple(box)
        # where the body reaches well past the pads (a module's antenna end, a connector's housing), the body
        # outline is the limit on that side, not the last pad
        cy = p.courtyard()
        for i, sign in ((0, -1), (1, -1), (2, 1), (3, 1)):
            if (cy[i] - box[i]) * sign > self.BODY_OVERHANG or p.category == "module":
                box[i] = cy[i]                  # a module's whole can is body, right to its outline
        return tuple(box)

    def stamp_bodies(self):
        """A PCB designer does not run a top-layer track (or put a via) under a part: between a resistor's pads,
        under a switch or a module. It passes clearance checks but invites solder bridges, is hard to inspect and
        rework, and puts copper under metal bodies. Every free top-layer cell inside a part's pad box is blocked;
        cells next to a pad keep that pad's net, so each pad is still reached from outside. The bottom layer
        (under an SMD part) stays allowed."""
        li = self.LAYERS.index("F.Cu")
        self.body_zones = []                    # (box, nets allowed under it): for later copper too
        # with a ground plane, GND under a chip joins the plane (its tracks mostly become vias); other nets may not
        gnd = next((v for k, v in self.net_ids.items() if is_ground_net(k)), None) \
            if self.rules.ground_plane and pcb_pour.HAVE_SHAPELY else None
        for p in self.parts.values():
            box = self.body_box(p)
            if box is None:
                continue
            win = self._window(box, 0)
            if win[0] >= win[1] or win[2] >= win[3]:
                continue
            X, Y = self.GX[win[0]:win[1], win[2]:win[3]], self.GY[win[0]:win[1], win[2]:win[3]]
            inside = (X > box[0]) & (X < box[2]) & (Y > box[1]) & (Y < box[3])
            # a pad in the middle of the part (the exposed ground pad of a module or QFN) must still be reachable:
            # its own net may pass under the body, every other net may not
            inner = set()
            for i, pad in enumerate(p.fp.pads):
                cu = self.pad_cu.get((p.ref, i))
                if cu is None or pad.kind == "np_thru_hole" or not cu.net:
                    continue
                b, pb = cu.shape.bbox(), p._pad_box      # "in the middle" = inside the ring of pins
                if b[0] > pb[0] + 0.01 and b[1] > pb[1] + 0.01 and b[2] < pb[2] - 0.01 and b[3] < pb[3] - 0.01:
                    inner.add(cu.net)
            fill = inner.pop() if len(inner) == 1 else (gnd if not inner and gnd else -1)
            self.body_zones.append((box, {fill, gnd} - {None, -1}, p.ref))
            for grid in (self.tgrid[li], self.vgrid[li]):
                sub = grid[win[0]:win[1], win[2]:win[3]]
                sub[inside & (sub == 0)] = fill

    def reset(self):
        R = self.rules
        self.tgrid = np.zeros((2, self.ny, self.nx), dtype=np.int32)
        self.vgrid = np.zeros((2, self.ny, self.nx), dtype=np.int32)
        # board edge keep-out
        for grid, r in ((self.tgrid, R.edge_clearance + R.track / 2), (self.vgrid, R.edge_clearance + R.via_size / 2)):
            edge = np.minimum.reduce([self.GX - self.x0, self.x1 - self.GX, self.GY - self.y0, self.y1 - self.GY])
            grid[:, edge < r] = -1
        self.index = CopperIndex()
        self.pad_cu = {}       # (ref, pad index) -> Copper
        for p in self.parts.values():
            for i, pad in enumerate(p.fp.pads):
                if pad.kind == "np_thru_hole":
                    cu = Copper(p.hole_shape(pad), 0, (), "hole", p.ref)
                else:
                    cu = Copper(p.pad_shape(pad), self.net_ids.get(p.pad_net.get(i), 0), pad.layers, "pad", p.ref,
                                (p, i))
                self.index.add(cu)
                self.stamp(cu)
                self.pad_cu[(p.ref, i)] = cu
        self.stamp_escapes()
        for p in self.parts.values():           # keep-out areas (antenna): no copper on any layer
            for k in p.keepout_boxes():
                cu = Copper(Rect((k[0] + k[2]) / 2, (k[1] + k[3]) / 2, (k[2] - k[0]) / 2, (k[3] - k[1]) / 2), 0, (),
                            "hole", p.ref)
                self.index.add(cu)
                self.stamp(cu)
        if R.body_keepout:
            self.stamp_bodies()
        for hx, hy, hr in self.holes:
            cu = Copper(Circle(hx, hy, hr + (1.2 if hr > 1.3 else 0.8)), 0, (), "hole")  # room for the screw head
            self.index.add(cu)
            self.stamp(cu)
        self.tracks, self.vias = [], []
        # no vias inside SMD pads (solder would wick down the hole)
        self.no_via = np.zeros((self.ny, self.nx), dtype=bool)
        for cu in self.index.items:
            if cu.kind == "pad" and len(cu.layers) == 1:
                win = self._window(cu.shape.bbox(), self.rules.via_size / 2)
                self.no_via[win[0]:win[1], win[2]:win[3]] |= self._dist(cu.shape, win) < self.rules.via_size / 2 + 0.05
        if self.rules.top_only or self.rules.layers == 1:     # every track on top, no routing vias
            self.tgrid[1][:] = -1
            self.no_via[:] = True
        self.static_t, self.static_v = self.tgrid.copy(), self.vgrid.copy()
        self.static_index = self.index
        self.index = CopperIndex()
        for cu in self.static_index.items:
            self.index.add(cu)

    def rebuild(self):
        """Grids + index from the static copper (pads, holes, edge) plus the current tracks and vias."""
        self.tgrid, self.vgrid = self.static_t.copy(), self.static_v.copy()
        self.index = CopperIndex()
        for cu in self.static_index.items:
            self.index.add(cu)
        for item in self.tracks + self.vias:
            self.index.add(item["cu"])
            self.stamp(item["cu"])

    def remove_nets(self, names):
        ids = {self.net_ids[n] for n in names}
        self.tracks = [t for t in self.tracks if t["net"] not in ids]
        self.vias = [v for v in self.vias if v["net"] not in ids]
        self.rebuild()

    def blockers(self, name, deadline):
        """Nets whose copper stands in the way of `name`: route it on an empty board (pads only), preferring free
        cells, and report the nets the path runs through."""
        net = self.net_ids[name]
        pads = [(p, i) for p in self.parts.values() for i, n in p.pad_net.items() if n == name]
        stat = [((self.static_t[li] == 0) | (self.static_t[li] == net)).ravel().tobytes() for li in (0, 1)]
        busy = [((self.tgrid[li] != 0) & (self.tgrid[li] != net)).ravel().tobytes() for li in (0, 1)]
        via_ok = (((self.static_v[0] == 0) | (self.static_v[0] == net)) &
                  ((self.static_v[1] == 0) | (self.static_v[1] == net)) & ~self.no_via).ravel().tobytes()
        victims, tree_cells = set(), {}
        tails = dict(self.attach(*pads[0], net, self.static_index, self.static_t))
        names = {v: k for k, v in self.net_ids.items()}
        for target in pads[1:]:
            if _clock() > deadline:
                break
            goals = self.attach(*target, net, self.static_index, self.static_t)
            sources = {k: _len(t) / self.rules.grid for k, t in tails.items()}
            sources.update({k: 0.0 for k in tree_cells})
            sh = self.pad_cu[(target[0].ref, target[1])].shape
            tx, ty = sh.bbox()[0] / 2 + sh.bbox()[2] / 2, sh.bbox()[1] / 2 + sh.bbox()[3] / 2
            path = self.astar(sources, goals, net, stat, via_ok, tx, ty, penalty=busy) if goals and sources else None
            if not path:
                continue
            for li, c in path:
                tree_cells[(li, c)] = 0.0
                if busy[li][c]:
                    x, y = self.xy(c)
                    probe = Circle(x, y, self.rules.track / 2)
                    for cu in self.index.near(probe.bbox(), self.rules.clearance + 0.1):
                        if cu.kind in ("track", "via") and cu.net != net and self.LAYERS[li] in cu.layers and \
                                distance(probe, cu.shape) < self.rules.clearance + 0.05:
                            victims.add(names[cu.net])
            tails.update(goals)
        return victims

    # ---- pad entry
    def breakouts(self, part, i):
        """Escape points for a narrow (fine-pitch) pad: just past its outer tip and just past its inner tip, on
        its axis, so a track can leave between the neighbouring pins. [None] for pads big enough to enter
        from any side."""
        sh = self.pad_cu[(part.ref, i)].shape
        if not isinstance(sh, Rect) or min(sh.hw, sh.hh) * 2 >= 0.6:
            return [None]
        bx0, by0, bx1, by1 = part.courtyard()
        mx, my = (bx0 + bx1) / 2, (by0 + by1) / 2
        off = self.rules.clearance + self.rules.track / 2 + 0.05
        if sh.hw >= sh.hh:   # long axis horizontal
            d = 1 if sh.cx >= mx else -1
            return [(sh.cx + d * (sh.hw + off), sh.cy), (sh.cx - d * (sh.hw + off), sh.cy)]
        d = 1 if sh.cy >= my else -1
        return [(sh.cx, sh.cy + d * (sh.hh + off)), (sh.cx, sh.cy - d * (sh.hh + off))]

    def attach(self, part, i, net, index=None, grid=None):
        """{(layer index, cell): [points from the cell to the pad centre]} for cells a track can start from."""
        index = index or self.index
        grid = self.tgrid if grid is None else grid
        cu = self.pad_cu[(part.ref, i)]
        sh = cu.shape
        centre = (sh.cx, sh.cy) if not isinstance(sh, Capsule) else ((sh.x1 + sh.x2) / 2, (sh.y1 + sh.y2) / 2)
        w = self.rules.track / 2
        clr = self.rules.clearance
        out = {}
        for L in cu.layers:
            li = self.LAYERS.index(L)
            for B in self.breakouts(part, i):
                via_pts = [centre]
                if B is not None:
                    if not index.clear(Capsule(*centre, *B, w), net, (L,), clr):
                        continue
                    via_pts = [B, centre]
                hx, hy = via_pts[0]
                reach = 0.9
                anchor = Circle(hx, hy, 0.0) if B is not None else sh
                win = self._window(anchor.bbox(), reach)
                d = self._dist(anchor, win)
                rows, cols = np.nonzero(d <= reach)
                for r, c in zip((rows + win[0]).tolist(), (cols + win[2]).tolist()):
                    v = grid[li, r, c]
                    if v != 0 and v != net:
                        continue
                    k = (li, r * self.nx + c)
                    px, py = float(self.GX[r, c]), float(self.GY[r, c])
                    tail = [(px, py)] + via_pts
                    if k in out and _len(out[k]) <= _len(tail):
                        continue
                    if index.clear(Capsule(px, py, hx, hy, w), net, (L,), clr):
                        out[k] = tail
        return out

    # ---- A*
    def astar(self, sources, goals, net, passable, via_ok, tx, ty, budget=250000, penalty=None):
        nx, N = self.nx, self.N
        g = self.rules.grid
        VIA = TUNE["via_mm"] / g          # a via costs like this many mm of track (2 by default)
        DIAG, WRONG, RIP = TUNE["diag"], TUNE["wrong_dir"], TUNE["ripup_penalty"]
        bottom = max(1.0, self.rules.bottom_cost)   # every bottom-layer track cuts the ground plane under it
        if bottom > 1.0 and net in self.supply_ids:
            bottom *= max(1.0, TUNE["supply_bottom"])
        INF = float("inf")
        dist = {}
        prev = {}
        heap = []
        tcx, tcy = (tx - self.x0) / g, (ty - self.y0) / g
        S2 = math.sqrt(2)

        def h(c):
            dx, dy = abs(c % nx - tcx), abs(c // nx - tcy)
            return (max(dx, dy) + (S2 - 1) * min(dx, dy)) * 1.001

        for (li, c), cost in sources.items():
            k = li * N + c
            if cost < dist.get(k, INF):
                dist[k] = cost
                prev[k] = None
                heapq.heappush(heap, (cost + h(c), cost, k))
        moves = ((1, 0, 1.0), (-1, 0, 1.0), (0, 1, 1.0), (0, -1, 1.0),
                 (1, 1, S2), (1, -1, S2), (-1, 1, S2), (-1, -1, S2))
        pref = (0, 1)   # F.Cu prefers horizontal, B.Cu vertical
        expanded = 0
        while heap:
            f, d, k = heapq.heappop(heap)
            if d > dist.get(k, INF):
                continue
            li, c = divmod(k, N)
            if (li, c) in goals:
                path = []
                while k is not None:
                    path.append(divmod(k, N))
                    k = prev[k]
                return path[::-1]
            expanded += 1
            if expanded > budget:
                return None
            cx, cy = c % nx, c // nx
            ok = passable[li]
            for dx, dy, step in moves:
                x2, y2 = cx + dx, cy + dy
                if not (0 <= x2 < nx and 0 <= y2 < self.ny):
                    continue
                c2 = y2 * nx + x2
                if not ok[c2]:
                    continue
                if dx and dy and not (ok[cy * nx + x2] and ok[y2 * nx + cx]):
                    continue
                if dx and dy:
                    step *= DIAG
                elif (dy != 0) != (pref[li] == 1):
                    step *= WRONG
                if li == 1:
                    step *= bottom
                if penalty is not None and penalty[li][c2]:
                    step += RIP
                k2 = li * N + c2
                nd = d + step
                if nd < dist.get(k2, INF):
                    dist[k2] = nd
                    prev[k2] = k
                    heapq.heappush(heap, (nd + h(c2), nd, k2))
            if via_ok[c]:
                k2 = (1 - li) * N + c
                nd = d + VIA
                if nd < dist.get(k2, INF):
                    dist[k2] = nd
                    prev[k2] = k
                    heapq.heappush(heap, (nd + h(c), nd, k2))
        return None

    # ---- copper bookkeeping
    def add_track(self, pts, layer, net, conn):
        w = self.rules.track
        for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
            if abs(x1 - x2) < 1e-9 and abs(y1 - y2) < 1e-9:
                continue
            t = {"start": (x1, y1), "end": (x2, y2), "width": w, "layer": layer, "net": net, "conn": conn}
            cu = self.index.add(Copper(Capsule(x1, y1, x2, y2, w / 2), net, (layer,), "track", item=t))
            t["cu"] = cu
            self.tracks.append(t)
            self.stamp(cu)

    def add_via(self, x, y, net, conn):
        v = {"at": (x, y), "net": net, "conn": conn}
        cu = self.index.add(Copper(Circle(x, y, self.rules.via_size / 2), net, self.LAYERS, "via", item=v))
        v["cu"] = cu
        self.vias.append(v)
        self.stamp(cu)

    def commit(self, path, start_tail, end_tail, net, conn):
        """path: [(layer index, cell)]; tails: point lists from the end cells to pad centres."""
        runs, cur = [], [path[0]]
        for a, b in zip(path, path[1:]):
            if a[0] != b[0]:
                runs.append(cur)
                cur = [b]
            else:
                cur.append(b)
        runs.append(cur)
        for ri, run in enumerate(runs):
            pts = [self.xy(c) for _, c in run]
            if ri == 0 and start_tail:
                pts = list(reversed(start_tail[1:])) + pts
            if ri == len(runs) - 1 and end_tail:
                pts = pts + end_tail[1:]
            self.add_track(simplify(pts), self.LAYERS[run[0][0]], net, conn)
            if ri < len(runs) - 1:
                self.add_via(*self.xy(run[-1][1]), net, conn)

    # ---- one net
    def route_net(self, name, deadline):
        net = self.net_ids[name]
        pads = [(p, i) for p in self.parts.values() for i, n in p.pad_net.items() if n == name]
        if len(pads) < 2:
            return 0, 0
        passable = [((self.tgrid[li] == 0) | (self.tgrid[li] == net)).ravel().tobytes() for li in (0, 1)]
        via_ok = (((self.vgrid[0] == 0) | (self.vgrid[0] == net)) &
                  ((self.vgrid[1] == 0) | (self.vgrid[1] == net)) & ~self.no_via).ravel().tobytes()

        def centre(p, i):
            sh = self.pad_cu[(p.ref, i)].shape
            return (sh.cx, sh.cy) if not isinstance(sh, Capsule) else ((sh.x1 + sh.x2) / 2, (sh.y1 + sh.y2) / 2)

        # connect in nearest-first order (Prim)
        # start from the pad with the most room to leave (a crowded pin might have no way out)
        reach = {(p.ref, i): self.attach(p, i, net) for p, i in pads}
        seed = max(pads, key=lambda pi: (len(reach[(pi[0].ref, pi[1])]) > 0, pi[0].kind == "ic",
                                         len(reach[(pi[0].ref, pi[1])])))
        tree = [seed]
        rest = [pi for pi in pads if pi is not seed]
        tree_cells = {}                     # (li, cell) -> cost 0 (cells on this net's tracks)
        tails = dict(reach[(seed[0].ref, seed[1])])  # (li, cell) -> tail to a connected pad
        routed = failed = 0
        while rest:
            if _clock() > deadline:
                failed += len(rest)
                break
            tp = [centre(*t) for t in tree]
            rest.sort(key=lambda pi: min(math.hypot(centre(*pi)[0] - x, centre(*pi)[1] - y) for x, y in tp))
            target = rest.pop(0)
            goals = self.attach(*target, net)
            # same-layer pads that physically overlap a connected pad of this net need no track
            sources = {k: _len(t) / self.rules.grid for k, t in tails.items()}
            sources.update({k: 0.0 for k in tree_cells})
            if not goals or not sources:
                failed += 1
                continue
            tx, ty = centre(*target)
            path = self.astar(sources, goals, net, passable, via_ok, tx, ty)
            if path is None:
                failed += 1
                continue
            start_tail = tails.get(path[0]) if path[0] not in tree_cells else None
            end_tail = goals[path[-1]]
            self.commit(path, start_tail, end_tail, net, (name, routed))
            for k in path:
                tree_cells[k] = 0.0
            for k, tail in goals.items():
                tails[k] = tail
            tree.append(target)
            routed += 1
        return routed, failed

    def route(self, order, deadline):
        failed = {}
        for name in order:
            r, f = self.route_net(name, deadline)
            if f:
                failed[name] = f
        return failed


RIPUP_PATIENCE = 12      # rip-up passes without a better result before giving up on this order
RESTART_PATIENCE = 2     # fresh orders without a better result before giving up altogether


def _route_with_ripup(router, order, nets, span, deadline, soft=()):
    """Route every net, then rip up and reroute around failures. Returns ((score, tracks, vias, failed), passes)."""
    # soft nets (GND with a plane coming) may stay unfinished: the plane joins them, and its check decides
    failed = {n: f for n, f in router.route(order, deadline).items() if n not in soft}
    best = (sum(failed.values()), list(router.tracks), list(router.vias), dict(failed))
    rips, passes, last_gain = {}, 1, 1
    while failed and _clock() < deadline - 1:
        name = min(failed, key=lambda n: (rips.get(n, 0), -failed[n]))
        if rips.get(name, 0) >= 5 or passes > 60 or passes - last_gain >= RIPUP_PATIENCE:
            break                       # no progress for a while: more rip-up will not help
        rips[name] = rips.get(name, 0) + 1
        victims = sorted(router.blockers(name, deadline) - {name}, key=lambda n: (is_supply(n), span(n)))
        router.remove_nets([name, *victims])
        passes += 1
        for n in [name, *victims]:
            failed.pop(n, None)
            _, f = router.route_net(n, deadline)
            if f and n not in soft:
                failed[n] = f
        score = sum(failed.values())
        if score < best[0]:
            best = (score, list(router.tracks), list(router.vias), dict(failed))
            last_gain = passes
        elif score > best[0] + 3:  # wandered off: go back to the best board so far
            router.tracks, router.vias = list(best[1]), list(best[2])
            router.rebuild()
            failed = {n: f for n, f in _failures(router, nets).items() if n not in soft}
    return best, passes


def _failures(router, nets):
    groups = connectivity(router)
    return {n: len(g) - 1 for n, g in groups.items() if n in nets and len(g) > 1}


def _len(pts):
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))


def simplify(pts):
    out = []
    for p in pts:
        p = (round(p[0], 4), round(p[1], 4))
        if out and abs(out[-1][0] - p[0]) < 1e-6 and abs(out[-1][1] - p[1]) < 1e-6:
            continue
        while len(out) >= 2:
            (ax, ay), (bx, by) = out[-2], out[-1]
            if abs((bx - ax) * (p[1] - ay) - (by - ay) * (p[0] - ax)) < 1e-6 and \
                    (bx - ax) * (p[0] - bx) + (by - ay) * (p[1] - by) >= -1e-9:
                out.pop()
            else:
                break
        out.append(p)
    return out


# ================================================================== connectivity + DRC
def connectivity(router):
    """Per net: groups of pads joined by copper. Returns {net name: [[(ref, pad idx), ...], ...]}"""
    by_net = {}
    for cu in router.index.items:
        if cu.net:
            by_net.setdefault(cu.net, []).append(cu)
    names = {v: k for k, v in router.net_ids.items()}
    out = {}
    for net, items in by_net.items():
        parent = list(range(len(items)))

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a
        pos = {id(c): i for i, c in enumerate(items)}
        for i, a in enumerate(items):
            for b in router.index.near(a.shape.bbox(), 0.01):
                j = pos.get(id(b))
                if j is None or j <= i or b.net != net:
                    continue
                if (set(a.layers) & set(b.layers)) and distance(a.shape, b.shape) <= 1e-4:
                    parent[find(i)] = find(j)
        groups = {}
        for i, c in enumerate(items):
            if c.kind == "pad":
                p, k = c.item
                groups.setdefault(find(i), []).append((p.ref, k))
        out[names[net]] = list(groups.values())
    return out


def drc(router, rules):
    """Exact clearance check of all copper; returns a list of violations."""
    issues = []
    seen = set()
    x0, y0, x1, y1 = router.board
    for a in router.index.items:
        if a.kind in ("track", "via"):
            bx = a.shape.bbox()
            if min(bx[0] - x0, bx[1] - y0, x1 - bx[2], y1 - bx[3]) < rules.edge_clearance - 1e-6:
                issues.append({"type": "edge_clearance", "items": [a]})
        for b in router.index.near(a.shape.bbox(), rules.clearance):
            if a is b or (id(b), id(a)) in seen:
                continue
            seen.add((id(a), id(b)))
            if a.kind == "pad" and b.kind == "pad" and a.owner == b.owner:
                continue                           # pad spacing inside one footprint is the library's business
            if a.kind == "hole" or b.kind == "hole":
                if a.kind == b.kind or (a.kind == "pad" and b.kind == "hole" and a.owner == b.owner) or \
                        (b.kind == "pad" and a.kind == "hole" and a.owner == b.owner):
                    continue
            elif a.net == b.net and a.net != 0:
                continue
            elif not set(a.layers) & set(b.layers):
                continue
            if distance(a.shape, b.shape) < rules.clearance - 1e-6:
                issues.append({"type": "clearance", "items": [a, b]})
    return issues


def widen_supplies(router, rules):
    """Make supply/ground tracks wider wherever exact clearance allows."""
    names = {v: k for k, v in router.net_ids.items()}
    widened = 0
    for t in router.tracks:
        if not is_supply(names[t["net"]]):
            continue
        for w in (rules.power_track, (rules.power_track + rules.track) / 2):
            if w <= t["width"]:
                break
            (xa, ya), (xb, yb) = t["start"], t["end"]
            shape = Capsule(xa, ya, xb, yb, w / 2)
            bx = shape.bbox()
            if min(bx[0] - router.board[0], bx[1] - router.board[1], router.board[2] - bx[2],
                   router.board[3] - bx[3]) < rules.edge_clearance:
                continue
            if router.index.clear(shape, t["net"], (t["layer"],), rules.clearance, ignore=t["cu"]):
                router.index.remove(t["cu"])
                t["cu"].shape = shape
                router.index.add(t["cu"])
                t["width"] = w
                widened += 1
                break
    return widened


def tracks_under_parts(res):
    """Top-layer tracks that run under a part's body (inside its box, off its pads), other than the nets the router
    allows there (a pad in the middle of the part; GND when it becomes a plane). Returns [(ref, net id)]."""
    router, parts, hits = res["router"], res["parts"], []
    zones = getattr(router, "body_zones", None)
    if zones is None:                               # the rule was given up: measure against the same boxes
        zones = [(router.body_box(p), set(), p.ref) for p in parts.values() if router.body_box(p)]
    for box, allowed, ref in zones:
        p = parts[ref]
        pads = [router.pad_cu[(ref, i)].shape for i, pad in enumerate(p.fp.pads)
                if pad.kind != "np_thru_hole" and (ref, i) in router.pad_cu]
        for t in router.tracks:
            if "F.Cu" not in t["cu"].layers or t["net"] in allowed:
                continue
            s = t["cu"].shape
            for k in range(21):
                x, y = s.x1 + (s.x2 - s.x1) * k / 20, s.y1 + (s.y2 - s.y1) * k / 20
                # under the body = inside the box (one router grid step in from its edge) and further from every
                # pad than the clearance plus a grid step; a track leaving its own pad may hug that pad
                if box[0] + .2 < x < box[2] - .2 and box[1] + .2 < y < box[3] - .2 and \
                        all(distance(Circle(x, y, 0.01), q) > 0.5 for q in pads):
                    hits.append((ref, t["net"]))
                    break
    return hits


# ================================================================== main entry
# decoupling-cap placement profiles, tried in order until a board routes completely
def routed_quality(lay):
    """A routed layout's quality (lower is better, for layouts equally complete): track length, plus bottom-layer
    track three times over (it cuts the ground plane), plus 2 mm per via."""
    tracks, vias = lay["best"][1], lay["best"][2]
    length = bottom = 0.0
    for t in tracks:
        (xa, ya), (xb, yb) = t["start"], t["end"]
        L = math.hypot(xb - xa, yb - ya)
        length += L
        if t["layer"] == "B.Cu":
            bottom += L
    return round(length + 3.0 * bottom + 2.0 * len(vias), 3)


def placement_score(parts, bounds):
    """Placement quality before routing (lower is better): board area plus 3 x the estimated wiring (half the
    perimeter of each net's pin box; supplies half weight, ground none: it becomes a plane)."""
    area = (bounds["left"] + bounds["right"]) * (bounds["top"] + bounds["bottom"])
    nets = {}
    for p in parts.values():
        if not p.placed:
            continue
        for i, n in p.pad_net.items():
            b = p.pad_shape(p.fp.pads[i]).bbox()
            nets.setdefault(n, []).append(((b[0] + b[2]) / 2, (b[1] + b[3]) / 2))
    wire = 0.0
    for n, pts in nets.items():
        if len(pts) < 2 or is_ground_net(n):
            continue
        xs, ys = [q[0] for q in pts], [q[1] for q in pts]
        wire += (0.5 if is_supply(n) else 1.0) * ((max(xs) - min(xs)) + (max(ys) - min(ys)))
    return area + 3.0 * wire


PLACEMENT_PROFILES = (
    {"decap": "tight", "TIGHT_DECAP": 0.05, "BLOCK_W": 2.0, "CORRIDOR": 2.0},   # rail pad right at the pin
    {"decap": "tight", "TIGHT_DECAP": 0.45, "BLOCK_W": 4.0, "CORRIDOR": 3.0},   # a track channel around each cap
    {"decap": "ring"},                                                          # outside the IC fan-out ring
)


def _place_and_route(parts, nets, rules, profile, deadline, skip=(), pick=0):
    """Place with one profile, draw the outline and holes, route. Returns the layout (positions, router...).
    pick: 0 routes the better-scoring of the placement variants, 1 the other one."""
    # placement is cheap next to routing: place with the regulators among the ICs and after the connectors, keep
    # the placement with the smaller board and shorter estimated wiring, route only that one
    tried, failure = [], None
    options = (False, True) if any(is_regulator(p) for p in parts.values() if p.kind == "ic") else (False,)
    for power_after in options:
        for p in parts.values():
            p.placed, p.edge, p.x, p.y, p.rot = False, None, 0.0, 0.0, 0
        placer = Placer(parts, rules)
        for k, v in profile.items():
            setattr(placer, k, v)
        placer.power_after = power_after
        try:
            placer.run()
        except PCBError as e:
            failure = e
            continue
        bounds = placer.outline()
        holes, bounds = placer.mounting_holes(bounds)
        tried.append((placement_score(parts, bounds), power_after, placer, holes, bounds,
                      {r: (p.x, p.y, p.rot, p.edge, p.placed) for r, p in parts.items()}))
    if not tried:
        raise failure
    tried.sort(key=lambda t: t[0])
    _, power_after, placer, holes, bounds, pos = tried[min(pick, len(tried) - 1)]
    for r, (x, y, rot, edge, placed) in pos.items():
        parts[r].x, parts[r].y, parts[r].rot, parts[r].edge, parts[r].placed = x, y, rot, edge, placed
    bx0, by0, bx1, by1 = -bounds["left"], -bounds["top"], bounds["right"], bounds["bottom"]
    ox, oy = 100.0 - bx0, 100.0 - by0
    for p in parts.values():
        p.x, p.y = round(p.x + ox, 4), round(p.y + oy, 4)
    holes = [(round(hx + ox, 4), round(hy + oy, 4), r) for hx, hy, r in holes]
    board = (100.0, 100.0, round(bx1 + ox, 4), round(by1 + oy, 4))

    # routing: several orders, keep the best
    router = Router(parts, nets, board, rules, holes)
    rng = random.Random(rules.seed)

    def span(n):
        pts = [router_pad_xy(parts, r, k) for r, k in _pads_of(parts, n)]
        if len(pts) < 2:
            return 0
        return (max(x for x, _ in pts) - min(x for x, _ in pts)) + (max(y for _, y in pts) - min(y for _, y in pts))
    signal = sorted([n for n in nets if not is_supply(n)], key=span)
    supply = sorted([n for n in nets if is_supply(n)], key=lambda n: (is_ground_net(n), span(n)))
    signal = [n for n in signal if is_fast_net(n)] + [n for n in signal if not is_fast_net(n)]   # fast nets first
    order = [n for n in signal + supply if n not in skip]     # skipped nets (GND with a plane) are not routed
    router.reset()
    best, attempts, stale = None, 0, 0
    while True:
        soft = _soft_nets(nets, rules)
        result, n = _route_with_ripup(router, order, nets, span, deadline, soft)
        attempts += n
        if best is None or result[0] < best[0]:
            best, stale = result, 0
        else:
            stale += 1
        if best[0] == 0 or _clock() > deadline - 3 or stale >= RESTART_PATIENCE:
            break
        # start over with the stubborn nets first and the rest shuffled
        failed = set(result[3])
        rest = [x for x in order if x not in failed]
        rng.shuffle(rest)
        order = [x for x in order if x in failed] + rest
        router.tracks, router.vias = [], []
        router.rebuild()
    # GND links the router left open: one short, dedicated rip-up pass (a crowded ground pin may need its neighbours
    # moved); whatever stays open is left to the plane, whose connectivity check has the last word
    soft = _soft_nets(nets, rules)
    if soft and best is not None:
        router.tracks, router.vias = list(best[1]), list(best[2])
        router.rebuild()
        before = _failures(router, nets)
        open_soft = [n for n in before if n in soft]
        if open_soft:
            router.remove_nets(open_soft)
            extra, n2 = _route_with_ripup(router, open_soft, nets, span, _clock() + 4.0)
            attempts += n2
            hard_after = sum(f for k, f in extra[3].items() if k not in soft)
            if extra[0] < sum(before.values()) and hard_after <= best[0]:
                best = (hard_after, extra[1], extra[2], {k: f for k, f in extra[3].items() if k not in soft})
    return {"pos": {p.ref: (p.x, p.y, p.rot, p.edge) for p in parts.values()}, "router": router, "board": board,
            "holes": holes, "best": best, "attempts": attempts}


def _soft_nets(nets, rules):
    """Nets the router may leave unfinished: GND, when every track is on top and the whole bottom becomes the
    ground plane (each GND pad then gets its own via). Elsewhere GND is fought for like any net."""
    if rules.top_only and rules.ground_plane and pcb_pour.HAVE_SHAPELY:
        return {x for x in nets if is_ground_net(x)}
    return set()


def _layout(parts, nets, rules, t0, skip=()):
    """Placement + routing with each placement profile until one routes completely; the best layout."""
    # placement + routing; when the board does not route completely, place again with more room around the
    # decoupling caps (then the classic ring placement) and keep the best result: completeness comes first
    best_layout = None
    for k, profile in enumerate(PLACEMENT_PROFILES):
        for p in parts.values():
            p.x = p.y = 0.0
            p.rot, p.placed, p.edge = 0, False, None
        now = _clock()
        if k and t0 + 2 * rules.route_time_s - now < min(5.0, rules.route_time_s / 2):
            break                        # no time left for another placement
        end = min(now + rules.route_time_s, t0 + 2 * rules.route_time_s)
        # relaxing only helps where the preferences apply: bottom-layer cost needs a routable bottom layer,
        # the extra spacing needs fast nets
        strict = (rules.bottom_cost > 1.0 and not rules.top_only and rules.layers != 1) or \
            (rules.fast_spacing > 0 and any(is_fast_net(n) for n in nets))
        # signal-integrity rules (bottom layer costly, fast nets spaced) first, with half the time; a dense board
        # that cannot route completely that way is routed again without them: a connected board comes first
        # relax in steps, completeness first but giving up as little as possible: the signal-integrity preferences
        # go first (parts stay clear of tracks), the no-tracks-under-parts rule only as the last resort
        # a second placement variant (regulators placed after the connectors, or among the ICs) is tried before any
        # rule is relaxed: a different placement costs nothing in quality
        steps = [(rules, 0)]
        if any(is_regulator(p) for p in parts.values() if p.kind == "ic"):
            steps.append((rules, 1))
        si = replace(rules, bottom_cost=1.0, fast_spacing=0.0) if strict else rules
        if strict:
            steps.append((si, None))            # None: the placement variant that came closest so far
        if rules.body_keepout and rules.body_relax:
            steps.append((replace(si, body_keepout=False), None))
        share = (end - now) / len(steps)
        tries = [(r_, pk, now + share * (i + 1)) for i, (r_, pk) in enumerate(steps)]
        closest = None                          # (missing, quality, pick) of the strict placement variants
        for r_, pk, dl in tries:
            for p in parts.values():
                p.x = p.y = 0.0
                p.rot, p.placed, p.edge = 0, False, None
            use = pk if pk is not None else (closest[2] if closest else 0)
            lay = _place_and_route(parts, nets, r_, profile, dl, skip, pick=use)
            if pk is not None:
                c = (lay["best"][0], routed_quality(lay), pk)
                closest = c if closest is None or c < closest else closest
            lay["profile"], lay["relaxed"] = k, r_ is not rules
            lay["body_keepout"] = r_.body_keepout
            if best_layout is None or (lay["best"][0], routed_quality(lay)) < \
                    (best_layout["best"][0], routed_quality(best_layout)):
                best_layout = lay
            # the two placement variants are both routed and the better finished board kept: a placement
            # score cannot see how crowded the routing gets
            if lay["best"][0] == 0 and not (pk == 0 and (r_, 1) in steps):
                break
        if best_layout["best"][0] == 0:
            break
    for p in parts.values():
        p.x, p.y, p.rot, p.edge = best_layout["pos"][p.ref]
        p.placed = True
    router, best = best_layout["router"], best_layout["best"]
    router.tracks, router.vias = list(best[1]), list(best[2])
    router.rebuild()
    return best_layout


def _pour_layers(rules):
    return ("F.Cu",) if rules.layers == 1 else ("F.Cu", "B.Cu")


def _all_planes(pour, net):
    """Plane pieces of `net` on every layer (outer pour + inner planes), for connectivity."""
    if pour is None:
        return None
    out = dict(pour.layers)
    for L, (n, polys) in (getattr(pour, "inner", None) or {}).items():
        if n == net:
            out[L] = polys
    return out


def _missing_links(parts, nets, router, gnd):
    """Connections still missing on a finished router, counting GND/power joined through their planes."""
    groups = connectivity(router)
    pour = getattr(router, "pour", None)
    if gnd and pour is not None:
        groups[gnd] = plane_groups(router, pour, router.net_ids[gnd], polygons=_all_planes(pour, gnd))
    pp = getattr(router, "power_plane", None)
    if pp and pour is not None and (pour.inner or {}).get("In2.Cu"):
        groups[pp] = plane_groups(router, None, router.net_ids[pp], polygons={"In2.Cu": pour.inner["In2.Cu"][1]})
    return sum(max(len(groups.get(n, [])) - 1, 0) for n in nets)


def power_plane_net(router, parts, gnd):
    """The supply with the most pads (the main rail): it gets the 4-layer board's second inner plane."""
    counts = {}
    for p in parts.values():
        for n in p.pad_net.values():
            if n and n != gnd and is_supply(n) and not is_ground_net(n):
                counts[n] = counts.get(n, 0) + 1
    return max(counts, key=counts.get) if counts else None


def _finish(parts, nets, rules, lay, gnd, plane_mode, notes):
    """The ground, then widen supplies and clean up. With plane_mode: a via from every SMD GND pad into the plane,
    a short track for pins the plane cannot reach, and a check that the plane joins every GND pad (None when it
    does not: the caller then routes GND as tracks). Ground goes first: widened supply tracks next to a ground pin
    (VDD/VSS pairs on MCUs) would otherwise take its only way out."""
    router, board, holes = lay["router"], lay["board"], lay["holes"]
    attempts = lay["attempts"]
    gnd_vias, saved = 0, None
    if plane_mode:
        # GND was routed like any net (rip-up made room at crowded pins); now the plane takes over: drop those
        # tracks, give every SMD GND pad its own via, and put original tracks back only where the plane cannot
        # reach a pad, or all of them if that is still not enough
        gid = router.net_ids[gnd]
        saved = take_ground_tracks(router, gid)
        if rules.layers != 1:                   # single-sided: no vias, the top pour has to reach the pads
            gnd_vias, _ = add_ground_vias(router, parts, rules, gid)
        trial = compute_pour(router, parts, board, holes, rules, gnd, stitch=False, layers=_pour_layers(rules))
        groups = plane_groups(router, trial, gid) if trial is not None else [[0], [1]]
        if len(groups) > 1 and trial is not None:
            restore_chains(router, gid, saved, groups)
            groups = plane_groups(router, compute_pour(router, parts, board, holes, rules, gnd, stitch=False,
                                                       layers=_pour_layers(rules)), gid)
        if len(groups) > 1:
            restore_all(router, saved)
            plane_mode = False
            notes.append("GND kept as routed tracks (under the plane): the plane alone could not reach every GND pad.")
    router.power_plane = None
    if rules.layers == 4:                       # inner layer 2: the main supply as a plane, pads via down to it
        pwr = power_plane_net(router, parts, gnd)
        if pwr:
            pid = router.net_ids[pwr]
            psaved = take_ground_tracks(router, pid)
            add_ground_vias(router, parts, rules, pid)
            plane = inner_plane(router, board, holes, rules, pwr, "In2.Cu")
            pg = plane_groups(router, None, pid, polygons={"In2.Cu": plane}) if plane else [[0], [1]]
            if len(pg) > 1 and plane:
                restore_chains(router, pid, psaved, pg)
                plane = inner_plane(router, board, holes, rules, pwr, "In2.Cu")
                pg = plane_groups(router, None, pid, polygons={"In2.Cu": plane}) if plane else [[0], [1]]
            if len(pg) > 1:
                restore_all(router, psaved)
            router.power_plane = pwr
    widened = widen_supplies(router, rules)
    # safety net: remove anything the exact check does not accept
    removed = 0
    for issue in drc(router, rules):
        for cu in issue["items"]:
            if cu.kind in ("track", "via") and cu in router.index.items:
                router.index.remove(cu)
                (router.tracks if cu.kind == "track" else router.vias).remove(cu.item)
                removed += 1
    router.cleanup = clean_tracks(router)        # duplicates, doubled-back tracks, stubs, loops, acute corners
    leftovers = drc(router, rules)
    router.pour = None
    if gnd and rules.ground_plane:
        pour = compute_pour(router, parts, board, holes, rules, gnd, stitch=rules.layers != 1,
                            layers=_pour_layers(rules))
        if pour is not None and rules.layers == 4:      # the inner planes, filled around every other-net hole
            pour.inner = {"In1.Cu": (gnd, inner_plane(router, board, holes, rules, gnd, "In1.Cu"))}
            if router.power_plane:
                pour.inner["In2.Cu"] = (router.power_plane,
                                        inner_plane(router, board, holes, rules, router.power_plane, "In2.Cu"))
        problems = pour_violations(pour, router, rules)
        if pour is not None and problems:        # never ship a plane we cannot vouch for
            if plane_mode:
                return None
            for x, y in pour.stitch:
                v = next(v for v in router.vias if v["at"] == (x, y) and v["conn"] is None)
                router.index.remove(v["cu"])
                router.vias.remove(v)
            notes.append(f"Ground plane left unfilled: {len(problems)} clearance problem(s) in the computed fill; "
                         "press B in KiCad to fill it.")
            pour = None
        elif pour is None:
            if plane_mode:
                return None
            notes.append("Ground plane left unfilled (install shapely to fill it); press B in KiCad to fill it.")
        router.pour = pour
        if plane_mode and len(plane_groups(router, pour, router.net_ids[gnd], polygons=_all_planes(pour, gnd))) > 1:
            return None
        leftovers = drc(router, rules)
    return router, board, holes, removed, leftovers, widened, attempts, lay, gnd_vias, plane_mode


def generate_pcb(netlist, out_path, project="circuitproof", rules=None, fplib=None, explicit_footprints=None):
    """Returns a result dict (see bottom). Raises PCBError when nothing sensible can be made."""
    rules = rules or Rules()
    fplib = fplib or FootprintLibrary()
    t0 = time.monotonic()
    _clock_start()
    parts, notes = build_parts(netlist, fplib, explicit_footprints)
    if not parts:
        raise PCBError("The design has no parts to put on a board")
    nets = {n: c for n, c in netlist["nets"].items()
            if sum(1 for p in parts.values() for v in p.pad_net.values() if v == n) >= 1}

    gnd = next((n for n in nets if is_ground_net(n)), None)
    base_notes = list(notes)

    def attempt(r):
        """One complete layout with rules r: (result tuple, notes, layout, missing links, SI review)."""
        nts = list(base_notes)
        plane_mode = bool(gnd and r.ground_plane and pcb_pour.HAVE_SHAPELY)
        lay = _layout(parts, nets, r, _clock())
        if lay.get("relaxed") and lay.get("body_keepout", True):
            nts.append("Routed without the signal-integrity preferences (bottom-layer cost, extra spacing for "
                       "fast nets): the board could not be completed with them.")
        elif lay.get("relaxed"):
            nts.append("Some top-layer tracks pass under parts (between their pads): the board could not be "
                       "completed otherwise. Check them, or give the parts more room.")
        res = _finish(parts, nets, r, lay, gnd, plane_mode=plane_mode, notes=nts)
        if res is None:                 # the finished plane failed its checks: GND as routed tracks
            nts.append("GND kept as routed tracks: the computed plane failed its checks.")
            # start again from the board as routed: the plane attempt took the GND tracks out and added vias
            router = lay["router"]
            router.tracks, router.vias = list(lay["best"][1]), list(lay["best"][2])
            router.rebuild()
            res = _finish(parts, nets, r, lay, gnd, plane_mode=False, notes=nts)
        missing = _missing_links(parts, nets, res[0], gnd)
        return res, nts, lay, missing, si_review(res[0], gnd)

    # how many layers: the simplest board that routes completely and cleanly (a PCB designer's first question)
    if rules.layers in (1, 2, 4):
        chosen_rules = rules
        res, notes, lay, missing, si = attempt(rules)
        reason = {1: "single-sided, as requested", 2: "2 layers, as requested", 4: "4 layers, as requested"}[rules.layers]
        if rules.top_only and rules.layers == 2:
            reason = "every track on top, bottom left as an unbroken ground plane, as requested"
    else:
        tried = []
        budget_end = _clock() + 3 * rules.route_time_s      # the whole choice, all attempts together
        # the top-only board must be clean: tracks under parts are a worse trade than using the bottom layer
        ladder = [(replace(rules, layers=2, top_only=True, route_time_s=max(4.0, rules.route_time_s / 3),
                           body_relax=False),
                   "simple board: every track fits on the top layer, so the bottom is left as one unbroken ground "
                   "plane (the cheapest board, and the best return path for every signal)"),
                  (replace(rules, layers=2, top_only=False),
                   "2 layers: the tracks need both sides; the ground plane fills what is left"),
                  (replace(rules, layers=4, top_only=False),
                   "4 layers: signals on the outside, a solid ground plane (inner 1) and the main supply plane "
                   "(inner 2) inside, because 2 layers could not route it completely or cleanly")]
        for k, (r, why) in enumerate(ladder):
            if k and _clock() > budget_end:
                break                                  # out of time: keep the best board so far
            res, nts, lay, missing, si = attempt(r)
            tried.append((missing, k, r, why, res, nts, lay, si))
            fast_risk = bool(si.get("risks")) and bool(si.get("fast_nets"))
            if missing == 0 and (k == 0 or not fast_risk or k == len(ladder) - 1):
                break
        missing, k, chosen_rules, reason, res, notes, lay, si = min(tried, key=lambda t: (t[0], t[1]))
        for p in parts.values():                       # every attempt has its own router: restore its placement
            p.x, p.y, p.rot, p.edge = lay["pos"][p.ref]
            p.placed = True
        notes.append(f"Layers: {reason}.")
    rules = chosen_rules
    result = res
    router, board, holes, removed, leftovers, widened, attempts, best_layout, gnd_vias, plane_ok = result
    router.layer_reason = reason
    router.labels = place_labels(parts, board, holes, [v["at"] for v in router.vias], notes)
    groups = connectivity(router)
    if gnd and router.pour is not None:              # GND pads joined through the plane count as connected
        groups[gnd] = plane_groups(router, router.pour, router.net_ids[gnd], polygons=_all_planes(router.pour, gnd))
    pp = getattr(router, "power_plane", None)
    if pp and router.pour is not None and getattr(router.pour, "inner", {}).get("In2.Cu"):
        groups[pp] = plane_groups(router, None, router.net_ids[pp], polygons={"In2.Cu": router.pour.inner["In2.Cu"][1]})
    unrouted = []
    for name in nets:
        g = groups.get(name, [])
        if len(g) > 1:
            unrouted.append({"net": name, "islands": len(g), "missing_links": len(g) - 1,
                             "pads": [[f"{r}.{parts[r].fp.pads[k].num}" for r, k in grp] for grp in g]})
    total_links = sum(max(len([1 for p in parts.values() for v in p.pad_net.values() if v == n]) - 1, 0)
                      for n in nets)
    missing = sum(u["missing_links"] for u in unrouted)

    quality = {k: v for k, v in dfm_summary(audit_tracks(router)).items() if k != "fragment"}
    write_kicad_pcb(out_path, project, parts, router, board, holes, rules, fplib)
    svg = render_svg(parts, router, board, holes, groups)
    stats = {
        "board_mm": [round(board[2] - board[0], 2), round(board[3] - board[1], 2)],
        "layers": rules.layers or 2, "top_only": bool(rules.top_only), "layer_reason": reason,
        "power_plane": getattr(router, "power_plane", None),
        "components": len(parts), "nets": len(nets),
        "connections": total_links, "routed": total_links - missing, "unrouted": missing,
        "completion_pct": round(100.0 * (total_links - missing) / total_links, 1) if total_links else 100.0,
        "tracks": len(router.tracks), "vias": len(router.vias), "widened_supply_tracks": widened,
        "track_length_mm": round(sum(math.dist(t["start"], t["end"]) for t in router.tracks), 1),
        "drc_violations": len(leftovers), "removed_for_clearance": removed,
        "ground_plane": ({"net": router.pour.net, "filled": True, "stitching_vias": len(router.pour.stitch),
                          "pad_vias": gnd_vias, "gnd_as_tracks": not plane_ok,
                          "gnd_track_mm": round(sum(math.dist(t["start"], t["end"]) for t in router.tracks
                                                    if t["net"] == router.net_ids[gnd]), 1),
                          "area_mm2": router.pour.area_mm2} if router.pour else
                         {"net": gnd, "filled": False} if gnd else None),
        "signal_integrity": si_review(router, gnd),
        "track_quality": {"cleaned": getattr(router, "cleanup", {}), "remaining": quality},
        "fabrication": fab_check(router, parts, board, holes, rules.layers or 2, quality),
        "routing_passes": attempts, "seconds": round(time.monotonic() - t0, 1),
        "placement_profile": best_layout["profile"],
        "footprints": {"library": sum(p.fp.source == "library" for p in parts.values()),
                       "generated": sum(p.fp.source == "generated" for p in parts.values()),
                       "generic": sum(p.fp.source == "generic" for p in parts.values())},
    }
    placement = [{"ref": p.ref, "value": p.value, "footprint": p.fp.name, "footprint_source": p.fp.source,
                  "x": round(p.x, 3), "y": round(p.y, 3), "rotation": p.rot, "side": "top"}
                 for p in sorted(parts.values(), key=lambda p: _natural(p.ref))]
    return {"file": out_path, "stats": stats, "unrouted": unrouted, "notes": notes, "placement": placement,
            "svg": svg, "rules": rules.to_dict(), "parts": parts, "router": router, "board": board, "holes": holes}


def _pads_of(parts, net):
    return [(p.ref, i) for p in parts.values() for i, n in p.pad_net.items() if n == net]


def router_pad_xy(parts, ref, i):
    p = parts[ref]
    pad = p.fp.pads[i]
    return p.xform(pad.x, pad.y)


def _natural(ref):
    import re
    m = re.match(r"([A-Za-z_#]*)(\d*)", ref)
    return (m.group(1), int(m.group(2) or 0), ref)


# ================================================================== .kicad_pcb writer
def _q(s):
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _n(v):
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _u():
    return _q(uuid.uuid4())


LAYERS = """  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (32 "B.Adhes" user "B.Adhesive")
    (33 "F.Adhes" user "F.Adhesive")
    (34 "B.Paste" user)
    (35 "F.Paste" user)
    (36 "B.SilkS" user "B.Silkscreen")
    (37 "F.SilkS" user "F.Silkscreen")
    (38 "B.Mask" user)
    (39 "F.Mask" user)
    (40 "Dwgs.User" user "User.Drawings")
    (41 "Cmts.User" user "User.Comments")
    (42 "Eco1.User" user "User.Eco1")
    (43 "Eco2.User" user "User.Eco2")
    (44 "Edge.Cuts" user)
    (45 "Margin" user)
    (46 "B.CrtYd" user "B.Courtyard")
    (47 "F.CrtYd" user "F.Courtyard")
    (48 "B.Fab" user)
    (49 "F.Fab" user)
  )"""

_FONT = "(effects (font (size 1 1) (thickness 0.15)))"
_SMALL_FONT = "(effects (font (size 0.8 0.8) (thickness 0.12)))"


def _strip_ids(node):
    """Copy of a library S-expression without uuid/tstamp entries (KiCad assigns fresh ones)."""
    if not isinstance(node, list):
        return node
    return [_strip_ids(c) for c in node if not (isinstance(c, list) and c and c[0] in ("uuid", "tstamp"))]


def _to_local(p, bx, by):
    """Board point -> footprint-local coordinates (inverse of Part.xform)."""
    a = math.radians(p.rot)
    c, s = round(math.cos(a), 9), round(math.sin(a), 9)
    dx, dy = bx - p.x, by - p.y
    return dx * c - dy * s, dx * s + dy * c


def _on_silk(node):
    layer = next((c for c in node if isinstance(c, list) and c and c[0] == "layer"), None)
    return layer is not None and str(layer[1]) == "F.SilkS"


def _place_text(node, p, label):
    """Move a footprint text to the label placer's spot: upright, centred, at the chosen size."""
    lx, ly = _to_local(p, label.x, label.y)
    at = next((c for c in node if isinstance(c, list) and c and c[0] == "at"), None)
    if at is not None:
        at[1:] = [_n(lx), _n(ly), "0"]
    eff = next((c for c in node if isinstance(c, list) and c and c[0] == "effects"), None)
    if eff is not None:
        eff[1:] = [["font", ["size", _n(label.size), _n(label.size)], ["thickness", _n(label.thickness)]]]
    node[:] = [c for c in node if not (isinstance(c, list) and c and c[0] == "hide")]


def _set_angle(node, rot):
    at = next((c for c in node if isinstance(c, list) and c and c[0] == "at"), None)
    if at is not None and rot:
        a = (float(at[3]) if len(at) > 3 else 0.0) + rot
        at[3:] = [_n(a % 360)]


def _keepout_zones(p):
    """Footprint-level rule areas for the footprint's keep-outs: no tracks, vias, pads, pour or other footprints on
    any copper layer (KiCad exempts the parent footprint). Zone points in a board file are absolute."""
    out = []
    for k in getattr(p.fp, "keepouts", None) or []:
        x0, y0, x1, y1 = (float(v) for v in k[:4])
        pts = " ".join(f"(xy {_n(X)} {_n(Y)})" for X, Y in (p.xform(x, y) for x, y in
                                                              ((x0, y0), (x1, y0), (x1, y1), (x0, y1))))
        out.append(f'    (zone (net 0) (net_name "") (layers "F.Cu" "B.Cu") (uuid {_u()}) (name "{p.ref} keep-out")\n'
                   f"      (hatch full 0.508) (connect_pads (clearance 0)) (min_thickness 0.254)"
                   f" (filled_areas_thickness no)\n"
                   f"      (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed)"
                   f" (copperpour not_allowed) (footprints not_allowed))\n"
                   f"      (fill (thermal_gap 0.508) (thermal_bridge_width 0.508))\n"
                   f"      (polygon (pts {pts})))")
    return out


def _zone_to_board(z, p):
    """Library footprint zone (footprint-local points) -> board coordinates."""
    def walk(n):
        if isinstance(n, list):
            if n and n[0] == "xy" and len(n) >= 3:
                X, Y = p.xform(float(n[1]), float(n[2]))
                return ["xy", _n(X), _n(Y)]
            return [walk(c) for c in n]
        return n
    return walk(z)


def _footprint_sexpr(p, net_ids, label=None):
    fp = p.fp
    if fp.sexpr is not None and any(isinstance(c, list) and c and c[0] == "zone" for c in fp.sexpr):
        zones = []                       # the library footprint brings its own keep-out zones
    else:
        zones = _keepout_zones(p)
    head = [f'  (footprint {_q(fp.name)}', '    (layer "F.Cu")', f"    (uuid {_u()})",
            f"    (at {_n(p.x)} {_n(p.y)}{' ' + str(p.rot) if p.rot else ''})"]
    body = []
    if fp.sexpr is not None:
        for c in _strip_ids(fp.sexpr)[2:]:
            if not isinstance(c, list) or not c:
                continue
            tag = c[0]
            if tag in ("version", "generator", "generator_version", "layer", "embedded_fonts", "at"):
                continue
            if tag == "property" and len(c) > 2:
                key = str(c[1])
                if key in ("Reference", "Value"):
                    c[2] = type(c[1])(p.ref if key == "Reference" else (p.value or p.ref))
                elif key in ("Footprint", "Datasheet", "Description"):
                    continue
                if key == "Reference" and label is not None and _on_silk(c):
                    _place_text(c, p, label)
                else:
                    _set_angle(c, p.rot)
            if tag == "fp_text" and len(c) > 2:
                if str(c[1]) == "reference":
                    c[2] = type(c[2])(p.ref)
                elif str(c[1]) == "value":
                    c[2] = type(c[2])(p.value or p.ref)
                if str(c[1]) == "reference" and label is not None and _on_silk(c):
                    _place_text(c, p, label)
                else:
                    _set_angle(c, p.rot)
            if tag == "pad":
                _set_angle(c, p.rot)
                body.append(("pad", c))
                continue
            if tag == "zone":
                c = _zone_to_board(c, p)
            body.append(("other", c))
        # attach nets in file order
        pad_i = 0
        lines = []
        for kind, c in body:
            if kind == "pad":
                net = p.pad_net.get(pad_i)
                pad_i += 1
                if net:
                    c = c + [["net", str(net_ids[net]), QStr(net)]]
                lines.append("    " + dump_sexpr(c, 2))
            else:
                lines.append("    " + dump_sexpr(c, 2))
        if not any(isinstance(c, list) and c and c[0] == "property" and str(c[1]) == "Reference" for _, c in body) \
                and not any(isinstance(c, list) and c and c[0] == "fp_text" and str(c[1]) == "reference" for _, c in body):
            lines.insert(0, f'    (property "Reference" {_q(p.ref)} (at 0 0 {p.rot}) (layer "F.SilkS") (uuid {_u()}) {_FONT})')
        return "\n".join(head + lines + zones) + "\n  )"

    # generated footprint
    x0, y0, x1, y1 = fp.courtyard
    smd = all(pad.kind == "smd" for pad in fp.pads if pad.kind != "np_thru_hole")
    if label is not None:
        lx, ly = _to_local(p, label.x, label.y)
        ref_at = f"(at {_n(lx)} {_n(ly)} 0)"
        ref_font = f"(effects (font (size {_n(label.size)} {_n(label.size)}) (thickness {_n(label.thickness)})))"
    else:
        ref_at, ref_font = f"(at 0 {_n(y0 - 0.8)} {p.rot})", _SMALL_FONT
    lines = [
        f'    (property "Reference" {_q(p.ref)} {ref_at} (layer "F.SilkS") (uuid {_u()}) {ref_font})',
        f'    (property "Value" {_q(p.value or p.ref)} (at 0 {_n(y1 + 0.8)} {p.rot}) (layer "F.Fab") (uuid {_u()}) {_SMALL_FONT})',
        f"    (attr {'smd' if smd else 'through_hole'})",
        f'    (fp_rect (start {_n(x0)} {_n(y0)}) (end {_n(x1)} {_n(y1)}) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd") (uuid {_u()}))',
    ]
    lines += ["    " + g[:-1] + f" (uuid {_u()}))" for g in generated_silk(p)]   # outline, pin 1 / polarity
    for i, pad in enumerate(fp.pads):
        ang = (pad.angle + p.rot) % 360
        at = f"(at {_n(pad.x)} {_n(pad.y)}{' ' + _n(ang) if ang else ''})"
        slot = getattr(pad, "slot", None)
        drill = f"(drill oval {_n(slot[0])} {_n(slot[1])})" if slot else f"(drill {_n(pad.drill)})"
        if pad.kind == "np_thru_hole":
            shape = "oval" if slot and abs(slot[0] - slot[1]) > 1e-6 else "circle"
            lines.append(f'    (pad "" np_thru_hole {shape} {at} (size {_n(pad.w)} {_n(pad.h)}) {drill} '
                         f'(layers "*.Cu" "*.Mask") (uuid {_u()}))')
            continue
        if pad.kind == "smd":
            layers = '"F.Cu" "F.Paste" "F.Mask"'
            extra = ""
        else:
            layers = '"*.Cu" "*.Mask"'
            extra = " " + drill
        rr = " (roundrect_rratio 0.25)" if pad.shape == "roundrect" else ""
        net = p.pad_net.get(i)
        netsx = f" (net {net_ids[net]} {_q(net)})" if net else ""
        lines.append(f"    (pad {_q(pad.num)} {pad.kind} {pad.shape} {at} (size {_n(pad.w)} {_n(pad.h)}){extra} "
                     f"(layers {layers}){rr}{netsx} (uuid {_u()}))")
    return "\n".join(head + lines + zones) + "\n  )"


MOUNTING_HOLE = "MountingHole:MountingHole_3.2mm_M3"
HOLE_SPECS = {"M3": (1.6, 3.5, 3.5, MOUNTING_HOLE), "M2": (1.1, 2.6, 2.6, "MountingHole:MountingHole_2.2mm_M2")}


def _library_hole(fp, x, y, ref):
    """KiCad's own mounting-hole footprint, unchanged apart from position and reference."""
    lines = [f"  (footprint {_q(fp.name)}", '    (layer "F.Cu")', f"    (uuid {_u()})", f"    (at {_n(x)} {_n(y)})"]
    for c in _strip_ids(fp.sexpr)[2:]:
        if not isinstance(c, list) or not c or c[0] in ("version", "generator", "generator_version", "layer",
                                                        "embedded_fonts", "at"):
            continue
        if c[0] == "property" and len(c) > 2 and str(c[1]) == "Reference":
            c[2] = type(c[1])(ref)
            if not any(isinstance(x, list) and x and x[0] == "hide" for x in c):
                c.append(["hide", "yes"])      # near the board corner it would print off the edge
        if c[0] == "fp_text" and len(c) > 2 and str(c[1]) == "reference":
            c[2] = type(c[2])(ref)
        lines.append("    " + dump_sexpr(c, 2))
    return "\n".join(lines) + "\n  )"


def write_kicad_pcb(path, project, parts, router, board, holes, rules, fplib=None):
    names = {v: k for k, v in router.net_ids.items()}
    version = max([20240108] + [p.fp.version for p in parts.values()])  # never older than a library footprint
    out = ["(kicad_pcb", f"  (version {version})", '  (generator "circuitproof")', '  (generator_version "2.1")',
           "  (general", "    (thickness 1.6)", "    (legacy_teardrops no)", "  )", '  (paper "A4")',
           f'  (title_block (title {_q(project)}) (company "Generated by CircuitProof"))',
           LAYERS.replace('    (0 "F.Cu" signal)\n', '    (0 "F.Cu" signal)\n    (1 "In1.Cu" power)\n    (2 "In2.Cu" power)\n')
           if rules.layers == 4 else LAYERS,
           "  (setup", "    (pad_to_mask_clearance 0)", "    (allow_soldermask_bridges_in_footprints no)", "  )",
           '  (net 0 "")']
    for i in sorted(names):
        out.append(f"  (net {i} {_q(names[i])})")
    for p in sorted(parts.values(), key=lambda p: _natural(p.ref)):
        out.append(_footprint_sexpr(p, router.net_ids, getattr(router, "labels", {}).get(p.ref)))
    hole_id = HOLE_SPECS.get(rules.hole_size, HOLE_SPECS["M3"])[3]
    hole_fp = fplib.load(hole_id) if fplib is not None else None
    for k, (hx, hy, r) in enumerate(holes, 1):
        if hole_fp is not None and hole_fp.sexpr is not None:
            out.append(_library_hole(hole_fp, hx, hy, f"H{k}"))
            continue
        d = round(2 * r, 2)                      # drill = hole diameter (3.2 mm for M3, 2.2 mm for M2)
        out.append(f'  (footprint {_q(hole_id)} (layer "F.Cu") (uuid {_u()}) (at {_n(hx)} {_n(hy)})\n'
                   f'    (property "Reference" "H{k}" (at 0 {_n(-r - 1.0)} 0) (layer "F.Fab") (uuid {_u()}) {_SMALL_FONT})\n'
                   f"    (attr exclude_from_pos_files exclude_from_bom)\n"
                   f'    (fp_circle (center 0 0) (end {_n(r + 1.85)} 0) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd") (uuid {_u()}))\n'
                   f'    (pad "" np_thru_hole circle (at 0 0) (size {_n(d)} {_n(d)}) (drill {_n(d)}) (layers "*.Cu" "*.Mask") (uuid {_u()})))')
    x0, y0, x1, y1 = board
    out.append(f"  (gr_rect (start {_n(x0)} {_n(y0)}) (end {_n(x1)} {_n(y1)}) (stroke (width 0.1) (type default)) "
               f'(fill none) (layer "Edge.Cuts") (uuid {_u()}))')
    name_at = place_board_name(project[:40], board, parts, holes, getattr(router, "labels", {}))
    if name_at is not None:
        out.append(f'  (gr_text {_q(project[:40])} (at {_n(name_at[0])} {_n(name_at[1])} 0) (layer "F.SilkS") (uuid {_u()})\n'
                   f"    (effects (font (size 0.8 0.8) (thickness 0.12)) (justify left bottom)))")
    for t in router.tracks:
        (xa, ya), (xb, yb) = t["start"], t["end"]
        out.append(f"  (segment (start {_n(xa)} {_n(ya)}) (end {_n(xb)} {_n(yb)}) (width {_n(t['width'])}) "
                   f"(layer {_q(t['layer'])}) (net {t['net']}) (uuid {_u()}))")
    for v in router.vias:
        x, y = v["at"]
        out.append(f"  (via (at {_n(x)} {_n(y)}) (size {_n(rules.via_size)}) (drill {_n(rules.via_drill)}) "
                   f'(layers "F.Cu" "B.Cu") (net {v["net"]}) (uuid {_u()}))')
    gnd = next((n for n in router.net_ids if is_ground_net(n)), None)
    pour = getattr(router, "pour", None)
    if gnd:
        e = rules.edge_clearance
        # filled: the GND plane on both layers, solid pad connection, fill computed by pcb_pour (KiCad 9's CLI cannot
        # refill zones). Unfilled fallback: the old bottom-layer outline only, filled by pressing B in KiCad.
        planes = [(layer, gnd, pour.layers.get(layer, [])) for layer in pour.layers] if pour else \
            [(L, gnd, []) for L in (("F.Cu",) if rules.layers == 1 else ("B.Cu",))]
        if pour is not None:
            planes += [(L, n, polys) for L, (n, polys) in sorted((pour.inner or {}).items())]
        for layer, pnet, fills in planes:
            zone = [f"  (zone (net {router.net_ids[pnet]}) (net_name {_q(pnet)}) (layer {_q(layer)}) (uuid {_u()}) "
                    f"(name \"{pnet} plane\") (hatch edge 0.5)",
                    f"    (connect_pads {'yes ' if pour else ''}(clearance {_n(rules.clearance + 0.1)}))",
                    "    (min_thickness 0.25) (filled_areas_thickness no)",
                    f"    (fill {'yes ' if fills else ''}(thermal_gap 0.5) (thermal_bridge_width 0.5) (island_removal_mode 0))",
                    f"    (polygon (pts (xy {_n(x0 + e)} {_n(y0 + e)}) (xy {_n(x1 - e)} {_n(y0 + e)}) "
                    f"(xy {_n(x1 - e)} {_n(y1 - e)}) (xy {_n(x0 + e)} {_n(y1 - e)})))"]
            for pts in fills:
                zone.append(f"    (filled_polygon (layer {_q(layer)}) (pts "
                            + " ".join(f"(xy {_n(x)} {_n(y)})" for x, y in pts) + "))")
            out.append("\n".join(zone) + ")")
    out.append(")")
    text = "\n".join(out) + "\n"
    parse_sexpr(text)  # must be well-formed
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


# ================================================================== SVG preview
def render_svg(parts, router, board, holes, groups=None, scale=12):
    x0, y0, x1, y1 = board
    pad = 2.0
    W, H = (x1 - x0 + 2 * pad), (y1 - y0 + 2 * pad)

    def X(v):
        return _n((v - x0 + pad))

    def Y(v):
        return _n((v - y0 + pad))

    from html import escape
    s = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {_n(W)} {_n(H)}" width="{_n(W * scale)}" '
         f'height="{_n(H * scale)}" style="background:#0b1220">',
         f'<rect x="{X(x0)}" y="{Y(y0)}" width="{_n(x1 - x0)}" height="{_n(y1 - y0)}" rx="0.6" fill="#0f3d2e" '
         f'stroke="#e5c07b" stroke-width="0.15"/>']
    pour = getattr(router, "pour", None)
    if pour:                                   # ground plane under everything: faint, so tracks stay readable
        for layer, col in (("B.Cu", "#3b82f6"), ("F.Cu", "#ef4444")):
            for pts in pour.layers.get(layer, []):
                d = "M" + " L".join(f"{X(x)} {Y(y)}" for x, y in pts) + " Z"
                s.append(f'<path d="{d}" fill="{col}" fill-opacity="0.13" stroke="none"><title>{escape(pour.net)} '
                         f'plane ({layer})</title></path>')
    for layer, col, op in (("B.Cu", "#3b82f6", 0.85), ("F.Cu", "#ef4444", 0.9)):
        for t in router.tracks:
            if t["layer"] != layer:
                continue
            (xa, ya), (xb, yb) = t["start"], t["end"]
            s.append(f'<line x1="{X(xa)}" y1="{Y(ya)}" x2="{X(xb)}" y2="{Y(yb)}" stroke="{col}" '
                     f'stroke-width="{_n(t["width"])}" stroke-linecap="round" opacity="{op}"/>')
    for p in parts.values():
        for k in p.keepout_boxes():
            s.append(f'<rect x="{X(k[0])}" y="{Y(k[1])}" width="{_n(k[2] - k[0])}" height="{_n(k[3] - k[1])}" '
                     f'fill="#f87171" fill-opacity="0.15" stroke="#f87171" stroke-width="0.1" stroke-dasharray="0.5 0.3">'
                     f'<title>{escape(p.ref)} keep-out</title></rect>')
    for p in parts.values():
        cx0, cy0, cx1, cy1 = p.courtyard()
        s.append(f'<rect x="{X(cx0)}" y="{Y(cy0)}" width="{_n(cx1 - cx0)}" height="{_n(cy1 - cy0)}" fill="none" '
                 f'stroke="#94a3b8" stroke-width="0.05" stroke-dasharray="0.3 0.2"/>')
        for i, pd in enumerate(p.fp.pads):
            sh = p.pad_shape(pd)
            col = "#d4a017" if pd.kind == "thru_hole" else ("#1e293b" if pd.kind == "np_thru_hole" else "#c9a227")
            title = f"{p.ref}.{pd.num} {escape(str(p.pad_net.get(i, '')))}"
            if isinstance(sh, Circle):
                s.append(f'<circle cx="{X(sh.cx)}" cy="{Y(sh.cy)}" r="{_n(sh.r)}" fill="{col}"><title>{title}</title></circle>')
            elif isinstance(sh, Capsule):
                s.append(f'<line x1="{X(sh.x1)}" y1="{Y(sh.y1)}" x2="{X(sh.x2)}" y2="{Y(sh.y2)}" stroke="{col}" '
                         f'stroke-width="{_n(sh.r * 2)}" stroke-linecap="round"><title>{title}</title></line>')
            else:
                s.append(f'<rect x="{X(sh.cx - sh.hw)}" y="{Y(sh.cy - sh.hh)}" width="{_n(sh.hw * 2)}" '
                         f'height="{_n(sh.hh * 2)}" rx="0.05" fill="{col}"><title>{title}</title></rect>')
            if pd.drill and pd.kind == "thru_hole":
                hs = p.hole_shape(pd)
                if isinstance(hs, Capsule):
                    s.append(f'<line x1="{X(hs.x1)}" y1="{Y(hs.y1)}" x2="{X(hs.x2)}" y2="{Y(hs.y2)}" '
                             f'stroke="#0b1220" stroke-width="{_n(hs.r * 2)}" stroke-linecap="round"/>')
                else:
                    s.append(f'<circle cx="{X(hs.cx)}" cy="{Y(hs.cy)}" r="{_n(hs.r)}" fill="#0b1220"/>')
        lb = getattr(router, "labels", {}).get(p.ref)
        if lb is not None:                     # where the silkscreen prints it
            s.append(f'<text x="{X(lb.x)}" y="{Y(lb.y)}" font-size="{_n(lb.size)}" fill="#f8fafc" '
                     f'text-anchor="middle" dominant-baseline="central" font-family="monospace">{escape(p.ref)}</text>')
            continue
        fs = max(0.6, min(1.2, (cx1 - cx0) / max(len(p.ref), 1) * 0.9))
        s.append(f'<text x="{X((cx0 + cx1) / 2)}" y="{Y((cy0 + cy1) / 2)}" font-size="{_n(fs)}" fill="#f8fafc" '
                 f'text-anchor="middle" dominant-baseline="central" font-family="monospace" '
                 f'style="paint-order:stroke" stroke="#0b1220" stroke-width="0.12">{escape(p.ref)}</text>')
    for v in router.vias:
        x, y = v["at"]
        s.append(f'<circle cx="{X(x)}" cy="{Y(y)}" r="{_n(router.rules.via_size / 2)}" fill="#e5e7eb"/>'
                 f'<circle cx="{X(x)}" cy="{Y(y)}" r="{_n(router.rules.via_drill / 2)}" fill="#0b1220"/>')
    for hx, hy, r in holes:
        s.append(f'<circle cx="{X(hx)}" cy="{Y(hy)}" r="{_n(r)}" fill="#0b1220" stroke="#e5c07b" stroke-width="0.1"/>')
    if groups:  # ratsnest for what is still open
        for net, gs in groups.items():
            if len(gs) < 2:
                continue
            for a, b in zip(gs, gs[1:]):
                pa = router_pad_xy(parts, *a[0])
                pb = min((router_pad_xy(parts, *k) for k in b), key=lambda q: math.dist(q, pa))
                s.append(f'<line x1="{X(pa[0])}" y1="{Y(pa[1])}" x2="{X(pb[0])}" y2="{Y(pb[1])}" stroke="#facc15" '
                         f'stroke-width="0.12" stroke-dasharray="0.4 0.3"><title>unrouted: {escape(net)}</title></line>')
    s.append("</svg>")
    return "".join(s)
