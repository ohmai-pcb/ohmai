# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""`ohmai check 3d-models` and the parametric box every imported footprint ships."""
from __future__ import annotations

import zipfile

import pytest
from test_models3d import OFFICIAL, _fp

from ohmai import kicadlibs, models3d
from ohmai.checks import FAIL, PASS, SKIP, WARN, run
from ohmai.cli import main
from ohmai.project import find_project

PAD_MOD = ('(footprint "BOX_PKG" (layer "F.Cu")\n'
           '  (fp_rect (start -2 -1.5) (end 2 1.5) (layer "F.CrtYd") (width 0.05))\n'
           '  (pad "1" smd rect (at -1.5 0) (size 1 1) (layers "F.Cu"))\n)\n')


@pytest.fixture
def mproj(tmp_path, monkeypatch):
    d = tmp_path / "demo"
    assert main(["new", str(d), "--idea", "x", "--no-git"]) == 0
    monkeypatch.chdir(d)
    monkeypatch.delenv(kicadlibs.TAG_ENV, raising=False)
    return find_project(d)


def _pcb(p, *fps):
    p.pcb.write_text('(kicad_pcb (version 20240108) (generator "x")\n' + "".join(fps) + ")\n")


def test_skip_without_footprints(mproj):
    assert run(mproj, "3d-models", {}).status == SKIP


def test_board_models_resolve_kiprjmod_and_env(mproj):
    hw = mproj.pcb.parent
    (hw / "lib" / "L.3dshapes").mkdir(parents=True)
    (hw / "lib" / "L.3dshapes" / "a.step").write_text(OFFICIAL)
    out = mproj.root / "out" / "3dmodels" / "Package_SO.3dshapes"
    out.mkdir(parents=True)
    (out / "SOIC-8.step").write_text(OFFICIAL)
    _pcb(mproj,
         _fp("L:A", "U1", "${KIPRJMOD}/lib/L.3dshapes/a.step"),
         _fp("Package_SO:SOIC-8", "U2", "${KICAD9_3DMODEL_DIR}/Package_SO.3dshapes/SOIC-8.step"),
         _fp("TestPoint:TP", "TP1"))                       # copper-only: not listed
    r = run(mproj, "3d-models", {})
    assert r.status == PASS, (r.summary, r.details)
    assert r.summary.startswith("2 footprint(s) checked")


def test_missing_and_unresolvable_listed(mproj):
    _pcb(mproj,
         _fp("L:LOST", "U1", "${KIPRJMOD}/lib/L.3dshapes/lost.step"),
         _fp("L:NONE", "U2"),
         _fp("L:VAR", "U3", "${NOPE_UNDEFINED_VAR}/x.step"),
         _fp("Package_SO:SOIC-8", "U4", "${KICAD9_3DMODEL_DIR}/Package_SO.3dshapes/SOIC-8.step"))
    r = run(mproj, "3d-models", {})
    assert r.status == FAIL
    text = "\n".join(r.details)
    assert "board L:LOST (U1): ${KIPRJMOD}/lib/L.3dshapes/lost.step: file not found" in text
    assert "board L:NONE (U2): no (model ...) entry" in text
    assert "undefined variable" in text
    assert "SOIC-8" in text and "ohmai kicad-libs models" in text


def test_official_not_fetched_is_only_a_warning(mproj):
    _pcb(mproj, _fp("Package_SO:SOIC-8", "U1", "${KICAD9_3DMODEL_DIR}/Package_SO.3dshapes/SOIC-8.step"))
    assert run(mproj, "3d-models", {}).status == WARN


def test_dummy_bodies_from_models_command_satisfy_check(mproj, monkeypatch):
    monkeypatch.setattr(models3d, "_fetch_official_step", lambda *a: False)
    _pcb(mproj, _fp("Package_SO:SOIC-8", "U1", "${KICAD9_3DMODEL_DIR}/Package_SO.3dshapes/SOIC-8.step"))
    models3d.sync_project_models(mproj)
    assert run(mproj, "3d-models", {}).status == PASS


def test_project_library_footprints_checked(mproj):
    hw = mproj.pcb.parent
    pretty = hw / "lib" / "L.pretty"
    pretty.mkdir(parents=True)
    (pretty / "NOMODEL.kicad_mod").write_text(PAD_MOD)
    (hw / "fp-lib-table").write_text('(fp_lib_table\n  (version 7)\n'
                                     '  (lib (name "L")(type "KiCad")(uri "${KIPRJMOD}/lib/L.pretty")(options "")(descr ""))\n)\n')
    r = run(mproj, "3d-models", {})
    assert r.status == FAIL and any("library L:NOMODEL" in d for d in r.details)


def test_import_ships_parametric_box(mproj):
    z = mproj.root.parent / "src.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("K/BOX_PKG.kicad_mod", PAD_MOD)
        f.writestr("K/FAKE.kicad_sym",
                   '(kicad_symbol_lib (version 20241209) (generator "t")\n  (symbol "FAKE" (in_bom yes)\n'
                   '    (property "Reference" "U" (at 0 0 0))\n    (property "Footprint" "" (at 0 0 0))\n'
                   '    (symbol "FAKE_1_1"\n      (pin input line (at 0 0 0) (length 2.54) (name "EN" (effects)) (number "1" (effects)))\n'
                   '    )\n  )\n)\n')
    assert main(["kicad-libs", "import", "FAKEMPN", "--from", str(z), "--source-url", "https://example.invalid/x"]) == 0
    hw = mproj.pcb.parent
    mod = (hw / "lib" / "OhmAI_Project.pretty" / "BOX_PKG.kicad_mod").read_text()
    assert '(model "${KIPRJMOD}/lib/OhmAI_Project.3dshapes/BOX_PKG.step"' in mod
    step = hw / "lib" / "OhmAI_Project.3dshapes" / "BOX_PKG.step"
    assert step.is_file() and "ISO-10303-21" in step.read_text()
    r = run(mproj, "3d-models", {})
    assert r.status == PASS, r.details


def test_import_with_model_entry_but_missing_file_generates_it(mproj):
    mod = PAD_MOD.rstrip()[:-1] + '  (model "/tmp/export/BOX_PKG.step" (offset (xyz 0 0 0)))\n)\n'
    z = mproj.root.parent / "src2.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("K/BOX_PKG.kicad_mod", mod)
    assert main(["kicad-libs", "import", "FAKEMPN2", "--from", str(z), "--source-url", "https://example.invalid/x"]) == 0
    hw = mproj.pcb.parent
    assert (hw / "lib" / "OhmAI_Project.3dshapes" / "BOX_PKG.step").is_file()
    assert run(mproj, "3d-models", {}).status == PASS


def test_ensure_footprint_model_keeps_real_model(mproj, tmp_path):
    hw = mproj.pcb.parent
    pretty = hw / "lib" / "L.pretty"
    pretty.mkdir(parents=True)
    (hw / "lib" / "L.3dshapes").mkdir()
    (hw / "lib" / "L.3dshapes" / "BOX_PKG.step").write_text(OFFICIAL)
    f = pretty / "BOX_PKG.kicad_mod"
    f.write_text(PAD_MOD.rstrip()[:-1] + '  (model "${KIPRJMOD}/lib/L.3dshapes/BOX_PKG.step")\n)\n')
    assert models3d.ensure_footprint_model(mproj, f, "L") is None
    assert (hw / "lib" / "L.3dshapes" / "BOX_PKG.step").read_text() == OFFICIAL


def test_3d_models_wired_into_phase_8():
    from ohmai import phases

    assert "3d-models" in phases.BY_ID["layout"].checks


def test_second_instance_and_second_model_path_checked(mproj):
    hw = mproj.pcb.parent
    (hw / "lib" / "L.3dshapes").mkdir(parents=True)
    (hw / "lib" / "L.3dshapes" / "ok.step").write_text(OFFICIAL)
    multi = (
        '\t(footprint "L:MULTI"\n\t\t(layer "F.Cu")\n\t\t(at 10 10)\n'
        '\t\t(property "Reference" "U2" (at 0 0 0) (layer "F.SilkS"))\n'
        '\t\t(property "Value" "v" (at 0 0 0) (layer "F.Fab"))\n'
        '\t\t(model "${KIPRJMOD}/lib/L.3dshapes/ok.step" (offset (xyz 0 0 0)))\n'
        '\t\t(model "${KIPRJMOD}/lib/L.3dshapes/missing_second.step" (offset (xyz 0 0 0)))\n\t)\n'
    )
    _pcb(mproj,
         _fp("L:SAME", "R1", "${KIPRJMOD}/lib/L.3dshapes/ok.step"),
         _fp("L:SAME", "R2"),  # second instance of same footprint has no model
         multi)
    r = run(mproj, "3d-models", {})
    assert r.status == FAIL
    text = "\n".join(r.details)
    assert "board L:SAME (R2): no (model ...) entry" in text
    assert "missing_second.step: file not found" in text


def test_render_skip_reported_in_summary(mproj, monkeypatch):
    from ohmai import kicad, render3d

    hw = mproj.pcb.parent
    (hw / "lib" / "L.3dshapes").mkdir(parents=True)
    (hw / "lib" / "L.3dshapes" / "ok.step").write_text(OFFICIAL)
    _pcb(mproj, _fp("L:OK", "U1", "${KIPRJMOD}/lib/L.3dshapes/ok.step"))
    monkeypatch.setattr(kicad, "kicad_cli", lambda: "/usr/bin/kicad-cli")
    monkeypatch.setattr(render3d, "plugin_status", lambda exe=None: (True, "found", []))
    monkeypatch.setattr(render3d, "render_bodies", lambda p: ("skip", "Pillow/numpy not available; 3D render comparison skipped"))
    r = run(mproj, "3d-models", {})
    assert r.status == PASS
    assert "3D render comparison skipped" in r.summary


def test_plugin_dirs_includes_macos_and_windows(tmp_path, monkeypatch):
    from ohmai import render3d

    mac_exe = tmp_path / "KiCad.app" / "Contents" / "MacOS" / "kicad-cli"
    mac_exe.parent.mkdir(parents=True)
    mac_exe.write_text("")
    mac_dirs = [str(d) for d in render3d.plugin_dirs(str(mac_exe))]
    assert any(d.endswith("KiCad.app/Contents/PlugIns/3d") for d in mac_dirs)
    assert any("/Applications/KiCad/KiCad.app/Contents/PlugIns/3d" in d for d in mac_dirs)

    pf = tmp_path / "ProgramFiles"
    (pf / "KiCad" / "9.0" / "bin" / "scripting" / "plugins").mkdir(parents=True)
    monkeypatch.setenv("PROGRAMFILES", str(pf))
    win_exe = pf / "KiCad" / "9.0" / "bin" / "kicad-cli.exe"
    win_exe.write_text("")
    win_dirs = [str(d) for d in render3d.plugin_dirs(str(win_exe))]
    assert any(d.endswith("bin/scripting/plugins") for d in win_dirs)
    assert any(d.endswith("lib/kicad/plugins/3d") for d in win_dirs)


def test_referenced_models_checks_all_model_paths(mproj):
    from ohmai import render3d

    hw = mproj.pcb.parent
    (hw / "lib" / "L.3dshapes").mkdir(parents=True)
    (hw / "lib" / "L.3dshapes" / "second.step").write_text(OFFICIAL)
    multi = (
        '\t(footprint "L:MULTI"\n\t\t(layer "F.Cu")\n\t\t(at 10 10)\n'
        '\t\t(property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))\n'
        '\t\t(model "${KIPRJMOD}/lib/L.3dshapes/missing_first.step" (offset (xyz 0 0 0)))\n'
        '\t\t(model "${KIPRJMOD}/lib/L.3dshapes/second.step" (offset (xyz 0 0 0)))\n\t)\n'
    )
    _pcb(mproj, multi)
    assert render3d.referenced_models(mproj) == (1, 1)


def test_is_official_kicad_model_rejects_custom_stepup(tmp_path):
    custom = tmp_path / "custom.step"
    custom.write_text(
        "ISO-10303-21;\nHEADER;\n/* Exported with kicad StepUp for custom vendor part */\n"
        "FILE_NAME('custom.step','',('Vendor'),(''),'OCCT','FreeCAD','');\nENDSEC;\nEND-ISO-10303-21;\n"
    )
    assert not models3d._is_official_kicad_model(custom)

    official = tmp_path / "official.step"
    official.write_text(
        "ISO-10303-21;\nHEADER;\n/* Copyright (C) 2017, kicad StepUp\n"
        " * Licensed under CC-BY-SA 4.0; see https://github.com/KiCad/kicad-packages3D/blob/master/LICENSE.md */\n"
        "ENDSEC;\nEND-ISO-10303-21;\n"
    )
    assert models3d._is_official_kicad_model(official)


def test_missing_dependency_returns_skip(mproj, monkeypatch):
    import builtins
    import sys

    monkeypatch.delitem(sys.modules, "ohmai.layout.escapeplan", raising=False)
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "numpy" or name == "ohmai.layout.escapeplan" or (name == "ohmai.layout" and args and len(args) >= 3 and args[2] and "escapeplan" in args[2]):
            raise ModuleNotFoundError("No module named 'numpy'", name="numpy")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    r = run(mproj, "escape-plan", {})
    assert r.status == SKIP and "numpy" in r.summary
