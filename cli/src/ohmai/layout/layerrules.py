# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Project layer rules: `handroute.layer_rules` in hardware/layout.yaml.

A rule is a mapping:
    - {name: "...", layers: [In2.Cu], box: [x0, y0, x1, y1], forbid: true}
    - {name: "...", layers: [In1.Cu], ref: U1, margin: 2.0, cost: 4}
    - {name: "...", layers: [B.Cu], nets: "^SIG$", forbid: true}
`forbid: true` blocks the listed layers in the area for the hand router; `cost: N` makes them more expensive
(a per-cell penalty of (N - 1) * grid resolution). The area is `box`, the courtyard of `ref` grown by `margin`,
or the whole board. `nets` (regex or list of regexes) limits the rule to matching nets. `layer: X` is accepted
for `layers: [X]`. This is the same syntax the layout autonomy work uses, including the older `cost` form.
"""
from __future__ import annotations

import re


def rules(cfg: dict) -> list[dict]:
    return list(((cfg.get("handroute") or {}).get("layer_rules")) or [])


def applies(rule: dict, net: str | None) -> bool:
    pats = rule.get("nets")
    if pats is None or net is None:
        return True
    if isinstance(pats, str):
        pats = [pats]
    return any(re.search(p, net or "") for p in pats)


def rule_name(rule: dict, k: int) -> str:
    return str(rule.get("name") or f"layer_rules[{k}]")


def rule_box(rule: dict, board) -> tuple[float, float, float, float] | None | str:
    """(x0, y0, x1, y1), 'all' for the whole board, or None when the referenced part is not on the board."""
    m = float(rule.get("margin") or 0.0)
    if rule.get("box") is not None:
        x0, y0, x1, y1 = (float(v) for v in rule["box"])
        return min(x0, x1) - m, min(y0, y1) - m, max(x0, x1) + m, max(y0, y1) + m
    if rule.get("ref"):
        fp = (getattr(board, "footprints", {}) or {}).get(rule["ref"])
        if fp is None:
            return None
        cy = fp.courtyard
        if cy is None:
            xs = [p.box for p in fp.pads] or [(fp.x, fp.y, fp.x, fp.y)]
            cy = (min(b[0] for b in xs), min(b[1] for b in xs), max(b[2] for b in xs), max(b[3] for b in xs))
        return cy[0] - m, cy[1] - m, cy[2] + m, cy[3] + m
    return "all"


def rule_layers(rule: dict) -> list[str]:
    if isinstance(rule.get("layers"), list):
        return list(rule["layers"])
    return [rule["layer"]] if isinstance(rule.get("layer"), str) else []


def _seg_hits_box(x0, y0, x1, y1, box) -> bool:
    if box == "all":
        return True
    bx0, by0, bx1, by1 = box
    # segment bounding box overlaps the rule box (conservative for diagonal tracks)
    return not (max(x0, x1) < bx0 or min(x0, x1) > bx1 or max(y0, y1) < by0 or min(y0, y1) > by1)


def violations(cfg: dict, board) -> list[dict]:
    """Existing track copper that breaks a `forbid: true` rule: [{rule, layer, net, mm}]."""
    out: dict[tuple, float] = {}
    for k, rule in enumerate(rules(cfg)):
        if not rule.get("forbid"):
            continue
        box = rule_box(rule, board)
        if box is None:
            continue
        layers = set(rule_layers(rule))
        for s in getattr(board, "segments", []) or []:
            if str(s.layer) not in layers or not applies(rule, s.net):
                continue
            if _seg_hits_box(s.x0, s.y0, s.x1, s.y1, box):
                key = (rule_name(rule, k), str(s.layer), s.net or "<no net>")
                out[key] = out.get(key, 0.0) + ((s.x1 - s.x0) ** 2 + (s.y1 - s.y0) ** 2) ** 0.5
    return [{"rule": r, "layer": ly, "net": n, "mm": round(mm, 3)} for (r, ly, n), mm in sorted(out.items())]


def apply_to_search(cfg: dict, board, net: str, layers: list[str], g, free: dict, np) -> dict | None:
    """Block forbidden cells in `free` (per layer index) and return a per-cell penalty dict for cost rules, or None."""
    pen = None
    for rule in rules(cfg):
        if not applies(rule, net):
            continue
        box = rule_box(rule, board)
        if box is None:
            continue
        idx = [i for i, n in enumerate(layers) if n in rule_layers(rule)]
        if not idx:
            continue
        if box == "all":
            mask = np.ones((g.ny, g.nx), dtype=bool)
        else:
            xs = g.x0 + (np.arange(g.nx) + 0.5) * g.res
            ys = g.y0 + (np.arange(g.ny) + 0.5) * g.res
            mask = ((ys[:, None] >= box[1]) & (ys[:, None] <= box[3])
                    & (xs[None, :] >= box[0]) & (xs[None, :] <= box[2]))
        if rule.get("forbid"):
            for i in idx:
                free[i] &= ~mask
        elif "cost" in rule:
            extra = (float(rule["cost"]) - 1.0) * g.res
            if pen is None:
                pen = {i: np.zeros((g.ny, g.nx)) for i in range(len(layers))}
            for i in idx:
                pen[i][mask] += extra
    return pen
