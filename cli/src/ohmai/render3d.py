# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""3D render health: can kicad-cli load its 3D model loader plugins, and does a 3D render actually show the
component bodies the board references?

An extracted (not installed) KiCad package can look for its 3D plugins in the compiled-in system path
(/usr/lib/<arch>/kicad/plugins/3d). When that directory is missing, `kicad-cli pcb render` still succeeds but draws
no component bodies (components appear as flat patches), while `kicad-cli pcb export step` includes them, so STEP
export cannot be used as a coverage check. Two detections:
- plugin lookup: the STEP/VRML loader plugins (libs3d_plugin_oce / libs3d_plugin_vrml) in the plugin directories of
  the kicad-cli installation and of the system;
- render comparison: the board is rendered once as is and once with every model reference pointed at a missing file;
  when the board references models that resolve but both images are (almost) identical, no body was drawn.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from ohmai import kicad
from ohmai.models3d import footprint_model_paths, resolve_model_path
from ohmai.project import Project
from ohmai.sexp import find, parse

LOADERS = ("libs3d_plugin_oce", "libs3d_plugin_vrml", "s3d_plugin_oce", "s3d_plugin_vrml")
DIFF_THRESHOLD = 24          # per-pixel grey difference counted as "changed"
MIN_CHANGED_PIXELS = 40          # fewer changed pixels than this: the bodies count as not drawn


def plugin_dirs(exe: str | None = None) -> list[Path]:
    """Candidate 3D plugin directories: next to the kicad-cli installation, then Linux/macOS/Windows system locations."""
    exe = exe or kicad.kicad_cli()
    out: list[Path] = []
    if exe:
        real = Path(exe).resolve()
        prefix = real.parent.parent          # <prefix>/bin/kicad-cli or KiCad.app/Contents
        for lib in ("lib", "lib64"):
            base = prefix / lib
            out.append(base / "kicad" / "plugins" / "3d")
            if base.is_dir():
                out += sorted(base.glob("*/kicad/plugins/3d"))
        out.append(prefix / "lib" / "kicad" / "plugins" / "3d")
        # macOS app bundle: KiCad.app/Contents/MacOS/kicad-cli -> KiCad.app/Contents/PlugIns/3d
        out.append(prefix / "PlugIns" / "3d")
        # Windows installation: <prefix>/bin/kicad-cli.exe -> bin/scripting/plugins, bin/plugins/3d
        out.append(real.parent / "scripting" / "plugins")
        out.append(real.parent / "plugins" / "3d")
    # Linux system locations
    for base in (Path("/usr/lib"), Path("/usr/local/lib"), Path("/usr/lib64")):
        out.append(base / "kicad" / "plugins" / "3d")
        if base.is_dir():
            out += sorted(base.glob("*/kicad/plugins/3d"))
    # macOS standard bundle locations
    for mac in (Path("/Applications/KiCad/KiCad.app/Contents/PlugIns/3d"),
                Path("/Applications/KiCad.app/Contents/PlugIns/3d"),
                Path.home() / "Applications" / "KiCad" / "KiCad.app" / "Contents" / "PlugIns" / "3d"):
        out.append(mac)
    # Windows standard installation locations
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        val = os.environ.get(env_key)
        if not val:
            continue
        kroot = Path(val) / "KiCad"
        out.append(kroot / "bin" / "scripting" / "plugins")
        out.append(kroot / "lib" / "kicad" / "plugins" / "3d")
        if kroot.is_dir():
            out += sorted(kroot.glob("*/bin/scripting/plugins"))
            out += sorted(kroot.glob("*/lib/kicad/plugins/3d"))
    seen, uniq = set(), []
    for d in out:
        if str(d) not in seen:
            seen.add(str(d))
            uniq.append(d)
    return uniq


def plugin_status(exe: str | None = None) -> tuple[bool, str, list[str]]:
    """(found, message, checked directories). found is True when a STEP/VRML loader plugin exists in a candidate dir."""
    dirs = plugin_dirs(exe)
    hits = []
    for d in dirs:
        if d.is_dir() and any(any(d.glob(f"{n}*")) for n in LOADERS):
            hits.append(str(d))
    checked = [str(d) for d in dirs]
    if hits:
        return True, f"3D model loader plugins found in {hits[0]}", checked
    return False, ("3D model loader plugins (libs3d_plugin_oce / libs3d_plugin_vrml) not found; kicad-cli pcb render "
                   "then draws no component bodies. Install the KiCad 3D plugins or make "
                   "/usr/lib/<arch>/kicad/plugins/3d point at the extracted package's plugin directory"), checked


def referenced_models(project: Project) -> tuple[int, int]:
    """(footprints with a model reference, of which the model file resolves) on the board."""
    if not project.pcb.is_file():
        return 0, 0
    root = parse(project.pcb.read_text(encoding="utf-8"))
    refs = ok = 0
    for fp in find(root, "footprint"):
        paths = footprint_model_paths(fp)
        if not paths:
            continue
        refs += 1
        if any((r := resolve_model_path(project, p)) is not None and r.is_file() for p in paths):
            ok += 1
    return refs, ok


_PLUGIN_LOAD_FAILED = "failed to load shared library"
_last_render_log = ""


def _render(exe: str, pcb: Path, out: Path) -> bool:
    global _last_render_log
    r = subprocess.run([exe, "pcb", "render", "--width", "800", "--height", "500", "-o", str(out), str(pcb)],
                       capture_output=True, text=True, timeout=600, cwd=str(pcb.parent))
    _last_render_log = (r.stdout or "") + (r.stderr or "")
    return r.returncode == 0 and out.is_file()


def loader_failed_to_load() -> bool:
    """True when the last render could not load a 3D loader plugin (for example the system plugin directory holds
    plugins of another KiCad build, which then draw no bodies although the model files exist)."""
    return _PLUGIN_LOAD_FAILED in _last_render_log.lower() and "plugin" in _last_render_log.lower()


def render_bodies(project: Project) -> tuple[str, str]:
    """('ok'|'missing'|'skip'|'error', message): compare a render of the board with a render without models."""
    exe = kicad.kicad_cli()
    if not exe:
        return "skip", "kicad-cli not found; 3D render not checked"
    refs, ok = referenced_models(project)
    if not ok:
        return "skip", "no referenced 3D model resolves; body coverage not checked by rendering"
    try:
        import numpy as np
        from PIL import Image, ImageChops
    except ImportError:
        return "skip", "Pillow/numpy not available; 3D render comparison skipped"
    hw = project.pcb.parent
    with tempfile.TemporaryDirectory(prefix="ohmai-render3d-") as td:
        tmp = Path(td)
        a, b = tmp / "with.png", tmp / "without.png"
        if not _render(exe, project.pcb, a):
            return "error", "kicad-cli pcb render failed (see kicad-cli output)"
        if loader_failed_to_load():
            return "skip", ("kicad-cli could not load its 3D model loader plugins (it loads them from the system "
                            "plugin directory, which holds plugins of another KiCad build); body coverage not "
                            "checked by rendering, model files are still checked")
        nomod = tmp / "nomod" / hw.name
        shutil.copytree(hw, nomod, ignore=shutil.ignore_patterns("*-backups", "*.bak", "*.bak-*"))
        target = nomod / project.pcb.name
        text = target.read_text(encoding="utf-8")
        target.write_text(re.sub(r'(\(\s*model\s+")[^"]*"', r'\1/nonexistent/ohmai-no-model.step"', text),
                          encoding="utf-8")
        if not _render(exe, target, b):
            return "error", "kicad-cli pcb render (without models) failed"
        ia = Image.open(a).convert("RGB")
        ib = Image.open(b).convert("RGB")
        if ia.size != ib.size:
            return "error", "render sizes differ"
        diff = np.asarray(ImageChops.difference(ia, ib).convert("L"))
        changed = int((diff > DIFF_THRESHOLD).sum())
    if changed < MIN_CHANGED_PIXELS:
        return "missing", (f"the 3D render shows none of the {ok} referenced component bodies (render with and without "
                           f"models differ in {changed} pixels); the 3D model loader plugins are probably not loaded")
    return "ok", f"3D render shows component bodies ({changed} pixels differ from a render without models)"
