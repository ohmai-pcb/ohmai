# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""layer-rules: existing track copper that breaks a `handroute.layer_rules` entry with `forbid: true`
(hardware/layout.yaml). Also reports the configured rules, so `cost: N` rules are visible."""
from __future__ import annotations

from ohmai.checks import FAIL, PASS, SKIP, Result, register
from ohmai.project import Project

NAME = "layer-rules"


@register(NAME, "Existing track copper on a layer forbidden by layout.yaml handroute.layer_rules (forbid: true), "
                "inside the rule's box / part area and for the rule's nets")
def layer_rules_check(project: Project, opts: dict) -> Result:
    from ohmai.layout import config as lcfg
    from ohmai.layout import layerrules

    try:
        cfg = lcfg.load(project)
    except lcfg.ConfigError as e:
        return Result(NAME, FAIL, f"layout config: {e}")
    except Exception as e:  # noqa: BLE001
        return Result(NAME, FAIL, f"layout config: {e}")
    rules = layerrules.rules(cfg)
    if not rules:
        return Result(NAME, SKIP, "no handroute.layer_rules in the layout config")
    if not project.pcb.is_file():
        return Result(NAME, SKIP, f"{project.pcb} not found")
    from ohmai.layout import placement as L

    board = L.load(project.pcb)
    bad = layerrules.violations(cfg, board)
    listed = []
    for k, r in enumerate(rules):
        kind = "forbid" if r.get("forbid") else f"cost {r.get('cost')}"
        listed.append(f"{layerrules.rule_name(r, k)}: {', '.join(layerrules.rule_layers(r))} ({kind})")
    details = [f"{b['rule']}: {b['net']} has {b['mm']} mm of track on {b['layer']}" for b in bad] + listed
    summary = f"{len(rules)} layer rule(s), {len(bad)} forbidden-layer violation(s)"
    sev = str(((project.config.get("checks") or {}).get("layer_rules") or {}).get("severity", "warn")).lower()
    from ohmai.checks import WARN
    return Result(NAME, (FAIL if sev == "fail" else WARN) if bad else PASS, summary, details)
