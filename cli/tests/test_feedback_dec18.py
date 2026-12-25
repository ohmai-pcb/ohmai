# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Tool fixes from layout feedback: project 3D library default, missing-model exit status, 3D render health,
handroute.layer_rules, toolchain helper range / jlcparts warning, creepage status, netlist cache, preserved
hand-placed schematic symbols."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml
from test_models3d import OFFICIAL, _fp

from ohmai import models3d
from ohmai.cli import main
from ohmai.project import find_project

LIB = Path("hardware") / "lib" / "OhmAI_Project.3dshapes"


@pytest.fixture
def proj(tmp_path, monkeypatch):
    d = tmp_path / "demo"
    assert main(["new", str(d), "--idea", "x", "--no-git"]) == 0
    monkeypatch.chdir(d)
    monkeypatch.delenv("KICAD_CLI", raising=False)
    return find_project(d)


def _pcb(p, *fps):
    p.pcb.write_text('(kicad_pcb (version 20240108) (generator "x")\n' + "".join(fps) + ")\n")


@pytest.fixture
def fake_net(monkeypatch):
    have = {"Resistor_SMD.3dshapes/R_0603_1608Metric.step", "Package_SO.3dshapes/MSOP-10_3x3mm_P0.5mm.step"}

    def fetch(tag, rel, dest):
        if models3d._is_existing_official_step(dest):
            return True
        if rel in have:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(OFFICIAL)
            return True
        return False

    monkeypatch.setattr(models3d, "_fetch_official_step", fetch)


# ---- 1: models go to the tracked project library and are referenced through the project dir ----

def test_models_go_to_tracked_project_library_by_default(proj, fake_net):
    _pcb(proj, _fp("Resistor_SMD:R_0603_1608Metric", "R1",
                   "${KICAD9_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0603_1608Metric.step"))
    m = models3d.sync_project_models(proj)
    lib = proj.root / LIB
    assert (lib / "R_0603_1608Metric.step").is_file()
    assert m["models_dir"] == "hardware/lib/OhmAI_Project.3dshapes"
    text = proj.pcb.read_text()
    assert '(model "${KIPRJMOD}/lib/OhmAI_Project.3dshapes/R_0603_1608Metric.step"' in text
    assert "KICAD9_3DMODEL_DIR" not in text
    assert m["rewritten_references"] and m["rewritten_references"][0]["references"] == 1
    readme = (lib / "README.md").read_text()
    assert "CC-BY-SA-4.0" in readme and "KiCad libraries exception" in readme
    assert "R_0603_1608Metric.step" in readme
    assert list(proj.pcb.parent.glob("*.bak")), "timestamped backup of the rewritten board"
    assert not (proj.root / "out" / "3dmodels" / "Resistor_SMD.3dshapes").exists()
    # second run: nothing to fetch or rewrite, still fine
    m2 = models3d.sync_project_models(proj)
    assert m2["total_official_files"] == 0 and not m2["rewritten_references"]


def test_legacy_cache_is_moved_into_library(proj, fake_net):
    legacy = proj.root / "out" / "3dmodels" / "Resistor_SMD.3dshapes"
    legacy.mkdir(parents=True)
    (legacy / "R_0603_1608Metric.step").write_text(OFFICIAL)
    _pcb(proj, _fp("Resistor_SMD:R_0603_1608Metric", "R1",
                   "${KICAD9_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0603_1608Metric.step"))
    models3d.sync_project_models(proj)
    assert (proj.root / LIB / "R_0603_1608Metric.step").read_text() == OFFICIAL


def test_project_library_footprint_official_ref_rewritten(proj, fake_net):
    hw = proj.pcb.parent
    pretty = hw / "lib" / "OhmAI_Project.pretty"
    pretty.mkdir(parents=True)
    (hw / "fp-lib-table").write_text('(fp_lib_table\n  (version 7)\n'
                                     '  (lib (name "OhmAI_Project")(type "KiCad")'
                                     '(uri "${KIPRJMOD}/lib/OhmAI_Project.pretty")(options "")(descr ""))\n)\n')
    mod = pretty / "R_0603_1608Metric.kicad_mod"
    mod.write_text('(footprint "R" (layer "F.Cu")\n  (model "${KICAD9_3DMODEL_DIR}/Resistor_SMD.3dshapes/'
                   'R_0603_1608Metric.step")\n)\n')
    _pcb(proj, _fp("TestPoint:TP", "TP1"))
    models3d.sync_project_models(proj)
    assert "${KIPRJMOD}/lib/OhmAI_Project.3dshapes/R_0603_1608Metric.step" in mod.read_text()


# ---- 2 and 3: project-local paths, --no-dummy, exit status, no literal variable folder ----

def _local_board(p, present=True):
    hw = p.pcb.parent
    (hw / "lib" / "OhmAI_Project.3dshapes").mkdir(parents=True, exist_ok=True)
    if present:
        (hw / "lib" / "OhmAI_Project.3dshapes" / "R.step").write_text(OFFICIAL)
    _pcb(p, _fp("Resistor_SMD:R", "R1", "${KIPRJMOD}/lib/OhmAI_Project.3dshapes/R.step"))


def test_project_local_models_resolve_and_exit_zero(proj, capsys):
    _local_board(proj)
    for extra in ([], ["--no-dummy"]):
        assert main(["kicad-libs", "models", *extra]) == 0
        out = capsys.readouterr().out
        assert "404" not in out and "UNRESOLVED" not in out
    assert not list((proj.root / "out").rglob("$*"))


def test_missing_project_local_model_reported_locally_and_exit_one(proj, capsys):
    _local_board(proj, present=False)
    assert main(["kicad-libs", "models", "--no-dummy"]) == 1
    out = capsys.readouterr().out
    assert "missing locally" in out and "404" not in out
    assert not (proj.root / LIB / "R.step").exists()
    assert not list((proj.root / "out").rglob("$*"))
    assert main(["kicad-libs", "models", "--json"]) == 1


# ---- 4: 3D render health ----

def test_plugin_status_reports_missing_loaders(tmp_path, monkeypatch):
    from ohmai import render3d

    exe = tmp_path / "pkg" / "usr" / "bin" / "kicad-cli"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.setattr(render3d, "plugin_dirs", lambda e=None: [tmp_path / "pkg" / "usr" / "lib" / "kicad" / "plugins" / "3d"])
    ok, msg, _ = render3d.plugin_status(str(exe))
    assert not ok and "not found" in msg
    d = tmp_path / "pkg" / "usr" / "lib" / "kicad" / "plugins" / "3d"
    d.mkdir(parents=True)
    (d / "libs3d_plugin_oce.so").write_text("")
    assert render3d.plugin_status(str(exe))[0]


def test_check_3d_models_fails_without_loader_plugins(proj, monkeypatch):
    from ohmai import kicad, render3d
    from ohmai.checks import FAIL, run

    _local_board(proj)
    monkeypatch.setattr(kicad, "kicad_cli", lambda: "/nonexistent/kicad-cli")
    monkeypatch.setattr(render3d, "plugin_status", lambda exe=None: (False, "3D model loader plugins not found", []))
    monkeypatch.setattr(render3d, "render_bodies", lambda p: ("skip", "n/a"))
    r = run(proj, "3d-models", {})
    assert r.status == FAIL and any("loader plugins" in d for d in r.details)


def test_check_3d_models_fails_when_render_has_no_bodies(proj, monkeypatch):
    from ohmai import kicad, render3d
    from ohmai.checks import FAIL, run

    _local_board(proj)
    monkeypatch.setattr(kicad, "kicad_cli", lambda: "/nonexistent/kicad-cli")
    monkeypatch.setattr(render3d, "plugin_status", lambda exe=None: (True, "found", []))
    monkeypatch.setattr(render3d, "render_bodies", lambda p: ("missing", "the 3D render shows none of the 1 referenced component bodies"))
    r = run(proj, "3d-models", {})
    assert r.status == FAIL and any("none of the" in d for d in r.details)


# ---- 5: handroute.layer_rules ----

def _layout(p, rules):
    (p.pcb.parent / "layout.yaml").write_text(yaml.safe_dump({"handroute": {"layer_rules": rules}}))


@pytest.mark.parametrize("rule", [
    {"name": "no In2 in box", "layers": ["In2.Cu"], "box": [72, 60, 128, 109], "forbid": True},
    {"name": "avoid In2 in box", "layers": ["In2.Cu"], "box": [72, 60, 128, 109], "cost": 8},
    {"name": "single layer key", "layer": "In1.Cu", "forbid": True},
])
def test_layer_rules_accepted(proj, rule):
    from ohmai.layout import config as lcfg

    _layout(proj, [rule])
    cfg = lcfg.load(proj)
    assert cfg["handroute"]["layer_rules"][0]["layers"]


@pytest.mark.parametrize("rule", [
    {"layers": ["In2.Cu"]},                               # neither forbid nor cost
    {"layers": ["In2.Cu"], "forbid": True, "cost": 2},    # both
    {"layers": ["In2.Cu"], "forbid": True, "bogus": 1},
    {"forbid": True},                                     # no layers
])
def test_layer_rules_invalid_rejected(proj, rule):
    from ohmai.layout import config as lcfg

    _layout(proj, [rule])
    with pytest.raises(lcfg.ConfigError):
        lcfg.load(proj)


def test_layer_rule_forbid_blocks_and_cost_penalises():
    from ohmai.layout import grid as G
    from ohmai.layout import layers as L

    g = G.Grid(0.0, 0.0, 10, 10, 1.0)
    cfg = {"handroute": {"pour_area_cost": 0, "layer_rules": [
        {"layers": ["In2.Cu"], "box": [2, 2, 5, 5], "forbid": True},
        {"layers": ["B.Cu"], "cost": 3, "nets": "^SIG"}]}}
    ls = ["F.Cu", "In2.Cu", "B.Cu"]
    obs = L.rule_obstacles(cfg, None, "SIG1", ls, g)
    assert len(obs) == 1 and obs[0].masks[0][0] == 1
    pen = L.rule_penalty(cfg, None, "SIG1", ls, g)
    assert pen is not None and pen[2][0, 0] > 0 and pen[0][0, 0] == 0
    assert L.rule_penalty(cfg, None, "OTHER", ls, g) is None


def test_layer_rules_cost_below_one_and_pour_area_cost_rejected(proj):
    from ohmai.layout import config as lcfg

    _layout(proj, [{"layers": ["In2.Cu"], "cost": 0.5}])
    with pytest.raises(lcfg.ConfigError):
        lcfg.load(proj)

    (proj.pcb.parent / "layout.yaml").write_text(yaml.safe_dump({"handroute": {"pour_area_cost": 0.5}}))
    with pytest.raises(lcfg.ConfigError):
        lcfg.load(proj)


def test_layer_rules_segment_clipping_and_empty_footprint():
    from types import SimpleNamespace

    from ohmai.layout import layers as L

    board = SimpleNamespace(
        footprints={"H1": SimpleNamespace(courtyard=None, pads=[], x=5.0, y=5.0)},
        segments=[
            # Diagonal whose bbox overlaps [2,2,4,4] but segment misses it completely:
            SimpleNamespace(x0=0.0, y0=3.5, x1=3.5, y1=7.0, layer="In2.Cu", net="SIG1"),
            # Horizontal 10 mm segment crossing only 2 mm of [2,2,4,4]:
            SimpleNamespace(x0=0.0, y0=3.0, x1=10.0, y1=3.0, layer="In2.Cu", net="SIG2"),
        ],
    )
    cfg = {"handroute": {"layer_rules": [
        {"name": "box-rule", "layers": ["In2.Cu"], "box": [2, 2, 4, 4], "forbid": True},
        {"name": "empty-fp", "layers": ["In2.Cu"], "ref": "H1", "margin": 1.0, "forbid": True},
    ]}}
    assert L.rule_box(cfg["handroute"]["layer_rules"][1], board) == (4.0, 4.0, 6.0, 6.0)
    viol = L.violations(cfg, board)
    assert viol == [{"rule": "box-rule", "layer": "In2.Cu", "net": "SIG2", "mm": 2.0}]


def test_scoped_layer_rule_preserves_pour_area_cost_and_split_planes():
    from types import SimpleNamespace

    from ohmai.layout import layers as L

    board = SimpleNamespace(
        zones=[SimpleNamespace(net="V3V3", layer="In2.Cu", polygon=[(0, 0), (10, 0), (10, 10), (0, 10)])],
        segments=[
            SimpleNamespace(x0=0.0, y0=0.0, x1=5.0, y1=0.0, layer="In1.Cu", net="V3V3"),
            SimpleNamespace(x0=0.0, y0=1.0, x1=5.0, y1=1.0, layer="In1.Cu", net="V5V"),
            SimpleNamespace(x0=0.0, y0=2.0, x1=5.0, y1=2.0, layer="In1.Cu", net="SIG"),
        ],
    )
    cfg = {
        "planes": {"V3V3": "In1.Cu", "V5V": "In1.Cu"},
        "handroute": {
            "pour_area_cost": 8.0,
            "layer_rules": [{"layers": ["In2.Cu"], "box": [0, 0, 2, 2], "forbid": True}],
        },
    }
    # Split planes: neither V3V3 nor V5V is flagged, only SIG; neither plane net is banned from In1.Cu
    assert L.plane_signal_copper(cfg, board) == {"In1.Cu": {"SIG": 5.0}}
    assert "In1.Cu" not in L.plane_forbidden_layers(cfg, "V3V3")
    assert "In1.Cu" not in L.plane_forbidden_layers(cfg, "V5V")
    assert "In1.Cu" in L.plane_forbidden_layers(cfg, "SIG")
    # Scoped box layer_rule on In2.Cu must NOT disable pour_area_cost on In2.Cu
    assert len(L.pour_areas(cfg, board, "SIG", ["F.Cu", "In2.Cu", "B.Cu"])) == 1


def test_astar_bidir_seam_via_pitch_and_spread():
    import numpy as np

    from ohmai.layout import grid as G

    # 25x25 grid (625 >= 400 so astar_bidir runs, not the tiny fallback).
    # Force layer changes near the middle: layer 0 blocked at x=12, layer 1 blocked at x=10 and x=14.
    # With pitch_cells=5.0, vias at x=11 and x=13 (distance 2 < 5) across the seam are illegal;
    # the path must place vias >= 5 cells apart.
    ny, nx = 25, 25
    f0 = np.ones((ny, nx), dtype=bool)
    f1 = np.ones((ny, nx), dtype=bool)
    f0[:, 12] = False          # must be on layer 1 to cross x=12
    f1[:, 9] = False           # cannot cross x=9 on layer 1
    f1[:, 15] = False          # cannot cross x=15 on layer 1
    viaok = np.ones((ny, nx), dtype=bool)
    starts = {(0, 12, 2), (0, 2, 2)}   # spread > 0 across start/goal sets
    goals = {(0, 12, 22), (0, 22, 22)}
    path = G.astar_bidir({0: f0, 1: f1}, viaok, starts, goals, [0, 1], {0: 1.0, 1: 1.0}, 1.0, 0.5, 5.0)
    assert path is not None
    vias = [(b[1], b[2]) for a, b in zip(path, path[1:], strict=False) if a[0] != b[0]]
    assert len(vias) >= 2
    for i, (y0, x0) in enumerate(vias):
        for y1, x1 in vias[i + 1:]:
            assert ((y1 - y0) ** 2 + (x1 - x0) ** 2) ** 0.5 >= 5.0 - 1e-6


# ---- 6: toolchain helper range, jlcparts warning, creepage ----

def test_newer_ohmai_accepted_for_old_series_range():
    from ohmai.toolchain import _newer_ohmai

    assert _newer_ohmai("0.2.0", "==0.1.x")
    assert not _newer_ohmai("1.0.0", "==0.3.x")   # major version bump must still warn
    assert not _newer_ohmai("0.1.3", "==0.1.x")
    assert not _newer_ohmai("0.0.9", "==0.1.x")
    assert not _newer_ohmai("0.2.0", ">=0.3")


def test_jlcparts_db_mismatch_is_warning():
    from ohmai.toolchain import verify_entry

    st, msg = verify_entry("jlcparts", {"tier": 1, "version": "db-2026-10-31"}, {"version": "db-2026-12-13"})
    assert st == "WARN" and "installed database" in msg and "differs from the locked" in msg and "ohmai upgrade jlcparts" in msg
    # Same db date with refreshed sha256 also warns consistently
    st_h, msg_h = verify_entry("jlcparts", {"tier": 1, "version": "db-2026-10-31", "sha256": "aaa", "hash_scope": "portable"},
                               {"version": "db-2026-10-31", "sha256": "bbb", "hash_scope": "portable"})
    assert st_h == "WARN" and "different content hash" in msg_h
    # Pip package mismatch is FAIL (tier 1 exact) and does not say "installed database"
    st_p, msg_p = verify_entry("jlcparts", {"tier": 1, "version": "1.2.0"}, {"version": "1.3.0"})
    assert st_p == "FAIL" and "installed database" not in msg_p


def test_creepage_pass_with_safety_dru_and_todo_otherwise(proj):
    from ohmai.checks import PASS, TODO, run

    assert run(proj, "creepage", {}).status == TODO
    # Generic non-safety clearance rule must NOT satisfy creepage
    (proj.pcb.parent / "x.kicad_dru").write_text('(version 1)\n(rule "mfg" (constraint clearance (min 0.15mm)))\n')
    assert run(proj, "creepage", {}).status == TODO
    # Explicit safety/creepage-named rule passes
    (proj.pcb.parent / "x.kicad_dru").write_text('(version 1)\n(rule "SAFETY" (constraint clearance (min 0.5mm)))\n')
    r = run(proj, "creepage", {})
    assert r.status == PASS and "1 safety/creepage" in r.summary


# ---- 7: netlist cache invalidated by any sheet ----

def test_netlist_cache_follows_subsheet_changes(proj, monkeypatch):
    from ohmai.checks import schematic

    root = proj.schematic
    sub = root.parent / "sub.kicad_sch"
    root.write_text('(kicad_sch (sheet (property "Sheetname" "sub") (property "Sheetfile" "sub.kicad_sch")))\n')
    sub.write_text("(kicad_sch)\n")
    calls = []

    class R:
        returncode = 0
        stdout = stderr = ""

    def fake_run(args, log=None, timeout=600, cwd=None):
        calls.append(args)
        Path(args[args.index("-o") + 1]).write_text("netlist")
        return R()

    monkeypatch.setattr(schematic.kicad, "run", fake_run)
    monkeypatch.setattr(schematic.kicad, "load_failed", lambda r: False)
    schematic.export_netlist(proj, {})
    schematic.export_netlist(proj, {})
    assert len(calls) == 1
    sub.write_text("(kicad_sch (dnp yes))\n")
    old = root.stat().st_mtime
    os.utime(sub, (old + 10, old + 10))
    schematic.export_netlist(proj, {})
    assert len(calls) == 2


# ---- 8: hand-placed symbols survive regeneration ----

ROOT_OLD = '''(kicad_sch
	(version 20250114)
	(lib_symbols
	(symbol "Mechanical:MountingHole"
			(pin_names (offset 1.016))
			(symbol "MountingHole_0_1")
	)
	)
	(sheet (at 1 1) (size 2 2))
	(symbol (lib_id "Mechanical:MountingHole") (at 160 50 0) (unit 1)
		(property "Reference" "MH1" (at 160 45 0))
	)
	(sheet_instances (path "/" (page "1")))
)
'''
ROOT_NEW = '''(kicad_sch
	(version 20250114)
	(lib_symbols)
	(sheet (at 1 1) (size 2 2))
	(sheet_instances (path "/" (page "1")))
)
'''


def test_preserve_hand_placed_root_symbols():
    from ohmai.schkeep import preserve_unowned

    text, kept = preserve_unowned(ROOT_OLD, ROOT_NEW)
    assert kept == ["MH1"]
    assert '(symbol "Mechanical:MountingHole"' in text and '"MH1"' in text
    again, kept2 = preserve_unowned(text, ROOT_NEW)
    assert kept2 == ["MH1"] and again.count('"MH1"') == 1


def test_generated_symbols_not_duplicated():
    from ohmai.schkeep import preserve_unowned

    old = ROOT_OLD.replace("MH1", "R1")
    new = ROOT_NEW.replace("\t(sheet (at 1 1)", '\t(symbol (lib_id "Device:R") (property "Reference" "R1"))\n\t(sheet (at 1 1)')
    text, kept = preserve_unowned(old, new)
    assert kept == [] and text == new


def test_schkeep_skips_power_flag_and_generated_symbols():
    from ohmai.schkeep import preserve_unowned

    old = (
        '(kicad_sch\n\t(lib_symbols\n'
        '\t\t(symbol "Mechanical:MountingHole" (property "Reference" "H"))\n'
        '\t\t(symbol "power:GND" (property "Reference" "#PWR"))\n'
        '\t\t(symbol "Device:R" (property "Reference" "R"))\n\t)\n'
        '\t(symbol (lib_id "Mechanical:MountingHole") (property "Reference" "MH1"))\n'
        '\t(symbol (lib_id "power:GND") (property "Reference" "#PWR01"))\n'
        '\t(symbol (lib_id "power:PWR_FLAG") (property "Reference" "#FLG01"))\n'
        '\t(symbol (lib_id "Device:R") (property "Reference" "R16") (property "ohmai_generated" "yes"))\n'
        '\t(symbol (lib_id "Device:C") (property "Reference" "C31"))\n'
        '\t(sheet_instances (path "/" (page "1")))\n)\n'
    )
    # Root mode (keep_unmarked=True): keeps MH1 and unmarked C31, skips #PWR01, #FLG01, and generated R16
    text_root, kept_root = preserve_unowned(old, ROOT_NEW, keep_unmarked=True)
    assert kept_root == ["MH1", "C31"]
    assert "#PWR01" not in text_root and "#FLG01" not in text_root and '"R16"' not in text_root

    # Sub-sheet mode (keep_unmarked=False): resurrects nothing unless explicitly listed in keep_refs
    text_sub, kept_sub = preserve_unowned(old, ROOT_NEW, keep_unmarked=False)
    assert kept_sub == [] and text_sub == ROOT_NEW

    # Sub-sheet mode with explicit keep_refs keeps only listed hand-placed symbols (never #PWR/#FLG/generated)
    text_exp, kept_exp = preserve_unowned(old, ROOT_NEW, keep_refs=["MH1", "R16", "#PWR01"], keep_unmarked=False)
    assert kept_exp == ["MH1"]
    assert '"MH1"' in text_exp and '"R16"' not in text_exp and "#PWR01" not in text_exp


def test_check_ref_rejects_decision_when_decisions_md_missing(proj):
    from ohmai.review import acceptance_evidence, check_ref

    dec = proj.root / "docs" / "decisions.md"
    if dec.exists():
        dec.unlink()
    err, kind = check_ref(proj, "D-001", anonymous=True)
    assert err is not None and kind == "invalid" and "decisions.md" in err

    # Unrelated repo files like README.md are NOT accepted as owner acceptance evidence
    (proj.root / "README.md").write_text("# Demo\n")
    ev = acceptance_evidence(proj, {"ref": "README.md", "reason": "see README.md"})
    assert ev is not None


def test_move_checks_catches_pairwise_collision_between_moved_parts(tmp_path):
    from ohmai.layout import changes
    from ohmai.layout import fixture as F

    pcb = tmp_path / "b.kicad_pcb"
    u1 = F.qfn("U1", 100, 100, nets={1: "A"}, per_side=1)
    u2 = F.qfn("U2", 120, 100, nets={1: "B"}, per_side=1)
    pcb.write_text(F.board([u1, u2], []))
    cfg = {"autonomous_moves": {"passives_mm": 0.0, "ics_mm": 0.0, "passive_prefixes": ["R"], "ic_prefixes": ["U"]}}
    ops = [
        {"id": "m1", "op": "footprint.move", "ref": "U1", "to": [110.0, 100.0]},
        {"id": "m2", "op": "footprint.move", "ref": "U2", "to": [110.5, 100.0]},
    ]
    rows, errs = changes.move_checks(cfg, pcb, ops)
    assert errs and any("both moved" in e for e in errs)
    assert any(r["new_courtyard_overlaps"] for r in rows)
