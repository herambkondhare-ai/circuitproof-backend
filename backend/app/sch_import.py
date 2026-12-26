"""
Schematic -> board netlist without kicad-cli (sch_import.py)

Reads a single-sheet .kicad_sch (any CircuitProof output, and most simple hand-drawn sheets) and returns the
parts and nets the PCB generator needs. Connectivity follows KiCad's rules for one sheet: wires join at their
end points and wherever an end point touches another wire, labels / global labels / power symbols name nets,
and nets with the same name are the same net. Hierarchical sheets and buses are not followed: use kicad-cli's
netlist export for those (scan_project.export_netlist).
"""

import math

from generator import _child, _children, _extract_pins, _head, parse_sexpr


class ImportError_(ValueError):
    pass


def _pt(x, y):
    return (round(float(x), 2), round(float(y), 2))


def _transform(px, py, X, Y, rot, mirror):
    """Library pin position (Y up) -> sheet position (Y down) for a symbol placed at X, Y with rotation/mirror."""
    x, y = px, -py
    if mirror == "y":
        x = -x
    elif mirror == "x":
        y = -y
    a = math.radians(rot)
    c, s = round(math.cos(a)), round(math.sin(a))
    return _pt(X + x * c + y * s, Y - x * s + y * c)


def _on_segment(p, a, b, tol=0.02):
    (x, y), (x1, y1), (x2, y2) = p, a, b
    if min(x1, x2) - tol <= x <= max(x1, x2) + tol and min(y1, y2) - tol <= y <= max(y1, y2) + tol:
        return abs((x2 - x1) * (y - y1) - (y2 - y1) * (x - x1)) <= tol * max(1.0, math.hypot(x2 - x1, y2 - y1))
    return False


def _prop(node, name):
    for p in _children(node, "property"):
        if len(p) > 2 and str(p[1]) == name:
            return str(p[2])
    return ""


def read_schematic(text):
    """Returns {"parts": [...], "nets": {name: [(ref, pin_number), ...]}, "warnings": [...]}"""
    tree = parse_sexpr(text)
    if _head(tree) != "kicad_sch":
        raise ImportError_("Not a KiCad schematic (.kicad_sch)")
    libs = {str(s[1]): s for s in _children(_child(tree, "lib_symbols") or [], "symbol")}
    warnings = []
    if _children(tree, "sheet"):
        warnings.append("Hierarchical sub-sheets are not followed; only the top sheet was read.")

    parts, pin_points, named = {}, [], []   # pin_points: (point, ref, number); named: (point, net name)
    for inst in _children(tree, "symbol"):
        lib_id = str((_child(inst, "lib_id") or [None, ""])[1])
        sym = libs.get(lib_id)
        at = _child(inst, "at") or ["at", 0, 0, 0]
        X, Y = float(at[1]), float(at[2])
        rot = float(at[3]) if len(at) > 3 else 0.0
        mirror = str((_child(inst, "mirror") or [None, ""])[1])
        unit = int(float((_child(inst, "unit") or [None, 1])[1]))
        ref, value = _prop(inst, "Reference"), _prop(inst, "Value")
        if sym is None:
            warnings.append(f"{ref or lib_id}: symbol '{lib_id}' is not embedded in the file; skipped")
            continue
        pins = _extract_pins(sym)
        is_power = _child(sym, "power") is not None or lib_id.startswith("power:")
        if is_power:
            if lib_id.endswith(":PWR_FLAG") or value == "PWR_FLAG":
                continue
            for p in pins:
                named.append((_transform(p["x"], p["y"], X, Y, rot, mirror), value))
            continue
        if not ref or ref.startswith("#"):
            continue
        part = parts.setdefault(ref, {"ref": ref, "lib_id": lib_id, "value": value,
                                      "footprint": _prop(inst, "Footprint"),
                                      "symbol_footprint": _prop(sym, "Footprint"),
                                      "pins": {}, "dnp": False})
        part["footprint"] = part["footprint"] or _prop(inst, "Footprint")
        for p in pins:
            if p["number"]:
                part["pins"].setdefault(p["number"], {"number": p["number"], "name": p["name"], "type": p["type"]})
            if p.get("unit", 0) in (0, unit) and p["number"]:
                pin_points.append((_transform(p["x"], p["y"], X, Y, rot, mirror), ref, p["number"]))

    wires = []
    for w in _children(tree, "wire"):
        pts = [_pt(xy[1], xy[2]) for xy in _children(_child(w, "pts") or [], "xy")]
        wires += list(zip(pts, pts[1:]))
    for kind in ("label", "global_label", "hierarchical_label"):
        for lab in _children(tree, kind):
            at = _child(lab, "at")
            if at is not None:
                named.append((_pt(at[1], at[2]), str(lab[1])))

    # ---- union-find over every point that matters
    parent = {}

    def find(a):
        parent.setdefault(a, a)
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    ends = {p for seg in wires for p in seg}
    for a, b in wires:
        union(a, b)
    probes = ends | {p for p, *_ in pin_points} | {p for p, _ in named}
    for p in probes:
        find(p)
        for a, b in wires:
            if p != a and p != b and _on_segment(p, a, b):
                union(p, a)

    names = {}
    for p, name in named:
        names.setdefault(find(p), set()).add(name)
    # same name anywhere on the sheet = same net
    by_name = {}
    for root, ns in names.items():
        for n in ns:
            if n in by_name:
                union(root, by_name[n])
            by_name[n] = find(root)
    final_names = {}
    for root, ns in names.items():
        final_names.setdefault(find(root), set()).update(ns)

    groups = {}
    for p, ref, num in pin_points:
        groups.setdefault(find(p), []).append((ref, num))
    nets = {}
    for root, conns in groups.items():
        ns = sorted(final_names.get(root, []), key=lambda n: (n.startswith("Net-"), len(n), n))
        if ns:
            name = ns[0]
        else:
            if len(conns) < 2:
                continue  # an unconnected pin
            ref, num = sorted(conns)[0]
            name = f"Net-({ref}-Pad{num})"
        existing = nets.setdefault(name, [])
        for c in conns:
            if c not in existing:
                existing.append(c)
    for name in [n for n, c in nets.items() if len(c) < 2]:
        warnings.append(f"Net '{name}' reaches only one pin")
    return {"parts": list(parts.values()), "nets": nets, "warnings": warnings}
