"""
Glue between the CircuitProof pipeline and the PCB generator (pcb_service.py)

netlist_from_design()     a planner/referee Design + the KiCad symbol library -> board netlist
netlist_from_schematic()  an uploaded .kicad_sch -> board netlist (kicad-cli netlist when installed, else built-in)
make_board()              board netlist -> .kicad_pcb, SVG preview, fabrication zip, PCB report
"""

import os
import threading

from fabrication import kicad_drc, make_package
from footprints import FootprintLibrary, choose_footprint, default_footprint
from generator import SchematicSynthesizer, _child, _children
from pcb import PCBError, Rules, generate_pcb
from sch_import import read_schematic

_fplib = None
_fplib_lock = threading.Lock()
# Routing is CPU-heavy: at most this many boards at once on the server.
board_slots = threading.BoundedSemaphore(int(os.getenv("CP_PCB_CONCURRENCY", "2")))


def footprint_library():
    global _fplib
    with _fplib_lock:
        if _fplib is None:
            _fplib = FootprintLibrary([os.getenv("CP_FOOTPRINT_DIR")])
        return _fplib


def _symbol_prop(sexpr, name):
    for p in _children(sexpr or [], "property"):
        if len(p) > 2 and str(p[1]) == name:
            return str(p[2])
    return ""


def _symbol_footprint(sexpr):
    return _symbol_prop(sexpr, "Footprint")


def _schematic_fp_filters(path):
    """lib_id -> ki_fp_filters of the symbols embedded in a .kicad_sch ({} when unreadable)."""
    from generator import parse_sexpr
    try:
        with open(path, encoding="utf-8") as f:
            tree = parse_sexpr(f.read())
    except Exception:  # noqa: BLE001
        return {}
    return {str(s[1]): _symbol_prop(s, "ki_fp_filters")
            for s in _children(_child(tree, "lib_symbols") or [], "symbol") if len(s) > 1}


def fill_default_footprints(netlist, filters=None):
    """Parts whose schematic names no footprint: choose one from the part name / value / ki_fp_filters when that
    is better than the plain lib_id default the footprint library would apply (kept in symbol_footprint, which
    the board generator uses when the instance has no footprint). Parts that name one are left alone."""
    for p in netlist["parts"]:
        if (p.get("footprint") or "").strip() or (p.get("symbol_footprint") or "").strip():
            continue
        pins = list((p.get("pins") or {}).keys())
        choice = choose_footprint(p.get("lib_id", ""), p.get("value", ""), pins,
                                  (filters or {}).get(p.get("lib_id", ""), ""))
        if choice and choice != default_footprint(p.get("lib_id", ""), pins):
            p["symbol_footprint"] = choice
    return netlist


def netlist_from_design(design, lib):
    """design: design.Design; lib: generator.SymbolLibrary"""
    parts, nets = [], {}
    pins_of, filters = {}, {}
    for c in design.components:
        info = lib.get(c.lib_id)
        pins = {}
        for p in info["pins"]:
            if p["number"]:
                pins.setdefault(p["number"], {"name": p["name"], "type": p["type"]})
        pins_of[c.reference] = info["pins"]
        filters[c.lib_id] = _symbol_prop(info["sexpr"], "ki_fp_filters")
        parts.append({"ref": c.reference, "lib_id": c.lib_id, "value": c.value, "footprint": c.footprint,
                      "symbol_footprint": _symbol_footprint(info["sexpr"]), "pins": pins, "block": c.block})
    for n in design.nets:
        conns = nets.setdefault(n.net, [])
        for ref, key in n.connections:
            for p in SchematicSynthesizer._match_pins(pins_of.get(ref, []), str(key)):
                if (ref, p["number"]) not in conns:
                    conns.append((ref, p["number"]))
    return fill_default_footprints({"parts": parts, "nets": nets, "warnings": []}, filters)


def netlist_from_kicad_netlist(text):
    """Board netlist from KiCad's own netlist export (kicadsexpr): follows hierarchical sheets and buses."""
    from generator import parse_sexpr
    tree = parse_sexpr(text)
    parts, nets = {}, {}
    for comp in _children(_child(tree, "components") or [], "comp"):
        ref = str(_child(comp, "ref")[1])
        if ref.startswith("#"):
            continue
        val, fp, src = _child(comp, "value"), _child(comp, "footprint"), _child(comp, "libsource")
        lib_id = ""
        if src:
            lib, part = _child(src, "lib"), _child(src, "part")
            lib_id = f"{lib[1] if lib else ''}:{part[1] if part else ''}"
        parts[ref] = {"ref": ref, "lib_id": lib_id, "value": str(val[1]) if val else "",
                      "footprint": str(fp[1]) if fp else "", "symbol_footprint": "", "pins": {}}
    for net in _children(_child(tree, "nets") or [], "net"):
        name = str(_child(net, "name")[1]).rstrip("/").split("/")[-1] or "net"
        conns = []
        for node in _children(net, "node"):
            ref, pin = str(_child(node, "ref")[1]), str(_child(node, "pin")[1])
            if ref not in parts:
                continue
            func, ptype = _child(node, "pinfunction"), _child(node, "pintype")
            parts[ref]["pins"].setdefault(pin, {"name": str(func[1]) if func else "",
                                                "type": str(ptype[1]).split("+")[0] if ptype else ""})
            if (ref, pin) not in conns:
                conns.append((ref, pin))
        if conns:
            key = name
            while key in nets:
                key += "_"
            nets[key] = conns
    return {"parts": list(parts.values()), "nets": nets, "warnings": []}


def netlist_from_schematic(path, use_kicad_cli=True):
    """kicad-cli's netlist when installed (exact, hierarchical), else the built-in single-sheet reader."""
    with open(path, encoding="utf-8") as f:
        own = read_schematic(f.read())
    filters = _schematic_fp_filters(path)
    if use_kicad_cli:
        try:
            from scan_project import export_netlist
            net = netlist_from_kicad_netlist(export_netlist(path))
        except Exception:  # noqa: BLE001  kicad-cli missing or failed: the built-in reader's result stands
            return fill_default_footprints(own, filters)
        # connectivity from KiCad, symbol facts (footprint property, every pin) from the file's embedded symbols
        mine = {p["ref"]: p for p in own["parts"]}
        for p in net["parts"]:
            m = mine.get(p["ref"])
            if m:
                p["symbol_footprint"] = m["symbol_footprint"]
                p["footprint"] = p["footprint"] or m["footprint"]
                p["pins"] = {**m["pins"], **p["pins"]}
        return fill_default_footprints(net, filters)
    return fill_default_footprints(own, filters)


def rules_from_options(opts):
    r = Rules()
    for key, lo, hi in (("track", 0.1, 1.0), ("clearance", 0.1, 0.6), ("power_track", 0.2, 2.0),
                        ("via_size", 0.4, 1.2), ("via_drill", 0.2, 0.8), ("route_time_s", 5, 90)):
        if key in (opts or {}):
            try:
                setattr(r, key, min(hi, max(lo, float(opts[key]))))
            except (TypeError, ValueError):
                pass
    if "mounting_holes" in (opts or {}):
        r.mounting_holes = bool(opts["mounting_holes"])
    hs = str((opts or {}).get("hole_size", "")).strip().upper()
    if hs in ("M2", "M3"):
        r.hole_size = hs
    elif hs == "NONE":
        r.mounting_holes = False
    layers = str((opts or {}).get("layers", "auto")).strip().lower()
    if layers in ("1", "2", "4"):
        r.layers = int(layers)
    elif layers in ("top", "2top", "top_only"):            # 2 layers, every track on top
        r.layers, r.top_only = 2, True
    r.via_drill = min(r.via_drill, r.via_size - 0.2)
    return r


def _layer_lines(st):
    n = st.get("layers", 2)
    what = {1: "1 layer (single-sided)", 2: "2 layers", 4: "4 layers"}.get(n, f"{n} layers")
    if n == 2 and st.get("top_only"):
        what = "2 layers, every track on the top layer"
    out = ["## Layer stack", "", f"- **{what}**: {st.get('layer_reason', '')}"]
    if n == 4:
        out.append(f"- Stack: top signals / inner 1 GND plane / inner 2 {st.get('power_plane') or 'power'} plane / "
                   "bottom signals")
    return out + [""]


def _fab_lines(st):
    fab = st.get("fabrication")
    if not fab:
        return []
    out = [f"## Manufacturability ({fab['house']}, {fab['layers']} layers)", "",
           f"- Verdict: **{'ready to order' if fab['ok'] else 'fix before ordering'}**", "",
           "| Check | This board | Limit | |", "|---|---|---|---|"]
    out += [f"| {c['check']} | {c['value']} | {c['limit']} | {'OK' if c['ok'] else 'CHECK'} |" for c in fab["checks"]]
    q = st.get("track_quality") or {}
    if q.get("cleaned"):
        out.append("")
        out.append("- Track clean-up: " + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in q["cleaned"].items()))
    return out + [""]


def _si_lines(si):
    if not si:
        return []
    out = ["## Signal integrity", "",
           f"- Verdict: **{si['verdict']}**" + (": " + "; ".join(si["risks"]) if si["risks"] else ""),
           ("- Fast nets: " + ", ".join(si["fast_nets"]) + " (routed first, kept further from other nets)"
            if si["fast_nets"] else "- Fast nets (clocks, SPI, USB, crystals): none on this board"),
           f"- Bottom-layer signal/power track: {si['bottom_track_mm']} mm"
           + (" (" + ", ".join(f"{n} {v}" for n, v in si["bottom_by_net"].items()) + ")" if si["bottom_by_net"] else "")
           + ": every bottom track cuts the ground plane under it",
           f"- Top-layer signals crossing a cut in the plane: {si['plane_cut_crossings']}"]
    if si["coupled_pairs"]:
        out.append("- Parallel runs closer than 3x track width: " + ", ".join(
            f"{p['nets'][0]}/{p['nets'][1]} {p['parallel_mm']} mm" + (" (fast)" if p["fast"] else "")
            for p in si["coupled_pairs"]))
    else:
        out.append("- Parallel runs closer than 3x track width: none longer than 3 mm")
    return out


def _plane_line(gp):
    if not gp:
        return "- Ground plane: none (no ground net)"
    if not gp.get("filled"):
        return f"- Ground plane: {gp['net']} pour outline only (press B in KiCad to fill it)"
    area = ", ".join(f"{k} {v} mm²" for k, v in gp.get("area_mm2", {}).items())
    how = ("GND routed as tracks" if gp.get("gnd_as_tracks") else
           f"every SMD GND pad joined to the plane by its own via ({gp.get('pad_vias', 0)} vias, "
           f"{gp.get('gnd_track_mm', 0)} mm of GND stubs)")
    return (f"- Ground plane: **{gp['net']} filled on both layers** ({area}), {gp['stitching_vias']} stitching vias; "
            f"{how}")


def report_md(name, res, kicad):
    st = res["stats"]
    lines = [f"# CircuitProof PCB report: {name}", "",
             f"- Board: **{st['board_mm'][0]} x {st['board_mm'][1]} mm**, {st['layers']} layers, "
             f"{st['components']} parts, {st['nets']} nets",
             f"- Routed: **{st['routed']} / {st['connections']}** connections ({st['completion_pct']}%), "
             f"{st['tracks']} track segments, {st['vias']} vias, {st['track_length_mm']} mm of copper",
             f"- Clearance check (exact geometry): **{st['drc_violations']} violations**",
             f"- KiCad DRC: " + (f"{kicad['errors']} errors, {kicad['warnings']} warnings, "
                                f"{kicad['unconnected']} unconnected" if kicad else "not run (kicad-cli not found)"),
             f"- Footprints: {st['footprints']['library']} from KiCad libraries, {st['footprints']['generated']} "
             f"drawn from their KiCad names, {st['footprints']['generic']} generic placeholders",
             _plane_line(st.get("ground_plane")), ""] + _layer_lines(st) + _fab_lines(st) + \
        _si_lines(st.get("signal_integrity")) + ["",
             "## Rules", ""]
    lines += [f"- {k}: {v}" for k, v in res["rules"].items() if k not in ("seed",)]
    if kicad and kicad.get("items"):
        lines += ["", "## KiCad DRC findings", "", "| Severity | Type | Count | Example |", "|---|---|---|---|"]
        groups = {}
        for it in kicad["items"]:
            groups.setdefault((it.get("severity", ""), it.get("type", "")), []).append(it.get("description", ""))
        order = {"error": 0, "warning": 1}
        for (sev, typ), descs in sorted(groups.items(), key=lambda kv: (order.get(kv[0][0], 2), -len(kv[1]))):
            example = (descs[0] or "").replace("|", "/")[:140]
            lines.append(f"| {sev} | {typ} | {len(descs)} | {example} |")
    if res["unrouted"]:
        lines += ["", "## Still to route by hand", ""]
        lines += [f"- {u['net']}: {u['missing_links']} link(s) between " + " | ".join(", ".join(g) for g in u["pads"])
                  for u in res["unrouted"]]
    if res["notes"]:
        lines += ["", "## Notes", ""] + [f"- {n}" for n in res["notes"]]
    lines += ["", "## Placement", "", "| Ref | Value | Footprint | X (mm) | Y (mm) | Rot |", "|---|---|---|---|---|---|"]
    lines += [f"| {p['ref']} | {p['value']} | {p['footprint']} ({p['footprint_source']}) | {p['x']} | {p['y']} | "
              f"{p['rotation']} |" for p in res["placement"]]
    lines += ["", "Open the .kicad_pcb in KiCad 8/9 and run the DRC before ordering. The GND plane is already filled; press **B** to refill it after moving anything."]
    return "\n".join(lines) + "\n"


def make_board(netlist, name, out_dir, options=None, kicad_cli=None):
    rules = rules_from_options(options)
    board_path = os.path.join(out_dir, f"{name}.kicad_pcb")
    with board_slots:
        res = generate_pcb(netlist, board_path, project=name, rules=rules, fplib=footprint_library())
        kicad = kicad_drc(kicad_cli, board_path) if kicad_cli else None
        zip_path = os.path.join(out_dir, f"{name}_fabrication.zip")
        fab = make_package(res, board_path, zip_path, name, kicad_cli)
    svg_path = os.path.join(out_dir, f"{name}_pcb.svg")
    with open(svg_path, "w", encoding="utf-8") as f:
        f.write(res["svg"])
    rep_path = os.path.join(out_dir, f"{name}_pcb_report.md")
    with open(rep_path, "w", encoding="utf-8") as f:
        f.write(report_md(name, res, kicad))
    return {
        "status": "complete" if res["stats"]["unrouted"] == 0 and res["stats"]["drc_violations"] == 0
        and not (kicad or {}).get("errors") else "needs_review",
        "stats": res["stats"], "unrouted": res["unrouted"], "notes": netlist.get("warnings", []) + res["notes"],
        "placement": res["placement"], "rules": res["rules"], "kicad_drc": kicad,
        "gerber_writer": fab["gerber_writer"],
        "files": {"board": os.path.basename(board_path), "fabrication_zip": os.path.basename(zip_path),
                  "preview_svg": os.path.basename(svg_path), "report": os.path.basename(rep_path)},
        "svg": res["svg"],
    }


__all__ = ["PCBError", "make_board", "netlist_from_design", "netlist_from_schematic"]
