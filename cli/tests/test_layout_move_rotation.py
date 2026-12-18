# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""footprint.move rotation: schema, rotated courtyard pre-check, autonomy band, local writer (FICTIONAL boards)."""
from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from ohmai.layout import changes, reroute
from ohmai.layout import fixture as F
from ohmai.layout import placement as L

SCHEMA = json.loads((Path(changes.__file__).with_name("change-list.schema.json")).read_text())


def _move(**kw):
    op = {"id": "m1", "op": "footprint.move", "ref": "C1", "expect": {"at": [110, 110], "rotation": 0},
          "to": [110, 110]}
    op.update(kw)
    return {"schema_version": 1, "base": {"commit": "abcdef0", "board_file": "b.kicad_pcb", "sha256": "0" * 64},
            "operations": [op]}


def _board(tmp_path, gap_y=111.3):
    # C1 is wide in x (courtyard 1.9 x 1.0); C2 sits 0.3 mm below its courtyard. Turning C1 by 90 deg makes its
    # courtyard 1.0 x 1.9, which now reaches into C2.
    fps = [F.two_pad("C1", 110, 110, "A", "B"), F.two_pad("C2", 110, gap_y, "C", "D")]
    pcb = tmp_path / "rot.kicad_pcb"
    pcb.write_text(F.board(fps))
    return pcb


def test_resolve_rotation_absolute_and_relative():
    assert L.resolve_rotation(0, None) == 0
    assert L.resolve_rotation(90, 45) == 45
    assert L.resolve_rotation(0, "r90") == 90
    assert L.resolve_rotation(180, "r270") == 90
    assert L.resolve_rotation(0, -90) == 270
    with pytest.raises(ValueError):
        L.resolve_rotation(0, "r45")


def test_schema_accepts_optional_rotation():
    v = jsonschema.Draft202012Validator(SCHEMA)
    for rot in (None, 90, -90.0, "r90", "r180", "r270"):
        doc = _move() if rot is None else _move(rotation=rot)
        assert not list(v.iter_errors(doc)), rot
    assert list(v.iter_errors(_move(rotation="r45")))


def test_rotated_courtyard_is_checked_and_turn_counts_toward_band(tmp_path):
    pcb = _board(tmp_path)
    cfg = {"board": str(pcb), "autonomous_moves": {"passives_mm": 0.5, "ics_mm": 0.0}}
    ok_rows, ok_err = changes.move_checks(cfg, pcb, _move()["operations"])
    assert ok_err == [] and ok_rows[0]["displacement_mm"] == 0 and ok_rows[0]["in_band"]
    rows, errs = changes.move_checks(cfg, pcb, _move(rotation="r90")["operations"])
    assert errs and "C2" in errs[0], errs
    r = rows[0]
    assert r["rotation"] == 90 and r["from_rotation"] == 0
    # Courtyard is the rotated box (taller than wide now).
    cy = r["courtyard"]
    assert (cy[3] - cy[1]) > (cy[2] - cy[0])
    # A pure turn moves the pads ~0.68 mm (0.96 mm pitch): outside a 0.5 mm passive band.
    assert r["displacement_mm"] > 0.5 and r["class"] == "passive" and not r["in_band"]
    # Room below: the same turn is clear of courtyards (still out of band).
    (tmp_path / "far").mkdir()
    pcb2 = _board(tmp_path / "far", gap_y=113.0)
    rows2, errs2 = changes.move_checks({**cfg, "board": str(pcb2)}, pcb2, _move(rotation=90)["operations"])
    assert errs2 == [] and not rows2[0]["in_band"]


def test_local_writer_and_change_list_carry_rotation(tmp_path):
    pcb = _board(tmp_path, gap_y=113.0)
    board = L.load(pcb)
    plan = {"moves": [{"ref": "C1", "to": [110.2, 110.0], "rotation": "r90"}], "drop": [], "add_tracks": [],
            "add_vias": []}
    ops = reroute.operations(board, reroute.copper_index(pcb), plan)
    assert ops[0]["rotation"] == "r90" and ops[0]["to"] == [110.2, 110.0]
    assert not list(jsonschema.Draft202012Validator(SCHEMA).iter_errors(
        {**_move(), "operations": ops}))
    out = reroute.write_local(pcb, tmp_path / "staged.kicad_pcb", plan)
    fp = L.load(out).footprints["C1"]
    assert (round(fp.x, 3), round(fp.y, 3), round(fp.rot)) == (110.2, 110.0, 90)
    from ohmai.layout import rehome as R
    moved = R.edited(board, moves=[("C1", 110.2, 110.0, "r90")]).footprints["C1"]
    assert round(moved.rot) == 90 and board.footprints["C1"].rot == 0


@pytest.mark.skipif(__import__("helpers").kicad_python() is None, reason="needs kicad-cli and KiCad Python (pcbnew)")
def test_native_apply_turns_the_footprint(tmp_path):
    pcb = _board(tmp_path, gap_y=113.0)
    pcb.with_suffix(".kicad_pro").write_text(json.dumps({"board": {"design_settings": {"rules": {
        "min_clearance": 0.1, "min_track_width": 0.1, "min_via_diameter": 0.4, "min_through_hole_diameter": 0.2,
        "min_hole_to_hole": 0.25}}}}))
    base = tmp_path / "base.kicad_pcb"
    base.write_bytes(pcb.read_bytes())
    doc = _move(rotation="r90", to=[110.0, 110.0])
    doc["base"].update(board_file=base.name, sha256=changes.digest(base))
    cl = tmp_path / "changes.json"
    cl.write_text(json.dumps(doc))
    cfg = {"board": str(pcb), "work_dir": str(tmp_path / "out"), "rules_resolved": {"clearance": 0.1},
           "autonomous_moves": {"passives_mm": 0.5}}
    res = changes.apply(cfg, cl, dry_run=True)
    assert res["ok"], res
    assert res["moves"][0]["rotation"] == 90 and not res["moves"][0]["in_band"]
    filled = Path(res["guard"]["after_drc"]).with_name("filled.kicad_pcb")
    assert round(L.load(filled).footprints["C1"].rot) == 90
    assert round(L.load(pcb).footprints["C1"].rot) == 0      # dry run: board untouched
