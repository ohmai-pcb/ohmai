# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Blocked-route diagnosis and autonomy bands (FICTIONAL boards from ohmai.layout.fixture)."""
from __future__ import annotations

import json

import numpy as np
import pytest
from helpers import kicad_python

from ohmai.cli import main
from ohmai.layout import blocked, steps
from ohmai.layout import config as lcfg
from ohmai.layout import fixture as F
from ohmai.layout import placement as L
from ohmai.project import Project

RULES = {"track_w": 0.2, "clearance": 0.1, "via_d": 0.45, "via_h": 0.2, "hole_hole": 0.25}


def _pad(ref, x, y, net="SIG", size=(0.6, 0.6), layer="F.Cu"):
    fp = F.two_pad(ref, x, y)
    fp["pads"] = [("1", 0, 0, *size, net)]
    fp["layer"] = layer
    return fp


def _cfg(tmp_path, pcb, layers=("F.Cu", "B.Cu"), margin=2.0, band=None):
    return {"board": str(pcb), "root": str(tmp_path), "work_dir": str(tmp_path / "out"),
            "base": str(tmp_path / "base.json"), "routes": str(tmp_path / "routes.json"),
            "grid": {"res": 0.05}, "signal_layers": list(layers),
            "handroute": {"search_margin": margin, "max_expand": 200_000},
            "rules_resolved": dict(RULES), "autonomous_moves": band or {}}


def _door_board(tmp_path):
    """SIG pads either side of a foreign wall; a passive C1 (foreign nets) plugs the only door in it."""
    c1 = F.two_pad("C1", 110, 110.25, "N1", "N2", rot=90, pitch=0.6, size=(0.5, 0.5))
    walls = [("WALL", (110, 100), (110, 109.3), "F.Cu"), ("WALL", (110, 111.15), (110, 120), "F.Cu")]
    pcb = tmp_path / "door.kicad_pcb"
    pcb.write_text(F.board([_pad("A", 103, 110), _pad("B", 117, 110), c1], tracks=walls))
    return pcb


def _via_box_board(tmp_path):
    """A (F.Cu) inside a foreign track ring; two foreign vias pack every via site inside it; B is on B.Cu."""
    ring = [((103.8, 109.1), (106.2, 109.1)), ((106.2, 109.1), (106.2, 110.9)),
            ((106.2, 110.9), (103.8, 110.9)), ((103.8, 110.9), (103.8, 109.1))]
    pcb = tmp_path / "vias.kicad_pcb"
    pcb.write_text(F.board([_pad("A", 105, 110, size=(0.3, 0.3)), _pad("B", 115, 110, layer="B.Cu")],
                           vias=[(104.5, 110, "X1"), (105.5, 110, "X2")],
                           tracks=[("RING", a, b, "F.Cu") for a, b in ring]))
    return pcb


def test_label_joins_layers_only_at_via_cells():
    free = {0: np.zeros((3, 5), bool), 1: np.zeros((3, 5), bool)}
    free[0][1, 0:3] = True
    free[1][1, 2:5] = True
    viaok = np.zeros((3, 5), bool)
    lab = blocked.label(free, viaok)
    assert lab[0, 1, 0] != lab[1, 1, 4]
    viaok[1, 2] = True
    lab = blocked.label(free, viaok)
    assert lab[0, 1, 0] == lab[1, 1, 4] and lab[0, 0, 0] == -1


def test_wall_door_blocked_by_passive_reports_pad_and_part_moves(tmp_path):
    pcb = _door_board(tmp_path)
    rep = blocked.diagnose(_cfg(tmp_path, pcb, layers=["F.Cu"]), "SIG")
    assert rep["status"] == "blocked"
    assert rep["pair"]["gap_mm"] > 13
    kinds = {(b["kind"], b.get("ref")) for b in rep["blockers"]}
    assert ("pad", "C1") in kinds and "pad" in rep["by_category"]
    moves = [c for c in rep["candidates"] if c["action"] == "move_part"]
    assert moves and all(c["ref"] == "C1" and c["confirmed"] for c in moves)
    vectors = {tuple(c["vector_mm"]) for c in moves}
    assert (0.75, 0.0) in vectors
    assert rep["moves_rejected_by_local_check"] >= 4   # y moves would crowd the wall ends
    # Default band is off: every part move is an owner question, written out in full.
    assert all(c["autonomy"] == "owner_question" and "C1" in c["owner_question"] for c in moves)
    assert rep["owner_questions"] == [] or "C1" in rep["owner_questions"][0]
    # Rehoming one wall segment is the agent's own reroute work, never an owner question.
    assert any(c["action"] == "rehome_track" and c["autonomy"] == "agent" for c in rep["candidates"])
    assert "C1" in blocked.format_text(rep)


def test_band_puts_small_passive_move_in_band(tmp_path):
    pcb = _door_board(tmp_path)
    rep = blocked.diagnose(_cfg(tmp_path, pcb, layers=["F.Cu"], band={"passives_mm": 0.5}), "SIG")
    assert all(c["autonomy"] == "owner_question" for c in rep["candidates"] if c["action"] == "move_part")
    rep = blocked.diagnose(_cfg(tmp_path, pcb, layers=["F.Cu"], band={"passives_mm": 0.75}), "SIG")
    bands = {tuple(c["vector_mm"]): c["autonomy"] for c in rep["candidates"] if c["action"] == "move_part"}
    assert bands[(0.75, 0.0)] == "in_band"
    assert rep["owner_questions"] == []   # something the agent can do itself: no owner question
    # The IC limit does not cover passives.
    rep = blocked.diagnose(_cfg(tmp_path, pcb, layers=["F.Cu"], band={"ics_mm": 1.0}), "SIG")
    assert all(c["autonomy"] == "owner_question" for c in rep["candidates"] if c["action"] == "move_part")
    # An IC is never moved in band by the passive limit.
    assert blocked.part_class("U3", blocked.band_of({})) == "ic"
    assert blocked.part_class("J1", blocked.band_of({})) == "other"
    assert blocked.part_class("FB2", blocked.band_of({})) == "passive"


def test_via_packing_is_named_and_rehoming_one_via_confirmed(tmp_path):
    pcb = _via_box_board(tmp_path)
    rep = blocked.diagnose(_cfg(tmp_path, pcb), "SIG")
    assert rep["status"] == "blocked"
    assert "via_packing" in rep["by_category"]
    packers = [b for b in rep["blockers"] if "via_packing" in b["categories"]]
    assert {b["net"] for b in packers} <= {"X1", "X2"} and packers
    assert rep["candidates"][0]["action"] == "rehome_via"
    assert rep["candidates"][0]["autonomy"] == "agent"
    assert rep["owner_questions"] == []


def test_connected_and_reachable_nets_are_not_blocked(tmp_path):
    pcb = tmp_path / "open.kicad_pcb"
    pcb.write_text(F.board([_pad("A", 103, 110), _pad("B", 117, 110)]))
    rep = blocked.diagnose(_cfg(tmp_path, pcb, layers=["F.Cu"]), "SIG")
    assert rep["status"] == "reachable" and rep["candidates"] == []
    pcb.write_text(F.board([_pad("A", 103, 110)]))
    assert blocked.diagnose(_cfg(tmp_path, pcb, layers=["F.Cu"]), "SIG")["status"] == "connected"


def test_from_to_selects_pair(tmp_path):
    pcb = tmp_path / "three.kicad_pcb"
    pcb.write_text(F.board([_pad("A", 103, 110), _pad("B", 117, 110), _pad("C", 104, 116)],
                           tracks=[("WALL", (110, 100), (110, 120), "F.Cu")]))
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"])
    rep = blocked.diagnose(cfg, "SIG", frm="C.1", to="117,110", moves=False)
    assert rep["status"] == "blocked"
    assert rep["pair"]["from"]["at"][1] > 115 and rep["pair"]["to"]["at"][0] > 116
    assert any(b["kind"] == "track" and b["net"] == "WALL" for b in rep["blockers"])
    with pytest.raises(ValueError):
        blocked.diagnose(cfg, "SIG", frm="NOPE.1")


def test_handroute_reports_blocked_nets(tmp_path):
    pcb = _door_board(tmp_path)
    rep = steps.run_handroute(_cfg(tmp_path, pcb, layers=["F.Cu"]), "route", ["SIG"], dry_run=True)
    assert rep["remaining_islands"]["SIG"] == 2
    diag = rep["blocked"]["SIG"]
    assert diag["status"] == "blocked" and diag["candidates"]
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"])
    cfg["handroute"]["diagnose_nets"] = 0
    assert steps.run_handroute(cfg, "route", ["SIG"], dry_run=True)["blocked"] == {}


def test_apply_refuses_without_band_and_returns_question(tmp_path):
    pcb = _door_board(tmp_path)
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"])
    rep = blocked.diagnose(cfg, "SIG")
    before = pcb.read_text()
    out = blocked.apply_unblock(cfg, rep, native=False)
    assert not out["applied"] and "off" in out["reason"] and out["owner_questions"]
    assert pcb.read_text() == before and not (tmp_path / "docs" / "decisions.md").exists()


def test_apply_in_band_local_moves_part_and_logs_decision(tmp_path):
    pcb = _door_board(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "decisions.md").write_text("# Decision log\n\n## D-000: Use OhmAI   (2026-01-01, phase 0)\n"
                                                     "- Supersedes: none\n\n## D-007: Earlier   (2026-01-02, phase 8)\n")
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"], band={"passives_mm": 0.75})
    rep = blocked.diagnose(cfg, "SIG")
    out = blocked.apply_unblock(cfg, rep, native=False)
    assert out["applied"] and out["local_check"] == "pass" and out["decision"]["id"] == "D-008"
    assert out["summary"].startswith("D-008: moved C1")
    vx = out["move"]["vector_mm"][0]   # the door is symmetric: W and E tie
    assert abs(vx) == 0.75 and out["move"]["vector_mm"][1] == 0.0
    moved = L.load(pcb).footprints["C1"]
    assert abs(moved.x - (110 + vx)) < 1e-6 and abs(moved.y - 110.25) < 1e-6
    log = (tmp_path / "docs" / "decisions.md").read_text()
    assert "## D-008: In-band move C1" in log and "ohmai-decision:" in log
    machine = json.loads(log.split("<!-- ohmai-decision: ")[1].split(" -->")[0])
    assert machine["ref"] == "C1" and machine["band_mm"] == 0.75 and machine["to"] == [110 + vx, 110.25]
    # The routed net is now reachable on the moved board.
    assert blocked.diagnose(cfg, "SIG", moves=False)["status"] == "reachable"


def test_apply_in_band_native_goes_through_apply_changes(tmp_path, monkeypatch):
    from ohmai.layout import changes

    pcb = _door_board(tmp_path)
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"], band={"passives_mm": 1.0, "require_decision_log": False})
    rep = blocked.diagnose(cfg, "SIG")
    seen = {}

    def fake_apply(cfg_, path, dry_run=False):
        data = json.loads(path.read_text())
        seen.update(data)
        assert (path.parent / data["base"]["board_file"]).is_file()
        return {"ok": True, "applied": not dry_run, "evidence_dir": str(path.parent)}

    monkeypatch.setattr(changes, "apply", fake_apply)
    out = blocked.apply_unblock(cfg, rep, dry_run=True)
    op = seen["operations"][0]
    assert op["op"] == "footprint.move" and op["ref"] == "C1" and op["expect"]["at"] == [110.0, 110.25]
    assert not out["applied"] and out["summary"].startswith("[dry run]")
    out = blocked.apply_unblock(cfg, rep)
    assert out["applied"] and out["decision"] is None
    monkeypatch.setattr(changes, "apply", lambda *a, **k: {"ok": False, "applied": False, "error": "drc"})
    out = blocked.apply_unblock(cfg, rep)
    assert not out["applied"] and "rejected" in out["reason"]


def test_move_violations_flags_new_clearance_only(tmp_path):
    pcb = _door_board(tmp_path)
    board = L.load(pcb)
    assert blocked.move_violations(board, RULES, "C1", 110, 110.25) == []
    why = blocked.move_violations(board, RULES, "C1", 110, 110.5)
    assert any("track [WALL]" in w for w in why)


def test_autonomy_config_defaults_and_validation(tmp_path):
    (tmp_path / "hardware").mkdir()
    proj = Project(tmp_path, {"hardware": {"pcb": "hardware/t.kicad_pcb"}})
    c = lcfg.load(proj)
    assert c["autonomous_moves"]["passives_mm"] == 0.0 and c["autonomous_moves"]["ics_mm"] == 0.0
    assert c["autonomous_moves"]["require_decision_log"] is True
    assert c["handroute"]["diagnose_nets"] == 4
    (tmp_path / "hardware" / "layout.yaml").write_text("autonomous_moves: {passives_mm: 0.5}\n")
    assert lcfg.load(proj)["autonomous_moves"]["passives_mm"] == 0.5
    for bad in ("autonomous_moves: {passives_mm: -1}\n", "autonomous_moves: {ics_mm: 5}\n",
                "autonomous_moves: {passives_mm: yes}\n", "autonomous_moves: {steps: []}\n",
                "autonomous_moves: {passive_mm: 0.5}\n"):
        (tmp_path / "hardware" / "layout.yaml").write_text(bad)
        with pytest.raises(lcfg.ConfigError):
            lcfg.load(proj)


def test_cli_why_blocked_json_and_text(tmp_path, monkeypatch, capsys):
    (tmp_path / "hardware").mkdir()
    pcb = _door_board(tmp_path)
    pcb.rename(tmp_path / "hardware" / "t.kicad_pcb")
    (tmp_path / "ohmai.yaml").write_text("hardware: {pcb: hardware/t.kicad_pcb}\n")
    (tmp_path / "hardware" / "layout.yaml").write_text("signal_layers: [F.Cu]\nhandroute: {search_margin: 2.0}\n")
    monkeypatch.chdir(tmp_path)
    assert main(["layout", "why-blocked", "--net", "SIG", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["status"] == "blocked" and rep["candidates"]
    assert main(["layout", "why-blocked", "--net", "SIG", "--no-moves"]) == 0
    assert "why-blocked SIG" in capsys.readouterr().out
    before = (tmp_path / "hardware" / "t.kicad_pcb").read_text()
    assert main(["layout", "why-blocked", "--net", "SIG", "--apply-unblock", "--no-native"]) == 1
    assert "not applied" in capsys.readouterr().out
    assert (tmp_path / "hardware" / "t.kicad_pcb").read_text() == before


def test_part_carrying_the_routed_net_is_rebuilt_when_moved(tmp_path):
    """C3.1 is SIG, C3.2 (foreign) plugs the door: moving C3 moves a terminal too, so the scene is rebuilt."""
    c3 = F.two_pad("C3", 109.5, 110.25, "SIG", "N5", pitch=1.0, size=(0.5, 1.1), cy=(-0.9, -0.7, 0.9, 0.7))
    walls = [("WALL", (110, 100), (110, 109.3), "F.Cu"), ("WALL", (110, 111.15), (110, 120), "F.Cu")]
    pcb = tmp_path / "own.kicad_pcb"
    pcb.write_text(F.board([_pad("A", 103, 110), _pad("B", 117, 110), c3], tracks=walls))
    rep = blocked.diagnose(_cfg(tmp_path, pcb, layers=["F.Cu"]), "SIG")
    assert rep["status"] == "blocked"
    assert any(b.get("ref") == "C3" and b.get("pad") == "2" for b in rep["blockers"])
    moves = [c for c in rep["candidates"] if c["action"] == "move_part"]
    assert moves and moves[0]["ref"] == "C3" and moves[0]["vector_mm"] in ([0.75, 0.0], [-0.75, 0.0])


def test_two_walls_need_a_pair_rehome(tmp_path):
    pcb = tmp_path / "walls.kicad_pcb"
    pcb.write_text(F.board([_pad("A", 103, 110), _pad("B", 117, 110)],
                           tracks=[("W1", (108, 100), (108, 120), "F.Cu"), ("W2", (112, 100), (112, 120), "F.Cu")]))
    rep = blocked.diagnose(_cfg(tmp_path, pcb, layers=["F.Cu"]), "SIG")
    assert rep["status"] == "blocked"
    pair = [c for c in rep["candidates"] if c["action"] == "rehome_pair"]
    assert pair and pair[0]["nets"] == ["W1", "W2"] and pair[0]["autonomy"] == "agent"


def test_no_small_unblock_gives_agent_options_before_owner(tmp_path):
    pcb = tmp_path / "strip.kicad_pcb"
    pcb.write_text(F.board([_pad("A", 103, 110), _pad("B", 117, 110), _pad("J1", 110, 110, "OTHER", size=(0.6, 20))]))
    rep = blocked.diagnose(_cfg(tmp_path, pcb, layers=["F.Cu"]), "SIG")
    assert rep["status"] == "blocked" and rep["candidates"] == []
    assert rep["by_category"].get("pad") and rep["owner_questions"] == []
    assert rep["agent_options"] and "rip-up" in rep["agent_options"][0]
    assert "Owner-level options" in rep["escalate_if_agent_options_fail"]
    assert "only if those fail" in blocked.format_text(rep)


@pytest.mark.skipif(kicad_python() is None, reason="needs kicad-cli and KiCad Python (pcbnew)")
def test_apply_in_band_native_end_to_end(tmp_path):
    pcb = _door_board(tmp_path)
    pcb.with_suffix(".kicad_pro").write_text("{}")
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"], band={"passives_mm": 0.75})
    rep = blocked.diagnose(cfg, "SIG")
    before = pcb.read_bytes()
    dry = blocked.apply_unblock(cfg, rep, dry_run=True)
    assert dry["apply_changes"]["ok"] and not dry["applied"] and pcb.read_bytes() == before, dry
    done = blocked.apply_unblock(cfg, rep)
    assert done["applied"] and done["decision"]["id"] == "D-001", done
    assert abs(abs(L.load(pcb).footprints["C1"].x - 110) - 0.75) < 1e-6
    assert "native refill/DRC passed" in (tmp_path / "docs" / "decisions.md").read_text()
