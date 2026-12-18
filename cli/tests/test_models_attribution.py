# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Attribution README in the tracked project 3D library, also when the official models were already there."""
from __future__ import annotations

import pytest

from ohmai import models3d
from ohmai.cli import main
from ohmai.project import find_project

KICAD_STEP = ("ISO-10303-21;\nHEADER;\n/* R_0603.step 3D STEP model\n * Copyright (C) 2018, kicad StepUp\n"
              " * This work is licensed under the Creative Commons CC-BY-SA 4.0 License\n */\nENDSEC;\n"
              "DATA;\nENDSEC;\nEND-ISO-10303-21;\n")
OWN_STEP = ("ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('Open CASCADE Model'),'2;1');\nENDSEC;\nDATA;\nENDSEC;\n"
            "END-ISO-10303-21;\n")
LIB = "hardware/lib/OhmAI_Project.3dshapes"


@pytest.fixture
def lproj(tmp_path, monkeypatch):
    d = tmp_path / "demo"
    assert main(["new", str(d), "--idea", "x", "--no-git"]) == 0
    monkeypatch.chdir(d)
    p = find_project(d)
    lib = p.root / LIB
    lib.mkdir(parents=True, exist_ok=True)
    (lib / "R_0603_1608Metric.step").write_text(KICAD_STEP)
    (lib / "OWN_PART.step").write_text(OWN_STEP)
    legacy = p.root / "out" / "3dmodels" / "Resistor_SMD.3dshapes"
    legacy.mkdir(parents=True)
    (legacy / "R_0603_1608Metric.step").write_text(KICAD_STEP)
    fp = ('\t(footprint "Resistor_SMD:R_0603_1608Metric"\n\t\t(layer "F.Cu")\n\t\t(at 10 10)\n'
          '\t\t(property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))\n'
          '\t\t(model "${KIPRJMOD}/lib/OhmAI_Project.3dshapes/R_0603_1608Metric.step")\n\t)\n')
    p.pcb.write_text(f'(kicad_pcb (version 20240108) (generator "x")\n{fp})\n')
    monkeypatch.setattr(models3d, "_fetch_official_step", lambda *a: pytest.fail("nothing should be fetched"))
    return p


def test_readme_written_when_official_models_already_present(lproj):
    assert main(["kicad-libs", "models", "--no-dummy"]) == 0
    readme = (lproj.root / LIB / "README.md").read_text()
    assert "CC-BY-SA-4.0" in readme and "KiCad libraries exception" in readme
    assert "| `R_0603_1608Metric.step` | `Resistor_SMD.3dshapes/R_0603_1608Metric.step` |" in readme
    assert "OWN_PART" not in readme          # not an official KiCad model
    models3d.sync_project_models(lproj, dummy_missing=False)
    assert (lproj.root / LIB / "README.md").read_text() == readme


def test_existing_user_readme_is_kept_and_attribution_appended(lproj):
    readme = lproj.root / LIB / "README.md"
    readme.write_text("# Notes\n\nKept by the project.\n")
    models3d.sync_project_models(lproj, dummy_missing=False)
    text = readme.read_text()
    assert text.startswith("# Notes\n\nKept by the project.\n")
    assert "CC-BY-SA-4.0" in text


def test_user_text_around_generated_block_survives_update(lproj):
    readme = lproj.root / LIB / "README.md"
    models3d.sync_project_models(lproj, dummy_missing=False)
    gen = readme.read_text()
    readme.write_text("Intro by the project.\n\n" + gen + "\nTrailing note.\n")
    (lproj.root / LIB / "C_0603_1608Metric.step").write_text(KICAD_STEP.replace("R_0603", "C_0603"))
    models3d.sync_project_models(lproj, dummy_missing=False)
    text = readme.read_text()
    assert text.startswith("Intro by the project.\n")
    assert text.rstrip().endswith("Trailing note.")
    assert "C_0603_1608Metric.step" in text and text.count(models3d._ATTRIBUTION_MARK) == 1


def test_no_readme_without_official_models(lproj):
    (lproj.root / LIB / "R_0603_1608Metric.step").unlink()
    models3d.sync_project_models(lproj, dummy_missing=False)
    assert not (lproj.root / LIB / "README.md").exists()
