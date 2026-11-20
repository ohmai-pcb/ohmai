# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Blocked-route diagnosis and small unblock moves (`ohmai layout why-blocked`, handroute `blocked`).

When the handroute A* cannot join two copper islands of a net, this module says why and what would fix it:

1. Rebuild the obstacle raster the router used (`obstacles.build`) and label the reachable regions (4-connected per
   layer, joined through via-legal cells; the A* never squeezes diagonally between two blocked corners, so
   4-connectivity is exact for it).
2. Pick the closest disconnected island pair (or the one named by `--from/--to`), find the blocked cells on the
   border of each side's reachable region ("frontier") nearest the other side, and name the obstacles covering
   them: via packing / foreign via, foreign track, pad, net-class clearance, zone / keepout, board edge.
3. Try the smallest unblocks and keep only those that a reachability re-check confirms: rehome one foreign via or
   track segment (or a pair of them when no single one is enough), or move one part by a small cardinal vector
   (passives only by default).
4. Sort each candidate into an autonomy band (`layout.yaml` `autonomous_moves`): agent work, in-band (the agent may
   apply it and log a decision), or an owner question.

Read-only on the board; `apply_unblock` writes only through `ohmai layout apply-changes` (native refill/DRC with
rollback) unless the caller asks for the local-only path.
"""

from __future__ import annotations

import copy
import json
import math
import re
import shutil
import subprocess
from datetime import date, datetime
from pathlib import Path

import numpy as np

from . import grid as grid_mod
from . import obstacles as O
from . import placement as L

DIRECTIONS = (("+x", 1, 0), ("-x", -1, 0), ("+y", 0, 1), ("-y", 0, -1))
DEFAULT_STEPS = (0.25, 0.5, 0.75)
NOT_CONSIDERED = ["three or more obstacles at once", "a part move combined with a reroute", "part rotations", "clearance exceptions / rule waivers",
                  "via-in-pad", "net-class or via size changes"]
AGENT_OPTIONS = ["regional rip-up: rip the nets of the listed blockers inside the frontier window, route this net "
                 "first, then re-route the ripped nets (handroute --nets)",
                 "re-run with --include-ics to see IC moves (out of band: owner question)",
                 "check the other island pairs with --from/--to (a different pair may be open)"]
NOTE = ("Reachability is a flood fill over the router's own obstacle raster at the narrowest width the router "
        "tries; it ignores the A* budget and the spacing between the route's own vias, so 'reachable' means "
        "budget, width or own-via pitch, not foreign copper.")


# ---------------------------------------------------------------- connectivity
def _reservations(cfg: dict) -> list[dict]:
    from . import escapeplan

    return escapeplan.load_reservations(cfg)


def label(free: dict, viaok: np.ndarray) -> np.ndarray:
    """Component label per (layer, y, x); -1 where blocked. Run-length union-find (no scipy)."""
    lis = sorted(free)
    ny, nx = viaok.shape
    parent: list[int] = []

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    runs = []   # (k, y, start, end)
    for k, li in enumerate(lis):
        arr = free[li]
        prev: list[tuple[int, int, int]] = []
        for y in range(ny):
            row = arr[y]
            if not row.any():
                prev = []
                continue
            d = np.diff(np.concatenate(([0], row.astype(np.int8), [0])))
            starts, ends = np.flatnonzero(d == 1), np.flatnonzero(d == -1)
            cur = []
            j = 0
            for s, e in zip(starts.tolist(), ends.tolist(), strict=True):
                rid = len(parent)
                parent.append(rid)
                runs.append((k, y, s, e))
                while j < len(prev) and prev[j][1] <= s:
                    j += 1
                jj = j
                while jj < len(prev) and prev[jj][0] < e:
                    union(rid, prev[jj][2])
                    jj += 1
                cur.append((s, e, rid))
            prev = cur
    lab = np.full((len(lis), ny, nx), -1, dtype=np.int64)
    for rid, (k, y, s, e) in enumerate(runs):
        lab[k, y, s:e] = rid
    for a in range(len(lis)):
        for b in range(a + 1, len(lis)):
            m = viaok & free[lis[a]] & free[lis[b]]
            if m.any():
                pairs = np.unique(np.stack([lab[a][m], lab[b][m]], axis=1), axis=0)
                for p, q in pairs.tolist():
                    union(p, q)
    if parent:
        roots = np.array([find(i) for i in range(len(parent))], dtype=np.int64)
        lab = np.where(lab >= 0, roots[np.maximum(lab, 0)], -1)
    return lab


def _labels_at(lab: np.ndarray, cells) -> set:
    out = set()
    for li, y, x in cells:
        v = int(lab[li, y, x])
        if v >= 0:
            out.add(v)
    return out


# ---------------------------------------------------------------- scene
class Scene:
    """Obstacle raster + terminals for one net at one width."""

    def __init__(self, cfg: dict, board, net: str, *, track_w: float | None = None, fresh_tracks=(),
                 fresh_vias=()):
        from shapely.ops import unary_union

        from . import steps as S

        self.cfg, self.board, self.net = cfg, board, net
        self.rules = rules = cfg.get("rules_resolved") or {}
        self.layers = list(cfg.get("signal_layers") or ["F.Cu", "B.Cu"])
        self.layer_idxs = list(range(len(self.layers)))
        self.fresh_tracks, self.fresh_vias = list(fresh_tracks), list(fresh_vias)
        hr = cfg.get("handroute") or {}
        self.items = S._handroute_copper_items(board, net, self.layers)
        self.islands = S._handroute_islands(self.items)
        self.shapes = [unary_union([s for i in isl for s in self.items[i][1].values()]) for isl in self.islands]
        nc = S._class_for_net(rules, net)
        nc["min_width"] = max(nc["min_width"], float(rules.get("min_track_width") or 0.127),
                              float(rules.get("min_connection") or 0.0))
        self.nc = nc
        self.track_w = float(track_w) if track_w else min(S._handroute_try_widths(hr, nc, net))
        self.via_d, self.via_h = float(nc["via_d"]), float(nc["via_h"])
        self.eb = board.edge_box or (95.0, 95.0, 125.0, 155.0)
        self.g = None
        if len(self.islands) < 2:
            return
        bounds = [shape.bounds for _, shapes in self.items for shape in shapes.values()]
        margin = float(hr.get("search_margin", 8.0))
        eb = self.eb
        bbox = (max(eb[0], min(b[0] for b in bounds) - margin), max(eb[1], min(b[1] for b in bounds) - margin),
                min(eb[2], max(b[2] for b in bounds) + margin), min(eb[3], max(b[3] for b in bounds) + margin))
        g = grid_mod.Grid.around(bbox, float((cfg.get("grid") or {}).get("res", 0.05)))
        if g.nx < 1 or g.ny < 1:
            return
        self.g = g
        self.obstacles = O.build(board, net, self.layers, rules, g, eb, self.track_w, self.via_d, self.via_h,
                                 planes=cfg.get("planes") or {}, fresh_tracks=self.fresh_tracks,
                                 fresh_vias=self.fresh_vias, reservations=_reservations(cfg))
        self.counts = O.Counts(g, self.layer_idxs, self.obstacles)
        self.free, self.viaok = self.counts.free()
        inset = nc["min_width"] / 2 + 0.002
        self.terminals = [S._handroute_terminal_cells(self.items, isl, g, self.free, inset=inset, anchors={})
                          for isl in self.islands]
        ones = {li: np.ones((g.ny, g.nx), dtype=bool) for li in self.layer_idxs}
        self.raw_terminals = [S._handroute_terminal_cells(self.items, isl, g, ones, inset=inset, anchors={})
                              for isl in self.islands]
        self.lab = label(self.free, self.viaok)

    def groups(self, lab=None) -> list[list[int]]:
        lab = self.lab if lab is None else lab
        comps = [_labels_at(lab, t) for t in self.terminals]
        parent = list(range(len(comps)))

        def find(a):
            while parent[a] != a:
                a = parent[a]
            return a

        for i in range(len(comps)):
            for j in range(i + 1, len(comps)):
                if comps[i] & comps[j]:
                    parent[find(j)] = find(i)
        out: dict[int, list[int]] = {}
        for i in range(len(comps)):
            out.setdefault(find(i), []).append(i)
        return sorted(out.values())

    def joined(self, start: list[int], goal: list[int], lab=None) -> bool:
        lab = self.lab if lab is None else lab
        a = set().union(*(_labels_at(lab, self.terminals[i]) for i in start))
        b = set().union(*(_labels_at(lab, self.terminals[i]) for i in goal))
        return bool(a & b)

    def relabel(self):
        free, viaok = self.counts.free()
        return label(free, viaok)

    def island_at(self, x: float, y: float) -> int:
        from shapely.geometry import Point

        pt = Point(x, y)
        return min(range(len(self.shapes)), key=lambda i: self.shapes[i].distance(pt))


# ---------------------------------------------------------------- helpers
def _resolve_point(board, spec: str) -> tuple[float, float]:
    spec = spec.strip()
    if re.fullmatch(r"-?[0-9.]+\s*,\s*-?[0-9.]+", spec):
        x, y = (float(v) for v in spec.split(","))
        return x, y
    ref, _, pad = spec.partition(".")
    fp = board.footprints.get(ref)
    if fp is None:
        raise ValueError(f"--from/--to {spec!r}: no footprint {ref!r} (use REF, REF.PAD or X,Y)")
    if not pad:
        return fp.x, fp.y
    for p in fp.pads:
        if p.num == pad:
            return p.x, p.y
    raise ValueError(f"--from/--to {spec!r}: {ref} has no pad {pad!r}")


def _region(lab: np.ndarray, comps: set) -> np.ndarray:
    if not comps:
        return np.zeros(lab.shape, dtype=bool)
    return np.isin(lab, list(comps))


def _dilate4(a: np.ndarray) -> np.ndarray:
    d = a.copy()
    d[1:, :] |= a[:-1, :]
    d[:-1, :] |= a[1:, :]
    d[:, 1:] |= a[:, :-1]
    d[:, :-1] |= a[:, 1:]
    return d


def _frontier(sc: Scene, comps: set, islands: list[int]) -> list[tuple]:
    """Blocked cells on the border of a reachable region: (target, ys, xs); target = layer index or VIA."""
    reg = _region(sc.lab, comps)
    out = []
    for k, li in enumerate(sc.layer_idxs):
        ys, xs = np.nonzero(_dilate4(reg[k]) & ~sc.free[li])
        if len(ys):
            out.append((li, ys, xs))
        for k2, l2 in enumerate(sc.layer_idxs):
            if l2 == li:
                continue
            ys, xs = np.nonzero(reg[k] & ~sc.viaok & sc.free[l2] & ~reg[k2])
            if len(ys):
                out.append((O.VIA, ys, xs))
    # A terminal buried inside foreign clearance has no free cell at all: its copper is the frontier.
    for i in islands:
        if not sc.terminals[i]:
            for li in sc.layer_idxs:
                cells = [(y, x) for l_, y, x in sc.raw_terminals[i] if l_ == li]
                if cells:
                    ys, xs = (np.array(v) for v in zip(*cells, strict=True))
                    out.append((li, ys, xs))
    return out


def _side_points(sc: Scene, comps: set, islands: list[int], cap: int = 3000) -> np.ndarray:
    reg = _region(sc.lab, comps).any(axis=0)
    edge = reg & _dilate4(~reg)   # region cells that touch a non-region cell
    ys, xs = np.nonzero(edge if edge.any() else reg)
    if not len(ys):
        cells = [(y, x) for i in islands for _, y, x in sc.raw_terminals[i]]
        if not cells:
            return np.zeros((0, 2))
        ys, xs = (np.array(v) for v in zip(*cells, strict=True))
    if len(ys) > cap:
        idx = np.linspace(0, len(ys) - 1, cap).astype(int)
        ys, xs = ys[idx], xs[idx]
    g = sc.g
    return np.stack([g.x0 + (xs + 0.5) * g.res, g.y0 + (ys + 0.5) * g.res], axis=1)


def _min_dist(g, ys, xs, pts: np.ndarray) -> np.ndarray:
    if not len(pts):
        return np.full(len(ys), np.inf)
    px = g.x0 + (xs + 0.5) * g.res
    py = g.y0 + (ys + 0.5) * g.res
    out = np.empty(len(ys))
    for a in range(0, len(ys), 2048):
        dx = px[a:a + 2048, None] - pts[None, :, 0]
        dy = py[a:a + 2048, None] - pts[None, :, 1]
        out[a:a + 2048] = np.sqrt(dx * dx + dy * dy).min(axis=1)
    return out


def _attached(board, ref: str) -> list[str]:
    """Copper of the part's own nets that touches its pads (moving the part would leave it behind)."""
    fp = board.footprints[ref]
    out = []
    for p in fp.pads:
        if not p.net:
            continue
        b = L.grow(p.box, 0.01)
        for s in board.segments:
            if s.net == p.net and any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for x, y in ((s.x0, s.y0), (s.x1, s.y1))):
                out.append(f"track {s.net} {s.layer} ({s.x0:.3f},{s.y0:.3f})-({s.x1:.3f},{s.y1:.3f})")
        for v in board.vias:
            if v.net == p.net and b[0] <= v.x <= b[2] and b[1] <= v.y <= b[3]:
                out.append(f"via {v.net} ({v.x:.3f},{v.y:.3f})")
    return sorted(set(out))


def move_violations(board, rules: dict, ref: str, x: float, y: float) -> list[str]:
    """Local DRC for one part at (x, y): courtyards / board edge (placement.fits) plus copper clearance of its pads
    to foreign pads, tracks and vias, using the pair clearance and the board edge clearance."""
    from shapely.geometry import LineString, Point, box

    from . import steps as S

    fp = board.footprints[ref]
    _, why = L.fits(board, ref, x, y, pad_gap=0.0)
    why = [w for w in why if not w.startswith("pad ")]
    mine = L.moved_pads(fp, x, y)
    edge = board.edge_box
    edge_cl = float(rules.get("edge") or 0.0)
    for p in mine:
        pb = box(*p.box)
        cu = L._cu(p.layers)
        for other in board.footprints.values():
            if other.ref == ref:
                continue
            for q in other.pads:
                if S._same_net(p.net, q.net) or not (cu & L._cu(q.layers)):
                    continue
                cl = max(S._pair_clearance(rules, p.net, q.net), S._footprint_clearance(rules, ref, q.ref))
                gap = pb.distance(box(*q.box))
                if gap < cl - 1e-6:
                    why.append(f"pad {p.name} [{p.net}] {gap:.3f} mm from pad {q.name} [{q.net}] (needs {cl:.3f})")
        for s in board.segments:
            if S._same_net(p.net, s.net) or s.layer not in cu:
                continue
            cl = S._pair_clearance(rules, p.net, s.net)
            gap = pb.distance(LineString([(s.x0, s.y0), (s.x1, s.y1)])) - s.width / 2
            if gap < cl - 1e-6:
                why.append(f"pad {p.name} [{p.net}] {gap:.3f} mm from track [{s.net}] on {s.layer} (needs {cl:.3f})")
        for v in board.vias:
            if S._same_net(p.net, v.net):
                continue
            cl = S._pair_clearance(rules, p.net, v.net)
            gap = pb.distance(Point(v.x, v.y)) - v.size / 2
            if gap < cl - 1e-6:
                why.append(f"pad {p.name} [{p.net}] {gap:.3f} mm from via [{v.net}] at ({v.x:.3f},{v.y:.3f}) "
                           f"(needs {cl:.3f})")
        if edge and (p.box[0] < edge[0] + edge_cl or p.box[1] < edge[1] + edge_cl or p.box[2] > edge[2] - edge_cl
                     or p.box[3] > edge[3] - edge_cl):
            why.append(f"pad {p.name} within {edge_cl} mm of the board edge")
    return why


def part_class(ref: str, band: dict) -> str:
    m = re.match(r"[A-Za-z_]+", ref)
    prefix = (m.group(0) if m else "").upper()
    if prefix in {p.upper() for p in band.get("passive_prefixes") or []}:
        return "passive"
    if prefix in {p.upper() for p in band.get("ic_prefixes") or []}:
        return "ic"
    return "other"


def band_of(cfg: dict) -> dict:
    from .config import DEFAULTS

    band = dict(DEFAULTS["autonomous_moves"])
    band.update(cfg.get("autonomous_moves") or {})
    return band


def _fmt_xy(p) -> str:
    return f"({p[0]:.3f}, {p[1]:.3f})"


def _owner_question(net: str, cand: dict, band: dict) -> str:
    cls = cand.get("class")
    limit = band.get("passives_mm") if cls == "passive" else band.get("ics_mm") if cls == "ic" else 0.0
    vec = cand["vector_mm"]
    return (f"Move {cand['ref']} by ({vec[0]:+.2f}, {vec[1]:+.2f}) mm, {_fmt_xy(cand['from'])} -> "
            f"{_fmt_xy(cand['to'])}, to open a route for {net}? Context: placement-only change, no schematic or "
            f"rule change; outside the autonomy band ({cls} limit {float(limit or 0):.2f} mm in layout.yaml "
            f"autonomous_moves). A (recommended): allow the move - frees the path confirmed by why-blocked. "
            f"B: keep the placement - the agent looks for a reroute or a different part move.")


# ---------------------------------------------------------------- diagnosis
def diagnose(cfg: dict, net: str, *, board=None, frm: str | None = None, to: str | None = None,
             fresh_tracks=(), fresh_vias=(), track_w: float | None = None, moves: bool = True,
             include_ics: bool = False, steps_mm=None, max_blockers: int = 12, max_parts: int = 6,
             max_pair_blockers: int = 10,
             window_mm: float = 0.6) -> dict:
    board = board if board is not None else L.load(Path(cfg["board"]))
    band = band_of(cfg)
    sc = Scene(cfg, board, net, track_w=track_w, fresh_tracks=fresh_tracks, fresh_vias=fresh_vias)
    rep: dict = {"net": net, "islands": len(sc.islands), "track_width_mm": round(sc.track_w, 4),
                 "autonomous_moves": {k: band[k] for k in ("passives_mm", "ics_mm", "require_decision_log")}}
    if len(sc.islands) < 2:
        rep.update(status="connected", candidates=[], blockers=[], owner_questions=[])
        return rep
    if sc.g is None:
        rep.update(status="no_grid", candidates=[], blockers=[], owner_questions=[])
        return rep
    g = sc.g
    rep["grid_mm"] = g.res
    groups = sc.groups()
    rep["groups"] = groups
    group_of = {i: k for k, grp in enumerate(groups) for i in grp}
    if frm or to:
        a = sc.island_at(*_resolve_point(board, frm)) if frm else None
        b = sc.island_at(*_resolve_point(board, to)) if to else None
        if a is None or b is None:
            known = a if a is not None else b
            others = [i for i in range(len(sc.islands)) if group_of[i] != group_of[known]]
            if not others:
                rep.update(status="reachable", candidates=[], blockers=[], owner_questions=[], note=NOTE)
                return rep
            other = min(others, key=lambda i: sc.shapes[known].distance(sc.shapes[i]))
            a, b = (known, other) if a is not None else (other, known)
    else:
        pairs = [(sc.shapes[i].distance(sc.shapes[j]), i, j) for i in range(len(sc.islands))
                 for j in range(i + 1, len(sc.islands)) if group_of[i] != group_of[j]]
        if not pairs:
            rep.update(status="reachable", candidates=[], blockers=[], owner_questions=[], note=NOTE)
            return rep
        _, a, b = min(pairs)
    start, goal = groups[group_of[a]], groups[group_of[b]]
    if group_of[a] == group_of[b]:
        rep.update(status="reachable", candidates=[], blockers=[], owner_questions=[], note=NOTE)
        return rep

    def where(i):
        c = sc.shapes[i].representative_point()
        return [round(c.x, 3), round(c.y, 3)]

    rep["pair"] = {"from": {"island": a, "at": where(a)}, "to": {"island": b, "at": where(b)},
                   "gap_mm": round(sc.shapes[a].distance(sc.shapes[b]), 3)}
    s_comps = set().union(*(_labels_at(sc.lab, sc.terminals[i]) for i in start))
    g_comps = set().union(*(_labels_at(sc.lab, sc.terminals[i]) for i in goal))

    # Frontier on both sides, scored by distance to the other side.
    frontier = {}
    picked = []    # (target, ys, xs, dist, side)
    for side, comps, isl, other_comps, other_isl in (("from", s_comps, start, g_comps, goal),
                                                     ("to", g_comps, goal, s_comps, start)):
        fr = _frontier(sc, comps, isl)
        pts = _side_points(sc, other_comps, other_isl)
        rows = [(t, ys, xs, _min_dist(g, ys, xs, pts)) for t, ys, xs in fr]
        if not rows:
            continue
        dmin = min(float(r[3].min()) for r in rows)
        best_cell = None
        for t, ys, xs, d in rows:
            sel = d <= dmin + window_mm
            if sel.any():
                picked.append((t, ys[sel], xs[sel], d[sel], side))
            k = int(np.argmin(d))
            if abs(float(d[k]) - dmin) < 1e-9 and best_cell is None:
                best_cell = (t, int(ys[k]), int(xs[k]))
        t, y, x = best_cell
        frontier[side] = {"cells": int(sum(len(r[1]) for r in rows)), "closest_gap_mm": round(dmin, 3),
                          "at": [round(v, 3) for v in g.xy(x, y)],
                          "blocked": "via site" if t == O.VIA else f"track on {sc.layers[t]}"}
    rep["frontier"] = frontier

    # Name the obstacles that cover the best frontier cells.
    hits: dict[int, dict] = {}
    for ob in sc.obstacles:
        for target, ya, xa, m in ob.masks:
            for t, ys, xs, d, side in picked:
                if t != target:
                    continue
                sel = (ys >= ya) & (ys < ya + m.shape[0]) & (xs >= xa) & (xs < xa + m.shape[1])
                if not sel.any():
                    continue
                on = m[ys[sel] - ya, xs[sel] - xa]
                if not on.any():
                    continue
                h = hits.setdefault(ob.oid, {"cells": 0, "gap": math.inf, "via": 0, "track": 0, "sides": set()})
                h["cells"] += int(on.sum())
                h["gap"] = min(h["gap"], float(d[sel][on].min()))
                h["via" if t == O.VIA else "track"] += int(on.sum())
                h["sides"].add(side)
    by_id = {ob.oid: ob for ob in sc.obstacles}
    ranked = sorted(hits, key=lambda k: (hits[k]["gap"], -hits[k]["cells"]))
    blockers = []
    by_cat: dict[str, int] = {}
    for oid in ranked:
        ob, h = by_id[oid], hits[oid]
        cats = []
        if ob.kind == "via":
            if h["via"]:
                cats.append("via_packing")
            if h["track"]:
                cats.append("foreign_via")
        elif ob.kind == "track":
            cats.append("foreign_track")
        else:
            cats.append(ob.kind)
        if ob.kind != "via" and h["via"] and not h["track"]:
            cats.append("via_site_blocked")
        if ob.clearance_rule:
            cats.append("netclass_clearance")
        for c in cats:
            by_cat[c] = by_cat.get(c, 0) + 1
        blockers.append({**ob.describe(), "categories": cats, "frontier_cells": h["cells"],
                         "gap_to_other_side_mm": round(h["gap"], 3), "sides": sorted(h["sides"])})
    rep["by_category"] = dict(sorted(by_cat.items(), key=lambda kv: -kv[1]))
    rep["blockers"] = blockers[:max_blockers]
    rep["blockers_total"] = len(blockers)

    # Unblock candidates, each confirmed by a reachability re-check.
    cands = []
    for oid in ranked[: max(max_blockers, 10)]:
        ob = by_id[oid]
        if ob.kind not in ("via", "track"):
            continue
        sc.counts.remove(ob)
        ok = sc.joined(start, goal, sc.relabel())
        sc.counts.add(ob)
        if not ok:
            continue
        if ob.kind == "via":
            cost = 1.0
        else:
            cost = 1.5 + 0.2 * math.dist(ob.geom["from"], ob.geom["to"])
        cands.append({"action": "rehome_via" if ob.kind == "via" else "rehome_track", "net": ob.net,
                      "obstacle": ob.describe(), "cost": round(cost, 3), "confirmed": True,
                      "autonomy": "agent",
                      "how": (f"rip and re-route {ob.net} ({ob.name}) clear of the {net} corridor, then re-run "
                              f"handroute for {net}" + (" (laid earlier in this call: route order)" if ob.fresh else ""))})
    if not cands:
        # No single via/track frees it: try pairs of the closest via/track blockers (each re-check is one relabel).
        movable = [by_id[o] for o in ranked if by_id[o].kind in ("via", "track")][:max_pair_blockers]
        for i, ob1 in enumerate(movable):
            for ob2 in movable[i + 1:]:
                sc.counts.remove(ob1)
                sc.counts.remove(ob2)
                ok = sc.joined(start, goal, sc.relabel())
                sc.counts.add(ob1)
                sc.counts.add(ob2)
                if not ok:
                    continue
                cost = sum(1.0 if o.kind == "via" else 1.5 + 0.2 * math.dist(o.geom["from"], o.geom["to"])
                           for o in (ob1, ob2)) + 0.5
                nets_ = sorted({o.net or "no net" for o in (ob1, ob2)})
                cands.append({"action": "rehome_pair", "nets": nets_, "obstacles": [ob1.describe(), ob2.describe()],
                              "cost": round(cost, 3), "confirmed": True, "autonomy": "agent",
                              "how": (f"rip and re-route {ob1.name} and {ob2.name} clear of the {net} corridor, then "
                                      f"re-run handroute for {net}")})
    rejected_moves = []
    if moves:
        steps_mm = sorted(float(s) for s in (steps_mm or band.get("steps") or DEFAULT_STEPS))
        refs = []
        for oid in ranked:
            ob = by_id[oid]
            if ob.kind == "pad" and ob.ref and ob.ref not in refs and ob.ref in board.footprints:
                cls = part_class(ob.ref, band)
                if cls == "passive" or (include_ics and cls in ("ic", "other")):
                    refs.append(ob.ref)
        rules = sc.rules
        for ref in refs[:max_parts]:
            fp = board.footprints[ref]
            cls = part_class(ref, band)
            base_why = set(move_violations(board, rules, ref, fp.x, fp.y))
            attached = _attached(board, ref)
            own_net = any(p.net == net for p in fp.pads)
            pad_obs = [ob for ob in sc.obstacles if ob.kind == "pad" and ob.ref == ref]
            for dname, ux, uy in DIRECTIONS:
                for step in steps_mm:
                    nx_, ny_ = round(fp.x + ux * step, 4), round(fp.y + uy * step, 4)
                    why = [w for w in move_violations(board, rules, ref, nx_, ny_) if w not in base_why]
                    if why:
                        rejected_moves.append({"ref": ref, "vector": dname, "step_mm": step, "why": why[:3]})
                        continue
                    ok = (_joined_after_move_own(cfg, board, net, ref, nx_, ny_, sc, a, b, fresh_tracks, fresh_vias)
                          if own_net else _joined_after_move(sc, pad_obs, fp, nx_, ny_, start, goal))
                    if not ok:
                        continue
                    dist = step
                    cand = {"action": "move_part", "ref": ref, "class": cls,
                            "from": [round(fp.x, 4), round(fp.y, 4)], "to": [nx_, ny_],
                            "vector_mm": [round(ux * step, 4), round(uy * step, 4)], "distance_mm": dist,
                            "rotation": fp.rot, "attached_copper": attached, "confirmed": True,
                            "local_check": "pass",
                            "cost": round(1.0 + 2.0 * dist + 0.5 * len(attached), 3)}
                    cands.append(cand)
                    break   # smallest confirmed step in this direction
    for c in cands:
        if c["action"] != "move_part":
            continue
        limit = band.get("passives_mm") if c["class"] == "passive" else band.get("ics_mm") if c["class"] == "ic" else 0.0
        limit = float(limit or 0.0)
        if limit > 0 and c["distance_mm"] <= limit + 1e-9:
            if c["attached_copper"]:
                c["autonomy"] = "needs_rip"
                c["how"] = (f"in band, but {c['ref']} has attached copper: rip it ({len(c['attached_copper'])} item(s)), "
                            f"re-run why-blocked --apply-unblock, then re-route the part's nets")
            else:
                c["autonomy"] = "in_band"
                c["how"] = f"ohmai layout why-blocked --net {net} --apply-unblock (native refill/DRC via apply-changes)"
        else:
            c["autonomy"] = "owner_question"
            c["owner_question"] = _owner_question(net, c, band)
    cands.sort(key=lambda c: (c["cost"], c.get("ref") or "", json.dumps(c.get("vector_mm"))))
    for i, c in enumerate(cands, 1):
        c["rank"] = i
    rep["candidates"] = cands
    rep["moves_rejected_by_local_check"] = len(rejected_moves)
    rep["moves_rejected_sample"] = rejected_moves[:5]
    oq = [c["owner_question"] for c in cands if c.get("autonomy") == "owner_question"]
    has_local = any(c["autonomy"] in ("in_band", "agent", "needs_rip") for c in cands)
    rep["owner_questions"] = [] if has_local else oq[:1]
    rep["status"] = "blocked"
    if cands:
        rep["next"] = cands[0].get("how") or cands[0].get("owner_question")
    else:
        # Nothing small works. The agent still has routing-level options before any owner decision.
        rep["agent_options"] = AGENT_OPTIONS
        rep["escalate_if_agent_options_fail"] = (
            f"No small unblock opens a route for {net} (blockers: "
            + (", ".join(f"{k} x{v}" for k, v in by_cat.items()) or "none") + "). Owner-level options: "
            "a clearance exception or rule waiver, via-in-pad, or a larger placement change (state which parts).")
        rep["next"] = AGENT_OPTIONS[0]
    rep["not_considered"] = NOT_CONSIDERED
    rep["note"] = NOTE
    return rep


def _joined_after_move(sc: Scene, pad_obs, fp, x, y, start, goal) -> bool:
    moved = [O.Obstacle(-1, "pad", net=p.net, ref=p.ref, pad=p.num) for p in L.moved_pads(fp, x, y)]
    for ob, p in zip(moved, L.moved_pads(fp, x, y), strict=True):
        src = next((o for o in pad_obs if o.pad == p.num), None)
        cl = src.clearance if src else 0.0
        O.add_pad_masks(ob, p, sc.g, sc.layers, cl, sc.track_w, sc.via_d)
    for ob in pad_obs:
        sc.counts.remove(ob)
    for ob in moved:
        sc.counts.add(ob)
    try:
        return sc.joined(start, goal, sc.relabel())
    finally:
        for ob in moved:
            sc.counts.remove(ob)
        for ob in pad_obs:
            sc.counts.add(ob)


def _joined_after_move_own(cfg, board, net, ref, x, y, sc: Scene, a: int, b: int, fresh_tracks, fresh_vias) -> bool:
    """The part carries a pad of the routed net: rebuild the scene with the part moved."""
    pa = sc.shapes[a].representative_point()
    pb = sc.shapes[b].representative_point()
    moved_board = copy.deepcopy(board)
    old = board.footprints[ref]
    L.move(moved_board, ref, x, y)
    dx, dy = x - old.x, y - old.y
    sc2 = Scene(cfg, moved_board, net, track_w=sc.track_w, fresh_tracks=fresh_tracks, fresh_vias=fresh_vias)
    if len(sc2.islands) < 2:
        return True
    if sc2.g is None:
        return False
    on_part_a = any(p.net == net and sc.shapes[a].distance(_pt(p)) < 1e-6 for p in old.pads)
    on_part_b = any(p.net == net and sc.shapes[b].distance(_pt(p)) < 1e-6 for p in old.pads)
    ia = sc2.island_at(pa.x + (dx if on_part_a else 0), pa.y + (dy if on_part_a else 0))
    ib = sc2.island_at(pb.x + (dx if on_part_b else 0), pb.y + (dy if on_part_b else 0))
    if ia == ib:
        return True
    grp = {i: k for k, gr in enumerate(sc2.groups()) for i in gr}
    return grp[ia] == grp[ib]


def _pt(p):
    from shapely.geometry import Point

    return Point(p.x, p.y)


# ---------------------------------------------------------------- text
def format_text(rep: dict) -> str:
    net = rep["net"]
    st = rep.get("status")
    if st != "blocked":
        msg = {"connected": "already connected", "reachable": "reachable by flood fill (not blocked by foreign copper)",
               "no_grid": "no routing window"}.get(st, st)
        return f"why-blocked {net}: {msg}" + (f"\n  note: {rep['note']}" if st == "reachable" else "")
    lines = [f"why-blocked {net}: {rep['islands']} islands, blocked between island {rep['pair']['from']['island']} "
             f"at {_fmt_xy(rep['pair']['from']['at'])} and island {rep['pair']['to']['island']} at "
             f"{_fmt_xy(rep['pair']['to']['at'])} (copper gap {rep['pair']['gap_mm']} mm, width {rep['track_width_mm']} mm)"]
    if rep.get("by_category"):
        lines.append("  causes: " + ", ".join(f"{k} x{v}" for k, v in rep["by_category"].items()))
    for bl in rep.get("blockers", [])[:6]:
        at = bl.get("at") or bl.get("from")
        lines.append(f"  - {'/'.join(bl['categories'])}: {bl['kind']} {bl.get('ref', '')}{'.' + bl['pad'] if bl.get('pad') else ''}"
                     f" [{bl.get('net') or 'no net'}]" + (f" at {_fmt_xy(at)}" if at else "")
                     + (f" clearance {bl['clearance_mm']} mm" if "clearance_mm" in bl else "")
                     + (f" ({bl['clearance_rule']})" if bl.get("clearance_rule") else ""))
    if rep.get("candidates"):
        lines.append("  unblock candidates (confirmed by reachability re-check):")
        for c in rep["candidates"][:6]:
            if c["action"] == "move_part":
                what = (f"move {c['ref']} ({c['class']}) by ({c['vector_mm'][0]:+.2f}, {c['vector_mm'][1]:+.2f}) mm"
                        + (f", {len(c['attached_copper'])} attached copper item(s)" if c["attached_copper"] else ""))
            elif c["action"] == "rehome_pair":
                what = "rehome " + " + ".join(f"{o['kind']} {o.get('net') or 'no net'} at {_fmt_xy(o.get('at') or o.get('from'))}"
                                              for o in c["obstacles"])
            else:
                o = c["obstacle"]
                what = f"{c['action'].replace('_', ' ')} {o.get('net') or 'no net'} at {_fmt_xy(o.get('at') or o.get('from'))}"
            lines.append(f"  {c['rank']}. [{c['autonomy']}] {what} (cost {c['cost']})")
    else:
        lines.append("  no small unblock found")
    for opt in rep.get("agent_options", []):
        lines.append(f"  agent option: {opt}")
    if rep.get("escalate_if_agent_options_fail"):
        lines.append(f"  only if those fail, ask the owner: {rep['escalate_if_agent_options_fail']}")
    for q in rep.get("owner_questions", []):
        lines.append(f"  owner question: {q}")
    return "\n".join(lines)


# ---------------------------------------------------------------- apply (in-band only)
def _git_head(root: Path) -> str:
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True,
                             timeout=20)
        sha = out.stdout.strip()
        if out.returncode == 0 and re.fullmatch(r"[0-9a-f]{7,40}", sha):
            return sha
    except (OSError, subprocess.SubprocessError):
        pass
    return "0000000"


def next_decision_id(text: str) -> str:
    nums = [int(n) for n in re.findall(r"^\s*(?:\|\s*|#+\s*)D-(\d{3})\b", text, re.M)]
    return f"D-{(max(nums) + 1 if nums else 1):03d}"


def decision_entry(did: str, net: str, cand: dict, band: dict, rep: dict, when: str, phase: int = 8,
                   native: bool = True) -> str:
    vec = cand["vector_mm"]
    limit = band["passives_mm"] if cand["class"] == "passive" else band["ics_mm"]
    others = [c for c in rep.get("candidates", []) if c is not cand][:3]
    alt = "; ".join(
        (f"move {c['ref']} ({c['vector_mm'][0]:+.2f}, {c['vector_mm'][1]:+.2f}) mm [{c['autonomy']}]"
         if c["action"] == "move_part" else f"{c['action']} {c.get('net') or ', '.join(c.get('nets', []))} [{c['autonomy']}]") for c in others) or "none"
    causes = ", ".join(f"{k} x{v}" for k, v in (rep.get("by_category") or {}).items()) or "n/a"
    machine = {"kind": "autonomous_move", "net": net, "ref": cand["ref"], "from": cand["from"], "to": cand["to"],
               "vector_mm": vec, "band_mm": limit, "class": cand["class"], "tool": "ohmai layout why-blocked"}
    return (f"## {did}: In-band move {cand['ref']} ({vec[0]:+.2f}, {vec[1]:+.2f}) mm to route {net}   ({when}, phase {phase})\n"
            f"- Decided by: agent, within the owner-set autonomy band (layout.yaml autonomous_moves: "
            f"{cand['class']} <= {float(limit):.2f} mm)\n"
            f"- Decision: move {cand['ref']} from {_fmt_xy(cand['from'])} to {_fmt_xy(cand['to'])}\n"
            f"- Options considered: {alt}\n"
            f"- Why: handroute could not join {net}; why-blocked causes: {causes}. A reachability re-check confirmed "
            f"the move opens the route; local clearance check passed"
            + ("; native refill/DRC passed.\n" if native else "; native refill/DRC not run (--no-native).\n")
            + f"- Consequences: placement-only; no schematic, rule or clearance change. Revert by moving "
            f"{cand['ref']} back to {_fmt_xy(cand['from'])}.\n"
            f"- PR / ref: ohmai layout why-blocked --apply-unblock\n"
            f"- Supersedes: none\n"
            f"<!-- ohmai-decision: {json.dumps(machine, sort_keys=True)} -->\n")


def append_decision(root: Path, entry_for_id) -> tuple[str, Path]:
    log = root / "docs" / "decisions.md"
    if log.is_file():
        text = log.read_text(encoding="utf-8")
    else:
        log.parent.mkdir(parents=True, exist_ok=True)
        text = "# Decision log\n\nAppend-only. One entry per decision.\n"
    did = next_decision_id(text)
    entry = entry_for_id(did)
    log.write_text(text.rstrip("\n") + "\n\n" + entry, encoding="utf-8")
    return did, log


def apply_unblock(cfg: dict, rep: dict, *, dry_run: bool = False, native: bool = True, goal: str | None = None,
                  entry_fn=None, tool: str = "why-blocked") -> dict:
    """Apply the best in-band part move of a why-blocked report; everything else stays a question.
    `rep` only needs `candidates` (ranked, with `autonomy`); escape-plan passes its placement feedback with its
    own `goal` text and D-entry builder `entry_fn(did, cand, band, when, native)`."""
    from . import changes

    band = band_of(cfg)
    out: dict = {"applied": False, "dry_run": dry_run, "native": native}
    cand = next((c for c in rep.get("candidates", []) if c.get("autonomy") == "in_band"), None)
    if cand is None:
        out["reason"] = ("no in-band move: " + (
            "autonomous_moves is off (0 mm)" if not (band.get("passives_mm") or band.get("ics_mm"))
            else "every confirmed move is outside the band, needs a rip, or is agent rerouting work"))
        out["owner_questions"] = [c["owner_question"] for c in rep.get("candidates", []) if c.get("owner_question")] \
            or rep.get("owner_questions", [])
        return out
    board_path = Path(cfg["board"])
    board = L.load(board_path)
    rules = cfg.get("rules_resolved") or {}
    fp = board.footprints.get(cand["ref"])
    if fp is None or abs(fp.x - cand["from"][0]) > 1e-4 or abs(fp.y - cand["from"][1]) > 1e-4:
        out["reason"] = f"{cand['ref']} moved since the diagnosis; re-run {tool}"
        return out
    base_why = set(move_violations(board, rules, cand["ref"], fp.x, fp.y))
    why = [w for w in move_violations(board, rules, cand["ref"], *cand["to"]) if w not in base_why]
    out["move"] = {k: cand[k] for k in ("ref", "class", "from", "to", "vector_mm", "distance_mm")}
    if why:
        out.update(reason="local clearance check failed", local_check=why)
        return out
    out["local_check"] = "pass"
    work = Path(cfg.get("work_dir") or board_path.parent) / "unblock" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    work.mkdir(parents=True, exist_ok=True)
    op = {"id": f"unblock-{cand['ref']}", "op": "footprint.move", "ref": cand["ref"],
          "expect": {"at": cand["from"], "rotation": float(fp.rot)}, "to": cand["to"]}
    if native:
        base = work / "base.kicad_pcb"
        shutil.copy2(board_path, base)
        change = {"schema_version": 1,
                  "base": {"commit": _git_head(Path(cfg.get("root") or board_path.parent)),
                           "board_file": base.name, "sha256": changes.digest(base)},
                  "operations": [op]}
        cl = work / "change-list.json"
        cl.write_text(json.dumps(change, indent=2) + "\n", encoding="utf-8")
        out["change_list"] = str(cl)
        res = changes.apply(cfg, cl, dry_run=dry_run)
        out["apply_changes"] = {k: res.get(k) for k in ("ok", "applied", "evidence_dir", "error", "backup",
                                                         "aggregate_regressions", "conflicts")}
        if not res.get("ok"):
            out["reason"] = "native refill/DRC rejected the move (board unchanged)"
            return out
        applied = bool(res.get("applied"))
    else:
        out["change_operation"] = op
        if dry_run:
            applied = False
        else:
            staged = work / "moved.kicad_pcb"
            L.stage_move(board_path, staged, cand["ref"], *cand["to"])
            out["backup"] = str(changes.backup(board_path))
            shutil.copy2(staged, board_path)
            out["warning"] = "local check only: no native refill/DRC; run `ohmai layout refill` and DRC next"
            applied = True
    out["applied"] = applied
    when = date.today().isoformat()
    root = Path(cfg.get("root") or board_path.parent)
    if applied and band.get("require_decision_log", True):
        if entry_fn is not None:
            did, log = append_decision(root, lambda d: entry_fn(d, cand, band, when, native))
        else:
            did, log = append_decision(root, lambda d: decision_entry(d, rep["net"], cand, band, rep, when,
                                                                           native=native))
        out["decision"] = {"id": did, "log": str(log)}
    else:
        did = "D-xxx"
        out["decision"] = None
    vec = cand["vector_mm"]
    out["summary"] = (f"{did}: moved {cand['ref']} ({vec[0]:+.2f}, {vec[1]:+.2f}) mm "
                      f"{_fmt_xy(cand['from'])} -> {_fmt_xy(cand['to'])} to {goal or 'route ' + str(rep.get('net'))} "
                      f"(in-band {cand['class']} move, autonomy band {band['passives_mm' if cand['class'] == 'passive' else 'ics_mm']:.2f} mm"
                      f"{', native DRC pass' if native else ', local check only'})")
    if dry_run:
        out["summary"] = "[dry run] " + out["summary"]
    return out
