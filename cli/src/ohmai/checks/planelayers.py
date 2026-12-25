# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""plane-layers: existing signal copper on a declared plane layer (layout.yaml `planes:`), per net in mm."""

from __future__ import annotations

from pathlib import Path

from ohmai.checks import FAIL, PASS, SKIP, WARN, Result, register
from ohmai.project import Project


@register("plane-layers", "Signal copper on a declared plane layer (layout.yaml planes:, e.g. GND=In1.Cu) with "
                          "per-net mm; WARN by default, FAIL with ohmai.yaml checks.plane_layers.severity: fail")
def plane_layers(project: Project, opts: dict) -> Result:
    try:
        from ohmai.layout import config as lcfg
        from ohmai.layout import layers, placement
    except ImportError as e:
        pkg = getattr(e, "name", None) or str(e)
        return Result("plane-layers", SKIP, f"missing Python dependency '{pkg}': reinstall with `pip install ohmai`")

    name = "plane-layers"
    try:
        cfg = lcfg.load(project, opts.get("layout_config") and project.root / opts["layout_config"])
    except lcfg.ConfigError as e:
        return Result(name, FAIL, f"layout config: {e}")
    planes = cfg.get("planes") or {}
    if not planes:
        return Result(name, SKIP, f"no planes: in {lcfg.config_path(project).name}")
    pcb = Path(cfg["board"])
    if not pcb.is_file():
        return Result(name, SKIP, f"{pcb.name}: board not found")
    found = layers.plane_signal_copper(cfg, placement.load(pcb))
    if not found:
        return Result(name, PASS, "no signal copper on " + ", ".join(f"{ly} ({n})" for n, ly in planes.items()))
    sev = str(((project.config.get("checks") or {}).get("plane_layers") or {}).get("severity", "warn")).lower()
    status = FAIL if sev == "fail" else WARN
    details, total, nets = [], 0.0, 0
    for ly, row in found.items():
        for net, mm in row.items():
            details.append(f"{ly}: {net} {mm:.1f} mm")
            total += mm
            nets += 1
    return Result(name, status, f"{nets} signal net(s), {total:.1f} mm of track on plane layer(s) "
                                f"{', '.join(found)}: they split the plane and block through vias "
                                "(re-route them on signal layers)", details)
