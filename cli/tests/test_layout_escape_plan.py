# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Escape planning and placement feedback for fine-pitch ICs (FICTIONAL boards from ohmai.layout.fixture)."""
from __future__ import annotations

import json
import math

import numpy as np
import pytest

from ohmai.checks import run as run_check
from ohmai.cli import main
from ohmai.layout import config as lcfg
from ohmai.layout import escapeplan as E
from ohmai.layout import fixture as F
from ohmai.layout import obstacles as O
from ohmai.layout import placement as L
from ohmai.layout import steps
from ohmai.layout.grid import Grid
from ohmai.project import Project

RULES = {"track_w": 0.15, "clearance": 0.1, "via_d": 0.45, "via_h": 0.2, "hole_hole": 0.25}
FENCE_X = 113.0          # C1's pads end 0.45 mm beyond U1's right toes: one cramped via column only
RIGHT = [str(n) for n in range(17, 25)]


def _qfn32(nets=None):
    """0.4 mm VQFN-32-like part: 0.2 x 0.6 pads, toes at +-2.25 mm, 2.6 mm EP."""
    base = {n: f"/S{n}" for n in range(17, 25)}
    base.update({1: "/A1", 2: "/A2", 9: "GND", 33: "GND"})
    base.update(nets or {})
    return F.qfn("U1", 110, 110, base, per_side=8, pitch=0.4, pad_w=0.2, pad_l=0.6, centre=1.95, ep=2.6, cy=2.6)


def _fence(x=FENCE_X):
    return F.two_pad("C1", x, 110, "/P1", "/P2", rot=90, pitch=1.5, size=(1.4, 0.6), cy=(-1.5, -0.4, 1.5, 0.4))


def _board(tmp_path, fence_x=FENCE_X, nets=None, extra=(), tracks=(), name="qfn32"):
    far = F.strip("J1", 102, 102, [f"/S{n}" for n in range(17, 25)] + ["/A1", "/A2"])
    fps = [_qfn32(nets), *( [_fence(fence_x)] if fence_x else []), far, F.two_pad("R9", 117, 104, "/P1", "/P2"), *extra]
    pcb = tmp_path / f"{name}.kicad_pcb"
    pcb.write_text(F.board(fps, tracks=tracks))
    return pcb


def _cfg(tmp_path, pcb, band=None, ep=None, rules=None):
    return {"board": str(pcb), "root": str(tmp_path), "work_dir": str(tmp_path / "out"),
            "rules_resolved": dict(rules or RULES), "signal_layers": ["F.Cu", "B.Cu"], "handroute": {},
            "grid": {"res": 0.05}, "autonomous_moves": band or {},
            "escape_plan": {**E.DEFAULTS, "pour_nets": ["^GND$"], **(ep or {})}}


def _rows(res):
    return {r["pin"]: r for r in res["pins"]}


def test_open_board_escapes_every_pin_with_staggered_legal_vias(tmp_path):
    pcb = _board(tmp_path, fence_x=None)
    board = L.load(pcb)
    res = E.plan(_cfg(tmp_path, pcb), "U1", board)
    rows = _rows(res)
    assert res["unescaped"] == [] and res["escaped"] == 10
    assert rows["9"]["kind"] == "pour" and rows["33"]["kind"] == "exposed_pad" and rows["3"]["kind"] == "nc"
    vias = [(r["pin"], r["via"]) for r in res["pins"] if r.get("via")]
    assert {p for p, _ in vias} >= set(RIGHT)
    for i, (pa, a) in enumerate(vias):        # 0.4 mm pitch < 0.55 mm via spacing: the plan must stagger
        for pb, b in vias[i + 1:]:
            assert math.dist(a, b) >= 0.45 + 0.1 - 1e-6, (pa, pb)
    xs = {round(dict(vias)[p][0], 3) for p in RIGHT}
    assert len(xs) >= 2                          # at least two rings on the right side
    u1 = board.footprints["U1"]
    for p, v in vias:                            # every via clears every foreign pad of U1 by clearance
        for q in u1.pads:
            if q.num != p:
                dx = max(q.box[0] - v[0], 0, v[0] - q.box[2])
                dy = max(q.box[1] - v[1], 0, v[1] - q.box[3])
                assert math.hypot(dx, dy) >= 0.225 + 0.1 - 1e-6, (p, q.num)


def test_passive_fence_deadlock_reports_reasons_and_blockers(tmp_path):
    pcb = _board(tmp_path)
    res = E.plan(_cfg(tmp_path, pcb), "U1", L.load(pcb))
    assert len(res["unescaped"]) == 6 and set(res["unescaped"]) <= set(RIGHT)
    for k in res["unescaped"]:
        r = _rows(res)[k]
        assert r["kind"] == "unescaped" and r["reason"] in ("packing", "clearance:copper", "clearance:rule", "courtyard")
        assert r["blocking"]
    named = {b.get("ref") for k in res["unescaped"] for b in _rows(res)[k]["blocking"]}
    assert "C1" in named
    text = E.format_text(res)
    assert "6 unescaped" in text and "UNESCAPED pin" in text


def test_feedback_finds_half_mm_move_in_band_confirmed_by_replan(tmp_path):
    pcb = _board(tmp_path)
    board = L.load(pcb)
    cfg = _cfg(tmp_path, pcb, band={"passives_mm": 0.5})
    res = E.plan(cfg, "U1", board)
    fb = E.placement_feedback(cfg, board, res)
    best = fb[0]
    assert best["ref"] == "C1" and best["direction"] == "E" and best["distance_mm"] == 0.5
    assert best["vector_mm"] == [0.5, 0.0] and best["confirmed"] and best["still_unescaped"] == []
    assert best["escapes_pins"] == res["unescaped"] and best["via_slots_gained"] > 0
    assert best["autonomy"] == "in_band" and "--apply-unblock" in best["how"]
    assert best["text"].startswith("move C1 0.5 mm E frees ") and best["text"].endswith(",".join(res["unescaped"]))
    # The planner on the moved board agrees.
    moved = L.load(pcb)
    L.move(moved, "C1", *best["to"])
    assert E.plan(cfg, "U1", moved)["unescaped"] == []
    # 0.25 mm is not enough: the smallest step that frees everything was chosen.
    L.move(moved, "C1", FENCE_X + 0.25, 110)
    assert E.plan(cfg, "U1", moved)["unescaped"]


def test_feedback_outside_band_is_an_owner_question(tmp_path):
    pcb = _board(tmp_path)
    board = L.load(pcb)
    cfg = _cfg(tmp_path, pcb)
    res = E.plan(cfg, "U1", board)
    fb = E.placement_feedback(cfg, board, res)
    assert fb and all(c["autonomy"] == "owner_question" for c in fb)
    assert "U1 pins" in fb[0]["owner_question"] and "A (recommended)" in fb[0]["owner_question"]


def test_classification_existing_single_pin_and_skipped(tmp_path):
    tracks = [("/A1", (107.9, 108.6), (106.0, 108.6), "F.Cu")]          # pin 1 is already routed
    pcb = _board(tmp_path, fence_x=None, nets={4: "/LONE", 5: "/I2C_SDA", 6: "/I2C_SDA"}, tracks=tracks,
                 extra=[F.two_pad("R5", 104, 117, "/I2C_SDA", "")])
    res = E.plan(_cfg(tmp_path, pcb, ep={"skip_nets": ["^/I2C"]}), "U1", L.load(pcb))
    rows = _rows(res)
    assert rows["1"]["kind"] == "existing" and rows["4"]["kind"] == "single_pin"
    assert rows["5"]["kind"] == "skipped" and rows["6"]["kind"] == "skipped"


def test_keepout_blocks_vias_and_is_named(tmp_path):
    pcb = _board(tmp_path, fence_x=None)
    cfg = _cfg(tmp_path, pcb)
    cfg["keepouts"] = [{"box": [112.3, 107.0, 115.0, 113.0], "name": "antenna", "no_tracks": False, "no_vias": True,
                        "layers": ["F.Cu", "B.Cu"]}]
    res = E.plan(cfg, "U1", L.load(pcb))
    right = [_rows(res)[k] for k in RIGHT]
    assert all(r["kind"] != "via" or r["via"][0] + 0.225 <= 112.3 + 1e-6 for r in right)
    cfg["keepouts"][0]["no_tracks"] = True
    cfg["keepouts"][0]["box"] = [112.26, 107.0, 115.0, 113.0]
    res = E.plan(cfg, "U1", L.load(pcb))
    stuck = [_rows(res)[k] for k in RIGHT if _rows(res)[k]["kind"] == "unescaped"]
    assert stuck and any(r["reason"] == "keepout" for r in stuck)
    assert any(b.get("name") == "antenna" for r in stuck for b in r["blocking"])


def test_net_class_clearance_wider_than_pitch_is_pitch_clearance(tmp_path):
    pcb = _board(tmp_path, fence_x=None)
    rules = {**RULES, "classes": {"Default": {"clearance": 0.1}, "HV": {"clearance": 0.3}},
             "patterns": [("^/S20$", "HV")]}
    cfg = _cfg(tmp_path, pcb, rules=rules)
    res = E.plan(cfg, "U1", L.load(pcb))
    rows = _rows(res)
    assert rows["20"]["reason"] == "pitch_clearance" and rows["20"]["blocking"][0]["need_mm"] == 0.3
    assert {"19", "21"} <= set(res["unescaped"])          # the neighbours see the same 0.3 mm
    assert rows["20"]["required_mm"] == 0.3 and rows["20"]["available_mm"] < 0.3 and rows["20"]["blocker_ids"]
    # Never a rule change: the note offers a same-layer end-on escape or a passive move instead.
    assert res["notes"] and "same-layer escape" in res["notes"][0] and "no rule change" in res["notes"][0]
    assert "custom clearance rule" not in res["notes"][0]
    fb = E.placement_feedback(cfg, L.load(pcb), {**res, "pins": [r for r in res["pins"]]})
    assert fb == []                                       # no placement move fixes a rule-vs-pitch conflict


def test_apply_feedback_local_moves_part_and_logs_decision(tmp_path):
    pcb = _board(tmp_path)
    cfg = _cfg(tmp_path, pcb, band={"passives_mm": 0.5})
    board = L.load(pcb)
    res = E.plan(cfg, "U1", board)
    fb = E.placement_feedback(cfg, board, res)
    out = E.apply_feedback(cfg, res, fb, native=False)
    assert out["applied"] and out["decision"]["id"] == "D-001"
    assert "to escape U1 pins" in out["summary"]
    assert abs(L.load(pcb).footprints["C1"].x - (FENCE_X + 0.5)) < 1e-6
    log = (tmp_path / "docs" / "decisions.md").read_text()
    assert "## D-001: In-band move C1 (+0.50, +0.00) mm to escape U1 pins" in log
    machine = json.loads(log.split("<!-- ohmai-decision: ")[1].split(" -->")[0])
    assert machine["purpose"] == "escape" and machine["ic"] == "U1" and machine["pins"] == res["unescaped"]
    assert E.plan(cfg, "U1", L.load(pcb))["unescaped"] == []


def test_apply_feedback_refuses_outside_band(tmp_path):
    pcb = _board(tmp_path)
    cfg = _cfg(tmp_path, pcb)
    board = L.load(pcb)
    res = E.plan(cfg, "U1", board)
    before = pcb.read_text()
    out = E.apply_feedback(cfg, res, E.placement_feedback(cfg, board, res), native=False)
    assert not out["applied"] and out["owner_questions"] and pcb.read_text() == before


def test_reservations_written_and_respected_by_handroute_and_fanout(tmp_path):
    pcb = _board(tmp_path, fence_x=None)
    cfg = _cfg(tmp_path, pcb)
    res = E.plan(cfg, "U1", L.load(pcb))
    path = E.write_reservations(cfg, [res], pcb)
    assert path == tmp_path / "hardware" / "layout" / "escape-reservations.json"
    data = json.loads(path.read_text())
    assert data["schema_version"] == 1 and len(data["board_sha256"]) == 64
    items = E.load_reservations(cfg)
    assert {r["pin"] for r in items} == {r["pin"] for r in res["pins"] if r["kind"] in ("via", "stub")}
    E.write_reservations(cfg, [res], pcb)                       # rewrite: no duplicates, a .bak kept
    assert len(E.load_reservations(cfg)) == len(items)
    assert list(path.parent.glob("escape-reservations.json*.bak")) or list(path.parent.glob("*.bak"))
    r20 = next(r for r in items if r["pin"] == "20")
    # Handroute obstacles: another net sees the reservation, its own net does not.
    g = Grid.around((105, 105, 115, 115), 0.05)
    board = L.load(pcb)
    eb = board.edge_box
    other = O.build(board, "/S99", ["F.Cu", "B.Cu"], RULES, g, eb, 0.15, 0.45, 0.2, reservations=items)
    own = O.build(board, "/S20", ["F.Cu", "B.Cu"], RULES, g, eb, 0.15, 0.45, 0.2, reservations=items)
    assert any(o.kind == "reservation" and o.net == "/S20" for o in other)
    assert not any(o.kind == "reservation" and o.net == "/S20" for o in own)
    free, viaok = O.rasterize(other, g, [0, 1])
    ix, iy = g.cell(*r20["via"])
    assert not viaok[iy, ix]
    # Fanout: a foreign via on top of the reserved site is rejected, the pin's own net is fine.
    tracks, vias = E.reservation_copper(items)
    pad = next(p for p in board.pads() if p.ref == "U1" and p.num == "21")
    kw = {"vx": r20["via"][0], "vy": r20["via"][1], "via_d": 0.45, "stub_w": 0.15, "stub_layer": "F.Cu",
          "rules": RULES, "all_pads": [], "zones": [], "planned": [], "pad_gap": 0.1}
    assert not steps._fanout_escape_ok(pad=pad, segments=tracks, vias=vias, **kw)
    assert steps._fanout_escape_ok(pad=pad, segments=[], vias=[], **kw)


def test_check_skips_fails_and_passes(tmp_path):
    (tmp_path / "hardware").mkdir()
    pcb = _board(tmp_path)
    pcb.rename(tmp_path / "hardware" / "t.kicad_pcb")
    proj = Project(tmp_path, {"hardware": {"pcb": "hardware/t.kicad_pcb"}})
    lay = tmp_path / "hardware" / "layout.yaml"
    lay.write_text("escape_plan: {pour_nets: ['^GND$']}\n")
    assert run_check(proj, "escape-plan", {}).status == "SKIP"
    lay.write_text("escape_plan: {refs: [U1], pour_nets: ['^GND$']}\n")
    r = run_check(proj, "escape-plan", {})
    assert r.status == "FAIL" and "6 unescaped" in r.summary
    assert any("U1 pin" in d for d in r.details)
    L.stage_move(tmp_path / "hardware" / "t.kicad_pcb", tmp_path / "hardware" / "t.kicad_pcb", "C1", FENCE_X + 0.5, 110)
    r = run_check(proj, "escape-plan", {})
    assert r.status == "PASS", r.details
    lay.write_text("escape_plan: {refs: [U9]}\n")
    assert run_check(proj, "escape-plan", {}).status == "FAIL"


def test_escape_plan_config_defaults_and_validation(tmp_path):
    (tmp_path / "hardware").mkdir()
    proj = Project(tmp_path, {"hardware": {"pcb": "hardware/t.kicad_pcb"}})
    c = lcfg.load(proj)
    assert c["escape_plan"]["refs"] == [] and c["escape_plan"]["prefer"] == "via"
    for bad in ("escape_plan: {prefer: pad}\n", "escape_plan: {via_reach: 0}\n", "escape_plan: {refs: U1}\n",
                "escape_plan: {step: 0.001}\n", "escape_plan: {via_in_courtyard: 1}\n", "escape_plan: {ref: [U1]}\n"):
        (tmp_path / "hardware" / "layout.yaml").write_text(bad)
        with pytest.raises(lcfg.ConfigError):
            lcfg.load(proj)


def test_cli_escape_plan_json_text_and_reservations(tmp_path, monkeypatch, capsys):
    (tmp_path / "hardware").mkdir()
    pcb = _board(tmp_path)
    pcb.rename(tmp_path / "hardware" / "t.kicad_pcb")
    (tmp_path / "ohmai.yaml").write_text("hardware: {pcb: hardware/t.kicad_pcb}\n")
    (tmp_path / "hardware" / "layout.yaml").write_text("escape_plan: {pour_nets: ['^GND$']}\n"
                                                       "autonomous_moves: {passives_mm: 0.5}\n")
    monkeypatch.chdir(tmp_path)
    assert main(["layout", "escape-plan"]) == 2
    capsys.readouterr()
    assert main(["layout", "escape-plan", "U1", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["ref"] == "U1" and len(res["unescaped"]) == 6
    assert res["feedback"][0]["autonomy"] == "in_band" and res["feedback"][0]["distance_mm"] == 0.5
    assert main(["layout", "escape-plan", "U1", "--no-moves"]) == 0
    out = capsys.readouterr().out
    assert "escape-plan U1:" in out and "move C1" not in out
    before = (tmp_path / "hardware" / "t.kicad_pcb").read_text()
    assert main(["layout", "escape-plan", "U1", "--apply-unblock", "--no-native", "--dry-run"]) == 0
    assert "[dry run]" in capsys.readouterr().out
    assert (tmp_path / "hardware" / "t.kicad_pcb").read_text() == before
    assert main(["layout", "escape-plan", "U1", "--apply-unblock", "--no-native", "--write-reservations"]) == 0
    out = capsys.readouterr().out
    assert "apply: D-001: moved C1" in out and "after apply: escape-plan U1: 10 escaped" in out
    data = json.loads((tmp_path / "hardware" / "layout" / "escape-reservations.json").read_text())
    assert len(data["reservations"]) == 10
    assert main(["layout", "escape-plan", "U1", "--board", "hardware/t.kicad_pcb", "--write-reservations"]) == 2


def test_segment_distance_helpers():
    a, b = np.array([0.0, 0.0]), np.array([1.0, 0.0])
    assert E._ptseg(np.array([0.5, 0.3]), a, b) == pytest.approx(0.3)
    assert E._segdist(a, b, np.array([0.5, -1.0]), np.array([0.5, 1.0])) == 0.0
    assert E._segdist(a, b, np.array([2.0, 0.0]), np.array([3.0, 0.0])) == pytest.approx(1.0)


def test_handroute_keeps_foreign_reservations_free(tmp_path):
    """A wall with a 1 mm door; a reserved via site of another net in the door blocks SIG only while the
    sidecar exists."""
    def pad(ref, x):
        fp = F.two_pad(ref, x, 110)
        fp["pads"] = [("1", 0, 0, 0.6, 0.6, "SIG")]
        return fp

    walls = [("WALL", (110, 100), (110, 109.5), "F.Cu"), ("WALL", (110, 110.5), (110, 120), "F.Cu")]
    pcb = tmp_path / "door.kicad_pcb"
    pcb.write_text(F.board([pad("A", 103), pad("B", 117)], tracks=walls))
    cfg = _cfg(tmp_path, pcb)
    cfg.update({"signal_layers": ["F.Cu"], "handroute": {"search_margin": 2.0, "max_expand": 200_000},
                "base": str(tmp_path / "base.json"), "routes": str(tmp_path / "routes.json")})
    assert steps.run_handroute(cfg, "route", ["SIG"], dry_run=True)["remaining_islands"]["SIG"] == 1
    side = E.reservations_path(cfg)
    side.parent.mkdir(parents=True)
    side.write_text(json.dumps({"schema_version": 1, "reservations": [
        {"ref": "U9", "pin": "1", "net": "X", "kind": "via", "layer": "F.Cu", "stub": [[110, 110], [110, 110]],
         "width": 0.15, "via": [110, 110], "via_d": 0.45, "drill": 0.2}]}))
    cfg["handroute"]["diagnose_nets"] = 0
    assert steps.run_handroute(cfg, "route", ["SIG"], dry_run=True)["remaining_islands"]["SIG"] == 2
