"""
Footprints for the PCB generator (footprints.py)

resolve(lib_id, symbol_footprint, pin_numbers, explicit) returns a Footprint:
  1. the explicit footprint on the component, else the KiCad symbol's own "Footprint" property,
     else a sensible default for common symbols (Device:R -> R_0805, Conn_01x04 -> PinHeader_1x04 ...);
  2. that footprint is loaded from the installed KiCad footprint libraries (*.pretty/*.kicad_mod) when found;
  3. otherwise it is generated from its name (R_0805_2012Metric, SOIC-8_3.9x4.9mm_P1.27mm, LQFP-48_7x7mm_P0.5mm,
     QFN-32-1EP_5x5mm_P0.5mm, SOT-23-5, SOT-223-3_TabPin2, PinHeader_2x05_P2.54mm ...) with IPC-style pad sizes;
  4. a name nothing matches gets a generic package sized to the symbol's pin count, flagged as generic.

Coordinates are millimetres, footprint-local, Y down (KiCad PCB convention).
"""

import glob
import math
import os
import re
from dataclasses import dataclass, field

from generator import _child, _children, _head, parse_sexpr


@dataclass
class Pad:
    num: str
    kind: str            # smd | thru_hole | np_thru_hole
    shape: str           # rect | roundrect | circle | oval
    x: float
    y: float
    w: float
    h: float
    angle: float = 0.0   # pad's own rotation inside the footprint
    drill: float = 0.0   # round drill; for a slot, the slot's width (smaller side)
    slot: tuple = None   # oval drill (w, h) in pad axes, or None for a round hole: KiCad "(drill oval w h)"

    @property
    def layers(self):
        if self.kind == "smd":
            return ("F.Cu",)
        if self.kind == "np_thru_hole":
            return ()
        return ("F.Cu", "B.Cu")

    def extent(self):
        """(half-width, half-height) of the pad's bounding box in footprint axes."""
        a = math.radians(self.angle % 180)
        c, s = abs(math.cos(a)), abs(math.sin(a))
        return (self.w * c + self.h * s) / 2, (self.w * s + self.h * c) / 2


@dataclass
class Footprint:
    name: str                      # "Library:Name"
    pads: list
    courtyard: tuple               # (x0, y0, x1, y1), footprint-local
    source: str = "generated"      # library | generated | generic
    sexpr: list = None             # parsed library footprint (when source == library)
    notes: list = field(default_factory=list)
    version: int = 0               # file format of the library footprint (0 = generated)
    # Side (footprint-local axes, KiCad Y down: "top" = -Y, "bottom" = +Y, "left" = -X, "right" = +X) that must
    # face the board edge: antenna end of radio modules, plug opening of USB / barrel / audio jacks. None = any.
    edge_side: str = None
    # Copper-free rectangles (x0, y0, x1, y1), footprint-local mm: no copper on any layer and no other parts
    # (e.g. the PCB-antenna area of an ESP32 module). The courtyard always contains them.
    keepouts: list = field(default_factory=list)
    # mm of the courtyard allowed past the board edge on edge_side (0 = none). Set for radio modules whose
    # footprint courtyard includes the antenna clearance area: Espressif's recommended layout puts the antenna at or
    # beyond the board edge, so that area is off the board and need not make the board bigger. `courtyard` and
    # `keepouts` then cover only the on-board part; `full_courtyard` keeps the original.
    overhang: float = 0.0
    full_courtyard: tuple = None

    def pad_numbers(self):
        return {p.num for p in self.pads if p.num}


# ------------------------------------------------------------------ library search
def footprint_dirs(extra=None):
    dirs = list(extra or []) + [os.getenv(k) for k in ("CP_FOOTPRINT_DIR", "KICAD10_FOOTPRINT_DIR",
                                                       "KICAD9_FOOTPRINT_DIR", "KICAD8_FOOTPRINT_DIR",
                                                       "KICAD7_FOOTPRINT_DIR")]
    dirs.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "footprints"))
    dirs += sorted(glob.glob(r"C:\Program Files\KiCad\*\share\kicad\footprints"), reverse=True)
    dirs += ["/usr/share/kicad/footprints", "/usr/local/share/kicad/footprints",
             "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints"]
    seen, out = set(), []
    for d in dirs:
        if d and os.path.isdir(d) and os.path.normcase(os.path.abspath(d)) not in seen:
            seen.add(os.path.normcase(os.path.abspath(d)))
            out.append(d)
    return out


def _f(node, i, default=0.0):
    try:
        return float(node[i])
    except (TypeError, ValueError, IndexError):
        return default


# Smallest drill a standard 2-layer board takes (KiCad's default constraint, and the cheap tier at the usual fabs).
MIN_HOLE = 0.3


def _tiny_thermal_via(p):
    """A thermal via under an exposed pad (pad_prop_heatsink) drilled below MIN_HOLE, e.g. the 0.2 mm vias in
    KiCad's QFN footprints. They fail KiCad's DRC on a standard board; the exposed pad itself stays."""
    if len(p) < 3 or str(p[2]) != "thru_hole":
        return False
    if not any(isinstance(x, list) and _head(x) == "property" and "heatsink" in " ".join(map(str, x[1:])) for x in p):
        return False
    drill = _child(p, "drill")
    nums = [_f(drill, i, 99.0) for i in range(1, len(drill)) if not isinstance(drill[i], list)
            and str(drill[i]) != "oval"] if drill is not None else []
    return bool(nums) and min(nums) < MIN_HOLE - 1e-9


def footprint_from_sexpr(tree, name):
    if any(isinstance(p, list) and _head(p) == "pad" and _tiny_thermal_via(p) for p in tree):
        tree = [c for c in tree if not (isinstance(c, list) and _head(c) == "pad" and _tiny_thermal_via(c))]
    pads = []
    for p in _children(tree, "pad"):
        at, size, drill = _child(p, "at"), _child(p, "size"), _child(p, "drill")
        if at is None or size is None:
            continue
        d, slot = 0.0, None
        if drill is not None:
            nums = [x for x in drill[1:] if not isinstance(x, list) and x != "oval"]
            d = _f(nums, 0) if nums else 0.0
            if "oval" in [str(x) for x in drill[1:] if not isinstance(x, list)] and len(nums) >= 2:
                slot = (_f(nums, 0), _f(nums, 1))
                d = min(slot)
        pads.append(Pad(num=str(p[1]) if len(p) > 1 else "", kind=str(p[2]), shape=str(p[3]),
                        x=_f(at, 1), y=_f(at, 2), angle=_f(at, 3), w=_f(size, 1), h=_f(size, 2), drill=d,
                        slot=slot))
    xs, ys = [], []
    for item in tree:
        if not isinstance(item, list) or _head(item) not in ("fp_line", "fp_rect", "fp_circle", "fp_poly", "fp_arc"):
            continue
        layer = _child(item, "layer")
        if layer is None or str(layer[1]) != "F.CrtYd":
            continue

        def walk(n):
            if isinstance(n, list):
                if _head(n) in ("start", "end", "xy", "mid", "center") and len(n) >= 3:
                    xs.append(_f(n, 1))
                    ys.append(_f(n, 2))
                for c in n:
                    walk(c)
        walk(item)
        if _head(item) == "fp_circle":  # center + end: radius around the center
            c, e = _child(item, "center"), _child(item, "end")
            if c and e:
                r = math.hypot(_f(e, 1) - _f(c, 1), _f(e, 2) - _f(c, 2))
                xs += [_f(c, 1) - r, _f(c, 1) + r]
                ys += [_f(c, 2) - r, _f(c, 2) + r]
    court = (min(xs), min(ys), max(xs), max(ys)) if xs else pad_bbox(pads, 0.5)
    keepouts = []
    for z in _children(tree, "zone"):           # footprint keep-out / rule areas (antenna areas)
        if _child(z, "keepout") is None:
            continue
        pts = []

        def walk_xy(n):
            if isinstance(n, list):
                if _head(n) == "xy" and len(n) >= 3:
                    pts.append((_f(n, 1), _f(n, 2)))
                for c in n:
                    walk_xy(c)
        walk_xy(_child(z, "polygon") or [])
        if pts:
            keepouts.append(tuple(round(v, 3) for v in (min(p[0] for p in pts), min(p[1] for p in pts),
                                                        max(p[0] for p in pts), max(p[1] for p in pts))))
    ver = _child(tree, "version")
    fp = Footprint(name=name, pads=pads, courtyard=court, source="library", sexpr=tree, keepouts=keepouts)
    fp.version = int(_f(ver, 1, 0)) if ver else 0
    return annotate(fp)


# ------------------------------------------------------------------ edge / keep-out requirements
_RF_MODULE = re.compile(r"(ESP32|ESP8266|ESP-\d|ESP-WROOM|WROOM|WROVER|nRF5\d|NRF5\d|BLE_|_BLE|Bluetooth|WiFi|"
                        r"LoRa|RFM9\d|Raytac|Fanstel|NINA-|CC2640|CYBLE|HC-05|RN4871|XBee)")
_EDGE_CONNECTOR = re.compile(r"(^|:)(USB|Connector_USB|BarrelJack|Barrel_Jack|Jack_|Jack-|DCJack|DC_Jack|"
                             r"Connector_BarrelJack|Connector_Audio|RJ45|RJ11|Connector_RJ|HDMI|SD_Card|microSD|"
                             r"Micro_SD|Connector_Card)", re.I)


def _far_side(fp, box=None):
    """Side of the courtyard furthest from the pads' centroid (where the body overhangs: plug mouth / antenna)."""
    pads = [p for p in fp.pads if p.kind != "np_thru_hole"] or fp.pads
    if not pads:
        return None
    cx = sum(p.x for p in pads) / len(pads)
    cy = sum(p.y for p in pads) / len(pads)
    x0, y0, x1, y1 = box or fp.courtyard
    gaps = {"left": cx - x0, "right": x1 - cx, "top": cy - y0, "bottom": y1 - cy}
    return max(gaps, key=gaps.get)


def _side_of(box, outer):
    """Which side of `outer` the rectangle `box` touches / is closest to."""
    x0, y0, x1, y1 = box
    X0, Y0, X1, Y1 = outer
    d = {"top": y0 - Y0, "bottom": Y1 - y1, "left": x0 - X0, "right": X1 - x1}
    return min(d, key=d.get)


def _union(a, b):
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def annotate(fp):
    """Set edge_side / keepouts on a footprint (library or generated) from its name and geometry, and make
    the courtyard contain every keep-out. Values a generator already set are kept."""
    name = fp.name or ""
    short = name.split(":", 1)[-1]
    lib = name.split(":", 1)[0] if ":" in name else ""
    is_rf = (lib == "RF_Module" or bool(_RF_MODULE.search(short))) and not re.search(
        r"(WROOM-32U|WROOM-32UE|WROVER-.*U|-1U\b|-1U_|-02U|_U_|IPEX|U\.FL|UFL|External)", short, re.I)
    if fp.edge_side is None and fp.keepouts and is_rf:
        fp.edge_side = _side_of(fp.keepouts[0], _union(fp.courtyard, fp.keepouts[0]))
    elif fp.edge_side is None and is_rf and fp.pads:
        # no keep-out zone in the file: the antenna is the pad-free end of the module
        smd = [p for p in fp.pads if p.kind != "np_thru_hole"]
        px0, py0, px1, py1 = pad_bbox(smd)
        X0, Y0, X1, Y1 = fp.courtyard
        gaps = {"top": py0 - Y0, "bottom": Y1 - py1, "left": px0 - X0, "right": X1 - px1}
        side = max(gaps, key=gaps.get)
        if gaps[side] >= 3.0:              # a real antenna overhang, not just courtyard margin
            fp.edge_side = side
            if not fp.keepouts:
                fp.keepouts = [{"top": (X0, Y0, X1, py0 - 0.5), "bottom": (X0, py1 + 0.5, X1, Y1),
                                "left": (X0, Y0, px0 - 0.5, Y1), "right": (px1 + 0.5, Y0, X1, Y1)}[side]]
    if fp.edge_side is None and (_EDGE_CONNECTOR.search(name) or lib in ("Connector_USB", "Connector_BarrelJack",
                                                                           "Connector_Audio")):
        fp.edge_side = _far_side(fp)
    for k in fp.keepouts:
        fp.courtyard = tuple(round(v, 3) for v in _union(fp.courtyard, k))
    if is_rf and fp.edge_side and fp.keepouts and not fp.overhang:
        _antenna_off_board(fp)
    return fp


ANTENNA_EDGE_GAP = 1.0     # board edge at least this far beyond the module's pads when its antenna overhangs


def _antenna_off_board(fp):
    """Let the antenna end of a radio module hang past the board edge (Espressif's preferred placement): the board
    edge goes where the antenna keep-out begins, but never closer than ANTENNA_EDGE_GAP to a pad. The courtyard and
    keep-outs are cut back to what stays on the board; the full courtyard is kept in fp.full_courtyard."""
    side = fp.edge_side
    smd = [p for p in fp.pads if p.kind != "np_thru_hole"]
    if not smd or side not in ("top", "bottom", "left", "right"):
        return
    px0, py0, px1, py1 = pad_bbox(smd)
    X0, Y0, X1, Y1 = fp.courtyard
    # inner boundary of the antenna keep-out (towards the pads), and the limit set by the pads
    if side == "top":
        line = min(max(k[3] for k in fp.keepouts), py0 - ANTENNA_EDGE_GAP)
        over, keep = line - Y0, lambda b: (b[0], max(b[1], line), b[2], b[3])
    elif side == "bottom":
        line = max(min(k[1] for k in fp.keepouts), py1 + ANTENNA_EDGE_GAP)
        over, keep = Y1 - line, lambda b: (b[0], b[1], b[2], min(b[3], line))
    elif side == "left":
        line = min(max(k[2] for k in fp.keepouts), px0 - ANTENNA_EDGE_GAP)
        over, keep = line - X0, lambda b: (max(b[0], line), b[1], b[2], b[3])
    else:
        line = max(min(k[0] for k in fp.keepouts), px1 + ANTENNA_EDGE_GAP)
        over, keep = X1 - line, lambda b: (b[0], b[1], min(b[2], line), b[3])
    if over < 3.0:                               # nothing worth hanging off the board
        return
    # on-board courtyard: the module body (pads + 0.25 mm, the library's own courtyard outline where present),
    # plus whatever part of a keep-out stays on the board
    body = (px0 - 0.25, py0 - 0.25, px1 + 0.25, py1 + 0.25)
    on_board = {"top": lambda b: b[3] > line + 1e-6, "bottom": lambda b: b[1] < line - 1e-6,
                "left": lambda b: b[2] > line + 1e-6, "right": lambda b: b[0] < line - 1e-6}[side]
    for seg in _courtyard_segments(fp):
        b = keep(seg)
        if b[0] <= b[2] and b[1] <= b[3] and on_board(seg):   # lines lying on the cut itself do not count
            body = _union(body, b)
    kept = [keep(k) for k in fp.keepouts]
    kept = [k for k in kept if k[2] - k[0] > 0.05 and k[3] - k[1] > 0.05]
    for k in kept:
        body = _union(body, k)
    fp.full_courtyard = fp.courtyard
    fp.courtyard = tuple(round(v, 3) for v in keep(body))
    fp.keepouts = kept
    fp.overhang = round(over, 3)


def _courtyard_segments(fp):
    """Bounding boxes of the library footprint's F.CrtYd lines (empty for generated footprints)."""
    out = []
    for c in fp.sexpr or []:
        if not (isinstance(c, list) and c and str(c[0]) in ("fp_line", "fp_rect")):
            continue
        layer = next((x for x in c if isinstance(x, list) and x and x[0] == "layer"), None)
        if layer is None or str(layer[1]) != "F.CrtYd":
            continue
        pts = [(float(str(x[1])), float(str(x[2]))) for x in c if isinstance(x, list) and x and x[0] in ("start", "end")]
        if len(pts) == 2:
            out.append((min(pts[0][0], pts[1][0]), min(pts[0][1], pts[1][1]),
                        max(pts[0][0], pts[1][0]), max(pts[0][1], pts[1][1])))
    return out


def pad_bbox(pads, margin=0.0):
    if not pads:
        return (-1.0, -1.0, 1.0, 1.0)
    x0 = min(p.x - p.extent()[0] for p in pads) - margin
    y0 = min(p.y - p.extent()[1] for p in pads) - margin
    x1 = max(p.x + p.extent()[0] for p in pads) + margin
    y1 = max(p.y + p.extent()[1] for p in pads) + margin
    return (round(x0, 3), round(y0, 3), round(x1, 3), round(y1, 3))


class FootprintLibrary:
    def __init__(self, dirs=None):
        self.dirs = footprint_dirs(dirs)
        self._cache = {}

    def load(self, fp_id):
        """Parsed library footprint for 'Lib:Name', or None when it is not installed."""
        if fp_id in self._cache:
            return self._cache[fp_id]
        found = None
        if ":" in fp_id:
            lib, name = fp_id.split(":", 1)
            for d in self.dirs:
                path = os.path.join(d, lib + ".pretty", name + ".kicad_mod")
                if os.path.isfile(path):
                    with open(path, encoding="utf-8") as f:
                        tree = parse_sexpr(f.read())
                    found = footprint_from_sexpr(tree, fp_id)
                    break
        self._cache[fp_id] = found
        return found

    # ---- choose + build
    def resolve(self, lib_id, symbol_footprint="", pin_numbers=(), explicit=""):
        chosen = (explicit or symbol_footprint or default_footprint(lib_id, pin_numbers) or "").strip()
        notes = []
        if chosen:
            fp = self.load(chosen)
            if fp is not None:
                return fp
            fp = generate(chosen)
            if fp is not None:
                if re.match(r"^Device:Crystal_GND23", lib_id or "") and "4Pin" in chosen and not symbol_footprint \
                        and not explicit:
                    notes.append(f"{chosen} chosen for a Crystal_GND23 symbol (resonator on pins 1/4): most 4-pad "
                                 "SMD crystals have it on pads 1/3; check the part's pinout")
                if self.dirs:
                    notes.append(f"{chosen} not in the installed libraries; generated from its name")
                fp.notes += notes
                return fp
        fp = generic(pin_numbers, chosen or lib_id)
        fp.notes += notes
        return fp


# ------------------------------------------------------------------ default choices for footprint-less symbols
CHIP = "0805"
DIP8 = "Package_DIP:DIP-8_W7.62mm"
SOIC8 = "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"
USBC_16P = "Connector_USB:USB_C_Receptacle_HRO_TYPE-C-31-M-12"
USBC_6P = "Connector_USB:USB_C_Receptacle_GCT_USB4125-xx-x_6P_TopMnt_Horizontal"
ESP32_WROOM = "RF_Module:ESP32-WROOM-32"
_DEFAULTS = [
    (r"^Device:(R|R_Small|R_US)$", f"Resistor_SMD:R_{CHIP}_2012Metric"),
    (r"^Device:(C|C_Small)$", f"Capacitor_SMD:C_{CHIP}_2012Metric"),
    (r"^Device:(C_Polarized|CP|C_Polarized_Small|CP_Small)$", "Capacitor_Tantalum_SMD:CP_EIA-3528-21_Kemet-B"),
    (r"^Device:(L|L_Small|L_Core\w*|FerriteBead\w*)$", f"Inductor_SMD:L_{CHIP}_2012Metric"),
    (r"^Device:LED_Pad$", "LED_SMD:LED_Cree-XP"),          # K, A + thermal pad 3
    (r"^Device:LED(_Small|_Filled|_Small_Filled)?$", f"LED_SMD:LED_{CHIP}_2012Metric"),
    (r"^Device:(D|D_Small|D_Schottky\w*|D_Zener\w*)$", "Diode_SMD:D_SOD-123"),
    (r"^Device:(Fuse|Polyfuse)(_Small)?$", "Fuse:Fuse_1206_3216Metric"),
    # Device:Crystal has 2 pins: a 2-pad SMD crystal (a 4-pad 3225 would put pin 2 on a ground pad)
    (r"^Device:Crystal(_Small)?$", "Crystal:Crystal_SMD_5032-2Pin_5.0x3.2mm"),
    (r"^Device:Crystal_GND2[34](_Small)?$", "Crystal:Crystal_SMD_3225-4Pin_3.2x2.5mm"),
    (r"^Device:Resonator(_Small)?$", "Crystal:Resonator_SMD_muRata_CSTxExxV-3Pin_3.0x1.1mm"),
    (r"^Device:Q_\w*$", "Package_TO_SOT_SMD:SOT-23"),
    (r"^Switch:SW_Push(_\w*)?$", "Button_Switch_THT:SW_PUSH_6mm"),
    (r"^Device:Battery_Cell$", "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"),
    (r"^Connector:Barrel_Jack\w*$", "Connector_BarrelJack:BarrelJack_Horizontal"),
    (r"^Connector:USB_C_Receptacle_PowerOnly_6P$", USBC_6P),
    (r"^Connector:USB_C_Receptacle_USB2\.0(_16P)?$", USBC_16P),
    (r"^RF_Module:ESP32-WROOM-32UE?$", "RF_Module:ESP32-WROOM-32U"),    # external antenna (U.FL)
    (r"^RF_Module:ESP32-WROOM-32[\w.\-]*$", ESP32_WROOM),
    (r"^RF_Module:ESP32-S3-WROOM-1[\w.\-]*$", "RF_Module:ESP32-S3-WROOM-1"),
    (r"^RF_Module:ESP32-WROVER[\w.\-]*$", "RF_Module:ESP32-WROVER-E"),
    (r"^MCU_Module:Arduino_Nano[\w.\-]*$", "Module:Arduino_Nano"),
]

# Microchip-style ordering suffix of the part name -> package (MCP6002-xP = PDIP, -xSN = SOIC, ...)
_SUFFIX_PKG = {"P": "DIP", "SN": "SOIC", "SL": "SOIC", "SM": "SOIC", "MS": "MSOP", "UN": "MSOP", "ST": "TSSOP",
               "OT": "SOT-23"}


def _package_from_suffix(lib_id, n):
    part = (lib_id or "").split(":", 1)[-1]
    m = re.search(r"-(?:x|I|E|H)?-?(P|SN|SL|SM|MS|UN|ST|OT)$", part)
    if not m or n < 3:
        return ""
    kind, n0, n = _SUFFIX_PKG[m.group(1)], n, n + n % 2
    if kind == "DIP" and n <= 40:
        return f"Package_DIP:DIP-{n}_W{7.62 if n <= 20 else 15.24:g}mm"
    if kind == "SOIC" and n <= 16:
        return f"Package_SO:SOIC-{n}_3.9x{4.9 if n <= 8 else 8.7 if n <= 14 else 9.9:g}mm_P1.27mm"
    if kind == "MSOP" and n in (8, 10):
        return f"Package_SO:MSOP-{n}_3x3mm_P{0.65 if n == 8 else 0.5:g}mm"
    if kind == "TSSOP" and n <= 20:
        return f"Package_SO:TSSOP-{n}_4.4x{3 if n == 8 else 5 if n <= 16 else 6.5:g}mm_P0.65mm"
    if kind == "SOT-23" and n0 <= 6:
        return "Package_TO_SOT_SMD:SOT-23" + ("" if n0 == 3 else f"-{n0}")
    return ""


def default_footprint(lib_id, pin_numbers=()):
    lib_id = lib_id or ""
    for pattern, fp in _DEFAULTS:
        if re.match(pattern, lib_id):
            return fp
    m = re.match(r"^Connector(_Generic)?:Conn_(\d\d)x(\d\d)", lib_id)
    if m:
        rows, cols = int(m.group(2)), int(m.group(3))
        return f"Connector_PinHeader_2.54mm:PinHeader_{rows}x{cols:02d}_P2.54mm_Vertical"
    n = len({str(p) for p in pin_numbers if str(p)})
    if re.search(r"(OLED|SSD1306|SH1106|SSD1315)", lib_id, re.I) and n == 4:
        return "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical"   # 4-pin I2C OLED module
    return _package_from_suffix(lib_id, n)


# Footprints the generator can draw, tried in order against a symbol's ki_fp_filters.
FILTER_CANDIDATES = [
    f"Resistor_SMD:R_{CHIP}_2012Metric", f"Capacitor_SMD:C_{CHIP}_2012Metric", f"LED_SMD:LED_{CHIP}_2012Metric",
    "Diode_SMD:D_SOD-123", "Diode_SMD:D_SMA", "Package_TO_SOT_SMD:SOT-23", "Package_TO_SOT_SMD:SOT-23-5",
    "Package_TO_SOT_SMD:SOT-23-6", "Package_TO_SOT_SMD:SOT-223-3_TabPin2",
    "Crystal:Crystal_SMD_3225-4Pin_3.2x2.5mm", "Crystal:Crystal_SMD_5032-2Pin_5.0x3.2mm",
    "Crystal:Crystal_SMD_HC49-SD", "Crystal:Crystal_HC49-U_Vertical",
    SOIC8, "Package_SO:SOIC-14_3.9x8.7mm_P1.27mm", "Package_SO:SOIC-16_3.9x9.9mm_P1.27mm",
    "Package_SO:MSOP-8_3x3mm_P0.65mm", "Package_SO:TSSOP-8_4.4x3mm_P0.65mm", "Package_SO:TSSOP-14_4.4x5mm_P0.65mm",
    "Package_SO:TSSOP-16_4.4x5mm_P0.65mm", "Package_SO:TSSOP-20_4.4x6.5mm_P0.65mm",
    DIP8, "Package_DIP:DIP-14_W7.62mm", "Package_DIP:DIP-16_W7.62mm", "Package_DIP:DIP-18_W7.62mm",
    "Package_DIP:DIP-20_W7.62mm", "Package_DIP:DIP-28_W7.62mm", "Package_DIP:DIP-40_W15.24mm",
    "Package_SIP:SIP-8_19x3mm_P2.54mm", "Package_SIP:SIP-9_21.54x3mm_P2.54mm",
    "Package_LGA:Bosch_LGA-8_2.5x2.5mm_P0.65mm_ClockwisePinNumbering",
    "Package_LGA:Bosch_LGA-8_2x2.5mm_P0.65mm_ClockwisePinNumbering", "Package_LGA:Bosch_LGA-14_3x2.5mm_P0.5mm",
    "Package_DFN_QFN:QFN-24-1EP_4x4mm_P0.5mm", "Package_DFN_QFN:QFN-32-1EP_5x5mm_P0.5mm",
    "Package_QFP:LQFP-32_7x7mm_P0.8mm", "Package_QFP:LQFP-48_7x7mm_P0.5mm", "Package_QFP:LQFP-64_10x10mm_P0.5mm",
    "Connector_BarrelJack:BarrelJack_Horizontal", USBC_16P, USBC_6P, ESP32_WROOM, "RF_Module:ESP32-S3-WROOM-1",
    "Module:Arduino_Nano", "Package_TO_SOT_THT:TO-92_Inline", "Package_TO_SOT_THT:TO-220-3_Vertical",
    "LED_THT:LED_D5.0mm", "LED_THT:LED_D3.0mm", "Button_Switch_THT:SW_PUSH_6mm",
]


def footprint_from_filters(filters, pin_numbers=()):
    """First drawable footprint whose name matches one of a symbol's ki_fp_filters (KiCad glob syntax, matched
    against the footprint name or Lib:Name) and that has a pad for every pin; '' when none does."""
    import fnmatch
    pats = [f for f in (filters or "").split() if f]
    pins = {str(p) for p in pin_numbers if str(p)}
    for pat in pats:
        for cand in FILTER_CANDIDATES:
            short = cand.split(":", 1)[1]
            if fnmatch.fnmatchcase(short, pat) or fnmatch.fnmatchcase(cand, pat):
                fp = generate(cand)
                if fp is not None and pins <= fp.pad_numbers():
                    return cand
    return ""


def choose_footprint(lib_id, value="", pin_numbers=(), filters=""):
    """Footprint for a symbol that names none: lib_id rules (incl. part-number suffix), then the value, then the
    symbol's ki_fp_filters. '' when nothing fits (the caller falls back to a generic placeholder)."""
    fp = default_footprint(lib_id, pin_numbers)
    v = (value or "").lower()
    if re.match(r"^Device:Crystal(_Small)?$", lib_id or "") and ("32.768" in v or "32768" in v or "khz" in v):
        fp = "Crystal:Crystal_SMD_3215-2Pin_3.2x1.5mm"          # watch crystal
    if not fp:
        fp = footprint_from_filters(filters, pin_numbers)
    return fp


# ------------------------------------------------------------------ parametric footprints
def _fp(name, pads, margin=0.25, source="generated"):
    return Footprint(name=name, pads=pads, courtyard=pad_bbox(pads, margin), source=source)


# IPC nominal land patterns (as in KiCad's own libraries): code -> (pad w, pad h, pad centre x)
_CHIP_PADS = {"0201": (0.46, 0.4, 0.32), "0402": (0.54, 0.64, 0.51), "0603": (0.8, 0.95, 0.825),
              "0805": (1.025, 1.4, 0.9125), "1206": (1.125, 1.75, 1.4625), "1210": (1.125, 2.65, 1.4625),
              "1812": (1.3, 3.4, 2.1), "2010": (1.25, 2.65, 2.4), "2512": (1.4, 3.35, 3.1)}
_METRIC = {"0603": "0201", "1005": "0402", "1608": "0603", "2012": "0805", "3216": "1206", "3225": "1210",
           "4532": "1812", "5025": "2010", "6332": "2512"}


def _rect_pad(num, x, y, w, h, shape="roundrect"):
    return Pad(num=str(num), kind="smd", shape=shape, x=round(x, 4), y=round(y, 4), w=w, h=h)


def _tht(num, x, y, size=1.7, drill=1.0, first=False):
    return Pad(num=str(num), kind="thru_hole", shape="rect" if first else "circle", x=round(x, 4), y=round(y, 4),
               w=size, h=size, drill=drill)


def _dual_row(name, n, pitch, centre, pad_len, pad_w, ep=None):
    """Pins 1..n/2 down the left side, then up the right side (SOIC / TSSOP / DFN numbering)."""
    half = n // 2
    pads = []
    for i in range(half):
        pads.append(_rect_pad(i + 1, -centre, (i - (half - 1) / 2) * pitch, pad_len, pad_w))
    for i in range(half):
        pads.append(_rect_pad(half + i + 1, centre, ((half - 1) / 2 - i) * pitch, pad_len, pad_w))
    if ep:
        pads.append(_rect_pad(n + 1, 0, 0, ep[0], ep[1], "rect"))
    return _fp(name, pads)


def _quad(name, n, pitch, centre, pad_len, pad_w, ep=None):
    """Pin 1 at the top of the left side, counter-clockwise (QFP / QFN numbering)."""
    side = n // 4
    pads, k = [], 1
    offs = [(i - (side - 1) / 2) * pitch for i in range(side)]
    for o in offs:                       # left, top -> bottom
        pads.append(_rect_pad(k, -centre, o, pad_len, pad_w)); k += 1
    for o in offs:                       # bottom, left -> right
        pads.append(_rect_pad(k, o, centre, pad_w, pad_len)); k += 1
    for o in offs:                       # right, bottom -> top
        pads.append(_rect_pad(k, centre, -o, pad_len, pad_w)); k += 1
    for o in offs:                       # top, right -> left
        pads.append(_rect_pad(k, -o, -centre, pad_w, pad_len)); k += 1
    if ep:
        pads.append(_rect_pad(n + 1, 0, 0, ep[0], ep[1], "rect"))
    return _fp(name, pads)


def _tht_pad(num, x, y, w, h, drill, shape="circle", slot=None):
    # KiCad draws these elongated plated pads as "oval"; pcb.py's SVG preview (render_svg) cannot draw an oval
    # plated pad yet (Capsule has no cx), so they are emitted as roundrect, which covers the oval's copper.
    if shape == "oval" and abs(w - h) > 1e-6:
        shape = "roundrect"
    return Pad(num=str(num), kind="thru_hole", shape=shape, x=round(x, 4), y=round(y, 4), w=w, h=h,
               drill=drill, slot=slot)


def _npth(x, y, d):
    return Pad(num="", kind="np_thru_hole", shape="circle", x=round(x, 4), y=round(y, 4), w=d, h=d, drill=d)


def _with_court(fp_id, pads, court, edge_side=None, keepouts=None):
    """Footprint with an explicit courtyard (body outline + margin, as KiCad draws it), grown to cover the pads."""
    box = _union(tuple(court), pad_bbox(pads, 0.25)) if pads else tuple(court)
    fp = Footprint(name=fp_id, pads=pads, courtyard=tuple(round(v, 3) for v in box), source="generated",
                   edge_side=edge_side, keepouts=[tuple(round(v, 3) for v in k) for k in keepouts or []])
    return annotate(fp)


def _dip(fp_id, n, row, long_pads=False, socket=False):
    """DIP-n: pin 1 at (0, 0), pins 1..n/2 down x=0, then up x=row (KiCad Package_DIP)."""
    half = n // 2
    w, h = (2.4, 1.6) if long_pads else (1.6, 1.6)
    pads = []
    for i in range(half):
        pads.append(_tht_pad(i + 1, 0, i * 2.54, w, h, 0.8, "rect" if i == 0 else ("oval" if long_pads else "circle")))
    for i in range(half):
        pads.append(_tht_pad(half + i + 1, row, (half - 1 - i) * 2.54, w, h, 0.8, "oval" if long_pads else "circle"))
    span = (half - 1) * 2.54
    mx = 1.55 if socket else (1.45 if long_pads else 1.1)
    return _with_court(fp_id, pads, (-mx, -1.55, row + mx, span + 1.55))


def _sip(fp_id, n, body_l=None, body_w=3.0, pitch=2.54):
    """SIP-n: pins 1..n in a row along +X from (0, 0) (KiCad Package_SIP)."""
    pads = [_tht_pad(i + 1, i * pitch, 0, 1.5, 2.3, 0.8, "rect" if i == 0 else "oval") for i in range(n)]
    span = (n - 1) * pitch
    body_l = body_l or span + 1.5
    x0 = (span - body_l) / 2
    return _with_court(fp_id, pads, (x0 - 0.25, -body_w / 2 - 0.25, x0 + body_l + 0.25, body_w / 2 + 0.25))


def _lga(fp_id, n, bw, bh, pitch, clockwise=False, border=None):
    """Land-grid sensor package (Bosch / ST / InvenSense LGA): pads at the body edges, pin 1 top-left,
    counter-clockwise (top view) unless the name says ClockwisePinNumbering (then mirrored: pin 1 top-right)."""
    pad_l, pad_w = 0.5, round(min(0.35, pitch * 0.55), 3)
    if bw > bh:                                   # put the long side vertical while laying out, rotate after
        lay = _lga_layout(n, bh, bw, pitch, pad_l, pad_w, border[::-1] if border else None)
        lay = [(num, y, -x, h, w) for num, x, y, w, h in lay]      # rotate 90 deg, keeps CCW order
    else:
        lay = _lga_layout(n, bw, bh, pitch, pad_l, pad_w, border)
    if clockwise:
        lay = [(num, -x, y, w, h) for num, x, y, w, h in lay]
    pads = [_rect_pad(num, x, y, w, h, "rect") for num, x, y, w, h in lay]
    return _with_court(fp_id, pads, (-bw / 2 - 0.25, -bh / 2 - 0.25, bw / 2 + 0.25, bh / 2 + 0.25))


def _lga_layout(n, bw, bh, pitch, pad_l, pad_w, border=None):
    """CCW layout for a body bw (x) by bh (y) with bh >= bw: (num, x, y, w, h)."""
    cx, cy = bw / 2 - pad_l / 2 + 0.05, bh / 2 - pad_l / 2 + 0.05
    if border:                                    # LayoutBorder<a>x<b>y: a pads on top/bottom, b on left/right
        top, side = border
    elif (n // 2 - 1) * pitch + pad_w + 0.2 <= bh + 1e-6:
        top, side = 0, n // 2
    else:
        side = math.ceil(n / 4)
        top = (n - 2 * side) // 2
        while top > 0 and (top - 1) * pitch + pad_w + 2 * pad_l > bw and side * pitch < bh:
            side, top = side + 1, top - 1
    out, k = [], 1
    for i in range(side):                         # left, top -> bottom
        out.append((k, -cx, (i - (side - 1) / 2) * pitch, pad_l, pad_w)); k += 1
    for i in range(top):                          # bottom, left -> right
        out.append((k, (i - (top - 1) / 2) * pitch, cy, pad_w, pad_l)); k += 1
    for i in range(side):                         # right, bottom -> top
        out.append((k, cx, ((side - 1) / 2 - i) * pitch, pad_l, pad_w)); k += 1
    for i in range(top):                          # top, right -> left
        out.append((k, ((top - 1) / 2 - i) * pitch, -cy, pad_w, pad_l)); k += 1
    return out


def _esp32_module(fp_id, length=25.5, bottom_pins=10, antenna=True, ep=(5.0, 5.0), ep_num=None):
    """Espressif 18 mm wide castellated module (ESP32-WROOM-32/32D/32E, S3-WROOM-1, WROVER): origin at the module
    centre, antenna end at the top (-Y). Pins 1..14 down the left side, then the bottom row left -> right,
    then up the right side, exposed ground pad last; 1.27 mm pitch, 0.9 x 2 mm pads overhanging the edge."""
    hy = length / 2
    side, p = 14, 1.27
    last = hy - 1.495                              # lowest side pin centre (25.5 mm module: 11.255)
    pads, k = [], 1
    for i in range(side):
        pads.append(_rect_pad(k, -8.75, last - (side - 1 - i) * p, 2.0, 0.9, "rect")); k += 1
    for i in range(bottom_pins):
        pads.append(_rect_pad(k, (i - (bottom_pins - 1) / 2) * p, hy - 0.25, 0.9, 2.0, "rect")); k += 1
    for i in range(side):
        pads.append(_rect_pad(k, 8.75, last - i * p, 2.0, 0.9, "rect")); k += 1
    top_pin = last - (side - 1) * p
    if ep:
        pads.append(_rect_pad(ep_num or k, -1.0, top_pin + 4.5, ep[0], ep[1], "rect"))
    court = (-9.75, -hy - 0.25, 9.75, hy + 1.0)
    keep = [(-9.25, -hy - 0.25, 9.25, top_pin - 1.0)] if antenna else []
    return _with_court(fp_id, pads, court, "top" if antenna else None, keep)


def _usb_c(fp_id, power_only=False):
    """USB-C receptacle, top mount, horizontal: contact row at -Y, plug opening at +Y (the edge side).
    16P (USB 2.0) = HRO TYPE-C-31-M-12 layout; 6P = power-only (GCT USB4125 style). KiCad pad numbering: pads
    that share a land carry both names (A1 + B12 on one land) as two pads at the same place."""
    y, L = -4.045, 1.45
    if power_only:
        lands = [(("B12",), -2.9, 0.8), (("B9",), -1.7, 0.8), (("A5",), -0.5, 0.6), (("B5",), 0.5, 0.6),
                 (("A9",), 1.7, 0.8), (("A12",), 2.9, 0.8)]
    else:
        lands = [(("A1", "B12"), -3.25, 0.6), (("A4", "B9"), -2.45, 0.6), (("B8",), -1.75, 0.3), (("A5",), -1.25, 0.3),
                 (("B7",), -0.75, 0.3), (("A6",), -0.25, 0.3), (("A7",), 0.25, 0.3), (("B6",), 0.75, 0.3),
                 (("A8",), 1.25, 0.3), (("B5",), 1.75, 0.3), (("B4", "A9"), 2.45, 0.6), (("B1", "A12"), 3.25, 0.6)]
    pads = [_rect_pad(num, x, y, w, L, "rect") for nums, x, w in lands for num in nums]
    for sx in (-4.32, 4.32):                       # shell: plated slots, all "S1"
        pads.append(_tht_pad("S1", sx, -3.105, 1.0, 2.1, 0.6, "oval", (0.6, 1.7)))
        pads.append(_tht_pad("S1", sx, 1.075, 1.0, 1.6, 0.6, "oval", (0.6, 1.2)))
    if not power_only:
        pads += [_npth(-2.89, -2.975, 0.65), _npth(2.89, -2.975, 0.65)]
    return _with_court(fp_id, pads, (-5.32, -5.27, 5.32, 4.15), "bottom")


def _two_pad(fp_id, x, w, h, margin=0.35):
    return _fp(fp_id, [_rect_pad(1, -x, 0, w, h), _rect_pad(2, x, 0, w, h)], margin)


def generate(fp_id):
    """A footprint drawn from its KiCad name, or None when the name is not a recognised package."""
    name = fp_id.split(":", 1)[-1]

    m = re.match(r"^(R|C|L|LED|D|Fuse|CP)_(\d{4})_(\d{4})Metric", name)
    if m:
        code = m.group(2) if m.group(2) in _CHIP_PADS else _METRIC.get(m.group(3), "0805")
        w, h, cx = _CHIP_PADS.get(code, _CHIP_PADS["0805"])
        return _fp(fp_id, [_rect_pad(1, -cx, 0, w, h), _rect_pad(2, cx, 0, w, h)], 0.35)

    if re.match(r"^CP_EIA-3528", name):
        return _fp(fp_id, [_rect_pad(1, -1.5375, 0, 1.425, 2.35), _rect_pad(2, 1.5375, 0, 1.425, 2.35)], 0.35)
    if re.match(r"^D_SOD-123F?$", name):
        return _fp(fp_id, [_rect_pad(1, -1.65, 0, 0.9, 1.2), _rect_pad(2, 1.65, 0, 0.9, 1.2)], 0.35)
    if re.match(r"^D_SOD-323", name):
        return _fp(fp_id, [_rect_pad(1, -1.1, 0, 0.6, 0.45), _rect_pad(2, 1.1, 0, 0.6, 0.45)], 0.35)
    if re.match(r"^D_SMA", name):
        return _fp(fp_id, [_rect_pad(1, -2.0, 0, 1.6, 1.5), _rect_pad(2, 2.0, 0, 1.6, 1.5)], 0.4)

    m = re.match(r"^SOT-23(?:-(\d))?", name)
    if m:
        n = int(m.group(1) or 3)
        if n == 3:
            return _fp(fp_id, [_rect_pad(1, -1.1375, -0.95, 1.325, 0.6), _rect_pad(2, -1.1375, 0.95, 1.325, 0.6),
                               _rect_pad(3, 1.1375, 0, 1.325, 0.6)])
        left = [_rect_pad(i + 1, -1.1375, (i - 1) * 0.95, 1.325, 0.6) for i in range(3)]
        if n == 5:
            right = [_rect_pad(4, 1.1375, 0.95, 1.325, 0.6), _rect_pad(5, 1.1375, -0.95, 1.325, 0.6)]
        else:
            right = [_rect_pad(4 + i, 1.1375, (1 - i) * 0.95, 1.325, 0.6) for i in range(n - 3)]
        return _fp(fp_id, left + right)

    m = re.match(r"^SOT-223(?:-3)?(?:_TabPin(\d))?", name)
    if m:
        tab = m.group(1) or "4"
        pads = [_rect_pad(i + 1, (i - 1) * 2.3, 3.15, 1.5, 2.0) for i in range(3)]
        pads.append(_rect_pad(tab, 0, -3.15, 3.8, 2.0, "rect"))
        return _fp(fp_id, pads)

    m = re.match(r"^(?:\w+_)?(SOIC|SOP|SSOP|TSSOP|HTSSOP|MSOP|VSSOP|TSOP)-(\d+)(-1EP)?_([\d.]+)x([\d.]+)mm(?:_P([\d.]+)mm)?"
                 r"(?:_EP([\d.]+)x([\d.]+)mm)?", name)
    if m:
        n, w = int(m.group(2)), float(m.group(4))
        pitch = float(m.group(6) or (1.27 if m.group(1) in ("SOIC", "SOP") else 0.65))
        pad_len = 1.95 if pitch >= 1.0 else 1.475
        pad_w = round(min(0.6, pitch * 0.62), 3)
        centre = w / 2 + (0.525 if pitch >= 1.0 else 0.66)
        ep = (float(m.group(7)), float(m.group(8))) if m.group(7) else ((w * 0.6, w * 0.9) if m.group(3) else None)
        return _dual_row(fp_id, n, pitch, centre, pad_len, pad_w, ep)

    m = re.match(r"^(?:\w+_)?(LQFP|TQFP|QFP|VQFP|PQFP)-(\d+)_([\d.]+)x([\d.]+)mm_P([\d.]+)mm", name)
    if m:
        n, body, pitch = int(m.group(2)), float(m.group(3)), float(m.group(5))
        return _quad(fp_id, n, pitch, body / 2 + 0.6625, 1.5, round(pitch * 0.6, 3))

    m = re.match(r"^(?:\w+_)?(QFN|VQFN|WQFN|UQFN|TQFN|DFN|WDFN|VDFN|UDFN)-(\d+)(-1EP)?_([\d.]+)x([\d.]+)mm"
                 r"(?:_P([\d.]+)mm)?(?:_EP([\d.]+)x([\d.]+)mm)?", name)
    if m:
        kind, n, bw = m.group(1), int(m.group(2)), float(m.group(4))
        pitch = float(m.group(6) or 0.5)
        ep = None
        if m.group(3):
            ep = (float(m.group(7)), float(m.group(8))) if m.group(7) else (round(bw * 0.62, 2),) * 2
        if "DFN" in kind:
            return _dual_row(fp_id, n, pitch, bw / 2 - 0.0625, 0.875, round(pitch * 0.5, 3), ep)
        return _quad(fp_id, n, pitch, bw / 2 - 0.0625, 0.875, round(pitch * 0.5, 3), ep)

    m = re.match(r"^(PinHeader|PinSocket)_(\d)x(\d+)_P([\d.]+)mm", name)
    if m:
        rows, n, p = int(m.group(2)), int(m.group(3)), float(m.group(4))
        size, drill = (1.7, 1.0) if p >= 2.5 else (1.0, 0.65)
        pads = []
        for i in range(n):
            for r in range(rows):
                num = i * rows + r + 1
                pads.append(_tht(num, r * p, i * p, size, drill, first=(num == 1)))
        return _fp(fp_id, pads, 0.5)

    if re.match(r"^Crystal_HC49-U", name) or re.match(r"^Crystal_HC49-4H", name) or name == "Crystal_HC49":
        return _fp(fp_id, [_tht(1, -2.44, 0, 1.5, 0.8), _tht(2, 2.44, 0, 1.5, 0.8)], 2.8)
    if re.match(r"^Crystal_SMD_HC49-SD", name):          # 11.4 x 4.7 mm SMD HC-49
        return _with_court(fp_id, [_rect_pad(1, -4.25, 0, 5.6, 2.1, "rect"), _rect_pad(2, 4.25, 0, 5.6, 2.1, "rect")],
                           (-7.3, -2.6, 7.3, 2.6))
    if re.match(r"^Crystal_SMD_3225-4Pin", name):
        return _fp(fp_id, [_rect_pad(1, -1.1, 0.8, 1.4, 1.2), _rect_pad(2, 1.1, 0.8, 1.4, 1.2),
                           _rect_pad(3, 1.1, -0.8, 1.4, 1.2), _rect_pad(4, -1.1, -0.8, 1.4, 1.2)])
    if re.match(r"^Crystal_SMD_2520-4Pin", name):
        return _fp(fp_id, [_rect_pad(1, -0.85, 0.7, 1.1, 1.0), _rect_pad(2, 0.85, 0.7, 1.1, 1.0),
                           _rect_pad(3, 0.85, -0.7, 1.1, 1.0), _rect_pad(4, -0.85, -0.7, 1.1, 1.0)])
    if re.match(r"^Crystal_SMD_5032-4Pin", name):
        return _fp(fp_id, [_rect_pad(1, -1.2, 1.1, 1.6, 1.4), _rect_pad(2, 1.2, 1.1, 1.6, 1.4),
                           _rect_pad(3, 1.2, -1.1, 1.6, 1.4), _rect_pad(4, -1.2, -1.1, 1.6, 1.4)])
    if re.match(r"^Crystal_SMD_5032-2Pin", name):
        return _with_court(fp_id, [_rect_pad(1, -1.85, 0, 2.0, 2.4), _rect_pad(2, 1.85, 0, 2.0, 2.4)],
                           (-3.1, -2.0, 3.1, 2.0))
    if re.match(r"^Crystal_SMD_7050-2Pin", name):
        return _with_court(fp_id, [_rect_pad(1, -2.55, 0, 2.0, 2.6), _rect_pad(2, 2.55, 0, 2.0, 2.6)],
                           (-3.85, -2.75, 3.85, 2.75))
    if re.match(r"^Crystal_SMD_3215-2Pin", name):
        return _with_court(fp_id, [_rect_pad(1, -1.25, 0, 1.0, 1.8), _rect_pad(2, 1.25, 0, 1.0, 1.8)],
                           (-2.0, -1.15, 2.0, 1.15))
    if re.match(r"^Resonator_SMD_muRata_CSTxExxV-3Pin", name):
        return _fp(fp_id, [_rect_pad(i + 1, (i - 1) * 1.2, 0, 0.4, 1.9) for i in range(3)], 0.3)

    m = re.match(r"^DIP-(\d+)_W([\d.]+)mm(_LongPads)?(_Socket)?", name)
    if m:
        return _dip(fp_id, int(m.group(1)), float(m.group(2)), bool(m.group(3)), bool(m.group(4)))
    m = re.match(r"^SIP-(\d+)(?:_([\d.]+)x([\d.]+)mm)?(?:_P([\d.]+)mm)?", name)
    if m:
        return _sip(fp_id, int(m.group(1)), float(m.group(2)) if m.group(2) else None,
                    float(m.group(3) or 3.0), float(m.group(4) or 2.54))
    m = re.match(r"^(?:\w+?_)?LGA-(\d+)_([\d.]+)x([\d.]+)mm_P([\d.]+)mm", name)
    if m:
        b = re.search(r"LayoutBorder(\d+)x(\d+)y", name)
        return _lga(fp_id, int(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4)),
                    "Clockwise" in name, (int(b.group(1)), int(b.group(2))) if b else None)

    m = re.match(r"^ESP32-(S3-)?WROOM-(32|1)(\w*)", name)
    if m:
        ext = m.group(3).upper().startswith("U") or m.group(3).upper().startswith("NU")  # -32U / -1U: no PCB antenna
        if m.group(1):                                     # S3-WROOM-1: 14 + 12 + 14 pins, ground pad 41
            return _esp32_module(fp_id, 25.5, 12, not ext, (4.0, 4.0))
        return _esp32_module(fp_id, 19.2 if ext else 25.5, 10, not ext, (5.0, 5.0))
    if re.match(r"^ESP32-WROVER", name):
        return _esp32_module(fp_id, 31.4, 10, "U" not in name.split("WROVER")[-1].upper()[:3], (5.0, 5.0))

    if re.match(r"^USB_C_Receptacle", name):
        if re.search(r"((?<!\d)6P|PowerOnly)", name):
            return _usb_c(fp_id, power_only=True)
        if re.search(r"(16P|HRO_TYPE-C-31-M-12|USB4105|USB4085|USB2\.0)", name):
            return _usb_c(fp_id)
        return None                                         # 24P full-feature: not drawn

    if re.match(r"^BarrelJack_Horizontal", name):         # 2.1/5.5 mm jack, plug opening toward -X
        pads = [_tht_pad(1, 0, 0, 3.5, 3.5, 1.0, "rect", (1.0, 3.0)),
                _tht_pad(2, -6.0, 0, 3.0, 3.5, 1.0, "roundrect", (1.0, 3.0)),
                _tht_pad(3, -3.0, 4.7, 3.5, 3.5, 1.0, "roundrect", (3.0, 1.0))]
        return _with_court(fp_id, pads, (-14.2, -5.0, 2.0, 6.95), "left")

    if re.match(r"^Arduino_Nano", name):                   # 2 x 15 THT, rows 15.24 mm apart, USB at +Y
        pads = [_tht_pad(i + 1, 0, i * 2.54, 1.6, 1.6, 0.8, "rect" if i == 0 else "oval") for i in range(15)]
        pads += [_tht_pad(16 + i, 15.24, (14 - i) * 2.54, 1.6, 1.6, 0.8, "oval") for i in range(15)]
        return _with_court(fp_id, pads, (-1.65, -4.06, 16.89, 39.62), "bottom")

    if re.match(r"^OLED-128O064D", name):                  # Vishay 0.96" panel, 30-way 0.7 mm FPC tail
        pads = [_rect_pad(i + 1, (i - 14.5) * 0.7, 0, 0.4, 2.0, "rect") for i in range(30)]
        return _with_court(fp_id, pads, (-13.6, -21.5, 13.6, 1.25))

    m = re.match(r"^LED_D([\d.]+)mm", name)                # THT round LED, pad 1 = cathode
    if m:
        d = float(m.group(1))
        pads = [_tht_pad(1, 0, 0, 1.8, 1.8, 0.9, "rect"), _tht_pad(2, 2.54, 0, 1.8, 1.8, 0.9)]
        r = d / 2 + 0.5
        return _with_court(fp_id, pads, (1.27 - r - 0.4, -r - 0.25, 1.27 + r + 0.25, r + 0.25))
    if re.match(r"^LED_Cree-XP", name):                    # 3.45 x 3.45 mm power LED: K, A, thermal pad 3
        pads = [_rect_pad(1, -1.45, 0, 0.5, 3.3, "rect"), _rect_pad(2, 1.45, 0, 0.5, 3.3, "rect"),
                _rect_pad(3, 0, 0, 1.3, 3.3, "rect")]
        return _with_court(fp_id, pads, (-2.0, -2.0, 2.0, 2.0))

    m = re.match(r"^TO-220-(\d+)_Vertical", name)
    if m:
        n = int(m.group(1))
        p = 2.54 if n <= 3 else 1.7
        pads = [_tht_pad(i + 1, i * p, 0, 1.905, 2.0, 1.1, "rect" if i == 0 else "oval") for i in range(n)]
        mid = (n - 1) * p / 2
        return _with_court(fp_id, pads, (mid - 5.33, -3.27, mid + 5.33, 1.52))
    m = re.match(r"^TO-92(_Inline)?(_Wide)?", name)
    if m and not re.match(r"^TO-92S", name):
        p = 2.54 if m.group(2) else 1.27
        pads = [_tht_pad(i + 1, i * p, 0, 1.05, 1.5, 0.75, "rect" if i == 0 else "oval") for i in range(3)]
        return _with_court(fp_id, pads, (p - 2.73, -2.73, p + 2.73, 2.01))
    if re.match(r"^SOT-89-3", name):
        pads = [_rect_pad(i + 1, -1.5 + i * 1.5, 1.85, 0.6, 1.4, "rect") for i in range(3)]
        pads[1] = _rect_pad(2, 0, 0.25, 1.75, 4.6, "rect")   # centre lead + tab
        return _fp(fp_id, pads, 0.3)
    m = re.match(r"^SOT-323", name)
    if m:
        return _fp(fp_id, [_rect_pad(1, -0.95, -0.65, 0.7, 0.45), _rect_pad(2, -0.95, 0.65, 0.7, 0.45),
                           _rect_pad(3, 0.95, 0, 0.7, 0.45)], 0.3)
    if re.match(r"^SW_PUSH_6mm", name):
        return _fp(fp_id, [_tht(1, 0, 0, 2.0, 1.1), _tht(2, 6.5, 0, 2.0, 1.1),
                           _tht(1, 0, 4.5, 2.0, 1.1), _tht(2, 6.5, 4.5, 2.0, 1.1)], 1.0)
    m = re.match(r"^MountingHole_([\d.]+)mm", name)
    if m:
        d = float(m.group(1))
        return _fp(fp_id, [Pad(num="", kind="np_thru_hole", shape="circle", x=0, y=0, w=d, h=d, drill=d)], 0.25)
    return None


def generic(pin_numbers, label):
    """A placeholder package sized to the symbol's pins; flagged so nobody fabricates it unchecked."""
    nums = list(dict.fromkeys(str(n) for n in pin_numbers if str(n))) or ["1", "2"]

    def key(s):
        return (0, int(s), "") if s.isdigit() else (1, 0, s)
    nums.sort(key=key)
    n = len(nums)
    if n <= 2:
        fp = generate("Generic:R_0805_2012Metric")
    elif n <= 8:
        fp = _dual_row("Generic:SOIC-8", 8 if n > 6 else max(4, n + n % 2), 1.27, 2.475, 1.95, 0.6)
    elif n <= 28:
        fp = _dual_row("Generic:TSSOP", n + n % 2, 0.65, 2.86, 1.475, 0.4)
    else:
        side = math.ceil(n / 4)
        body = max(5.0, side * 0.5 + 1.0)
        fp = _quad("Generic:QFP", side * 4, 0.5, body / 2 + 0.6625, 1.5, 0.3)
    # renumber pads to the symbol's own pin numbers (in order), drop extras
    pads = []
    for pad, num in zip(fp.pads, nums):
        pad.num = num
        pads.append(pad)
    out = _fp(f"CircuitProof_Generic:{re.sub(r'[^A-Za-z0-9_.-]', '_', label.split(':')[-1])[:40]}_{n}pin", pads,
              source="generic")
    out.notes.append(f"generic {n}-pad placeholder for '{label}': assign the real footprint before fabrication")
    return out


