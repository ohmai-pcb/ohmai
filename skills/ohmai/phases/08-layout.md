<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- Copyright 2026 The OhmAI contributors -->
# Phase 8: Layout

**Goal:** a board that passes DRC with the fab's rules, satisfies every datasheet layout constraint (`critical_loops`,
`keepouts`, `layout_checklist`, escape room, and plane continuity/neck width), and fits the enclosure.
Branch `phase/layout`. Check `ohmai check layout`.

## Bounded region plan and verification
Use skill section 2's systematic fix loop, retro and rationalization table. Before a hard region, write a
mini plan (goal, placement commit before routing, exact checks per step, allowed placement/label/split
escapes). First sufficient rung wins: (1) need it? skip speculative work; (2) reuse OhmAI/project tools
and the capped Freerouting flow; (3) use KiCad/generator primitives; (4) installed allowed subprocess tool;
(5) one clear placement/track edit; (6) only then minimum new code. Never invent maze/BFS/private routers
or generator-local `check()` hill-climbs. Keep the supported Freerouting subprocess, not a private engine.
Reproduce + quote failure → root cause → one written hypothesis → minimal edit → fresh same-command
verification + exit. Never claim progress/completion without fresh evidence. Lazy, not negligent: no
cuts to DRC/ERC, readability, constraints, safety, datasheet calibration or other gates.
Third identical check signature or corrupt attempt history exits 3 (FAIL 1, PASS 0). Preserve and repair
corrupt history before retrying; also obey the fixed-placement 3-routing-attempt cap below.
Stop outranks unbounded redraw: preserve placement and commit `wip:` + scrubbed retro
(signature, three commands/changes/exits, failed hypothesis, proposed OhmAI improvement), then choose a
distinct allowed approach. Owner only for design intent/product trade-offs. No `shortcut:` readability
debt. Review reuse before inventing: unnecessary machinery, existing tools, one placement edit?
End every stop/gate: `Skipped / not checked: …; residual risk: …`.

## Router selection
Read `docs/routing/ROUTER-GUIDE.md` and `docs/routing/router-selection.md` in the OhmAI source first. Internal handroute owns power, high-current, custom SAFETY/keepout and neck-sensitive nets. Freerouting is only for low-risk signals without custom-rule dependencies, on copies with native refill/DRC acceptance. Keep automatic run logs (see `docs/routing/FREEROUTING-RUNS.md`); never promote a clearance or SAFETY regression.

## Do, in order (4-Stage Incremental Placement + Routing)
1. **Outline & Fab rules**:
   - Put the board outline, mounting holes, and mechanical keep-outs from the enclosure/spec onto `Edge.Cuts`.
   - Put the fab's capabilities (min track/space, drill, annular ring, layer stack) into `hardware/<project>.kicad_dru`
     and `.kicad_pro`, with source URL and date. Encode `docs/safety.md` creepage/clearance rules per net class.
2. **4-Stage Incremental Placement (never place all parts at once before checking)**:
   - **Stage A — Fixed connectors & outline**: Place mechanical/edge connectors (`J*`, mounting holes, switches/LEDs
     with fixed positions) first. Multi-island courtyards (such as dual-row castellation strips `J4`) are modeled per
     disconnected courtyard loop so interior board space stays open. Run `ohmai check drc`.
   - **Stage B — Power stage & hot loops**: Place switching regulators, inductors, power switches, input/output caps,
     and Kelvin sense parts following each datasheet's layout figure. Run sub-second `ohmai check placement` to verify
     `critical_loops:` (pad-to-pad distance `max_mm` and `same_layer: true` for `C_IN -> VIN/PGND`, `L_SW -> SW`,
     HF decouplers) and `keepouts:` (e.g., `no_copper` / `no_tracks` under shielded inductor bodies), then trial-route
     the power hot loops (`ohmai layout handroute --staged`).
   - **Stage C — MCU, flash/crystal & escape fanout**: Place the MCU, flash, crystal, and per-pin decoupling caps.
     Run `ohmai check escape-room` and `ohmai layout fanout --staged` to verify every QFN/BGA pin escapes cleanly to
     planes/inner layers before placing secondary passives.
     Then, **before any power copper or pours go near them**, run `ohmai layout escape-plan <REF>[,REF2] --json`
     for every fine-pitch IC (0.4/0.5 mm QFN/QFP/DFN/SOIC) and list them in `hardware/layout.yaml`
     `escape_plan.refs` so `ohmai check escape-plan` gates them. Unescaped pins come with a reason and the
     blocking objects plus confirmed placement moves ("move C19 0.5 mm N frees 3 via slot(s), escapes pin(s)
     7,8,9"): apply `in_band` ones with `--apply-unblock` (apply-changes + D-entry, no owner question), collect
     `owner_question` ones for one batched ask, and report `pitch_clearance` pins (net-class clearance wider than
     the pitch allows) as an owner rule decision; never self-grant a custom rule. When every pin escapes, run it
     once more with `--write-reservations` so handroute and fanout keep those escapes free while power copper and
     other nets are routed.
   - **Stage D — Remaining passives & test points**: Place remaining pull-ups, series resistors, ESD arrays, and test
     points using `ohmai layout fit <REF> --scan [--staged]`.
3. **Autonomous passive package swaps & standard HF decouplers**:
   - You may **autonomously resize standard passives** (`0402`–`0805` resistors/MLCCs and `2016`–`3030` inductors) using
     `ohmai passives swap <REF> --package <PKG>` and **add/co-locate standard datasheet-recommended HF decoupling caps**
     without stopping to ask the owner, provided `ohmai check constraints` passes (effective capacitance at DC bias >=
     datasheet min, voltage/power/current/Isat/DCR ratings, JLCPCB stock & basic-part preference), ERC/DRC/parity stay
     at `0`, and the change is logged in `bom/bom.csv` and `STATUS.md`.
   - Reserve owner prompts strictly for active ICs, connectors, switches, crystals, board outline, or waiving a hard
     `R-xx` / datasheet requirement.
4. **Routing & Hard 3-Try Router Cap**:
   - Route power hot loops, USB/high-speed differential pairs, crystal, and Kelvin sense nets first (`ohmai layout handroute`).
   - Use `ohmai layout autoroute --opt-passes 2` (Freerouting, separate process on a DSN export, capped at 2
     optimization passes by default) for remaining signal nets.
   - **Hard 3-try router cap**: If routing fails to converge (unrouted nets > 0 or DRC errors) **3 times on a given
     placement**, STOP running the router immediately. Diagnose the placement bottleneck with `ohmai check escape-room`
     and `ohmai check placement`, adjust placement or resize blocking passives (`ohmai passives swap`), and re-verify
     `ohmai check placement` before routing again.
   - Use `--staged` on `ohmai layout {fit,fanout,pour,handroute}` to dry-run changes on a temporary `.kicad_pcb` copy
     before overwriting the working board.
   - **Blocked nets: diagnose, fix in band, escalate only out of band.** When handroute leaves a net split, read
     its `blocked` report (or run `ohmai layout why-blocked --net NET --json`). Work the candidates in rank order:
     - `agent`: rip and re-route the named foreign via/track yourself (another net's routing is your job).
       For a `rehome_pair` / `rehome_set` / `move_reroute`, or whenever two or more nets fight over the same pins,
       use a **regional rip-up instead of a one-net-at-a-time list**: `ohmai layout reroute-region --region REF
       --ripup NET1,NET2,... --dry-run`, check islands before/after per net, then re-run without `--dry-run` (ONE
       transaction with native refill/DRC/gate and rollback; in-band passive moves inside it get D-entries).
     - To check a specific move set someone proposed, run `why-blocked --try-move "C3:0,0.5;C4:0,0.5"`. Courtyard
       overlap with any part (inductors included) rejects it, and the report names the collision.
     - `in_band`: run `ohmai layout why-blocked --net NET --apply-unblock`. It applies the move through
       `apply-changes` (native refill/DRC, rollback) and writes the D-entry in `docs/decisions.md`. Paste its
       `apply.summary` line into the phase report / STATUS.md. Do not ask the owner about in-band moves.
     - `needs_rip`: rip the part's attached copper, re-run `--apply-unblock`, then re-route that part's nets.
     - `owner_question`: collect these; ask them one at a time per section 3b of the skill, batched at a natural
       stop, not one question per net. If the report has `agent_options` instead, try those first (regional
       rip-up, `--include-ics`, other island pairs) and only then use `escalate_if_agent_options_fail`.
     - The band is the owner's decision: `autonomous_moves` in `hardware/layout.yaml` is off (0 mm) until the
       owner sets it. Propose a band once (for example passives 0.5 mm, ICs 0) at the start of routing instead of
       asking about each move. Never self-grant a band or via-in-pad, and never propose a clearance-rule
       change as a fix. For a rule-versus-pitch pin (`pitch_clearance`), try a same-layer end-on escape or a passive
       move.
5. **Copper pours & plane continuity / neck-width check**:
   - Run `ohmai layout pour` (or verify via `ohmai check layout` / `ohmai check placement`). Every configured power/ground
     pour is checked with `pourgeom` for `pieces == 1` (zero islands) and `min_neck >= threshold`, reporting the exact
     `(x, y)` board coordinates of the narrowest neck.
6a. **Silkscreen reference designators (`ohmai layout silk`)**: refs stay on the silkscreen only for main components
   (ICs, connectors, inductors, power FETs, fuses, switches, LEDs, test/debug headers); passives and small discretes
   keep them on `F.Fab` only. Main labels that touch pads or the board edge are nudged at most `silk.nudge.max_distance`
   mm (default 2.0) from their part, otherwise moved to the fab layer and reported. Dry run by default; `--staged` or
   `--apply` (timestamped `.bak`). Config: `silk:` in `hardware/layout.yaml` (docs/LAYOUT.md). Never hand-nudge labels
   across a dense board.
6. **3D models (`ohmai kicad-libs models`)**:
   - Standard behavior of the tool, the same for every project (no project setting or decision needed):
     `ohmai kicad-libs models` fetches the official KiCad `.step` models the board and the project-library footprints
     reference into the tracked project library `hardware/lib/OhmAI_Project.3dshapes/`, rewrites their model references
     (`${KICAD9_3DMODEL_DIR}/<Lib>.3dshapes/...` and bare `<Lib>.3dshapes/...`) to
     `${KIPRJMOD}/lib/OhmAI_Project.3dshapes/<file>.step` (timestamped `.bak` of each changed file), and writes
     `README.md` in that folder with the CC-BY-SA-4.0 and KiCad libraries exception attribution. Commit
     `hardware/lib/OhmAI_Project.3dshapes/`, so a fresh checkout has every 3D body without the gitignored
     `out/3dmodels/` (only the report `manifest.json` stays there) or an installed KiCad 3D model library. Run it and
     verify 3D body coverage before rendering 3D views for the gate.
   - Exit status: 0 when every referenced model exists; 1 when a model is still missing (a project-local file that does
     not exist, reported as missing locally, or, with `--no-dummy`, an official model without a body).
   - Project-local models (`${KIPRJMOD}/...`, absolute or other-variable paths) are never downloaded or replaced by a
     generated body. Official file names missing from the pinned model set are mapped to the existing equivalent (listed as
     `substituted_models`; `kicad.model_synonyms` in `ohmai.yaml` adds more). Read the `unresolved_models` report
     (printed as `UNRESOLVED`) and fix or accept each entry before the 3D render.
   - `ohmai check 3d-models` lists board and project-library footprints whose 3D model entry is missing or does not
     resolve (`${KIPRJMOD}` = the KiCad project dir; `${KICAD9_3DMODEL_DIR}` = the installed 3D library when it holds
     the file, else `hardware/lib/OhmAI_Project.3dshapes/`). `ohmai kicad-libs
     import|fetch` always ships a model: when the source has none (or lacks the file) a parametric box from the
     footprint's fab/courtyard/pad extents and a package height is written to `hardware/lib/<lib>.3dshapes/` and
     referenced by the footprint (recorded as `generated_models` in `lib/manifest.yaml`). Replace it with the
     manufacturer's STEP when you have one.
7. **Pre-review self-audit (`layout_checklist`) & `ohmai check layout --gate`**:
   - Every item in `layout_checklist:` across `parts/constraints/*.yaml` and `hardware/layout.yaml` must be verified
     (`verified: true` with evidence, plus automated `critical_loops` and `keepouts`) before `ohmai review start layout`
     opens the independent review brief.

## Gate (AI review + Owner visual/mechanical sign-off)
Alongside the independent AI review (`review:layout`), require a lightweight **owner visual/mechanical sign-off**
on the 2D and 3D board renders (`docs/layout/routed-2d.png` / `docs/layout/routed-top.png`, `docs/layout/routed-bottom.png`,
and `docs/layout/routed-3d.png`):
- Connector positions, orientation, and cable/plug insertion clearance
- Button and LED ergonomics and visibility
- Keepouts, height restrictions, and mounting / castellation edges
- 1:1 paper print (footprints against real parts) and pin-1/rotation of every IC, diode, and polarised part
Record the owner's visual sign-off in `hardware/layout.yaml` (`layout_checklist`) or `STATUS.md` before locking the layout gate.

## Independent review
Before the gate: `ohmai review start layout` (automatically runs the pre-review `placement` & `layout_checklist`
self-audit), get an independent review at the highest feasible level (skill section 3a), resolve every finding in
`reviews/layout/resolutions.md`; `ohmai check review:layout` must pass. Ref = a commit hash; with `anonymous: true` in `ohmai.yaml` (public repos that may ship as a fresh single commit) also `YYYY-MM-DD <repo-relative evidence file>` or `D-NNN`. Do not assume git history survives a release.

**Fix first.** When an independent review fails or has open findings, fix every finding before anything else; a failed review's findings are issues to fix, not a choice for the owner. Never ask the owner which findings to fix and which to accept. Ask the owner only about a finding that genuinely needs an owner decision: a real design trade-off, a waiver of a hard requirement, an item only the owner can check (mechanical clearance, visual sign-off), or an existing owner-decision category (active ICs, connectors, switches, crystals, board outline). Record it as `pending` with its category (`category: <name>` in Reason), and record `accepted` only with evidence of the owner's acceptance (a `D-NNN` in `docs/decisions.md` or a repo-relative file where the owner approved). `ohmai check review:<phase>` enforces this (docs/REVIEWS.md, "Fix first").

If this gate's `min_independence` cannot be met, try every better level first and document why each was not
available; only then ask the owner for a waiver (`accepted_independence`, skill section 3a, docs/REVIEWS.md).
