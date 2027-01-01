# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""0.3.2 patch: bom-lock off-board BOM parts and hierarchy cache, fab layer set, jlcparts hash, KiCad setup hint."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ohmai import kicad
from ohmai import toolchain as tc
from ohmai.netlist import load_xml
from ohmai.project import find_project
from ohmai.release import copper_layers, fab_layers

needs_kicad = pytest.mark.skipif(not kicad.kicad_cli() or not kicad.version(), reason="needs a working kicad-cli")

XML = '''<?xml version="1.0" encoding="UTF-8"?>
<export version="E">
  <components>
    <comp ref="R1">
      <value>1k</value>
      <footprint>Resistor_SMD:R_0603_1608Metric</footprint>
      <fields><field name="MPN">FICT-R-1K</field></fields>
      <libsource lib="Device" part="R"/>
      <sheetpath names="/" tstamps="/"/>
    </comp>
    <comp ref="F1">
      <value>2A</value>
      <footprint>Fuse:Fuseholder</footprint>
      <fields><field name="MPN">FICT-F-2A</field></fields>
      <libsource lib="Device" part="Fuse"/>
      <property name="exclude_from_board"/>
      <sheetpath names="/power/" tstamps="/1/"/>
    </comp>
    <comp ref="MH1">
      <value>MountingHole</value>
      <libsource lib="Mechanical" part="MountingHole"/>
      <property name="exclude_from_bom"/>
    </comp>
  </components>
</export>
'''


def test_xml_netlist_keeps_off_board_bom_parts(tmp_path):
    f = tmp_path / "netlist.xml"
    f.write_text(XML, encoding="utf-8")
    nl = load_xml(f)
    assert set(nl.comps) == {"R1", "F1", "MH1"}
    assert "exclude_from_board" in nl.comps["F1"]["flags"]
    assert "exclude_from_bom" not in nl.comps["F1"]["flags"]
    assert nl.comps["F1"]["fields"]["MPN"] == "FICT-F-2A"
    assert nl.comps["F1"]["sheet"] == "/power/"
    assert "exclude_from_bom" in nl.comps["MH1"]["flags"]


def _golden_project(tmp_path) -> Path:
    from ohmai import golden

    g = golden.load_goldens(["ldo-led"])[0]
    return golden.build(g, tmp_path).root


def _set_flags(sch: Path, ref: str, **flags: str) -> None:
    text = sch.read_text(encoding="utf-8")
    i = text.index(f'(property "Reference" "{ref}"')
    start = text.rindex("(symbol", 0, i)
    seg = text[start:i]
    for k, v in flags.items():
        old = f"({k} yes)" if v == "no" else f"({k} no)"
        assert old in seg, (ref, k)
        seg = seg.replace(old, f"({k} {v})", 1)
    sch.write_text(text[:start] + seg + text[i:], encoding="utf-8")


@needs_kicad
def test_bom_lock_counts_off_board_parts_that_are_in_the_bom(tmp_path, monkeypatch, capsys):
    d = _golden_project(tmp_path)
    monkeypatch.chdir(d)
    proj = find_project(d)
    sheets = sorted(proj.schematic.parent.glob("*.kicad_sch"))
    done = False
    for s in sheets:
        if '(property "Reference" "C1"' in s.read_text(encoding="utf-8"):
            _set_flags(s, "C1", on_board="no")
            done = True
    assert done
    from ohmai.checks import run

    res = run(proj, "bom-lock", {})
    assert not any("C1: in bom.csv" in x for x in res.details), res.details
    # excluded from the BOM as well: C1 is no longer a schematic BOM part
    for s in sheets:
        if '(property "Reference" "C1"' in s.read_text(encoding="utf-8"):
            _set_flags(s, "C1", in_bom="no")
    res = run(proj, "bom-lock", {})
    assert any(x.startswith("C1") and "in bom.csv" in x for x in res.details), res.details


@needs_kicad
def test_bom_lock_sees_subsheet_changes_when_root_is_older(tmp_path, monkeypatch):
    d = _golden_project(tmp_path)
    monkeypatch.chdir(d)
    proj = find_project(d)
    from ohmai.checks import run

    run(proj, "bom-lock", {})
    subs = [s for s in proj.schematic.parent.glob("*.kicad_sch") if s != proj.schematic
            and '(property "Reference" "C1"' in s.read_text(encoding="utf-8")]
    assert subs
    sub = subs[0]
    sub.write_text(sub.read_text(encoding="utf-8").replace('(property "Value" "1u"', '(property "Value" "47u"', 1),
                   encoding="utf-8")
    old = 946684800  # root older than the cached netlists
    os.utime(proj.schematic, (old, old))
    for stamp in ("netlist.net.sheets.sha256", "netlist.xml.sheets.sha256"):
        (proj.out / stamp).unlink(missing_ok=True)
    res = run(proj, "bom-lock", {})
    assert any("C1" in x and "47u" in x for x in res.details), res.details


def test_fab_layers_are_the_fabrication_set(tmp_path):
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text('(kicad_pcb (version 20240108)\n\t(layers\n\t\t(0 "F.Cu" signal)\n\t\t(4 "In1.Cu" power "GND")\n'
                   '\t\t(6 "In2.Cu" power "PWR")\n\t\t(2 "B.Cu" signal)\n\t\t(5 "F.SilkS" user)\n\t)\n)\n',
                   encoding="utf-8")
    assert copper_layers(pcb) == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    assert fab_layers(pcb) == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu", "F.Mask", "B.Mask", "F.Paste", "B.Paste",
                               "F.Silkscreen", "B.Silkscreen", "Edge.Cuts"]
    two = tmp_path / "two.kicad_pcb"
    two.write_text('(kicad_pcb (layers (0 "F.Cu" signal) (2 "B.Cu" signal)))\n', encoding="utf-8")
    assert copper_layers(two) == ["F.Cu", "B.Cu"]


def test_jlcparts_hash_decides_over_the_mtime_label(tmp_path):
    want = {"tier": 1, "version": "db-2026-10-31", "sha256": "abc", "hash_scope": "portable"}
    same = {"version": "db-2026-12-13", "sha256": "abc", "hash_scope": "portable"}
    st, msg = tc.verify_entry("jlcparts", want, same)
    assert st == "PASS" and "content hash matches" in msg
    other = {"version": "db-2026-10-31", "sha256": "def", "hash_scope": "portable"}
    assert tc.verify_entry("jlcparts", want, other)[0] == "WARN"
    newer = {"version": "db-2026-12-13", "sha256": "def", "hash_scope": "portable"}
    assert tc.verify_entry("jlcparts", want, newer)[0] == "WARN"


def test_setup_problem_explains_missing_libraries(tmp_path, monkeypatch):
    fake = tmp_path / "kicad" / "usr" / "bin" / "kicad-cli"
    fake.parent.mkdir(parents=True)
    fake.write_text("#!/bin/sh\necho 'kicad-cli: error while loading shared libraries: libwx_baseu-3.2.so.0: "
                    "cannot open shared object file: No such file or directory' >&2\nexit 127\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("KICAD_CLI", str(fake))
    msg = kicad.setup_problem()
    assert msg and "LD_LIBRARY_PATH=" in msg and "PYTHONPATH=" in msg and "libwx_baseu-3.2.so.0" in msg
    monkeypatch.delenv("KICAD_CLI")
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    msg = kicad.setup_problem()
    assert msg and "KICAD_CLI" in msg and "PATH" in msg


BOARD = '''(kicad_pcb (version 20240108) (generator "test")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (5 "F.SilkS" user) (7 "B.SilkS" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (gr_rect (start 100 100) (end 130 120) (stroke (width 0.1) (type default)) (fill no) (layer "Edge.Cuts"))
  (footprint "test:R" (layer "F.Cu") (at 110 110)
    (property "Reference" "R1" (at 0 -2 0) (layer "F.SilkS"))
    (pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask"))
    (pad "2" thru_hole circle (at 1 0) (size 1.5 1.5) (drill 0.8) (layers "*.Cu" "*.Mask"))
  )
  (footprint "test:H" (layer "F.Cu") (at 120 110)
    (property "Reference" "H1" (at 0 -2 0) (layer "F.SilkS"))
    (pad "" np_thru_hole circle (at 0 0) (size 2 2) (drill 2) (layers "*.Cu" "*.Mask"))
  )
)
'''


@needs_kicad
def test_fab_export_plots_only_fab_layers_and_splits_drills(tmp_path, monkeypatch):
    from ohmai.newproject import create
    from ohmai.release import export_fab

    d = tmp_path / "fab"
    create(d, "fab export test", "fab", git=False)
    proj = find_project(d)
    proj.pcb.write_text(BOARD, encoding="utf-8")
    dest = tmp_path / "out"
    problems = export_fab(proj, dest)
    names = sorted(p.name for p in (dest / "gerbers").iterdir())
    assert not [n for n in names if any(x in n for x in ("Fab", "Courtyard", "Adhesive", "Margin", "User_"))], names
    assert any(n.endswith("-PTH.drl") for n in names), names
    assert any(n.endswith("-NPTH.drl") for n in names), names
    assert not any(n.endswith("fab.drl") for n in names), names
    assert "bom/bom.csv missing" in problems or not problems


def test_upgrade_jlcparts_omits_seen_at_in_anonymous_mode(tmp_path, monkeypatch):
    import yaml

    from ohmai import toolupgrade as tu
    from ohmai.newproject import create

    d = tmp_path / "anon"
    create(d, "anonymous lock test", "anon", git=False)
    monkeypatch.chdir(d)
    cfg = d / "ohmai.yaml"
    db = tmp_path / "cache.sqlite3"
    db.write_bytes(b"jlcparts test database")
    monkeypatch.setenv("OHMAI_JLCPARTS_DB", str(db))
    monkeypatch.setenv("OHMAI_ALLOW_UNPINNED", "1")
    label = tc.detect(find_project(d), "jlcparts")["version"]
    for anonymous in (False, True):
        text = cfg.read_text(encoding="utf-8")
        if "anonymous:" in text:
            import re
            text = re.sub(r"anonymous: \w+", f"anonymous: {str(anonymous).lower()}", text)
        else:
            text = text.rstrip() + f"\nanonymous: {str(anonymous).lower()}\n"
        cfg.write_text(text, encoding="utf-8")
        lock = d / "toolchain.lock.yaml"
        data = {"schema": "ohmai-toolchain-lock/v1", "tools": {}}
        data["tools"].setdefault("jlcparts", {"tier": 1})
        data["tools"]["jlcparts"]["version"] = "db-1999-01-01"
        lock.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        out = tu.upgrade(find_project(d), "jlcparts", label, explain="test", commit=False,
                         runner=lambda env: tu.Suites())
        assert out.ok, out.lines
        entry = yaml.safe_load(lock.read_text(encoding="utf-8"))["tools"]["jlcparts"]
        assert entry["version"] == label
        if anonymous:
            assert "seen_at" not in entry, entry
            assert str(db) not in lock.read_text(encoding="utf-8")
