"""
Board readiness rules (readiness_rules.py)

KiCad's ERC only checks electrical rules. A schematic can pass ERC with 0 errors and still describe a board
that never starts, cannot be programmed, or has no power. These rules catch that:

  boot-pins     STM32 BOOT0 must not float (pulled to GND for normal boot)
  reset         reset/enable pins must not be held low; ESP32 EN needs an external pull-up
  programming   the MCU's programming pins (SWD, UART, ISP, USB) must reach a connector or a USB-UART chip
  power-source  every rail that powers a chip needs a source on the board: regulator, connector or battery
  coverage      every part number and feature named in the request must be in the design

Pin names come from the KiCad symbol when available (symbol_pins), so unconnected pins are seen too.
"""

import re

from design import is_ground_net, rail_voltage

PASS, FAIL, WARN = "PASS", "FAIL", "WARN"

MCU_NAME = re.compile(r"STM32|ESP32|RP2040|ATMEGA|ATTINY|PIC\d|NRF5|SAMD|GD32|CH32", re.I)
CONNECTOR_PREFIX = {"J", "P", "CN", "TP", "BT", "USB", "CONN", "X"}
USB_UART = re.compile(r"CH340|CH341|CP210|FT232|FT231|PL2303|CH9102", re.I)
DEV_BOARD = re.compile(r"Arduino|RaspberryPi_Pico|\bPico\b|DevKit|NodeMCU|WeMos|Feather|Teensy|XIAO", re.I)


def _prefix(ref):
    m = re.match(r"[A-Za-z#]+", ref)
    return m.group(0).upper() if m else ""


def _clean(pin):
    """'~{RESET}' -> 'RESET', 'nRST' stays 'NRST'."""
    return re.sub(r"[~{}/]", "", str(pin)).upper()


def _aliases(pin):
    """Every name a pin answers to: '~{RESET}/PC6' -> {'RESETPC6', 'RESET', 'PC6'}; 'TXD0/IO1' -> {.., 'TXD0', 'IO1'}."""
    raw = str(pin)
    return {_clean(raw)} | {_clean(part) for part in raw.split("/") if _clean(part)}


def _symbol(comp):
    return comp.lib_id.partition(":")[2] or comp.lib_id


def is_dev_board(comp):
    """A complete development board (Arduino, Pico, DevKit ...) that carries its own USB port, regulator and reset."""
    return comp.lib_id.startswith("MCU_Module:") or bool(DEV_BOARD.search(f"{_symbol(comp)} {comp.value}"))


# A connector whose value names the peripheral plugged into it is a load (an OLED module header), not a supply
# and not a programming port.
PERIPHERAL_HEADER = re.compile(r"OLED|LCD|DISPLAY|TFT|SCREEN|SENSOR|MODULE|BREAKOUT|SSD\d|ST77\d|ILI9|SH110|GPS|"
                               r"HC-?\d|NRF24|SD.?CARD|SERVO|MOTOR|RELAY|SPEAKER|MIC\b|ANTENNA|KEYPAD", re.I)


def is_peripheral_header(comp):
    return bool(comp and PERIPHERAL_HEADER.search(comp.value or ""))


def is_mcu(comp):
    lib, _, name = comp.lib_id.partition(":")
    return lib.startswith("MCU_") or bool(MCU_NAME.search(name)) or bool(MCU_NAME.search(comp.value or ""))


def family(comp):
    text = f"{comp.lib_id} {comp.value}".upper()
    for fam in ("STM32", "ESP32", "RP2040", "ATMEGA", "ATTINY"):
        if fam in text:
            return fam
    return "OTHER"


class Board:
    """Connectivity helpers shared by the rules."""

    def __init__(self, design, comp_pins, symbol_pins, rails):
        self.design, self.comp_pins, self.symbol_pins, self.rails = design, comp_pins, symbol_pins or {}, rails
        self.net_members = {n.net: [tuple(c) for c in n.connections] for n in design.nets}

    def pin_names(self, ref):
        sym = self.symbol_pins.get(ref)
        if sym:
            return [p["name"] for p in sym if p.get("name") not in ("", "~")]
        return list(self.comp_pins.get(ref, {}))

    def pin_type(self, ref, pin):
        for p in self.symbol_pins.get(ref, []):
            if pin in (p.get("name"), p.get("number")):
                return p.get("type", "")
        return ""

    def net_of(self, ref, pin):
        pins = self.comp_pins.get(ref, {})
        if pin in pins:
            return pins[pin]
        for p, net in pins.items():  # connection given by number, or by a differently written name
            if _clean(p) == _clean(pin):
                return net
            for sp in self.symbol_pins.get(ref, []):
                if sp.get("number") == p and _clean(sp.get("name")) == _clean(pin):
                    return net
        return None

    def voltage(self, net):
        return rail_voltage(net, self.rails) if net else None

    def through_resistor(self, net):
        """Nets reached from `net` through one resistor: [(resistor ref, other net)]."""
        out = []
        for ref, pin in self.net_members.get(net, []):
            if _prefix(ref) == "R":
                for p, other in self.comp_pins.get(ref, {}).items():
                    if other != net:
                        out.append((ref, other))
        return out

    def pulled_up(self, net):
        v = self.voltage(net)
        if v and v > 0:
            return "tied to " + net
        for r, other in self.through_resistor(net):
            v = self.voltage(other)
            if v and v > 0:
                return f"pulled up by {r} to {other}"
        return None

    def cap_to_ground(self, net):
        """A capacitor from this net to ground (reset / enable RC delay)."""
        for ref, _ in self.net_members.get(net, []) if net else []:
            if _prefix(ref) == "C" and any(is_ground_net(o) for p, o in self.comp_pins.get(ref, {}).items() if o != net):
                return ref
        return None

    def pulled_down(self, net):
        if net and is_ground_net(net):
            return "tied to " + net
        for r, other in self.through_resistor(net):
            if is_ground_net(other):
                return f"pulled down by {r}"
        return None

    def reaches_outside(self, net):
        """Is this net brought to a connector, test point or USB-UART chip?"""
        for ref, _ in self.net_members.get(net, []) if net else []:
            comp = self.design.component(ref)
            if comp and USB_UART.search(f"{comp.lib_id} {comp.value}"):
                return ref
            if is_peripheral_header(comp):
                continue
            if _prefix(ref) in CONNECTOR_PREFIX or (comp and comp.lib_id.startswith("Connector")):
                return ref
        return None


def _finding(cls, rule, status, message, refs, fix=""):
    return cls(rule, status, message, list(refs), fix)


# ------------------------------------------------------------------ rules
RESET_PINS = re.compile(r"^(NRST|RESET|RST|NRESET|EN|CHIP_EN|CHIP_PU|RUN|MCLR|NMCLR)$")


def _is_boot0(aliases):
    return any(a == "BOOT0" or a.startswith("BOOT0-") or a.endswith("-BOOT0") for a in aliases)


def rule_boot_and_reset(board, finding_cls):
    out = []
    for c in board.design.components:
        if not is_mcu(c):
            continue
        fam = family(c)
        for name in dict.fromkeys(board.pin_names(c.reference)):
            aliases = _aliases(name)
            net = board.net_of(c.reference, name)

            if _is_boot0(aliases):
                if net is None or len(board.net_members.get(net, [])) < 2 and not is_ground_net(net):
                    out.append(_finding(finding_cls, "boot-pins", FAIL,
                                        f"{c.reference} BOOT0 is floating, so the chip may start in its bootloader "
                                        f"instead of your program.", [c.reference],
                                        f"Pull {c.reference}.BOOT0 to GND with a 10k resistor."))
                elif board.pulled_down(net):
                    out.append(_finding(finding_cls, "boot-pins", PASS,
                                        f"{c.reference} BOOT0 {board.pulled_down(net)}: boots from flash.",
                                        [c.reference]))
                elif board.pulled_up(net):
                    out.append(_finding(finding_cls, "boot-pins", WARN,
                                        f"{c.reference} BOOT0 is {board.pulled_up(net)}: the chip always starts "
                                        f"in its bootloader.", [c.reference],
                                        "Pull BOOT0 to GND for normal start-up (keep a jumper to select bootloader)."))
                else:
                    out.append(_finding(finding_cls, "boot-pins", FAIL,
                                        f"{c.reference} BOOT0 (net '{net}') has no defined level.", [c.reference],
                                        f"Add a 10k resistor from '{net}' to GND."))

            elif any(RESET_PINS.match(a) for a in aliases) \
                    and board.pin_type(c.reference, name) not in ("output", "power_out"):
                if net is not None and is_ground_net(net):
                    out.append(_finding(finding_cls, "reset", FAIL,
                                        f"{c.reference} {name} is tied to {net}: the chip is held in reset forever.",
                                        [c.reference], f"Connect {name} to a 10k pull-up to the supply instead."))
                    continue
                up = board.pulled_up(net) if net else None
                # a decoupling capacitor on the supply rail is not an RC delay on the reset pin
                cap = board.cap_to_ground(net) if net and not (board.voltage(net) or 0) > 0 else None
                needs_external = fam == "ESP32" and aliases & {"EN", "CHIP_EN", "CHIP_PU"} and not is_dev_board(c)
                if is_dev_board(c) and not up:
                    out.append(_finding(finding_cls, "reset", PASS,
                                        f"{c.reference} {name}: the module has its own reset circuit.", [c.reference]))
                elif up and needs_external and not cap:
                    # Espressif's design guide: EN needs an RC delay so the chip starts after its supply is stable
                    out.append(_finding(finding_cls, "reset", WARN,
                                        f"{c.reference} {name} {up} but has no capacitor to GND: without the RC delay "
                                        f"the ESP32 can fail to start when the supply ramps slowly.", [c.reference],
                                        f"Add 100nF (1uF recommended) from {name} to GND; keep the 10k pull-up."))
                elif up:
                    out.append(_finding(finding_cls, "reset", PASS,
                                        f"{c.reference} {name} {up}" + (f", {cap} to GND." if cap else "."),
                                        [c.reference]))
                elif needs_external:
                    out.append(_finding(finding_cls, "reset", FAIL,
                                        f"{c.reference} {name} has no pull-up: the ESP32 will not start reliably.",
                                        [c.reference],
                                        f"Add a 10k pull-up from {name} to +3V3 and 100nF from {name} to GND."))
                elif cap:
                    out.append(_finding(finding_cls, "reset", PASS,
                                        f"{c.reference} {name} uses the chip's internal pull-up with {cap} to GND.",
                                        [c.reference]))
                else:
                    out.append(_finding(finding_cls, "reset", WARN,
                                        f"{c.reference} {name} relies on the chip's weak internal pull-up.",
                                        [c.reference],
                                        f"Add 100nF from {name} to GND (and a reset button) for reliable start-up."))
    return out


# Programming interfaces per family: any one complete set brought out is enough.
PROGRAMMING = {
    "STM32": [("SWD", ["PA13", "PA14"]), ("SWD", ["SWDIO", "SWCLK"]), ("UART bootloader", ["PA9", "PA10"])],
    "RP2040": [("SWD", ["SWDIO", "SWCLK"]), ("SWD", ["SWD", "SWCLK"]), ("USB", ["USB_DP", "USB_DM"])],
    "ESP32": [("UART", ["TXD0", "RXD0"]), ("UART", ["U0TXD", "U0RXD"]), ("UART", ["TXD", "RXD"]),
              ("UART", ["TX", "RX"]), ("USB", ["USB_D+", "USB_D-"])],
    # ISP needs RESET as well as MOSI/MISO/SCK; the serial bootloader needs the UART (and DTR on RESET for auto-reset)
    "ATMEGA": [("ISP", ["PB3", "PB4", "PB5", "RESET"]), ("serial bootloader", ["PD0", "PD1"])],
}
PROGRAMMING_FIX = {
    "STM32": "Add a 4-pin SWD header (3V3, SWDIO=PA13, SWCLK=PA14, GND).",
    "RP2040": "Add a 3-pin SWD header (SWDIO, SWCLK, GND) or a USB connector on USB_DP/USB_DM.",
    "ESP32": "Add a UART header (TXD0, RXD0, GND) or a USB-UART chip such as CH340.",
    "ATMEGA": "Add a 6-pin ISP header (MISO, SCK, MOSI, RESET, VCC, GND) or a serial header on PD0/PD1.",
}


def rule_programming(board, finding_cls):
    out = []
    for c in board.design.components:
        fam = family(c)
        if not is_mcu(c):
            continue
        pin_names = board.pin_names(c.reference)
        if is_dev_board(c):
            # A development board is programmed through its own USB socket; only say so when the symbol shows it.
            usb = next((n for n in pin_names if re.search(r"USB|VBUS", n, re.I)), None)
            if usb:
                out.append(_finding(finding_cls, "programming", PASS,
                                    f"{c.reference} is a development board programmed through its own USB port "
                                    f"(pin {usb}).", [c.reference]))
                continue
        if fam not in PROGRAMMING:
            continue
        names = {}
        for n in pin_names:  # 'TXD0/IO1' answers to TXD0 and IO1; '~{RESET}/PC6' to RESET
            for a in _aliases(n):
                names.setdefault(a, n)
        found = None
        for label, pins in PROGRAMMING[fam]:
            if not all(_clean(p) in names for p in pins):
                continue
            reached = [board.reaches_outside(board.net_of(c.reference, names[_clean(p)])) for p in pins]
            if all(reached):
                found = (label, sorted(set(reached)))
                break
        if found:
            out.append(_finding(finding_cls, "programming", PASS,
                                f"{c.reference} can be programmed over {found[0]} via {', '.join(found[1])}.",
                                [c.reference]))
        else:
            out.append(_finding(finding_cls, "programming", WARN,
                                f"{c.reference} has no programming connection: none of its programming pins reach "
                                f"a header or USB chip, so firmware cannot be loaded.", [c.reference],
                                PROGRAMMING_FIX[fam]))
    return out


SOURCE_NAME = re.compile(r"^(VO|VOUT|OUT|V_OUT|VOUT\d|SW|3V3OUT|VREG_VOUT)$", re.I)
# Nets that are supply rails even though their name carries no voltage
RAIL_NAME = re.compile(r"^\+?(VCC|VDD|VBAT|VBUS|VIN|VSYS|VMOT)(_\w+)?$", re.I)
LOAD_EXEMPT = {"R", "C", "L", "FB", "D", "LED", "TP", "JP"}


def _named_voltage(comp):
    """Fixed output voltage a regulator's name or value states: AMS1117-3.3 -> 3.3, value '5.0V' -> 5.0."""
    base = _symbol(comp).split("_")[0]  # 'TLV70033_SOT23-5': the '-5' belongs to the package, not the output
    m = re.search(r"-(\d{1,2}(?:\.\d{1,2})?)V?(?:-|$)", base)
    if m and float(m.group(1)) > 0:
        return float(m.group(1))
    m = re.fullmatch(r"\s*(\d{1,2}(?:\.\d{1,2})?)\s*V\s*", comp.value or "", re.I) \
        or re.fullmatch(r"\s*(\d)V(\d)\s*", comp.value or "", re.I)
    if m:
        return float(".".join(g for g in m.groups() if g)) if len(m.groups()) == 2 else float(m.group(1))
    return None


def _is_battery(comp):
    return "BATTERY" in _symbol(comp).upper() or comp.lib_id.startswith("Battery") or _prefix(comp.reference) == "BT"


def rule_power_source(board, finding_cls):
    """A rail that powers a chip must be driven by something on the board, at the rail's voltage."""
    out = []
    for n in board.design.nets:
        v = board.voltage(n.net)
        if v is not None and v <= 0:
            continue
        if v is None and not RAIL_NAME.match(n.net.rstrip("/").split("/")[-1]):
            continue
        loads = [ref for ref, pin in n.connections if _prefix(ref) not in LOAD_EXEMPT
                 and board.pin_type(ref, pin) in ("power_in", "")]
        sources, wrong = [], []
        for ref, pin in n.connections:
            comp = board.design.component(ref)
            if comp is None:
                continue
            ptype = board.pin_type(ref, pin)
            if ptype == "power_out" or (comp.lib_id.startswith("Regulator") and SOURCE_NAME.match(str(pin))):
                sources.append(f"{ref}.{pin}")
                sv = _named_voltage(comp) if comp.lib_id.startswith("Regulator") else None
            elif _is_battery(comp):
                sources.append(ref)
                sv = None
            elif _prefix(ref) in CONNECTOR_PREFIX - {"TP"} or comp.lib_id.startswith("Connector"):
                if is_peripheral_header(comp):
                    continue  # a header for a display / sensor module draws from the rail, it does not feed it
                sources.append(ref)
                sv = 5.0 if _clean(pin) == "VBUS" else None
            else:
                continue
            if v and sv and abs(sv - v) > 0.1 * v:
                wrong.append((f"{ref}.{pin}", sv))
        if not loads:
            continue
        if wrong:
            out.append(_finding(finding_cls, "power-source", FAIL,
                                f"Rail '{n.net}' ({v:g} V) is driven by "
                                + ", ".join(f"{s} ({sv:g} V)" for s, sv in wrong)
                                + f": the parts on it ({', '.join(sorted(set(loads)))}) get the wrong voltage.",
                                [s.split(".")[0] for s, _ in wrong],
                                f"Feed '{n.net}' from a {v:g} V source (add a regulator between them)."))
        elif sources:
            out.append(_finding(finding_cls, "power-source", PASS,
                                f"Rail '{n.net}' is supplied by {', '.join(sources)}.", sources))
        else:
            out.append(_finding(finding_cls, "power-source", WARN,
                                f"Rail '{n.net}' powers {', '.join(sorted(set(loads)))} but nothing on the board "
                                f"supplies it (KiCad's ERC passes only because of a power flag).",
                                sorted(set(loads)),
                                f"Add a regulator that outputs '{n.net}', or a power connector / battery for it."))
    return out


# ------------------------------------------------------------------ prompt coverage
def _is_led(c):
    """An LED symbol (Device:LED, LED_Small, LED_RGB, LED:WS2812B) - not an OLED display or an LED driver chip."""
    lib, _, name = c.lib_id.partition(":")
    return name.upper().startswith("LED") or lib.upper() == "LED"


FEATURES = [
    # 'SPI at 8 MHz' or 'ESP32 at 240 MHz' is not a request for a crystal, so a bare frequency does not count
    (re.compile(r"\bcrystals?\b|\bxtal|\bresonator|\bquartz", re.I), "crystal",
     lambda c: _prefix(c.reference) in ("Y", "XTAL", "X") or re.search(r"Crystal|Resonator|Oscillator", c.lib_id)),
    (re.compile(r"\bleds?\b", re.I), "LED", _is_led),
    (re.compile(r"\b(push[- ]?)?buttons?\b|\bswitch(es)?\b", re.I), "button/switch",
     lambda c: _prefix(c.reference) == "SW" or c.lib_id.startswith("Switch")),
    (re.compile(r"\busb[- ]?c\b|type[- ]?c", re.I), "USB-C connector", lambda c: "USB_C" in c.lib_id.upper()),
    (re.compile(r"\bbuzzer\b", re.I), "buzzer", lambda c: "BUZZER" in c.lib_id.upper()),
    (re.compile(r"\bbatter(y|ies)\b|\bcoin[- ]cell\b|\bli-?po\b", re.I), "battery", _is_battery),
]
COUNT_WORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "eight": 8, "2": 2, "3": 3, "4": 4, "5": 5,
               "6": 6, "8": 8}
LED_COUNT = re.compile(r"\b(two|three|four|five|six|eight|[2-8])\s+(?:[\w-]+\s+){0,2}leds\b", re.I)

PART_TOKEN = re.compile(r"\b[A-Za-z0-9][A-Za-z0-9]*(?:[-.][A-Za-z0-9]+)*\b")
NOT_PARTS = re.compile(r"^(I2C\d*|I2S\d*|SPI\d*|QSPI|UART\d*|USART\d*|CAN\w*|RS\d+|TIM\d+|USB\w*|ADC\d*|DAC\d*|"
                       r"GPIO\d*|IO\d+|P[A-K]\d+|PIN\d+|PC\d+|V\w*\d+|\d+V\d*|TYPEC|WIFI\w*|BLE\d*|LED\d*|CH\d+|"
                       r"IP\d\d|(SOT|SOIC|SOP|SSOP|TSSOP|MSOP|QFN|DFN|LQFP|TQFP|QFP|BGA|DIP|PDIP|TO|SOD|SMA|SMB)\d+\w*|"
                       r"R\d+|C\d+|U\d+|D\d+|J\d+|Q\d+|L\d+|F\d+|Y\d+|SW\d+|TP\d+|BT\d+)$", re.I)
DISCRETE = re.compile(r"^\d[A-Z]\d{3,}[A-Z]?$")  # 1N4148, 2N2222A, 1N5819


def _norm(s):
    return re.sub(r"[^A-Z0-9]", "", str(s).upper())


def requested_parts(prompt):
    """Part numbers named in a request: BME280, AMS1117-3.3, ESP32-WROOM-32, W25Q128JV, MPU-6050, 1N4148 ..."""
    out = []
    for tok in PART_TOKEN.findall(prompt or ""):
        n = _norm(tok)
        if not DISCRETE.match(n):
            if sum(ch.isdigit() for ch in n) < 2 or sum(ch.isalpha() for ch in n) < 2 or NOT_PARTS.match(n):
                continue
            if re.fullmatch(r"\d+[A-Z]{1,3}", n) or re.search(r"(MHZ|KHZ|HZ|NF|UF|PF|MA|MAH|MM|KB|MB)$", n):
                continue
        if n not in [_norm(o) for o in out]:
            out.append(tok)
    return out


def _stems(key):
    """Spellings of a requested part number that still mean the same part.
    'STM32F103C8T6' ~ 'STM32F103C8' (package/temperature suffix), 'W25Q128JVSIQ' ~ 'W25Q128' (ordering letters),
    but 'AMS1117-3.3' is never shortened to 'AMS1117' (that would accept the 5 V version) and 'ESP32-S3' never to
    'ESP32' (a different chip): only letter suffixes are dropped, and only from long part numbers."""
    stems = [key]
    m = re.fullmatch(r"(.*\d)[A-Z]+", key)
    if m and len(m.group(1)) >= 6:
        stems.append(m.group(1))
    m = re.fullmatch(r"(.*\d[A-Z]\d)[A-Z]\d", key)  # STM32F103C8T6 -> STM32F103C8
    if m and len(m.group(1)) >= 8:
        stems.append(m.group(1))
    return stems


def rule_prompt_coverage(design, prompt, finding_cls):
    if not prompt:
        return []
    out = []
    haystacks = [_norm(f"{c.lib_id} {c.value} {c.part_id}") for c in design.components]
    for tok in requested_parts(prompt):
        stems = _stems(_norm(tok))
        hit = next((design.components[i].reference for i, h in enumerate(haystacks) if any(s in h for s in stems)), None)
        if hit:
            comp = design.component(hit)
            via = " through a module header" if is_peripheral_header(comp) and not is_mcu(comp) else ""
            out.append(finding_cls("coverage", PASS, f"Requested part {tok} is in the design ({hit}{via}).", [hit]))
        else:
            out.append(finding_cls("coverage", WARN, f"The request names {tok}, but no part in the design matches it.",
                                   [], f"Add {tok}, or confirm that the substitute part is intended."))
    for pattern, label, present in FEATURES:
        if pattern.search(prompt):
            refs = [c.reference for c in design.components if present(c)]
            want = 1
            if label == "LED":
                want = max([COUNT_WORDS[m.group(1).lower()] for m in LED_COUNT.finditer(prompt)] or [1])
            if len(refs) >= want:
                out.append(finding_cls("coverage", PASS, f"Requested {label} is in the design ({', '.join(refs)}).", refs))
            elif refs:
                out.append(finding_cls("coverage", WARN, f"The request asks for {want} {label}s, but the design has "
                                       f"{len(refs)} ({', '.join(refs)}).", refs, f"Add {want - len(refs)} more."))
            else:
                out.append(finding_cls("coverage", WARN, f"The request asks for a {label}, but the design has none.",
                                       [], f"Add the {label}."))
    return out


def all_rules(design, comp_pins, symbol_pins, rails, prompt, finding_cls):
    board = Board(design, comp_pins, symbol_pins, rails)
    return (rule_boot_and_reset(board, finding_cls) + rule_programming(board, finding_cls)
            + rule_power_source(board, finding_cls) + rule_prompt_coverage(design, prompt, finding_cls))
