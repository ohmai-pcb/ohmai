# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Routing layers, layer weights and project layer rules for handroute, why-blocked and reroute-region.

- `routing_layers`: `signal_layers` when the project sets it, otherwise every copper layer of the board
  (F.Cu, In1.Cu, ..., B.Cu), so inner layers are searched like outer ones.
- `layer_costs`: equal weight by default; `handroute.inner.cost` / `handroute.layer_cost` change it.
- project rules: `handroute.no_inner` (net regexes kept off inner layers), `handroute.layer_rules` (forbid a layer, or
  make it costlier, inside a box / part courtyard, optionally only for some nets) and `handroute.inner.max_run`
  (longest single run on a dedicated plane layer, checked on every path: an inner-plane jog, not a plane split).
Forbidden areas are raster obstacles (`kind: layer_rule`), so the flood fill respects them too; costs only steer
the A*.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import numpy as np

OUTER = ("F.Cu", "B.Cu")


def _order(name: str) -> tuple:
    if name == "F.Cu":
        return (0, 0)
    if name == "B.Cu":
        return (2, 0)
    m = re.match(r"In(\d+)\.Cu$", name)
    return (1, int(m.group(1)) if m else 99)


def board_copper(path) -> list[str]:
    from . import dsn_layers

    try:
        names = list(dsn_layers.board_layers(Path(path)))
    except (OSError, ValueError):
        names = []
    return sorted(names, key=_order)


def routing_layers(cfg: dict, board_path=None) -> list[str]:
    """Layers the router and the flood fill may use."""
    explicit = cfg.get("_signal_layers_explicit", True)
    if explicit and cfg.get("signal_layers"):
        return list(cfg["signal_layers"])
    path = board_path or cfg.get("board")
    names = board_copper(path) if path else []
    copper = cfg.get("copper")
    if copper:
        names = [n for n in names if n in copper]
    return names or list(cfg.get("signal_layers") or OUTER)


def plane_layers(cfg: dict) -> set[str]:
    return {v for v in (cfg.get("planes") or {}).values() if isinstance(v, str)} - set(OUTER)


def layer_costs(cfg: dict, layers: list[str]) -> dict[int, float]:
    hr = cfg.get("handroute") or {}
    inner = float((hr.get("inner") or {}).get("cost", 1.0))
    lc = hr.get("layer_cost") or {}
    return {i: float(lc.get(n, 1.0 if n in OUTER else inner)) for i, n in enumerate(layers)}


def _matches(pats, net: str) -> bool:
    if pats is None:
        return True
    if isinstance(pats, str):
        pats = [pats]
    return any(re.search(p, net or "") for p in pats)


def _rule_box(rule: dict, board):
    m = float(rule.get("margin") or 0.0)
    if rule.get("box") is not None:
        x0, y0, x1, y1 = (float(v) for v in rule["box"])
        return min(x0, x1) - m, min(y0, y1) - m, max(x0, x1) + m, max(y0, y1) + m
    if rule.get("ref"):
        fp = board.footprints.get(rule["ref"])
        if fp is None:
            return None
        cy = fp.courtyard or (min(p.box[0] for p in fp.pads), min(p.box[1] for p in fp.pads),
                              max(p.box[2] for p in fp.pads), max(p.box[3] for p in fp.pads))
        return cy[0] - m, cy[1] - m, cy[2] + m, cy[3] + m
    return "all"


def rule_obstacles(cfg: dict, board, net: str, layers: list[str], g, start_oid: int = 100000) -> list:
    """Raster obstacles for `no_inner` and `layer_rules` entries with `forbid: true` that apply to `net`."""
    from . import obstacles as O

    hr = cfg.get("handroute") or {}
    out = []
    full = (0, 0, np.ones((g.ny, g.nx), dtype=bool))
    if _matches(hr.get("no_inner") or [], net) and hr.get("no_inner"):
        ob = O.Obstacle(start_oid, "layer_rule", net=None, geom={"rule": "no_inner"})
        for li, name in enumerate(layers):
            if name not in OUTER:
                ob.masks.append((li, *full))
        if ob.masks:
            out.append(ob)
    for k, rule in enumerate(hr.get("layer_rules") or []):
        if not rule.get("forbid") or not _matches(rule.get("nets"), net):
            continue
        box = _rule_box(rule, board)
        if box is None:
            continue
        m = full if box == "all" else O.rect_mask(g, *box)
        if m is None:
            continue
        ob = O.Obstacle(start_oid + 1 + k, "layer_rule", geom={"rule": rule.get("name") or f"layer_rules[{k}]"})
        for li, name in enumerate(layers):
            if name in rule["layers"]:
                ob.masks.append((li, *m))
        if ob.masks:
            out.append(ob)
    return out


def rule_penalty(cfg: dict, board, net: str, layers: list[str], g):
    """Per-cell A* penalty (mm per step) for `layer_rules` entries with `cost: N`, or None."""
    hr = cfg.get("handroute") or {}
    pen = None
    for rule in hr.get("layer_rules") or []:
        if rule.get("forbid") or "cost" not in rule or not _matches(rule.get("nets"), net):
            continue
        box = _rule_box(rule, board)
        if box is None:
            continue
        extra = (float(rule["cost"]) - 1.0) * g.res
        for li, name in enumerate(layers):
            if name not in rule["layers"]:
                continue
            if pen is None:
                pen = {i: np.zeros((g.ny, g.nx)) for i in range(len(layers))}
            if box == "all":
                pen[li] += extra
            else:
                ix0, iy0 = g.cell(box[0], box[1])
                ix1, iy1 = g.cell(box[2], box[3])
                pen[li][max(0, iy0):max(0, iy1 + 1), max(0, ix0):max(0, ix1 + 1)] += extra
    return pen


def run_violations(cfg: dict, layers: list[str], runs) -> list[str]:
    """`runs` = [(layer index, [(x, y), ...])]: runs on a dedicated plane layer longer than inner.max_run."""
    limit = float(((cfg.get("handroute") or {}).get("inner") or {}).get("max_run") or 0.0)
    planes = plane_layers(cfg)
    if limit <= 0 or not planes:
        return []
    out = []
    for li, pts in runs:
        name = layers[li]
        if name not in planes:
            continue
        length = sum(math.dist(a, b) for a, b in zip(pts, pts[1:], strict=False))
        if length > limit + 1e-6:
            out.append(f"{length:.2f} mm run on plane layer {name} (inner.max_run {limit:.2f} mm)")
    return out
