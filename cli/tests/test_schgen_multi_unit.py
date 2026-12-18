# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Multi-unit symbols in `ohmai schematic build`: one component declared once, one placed instance per unit.

The unit tests use a synthetic three-unit library (no KiCad needed); the end-to-end test builds a small
LM393 sheet from the stock KiCad library and runs kicad-cli ERC + netlist export when both are available."""
from __future__ import annotations

import json
import re
import shutil

import pytest
import yaml

from ohmai import kicad, kicadlibs
from ohmai.checks.gencheck import compare_intent, load_intent, wire_problems
from ohmai.checks.readability import analyze
from ohmai.netlist import load
from ohmai.schgen import Lib, Sheet, intent_nets, unit_letter
from ohmai.schgeo import parse_libsym
from ohmai.sexp import find, first, parse

FONT = "(effects (font (size 1.27 1.27)))"


def _pin(kind, x, y, ang, name, num):
    return (f'(pin {kind} line (at {x} {y} {ang}) (length 2.54) (name "{name}" {FONT}) (number "{num}" {FONT}))')


def _tri(n):
    return f'(symbol "DUAL_{n}_1" (polyline (pts (xy -5.08 5.08) (xy 5.08 0) (xy -5.08 -5.08) (xy -5.08 5.08))))'


LIB = f'''(kicad_symbol_lib (version 20241209) (generator "t")
\t(symbol "DUAL"
\t\t(property "Reference" "U" (at 0 7 0) {FONT})
\t\t(property "Value" "DUAL" (at 0 -7 0) {FONT})
\t\t(property "Footprint" "" (at 0 0 0) {FONT})
\t\t(property "Datasheet" "" (at 0 0 0) {FONT})
\t\t(symbol "DUAL_1_1" (polyline (pts (xy -5.08 5.08) (xy 5.08 0) (xy -5.08 -5.08) (xy -5.08 5.08)))
\t\t\t{_pin("input", -7.62, 2.54, 0, "+", "3")} {_pin("input", -7.62, -2.54, 0, "-", "2")}
\t\t\t{_pin("open_collector", 7.62, 0, 180, "~", "1")})
\t\t(symbol "DUAL_2_1" (polyline (pts (xy -5.08 5.08) (xy 5.08 0) (xy -5.08 -5.08) (xy -5.08 5.08)))
\t\t\t{_pin("input", -7.62, 2.54, 0, "+", "5")} {_pin("input", -7.62, -2.54, 0, "-", "6")}
\t\t\t{_pin("open_collector", 7.62, 0, 180, "~", "7")})
\t\t(symbol "DUAL_3_1" (rectangle (start -2.54 5.08) (end 2.54 -5.08))
\t\t\t{_pin("power_in", 0, 7.62, 270, "V+", "8")} {_pin("power_in", 0, -7.62, 90, "V-", "4")})
\t)
\t(symbol "RES"
\t\t(property "Reference" "R" (at 2 0 0) {FONT})
\t\t(property "Value" "RES" (at -2 0 0) {FONT})
\t\t(property "Footprint" "" (at 0 0 0) {FONT})
\t\t(property "Datasheet" "" (at 0 0 0) {FONT})
\t\t(symbol "RES_0_1" (rectangle (start -1.016 -2.54) (end 1.016 2.54)))
\t\t(symbol "RES_1_1" {_pin("passive", 0, 3.81, 270, "~", "1")} {_pin("passive", 0, -3.81, 90, "~", "2")})
\t)
\t(symbol "SHARED"
\t\t(property "Reference" "U" (at 0 7 0) {FONT})
\t\t(property "Value" "SHARED" (at 0 -7 0) {FONT})
\t\t(property "Footprint" "" (at 0 0 0) {FONT})
\t\t(property "Datasheet" "" (at 0 0 0) {FONT})
\t\t(symbol "SHARED_1_1" (rectangle (start -5.08 2.54) (end 5.08 -2.54))
\t\t\t{_pin("input", -7.62, 0, 0, "IN", "1")} {_pin("passive", 7.62, 0, 180, "G", "9")})
\t\t(symbol "SHARED_2_1" (rectangle (start -5.08 2.54) (end 5.08 -2.54))
\t\t\t{_pin("input", -7.62, 0, 0, "IN", "2")} {_pin("passive", 7.62, 0, 180, "G", "9")})
\t)
)
'''

FP = "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"


@pytest.fixture
def lib(tmp_path):
    (tmp_path / "T.kicad_sym").write_text(LIB)
    return Lib(tmp_path)


def _spec(units=None, **part):
    u = {"A": {"nets": {"3": "SENSE", "2": "VREF", "1": "OUT_A"}},
         "B": {"nets": {"5": "VREF", "6": "SENSE", "7": "OUT_B"}},
         "power": {"nets": {"8": "VCC", "4": "GND"}}} if units is None else units
    return {
        "power": {"VCC": "T:RES", "GND": "T:RES"},  # never drawn: the unit tests place no power symbols
        "parts": {"U1": {"lib": "T:DUAL", "value": "DUAL", "fp": FP, "units": u, **part}},
        "place": [{"ref": "U1", "unit": "A", "at": [50.8, 50.8]}, {"ref": "U1", "unit": "B", "at": [50.8, 88.9]},
                  {"ref": "U1", "unit": "power", "at": [101.6, 50.8]}],
    }


def _sheet(lib, spec, ports=("SENSE", "VREF", "OUT_A", "OUT_B", "VCC", "GND")):
    spec = {**spec, "power": {}}
    return Sheet("blk", spec, lib, set(ports), "/root/blk", "proj", [0])


def _build(lib, spec, **kw):
    sh = _sheet(lib, spec, **kw)
    return sh, sh.build("11111111-1111-1111-1111-111111111111", "t", "A4", 2)


def _units(text):
    tree = parse(text)
    out = []
    for s in find(tree, "symbol"):
        if not first(s, "lib_id"):
            continue
        props = {p[1]: p[2] for p in find(s, "property")}
        inst = first(first(first(first(s, "instances"), "project"), "path"), "reference")
        out.append({"ref": props.get("Reference"), "unit": int(first(s, "unit")[1]), "fp": props.get("Footprint"),
                    "value": props.get("Value"), "inst_ref": inst[1],
                    "inst_unit": int(first(first(first(first(s, "instances"), "project"), "path"), "unit")[1]),
                    "pins": sorted(p[1] for p in find(s, "pin")), "uuid": first(s, "uuid")[1]})
    return out


def _fails(spec, lib, match):
    with pytest.raises(SystemExit) as e:
        _sheet(lib, spec)
    assert re.search(match, str(e.value)), str(e.value)


# ---------------------------------------------------------------- library model
def test_libsym_units_pins_and_bodies(lib):
    ls = lib.sym("T:DUAL")
    assert ls.units() == [1, 2, 3]
    assert [p.num for p in ls.pins_of(1)] == ["3", "2", "1"]
    assert sorted(p.num for p in ls.pins_of(3)) == ["4", "8"]
    assert len(ls.pins) == 8 and len(ls.pins_of(None)) == 8
    assert ls.body_of(3)[2] < ls.body_of(1)[2]          # the power rectangle is narrower than the triangle
    v = ls.for_unit(2)
    assert [p.num for p in v.pins] == ["5", "6", "7"] and v.body == ls.body_of(2)
    single = lib.sym("T:RES")
    assert single.units() == [1] and single.for_unit(1) is single and single.pins_of(1) == single.pins


def test_unit_letters():
    assert [unit_letter(n) for n in (1, 2, 26, 27, 28)] == ["A", "B", "Z", "AA", "AB"]


def test_de_morgan_pins_counted_once():
    sym = parse(f'''(symbol "X:G"
        (symbol "G_1_1" {_pin("input", -5, 0, 0, "A", "1")})
        (symbol "G_1_2" {_pin("input", -6, 0, 0, "A", "1")}))''')
    ls = parse_libsym(sym)
    assert [p.x for p in ls.pins_of(1)] == [-5.0]


# ---------------------------------------------------------------- generated sheet
def test_three_instances_share_one_reference(lib):
    sh, text = _build(lib, _spec())
    us = _units(text)
    assert sorted(u["unit"] for u in us) == [1, 2, 3]
    assert {u["ref"] for u in us} == {"U1"} and {u["inst_ref"] for u in us} == {"U1"}
    assert all(u["unit"] == u["inst_unit"] for u in us)
    assert {u["fp"] for u in us} == {FP} and {u["value"] for u in us} == {"DUAL"}
    assert len({u["uuid"] for u in us}) == 3
    by = {u["unit"]: u["pins"] for u in us}
    assert by == {1: ["1", "2", "3"], 2: ["5", "6", "7"], 3: ["4", "8"]}
    assert sh.warnings == []


def test_unit_selector_forms_and_list_syntax(lib):
    spec = _spec()
    by_number = {"1": spec["parts"]["U1"]["units"]["A"], "2": spec["parts"]["U1"]["units"]["B"],
                 "C": spec["parts"]["U1"]["units"]["power"]}
    sh, text = _build(lib, _spec(units=by_number))
    assert sorted(u["unit"] for u in _units(text)) == [1, 2, 3]
    as_list = [{"unit": "a", **spec["parts"]["U1"]["units"]["A"]}, {"unit": 2, **spec["parts"]["U1"]["units"]["B"]},
               {"unit": "power", **spec["parts"]["U1"]["units"]["power"]}]
    sh2, text2 = _build(lib, _spec(units=as_list))
    assert text2 == _build(lib, _spec())[1]


def test_yaml_integer_unit_keys(lib):
    text = "U1:\n  lib: T:DUAL\n  value: DUAL\n  units:\n    1: {nets: {'3': S, '2': V, '1': A}}\n    2: {nets: {'5': V, '6': S, '7': B}}\n    3: {nets: {'8': P, '4': G}}\n"
    parts = yaml.safe_load(text)
    assert all(isinstance(k, int) for k in parts["U1"]["units"])
    spec = _spec()
    spec["parts"] = parts
    assert sorted(u["unit"] for u in _units(_build(lib, spec, ports=("S", "V", "A", "B", "P", "G"))[1])) == [1, 2, 3]


def test_part_level_nets_are_split_over_units(lib):
    nets = {"3": "SENSE", "2": "VREF", "1": "OUT_A", "5": "VREF", "6": "SENSE", "7": "OUT_B", "8": "VCC", "4": "GND"}
    spec = _spec(units={"A": None, "B": {}, "C": None}, nets=nets)
    text = _build(lib, spec)[1]
    assert text == _build(lib, _spec())[1]


def test_intent_nets_merge_units_and_part_level():
    p = _spec()["parts"]["U1"]
    assert intent_nets(p) == {"3": "SENSE", "2": "VREF", "1": "OUT_A", "5": "VREF", "6": "SENSE", "7": "OUT_B",
                              "8": "VCC", "4": "GND"}
    assert intent_nets({"lib": "x", "nets": {"1": "A"}}) == {"1": "A"} and intent_nets({}) == {}
    assert intent_nets({"units": [{"unit": "A", "nets": {"1": "N"}}], "nets": {"2": "M"}}) == {"2": "M", "1": "N"}


def test_pin_addressing_in_place_and_wires(lib):
    spec = _spec()
    spec["parts"]["R1"] = {"lib": "T:RES", "value": "1k", "nets": {"1": "OUT_A", "2": "VCC"}}
    spec["place"].append({"ref": "R1", "to": "U1.1", "at": [7.62, -7.62], "orient": "v"})
    sh, text = _build(lib, spec)
    assert any(w for w in sh.wires)        # the resistor is wired to pin 1 of unit A
    assert sh.resolve_point("U1:B.7")[2] == "U1:2" and sh.resolve_point("U1.8")[2] == "U1:3"


def test_shared_pin_number_needs_explicit_unit(lib):
    spec = {"parts": {"U2": {"lib": "T:SHARED", "value": "S", "units": {
        "A": {"nets": {"1": "X", "9": "GND"}}, "B": {"nets": {"2": "Y", "9": "GND"}}}}},
        "place": [{"ref": "U2", "unit": "A", "at": [50.8, 50.8]}, {"ref": "U2", "unit": "B", "at": [50.8, 88.9]}]}
    sh = _sheet(lib, spec)
    sh.build("11111111-1111-1111-1111-111111111111", "t", "A4", 2)
    with pytest.raises(SystemExit, match=r"U2:<unit>\.9"):
        sh.resolve_point("U2.9")
    assert sh.resolve_point("U2:B.9")[2] == "U2:2" and sh.resolve_point("U2.2")[2] == "U2:2"
    bad = {"parts": {"U2": {"lib": "T:SHARED", "units": {"A": {"nets": {"1": "X", "9": "GND"}},
                                                           "B": {"nets": {"2": "Y", "9": "VCC"}}}}}}
    _fails(bad, lib, "pin 9 is GND on unit A but VCC on unit B")


# ---------------------------------------------------------------- validation
def test_pin_on_the_wrong_unit(lib):
    u = _spec()["parts"]["U1"]["units"]
    u["A"]["nets"]["7"] = "OUT_B"
    _fails(_spec(units=u), lib, r"unit A: pin 7 is not a pin of that unit \(it belongs to unit B\)")
    u = _spec()["parts"]["U1"]["units"]
    u["power"]["nets"]["42"] = "GND"
    _fails(_spec(units=u), lib, r"pin 42 is not a pin of that unit \(T:DUAL has no pin 42\)")


def test_part_level_pin_of_an_undeclared_unit(lib):
    u = _spec()["parts"]["U1"]["units"]
    del u["B"]
    _fails(_spec(units=u, nets={"7": "X"}, missing_units="warn"), lib, "pin 7 is on unit B, which is not declared")


def test_missing_unit_is_an_error_by_default_and_a_warning_on_request(lib):
    u = _spec()["parts"]["U1"]["units"]
    del u["B"]
    _fails(_spec(units=dict(u)), lib, r"unit\(s\) B of T:DUAL not declared")
    spec = _spec(units=dict(u), missing_units="warn")
    spec["place"] = [p for p in spec["place"] if p["unit"] != "B"]
    sh, text = _build(lib, spec)
    assert len(sh.warnings) == 1 and "unit(s) B" in sh.warnings[0]
    assert sorted(x["unit"] for x in _units(text)) == [1, 3]
    _fails(_spec(units=dict(u), missing_units="maybe"), lib, "missing_units must be")


def test_declared_but_unplaced_unit(lib):
    spec = _spec()
    spec["place"] = spec["place"][:2]
    with pytest.raises(SystemExit, match="parts not placed: U1 unit C"):
        _build(lib, spec)


def test_duplicate_unit(lib):
    u = _spec()["parts"]["U1"]["units"]
    u["1"] = {"nets": {"3": "SENSE"}}
    _fails(_spec(units=u), lib, r"unit A declared twice \('A' and '1'\)")
    lst = [{"unit": "A", "nets": {}}, {"unit": "a", "nets": {}}]
    _fails(_spec(units=lst, missing_units="warn"), lib, "unit A declared twice")


def test_unit_placed_twice_or_without_unit(lib):
    spec = _spec()
    spec["place"].append({"ref": "U1", "unit": "A", "at": [10.16, 10.16]})
    with pytest.raises(SystemExit, match="U1 unit A: placed twice"):
        _build(lib, spec)
    spec = _spec()
    del spec["place"][0]["unit"]
    with pytest.raises(SystemExit, match="multi-unit part needs `unit:`"):
        _build(lib, spec)
    spec = _spec()
    spec["place"][0]["unit"] = "D"
    with pytest.raises(SystemExit, match="unit 'D' does not exist"):
        _build(lib, spec)


def test_footprint_and_value_must_agree_across_units(lib):
    u = _spec()["parts"]["U1"]["units"]
    u["B"]["fp"] = "Package_SO:SOIC-8_other"
    _fails(_spec(units=u), lib, r"unit B: fp 'Package_SO:SOIC-8_other' differs from 'Package_SO:SOIC-8_3\.9x4\.9mm_P1\.27mm'")
    u = _spec()["parts"]["U1"]["units"]
    u["B"]["value"] = "OTHER"
    _fails(_spec(units=u), lib, "unit B: value 'OTHER' differs from 'DUAL'")
    # two units that agree with each other (and the part has none) are fine
    spec = _spec()
    del spec["parts"]["U1"]["fp"]
    for k in ("A", "B", "power"):
        spec["parts"]["U1"]["units"][k]["fp"] = FP
    assert {x["fp"] for x in _units(_build(lib, spec)[1])} == {FP}
    spec["parts"]["U1"]["units"]["power"]["fp"] = "X:Y"
    _fails(spec, lib, "unit C: fp 'X:Y' differs")


def test_unknown_unit_key_and_misuse(lib):
    u = _spec()["parts"]["U1"]["units"]
    u["A"]["net"] = {"1": "X"}
    _fails(_spec(units=u), lib, r"unit A: unknown key\(s\) net ")
    spec = {"parts": {"R1": {"lib": "T:RES", "units": {"A": {"nets": {"1": "X"}}}}}}
    _fails(spec, lib, "has a single unit")
    spec = {"parts": {"U1": {"lib": "T:DUAL", "nets": {"1": "X"}}}}
    _fails(spec, lib, r"has 3 units \(A, B, C\); declare them with `units:`")
    sheet = {"parts": {"R1": {"lib": "T:RES", "nets": {"1": "X", "2": "Y"}}},
             "place": [{"ref": "R1", "unit": "A", "at": [10.16, 10.16]}]}
    with pytest.raises(SystemExit, match="only for parts declared with `units:`"):
        _build(lib, sheet)
    _fails({"parts": {"U1": {"lib": "T:DUAL", "units": "A"}}}, lib, "must be a mapping")


def test_power_alias_needs_a_power_only_unit(lib):
    u = {"A": {"nets": {}}, "power": {"nets": {}}}
    _sheet(lib, _spec(units={**u, "B": {"nets": {}}}))                      # C is the only power-only unit
    shared = {"parts": {"U2": {"lib": "T:SHARED", "units": {"power": {}}}}}
    _fails(shared, lib, "0 power-only units")


def test_single_unit_output_unchanged(lib):
    spec = {"parts": {"R1": {"lib": "T:RES", "value": "1k", "fp": "R:0402", "nets": {"1": "N1", "2": "N2"}}},
            "place": [{"ref": "R1", "at": [50.8, 50.8]}]}
    text = _build(lib, spec, ports=("N1", "N2"))[1]
    (u,) = _units(text)
    assert (u["ref"], u["unit"], u["inst_unit"], u["pins"]) == ("R1", 1, 1, ["1", "2"])
    assert '(unit 1) (exclude_from_sim no)' in text and '(reference "R1") (unit 1)' in text


# ---------------------------------------------------------------- checks that read the generated sheet
def test_readability_and_wire_checks_see_only_each_units_own_pins(lib):
    sh, text = _build(lib, _spec())
    assert wire_problems(text, "blk") == []
    fails, _warns = analyze(text, "blk", allow_labels=("*",))
    # every unit is on the grid and nothing is reported against pins of the other units
    assert not [f for f in fails if "grid" in f or "overlap" in f], fails


def test_gen_netlist_intent_reads_unit_nets(tmp_path):
    layout = tmp_path / "hardware" / "gen" / "layout"
    layout.mkdir(parents=True)
    (layout / "_root.yaml").write_text("sheets: [blk]\n")
    (layout / "blk.yaml").write_text(yaml.safe_dump(_spec()))
    from ohmai.project import Project
    proj = Project(root=tmp_path, config={"hardware": {"schematic": "hardware/x.kicad_sch"}})
    intent, _src = load_intent(proj)
    assert intent["U1.3"] == "SENSE" and intent["U1.7"] == "OUT_B" and intent["U1.8"] == "VCC"


# ---------------------------------------------------------------- end to end with kicad-cli
def _stock_ok():
    tag = "9.0.9.1"
    sym, fp = kicadlibs.dirs(tag)
    need = [sym / "Comparator.kicad_sym", sym / "Device.kicad_sym", sym / "power.kicad_sym",
            sym / "Connector_Generic.kicad_sym", fp / "Package_SO.pretty"]
    return all(p.exists() for p in need)


E2E_ROOT = "title: Window comparator\npaper: A4\npower: {GND: 'power:GND', 3V3: 'power:+3V3'}\nsheets: [window]\n"
E2E_SHEET = """\
title: Window comparator
paper: A4
parts:
  U1:
    lib: Comparator:LM393
    value: LM393
    fp: Package_SO:SOIC-8_3.9x4.9mm_P1.27mm
    units:
      A: {nets: {"3": SENSE, "2": VHI, "1": TOO_HIGH}}
      B: {nets: {"5": VLO, "6": SENSE, "7": TOO_LOW}}
      power: {nets: {"8": 3V3, "4": GND}}
  R1: {lib: Device:R, value: 10k, fp: "Resistor_SMD:R_0402_1005Metric", nets: {"1": 3V3, "2": TOO_HIGH}}
  R2: {lib: Device:R, value: 10k, fp: "Resistor_SMD:R_0402_1005Metric", nets: {"1": 3V3, "2": TOO_LOW}}
  R3: {lib: Device:R, value: 22k, fp: "Resistor_SMD:R_0402_1005Metric", nets: {"1": 3V3, "2": VHI}}
  R4: {lib: Device:R, value: 10k, fp: "Resistor_SMD:R_0402_1005Metric", nets: {"1": VHI, "2": VLO}}
  R5: {lib: Device:R, value: 22k, fp: "Resistor_SMD:R_0402_1005Metric", nets: {"1": VLO, "2": GND}}
  J1: {lib: Connector_Generic:Conn_01x02, value: SENSE, fp: "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical",
       nets: {"1": SENSE, "2": GND}}
place:
  - {ref: U1, unit: A, at: [88.9, 50.8]}
  - {ref: U1, unit: B, at: [88.9, 101.6]}
  - {ref: U1, unit: power, at: [139.7, 50.8]}
  - {ref: R1, to: U1.1, at: [7.62, -7.62], orient: v}
  - {ref: R2, to: U1.7, at: [7.62, -7.62], orient: v}
  - {ref: R3, to: U1.2, at: [-10.16, -10.16], orient: v}
  - {ref: R4, to: R3.2, at: [0, 10.16], orient: v}
  - {ref: R5, to: R4.2, at: [0, 10.16], orient: v}
  - {ref: J1, to: U1.3, at: [-25.4, 0], pin: "1", rot: 0}
flags:
  - {net: 3V3, to: R1.1}
  - {net: GND, to: R5.2}
"""


def _project(tmp_path, monkeypatch, sheet=E2E_SHEET):
    from ohmai.cli import main
    from ohmai.project import find_project

    for var in (kicadlibs.SYM_VAR, kicadlibs.FP_VAR, "KICAD9_3DMODEL_DIR"):  # kicadlibs.activate() sets these
        monkeypatch.setenv(var, "")
    d = tmp_path / "demo"
    assert main(["new", str(d), "--idea", "multi-unit", "--no-git"]) == 0
    monkeypatch.chdir(d)
    layout = d / "hardware" / "gen" / "layout"
    layout.mkdir(parents=True, exist_ok=True)
    (layout / "_root.yaml").write_text(E2E_ROOT)
    (layout / "window.yaml").write_text(sheet)
    return find_project(d)


@pytest.mark.skipif(not shutil.which("kicad-cli") or not _stock_ok(), reason="needs kicad-cli and the stock KiCad 9.0.9.1 libraries")
def test_lm393_erc_and_netlist(tmp_path, monkeypatch):
    from ohmai.schgen import build

    p = _project(tmp_path, monkeypatch)
    kicadlibs.activate(p)
    kicadlibs.write_tables(p)
    warns: list[str] = []
    files = build(p, None, warns)
    assert warns == [] and {f.name for f in files} == {"demo.kicad_sch", "window.kicad_sch"}
    text = (p.schematic.parent / "window.kicad_sch").read_text()
    assert sorted(u["unit"] for u in _units(text) if u["ref"] == "U1") == [1, 2, 3]
    assert wire_problems(text, "window") == []

    # ERC: no errors or warnings at all (no 'unit missing', no unpowered power pins, no dangling labels)
    erc = tmp_path / "erc.json"
    r = kicad.run(["sch", "erc", "--format", "json", "--severity-all", "-o", str(erc), str(p.schematic)])
    assert erc.is_file(), r.stderr
    viol = [(v["type"], v["description"], [i["description"] for i in v["items"]])
            for sh in json.loads(erc.read_text())["sheets"] for v in sh["violations"]]
    assert viol == []

    # netlist: exactly one U1 carrying the footprint, all eight pins on the right nets
    net = tmp_path / "n.net"
    assert kicad.run(["sch", "export", "netlist", "--format", "kicadsexpr", "-o", str(net), str(p.schematic)]).returncode == 0
    nl = load(net)
    assert [r for r in nl.comps if r.startswith("U")] == ["U1"]
    assert nl.comps["U1"]["footprint"] == "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm" and nl.comps["U1"]["value"] == "LM393"
    pins = sorted(k for k in nl.where if k.startswith("U1."))
    assert pins == [f"U1.{n}" for n in range(1, 9)]          # all eight pins, once each
    on = lambda a, *rest: all(nl.where[a] == nl.where[b] for b in rest)  # noqa: E731
    assert on("U1.3", "U1.6", "J1.1")                          # SENSE feeds unit A (+) and unit B (-)
    assert on("U1.2", "R3.2", "R4.1") and on("U1.5", "R4.2", "R5.1")
    assert on("U1.1", "R1.2") and on("U1.7", "R2.2")
    assert on("U1.8", "R1.1", "R2.1", "R3.1") and nl.where["U1.8"].split("/")[-1] == "3V3"
    assert on("U1.4", "R5.2", "J1.2") and nl.where["U1.4"].split("/")[-1] == "GND"
    assert len({nl.where[f"U1.{n}"] for n in (1, 2, 3, 5, 7, 8, 4)}) == 7  # and the nets are all distinct
    # the generator's own intent agrees with what KiCad exported
    intent, _ = load_intent(p)
    errs, _w = compare_intent(nl, intent)
    assert errs == []


@pytest.mark.skipif(not shutil.which("kicad-cli") or not _stock_ok(), reason="needs kicad-cli and the stock KiCad 9.0.9.1 libraries")
def test_lm393_unplaced_unit_is_reported_by_erc(tmp_path, monkeypatch):
    """The ERC safety net behind `missing_units: warn`: a unit left out is an ERC 'missing_unit' warning."""
    from ohmai.schgen import build

    sheet = yaml.safe_load(E2E_SHEET)
    del sheet["parts"]["U1"]["units"]["B"]
    sheet["parts"]["U1"]["missing_units"] = "warn"
    del sheet["parts"]["R2"]
    sheet["place"] = [it for it in sheet["place"] if it.get("unit") != "B" and it.get("ref") != "R2"]
    p = _project(tmp_path, monkeypatch, yaml.safe_dump(sheet, sort_keys=False))
    kicadlibs.activate(p)
    kicadlibs.write_tables(p)
    warns: list[str] = []
    build(p, None, warns)
    assert len(warns) == 1 and "unit(s) B" in warns[0]
    erc = tmp_path / "erc.json"
    kicad.run(["sch", "erc", "--format", "json", "--severity-all", "-o", str(erc), str(p.schematic)])
    types = {v["type"] for sh in json.loads(erc.read_text())["sheets"] for v in sh["violations"]}
    assert "missing_unit" in types
