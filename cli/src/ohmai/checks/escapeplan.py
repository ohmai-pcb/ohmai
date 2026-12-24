# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""escape-plan: every connected signal pin of the listed fine-pitch parts has a legal escape (stub or via site)."""

from __future__ import annotations

from pathlib import Path

from ohmai.checks import FAIL, PASS, SKIP, Result, register
from ohmai.project import Project


@register("escape-plan", "Joint escape plan for fine-pitch ICs (layout.yaml escape_plan.refs): fails on any "
                         "unescaped signal pin")
def escape_plan(project: Project, opts: dict) -> Result:
    try:
        from ohmai.layout import config as lcfg
        from ohmai.layout import escapeplan, placement
    except ImportError as e:
        pkg = getattr(e, "name", None) or str(e)
        return Result("escape-plan", SKIP, f"missing Python dependency '{pkg}': reinstall with `pip install ohmai`")

    try:
        cfg = lcfg.load(project, opts.get("layout_config") and project.root / opts["layout_config"])
    except lcfg.ConfigError as e:
        return Result("escape-plan", FAIL, f"layout config: {e}")
    refs = list((cfg.get("escape_plan") or {}).get("refs") or [])
    if not refs:
        return Result("escape-plan", SKIP, f"no escape_plan.refs in {lcfg.config_path(project).name}")
    pcb = Path(cfg["board"])
    if not pcb.is_file():
        return Result("escape-plan", FAIL, f"{pcb.name}: board not found")
    board = placement.load(pcb)
    details, bad, missing = [], [], []
    for ref in refs:
        if ref not in board.footprints:
            missing.append(ref)
            details.append(f"FAIL {ref}: not on the board")
            continue
        res = escapeplan.plan(cfg, ref, board)
        s = res["summary"]
        details.append(f"{'FAIL' if res['unescaped'] else 'PASS'} {ref}: {res['escaped']} escaped "
                       f"({s.get('via', 0)} via, {s.get('stub', 0)} stub), {s.get('existing', 0)} already routed, "
                       f"{s.get('pour', 0)} pour, {len(res['unescaped'])} unescaped")
        for r in res["pins"]:
            if r["kind"] == "unescaped":
                bad.append(f"{ref}.{r['pin']}")
                who = ", ".join(b.get("name") or f"{b['kind']} pin {b.get('pin', '')}" for b in r.get("blocking", [])[:3])
                details.append(f"FAIL {ref} pin {r['pin']} [{r['net']}]: {r['reason']}" + (f" ({who})" if who else ""))
    if bad or missing:
        return Result("escape-plan", FAIL,
                      f"{len(bad)} unescaped pin(s)" + (f", {len(missing)} part(s) missing" if missing else "")
                      + "; run `ohmai layout escape-plan` for placement suggestions", details)
    return Result("escape-plan", PASS, f"{len(refs)} part(s): every connected signal pin has an escape", details)
