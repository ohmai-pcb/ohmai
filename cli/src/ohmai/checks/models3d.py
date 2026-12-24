# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""3d-models: every component footprint (placed on the board, and every project-library footprint) has a 3D model
that resolves to a file. `${KIPRJMOD}` is the KiCad project directory, `${KICAD9_3DMODEL_DIR}` (and the other
KiCad model variables) the installed 3D library when it holds the file, else the tracked project library hardware/lib/OhmAI_Project.3dshapes (filled by `ohmai kicad-libs models`)."""

from __future__ import annotations

from pathlib import Path

from ohmai.checks import FAIL, PASS, SKIP, WARN, Result, register
from ohmai.models3d import (
    NO_OFFICIAL_MODEL,
    classify_model_path,
    footprint_model_paths,
    is_non_component_footprint,
    resolve_model_path,
)
from ohmai.project import Project
from ohmai.sexp import find, parse

NAME = "3d-models"


def _ref_of(fp: list) -> str:
    for prop in find(fp, "property"):
        if len(prop) >= 3 and prop[1] == "Reference":
            return str(prop[2])
    return "?"


def _check_model(project: Project, raw: str) -> tuple[str, str] | None:
    """None when the model resolves; else (severity, reason) with severity 'fail' or 'warn'."""
    kind, val = classify_model_path(raw)
    shown = raw
    resolved = resolve_model_path(project, raw)
    if resolved is None:
        return "fail", f"{shown}: undefined variable in the model path"
    if resolved.is_file():
        return None
    if kind == "official":
        why = NO_OFFICIAL_MODEL.get(val)
        hint = f" ({why})" if why else ""
        return "warn", f"{shown}: not in the project 3D library hardware/lib/OhmAI_Project.3dshapes (run `ohmai kicad-libs models`){hint}"
    return "fail", f"{shown}: file not found"


def _lib_dirs(project: Project) -> list[tuple[str, Path]]:
    """(nickname, dir) of project-local footprint libraries (inside the project, from the fp-lib-table)."""
    from ohmai.checks.layout import fp_lib_dirs

    root = project.root.resolve()
    out = []
    for name, d in fp_lib_dirs(project).items():
        try:
            if d.is_dir() and d.resolve().is_relative_to(root):
                out.append((name, d))
        except OSError:
            continue
    return out


@register(NAME, "Every component footprint on the board and in the project libraries has a 3D model that resolves "
                "to a file (lists missing or unresolvable model paths); also FAILs when kicad-cli's 3D model loader plugins are "
                "missing or a 3D render shows none of the referenced bodies)")
def check_3d_models(project: Project, opts: dict) -> Result:
    fails: list[str] = []
    warns: list[str] = []
    checked = 0
    if project.pcb.is_file():
        root = parse(project.pcb.read_text(encoding="utf-8"))
        groups: dict[tuple[str, tuple[str, ...]], list[str]] = {}
        for fp in find(root, "footprint"):
            fp_id = str(fp[1]) if len(fp) > 1 else "?"
            ref = _ref_of(fp)
            paths = footprint_model_paths(fp)
            if not paths and is_non_component_footprint(fp_id, ref):
                continue
            groups.setdefault((fp_id, tuple(paths)), []).append(ref)
        for (fp_id, paths_t), ref_list in sorted(groups.items()):
            g = {"refs": ref_list, "paths": list(paths_t)}
            checked += 1
            refs = ", ".join(sorted(g["refs"]))
            where = f"board {fp_id} ({refs})"
            if not g["paths"]:
                fails.append(f"{where}: no (model ...) entry")
                continue
            for raw in g["paths"]:
                r = _check_model(project, raw)
                if r:
                    (fails if r[0] == "fail" else warns).append(f"{where}: {r[1]}")
    for lib, d in _lib_dirs(project):
        for mod in sorted(d.glob("*.kicad_mod")):
            checked += 1
            paths = footprint_model_paths(parse(mod.read_text(encoding="utf-8")))
            where = f"library {lib}:{mod.stem}"
            if not paths:
                fails.append(f"{where}: no (model ...) entry (imports generate a parametric box; "
                             "re-run `ohmai kicad-libs import --replace`)")
                continue
            for raw in paths:
                r = _check_model(project, raw)
                if r:
                    (fails if r[0] == "fail" else warns).append(f"{where}: {r[1]}")
    render_note = ""
    if project.pcb.is_file() and not opts.get("no_render"):
        from ohmai import kicad, render3d

        if kicad.kicad_cli():
            found, msg, _ = render3d.plugin_status()
            if not found:
                fails.append(msg)
            st, rmsg = render3d.render_bodies(project)
            if st == "missing":
                fails.append(rmsg)
            elif st == "error":
                warns.append(rmsg)
            if st in ("ok", "missing"):
                render_note = f"; {rmsg}"
            elif not found:
                render_note = "; 3D loader plugins missing"
            elif st in ("skip", "error"):
                render_note = f"; {rmsg}"
        else:
            render_note = "; 3D render not checked (kicad-cli not found)"
    if not checked:
        return Result(NAME, SKIP, "no board footprints or project-library footprints to check")
    summary = (f"{checked} footprint(s) checked, {len(fails)} missing/unresolvable model(s), {len(warns)} not fetched"
               + render_note)
    if fails:
        return Result(NAME, FAIL, summary, fails + warns)
    return Result(NAME, WARN if warns else PASS, summary, warns)


