<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- Copyright 2026 The OhmAI contributors -->
# hardware/gen/layout: datasheet-figure schematic layouts

`ohmai schematic build [--layout DIR]` reads `_root.yaml` plus one `<sheet>.yaml` per functional block and
writes `hardware/<project>.kicad_sch` and `hardware/<sheet>.kicad_sch`, using the pinned official symbols
(`ohmai kicad-libs`, embedded verbatim). Then run `ohmai check schematic --sheet <name>` (project gate at integration); `readability` judges the result
and the reviewer compares the PNGs with the datasheet application figures.

Style: each IC with its passives drawn **wired**, as in the datasheet figure. Orthogonal wires on the
1.27 mm grid; nets used on several sheets become hierarchical labels automatically; power nets become
power symbols at the pin (`power:` map). No local labels unless allow-listed in `ohmai.yaml`
(`checks.readability.allow_local_labels`) or use `checks.readability.labels: rail-and-label`;
choose the policy and record it in STATUS. Passive-to-IC connections still need wires.

## `_root.yaml`
```yaml
title: my-board
paper: A3
sheets: [power, mcu]                 # <sheet>.yaml files, in order
power: {GND: "power:GND", 3V3: "power:+3V3"}   # net -> power symbol (Value = net name)
```

## `<sheet>.yaml`
```yaml
title: Power
paper: A4
parts:                               # ref -> part; nets per symbol pin
  U1: {lib: "Regulator_Linear:AP2112K-3.3", value: AP2112K-3.3, mpn: AP2112K-3.3TRG1,
       fp: "Package_TO_SOT_SMD:SOT-23-5", nets: {"1": VIN, "2": GND, "3": VIN, "5": 3V3}}
  C1: {lib: "Device:C", value: 1u, mpn: "<MPN>", nets: {"1": VIN, "2": GND}}
  C2: {lib: "Device:C", value: 1u, mpn: "<MPN>", nets: {"1": 3V3, "2": GND}}
place:
  - {ref: U1, at: [101.6, 76.2]}                       # absolute, mm on the grid; rot 0/90/180/270, mirror x|y
  - {ref: C1, to: U1.1, at: [-10.16, 0], orient: v}    # attach to a pin: offset, wire drawn from the pin
  - {ref: C2, to: U1.5, at: [10.16, 0], orient: v, text: right}
  - {wire: [U1.1, U1.3]}                               # extra wire (optional route: [[dx, dy], ...])
  - {tap: U1.1, at: [0, -7.62]}                        # wire stub from a pin (for a port or symbol)
symbols:                                               # explicit power/port symbol spots (optional)
  - {to: U1.2, from: [0, 5.08], side: down}
flags:                                                 # PWR_FLAG where ERC needs a driver
  - {net: VIN, to: C1.1, side: up}
```
Attach keys: `to`, `at`, `orient`, `near` (which end of the part faces `to`), `pin` (which own pin meets `to`), `route`, `from` (start on an existing
wire), `first: x|y`, `rot`, `mirror`, `text: right|left|above|below|split`, `ref_at`, `value_at`,
`hide_value`. `dnp: true` marks a part not placed; `bom: false` keeps it off the BOM.
### Multi-unit parts (comparators, op-amps, gates, MCU banks)
Declare the component **once** under `parts:` and give each unit its own pin nets under `units:`; place every
unit with its own `place:` entry (`unit:`). One reference, one footprint, one BOM line: the sheet holds one
`(unit N)` instance per unit, the netlist one component, the PCB one footprint.
```yaml
parts:
  U6:
    lib: Comparator:LM393            # units: A = 1, B = 2, power = 3 (KiCad names units A, B, C ...)
    value: LM393
    fp: Package_SO:SOIC-8_3.9x4.9mm_P1.27mm   # once, on the part (mpn, ds, desc, bom, board, dnp too)
    units:
      A:     {nets: {"3": SENSE, "2": VHI, "1": TOO_HIGH}}     # unit by letter ...
      B:     {nets: {"5": VLO, "6": SENSE, "7": TOO_LOW}}      # ... or number (2)
      power: {nets: {"8": 3V3, "4": GND}}                      # `power` = the one power-pins-only unit (or C / 3)
place:
  - {ref: U6, unit: A, at: [88.9, 50.8]}                       # each unit: own position, rot, mirror
  - {ref: U6, unit: B, at: [88.9, 101.6], rot: 0}
  - {ref: U6, unit: power, at: [139.7, 50.8]}
  - {ref: R7, to: U6.1, at: [7.62, -7.62], orient: v}          # to:/wire:/tap:/flags: address a pin by number
```
- A pin number picks its unit (`U6.7`). If several units draw the same pin number (shared power or ground pin),
  name the unit: `U6:B.9` (letter or number).
- `units:` may also be a list, `[{unit: A, nets: {...}}, ...]`. A part-level `nets:` map is also accepted and
  is split over the units that draw each pin.
- Per-unit keys are `nets` plus the part fields above; a `fp`/`value`/... on a unit must equal the part's.
- The build stops (all findings at once) on: a pin assigned to a unit that does not draw it, a unit declared
  or placed twice, a unit the symbol does not have, a declared unit that is not placed, `fp`/`value`/...
  differing between units, a multi-unit symbol without `units:`, `units:` on a single-unit symbol, and a
  library unit left out of `units:` (`missing_units: error`, the default). `missing_units: warn` on the part
  leaves a unit out on purpose (`ohmai schematic build` prints a `WARN`; KiCad ERC still reports `missing_unit`).
- `gen-netlist` intent, `readability` and `wire-ends` read each unit with its own pins only.

The generator splits wires at every pin and tee (KiCad joins only at wire ends) and places junctions where
three or more connections meet. Hidden NC pins get a no-connect flag.
For every generator (including foreign/adopted ones), **split segments at pins, junctions and labels**;
never rely on a mid-wire pin. It is a FAIL, not connectivity evidence. `gen-netlist` compares pin→net
names only, not generator geometry; current `wire-ends` has incomplete foreign-segment/interior-tee
coverage (see ROADMAP). Run the real per-sheet gate and inspect renders, not a private preview `check()`.
Namespace UIDs per sheet. Commit placement (symbols/ties/values, `wip:` evidence) before adding wires;
commit wiring after the per-sheet PASS. No maze/BFS/private routers or local-check hill-climbs. After
three drawing attempts or CLI exit 3, stop with a retro; use split sheet, rail-and-label or one symbol
move as a distinct approach. Never weaken gates or carry readability debt.

Keep the yamls in the review scope (`reviews.gates.schematic.scope`). If you edit a sheet by hand in
eeschema afterwards, either update the yaml or stop generating that sheet and say so in `hardware/README.md`.
