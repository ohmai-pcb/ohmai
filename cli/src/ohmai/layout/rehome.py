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
from contextlib import contextmanager

from . import grid as grid_mod
from . import placement as L

# Wall-clock / expansion budget shared by every A* call of one command (why-blocked net, reroute-region run).
_BUDGET: list = []


@contextmanager
def budget_scope(seconds: float, max_expand: int = 20_000_000, per_search: int | None = None, reuse: bool = False):
    """Every find_path inside the block shares one SearchBudget (wall clock + total A* expansions; `per_search`
    caps one A* call). reuse=True keeps an enclosing budget instead (why-blocked inside reroute-region)."""
    if reuse and _BUDGET:
        yield _BUDGET[-1]
        return
    b = grid_mod.SearchBudget(seconds=max(0.1, float(seconds)), max_expand=max(1, int(max_expand)),
                              max_searches=10**9)
    b.per_search = int(per_search) if per_search else None
    b.seconds = float(seconds)
    _BUDGET.append(b)
    try:
        yield b
    finally:
        _BUDGET.pop()


def current_budget():
    return _BUDGET[-1] if _BUDGET else None


def budget_report(b) -> dict:
    import time as _t

    left = b.deadline - _t.monotonic()
    return {"seconds": round(getattr(b, "seconds", 0.0), 1), "used_s": round(getattr(b, "seconds", 0.0) - max(0.0, left), 1),
            "expanded": b.expanded, "max_expand": b.max_expand, "hit": b.reason}


def out_of_budget() -> str | None:
    """'time_budget' / 'expansion_budget' once the active budget is spent, else None."""
    b = current_budget()
    return b.reason if b is not None else None


def edited(board, *, drop=(), add_tracks=(), add_vias=(), moves=()):
    """Shallow board copy with copper objects in `drop` removed, fresh copper dicts added and parts moved
    (`moves` = [(ref, x, y[, rotation])], rotation absolute degrees or r90/r180/r270). The input board is never
    changed."""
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
        for mv in moves:
            ref, x, y = mv[:3]
            rot = mv[3] if len(mv) > 3 else None
            out.footprints[ref] = copy.deepcopy(board.footprints[ref])
            if isinstance(rot, str):
                rot = L.resolve_rotation(board.footprints[ref].rot, rot)
            L.move(out, ref, float(x), float(y), None if rot is None else float(rot))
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

    items = S._handroute_copper_items(board, net, layers_mod.routing_layers(cfg, net=net))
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
    import numpy as np

    budget = budget if budget is not None else current_budget()
    if budget is not None and budget.reason:
        return None
    hr = sc.cfg.get("handroute") or {}
    rules = sc.rules
    cost = layers_mod.layer_costs(sc.cfg, sc.layers, board=sc.board)
    pen = layers_mod.rule_penalty(sc.cfg, sc.board, sc.net, sc.layers, g)
    via_cost = float(hr.get("via_cost", 1.6))
    pitch = grid_mod.via_pitch_cells(sc.via_h, float(rules.get("hole_hole", rules.get("hole_to_hole", 0.25))), g.res)
    per_search = int(getattr(budget, "per_search", None) or hr.get("max_expand", 2_500_000))
    kw = {"max_expand": per_search, "budget": budget}
    planes = [i for i, n in enumerate(sc.layers) if n in layers_mod.plane_layers(sc.cfg)]

    def run(fr, pn, cap, fn=None):
        fn = fn or grid_mod.astar_bidir
        p = fn(fr, viaok, starts, goals, sc.layer_idxs, cost, g.res, via_cost, pitch, pen=pn,
               **{**kw, "max_expand": cap})
        if p and planes and layers_mod.run_violations(sc.cfg, sc.layers, grid_mod.simplify(p, g.xy)):
            nop = {li: (np.zeros_like(a) if li in planes else a) for li, a in fr.items()}
            p = fn(nop, viaok, starts, goals, sc.layer_idxs, cost, g.res, via_cost, pitch, pen=pn,
                   **{**kw, "max_expand": cap})
        return p

    def corridor(fr, pn, cap):
        """Coarse (2x) search, then a fine search in a dilated corridor around that path."""
        factor = 2
        ny, nx = viaok.shape
        if ny < 40 or nx < 40:
            return None
        cy, cx = ny // factor, nx // factor
        if cy < 8 or cx < 8:
            return None

        def down(a):
            b = a[:cy * factor, :cx * factor].reshape(cy, factor, cx, factor)
            return b.all(axis=(1, 3))

        cfr = {li: down(a) for li, a in fr.items()}
        # Map start/goal cells onto the coarse grid; skip if a terminal sits only in a mixed block.
        def cmap(cells):
            out = set()
            for l_, y, x in cells:
                yy, xx = y // factor, x // factor
                if yy < cy and xx < cx and cfr[l_][yy, xx]:
                    out.add((l_, yy, xx))
            return out
        cs, cg = cmap(starts), cmap(goals)
        if not cs or not cg:
            return None
        cpen = None
        if pn is not None:
            cpen = {li: pn[li][:cy * factor, :cx * factor].reshape(cy, factor, cx, factor).max(axis=(1, 3))
                    for li in pn}
        cvia = down(viaok)
        coarse = grid_mod.astar_bidir(cfr, cvia, cs, cg, sc.layer_idxs, cost, g.res * factor, via_cost,
                                      max(1.0, pitch / factor), pen=cpen,
                                      **{**kw, "max_expand": max(1, cap // 8)})
        if not coarse or (budget is not None and budget.reason):
            return None
        band = 4  # fine cells of slack around the coarse path
        mask = np.zeros((ny, nx), dtype=bool)
        for _l, y, x in coarse:
            y0, x0 = y * factor, x * factor
            mask[max(0, y0 - band):min(ny, y0 + factor + band),
                 max(0, x0 - band):min(nx, x0 + factor + band)] = True
        sub = {li: (a & mask) for li, a in fr.items()}
        if not any(sub[c[0]][c[1], c[2]] for c in starts) or not any(sub[c[0]][c[1], c[2]] for c in goals):
            return None
        return run(sub, pn, cap)

    # Cheap layers first: only the cheapest layers and no penalised (costed-rule) cells. Costed layers and regions
    # are searched only when that finds no path, so a costed area never floods the open set of an easy route.
    cmin = min(cost.values()) if cost else 1.0
    cheap = {li: a for li, a in free.items() if cost.get(li, 1.0) <= cmin + 1e-9}
    if pen is not None:
        cheap = {li: (a & ~(pen[li] > 0) if li in pen else a) for li, a in cheap.items()}
    costed = len(cheap) < len(free) or pen is not None
    if costed:
        sub = {li: (cheap[li] if li in cheap else np.zeros_like(a)) for li, a in free.items()}
        if any(sub[c[0]][c[1], c[2]] for c in starts) and any(sub[c[0]][c[1], c[2]] for c in goals):
            path = run(sub, None, max(1, per_search // 4))
            if path:
                return path
            if budget is not None and budget.reason:
                return None
    path = corridor(free, pen, per_search)
    if path:
        return path
    if budget is not None and budget.reason:
        return None
    return run(free, pen, per_search)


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
        if out_of_budget():
            break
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
            "length_mm": copper_length(tracks), **({"budget_hit": out_of_budget()} if out_of_budget() else {})}


def layer_lengths(tracks) -> dict[str, float]:
    """Track length per copper layer, mm."""
    out: dict[str, float] = {}
    for t in tracks:
        out[t["layer"]] = out.get(t["layer"], 0.0) + math.hypot(t["x1"] - t["x0"], t["y1"] - t["y0"])
    return {k: round(v, 3) for k, v in sorted(out.items())}
