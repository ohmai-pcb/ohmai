<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- Copyright 2026 The OhmAI contributors -->
# Roadmap

Versions apply to the tool (CLI + skill + template), all versioned together.

## v0.1.0: first release (2026-11-03)
Everything below ships in 0.1.0.
- Skill + 12 phase guides, project template, Apache-2.0.
- CLI: `new` (`--anonymous`), `adopt`, `status` (+ `--set-phase/--gate/--decision`), `check` (per phase,
  per sheet `--sheet`, `--gate`), `review start`, `commit`/`hooks`, `release` (`--dry-run`), `skill install`,
  `schematic build`, `layout {fit,fanout,autoroute,pour,handroute}`, `passives swap`, `datasheets`,
  `kicad-libs` (pinned libs + agent fetch/import of missing parts), `parts search` (jlcparts), `doctor`.
- Checks: STATUS.md parsing, doc markers, decisions log, constraints schema, sheet-load, ERC, DRC, netlist
  diff, gen-netlist, wire-ends, cross-sheet, pin-map (+ unbound WARN), single-source, passives,
  passive-mpn (MPN-encoded value vs Value field), pull-ups, I2C uniqueness, EVB-compare presence,
  schematic readability lint, PNG render, BOM schema/lock/diff, RFQ lint, fab export via kicad-cli.
- Tool quality: two-tier toolchain lock (`lock`, `check toolchain`, `upgrade`), known-bad mutation suite
  (a case per check), golden project ldo-led, weekly canary workflow, optional `skidl-netlist`.
- Packaging: wheel with template + skill; `release.yml` builds it on a `v*` tag (tag == `__version__`).
  Install from git at the tag; no PyPI yet (v0.3).
- Known stubs: creepage (TODO, v0.3), abs-max vs net voltage (v0.3), assembly drawings + STEP in
  `release` (v0.4).

## Schematic geometry follow-up (#1)
- `gen-netlist` still compares pin→net names, not generator endpoint geometry. Add a separate geometric
  comparison with mutation fixtures before claiming endpoint validation; no router rewrite.
- Strengthen `wire-ends`: pins on foreign segment interiors even when another wire ends at that pin;
  unsplit interior tees/junctions/labels. Current coverage is partial. Require generators to split at all
  pins/junctions/labels now; ship stricter detection only with clean twins + known-bad cases.

## v0.2.0: layout tooling, plugin and public release (2026-11-13)
- Issue-feedback work shipped in 0.2.0: GitHub issues #1/#3/#4, plugin packaging #6,
  Freerouting 2.5.0 DSN plane-layer and NPE fixes, `apply-changes` zone add/resize/delete,
  `ohmai layout current`, handroute island counts matching KiCad, NOTICE and SPDX headers.
- Brand logo and app icon in `docs/assets/logo/`, README wordmark, and a 64×64 `resources/icon.png`
  ready for KiCad PCM packaging.
- README refresh: v0.2 status, new layout tools, and upcoming example projects
  (pico-k and other example projects).
- Router guide and Freerouting run-log template (`docs/routing/`).
- `ohmai new --github` (owner-approved `gh repo create` + first push).
- CI and the weekly canary verified on GitHub (kicad/kicad:9.0 container, sticky comment, KiBot release);
  first real `ohmai upgrade` (kicad-cli 9.0.x) through the suites.

## v0.3: design-intent checks (v0.3.0 released 2026-12-18; v0.3.1 stabilization 2026-12-24)
Shipped in `0.3.0`: layout autonomy (`why-blocked`, `escape-plan`, `reroute-region`, `plane-layers`,
`layer-rules`), `layout silk`, `3d-models` check and tracked project-library model storage, multi-unit
schematic build, review-gate fix-first and `anonymous: true` refs, hierarchical netlist cache invalidation,
hand-placed symbol preservation, and `creepage` PASS/SKIP reporting.
- Dogfood a real board through rev-A; fix every friction point in the phase guides and the CLI.
- A reference board frozen at rev-A and added as a golden project (with layout: drc + gerbers), so
  Freerouting/KiKit upgrades get suite coverage.
- Multi-unit symbols (op-amps, gates, MCU banks): `schematic build`, readability, wire-ends and gen-netlist done
  (`units:` in the layout yaml); pin-map per unit still open.
- Dense QFN escape/fanout improvements (shipped in 0.3.0: `escape-plan`, `why-blocked`, `reroute-region`).
- Net voltage annotations (from the power tree) → abs-max and capacitor/resistor rating checks per pin.
- Creepage/clearance: `ohmai check creepage` PASS on explicit creepage/safety `.kicad_dru` rules (otherwise `TODO` in 0.3.1); generating `.kicad_dru` rules from
  the `docs/safety.md` table and its known-bad case remain open.
- Schematic visual diff (KiBot/KiRi style) posted in PRs.
- Publish `ohmai` to PyPI: trusted-publishing job in `release.yml` (environment `pypi`), first upload.
- passive-mpn: more vendor codes (Panasonic ERJ, KEMET, TDK C-series) and voltage/dielectric decode.

## v0.4: sourcing, outputs, and design-discipline gates
- Sourcing adapters (Nexar/Octopart, LCSC, DigiKey, Mouser) that fill price/stock/lifecycle with
  source+date. Never scraped silently. (jlcparts offline search exists: `ohmai parts search`.)
- KiKit panels / fab presets as a release step (locked already).
- Fab profiles (JLC, PCBWay, Aisler, ...): DRC rules, BOM/PnP formats, actual-purchase import.
- `release`: assembly drawings with pin-1 marks, STEP, iBoM, rotation-offset table per fab.
- Placement discipline and pre-routing checkpoints: group-first locality to the IC and to external
  connectors, visible group moats, an alignment grid, 90-degree rotation discipline, a primary-side
  target percentage, a placement-only DRC gate, locked anchors, voltage-domain corridors, and a
  pre-routing pad-to-pad creepage floor.
- Schematic readability and generator upgrades: `ohmai check schematic --unchanged-nets <baseline>`,
  frame and title-block intrusion, text-versus-symbol/wire and text-to-body distance checks,
  wire-versus-body clearance and mid-wire foreign-pin detection, power-symbol orientation and
  decoupling proximity, sheet fill/density and a per-sheet paper option, an entity-escaping lint,
  root-sheet geometry and minimum box height, text and block-outline YAML keys, and per-crossing
  allowlists.
- Routing, copper quality and workflow checks: copper-quality metrics (diagonal share, via count,
  short segments, staircase inflation), joint exit-threshold evaluation with the unconnected count,
  pour-partitioning review before signal routing, current-sizing arithmetic kept separate from
  continuity, a reproducible clean-checkout regeneration check, a connector-geography table and a
  comparable-board density check, explicit cost-basis labeling, and `ohmai doctor` runtime-library
  and persistent-path checks with an owner-approved re-lock path.
- Reliability and architecture priorities (from the 0.3.1 overall review), in rank order:
  1. Distinguish `kicad-cli` startup/loader failures (for example a missing runtime library) from design
     failures in `kicad.version`/`kicad.run`, the checks, and `ohmai doctor`, with a regression test.
  2. Include design-intent files (`hardware/layout.yaml`, `*.kicad_pro`, `*.kicad_dru`) in the layout
     review hash and sources, so changing layer or creepage rules invalidates an existing layout review.
  3. Tighten Phase 8 and review gate semantics: decide whether `ohmai check placement` joins Phase 8
     (`ohmai check layout`) or stays standalone, and whether unwaived low reviewer independence or a
     missing BRIEF should FAIL rather than WARN under `--gate`.
  4. Harden schematic generation: atomic temp-file swap in `schgen.build` (no partial output on failure),
     fail (don't warn) on `schkeep` errors, and move `schkeep` onto `sexp.py` (or emit the
     `ohmai_generated` marker it looks for).
  5. Split the large `layout/` modules (`steps.py`, `blocked.py`, `reroute.py`) along existing seams
     as pure moves under the existing tests.
  6. Replace regex parsing of `.kicad_dru`, `.kicad_mod`, and DSN files with `sexp.py`, one format at a time.
  7. Make routing budgets deterministic (expansion counts instead of wall-clock seconds, or record the
     budget used).
  8. Keep tool/lock tests hermetic, so CI never depends on the KiCad libraries or tool caches of the runner.

## v0.5: datasheet assistance
- Datasheet → draft constraints file (pin table extraction with page anchors). Always `draft`, never
  auto-reviewed.
- EVB/reference-design compare helper: vendor BOM vs ours, as a table for `docs/evb-compare/`.

## v0.6-0.9: agent integration
- MCP server exposing `ohmai` checks and project state (status, open questions, gates) to any agent.
- Adapters for the KiCad IPC API (`kicad-python`) for placement helpers. Optional Freerouting for
  non-critical nets.
- Evaluation suite for agents: reuse the known-bad fixtures and goldens; agents are scored on catching the
  planted bugs (the checks already are).
- Multi-board and variants (DNP sets) support.

## v1.0: stable
- Stable template and constraints schema (`ohmai-constraints/v1` frozen), with a migration tool for
  older projects.
- Docs site, three public example projects taken through bring-up, contributor guide for new checks.

- KiCad floor: KiCad 9.0.2 can hang in the creepage DRC (upstream KiCad issue 21482, fixed in 9.0.8). Raise the
  KiCad floor to >= 9.0.8 in `pinned-tools.yaml` and the accepted range once projects have moved; the 0.3.2
  fix of the `3d-models-missing-file` known-bad fixture removes the blocker that kept `ohmai upgrade kicad-app`
  from moving a project pin to 9.0.9.
