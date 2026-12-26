"""
Circuit design rule tests (no LLM, no KiCad needed):  python backend/app/design_rules_test.py
Builds small KiCad-format symbol libraries in a temp folder, then checks a good and a bad case for every rule in
design_rules.py: crystal, regulator-caps, led-resistor, usb-c, opamp-feedback, mosfet-gate.
"""
import copy, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
LIBS = tempfile.mkdtemp()


def _write_libs(folder):
    def sym(name, pins, ref="U"):
        body = "".join(f'\t\t\t(pin {t} line (at {x} {y} {a}) (length 2.54) (name "{n}" (effects (font (size 1.27 1.27)))) '
                       f'(number "{num}" (effects (font (size 1.27 1.27)))))\n' for n, num, t, x, y, a in pins)
        return (f'\t(symbol "{name}"\n\t\t(in_bom yes) (on_board yes)\n'
                f'\t\t(property "Reference" "{ref}" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
                f'\t\t(property "Value" "{name}" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
                f'\t\t(symbol "{name}_0_1"\n\t\t\t(rectangle (start -7.62 12.7) (end 7.62 -12.7) '
                f'(stroke (width 0.254) (type default)) (fill (type background)))\n\t\t)\n'
                f'\t\t(symbol "{name}_1_1"\n{body}\t\t)\n\t)\n')

    def side(spec):
        out, yl, yr, xt, xb = [], 10.16, 10.16, -2.54, -2.54
        for n, num, t, s in spec:
            if s == "L":
                out.append((n, num, t, -10.16, round(yl, 2), 0)); yl -= 2.54
            elif s == "R":
                out.append((n, num, t, 10.16, round(yr, 2), 180)); yr -= 2.54
            elif s == "T":
                out.append((n, num, t, round(xt, 2), 15.24, 270)); xt += 2.54
            else:
                out.append((n, num, t, round(xb, 2), -15.24, 90)); xb += 2.54
        return out

    def lib(fname, syms):
        Path(folder, fname).write_text('(kicad_symbol_lib\n\t(version 20241209)\n\t(generator "kicad_symbol_editor")\n'
                                       + "".join(syms) + ")\n", encoding="utf-8")

    lib("MCU_ST_STM32F1.kicad_sym", [sym("STM32F103C8Tx", side([
        ("VDD", "24", "power_in", "T"), ("VSS", "23", "power_in", "B"), ("OSC_IN", "5", "input", "L"),
        ("OSC_OUT", "6", "output", "L"), ("PC13", "2", "bidirectional", "L"), ("PA8", "29", "bidirectional", "R"),
        ("PA11", "32", "bidirectional", "R"), ("PA12", "33", "bidirectional", "R"), ("PB6", "42", "bidirectional", "R")]))])
    lib("Regulator_Linear.kicad_sym", [sym("AMS1117-3.3", side([
        ("GND", "1", "power_in", "B"), ("VO", "2", "power_out", "R"), ("VI", "3", "power_in", "L")]))])
    lib("Connector.kicad_sym", [sym("USB_C_Receptacle_USB2.0", side([
        ("VBUS", "A4", "passive", "L"), ("GND", "A1", "passive", "L"), ("CC1", "A5", "bidirectional", "R"),
        ("CC2", "B5", "bidirectional", "R"), ("D+", "A6", "bidirectional", "R"), ("D+", "B6", "bidirectional", "R"),
        ("D-", "A7", "bidirectional", "R"), ("D-", "B7", "bidirectional", "R")]), "J")])
    lib("Amplifier_Operational.kicad_sym", [sym("MCP6001-OT", side([
        ("+", "3", "input", "L"), ("-", "4", "input", "L"), ("~", "1", "output", "R"),
        ("V+", "5", "power_in", "T"), ("V-", "2", "power_in", "B")]))])
    lib("Transistor_FET.kicad_sym", [sym("AO3400A", side([
        ("G", "1", "input", "L"), ("S", "2", "passive", "B"), ("D", "3", "passive", "T")]), "Q")])
    lib("Motor.kicad_sym", [sym("Motor_DC", [("+", "1", "passive", 0, 3.81, 270), ("-", "2", "passive", 0, -3.81, 90)], "M")])
    two = [("~", "1", "passive", 0, 3.81, 270), ("~", "2", "passive", 0, -3.81, 90)]
    lib("Device.kicad_sym", [sym("R", two, "R"), sym("C", two, "C"), sym("Crystal", two, "Y"),
                             sym("LED", [("K", "1", "passive", -3.81, 0, 0), ("A", "2", "passive", 3.81, 0, 180)], "D"),
                             sym("D", [("K", "1", "passive", -3.81, 0, 0), ("A", "2", "passive", 3.81, 0, 180)], "D")])


_write_libs(LIBS)
from circuitproof_core import Finding
from design import parse_design
from design_rules import all_rules, parse_farads
from generator import SchematicSynthesizer

synth = SchematicSynthesizer(tempfile.mkdtemp(), symbol_dirs=[LIBS])
ok = 0


def check(c, label):
    global ok
    assert c, label
    ok += 1
    print("  ok ", label)


def run(d, prompt=None):
    design = parse_design(d)
    comp_pins = {c.reference: {} for c in design.components}
    for n in design.nets:
        for ref, pin in n.connections:
            comp_pins[ref][pin] = n.net
    comps, _ = design.generator_inputs()
    return all_rules(design, comp_pins, synth.symbol_pins(comps), design.rails, prompt, Finding)


def get(fs, rule, status=None):
    return [f for f in fs if f.rule == rule and (status is None or f.status == status)]


def board(parts, nets, rails=None):
    return {"components": [{"reference": r, "lib_id": l, "value": v} for r, l, v in parts],
            "nets": [{"net": n, "connections": [list(x) for x in c]} for n, c in nets.items()],
            "rails": rails or {"+3V3": 3.3, "+5V": 5}}


MCU = ("U1", "MCU_ST_STM32F1:STM32F103C8Tx", "STM32F103C8T6")

# ---------------------------------------------------------------- value parsing
check(abs(parse_farads("22p") - 22e-12) < 1e-15 and abs(parse_farads("18pF") - 18e-12) < 1e-15
      and abs(parse_farads("4u7") - 4.7e-6) < 1e-12 and abs(parse_farads("100nF/16V") - 100e-9) < 1e-12
      and parse_farads("22") is None, "capacitance parser: 22p, 18pF, 4u7, 100nF/16V, bare number")

# ---------------------------------------------------------------- 1. crystal
xtal_good = board([MCU, ("Y1", "Device:Crystal", "8MHz"), ("C1", "Device:C", "22p"), ("C2", "Device:C", "22pF")],
                  {"OSC_IN": [("U1", "OSC_IN"), ("Y1", "1"), ("C1", "1")],
                   "OSC_OUT": [("U1", "6"), ("Y1", "2"), ("C2", "1")],          # pin by number
                   "GND": [("U1", "VSS"), ("C1", "2"), ("C2", "2")], "+3V3": [("U1", "VDD")]})
f = run(xtal_good)
check(len(get(f, "crystal", "PASS")) == 2 and not get(f, "crystal", "FAIL") and not get(f, "crystal", "WARN"),
      "crystal on OSC_IN/OSC_OUT with 22 pF caps passes: " + "; ".join(x.message for x in get(f, "crystal")))

no_caps = copy.deepcopy(xtal_good)
no_caps["components"] = no_caps["components"][:2]
no_caps["nets"] = [{"net": "OSC_IN", "connections": [["U1", "OSC_IN"], ["Y1", "1"]]},
                   {"net": "OSC_OUT", "connections": [["U1", "OSC_OUT"], ["Y1", "2"]]},
                   {"net": "GND", "connections": [["U1", "VSS"]]}]
f = run(no_caps)
check(get(f, "crystal", "FAIL") and "load capacitor" in get(f, "crystal", "FAIL")[0].message,
      "crystal without load caps fails")

odd = copy.deepcopy(xtal_good)
odd["components"][2]["value"] = "100nF"
odd["components"][3]["value"] = ""
f = run(odd)
check(get(f, "crystal", "WARN") and not get(f, "crystal", "FAIL"), "crystal with 100nF / blank caps warns")

wrong_pin = copy.deepcopy(xtal_good)
wrong_pin["nets"][0]["connections"][0] = ["U1", "PB6"]
f = run(wrong_pin)
check(any("not an oscillator pin" in x.message for x in get(f, "crystal", "WARN")), "crystal on PB6 (not OSC) warns")

# ---------------------------------------------------------------- 2. regulator caps
REG = ("U2", "Regulator_Linear:AMS1117-3.3", "AMS1117-3.3")
reg_good = board([REG, ("C3", "Device:C", "10uF"), ("C4", "Device:C", "22uF")],
                 {"+5V": [("U2", "VI"), ("C3", "1")], "+3V3": [("U2", "2"), ("C4", "1")],
                  "GND": [("U2", "GND"), ("C3", "2"), ("C4", "2")]})
f = run(reg_good)
check(len(get(f, "regulator-caps", "PASS")) == 2 and not get(f, "regulator-caps", "WARN"),
      "AMS1117 with 10uF in / 22uF out passes")
reg_bad = board([REG, ("C4", "Device:C", "22uF")],
                {"+5V": [("U2", "VI")], "+3V3": [("U2", "VO"), ("C4", "1")], "GND": [("U2", "GND"), ("C4", "2")]})
f = run(reg_bad)
w = get(f, "regulator-caps", "WARN")
check(len(w) == 1 and "input" in w[0].message and get(f, "regulator-caps", "PASS"), "missing input cap warns")
reg_small = copy.deepcopy(reg_good)
reg_small["components"][2]["value"] = "100nF"
f = run(reg_small)
check(any("only 100nF" in x.message for x in get(f, "regulator-caps", "WARN")), "100nF on AMS1117 output warns")
reg_none = board([REG], {"+5V": [("U2", "VI")], "+3V3": [("U2", "VO")], "GND": [("U2", "GND")]})
check(len(get(run(reg_none), "regulator-caps", "WARN")) == 2, "no caps at all: two warnings (in and out)")

# ---------------------------------------------------------------- 3. LED series resistor
led_good = board([MCU, ("R1", "Device:R", "1k"), ("D1", "Device:LED", "RED")],
                 {"LED_DRIVE": [("U1", "PC13"), ("R1", "1")], "LED_A": [("R1", "2"), ("D1", "A")],
                  "GND": [("U1", "VSS"), ("D1", "1")]})
f = run(led_good)
check(get(f, "led-resistor", "PASS") and not get(f, "led-resistor", "FAIL"), "GPIO -> 1k -> LED passes")
led_sink = board([MCU, ("R1", "Device:R", "470"), ("D1", "Device:LED", "RED")],
                 {"+3V3": [("U1", "VDD"), ("R1", "1")], "LED_A": [("R1", "2"), ("D1", "2")],
                  "LED_K": [("D1", "K"), ("U1", "PC13")]})
check(get(run(led_sink), "led-resistor", "PASS"), "rail -> 470R -> LED -> GPIO (sinking) passes")
led_direct = board([MCU, ("D1", "Device:LED", "RED")], {"LED": [("U1", "PC13"), ("D1", "A")], "GND": [("D1", "K")]})
f = run(led_direct)
check(any("driven directly by U1.PC13" in x.message for x in get(f, "led-resistor", "FAIL")),
      "LED straight on a GPIO fails")
led_rail = board([("D1", "Device:LED", "RED")], {"+3V3": [("D1", "A")], "GND": [("D1", "K")]})
check(any("directly between" in x.message for x in get(run(led_rail), "led-resistor", "FAIL")),
      "LED across +3V3 and GND fails")
led_parallel = board([MCU, ("R1", "Device:R", "1k"), ("D1", "Device:LED", "RED")],
                     {"LED": [("U1", "PC13"), ("D1", "A"), ("R1", "1")], "GND": [("D1", "K"), ("R1", "2")]})
check(get(run(led_parallel), "led-resistor", "FAIL"), "resistor in parallel with the LED does not count")
led_low = copy.deepcopy(led_good)
led_low["components"][1]["value"] = "10R"
check(get(run(led_low), "led-resistor", "WARN"), "10R series resistor at 3.3 V warns")
chain = board([("R1", "Device:R", "330"), ("D1", "Device:LED", "RED"), ("D2", "Device:LED", "RED")],
              {"+5V": [("R1", "1")], "A1": [("R1", "2"), ("D1", "A")], "MID": [("D1", "K"), ("D2", "A")],
               "GND": [("D2", "K")]}, {"+5V": 5})
f = run(chain)
check(len(get(f, "led-resistor", "PASS")) == 2 and not get(f, "led-resistor", "FAIL"),
      "two LEDs in series with one resistor both pass")

# ---------------------------------------------------------------- 4. USB-C
USB = ("J1", "Connector:USB_C_Receptacle_USB2.0", "USB_C")
usb_good = board([USB, MCU, ("R5", "Device:R", "5.1k"), ("R6", "Device:R", "5k1")],
                 {"CC1": [("J1", "CC1"), ("R5", "1")], "CC2": [("J1", "B5"), ("R6", "1")],
                  "GND": [("J1", "GND"), ("R5", "2"), ("R6", "2"), ("U1", "VSS")], "VBUS": [("J1", "VBUS")],
                  "USB_DP": [("J1", "D+"), ("U1", "PA12")], "USB_DM": [("J1", "A7"), ("J1", "B7"), ("U1", "PA11")]})
f = run(usb_good)
check(len(get(f, "usb-c", "PASS")) == 4 and not get(f, "usb-c", "FAIL") and not get(f, "usb-c", "WARN"),
      "5.1k on CC1/CC2, D+ by name, D- A7+B7: passes (" + str(len(get(f, "usb-c", "PASS"))) + " PASS)")
usb_nocc = board([USB, MCU], {"GND": [("J1", "GND")], "VBUS": [("J1", "VBUS")],
                              "USB_DP": [("J1", "A6"), ("U1", "PA12")], "USB_DM": [("J1", "A7"), ("J1", "B7"), ("U1", "PA11")]})
f = run(usb_nocc)
check(get(f, "usb-c", "FAIL") and "CC1 and CC2 not connected" in get(f, "usb-c", "FAIL")[0].message,
      "USB-C with CC pins unconnected fails")
check(any("D+" in x.message and "B6" in x.message for x in get(f, "usb-c", "WARN")), "only A6 for D+ warns")
usb_float = board([USB], {"CC1": [("J1", "CC1")], "CC2": [("J1", "CC2")], "GND": [("J1", "GND")]})
check(len(get(run(usb_float), "usb-c", "FAIL")) == 2, "CC nets with no pull-downs fail")
usb_shared = board([USB, ("R5", "Device:R", "5.1k")], {"CC": [("J1", "CC1"), ("J1", "CC2"), ("R5", "1")],
                                                       "GND": [("J1", "GND"), ("R5", "2")]})
f = run(usb_shared)
check(any("share one" in x.message for x in get(f, "usb-c", "WARN")), "single shared CC resistor warns")
usb_10k = copy.deepcopy(usb_good)
usb_10k["components"][3]["value"] = "10k"
check(any("not 5.1k" in x.message for x in get(run(usb_10k), "usb-c", "WARN")), "10k CC pull-down warns")

# ---------------------------------------------------------------- 5. op-amp feedback
AMP = ("U3", "Amplifier_Operational:MCP6001-OT", "MCP6001")
amp_good = board([AMP, ("R7", "Device:R", "10k"), ("R8", "Device:R", "10k")],
                 {"IN": [("U3", "+")], "FB": [("U3", "-"), ("R7", "1"), ("R8", "1")], "OUT": [("U3", "1"), ("R7", "2")],
                  "GND": [("R8", "2"), ("U3", "V-")], "+3V3": [("U3", "V+")]})
f = run(amp_good)
check(get(f, "opamp-feedback", "PASS") and "R7" in get(f, "opamp-feedback", "PASS")[0].message,
      "non-inverting amp with R7 feedback passes")
follower = board([AMP], {"IN": [("U3", "+")], "OUT": [("U3", "OUT"), ("U3", "-")], "GND": [("U3", "V-")]})
check(any("follower" in x.message for x in get(run(follower), "opamp-feedback", "PASS")), "voltage follower passes")
open_loop = board([AMP, ("R8", "Device:R", "10k")],
                  {"IN": [("U3", "3")], "REF": [("U3", "4"), ("R8", "1")], "OUT": [("U3", "1")], "GND": [("R8", "2")]})
check(get(run(open_loop), "opamp-feedback", "WARN"), "op-amp without feedback warns (comparator)")
check(get(run(open_loop, "light sensor with an op-amp comparator"), "opamp-feedback", "PASS")
      and not get(run(open_loop, "an op-amp comparator"), "opamp-feedback", "WARN"),
      "open loop passes when the prompt asks for a comparator")

# ---------------------------------------------------------------- 6. MOSFET gate / flyback
FET = ("Q1", "Transistor_FET:AO3400A", "AO3400A")
fet_good = board([MCU, FET, ("R9", "Device:R", "100"), ("R10", "Device:R", "100k"), ("M1", "Motor:Motor_DC", "Motor"),
                  ("D3", "Device:D", "1N5819")],
                 {"PWM": [("U1", "PA8"), ("R9", "1")], "GATE": [("R9", "2"), ("Q1", "G"), ("R10", "1")],
                  "GND": [("Q1", "S"), ("R10", "2"), ("U1", "VSS")], "MOTOR_N": [("Q1", "D"), ("M1", "2"), ("D3", "A")],
                  "+5V": [("M1", "1"), ("D3", "K")]})
f = run(fet_good)
check(len(get(f, "mosfet-gate", "PASS")) == 2 and not get(f, "mosfet-gate", "WARN"),
      "gate pull-down + flyback diode passes: " + "; ".join(x.message for x in get(f, "mosfet-gate")))
fet_bad = board([MCU, FET, ("M1", "Motor:Motor_DC", "Motor")],
                {"PWM": [("U1", "PA8"), ("Q1", "1")], "GND": [("Q1", "2"), ("U1", "VSS")],
                 "MOTOR_N": [("Q1", "3"), ("M1", "2")], "+5V": [("M1", "1")]})
w = get(run(fet_bad), "mosfet-gate", "WARN")
check(any("no pull-down" in x.message for x in w) and any("flyback" in x.message for x in w),
      "no gate pull-down and no flyback diode: two warnings")
fet_rev = copy.deepcopy(fet_good)
fet_rev["nets"][3]["connections"][2] = ["D3", "K"]
fet_rev["nets"][4]["connections"][1] = ["D3", "A"]
check(any("reversed" in x.message for x in get(run(fet_rev), "mosfet-gate", "FAIL")), "reversed flyback diode fails")
fet_led = board([MCU, FET, ("R9", "Device:R", "330"), ("D1", "Device:LED", "LED"), ("R10", "Device:R", "10k")],
                {"PWM": [("U1", "PA8"), ("Q1", "G"), ("R10", "1")], "GND": [("Q1", "S"), ("R10", "2")],
                 "LED_K": [("Q1", "D"), ("D1", "K")], "LED_A": [("D1", "A"), ("R9", "1")], "+5V": [("R9", "2")]})
f = run(fet_led)
check(get(f, "mosfet-gate", "PASS") and not any("flyback" in x.message for x in get(f, "mosfet-gate")),
      "LED load on a MOSFET needs no flyback diode")

# ---------------------------------------------------------------- non-applicable rules stay silent
quiet = board([("R1", "Device:R", "1k"), ("C1", "Device:C", "100n")], {"+3V3": [("R1", "1"), ("C1", "1")],
                                                                       "GND": [("R1", "2"), ("C1", "2")]})
check(run(quiet) == [], "a board without crystals/regulators/LEDs/USB-C/op-amps/MOSFETs gives no findings")
check(all(x.fix for x in run(no_caps) + run(fet_bad) + run(usb_nocc) + run(led_direct) if x.status != "PASS"),
      "every FAIL/WARN carries a fix")
print(f"\nAll {ok} design-rule checks passed")
