<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- Copyright 2026 The OhmAI contributors -->
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo/ohmai-logo-dark-transparent.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/logo/ohmai-logo-light-transparent.svg">
  <img src="docs/assets/logo/ohmai-logo-dark-transparent.svg" alt="OhmAI" width="420">
</picture>

**Turn a one-line hardware idea into a datasheet-verified, DRC-clean KiCad 9 project — with an AI agent doing the legwork and you in the driver's seat.**

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](#license)
[![KiCad 9](https://img.shields.io/badge/KiCad-9.0+-314CB0.svg)](https://www.kicad.org/)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10+-3776AB.svg)](https://www.python.org/)
[![Status: v0.3.2 released, experimental](https://img.shields.io/badge/Status-v0.3.2_released_experimental-orange.svg)](#what-works-today)

[**Quickstart**](#quickstart) · [**What Works Today**](#what-works-today) · [**Layout Tools**](#layout-tools) · [**The 12 Phases**](#the-12-phases) · [**CLI Reference**](#cli-overview) · [**Pinned Tools**](#pinned-tools)

---

**OhmAI** gives your coding agent (Cursor, Claude Code, Codex, or any LLM with shell access) a **12-phase hardware engineering harness (`skill/`)** backed by a **deterministic verification CLI (`ohmai`)** for **KiCad 9**. Your agent cites datasheet pages, generates schematics, cross-checks BOMs against `jlcparts`, runs `kicad-cli` ERC/DRC and layout helpers, and pauses at every gate for **independent review** and **your sign-off**.

> **Status: [v0.3.2](https://github.com/ohmai-pcb/ohmai/releases/tag/v0.3.2) released (experimental / early-stage).** Adds layout autonomy (`why-blocked`, `escape-plan`, `reroute-region`, `plane-layers`, `layer-rules`), `layout silk`, tracked project 3D models & `3d-models` check, multi-unit schematic build, and fix-first review gates. [pico-k](https://github.com/ohmai-pcb/pico-k) is a public example design (pre-fab). Plugin/skill install: [INSTALL.md](INSTALL.md) (guidance only; external tools are separate). See [ROADMAP](docs/ROADMAP.md).

## Quickstart

**Requirements:** Python ≥ 3.10, git, and KiCad 9.0.x (`kicad-cli` on `PATH`; tested with 9.0.2; checks `SKIP` without it). External pinned tools: Freerouting 2.6.0 (jar + JDK 25) and easyeda2kicad 1.0.1, plus optional `rsvg-convert` and a local `jlcparts` SQLite DB. Shared/ephemeral boxes: see [docs/TOOLCHAIN.md](docs/TOOLCHAIN.md).

```bash
pip install "git+https://github.com/ohmai-pcb/ohmai.git@v0.3.2#subdirectory=cli"   # latest release (v0.3.2); or from a checkout:
# git clone https://github.com/ohmai-pcb/ohmai.git && cd ohmai && pip install -e "cli[dev,layout]"
ohmai setup                            # install this release's pinned tools (no prompts)
ohmai skill install                    # copies skill/ to ~/.cursor/skills/ohmai (--dest for other agents)

ohmai new ~/hw/my-board --anonymous --idea "A solar-powered USB-C charger for 2 phones"
cd ~/hw/my-board && ohmai status && ohmai check current
```

Upgrading an existing install: `pip install ...@v0.3.2`, then `ohmai setup`, `ohmai doctor`, and in an existing project `ohmai lock`. See [INSTALL.md](INSTALL.md#upgrading-ohmai).

Then tell your agent: *"My idea is a solar-powered USB-C charger for 2 phones, use OhmAI to make it."* The agent follows [`skill/SKILL.md`](skill/SKILL.md).

---

<details id="highlights">
<summary><b>Highlights &amp; Why OhmAI exists</b></summary>

### Highlights

- **Zero-Guesswork Datasheet Citations** — Every IC and connector gets a structured `parts/constraints/<PART>.yaml` where every pin, direction, decoupling rule, and keepout cites an exact PDF page verified against `datasheets/manifest.yaml`.
- **Deterministic KiCad 9 & Netlist Checks** — `ohmai check <phase> --gate` wraps `kicad-cli` (ERC, DRC, Gerber/drill/3D export), diffs your schematic netlist against `expected_nets.csv`, and verifies voltage dividers, capacitor DC-bias derating, I²C pull-ups, critical switching loops, copper pour neck widths, layer rules, plane layers, and 3D models.
- **3-Rule BOM Sourcing & `jlcparts` Verification** — Enforces multi-manufacturer drop-in alternates, cross-checks every LCSC `C#` code and package against an offline `jlcparts` database, and flags single-source parts until rejected alternatives and an owner decision (`D-xxx`) are documented.
- **Multi-Agent Independent Review Gates** — `ohmai review start <phase>` requires a separate reviewer identity (another model, reviewer agent, or human — never the authoring session) bound to a SHA-256 `files_hash`, with fix-first enforcement for failed findings.
- **Ready-to-Run Bring-Up Code & Compliance Docs** — Generates pre-board bench test plans, target-market safety/compliance manuals (`CE` / `FCC` / `WEEE`), and self-test firmware verified against `hardware/gen/pinmap.yaml`.

### Why OhmAI exists

Left to their own devices on a PCB project, LLM agents tend to guess pin numbers, invent passive values, pick single-source parts that are out of stock, or declare victory while DRC has dozens of unconnected nets.

OhmAI does **not** make an LLM an autonomous senior hardware engineer. Instead, it constrains the agent inside a 12-phase gated workflow where claims must be backed by deterministic CLI checks and cited datasheet pages, and where the human owner makes every architectural, component, and waiver decision:

- **The owner decides; agents do the legwork.** Nothing locks without human sign-off (`docs/decisions.md` + `STATUS.md`).
- **Datasheet-cited constraints (`parts/constraints/<PART>.yaml`).** Pin tables, directions, decoupling rules, and layout constraints cite verified PDF pages before schematic capture starts.
- **Deterministic checks (`ohmai check <phase> --gate`).** Wraps `kicad-cli`, netlist diff, pin maps, power/passive/bus checks, pour continuity, and BOM-to-fab parity.
- **Git is the memory.** Approved state, open questions, review resolutions, and waivers live in the repository so any agent or human can inspect or resume the project.

</details>

<details id="what-works-today">
<summary><b>What works today vs. current limitations (v0.3.2)</b></summary>

### Works well today

- **Datasheet constraint extraction & citation checking (`ohmai check constraints`, `ohmai datasheets`):** Catches pinout/direction mistakes, missing pull-ups, and unverified datasheet claims before schematic capture. Tracks URLs, SHA-256 digests, and cited pages in `datasheets/manifest.yaml` without committing binary PDFs.
- **Schematic, netlist, and BOM parity (`ohmai check schematic`, `ohmai check bom`):** Enforces 1:1 parity across `expected_nets.csv`, `hardware/*.kicad_sch`, `hardware/*.kicad_pcb`, `hardware/gen/pinmap.yaml`, and `bom/bom.csv`.
- **3-rule BOM sourcing & `jlcparts` verification:** Requires multi-manufacturer alternates (or explicit `single-source:` justification with `checked:` candidates + owner decision `D-xxx`) cross-checked against a local `jlcparts` SQLite DB (`OHMAI_JLCPARTS_DB`).
- **Pre-board bring-up self-test & manual checks (`ohmai check bringup-code`, `ohmai check manual`):** Verifies bring-up firmware against `hardware/gen/pinmap.yaml` and checks `docs/manual.md` against `MW-xx` warnings and target-market compliance sections.

### New in 0.3.0

- **Layout autonomy & diagnostics:** `ohmai layout why-blocked` (blocker diagnosis + autonomy-banded passive unblocks), `ohmai layout escape-plan` (fine-pitch QFN/QFP/DFN/SOIC escape planning + placement feedback + reservations sidecar + `escape-plan` check), `ohmai layout reroute-region` (regional rip-up/replan with exact board-diff change lists and explicit failed/`restored` status), `ohmai check plane-layers`, and `handroute.layer_rules` (`forbid: true` / `cost: N`) with `ohmai check layer-rules`.
- **Silkscreen & 3D models:** `ohmai layout silk` applies the reference-designator policy (main components on silkscreen with bounded nudge; passives/small discretes on fab). `ohmai kicad-libs models` stores fetched official KiCad STEP models in the tracked project library under `${KIPRJMOD}/lib/OhmAI_Project.3dshapes/` with attribution `README.md`; `ohmai check 3d-models` verifies model paths, loader plugins, and rendered 3D bodies.
- **Schematic build & netlist cache:** `ohmai schematic build` supports multi-unit symbols (`units:` in layout YAML) and preserves hand-placed symbols (such as mounting holes) and their `lib_symbols` on regeneration. The cached netlist in `out/` invalidates whenever any sheet in the hierarchy changes, not only the root schematic.
- **Review gate hardening:** Fix-first enforcement requires failed review findings to be fixed rather than handed to the owner to pick-and-choose; accepted findings require recorded owner evidence (`D-NNN` or an existing repo-relative file). Non-commit references (date + evidence file or `D-NNN`) are accepted only when `anonymous: true` is set in `ohmai.yaml`.
- **Check improvements:** `ohmai check toolchain` accepts a newer `ohmai` for older series helper ranges (`==0.1.x`) and warns with guidance on `jlcparts` database drift instead of hard-failing; `ohmai check creepage` reports `PASS` when `.kicad_dru` defines clearance/creepage rules (enforced by DRC) or `SKIP` with guidance instead of `TODO`.

### Still rough / requires heavy human steering

- **PCB placement and routing (`ohmai layout`):** The layout pipeline can close a dense board to `0` DRC violations and `0` unconnected nets, **but the resulting copper often still looks like an autorouter output plus scripted patch routes — not a clean, human-crafted PCB layout.** Dense boards still benefit from human steering, placement iteration, and explicit owner waivers.
- **Reference-level complexity so far:** Exercised on datasheet-application-note circuits (MCU + buck-boost SMPS + SPI sensor front end), not high-speed impedance-controlled, RF, or high-voltage designs.

</details>

<details id="layout-tools">
<summary><b>Layout tools (v0.3.0 layout autonomy, silk &amp; 3D models)</b></summary>

The 4-stage layout pipeline (`fit`, `fanout`, `autoroute`, `handroute`, `pour`) and the 0.3.0 autonomy helpers are documented in [docs/LAYOUT.md](docs/LAYOUT.md). When to use OhmAI handroute versus Freerouting: [docs/routing/ROUTER-GUIDE.md](docs/routing/ROUTER-GUIDE.md).

- **`ohmai layout why-blocked`** — read-only diagnosis of split nets by blocker class with confirmed unblock candidates; `--apply-unblock` applies in-band moves from `autonomous_moves` via `apply-changes` and logs a `D-NNN` decision.
- **`ohmai layout escape-plan`** — joint escape planning for fine-pitch ICs (staggered via rings or F-layer stubs), placement feedback, optional `--write-reservations` sidecar, and the `escape-plan` Phase 8 check.
- **`ohmai layout reroute-region`** — regional rip-up and replan with protected power/switching nets, via-stack replan, exact board-diff change lists, and a distinct failed/`restored` status (exit 1) whenever a replan fails and original copper is restored.
- **`handroute.layer_rules` & `ohmai check plane-layers` / `layer-rules`** — per-layer `forbid: true` or `cost: N` rules (by `box`, `ref`, or whole board, optional `nets`) enforced by handroute and checked by `layer-rules`; `plane-layers` flags signal copper on declared `planes:` layers.
- **`ohmai layout silk`** — silkscreen reference-designator policy: main components stay on silkscreen with bounded nudge (`silk.nudge.max_distance`); passives and small discretes move to the fab layer.
- **`ohmai layout apply-changes`** — versioned board edits (including footprint move with optional rotation and copper-zone add/resize/delete) with dry-run, native refill, DRC gate, and rollback.
- **`ohmai layout zones`** — list zones with a ready `expect` block for change lists.
- **`ohmai layout current`** — IPC-2152 (or legacy IPC-2221) screening of current targets against copper weight and temperature rise; reports width, pour-neck pass/fail, and stitching-via count.
- **`ohmai layout pour --board` / `--section` / `--width-at`** — plane continuity and width reports on a chosen board or cut line.
- **`ohmai layout handroute`** — bounded router for power, high-current, and custom-rule nets; island counts match KiCad.
- **`ohmai layout autoroute`** — Freerouting 2.6.0 (jar + JDK 25) as a staged subprocess, scoped with `--nets` / `--exclude-nets`. An SES is not a DRC pass.

</details>

<details id="example-projects">
<summary><b>Example projects</b></summary>

Public boards designed with OhmAI (more examples will be added as they are published):

- [pico-k](https://github.com/ohmai-pcb/pico-k) — RP2350A + MAX31856 Type-K thermocouple board (`rev-A` design, pre-fab)

</details>

<details id="the-12-phases">
<summary><b>The 12 Phases</b></summary>

| # | Phase (`<id>`) | Outputs | Automated Checks & Review Gate | Gate (Human Owner) |
|---|---|---|---|---|
| 1 | `requirements` | `docs/requirements.md` (`R-xx` specs, tolerances, markets, size/cost targets) | `status`, `questions`, `commits` | Locks the spec |
| 2 | `architecture` | `docs/architecture.md` (options, block diagram, trade study) | `status`, `questions`, `commits` | Picks an option |
| 3 | `safety` | `docs/safety.md` (applicable directives per market, `MW-xx` manual warnings) | `safety`, `review:safety` | Approves compliance plan before parts freeze |
| 4 | `parts` | `parts/selection.md`, initial `bom/bom.csv`, `datasheets/manifest.yaml` | `bom` (3-rule sourcing & `jlcparts`), `datasheets` | Approves parts & alternates |
| 5 | `constraints` | `parts/constraints/<PART>.yaml` + `expected_nets.csv` | `constraints` (page citations, pin tables), `review:constraints` | Approves after independent review |
| 6 | `rfq` | `parts/rfq/` supplier questions / RFQs (or N/A) | `status`, `questions`, `commits` | Sends RFQs (or marks N/A) |
| 7 | `schematic` | Hierarchical KiCad 9 schematics (`hardware/*.kicad_sch`), `hardware/gen/pinmap.yaml` | `toolchain`, `kicad-libs`, `sheet-load`, `erc`, `netlist`, `gen-netlist`, `wire-ends`, `pin-map`, `passives`, `pullups`, `i2c-addr`, `readability`, `render`, `cross-sheet`, `review:schematic` | Reviews schematic diff, renders & netlist parity |
| 8 | `layout` | `hardware/<project>.kicad_pcb`, 2D/3D renders, `docs/layout/checklist.md` | `footprints`, `escape-room`, `escape-plan`, `plane-layers`, `layer-rules`, `drc`, `creepage`, `3d-models`, `review:layout` | Reviews 2D/3D layout, pour continuity & waivers |
| 9 | `enclosure` | `docs/enclosure.md`, exported board `.step` (or N/A) | `status`, `questions`, `commits` | Approves mechanical fit (or N/A) |
| 10 | `bom` | Locked `bom/bom.csv`, optional `bom/fab-actual.csv` diff | `bom-lock`, `bom-diff`, `lib-refs-strict`, `review:bom` | Locks the BOM |
| 11 | `fab` | Gerbers, drills, PnP (`cpl.csv`), assembly BOM (`out/fab/<rev>/`) | `fab-outputs` (re-runs 7+8+10 + Gerber/drill/CPL export), `review:fab` (`require_kind: human`) | Human pre-order sign-off; tags `rev-A` |
| 12 | `bringup` | `test/bringup-plan.md`, `test/firmware/bringup_selftest.*`, `docs/manual.md` | `bringup-code`, `manual`, `review:bringup` (`require_kind: human`) | Human sign-off on real hardware measurements |

Details: [`skill/phases/`](skill/phases/), [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md), and [`docs/REVIEWS.md`](docs/REVIEWS.md).

</details>

<details id="cli-overview">
<summary><b>CLI Overview</b></summary>

| Command | Purpose |
|---|---|
| `ohmai new <path> --idea "..." [--anonymous] [--github OWNER/NAME]` | Initialize a project repo from `template/`, pin `.ohmai/phases/`, and install git hooks. `--github` prints `gh repo create` (private by default) and runs only after y/N confirm or `--yes` |
| `ohmai status [--set-phase N --gate G --decision D-xxx]` | Show current phase, gate status, locked decisions, and open questions; set phase/gate in `STATUS.md` front matter |
| `ohmai check [current\|<phase>\|<check>] [--gate]` | Run deterministic checks (`--list` for all, including `3d-models`, `escape-plan`, `plane-layers`, `layer-rules`, `creepage`, `toolchain`); writes `out/summary.md` |
| `ohmai review start <phase>` / `ohmai review check` | Generate `reviews/<phase>/BRIEF.md` (with SHA-256 `files_hash`) and `resolutions.md`; enforce fix-first and `anonymous: true` reference rules |
| `ohmai schematic build` | Generate KiCad 9 schematics from layout YAML, including multi-unit symbols (`units:`), while preserving hand-placed symbols and their `lib_symbols` |
| `ohmai layout {fit,fanout,autoroute,pour,handroute,zones,current,apply-changes,why-blocked,escape-plan,reroute-region,silk}` | Layout pipeline, zone/current helpers, autonomy diagnostics/unblock, escape planning, regional rip-up, and silkscreen policy. See [docs/LAYOUT.md](docs/LAYOUT.md) |
| `ohmai passives swap <REF> --package <0402\|0603\|0805>` | Swap a passive package across schematic/layout specs while keeping BOM parity |
| `ohmai datasheets {manifest,fetch,check}` | Manage `datasheets/manifest.yaml` (SHA-256 digests + cited pages) and fetch PDFs on demand |
| `ohmai kicad-libs {install,tables,models,status}` | Manage pinned KiCad libraries and store project 3D `.step` models in `${KIPRJMOD}/lib/OhmAI_Project.3dshapes/` with attribution `README.md` |
| `ohmai kicad-libs {fetch,import,verify,list} <MPN>` | Agent-only fetch/import of parts missing from pinned libraries into `hardware/lib/` (always ships a 3D model); walled sources exit 75 |
| `ohmai commit -m "..." [-a]` / `ohmai hooks {install,status}` | Commit with `OhmAI-Author:` trailers and manage `commit-msg` / `pre-push` hooks |
| `ohmai setup` / `ohmai doctor` | Install and verify this release's pinned tools (`pinned-tools.yaml`); `doctor` also checks git hooks |
| `ohmai lock` / `ohmai upgrade` / `ohmai release <tag>` | Manage `toolchain.lock.yaml` or build a fabrication release (`--dry-run` supported) |
| `ohmai golden` / `ohmai known-bad` | Run golden reference projects and the planted-bug mutation fixtures (`tests/fixtures/known-bad/`) |

</details>

<details id="repo-layout">
<summary><b>Repo Layout</b></summary>

```text
skill/            SKILL.md (agent entry point) + phases/01..12.md (symlink to canonical skills/ohmai/)
template/         Project skeleton copied by `ohmai new` (AGENTS.md, STATUS.md, ohmai.yaml, docs/, parts/, hardware/, bom/)
cli/              Python package (`ohmai`): CLI commands, checks, layout helpers, review & datasheet manifest tools
tests/            known-bad mutation fixtures (one planted bug per check) and golden reference projects
scripts/          canary.py (newest KiCad/libs vs the suites), pylock.py, package_plugin.py, validate_plugin.py
docs/             ARCHITECTURE.md, LAYOUT.md, REVIEWS.md, ROADMAP.md, TESTING.md, assets/logo/, routing/
```

</details>

<details id="pinned-tools">
<summary><b>Pinned tool versions per release</b></summary>

Each ohmai release ships `pinned-tools.yaml` with the exact external tool versions it was tested with. `ohmai setup` installs those versions with no questions and verifies checksums; `ohmai doctor` FAILs on a mismatch and prints the expected version, the found version, and the fix. Set `OHMAI_ALLOW_UNPINNED=1` (or `toolchain.allow_unpinned: true` in a project) to downgrade a mismatch to a warning when testing a newer tool.

| Tool | Pin |
|---|---|
| Freerouting | 2.6.0 jar (GitHub release URL + sha256); use the jar with JDK 25, not the GraalVM native CLI. `ohmai layout autoroute` passes `--user_data_path` under `~/.local/share/ohmai/freerouting/<ver>/userdata` so `~/.config/freerouting` is untouched. |
| JDK | 25 (major; any 25.x build). Auto-discovered from `~/.local/share/jdk25`, the ohmai cache, or `OHMAI_JDK_ROOT`; `FREEROUTING_JAVA` overrides. |
| KiCad (`kicad-cli`) | 9.0.2 tested; accepted range `9.0.x` |
| easyeda2kicad | 1.0.1 (PyPI, AGPL-3.0, subprocess only) |

A project's `toolchain.lock.yaml` is separate: it records the tools that design was built with. Before tagging a release, bump the pins and re-run the suite plus the Freerouting smoke test (see [docs/TESTING.md](docs/TESTING.md)).

</details>

<details id="releasing">
<summary><b>Releasing OhmAI</b></summary>

How OhmAI itself is updated and released (release branch, version bump, required CI, leak review and independent review by a different model, merge, tag and GitHub Release) is described in [docs/RELEASING.md](docs/RELEASING.md). To upgrade an installed copy, see [INSTALL.md](INSTALL.md#upgrading-ohmai).

</details>

<details id="license">
<summary><b>License</b></summary>

Apache-2.0 (see [LICENSE](LICENSE) and [NOTICE](NOTICE)). Copyright 2026 The OhmAI contributors. GPL/AGPL tools (`kicad-cli`/pcbnew, Freerouting, easyeda2kicad, KiBot, SKiDL) are invoked as separate external processes and are never vendored or imported. `ohmai setup` may install easyeda2kicad (AGPL-3.0) and the Freerouting jar (GPL-3.0) as separate programs; downloads from EasyEDA follow EasyEDA's terms. Projects you generate with `ohmai new` are yours.

</details>
