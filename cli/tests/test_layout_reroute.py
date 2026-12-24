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
PRO = {
    "meta": {"filename": "walls.kicad_pro", "version": 3},
    "board": {"design_settings": {"rules": {"min_through_hole_diameter": 0.2, "min_via_diameter": 0.4,
                                            "min_hole_to_hole": 0.25, "min_clearance": 0.1,
                                            "min_track_width": 0.1}}},
    "net_settings": {
        "meta": {"version": 4},
        "classes": [{
            "name": "Default", "clearance": 0.1, "track_width": 0.2,
            "via_diameter": 0.45, "via_drill": 0.2,
            "bus_width": 12, "diff_pair_gap": 0.25, "diff_pair_via_gap": 0.25,
            "diff_pair_width": 0.2, "line_style": 0, "microvia_diameter": 0.3,
            "microvia_drill": 0.1, "pcb_color": "rgba(0, 0, 0, 0.000)",
            "priority": 2147483647, "schematic_color": "rgba(0, 0, 0, 0.000)", "wire_width": 6,
        }],
    },
}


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


def test_plane_layers_are_hard_forbidden_for_signal_routing(tmp_path):
    """A plane layer (GND=In1.Cu) must not carry signal copper, even when the outer layers are blocked."""
    fps = [_pad("A", 104, 110, "SIG", size=(0.4, 0.4)), _pad("B", 116, 110, "SIG", size=(0.4, 0.4))]
    # Solid F and B walls; the only hop would have been In1.
    tracks = [("WALL", (110, 100), (110, 120), "F.Cu"), ("WALL", (110, 100), (110, 120), "B.Cu")]
    pcb = tmp_path / "plane.kicad_pcb"
    pcb.write_text(F.board(fps, tracks=tracks, inner=1))
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu", "In1.Cu", "B.Cu"])
    cfg["_signal_layers_explicit"] = False
    cfg["planes"] = {"GND": "In1.Cu"}
    assert "In1.Cu" not in LY.routing_layers(cfg, net="SIG")
    assert "In1.Cu" in LY.routing_layers(cfg, net="GND")
    # Obstacles block the whole plane layer for a signal even if the layer list still names it.
    from ohmai.layout import rehome as R
    with R.budget_scope(8, 2_000_000, 400_000):
        res = R.connect(cfg, L.load(pcb), "SIG", max_paths=4)
    layers = {t["layer"] for t in res["tracks"]}
    assert "In1.Cu" not in layers, (res, layers)
    assert not res["ok"] or "In1.Cu" not in layers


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
    # Refused by the local rotated-courtyard pre-check, or by the native DRC courtyard count.
    assert ("courtyard overlap" in str(res["apply_changes"].get("error") or "")
            or "courtyards_overlap" in (res["apply_changes"]["aggregate_regressions"] or {})), res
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


# ---------------------------------------------------------------- field misses: seed, order, prune, via-stack / rip-fanout
def test_is_power_net_is_conservative_on_analog_rails(tmp_path):
    pcb = tmp_path / "p.kicad_pcb"
    pcb.write_text(F.board([_pad("A", 103, 110, "SIG")], zones=[("V_BATT", "In2.Cu", (100, 100, 120, 120))]))
    cfg = _cfg(tmp_path, pcb)
    b = L.load(pcb)
    assert reroute.is_protected_net(cfg, b, "VCC")
    assert reroute.is_protected_net(cfg, b, "GND")
    assert reroute.is_protected_net(cfg, b, "VBUS_20V")
    assert reroute.is_protected_net(cfg, b, "V_BATT")          # pour / zone
    assert not reroute.is_protected_net(cfg, b, "VDDA")         # analog rail: not by name alone
    assert not reroute.is_protected_net(cfg, b, "VCCA")
    assert not reroute.is_protected_net(cfg, b, "ILIM")
    assert not reroute.is_protected_net(cfg, b, "ACP")
    cfg = {**cfg, "reroute": {"power_nets": ["^VDDA$"]}}
    assert reroute.is_protected_net(cfg, b, "VDDA")


def test_protected_net_covers_class_loops_locked_and_switching_names(tmp_path):
    """SW/HIDRV/LODRV/REGN and critical / hot-loop / locked / listed nets are protected; --rip-fanout skips them."""
    u1 = F.qfn("U1", 110, 110, nets={1: "SIG", 5: "VCC", 8: "REGN", 9: "SW1_NODE",
                                     11: "Net-(U1-HIDRV1)", 12: "Net-(U1-LODRV1)", 13: "VDDA", 17: "GND"},
               per_side=4)
    fps = [u1, _pad("C19", 104, 110, "REGN", cy=SMALL_CY), _pad("T", 116, 110, "TGT", cy=SMALL_CY)]
    tracks = [("LOCKNET", (104, 106), (116, 106), "F.Cu"),
              ("SIG", (108.55, 109.25), (107.2, 109.25), "F.Cu"),
              ("VCC", (109.25, 111.45), (109.25, 112.8), "F.Cu"),
              ("SW1_NODE", (109.25, 107.0), (109.25, 106.2), "F.Cu")]
    vias = [(107.2, 109.25, "SIG"), (109.25, 112.8, "VCC"), (109.25, 106.2, "SW1_NODE")]
    pcb = tmp_path / "prot.kicad_pcb"
    raw = F.board(fps, vias=vias, tracks=tracks)
    needle = "(segment\n\t\t(start 104 106)\n\t\t(end 116 106)"
    locked = "(segment\n\t\t(locked yes)\n\t\t(start 104 106)\n\t\t(end 116 106)"
    assert needle in raw, repr(raw[raw.find("104 106")-80:raw.find("104 106")+80] if "104 106" in raw else raw[-500:])
    pcb.write_text(raw.replace(needle, locked, 1))
    b = L.load(pcb)
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu", "B.Cu"])
    cfg["rules_resolved"] = {**cfg["rules_resolved"],
                             "patterns": [(r"^SW1_NODE$", "SW_NODE"), (r"^VCC$", "Default")]}
    cfg["critical_loops"] = [{"name": "REGN_C19-U1", "from": "C19.1", "to": "U1.8"}]
    cfg["escape_room"] = {"parts": [{"ref": "U1", "skip_nets": ["^VDDA$"]}],
                          "inductors": [{"ref": "L1", "nets": ["SW1_NODE"]}]}
    cfg["reroute"] = {"via_stack": 0, "protected_nets": ["^SPECIAL$"],
                      "protected_names": [r"(^|[^A-Za-z])(SW[0-9]*_NODE|HIDRV[0-9]*|LODRV[0-9]*|REGN)([^A-Za-z]|$)"]}
    assert reroute.protected_reason(cfg, b, "SW1_NODE") in {"switching_name", "hot_loop", "netclass:SW_NODE"}
    assert reroute.is_protected_net(cfg, b, "Net-(U1-HIDRV1)")
    assert reroute.is_protected_net(cfg, b, "Net-(U1-LODRV1)")
    assert reroute.protected_reason(cfg, b, "REGN") in {"switching_name", "critical_loop"}
    assert reroute.protected_reason(cfg, b, "VDDA") == "hot_loop"
    assert reroute.protected_reason(cfg, b, "LOCKNET") == "locked_copper"
    assert reroute.protected_reason(cfg, b, "SPECIAL") == "protected_nets"
    assert reroute.protected_reason(cfg, b, "VCC")
    assert not reroute.is_protected_net(cfg, b, "SIG")
    assert not reroute.is_protected_net(cfg, b, "TGT")
    off = reroute.reroute_region(cfg, "106,106,114,114", ["TGT"], rip_fanout=True, rip_fanout_power=True,
                                 moves=False, via_stack=0)
    ripped_nets = {i["net"] for i in off["ripped"]["items"]}
    for n in ("SW1_NODE", "VCC", "REGN", "VDDA", "Net-(U1-HIDRV1)", "Net-(U1-LODRV1)"):
        assert n not in ripped_nets and n not in set(off["nets"]), (n, ripped_nets, off["nets"], off["ripped"]["kept"])
    assert any("protected fanout" in x and "SW1_NODE" in x for x in off["ripped"]["kept"])
    on = reroute.reroute_region(cfg, "106,106,114,114", ["TGT", "SW1_NODE"], rip_fanout=False,
                                moves=False, via_stack=0)
    assert "SW1_NODE" in on["nets"]
    assert any(w["net"] == "SW1_NODE" for w in on["protected_warnings"])
    assert "protected net SW1_NODE" in reroute.format_text(on)


def test_reroute_region_seeds_unescaped_requested_pins(tmp_path):
    """A requested net whose IC pin the joint escape plan left unescaped still gets a fallback seed."""
    # Two left-side pins share one via alley; the joint solve can escape only one of them.
    u1 = F.qfn("U1", 110, 110, nets={1: "CELL", 2: "SRN", 17: "GND"}, per_side=4)
    fps = [u1, _pad("Ca", 100.8, 110, "CELL", cy=SMALL_CY), _pad("Sa", 100.8, 110.5, "SRN", cy=SMALL_CY)]
    # A vertical wall just west of the two pins, with a single 0.6 mm gap at pin 1's height, so pin 2 packs out.
    tracks = [("WALL", (107.4, 100), (107.4, 109.7), "F.Cu"), ("WALL", (107.4, 110.3), (107.4, 120), "F.Cu")]
    pcb = tmp_path / "seed.kicad_pcb"
    pcb.write_text(F.board(fps, tracks=tracks, edge=(99, 99, 121, 121)))
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu", "B.Cu"])
    cfg["escape_plan"] = {"refs": ["U1"]}
    cfg["reroute"] = {"via_stack": 0, "time_budget": 20, "max_expand": 2_000_000}
    rep = reroute.reroute_region(cfg, "106,107,114,113", ["CELL", "SRN"], moves=False, via_stack=0)
    seeded = rep["reservations"]["seeded"]
    nets = {r["net"] for r in seeded}
    pins = {(r["net"], str(r["pin"])) for r in seeded}
    assert "CELL" in nets and "SRN" in nets, (seeded, rep.get("reservations"), rep.get("escape_before"))
    assert ("CELL", "1") in pins, (seeded, rep.get("escape_before"))
    # The pin the plan could not escape must still be present, marked fallback.
    unesc = (rep.get("escape_before") or {}).get("U1") or []
    if unesc:
        assert any(r.get("fallback") and str(r["pin"]) in {str(p) for p in unesc} for r in seeded), seeded


def test_reroute_region_restores_previously_whole_net_first(tmp_path):
    """A one-track corridor: ripping a previously-whole net and a split target must restore the whole net first."""
    fps = [_pad("Wa", 104, 110, "WHOLE", size=(0.4, 0.4)), _pad("Wb", 116, 110, "WHOLE", size=(0.4, 0.4)),
           _pad("Ta", 104, 111, "TGT", size=(0.4, 0.4)), _pad("Tb", 116, 111, "TGT", size=(0.4, 0.4))]
    # Gap 0.6 mm at x=110 fits one track but not two, so routing TGT first would regress WHOLE.
    tracks = [("WHOLE", (104, 110), (116, 110), "F.Cu"),
              ("FENCE", (110, 100), (110, 109.7), "F.Cu"),
              ("FENCE", (110, 110.3), (110, 120), "F.Cu")]
    pcb = tmp_path / "order.kicad_pcb"
    pcb.write_text(F.board(fps, tracks=tracks))
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"])
    cfg["reroute"] = {"via_stack": 0, "time_budget": 15}
    rep = reroute.reroute_region(cfg, "108,108,112,112", ["TGT", "WHOLE"], moves=False, via_stack=0)
    by = {p["net"]: p for p in rep["per_net"]}
    assert by["WHOLE"]["islands_before"] <= 1
    assert by["WHOLE"]["islands_after"] <= 1, (by, rep["status"], reroute.format_text(rep))
    assert "WHOLE" not in rep["regressions"]
    text = reroute.format_text(rep)
    assert "WHOLE" in text



def test_previously_whole_net_is_restored_from_original_copper_when_astar_fails(tmp_path):
    """If A* cannot rediscover a previously-whole net, its original copper is put back.

    The plan must not regress that net; a target that then cannot fit is reported as cannot_fit.
    """
    fps = [_pad("Wa", 104, 110, "WHOLE", size=(0.4, 0.4)), _pad("Wb", 116, 110, "WHOLE", size=(0.4, 0.4)),
           _pad("Ta", 104, 111, "TGT", size=(0.4, 0.4)), _pad("Tb", 116, 111, "TGT", size=(0.4, 0.4))]
    tracks = [("WHOLE", (104, 110), (116, 110), "F.Cu"),
              ("FENCE", (110, 100), (110, 109.7), "F.Cu"),
              ("FENCE", (110, 110.3), (110, 120), "F.Cu")]
    pcb = tmp_path / "restore.kicad_pcb"
    pcb.write_text(F.board(fps, tracks=tracks))
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"])
    # Tiny expansion cap: A* cannot rediscover WHOLE, so the original track must be re-inserted.
    cfg["reroute"] = {"via_stack": 0, "time_budget": 5, "max_expand": 2, "search_expand": 1}
    rep = reroute.reroute_region(cfg, "108,108,112,112", ["TGT", "WHOLE"], moves=False, via_stack=0)
    by = {p["net"]: p for p in rep["per_net"]}
    assert by["WHOLE"]["islands_before"] <= 1
    assert by["WHOLE"]["islands_after"] <= 1, (by, reroute.format_text(rep))
    assert "WHOLE" not in rep["regressions"]
    text = reroute.format_text(rep)
    assert "cannot fit" in text or by["TGT"]["islands_after"] > 1 or "cannot_fit" in rep
    assert rep["status"] != "regression"


def test_reroute_region_does_not_prune_seed_of_split_net_and_reports_why(tmp_path):
    """Seeds of a still-split net stay; only unused seeds of a connected net are pruned, with a reason and round."""
    # SIG can connect (two pads, clear path above the wall). BLOCK is walled off and stays split, but its IC pin
    # still gets a seed that must not be pruned.
    u1 = F.qfn("U1", 110, 118, nets={8: "BLOCK"}, per_side=4)   # pin 8 is bottom side
    fps = [u1,
           _pad("Ba", 110, 102, "BLOCK", cy=SMALL_CY),
           _pad("Sa", 104, 110, "SIG"), _pad("Sb", 116, 110, "SIG")]
    tracks = [("SIG", (104, 110), (116, 110), "F.Cu"),
              ("WALL", (100, 108.5), (120, 108.5), "F.Cu", 0.4)]   # isolates BLOCK's far pad from U1
    pcb = tmp_path / "prune.kicad_pcb"
    pcb.write_text(F.board(fps, tracks=tracks, edge=(99, 99, 121, 121)))
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"])
    cfg["escape_plan"] = {"refs": ["U1"]}
    cfg["reroute"] = {"via_stack": 0, "time_budget": 20}
    rep = reroute.reroute_region(cfg, "100,100,120,120", ["SIG", "BLOCK"], moves=False, via_stack=0)
    by = {p["net"]: p for p in rep["per_net"]}
    text = reroute.format_text(rep)
    assert "seeds pruned:" in text and ("seeds kept:" in text or "round" in text)
    # BLOCK stays split: its seed is not in seeds_pruned.
    if by["BLOCK"]["islands_after"] > 1:
        assert all(e.get("net") != "BLOCK" for e in (rep.get("seeds_pruned") or []) if isinstance(e, dict)), (
            rep.get("seeds_pruned"), rep.get("seed_events"))
        kept = [e for e in (rep.get("seed_events") or [])
                if e.get("net") == "BLOCK" and e.get("reason") == "kept_net_still_split"]
        assert kept and kept[0]["round"] >= 1 and "islands_with" in kept[0], rep.get("seed_events")
        assert "kept_net_still_split" in text
    # SIG reconnects: an unused seed, if any, is labelled.
    if by["SIG"]["islands_after"] <= 1:
        unused = [e for e in (rep.get("seeds_pruned") or [])
                  if isinstance(e, dict) and e.get("reason") == "unused_after_connected_route"]
        if unused:
            assert unused[0]["round"] >= 1


def test_rip_fanout_skips_power_nets_unless_flagged(tmp_path):
    """--rip-fanout never rips a protected net; --rip-fanout-power does not override that."""
    u1 = F.qfn("U1", 110, 110, nets={1: "SIG", 5: "VCC", 9: "TGT"}, per_side=4)
    sig_via, vcc_via = (107.2, 109.25), (109.25, 112.8)
    vias = [(*sig_via, "SIG"), (*vcc_via, "VCC")]
    tracks = [("SIG", (108.55, 109.25), sig_via, "F.Cu"),
              ("VCC", (109.25, 111.45), vcc_via, "F.Cu")]
    fps = [u1, _pad("T", 116, 110, "TGT", cy=SMALL_CY)]
    pcb = tmp_path / "fanout.kicad_pcb"
    pcb.write_text(F.board(fps, vias=vias, tracks=tracks))
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu", "B.Cu"])
    cfg["reroute"] = {"via_stack": 0, "time_budget": 15}
    for power_flag in (False, True):
        off = reroute.reroute_region(cfg, "106,106,114,114", ["TGT"], rip_fanout=True,
                                     rip_fanout_power=power_flag, moves=False, via_stack=0)
        assert "VCC" not in set(off["nets"])
        assert ("via", "VCC") not in {(i["kind"], i["net"]) for i in off["ripped"]["items"]}
        assert any("protected fanout VCC" in x or "VCC" in x for x in off["ripped"]["kept"])


def test_via_stack_rehomes_foreign_via_to_open_target(tmp_path):
    """A foreign via in the only alley is moved jointly so the still-split target can cross."""
    fps = [_pad("Ta", 104, 110, "TGT", size=(0.4, 0.4)), _pad("Tb", 116, 110, "TGT", size=(0.4, 0.4)),
           _pad("Aa", 109, 104, "ACP", size=(0.4, 0.4)), _pad("Ab", 109, 116, "ACP", size=(0.4, 0.4))]
    # ACP's trunk stays at x=109 (west of the wall). A short stub parks a via in the 0.8 mm alley at (110, 110).
    vias = [(110, 110, "ACP")]
    # Trunk is split at the alley and only joined through the via, so ripping the via opens y=110 at x=109 too.
    tracks = [("ACP", (109, 104), (109, 109.2), "F.Cu"), ("ACP", (109, 110.8), (109, 116), "F.Cu"),
              ("ACP", (109, 109.2), (110, 110), "F.Cu"), ("ACP", (109, 110.8), (110, 110), "F.Cu"),
              ("FENCE", (110, 100), (110, 109.6), "F.Cu"),
              ("FENCE", (110, 110.4), (110, 120), "F.Cu")]
    pcb = tmp_path / "stack.kicad_pcb"
    pcb.write_text(F.board(fps, vias=vias, tracks=tracks))
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"], search_margin=8.0)
    cfg["reroute"] = {"via_stack": 3, "time_budget": 20}
    # Without the stack the target has nothing to rip (no TGT copper) and the ACP via stays; with the stack
    # the via is moved and TGT can cross.
    off = reroute.reroute_region(cfg, "108,108,112,112", ["TGT"], moves=False, via_stack=0)
    by_off = {p["net"]: p for p in off["per_net"]}
    on = reroute.reroute_region(cfg, "108,108,112,112", ["TGT"], moves=False, via_stack=3)
    by_on = {p["net"]: p for p in on["per_net"]}
    assert by_off["TGT"]["islands_after"] > 1
    assert by_on["TGT"]["islands_after"] <= 1, (on.get("via_stack"), reroute.format_text(on))
    vs = on.get("via_stack") or {}
    kept = vs.get("kept") if isinstance(vs, dict) else vs
    assert kept and kept[0]["moved_vias"][0]["net"] == "ACP", vs
    assert vs.get("candidates") and vs.get("reason") == "kept"
    assert "ACP" in reroute.format_text(on)
    # Nothing is committed in these dry plans; status may be connected/improved.
    assert on["status"] in ("connected", "improved")


def test_via_stack_report_is_present_when_empty(tmp_path):
    """via-stack always reports candidates/reason, even when it does not run or finds nothing."""
    pcb = _walls_board(tmp_path)
    cfg = _cfg(tmp_path, pcb, layer_rules=SIG_ON_F)
    off = reroute.reroute_region(cfg, "108,105,112,115", ["SIG", "W1", "W2"], moves=False, via_stack=0)
    vs = off["via_stack"]
    assert vs["reason"] == "via_stack_disabled" and vs["candidates"] == [] and vs["kept"] == []
    assert "via-stack:" in reroute.format_text(off)


def test_via_stack_sees_already_ripped_nontarget_vias(tmp_path):
    """A via ripped with a companion net (not the target) is a via-stack candidate, not 'foreign'."""
    fps = [_pad("Ta", 104, 110, "TGT", size=(0.4, 0.4)), _pad("Tb", 116, 110, "TGT", size=(0.4, 0.4)),
           _pad("Aa", 109, 104, "ACP", size=(0.4, 0.4)), _pad("Ab", 109, 116, "ACP", size=(0.4, 0.4))]
    vias = [(110, 110, "ACP")]
    tracks = [("ACP", (109, 104), (109, 109.2), "F.Cu"), ("ACP", (109, 110.8), (109, 116), "F.Cu"),
              ("ACP", (109, 109.2), (110, 110), "F.Cu"), ("ACP", (109, 110.8), (110, 110), "F.Cu"),
              ("FENCE", (110, 100), (110, 109.6), "F.Cu"),
              ("FENCE", (110, 110.4), (110, 120), "F.Cu")]
    pcb = tmp_path / "stack2.kicad_pcb"
    pcb.write_text(F.board(fps, vias=vias, tracks=tracks))
    board = L.load(pcb)
    box = (108.0, 108.0, 112.0, 112.0)
    # Pretend ACP's via was already ripped (fanout) and TGT is the only requested net.
    acp_via = next(v for v in board.vias if v.net == "ACP")
    ripped = __import__("ohmai.layout.rehome", fromlist=["edited"]).edited(board, drop=[acp_via])
    cands = reroute._stack_candidates(ripped, [acp_via], box, ["TGT"], ["TGT", "ACP"], lambda n: False)
    assert any(c["net"] == "ACP" and c["source"] == "ripped" for c in cands), cands


# ---------------------------------------------------------------- final copper set (vias vs every layer)
def _legacy_plane_board(tmp_path):
    """SIG must drop to B.Cu (F is forbidden between the pads); a foreign LEG net has wide legacy copper on the
    declared plane layer In1 right where the cheapest via would go."""
    fps = [_pad("A", 104, 110, "SIG", size=(0.4, 0.4)), _pad("B", 116, 110, "SIG", size=(0.4, 0.4)),
           _pad("La", 102, 106, "LEG", size=(0.4, 0.4)), _pad("Lb", 102, 114, "LEG", size=(0.4, 0.4))]
    # 2.5 mm wide legacy In1 bands under both pads: every via site beside a pad is on LEG copper.
    tracks = [("LEG", (103.85, 104), (103.85, 116), "In1.Cu", 2.5), ("LEG", (116.15, 104), (116.15, 116), "In1.Cu", 2.5)]
    pcb = tmp_path / "legacy.kicad_pcb"
    pcb.write_text(F.board(fps, tracks=tracks, inner=1))
    return pcb


def test_copper_conflicts_flags_a_through_via_on_legacy_plane_layer_copper(tmp_path):
    pcb = _legacy_plane_board(tmp_path)
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu", "In1.Cu", "B.Cu"])
    cfg["planes"] = {"GND": "In1.Cu"}
    from ohmai.layout import rehome as R
    v = {"net": "SIG", "x": 104.6, "y": 110.0, "size": 0.45, "drill": 0.2}
    b = R.edited(L.load(pcb), add_vias=[v])
    conf = reroute.copper_conflicts(cfg, b, [], [v])
    assert conf and conf[0]["other_net"] == "LEG" and conf[0]["other_layer"] == "In1.Cu", conf
    clear = {"net": "SIG", "x": 108.0, "y": 110.0, "size": 0.45, "drill": 0.2}
    assert reroute.copper_conflicts(cfg, R.edited(L.load(pcb), add_vias=[clear]), [], [clear]) == []


def test_router_never_places_a_via_on_legacy_signal_copper_of_a_plane_layer(tmp_path):
    pcb = _legacy_plane_board(tmp_path)
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu", "In1.Cu", "B.Cu"],
               layer_rules=[{"name": "SIG off F mid", "layers": ["F.Cu"], "box": [105.2, 100, 114.8, 120],
                             "nets": "^SIG$", "forbid": True}])
    cfg["_signal_layers_explicit"] = False
    cfg["planes"] = {"GND": "In1.Cu"}
    from ohmai.layout import rehome as R
    with R.budget_scope(10, 3_000_000, 600_000):
        res = R.connect(cfg, L.load(pcb), "SIG", max_paths=4)
    assert res["vias"], res
    b = R.edited(L.load(pcb), add_tracks=res["tracks"], add_vias=res["vias"])
    assert reroute.copper_conflicts(cfg, b, res["tracks"], res["vias"]) == []
    assert "In1.Cu" not in {t["layer"] for t in res["tracks"]}


def test_clamp_reserves_restored_whole_net_before_target_vias(tmp_path):
    """W (previously whole) is restored from its original copper; T's planned via sat on that copper. The clamp
    must reserve W first and re-route T on the restored board, never keep a via that collides with W."""
    fps = [_pad("Wa", 110, 104, "W", size=(0.4, 0.4)), _pad("Wb", 110, 116, "W", size=(0.4, 0.4)),
           _pad("Ta", 104, 110, "T", size=(0.4, 0.4)), _pad("Tb", 116, 110, "T", size=(0.4, 0.4))]
    pcb = tmp_path / "clamp.kicad_pcb"
    pcb.write_text(F.board(fps, tracks=[("W", (110, 104), (110, 116), "F.Cu")]))
    cfg = _cfg(tmp_path, pcb)
    from ohmai.layout import rehome as R
    board = L.load(pcb)
    objs = [s for s in board.segments if s.net == "W"]
    ripped = R.edited(board, drop=objs)
    t_bad = [{"net": "T", "layer": "F.Cu", "x0": 104, "y0": 110, "x1": 110, "y1": 110, "width": 0.2},
             {"net": "T", "layer": "B.Cu", "x0": 110, "y0": 110, "x1": 116, "y1": 110, "width": 0.2}]
    v_bad = [{"net": "T", "x": 110, "y": 110, "size": 0.45, "drill": 0.2}]
    added = {"W": {"tracks": [], "vias": [], "islands_after": 2, "seeded": False},
             "T": {"tracks": t_bad, "vias": v_bad, "islands_after": 1, "seeded": False}}
    with R.budget_scope(10, 3_000_000, 600_000):
        tb, out, cannot = reroute._clamp_whole_nets(cfg, ripped, ripped, added, {"W": 1, "T": 2}, ["W", "T"],
                                                    objs, lambda n: None)
    assert out["W"]["islands_after"] == 1 and out["W"].get("restored_original")
    assert reroute.copper_conflicts(cfg, tb, out["T"]["tracks"], out["T"]["vias"]) == []
    assert all((v["x"], v["y"]) != (110, 110) for v in out["T"]["vias"])
    assert out["T"]["islands_after"] == 1 and "T" not in cannot, out["T"]


# ---------------------------------------------------------------- change-list refs at emit time
def test_change_list_refs_are_validated_and_moved_via_refs_reconciled(tmp_path):
    """A via the via-stack moved (fresh copper) and then moved again must cancel its own add, not become a
    via.delete of copper that never reached the board; a ref matching nothing is refused at emit time."""
    pcb = _walls_board(tmp_path)
    cfg = _cfg(tmp_path, pcb)
    board = L.load(pcb)
    index = reroute.copper_index(pcb)
    real = next(s for s in board.segments if s.net == "W1")
    moved = {"net": "W1", "x": 109.5, "y": 110.0, "size": 0.45, "drill": 0.2}
    plan = {"moves": [], "drop": [R_describe(real),
                                  {"kind": "via", "net": "W1", "at": [109.5, 110.0], "size": 0.45, "drill": 0.2},
                                  {"kind": "via", "net": "W1", "at": [109.9, 111.0], "size": 0.45, "drill": 0.2}],
            "add_tracks": [], "add_vias": [moved, {"net": "W1", "x": 109.7, "y": 110.4, "size": 0.45, "drill": 0.2}]}
    errs = reroute.validate_refs(board, index, plan)
    assert len(errs) == 2 and all("stale reference" in e for e in errs), errs
    res = reroute.apply_plan(cfg, plan, dry_run=True, native=False)
    assert not res["ok"] and "stale reference" in res["error"] and "change_list" not in res, res
    fixed, stale = reroute.reconcile_plan(index, plan)
    assert [d["at"] for d in stale] == [[109.9, 111.0]]
    assert moved not in fixed["add_vias"] and len(fixed["add_vias"]) == 1
    assert reroute.validate_refs(board, index, fixed) == []
    ops = reroute.operations(board, index, fixed)
    assert [o["op"] for o in ops] == ["track.delete", "via.add"]
    bad_move = {**fixed, "moves": [{"ref": "NOPE", "to": [110, 110]}]}
    assert any("NOPE" in e for e in reroute.validate_refs(board, index, bad_move))


def R_describe(o):
    from ohmai.layout import rehome as R
    return R.describe_obj(o)


def test_plan_is_the_exact_board_to_final_difference(tmp_path):
    """Stage 1 moves a W1 via (fresh copper), stage 2 moves that fresh via again and carries stage-1 tracks;
    a W2 track is ripped and restored to its original geometry. The plan holds only the real board drop, the
    final copper, no ref to the stage-1 via, and nothing for the restored W2 track."""
    pcb = _walls_board(tmp_path)
    from ohmai.layout import rehome as R
    board = L.load(pcb)
    index = reroute.copper_index(pcb)
    w1 = next(s for s in board.segments if s.net == "W1")
    w2 = next(s for s in board.segments if s.net == "W2")
    v1 = {"net": "W1", "x": 108.6, "y": 110.0, "size": 0.45, "drill": 0.2}
    t1 = {"net": "W1", "layer": "B.Cu", "x0": 109, "y0": 106, "x1": 109, "y1": 114, "width": 0.2}
    s1 = R.edited(board, drop=[w1, w2], add_vias=[v1], add_tracks=[t1])
    fresh_v1 = next(v for v in s1.vias if v.net == "W1")
    v2 = {"net": "W1", "x": 108.2, "y": 112.0, "size": 0.45, "drill": 0.2}
    w2_back = {"net": "W2", "layer": w2.layer, "x0": w2.x0, "y0": w2.y0, "x1": w2.x1, "y1": w2.y1, "width": w2.width}
    final = R.edited(s1, drop=[fresh_v1], add_vias=[v2], add_tracks=[w2_back])
    plan = reroute.plan_from_boards(board, final)
    assert [d["net"] for d in plan["drop"]] == ["W1"] and plan["drop"][0]["kind"] == "track"
    assert plan["add_vias"] == [{**v2, "x": 108.2, "y": 112.0}]
    assert [t["layer"] for t in plan["add_tracks"]] == ["B.Cu"]
    assert reroute.validate_refs(board, index, plan) == []
    assert [o["op"] for o in reroute.operations(board, index, plan)] == ["track.delete", "track.add", "via.add"]


def test_reroute_region_reports_restored_when_replan_fails_and_original_copper_returns(tmp_path, monkeypatch, capsys):
    """Ripped copper that A* cannot replace is put back: that is status `restored` (failure, exit 1, no change
    list), never `connected` / `nothing to change`."""
    fps = [_pad("Wa", 104, 110, "WHOLE", size=(0.4, 0.4)), _pad("Wb", 116, 110, "WHOLE", size=(0.4, 0.4))]
    pcb = tmp_path / "restored.kicad_pcb"
    pcb.write_text(F.board(fps, tracks=[("WHOLE", (104, 110), (116, 110), "F.Cu")]))
    cfg = _cfg(tmp_path, pcb, layers=["F.Cu"])
    cfg["reroute"] = {"via_stack": 0, "time_budget": 5, "max_expand": 2, "search_expand": 1}
    rep = reroute.reroute_region(cfg, "108,108,112,112", ["WHOLE"], moves=False, via_stack=0)
    assert rep["status"] == "restored" and rep["failed"] and rep["restored_original"]
    assert rep["ripped"]["tracks"] == 1 and rep["plan"]["add_tracks"] == [] and rep["plan"]["drop"] == []
    text = reroute.format_text(rep)
    assert "FAILED" in text and "status: restored" in text
    before = pcb.read_text()
    res = reroute.commit(cfg, rep, native=False)
    assert not res["ok"] and not res["applied"] and res["status"] == "restored" and pcb.read_text() == before

    # CLI: exit code 1 and a distinct status in the JSON
    (tmp_path / "hardware").mkdir()
    pcb2 = tmp_path / "hardware" / "t.kicad_pcb"
    pcb2.write_text(before)
    (tmp_path / "ohmai.yaml").write_text("hardware: {pcb: hardware/t.kicad_pcb}\n")
    (tmp_path / "hardware" / "layout.yaml").write_text(
        "signal_layers: [F.Cu]\nreroute: {via_stack: 0, time_budget: 5, max_expand: 2, search_expand: 1}\n"
        "handroute: {search_margin: 2.0}\n")
    monkeypatch.chdir(tmp_path)
    assert main(["layout", "reroute-region", "--region", "108,108,112,112", "--ripup", "WHOLE", "--no-moves",
                 "--no-native", "--json"]) == 1
    js = json.loads(capsys.readouterr().out)
    assert js["status"] == "restored" and js["failed"] is True and js["ok"] is False and js["result"] is None
    assert pcb2.read_text() == before
    assert main(["layout", "reroute-region", "--region", "108,108,112,112", "--ripup", "WHOLE", "--no-moves",
                 "--no-native"]) == 1
    cap = capsys.readouterr()
    assert "status: restored" in cap.out and "FAILED (restored)" in cap.err
