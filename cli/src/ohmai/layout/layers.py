# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Routing layers, layer weights and project layer rules for handroute, why-blocked and reroute-region.

- `routing_layers`: `signal_layers` when the project sets it, otherwise every copper layer of the board
  (F.Cu, In1.Cu, ..., B.Cu), so inner layers are searched like outer ones.
- `layer_costs`: outer layers 1.0, inner signal layers `handroute.inner.cost` (default 3.0); `handroute.layer_cost` overrides any layer.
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


def routing_layers(cfg: dict, board_path=None, net: str | None = None) -> list[str]:
    """Layers the router and the flood fill may use.

    Layers named in `planes:` (for example GND=In1.Cu) are hard-forbidden for every net except
    the plane's own net, so signal routing cannot hop on a plane layer.
    """
    explicit = cfg.get("_signal_layers_explicit", True)
    if explicit and cfg.get("signal_layers"):
        names = list(cfg["signal_layers"])
    else:
        path = board_path or cfg.get("board")
        names = board_copper(path) if path else []
        copper = cfg.get("copper")
        if copper:
            names = [n for n in names if n in copper]
        names = names or list(cfg.get("signal_layers") or OUTER)
    banned = plane_forbidden_layers(cfg, net)
    if banned:
        names = [n for n in names if n not in banned]
    return names


def plane_forbidden_layers(cfg: dict, net: str | None = None) -> set[str]:
    """Inner plane layers (`planes:` values) that `net` must not be routed on.

    When `net` is omitted, every plane layer is returned (used as a hard obstacle for unknown nets).
    A plane's own net may still use its layer.
    """
    planes = cfg.get("planes") or {}
    owners: dict[str, set[str]] = {}
    for n, ly in planes.items():
        if isinstance(ly, str) and ly not in OUTER:
            owners.setdefault(ly, set()).add(str(n))
    return {ly for ly, nets in owners.items() if net is None or net not in nets}


def plane_layers(cfg: dict) -> set[str]:
    return {v for v in (cfg.get("planes") or {}).values() if isinstance(v, str)} - set(OUTER)


def plane_signal_copper(cfg: dict, board) -> dict[str, dict[str, float]]:
    """Existing copper of OTHER nets on each declared plane layer (`planes:`, e.g. GND=In1.Cu):
    {layer: {net: track mm}}. Legacy signal tracks there split the plane and block through vias."""
    out: dict[str, dict[str, float]] = {}
    planes = cfg.get("planes") or {}
    owner: dict[str, set[str]] = {}
    for n, ly in planes.items():
        owner.setdefault(str(ly), set()).add(str(n))
    for s in getattr(board, "segments", []) or []:
        ly = str(s.layer)
        if ly not in owner or s.net in owner[ly]:
            continue
        mm = math.dist((s.x0, s.y0), (s.x1, s.y1))
        row = out.setdefault(ly, {})
        row[s.net or "<no net>"] = row.get(s.net or "<no net>", 0.0) + mm
    return {ly: {n: round(v, 3) for n, v in sorted(row.items(), key=lambda kv: -kv[1])} for ly, row in out.items()}


def layer_costs(cfg: dict, layers: list[str], board=None) -> dict[int, float]:
    """Per-layer step multiplier: outer layers 1.0, inner signal layers `inner.cost` (default 3, so the router
    prefers outer layers), `layer_cost` overrides any layer."""
    hr = cfg.get("handroute") or {}
    inner = float((hr.get("inner") or {}).get("cost", 3.0))
    lc = hr.get("layer_cost") or {}
    return {i: float(lc.get(n, 1.0 if n in OUTER else inner)) for i, n in enumerate(layers)}


def rules(cfg: dict) -> list[dict]:
    return list(((cfg.get("handroute") or {}).get("layer_rules")) or [])


def _matches(pats, net: str | None) -> bool:
    if pats is None or net is None:
        return True
    if isinstance(pats, str):
        pats = [pats]
    return any(re.search(p, net or "") for p in pats)


def applies(rule: dict, net: str | None) -> bool:
    return _matches(rule.get("nets"), net)


def rule_name(rule: dict, k: int) -> str:
    return str(rule.get("name") or f"layer_rules[{k}]")


def rule_layers(rule: dict) -> list[str]:
    if isinstance(rule.get("layers"), list):
        return list(rule["layers"])
    return [rule["layer"]] if isinstance(rule.get("layer"), str) else []


def rule_box(rule: dict, board):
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
            xs = [p.box for p in (fp.pads or [])] or [(fp.x, fp.y, fp.x, fp.y)]
            cy = (min(b[0] for b in xs), min(b[1] for b in xs), max(b[2] for b in xs), max(b[3] for b in xs))
        return cy[0] - m, cy[1] - m, cy[2] + m, cy[3] + m
    return "all"


_rule_box = rule_box


def _clip_segment_to_box(x0: float, y0: float, x1: float, y1: float, box) -> float:
    """Length in mm of segment (x0, y0)-(x1, y1) lying inside box (bx0, by0, bx1, by1) or 'all'."""
    length = math.hypot(x1 - x0, y1 - y0)
    if box == "all":
        return length
    bx0, by0, bx1, by1 = box
    dx, dy = x1 - x0, y1 - y0
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x0 - bx0), (dx, bx1 - x0), (-dy, y0 - by0), (dy, by1 - y0)):
        if abs(p) < 1e-12:
            if q < 0.0:
                return 0.0
        else:
            t = q / p
            if p < 0.0:
                if t > t1:
                    return 0.0
                if t > t0:
                    t0 = t
            else:
                if t < t0:
                    return 0.0
                if t < t1:
                    t1 = t
    if t1 <= t0:
        return 0.0
    return length * (t1 - t0)


def violations(cfg: dict, board) -> list[dict]:
    """Existing track copper that breaks a `forbid: true` rule: [{rule, layer, net, mm}]."""
    out: dict[tuple, float] = {}
    for k, rule in enumerate(rules(cfg)):
        if not rule.get("forbid"):
            continue
        box = rule_box(rule, board)
        if box is None:
            continue
        r_layers = set(rule_layers(rule))
        for s in getattr(board, "segments", []) or []:
            if str(s.layer) not in r_layers or not applies(rule, s.net):
                continue
            clipped = _clip_segment_to_box(s.x0, s.y0, s.x1, s.y1, box)
            if clipped > 0.0:
                key = (rule_name(rule, k), str(s.layer), s.net or "<no net>")
                out[key] = out.get(key, 0.0) + clipped
    return [{"rule": r, "layer": ly, "net": n, "mm": round(mm, 3)} for (r, ly, n), mm in sorted(out.items())]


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
    banned = plane_forbidden_layers(cfg, net)
    if banned:
        ob = O.Obstacle(start_oid + 50, "layer_rule", net=None, geom={"rule": "plane"})
        for li, name in enumerate(layers):
            if name in banned:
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
    if (hr.get("pour_area_cost", 8.0) == "forbid") and board is not None:
        for k, (ly, zn, area) in enumerate(pour_areas(cfg, board, net, layers)):
            m = _area_mask(g, area)
            if m.any():
                ob = O.Obstacle(start_oid + 500 + k, "layer_rule", geom={"rule": f"pour area {zn} {ly}"})
                ob.masks.append((layers.index(ly), 0, 0, m))
                out.append(ob)
    return out


def rule_penalty(cfg: dict, board, net: str, layers: list[str], g):
    """Per-cell A* penalty (mm per step) for `layer_rules` entries with `cost: N` and other nets' inner-layer pour
    areas (`pour_area_cost`), or None."""
    hr = cfg.get("handroute") or {}
    pen = None
    pac = hr.get("pour_area_cost", 8.0)
    if board is not None and pac and pac != "forbid":
        for li, m in pour_area_masks(cfg, board, net, layers, g).items():
            if pen is None:
                pen = {i: np.zeros((g.ny, g.nx)) for i in range(len(layers))}
            pen[li][m] += (float(pac) - 1.0) * g.res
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


def pour_areas(cfg: dict, board, net: str, layers: list[str]) -> list[tuple[str, str, object]]:
    """(layer, pour net, shapely area) for other nets' pours on inner non-plane routing layers: the convex hull of
    the zone's fill (or outline). Layers named by a layer_rule are left to that rule."""
    from shapely.geometry import MultiPoint

    hr = cfg.get("handroute") or {}
    if not hr.get("pour_area_cost", 8.0):
        return []
    # Only a whole-layer rule that applies to this net overrides pour_area_cost on that layer;
    # a scoped box/ref or different-net rule leaves pour_area_cost active elsewhere on the layer.
    ruled = {
        ly
        for r in hr.get("layer_rules") or []
        if r.get("box") is None and not r.get("ref") and _matches(r.get("nets"), net)
        for ly in rule_layers(r)
    }
    planes = plane_layers(cfg)
    pts: dict[tuple[str, str], list] = {}
    for z in getattr(board, "zones", []) or []:
        if (not z.net or z.net == net or z.layer in OUTER or z.layer not in layers or z.layer in ruled
                or z.layer in planes or not z.polygon):
            continue
        pts.setdefault((z.layer, z.net), []).extend(z.polygon)
    out = []
    for (ly, zn), p in sorted(pts.items()):
        hull = MultiPoint(p).convex_hull
        if hull.area > 0:
            out.append((ly, zn, hull))
    return out


def _area_mask(g, area):
    import shapely

    x0, y0, x1, y1 = area.bounds
    ix0, iy0 = max(0, int((x0 - g.x0) / g.res)), max(0, int((y0 - g.y0) / g.res))
    ix1, iy1 = min(g.nx - 1, int((x1 - g.x0) / g.res)), min(g.ny - 1, int((y1 - g.y0) / g.res))
    m = np.zeros((g.ny, g.nx), dtype=bool)
    if ix1 < ix0 or iy1 < iy0:
        return m
    xs = g.x0 + (np.arange(ix0, ix1 + 1) + 0.5) * g.res
    ys = g.y0 + (np.arange(iy0, iy1 + 1) + 0.5) * g.res
    xx, yy = np.meshgrid(xs, ys)
    m[iy0:iy1 + 1, ix0:ix1 + 1] = shapely.contains_xy(area, xx, yy)
    return m


def pour_area_masks(cfg: dict, board, net: str, layers: list[str], g) -> dict[int, np.ndarray]:
    """Layer index -> cells inside another net's inner-layer pour area."""
    out: dict[int, np.ndarray] = {}
    for ly, _zn, area in pour_areas(cfg, board, net, layers):
        li = layers.index(ly)
        m = _area_mask(g, area)
        out[li] = (out[li] | m) if li in out else m
    return out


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
