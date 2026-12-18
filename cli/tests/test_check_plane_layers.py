# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""plane-layers lint: signal copper on a declared plane layer (FICTIONAL board)."""
from __future__ import annotations

from ohmai.checks import run as run_check
from ohmai.layout import fixture as F
from ohmai.layout import layers as LY
from ohmai.layout import placement as L
from ohmai.project import Project


def _proj(tmp_path, tracks, config=None):
    (tmp_path / "hardware").mkdir(exist_ok=True)
    fps = [F.two_pad("R1", 104, 110, "SIGA", "GND"), F.two_pad("R2", 116, 110, "SIGB", "GND")]
    pcb = tmp_path / "hardware" / "t.kicad_pcb"
    pcb.write_text(F.board(fps, tracks=tracks, inner=2))
    (tmp_path / "hardware" / "layout.yaml").write_text("planes: {GND: In1.Cu}\n")
    return Project(tmp_path, {"hardware": {"pcb": "hardware/t.kicad_pcb"}, **(config or {})}), pcb


def test_plane_layers_warns_with_per_net_mm(tmp_path):
    tracks = [("SIGA", (104, 110), (104, 116), "In1.Cu"), ("SIGA", (104, 116), (108, 116), "In1.Cu"),
              ("SIGB", (116, 110), (116, 112.5), "In1.Cu"), ("GND", (105, 105), (115, 105), "In1.Cu"),
              ("SIGB", (110, 101), (110, 119), "In2.Cu")]
    proj, pcb = _proj(tmp_path, tracks)
    found = LY.plane_signal_copper({"planes": {"GND": "In1.Cu"}}, L.load(pcb))
    assert found == {"In1.Cu": {"SIGA": 10.0, "SIGB": 2.5}}      # GND's own plane copper and In2 do not count
    r = run_check(proj, "plane-layers", {})
    assert r.status == "WARN", r
    assert r.details == ["In1.Cu: SIGA 10.0 mm", "In1.Cu: SIGB 2.5 mm"]
    assert "2 signal net(s), 12.5 mm" in r.summary


def test_plane_layers_pass_skip_and_fail_severity(tmp_path):
    proj, _ = _proj(tmp_path, [("GND", (105, 105), (115, 105), "In1.Cu")])
    assert run_check(proj, "plane-layers", {}).status == "PASS"
    (tmp_path / "x").mkdir()
    proj2, _ = _proj(tmp_path / "x", [("SIGA", (104, 110), (104, 116), "In1.Cu")],
                     {"checks": {"plane_layers": {"severity": "fail"}}})
    assert run_check(proj2, "plane-layers", {}).status == "FAIL"
    (tmp_path / "hardware" / "layout.yaml").write_text("grid: {res: 0.05}\n")
    assert run_check(proj, "plane-layers", {}).status == "SKIP"
