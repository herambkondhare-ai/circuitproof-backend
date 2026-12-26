"""
Circuit design rules (design_rules.py)

KiCad's ERC checks pin types (an output driving an output, a power pin with no source). It cannot tell that a
crystal has no load capacitors, that an LED will burn out, or that a USB-C charger will never turn on VBUS.
These rules catch such mistakes:

  crystal          crystal on oscillator pins of a chip, with a ~5-33 pF load capacitor from each terminal to GND
  regulator-caps   linear regulator / LDO has a capacitor on its input and on its output
  led-resistor     every LED has a series resistor (100R-10k on a 3.3-5 V supply)
  usb-c            USB-C sink: 5.1k from CC1 and from CC2 to GND; both D+ pins and both D- pins tied together
  opamp-feedback   op-amp output reaches its inverting input (else it is a comparator)
  mosfet-gate      GPIO-driven N-MOSFET has a gate pull-down; an inductive load on the drain has a flyback diode

A rule that does not apply (no crystal, no LED ...) emits nothing; a rule that applies and is satisfied emits PASS,
so reports show what was checked. Pins may be named or numbered in the design (resolved through the KiCad symbol).
"""

import re

from design import is_ground_net
from readiness_rules import Board, _clean, _prefix, family

PASS, FAIL, WARN = "PASS", "FAIL", "WARN"


def _ohms(value):
    # imported lazily: circuitproof_core imports the rule modules, so a top-level import would be circular
    from circuitproof_core import parse_ohms
    try:
        return parse_ohms(value) if value else None
    except (ValueError, TypeError):
        return None


def parse_farads(value):
    """'22p', '22pF', '18 pF', '100nF', '4u7', '10uF/16V', '1µF' -> farads (None if not understood)."""
    s = str(value or "").strip().upper().replace("µ", "U").replace("μ", "U")
    s = re.split(r"[\s/,_]", s)[0] if s else ""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([PNUM])F?(\d*)F?", s)
    if not m:
        return None
    num, mult, tail = m.groups()
    if tail:
        if "." in num:
            return None
        num = f"{num}.{tail}"
    return float(num) * {"P": 1e-12, "N": 1e-9, "U": 1e-6, "M": 1e-3}[mult]


def _fmt_f(f):
    for unit, k in (("uF", 1e-6), ("nF", 1e-9), ("pF", 1e-12)):
        if f >= k:
            return f"{f / k:g}{unit}"
    return f"{f:g}F"


def _fmt_ohm(r):
    return f"{r / 1e3:g}k" if r >= 1e3 else f"{r:g}R"


PASSIVE_KINDS = {"R", "C", "L", "D", "LED", "FB"}


class Circuit(Board):
    """Board (from readiness_rules) plus part kinds, pin listing and two-terminal walking."""

    def __init__(self, design, comp_pins, symbol_pins, rails, prompt):
        super().__init__(design, comp_pins, symbol_pins, rails)
        self.prompt = prompt or ""
        self.comps = {c.reference: c for c in design.components}

    # ---------------------------------------------------------- parts
    def kind(self, ref):
        c = self.comps.get(ref)
        if c is None:
            return "other"
        lib, _, name = c.lib_id.partition(":")
        name_u, pre = name.upper(), _prefix(ref)
        if name_u.startswith("LED") or pre == "LED":
            return "LED"
        if re.match(r"^R(_|$)", name_u) or (pre == "R" and lib in ("Device", "")):
            return "R"
        if re.match(r"^(C|CP)(_|$)", name_u) or re.match(r"^C_POLARIZED", name_u) or (pre == "C" and lib == "Device"):
            return "C"
        if re.match(r"^(L|INDUCTOR)(_|$)", name_u):
            return "L"
        if re.match(r"^FERRITE", name_u) or pre == "FB":
            return "FB"
        if (pre == "D" and (lib in ("Device", "Diode") or re.match(r"^D(_|$)", name_u))) or lib == "Diode":
            return "D"
        return "other"

    def is_active(self, ref):
        """A chip, transistor or connector pin (something that can drive a net), not a passive or a power symbol."""
        return self.kind(ref) not in PASSIVE_KINDS and not ref.startswith("#") and _prefix(ref) != "Y"

    # ---------------------------------------------------------- pins
    def pins(self, ref):
        sym = self.symbol_pins.get(ref)
        if sym:
            return sym
        return [{"name": k, "number": k, "type": "", "unit": 0} for k in self.comp_pins.get(ref, {})]

    def pin_net(self, ref, p):
        """Net of one symbol pin, whether the design named it by number or by name."""
        conns = self.comp_pins.get(ref, {})
        if p.get("number") in conns:
            return conns[p["number"]]
        name = p.get("name") or ""
        if name and name != "~":
            same = [q for q in self.symbol_pins.get(ref, []) if (q.get("name") or "").upper() == name.upper()]
            units = {q.get("unit", 0) for q in same} - {0}
            if len(units) > 1 and p.get("unit", 0) not in (0, min(units)):
                return None  # a repeated name means the first unit; other units are addressed by number
            for k, net in conns.items():
                if k.upper() == name.upper() or (_clean(k) and _clean(k) == _clean(name)):
                    return net
        return None

    def key_name(self, ref, key):
        """Symbol name of a connection key (which may be a pin number)."""
        for p in self.symbol_pins.get(ref, []):
            if p.get("number") == key and p.get("name") not in ("", "~", None):
                return p["name"]
        return key

    def nets(self, ref):
        return list(dict.fromkeys(self.comp_pins.get(ref, {}).values()))

    def other_end(self, ref, net):
        ends = self.nets(ref)
        if net in ends and len(ends) == 2:
            return ends[0] if ends[1] == net else ends[1]
        return None

    def two_pin_on(self, net, kinds):
        """[(ref, other net)] for every two-terminal part of the given kinds with one end on `net`."""
        out = []
        for ref in dict.fromkeys(r for r, _ in self.net_members.get(net, [])):
            if self.kind(ref) in kinds:
                o = self.other_end(ref, net)
                if o:
                    out.append((ref, o))
        return out

    def members(self, net, exclude=()):
        return [(r, p) for r, p in self.net_members.get(net, []) if r not in exclude]

    def actives_on(self, net, exclude=()):
        return [f"{r}.{self.key_name(r, p)}" for r, p in self.members(net, exclude) if self.is_active(r)]

    def is_rail(self, net):
        v = self.voltage(net)
        return bool(v and v > 0)

    def value(self, ref):
        c = self.comps.get(ref)
        return (c.value or "") if c else ""

    def caps_to_ground(self, net):
        return [(r, parse_farads(self.value(r))) for r, o in self.two_pin_on(net, {"C"}) if is_ground_net(o)]


# ------------------------------------------------------------------ 1. crystal
OSC_PIN = re.compile(r"OSC|XTAL|XIN|XOUT|^X[IO12]$|^X(TAL)?[IO]$|^(PD0|PD1|PH0|PH1|PC14|PC15)$")
OSC_PIN_ATMEGA = re.compile(r"^(PB6|PB7)$")


def rule_crystal(c, F):
    out = []
    for comp in c.design.components:
        lib, _, name = comp.lib_id.partition(":")
        if lib.startswith(("Oscillator", "Resonator")) or "RESONATOR" in name.upper():
            continue  # active oscillators / resonators with built-in caps need no load caps
        if not ("CRYSTAL" in comp.lib_id.upper() or _prefix(comp.reference) == "Y"):
            continue
        ref = comp.reference
        terms = [n for n in dict.fromkeys(c.pin_net(ref, p) for p in c.pins(ref)) if n and not is_ground_net(n)]
        if len(terms) < 2:
            out.append(F("crystal", FAIL, f"{ref} is not connected on both terminals (connected: "
                                          f"{', '.join(terms) or 'none'}), so it cannot oscillate.", [ref],
                         f"Connect {ref}'s two terminals to the MCU's OSC_IN and OSC_OUT pins."))
            continue

        # where each terminal goes
        mcu_problems, mcu_pins = [], []
        for t in terms:
            chips = [(r, c.key_name(r, p)) for r, p in c.members(t, (ref,)) if c.is_active(r)]
            osc = [f"{r}.{n}" for r, n in chips
                   if OSC_PIN.search(_clean(n)) or (OSC_PIN_ATMEGA.match(_clean(n)) and family(c.comps[r]) in ("ATMEGA", "ATTINY"))]
            if osc:
                mcu_pins += osc
            elif chips:
                mcu_problems.append((WARN, f"terminal net '{t}' goes to {', '.join(f'{r}.{n}' for r, n in chips)}, "
                                           f"which is not an oscillator pin"))
            else:
                mcu_problems.append((FAIL, f"terminal net '{t}' reaches no chip"))
        for status, msg in mcu_problems:
            out.append(F("crystal", status, f"{ref}: {msg}.", [ref],
                         f"Wire {ref} between the MCU's oscillator pins (OSC_IN/OSC_OUT, XTAL1/XTAL2, XIN/XOUT)."))
        if not mcu_problems:
            out.append(F("crystal", PASS, f"{ref} is on oscillator pins {', '.join(mcu_pins)}.", [ref]))

        # load caps
        caps = {t: c.caps_to_ground(t) for t in terms}
        missing = [t for t in terms if not caps[t]]
        if missing:
            out.append(F("crystal", FAIL,
                         f"{ref} has no load capacitor to GND on {', '.join(repr(t) for t in missing)}: the "
                         f"oscillator may not start or will run off-frequency.", [ref],
                         f"Add a load capacitor (typically 12-22 pF, from the crystal's CL: C = 2*(CL - 3pF)) "
                         f"from each of {ref}'s terminals to GND."))
            continue
        chosen = [caps[t][0] for t in terms]
        refs = [ref] + [r for r, _ in chosen]
        odd = [f"{r} ('{c.value(r) or 'no value'}')" for r, f in chosen if f is None or not 5e-12 <= f <= 33e-12]
        vals = {f for _, f in chosen if f is not None}
        if odd:
            out.append(F("crystal", WARN, f"{ref} load capacitor value missing or outside 5-33 pF: {', '.join(odd)}.",
                         refs, "Use the value from the crystal's load capacitance: C = 2*(CL - 3pF), e.g. 18-22 pF "
                               "for CL = 12 pF."))
        elif len(vals) > 1:
            out.append(F("crystal", WARN, f"{ref} load capacitors differ ({', '.join(_fmt_f(v) for v in sorted(vals))}).",
                         refs, "Use two equal load capacitors."))
        else:
            out.append(F("crystal", PASS, f"{ref} has load capacitors {', '.join(r for r, _ in chosen)} "
                                          f"({_fmt_f(chosen[0][1])}) to GND on both terminals.", refs))
    return out


# ------------------------------------------------------------------ 2. regulator caps
REG_NAME = re.compile(r"AMS1117|LM1117|AP2112|LD1117|MCP1700|XC6206|LM7805|L78\d\d|(?<!\d)78\d\d|LM317|AP7361|"
                      r"RT9013|ME6211|TLV7\d\d|SPX3819|MIC5219|LP2985|HT7333|LDO", re.I)
REG_IN = re.compile(r"^(VI|VIN|IN|INPUT|V_IN|VIN\d|VCC_IN)$")
REG_OUT = re.compile(r"^(VO|VOUT|OUT|OUTPUT|V_OUT|VOUT\d)$")


def rule_regulator_caps(c, F):
    out = []
    for comp in c.design.components:
        lib, _, name = comp.lib_id.partition(":")
        if lib.startswith("Regulator_Switching") or not (lib.startswith("Regulator_Linear")
                                                          or REG_NAME.search(f"{name} {comp.value}")):
            continue
        ref = comp.reference
        sides = {"input": [], "output": []}
        for p in c.pins(ref):
            n = _clean(p.get("name") or p.get("number"))
            if REG_IN.match(n):
                sides["input"].append(p)
            elif REG_OUT.match(n) or (p.get("type") == "power_out" and not re.match(r"GND|VSS", n)):
                sides["output"].append(p)
        if not sides["input"] and not sides["output"]:
            continue
        is_78xx = bool(re.search(r"78\d\d|LM317", f"{name} {comp.value}", re.I))
        for side, pins in sides.items():
            nets = [n for n in dict.fromkeys(c.pin_net(ref, p) for p in pins) if n]
            if not nets:
                out.append(F("regulator-caps", WARN, f"{ref} {side} pin is not connected.", [ref],
                             f"Connect {ref}'s {side} and add a capacitor from it to GND."))
                continue
            caps = [x for n in nets for x in c.caps_to_ground(n)]
            if not caps:
                example = "10 uF" if side == "input" else ("100 nF" if is_78xx else "10-22 uF")
                out.append(F("regulator-caps", WARN,
                             f"{ref} ({comp.value or name}) has no {side} capacitor to GND on '{nets[0]}': the "
                             f"regulator may oscillate or drop out on load steps.", [ref],
                             f"Add a {example} capacitor from {ref}'s {side} ('{nets[0]}') to GND, close to the pin."))
                continue
            total = sum(f for _, f in caps if f)
            refs = [ref] + [r for r, _ in caps]
            if side == "output" and not is_78xx and all(f for _, f in caps) and total < 1e-6:
                out.append(F("regulator-caps", WARN,
                             f"{ref} output capacitance is only {_fmt_f(total)}; most LDOs need at least 1 uF "
                             f"(AMS1117: 22 uF) to be stable.", refs,
                             f"Add a 10 uF (or the datasheet's value) capacitor on '{nets[0]}' to GND."))
            else:
                out.append(F("regulator-caps", PASS, f"{ref} {side} '{nets[0]}' has "
                                                     f"{', '.join(r for r, _ in caps)} to GND.", refs))
    return out


# ------------------------------------------------------------------ 3. LED series resistor
def _led_pins(c, ref):
    a = k = None
    for p in c.pins(ref):
        n = _clean(p.get("name") or "")
        if n in ("A", "ANODE"):
            a = c.pin_net(ref, p)
        elif n in ("K", "CATHODE", "C"):
            k = c.pin_net(ref, p)
    if a is None and k is None:
        a, k = c.net_of(ref, "A") or c.net_of(ref, "2"), c.net_of(ref, "K") or c.net_of(ref, "1")
    return a, k


def _walk_leds(c, net, chain):
    """Follow a string of LEDs in series: a net holding only two LED pins leads on to the next LED."""
    while net:
        mem = c.net_members.get(net, [])
        others = [r for r, _ in mem if r not in chain]
        if len(mem) == 2 and len(others) == 1 and c.kind(others[0]) == "LED":
            chain.add(others[0])
            net = c.other_end(others[0], net)
        else:
            return net
    return net


def rule_led_resistor(c, F):
    out = []
    for comp in c.design.components:
        if c.kind(comp.reference) != "LED":
            continue
        ref = comp.reference
        a, k = _led_pins(c, ref)
        if a is None or k is None:
            if a or k:
                out.append(F("led-resistor", WARN, f"{ref} is connected on one side only.", [ref],
                             f"Connect both the anode and cathode of {ref}."))
            continue
        chain = {ref}
        a_end, k_end = _walk_leds(c, a, chain), _walk_leds(c, k, chain)
        series = []
        for side, opposite in ((a_end, k_end), (k_end, a_end)):
            if is_ground_net(side) or c.is_rail(side):
                continue
            rs = [(r, o) for r, o in c.two_pin_on(side, {"R"}) if o != opposite]
            if rs and not c.actives_on(side, chain):
                series += [(r, o, opposite) for r, o in rs]
        if series:
            r, r_other, opposite = series[0]
            ohms = _ohms(c.value(r))
            v = c.voltage(r_other) if c.is_rail(r_other) else (c.voltage(opposite) if c.is_rail(opposite) else None)
            v_eff = v or 3.3
            lo, hi = (100, 10e3) if v_eff <= 5.5 else ((v_eff - 2) / 0.02, (v_eff - 2) / 0.0005)
            if ohms is None:
                out.append(F("led-resistor", WARN, f"{ref} has series resistor {r} but its value "
                                                   f"('{c.value(r) or 'none'}') is not a resistance.", [ref, r],
                             f"Give {r} a value, e.g. 1k for ~1-2 mA from 3.3-5 V."))
            elif not lo <= ohms <= hi:
                out.append(F("led-resistor", WARN,
                             f"{ref} series resistor {r} = {_fmt_ohm(ohms)} is outside {_fmt_ohm(lo)}-{_fmt_ohm(hi)} "
                             f"for a {v_eff:g} V supply: the LED will be "
                             f"{'over-driven' if ohms < lo else 'very dim'}.", [ref, r],
                             f"Use R = (V - Vf) / I, e.g. 330R-1k for a 3.3-5 V supply."))
            else:
                out.append(F("led-resistor", PASS, f"{ref} is current-limited by {r} ({_fmt_ohm(ohms)}).", [ref, r]))
            continue
        drivers = [x for n in (a_end, k_end) if not is_ground_net(n) and not c.is_rail(n)
                   for x in c.actives_on(n, chain)]
        ends = {a_end, k_end}
        if any(is_ground_net(n) for n in ends) and any(c.is_rail(n) for n in ends):
            msg = f"{ref} is connected directly between '{a_end}' and '{k_end}' with no series resistor: it will burn out."
        elif drivers:
            msg = f"{ref} is driven directly by {', '.join(drivers)} with no series resistor: it overloads the pin."
        else:
            msg = f"{ref} has no series resistor ('{a_end}' to '{k_end}')."
        out.append(F("led-resistor", FAIL, msg, [ref], f"Put a 330R-1k resistor in series with {ref} "
                                                       f"(between the driver and the anode, or cathode and GND)."))
    return out


# ------------------------------------------------------------------ 4. USB-C
USB_SOURCE = re.compile(r"\b(usb host|host port|source|otg|dual[- ]role|drp|power bank)\b", re.I)
USB_GROUPS = {"D+": {"D+", "DP", "USB_DP", "D_P"}, "D-": {"D-", "DN", "DM", "USB_DM", "USB_DN", "D_N"}}
USB_NUM = {"D+": ("A6", "B6"), "D-": ("A7", "B7")}


def rule_usb_c(c, F):
    out = []
    for comp in c.design.components:
        if "USB_C" not in comp.lib_id.upper():
            continue
        ref = comp.reference
        pins = c.pins(ref)
        cc = {}
        for name in ("CC1", "CC2"):
            p = next((q for q in pins if _clean(q.get("name") or "") == name), None)
            cc[name] = c.pin_net(ref, p) if p else c.net_of(ref, name)
        has_cc = any(_clean(q.get("name") or "") in ("CC1", "CC2", "CC") for q in pins) or any(cc.values())
        if has_cc:
            unconnected = [n for n, net in cc.items() if net is None]
            if unconnected:
                out.append(F("usb-c", FAIL, f"{ref} {' and '.join(unconnected)} not connected: a USB-C charger or "
                                            f"host will not supply VBUS to this board.", [ref],
                             f"Add a 5.1k resistor from each of {ref}.CC1 and {ref}.CC2 to GND."))
            if cc["CC1"] and cc["CC1"] == cc["CC2"]:
                out.append(F("usb-c", WARN, f"{ref} CC1 and CC2 share one net ('{cc['CC1']}') and one resistor: "
                                            f"some chargers (and e-marked cables) misdetect this.", [ref],
                             f"Give CC1 and CC2 a separate 5.1k resistor to GND each."))
            for name, net in cc.items():
                if net is None or (name == "CC2" and net == cc["CC1"]):
                    continue
                ctrl = c.actives_on(net, (ref,))
                downs = [(r, _ohms(c.value(r))) for r, o in c.two_pin_on(net, {"R"}) if is_ground_net(o)]
                ups = [r for r, o in c.two_pin_on(net, {"R"}) if c.is_rail(o)]
                if ctrl:
                    out.append(F("usb-c", PASS, f"{ref} {name} goes to {', '.join(ctrl)} (CC/PD controller).", [ref]))
                elif downs:
                    r, ohms = downs[0]
                    if ohms and abs(ohms - 5100) / 5100 <= 0.03:
                        out.append(F("usb-c", PASS, f"{ref} {name} has a 5.1k pull-down ({r}): sink role.", [ref, r]))
                    else:
                        out.append(F("usb-c", WARN, f"{ref} {name} pull-down {r} is '{c.value(r) or 'no value'}', "
                                                    f"not 5.1k: chargers may not recognise the sink.", [ref, r],
                                     f"Set {r} to 5.1k (1%)."))
                elif ups and USB_SOURCE.search(c.prompt):
                    out.append(F("usb-c", PASS, f"{ref} {name} has a pull-up ({ups[0]}): source role.", [ref, ups[0]]))
                elif ups:
                    out.append(F("usb-c", WARN, f"{ref} {name} is pulled up by {ups[0]} (source role): a charger "
                                                f"will not supply VBUS to this board.", [ref, ups[0]],
                                 f"For a powered (sink) device, replace {ups[0]} with 5.1k from {name} to GND."))
                elif is_ground_net(net):
                    out.append(F("usb-c", FAIL, f"{ref} {name} is tied straight to GND (needs 5.1k): sources see "
                                                f"an invalid termination.", [ref],
                                 f"Put a 5.1k resistor between {ref}.{name} and GND."))
                else:
                    out.append(F("usb-c", FAIL, f"{ref} {name} (net '{net}') has no 5.1k pull-down: a USB-C "
                                                f"charger or host will not turn on VBUS.", [ref],
                                 f"Add a 5.1k resistor from {ref}.{name} to GND."))

        # D+/D- pairs: the receptacle has one of each on both sides of the plug
        for group, names in USB_GROUPS.items():
            gp = [p for p in pins if _clean(p.get("name") or "") in names]
            if not gp and not c.symbol_pins.get(ref):
                gp = [{"name": n, "number": n} for n in USB_NUM[group] if n in c.comp_pins.get(ref, {})]
            if len(gp) < 2:
                continue
            nets = {p.get("number"): c.pin_net(ref, p) for p in gp}
            used = {k: v for k, v in nets.items() if v}
            if not used:
                continue
            if len(used) == len(nets) and len(set(used.values())) == 1:
                out.append(F("usb-c", PASS, f"{ref} {group} pins {'/'.join(nets)} are tied together "
                                            f"('{next(iter(used.values()))}').", [ref]))
            else:
                loose = [k for k, v in nets.items() if not v]
                detail = (f"{'/'.join(loose)} not connected" if loose
                          else "on different nets: " + ", ".join(f"{k}={v}" for k, v in nets.items()))
                out.append(F("usb-c", WARN, f"{ref} {group} pins are {detail}: USB data works with the plug one "
                                            f"way round only.", [ref],
                             f"Tie {ref} {' and '.join(nets)} together on the same {group} net."))
    return out


# ------------------------------------------------------------------ 5. op-amp feedback
OPAMP_NAME = re.compile(r"LM358|LM324|TL07\d|TL08\d|MCP60\d\d|OPA\d|NE5532|LMV3\d\d|TLV\d|AD86\d\d|LM741|OP07", re.I)
OPAMP_INV = re.compile(r"^(-|−|[1-4A-D]?-IN[1-4A-D]?|[1-4A-D]?IN[1-4A-D]?-|IN-[1-4A-D]?|INM[1-4A-D]?|INN[1-4A-D]?|"
                       r"IN_N[1-4A-D]?)$")
OPAMP_OUT = re.compile(r"^([1-4A-D]?OUT[1-4A-D]?|VOUT[1-4A-D]?)$")
POWER_TYPES = ("power_in", "power_out")


def _tag(name):
    t = re.sub(r"OUT|IN|[-+_~−]|V", "", _clean(name))
    return t if re.fullmatch(r"[1-4A-D]", t) else ""


def rule_opamp_feedback(c, F):
    out = []
    comparator = bool(re.search(r"\bcomparators?\b", c.prompt, re.I))
    for comp in c.design.components:
        lib, _, name = comp.lib_id.partition(":")
        if not (lib.startswith("Amplifier_Operational") or OPAMP_NAME.search(f"{name} {comp.value}")):
            continue
        ref = comp.reference
        pins = [p for p in c.pins(ref) if p.get("type") not in POWER_TYPES]
        outs = [p for p in pins if p.get("type") == "output" or OPAMP_OUT.match(_clean(p.get("name") or ""))]
        invs = [p for p in pins if OPAMP_INV.match(_clean(p.get("name") or "").replace("−", "-"))
                or (p.get("name") or "") == "-"]
        units = {p.get("unit", 0) for p in outs}
        for o in outs:
            if len(outs) == 1:
                mine = invs
            elif len(units) > 1:
                mine = [p for p in invs if p.get("unit", 0) == o.get("unit", 0)]
            else:
                mine = [p for p in invs if _tag(p.get("name", "")) == _tag(o.get("name", ""))]
            label = ref + (f" unit {o.get('unit')}" if len(outs) > 1 else "")
            out_net = c.pin_net(ref, o)
            if not out_net and len(outs) == 1:  # KiCad names the output "~"; designs often call it OUT
                out_net = next((n for k, n in c.comp_pins.get(ref, {}).items() if OPAMP_OUT.match(_clean(k))), None)
            if not out_net or not mine:
                continue  # unused amplifier
            in_nets = [n for n in (c.pin_net(ref, p) for p in mine) if n]
            if not in_nets:
                out.append(F("opamp-feedback", WARN, f"{label} output drives '{out_net}' but its inverting input "
                                                     f"is unconnected (floating).", [ref],
                             f"Connect {ref}'s inverting input: to the output for a buffer, or through a "
                             f"resistor divider for gain."))
                continue
            path = _feedback_path(c, out_net, set(in_nets))
            if path is not None:
                how = "wired as a voltage follower" if not path else f"has feedback through {', '.join(path)}"
                out.append(F("opamp-feedback", PASS, f"{label} {how}.", [ref] + path))
            elif comparator:
                out.append(F("opamp-feedback", PASS, f"{label} has no negative feedback: used open-loop as the "
                                                     f"requested comparator.", [ref]))
            else:
                out.append(F("opamp-feedback", WARN,
                             f"{label} output ('{out_net}') never feeds back to its inverting input "
                             f"('{in_nets[0]}'): it works as a comparator, not an amplifier.", [ref],
                             f"Add a feedback resistor from '{out_net}' to '{in_nets[0]}' (and Rg to GND for gain), "
                             f"or use a comparator part if switching is intended."))
    return out


def _feedback_path(c, out_net, in_nets):
    """[] for a direct wire, [parts] for a path of up to two passives, None for no feedback."""
    if out_net in in_nets:
        return []
    frontier, seen = [(out_net, [])], {out_net}
    for _ in range(2):
        nxt = []
        for net, path in frontier:
            for r, o in c.two_pin_on(net, {"R", "C", "D", "L"}):
                if o in in_nets:
                    return path + [r]
                if o not in seen and not is_ground_net(o) and not c.is_rail(o) and not c.actives_on(o):
                    seen.add(o)
                    nxt.append((o, path + [r]))
        frontier = nxt
    return None


# ------------------------------------------------------------------ 6. MOSFET gate / flyback
PMOS = re.compile(r"PMOS|P[-_]?CH|BSS84|AO340[17]|AO3415|IRF9|DMP|SI230[15]|SI2343|FQP\d+P|NDS0610|IRLML6401|"
                  r"IRLML9301|FDN3\d\dP|TP0610", re.I)
INDUCTIVE = re.compile(r"MOTOR|RELAY|SOLENOID|COIL|VALVE|PUMP|FAN", re.I)
INDUCTIVE_PROMPT = re.compile(r"\b(motors?|relays?|solenoids?|coils?|valves?|pumps?)\b", re.I)


def _inductive(c, ref):
    comp = c.comps.get(ref)
    if not comp:
        return False
    lib = comp.lib_id.partition(":")[0]
    return (_prefix(ref) in ("K", "M") or lib.startswith(("Motor", "Relay"))
            or bool(INDUCTIVE.search(f"{comp.lib_id} {comp.value}")))


def rule_mosfet_gate(c, F):
    out = []
    for comp in c.design.components:
        lib, _, name = comp.lib_id.partition(":")
        if not (lib.startswith("Transistor_FET") or re.match(r"Q_[NP]MOS", name, re.I)):
            continue
        if PMOS.search(f"{name} {comp.value}"):
            continue
        ref = comp.reference
        g, d, s = (c.net_of(ref, x) for x in ("G", "D", "S"))
        if g is None and d is None:
            continue

        # gate pull-down when driven from a GPIO
        if g and not is_ground_net(g) and not c.is_rail(g):
            series = [(r, o) for r, o in c.two_pin_on(g, {"R"}) if c.actives_on(o, (ref,))
                      and not is_ground_net(o) and not c.is_rail(o) and o != s]
            drivers = c.actives_on(g, (ref,)) or [x for r, o in series for x in c.actives_on(o, (ref,))]
            if drivers:
                series_refs = {r for r, _ in series}
                down = [r for r, o in c.two_pin_on(g, {"R"}) if r not in series_refs and (o == s or is_ground_net(o))]
                down += [r for _, o in series for r, o2 in c.two_pin_on(o, {"R"})
                         if r not in series_refs and is_ground_net(o2)]
                if down:
                    out.append(F("mosfet-gate", PASS, f"{ref} gate (driven by {', '.join(drivers)}) has pull-down "
                                                      f"{down[0]}.", [ref, down[0]]))
                else:
                    out.append(F("mosfet-gate", WARN,
                                 f"{ref} gate is driven by {', '.join(drivers)} with no pull-down: while the MCU "
                                 f"is in reset or booting the gate floats and the load can switch on.", [ref],
                                 f"Add a 10k-100k resistor from {ref}.G to {s or 'GND'} (source)."))

        # flyback diode for inductive loads on the drain
        if not d or is_ground_net(d):
            continue
        loads = [r for r, _ in c.members(d, (ref,)) if _inductive(c, r)]
        if not loads and INDUCTIVE_PROMPT.search(c.prompt):
            loads = [r for r, _ in c.members(d, (ref,))
                     if _prefix(r) in ("J", "P", "CN", "CONN", "X") or c.comps[r].lib_id.startswith("Connector")]
        if not loads:
            continue
        load_nets = {n for r in loads for n in c.nets(r) if n != d}
        good, reversed_, clamp = [], [], []
        for r, _ in c.two_pin_on(d, {"D"}):
            an, kn = c.net_of(r, "A"), c.net_of(r, "K")
            if an == d and kn and (kn in load_nets or c.is_rail(kn)):
                good.append(r)
            elif kn == d and an and (an in load_nets or c.is_rail(an)):
                reversed_.append(r)
            elif kn == d and an and (an == s or is_ground_net(an)) or re.search(r"ZENER|TVS", c.comps[r].lib_id, re.I):
                clamp.append(r)
        loads_s = ", ".join(loads)
        if good or clamp:
            r = (good or clamp)[0]
            how = "flyback diode" if good else "clamp diode"
            out.append(F("mosfet-gate", PASS, f"{ref} drives inductive load {loads_s} with {how} {r}.", [ref, r]))
        elif reversed_:
            out.append(F("mosfet-gate", FAIL, f"Flyback diode {reversed_[0]} across {loads_s} is reversed: it "
                                              f"short-circuits the supply when {ref} turns on.", [ref, reversed_[0]],
                         f"Turn {reversed_[0]} round: anode to {ref}'s drain ('{d}'), cathode to the supply."))
        else:
            out.append(F("mosfet-gate", WARN,
                         f"{ref} switches inductive load {loads_s} on '{d}' with no flyback diode: the turn-off "
                         f"spike can destroy {ref}.", [ref] + loads,
                         f"Add a diode (1N4148 / 1N5819 / 1N4007) across {loads_s}: anode to '{d}', cathode to "
                         f"the load's supply."))
    return out


def all_rules(design, comp_pins, symbol_pins, rails, prompt, finding_cls):
    c = Circuit(design, comp_pins, symbol_pins, rails, prompt)
    out = []
    for rule in (rule_crystal, rule_regulator_caps, rule_led_resistor, rule_usb_c, rule_opamp_feedback,
                 rule_mosfet_gate):
        out += rule(c, finding_cls)
    return out
