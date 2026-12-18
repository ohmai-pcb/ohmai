# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""`ohmai kicad-libs models`: project-local paths, copper-only classification, synonyms, missing report."""
from __future__ import annotations

import pytest

from ohmai import models3d
from ohmai.cli import main
from ohmai.project import find_project

OFFICIAL = "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"


def _fp(lib_fp: str, ref: str, model: str | None = None) -> str:
    m = f'\t\t(model "{model}"\n\t\t\t(offset (xyz 0 0 0))\n\t\t)\n' if model else ""
    return (f'\t(footprint "{lib_fp}"\n\t\t(layer "F.Cu")\n\t\t(at 10 10)\n'
            f'\t\t(property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS"))\n'
            f'\t\t(property "Value" "v" (at 0 0 0) (layer "F.Fab"))\n'
            f'\t\t(fp_rect (start -1 -1) (end 1 1) (layer "F.Fab") (width 0.1))\n'
            f'\t\t(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu"))\n{m}\t)\n')


@pytest.fixture
def mproj(tmp_path, monkeypatch):
    d = tmp_path / "demo"
    assert main(["new", str(d), "--idea", "x", "--no-git"]) == 0
    monkeypatch.chdir(d)
    p = find_project(d)
    (p.pcb.parent / "lib" / "Local.3dshapes").mkdir(parents=True)
    (p.pcb.parent / "lib" / "Local.3dshapes" / "have.step").write_text(OFFICIAL)
    body = "".join([
        _fp("Local:HAVE", "U1", "${KIPRJMOD}/lib/Local.3dshapes/have.step"),
        _fp("Local:LOST", "U2", "${KIPRJMOD}/lib/Local.3dshapes/lost.step"),
        _fp("Local:ABS", "U3", "/nonexistent/abs/model.step"),
        _fp("Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical", "JP1",
            "${KICAD9_3DMODEL_DIR}/Connector_PinHeader_2.54mm.3dshapes/PinHeader_1x02_P2.54mm_Vertical.step"),
        _fp("TestPoint:TestPoint_Pad_D1.0mm", "TP1"),
        _fp("Package_SO:VSSOP-10_3x3mm_P0.5mm", "U4",
            "${KICAD9_3DMODEL_DIR}/Package_SO.3dshapes/VSSOP-10_3x3mm_P0.5mm.step"),
        _fp("Package_DFN_QFN:QFN-28_4x4mm_P0.5mm", "U5",
            "${KICAD9_3DMODEL_DIR}/Package_DFN_QFN.3dshapes/QFN-28_4x4mm_P0.5mm.step"),
        _fp("Local:NOMODEL", "U6"),
    ])
    p.pcb.write_text(f'(kicad_pcb (version 20240108) (generator "x")\n{body})\n')
    return p


@pytest.fixture
def fake_net(monkeypatch):
    calls: list[str] = []
    have = {"Connector_PinHeader_2.54mm.3dshapes/PinHeader_1x02_P2.54mm_Vertical.step",
            "Package_SO.3dshapes/MSOP-10_3x3mm_P0.5mm.step"}

    def fetch(tag, rel, dest):
        calls.append(rel)
        if models3d._is_existing_official_step(dest):
            return True
        if rel in have:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(OFFICIAL)
            return True
        return False

    monkeypatch.setattr(models3d, "_fetch_official_step", fetch)
    return calls


def test_classify_model_path():
    c = models3d.classify_model_path
    assert c("${KICAD9_3DMODEL_DIR}/A.3dshapes/x.step") == ("official", "A.3dshapes/x.step")
    assert c("${KISYS3DMOD}/A.3dshapes/x.step") == ("official", "A.3dshapes/x.step")
    assert c("A.3dshapes/x.step") == ("official", "A.3dshapes/x.step")
    assert c("${KIPRJMOD}/lib/A.3dshapes/x.step")[0] == "project"
    assert c("${MYLIB}/x.step")[0] == "project"
    assert c("/abs/x.step")[0] == "project"
    assert c("lib/x.step")[0] == "project"


def test_project_local_models_are_skipped(mproj, fake_net):
    m = models3d.sync_project_models(mproj, dummy_missing=True)
    out = mproj.root / "out" / "3dmodels"
    assert not list(out.glob("$*")), "no literal ${KIPRJMOD} folder"
    assert not any("Local.3dshapes" in c or "KIPRJMOD" in c or "abs" in c for c in fake_net)
    local = {x["footprint"]: x for x in m["project_local_models"]}
    assert local["Local:HAVE"]["exists"] and not local["Local:LOST"]["exists"] and not local["Local:ABS"]["exists"]
    # no dummy bodies for project-local models, but missing ones are reported
    flagged = {x["footprint"] for x in m["flagged_missing"]}
    assert not flagged & {"Local:HAVE", "Local:LOST", "Local:ABS"}
    unresolved = {x["footprint"]: x for x in m["unresolved_models"]}
    assert unresolved["Local:LOST"]["kind"] == "project_local_missing"
    assert "Local:HAVE" not in unresolved
    assert not (out / "lib").exists() and not (mproj.pcb.parent / "lib" / "Local.3dshapes" / "lost.step").exists()


def test_stray_variable_folder_from_old_versions_removed(mproj, fake_net):
    out = mproj.root / "out" / "3dmodels"
    stray = out / "${KIPRJMOD}" / "lib"
    stray.mkdir(parents=True)
    (stray / "x.step").write_text(f"ISO-10303-21;\n/* {models3d.DUMMY_STEP_MARKER} */\n")
    models3d.sync_project_models(mproj)
    assert not (out / "${KIPRJMOD}").exists()
    keep = out / "${OTHER}"
    keep.mkdir()
    (keep / "real.step").write_text(OFFICIAL)
    models3d.sync_project_models(mproj)
    assert keep.exists()


def test_pin_header_with_model_not_bare_copper(mproj, fake_net):
    m = models3d.sync_project_models(mproj)
    fetched = {x["footprint"] for x in m["fetched_official"]}
    assert "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical" in fetched
    bare = {x["footprint"] for x in m["bare_copper_features"]}
    assert "TestPoint:TestPoint_Pad_D1.0mm" in bare
    assert not any("PinHeader" in b for b in bare)


def test_synonym_used_and_reported(mproj, fake_net):
    m = models3d.sync_project_models(mproj)
    sub = {x["footprint"]: x for x in m["substituted_models"]}
    s = sub["Package_SO:VSSOP-10_3x3mm_P0.5mm"]
    assert s["used"] == "Package_SO.3dshapes/MSOP-10_3x3mm_P0.5mm.step" and s["approximate"] is False
    # the file sits at the path the footprint asks for
    assert (mproj.pcb.parent / "lib" / "OhmAI_Project.3dshapes" / "VSSOP-10_3x3mm_P0.5mm.step").is_file()
    # after the first run the board points at the tracked copy through the project dir; a second run finds that file
    assert "${KIPRJMOD}/lib/OhmAI_Project.3dshapes/VSSOP-10_3x3mm_P0.5mm.step" in mproj.pcb.read_text()
    m2 = models3d.sync_project_models(mproj)
    assert not [x for x in m2["unresolved_models"] if x["footprint"] == "Package_SO:VSSOP-10_3x3mm_P0.5mm"]


def test_missing_report_lists_unresolved_with_reason(mproj, fake_net):
    m = models3d.sync_project_models(mproj)
    un = {x["footprint"]: x for x in m["unresolved_models"]}
    assert "no 4x4 mm P0.5 QFN-28" in un["Package_DFN_QFN:QFN-28_4x4mm_P0.5mm"]["reason"]
    assert un["Local:NOMODEL"]["kind"] == "missing_model_entry"
    assert "Package_SO:VSSOP-10_3x3mm_P0.5mm" not in un


def test_project_synonym_override(mproj, fake_net):
    mproj.config.setdefault("kicad", {})["model_synonyms"] = {
        "Package_DFN_QFN.3dshapes/QFN-28_4x4mm_P0.5mm.step": "Package_SO.3dshapes/MSOP-10_3x3mm_P0.5mm.step"}
    m = models3d.sync_project_models(mproj)
    assert any(x["model"].endswith("QFN-28_4x4mm_P0.5mm.step") and x["approximate"] for x in m["substituted_models"])


def test_cli_prints_unresolved_and_json(mproj, fake_net, capsys):
    assert main(["kicad-libs", "models"]) == 1   # Local:LOST / Local:ABS are missing
    out = capsys.readouterr().out
    assert "UNRESOLVED" in out and "LOCAL" in out and "SUBST" in out
    assert main(["kicad-libs", "models", "--json"]) == 1     # Local:LOST / Local:ABS are missing
    assert '"unresolved_models"' in capsys.readouterr().out
    # --no-dummy leaves official models without a body, and project-local files are missing: exit 1
    assert main(["kicad-libs", "models", "--no-dummy"]) == 1
