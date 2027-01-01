# CircuitProof

**Describe a circuit in plain English, get a verified KiCad schematic and a routed PCB.**

CircuitProof turns a request like *"ESP32 with an MPU-6050 IMU on I2C and a status LED, powered from 5 V via an
AMS1117-3.3"* into a native KiCad schematic (`.kicad_sch`) plus an audit report. NVIDIA Nemotron proposes the
design; deterministic code completes and checks it; KiCad's own ERC confirms it. Designs that fail are sent back
to Nemotron with the exact problems to fix. CircuitProof can also audit schematics it did not create.

```
prompt ─▶ part planning + search of all ~21,700 installed KiCad symbols
       ─▶ Nemotron proposes a netlist (JSON)
       ─▶ deterministic completion: fixes pin names, power wiring, pull-ups, decoupling, crystals, LEDs ...
       ─▶ referee rules + KiCad ERC (kicad-cli) on a draft schematic
              ▲                                       │ problems found
              └─────── exact problems fed back ───────┘ (repair rounds, within a time budget)
                                      │ accepted
                                      ▼
                     .kicad_sch  +  audit report (.md)  +  KiCad ERC result
                                      │
                                      ▼
   footprints ─▶ placement ─▶ 2-layer routing (A*, rip-up & reroute) ─▶ exact clearance check
                                      │
                                      ▼
            .kicad_pcb  +  Gerbers / drill / BOM / pick-and-place zip  +  PCB report
```

## Automatic PCB layout

Tick **"Also place & route the PCB"** in the studio (or call `POST /api/pcb`, or upload any single-sheet
`.kicad_sch` on the **PCB Layout** page) and CircuitProof turns the verified netlist into a board:

- **Footprints**: the part's own KiCad footprint, loaded from the installed KiCad libraries; when a library is not
  installed, the footprint is drawn from its KiCad name (`R_0805_2012Metric`, `SOIC-8_3.9x4.9mm_P1.27mm`,
  `LQFP-48_7x7mm_P0.5mm`, `QFN-32-1EP_5x5mm_P0.5mm`, `SOT-23-5`, `SOT-223`, pin headers ...). Anything else gets a
  clearly flagged generic placeholder.
- **Placement**: the busiest IC in the middle; connectors and antenna modules flush with the board edge, plug or
  antenna facing out, with the antenna keep-out kept free of copper and parts (written to the board as a rule area);
  each decoupling capacitor next to its own supply pin (median 2.2 mm) and each crystal next to its oscillator pins;
  four M3 mounting holes on every board.
- **Routing**: a 2-layer grid maze router (8 directions, vias, fine-pitch pin escape on both sides of the pad
  row) that rips up and reroutes blocking nets; supply tracks are widened to 0.5 mm wherever there is room.
- **Checking**: every pad, track, via, hole and the board edge is checked on exact geometry; anything that would
  break clearance is removed and reported as unrouted, so the board file is DRC-clean by construction. When
  `kicad-cli` is installed, KiCad's own DRC runs on the result too.
- **Layer count, chosen like a designer would**: Auto tries the simplest board first. When every track fits on
  the top layer, the bottom is left as one unbroken ground plane (1-2 layer boards cost the same at JLCPCB, and a
  solid ground under an ESP32 is what Espressif recommends); otherwise 2 layers; 4 layers (signals outside, a
  GND plane and the main supply plane inside) when 2 layers cannot route the board completely or a fast net is at
  risk. The report says why. 1 layer (single-sided, no vias, top copper only) is available on request.
- **Fabrication review**: a clean-up pass removes what a PCB reviewer would circle: duplicate and doubled-back
  tracks, dangling stubs, redundant loops, acute (acid-trap) corners where there is room. Every board is then
  checked against JLCPCB's standard limits (track, clearance, drill, annular ring, hole and copper to edge, size)
  and the report gives a "ready to order" verdict.
- **Compact boards**: radio modules sit with their antenna at the board edge and the antenna clearance area hanging
  past it (Espressif's recommended layout), so a 48 mm wide keep-out no longer sets the board size: the ESP32
  examples shrink by about 60% (63 x 69 mm to 52 x 32 mm).
- **GND through the plane**: GND is routed like any net (so crowded pins get room), then its tracks are replaced by
  the plane: every SMD GND pad gets its own via next to it (exposed pads get vias inside), and original tracks come
  back only for pins the plane cannot reach. On the 21 test boards GND track length fell by 83%.
- **Signal integrity**: bottom-layer track costs 2.5x (each bottom track cuts the plane), clock / SPI / USB /
  crystal nets are routed first and kept 0.3 mm further from other nets; a dense board that cannot be completed
  that way is routed without these preferences (and the report says so). The report reviews bottom-layer track,
  signals crossing a cut in the plane and parallel runs closer than 3x the track width.
- **Ground plane**: the GND net is poured and **filled** on both layers (KiCad 9's command line cannot refill
  zones, so CircuitProof computes the fill itself: zone clearance, edge, holes, keep-outs, no slivers, no floating
  islands), with stitching vias every 8 mm where both layers have plane, never under a part. An independent check
  rejects any fill that comes too close to other copper.
- **Silkscreen**: reference labels are placed, not copied: each one takes the nearest free spot around its part
  (upright, 1.0 mm text, smaller only when crowded), clear of pads, vias, holes, other labels, footprint outlines
  and the board edge. Footprints drawn from their name get an outline that stops short of the pads, a pin-1 dot,
  a cathode bar (diodes, LEDs) or a "+" (polarized capacitors). Mounting holes use KiCad's own library footprint.
- **Output**: a KiCad 8/9 `.kicad_pcb`, an SVG preview, a report, and a fabrication zip with Gerbers, Excellon
  drill files, `bom.csv` and `cpl.csv` in JLCPCB format.

On the 21 real designs in the repo, all 21 boards route 100% (610 of 610 connections) with 0 clearance
violations, in 1.3 s on average (`backend/app/pcb_bench.py`; results in `backend/app/pcb_bench_results.md`).
Default rules: 0.25 mm tracks, 0.2 mm clearance, 0.6/0.3 mm vias.

## Running it for other people

Locally CircuitProof only listens on `127.0.0.1`. **[DEPLOY.md](DEPLOY.md)** covers a 2-minute public link from
your laptop, LAN sharing, Docker, and a public site on **Azure for Students** (about $0–5 a month, deployed
automatically from GitHub). On a public site each visitor gets a few free designs a day on the server's key and can
then add their own free NVIDIA or Google Gemini key in the studio; keys stay in the visitor's browser.

## Examples

Each folder in [`examples/`](examples) holds a design generated by CircuitProof from the prompt shown, with the
KiCad schematic, a picture of it exported by KiCad, and the audit report. All of them were accepted by the
referee with **0 KiCad ERC errors**.

| Example | Prompt |
| --- | --- |
| [01_stm32_oled](examples/01_stm32_oled) | STM32F103C8 with an SSD1306 OLED display on I2C and pull-up resistors and a status LED |
| [02_esp32_imu](examples/02_esp32_imu) | ESP32-WROOM-32 with an MPU-6050 IMU on I2C, a push button on IO0 and a status LED, powered from +5V via AMS1117-3.3 |
| [03_stm32_flash_sensor](examples/03_stm32_flash_sensor) | STM32F103C8 with W25Q128 SPI flash, BME280 on I2C, 8 MHz crystal and two status LEDs |

Open `schematic.svg` to view a design in the browser, or `schematic.kicad_sch` in KiCad 8 or newer.

## What it does

- **Real parts and real pins.** Every symbol and pin comes from the KiCad libraries installed on your machine;
  multi-unit parts (dual op-amps, logic gates) are placed unit by unit.
- **Generate → verify → repair.** Each design is checked by the rule referee *and* by KiCad's ERC before it is
  accepted. Problems go back to Nemotron as precise instructions.
- **Deterministic completion.** The model's frequent slips are fixed in code and listed in the report, for
  example: `SDA` written for a chip whose pin is `IO21`, a ground pin on a signal net, missing I2C pull-ups or
  decoupling capacitors, an unwired regulator input, a sensor on the wrong voltage rail, a requested crystal that
  was left out, a status LED with no driver, or a resistor that was listed but never connected.
- **Live progress.** The studio shows the current stage ("Designing netlist · 12s") while a design is generated
  in the background.
- **Honest reports.** Every finding is PASS, FAIL, WARNING or NOT EVALUATED. Missing datasheet data is reported
  as NOT EVALUATED, never guessed; every automatic fix is listed in the repair history.

## How CircuitProof uses NVIDIA Nemotron

CircuitProof's model is **NVIDIA Nemotron**, an open model family from NVIDIA:
`nvidia/nemotron-3-ultra-550b-a55b`, called through the **NVIDIA API catalog**
(`https://integrate.api.nvidia.com/v1`) with an OpenAI-compatible client
([`backend/app/llm_client.py`](backend/app/llm_client.py)).

Nemotron does the creative part of the job, and deterministic code checks everything it produces:

| Step | What Nemotron does | Code |
| --- | --- | --- |
| Block plan | Splits the request into functional blocks (MCU, power, sensor ...) and suggests search terms, e.g. part numbers like `AMS1117-3.3` | `DesignPlanner.plan_blocks` in [`planner.py`](backend/app/planner.py) |
| Netlist | Chooses parts from the KiCad library candidates and writes components, nets, rails and buses as JSON | `DesignPlanner.run` |
| Repair rounds | Receives the exact problems found by the referee and KiCad ERC (e.g. *"U3 pin VDD is not connected"*) and returns a corrected design, up to 5 times | `DesignPlanner.run` |

Why the Nano model with reasoning switched off: a design needs several model calls, and a reasoning reply took
up to ~6 minutes per call in our measurements. With reasoning off (sent as
`chat_template_kwargs: {"enable_thinking": false}`), a call takes about 10–30 seconds, and the deterministic
completion and verification steps catch the mistakes that reasoning would otherwise have to avoid. Reasoning can
be switched back on with `CP_LLM_THINKING=on`.

## Nebius Token Factory

**This submission did not use Nebius Token Factory**: every result above was produced with Nemotron through
the NVIDIA API catalog. CircuitProof's model client speaks the OpenAI-compatible API, so it can be pointed at
Token Factory (or any other OpenAI-compatible endpoint) by configuration alone, without code changes:

```
setx CP_LLM_PROVIDER "custom"
setx CP_LLM_BASE_URL "<the OpenAI-compatible base URL shown in your Token Factory console>"
setx CP_LLM_MODEL "<the model id as listed in Token Factory>"
setx CP_LLM_API_KEY "<your Token Factory API key>"
```

This path has not been tested. If the endpoint does not accept the reasoning switch, set `CP_LLM_THINKING=on`
so that it is not sent.

## Setup (Windows)

1. Install **Python 3.10+** and **KiCad 8 or newer**. KiCad provides the symbol libraries and `kicad-cli`;
   CircuitProof finds both in the default install folder.
2. Install the dependencies from the repository root:
   ```
   pip install -r backend/requirements.txt
   ```
3. Configure Nemotron. Get a free API key at build.nvidia.com, then run once:
   ```
   setx CP_LLM_PROVIDER "nvidia"
   setx CP_LLM_MODEL "nvidia/nemotron-3-ultra-550b-a55b"
   setx CP_LLM_API_KEY "nvapi-..."
   ```
   Open a **new** terminal afterwards. Never commit API keys. To use a local model instead, set
   `CP_LLM_PROVIDER=ollama` and `CP_LLM_MODEL` to your Ollama model tag.
4. Test and start:
   ```
   python backend/app/selftest.py
   python run.py
   ```
5. Open http://127.0.0.1:8000 for the studio. http://127.0.0.1:8000/api/health shows whether the model, the
   KiCad symbols and `kicad-cli` were found; http://127.0.0.1:8000/docs lists the API.

### Optional settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `CP_LLM_THINKING` | `off` | `on` lets Nemotron reason before answering: better on hard designs, but minutes per round |
| `CP_GEN_BUDGET_S` | `180` | time budget for one generation; when it runs out the best design so far is returned |
| `CP_LLM_TIMEOUT` | `90` | maximum seconds for one model call |
| `CP_LLM_RETRIES` | `2` | retries for a busy model endpoint (HTTP 429/503) |
| `CP_LLM_HEDGE_S` | `35` | if the model has not answered by then, the same request is sent once more in parallel |
| `CP_SYMBOL_DIR`, `KICAD_CLI` | auto | KiCad symbol folder and `kicad-cli.exe`, if KiCad is installed somewhere unusual |

## Try it

Prompts that name their main parts work best, for example:

- `ATmega328P with a DS3231 real-time clock on I2C with a coin cell backup battery and an LED`
- `STM32F103C8 on +3V3 with an 8 MHz crystal, an MCP2551 CAN transceiver on +5V and an AMS1117-3.3 regulator`
- `ESP32-WROOM-32 module on +3V3 from an AMS1117-3.3 regulator fed by +5V, with a BME280 sensor on I2C and a status LED`

A generation usually takes 30 seconds to 3 minutes, depending on how busy the model endpoint is. The studio's
**Verification Center** lists every finding; **Download .kicad_sch** saves the schematic.

## Results

### Model comparison (December 2026)

All 24 prompts in [`backend/eval/prompts.json`](backend/eval/prompts.json), one run each, through NVIDIA's free API,
scored by the referee and the expected-content checks (`backend/eval/run_eval.py`):

| Model | Accepted by referee | Expected checks passed | Median time per design |
| --- | --- | --- | --- |
| **nemotron-3-ultra-550b-a55b** (now the default) | **19 / 24** | **76 / 108 (70%)** | **~17 s** |
| nemotron-3-nano-omni-30b-a3b-reasoning | 16 / 24 | 75 / 108 (69%) | ~65 s |
| nemotron-3.5-lightning-30b-a3b | 8 / 24 | 58 / 108 (54%) | ~95 s |

Ultra is as thorough as Nano and about 4x faster. Its remaining failures (ESP32 IMU, ESP32 relay, buttons/LEDs,
battery charger, RP2040 flash) end in the repair limit or the time budget, never in a wrong design being accepted.
Gemini's free tier (20 requests a day) ran out during the run and is not usable for a public site.

### Self-tuning PCB layout

`backend/app/tune_pcb.py` searches the router's and placer's judgement-call knobs (via cost, 45-degree cost,
rip-up penalty, part spacing, bottom-layer cost, crystal spacing) automatically: it lays out a set of real
boards with each candidate setting, scores every board (incomplete connections and DRC errors first, then tracks
under parts, vias, length, board area, bottom-layer track, ground-plane cuts, time) and keeps the best, evolving
from there. Boards the search never sees decide whether the winner is adopted; the winner goes to
`backend/app/pcb_tuned.json`, which the layout engine loads at start. Design rules (widths, clearances) are never
tuned.

First run (January 2027, 22 boards: the AI models' eval designs plus the examples, 36 settings in 84 minutes):
on 7 held-out boards, all complete either way, tracks under parts fell from 52 to 43 and vias from 289 to 273.
Layouts vary a little between runs because routing budgets are time-based, so hold-out results are now judged on
two runs each.

    python backend/app/tune_pcb.py backend/eval/results/schematics --minutes 90 --adopt

### Earlier measurements (Nemotron Nano)

Measured on this codebase with `nemotron-3-nano-omni-30b-a3b-reasoning` (thinking off) through NVIDIA's free API:

- On a set of 8 harder prompts (ESP32 / STM32 / ATmega / RP2040 boards with sensors, displays, flash, CAN,
  RTC and regulators), every design that came out passed with **0 KiCad ERC errors**, and each prompt produced
  a verified design in at least one recent run, typically in 30–170 seconds.
- Failed runs were almost always the model endpoint not answering in time (HTTP 504), not a wrong design.
- On prompts unlike anything tested (vague requests, unfamiliar parts), results are much weaker; see
  *Limitations*.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/health` | model, KiCad symbols, symbol-index progress, `kicad-cli` and generation status |
| POST | `/api/generate-jobs` | start a generation in the background; returns a `job_id` |
| GET | `/api/generate-jobs/{job_id}` | `status` (queued/running/done/error), current `stage`, `elapsed_s`, and the result when done |
| POST | `/api/generate-from-prompt` | the same generation as one blocking request |
| POST | `/api/verify` | re-run the referee on the design shown in the studio |
| POST | `/api/audit-design` | audit a design given as JSON (no model or KiCad needed) |
| POST | `/api/audit` | audit an uploaded `.kicad_sch` (needs `kicad-cli`) |
| GET | `/api/symbols/search?q=` | search all installed KiCad symbols |
| GET | `/api/components`, `/api/components/{id}`, `/api/parts` | parts with electrical facts |
| POST | `/api/pcb` | place and route a board for a design (`{"design": …, "options": {"track": 0.25, …}}`) |
| POST | `/api/pcb/from-schematic` | upload a `.kicad_sch`, get a routed board |
| GET | `/api/schematic/{file}`, `/api/report/{file}`, `/api/files/{file}` | generated files (`.kicad_sch`, `.kicad_pcb`, `.zip`, `.svg`, `.md`) |

In public mode, generation endpoints need the header `X-CP-Token: <CP_ACCESS_TOKEN>`.

Errors: 422 design problem (details in the body), 502 model request failed, 503 KiCad libraries or `kicad-cli`
missing, 504 no valid design within the time budget.

## Referee rules

- **Supply:** supply pins on a rail within the part's allowed range, never tied to ground.
- **Ground:** ground pins on a ground net; IC power pins must be connected.
- **Decoupling:** a capacitor to ground for each supply pin of each IC.
- **I2C:** a pull-up on each line within the parts' voltage limits; no pull-downs; duplicate pull-ups flagged.
- **SPI:** the declared clock is within each device's limit.
- **Connectivity:** nets that reach only one pin.
- **Part data:** ICs without facts in the knowledge store are listed as NOT EVALUATED.
- **Boot pins:** an STM32 `BOOT0` must be pulled to GND (a floating one is a FAIL and is fixed automatically
  with a 10k pull-down).
- **Reset / enable:** reset pins must not be held at GND; an ESP32 `EN` needs a pull-up (added automatically:
  10k + 100nF); a reset pin left on the chip's internal pull-up is a WARNING.
- **Programming access:** an MCU's SWD, UART, ISP or USB programming pins must reach a connector or USB-UART chip,
  otherwise firmware cannot be loaded (WARNING).
- **Power source:** every rail that powers a chip must be driven by a regulator, connector or battery on the
  board, not just a power flag (WARNING).
- **Prompt coverage:** every part number and feature named in the request (crystal, LED, button, USB-C ...)
  must appear in the design (WARNING).
- **Crystal:** both terminals on the MCU's oscillator pins, each with a 5–33 pF load capacitor to GND.
- **Regulator capacitors:** a capacitor on a linear regulator's input and output (at least 1 µF on an LDO output).
- **LED resistor:** every LED has a series resistor (100 Ω–10 kΩ at 3.3–5 V).
- **USB-C:** 5.1k from CC1 and CC2 to GND for a power sink; D+/D− pins of each pair tied together.
- **Op-amp feedback:** output connected back to the inverting input (otherwise it works as a comparator).
- **MOSFET:** gate pull-down on an N-MOSFET driven from a GPIO; a flyback diode across inductive loads.

Before a design is checked, CircuitProof also **completes the board** so it can actually be built and programmed:
a 10k pull-down on STM32 `BOOT0`, a 10k + 100nF reset network on ESP32 `EN`, 10 µF capacitors on regulator input
and output, an SWD header (STM32, RP2040) or UART header with `IO0` (ESP32) on free programming pins, and a 2-pin
power input connector for any rail nothing on the board supplies. Every addition is listed in the repair history.

On top of the rules, a design is only accepted when KiCad's ERC reports no errors and every resistor, capacitor,
LED and crystal is connected at both ends.

## Choosing a model

`backend/eval/` runs the same 24 test prompts on every model you list and writes a comparison table
(`backend/eval/results/summary.md`): checks passed, designs accepted, repair rounds, time and errors per model.
See **[backend/eval/README.md](backend/eval/README.md)** for the exact commands.

## Limitations

- **"Accepted" means the design passes the electrical checks above, not that it does what you meant.** The
  referee cannot judge whether the chosen parts and topology suit the purpose: in testing, a "microphone preamp"
  came out as an op-amp with no feedback network (a comparator), with 0 ERC errors. Review every design and the
  datasheets before building hardware.
- **The model is the weakest link.** With thinking off, Nemotron Nano is fast but sometimes repeats the same
  mistake through all repair rounds, mainly on vague prompts or unfamiliar parts. Naming the main parts in the
  prompt helps a lot.
- **The free API endpoint is sometimes overloaded** and may not answer within the time budget. Try again, or
  raise `CP_GEN_BUDGET_S`.
- **Few parts have datasheet facts.** Supply ranges exist for 13 common parts, all unverified seed values in
  `backend/app/load_components.py`; voltage rules for other parts report NOT EVALUATED.
- **The rule set is focused.** There are no checks yet for current or power ratings, analog signal levels,
  thermal limits or ESD protection, and value checks (capacitors, resistors) are rules of thumb, not datasheets.
- **Automatic fixes are rules of thumb** (for example, a regulator without an input rail gets +5 V). Each one is
  listed in the report's repair history so it can be reviewed.
- One A4 sheet per design, parts connected by net labels, one generation at a time, and jobs kept in memory only.
- **The PCB is a strong first draft, not a finished board.** Parts are placed on the top side only, 2 layers, no
  length matching, impedance control, thermal or EMC rules; an unfamiliar package without an installed KiCad
  footprint becomes a generic placeholder. Review placement (connectors, antenna keep-outs, mounting) in KiCad
  before ordering.

## Project structure

```
├── run.py                       one-command launcher (API + studio on :8000)
├── DEPLOY.md                    sharing it safely: public mode, tunnel, Docker
├── Dockerfile, docker-compose.yml, .env.example
├── examples/                    generated designs: schematic, SVG picture, report, prompt
├── frontend/
│   ├── index.html               web studio (served by the backend)
│   └── public/                  favicon, social image, robots.txt, sitemap.xml
└── backend/
    ├── requirements.txt
    ├── app/
    │   ├── main.py              FastAPI app: API, background generation jobs, serves the studio
    │   ├── settings.py          environment / .env settings, local vs public mode
    │   ├── security.py          access code, rate limits, upload caps, file clean-up
    │   ├── pcb.py               PCB placement, router, DRC, .kicad_pcb writer, SVG preview
    │   ├── pcb_geometry.py      exact copper geometry and spatial index
    │   ├── footprints.py        KiCad footprint libraries + footprints drawn from package names
    │   ├── fabrication.py       Gerbers, drill, BOM, pick-and-place, fabrication zip
    │   ├── pcb_service.py       design / schematic -> board netlist -> board
    │   ├── sch_import.py        reads a .kicad_sch's connectivity without kicad-cli
    │   ├── planner.py           Nemotron generate → complete → verify → repair loop
    │   ├── llm_client.py        NVIDIA API / Ollama / any OpenAI-compatible endpoint (retries, hedging)
    │   ├── symbol_index.py      searchable index of all installed KiCad symbols (built in a separate process)
    │   ├── design.py            the design format every module shares
    │   ├── circuitproof_core.py deterministic rule referee
    │   ├── readiness_rules.py   boot, reset, programming, power-source and prompt-coverage rules
    │   ├── design_rules.py      crystal, regulator, LED, USB-C, op-amp and MOSFET rules
    │   ├── generator.py         KiCad schematic writer (real symbols, real pin positions, all units)
    │   ├── scan_project.py      reads existing .kicad_sch via kicad-cli, runs KiCad ERC
    │   ├── knowledge_store.py   SQLite: part facts, symbol mappings, mistakes
    │   ├── load_components.py   seed parts (added automatically at start)
    │   ├── report_exporter.py   Markdown audit report
    │   ├── timing.py            [timing] logs and generation stages
    │   ├── ui_compat.py         shapes results for the studio
    │   ├── readiness_test.py    offline tests for the readiness rules and board completion
    │   ├── design_rules_test.py offline tests for the design rules
    │   ├── readiness_realcheck.py runs the rules on existing .kicad_sch files
    │   └── selftest.py          offline tests
    ├── demo/                    buggy_i2c.json (planted bugs), good_i2c.json (fixed)
    ├── data/                    SQLite database and symbol index cache (created automatically, not committed)
    └── exports/                 generated schematics and reports (not committed)
```

The server prints `[timing]` lines for every stage (model calls, symbol search, referee, ERC), which show where
the time of a generation goes.

## License

CircuitProof is released under the [MIT License](LICENSE).
