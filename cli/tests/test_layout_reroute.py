# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Phase 3: skip sets, 2-move combos, move + reroute, regional rip-up, layer rules (FICTIONAL boards)."""
from __future__ import annotations

import json

import pytest
from helpers import kicad_python

from ohmai.cli import main
from ohmai.layout import blocked, reroute
from ohmai.layout import config as lcfg
from ohmai.layout import escapeplan as E
from ohmai.layout import fixture as F
from ohmai.layout import layers as LY
from ohmai.layout import obstacles as O
from ohmai.layout import placement as L
from ohmai.layout.grid import Grid
from ohmai.project import Project

RULES = {"track_w": 0.2, "clearance": 0.1, "via_d": 0.45, "via_h": 0.2, "hole_hole": 0.25}
SMALL_CY = (-0.35, -0.35, 0.35, 0.35)
PRO = {"board": {"design_settings": {"rules": {"min_through_hole_diameter": 0.2, "min_via_diameter": 0.4,
                                               "min_hole_to_hole": 0.25, "min_clearance": 0.1,
                                               "min_track_width": 0.1}}}}


def _pad(ref, x, y, net="SIG", size=(0.6, 0.6), cy=None):
    fp = F.two_pad(ref, x, y)
    fp["pads"] = [("1", 0, 0, *size, net)]
    if cy:
        fp["cy"] = cy
    return fp


def _cfg(tmp_path, pcb, layers=("F.Cu", "B.Cu"), band=None, **hr):
    return {"board": str(pcb), "root": str(tmp_path), "work_dir": str(tmp_path / "out"),
            "base": str(tmp_path / "base.json"), "routes": str(tmp_path / "routes.json"),
            "grid": {"res": 0.05}, "signal_layers": list(layers),
            "handroute": {"search_margin": 2.0, "max_expand": 200_000, **hr},
            "rules_resolved": dict(RULES), "autonomous_moves": band or {}}


SIG_ON_F = [{"name": "SIG stays on F", "layers": ["B.Cu"], "nets": "^SIG$", "forbid": True}]


def _walls_board(tmp_path):
    """SIG (F.Cu only by layer rule) must cross two pad-to-pad walls W1 / W2 between FENCE stubs; the walls can
    each be re-routed on B.Cu, so the fix is a skip set of two items with confirmed rehomes."""
    fps = [_pad("A", 103, 110), _pad("B", 117, 110)]
    tracks = []
    for n, x in (("W1", 109), ("W2", 111)):
        fps += [_pad(n + "a", x, 106, n), _pad(n + "b", x, 114, n)]
        tracks += [(n, (x, 106), (x, 114), "F.Cu"),
                   ("FENCE", (x, 100), (x, 105.5), "F.Cu"), ("FENCE", (x, 114.5), (x, 120), "F.Cu")]
    pcb = tmp_path / "walls.kicad_pcb"
    pcb.write_text(F.board(fps, tracks=tracks))
    return pcb


def _combo_board(tmp_path):
    """A 0.2 mm gap between C1 and C2 in a fenced door: a 0.6 mm track needs 0.8 mm, so one 0.5 mm move is not
    enough (0.7 mm) but moving both apart is."""
    cy = (-0.8, -0.3, 0.8, 0.3)
    fps = [_pad("A", 103, 109.35), _pad("B", 117, 109.35),
           F.two_pad("C1", 110, 109.0, "N1", "N2", cy=cy), F.two_pad("C2", 110, 109.7, "N3", "N4", cy=cy),
           _pad("FTa", 110, 100.8, "FT", cy=SMALL_CY), _pad("FTb", 110, 107.8, "FT", cy=SMALL_CY),
           _pad("FBa", 110, 110.9, "FB", cy=SMALL_CY), _pad("FBb", 110, 119.2, "FB", cy=SMALL_CY)]
    tracks = [("FT", (110, 100.8), (110, 107.8), "F.Cu"), ("FB", (110, 110.9), (110, 119.2), "F.Cu")]
    pcb = tmp_path / "combo.kicad_pcb"
    pcb.write_text(F.board(fps, tracks=tracks))
    return pcb


def _carry_board(tmp_path):
    """C1 plugs a door and carries an N1 track through it: only moving C1 AND re-routing N1 opens SIG."""
    c1 = F.two_pad("C1", 110, 110.25, "N1", "N2", rot=90, pitch=0.6, size=(0.5, 0.5))
    fps = [_pad("A", 103, 110), _pad("B", 117, 110), c1, _pad("N1b", 113, 116, "N1", cy=SMALL_CY),
           _pad("N2b", 116, 116, "N2", cy=SMALL_CY)]
    tracks = [("WALL", (110, 100), (110, 109.3), "F.Cu"), ("WALL", (110, 111.15), (110, 120), "F.Cu"),
              ("N1", (110, 110.55), (113, 110.55), "F.Cu"), ("N1", (113, 110.55), (113, 116), "F.Cu")]
    pcb = tmp_path / "carry.kicad_pcb"
    pcb.write_text(F.board(fps, tracks=tracks))
    return pcb


# ---------------------------------------------------------------- layers
def test_routing_layers_follow_board_and_inner_cost_is_equal(tmp_path):
    pcb = tmp_path / "four.kicad_pcb"
    pcb.write_text(F.board([_pad("A", 103, 110)], inner=2))
    assert LY.board_copper(pcb) == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    cfg = {"board": str(pcb), "signal_layers": ["F.Cu", "B.Cu"], "_signal_layers_explicit": False,
           "handroute": {"inner": {"cost": 1.0}}}
    layers = LY.routing_layers(cfg)
    assert layers == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    assert set(LY.layer_costs(cfg, layers).values()) == {1.0}
    cfg["handroute"]["layer_cost"] = {"In2.Cu": 3.0}
    assert LY.layer_costs(cfg, layers)[2] == 3.0
    assert LY.routing_layers({**cfg, "_signal_layers_explicit": True}) == ["F.Cu", "B.Cu"]


def test_layer_rules_validated(tmp_path):
    (tmp_path / "hardware").mkdir()
    proj = Project(tmp_path, {"hardware": {"pcb": "hardware/t.kicad_pcb"}})
    c = lcfg.load(proj)
    assert c["handroute"]["inner"]["cost"] == 3.0 and c["handroute"]["layer_rules"] == []
    assert c["reroute"]["margin"] == 2.0 and c["escape_plan"]["keep_nets"] == []
    ok = "handroute: {layer_rules: [{name: no In2 in power, layers: [In2.Cu], box: [0, 0, 10, 10], cost: 4}]}\n"
    (tmp_path / "hardware" / "layout.yaml").write_text(ok)
    assert lcfg.load(proj)["handroute"]["layer_rules"][0]["cost"] == 4
    for bad in ("handroute: {layer_rules: [{name: x, layers: [In2.Cu]}]}\n",
                "handroute: {layer_rules: [{name: x, layers: [In2.Cu], forbid: true, cost: 2}]}\n",
                "handroute: {layer_rules: [{name: x, layers: [In2.Cu], forbid: true, colour: red}]}\n"):
        (tmp_path / "hardware" / "layout.yaml").write_text(bad)
        with pytest.raises(lcfg.ConfigError):
            lcfg.load(proj)


def test_rect_mask_uses_cell_centres():
    g = Grid(0.0, 0.0, 10, 10, 0.1)
    ya, xa, mask = O.rect_mask(g, 0.2, 0.2, 0.4, 0.4)   # centres 0.25 / 0.35 inside; 0.15 / 0.45 outside
    assert (ya, xa) == (2, 2) and mask.shape == (2, 2) and mask.all()
    ya, xa, mask = O.rect_mask(g, 0.2, 0.2, 0.44995, 0.44995)   # within EPS of the 0.45 centre: blocked
    assert mask.shape == (3, 3)


# ---------------------------------------------------------------- why-blocked: skip sets, combos, move+reroute
def test_skip_set_of_two_walls_is_rehome_confirmed_and_layer_rule_matters(tmp_path):
    pcb = _walls_board(tmp_path)
    assert blocked.diagnose(_cfg(tmp_path, pcb), "SIG")["status"] == "reachable"     # B.Cu goes under
    rep = blocked.diagnose(_cfg(tmp_path, pcb, layer_rules=SIG_ON_F), "SIG")
    assert rep["status"] == "blocked"
    pair = [c for c in rep["candidates"] if c["action"] == "rehome_pair"]
    assert pair and pair[0]["nets"] == ["W1", "W2"] and pair[0]["rehome_confirmed"], rep["candidates"]
    assert all(r["ok"] for r in pair[0]["rehomes"]) and "reroute-region" in pair[0]["how"]
    assert {b["reason"] for b in rep["blockers"]} <= {"clearance:copper", "clearance:rule", "layer_rule", "keepout"}


def test_two_move_combo_opens_alley_and_applies_with_decision(tmp_path):
    pcb = _combo_board(tmp_path)
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"], band={"passives_mm": 0.5})
    rep = blocked.diagnose(cfg, "SIG", track_w=0.6, steps_mm=(0.25, 0.5))
    assert rep["status"] == "blocked"
    assert not [c for c in rep["candidates"] if c["action"] in ("move_part", "move_reroute")]
    combo = [c for c in rep["candidates"] if c["action"] == "move_parts"]
    assert combo and {m["ref"] for m in combo[0]["moves"]} == {"C1", "C2"} and combo[0]["autonomy"] == "in_band"
    rep["candidates"] = combo + [c for c in rep["candidates"] if c not in combo]
    out = blocked.apply_unblock(cfg, rep, native=False)
    assert out["applied"], out
    b = L.load(pcb)
    assert b.footprints["C1"].y < 109.0 and b.footprints["C2"].y > 109.7
    log = (tmp_path / "docs" / "decisions.md").read_text()
    assert "C1" in log and "C2" in log and "ohmai-decision:" in log


def test_move_with_reroute_of_attached_copper_is_one_confirmed_candidate(tmp_path):
    pcb = _carry_board(tmp_path)
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"], band={"passives_mm": 0.75})
    rep = blocked.diagnose(cfg, "SIG")
    mr = [c for c in rep["candidates"] if c["action"] == "move_reroute"]
    assert mr and mr[0]["reroute_confirmed"] and mr[0]["autonomy"] == "in_band", rep["candidates"]
    assert mr[0]["attached_copper"] and mr[0]["plan"]["add_tracks"]
    rep["candidates"] = mr + [c for c in rep["candidates"] if c not in mr]
    out = blocked.apply_unblock(cfg, rep, native=False)
    assert out["applied"] and out["transaction"]["gate"]["ok"], out
    for net in ("SIG", "N1"):
        assert blocked.diagnose(cfg, net, moves=False)["status"] == "connected"
    assert "re-route N1" in (tmp_path / "docs" / "decisions.md").read_text()


def test_try_move_rejects_courtyard_collision_with_any_part(tmp_path):
    """A designer move set that lands C1 in an inductor's courtyard is rejected, and the report says so."""
    pcb = _carry_board(tmp_path)
    text = F.board([_pad("A", 103, 110), _pad("B", 117, 110),
                    F.two_pad("C1", 110, 110.25, "N1", "N2", rot=90, pitch=0.6, size=(0.5, 0.5)),
                    F.two_pad("L1", 112.5, 110.25, "X1", "X2", pitch=2.0, size=(0.8, 1.6), cy=(-2.0, -1.2, 2.0, 1.2))],
                   tracks=[("WALL", (110, 100), (110, 109.3), "F.Cu"), ("WALL", (110, 111.15), (110, 120), "F.Cu")])
    pcb.write_text(text)
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"], band={"passives_mm": 0.75})
    rep = blocked.diagnose(cfg, "SIG", try_moves=blocked.parse_moves("C1:0.75,0"))
    tm = rep["tried_moves"]
    assert not tm["legal"] and any("courtyard overlaps L1" in w for w in tm["violations"]["C1"])
    assert "rejected" in blocked.format_text(rep) and "L1" in blocked.format_text(rep)
    assert all(not (c.get("ref") == "C1" and (c.get("vector_mm") or [0])[0] > 0) for c in rep["candidates"])
    with pytest.raises(ValueError):
        blocked.parse_moves("C1=0.5")


def test_escalation_never_suggests_a_clearance_change(tmp_path):
    pcb = tmp_path / "strip.kicad_pcb"
    pcb.write_text(F.board([_pad("A", 103, 110), _pad("B", 117, 110), _pad("J1", 110, 110, "OTHER", size=(0.6, 20))]))
    rep = blocked.diagnose(_cfg(tmp_path, pcb, layers=["F.Cu"]), "SIG")
    assert "clearance exception" not in rep["escalate_if_agent_options_fail"]
    assert "never" in rep["escalate_if_agent_options_fail"]


# ---------------------------------------------------------------- reroute-region
def test_reroute_region_dry_run_then_local_apply(tmp_path):
    pcb = _walls_board(tmp_path)
    cfg = _cfg(tmp_path, pcb, layer_rules=SIG_ON_F)
    rep = reroute.reroute_region(cfg, "108,105,112,115", ["SIG", "W1", "W2"])
    per = {p["net"]: p for p in rep["per_net"]}
    assert rep["status"] == "connected" and rep["ripped"]["tracks"] == 2
    assert per["SIG"]["islands_before"] == 2 and all(p["islands_after"] == 1 for p in per.values())
    before = pcb.read_text()
    dry = reroute.commit(cfg, rep, dry_run=True, native=False)
    assert dry["ok"] and not dry["applied"] and pcb.read_text() == before
    assert dry["operations"]["track.delete"] == 2 and "[dry run]" in reroute.format_text(rep, dry)
    res = reroute.commit(cfg, rep, native=False)
    assert res["applied"] and res["gate"]["ok"], res
    for net in ("SIG", "W1", "W2"):
        assert blocked.diagnose(cfg, net, moves=False)["status"] == "connected"


def test_reroute_region_gate_failure_rolls_back(tmp_path, monkeypatch):
    pcb = _walls_board(tmp_path)
    cfg = _cfg(tmp_path, pcb, layer_rules=SIG_ON_F)
    rep = reroute.reroute_region(cfg, "108,105,112,115", ["SIG", "W1", "W2"])
    monkeypatch.setattr(reroute, "gate_for", lambda cfg_, rep_: (lambda cand: ["SIG: 2 islands (forced)"]))
    before = pcb.read_text()
    res = reroute.commit(cfg, rep, native=False)
    assert not res["ok"] and not res["applied"] and pcb.read_text() == before
    assert "gate" in res["error"] or not res["gate"]["ok"]


def test_reroute_region_refuses_unknown_net_and_cli(tmp_path, monkeypatch, capsys):
    (tmp_path / "hardware").mkdir()
    pcb = _walls_board(tmp_path)
    pcb.rename(tmp_path / "hardware" / "t.kicad_pcb")
    (tmp_path / "ohmai.yaml").write_text("hardware: {pcb: hardware/t.kicad_pcb}\n")
    (tmp_path / "hardware" / "layout.yaml").write_text(
        "signal_layers: [F.Cu, B.Cu]\nhandroute: {search_margin: 2.0, layer_rules: "
        "[{name: SIG on F, layers: [B.Cu], nets: '^SIG$', forbid: true}]}\n")
    monkeypatch.chdir(tmp_path)
    before = (tmp_path / "hardware" / "t.kicad_pcb").read_text()
    assert main(["layout", "reroute-region", "--region", "108,105,112,115", "--ripup", "SIG,W1,W2",
                 "--dry-run", "--no-native"]) == 0
    out = capsys.readouterr().out
    assert "SIG: 2 -> 2 -> 1" in out and "[dry run]" in out
    assert (tmp_path / "hardware" / "t.kicad_pcb").read_text() == before
    assert main(["layout", "reroute-region", "--region", "108,105,112,115", "--ripup", "NOPE", "--dry-run"]) == 1
    capsys.readouterr()
    assert main(["layout", "reroute-region", "--region", "108,105,112,115", "--ripup", "SIG,W1,W2", "--json",
                 "--dry-run", "--no-native"]) == 0
    js = json.loads(capsys.readouterr().out)
    assert js["status"] == "connected" and js["result"]["ok"] and isinstance(js["plan"]["add_tracks"], int)


@pytest.mark.skipif(kicad_python() is None, reason="needs kicad-cli and KiCad Python (pcbnew)")
def test_reroute_region_native_transaction(tmp_path):
    pcb = _walls_board(tmp_path)
    pcb.with_suffix(".kicad_pro").write_text(json.dumps(PRO))
    cfg = _cfg(tmp_path, pcb, layer_rules=SIG_ON_F)
    rep = reroute.reroute_region(cfg, "108,105,112,115", ["SIG", "W1", "W2"])
    res = reroute.commit(cfg, rep)
    assert res["applied"] and res["apply_changes"]["gate"]["ok"], res
    assert blocked.diagnose(cfg, "SIG", moves=False)["status"] == "connected"


@pytest.mark.skipif(kicad_python() is None, reason="needs kicad-cli and KiCad Python (pcbnew)")
def test_apply_changes_refuses_new_courtyard_overlap(tmp_path):
    pcb = tmp_path / "cy.kicad_pcb"
    pcb.write_text(F.board([F.two_pad("C1", 105, 110, "N1", "N2"), F.two_pad("C2", 107.5, 110, "N3", "N4")]))
    pcb.with_suffix(".kicad_pro").write_text(json.dumps(PRO))
    cfg = _cfg(tmp_path, pcb)
    plan = {"moves": [{"ref": "C1", "to": [106.0, 110.0]}], "drop": [], "add_tracks": [], "add_vias": []}
    res = reroute.apply_plan(cfg, plan, dry_run=True)
    assert not res["ok"], res
    assert "courtyards_overlap" in (res["apply_changes"]["aggregate_regressions"] or {}), res
    ok = reroute.apply_plan(cfg, {**plan, "moves": [{"ref": "C1", "to": [104.5, 110.0]}]}, dry_run=True)
    assert ok["ok"], ok


# ---------------------------------------------------------------- reservations, escape-plan, placement check
def test_reservations_auto_drop_for_routed_pins(tmp_path):
    pcb = tmp_path / "r.kicad_pcb"
    pcb.write_text(F.board([_pad("U9", 105, 110), _pad("U8", 108, 110, "X")],
                           tracks=[("SIG", (105, 110), (103, 110), "F.Cu")]))
    cfg = _cfg(tmp_path, pcb)
    cfg["escape_plan"] = {**E.DEFAULTS}
    side = E.reservations_path(cfg)
    side.parent.mkdir(parents=True)
    rows = [{"ref": "U9", "pin": "1", "net": "SIG", "kind": "via", "layer": "F.Cu", "stub": [[105, 110], [105, 111]],
             "width": 0.15, "via": [105, 111], "via_d": 0.45, "drill": 0.2},
            {"ref": "U8", "pin": "1", "net": "X", "kind": "via", "layer": "F.Cu", "stub": [[108, 110], [108, 111]],
             "width": 0.15, "via": [108, 111], "via_d": 0.45, "drill": 0.2}]
    side.write_text(json.dumps({"schema_version": 1, "reservations": rows}))
    active = E.active_reservations(cfg, L.load(pcb))
    assert [r["ref"] for r in active] == ["U8"]
    assert E.pin_routed(L.load(pcb), "U9", "1") and not E.pin_routed(L.load(pcb), "U8", "1")


def test_escape_plan_locked_copper_is_existing_locked_even_unrouted(tmp_path):
    base = {n: f"/S{n}" for n in range(17, 25)}
    base.update({1: "/A1", 2: "/A2", 9: "GND", 33: "GND"})
    u1 = F.qfn("U1", 110, 110, base, per_side=8, pitch=0.4, pad_w=0.2, pad_l=0.6, centre=1.95, ep=2.6, cy=2.6)
    far = F.strip("J1", 102, 102, [f"/S{n}" for n in range(17, 25)] + ["/A1", "/A2"])
    pcb = tmp_path / "lk.kicad_pcb"
    pcb.write_text(F.board([u1, far]))
    pin = next(p for p in L.load(pcb).footprints["U1"].pads if p.num == "17")
    text = F.board([u1, far], tracks=[("/S17", (pin.x, pin.y), (pin.x + 3, pin.y), "F.Cu")])
    pcb.write_text(text.replace("(layer \"F.Cu\")\n\t\t(net", "(layer \"F.Cu\")\n\t\t(locked yes)\n\t\t(net"))
    board = L.load(pcb)
    assert board.segments[0].locked
    cfg = _cfg(tmp_path, pcb)
    cfg["escape_plan"] = {**E.DEFAULTS, "pour_nets": ["^GND$"]}
    rows = {r["pin"]: r for r in E.plan(cfg, "U1", E.without_routing(board, cfg))["pins"]}
    assert rows["17"]["kind"] == "existing_locked"
    pcb.write_text(text)
    board = L.load(pcb)
    rows = {r["pin"]: r for r in E.plan(cfg, "U1", E.without_routing(board, cfg))["pins"]}
    assert rows["17"]["kind"] != "existing_locked"
    cfg["escape_plan"]["keep_nets"] = ["^/S17$"]
    rows = {r["pin"]: r for r in E.plan(cfg, "U1", E.without_routing(board, cfg))["pins"]}
    assert rows["17"]["kind"] == "existing_locked"
    cfg["escape_room"] = {"parts": [{"ref": "U1", "skip_nets": ["^/S18$"]}]}
    rows = {r["pin"]: r for r in E.plan(cfg, "U1", board)["pins"]}
    assert rows["18"]["kind"] == "skipped"


def test_placement_keepout_with_relative_box_uses_rot_box(tmp_path):
    from ohmai.checks import placement as CP

    pcb = tmp_path / "k.kicad_pcb"
    pcb.write_text(F.board([F.two_pad("L1", 110, 110, "A", "B", rot=90)],
                           tracks=[("SIG", (100.5, 100.5), (101, 101), "F.Cu")]))
    status, msg = CP._check_keepout(L.load(pcb), {"name": "under L1", "ref": "L1", "box": [-1, -0.5, 1, 0.5],
                                                  "layers": ["F.Cu"]})
    assert status in ("PASS", "FAIL") and "under L1" in msg
    assert L.rot_box((-1, -0.5, 1, 0.5), 110, 110, 90) == pytest.approx((109.5, 109.0, 110.5, 111.0))


# ---------------------------------------------------------------- field fixes: budget, pour labels, pair rules, band note
def test_default_inner_cost_prefers_outer_layers(tmp_path):
    (tmp_path / "hardware").mkdir()
    proj = Project(tmp_path, {"hardware": {"pcb": "hardware/t.kicad_pcb"}})
    assert lcfg.load(proj)["handroute"]["inner"]["cost"] == 3.0
    pcb = tmp_path / "four.kicad_pcb"
    pcb.write_text(F.board([_pad("A", 103, 110)], inner=2))
    costs = LY.layer_costs({"handroute": {}}, ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
    assert costs[0] == costs[3] == 1.0 and costs[1] == costs[2] == 3.0


def test_reroute_region_time_budget_returns_timeout(tmp_path):
    pcb = _walls_board(tmp_path)
    cfg = _cfg(tmp_path, pcb, layer_rules=SIG_ON_F)
    cfg["reroute"] = {"margin": 2.0, "rounds": 3, "fanout_stub": 1.5, "time_budget": 60.0,
                      "max_expand": 1, "search_expand": 1}
    before = pcb.read_text()
    rep = reroute.reroute_region(cfg, "108,105,112,115", ["SIG", "W1", "W2"])
    assert rep["status"] == "timeout" and rep.get("timeout") and rep["budget"]["hit"]
    res = reroute.commit(cfg, rep, native=False)
    assert not res["ok"] and not res["applied"] and pcb.read_text() == before
    text = reroute.format_text(rep, res)
    assert "timeout" in text and "budget:" in text


def test_pour_is_labelled_separately_from_a_track(tmp_path):
    """A filled pour across the alley is reported as a pour, not as 'track on F.Cu'."""
    fps = [_pad("A", 103, 110), _pad("B", 117, 110)]
    pcb = tmp_path / "pour.kicad_pcb"
    pcb.write_text(F.board(fps, zones=[("PWR", "F.Cu", (109.0, 100.0, 111.0, 120.0))]))
    rep = blocked.diagnose(_cfg(tmp_path, pcb, layers=["F.Cu"]), "SIG", moves=False, quick=True)
    assert rep["status"] == "blocked"
    assert any("pour" in b.get("categories", []) for b in rep["blockers"])
    text = blocked.format_text(rep)
    assert "pour" in text
    blocked_s = " ".join((rep.get("frontier") or {}).get(s, {}).get("blocked", "") for s in ("from", "to"))
    assert "pour" in blocked_s
    assert "track on" not in blocked_s


def test_pair_footprint_rule_does_not_apply_to_foreign_copper(tmp_path):
    """A both-in-footprint rule (U1 vs U1) must not inflate clearance to a foreign pad or track."""
    from ohmai.layout import obstacles as O
    from ohmai.layout import steps as S
    from ohmai.layout.grid import Grid

    rules = {"classes": {"Default": {"clearance": 0.1, "width": 0.15, "via_d": 0.45, "via_h": 0.2, "name": "Default"}},
             "patterns": [], "pad_clearances": {}, "pad_clearances_pair": {"U1": 0.2},
             "hole_hole": 0.25}
    # One-sided / no refs: default 0.1. Pair + both U1: 0.2. Pair + U1 and C1: still 0.1.
    assert S._footprint_clearance(rules, "U1") == 0.0
    assert S._footprint_clearance(rules, "U1", "U1", pair_ok=True) == 0.2
    assert S._footprint_clearance(rules, "U1", "C1", pair_ok=True) == 0.0
    assert S._pad_clearance(rules, "SIG", type("P", (), {"ref": "U1", "net": "ACP"})()) == 0.1
    u1 = F.qfn("U1", 110, 110, {1: "ACP", 2: "ACN", 9: "GND", 33: "GND"}, per_side=8, pitch=0.4,
               pad_w=0.2, pad_l=0.6, centre=1.95, ep=2.6, cy=2.6)
    pcb = tmp_path / "fp.kicad_pcb"
    pcb.write_text(F.board([u1, _pad("A", 103, 110), _pad("B", 117, 110)]))
    board = L.load(pcb)
    g = Grid.around((100, 100, 120, 120), 0.05)
    obs = O.build(board, "SIG", ["F.Cu"], rules, g, board.edge_box, 0.15, 0.45, 0.2)
    u1_pads = [o for o in obs if o.kind == "pad" and o.ref == "U1"]
    assert u1_pads and all(abs(o.clearance - 0.1) < 1e-9 for o in u1_pads)
    assert all(o.clearance_rule is None or "footprint" not in (o.clearance_rule or "") for o in u1_pads)


def test_band_off_note_and_moves_still_listed(tmp_path):
    pcb = tmp_path / "door.kicad_pcb"
    c1 = F.two_pad("C1", 110, 110.25, "N1", "N2", rot=90, pitch=0.6, size=(0.5, 0.5))
    pcb.write_text(F.board([_pad("A", 103, 110), _pad("B", 117, 110), c1],
                           tracks=[("WALL", (110, 100), (110, 109.3), "F.Cu"),
                                   ("WALL", (110, 111.15), (110, 120), "F.Cu")]))
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"])   # band off (default)
    rep = blocked.diagnose(cfg, "SIG")
    assert rep["autonomous_moves"]["passives_mm"] == 0.0
    assert "autonomous_moves is off" in (rep.get("autonomy_note") or "")
    moves = [c for c in rep["candidates"] if c["action"] in ("move_part", "move_parts", "move_reroute")]
    assert moves and all(c["autonomy"] == "owner_question" for c in moves)
    text = blocked.format_text(rep)
    assert "autonomous_moves is off" in text
    confirmed = [c for c in rep["candidates"] if c.get("astar_confirmed")]
    pending = [c for c in rep["candidates"] if not c.get("astar_confirmed")]
    if confirmed:
        assert "A* routed and confirmed" in text
    if pending:
        assert "not A*-confirmed" in text


def test_layer_lengths_reported_on_reroute(tmp_path):
    pcb = _walls_board(tmp_path)
    cfg = _cfg(tmp_path, pcb, layer_rules=SIG_ON_F)
    rep = reroute.reroute_region(cfg, "108,105,112,115", ["SIG", "W1", "W2"])
    assert rep["layer_mm"] and isinstance(rep["layer_mm"], dict)
    assert all(p.get("layer_mm") is not None for p in rep["per_net"])
    assert "F.Cu" in reroute.format_text(rep)
