# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Rip-and-rehome primitives shared by why-blocked (skip sets, move + reroute) and reroute-region.

Everything works on in-memory board edits (`edited`): copper is dropped, added or parts moved on a shallow copy,
then `connect` re-routes a net with the router's own raster and A* until its island count is back to a target.
A removed item counts as rehomed only when `connect` succeeds for its net with every earlier new path (the target
net's path included) in place as foreign copper.
"""

from __future__ import annotations

import copy
import math

from . import grid as grid_mod
from . import placement as L


def edited(board, *, drop=(), add_tracks=(), add_vias=(), moves=()):
    """Shallow board copy with copper objects in `drop` removed, fresh copper dicts added and parts moved
    (`moves` = [(ref, x, y)]). The input board is never changed."""
    out = copy.copy(board)
    gone = {id(o) for o in drop}
    out.segments = [s for s in board.segments if id(s) not in gone] + [
        L.Track(t["net"], t["layer"], float(t["x0"]), float(t["y0"]), float(t["x1"]), float(t["y1"]),
                float(t["width"])) for t in add_tracks]
    out.vias = [v for v in board.vias if id(v) not in gone] + [
        L.Via(float(v["x"]), float(v["y"]), float(v["size"]), v["net"], float(v["drill"])) for v in add_vias]
    out.tracks = [(s.net, s.layer) for s in out.segments]
    if moves:
        out.footprints = dict(board.footprints)
        for ref, x, y in moves:
            out.footprints[ref] = copy.deepcopy(board.footprints[ref])
            L.move(out, ref, float(x), float(y))
    return out


def bbox(points, margin: float = 0.0):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return (min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin)


def obj_points(o) -> list[tuple[float, float]]:
    if hasattr(o, "x0"):
        return [(o.x0, o.y0), (o.x1, o.y1)]
    if hasattr(o, "box"):
        return [(o.box[0], o.box[1]), (o.box[2], o.box[3])]
    return [(o.x, o.y)]


def describe_obj(o) -> dict:
    if hasattr(o, "x0"):
        return {"kind": "track", "net": o.net, "layer": o.layer, "from": [round(o.x0, 4), round(o.y0, 4)],
                "to": [round(o.x1, 4), round(o.y1, 4)], "width": o.width}
    return {"kind": "via", "net": o.net, "at": [round(o.x, 4), round(o.y, 4)], "size": o.d,
            "drill": getattr(o, "drill", 0.0)}


def via_stubs(board, via, max_len: float) -> list:
    """Same-net tracks ending on the via that are no longer than max_len (they go with the via)."""
    r = via.d / 2 + 1e-3
    out = []
    for s in board.segments:
        if s.net != via.net or math.dist((s.x0, s.y0), (s.x1, s.y1)) > max_len + 1e-9:
            continue
        if math.dist((s.x0, s.y0), (via.x, via.y)) <= r or math.dist((s.x1, s.y1), (via.x, via.y)) <= r:
            out.append(s)
    return out


def attached_copper(board, ref: str, reach: float = 2.0) -> list:
    """Copper that leaves the part's pads: same-net track chains up to `reach` mm from the pad, plus a via the
    chain ends on. Moving the part strands this copper; move + reroute rips and re-routes it."""
    fp = board.footprints[ref]
    out: list = []
    seen: set[int] = set()
    for p in fp.pads:
        if not p.net:
            continue
        b = L.grow(p.box, 0.01)
        frontier = []
        for s in board.segments:
            if s.net != p.net or id(s) in seen:
                continue
            for (ax, ay), (bx, by) in (((s.x0, s.y0), (s.x1, s.y1)), ((s.x1, s.y1), (s.x0, s.y0))):
                if b[0] <= ax <= b[2] and b[1] <= ay <= b[3]:
                    frontier.append((s, (bx, by), math.dist((ax, ay), (bx, by))))
                    break
        for v in board.vias:
            if v.net == p.net and b[0] <= v.x <= b[2] and b[1] <= v.y <= b[3] and id(v) not in seen:
                seen.add(id(v))
                out.append(v)
        while frontier:
            s, end, run = frontier.pop()
            if id(s) in seen:
                continue
            seen.add(id(s))
            out.append(s)
            via = next((v for v in board.vias if v.net == s.net and math.dist((v.x, v.y), end) <= v.d / 2 + 1e-3),
                       None)
            if via is not None:
                if id(via) not in seen:
                    seen.add(id(via))
                    out.append(via)
                continue
            if any(q.net == s.net and math.dist((q.x, q.y), end) < 1e-3 for q in board.pads()):
                continue
            if run >= reach:
                continue
            for t in board.segments:
                if t.net != s.net or id(t) in seen:
                    continue
                for a, c in (((t.x0, t.y0), (t.x1, t.y1)), ((t.x1, t.y1), (t.x0, t.y0))):
                    if math.dist(a, end) < 1e-3:
                        frontier.append((t, c, run + math.dist(a, c)))
                        break
    return out


def islands_in(cfg: dict, board, net: str, window=None) -> int:
    from shapely.geometry import box

    from . import layers as layers_mod
    from . import steps as S

    items = S._handroute_copper_items(board, net, layers_mod.routing_layers(cfg))
    if window is not None:
        wb = box(*window)
        items = [it for it in items if any(sh.intersects(wb) for sh in it[1].values())]
    return len(S._handroute_islands(items)) if items else 0


def find_path(sc, start, goal, *, free=None, viaok=None, budget=None):
    """A* cell path between island sets of a Scene, on its current raster (or the given free / viaok)."""
    from . import layers as layers_mod

    g = sc.g
    free = sc.free if free is None else free
    viaok = sc.viaok if viaok is None else viaok
    starts = set().union(*(sc.raw_terminals[i] for i in start))
    goals = set().union(*(sc.raw_terminals[i] for i in goal))
    starts = {c for c in starts if free[c[0]][c[1], c[2]]}
    goals = {c for c in goals if free[c[0]][c[1], c[2]]}
    if not starts or not goals:
        return None
    hr = sc.cfg.get("handroute") or {}
    rules = sc.rules
    cost = layers_mod.layer_costs(sc.cfg, sc.layers)
    pen = layers_mod.rule_penalty(sc.cfg, sc.board, sc.net, sc.layers, g)
    via_cost = float(hr.get("via_cost", 1.6))
    pitch = grid_mod.via_pitch_cells(sc.via_h, float(rules.get("hole_hole", rules.get("hole_to_hole", 0.25))), g.res)
    kw = {"pen": pen, "max_expand": int(hr.get("max_expand", 2_500_000)), "budget": budget}
    path = grid_mod.astar(free, viaok, starts, goals, sc.layer_idxs, cost, g.res, via_cost, pitch, **kw)
    planes = [i for i, n in enumerate(sc.layers) if n in layers_mod.plane_layers(sc.cfg)]
    if path and planes and layers_mod.run_violations(sc.cfg, sc.layers, grid_mod.simplify(path, g.xy)):
        import numpy as np

        nop = {li: (np.zeros_like(a) if li in planes else a) for li, a in free.items()}
        path = grid_mod.astar(nop, viaok, starts, goals, sc.layer_idxs, cost, g.res, via_cost, pitch, **kw)
    return path


def path_copper(sc, path, net: str | None = None) -> tuple[list[dict], list[dict]]:
    """Cell path -> fresh track / via dicts (obstacles.build `fresh_*` and `edited` format)."""
    net = net or sc.net
    runs = grid_mod.simplify(path, sc.g.xy)
    segs, vias = grid_mod.runs_to_segments(runs)
    tracks = [{"net": net, "layer": sc.layers[li], "x0": round(a[0], 4), "y0": round(a[1], 4),
               "x1": round(b[0], 4), "y1": round(b[1], 4), "width": round(sc.track_w, 4)}
              for li, a, b in segs if math.dist(a, b) > 1e-6]
    vs = [{"net": net, "x": round(p[0], 4), "y": round(p[1], 4), "size": sc.via_d, "drill": sc.via_h} for p in vias]
    return tracks, vs


def copper_length(tracks) -> float:
    return round(sum(math.dist((t["x0"], t["y0"]), (t["x1"], t["y1"])) for t in tracks), 3)


def connect(cfg: dict, board, net: str, *, window=None, fresh_tracks=(), fresh_vias=(), target: int = 1,
            max_paths: int = 6, track_w: float | None = None, budget=None) -> dict:
    """Route `net` (inside `window`, if given) until it has at most `target` islands there. Returns
    {ok, islands_before, islands_after, tracks, vias, length_mm}; new copper is not written anywhere."""
    from .blocked import Scene

    b = board
    tracks: list[dict] = []
    vias: list[dict] = []
    before = None
    n = 0
    for _ in range(max_paths + 1):
        sc = Scene(cfg, b, net, track_w=track_w, fresh_tracks=fresh_tracks, fresh_vias=fresh_vias, window=window)
        n = len(sc.islands)
        before = n if before is None else before
        if n <= target:
            return {"ok": True, "net": net, "islands_before": before, "islands_after": n, "tracks": tracks,
                    "vias": vias, "length_mm": copper_length(tracks)}
        if sc.g is None:
            break
        group_of = {i: k for k, grp in enumerate(sc.groups()) for i in grp}
        sizes: dict[int, int] = {}
        for k in group_of.values():
            sizes[k] = sizes.get(k, 0) + 1
        order = sorted((i for i in range(n) if sizes[group_of[i]] > 1 and sc.raw_terminals[i]),
                       key=lambda i: (len(sc.islands[i]), i))
        path = None
        for i in order:
            others = [j for j in range(n) if j != i and group_of[j] == group_of[i]]
            path = find_path(sc, [i], others, budget=budget)
            if path:
                break
        if not path:
            break
        t, v = path_copper(sc, path, net)
        tracks += t
        vias += v
        b = edited(b, add_tracks=t, add_vias=v)
    return {"ok": False, "net": net, "islands_before": before, "islands_after": n, "tracks": tracks, "vias": vias,
            "length_mm": copper_length(tracks)}
