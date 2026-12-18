<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- Copyright 2026 The OhmAI contributors -->
# Layout steps (phase 8)

Project settings live in `hardware/layout.yaml` (or the file named by ohmai.yaml `layout.config`). Board rules
(net classes, via size, hole and edge minimums) come from the board's `.kicad_pro`; the file may override them.
Unknown keys are errors. Coordinates are KiCad board mm. Nothing here has defaults tied to one board: every net
name, reference, layer and area comes from the project file.

## Escape room (`ohmai check escape-room`, `ohmai layout fit`)

Placement rules for fine-pitch QFN/QFP parts, checked on the placed board before routing. They come from a
4-layer board whose autorouter plateaued at 22-75 open connections until the placement around its QFN-60 was
reworked (reference-board D-021); every rule is one of the things that rework had to fix.

| Rule | Fails when |
|---|---|
| toe-gap | the copper gap from a side's pin toes to another part's pad is below via + 2 x clearance (one escape via) |
| flash-facing | a two-column flash has its columns across the line to the MCU, or its pin order is mirrored (links cross) |
| edge-lane | a small part sits between a cap of the MCU's column and the edge / castellation pad it faces |
| ring-vias | a plane / stitching via sits in the escape ring (toes .. toes + via + 2 x clearance); before routing only |
| inductor | an inductor's switch-node pad is its far pad from the IC pins it connects to |
| ring-fill | courtyards fill more than `ring_fill_max` (0.6) of the `ring_fill_width` (2 mm) ring around the MCU |
| side-capacity | a QFN side has more signal pins to escape than outward lanes + via sites under the body (estimate) |

```yaml
escape_room:
  parts: [{ref: U1, exempt: [C16], skip_nets: ["^(DVDD|VREG_.*)$"]}]   # exempt: datasheet-placed parts
  flash: [{ref: U2, to: U1}]
  inductors: [{ref: L1, to: U1, nets: [VREG_LX]}]
  edge_parts: [J4]
```

Geometry is axis-aligned boxes read from the .kicad_pcb (exact at 0/90/180/270 degrees, conservative otherwise);
side capacity is an estimate (lanes in a band past the toes, staggered via rows between heels and exposed pad).

`ohmai layout fit REF --at x,y[,rot]` says whether a part fits there (courtyard overlaps on its side, board edge
with `--edge-margin`); `--scan [--radius R --rots 0,90]` lists the nearest free spots; `--rules` re-runs the
escape-room rules with the part moved; `--ignore` leaves out parts you are about to move as well.

## Sub-second placement check (`ohmai check placement`) & pre-review `layout_checklist`

`ohmai check placement` (also run as part of `ohmai check layout` and enforced before `ohmai review start layout`)
evaluates `critical_loops:`, `keepouts:`, `layout_checklist:`, and `pour:` directly against `.kicad_pcb` in `< 1 s`:

- **`critical_loops`**: Checks maximum edge-to-edge pad distance (`max_mm`) and optional `same_layer: true` between pin/pad
  endpoints (defined in `hardware/layout.yaml` or `parts/constraints/*.yaml`), e.g. `C_IN -> VIN/PGND <= 2.5 mm`,
  `L_SW -> SW <= 3.0 mm`, decouplers `<= 3.5 mm`.
- **`keepouts`**: Checks rectangular keepout zones (`no_copper`, `no_tracks`, `no_vias`, or relative `ref` under-body
  keepouts such as under a shielded inductor) across specified copper layers.
- **`layout_checklist`**: Machine-verifiable datasheet layout checklist items in `parts/constraints/*.yaml` or
  `hardware/layout.yaml` (`id`, `rule`, `verified: true`, `cite: {page: N}`).
- **Multi-island courtyards**: Disconnected `fp_rect`/`fp_poly`/`fp_line` loops on `F.CrtYd`/`B.CrtYd` (such as dual-row
  castellated edge strips `J4`) are parsed into separate `courtyards: list[Box]` islands so components placed between the
  two rows pass `ohmai layout fit` without `--ignore-courtyard`.
- **Plane continuity & neck-width (`pourgeom`)**: Checks filled zones for `pieces == 1` and `min_neck >= threshold`,
  reporting the exact `(x, y)` coordinates of the narrowest neck.

## Layout CLI subcommands & `--staged` dry-runs

When to use handroute versus Freerouting, how to scope a run, and the
acceptance gates: [routing/ROUTER-GUIDE.md](routing/ROUTER-GUIDE.md).
Per-run log template: [routing/FREEROUTING-RUNS.md](routing/FREEROUTING-RUNS.md).


- `ohmai layout fit <REF> --at x,y[,rot] [--scan] [--rules] [--staged]`
- `ohmai layout fanout [--nets REGEX] [--exclude-pad REF.PAD] [--exclude-near REF.PAD:radius_mm] [--staged]`
- `ohmai layout autoroute [--opt-passes 2] [--timeout 00:10:00]` (hard 3-try router cap on any fixed placement)
- `ohmai layout pour [--net NET --layer LAYER] [--staged | --board PCB] [--section x=MM|y=MM] [--width-at X,Y]`
- `ohmai layout handroute route --nets NET1,NET2 [--budget-seconds 60] [--max-total-expand 2500000] [--max-searches 128] [--staged]`
- `ohmai layout silk [--apply | --staged] [--board PCB] [--strict] [--json]` (silkscreen reference-designator policy, below)
- `ohmai layout why-blocked --net NET [--from REF[.PAD]|X,Y] [--to ...] [--board PCB | --staged] [--include-ics] [--apply-unblock [--dry-run]]`

### Silkscreen reference designators (`ohmai layout silk`)

Only main components keep their reference designator on the silkscreen: ICs, connectors, inductors, power FETs,
fuses, switches, LEDs and test/debug headers. Passives and small discretes (resistors, capacitors, small diodes and
TVS, SOT-23 transistors, mounting holes) keep it on the fabrication layer only (`F.Fab`/`B.Fab`; hidden when the
footprint already has a `${REFERENCE}` text there). The policy is applied as a finalizer step on the board: the
default is a dry run, `--staged` writes a copy, `--apply` writes the board after a timestamped `.bak`.

A main label that touches a pad, via, the board edge or another label is nudged to the nearest free spot around its
parent footprint, but never further than `nudge.max_distance` mm (box to box). A label with no free spot within the
bound goes to the fabrication layer (`nudge.on_fail: fab`), is hidden (`hide`) or stays (`keep`), and is listed as
unplaced in the report (`--strict` exits 1). Label geometry is approximate; the footprints' own silk graphics are not
considered, so run DRC (`silk_overlap`, `silk_over_copper`) afterwards.

```yaml
# hardware/layout.yaml (all keys optional; these are the defaults)
silk:
  enabled: true
  main_prefixes: [U, IC, J, JP, P, CN, L, Q, SW, S, LED, F, FH]   # leading letters of the reference
  main_libs: [Connector, LED_, Fuse, Inductor_, Button_Switch]    # footprint library name starts with
  main_refs: []                      # always main
  hide_refs: []                      # never main (wins)
  small_prefixes: [Q]                # of these, footprints matching small_footprints are not main
  small_footprints: ['^SOT-23', '^SOT-323', '^SOT-523', '^SOT-723', '^SC-70', '^SOD-']
  nudge: {enabled: true, max_distance: 2.0, step: 0.25, clearance: 0.15, char_width: 0.9, on_fail: fab, pull_back: true}
```

### Autoroute fixed-copper normalization

The DSN patch joins degree-two chains with identical net, width, layer and fixed
state into a single polyline. Vertices, branches and copper geometry are unchanged.
This avoids Freerouting 2.2.4's search-tree NPE while normalizing split fixed wires (optional on 2.5.0+ where upstream #721 is fixed; `autoroute.dsn.coalesce_fixed_chains`).
Wrapped paths, quoted net names and fractional coordinates are fixed too. SES
progress counts multiline `network_out` copper (implicit route type), excluding
explicit `protect` / `fix` items. Refill and DRC the candidate before promoting;
a completed autorouter run is not a DRC pass.

### Bounded handroute

The time, total expansion and search-count caps are shared across every net and
width attempt. Layout YAML keys are `handroute.budget_seconds`, `max_total_expand`
and `max_searches`; `max_expand` remains the individual-search cap. A path must
join at least two terminal islands to count as progress. JSON reports exhaustion,
stop reasons, unattempted nets, searches and expansions. Budget exhaustion returns
nonzero and any generated copper is partial, not a completed route.

### Blocked routes and autonomy bands (`ohmai layout why-blocked`)

When handroute leaves a net split, `route` adds a `blocked` object per net (at most
`handroute.diagnose_nets`, default 4; 0 turns it off), and `ohmai layout why-blocked --net NET`
gives the same report on demand. It is read-only and needs no KiCad.

How it works: it rebuilds the obstacle raster handroute used (same clearance growth, at the
narrowest width handroute tries), floods the reachable area of each island and picks the
closest split pair (or `--from`/`--to`). The blocked cells on the edge of each side nearest
the other side are the frontier. Every obstacle covering frontier cells is reported with its
net, ref/pad, coordinates, clearance and categories:

| category | meaning |
|---|---|
| `via_packing` | a foreign via's hole-to-hole / clearance ring blocks the via sites a layer change needs |
| `foreign_via`, `foreign_track` | foreign copper blocks track cells |
| `pad` | a foreign pad (with `ref` and `pad`) |
| `netclass_clearance` | the clearance used comes from a net class or footprint rule above Default |
| `via_site_blocked` | a pad or track blocks only via sites, not tracks |
| `zone`, `keepout`, `board_edge` | a foreign pour, an unfilled zone outline, the edge clearance |

Unblock candidates are kept only when a reachability re-check confirms they open a path:
rehome one foreign via or track segment (or a pair, when no single one is enough), or move
one part by 0.25 / 0.5 / 0.75 mm in a cardinal direction (passives by default;
`--include-ics` adds other parts, slower). A move must also pass a local check: no new
courtyard overlap, board edge or pad-to-copper clearance violation. Cost ranks them:
via 1.0, track 1.5 + 0.2 per mm, part move 1.0 + 2 per mm + 0.5 per attached copper item.
Reachability ignores the A* budget and the spacing between the route's own vias, so
`status: reachable` means budget, width or own-via pitch, not foreign copper.

Each candidate carries an `autonomy` value:

- `agent`: rehoming another net's copper is routing work; the agent does it (rip, re-route).
- `in_band`: a part move inside the project's band (below). The agent may apply it.
- `needs_rip`: in band, but the part has attached copper; rip it first, then retry.
- `owner_question`: outside the band; `owner_question` holds the full question text.

If nothing small works, the report lists `agent_options` (regional rip-up, `--include-ics`,
other island pairs) and `escalate_if_agent_options_fail` with the owner-level options
(via-in-pad, larger placement change; clearance-rule changes are never suggested). `owner_questions` is empty
whenever the agent still has something it can do itself.

Autonomy bands live in `hardware/layout.yaml` and are off by default:

```yaml
autonomous_moves:
  passives_mm: 0.5          # max move for R/C/L/FB (0 = off, every move is an owner question)
  ics_mm: 0.0               # max move for U/IC/Q; other parts (connectors, switches) are never in band
  require_decision_log: true
  passive_prefixes: [R, C, L, FB]
  ic_prefixes: [U, IC, Q]
  steps: [0.25, 0.5, 0.75]  # candidate move sizes, mm (max 2.0)
```

`ohmai layout why-blocked --net NET --apply-unblock` applies the best `in_band` move only.
It re-runs the local check, writes a `footprint.move` change list and applies it through
`ohmai layout apply-changes` (native refill, DRC guard, rollback; `--dry-run` validates
without writing). On success it appends a `D-NNN` entry to `docs/decisions.md` ("Decided by:
agent, within the owner-set autonomy band", with a machine-readable `ohmai-decision` comment)
and returns `apply.summary`, one line to paste into the phase report. Anything else is not
applied: IC moves beyond `ics_mm`, bigger moves and via-in-pad stay owner questions (the tool never
proposes a clearance exception). `--no-native` skips KiCad (local check only, no refill); use it only where
KiCad is missing and refill/DRC afterwards.

Example (trimmed):

```json
{"net": "SIG", "status": "blocked", "islands": 2, "track_width_mm": 0.15,
 "pair": {"from": {"island": 0, "at": [103.0, 110.0]}, "to": {"island": 1, "at": [117.0, 110.0]}, "gap_mm": 13.4},
 "by_category": {"foreign_track": 2, "pad": 2},
 "frontier": {"from": {"cells": 96, "closest_gap_mm": 0.55, "at": [109.725, 107.725], "blocked": "track on F.Cu"}},
 "blockers": [{"id": 1, "kind": "pad", "net": "N1", "ref": "C1", "pad": "1", "at": [110.0, 110.55],
               "clearance_mm": 0.1, "categories": ["pad"], "frontier_cells": 41, "gap_to_other_side_mm": 0.602,
               "sides": ["from", "to"]}],
 "candidates": [{"rank": 1, "action": "move_part", "ref": "C1", "class": "passive", "from": [110.0, 110.25],
                 "to": [110.75, 110.25], "vector_mm": [0.75, 0.0], "distance_mm": 0.75, "attached_copper": [],
                 "confirmed": true, "local_check": "pass", "cost": 2.5, "autonomy": "in_band",
                 "how": "ohmai layout why-blocked --net SIG --apply-unblock (native refill/DRC via apply-changes)"},
                {"rank": 2, "action": "rehome_track", "net": "WALL", "cost": 3.27, "autonomy": "agent"}],
 "owner_questions": []}
```

### Skip sets, part combos and move + reroute (why-blocked, 0.3)

The candidate search models what a board designer does by hand:

- **Skip sets.** A candidate may remove a set of 1 to 3 foreign items (local same-net runs of
  tracks and vias near the frontier, both sides interleaved). It is kept when the target path
  exists without them, and it is `rehome_confirmed` only when every removed net can be re-routed
  around the new path (`rehomes`, `target_path`, `plan`). `how` gives the matching
  `reroute-region` command.
- **Candidate parts.** Every passive whose pads, courtyard or attached copper lies in the blocking
  alley or frontier, not only the endpoint part. Two-move combinations of different parts are
  tried when no single move opens the route; both moves must be jointly legal.
- **Move + reroute** (`move_reroute`). The moved parts' attached copper is ripped, the parts move,
  the target is routed and every ripped net is re-routed, all in one candidate. It is confirmed end
  to end in three orders (target first while keeping via sites near ripped pins free, target first,
  ripped nets first). When rehoming alone fails, the joint search also tries moving the passives
  that the ripped runs connect to. `--apply-unblock` applies an in-band `move_reroute` or
  `move_parts` as ONE apply-changes transaction with a D-entry. The gate requires that the target's
  islands drop and that no other net gains one.
- **Hard placement constraints.** Courtyards of every footprint on the same side (an inductor
  included), copper clearance and the board edge. `--try-move "C3:0,0.5;C4:0,0.5"` evaluates a
  given move set (mm, +y = south). The report says whether the set is legal (and every collision if
  not), whether it opens the route, and whether its attached copper re-routes.
- **Island pair.** `pair.reason` always says why that pair was picked: the closest split pair
  (with the number of split pairs), or `--from` / `--to` (`REF.PAD` or `X,Y`; the other end is the
  closest island it cannot reach). `islands_detail` lists the pads on each island.
- **Machine-readable causes.** Each blocker has a `reason`: `clearance:copper` (plain copper in the
  way), `clearance:rule` (a footprint or net-class rule sets the clearance, `required_mm`),
  `layer_rule`, or `keepout`.
- **Raster.** The diagnosis uses `grid.diagnose_res` (default 0.025 mm) so 0.4 mm pin escapes are
  visible. Grown obstacle rectangles block the cells whose centre lies inside them, the same rule as
  pad shapes.

Routing layers and layer rules. With no explicit `signal_layers`, handroute and why-blocked use
every copper layer on the board (F, In1..InN, B). Inner layers cost the same as outer ones
(`handroute.inner.cost`, default 1.0; `layer_cost: {In2.Cu: 3}` overrides one layer). Plane
layers (`planes`) still allow only short runs (`inner.max_run`); a path that breaks this is
re-planned without them. Project restrictions go in `handroute.layer_rules`:

```yaml
handroute:
  pour_vias: true            # a foreign filled pour does not block via sites (tracks still do)
  layer_rules:
    - {name: "no In2 under the buck", layers: [In2.Cu], ref: L1, margin: 2.0, forbid: true}
    - {name: "avoid In1 near the charger", layers: [In1.Cu], box: [80, 60, 95, 75], cost: 4}
    - {name: "SIG stays on top", layers: [B.Cu], nets: "^SIG$", forbid: true}
```

Each rule sets exactly one of `forbid: true` (cells blocked) or `cost: N` (a per-cell penalty).
The area is `box`, a part's courtyard plus `margin`, or the whole board, and `nets` is a regex.

### Regional rip-up (`ohmai layout reroute-region`)

Prefer this over routing nets one at a time when several nets fight over the same pins:

```
ohmai layout reroute-region --region U1 --ripup NET1,NET2[,..] [--margin 2] [--rip-fanout]
                            [--rounds 3] [--no-moves] [--dry-run] [--no-native] [--json]
```

- `--region` is a part (courtyard + `--margin`, default `reroute.margin` 2.0 mm) or a box
  `x0,y0,x1,y1`. The listed nets' straight segments that cross the box and their through vias
  inside it are ripped. `--rip-fanout` also rips pad-to-via stubs (up to `reroute.fanout_stub`)
  of the region's parts, and their nets join the replan. Arcs and blind/buried vias are kept and
  reported.
- The replan seeds each net with the escape plan of the region's fine-pitch parts (staggered via
  sites, `escape_plan.refs` or ICs with 8 or more pads), planned on the ripped board. Other nets'
  reservations stay as obstacles. The nets are routed together with handroute's A* (narrowest net
  class first, then failed nets first for up to `--rounds`), and seed pieces a route does not use
  are pruned. Reservations of pins that already carry copper drop automatically.
- Nets still split get a why-blocked pass on the replanned board. An in-band part move
  (`move_part`, `move_parts`, `move_reroute`) goes into the same transaction and gets a D-entry.
  Out-of-band moves come back as an owner question.
- The report lists islands per net (before -> after rip -> after replan), the seeds, the moves
  and the status (`connected`, `improved`, `unchanged`, `regression`). Only `connected` or
  `improved` plans are committed, and a plan that adds islands to any net is refused.
- `restored` is a failure: copper was ripped, the replan could not route it (no path, A* budget hit,
  nothing fit) and the original copper was put back, so the final board equals the original. The
  report says `FAILED`, the JSON has `"status": "restored"`, `"failed": true`, `"restored_original":
  true` and `"ok": false` (with a `timeout` note when a budget was hit), nothing is written and the
  exit code is 1. It is never reported as `connected` or `nothing to change`. Every status other than
  `connected` / `improved` exits 1.
- Commit: ONE apply-changes transaction (moves, deletes with exact `expect` values, adds) with
  native refill, DRC guard and a gate on the refilled candidate: no replanned net may end with more
  islands than planned, and no planned part may lose an escape. Any failure leaves the board
  unchanged. `--dry-run` writes the change list (`work_dir/reroute/<ts>/change-list.json`) and
  validates it without writing. `--no-native` uses the local writer and the gate only (no refill
  or DRC), which is for hosts without KiCad.

Fanout steers each pin to its own reserved site first (`reserved_sites` in the summary), so
fanout and the escape plan agree.

### Escape planning (`ohmai layout escape-plan`)

`ohmai layout escape-plan U1[,U2] [--board PCB | --staged] [--json]` reserves a legal escape for
every connected signal pin of QFN/QFP/DFN/SOIC-class parts (built for 0.4 / 0.5 mm pitch) before
any copper goes down. It is read-only and needs no KiCad. Each pin gets one of:

- `via`: a stub from the toe to a via site (size from the pin's net class), no via-in-pad;
- `stub`: an F-layer stub straight (or slightly doglegged) to open space, or straight to a nearby
  pad of the same net (`to: C5.1`);
- `pour` (net in `pour_nets`), `existing` (copper already on the pin), `existing_locked` (the copper
  on the pin is locked in KiCad, or its net matches `escape_plan.keep_nets`; kept even with
  `--unrouted`), `nc`, `single_pin`, `skipped` (`escape_plan.skip_nets`, plus the part's
  `escape_room.parts[].skip_nets`), `exposed_pad`;
- `unescaped`, with a specific `reason`, `blocking` objects and `blocker_ids`: `packing` (legal sites
  exist but the other pins' reservations take them; `blocking` names those pins), `clearance:copper`
  (foreign copper or pads in the way), `clearance:rule` (the part's own neighbour pin under its
  footprint / net-class rule), `courtyard`, `keepout`, `board_edge`, `no_open_space`, or
  `pitch_clearance` with `required_mm` / `available_mm` (the rule needs more than the pitch leaves
  along the neck inside the pad). For `pitch_clearance` the note suggests a same-layer escape that
  leaves the pad end-on, routing the net with locked / hot-loop copper, or a passive move. The tool
  never suggests a clearance-rule change.

Legality is geometric (shapely, not the raster): every stub and via clears foreign pads, tracks,
vias, filled zones of non-plane nets, unfilled zone outlines and `keepouts` by the KiCad clearance
(max of both net classes, `pad_clearances`), vias stay out of other parts' courtyards
(`via_in_courtyard: false`) and off the board edge. The pins are solved jointly: copper clearance
between different nets and hole-to-hole between all vias. A most-constrained-first greedy pass
goes first; if pins are left over, a budgeted branch-and-bound with forward checking searches for
the assignment that escapes the most pins, which staggers via rings at fine pitch.

Placement feedback: for unescaped pins (except `pitch_clearance`) the nearby passives (named
blockers first, then those within `via_reach` + 1 mm) are moved by each `autonomous_moves.steps`
size in each cardinal direction. A move must pass the same local check as why-blocked, then the
planner re-runs on the moved board. Per part and direction the smallest step that frees the most
pins is kept, e.g. `move C1 0.5 mm E frees 9 via slot(s), escapes pin(s) 18,19,20,21,22,23`
(`via slots`: a greedy count of legal via sites one via pitch apart). Each move has the same
`autonomy` value as why-blocked (`in_band`, `needs_rip`, `owner_question` with the question text).
`--apply-unblock [--dry-run] [--no-native]` applies the best `in_band` move through apply-changes,
appends a D-entry ("to escape U1 pins ...") and re-plans; `--include-ics` also tries other parts;
`--no-moves` skips the feedback. `--unrouted` plans as if before routing (signal tracks and vias
ignored, pour nets, locked copper and `keep_nets` keep theirs), which is useful for checking an
already-routed board.

Reservations (opt-in): `--write-reservations` writes the plan to
`hardware/layout/escape-reservations.json` (`escape_plan.reservations`). While the file exists,
handroute (and why-blocked) treat other nets' reserved stubs and via sites as copper, and fanout
rejects escapes that would violate them; a pin's own reservation never blocks its net. Delete the
file, or re-run with `--write-reservations`, to release or refresh it. Fanout steers a pin to its own
reserved site first. A reservation whose pin already carries same-net copper is dropped automatically.

Gate check: `ohmai check escape-plan` (phase 8, after `escape-room`) fails on any unescaped pin of
the parts in `escape_plan.refs`; it is skipped when the list is empty. Pins that already have
copper count as escaped, so the check holds on a routed board too.

Lint: `ohmai check plane-layers` (phase 8) lists existing signal copper on each declared plane layer
(`planes:`, e.g. `GND: In1.Cu`) with per-net track mm. The router never adds signal copper there, but
legacy tracks split the plane and block through vias. It is a WARN by default; set
`checks: {plane_layers: {severity: fail}}` in `ohmai.yaml` to make it a FAIL.

```yaml
escape_plan:
  refs: [U1, U3]          # parts the check covers (empty: check skipped)
  pour_nets: null         # regex list; default: layout planes + nets with a filled zone
  skip_nets: []           # regex list of nets that need no escape
  prefer: via             # via | stub, when both are free
  stub_len: 1.0           # mm beyond the toe for a stub to open space
  via_reach: 1.6          # mm, farthest via site beyond the toe
  lateral: 1.0            # mm, farthest sideways offset of a via site
  step: 0.1               # candidate grid, mm
  open_reach: 2.5         # mm beyond the part courtyard that counts as open space
  via_in_courtyard: false
  reservations: hardware/layout/escape-reservations.json
  max_parts: 6            # passives tried by placement feedback
```

Example (trimmed, `--json`):

```json
{"ref": "U1", "escaped": 4, "unescaped": ["18", "19", "20", "21", "22", "23"],
 "summary": {"via": 4, "unescaped": 6, "pour": 1, "exposed_pad": 1, "nc": 20},
 "pins": [{"pin": "17", "net": "/S17", "kind": "via", "stub": [[112.25, 111.4], [112.45, 111.7]],
           "layer": "F.Cu", "width": 0.15, "via": [112.45, 111.7], "via_d": 0.45, "drill": 0.2},
          {"pin": "18", "net": "/S18", "kind": "unescaped", "legal_sites": 0, "reason": "courtyard",
           "blocking": [{"kind": "courtyard", "name": "courtyard C1", "ref": "C1"},
                        {"kind": "pad", "name": "pad C1.1", "net": "/P1", "ref": "C1"}]}],
 "feedback": [{"rank": 1, "action": "move_part", "ref": "C1", "class": "passive", "from": [113.0, 110.0],
               "to": [113.5, 110.0], "vector_mm": [0.5, 0.0], "direction": "E", "distance_mm": 0.5,
               "escapes_pins": ["18", "19", "20", "21", "22", "23"], "via_slots_gained": 9,
               "still_unescaped": [], "confirmed": true, "local_check": "pass", "autonomy": "in_band",
               "text": "move C1 0.5 mm E frees 9 via slot(s), escapes pin(s) 18,19,20,21,22,23",
               "how": "ohmai layout escape-plan U1 --apply-unblock (native refill/DRC via apply-changes)"}]}
```

Not modelled yet: corridor capacity for stubs that must run between other parts after leaving
open space, via-in-pad, and blind/buried vias.

### Fanout selection and protected areas

`--nets '^GND$'` selects only matching pads, overriding the configured escape refs;
it does not require editing `fanout.escape`. `--exclude-pad REF.PAD` skips a source
pad. Repeat `--exclude-near REF.PAD:radius_mm` to protect circular areas: both the
via disk and the entire stub must remain outside. Unknown pads and invalid radii
are errors. YAML equivalents: `fanout.nets`, `exclude_pads` and `exclude_near`.

Foreign-net class clearance is the maximum of the two classes. The IC toe-gap
exception never lowers clearances of 1 mm or more. Custom `.kicad_dru` clearance
rules with footprint selectors are conservatively applied to the whole selected
footprint, even when their condition restricts a narrower pairing. This is not a
full KiCad rule-expression evaluator; always run DRC with the project rules.

### Initial versus predicted connectivity

`initial_islands` describes copper on the input board; `predicted_islands` (also
`remaining_islands` for compatibility) describes the proposed routing result.
Never treat a dry-run prediction of one island as proof that the input board is
already closed: check `initial_islands` or `already_connected_nets`. Dry runs write
no copper, even with `--staged`; `copper_written` states whether this call wrote
proposed copper. The zone model keeps actual filled polygons, including concavities,
instead of treating their enclosing rectangles as copper. Refill and DRC remain
the authority for the written board's connectivity.

The island model matches KiCad connectivity on the stored fill: pads of the same footprint
that touch through a custom pad's primitives (an exposed pad joined to drain legs) are one
island, and vias and through-hole pads reach filled pours on every copper layer, including
inner planes that are not routing layers. On the stereo reference board every net's
`initial_islands` equals a KiCad union-find count after refill. The count uses the fill stored
in the board; refill first if the pours are stale.

Handroute also respects resolved custom footprint safety clearances for both
track and via occupancy. Copper inside a foreign safety envelope is never
reopened as an A* seed merely because an own-net pad or track overlaps it.

### Handroute manufacturing floor and native acceptance gate

Routing widths (including `neck_w` and `alt_widths`) cannot fall below the greater
of 0.127 mm, the board minimum track/connection width, and an explicit class
`min_width`/`min_track_width`. A class `width`/KiCad `track_width` is a preferred width,
not itself a minimum. A corridor below the floor is blocked; the search may take
another corridor or change layers. Diagonal moves cannot squeeze between blocked
orthogonal cells. Terminal stubs enter the copper core rather than merely
clipping an edge: a nominally wide track can otherwise have a much narrower
physical connection. Circle, oval, roundrect and rotated rectangle terminals use
inscribed real pad copper, never the empty corners of placement bounding boxes.
Custom pads are their anchor (circle or rect, from `(options (anchor ...))`) plus every copper
primitive: filled `gr_poly`, `gr_rect`, `gr_circle`, and stroked lines, arcs, outlines and
bezier control polylines, each grown by its stroke width and rotated with the pad. Never the
primitive bounding box. Unsupported pad shapes (trapezoid) remain non-routable terminals rather
than inventing copper. Custom `edge_clearance` constraints also raise both handroute and fanout setbacks.
Via placement uses the **via** radius against tracks and
other vias, including drill-to-drill spacing, rather than the smaller track radius.

Foreign filled power pours are protected using their actual polygons; they must
not be cut into disconnected islands by new tracks. Configured plane nets can
still refill around routes, but are subject to the same final connectivity guard.

The CLI validates a proposal before writing copper: on private board/project/rule
copies it refills zones with `pcbnew`, then runs
`kicad-cli pcb drc --format json --severity-all`. It refuses new sub-floor contacts,
new copper clearance/short/crossing violations, or an increased KiCad unconnected
item count on **any** net (including non-target nets). Existing warnings are not
silently treated as new routing failures. This is an atomic back-off, not a promise
to find a second complete routing solution after a DRC rejection. The result's
`verification` and `rejected_proposal` explain attempted progress; accepted copper
counts remain zero on rejection and `proposal_rejected` is true. Full before/after
DRC JSON and candidate copper are retained in a unique run directory under
`work_dir/handroute-verification/`, even when the proposal is rejected. The
`verification.before_drc`, `after_drc` and `evidence_dir` fields locate the evidence. An existing
staged input is left untouched; a newly requested staged file contains only the
original copper. CLI rejection exits with status 1. Dry-run performs the same
native checks but never writes copper or base/routes JSON files.

`handroute apply` runs the same native gate before promotion and backs up an
existing destination with a timestamped `.bak` copy.

Native validation requires `kicad-cli` and a Python interpreter with KiCad's
`pcbnew` module (the system Python by default; override with
`OHMAI_KICAD_PYTHON`). Missing tools or validation failures reject the proposal;
there is no CLI bypass. Library callers can explicitly request `verify_drc=True`;
it is automatic when resolved board rules declare a positive `min_connection`.
Native refill has a 60-second timeout; full DRC has a 180-second timeout.
Both are separate from the bounded path-search budget.


## Versioned layout change packages

Run from the project root (the board and rules come from the normal layout config):

```sh
ohmai layout apply-changes changes/change-list.json --dry-run
ohmai layout apply-changes changes/change-list.json
```

Both commands validate **and run full native refill/JSON DRC**. Dry-run never writes the live
board. On success apply atomically replaces only the PCB with the measured, refilled candidate,
after a `name.YYYY-MM-DD_HHMM.bak` backup. The project/rules are not changed. Concurrent edits
abort the transaction. Locked footprints and locked edited/deleted copper are refused.

### Schema v1

The machine-readable schema is `ohmai/layout/change-list.schema.json` in the CLI package.
All objects reject unknown keys. All coordinates/dimensions are board mm (KiCad y down),
rotations are degrees; UUIDs are KiCad UUID strings. A package contains:

| Field | Meaning |
|---|---|
| `schema_version` | Exactly `1` |
| `base.commit` | Original local source commit, 7–40 hexadecimal characters, for provenance |
| `base.board_file` | Immutable base PCB snapshot, resolved relative to the change-list file |
| `base.sha256` | Required SHA-256 of that exact snapshot; do not point at the live PCB |
| `operations` | Nonempty ordered list; every operation has a unique descriptive `id` |

The snapshot, not a moving Git HEAD, is the comparison authority; packages work on copies
without Git. Export it from the recorded commit. Include both snapshot and list in handoffs.
Do not change the snapshot/hash merely to bypass a stale-copper conflict: first inspect and
rebase the affected operations against the new board.

| `op` | Required fields besides `id`, `op` |
|---|---|
| `via.add` | `net`, `at:[x,y]`, `diameter`, `drill`, `layers:["F.Cu","B.Cu"]` |
| `via.delete` | `uuid`, `expect` containing **all** the via.add geometry/net fields |
| `track.add` | `net`, `layer`, `start:[x,y]`, `end:[x,y]`, `width` |
| `track.delete` | `uuid`, `expect` containing **all** the track.add geometry/net fields |
| `zone.add` | `net`, `layer`, `polygon:[[x,y],...]`, `priority`, `clearance`, `min_thickness`, `pad_connection`, `island_removal` |
| `zone.edit` | `uuid`, `expect` with at least `net`, `layer`, `polygon` (other zone.add fields optional), `set` containing at least one editable zone setting; `set.polygon` resizes/reshapes. Optional `polygon_tolerance`, or `match: "uuid"` (see below) |
| `zone.delete` | `uuid`, `expect` with at least `net`, `layer`, `polygon`. Optional `polygon_tolerance`, or `match: "uuid"` |
| `footprint.move` | `ref`, `expect:{"at":[x,y],"rotation":degrees}`, `to:[x,y]`, optional `rotation` (absolute degrees, or `r90` / `r180` / `r270` relative). The rotated courtyard is pre-checked against unmoved parts, and the largest pad travel (a pure turn counts) is reported against `autonomous_moves` in `moves` |

Zone `pad_connection` is `solid`, `thermal` or `none`; `island_removal` is `always` or `never`.
Optional `thermal_gap` and `thermal_spoke` apply to zone add/edit and can be included in `expect`.
`zone.add` and `zone.edit` `set` also accept an optional `name` (KiCad zone name).
Zone edits may set polygon/priority/clearance/min_thickness/pad_connection/island_removal/thermal/name
settings, never net or layer. V1 edits only single-outline zones without holes, straight track
segments and through vias; arcs, blind/buried via edits and complex/multilayer-zone edits fail closed.
Polygon vertices must form a nonzero-area, non-self-intersecting outline; `zone.add` and
`zone.edit set.polygon` are checked when the change list loads, before any KiCad work, and the
error names the operation and the problem (for example `Self-intersection[5 2]`). Deletes require
both UUID and matching expected geometry/net (2 nm numeric tolerance); segment endpoints are ordered.

Zone `expect.polygon` is compared per coordinate within `polygon_tolerance` mm (default 0.005,
at most 0.1), starting at any vertex but with the same winding, so a polygon rounded to 3
decimals still matches. `"match": "uuid"` makes `expect` optional (and allows a partial one,
such as only `net`): the zone is identified by its UUID plus the base-commit fingerprint, so a
zone that was changed or added since the base commit is still refused.

Validation checks actual native copper shapes/layers, enabled layer names, known net names,
zero-length tracks, via annulus, duplicate copper and foreign-net physical overlap. Old same-net
attachments are allowed. Pours may overlap old copper because refill carves their clearances.
Copper UUIDs/geometries are compared with the snapshot (cached zone fills are excluded).
Appended tracks/vias without UUIDs are matched by native geometry with multiplicity, never
treated as unchanged merely because their UUID is absent. Such anonymous items must first be
serialized with persistent UUIDs before they can be addressed by delete/edit operations:
foreign-net overlap/clearance conflicts with added or changed copper are refused and reported
by operation ID, copper UUID and net. Edits/deletes of changed or newly added items are refused.
The native DRC remains authoritative for custom clearances, thermal spokes, plane islands and
all interactions between proposed operations.

A transaction is rejected on **any net's increased unconnected count**, any new illegal copper
or narrow connection, or increased aggregate shorts/crossings/hole-clearance/connection-width/
SAFETY/non-zone-clearance/courtyard-overlap counts (`courtyards_overlap`, `pth_inside_courtyard`,
`npth_inside_courtyard`: a part move may never add one, also under `--dry-run`). No gate can be
waived by a package. Both sides are refilled
with identical project/custom rules and at least the 0.127 mm connection-width floor.
A native refill SIGSEGV is retried at most three times from immutable input; other errors fail
immediately. `refill-attempts.json` retains return codes/stdout/stderr, including crashes.

Every invocation creates a unique `out/layout/apply-changes/` RESULTS-style package with the
**exact apply command**, validation conflicts, the original/proposed PCB and rules, full
before/after JSON DRC and a result. After-DRC evidence is written **before rollback/rejection**;
a tool/refill failure instead preserves the inputs, partial output and failure diagnostic.
Do not hand-edit a board to apply a RESULTS package: use its named apply command.


### Zone add, resize and delete

Zones are ordinary transaction operations: they are validated, dry-run, refilled, DRC-gated
and rolled back exactly like tracks and vias. `ohmai layout zones [--net REGEX] [--json]` lists
the board's copper zones (rule areas are skipped) with UUID, net, layers, name, priority and
outline, and prints a ready-to-paste `expect` for every editable zone (single layer, one outline,
no holes); other zones show why they cannot be edited. Example package (fictional board):

```json
{"schema_version": 1,
 "base": {"commit": "abcdef0", "board_file": "board.kicad_pcb", "sha256": "<sha256 of base>"},
 "operations": [
  {"id": "pwr-in2", "op": "zone.add", "name": "pwr-corridor", "net": "PWR", "layer": "In2.Cu",
   "polygon": [[4, 8], [36, 8], [36, 12], [4, 12]], "priority": 1, "clearance": 0.3,
   "min_thickness": 0.25, "pad_connection": "solid", "island_removal": "always"},
  {"id": "stitch-1", "op": "via.add", "net": "PWR", "at": [5, 10], "diameter": 0.8, "drill": 0.4,
   "layers": ["F.Cu", "B.Cu"]},
  {"id": "gnd-shrink", "op": "zone.edit", "uuid": "<uuid from ohmai layout zones>",
   "expect": {"net": "GND", "layer": "B.Cu", "polygon": [[1, 1], [39, 1], [39, 19], [1, 19]]},
   "set": {"polygon": [[1, 1], [39, 1], [39, 7], [1, 7]]}},
  {"id": "old-pour", "op": "zone.delete", "uuid": "<uuid>",
   "expect": {"net": "PWR", "layer": "F.Cu", "polygon": [[0, 0], [5, 0], [5, 5], [0, 5]]}}]}
```

Run `ohmai layout apply-changes changes.json --dry-run` first; the RESULTS package shows the
per-net unconnected counts before and after. A stale `expect` (the zone was changed since you
listed it) is refused before anything is written. UUID-only form:
`{"id": "old-pour", "op": "zone.delete", "uuid": "<uuid>", "match": "uuid"}`. Multi-layer zones and zones with holes cannot
be edited or deleted by v1 packages; change them in KiCad.

### Pour neck and width measurement (`ohmai layout pour`)

`ohmai layout pour` refills a scratch copy and measures one net on one layer: pieces, area and
the narrowest neck between the attach points (same-net vias and pads on that layer), with its
location. `--board PCB` measures any board read-only (rules from its same-stem `.kicad_pro`/
`.kicad_dru`, else the project's); `--staged` measures the staged copy. Use one or the other.

- Attach points are only the vias and pads whose copper touches the pour. Others (a via used
  only by tracks on other layers) are listed under `unattached` instead of forcing the neck to 0.
- Attach copper is merged into the pour, and holes around it (via/PTH drill holes, thermal-relief
  gaps) are filled before measuring, so a stitch via no longer reads as a 0 mm neck. Other-net
  holes are kept: they really narrow the copper. `neck_raw` is the old unpatched value and
  `holes_patched` counts filled holes. The neck search is no longer capped at 2 mm.
- `pieces_detail` gives area, attach points and neck per piece (largest first), useful when a
  layer holds several separate pours.
- `--section x=MM` / `y=MM` (repeatable) reports every crossing of that line: `chord` is the raw
  length along the cut, `width` the diameter of the largest disk that fits on the crossing, which
  equals the perpendicular width of a straight run however the cut is angled. A cut that runs
  along an outline edge (for example x=100 on a vertical jog edge) is dropped instead of reading
  as copper. `--width-at X,Y` reports the minimum chord through a point over all directions; take
  points in straight runs, since near an inside corner the shortest chord cuts the corner.

```sh
ohmai layout pour --board hardware/board.kicad_pcb --net PWR --layer In2.Cu --section x=100 --json
```

### Current sizing (`ohmai layout current`)

A screening calculator for how much copper a current path needs. It answers, per target current:
the cross-section required, the width needed on each layer alone, the width of a corridor that
uses the same width on every listed layer, and (when widths are given) the capacity, temperature
rise, resistance, voltage drop and dissipation, plus stitching-via current and count.

```sh
ohmai layout current --layers F.Cu,B.Cu,In2.Cu \
  --target continuous=15 --target combined=19.5 --target peak=20@30 \
  --width F.Cu=8 --width B.Cu=8 --width In2.Cu=8 --length 40 \
  --via-drill 0.4 --via-count 10
ohmai layout current --copper-all 2oz --target 10            # bare widths for 2 oz outer layers
ohmai layout pour --net PWR --layer In2.Cu --json > in2.json
ohmai layout current --layers In2.Cu --pour-json In2.Cu=in2.json --target continuous=15
```

- `--target NAME=AMPS[@RISE]` is repeatable; `RISE` (°C) defaults to `--rise` (20).
- Copper thickness comes from `--copper LAYER=THICK` / `--copper-all` (`1oz`, `35um`, `0.035mm`),
  else from the board stackup (`--board`, default the project board), else 1 oz outer / 0.5 oz inner.
- `--width LAYER=MM` is the narrowest width of that layer along the path; `--pour-json` takes the
  neck reported by `ohmai layout pour --json`. A layer whose pour is several separate pieces has
  neck 0, so `--pour-json` refuses it and lists `pieces_detail` necks; pass the corridor piece's
  neck with `--width`. Widths on different layers count together only if
  their necks overlap in position; the tool cannot know that, so measure honestly.
- Via barrels are π·t·(d−t) with plating `--via-plating` (default 20 µm; ask your fab) and are sized
  as internal conductors. "Per layer change" means every place the current moves between layers.
- Exit 0 when every measured check passes (or nothing was measured), 1 on any FAIL, 2 on bad input.
  `--json` gives the full machine-readable report.

Method (`--method ipc2152`, default): the curve fit of the IPC-2152 generic (external, no modifiers)
chart, A[mil²] = (117.555·ΔT^-0.913 + 1.15)·I^(0.84·ΔT^-0.108 + 1.159), which gives 513 mil² for
10 A at +20 °C against about 500 mil² read off the chart. No board-thickness, plane or copper-weight
modifiers are applied, so results are conservative for boards with planes. `--method ipc2221` uses
the legacy I = k·ΔT^0.44·A^0.725 (k = 0.048 external, 0.024 internal). Resistance uses copper
ρ = 1.72e-8 Ω·m at 20 °C, α = 0.00393/K, at ambient plus the computed rise. This is a sizing
aid, not a thermal simulation: hot components, enclosures and adjacent heat sources are ignored.

### Shared deterministic native refill

All refill paths use `layout/refill.py`: guard (including handroute and apply-changes),
and pour measurement. `layout pour` now measures a freshly refilled scratch copy rather than
trusting cached polygons; its JSON names `measured_board` and durable `refill` evidence.
Neither source PCB nor project/rules are changed by pour measurement.

**Place matching `.kicad_pro` and `.kicad_dru` beside the scratch `.kicad_pcb`, under the same
stem, before `pcbnew.LoadBoard`.** KiCad initializes its DRC engine/custom rules and netclass
caches during load. Do not load a naked PCB and call `BOARD.SetProject` afterwards: switching
an initialized board can crash in native code and leaves the old DRC rule context. Native
apply staging follows the same no-project-switch rule. Save with `skipSettings=True`.

Each refill attempt gets immutable same-stem input/rule copies in a fresh subprocess. The
first uses KiCad's normal all-zone fill; a SIGSEGV retries in a new process pinned to one
allowed CPU (where supported), then a third clean one-CPU process with explicit netclass/
connectivity rebuilding. These are equivalent all-zone fill paths, not per-zone partial
results. No failed output is reused and no cached fill is accepted as a fallback. Other
errors fail immediately. KiCad 9.0.2 has no standalone CLI fill subcommand; DRC/export must
not be mistaken for a refill. Do not rely on `MaximumThreads` advanced config in headless
9.0.2: its configuration loader returns defaults without a wx application.

`refill-attempts.json` records every mode/return code/stdout/stderr and the successful
canonical filled-polygon SHA-256. Canonicalization ignores generated UUIDs, polygon order, winding and starting vertex,
but preserves zone geometry/net/layers, duplicate-zone multiplicity, island flags and actual
vertices in integer IU.
Keep full PCB/pro/dru, native fault traces and partial files for any failed attempt. A
successful fill never overwrites project settings. Timestamped backups precede overwritten
outputs/evidence. The normal and recovery paths must produce the same canonical polygons;
use synthetic mocked-native tests in the normal suite and real-KiCad repeated comparisons
when investigating native crashes.


### Autorouter signal layers and plane reservations

With zero optional configuration, `layout autoroute` derives its allowed signal
layers from the exported board stackup. DSN power-type layers, board power layers,
inner plane polygons and layers named by `planes: {NET: layer}` are **not** signal
routing layers. Standard names such as `In1.Cu` resolve to custom DSN names such
as `GND`. Every network class gets an explicit `circuit/use_layer`, including
classes with no prior circuit or via rule. Unknown layer names fail preparation.

Non-signal layers retain their original dedicated-plane polygons. An empty
power layer gets a board-boundary plane on a pinless, reserved-name net
(`__ohmai_reserved_layer_<layer>`). These are DSN-only reservations, **not new
physical PCB copper**, and must never be imported as zones. Plane declarations
and their pinless net definitions survive scoped net selection. This makes
Freerouting 2.5.0 honour the layer's power role and still permits through-vias
and antipads. A power type alone is insufficient: Freerouting treats it as
signal when no plane exists. Full-layer `keepout` **and `wire_keepout`** were
rejected by the forced F.Cu/B.Cu via control: both prevent through-via routing. Plane net copper already on
shared signal layers remains fixed/obstructing. Shared signal-layer zone outlines
are deferred to native refill (an exported outline is not a filled polygon).
**Always refill and native-guard an additive SES import**, including every net,
short/crossing, hole clearance, connection width, SAFETY and non-zone clearance.
An SES alone is never a gate pass or a claim that a shared-layer pour survived.

Explicit `signal_layers` overrides inferred roles; `inner_signal_layer` adds that
layer even if it was inferred as reserved. `autoroute.inner_nets` still limits
that optional inner layer to its matching class. Overrides are deliberate board
policy, not an automatic invitation to route through power planes.
Preparation warns if an existing SES contains new non-signal-layer wires. A new
router result with such wires fails (`non_signal_layer_wires`) and records layer
counts: reroute rather than retaining plane-layer stubs or importing blindly.


## Layer rules (`handroute.layer_rules`)

`ohmai layout`, the layout checks and `ohmai review start layout` accept `handroute.layer_rules` in
`hardware/layout.yaml`:

```yaml
handroute:
  layer_rules:
    - {name: "no In2 in the power box", layers: [In2.Cu], box: [72, 60, 128, 109], forbid: true}
    - {name: "avoid In2 in the power box", layers: [In2.Cu], box: [72, 60, 128, 109], cost: 8}
    - {name: "SIG stays on top", layers: [B.Cu], nets: "^SIG$", forbid: true}
```

Each rule names `layers` (or a single `layer`) and sets exactly one of `forbid: true` or `cost: N`. The area is
`box`, the courtyard of `ref` grown by `margin`, or the whole board; `nets` (regex or list) limits the rule.
The hand router blocks forbidden cells and adds a penalty for cost rules. `ohmai check layer-rules` (part of the
layout gate) reports existing track copper on a forbidden layer: WARN by default, FAIL with
`checks.layer_rules.severity: fail` in `ohmai.yaml`.

## 3D models

By default `ohmai kicad-libs models` stores fetched official KiCad STEP models in the tracked project library
`hardware/lib/OhmAI_Project.3dshapes/` and references them through `${KIPRJMOD}`. Commit that folder, including its
`README.md` attribution. `ohmai check 3d-models` also checks that 3D renders can load component bodies.
