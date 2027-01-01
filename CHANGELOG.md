<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- Copyright 2026 The OhmAI contributors -->
# Changelog

Historical internal project names are anonymized aliases, not public repositories.

## 0.3.2 (2027-01-01)

Patch release fixing tool bugs found while finishing board projects:

- **`bom-lock` counts off-board BOM parts:** the schematic comparison now reads the KiCad XML netlist, which
  keeps symbols marked `on_board no` but `in_bom yes` (loose fuses, harness parts). Parts are filtered on
  `exclude_from_bom`, not on `exclude_from_board`. Projects that moved such parts to a separate list because
  `bom-lock` reported them as missing from the schematic can list them in `bom/bom.csv` again.
- **Netlist cache:** the cached netlists in `out/` are keyed by a content hash of every sheet in the hierarchy,
  so a change on a sub-sheet is picked up even when the root schematic is older than the cache. Regression tests
  cover a sub-sheet change with an older root and a missing stamp file.
- **Fab Gerber export:** `fab-outputs` and `ohmai release` plot only the fabrication layer set (all copper
  layers, F/B mask, F/B paste, F/B silkscreen, Edge.Cuts), regardless of the layers enabled in the board plot
  settings, and write separate PTH and NPTH drill files.
- **jlcparts lock check:** the database content sha256 decides the result. A restored cache whose sha256 matches
  the lock passes even when its modification-time label (`db-<date>`) differs; a different content hash is a
  warning. `ohmai upgrade jlcparts` writes the lock through the same entry builder as `ohmai lock`, so
  `anonymous: true` projects get no `seen_at` path (covered by a regression test).
- **`3d-models-missing-file` known-bad fixture:** the clean twin now uses a STEP file with a real solid instead
  of an empty placeholder, which KiCad 9.0.9 does not draw, so the case is caught on 9.0.2 and 9.0.9 and
  `ohmai upgrade kicad-app 9.0.9` is no longer blocked by it. When `kicad-cli pcb render` cannot load its 3D
  model loader plugins (for example the system plugin directory holds plugins of another KiCad build), the
  render comparison is skipped with a note instead of failing; missing model files are still reported.
- **KiCad setup diagnostics:** `ohmai doctor` and the `fab-outputs` check say what to set when the pinned
  `kicad-cli` is not on PATH, or is found but cannot start because `LD_LIBRARY_PATH` is not set for a KiCad
  extracted outside the system prefix. `INSTALL.md` and `docs/TOOLCHAIN.md` describe that setup.
- **Release process:** new `docs/RELEASING.md` describes how OhmAI itself is updated and released, linked from
  `README.md` and `AGENTS.md`.
- **Roadmap:** recorded raising the KiCad floor to >= 9.0.8 (creepage DRC hang on 9.0.2, upstream issue 21482).

## 0.3.1 (2026-12-24)

Stabilization release fixing regressions and gaps found in the v0.3.0 review:

- **Packaging & bare-install fix:** Promoted `numpy`, `shapely`, and `Pillow` to core dependencies in
  `cli/pyproject.toml` (retaining the empty `[layout]` extra for backwards compatibility), pinned `Pillow==12.2.0`
  in `cli/constraints.txt` / `cli/requirements.lock`, added `ImportError -> SKIP` guards in `checks/__init__.py`,
  `escape-plan`, and `plane-layers`, and added a bare-install smoke test to CI.
- **`3d-models` Phase 8 wiring & checks:** Wired `3d-models` into Phase 8 (`layout`) in `phases.py` to match
  `README.md`; fixed `checks/models3d.py`, `render3d.py`, and `models3d.py` to inspect every footprint instance and
  every `(model ...)` path; reported skipped/errored 3D renders in the check summary; added macOS and Windows KiCad
  3D plugin search paths in `render3d.py`; and tightened `_is_official_kicad_model` so custom KiCad StepUp exports
  are not misclassified as official CC-BY-SA-4.0 models.
- **Schematic rebuild safety (`schkeep`):** Fixed `preserve_unowned` so rebuilding a schematic never resurrects
  deleted or renamed generator-owned parts or orphaned `#PWR*` / `#FLG*` symbols on YAML-owned sub-sheets (with
  optional per-sheet `keep:` list), while continuing to preserve hand-placed root-sheet symbols.
- **Layout layer rules & `astar_bidir`:** Consolidated `layout/layerrules.py` into `layout/layers.py` (removing
  dead `apply_to_search`), enforced `cost >= 1.0` and `pour_area_cost` `0` / `>= 1.0` / `"forbid"`, passed
  `layout_config` in `checks/layerrules.py`, switched segment-vs-box checks to Liang-Barsky clipping, handled
  footprints without courtyard or pads safely, kept `pour_area_cost` active when only scoped `layer_rules` exist on
  a layer, added split-plane support (`{layer: set[str]}`), added the `layer-rules-forbidden-copper` known-bad
  fixture, and restored goal/start `spread` plus seam via-pitch validation in `astar_bidir`.
- **Gate & correctness hardening:** Tightened `creepage` to require explicit creepage or safety-named `.kicad_dru`
  rules (otherwise `TODO` per `AGENTS.md`); capped `toolchain._newer_ohmai` to the same major version and aligned
  `jlcparts` pip vs database mismatch handling; made `review.check_ref` reject `D-NNN` when `docs/decisions.md`
  is missing and restricted `acceptance_evidence` file refs to `reviews/**`, `docs/decisions.md`, and `STATUS.md`;
  checked pairwise courtyard collisions between footprints moved together in `changes.move_checks`; and made
  `reroute.protected_names` defaults generic (`SW[0-9]*_NODE` only).
- **Docs & release workflow:** Fixed `handroute.inner.cost` default (`3.0`) and deduplicated `handroute.layer_rules`
  in `docs/LAYOUT.md`, cleaned up `0.3.0` changelog contradictions, fixed stale docstrings, and updated
  `.github/workflows/release.yml` to attach the built wheel to GitHub Releases on `v*` tags.
- **Freerouting pin bumped to 2.6.0:** `pinned-tools.yaml` now pins the Freerouting 2.6.0 jar
  (sha256 `a2929fe37767a71d119f52ac99a1615a9aa2b0538742fa514ddafd72a7785729`), still run with JDK 25.
  `ohmai layout autoroute` no longer passes the deprecated `-mp` flag; the pass count is set with
  `--router.autorouter.max_passes`, which 2.6.0 recommends. Projects locked to Freerouting 2.5.0 must
  refresh their lock after `ohmai setup`.
- **Release tool pins enforced on upgrade:** `ohmai check toolchain` compares Freerouting, JDK, KiCad, and
  easyeda2kicad with `pinned-tools.yaml`, both as installed and as recorded in `toolchain.lock.yaml`. A mismatch
  fails the check (a warning when `OHMAI_ALLOW_UNPINNED=1` or `toolchain.allow_unpinned: true`). A pinned tool
  that is not installed and not locked is not a failure. `ohmai lock` refuses to write a lock while an installed
  pinned tool differs from the release pin, unless unpinned tools are allowed. `ohmai layout autoroute` refuses
  a Freerouting jar or Java runtime that does not match the pin, and names `OHMAI_FREEROUTING_JAR`,
  `FREEROUTING_JAR`, or `FREEROUTING_JAVA` when that variable selected it. KiCad `9.0.x` (including `9.0.9`)
  and JDK major `25` (including `25.0.5.1`) still match. The skill tells agents not to silently downgrade a
  tool or bypass `pinned-tools.yaml` to work around a crash: check `ohmai doctor` / `ohmai setup` and updates
  first, and ask the owner before changing or bypassing a pinned tool version.
- **CLI fixes:** `ohmai new` no longer aborts when `core.hooksPath` points at `/dev/null` or another
  non-directory; hook installation is best-effort and the phase branch is still created. `ohmai lock` omits
  machine-local `seen_at` paths from `toolchain.lock.yaml` when `anonymous: true`. `ohmai review start`
  accepts `--force-with-findings` so a failed layout pre-review self-audit can still write `BRIEF.md`, with
  the self-audit failures recorded in the brief.

## 0.3.0 (2026-12-18)

- 3D models: the attribution `README.md` in `hardware/lib/OhmAI_Project.3dshapes/` is written or updated whenever
  that folder holds official KiCad models, including models that were already there; existing user text in the file
  is kept.
- 3D models: `ohmai kicad-libs models` stores fetched official KiCad STEP models in the tracked project library
  `hardware/lib/OhmAI_Project.3dshapes/` by default (the tool's standard location, no project setting), rewrites
  board and project-library footprint model references to `${KIPRJMOD}/lib/OhmAI_Project.3dshapes/<file>.step`
  (timestamped `.bak`), writes `README.md` there with the CC-BY-SA-4.0 and KiCad libraries exception attribution,
  and moves official files from the legacy gitignored `out/3dmodels/` cache. A missing project-local model is reported
  as missing locally (never as an upstream 404). Exit status 1 when a referenced model is still missing.
- `ohmai check 3d-models`: FAIL when kicad-cli's 3D model loader plugins cannot be found, or when a 3D render shows
  none of the referenced component bodies (compared with a render without models).
- `handroute.layer_rules` in `hardware/layout.yaml` is accepted (`forbid: true` or `cost: N`, by `box`, `ref` or the
  whole board, optional `nets`), so layout checks and review briefs load again. The hand router blocks forbidden cells
  and applies cost penalties; new check `layer-rules` reports existing copper on a forbidden layer (WARN by default).
- `ohmai check toolchain`: an ohmai newer than an older series helper range (`==0.1.x`) is accepted; a jlcparts
  database that differs from the lock is a warning with guidance instead of a mismatch failure.
- `creepage`: PASS when the `.kicad_dru` carries clearance/creepage constraints (enforced by DRC), otherwise SKIPPED
  with guidance, instead of TODO "not implemented".
- Cached netlist in `out/` is re-exported when any sheet of the hierarchy changes, not only the root schematic.
- `ohmai schematic build` keeps hand-placed symbols (for example mounting holes) and their `lib_symbols` entries that
  the generator does not own, on the root sheet and sub-sheets.
- Review gate fix-first rule: when an independent review fails or has open findings, the author fixes them
  first and does not ask the owner which findings to fix and which to accept. `ohmai check review:<phase>`
  (and `ohmai review check`) now prefix the failures with "fix first: N review finding(s) ..."; FAIL an
  `issue` handed to the owner (`pending`, `owner-decision`, `ask-owner`, `owner-choice`, `deferred`) that does
  not state an owner-decision category (`category: design-trade-off | hard-requirement-waiver | owner-check |
  active-ic | connector | switch | crystal | board-outline` in Reason, or a `Category` column); FAIL a
  `pending` row or a STATUS.md open question naming a finding that asks the owner to choose between fixing
  and accepting; and FAIL an `issue` resolved `accepted` without evidence of the owner's acceptance (a
  `D-NNN` recorded in docs/decisions.md, or an existing repo-relative file such as
  `reviews/<phase>/owner.md`, in Ref or cited in Reason). Compatibility: an existing `accepted` row that
  cites no such decision or file now FAILs until the evidence is added. The resolutions.md template, the
  reviewer brief, AGENTS.md, the skill, the phase docs and docs/REVIEWS.md state the rule.
- Review gate references without git history: with `anonymous: true` in `ohmai.yaml`, the `resolutions.md` Ref
  column (`fixed`, `fixed-post-review`) and an optional reviewer-file `head:` accept `YYYY-MM-DD <repo-relative
  evidence file>` or a decision id `D-NNN` besides commit hashes. Projects without the flag still require
  resolvable commit hashes; unresolvable hashes now say which formats are accepted. Templates, AGENTS.md, the
  skill and phase docs no longer assume history survives a release.
- `ohmai kicad-libs models`: skips project-local model paths (`${KIPRJMOD}/...`, absolute, other variables) instead of
  requesting them upstream and writing dummy bodies (no literal `${KIPRJMOD}` folder; stray ones from older runs
  that hold only generated bodies are removed); footprints with a model path are no longer skipped as copper-only
  features because of their reference prefix (e.g. a pin header named `JP1`); a synonym map covers official names
  absent from the pinned 9.0.9.1 set (plus `kicad.model_synonyms`); the manifest and CLI report
  `project_local_models`, `substituted_models` and `unresolved_models`.
- `ohmai check 3d-models`: lists board and project-library footprints with a missing or unresolvable 3D model path
  (resolves `${KIPRJMOD}` and the KiCad model variables). `ohmai kicad-libs import|fetch` always ships a 3D model:
  a parametric box from the footprint extents and a package height when the source has none.
- `ohmai layout silk`: silkscreen reference-designator policy from `layout.yaml` `silk:`. Main components (ICs,
  connectors, inductors, power FETs, fuses, switches, LEDs, headers) keep the reference on the silkscreen, passives
  and small discretes keep it on the fab layer only. Main labels that touch pads, vias, the board edge or other
  labels are nudged to the nearest free spot, never further than `silk.nudge.max_distance` mm from the parent;
  otherwise they go to the fab layer, are hidden or kept (`on_fail`) and are reported.
- `ohmai schematic build`: multi-unit symbols. A part with `units:` (per-unit pin nets; units named by letter,
  number or `power`) is placed with one `place:` entry per unit (`unit:`) and drawn as `(unit N)` instances that
  share one reference, footprint and value, so ERC shows no unplaced-unit or undriven power-pin errors and the
  netlist/PCB hold one component. The build validates pins on the wrong unit, duplicate, unknown, unplaced or
  undeclared units (`missing_units: error|warn`) and fp/value mismatches across units. `gen-netlist` intent,
  `readability` and `wire-ends` use each unit's own pins. Single-unit sheets are generated byte-identically; a
  multi-unit symbol used without `units:` is now an error instead of a silently wrong sheet.


- `layout reroute-region` reports a distinct `restored` status (JSON `failed: true`, `restored_original: true`,
  `ok: false`, exit code 1) when the replan fails and the original copper is put back, instead of
  `connected` / `nothing to change`.
- `ohmai layout why-blocked --net NET [--from/--to REF[.PAD]|X,Y] [--board PCB | --staged]`: read-only
  diagnosis of a split net. It rebuilds the handroute obstacle raster, floods each island and names the
  obstacles on the closest frontier by category (via packing, foreign via/track, pad, net-class clearance,
  zone/keepout, board edge) with nets, refs and coordinates. Unblock candidates (rehome one or two foreign
  vias/tracks, or move one part 0.25/0.5/0.75 mm in a cardinal direction, passives by default) are kept only
  when a reachability re-check confirms them and moves pass a local clearance/courtyard check.
- `handroute route` adds the same report as `blocked` for nets it leaves split (`handroute.diagnose_nets`,
  default 4; 0 turns it off). The handroute obstacle raster moved to `layout/obstacles.py` unchanged
  (identical free/via arrays on a real board).
- Autonomy bands: `autonomous_moves` in `hardware/layout.yaml` (`passives_mm`, `ics_mm`,
  `require_decision_log`, prefixes, steps). Default 0 mm: off, every move stays an owner question. Each
  candidate carries `autonomy: agent | in_band | needs_rip | owner_question`; out-of-band moves carry the
  owner question text. `--apply-unblock [--dry-run]` applies the best in-band move through `apply-changes`
  (native refill/DRC with rollback), appends a `D-NNN` entry to `docs/decisions.md` and returns a summary
  line for the phase report. `--no-native` is a local-check-only fallback.
- Layout phase procedure and router guide: agents fix in-band items themselves and escalate only
  out-of-band ones, batched.
- `ohmai layout escape-plan REF[,REF2] [--board PCB | --staged] [--json]`: joint escape planning for
  QFN/QFP/DFN/SOIC-class parts (0.4/0.5 mm pitch). Every connected signal pin gets a via site (net-class
  size, no via-in-pad) or an F-layer stub to open space / a same-net pad, checked geometrically against
  net-class clearances, existing copper, keepouts, courtyards, the board edge and the other pins'
  reservations (hole-to-hole and copper). Greedy plus a budgeted branch-and-bound staggers via rings.
  Pour, existing, nc and single-pin pins are classified; unescaped pins carry a reason (packing,
  clearance, courtyard, keepout, pitch_clearance, ...) and the blocking objects.
- Placement feedback: small cardinal moves of nearby passives, confirmed by re-running the planner
  ("move C1 0.5 mm E frees 9 via slot(s), escapes pin(s) 18,...") with the autonomy bands; `--apply-unblock`
  applies the best in-band move through apply-changes with a D-entry. `--unrouted` plans as if before routing.
- `--write-reservations`: opt-in sidecar `hardware/layout/escape-reservations.json`; handroute,
  why-blocked and fanout keep other nets' reserved stubs and via sites free while it exists.
- `ohmai check escape-plan` (phase 8, after escape-room): fails on any unescaped pin of
  `layout.yaml escape_plan.refs`; skipped when the list is empty.
- `ohmai.layout.blocked.apply_unblock` takes a goal text and D-entry builder so other tools reuse it.
- `ohmai layout reroute-region --region REF|x0,y0,x1,y1 --ripup NET[,..] [--rip-fanout] [--rip-fanout-power] [--dry-run]`:
  regional rip-up. It rips the listed nets' copper in the region and replans them together, seeded with the
  escape plan's staggered via sites, using handroute A* with failed nets first. In-band passive moves can
  join the plan with D-entries; out-of-band moves become owner questions. The plan is committed as ONE
  apply-changes transaction (native refill, DRC, a gate on per-net islands and escape-plan) with full
  rollback. The report shows islands per net before, after the rip and after the replan.
- why-blocked, from field feedback:
  - skip sets of 1-3 foreign runs, kept only when every removed net re-routes (`rehome_confirmed`);
  - candidate parts taken from the whole blocking alley, with 2-move combinations;
  - `move_reroute`, which moves parts, rips their attached copper and re-routes it with the target in one
    confirmed candidate, applied as one transaction;
  - `pair.reason` with `--from/--to`;
  - `--try-move REF:DX,DY[;..]` to evaluate a proposed move set;
  - blocker `reason` tags `clearance:copper` / `clearance:rule` with `required_mm`;
  - a finer `grid.diagnose_res` (0.025 mm).
- Placement is a hard constraint: candidate moves check courtyards of every part (inductors included).
  apply-changes, including `--dry-run`, now refuses any increase in `courtyards_overlap` /
  `pth_inside_courtyard` / `npth_inside_courtyard`.
- Layers:
  - without explicit `signal_layers`, routing uses every board copper layer, with inner signal layers costing
    3.0 by default (`handroute.inner.cost`, overridable via `layer_cost`);
  - new `handroute.layer_rules` (forbid or cost per layer, by box, part courtyard or net regex);
  - `handroute.pour_vias` (a foreign pour no longer blocks via sites).
- Obstacle raster: grown rectangles block cells by cell centre, like pad shapes, so exact-fit pin escapes stay
  open.
- Escape plan:
  - pins whose copper is locked (or whose net matches `escape_plan.keep_nets`) are `existing_locked`, also
    with `--unrouted`;
  - `escape_room.parts[].skip_nets` counts as skipped;
  - reasons are `clearance:copper` / `clearance:rule` / `pitch_clearance` (with `required_mm` /
    `available_mm`) plus `blocker_ids`;
  - notes never suggest a clearance-rule change.
- Fanout steers each pin to its own reserved escape site first, and reservations drop automatically for pins
  that already carry copper.
- Field fixes after regional rip-up testing: `--time-budget` / `--quick` and a wall-clock + A* expansion cap
  so a costed inner-layer search returns `timeout` / `no_path` instead of hanging; inner signal layers now
  cost 3 by default (outer first) with `pour_area_cost` in another net's inner pour; new copper is reported
  per layer; only A*-routed rehomes are listed as confirmed; filled pours are labelled separately from
  tracks; a both-in-footprint DRU rule (`A.memberOfFootprint('U1') && B.memberOfFootprint('U1')`) is not
  applied to foreign copper; when `autonomous_moves` is off the report says so and still lists part moves
  as owner questions.
- `reroute-region` field misses: every ripped net is seeded even when its pin is still unescaped
  (fallback site or toe stub; via sites on a foreign pad or exposed pad are refused);
  previously-whole nets are restored first and a plan that regresses one is never preferred;
  a seed of a still-split net is not pruned, and each prune / keep is reported with reason, round
  and blocking ids; the replan can jointly move a small set of foreign vias (via-stack) to open a
  still-split net; `--rip-fanout` skips power nets (planes, pours, power classes, name heuristics;
  `--rip-fanout-power` includes them). Analog rails such as VDDA are not treated as power unless
  listed.
- `--rip-fanout` never rips a protected net (planes, pours, critical_loops and
  hot-loop lists including `escape_room` inductor nets and skip_nets, locked
  copper, a non-Default power/HV/switching net class, `reroute.protected_nets`,
  or switching names such as SW*_NODE / HIDRV / LODRV / REGN). Naming one in
  `--ripup` still rips it and warns. `--rip-fanout-power` does not override
  that. Analog rails such as VDDA stay unprotected unless they appear on one
  of those lists (or are a pour).
- Layers named in `planes:` (for example GND=In1.Cu) are hard-forbidden for
  signal routing in handroute, reroute-region, rehome and why-blocked. A plane's
  own net may still use its layer.
- via-stack runs first with a reserved share of the time and expansion budget
  (`reroute.via_stack_share`, default 0.4) so a long replan cannot spend the
  whole budget before it. Already-ripped vias of non-target (fanout) nets are
  movable candidates. The report always lists candidates, attempts and a reason
  when nothing was kept.
- Previously-whole nets ripped in a region are restored before the target is
  routed: A* first, then a guaranteed fallback that re-inserts their original
  copper. A plan that would leave a previously-whole net worse is clamped back;
  if the target cannot fit with those nets intact, the report says so
  (`cannot_fit`) instead of returning a regression.
- Region routing is substantially faster: path search is bidirectional A*, and
  a coarse (2x) corridor is tried before a full-resolution search so failed
  and long routes expand far fewer cells.
- reroute-region checks every new via and track against the final copper set:
  previously-whole nets are reserved (their kept or restored copper) before a
  target via is re-placed, a through via is checked against copper on every
  layer it spans (legacy signal copper on a declared plane layer included),
  offenders are re-routed on the final board, and anything left is reported as
  `copper_conflicts` with status `conflict` (never committed).
- Change-list references are validated against the board when they are emitted:
  a drop that names copper the same plan adds (a via moved twice) cancels that
  add, refs that match nothing are dropped and reported, and `apply_plan`
  refuses any stale ref before a change list is written.
- `layout reroute-region` emits its change list as the exact difference between the board and the planned
  final board (restored-identical copper cancels), and reports island regressions on foreign nets the plan
  touches (`foreign_regressions`).
- `footprint.move` takes an optional `rotation` (absolute degrees or `r90` /
  `r180` / `r270`). apply-changes pre-checks the rotated courtyard against
  unmoved parts and reports each move's largest pad travel against the
  autonomy band, so a turn counts as a move.
- New lint `ohmai check plane-layers` (phase 8): existing signal copper on a
  declared `planes:` layer, per net in mm. WARN by default;
  `checks.plane_layers.severity: fail` in `ohmai.yaml` makes it a FAIL.
- Fix: `ohmai check placement` crashed on a keepout with a part-relative box (it called a missing
  `placement._rot_box`; now `placement.rot_box`).

## 0.2.0 (2026-11-13)

- Roadmap: v0.2 is now layout tooling, plugin and public release. Dogfood of a real board
  through rev-A, a frozen rev-A golden project, multi-unit symbols, and dense QFN
  escape/fanout move to v0.3.
- `ohmai new --github OWNER/NAME [--private|--public] [--yes]`: after creating the local
  project, print the exact `gh repo create OWNER/NAME --source PATH --private|--public --push`
  command and run it only after an interactive y/N confirm or `--yes`. Default is private.
  Refuses if `gh` is missing or `gh auth status` fails, and refuses `--github` with `--no-git`.
- Logo and app icons in `docs/assets/logo/` (concept D: navy `#0B1F3A`, copper `#B87333`).
  README uses the dark/light transparent wordmark. A 64×64 PCM-ready icon is at
  `docs/assets/logo/pcm/resources/icon.png`; there is no KiCad PCM package yet.
- README refresh: status is v0.2 (unreleased) experimental; short sections for the new
  layout tools and upcoming public example projects (pico-k and other example projects; no links yet).
- Router guide and Freerouting run-log template: `docs/routing/ROUTER-GUIDE.md` and
  `docs/routing/FREEROUTING-RUNS.md`.
- JDK 25 auto-discovery no longer searches a hard-coded machine-local toolcache path.
  Set `OHMAI_JDK_ROOT` for an optional extra search root; `FREEROUTING_JAVA` remains
  an override. Default roots are still `~/.local/share/jdk25` and the ohmai cache.
- `layout pour`: `--board PCB` (as documented; exclusive with `--staged`), `--section x=MM|y=MM`
  and `--width-at X,Y` width reports that ignore cuts along outline edges and do not depend on the
  cut direction. The neck now ignores same-net vias/pads that do not touch the pour (listed under
  `unattached`), fills drill holes and thermal gaps around attach copper (`neck_raw` keeps the old
  value), is no longer capped at 2 mm, and is also reported per piece (`pieces_detail`).
  `layout current --pour-json` refuses a split layer's 0 mm neck with a hint.
- `apply-changes` zone `expect.polygon` matches within `polygon_tolerance` (default 0.005 mm) from any
  start vertex; `"match": "uuid"` makes zone delete/edit `expect` optional (base fingerprint still
  checked). Self-intersecting or zero-area zone polygons are refused at load, before native work.
- Handroute island counts now match KiCad: custom pads include their primitives (filled polygons,
  rects, circles, strokes, arcs) and anchor shape, so an exposed pad joins its same-footprint
  leg pads, and vias and THT pads reach filled inner-layer pours. Fixes false `initial_islands`
  (stereo SW2_NODE 5 to 1, GND 59 to 2) and needless stitch proposals on already joined nets.
- `layout apply-changes` zone support: new `zone.delete`; `zone.edit` `set.polygon` resizes a zone;
  optional zone `name`; zone `expect` needs only `net`, `layer` and `polygon`. New
  `ohmai layout zones` lists zones with a ready `expect`. Zone ops share the dry-run, refill,
  DRC gate and rollback of other operations; a KiCad-gated test adds, resizes and checks zones on a
  synthetic 4-layer board.
- New `ohmai layout current`: IPC-2152 (or legacy IPC-2221) screening of current targets against
  copper weight, temperature rise and layers; reports width per layer and for a multi-layer
  corridor, measured-width or pour-neck pass/fail, resistance/drop/dissipation and stitching-via
  current and count. Copper thickness comes from flags, the board stackup or 1 oz/0.5 oz defaults.
- Apache-2.0 NOTICE names "The OhmAI contributors" and credits
  easyeda2kicad (AGPL-3.0), Freerouting (GPL-3.0) and KiCad/pcbnew (GPL) as separate
  programs. First-party Python and shell sources carry SPDX plus copyright headers.
  `ohmai setup` prints a one-line AGPL/EasyEDA terms notice when it installs easyeda2kicad.
- Each release pins exact external tool versions in `pinned-tools.yaml` (Freerouting 2.5.0 jar + sha256,
  JDK 25 major, KiCad 9.0.2 / accepted range 9.0.x, easyeda2kicad 1.0.1). `ohmai setup` installs them
  with no prompts and verifies checksums; `ohmai doctor` FAILs on a mismatch (expected vs found, plus
  the fix command). `OHMAI_ALLOW_UNPINNED=1` (or `toolchain.allow_unpinned`) downgrades that to a warning.
- `layout autoroute` derives signal layers from the DSN/board stackup and `planes` with zero config:
  every class gets `use_layer` with signal layers only; dedicated inner planes are kept and empty power
  layers get a DSN-only pinless plane reservation, so Freerouting 2.5.0 no longer routes signal wires on
  GND/PWR planes while through-vias still work. Explicit `signal_layers`/`inner_signal_layer` still
  override. A run whose SES has wires on a non-signal layer fails (`non_signal_layer_wires`) and warns.
- Canonical portable skill and guidance-only Grok/Claude/Cursor plugin artifacts.
- Separate CLI/KiCad 9.x bootstrap; doctor now FAILs missing/wrong KiCad.
- Public release privacy/licensing gate; current-tree private examples anonymized.
- Backup-safe skill upgrades; canonical resources in wheels and source distributions.

- #1: `ohmai check` records normalized failure signatures under `out/check-attempts.json`; third
  identical signature exits 3 with a retro template (0 pass, 1 fail). PASS/changed signature clears history;
  JSON result stdout stays compatible (stop template on stderr). Help documents codes.
- #1: ragged BOM CSV now FAILs with row identity + expected/actual field count instead of crashing;
  regression tests + `bom-schema-ragged` known-bad case. Short rows fail too; quoted commas work.
- #1: per-sheet default, embedded-library vs unverified-pin adopt guidance, and split-at-pin/junction/label
  generator contract. Deferred: gen-netlist geometric endpoints and stronger wire-ends foreign-segment /
  interior-tee detection; current checks do not guarantee all geometric connectivity (ROADMAP).
- #3, #4: six-rung reuse ladder, systematic fix loop, short region plans, placement before wiring,
  fresh verification before claims, private-router/local-check-hill-climb prohibition, stop above redraw,
  scrubbed retro + rationalization table, review reuse checklist and skipped/risk footer. No vendored skills,
  weakened gates or readability debt. License remains Apache-2.0.

## 0.1.0 (2026-11-03)
First release. An AI-agent skill plus the `ohmai` CLI that takes a PCB idea through 12 gated
phases (requirements to bring-up) with deterministic KiCad 9 checks, owner review gates, attributed commits,
a pinned toolchain, a known-bad mutation suite and a golden project. See docs/ROADMAP.md for what is in 0.1.0
and what was then planned for 0.2 (first real board through rev-A; that goal later moved to v0.3).
- `ohmai status --set-phase/--gate [--decision D-xxx]`: front-matter edits without hand-editing STATUS.md;
  `approved` requires a logged decision.
- New `passive-mpn` check: UniRoyal / Yageo RC / Samsung CL / Murata GRM-GCM MPNs are decoded and compared to
  the Value field (known-bad case `passive-mpn-value-mismatch`).
- `.github/workflows/release.yml`: wheel build on `v*` tags (tag must equal `__version__`), kept as a
  workflow artifact. Not on PyPI: install with `pip install "git+https://github.com/ohmai-pcb/ohmai.git@v0.1.0#subdirectory=cli"`;
  PyPI publishing is planned for v0.3. Lint is clean, so the CI ruff step passes.
- Lessons from dogfooding: new `decisions` check in every phase (each
  `D-xxx` cited in STATUS.md or review resolutions has its own docs/decisions.md entry); `pin-map` WARNs on ICs,
  modules and connectors with no constraints binding (`unbound:`); skill lists agent defaults vs owner decisions.
- Schematic gate reworked from owner feedback: load before ERC (an ERC on an unloaded or 0-symbol sheet set is
  FAIL "ERC result invalid"); per-sheet gate `ohmai check schematic --sheet <name>`; project gate = all sheets
  + `cross-sheet` + review. New checks `gen-netlist` (generator intent vs KiCad netlist), `wire-ends`
  (truncated wires, pins mid-wire), `cross-sheet`; `netlist` counts unlabeled nets and FAILs one without a
  row (named nets without a row WARN). Label policy `checks.readability.labels: allowlist|rail-and-label`;
  datasheet-figure renders are an optional reviewer reference. `ohmai adopt` + `checks.na` (N/A with reason)
  for foreign repos; `checks.lib_refs.allow_embedded` for generator-embedded symbols bound to pin-map.
- `schematic build` embeds derived (`extends`) symbols the way KiCad 9 `LIB_SYMBOL::Flatten()` does: an empty
  mandatory child field keeps the parent's whole field, child-only fields are added, and extends chains are
  resolved recursively. Fixes ERC `lib_symbol_mismatch` on e.g. Sensor_Temperature:LM75B (extends LM75C).
  Rebuild sheets (`ohmai schematic build`) to re-embed.
- `scripts/restore-toolchain.sh` + docs/TOOLCHAIN.md: KiCad 9 + durable `~/ohmai-venv` restore with HTTPS
  Debian mirror fallback and a single-installer flock; skill rules: `/tmp` and `out/` are not durable,
  commit generated artifacts every step.
- `schematic build` falls back to the project `hardware/lib/*.kicad_sym` (imported parts) and accepts
  space-indented symbols. Imported footprints get `${KIPRJMOD}/lib/<lib>.3dshapes/...` model paths and
  never absolute temp paths. Based on a parallel agent's patch.
- `ohmai kicad-libs fetch` is now agent end-to-end, no owner steps: LCSC/EasyEDA via easyeda2kicad (LCSC number
  from bom.csv, title must match the MPN), `--url` direct manufacturer files, footprint upgrade to KiCad 9,
  auto datasheet pin check, `--pin-types` from the datasheet I/O column, footprint pad summary. Ultra
  Librarian / SnapEDA / vendor portals (`--source portal`) and HTML walls exit 75 (agent-retryable). The
  `pending-download` status and the human captcha handoff are removed.
- `ohmai kicad-libs fetch|import|verify|list <MPN>` (new): the supported library tool for parts the pinned KiCad
  libraries lack. `fetch` downloads the part (see above); `import` takes a vetted zip/dir/.kicad_sym/.kicad_mod, merges into
  `hardware/lib/OhmAI_Project.*`, adds `${KIPRJMOD}` table rows (backed up) and writes provenance to
  `hardware/lib/manifest.yaml`; `verify` checks every symbol pin number+name against the datasheet pin table;
  `--status provisional` registers a stopgap. Skill phases 4/7 and SKILL.md: agents run the tool, never
  hand-write one-off symbol scripts. `lib-refs` hint points at the tool.
- `ohmai check lib-refs` (phase 7, new) and `lib-refs-strict` (phases 8 and 10): every schematic `lib_id` and every
  schematic/BOM footprint must resolve through the project `sym-lib-table` / `fp-lib-table` (symbols FAIL;
  footprints WARN in phase 7, FAIL when strict). SKIP with no references or with the pinned libraries not
  installed. `ohmai kicad-libs tables` now keeps project-local `${KIPRJMOD}` rows. Skill: missing KiCad parts are
  a tool problem; vetted import path in phases/04-parts.md (stock by land pattern, manufacturer/Ultra Librarian,
  datasheet-verified symbol generator as a marked interim).
- `ohmai check escape-room` (phase 8, new): the 7 escape-room placement rules around fine-pitch QFNs (toe gap,
  flash facing, edge lanes, ring vias before routing, inductor facing, ring fill <= 60 %, per-side capacity),
  configured in `hardware/layout.yaml` `escape_room:`; SKIP without that section. `ohmai layout fit` (new):
  would a part fit at x,y,rot, nearest free spots (`--scan`), rules after the move (`--rules`). Plain Python on
  the .kicad_pcb (ohmai.layout.placement), no KiCad. Known-bad case `escape-room-toe-gap`. docs/LAYOUT.md.
- `ohmai parts search` reads the current jlcparts database format (`meta.format = source-db-v2`, table
  `jlc_components`, jlcparts/sourceDb.py): base/expand/preferred, "1-99:0.03,100-:0.02" price ladder,
  `fetched_at` as the snapshot date, delisted (`present = 0`) parts left out. The old partLib schema still works;
  the result meta names the format. Before, a current snapshot was rejected as "not a supported" database.
- Known-bad case `footprints-missing-pad` (fictional project-library footprint without pad 3): the `footprints`
  check had none, so `test_every_check_has_a_planted_bug` failed. Fixed a NameError in the same check: a footprint
  with a pad that is not on the symbol crashed it (WARN was not imported) instead of WARNing.
- `ohmai doctor` (new): environment self-check; WARNs when the commit-msg hook is missing, outdated or not
  executable (INFO on CI clones), and when kicad-cli is missing; `--strict` exits 1 on warnings. `ohmai hooks
  install|status` now also works in a plain git repo (the OhmAI repo itself), not only in a project. The OhmAI
  repo had no hook installed, so its trailer rule was never enforced locally; AGENTS.md dev loop installs it.
- Toolchain: the Freerouting tier-1 entry records its Java runtime (`java:`; `FREEROUTING_JAVA` or `java` on
  PATH) and `check toolchain` FAILs on a different runtime (Freerouting >= 2.2 needs Java 25). Release jars say
  `Implementation-Version: unspecified`, which was locked as the version; the file name is used then. Found
  while moving the reference board from Freerouting 2.1.0 to 2.2.4. TESTING/ARCHITECTURE updated.
- Docs: new docs/TESTING.md (unit, known-bad, golden, lock/upgrade, canary); ARCHITECTURE.md gains the
  licensing table and "research tools: what OhmAI uses, in which phase, and why" (atopile, tscircuit, KiCad
  MCP servers and commercial tools not used, with reasons); ROADMAP, SKILL.md cheat sheet (lock, upgrade,
  kicad-libs, schematic build, parts search, golden, known-bad), AGENTS.md (new check = new known-bad case;
  golden accept rules; dep pinning), README layout, template ohmai.yaml lock comment.
- `ohmai parts search` (phase 4, optional): reads a local jlcparts `cache.sqlite3` (OHMAI_JLCPARTS_DB/--db,
  read-only; schema of jlcparts/partLib.py), ANDed terms plus category/package/basic/min-stock filters,
  unit price at --qty from the snapshot price ladder, LCSC URL per hit. Results are labelled snapshot
  data; phase 04 guide says to copy live values from the page. Tested on a FICTIONAL fixture DB only.
- New check `skidl-netlist` (phase 7, optional): SKiDL builds an independent netlist from expected_nets.csv,
  loading each part from the pinned KiCad symbol libraries, and it is compared with the KiCad export as net
  partitions (split, short, extra, nc; open rows allowed). WARN when SKiDL is not installed. SKiDL runs only
  as a separate process (`ohmai/_skidl_runner.py`, `$OHMAI_SKIDL_PYTHON`): SKiDL 2.3.0 imports InSpice
  (GPL-3.0-or-later) at import time. Known-bad cases: skidl-netlist-label-short, skidl-netlist-no-such-pin
  (`needs: [skidl]`, skipped without it).
- Toolchain canary (owner 2026-10-15): `scripts/canary.py [--libs match-app|latest|TAG] [--kicad-cli P]`
  runs the known-bad + golden suites against the newest KiCad app/libraries and writes a markdown report
  (also to `$GITHUB_STEP_SUMMARY`); it never writes a lock, snapshot or ohmai.yaml. `.github/workflows/canary.yml`
  (weekly + manual; report only, `continue-on-error`): kicad/kicad:9.0 with the newest 9.0.x libraries, and
  kicad/kicad:latest with the newest libraries. The tool CI's KiCad job now pins kicad/kicad:9.0.2 (the golden
  snapshots' build) and runs `ohmai known-bad` and `ohmai golden`. First local canary run (libs 9.0.8)
  found an environment-dependent fixture (toolchain-kicad-drift hard-coded the libs tag); known-bad opts
  now accept `@pinned-libs`.
- `ohmai upgrade <tool> <version> [--path P] [--install] [--explain WHY] [--dry-run] [--no-commit]`
  (owner 2026-10-15): selects the candidate (KICAD_CLI / OHMAI_KICAD_LIBS_TAG / FREEROUTING_JAR / ...), runs
  the known-bad and golden suites in a subprocess with it, prints the golden diffs, and moves the tier-1 pin
  only when both are clean or `--explain` covers the diffs or the lack of suite coverage (freerouting, KiKit,
  KiBot, iBOM, kipy, SKiDL, jlcparts have none yet). A known-bad miss always blocks. kicad-app stays inside
  ohmai.yaml `kicad.app`; kicad-libs also moves `kicad.libraries` and rewrites the lib tables. Lock history
  records from/to, suite results and the explanation; the commit contains only those files.
- Golden projects (owner 2026-10-15): `ohmai golden [name...] [--diff] [--accept --reason R]` rebuilds each
  `tests/golden/<name>/` from its sources in a temp dir and diffs normalised netlist, ERC, BOM (from the
  netlist), embedded library-symbol digests and check results against `snapshots/`; drc and gerbers artefacts
  exist for goldens with a layout. A difference fails until accepted; `--accept` needs a reason and logs it,
  the changed artefacts and the toolchain in `snapshots/MANIFEST.yaml`. First golden: ldo-led (no layout yet).
  `source:` + `ref:` mode builds a project repo from `git archive` (reference-board, once frozen; documented, not added).
- Known-bad suite (mutation fixtures, owner 2026-10-15): `tests/fixtures/known-bad/<case>/case.yaml`, one planted
  mistake per check plus a clean twin (`ohmai known-bad [case...] [--json]`, `ohmai.knownbad`, pytest
  `test_known_bad.py`; a coverage test requires a case for every registered check). 30 cases over 27 checks;
  `creepage` has none (TODO check). Shared bases: the golden ldo-led sources, its netlist as YAML
  (`ohmai.testkit`), its built sheets, fictional I2C parts. Found and fixed: `bom-lock` did not notice a stale
  BOM; it now compares bom.csv with the schematic netlist (refs, MPN/approved alternates, value, footprint,
  DNP). `questions` reports its planted question as WARN by design. Netlist reader keeps footprint and
  valueless properties (dnp, exclude_from_bom). Wheel ships `tests/` as `ohmai/_data/tests`.
- Toolchain lock, two tiers (owner 2026-10-15): `ohmai lock` writes `toolchain.lock.yaml` (tier 1 exact:
  kicad-cli, KiCad libraries with a content hash, Freerouting, KiKit, KiBot, InteractiveHtmlBom, ohmai's Python
  deps with RECORD hashes; tier 2 ranges: Python, ohmai, git, rsvg-convert); refuses a changed tier-1 tool
  (`ohmai upgrade`). New check `toolchain` (phases 7, 8, 11): FAIL on a tier-1 mismatch, missing locked tool or
  portable hash mismatch, WARN on a machine-specific hash or a tier-2 helper out of range, WARN without a lock.
  `kicad-app` and `kicad-libs` read the same lock entries (one implementation); `kicad.app`/`kicad.libraries`
  stay the policy, the lock must lie inside it. `ohmai lock --constraints` prints the locked Python pins (template
  CI installs them). Tool repo: `cli/constraints.txt` (exact pins, CI installs with `-c`) and the hash-checked
  `cli/requirements.lock` from `scripts/pylock.py`; `version_in_range` moved to `ohmai.versions`.
- Initial skeleton: skill + 12 phase guides, project template, `ohmai` CLI (`new`, `status`, `check`,
  `release`, `skill`), constraints JSON schema with an TPS63001 example, CI for the tool and the template.
- Dogfood fixes (reference-board): `ohmai new` prints an absolute, quoted `cd` path; skill states the page and
  price citation conventions and the `PROPOSAL:` marker; phase 1 guide says a check PASS is not a lock.
- New `questions` check in phases 1-3: WARN while STATUS.md has open questions not marked "Non-blocking".
- Target markets are a required phase 1 question: STATUS.md front matter `markets:` (e.g. `[EU, UK, US]`),
  a target-markets table in `docs/requirements.md`; the `questions` check WARNs while `markets:` is empty.
- User instruction manual as a standard deliverable: `template/docs/manual.md` (sections and the EU rules
  they serve: GPSR (EU) 2023/988 Art. 9(5)-(7), EMC 2014/30/EU Art. 7, 15-18, RoHS 2011/65/EU Art. 7,
  WEEE 2012/19/EU Art. 14 / Annex IX, CE per Reg. (EC) 765/2008 Art. 30, RED/LVD scope notes).
  STATUS.md "Manual warnings" (`MW-xx`); safety plan sections "Target markets and legislation" and
  "Required manual warnings"; phase 2/3/12 guides updated.
- New checks: `manual-warnings` (phases 2-3: every MW-xx named in architecture/safety is registered in
  STATUS.md and listed in the safety plan) and `manual` (phase 12: sections, per-market rules for EU and
  rough UK/US rules, every MW-xx referenced; unknown markets WARN for manual review).
- Independent review gates (owner request 2026-10-15), tool-agnostic: `ohmai.yaml` → `reviews.gates`
  (defaults for safety, constraints, schematic, layout, bom, bringup); `ohmai review start <phase>` writes
  `reviews/<phase>/BRIEF.md` (scope + sha256 content hash, sources, locked decisions, checklist, output
  format, independence priority) and `resolutions.md`; new check `review` / `review:<phase>` (in the phase
  check lists) FAILs on a missing review, reviewer == author (STATUS `authors:` / `OhmAI-Author:` trailers),
  files changed after review, or an unresolved issue; WARNs on independence below the minimum. Skill
  section 3a, phase guides, template (ohmai.yaml, STATUS.md `authors:`, AGENTS.md, PR template, CI note),
  `docs/REVIEWS.md` with the GitHub mapping. Dogfood fix (reference-board): only the findings table (with `File` and
  `Verdict` columns) is parsed; an identical copy saved at a second accepted path counts once.
- `ohmai upgrade-guides [--dry-run] [--add-missing]`: re-pin `.ohmai/phases/` to the installed version,
  bump `ohmai_version` in STATUS.md, optionally copy template docs the project lacks (never overwrites).
- Review gate: reviewer-requested post-review nits. A reviewer's own `[nit]` issue resolved as
  `fixed-post-review` + commit lets the files named in it differ from the reviewed `files_hash` (WARN, no
  re-verification); any other changed file still FAILs. Briefs keep earlier per-file hashes under
  `history:` so a regenerated brief does not lose the reviewed baseline (found while dogfooding the reference board).
- Review gate (found while dogfooding the reference board): the brief's "Changed since" list is computed against the brief the
  latest reviewer checked; free-form `OhmAI-Author:` trailers no longer add a duplicate name-only author when
  a full identity with that name exists; setting `review.status: reviewed` in a constraints YAML after the
  review no longer invalidates the review hash (compared without the `review:` block, via git history).
- Commit trailers enforced (owner request 2026-10-15): `ohmai check commits` (every phase, and inside
  `review:<phase>`) FAILs on a commit since the merge-base with `main` without a well-formed
  `OhmAI-Author: name=...; kind=agent|human; vendor=...; model=...; instructions=...` trailer
  (kind=human needs only name); commits reachable from `commits.trailer_required_since` only WARN, so
  history is never rewritten. POSIX commit-msg hook installed by `ohmai new` and `ohmai hooks install`;
  `ohmai commit -m ...` appends the trailer from `ohmai.yaml` `author:` / `OHMAI_AUTHOR_*`. The review
  gate takes authors from trailers first; STATUS.md `authors:` only for grandfathered commits. `ohmai new`'s
  initial commit carries a trailer.
- Phase 7 (found while dogfooding the reference board): pinned official KiCad libraries + per-project lib tables
  (`ohmai kicad-libs install|tables|status`, check `kicad-libs`); per-part symbol maps
  `parts/symbol-maps/<stem>.yaml` (pin-map, passives and pull-ups work in datasheet pins; stale maps FAIL);
  constraints bind by MPN field or `match.refs`, not value substring; passives: rail decoupling vs per-pin,
  nominal-only is not a maximum, neighbour nets through series parts; the review gate is reported apart from
  RESULT (`--gate` to include). Datasheet-figure schematics: `ohmai schematic build` draws
  `hardware/gen/layout/*.yaml` with real orthogonal wires (wires split at every pin/tee so KiCad connects
  them); new `readability` check (label-only passive joins, local labels with allow-list, crossings,
  junction ambiguity, overlapping text/symbols, wires through bodies, off-grid). `netlist` accepts a
  wired, unlabelled `Net-(...)` net whose nodes match.
- `readability` (found while reviewing the reference-board schematic): FAILs when a power symbol's net name sits
  next to another node's wire or junction, a field sits on a pin line or pin number or over a DNP cross, a part's
  text touches a power symbol's name, or the sheet title overflows the title-block field (font ESTIMATE).
- `kicad-app` check (phases 7, 8, 11; owner request): `kicad-cli version` must be inside ohmai.yaml
  `kicad.app` (`">=9.0.2,<9.1"`, `"9.0.x"`); FAIL outside the range or on an unparseable range, WARN when unpinned.
  Template pins `">=9.0,<9.1"` next to `kicad.libraries`.
- Review independence wording: the WARN and the brief now say "level N or better (1 = most independent)" instead
  of "below the configured minimum" (the logic was right: a larger number is less independent).
- Review gates: `require_kind: human` (owner request, reference-board 2026-10-15): `ohmai check review:<phase>` FAILs unless
  a valid review (current hash, full coverage, not an author identity) has `kind: human`; the owner may sign when
  agents authored the work. Template and default gates set it for `bringup`; safety unchanged. Brief, REVIEWS.md,
  SKILL.md, phase 12 guide, tests.
- Review gates: owner independence waiver (last resort). The agent first tries every better level (vendor > model
  > bot/instructions > human) and documents why each was unavailable, then asks the owner. `resolutions.md`
  `accepted_independence: [{gate, reviewer, level, files_hash, by: owner, owner, reason, alternatives_tried, ref}]`
  turns the independence WARN into PASS with a "WAIVED" note for that one review/gate/hash; an entry missing a
  field (e.g. alternatives_tried) FAILs; it never carries over to a new hash or another gate. Found while dogfooding the reference board.

