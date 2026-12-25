# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Project-level 3D STEP model fetcher, missing-model detector, and dummy STEP generator.

Fetches only the official KiCad `.step` models referenced by a project's PCB and project-library footprints
into the tracked project library `<KiCad project dir>/lib/OhmAI_Project.3dshapes/` (this is the tool's standard
location, no project setting needed) and points the board and project-library footprints at them through
`${KIPRJMOD}/lib/OhmAI_Project.3dshapes/<file>.step`, so a fresh checkout has every 3D body without the
gitignored `out/3dmodels/` or an installed KiCad 3D library. Only the referenced models are stored, so shared
storage (`$OHMAI_KICAD_LIBS`) does not bloat with the multi-GB `kicad-packages3D` repository. The folder gets a
`README.md` with the CC-BY-SA-4.0 and KiCad libraries exception attribution of the official models. Footprints whose `.step`
model is missing (either no `(model ...)` entry on a BOM component footprint or HTTP 404
upstream in `kicad-packages3D`) are flagged and optionally populated with a parametric
ISO-10303-21 STEP AP214 bounding-box solid derived from the footprint's `F.Fab` / `F.CrtYd`
outline and component height constraint.
"""
from __future__ import annotations

import csv
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import yaml

from .project import Project
from .sexp import find, first, parse

PACKAGES3D_RAW_URL = (
    "https://gitlab.com/kicad/libraries/kicad-packages3D/-/raw/{tag}/{rel_path}"
)
DUMMY_STEP_MARKER = "OHMAI_DUMMY_STEP_BLOCK"

# Official model variables: a model path under one of these is looked up in kicad-packages3D at the pinned tag.
_OFFICIAL_VAR = re.compile(r"^\$[{(](?:KICAD\d*_3DMODEL_DIR|KISYS3DMOD)[})]/")
_ANY_VAR = re.compile(r"\$[{(]([A-Za-z_][A-Za-z0-9_]*)[})]")

# Official model file names that the footprint library references but the pinned kicad-packages3D set does not
# contain, with the name that does exist there (verified against tag 9.0.9.1). `approximate` marks a model of the
# same package family whose exposed-pad or pitch differs a little from the footprint (body size matches), so the
# substitution is reported. Extend per project with `kicad.model_synonyms: {<missing rel path>: <existing rel path>}`
# in ohmai.yaml. Entries are model paths relative to the 3D model dir.
MODEL_SYNONYMS: dict[str, dict[str, Any]] = {
    "Package_SO.3dshapes/VSSOP-10_3x3mm_P0.5mm.step": {
        "to": "Package_SO.3dshapes/MSOP-10_3x3mm_P0.5mm.step", "approximate": False,
        "note": "VSSOP-10 3x3 P0.5 is the JEDEC MO-187 package KiCad names MSOP-10"},
    "Package_DFN_QFN.3dshapes/VQFN-32-1EP_4x4mm_P0.4mm_EP2.8x2.8mm.step": {
        "to": "Package_DFN_QFN.3dshapes/QFN-32-1EP_4x4mm_P0.4mm_EP2.9x2.9mm.step", "approximate": True,
        "note": "same 4x4 mm body and 0.4 mm pitch; exposed pad 2.9 instead of 2.8 mm (hidden under the body)"},
}
# Official names with no equivalent in the pinned set (checked against 9.0.9.1): never substituted automatically,
# reported with this reason when the model is missing.
NO_OFFICIAL_MODEL: dict[str, str] = {
    "Package_DFN_QFN.3dshapes/WQFN-14-1EP_2.5x2.5mm_P0.5mm_EP1.45x1.45mm.step":
        "no 14-pin 2.5x2.5 mm WQFN model in the official set",
    "Package_DFN_QFN.3dshapes/QFN-28_4x4mm_P0.5mm.step":
        "no 4x4 mm P0.5 QFN-28 in the official set (QFN-28 4x4 exists only at 0.4 mm pitch, a different pad layout)",
    "Connector_USB.3dshapes/USB_C_Receptacle_HRO_TYPE-C-31-M-12.step":
        "the HRO TYPE-C-31-M-12 receptacle has no official 3D model",
}


def classify_model_path(raw: str) -> tuple[str, str]:
    """('official', <path relative to the 3D model dir>) or ('project', <raw path>).

    Official: under ${KICADn_3DMODEL_DIR} / ${KISYS3DMOD}, or a bare `<Lib>.3dshapes/<name>` relative path.
    Everything else (${KIPRJMOD}/..., any other variable, absolute and other relative paths) is project-local:
    it is never downloaded from upstream and never replaced by a generated body."""
    m = _OFFICIAL_VAR.match(raw)
    if m:
        return "official", raw[m.end():]
    if not _ANY_VAR.search(raw) and not raw.startswith(("/", "~", ".")) and not re.match(r"^[A-Za-z]:[\\/]", raw):
        if raw.split("/", 1)[0].endswith(".3dshapes"):
            return "official", raw
    return "project", raw


def resolve_model_path(project: Project, raw: str) -> Path | None:
    """Resolve a model path to a file: `${KIPRJMOD}` is the KiCad project dir (hardware/), other variables come from the
    environment (KiCad's 3D model dir variables: the environment's dir when it holds the file, else the tracked
    project library, else the legacy out/3dmodels cache). None if a variable
    is undefined."""
    unresolved = False
    official_var = [False]

    def sub(m: re.Match) -> str:
        nonlocal unresolved
        name = m.group(1)
        if name == "KIPRJMOD":
            return str(project.pcb.parent)     # the directory of the .kicad_pro (hardware/)
        if re.fullmatch(r"KICAD\d*_3DMODEL_DIR|KISYS3DMOD", name):
            official_var[0] = True
            return os.environ.get(name) or ""
        val = os.environ.get(name)
        if val is None:
            unresolved = True
            return m.group(0)
        return val

    out = _ANY_VAR.sub(sub, raw)
    if unresolved:
        return None
    if official_var[0]:
        # `${KICADn_3DMODEL_DIR}/<Lib>.3dshapes/<file>`: the environment's 3D dir when it holds the file, else the
        # tracked project library (flat), else the legacy out/3dmodels cache.
        cands = []
        m = _OFFICIAL_VAR.match(raw)
        rel = raw[m.end():] if m else raw
        env = os.environ.get(_ANY_VAR.search(raw).group(1)) if _ANY_VAR.search(raw) else None
        if env:
            cands.append(Path(env) / rel)
        lib = project_models_dir(project)
        cands += [lib / rel, lib / rel.rsplit("/", 1)[-1], legacy_models_dir(project) / rel]
        for c in cands:
            if c.is_file():
                return c
        return cands[1]
    pth = Path(os.path.expanduser(out))
    return pth if pth.is_absolute() else project.pcb.parent / pth


def _synonym_for(project: Project, rel: str) -> dict[str, Any] | None:
    cfg = project.config.get("kicad", {}) if isinstance(project.config, dict) else {}
    extra = cfg.get("model_synonyms") if isinstance(cfg, dict) else None
    if isinstance(extra, dict) and isinstance(extra.get(rel), str):
        return {"to": extra[rel], "approximate": True, "note": "project kicad.model_synonyms"}
    return MODEL_SYNONYMS.get(rel)


PROJECT_LIB = "OhmAI_Project"
PROJECT_SHAPES = f"{PROJECT_LIB}.3dshapes"
ATTRIBUTION_FILE = "README.md"
_ATTRIBUTION_MARK = "<!-- ohmai: 3D model attribution -->"
_ATTRIBUTION_END = "<!-- ohmai: end of 3D model attribution -->"


def project_models_dir(project: Project) -> Path:
    """Tracked project 3D library: `<KiCad project dir>/lib/OhmAI_Project.3dshapes/` (the tool default)."""
    return project.pcb.parent / "lib" / PROJECT_SHAPES


def legacy_models_dir(project: Project) -> Path:
    """Old per-project cache `out/3dmodels/` (gitignored); official files there are moved into the library."""
    return project.out / "3dmodels"


def library_ref(name: str) -> str:
    return f"${{KIPRJMOD}}/lib/{PROJECT_SHAPES}/{name}"


def library_name(rel: str, taken: dict[str, str] | None = None) -> str:
    """Flat file name in the project library for an official `<Lib>.3dshapes/<file>` path: the basename, or
    `<Lib>__<file>` when another library already stores a different model under the same basename."""
    base = rel.rsplit("/", 1)[-1]
    if taken is not None and base in taken and taken[base] != rel:
        lib = rel.split("/", 1)[0]
        return f"{lib}__{base}"
    return base


def is_non_component_footprint(fp_id: str, ref: str) -> bool:
    lib, _, name = fp_id.partition(":")
    if lib in {"NetTie", "Jumper", "TestPoint", "MountingHole", "Fiducial"}:
        return True
    lower = name.lower()
    if any(
        tok in lower
        for tok in (
            "testpoint",
            "solderjumper",
            "nettie",
            "edge_castellated",
            "mountinghole",
            "fiducial",
        )
    ):
        return True
    if re.match(r"^(TP|JP|NT|MH|FID)\d+$", ref):
        return True
    return False


def _extract_layer_bbox(fp_node: list, layer_name: str) -> tuple[float, float, float, float] | None:
    pts: list[tuple[float, float]] = []
    for tag in ("fp_line", "fp_rect"):
        for item in find(fp_node, tag):
            lyr = first(item, "layer")
            if not lyr or len(lyr) < 2 or lyr[1] != layer_name:
                continue
            s = first(item, "start")
            e = first(item, "end")
            if s and e and len(s) >= 3 and len(e) >= 3:
                pts.append((float(s[1]), float(s[2])))
                pts.append((float(e[1]), float(e[2])))
    for poly in find(fp_node, "fp_poly"):
        lyr = first(poly, "layer")
        if not lyr or len(lyr) < 2 or lyr[1] != layer_name:
            continue
        pts_node = first(poly, "pts")
        if pts_node:
            for xy in find(pts_node, "xy"):
                if len(xy) >= 3:
                    pts.append((float(xy[1]), float(xy[2])))
    for circ in find(fp_node, "fp_circle"):
        lyr = first(circ, "layer")
        if not lyr or len(lyr) < 2 or lyr[1] != layer_name:
            continue
        c = first(circ, "center")
        e = first(circ, "end")
        if c and e and len(c) >= 3 and len(e) >= 3:
            cx, cy = float(c[1]), float(c[2])
            ex, ey = float(e[1]), float(e[2])
            r = ((ex - cx) ** 2 + (ey - cy) ** 2) ** 0.5
            pts.extend([(cx - r, cy - r), (cx + r, cy + r)])
    if not pts:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    if max(xs) - min(xs) < 1e-3 or max(ys) - min(ys) < 1e-3:
        return None
    return (min(xs), max(xs), min(ys), max(ys))


def footprint_bbox_xy(fp_node: list) -> tuple[float, float, float, float, str]:
    """Return (xmin, xmax, ymin, ymax, source_layer) in KiCad 2D footprint coordinates."""
    for lyr in ("F.Fab", "B.Fab", "F.CrtYd", "B.CrtYd"):
        bbox = _extract_layer_bbox(fp_node, lyr)
        if bbox is not None:
            return (*bbox, lyr)
    pts: list[tuple[float, float]] = []
    for pad in find(fp_node, "pad"):
        at = first(pad, "at")
        sz = first(pad, "size")
        if at and sz and len(at) >= 3 and len(sz) >= 3:
            px, py = float(at[1]), float(at[2])
            sx, sy = float(sz[1]) / 2.0, float(sz[2]) / 2.0
            pts.extend([(px - sx, py - sy), (px + sx, py + sy)])
    if pts:
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return (min(xs), max(xs), min(ys), max(ys), "pads")
    return (-0.5, 0.5, -0.5, 0.5, "default")


def _load_bom_and_constraints(project: Project) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, Any]]]:
    ref_to_bom: dict[str, dict[str, str]] = {}
    if project.bom.exists():
        with project.bom.open() as f:
            for row in csv.DictReader(f):
                refs_raw = row.get("ref", "")
                for r in re.split(r"[\s,]+", refs_raw.strip()):
                    if r:
                        ref_to_bom[r] = row
    constraints: dict[str, dict[str, Any]] = {}
    cdir = project.root / "parts" / "constraints"
    if cdir.is_dir():
        for p in sorted(cdir.glob("*.yaml")):
            try:
                data = yaml.safe_load(p.read_text()) or {}
                if isinstance(data, dict):
                    constraints[p.stem] = data
            except Exception:
                pass
    return ref_to_bom, constraints


def infer_component_height_mm(
    project: Project,
    ref: str,
    fp_id: str,
    value: str,
    ref_to_bom: dict[str, dict[str, str]] | None = None,
    constraints: dict[str, dict[str, Any]] | None = None,
) -> tuple[float, str]:
    """Infer component Z height (mm) and citation string from constraints, BOM, or package type."""
    if ref_to_bom is None or constraints is None:
        ref_to_bom, constraints = _load_bom_and_constraints(project)

    bom_row = ref_to_bom.get(ref, {})
    mpn = bom_row.get("mpn", "") or value

    # 1. Check parts/constraints/<mpn>.yaml package string for L x W x H
    for key, cdata in constraints.items():
        if key and (key in mpn or mpn in key):
            pkg_str = str(cdata.get("package", ""))
            m = re.search(
                r"(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)\s*mm",
                pkg_str,
                re.IGNORECASE,
            )
            if m:
                return float(m.group(3)), f"parts/constraints/{key}.yaml ({pkg_str})"

    # 2. Check BOM notes / package columns for explicit height or LxWxH
    for col in ("package", "notes"):
        txt = str(bom_row.get(col, ""))
        m = re.search(
            r"(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)",
            txt,
            re.IGNORECASE,
        )
        if m:
            return float(m.group(3)), f"bom/bom.csv:{col}"
        m_h = re.search(r"(\d+(?:\.\d+)?)\s*mm\s*(?:high|height|tall|max\s+height)", txt, re.IGNORECASE)
        if m_h:
            return float(m_h.group(1)), f"bom/bom.csv:{col}"

    # 3. Package-specific rules
    fp_lower = fp_id.lower()
    if "type-c-16pin-2md-073" in fp_lower or "2md(073)" in mpn.lower():
        return 3.16, "SHOU HAN TYPE-C 16PIN 2MD(073) datasheet (3.16 mm shell height)"
    if "usb_c" in fp_lower:
        return 3.20, "USB-C SMD receptacle standard height (3.20 mm)"
    if "pcc-smd" in fp_lower:
        return 2.37, "Omega PCC-SMD datasheet (2.37 mm height above PCB)"
    if "ts-1187a" in fp_lower:
        return 1.60, "XKB TS-1187A-B-A-B datasheet (1.60 mm actuator height)"
    if "qfn-60" in fp_lower or "qfn-" in fp_lower:
        return 0.90, "JEDEC QFN package max height (0.90 mm)"
    if "drc0010j" in fp_lower or "vson" in fp_lower or "uson" in fp_lower or "son" in fp_lower:
        return 1.00, "TI DRC0010J / VSON package max height (1.00 mm)"
    if "sot-523" in fp_lower:
        return 0.65, "JEDEC SOT-523 package max height (0.65 mm)"
    if "sot-23" in fp_lower:
        return 1.10, "JEDEC SOT-23 package max height (1.10 mm)"
    if "2512" in fp_lower or "2016" in fp_lower or fp_lower.startswith("inductor") or ":l_" in fp_lower:
        return 1.20, "SMD power inductor height (1.20 mm)"
    return 1.00, "default SMD package height (1.00 mm)"


def dummy_color_rgb(fp_id: str, ref: str) -> tuple[float, float, float]:
    """Return distinct RGB (0..1) for dummy STEP blocks by component category."""
    fp_lower = fp_id.lower()
    if "pcc-smd" in fp_lower:
        # Type-K yellow/amber connector accent
        return (0.86, 0.58, 0.14)
    if "usb_c" in fp_lower or "sw_push" in fp_lower or ref.startswith(("J", "SW")):
        # Metallic silver-blue for connectors/switches
        return (0.68, 0.73, 0.78)
    if ":l_" in fp_lower or ref.startswith("L"):
        # Dark slate-bronze for power inductors
        return (0.30, 0.33, 0.38)
    # Matte charcoal IC/semiconductor body
    return (0.20, 0.23, 0.27)


def make_step_box(
    name: str,
    xmin_kicad: float,
    xmax_kicad: float,
    ymin_kicad: float,
    ymax_kicad: float,
    zmin: float,
    zmax: float,
    rgb: tuple[float, float, float] = (0.25, 0.28, 0.32),
) -> str:
    """Generate a valid ISO-10303-21 STEP AP214 colored box solid.

    Note on coordinate frames:
      KiCad 2D footprint coordinates have +X East and +Y South (down).
      KiCad 3D viewer / STEP coordinates have +X East, +Y North (up), and +Z out of board.
      Therefore KiCad 2D `[ymin_kicad, ymax_kicad]` maps to STEP `[-ymax_kicad, -ymin_kicad]`.
    """
    xmin, xmax = xmin_kicad, xmax_kicad
    ymin, ymax = -ymax_kicad, -ymin_kicad
    r, g, b = rgb
    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    return f"""ISO-10303-21;
HEADER;
FILE_DESCRIPTION(('OhmAI parametric dummy STEP model ({DUMMY_STEP_MARKER})'),'2;1');
FILE_NAME('{safe_name}.step','2026-10-24T00:00:00',('ohmai'),('ohmai'),'ohmai-step-box','ohmai','');
FILE_SCHEMA(('AUTOMOTIVE_DESIGN {{ 1 0 10303 214 1 1 1 1 }}'));
ENDSEC;
DATA;
#1 = APPLICATION_PROTOCOL_DEFINITION('international standard','automotive_design',2000,#2);
#2 = APPLICATION_CONTEXT('core data for automotive mechanical design processes');
#3 = SHAPE_DEFINITION_REPRESENTATION(#4,#10);
#4 = PRODUCT_DEFINITION_SHAPE('','',#5);
#5 = PRODUCT_DEFINITION('design','',#6,#9);
#6 = PRODUCT_DEFINITION_FORMATION('','',#7);
#7 = PRODUCT('{safe_name}','{safe_name}','',(#8));
#8 = PRODUCT_CONTEXT('',#2,'mechanical');
#9 = PRODUCT_DEFINITION_CONTEXT('part definition',#2,'design');
#10 = ADVANCED_BREP_SHAPE_REPRESENTATION('',(#11,#15),#12);
#11 = AXIS2_PLACEMENT_3D('',#16,#17,#18);
#12 = ( GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT((#13)) GLOBAL_UNIT_ASSIGNED_CONTEXT((#14,#19,#20)) REPRESENTATION_CONTEXT('Context #1','3D Context with UNIT and UNCERTAINTY') );
#13 = UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE(1.E-07),#14,'distance_accuracy_value','confusion accuracy');
#14 = ( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) );
#19 = ( NAMED_UNIT(*) PLANE_ANGLE_UNIT() SI_UNIT($,.RADIAN.) );
#20 = ( NAMED_UNIT(*) SOLID_ANGLE_UNIT() SI_UNIT($,.STERADIAN.) );
#16 = CARTESIAN_POINT('',(0.,0.,0.));
#17 = DIRECTION('',(0.,0.,1.));
#18 = DIRECTION('',(1.,0.,0.));
#15 = MANIFOLD_SOLID_BREP('{safe_name}',#21);
#21 = CLOSED_SHELL('',(#201,#202,#203,#204,#205,#206));
#30 = CARTESIAN_POINT('',({xmin:.4f},{ymin:.4f},{zmin:.4f}));
#31 = CARTESIAN_POINT('',({xmax:.4f},{ymin:.4f},{zmin:.4f}));
#32 = CARTESIAN_POINT('',({xmax:.4f},{ymax:.4f},{zmin:.4f}));
#33 = CARTESIAN_POINT('',({xmin:.4f},{ymax:.4f},{zmin:.4f}));
#34 = CARTESIAN_POINT('',({xmin:.4f},{ymin:.4f},{zmax:.4f}));
#35 = CARTESIAN_POINT('',({xmax:.4f},{ymin:.4f},{zmax:.4f}));
#36 = CARTESIAN_POINT('',({xmax:.4f},{ymax:.4f},{zmax:.4f}));
#37 = CARTESIAN_POINT('',({xmin:.4f},{ymax:.4f},{zmax:.4f}));
#40 = VERTEX_POINT('',#30);
#41 = VERTEX_POINT('',#31);
#42 = VERTEX_POINT('',#32);
#43 = VERTEX_POINT('',#33);
#44 = VERTEX_POINT('',#34);
#45 = VERTEX_POINT('',#35);
#46 = VERTEX_POINT('',#36);
#47 = VERTEX_POINT('',#37);
#50 = DIRECTION('',(1.,0.,0.));
#51 = DIRECTION('',(0.,1.,0.));
#52 = DIRECTION('',(0.,0.,1.));
#53 = DIRECTION('',(-1.,0.,0.));
#54 = DIRECTION('',(0.,-1.,0.));
#55 = DIRECTION('',(0.,0.,-1.));
#60 = VECTOR('',#50,1.);
#61 = VECTOR('',#51,1.);
#62 = VECTOR('',#52,1.);
#70 = LINE('',#30,#60);
#71 = LINE('',#31,#61);
#72 = LINE('',#33,#60);
#73 = LINE('',#30,#61);
#74 = LINE('',#34,#60);
#75 = LINE('',#35,#61);
#76 = LINE('',#37,#60);
#77 = LINE('',#34,#61);
#78 = LINE('',#30,#62);
#79 = LINE('',#31,#62);
#80 = LINE('',#32,#62);
#81 = LINE('',#33,#62);
#90 = EDGE_CURVE('',#40,#41,#70,.T.);
#91 = EDGE_CURVE('',#41,#42,#71,.T.);
#92 = EDGE_CURVE('',#43,#42,#72,.T.);
#93 = EDGE_CURVE('',#40,#43,#73,.T.);
#94 = EDGE_CURVE('',#44,#45,#74,.T.);
#95 = EDGE_CURVE('',#45,#46,#75,.T.);
#96 = EDGE_CURVE('',#47,#46,#76,.T.);
#97 = EDGE_CURVE('',#44,#47,#77,.T.);
#98 = EDGE_CURVE('',#40,#44,#78,.T.);
#99 = EDGE_CURVE('',#41,#45,#79,.T.);
#100 = EDGE_CURVE('',#42,#46,#80,.T.);
#101 = EDGE_CURVE('',#43,#47,#81,.T.);
#110 = ORIENTED_EDGE('',*,*,#90,.F.);
#111 = ORIENTED_EDGE('',*,*,#93,.T.);
#112 = ORIENTED_EDGE('',*,*,#92,.T.);
#113 = ORIENTED_EDGE('',*,*,#91,.F.);
#114 = EDGE_LOOP('',(#110,#111,#112,#113));
#120 = ORIENTED_EDGE('',*,*,#94,.T.);
#121 = ORIENTED_EDGE('',*,*,#95,.T.);
#122 = ORIENTED_EDGE('',*,*,#96,.F.);
#123 = ORIENTED_EDGE('',*,*,#97,.F.);
#124 = EDGE_LOOP('',(#120,#121,#122,#123));
#130 = ORIENTED_EDGE('',*,*,#90,.T.);
#131 = ORIENTED_EDGE('',*,*,#99,.T.);
#132 = ORIENTED_EDGE('',*,*,#94,.F.);
#133 = ORIENTED_EDGE('',*,*,#98,.F.);
#134 = EDGE_LOOP('',(#130,#131,#132,#133));
#140 = ORIENTED_EDGE('',*,*,#92,.F.);
#141 = ORIENTED_EDGE('',*,*,#101,.T.);
#142 = ORIENTED_EDGE('',*,*,#96,.T.);
#143 = ORIENTED_EDGE('',*,*,#100,.F.);
#144 = EDGE_LOOP('',(#140,#141,#142,#143));
#150 = ORIENTED_EDGE('',*,*,#93,.F.);
#151 = ORIENTED_EDGE('',*,*,#98,.T.);
#152 = ORIENTED_EDGE('',*,*,#97,.T.);
#153 = ORIENTED_EDGE('',*,*,#101,.F.);
#154 = EDGE_LOOP('',(#150,#151,#152,#153));
#160 = ORIENTED_EDGE('',*,*,#91,.T.);
#161 = ORIENTED_EDGE('',*,*,#100,.T.);
#162 = ORIENTED_EDGE('',*,*,#95,.F.);
#163 = ORIENTED_EDGE('',*,*,#99,.F.);
#164 = EDGE_LOOP('',(#160,#161,#162,#163));
#170 = AXIS2_PLACEMENT_3D('',#30,#55,#50);
#171 = AXIS2_PLACEMENT_3D('',#34,#52,#50);
#172 = AXIS2_PLACEMENT_3D('',#30,#54,#50);
#173 = AXIS2_PLACEMENT_3D('',#33,#51,#50);
#174 = AXIS2_PLACEMENT_3D('',#30,#53,#51);
#175 = AXIS2_PLACEMENT_3D('',#31,#50,#51);
#180 = PLANE('',#170);
#181 = PLANE('',#171);
#182 = PLANE('',#172);
#183 = PLANE('',#173);
#184 = PLANE('',#174);
#185 = PLANE('',#175);
#115 = FACE_OUTER_BOUND('',#114,.T.);
#125 = FACE_OUTER_BOUND('',#124,.T.);
#135 = FACE_OUTER_BOUND('',#134,.T.);
#145 = FACE_OUTER_BOUND('',#144,.T.);
#155 = FACE_OUTER_BOUND('',#154,.T.);
#165 = FACE_OUTER_BOUND('',#164,.T.);
#201 = ADVANCED_FACE('',(#115),#180,.T.);
#202 = ADVANCED_FACE('',(#125),#181,.T.);
#203 = ADVANCED_FACE('',(#135),#182,.T.);
#204 = ADVANCED_FACE('',(#145),#183,.T.);
#205 = ADVANCED_FACE('',(#155),#184,.T.);
#206 = ADVANCED_FACE('',(#165),#185,.T.);
#300 = MECHANICAL_DESIGN_GEOMETRIC_PRESENTATION_REPRESENTATION('',(#301),#12);
#301 = STYLED_ITEM('color',(#302),#15);
#302 = PRESENTATION_STYLE_ASSIGNMENT((#303));
#303 = SURFACE_STYLE_USAGE(.BOTH.,#304);
#304 = SURFACE_SIDE_STYLE('',(#305));
#305 = SURFACE_STYLE_FILL_AREA(#306);
#306 = FILL_AREA_STYLE('',(#307));
#307 = FILL_AREA_STYLE_COLOUR('',#308);
#308 = COLOUR_RGB('',{r:.3f},{g:.3f},{b:.3f});
ENDSEC;
END-ISO-10303-21;
"""


def _is_existing_official_step(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        head = path.read_text(errors="ignore")[:512]
        return DUMMY_STEP_MARKER not in head and "ISO-10303-21" in head
    except Exception:
        return False


def _fetch_official_step(tag: str, rel_path: str, dest: Path) -> bool:
    if _is_existing_official_step(dest):
        return True
    url = PACKAGES3D_RAW_URL.format(tag=tag, rel_path=rel_path)
    req = urllib.request.Request(url, headers={"User-Agent": "ohmai-kicad-libs/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = resp.read()
        if not data or b"ISO-10303-21" not in data[:512]:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return True
    except urllib.error.HTTPError:
        return False
    except Exception:
        return False


def footprint_model_paths(fp_node: list) -> list[str]:
    """Raw `(model "<path>")` strings of a footprint node, in file order."""
    return [str(m[1]) for m in find(fp_node, "model") if len(m) > 1]


_STEP_BOX_MODEL = (
    '  (model "{path}"\n    (offset (xyz 0 0 0))\n    (scale (xyz 1 1 1))\n    (rotate (xyz 0 0 0))\n  )\n'
)


def ensure_footprint_model(project: Project, mod_file: Path, lib: str, mpn: str = "") -> dict[str, Any] | None:
    """Make sure an imported/generated `.kicad_mod` ships a 3D model. Footprints that already point at an existing
    project-local file or at a stock KiCad model are left alone. Otherwise a parametric box (pad/fab/courtyard
    extents x a package height) is written to `<lib dir>/<lib>.3dshapes/` and, when the footprint has no `(model)`
    entry, referenced as `${KIPRJMOD}/lib/<lib>.3dshapes/<name>.step`. Returns what was done, or None."""
    text = mod_file.read_text(encoding="utf-8")
    root = parse(text)
    paths = footprint_model_paths(root)
    shapes = mod_file.parent.parent / f"{lib}.3dshapes"
    target: Path
    add_entry = False
    if paths:
        missing_target: Path | None = None
        for p in paths:
            kind, raw = classify_model_path(p)
            if kind == "official":
                return None
            resolved = resolve_model_path(project, raw)
            if resolved is not None and resolved.is_file():
                return None
            if resolved is not None and missing_target is None:
                missing_target = resolved
        if missing_target is None:
            return None
        target = missing_target
    else:
        target = shapes / f"{mod_file.stem}.step"
        add_entry = True
    xmin, xmax, ymin, ymax, layer = footprint_bbox_xy(root)
    height, source = infer_component_height_mm(project, "", f"{lib}:{mod_file.stem}", mpn)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(make_step_box(mod_file.stem, xmin, xmax, ymin, ymax, 0.0, height,
                                    rgb=dummy_color_rgb(f"{lib}:{mod_file.stem}", "U")), encoding="utf-8")
    if add_entry:
        body = text.rstrip()
        if not body.endswith(")"):
            return None
        mod_file.write_text(body[:-1].rstrip("\n") + "\n"
                            + _STEP_BOX_MODEL.format(path=f"${{KIPRJMOD}}/lib/{lib}.3dshapes/{target.name}") + ")\n",
                            encoding="utf-8")
    return {"footprint": f"{lib}:{mod_file.stem}", "model": target.name, "generated": "parametric box",
            "extents_from": layer, "dx": round(xmax - xmin, 3), "dy": round(ymax - ymin, 3),
            "dz": round(height, 3), "height_source": source, "entry_added": add_entry}


def _remove_stray_variable_dirs(out_dir: Path) -> None:
    """Older versions created a literal `${KIPRJMOD}` (or other `${VAR}`) folder here from project-local model
    paths. Remove such a folder when it holds nothing but generated dummy bodies."""
    import shutil

    for d in out_dir.glob("$*"):
        if not d.is_dir() or not _ANY_VAR.search(d.name):
            continue
        files = [f for f in d.rglob("*") if f.is_file()]
        if all(DUMMY_STEP_MARKER in f.read_text(errors="ignore")[:2048] for f in files):
            shutil.rmtree(d, ignore_errors=True)


def _project_library_footprints(project: Project) -> list[tuple[str, Path]]:
    """(library nickname, .kicad_mod) of every footprint in the project-local libraries (fp-lib-table rows inside
    the project)."""
    from ohmai.checks.layout import fp_lib_dirs

    root = project.root.resolve()
    out: list[tuple[str, Path]] = []
    try:
        libs = fp_lib_dirs(project)
    except Exception:  # noqa: BLE001
        libs = {}
    for name, d in sorted(libs.items()):
        try:
            if not d.is_dir() or not d.resolve().is_relative_to(root):
                continue
        except OSError:
            continue
        out += [(name, m) for m in sorted(d.glob("*.kicad_mod"))]
    return out


def _library_index(lib_dir: Path) -> dict[str, str]:
    """file name -> official rel path recorded in the library README (for basename collisions)."""
    idx: dict[str, str] = {}
    readme = lib_dir / ATTRIBUTION_FILE
    if readme.is_file():
        for m in re.finditer(r"(?m)^\| `([^`]+)` \| `([^`]+)` \|", readme.read_text(encoding="utf-8")):
            idx[m.group(1)] = m.group(2)
    return idx


def _adopt_legacy(src: Path, dest: Path) -> None:
    """Copy an official model from the legacy out/3dmodels cache into the library when the library lacks it."""
    if not dest.exists() and _is_existing_official_step(src):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(src.read_bytes())


def _backup(path: Path) -> Path:
    import shutil
    from datetime import datetime

    bak = path.with_name(path.name + datetime.now().strftime(".%Y-%m-%d_%H%M%S.bak"))
    shutil.copy2(path, bak)
    return bak


def _rewrite_official_refs(text: str, mapping: dict[str, str]) -> tuple[str, int]:
    """Replace `(model "<official path>")` with the tracked library reference. mapping: official rel -> file name."""
    n = 0

    def sub(m: re.Match) -> str:
        nonlocal n
        kind, rel = classify_model_path(m.group(2))
        if kind == "official" and rel in mapping:
            n += 1
            return f'{m.group(1)}{library_ref(mapping[rel])}"'
        return m.group(0)

    return re.sub(r'(\(\s*model\s+")([^"]*)"', sub, text), n


def _attribution_text(tag: str, rows: dict[str, str], generated: list[str]) -> str:
    lines = [
        _ATTRIBUTION_MARK,
        "# Project 3D models",
        "",
        "OhmAI keeps the 3D models of this project in this tracked folder by default. `ohmai kicad-libs models` stores",
        "the fetched official KiCad STEP models here, and the board and the project-library footprints reference them",
        "as `${KIPRJMOD}/lib/OhmAI_Project.3dshapes/<file>.step`. A fresh checkout therefore has every 3D body without",
        "the gitignored `out/3dmodels/` folder or an installed KiCad 3D model library. Commit this folder.",
        "",
        "## Attribution",
        "",
        f"The official models listed below are unmodified copies from the KiCad 3D model library (kicad-packages3D, tag {tag}),",
        "Copyright (C) The KiCad Libraries contributors. They are licensed under the Creative Commons",
        "Attribution-ShareAlike 4.0 International License (CC-BY-SA-4.0) with the KiCad libraries exception:",
        "",
        "- https://creativecommons.org/licenses/by-sa/4.0/",
        "- https://www.kicad.org/libraries/license/",
        "",
        "| File | Source in kicad-packages3D |",
        "| --- | --- |",
    ]
    lines += [f"| `{f}` | `{src}` |" for f, src in sorted(rows.items())]
    if generated:
        lines += ["", "## Generated bodies", "",
                  "Parametric box bodies generated by OhmAI for models without an official STEP (not KiCad library files):",
                  ""]
        lines += [f"- `{g}`" for g in sorted(generated)]
    lines += ["", _ATTRIBUTION_END]
    return "\n".join(lines) + "\n"


def _is_official_kicad_model(path: Path) -> bool:
    """True when a STEP file carries an official kicad-packages3D header (kicad-packages3D URL/name or KiCad
    CC-BY-SA-4.0 license header). Custom KiCad StepUp exports and generated dummy bodies are not official."""
    try:
        head = path.read_text(errors="ignore")[:4096]
    except OSError:
        return False
    if "ISO-10303-21" not in head or DUMMY_STEP_MARKER in head:
        return False
    low = head.lower()
    return ("kicad-packages3d" in low
            or ("kicad" in low and ("cc-by-sa" in low or "creativecommons.org/licenses/by-sa" in low)))


def _existing_official_models(lib_dir: Path, legacy: Path) -> dict[str, str]:
    """file name -> source path in kicad-packages3D for official KiCad models already in the project library.
    The source is taken from the legacy out/3dmodels cache when a byte-identical copy is there, else the file name."""
    out: dict[str, str] = {}
    if not lib_dir.is_dir():
        return out
    legacy_by_name: dict[str, list[Path]] = {}
    if legacy.is_dir():
        for f in legacy.glob("*/*.step"):
            if f.parent.name.endswith(".3dshapes"):
                legacy_by_name.setdefault(f.name, []).append(f)
    for f in sorted(lib_dir.glob("*.step")):
        if not f.is_file() or not _is_official_kicad_model(f):
            continue
        src = f.name
        for c in legacy_by_name.get(f.name, []):
            try:
                if c.read_bytes() == f.read_bytes():
                    src = f"{c.parent.name}/{f.name}"
                    break
            except OSError:
                continue
        out[f.name] = src
    return out


def _merge_generated_readme(existing: str, body: str) -> str:
    """Existing README plus/updated generated block. User text outside the generated block (before the start marker
    or after the end marker) is kept. A README without the marker gets the block appended. An older generated README
    without the end marker is treated as generated when it starts with the start marker."""
    start = existing.find(_ATTRIBUTION_MARK)
    if start < 0:
        return existing.rstrip("\n") + "\n\n" + body if existing.strip() else body
    end = existing.find(_ATTRIBUTION_END, start)
    if end < 0:
        return existing[:start] + body
    tail = existing[end + len(_ATTRIBUTION_END):]
    head = existing[:start]
    out = head + body
    if tail.strip():
        out = out.rstrip("\n") + "\n" + tail.lstrip("\n")
    return out


def _store_in_project_library(project: Project, lib_dir: Path, legacy: Path, tag: str,
                              fetched: list[dict[str, Any]], flagged: list[dict[str, Any]], dummy_missing: bool,
                              missing_entry_refs: dict[str, str]) -> dict[str, Any]:
    """Point board and project-library footprints at the tracked library, add model entries for footprints without
    one (when a body was generated), and write the attribution README."""
    taken = _library_index(lib_dir)
    mapping: dict[str, str] = {}
    rows: dict[str, str] = dict((f, src) for f, src in taken.items())
    for item in fetched:
        rel = item["model_rel"]
        name = library_name(rel, taken)
        mapping[rel] = name
        rows[name] = item.get("substituted_with") or rel
    # official models already in the library (fetched earlier, copied by hand, or referenced through the project dir)
    for name, src in _existing_official_models(lib_dir, legacy).items():
        if name not in rows or rows[name] == name:
            rows[name] = src
    generated: list[str] = []
    for item in flagged:
        rel = item.get("dummy_model_rel")
        if rel and dummy_missing:
            name = library_name(rel, taken)
            if (lib_dir / name).is_file():
                generated.append(name)
                if item["flag"] == "missing_upstream_step":
                    mapping[rel] = name

    rewritten: list[dict[str, Any]] = []
    pcb = project.pcb
    text = pcb.read_text(encoding="utf-8")
    new, n = _rewrite_official_refs(text, mapping)
    if missing_entry_refs and dummy_missing:
        injected = _inject_models_into_pcb_text(new, missing_entry_refs)
        if injected != new:
            n += sum(1 for _ in missing_entry_refs)
            new = injected
    if new != text:
        _backup(pcb)
        pcb.write_text(new, encoding="utf-8")
        rewritten.append({"file": str(pcb.relative_to(project.root)), "references": n})
    for _lib, mod in _project_library_footprints(project):
        t = mod.read_text(encoding="utf-8")
        new, n = _rewrite_official_refs(t, mapping)
        if new != t:
            _backup(mod)
            mod.write_text(new, encoding="utf-8")
            rewritten.append({"file": str(mod.relative_to(project.root)), "references": n})

    # drop recorded rows whose file disappeared
    rows = {f: src for f, src in rows.items() if (lib_dir / f).is_file()}
    if lib_dir.is_dir():
        for f in sorted(lib_dir.glob("*.step")):
            if f.name not in rows and DUMMY_STEP_MARKER in f.read_text(errors="ignore")[:2048]:
                generated.append(f.name)
    generated = sorted(set(generated))
    attribution = None
    if rows:
        readme = lib_dir / ATTRIBUTION_FILE
        body = _attribution_text(tag, rows, generated)
        if not readme.exists():
            readme.write_text(body, encoding="utf-8")
        else:
            existing = readme.read_text(encoding="utf-8")
            merged = _merge_generated_readme(existing, body)
            if merged != existing:
                _backup(readme)
                readme.write_text(merged, encoding="utf-8")
        attribution = str(readme.relative_to(project.root))
    return {"library_dir": str(lib_dir.relative_to(project.root)) if lib_dir.is_relative_to(project.root) else str(lib_dir),
            "rewritten_references": rewritten, "attribution_file": attribution,
            "library_models": sorted(rows)}


def sync_project_models(
    project: Project,
    *,
    dummy_missing: bool = True,
    stage_pcb: Path | None = None,
) -> dict[str, Any]:
    """Fetch project-referenced official 3D `.step` models into the tracked project library
    `<KiCad project dir>/lib/OhmAI_Project.3dshapes/`, point the board and project-library footprints at them through
    `${KIPRJMOD}`, write the attribution README there, and flag/dummy missing ones."""
    pcb_path = project.pcb
    if not pcb_path.exists():
        raise FileNotFoundError(f"PCB file not found: {pcb_path}")

    tag = str(project.config.get("kicad", {}).get("libraries", "9.0.9.1"))
    lib_dir = project_models_dir(project)
    lib_dir.mkdir(parents=True, exist_ok=True)
    legacy = legacy_models_dir(project)
    if legacy.is_dir():
        _remove_stray_variable_dirs(legacy)
    taken = _library_index(lib_dir)

    pcb_text = pcb_path.read_text()
    root = parse(pcb_text)
    ref_to_bom, constraints = _load_bom_and_constraints(project)

    by_fp: dict[tuple[str, tuple[str, ...]], dict[str, Any]] = {}
    missing_model_entry_refs: dict[str, str] = {}

    for fp in find(root, "footprint"):
        fp_id = fp[1] if len(fp) > 1 else "?"
        ref = "?"
        val = "?"
        for prop in find(fp, "property"):
            if len(prop) >= 3 and prop[1] == "Reference":
                ref = prop[2]
            elif len(prop) >= 3 and prop[1] == "Value":
                val = prop[2]

        raw_paths = footprint_model_paths(fp)
        model_rel = None
        local_model = None
        for p in raw_paths:
            kind, val_path = classify_model_path(p)
            if kind == "official" and model_rel is None:
                model_rel = val_path
            elif kind != "official" and local_model is None:
                local_model = val_path

        key = (fp_id, tuple(raw_paths))
        entry = by_fp.get(key)
        if entry is None:
            xmin, xmax, ymin, ymax, bbox_layer = footprint_bbox_xy(fp)
            entry = {
                "footprint": fp_id,
                "refs": [],
                "value_sample": val,
                "referenced_model": model_rel,
                "local_model": local_model,
                "bbox_kicad_mm": {
                    "xmin": round(xmin, 3),
                    "xmax": round(xmax, 3),
                    "ymin": round(ymin, 3),
                    "ymax": round(ymax, 3),
                    "dx": round(xmax - xmin, 3),
                    "dy": round(ymax - ymin, 3),
                    "layer": bbox_layer,
                },
                "fp_node": fp,
            }
            by_fp[key] = entry
        entry["refs"].append(ref)

    # project-library footprints that point at an official model: fetch it too, so the library footprint can be
    # pointed at the tracked copy
    for lib, mod in _project_library_footprints(project):
        try:
            node = parse(mod.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 (unreadable library footprint: reported by check 3d-models)
            continue
        paths = footprint_model_paths(node)
        if not paths:
            continue
        official_rels = [val_path for p in paths for kind, val_path in (classify_model_path(p),) if kind == "official"]
        if not official_rels:
            continue
        fp_id = f"{lib}:{mod.stem}"
        for rel in official_rels:
            key = (fp_id, (rel,))
            if any(k[0] == fp_id and info.get("referenced_model") == rel for k, info in by_fp.items()):
                continue
            xmin, xmax, ymin, ymax, bbox_layer = footprint_bbox_xy(node)
            by_fp[key] = {"footprint": fp_id, "refs": [f"lib:{mod.stem}"], "value_sample": mod.stem,
                       "referenced_model": rel, "local_model": None, "library_only": True,
                       "bbox_kicad_mm": {"xmin": round(xmin, 3), "xmax": round(xmax, 3), "ymin": round(ymin, 3),
                                         "ymax": round(ymax, 3), "dx": round(xmax - xmin, 3),
                                         "dy": round(ymax - ymin, 3), "layer": bbox_layer},
                           "fp_node": node}

    fetched_official: list[dict[str, Any]] = []
    flagged_missing: list[dict[str, Any]] = []
    bare_copper: list[dict[str, Any]] = []
    project_local: list[dict[str, Any]] = []
    substituted: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []

    for (_fp_key, info) in sorted(by_fp.items()):
        fp_id = info["footprint"]
        refs = sorted(info["refs"], key=lambda r: (re.sub(r"\d+", "", r), int(re.findall(r"\d+", r)[0]) if re.findall(r"\d+", r) else 0))
        first_ref = refs[0]
        model_rel = info["referenced_model"]
        bbox = info["bbox_kicad_mm"]

        if info.get("local_model"):
            # project-local model (${KIPRJMOD}/..., absolute, other variables): never fetched or replaced
            resolved = resolve_model_path(project, info["local_model"])
            exists = bool(resolved and resolved.is_file())
            shown = info["local_model"]
            project_local.append({"footprint": fp_id, "refs": refs, "count": len(refs), "model": shown,
                                  "exists": exists, "status": "project_local"})
            if not exists:
                unresolved.append({"footprint": fp_id, "refs": refs, "model": shown, "kind": "project_local_missing",
                                   "reason": "missing locally: the project-local model file does not exist (not an upstream lookup; not fetched, no body generated)"})
            continue

        if is_non_component_footprint(fp_id, first_ref) and not model_rel:
            bare_copper.append(
                {
                    "footprint": fp_id,
                    "refs": refs,
                    "count": len(refs),
                    "status": "bare_copper_feature",
                }
            )
            continue

        if model_rel:
            dest = lib_dir / library_name(model_rel, taken)
            taken.setdefault(dest.name, model_rel)
            _adopt_legacy(legacy / model_rel, dest)
            syn = _synonym_for(project, model_rel)
            cached_syn = bool(syn) and _is_existing_official_step(dest)   # substituted by an earlier run
            if not cached_syn and _fetch_official_step(tag, model_rel, dest):
                fetched_official.append(
                    {
                        "footprint": fp_id,
                        "refs": refs,
                        "count": len(refs),
                        "model_rel": model_rel,
                        "size_bytes": dest.stat().st_size,
                        "status": "fetched_official",
                    }
                )
                continue
            if syn and (cached_syn or _fetch_official_step(tag, syn["to"], dest)):
                fetched_official.append(
                    {
                        "footprint": fp_id,
                        "refs": refs,
                        "count": len(refs),
                        "model_rel": model_rel,
                        "size_bytes": dest.stat().st_size,
                        "status": "fetched_official_synonym",
                        "substituted_with": syn["to"],
                        "approximate": bool(syn.get("approximate")),
                        "note": syn.get("note", ""),
                    }
                )
                substituted.append({"footprint": fp_id, "refs": refs, "model": model_rel, "used": syn["to"],
                                    "approximate": bool(syn.get("approximate")), "note": syn.get("note", "")})
                continue
            if is_non_component_footprint(fp_id, first_ref):
                # a copper-only feature whose model path does not exist upstream: no body to generate
                bare_copper.append({"footprint": fp_id, "refs": refs, "count": len(refs),
                                    "status": "bare_copper_feature"})
                continue
            reason = f"referenced `{model_rel}` returned 404 in kicad-packages3D@{tag}"
            if model_rel in NO_OFFICIAL_MODEL:
                reason += f" ({NO_OFFICIAL_MODEL[model_rel]})"
            flag_type = "missing_upstream_step"
            target_rel = model_rel
        else:
            lib, _, fp_name = fp_id.partition(":")
            target_rel = f"{lib}.3dshapes/{fp_name}.step"
            reason = "no `(model ...)` entry in footprint"
            flag_type = "missing_model_entry"
            for r in refs:
                missing_model_entry_refs[r] = library_ref(library_name(target_rel, taken))

        height_mm, height_src = infer_component_height_mm(
            project, first_ref, fp_id, info["value_sample"], ref_to_bom, constraints
        )
        dest = lib_dir / library_name(target_rel, taken)
        taken.setdefault(dest.name, target_rel)
        if dummy_missing:
            dest.parent.mkdir(parents=True, exist_ok=True)
            rgb = dummy_color_rgb(fp_id, first_ref)
            step_txt = make_step_box(
                fp_id.split(":")[-1],
                bbox["xmin"],
                bbox["xmax"],
                bbox["ymin"],
                bbox["ymax"],
                0.0,
                height_mm,
                rgb=rgb,
            )
            dest.write_text(step_txt)

        unresolved.append({"footprint": fp_id, "refs": refs, "model": model_rel or target_rel, "kind": flag_type,
                           "reason": reason,
                           "replacement": "generated dummy body" if dummy_missing else "none (--no-dummy)"})
        flagged_missing.append(
            {
                "footprint": fp_id,
                "refs": refs,
                "count": len(refs),
                "value": info["value_sample"],
                "flag": flag_type,
                "reason": reason,
                "dummy_model_rel": target_rel if dummy_missing else None,
                "dimensions_mm": {
                    "dx": bbox["dx"],
                    "dy": bbox["dy"],
                    "dz": round(height_mm, 3),
                    "bbox_layer": bbox["layer"],
                    "height_source": height_src,
                },
                "size_bytes": dest.stat().st_size if dummy_missing and dest.exists() else 0,
            }
        )

    if stage_pcb is not None:
        staged_text = _inject_models_into_pcb_text(pcb_text, missing_model_entry_refs)
        stage_pcb.parent.mkdir(parents=True, exist_ok=True)
        stage_pcb.write_text(staged_text)

    total_official_bytes = sum(x["size_bytes"] for x in fetched_official)
    total_dummy_bytes = sum(x["size_bytes"] for x in flagged_missing)
    manifest = {
        "kicad_libraries_tag": tag,
        "models_dir": str(lib_dir.relative_to(project.root)) if lib_dir.is_relative_to(project.root) else str(lib_dir),
        "total_official_files": len(fetched_official),
        "total_official_bytes": total_official_bytes,
        "total_flagged_missing": len(flagged_missing),
        "total_dummy_bytes": total_dummy_bytes,
        "fetched_official": fetched_official,
        "flagged_missing": flagged_missing,
        "bare_copper_features": bare_copper,
        "project_local_models": project_local,
        "substituted_models": substituted,
        "unresolved_models": unresolved,
    }
    manifest.update(_store_in_project_library(project, lib_dir, legacy, tag, fetched_official, flagged_missing,
                                              dummy_missing, missing_model_entry_refs))
    report_dir = legacy
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    manifest["manifest"] = str((report_dir / "manifest.json").relative_to(project.root))
    return manifest


def _inject_models_into_pcb_text(pcb_text: str, ref_to_model_path: dict[str, str]) -> str:
    """Inject `(model ...)` blocks into footprints by Reference in a copy of `.kicad_pcb` text."""
    if not ref_to_model_path:
        return pcb_text

    # Walk top-level `(footprint ...)` blocks by parenthesis depth so we preserve exact formatting.
    out_chunks: list[str] = []
    idx = 0
    n = len(pcb_text)
    while idx < n:
        m_fp = re.search(r"(?m)^[ \t]*\(footprint\s", pcb_text[idx:])
        fp_start = (idx + m_fp.start()) if m_fp else -1
        if fp_start == -1:
            out_chunks.append(pcb_text[idx:])
            break
        out_chunks.append(pcb_text[idx:fp_start])
        # Find matching closing paren for this footprint block
        depth = 0
        in_str = False
        esc = False
        pos = pcb_text.find("(", fp_start)
        while pos < n:
            ch = pcb_text[pos]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        pos += 1
                        break
            pos += 1
        fp_block = pcb_text[fp_start:pos]
        m_ref = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', fp_block)
        if m_ref and m_ref.group(1) in ref_to_model_path and "\n\t\t(model " not in fp_block:
            model_path = ref_to_model_path[m_ref.group(1)]
            model_sexp = (
                f'\t\t(model "{model_path}"\n'
                f"\t\t\t(offset\n\t\t\t\t(xyz 0 0 0)\n\t\t\t)\n"
                f"\t\t\t(scale\n\t\t\t\t(xyz 1 1 1)\n\t\t\t)\n"
                f"\t\t\t(rotate\n\t\t\t\t(xyz 0 0 0)\n\t\t\t)\n"
                f"\t\t)\n"
            )
            # Insert right before the closing `\t)` of the footprint block
            if fp_block.endswith("\n\t)"):
                fp_block = fp_block[:-2] + model_sexp + "\t)"
        out_chunks.append(fp_block)
        idx = pos
    return "".join(out_chunks)

ensure_project_models = sync_project_models
