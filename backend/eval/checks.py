"""
Checklist checks for the model test set (checks.py)

Each check looks at a finished Design and answers one yes/no question a reviewer would ask
("is every I2C line pulled up?", "does the crystal have load caps to GND?"). They are deliberately
independent of the referee, so a model cannot pass a check just because the referee is lenient.

pins_of(ref) -> list of KiCad pins {"number", "name", "type"} for a part, from the symbol library.
"""

import re

from design import is_ground_net, rail_voltage


class View:
    """Who connects to what, with pins resolved to their real KiCad name and number."""

    def __init__(self, design, pins_of, match_pins):
        self.d = design
        self.comps = {c.reference: c for c in design.components}
        self.net_of = {}            # (ref, pin name or number, upper-cased) -> net
        self.members = {}           # net -> [(ref, pin dict)]
        for n in design.nets:
            for ref, key in n.connections:
                for p in match_pins(pins_of(ref), str(key)) or [{"number": str(key), "name": str(key), "type": ""}]:
                    self.members.setdefault(n.net, []).append((ref, p))
                    for k in (p["number"], p["name"]):
                        if k:
                            self.net_of[(ref, k.upper())] = n.net
        self.pins_of = pins_of

    def find(self, pattern):
        rx = re.compile(pattern, re.I)
        return [c for c in self.d.components if rx.search(c.lib_id) or rx.search(c.value or "")]

    def kind(self, ref):
        c = self.comps[ref]
        lib = c.lib_id.split(":")[-1]
        if re.match(r"^(R|R_Small|R_US)$", lib):
            return "R"
        if re.match(r"^(C|C_Small|C_Polarized\w*|CP\w*)$", lib):
            return "C"
        if lib.startswith("LED"):
            return "LED"
        return "other"

    def other_end(self, ref, net):
        """For a 2-pin part with one end on `net`: the net of its other end."""
        ends = [n for (r, _), n in self.net_of.items() if r == ref]
        ends = list(dict.fromkeys(ends))
        if net in ends and len(ends) == 2:
            return ends[0] if ends[1] == net else ends[1]
        return None

    def passives_between(self, net, kind):
        """Other-end nets of every part of `kind` (R / C) touching `net`."""
        out = []
        for ref, _ in self.members.get(net, []):
            if ref in self.comps and self.kind(ref) == kind:
                o = self.other_end(ref, net)
                if o:
                    out.append((ref, o))
        return out

    def pin_net(self, ref, name):
        return self.net_of.get((ref, name.upper()))


def _pos_rail(net):
    v = rail_voltage(net)
    return v is not None and v > 0


# ------------------------------------------------------------------ checks: (view, findings, *args) -> (ok, note)
def part(v, findings, pattern):
    hits = v.find(pattern)
    return bool(hits), ", ".join(c.reference for c in hits) or f"no part matching {pattern}"


def count(v, findings, prefix_pattern, n):
    rx = re.compile(rf"^({prefix_pattern})\d", re.I)
    got = sum(1 for c in v.d.components if rx.match(c.reference))
    return got >= int(n), f"{got} found, {n} wanted"


def decoupled(v, findings):
    bad = [f.message for f in findings if f.rule == "decoupling" and f.status in ("FAIL", "WARN")]
    return not bad, "; ".join(bad)[:200] or "every supply pin has a capacitor"


def i2c_pullups(v, findings):
    lines = [n for n in v.members if re.search(r"SDA|SCL", n, re.I)]
    if not lines:
        return False, "no SDA/SCL nets"
    missing = [n for n in lines if not any(_pos_rail(o) for _, o in v.passives_between(n, "R"))]
    return not missing, f"no pull-up on {', '.join(missing)}" if missing else f"{len(lines)} lines pulled up"


def crystal_caps(v, findings):
    xtals = [c for c in v.d.components if re.search(r"Crystal|Resonator", c.lib_id, re.I)]
    if not xtals:
        return False, "no crystal"
    problems = []
    for x in xtals:
        nets = {n for (r, _), n in v.net_of.items() if r == x.reference and not is_ground_net(n)}
        for net in nets:
            if not any(is_ground_net(o) for _, o in v.passives_between(net, "C")):
                problems.append(f"{x.reference} net {net} has no load cap to GND")
        if len(nets) < 2:
            problems.append(f"{x.reference} is not connected on both pins")
    return not problems, "; ".join(problems) or "load caps to GND on both pins"


def led_series_r(v, findings):
    leds = [c for c in v.d.components if v.kind(c.reference) == "LED"]
    if not leds:
        return False, "no LED"
    bad = []
    for led in leds:
        nets = list(dict.fromkeys(n for (r, _), n in v.net_of.items() if r == led.reference))
        if not any(v.passives_between(n, "R") for n in nets if not is_ground_net(n) and not _pos_rail(n)):
            bad.append(led.reference)
    return not bad, f"no series resistor for {', '.join(bad)}" if bad else f"{len(leds)} LED(s) current-limited"


def reg_caps(v, findings, pattern):
    regs = v.find(pattern)
    if not regs:
        return False, f"no {pattern}"
    bad = []
    for reg in regs:
        rails = {n for (r, _), n in v.net_of.items() if r == reg.reference and _pos_rail(n)}
        for net in rails:
            if not any(is_ground_net(o) for _, o in v.passives_between(net, "C")):
                bad.append(f"{reg.reference} {net}")
        if len(rails) < 2:
            bad.append(f"{reg.reference} input or output not on a named rail")
    return not bad, "; ".join(bad) or "input and output capacitors present"


def pin_pulled_up(v, findings, part_pattern, pin):
    for c in v.find(part_pattern):
        net = v.pin_net(c.reference, pin)
        if net is None:
            return False, f"{c.reference} {pin} not connected"
        if _pos_rail(net) or any(_pos_rail(o) for _, o in v.passives_between(net, "R")):
            return True, f"{c.reference} {pin} pulled up"
        return False, f"{c.reference} {pin} on {net} without a pull-up"
    return False, f"no part matching {part_pattern}"


def pin_pulled_down(v, findings, part_pattern, pin):
    for c in v.find(part_pattern):
        net = v.pin_net(c.reference, pin)
        if net is None:
            return False, f"{c.reference} {pin} not connected"
        if is_ground_net(net) or any(is_ground_net(o) for _, o in v.passives_between(net, "R")):
            return True, f"{c.reference} {pin} pulled down"
        return False, f"{c.reference} {pin} on {net} is not pulled down"
    return False, f"no part matching {part_pattern}"


def usb_c_cc(v, findings):
    for c in v.find(r"USB_C"):
        bad = []
        for cc in ("CC1", "CC2"):
            net = v.pin_net(c.reference, cc)
            if net is None or not any(is_ground_net(o) for _, o in v.passives_between(net, "R")):
                bad.append(cc)
        return not bad, f"{', '.join(bad)} without 5.1k to GND" if bad else "CC1/CC2 pulled down"
    return False, "no USB-C connector"


def opamp_feedback(v, findings):
    amps = v.find(r"Amplifier_Operational|MCP600|LM358|TL07|OPA")
    if not amps:
        return False, "no op-amp"
    for a in amps:
        pins = v.pins_of(a.reference)
        outs = [p for p in pins if p["type"] == "output"]
        for o in outs:
            out_net = v.pin_net(a.reference, o["number"])
            if not out_net:
                continue
            # an inverting input of the same unit reached through a resistor or capacitor from the output
            minus = [p for p in pins if p["name"].startswith("-") and p.get("unit") == o.get("unit")]
            for m in minus:
                in_net = v.pin_net(a.reference, m["number"])
                if in_net == out_net:
                    return True, f"{a.reference} wired as a follower"
                if in_net and any(o2 == in_net for _, o2 in v.passives_between(out_net, "R") +
                                  v.passives_between(out_net, "C")):
                    return True, f"{a.reference} has a feedback network"
    return False, "op-amp output never feeds back to its inverting input (it is a comparator)"


def pin_grounded(v, findings, part_pattern, pin):
    """A pin tied straight to GND (a 555's GND pin, a low-side MOSFET's source)."""
    hits = v.find(part_pattern)
    if not hits:
        return False, f"no part matching {part_pattern}"
    c = hits[0]
    net = v.pin_net(c.reference, pin)
    if net is None:
        return False, f"{c.reference} {pin} not connected"
    return is_ground_net(net), f"{c.reference} {pin} on {net}"


def flyback_diode(v, findings, load_pattern):
    """A diode connected straight across an inductive load (motor, relay coil, solenoid)."""
    loads = v.find(load_pattern)
    if not loads:
        return False, f"no part matching {load_pattern}"
    diodes = [c for c in v.d.components
              if re.match(r"^(D|D_\w*|Diode\w*|1N\d+\w*)$", c.lib_id.split(":")[-1], re.I)
              or re.search(r"1N400\d|1N4148|1N58\d\d|SS1\d|SS3\d|B5819", c.value or "", re.I)]
    if not diodes:
        return False, "no diode"
    for load in loads:
        load_nets = {n for (r, _), n in v.net_of.items() if r == load.reference}
        if len(load_nets) < 2:
            continue
        for d in diodes:
            d_nets = {n for (r, _), n in v.net_of.items() if r == d.reference}
            if len(d_nets) == 2 and d_nets <= load_nets:
                return True, f"{d.reference} across {load.reference}"
    return False, f"no diode across {', '.join(c.reference for c in loads)}"


def net_count(v, findings, pattern, n):
    """At least n distinct nets whose names match pattern (e.g. the SCK/MOSI/MISO/CS lines of an SPI bus)."""
    rx = re.compile(pattern, re.I)
    names = sorted(name for name in v.members if rx.search(name))
    return len(names) >= int(n), f"{len(names)} matching ({', '.join(names)[:120]}), {n} wanted"


CHECKS = {f.__name__: f for f in (part, count, decoupled, i2c_pullups, crystal_caps, led_series_r, reg_caps,
                                  pin_pulled_up, pin_pulled_down, usb_c_cc, opamp_feedback, pin_grounded,
                                  flyback_diode, net_count)}


def expect_problems(expect):
    """Problems with one prompt's `expect` list: unknown check names or the wrong number of arguments."""
    import inspect
    problems = []
    if not isinstance(expect, list) or not expect:
        return ["'expect' must be a non-empty list of [check_name, args...]"]
    for item in expect:
        if not isinstance(item, list) or not item or not isinstance(item[0], str):
            problems.append(f"{item!r} is not [check_name, args...]")
            continue
        name, *args = item
        if name not in CHECKS:
            problems.append(f"unknown check '{name}' (known: {', '.join(sorted(CHECKS))})")
            continue
        params = list(inspect.signature(CHECKS[name]).parameters.values())[2:]
        if len(args) != len(params):
            problems.append(f"check '{name}' takes {len(params)} argument(s) "
                            f"({', '.join(p.name for p in params) or 'none'}), got {len(args)}")
        elif name in ("count", "net_count") and not str(args[-1]).isdigit():
            problems.append(f"check '{name}': the last argument must be a whole number")
    return problems


def run_checks(design, findings, expect, pins_of, match_pins):
    v = View(design, pins_of, match_pins)
    out = []
    for item in expect:
        name, *args = item
        try:
            ok, note = CHECKS[name](v, findings, *args)
        except Exception as e:  # noqa: BLE001  a check bug must not crash a long run
            ok, note = False, f"check error: {e!r}"
        out.append({"check": " ".join([name, *map(str, args)]), "ok": bool(ok), "note": note})
    return out
