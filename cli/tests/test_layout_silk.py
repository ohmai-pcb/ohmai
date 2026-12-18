# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""`ohmai layout silk`: main components keep silk refs, passives go to the fab layer, labels nudge within a bound."""
from __future__ import annotations

import pytest
import yaml

from ohmai import sexp
from ohmai.cli import main
from ohmai.layout import placement as pl
from ohmai.layout import silk
from ohmai.project import find_project


def fp(lib_fp, ref, x, y, ref_at=(0, -2), layer="F.SilkS", hide=False, pad=(0, 0, 1, 1), fab_ref=False, rot=0,
       cy=1.5, front=True):
    side = "F" if front else "B"
    hid = "\n\t\t\t(hide yes)" if hide else ""
    fab = (f'\t\t(fp_text user "${{REFERENCE}}" (at 0 0 0) (layer "{side}.Fab")'
           f' (effects (font (size 0.5 0.5) (thickness 0.08))))\n' if fab_ref else "")
    return (f'\t(footprint "{lib_fp}"\n\t\t(layer "{side}.Cu")\n\t\t(at {x} {y} {rot})\n'
            f'\t\t(property "Reference" "{ref}"\n\t\t\t(at {ref_at[0]} {ref_at[1]} 0)\n\t\t\t(layer "{layer}"){hid}\n'
            f'\t\t\t(effects\n\t\t\t\t(font\n\t\t\t\t\t(size 1 1)\n\t\t\t\t\t(thickness 0.15)\n\t\t\t\t)\n\t\t\t)\n\t\t)\n'
            f'{fab}'
            f'\t\t(fp_rect (start -{cy} -{cy}) (end {cy} {cy}) (layer "{side}.CrtYd") (width 0.05))\n'
            f'\t\t(pad "1" smd rect (at {pad[0]} {pad[1]}) (size {pad[2]} {pad[3]}) (layers "{side}.Cu"))\n\t)\n')


def board(*fps, edge=(0, 0, 60, 40)):
    e = f'\t(gr_rect (start {edge[0]} {edge[1]}) (end {edge[2]} {edge[3]}) (layer "Edge.Cuts") (width 0.1))\n'
    return '(kicad_pcb (version 20240108) (generator "t")\n' + e + "".join(fps) + ")\n"


def run_silk(text, cfg=None, tmp_path=None, write=True):
    tree = sexp.parse(text)
    b_path = tmp_path / "b.kicad_pcb"
    b_path.write_text(text)
    brd = pl.load(b_path)
    plan = silk.plan_and_apply(tree, brd, cfg, write=write)
    return plan, tree


def ref_node(tree, ref):
    for f in sexp.find(tree, "footprint"):
        for p in sexp.find(f, "property"):
            if p[1] == "Reference" and p[2] == ref:
                return f, p
    raise KeyError(ref)


def layer_of(tree, ref):
    return sexp.first(ref_node(tree, ref)[1], "layer")[1]


def hidden(tree, ref):
    return silk._is_hidden(ref_node(tree, ref)[1])


def test_is_main_classification():
    cfg = silk.config(None)
    m = silk.is_main
    for ref, lib in [("U1", "Package_QFN:QFN-32"), ("J1", "Connector_USB:X"), ("L1", "Inductor_SMD:L_1210"),
                     ("Q1", "Package_TO_SOT_SMD:TO-252"), ("F1", "Fuse:Fuse_1206"), ("SW1", "Button_Switch_SMD:SW"),
                     ("LED1", "LED_SMD:LED_0603"), ("D3", "LED_SMD:LED_0603_1608Metric"),
                     ("JP1", "Connector_PinHeader_2.54mm:PinHeader_1x02"), ("FH1A", "OhmAI:Fuse_Clip")]:
        assert m(ref, lib, cfg), ref
    for ref, lib in [("R1", "Resistor_SMD:R_0603"), ("C_BULK1", "Capacitor_SMD:CP_Elec"), ("D1", "Diode_SMD:D_SOD-323"),
                     ("TVS1", "Diode_SMD:D_SMB"), ("MH1", "MountingHole:MH"), ("TP1", "TestPoint:TP"),
                     ("Q10", "Package_TO_SOT_SMD:SOT-23"), ("Y1", "Crystal:X"), ("FB1", "Inductor_SMD:L_0603")]:
        # an inductor-library ferrite bead keeps no silk by prefix FB, but the lib rule makes it main: the
        # project lists it in hide_refs; here only the prefix/lib/small rules are checked
        if ref == "FB1":
            assert m(ref, lib, cfg)
            assert not m(ref, lib, silk.config({"hide_refs": ["FB1"]}))
            continue
        assert not m(ref, lib, cfg), ref


def test_config_overrides_and_errors():
    c = silk.config({"main_prefixes": ["U"], "main_refs": ["TP1"], "nudge": {"max_distance": 1.0}})
    assert silk.is_main("TP1", "TestPoint:TP", c) and not silk.is_main("J1", "X:Y", c)
    assert c["nudge"]["max_distance"] == 1.0 and c["nudge"]["step"] == 0.25
    with pytest.raises(ValueError, match="unknown key"):
        silk.config({"nope": 1})
    with pytest.raises(ValueError, match="nudge: unknown"):
        silk.config({"nudge": {"nope": 1}})
    with pytest.raises(ValueError, match="on_fail"):
        silk.config({"nudge": {"on_fail": "x"}})


def test_passives_go_to_fab_main_stay_on_silk(tmp_path):
    text = board(fp("Resistor_SMD:R_0603", "R1", 10, 10, ref_at=(0, -1.5)),
                 fp("Resistor_SMD:R_0603", "R2", 20, 10, fab_ref=True),
                 fp("Package_SO:SOIC-8", "U1", 30, 20, ref_at=(0, -3), cy=2),
                 fp("Capacitor_SMD:C_0603", "C1", 40, 10, layer="F.Fab"))
    plan, tree = run_silk(text, None, tmp_path)
    assert layer_of(tree, "R1") == "F.Fab" and not hidden(tree, "R1")      # no ${REFERENCE} on Fab: show it there
    assert layer_of(tree, "R2") == "F.Fab" and hidden(tree, "R2")          # Fab already has ${REFERENCE}: hide
    assert layer_of(tree, "U1") == "F.SilkS" and not hidden(tree, "U1")
    assert sorted(plan.demoted) == ["R1", "R2"] and plan.main == ["U1"]    # C1 was already on Fab
    out = silk.sexp.dumps(tree)
    assert '(layer "F.Fab")' in out


def test_back_side_uses_back_layers(tmp_path):
    text = board(fp("Resistor_SMD:R_0603", "R1", 10, 10, layer="B.SilkS", front=False),
                 fp("Package_SO:SOIC-8", "U1", 30, 20, ref_at=(0, -3), layer="B.SilkS", hide=True, front=False))
    _, tree = run_silk(text, None, tmp_path)
    assert layer_of(tree, "R1") == "B.Fab" and layer_of(tree, "U1") == "B.SilkS" and not hidden(tree, "U1")


def test_hidden_main_label_is_shown_in_place_when_free(tmp_path):
    text = board(fp("Package_SO:SOIC-8", "U1", 30, 20, ref_at=(0, -3), hide=True, cy=2))
    plan, tree = run_silk(text, None, tmp_path)
    assert not hidden(tree, "U1")
    assert [a.action for a in plan.actions] == ["to_silk"]
    assert sexp.first(ref_node(tree, "U1")[1], "at")[2] == "-3" or float(sexp.first(ref_node(tree, "U1")[1], "at")[2]) == -3


def test_label_over_pad_is_nudged_within_bound(tmp_path):
    # label sits right on the part's own pad (at 0,0 over a 1x1 pad)
    text = board(fp("Package_SO:SOIC-8", "U1", 30, 20, ref_at=(0, 0), cy=2, pad=(0, 0, 1.5, 1.5)))
    plan, tree = run_silk(text, {"nudge": {"max_distance": 2.0}}, tmp_path)
    a = plan.actions[0]
    assert a.action == "nudge" and a.dist is not None and a.dist <= 2.0
    assert layer_of(tree, "U1") == "F.SilkS"
    # new label box is clear of the pad and no further than the bound from the parent box
    b_path = tmp_path / "after.kicad_pcb"
    b_path.write_text(silk.sexp.dumps(tree))
    brd = pl.load(b_path)
    lb = silk.read_labels(tree, brd)[0]
    box = silk.label_box(lb, lb.x, lb.y, 0.9)
    assert not silk._hit(box, brd.footprints["U1"].pads[0].box)
    assert silk._gap(box, silk.parent_box(brd.footprints["U1"])) <= 2.0 + 1e-6


def test_max_distance_bound_is_respected_and_failure_goes_to_fab(tmp_path):
    # a wall of pads around U1 leaves no spot within 0.5 mm: the label must not wander further
    pads = "".join(f'\t(footprint "Resistor_SMD:R_0603"\n\t\t(layer "F.Cu")\n\t\t(at {x} {y} 0)\n'
                   f'\t\t(property "Reference" "R{i}" (at 0 0 0) (layer "F.Fab")(hide yes))\n'
                   f'\t\t(pad "1" smd rect (at 0 0) (size 1.6 1.6) (layers "F.Cu"))\n\t)\n'
                   for i, (x, y) in enumerate((x, y) for x in range(26, 35) for y in range(15, 26)
                                              if not (29 <= x <= 31 and 19 <= y <= 21)))
    u = fp("Package_SO:SOIC-8", "U1", 30, 20, ref_at=(0, 0), cy=1.0, pad=(0, 0, 1.5, 1.5))
    text = board(u, pads)
    plan, tree = run_silk(text, {"nudge": {"max_distance": 0.5}}, tmp_path)
    assert plan.problems and plan.problems[0].ref == "U1" and plan.problems[0].action == "fab"
    assert layer_of(tree, "U1") == "F.Fab" and "0.5" in plan.problems[0].reason
    plan2, tree2 = run_silk(text, {"nudge": {"max_distance": 0.5, "on_fail": "hide"}}, tmp_path)
    assert plan2.problems[0].action == "hide" and hidden(tree2, "U1")
    plan3, tree3 = run_silk(text, {"nudge": {"max_distance": 0.5, "on_fail": "keep"}}, tmp_path)
    assert plan3.problems[0].action == "kept_in_conflict" and layer_of(tree3, "U1") == "F.SilkS"
    # a larger bound finds a spot outside the wall
    plan4, _ = run_silk(text, {"nudge": {"max_distance": 6.0}}, tmp_path)
    assert not plan4.problems and plan4.actions[-1].action in ("nudge", "keep") or any(
        a.ref == "U1" and a.action == "nudge" for a in plan4.actions)


def test_far_free_label_is_pulled_back(tmp_path):
    text = board(fp("Package_SO:SOIC-8", "U1", 30, 20, ref_at=(0, -12), cy=2))   # wandered 10 mm away
    plan, tree = run_silk(text, {"nudge": {"max_distance": 1.0}}, tmp_path)
    assert plan.actions[0].action == "nudge" and plan.actions[0].dist <= 1.0
    plan, _ = run_silk(text, {"nudge": {"max_distance": 1.0, "pull_back": False}}, tmp_path)
    assert plan.actions[0].action == "keep"


def test_rotated_footprint_writes_local_coordinates(tmp_path):
    text = board(fp("Package_SO:SOIC-8", "U1", 30, 20, ref_at=(0, 0), cy=2, pad=(0, 0, 1.5, 1.5), rot=90))
    plan, tree = run_silk(text, None, tmp_path)
    assert plan.actions[0].action == "nudge"
    b = tmp_path / "r.kicad_pcb"
    b.write_text(silk.sexp.dumps(tree))
    brd = pl.load(b)
    lb = silk.read_labels(tree, brd)[0]
    assert abs(lb.x - 30 - plan.actions[0].dx) < 1e-3 and abs(lb.y - 20 - plan.actions[0].dy) < 1e-3


def test_disabled_is_a_no_op(tmp_path):
    text = board(fp("Resistor_SMD:R_0603", "R1", 10, 10))
    plan, tree = run_silk(text, {"enabled": False}, tmp_path)
    assert plan.actions == [] and layer_of(tree, "R1") == "F.SilkS"


def test_cli_dry_run_staged_apply_and_backup(tmp_path, monkeypatch):
    d = tmp_path / "p"
    assert main(["new", str(d), "--idea", "x", "--no-git"]) == 0
    monkeypatch.chdir(d)
    p = find_project(d)
    p.pcb.write_text(board(fp("Resistor_SMD:R_0603", "R1", 10, 10),
                           fp("Package_SO:SOIC-8", "U1", 30, 20, ref_at=(0, 0), cy=2, pad=(0, 0, 1.5, 1.5))))
    (p.pcb.parent / "layout.yaml").write_text(yaml.safe_dump({"silk": {"nudge": {"max_distance": 3.0}}}))
    before = p.pcb.read_text()
    assert main(["layout", "silk", "--json"]) == 0
    assert p.pcb.read_text() == before                           # dry run
    staged = d / "out" / "layout" / "staged.kicad_pcb"
    assert main(["layout", "silk", "--staged"]) == 0
    assert staged.is_file() and p.pcb.read_text() == before
    assert main(["layout", "silk", "--apply"]) == 0
    assert p.pcb.read_text() != before
    baks = list(p.pcb.parent.glob(p.pcb.name + ".*.bak"))
    assert len(baks) == 1 and baks[0].read_text() == before
    # idempotent: a second run changes nothing it already settled
    after = p.pcb.read_text()
    assert main(["layout", "silk", "--apply"]) == 0
    assert silk.sexp.dumps(sexp.parse(p.pcb.read_text())) == silk.sexp.dumps(sexp.parse(after))


def test_cli_bad_config_exits_2(tmp_path, monkeypatch, capsys):
    d = tmp_path / "p"
    assert main(["new", str(d), "--idea", "x", "--no-git"]) == 0
    monkeypatch.chdir(d)
    p = find_project(d)
    p.pcb.write_text(board(fp("Resistor_SMD:R_0603", "R1", 10, 10)))
    (p.pcb.parent / "layout.yaml").write_text(yaml.safe_dump({"silk": {"bogus": 1}}))
    assert main(["layout", "silk"]) == 2
    assert "unknown key" in capsys.readouterr().err
