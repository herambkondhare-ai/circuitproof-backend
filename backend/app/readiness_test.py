"""
Board-readiness rule tests (no LLM, no KiCad needed):  python backend/app/readiness_test.py
Builds small KiCad-format symbol libraries in a temp folder, then checks the boot, reset, programming,
power-source and prompt-coverage rules and the planner's automatic BOOT0 / EN fixes.
"""
import sys, tempfile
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
        ("VDD", "24", "power_in", "T"), ("VSS", "23", "power_in", "B"), ("BOOT0", "44", "input", "L"),
        ("NRST", "7", "input", "L"), ("PC13", "2", "bidirectional", "L"), ("PA13", "34", "bidirectional", "R"),
        ("PA14", "37", "bidirectional", "R"), ("PA9", "30", "bidirectional", "R"), ("PA10", "31", "bidirectional", "R"),
        ("PB6", "42", "bidirectional", "R"), ("PB7", "43", "bidirectional", "R")]))])
    lib("RF_Module.kicad_sym", [sym("ESP32-WROOM-32", side([
        ("3V3", "2", "power_in", "T"), ("GND", "1", "power_in", "B"), ("EN", "3", "input", "L"),
        ("IO0", "25", "bidirectional", "L"), ("IO21", "33", "bidirectional", "R"), ("IO22", "36", "bidirectional", "R"),
        ("TXD0", "35", "bidirectional", "R"), ("RXD0", "34", "bidirectional", "R")]))])
    lib("Regulator_Linear.kicad_sym", [sym("AMS1117-3.3", side([
        ("GND", "1", "power_in", "B"), ("VO", "2", "power_out", "R"), ("VI", "3", "power_in", "L")]))])
    lib("Connector_Generic.kicad_sym", [sym("Conn_01x02", side([
        ("Pin_1", "1", "passive", "L"), ("Pin_2", "2", "passive", "L")]), "J"), sym("Conn_01x04", side([
        ("Pin_1", "1", "passive", "L"), ("Pin_2", "2", "passive", "L"), ("Pin_3", "3", "passive", "L"),
        ("Pin_4", "4", "passive", "L")]), "J")])
    two = [("~", "1", "passive", 0, 3.81, 270), ("~", "2", "passive", 0, -3.81, 90)]
    lib("Device.kicad_sym", [sym("R", two, "R"), sym("C", two, "C"),
                             sym("LED", [("K", "1", "passive", -3.81, 0, 0), ("A", "2", "passive", 3.81, 0, 180)], "D")])
    lib("power.kicad_sym", [sym("PWR_FLAG", [("~", "1", "power_out", 0, 0, 90)], "#FLG")])


_write_libs(LIBS)
from knowledge_store import KnowledgeStore
from circuitproof_core import CircuitReferee
from generator import SchematicSynthesizer
from planner import DesignPlanner
from design import parse_design

store = KnowledgeStore(tempfile.mktemp())
ref = CircuitReferee(store)
synth = SchematicSynthesizer(tempfile.mkdtemp(), symbol_dirs=[LIBS])
planner = DesignPlanner(None, store, synth, ref)
ok = 0
def check(c, label):
    global ok
    assert c, label
    ok += 1; print("  ok ", label)
def audit(d, prompt=None):
    design = parse_design(d)
    comps, _ = design.generator_inputs()
    return design, ref.audit(design, log_mistakes=False, symbol_pins=synth.symbol_pins(comps), prompt=prompt)
def get(fs, rule, status=None):
    return [f for f in fs if f.rule == rule and (status is None or f.status == status)]

# The "third_test" board: STM32 + caps + LED, no BOOT0 wiring, no regulator, no header
bare = {"components": [{"reference": "U1", "lib_id": "MCU_ST_STM32F1:STM32F103C8Tx", "value": "STM32F103C8T6"},
                       {"reference": "C1", "lib_id": "Device:C", "value": "100nF"},
                       {"reference": "R1", "lib_id": "Device:R", "value": "1k"},
                       {"reference": "D1", "lib_id": "Device:LED", "value": "LED"}],
        "nets": [{"net": "+3V3", "connections": [["U1", "VDD"], ["C1", "1"]]},
                 {"net": "GND", "connections": [["U1", "VSS"], ["C1", "2"], ["D1", "K"]]},
                 {"net": "LED_DRIVE", "connections": [["U1", "PC13"], ["R1", "1"]]},
                 {"net": "LED_A", "connections": [["R1", "2"], ["D1", "A"]]}], "rails": {"+3V3": 3.3}}
_, f = audit(bare, "Minimal STM32F103C8 board with an 8 MHz crystal and a status LED on PC13")
check(get(f, "boot-pins", "FAIL"), "floating BOOT0 is a FAIL")
check(get(f, "reset", "WARN"), "NRST on internal pull-up only is a WARN")
check(get(f, "programming", "WARN"), "no SWD/UART header is a WARN")
check(get(f, "power-source", "WARN"), "+3V3 with no regulator/connector is a WARN")
check(any("STM32F103C8" in x.message for x in get(f, "coverage", "PASS")), "requested STM32F103C8 found")
check(any("crystal" in x.message for x in get(f, "coverage", "WARN")), "missing requested crystal flagged")
check(any("LED" in x.message for x in get(f, "coverage", "PASS")), "requested LED found")

# Deterministic fix in the planner
design = parse_design(bare)
nets = {n.net: n for n in design.nets}
notes = planner._board_readiness(design, nets, "GND")
check(any("BOOT0" in n for n in notes), "planner adds BOOT0 pull-down: " + "; ".join(notes))
comps, _ = design.generator_inputs()
f2 = ref.audit(design, log_mistakes=False, symbol_pins=synth.symbol_pins(comps))
check(get(f2, "boot-pins", "PASS") and not get(f2, "boot-pins", "FAIL"), "BOOT0 passes after the fix")

# Complete board: regulator from USB 5V connector, SWD header
full = {"components": bare["components"] + [
            {"reference": "U2", "lib_id": "Regulator_Linear:AMS1117-3.3", "value": "AMS1117-3.3"},
            {"reference": "J1", "lib_id": "Connector_Generic:Conn_01x04", "value": "SWD"},
            {"reference": "J2", "lib_id": "Connector_Generic:Conn_01x04", "value": "PWR"},
            {"reference": "R2", "lib_id": "Device:R", "value": "10k"}],
        "nets": [{"net": "+5V", "connections": [["J2", "1"], ["U2", "VI"]]},
                 {"net": "+3V3", "connections": [["U1", "VDD"], ["C1", "1"], ["U2", "VO"], ["J1", "1"]]},
                 {"net": "GND", "connections": [["U1", "VSS"], ["C1", "2"], ["D1", "K"], ["U2", "GND"], ["J1", "4"], ["J2", "4"], ["R2", "2"]]},
                 {"net": "BOOT0", "connections": [["U1", "BOOT0"], ["R2", "1"]]},
                 {"net": "SWDIO", "connections": [["U1", "PA13"], ["J1", "2"]]},
                 {"net": "SWCLK", "connections": [["U1", "PA14"], ["J1", "3"]]},
                 {"net": "LED_DRIVE", "connections": [["U1", "PC13"], ["R1", "1"]]},
                 {"net": "LED_A", "connections": [["R1", "2"], ["D1", "A"]]}], "rails": {"+3V3": 3.3, "+5V": 5}}
_, f = audit(full)
check(get(f, "programming", "PASS"), "SWD header recognised: " + get(f, "programming")[0].message)
check(get(f, "power-source", "PASS") and not get(f, "power-source", "WARN"),
      "rails sourced: " + "; ".join(x.message for x in get(f, "power-source")))
check(get(f, "boot-pins", "PASS"), "BOOT0 pull-down recognised")

# BOOT0 tied high, NRST tied to GND
bad = {"components": full["components"], "nets": [dict(n) for n in full["nets"]], "rails": full["rails"]}
bad["nets"] = [n for n in bad["nets"] if n["net"] != "BOOT0"]
bad["nets"][1] = {"net": "+3V3", "connections": full["nets"][1]["connections"] + [["U1", "BOOT0"]]}
bad["nets"][2] = {"net": "GND", "connections": full["nets"][2]["connections"] + [["U1", "NRST"]]}
_, f = audit(bad)
check(get(f, "boot-pins", "WARN"), "BOOT0 tied high warns (always bootloader)")
check(get(f, "reset", "FAIL"), "NRST tied to GND fails (held in reset)")

# ESP32 without EN pull-up -> FAIL, then the planner fixes it
esp = {"components": [{"reference": "U1", "lib_id": "RF_Module:ESP32-WROOM-32", "value": "ESP32-WROOM-32"},
                      {"reference": "C1", "lib_id": "Device:C", "value": "100nF"}],
       "nets": [{"net": "+3V3", "connections": [["U1", "3V3"], ["C1", "1"]]},
                {"net": "GND", "connections": [["U1", "GND"], ["C1", "2"]]}], "rails": {"+3V3": 3.3}}
_, f = audit(esp, "ESP32-WROOM-32 with an MPU-6050 on I2C")
check(get(f, "reset", "FAIL"), "ESP32 EN without pull-up fails")
check(any("MPU-6050" in x.message for x in get(f, "coverage", "WARN")), "missing MPU-6050 flagged")
design = parse_design(esp)
notes = planner._board_readiness(design, {n.net: n for n in design.nets}, "GND")
comps, _ = design.generator_inputs()
f2 = ref.audit(design, log_mistakes=False, symbol_pins=synth.symbol_pins(comps))
check(get(f2, "reset", "PASS") and not get(f2, "reset", "FAIL"), "EN fixed: " + "; ".join(notes))
path, w = synth.synthesize("esp_fixed.kicad_sch", *design.generator_inputs())
check(open(path).read().count('lib_id "Device:R"') >= 1, "fixed ESP32 design writes a schematic")
# ---------------------------------------------------------------- regressions found on real generated schematics
import readiness_rules as RR
from circuitproof_core import Finding
from design import Component, Design, Net


def run_rules(comps, nets, pins, prompt=None):
    """comps: [(ref, lib_id, value)], nets: {name: [(ref, pin)]}, pins: {ref: [(name, type)]}"""
    d = Design([Component(r, l, v) for r, l, v in comps], [Net(n, [list(c) for c in cs]) for n, cs in nets.items()])
    cp = {}
    for n in d.nets:
        for r, p in n.connections:
            cp.setdefault(r, {})[p] = n.net
    sp = {r: [{"name": n, "number": str(i + 1), "type": t} for i, (n, t) in enumerate(ps)] for r, ps in pins.items()}
    rails = {n.net: v for n in d.nets if (v := RR.rail_voltage(n.net)) is not None}
    return RR.all_rules(d, cp, sp, rails, prompt, Finding)


ATMEGA = [("VCC", "power_in"), ("GND", "power_in"), ("PB3", "bidirectional"), ("PB4", "bidirectional"),
          ("PB5", "bidirectional"), ("~{RESET}/PC6", "bidirectional"), ("PD0", "bidirectional"), ("PD1", "bidirectional")]
# hard_5 / show_0: ATmega328P '~{RESET}/PC6' was not seen as a reset pin at all
f = run_rules([("U1", "MCU_Microchip_ATmega:ATmega328P-A", "ATmega328P-A"), ("C1", "Device:C", "100nF")],
              {"+5V": [("U1", "VCC"), ("C1", "1")], "GND": [("U1", "GND"), ("C1", "2")]}, {"U1": ATMEGA})
check(get(f, "reset", "WARN"), "ATmega '~{RESET}/PC6' is checked as a reset pin")
# ISP needs RESET on the header too
J6 = [("Pin_%d" % i, "passive") for i in range(1, 7)]
isp = {"MOSI": [("U1", "PB3"), ("J1", "Pin_1")], "MISO": [("U1", "PB4"), ("J1", "Pin_2")],
       "SCK": [("U1", "PB5"), ("J1", "Pin_3")], "+5V": [("U1", "VCC"), ("J1", "Pin_5")], "GND": [("U1", "GND"), ("J1", "Pin_6")]}
f = run_rules([("U1", "MCU_Microchip_ATmega:ATmega328P-A", "x"), ("J1", "Connector_Generic:Conn_02x03", "ISP")],
              isp, {"U1": ATMEGA, "J1": J6})
check(get(f, "programming", "WARN"), "ISP header without RESET is not a programming port")
isp["RST"] = [("U1", "~{RESET}/PC6"), ("J1", "Pin_4")]
f = run_rules([("U1", "MCU_Microchip_ATmega:ATmega328P-A", "x"), ("J1", "Connector_Generic:Conn_02x03", "ISP")],
              isp, {"U1": ATMEGA, "J1": J6})
check(get(f, "programming", "PASS"), "ISP header with RESET passes")

# Real ESP32-WROOM-32 symbol names UART0 'TXD0/IO1' and 'RXD0/IO3': a UART header must be recognised
ESP = [("EN", "input"), ("VDD", "power_in"), ("GND", "power_in"), ("TXD0/IO1", "bidirectional"),
       ("RXD0/IO3", "bidirectional"), ("IO0", "bidirectional")]
J4 = [("Pin_%d" % i, "passive") for i in range(1, 5)]
f = run_rules([("U1", "RF_Module:ESP32-WROOM-32", "ESP32-WROOM-32"), ("J1", "Connector_Generic:Conn_01x04", "UART"),
               ("R1", "Device:R", "10k"), ("C1", "Device:C", "1uF")],
              {"+3V3": [("U1", "VDD"), ("R1", "2"), ("J1", "Pin_1")], "GND": [("U1", "GND"), ("C1", "2"), ("J1", "Pin_4")],
               "TX": [("U1", "TXD0/IO1"), ("J1", "Pin_2")], "RX": [("U1", "RXD0/IO3"), ("J1", "Pin_3")],
               "EN": [("U1", "EN"), ("R1", "1"), ("C1", "1")]}, {"U1": ESP, "J1": J4})
check(get(f, "programming", "PASS"), "ESP32 'TXD0/IO1' / 'RXD0/IO3' UART header recognised")
check(get(f, "reset", "PASS"), "ESP32 EN with 10k + 1uF passes")
# esp32_test: EN tied straight to +3V3 (the rail's decoupling cap is not an RC delay)
f = run_rules([("U1", "RF_Module:ESP32-WROOM-32E", "x"), ("C1", "Device:C", "100nF")],
              {"+3V3": [("U1", "VDD"), ("U1", "EN"), ("C1", "1")], "GND": [("U1", "GND"), ("C1", "2")]}, {"U1": ESP})
check(get(f, "reset", "WARN") and not get(f, "reset", "PASS"), "ESP32 EN tied to the rail without RC delay warns")

# show_1 / video_warmup / 01_stm32_oled: a Conn_01x04 'SSD1306 OLED module' header on +3V3 is a load, not a supply
STM = [("VDD", "power_in"), ("VSS", "power_in"), ("BOOT0", "input"), ("NRST", "input"),
       ("PA13", "bidirectional"), ("PA14", "bidirectional")]
oled = [("U1", "MCU_ST_STM32F1:STM32F103C8Tx", "STM32F103C8Tx"),
        ("J1", "Connector_Generic:Conn_01x04", "SSD1306 OLED module (1 GND, 2 VCC, 3 SCL, 4 SDA)")]
f = run_rules(oled, {"+3V3": [("U1", "VDD"), ("J1", "Pin_2")], "GND": [("U1", "VSS"), ("J1", "Pin_1"), ("U1", "BOOT0")],
                     "X": [("U1", "PA13"), ("J1", "Pin_3")], "Y": [("U1", "PA14"), ("J1", "Pin_4")]},
              {"U1": STM, "J1": J4}, "STM32F103C8 with an SSD1306 OLED and a status LED")
check(get(f, "power-source", "WARN") and not get(f, "power-source", "PASS"), "OLED module header is not a power source")
check(get(f, "programming", "WARN"), "OLED module header is not a programming port")
check(any("SSD1306" in x.message for x in get(f, "coverage", "PASS")), "SSD1306 via module header counts as present")
check(get(f, "boot-pins", "PASS"), "BOOT0 tied to GND passes")

# hard_1: USB-C VBUS (5 V) wired onto +3V3; Arduino Nano RP2040 Connect module has its own USB and reset
NANO = [("VIN", "power_in"), ("3V3", "power_out"), ("VUSB/5V", "power_in"), ("~{RESET}", "input"), ("GND", "power_in")]
f = run_rules([("U1", "MCU_Module:Arduino_Nano_RP2040_Connect", "RP2040"), ("U3", "Memory_Flash:W25Q128JVS", "x"),
               ("U4", "Connector:USB_C_Receptacle_USB2.0_16P", "USB-C")],
              {"+3V3": [("U1", "3V3"), ("U3", "VCC"), ("U4", "VBUS")], "GND": [("U1", "GND"), ("U3", "GND"), ("U4", "GND")]},
              {"U1": NANO, "U3": [("VCC", "power_in"), ("GND", "power_in")],
               "U4": [("VBUS", "passive"), ("GND", "passive")]})
check(get(f, "power-source", "FAIL"), "USB VBUS on a 3.3 V rail fails")
check(get(f, "programming", "PASS") and get(f, "reset", "PASS"), "dev-board module: own USB programming and reset")
# regulator voltage from its name: AMS1117-5.0 on +3V3
REG = [("VI", "power_in"), ("GND", "power_in"), ("VO", "power_out")]
f = run_rules([("U1", "Regulator_Linear:AMS1117-5.0", "5.0V"), ("U2", "Sensor:BME280", "BME280")],
              {"+3V3": [("U1", "VO"), ("U2", "VDD")], "GND": [("U1", "GND"), ("U2", "GND")]},
              {"U1": REG, "U2": [("VDD", "power_in"), ("GND", "power_in")]})
check(get(f, "power-source", "FAIL"), "AMS1117-5.0 driving +3V3 fails")
# hard_5: Device:Battery_Cell is a supply
f = run_rules([("B1", "Device:Battery_Cell", "CR2032"), ("U2", "Timer_RTC:DS1307+", "DS1307+")],
              {"+3V3": [("B1", "+"), ("U2", "VCC")], "GND": [("B1", "-"), ("U2", "GND")]},
              {"B1": [("+", "passive"), ("-", "passive")], "U2": [("VCC", "power_in"), ("GND", "power_in")]},
              "RTC on a coin cell battery")
check(get(f, "power-source", "PASS"), "Device:Battery_Cell supplies its rail")
check(any("battery" in x.message for x in get(f, "coverage", "PASS")), "Battery_Cell satisfies 'battery'")

# coverage: an OLED is not an LED; a bus clock is not a crystal; counts; voltage / chip variants
oled_only = [Component("U2", "Display_Graphic:OLED-128O064D", "SSD1306"), Component("D1", "Device:LED_Pad", "LED"),
             Component("U3", "Regulator_Linear:AMS1117-5.0", "5.0V"), Component("U1", "MCU_ST_STM32F1:STM32F103C8Tx", "x"),
             Component("U4", "RF_Module:ESP32-WROOM-32", "ESP32-WROOM-32")]
cov = RR.rule_prompt_coverage(Design(oled_only, []), "STM32F103C8T6, SPI at 8 MHz, two status LEDs, AMS1117-3.3, "
                              "ESP32-S3 and a 1N4148 on SOT-23", Finding)
msgs = {x.status + " " + x.message for x in cov}
check(any(m.startswith("PASS") and "STM32F103C8T6" in m for m in msgs), "STM32F103C8T6 matches STM32F103C8Tx")
check(any(m.startswith("WARN") and "AMS1117-3.3" in m for m in msgs), "AMS1117-3.3 is not satisfied by AMS1117-5.0")
check(any(m.startswith("WARN") and "ESP32-S3" in m for m in msgs), "ESP32-S3 is not satisfied by ESP32-WROOM-32")
check(any(m.startswith("WARN") and "1N4148" in m for m in msgs), "1N4148 is extracted as a part number")
check(not any("SOT-23" in m for m in msgs), "package names are not part numbers")
check(not any("crystal" in m for m in msgs), "'SPI at 8 MHz' does not ask for a crystal")
check(any(m.startswith("WARN") and "2 LEDs" in m and "U2" not in m for m in msgs), "two LEDs requested, one LED (OLED ignored)")

# ---- planner finishing step: regulator caps, programming header, power input ----
print("\nPlanner finishing step")
def finish(d, prompt=""):
    design = parse_design(d)
    planner._prompt = prompt
    nets = {n.net: n for n in design.nets}
    notes = planner._finish_board(design, nets, "GND")
    comps, _ = design.generator_inputs()
    return design, notes, ref.audit(design, log_mistakes=False, symbol_pins=synth.symbol_pins(comps), prompt=prompt)

stm = {"components": [{"reference": "U1", "lib_id": "MCU_ST_STM32F1:STM32F103C8Tx", "value": "STM32F103C8T6"},
                      {"reference": "U2", "lib_id": "Regulator_Linear:AMS1117-3.3", "value": "AMS1117-3.3"},
                      {"reference": "C1", "lib_id": "Device:C", "value": "100nF"},
                      {"reference": "R9", "lib_id": "Device:R", "value": "10k"}],
       "nets": [{"net": "+5V", "connections": [["U2", "VI"]]},
                {"net": "+3V3", "connections": [["U2", "VO"], ["U1", "VDD"], ["C1", "1"]]},
                {"net": "GND", "connections": [["U2", "GND"], ["U1", "VSS"], ["C1", "2"], ["R9", "2"]]},
                {"net": "BOOT0", "connections": [["U1", "BOOT0"], ["R9", "1"]]}],
       "rails": {"+5V": 5, "+3V3": 3.3}}
design, notes, f = finish(stm)
check(sum("10uF" in n for n in notes) == 2, "10uF added on regulator input and output: " + "; ".join(n for n in notes if "10uF" in n))
check(not get(f, "regulator-caps", "WARN"), "regulator-caps warnings cleared")
check(any("SWD programming header" in n and "PA13" in n for n in notes), "SWD header added on free PA13/PA14")
check(get(f, "programming", "PASS"), "programming passes after the header")
check(any("power input connector for '+5V'" in n for n in notes), "power input added for the unsourced +5V")
check(not any("power input" in n and "+3V3" in n for n in notes), "+3V3 is fed by the regulator: no extra connector")
check(not [x for x in get(f, "power-source") if x.status != "PASS"], "every rail has a source after finishing")
path, _ = synth.synthesize("finished.kicad_sch", *design.generator_inputs())
check("Conn_01x04" in open(path).read(), "finished design writes a schematic with the header")

# a second pass adds nothing (idempotent)
again = {n.net: n for n in design.nets}
check(planner._finish_board(design, again, "GND") == [], "running the finishing step twice adds nothing")

# PA13 already used for something else: no header is forced onto it
busy = {"components": stm["components"] + [{"reference": "D1", "lib_id": "Device:LED", "value": "LED"}],
        "nets": stm["nets"] + [{"net": "LED", "connections": [["U1", "PA13"], ["D1", "A"]]}], "rails": stm["rails"]}
_, notes, f = finish(busy)
check(not any("programming header" in n for n in notes) and get(f, "programming", "WARN"),
      "busy SWD pin: no header forced, referee still warns")

# ESP32 gets a UART header with IO0 for flashing
esp2 = {"components": [{"reference": "U1", "lib_id": "RF_Module:ESP32-WROOM-32", "value": "ESP32-WROOM-32"}],
        "nets": [{"net": "+3V3", "connections": [["U1", "3V3"]]}, {"net": "GND", "connections": [["U1", "GND"]]}],
        "rails": {"+3V3": 3.3}}
design, notes, f = finish(esp2)
check(any("UART programming header" in n and "IO0" in n for n in notes), "ESP32 UART header with IO0 added")
check(get(f, "programming", "PASS"), "ESP32 programming passes after the header")
check(any("power input connector for '+3V3'" in n for n in notes), "ESP32 board without regulator gets a 3V3 input")

print(f"\nAll {ok} readiness checks passed")
