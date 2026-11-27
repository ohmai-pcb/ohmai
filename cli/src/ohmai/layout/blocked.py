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
import itertools
import json
import math
import re
import shutil
import subprocess
import time
from datetime import date, datetime
from pathlib import Path

import numpy as np

from . import grid as grid_mod
from . import obstacles as O
from . import placement as L
from . import rehome as R

DIRECTIONS = (("+x", 1, 0), ("-x", -1, 0), ("+y", 0, 1), ("-y", 0, -1))
DEFAULT_STEPS = (0.25, 0.5, 0.75)
NOT_CONSIDERED = ["four or more obstacles at once", "three or more part moves at once", "part rotations", "clearance exceptions / rule waivers",
                  "via-in-pad", "net-class or via size changes"]
AGENT_OPTIONS = ["regional rip-up: rip the nets of the listed blockers inside the frontier window, route this net "
                 "first, then re-route the ripped nets (handroute --nets)",
                 "re-run with --include-ics to see IC moves (out of band: owner question)",
                 "check the other island pairs with --from/--to (a different pair may be open)"]
NOTE = ("Reachability is a flood fill over the router's own obstacle raster at the narrowest width the router "
        "tries; it ignores the A* budget and the spacing between the route's own vias, so 'reachable' means "
        "budget, width or own-via pitch, not foreign copper.")


# ---------------------------------------------------------------- connectivity
def _reservations(cfg: dict, board=None) -> list[dict]:
    from . import escapeplan

    return escapeplan.active_reservations(cfg, board)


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
                 fresh_vias=(), window=None):
        """`window` (x0, y0, x1, y1): only copper touching the window counts and the grid covers just the window
        (local rehome checks); islands joined only outside the window then look split, so callers compare island
        counts in the same window before and after."""
        from shapely.ops import unary_union

        from . import steps as S

        self.cfg, self.board, self.net = cfg, board, net
        self.rules = rules = cfg.get("rules_resolved") or {}
        from . import layers as layers_mod

        self.layers = layers_mod.routing_layers(cfg, net=net)
        self.layer_idxs = list(range(len(self.layers)))
        self.fresh_tracks, self.fresh_vias = list(fresh_tracks), list(fresh_vias)
        hr = cfg.get("handroute") or {}
        self.window = tuple(window) if window is not None else None
        self.items = S._handroute_copper_items(board, net, self.layers)
        if self.window is not None:
            from shapely.geometry import box as _box

            wb = _box(*self.window)
            self.items = [it for it in self.items if any(sh.intersects(wb) for sh in it[1].values())]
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
        if self.window is not None:
            w = self.window
            bbox = (max(eb[0], w[0]), max(eb[1], w[1]), min(eb[2], w[2]), min(eb[3], w[3]))
        else:
            bbox = (max(eb[0], min(b[0] for b in bounds) - margin), max(eb[1], min(b[1] for b in bounds) - margin),
                    min(eb[2], max(b[2] for b in bounds) + margin), min(eb[3], max(b[3] for b in bounds) + margin))
        gcfg = cfg.get("grid") or {}
        res = float(gcfg.get("diagnose_res") or gcfg.get("res", 0.05))
        g = grid_mod.Grid.around(bbox, min(res, float(gcfg.get("res", 0.05))))
        if g.nx < 1 or g.ny < 1:
            return
        self.g = g
        self.obstacles = O.build(board, net, self.layers, rules, g, eb, self.track_w, self.via_d, self.via_h,
                                 planes=cfg.get("planes") or {}, fresh_tracks=self.fresh_tracks,
                                 fresh_vias=self.fresh_vias, reservations=_reservations(cfg, board),
                                 pour_vias=bool(hr.get("pour_vias", False)))
        self.obstacles += layers_mod.rule_obstacles(cfg, board, net, self.layers, g)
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
        # raw terminal cells: labels of blocked cells are -1 and ignored, and a removed obstacle frees its cells
        comps = [_labels_at(lab, t) for t in self.raw_terminals]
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
        a = set().union(*(_labels_at(lab, self.raw_terminals[i]) for i in start))
        b = set().union(*(_labels_at(lab, self.raw_terminals[i]) for i in goal))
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
                cl = max(S._pair_clearance(rules, p.net, q.net),
                         S._footprint_clearance(rules, ref, q.ref, pair_ok=True))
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
def diagnose(cfg: dict, net: str, *, time_budget: float | None = None, quick: bool = False, **kw) -> dict:
    """Why a net is split and what small change would join it, inside a wall-clock budget
    (`handroute.diagnose_seconds`, default 30 s; an enclosing reroute-region budget is shared). On a spent
    budget the remaining candidate stages are skipped and the report says `timed_out`. quick=True: blockers and
    flood-fill checks only, one A* confirmation, no joint rip + move search."""
    hr, rcfg = cfg.get("handroute") or {}, cfg.get("reroute") or {}
    seconds = float(time_budget if time_budget is not None else hr.get("diagnose_seconds", 30.0))
    if quick:
        kw.update(max_confirm=1, max_joint=0, max_parts=min(int(kw.get("max_parts", 10)), 4),
                  max_pair_blockers=min(int(kw.get("max_pair_blockers", 10)), 6))
    t0 = time.monotonic()
    with R.budget_scope(seconds, int(rcfg.get("max_expand", 20_000_000)), int(rcfg.get("search_expand", 400_000)),
                        reuse=time_budget is None) as bud:
        rep = _diagnose(cfg, net, **kw)
        hit = bud.reason
    rep["elapsed_s"] = round(time.monotonic() - t0, 1)
    if quick:
        rep["quick"] = True
    if hit:
        rep["timed_out"] = hit
        rep.setdefault("notes", []).append(
            f"search budget spent ({hit}, {rep['elapsed_s']} s): later candidate stages were skipped; rerun with "
            "--time-budget S for a deeper search")
    return rep


def _diagnose(cfg: dict, net: str, *, board=None, frm: str | None = None, to: str | None = None,
              fresh_tracks=(), fresh_vias=(), track_w: float | None = None, moves: bool = True,
              include_ics: bool = False, steps_mm=None, max_blockers: int = 12, max_parts: int = 10,
              max_pair_blockers: int = 10, window_mm: float = 0.6, max_confirm: int = 4,
              max_joint: int = 8, try_moves=None) -> dict:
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
    pads_of = _island_pads(sc, board, net)
    rep["islands_detail"] = [{"island": i, "pads": pads_of[i], "group": group_of[i]} for i in range(len(sc.islands))]
    if frm or to:
        a = sc.island_at(*_resolve_point(board, frm)) if frm else None
        b = sc.island_at(*_resolve_point(board, to)) if to else None
        reason = f"--from {frm}" if frm else ""
        reason += (" and " if frm and to else "") + (f"--to {to}" if to else "")
        if a is None or b is None:
            known = a if a is not None else b
            others = [i for i in range(len(sc.islands)) if group_of[i] != group_of[known]]
            if not others:
                rep.update(status="reachable", candidates=[], blockers=[], owner_questions=[], note=NOTE,
                           pair={"reason": reason + ": every other island is reachable from it"})
                return rep
            other = min(others, key=lambda i: sc.shapes[known].distance(sc.shapes[i]))
            a, b = (known, other) if a is not None else (other, known)
            reason += "; the other end is the closest island the flood fill cannot reach from it"
    else:
        pairs = [(sc.shapes[i].distance(sc.shapes[j]), i, j) for i in range(len(sc.islands))
                 for j in range(i + 1, len(sc.islands)) if group_of[i] != group_of[j]]
        if not pairs:
            rep.update(status="reachable", candidates=[], blockers=[], owner_questions=[], note=NOTE)
            return rep
        _, a, b = min(pairs)
        reason = ("closest pair of islands the flood fill cannot join"
                  + (f" ({len(pairs)} split pairs; pick another with --from/--to REF.PAD or X,Y)" if len(pairs) > 1
                     else ""))
    start, goal = groups[group_of[a]], groups[group_of[b]]
    if group_of[a] == group_of[b]:
        rep.update(status="reachable", candidates=[], blockers=[], owner_questions=[], note=NOTE,
                   pair={"reason": reason + ": these islands are reachable"})
        return rep

    def where(i):
        c = sc.shapes[i].representative_point()
        return [round(c.x, 3), round(c.y, 3)]

    rep["pair"] = {"from": {"island": a, "at": where(a), "pads": pads_of[a]},
                   "to": {"island": b, "at": where(b), "pads": pads_of[b]},
                   "gap_mm": round(sc.shapes[a].distance(sc.shapes[b]), 3), "reason": reason}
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
        elif ob.kind == "zone":
            cats.append("pour")
        else:
            cats.append(ob.kind)
        if ob.kind != "via" and h["via"] and not h["track"]:
            cats.append("via_site_blocked")
        if ob.clearance_rule:
            cats.append("netclass_clearance")
        for c in cats:
            by_cat[c] = by_cat.get(c, 0) + 1
        # Machine-readable cause: a rule-set clearance (footprint / net-class rule, with the mm it needs) vs plain
        # copper in the way; a layer rule or keepout says so.
        reason = ("layer_rule" if ob.kind == "layer_rule"
                  else "pour" if ob.kind == "zone"
                  else "keepout" if ob.kind == "keepout" and not ob.net
                  else "clearance:rule" if ob.clearance_rule else "clearance:copper")
        blockers.append({**ob.describe(), "categories": cats, "reason": reason,
                         **({"required_mm": round(ob.clearance, 3)} if getattr(ob, "clearance", None) else {}),
                         "frontier_cells": h["cells"],
                         "gap_to_other_side_mm": round(h["gap"], 3), "sides": sorted(h["sides"])})
    rep["by_category"] = dict(sorted(by_cat.items(), key=lambda kv: -kv[1]))
    rep["blockers"] = blockers[:max_blockers]
    rep["blockers_total"] = len(blockers)
    # Frontier "blocked" used to say "track on In2.Cu" when the cell was a pour fill.
    for side, info in (rep.get("frontier") or {}).items():
        closest = [b for b in blockers if side in b.get("sides", [])]
        if not closest:
            continue
        top = closest[0]
        if top["kind"] == "zone" or "pour" in top.get("categories", []):
            layer = top.get("layer") or (info.get("blocked") or "").replace("track on ", "")
            info["blocked"] = f"pour on {layer}" if "via site" not in (info.get("blocked") or "") else "via site (pour)"
            info["blocked_kind"] = "pour"
            info["blocked_net"] = top.get("net")

    # Unblock candidates, each confirmed by a reachability re-check; rips are confirmed by re-routing what they move.
    rcfg = cfg.get("reroute") or {}
    stub_max = float(rcfg.get("fanout_stub", 1.5))
    alley = _alley_box(g, picked)
    rep["alley"] = [round(v, 3) for v in alley] if alley else None
    # Interleave the two sides so a blocked pin escape on one end is not crowded out by the other end.
    by_side = {sd: [o for o in ranked if sd in hits[o]["sides"]] for sd in ("from", "to")}
    mixed = []
    for pair_ in itertools.zip_longest(by_side["from"], by_side["to"]):
        for o in pair_:
            if o is not None and o not in mixed:
                mixed.append(o)
    items = _skip_items(sc, board, mixed, by_id, stub_max, limit=max(2, min(max_pair_blockers, 10)))
    cands = _skip_set_candidates(cfg, board, net, sc, start, goal, items, max_confirm=max_confirm)
    rejected_moves = []
    if moves:
        steps_mm = sorted(float(s) for s in (steps_mm or band.get("steps") or DEFAULT_STEPS))
        refs = _candidate_parts(sc, board, net, ranked, by_id, alley, band, include_ics, stub_max)[:max_parts]
        rep["parts_considered"] = refs
        cands += _move_candidates(cfg, board, net, sc, a, b, start, goal, refs, steps_mm, band, stub_max,
                                  fresh_tracks, fresh_vias, rejected_moves, max_confirm=max_confirm)
        # The designer's method: rip the blocking runs, move their passives a little, re-route everything.
        failed = [c for c in cands if c["action"].startswith("rehome") and not c.get("rehome_confirmed")
                  and c.get("target_path") is not None]
        if (failed and max_joint > 0 and not R.out_of_budget()
                and not any(c.get("rehome_confirmed") or c.get("reroute_confirmed") for c in cands)):
            cands += _joint_candidates(cfg, board, net, sc, a, b, failed, band, steps_mm, include_ics, stub_max,
                                       fresh_tracks, fresh_vias, max_confirm=max_joint)
    if try_moves:
        rep["tried_moves"] = check_moves(cfg, board, net, sc, a, b, start, goal, try_moves, band, stub_max,
                                         fresh_tracks, fresh_vias)
    for c in cands:
        c.pop("_sel", None)
    for c in cands:
        _band_candidate(net, c, band)
        c["astar_confirmed"] = _astar_confirmed(c)
    cands.sort(key=lambda c: (0 if c.get("astar_confirmed") else 1, c["cost"],
                              c.get("ref") or "", json.dumps(c.get("vector_mm") or c.get("moves"))))
    for i, c in enumerate(cands, 1):
        c["rank"] = i
    rep["candidates"] = cands
    if not (band.get("passives_mm") or band.get("ics_mm")):
        rep["autonomy_note"] = (
            "autonomous_moves is off (passives_mm 0, ics_mm 0 in layout.yaml): part-move candidates are still "
            "listed as owner questions and are not applied. Set passives_mm to allow in-band moves.")
    rep["moves_rejected_by_local_check"] = len(rejected_moves)
    rep["moves_rejected_sample"] = rejected_moves[:5]
    oq = [c["owner_question"] for c in cands if c.get("autonomy") == "owner_question"]
    has_local = any(c["autonomy"] in ("in_band", "agent", "needs_rip") for c in cands)
    # When the band is off, still surface move candidates as owner questions even if a rehome exists.
    band_on = bool(band.get("passives_mm") or band.get("ics_mm"))
    rep["owner_questions"] = [] if (has_local and band_on) else oq[:3]
    rep["status"] = "blocked"
    if cands:
        rep["next"] = cands[0].get("how") or cands[0].get("owner_question")
    else:
        # Nothing small works. The agent still has routing-level options before any owner decision.
        rep["agent_options"] = AGENT_OPTIONS
        rep["escalate_if_agent_options_fail"] = (
            f"No small unblock opens a route for {net} (blockers: "
            + (", ".join(f"{k} x{v}" for k, v in by_cat.items()) or "none") + "). Owner-level options: "
            "via-in-pad, or a larger placement change (state which parts). Clearance-rule changes are never "
            "suggested.")
        rep["next"] = AGENT_OPTIONS[0]
    rep["not_considered"] = NOT_CONSIDERED
    rep["note"] = NOTE
    return rep


# ---------------------------------------------------------------- candidate helpers (Phase 3)
def _island_pads(sc: Scene, board, net: str) -> list[list[str]]:
    from shapely.geometry import Point

    out: list[list[str]] = [[] for _ in sc.islands]
    for p in board.pads():
        if p.net != net:
            continue
        pt = Point(p.x, p.y)
        for i, shape in enumerate(sc.shapes):
            if shape.distance(pt) < 1e-6:
                out[i].append(f"{p.ref}.{p.num}")
                break
    return out


def _alley_box(g, picked) -> tuple | None:
    """Bounding box of the closest frontier cells on both sides, grown 0.5 mm: the blocking alley."""
    xs, ys = [], []
    for _t, cy, cx, _d, _side in picked:
        xs += list(g.x0 + (cx + 0.5) * g.res)
        ys += list(g.y0 + (cy + 0.5) * g.res)
    if not xs:
        return None
    return (min(xs) - 0.5, min(ys) - 0.5, max(xs) + 0.5, max(ys) + 0.5)


def _obstacles_for(sc: Scene, objs) -> list:
    ids = {id(o) for o in objs}
    return [ob for ob in sc.obstacles if ob.src is not None and id(ob.src) in ids]


def _uniq(obs) -> list:
    seen, out = set(), []
    for o in obs:
        if o.oid not in seen:
            seen.add(o.oid)
            out.append(o)
    return out


def _local_copper(board, obj, reach: float = 3.0) -> list:
    """The local run of a net around one track / via: same-net tracks and vias chained to it (shared ends or a via)
    within `reach` mm of it. Ripping a fanout means ripping this run, not one segment."""
    net = obj.net
    origin = R.obj_points(obj)
    segs = [s for s in board.segments if s.net == net]
    vias = [v for v in board.vias if v.net == net]

    def near(pts):
        return any(math.dist(p, o) <= reach for p in pts for o in origin)

    out, todo = [obj], [obj]
    while todo:
        cur = todo.pop()
        if hasattr(cur, "x0"):
            ends = [(cur.x0, cur.y0), (cur.x1, cur.y1)]
            for v in vias:
                if not any(v is o for o in out) and any(math.dist(e, (v.x, v.y)) <= v.d / 2 + 1e-3 for e in ends):
                    out.append(v)
                    todo.append(v)
            for t in segs:
                if any(t is o for o in out):
                    continue
                tends = [(t.x0, t.y0), (t.x1, t.y1)]
                if any(math.dist(e, f) < 1e-3 for e in ends for f in tends) and near(tends):
                    out.append(t)
                    todo.append(t)
        else:
            for t in segs:
                if any(t is o for o in out):
                    continue
                tends = [(t.x0, t.y0), (t.x1, t.y1)]
                if any(math.dist(e, (cur.x, cur.y)) <= cur.d / 2 + 1e-3 for e in tends) and near(tends):
                    out.append(t)
                    todo.append(t)
    return out


def _skip_items(sc: Scene, board, ranked, by_id, stub_max: float, limit: int = 8, reach: float = 3.0) -> list[dict]:
    """Rippable units among the blockers, closest first: the local run of a foreign net (its tracks and vias within
    `reach` mm, e.g. a whole pin fanout), or a single item laid earlier in this call."""
    items, seen = [], set()
    for oid in ranked:
        ob = by_id[oid]
        if ob.kind not in ("via", "track") or oid in seen or ob.src is None:
            continue
        objs = [ob.src] if ob.fresh else _local_copper(board, ob.src, reach)
        obs = _uniq([ob] + _obstacles_for(sc, objs))
        if any(o.oid in seen for o in obs if o is not ob):
            # Overlaps an earlier unit of the same net: already covered.
            seen.update(o.oid for o in obs)
            continue
        seen.update(o.oid for o in obs)
        length = sum(math.dist((o.x0, o.y0), (o.x1, o.y1)) for o in objs if hasattr(o, "x0"))
        nv = sum(1 for o in objs if not hasattr(o, "x0"))
        items.append({"obs": obs, "objs": objs, "net": ob.net, "fresh": ob.fresh, "lead": ob,
                      "cost": round(1.0 * nv + (0.5 + 0.2 * length if length else 0.0), 3)})
        if len(items) >= limit:
            break
    return items


def _skip_set_candidates(cfg, board, net, sc: Scene, start, goal, items, *, max_confirm: int = 4,
                         max_size: int = 3, max_out: int = 8) -> list[dict]:
    """Skip sets: the smallest sets (1-3) of foreign vias / tracks whose removal joins the pair, each confirmed by
    routing the target net through the freed space and re-routing every removed item's net around it."""
    out, minimal = [], []
    confirmed = 0
    for size in range(1, max_size + 1):
        if sum(1 for c in out if c.get("rehome_confirmed")) >= 2:
            break
        for combo in itertools.combinations(range(len(items)), size):
            if R.out_of_budget():
                break
            if any(m <= set(combo) for m in minimal):
                continue
            obs = _uniq([o for i in combo for o in items[i]["obs"]])
            for o in obs:
                sc.counts.remove(o)
            try:
                free, viaok = sc.counts.free()
                lab = label(free, viaok)
                if not sc.joined(start, goal, lab):
                    continue
                path = R.find_path(sc, start, goal, free=free, viaok=viaok)
            finally:
                for o in obs:
                    sc.counts.add(o)
            minimal.append(set(combo))
            sel = [items[i] for i in combo]
            nets_ = list(dict.fromkeys(it["net"] or "no net" for it in sel))
            cost = sum(it["cost"] for it in sel) + 0.5 * (size - 1)
            if size == 1:
                ob = sel[0]["lead"]
                cand = {"action": "rehome_via" if ob.kind == "via" else "rehome_track", "net": ob.net,
                        "obstacle": ob.describe()}
            else:
                cand = {"action": "rehome_pair" if size == 2 else "rehome_set", "nets": nets_,
                        "obstacles": [it["lead"].describe() for it in sel]}
            cand["_sel"] = sel
            cand.update(confirmed=True, autonomy="agent",
                        removed=[R.describe_obj(o) for it in sel for o in it["objs"] if not isinstance(o, O._ViaRec)
                                 and not isinstance(o, O._Seg)])
            if any(it["fresh"] for it in sel):
                cand.update(rehome_confirmed=False, rehome_note="laid earlier in this call: route order (route "
                            f"{net} first, then the other net)")
            elif path is None:
                cand.update(rehome_confirmed=False, rehome_note="flood fill joins, but A* finds no path at this "
                            "width / via pitch")
            elif confirmed >= max_confirm:
                cand.update(rehome_confirmed=False, rehome_note="not checked (confirmation budget)")
            else:
                confirmed += 1
                ok, reroutes, plan, tpath = _confirm_rehome(cfg, board, sc, sel, path)
                cand.update(rehome_confirmed=ok, rehomes=reroutes, target_path=tpath)
                if ok:
                    cand["plan"] = plan
                else:
                    bad = next((r["net"] for r in reroutes if not r["ok"]), "?")
                    cand["rehome_note"] = f"{bad} could not be re-routed around the new {net} path"
            if not cand.get("rehome_confirmed"):
                cost += 3.0
            pts = [p for it in sel for o in it["objs"] for p in R.obj_points(o)]
            box = R.bbox(pts, 1.0)
            cand["cost"] = round(cost, 3)
            cand["how"] = (f"ohmai layout reroute-region --region {box[0]:.2f},{box[1]:.2f},{box[2]:.2f},{box[3]:.2f} "
                           f"--ripup {','.join([net] + [n for n in nets_ if n != 'no net' and n != net])}"
                           + (" (rehome confirmed)" if cand.get("rehome_confirmed") else ""))
            out.append(cand)
            if len(out) >= max_out:
                return out
    return out


def _confirm_rehome(cfg, board, sc: Scene, sel, path):
    rmargin = float((cfg.get("reroute") or {}).get("margin", 2.0)) + 1.5
    tt, tv = R.path_copper(sc, path)
    objs = [o for it in sel for o in it["objs"]]
    b1 = R.edited(board, drop=objs)
    fresh_t, fresh_v = list(sc.fresh_tracks) + tt, list(sc.fresh_vias) + tv
    reroutes, add_t, add_v = [], [], []
    ok = True
    for fnet in dict.fromkeys(o.net for o in objs):
        pts = [p for o in objs if o.net == fnet for p in R.obj_points(o)]
        win = R.bbox(pts, rmargin)
        n0 = R.islands_in(cfg, board, fnet, win)
        res = R.connect(cfg, b1, fnet, window=win, fresh_tracks=fresh_t, fresh_vias=fresh_v, target=n0)
        reroutes.append({"net": fnet, "ok": res["ok"], "islands_in_window": {"before": n0,
                         "after_rip": res["islands_before"], "after": res["islands_after"]},
                         "tracks": len(res["tracks"]), "vias": len(res["vias"]), "length_mm": res["length_mm"]})
        if not res["ok"]:
            ok = False
            break
        b1 = R.edited(b1, add_tracks=res["tracks"], add_vias=res["vias"])
        add_t += res["tracks"]
        add_v += res["vias"]
    plan = {"moves": [], "drop": [R.describe_obj(o) for o in objs], "add_tracks": tt + add_t, "add_vias": tv + add_v}
    tpath = {"tracks": len(tt), "vias": len(tv), "length_mm": R.copper_length(tt),
             "layers": sorted({t["layer"] for t in tt})}
    return ok, reroutes, plan, tpath


def _joint_candidates(cfg, board, net, sc: Scene, a, b, failed, band, steps_mm, include_ics, stub_max,
                      fresh_tracks, fresh_vias, *, max_confirm: int = 8, max_sets: int = 3) -> list[dict]:
    """Skip set + part moves + re-route as one candidate: the ripped runs could not be re-routed where they were,
    so try in-place moves of the passives they connect to (legal once that copper is gone), then route the target
    and re-route every ripped net. Each candidate is confirmed end to end."""
    rules = sc.rules
    out: list[dict] = []
    confirms = 0
    for fc in sorted(failed, key=lambda c: c["cost"])[:max_sets]:
        sel = fc["_sel"]
        ripped0 = [o for it in sel for o in it["objs"]]
        b_r = R.edited(board, drop=ripped0)
        parts: list[str] = []
        reach_objs = []
        for it in sel:
            if it["fresh"]:
                continue
            for o in _local_copper(board, it["lead"].src, 8.0):
                if not any(o is x for x in reach_objs):
                    reach_objs.append(o)
        for o in reach_objs:
            for ref in _owners_of(board, o, stub_max):
                cls = part_class(ref, band)
                if ref not in parts and (cls == "passive" or (include_ics and cls in ("ic", "other"))):
                    parts.append(ref)
        singles = []
        for ref in parts:
            fp = b_r.footprints[ref]
            att = [o for o in R.attached_copper(b_r, ref, 2.0)]
            b_ra = R.edited(b_r, drop=att)
            base = set(move_violations(b_ra, rules, ref, fp.x, fp.y))
            for _dname, ux, uy in DIRECTIONS:
                for step in steps_mm:
                    nx_, ny_ = round(fp.x + ux * step, 4), round(fp.y + uy * step, 4)
                    if [w for w in move_violations(b_ra, rules, ref, nx_, ny_) if w not in base]:
                        continue
                    singles.append({"ref": ref, "class": part_class(ref, band), "from": [round(fp.x, 4), round(fp.y, 4)],
                                    "to": [nx_, ny_], "vector_mm": [round(ux * step, 4), round(uy * step, 4)],
                                    "distance_mm": step, "rotation": fp.rot, "att": att})
        singles.sort(key=lambda m: m["distance_mm"])
        trials = [[m] for m in singles]
        pairs = []
        for i, m1 in enumerate(singles):
            for m2 in singles[i + 1:]:
                if m1["ref"] != m2["ref"]:
                    pairs.append([m1, m2])
        pairs.sort(key=lambda p: (p[0]["distance_mm"] + p[1]["distance_mm"], abs(p[0]["distance_mm"] - p[1]["distance_mm"])))
        found = False
        for trial in trials + pairs:
            if confirms >= max_confirm or found or R.out_of_budget():
                break
            if len(trial) == 2:
                att_all = trial[0]["att"] + [o for o in trial[1]["att"] if not any(o is x for x in trial[0]["att"])]
                b_ra = R.edited(b_r, drop=att_all)
                ok_legal = True
                for k, m in enumerate(trial):
                    other = trial[1 - k]
                    b_o = R.edited(b_ra, moves=[(other["ref"], *other["to"])])
                    fp = b_r.footprints[m["ref"]]
                    base = set(move_violations(b_ra, rules, m["ref"], fp.x, fp.y))
                    if [w for w in move_violations(b_o, rules, m["ref"], *m["to"]) if w not in base]:
                        ok_legal = False
                        break
                if not ok_legal:
                    continue
            ripped = list(ripped0)
            for m in trial:
                ripped += [o for o in m["att"] if not any(o is x for x in ripped)]
            pub = [_pub_move(m) for m in trial]
            ok, info = _confirm_move_reroute(cfg, board, net, sc, a, b, pub, ripped, fresh_tracks, fresh_vias)
            if not info.get("not_open"):
                confirms += 1
            if not ok:
                continue
            found = True
            cost = fc["cost"] - 3.0 + sum(1.0 + 2.0 * m["distance_mm"] for m in trial) + 0.5
            cand = {"action": "move_reroute", "ref": "+".join(m["ref"] for m in trial), "moves": pub,
                    "skip_set": [it["lead"].describe() for it in sel],
                    "attached_copper": [R.describe_obj(o) for o in ripped], "confirmed": True, "local_check": "pass",
                    "reroute_confirmed": True, "cost": round(cost, 3), **info}
            if len(trial) == 1:
                cand.update({k: pub[0][k] for k in ("class", "from", "to", "vector_mm", "distance_mm", "rotation")})
            out.append(cand)
    return out


def _owners_of(board, obj, stub_max: float) -> list[str]:
    """Parts whose same-net pad this track / via leaves from (attached copper)."""
    ends = []
    if hasattr(obj, "x0"):
        ends = [(obj.x0, obj.y0), (obj.x1, obj.y1)]
    elif hasattr(obj, "d"):
        for s in R.via_stubs(board, obj, stub_max):
            ends += [(s.x0, s.y0), (s.x1, s.y1)]
    out = []
    for p in board.pads():
        if p.net != obj.net or p.ref in out:
            continue
        b = L.grow(p.box, 0.01)
        if any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for x, y in ends):
            out.append(p.ref)
    return out


def _candidate_parts(sc: Scene, board, net, ranked, by_id, alley, band, include_ics, stub_max) -> list[str]:
    """Movable parts: pads among the blockers, owners of blocking copper (attached tracks / vias), then every part
    whose courtyard lies in the blocking alley (closest to the alley centre first)."""
    from shapely.geometry import box

    refs: list[str] = []

    def add(ref):
        if ref and ref in board.footprints and ref not in refs:
            cls = part_class(ref, band)
            if cls == "passive" or (include_ics and cls in ("ic", "other")):
                refs.append(ref)

    for oid in ranked:
        ob = by_id[oid]
        if ob.kind == "pad":
            add(ob.ref)
        elif ob.kind in ("track", "via") and ob.src is not None and not ob.fresh:
            for ref in _owners_of(board, ob.src, stub_max):
                add(ref)
    if alley:
        ab = box(*alley)
        cx, cy = (alley[0] + alley[2]) / 2, (alley[1] + alley[3]) / 2
        near = []
        for ref, fp in board.footprints.items():
            if fp.courtyard and box(*fp.courtyard).intersects(ab):
                near.append((math.hypot(fp.x - cx, fp.y - cy), ref))
        for _, ref in sorted(near):
            add(ref)
    return refs


def _swap_lab(sc: Scene, swaps, removed=()):
    """Label after moving parts' pad masks (swaps = [(fp, x, y, pad_obs)]) and removing obstacles."""
    added, taken = [], []
    for fp, x, y, pad_obs in swaps:
        moved = L.moved_pads(fp, x, y)
        for p in moved:
            ob = O.Obstacle(-1, "pad", net=p.net, ref=p.ref, pad=p.num)
            src = next((o for o in pad_obs if o.pad == p.num), None)
            O.add_pad_masks(ob, p, sc.g, sc.layers, src.clearance if src else 0.0, sc.track_w, sc.via_d)
            added.append(ob)
        taken += pad_obs
    taken = _uniq(list(taken) + list(removed))
    for ob in taken:
        sc.counts.remove(ob)
    for ob in added:
        sc.counts.add(ob)
    try:
        return sc.relabel()
    finally:
        for ob in added:
            sc.counts.remove(ob)
        for ob in taken:
            sc.counts.add(ob)


def _region_pts(sc: Scene, lab, isl, cap: int = 1200) -> np.ndarray:
    comps = set().union(*(_labels_at(lab, sc.raw_terminals[i]) for i in isl))
    g = sc.g
    if comps:
        reg = np.isin(lab, list(comps)).any(axis=0)
        edge = reg & _dilate4(~reg)
        ys, xs = np.nonzero(edge if edge.any() else reg)
    else:
        ys = xs = np.zeros(0, dtype=int)
    if not len(ys):
        cells = [(y, x) for i in isl for _, y, x in sc.raw_terminals[i]]
        if not cells:
            return np.zeros((0, 2))
        ys, xs = (np.array(v) for v in zip(*cells, strict=True))
    if len(ys) > cap:
        idx = np.linspace(0, len(ys) - 1, cap).astype(int)
        ys, xs = ys[idx], xs[idx]
    return np.stack([g.x0 + (xs + 0.5) * g.res, g.y0 + (ys + 0.5) * g.res], axis=1)


def _gap(sc: Scene, lab, start, goal) -> float:
    """Closest distance between the two reachable regions (smaller = the move opened more of the alley)."""
    a, b = _region_pts(sc, lab, start), _region_pts(sc, lab, goal)
    if not len(a) or not len(b):
        return math.inf
    best = math.inf
    for k in range(0, len(a), 512):
        d = np.sqrt(((a[k:k + 512, None, :] - b[None, :, :]) ** 2).sum(axis=2))
        best = min(best, float(d.min()))
    return best


def parse_moves(spec: str) -> list[tuple[str, float, float]]:
    """'C3:0,0.5;C4:0,0.5' -> [(ref, dx, dy)] (mm, KiCad axes: +y is south)."""
    out = []
    for part in (spec or "").replace(" ", "").split(";"):
        if not part:
            continue
        try:
            ref, vec = part.split(":")
            dx, dy = (float(v) for v in vec.split(","))
        except ValueError:
            raise ValueError(f"--try-move: expected REF:DX,DY[;REF:DX,DY], got {part!r}") from None
        out.append((ref, dx, dy))
    return out


def check_moves(cfg, board, net, sc: Scene, a, b, start, goal, moves, band, stub_max, fresh_tracks,
                fresh_vias) -> dict:
    """Evaluate a given move set (e.g. the designer's fix): joint legality with courtyards of ALL footprints, copper
    clearance and board edge as hard constraints, then whether it opens the route (and re-routes what it rips)."""
    rules = sc.rules
    ms = []
    for ref, dx, dy in moves:
        fp = board.footprints.get(ref)
        if fp is None:
            raise ValueError(f"--try-move: no footprint {ref!r}")
        ms.append({"ref": ref, "class": part_class(ref, band), "from": [round(fp.x, 4), round(fp.y, 4)],
                   "to": [round(fp.x + dx, 4), round(fp.y + dy, 4)], "vector_mm": [dx, dy],
                   "distance_mm": round(math.hypot(dx, dy), 4), "rotation": fp.rot, "fp": fp,
                   "att": R.attached_copper(board, ref, reach=2.0),
                   "pad_obs": [ob for ob in sc.obstacles if ob.kind == "pad" and ob.ref == ref]})
    out: dict = {"moves": [_pub_move(m) for m in ms], "violations": {}}
    att = []
    for m in ms:
        att += [o for o in m["att"] if not any(o is x for x in att)]
    b_att = R.edited(board, drop=att)
    for k, m in enumerate(ms):
        others = [(o["ref"], *o["to"]) for j, o in enumerate(ms) if j != k]
        fp = board.footprints[m["ref"]]
        base = set(move_violations(b_att, rules, m["ref"], fp.x, fp.y))
        why = [w for w in move_violations(R.edited(b_att, moves=others), rules, m["ref"], *m["to"]) if w not in base]
        if why:
            out["violations"][m["ref"]] = why
    out["legal"] = not out["violations"]
    lab = _swap_lab(sc, [(m["fp"], *m["to"], m["pad_obs"]) for m in ms], removed=_obstacles_for(sc, att))
    out["opens_route"] = bool(sc.joined(start, goal, lab))
    if out["legal"] and out["opens_route"] and att:
        ok, info = _confirm_move_reroute(cfg, board, net, sc, a, b, out["moves"], att, fresh_tracks, fresh_vias)
        out["reroute_confirmed"] = ok
        out["reroute_note"] = info.get("reroute_note")
    inside = all(_limit(band, m["class"]) > 0 and m["distance_mm"] <= _limit(band, m["class"]) + 1e-9 for m in ms)
    out["in_band"] = inside
    out["band"] = "off" if not any(_limit(band, m["class"]) > 0 for m in ms) else "set"
    out["verdict"] = ("rejected: " + "; ".join(f"{r}: {', '.join(w[:3])}" for r, w in out["violations"].items())
                      if not out["legal"] else "legal, opens the route" + (
                          "" if not att else " (attached copper re-routed)" if out.get("reroute_confirmed")
                          else " but the attached copper could not be re-routed") if out["opens_route"]
                      else "legal, but the route stays blocked")
    return out


def _pub_move(m: dict) -> dict:
    return {k: m[k] for k in ("ref", "class", "from", "to", "vector_mm", "distance_mm", "rotation")}


def _move_candidates(cfg, board, net, sc: Scene, a, b, start, goal, refs, steps_mm, band, stub_max,
                     fresh_tracks, fresh_vias, rejected, *, max_confirm: int = 4, max_pool: int = 16,
                     max_pair_tests: int = 80) -> list[dict]:
    rules = sc.rules
    out: list[dict] = []
    legal: list[dict] = []
    base_why: dict[str, set] = {}
    single_refs = set()
    for ref in refs:
        if R.out_of_budget():
            break
        fp = board.footprints[ref]
        cls = part_class(ref, band)
        base_why[ref] = set(move_violations(board, rules, ref, fp.x, fp.y))
        att = R.attached_copper(board, ref, reach=2.0)
        att_obs = _obstacles_for(sc, att)
        own = any(p.net == net for p in fp.pads)
        pad_obs = [ob for ob in sc.obstacles if ob.kind == "pad" and ob.ref == ref]
        for dname, ux, uy in DIRECTIONS:
            for step in steps_mm:
                nx_, ny_ = round(fp.x + ux * step, 4), round(fp.y + uy * step, 4)
                why = [w for w in move_violations(board, rules, ref, nx_, ny_) if w not in base_why[ref]]
                if why:
                    rejected.append({"ref": ref, "vector": dname, "step_mm": step, "why": why[:3]})
                    continue
                m = {"ref": ref, "class": cls, "from": [round(fp.x, 4), round(fp.y, 4)], "to": [nx_, ny_],
                     "vector_mm": [round(ux * step, 4), round(uy * step, 4)], "distance_mm": step, "rotation": fp.rot,
                     "fp": fp, "pad_obs": pad_obs, "att": att, "att_obs": att_obs, "own": own}
                if own:
                    ok = _joined_after_move_own(cfg, board, net, ref, nx_, ny_, sc, a, b, fresh_tracks, fresh_vias)
                    lab = None
                else:
                    lab = _swap_lab(sc, [(fp, nx_, ny_, pad_obs)], removed=att_obs)
                    ok = sc.joined(start, goal, lab)
                if ok:
                    out.append(_move_cand([m]))
                    single_refs.add(ref)
                    break   # smallest confirmed step in this direction
                if lab is not None:
                    m["gap"] = _gap(sc, lab, start, goal)
                    legal.append(m)
    # Two-move combinations among the moves that opened the alley most (different parts, jointly legal).
    pool, per_ref = [], {}
    for m in sorted(legal, key=lambda m: (m["gap"], m["distance_mm"])):
        if m["ref"] in single_refs or per_ref.get(m["ref"], 0) >= 6:
            continue
        per_ref[m["ref"]] = per_ref.get(m["ref"], 0) + 1
        pool.append(m)
        if len(pool) >= max_pool:
            break
    tests, combos = 0, 0
    for i, m1 in enumerate(pool):
        if R.out_of_budget():
            break
        for m2 in pool[i + 1:]:
            if m1["ref"] == m2["ref"] or tests >= max_pair_tests or combos >= 6:
                continue
            tests += 1
            b1 = R.edited(board, moves=[(m1["ref"], *m1["to"])])
            if [w for w in move_violations(b1, rules, m2["ref"], *m2["to"]) if w not in base_why[m2["ref"]]]:
                continue
            b2 = R.edited(board, moves=[(m2["ref"], *m2["to"])])
            if [w for w in move_violations(b2, rules, m1["ref"], *m1["to"]) if w not in base_why[m1["ref"]]]:
                continue
            lab = _swap_lab(sc, [(m1["fp"], *m1["to"], m1["pad_obs"]), (m2["fp"], *m2["to"], m2["pad_obs"])],
                            removed=m1["att_obs"] + m2["att_obs"])
            if sc.joined(start, goal, lab):
                out.append(_move_cand([m1, m2]))
                combos += 1
    # Move + reroute: rip the moved parts' attached copper, route the target, re-route the ripped nets.
    out.sort(key=lambda c: c["cost"])
    done = 0
    for c in out:
        if not c["_att"]:
            continue
        if done >= max_confirm:
            c["reroute_note"] = "not checked (confirmation budget)"
            continue
        done += 1
        ok, info = _confirm_move_reroute(cfg, board, net, sc, a, b, c["moves"], c["_att"], fresh_tracks, fresh_vias)
        c.update(info)
        c["reroute_confirmed"] = ok
        if not ok:
            c["cost"] = round(c["cost"] + 3.0, 3)
    for c in out:
        c.pop("_att", None)
    return out


def _move_cand(ms: list[dict]) -> dict:
    att = []
    for m in ms:
        for o in m["att"]:
            if not any(o is x for x in att):
                att.append(o)
    pub = [_pub_move(m) for m in ms]
    cost = sum(1.0 + 2.0 * m["distance_mm"] for m in ms) + 0.5 * len(att) + (0.5 if len(ms) > 1 else 0.0)
    if len(ms) == 1:
        cand = {"action": "move_reroute" if att else "move_part", **pub[0]}
    else:
        cand = {"action": "move_reroute" if att else "move_parts", "ref": "+".join(m["ref"] for m in ms)}
    cand.update(moves=pub, attached_copper=[R.describe_obj(o) for o in att], confirmed=True, local_check="pass",
                cost=round(cost, 3), _att=att)
    if not att:
        cand["plan"] = {"moves": [{"ref": m["ref"], "to": m["to"]} for m in pub], "drop": [], "add_tracks": [],
                        "add_vias": []}
    return cand


def _map_island(sc: Scene, sc1: Scene, i: int, mv: list[dict], board) -> int:
    pt = sc.shapes[i].representative_point()
    x, y = pt.x, pt.y
    for m in mv:
        fp = board.footprints[m["ref"]]
        if any(p.net == sc.net and sc.shapes[i].distance(_pt(p)) < 1e-6 for p in fp.pads):
            x, y = x + m["vector_mm"][0], y + m["vector_mm"][1]
            break
    return sc1.island_at(x, y)


SPARE_MM = 1.0   # target-first variant: no target via this close to a ripped net's pad (keeps its escape open)


def _spare_vias(sc: Scene, board, nets, r: float):
    """sc.viaok without the via sites within r of any pad of the given nets (pads on the scene grid only)."""
    import numpy as np

    g = sc.g
    viaok = sc.viaok.copy()
    ny, nx = viaok.shape
    yy, xx = np.mgrid[0:ny, 0:nx]
    cx, cy = g.x0 + (xx + 0.5) * g.res, g.y0 + (yy + 0.5) * g.res
    for fp in board.footprints.values():
        for p in fp.pads:
            if p.net in nets and g.x0 - r <= p.x <= g.x0 + nx * g.res + r and g.y0 - r <= p.y <= g.y0 + ny * g.res + r:
                viaok &= (cx - p.x) ** 2 + (cy - p.y) ** 2 > r * r
    return viaok


def _confirm_move_reroute(cfg, board, net, sc: Scene, a, b, mv, ripped, fresh_tracks, fresh_vias):
    """Moves + ripped copper, then the target path and every ripped net re-routed (windowed), in two orders:
    target first, else ripped nets first. Returns (ok, info with the plan)."""
    rmargin = float((cfg.get("reroute") or {}).get("margin", 2.0)) + 3.0
    b1 = R.edited(board, drop=ripped, moves=[(m["ref"], *m["to"]) for m in mv])
    nets = list(dict.fromkeys(o.net for o in ripped))
    sc0 = Scene(cfg, b1, net, track_w=sc.track_w, fresh_tracks=fresh_tracks, fresh_vias=fresh_vias)
    if len(sc0.islands) >= 2 and sc0.g is not None:
        ia, ib = _map_island(sc, sc0, a, mv, board), _map_island(sc, sc0, b, mv, board)
        if ia != ib and not sc0.joined([ia], [ib]):
            # Cheap pre-check: with the copper ripped and the parts moved the target still has no way through.
            return False, {"reroutes": [], "reroute_note": f"{net}: still blocked after the move with the ripped "
                           f"copper gone", "not_open": True}
    last: dict = {}
    notes: list[str] = []
    for order in ("target_spared", "target_first", "ripped_first"):
        steps = ([("net", n) for n in nets] + [("target", net)]) if order == "ripped_first" \
            else ([("target", net)] + [("net", n) for n in nets])
        b2 = b1
        tt, tv, add_t, add_v, reroutes = [], [], [], [], []
        failed = None
        for kind, fnet in steps:
            if kind == "target":
                sc1 = Scene(cfg, b2, net, track_w=sc.track_w, fresh_tracks=fresh_tracks, fresh_vias=fresh_vias)
                if len(sc1.islands) >= 2 and sc1.g is not None:
                    ia, ib = _map_island(sc, sc1, a, mv, board), _map_island(sc, sc1, b, mv, board)
                    if ia != ib:
                        viaok = _spare_vias(sc1, b2, set(nets) - set(cfg.get("planes") or {}), SPARE_MM) if order == "target_spared" else None
                        path = R.find_path(sc1, [ia], [ib], viaok=viaok)
                        if path is None:
                            failed = f"{net}: no A* path after the move with the ripped copper gone"
                            break
                        tt, tv = R.path_copper(sc1, path)
                        b2 = R.edited(b2, add_tracks=tt, add_vias=tv)
                continue
            pts = [p for o in ripped if o.net == fnet for p in R.obj_points(o)]
            for m in mv:
                pts += [(p.x, p.y) for p in b1.footprints[m["ref"]].pads if p.net == fnet]
            win = R.bbox(pts, rmargin)
            n0 = R.islands_in(cfg, board, fnet, win)
            res = R.connect(cfg, b2, fnet, window=win, fresh_tracks=fresh_tracks, fresh_vias=fresh_vias, target=n0)
            reroutes.append({"net": fnet, "ok": res["ok"], "islands_in_window": {"before": n0,
                             "after_rip": res["islands_before"], "after": res["islands_after"]},
                             "tracks": len(res["tracks"]), "vias": len(res["vias"]), "length_mm": res["length_mm"]})
            if not res["ok"]:
                failed = f"{fnet} could not be re-routed after the move"
                break
            b2 = R.edited(b2, add_tracks=res["tracks"], add_vias=res["vias"])
            add_t += res["tracks"]
            add_v += res["vias"]
        if failed is None:
            seen, drop = set(), []
            for o in ripped:
                if id(o) not in seen:
                    seen.add(id(o))
                    drop.append(R.describe_obj(o))
            plan = {"moves": [{"ref": m["ref"], "to": m["to"]} for m in mv], "drop": drop,
                    "add_tracks": tt + add_t, "add_vias": tv + add_v}
            return True, {"reroutes": reroutes, "plan": plan, "route_order": order,
                          "target_path": {"tracks": len(tt), "vias": len(tv), "length_mm": R.copper_length(tt),
                                          "layers": sorted({t["layer"] for t in tt})}}
        notes.append(f"{order.replace('_', ' ')}: {failed}")
        last = {"reroutes": reroutes, "reroute_note": "; ".join(notes)}
    return False, last


def _limit(band: dict, cls: str) -> float:
    return float((band.get("passives_mm") if cls == "passive" else band.get("ics_mm") if cls == "ic" else 0.0) or 0.0)


def _band_candidate(net: str, c: dict, band: dict) -> None:
    if c["action"].startswith("rehome"):
        return
    ms = c.get("moves") or [c]
    inside = all(_limit(band, m["class"]) > 0 and m["distance_mm"] <= _limit(band, m["class"]) + 1e-9 for m in ms)
    if not inside:
        c["autonomy"] = "owner_question"
        c["owner_question"] = _owner_question_multi(net, c, band) if len(ms) > 1 or c["action"] == "move_reroute" \
            else _owner_question(net, c, band)
        return
    if c["action"] == "move_reroute" and not c.get("reroute_confirmed"):
        c["autonomy"] = "needs_rip"
        c["how"] = (f"in band, but the attached copper ({len(c['attached_copper'])} item(s)) could not be re-routed "
                    f"automatically: ohmai layout reroute-region --region {ms[0]['ref']} --ripup {net},<their nets>")
        return
    c["autonomy"] = "in_band"
    c["how"] = (f"ohmai layout why-blocked --net {net} --apply-unblock (one apply-changes transaction"
                + (": moves + ripped copper + new routes" if c["action"] == "move_reroute" else "") + ")")


def _owner_question_multi(net: str, cand: dict, band: dict) -> str:
    ms = cand.get("moves") or [cand]
    what = " and ".join(f"{m['ref']} by ({m['vector_mm'][0]:+.2f}, {m['vector_mm'][1]:+.2f}) mm, {_fmt_xy(m['from'])} -> "
                        f"{_fmt_xy(m['to'])}" for m in ms)
    rip = (f" The moved parts' attached copper ({len(cand['attached_copper'])} item(s)) is ripped and re-routed in the "
           f"same transaction." if cand.get("attached_copper") else "")
    limits = ", ".join(sorted({f"{m['class']} limit {_limit(band, m['class']):.2f} mm" for m in ms}))
    return (f"Move {what} to open a route for {net}? Context: placement-only change, no schematic or rule change; "
            f"outside the autonomy band ({limits} in layout.yaml autonomous_moves).{rip} A (recommended): allow the "
            f"move(s) - the route was confirmed by why-blocked. B: keep the placement - the agent looks for a "
            f"reroute or a different part move.")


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
def _astar_confirmed(c: dict) -> bool:
    """True only when A* actually routed the target (and every ripped net, for a rehome / move_reroute)."""
    if c["action"].startswith("rehome"):
        return bool(c.get("rehome_confirmed"))
    if c["action"] == "move_reroute":
        return bool(c.get("reroute_confirmed") or not c.get("attached_copper"))
    return bool(c.get("confirmed", True))


def _cand_text(c: dict) -> str:
    act = c["action"]
    if act in ("move_part", "move_parts", "move_reroute"):
        ms = c.get("moves") or [c]
        what = " + ".join(f"move {m['ref']} ({m['class']}) by ({m['vector_mm'][0]:+.2f}, {m['vector_mm'][1]:+.2f}) mm"
                          for m in ms)
        if act == "move_reroute":
            rr = ", ".join(r["net"] for r in c.get("reroutes") or []) or "-"
            tp = c.get("target_path") or {}
            what += (f", rip {len(c['attached_copper'])} attached item(s) and re-route ({rr})"
                     + (f"; target path {tp.get('length_mm')} mm on {'/'.join(tp.get('layers') or [])}" if tp else "")
                     + ("" if c.get("reroute_confirmed") else f" [reroute NOT confirmed: "
                        f"{c.get('reroute_note', 'unchecked')}]"))
        return what
    obs = c.get("obstacles") or [c["obstacle"]]
    what = "rehome " + " + ".join(f"{o['kind']} {o.get('net') or 'no net'} at {_fmt_xy(o.get('at') or o.get('from'))}"
                                  for o in obs)
    if c.get("rehome_confirmed"):
        tp = c.get("target_path") or {}
        what += (f" (re-route confirmed for {', '.join(r['net'] for r in c.get('rehomes') or [])}; target path "
                 f"{tp.get('length_mm')} mm on {'/'.join(tp.get('layers') or [])})")
    else:
        what += f" (rehome not confirmed: {c.get('rehome_note', 'unchecked')})"
    return what


def format_text(rep: dict) -> str:
    net = rep["net"]
    st = rep.get("status")
    if st != "blocked":
        msg = {"connected": "already connected", "reachable": "reachable by flood fill (not blocked by foreign copper)",
               "no_grid": "no routing window"}.get(st, st)
        return f"why-blocked {net}: {msg}" + (f"\n  note: {rep['note']}" if st == "reachable" else "")
    pr = rep["pair"]

    def side(k):
        p = pr[k]
        pads = ", ".join(p.get("pads") or []) or "no pads"
        return f"island {p['island']} [{pads}] at {_fmt_xy(p['at'])}"

    lines = [f"why-blocked {net}: {rep['islands']} islands, blocked between {side('from')} and {side('to')} "
             f"(copper gap {pr['gap_mm']} mm, width {rep['track_width_mm']} mm)",
             f"  pair chosen: {pr.get('reason', 'closest split pair')}"]
    others = [d for d in rep.get("islands_detail", []) if d["island"] not in (pr["from"]["island"], pr["to"]["island"])]
    if others:
        lines.append("  other islands: " + "; ".join(f"{d['island']} [{', '.join(d['pads']) or 'no pads'}]"
                                                    for d in others[:6]))
    if rep.get("autonomy_note"):
        lines.append("  " + rep["autonomy_note"])
    if rep.get("by_category"):
        lines.append("  causes: " + ", ".join(f"{k} x{v}" for k, v in rep["by_category"].items()))
    for bl in rep.get("blockers", [])[:6]:
        at = bl.get("at") or bl.get("from")
        kind = "pour" if "pour" in bl.get("categories", []) else bl["kind"]
        lines.append(f"  - {'/'.join(bl['categories'])}: {kind} {bl.get('ref', '')}{'.' + bl['pad'] if bl.get('pad') else ''}"
                     f" [{bl.get('net') or 'no net'}]" + (f" at {_fmt_xy(at)}" if at else "")
                     + (f" clearance {bl['clearance_mm']} mm" if "clearance_mm" in bl else "")
                     + (f" ({bl['clearance_rule']})" if bl.get("clearance_rule") else "")
                     + (f" -> {bl['reason']}" if bl.get("reason") else ""))
    confirmed = [c for c in rep.get("candidates") or [] if c.get("astar_confirmed")]
    pending = [c for c in rep.get("candidates") or [] if not c.get("astar_confirmed")]
    if confirmed:
        lines.append("  unblock candidates (A* routed and confirmed):")
        for c in confirmed[:6]:
            lines.append(f"  {c['rank']}. [{c['autonomy']}] {_cand_text(c)} (cost {c['cost']})")
    if pending:
        lines.append("  not A*-confirmed (flood fill only, or a ripped net could not be re-routed):")
        for c in pending[:6]:
            lines.append(f"  {c['rank']}. [{c['autonomy']}] {_cand_text(c)} (cost {c['cost']})")
    if not confirmed and not pending:
        lines.append("  no small unblock found")
    tm = rep.get("tried_moves")
    if tm:
        mv = ", ".join(f"{m['ref']} ({m['vector_mm'][0]:+.2f}, {m['vector_mm'][1]:+.2f}) mm" for m in tm["moves"])
        lines.append(f"  --try-move {mv}: {tm['verdict']}" + ("" if tm["in_band"] else " [autonomy band off in layout.yaml]" if tm.get("band") == "off"
                                                      else " [outside the autonomy band]"))
    for opt in rep.get("agent_options", []):
        lines.append(f"  agent option: {opt}")
    if rep.get("escalate_if_agent_options_fail"):
        lines.append(f"  only if those fail, ask the owner: {rep['escalate_if_agent_options_fail']}")
    for q in rep.get("owner_questions", []):
        lines.append(f"  owner question: {q}")
    for n in rep.get("notes", []):
        lines.append(f"  note: {n}")
    if "elapsed_s" in rep:
        lines.append(f"  searched {rep['elapsed_s']} s" + (" (quick)" if rep.get("quick") else ""))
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
                   native: bool = True, tool: str = "ohmai layout why-blocked") -> str:
    ms = cand.get("moves") or [cand]
    others = [c for c in rep.get("candidates", []) if c is not cand][:3]
    alt = "; ".join(f"{_cand_text(c)} [{c['autonomy']}]" for c in others) or "none"
    causes = ", ".join(f"{k} x{v}" for k, v in (rep.get("by_category") or {}).items()) or "n/a"
    moved = " + ".join(f"{m['ref']} ({m['vector_mm'][0]:+.2f}, {m['vector_mm'][1]:+.2f}) mm" for m in ms)
    limits = ", ".join(sorted({f"{m['class']} <= {_limit(band, m['class']):.2f} mm" for m in ms}))
    machine = {"kind": "autonomous_move", "net": net, "tool": tool,
               "moves": [{"ref": m["ref"], "from": m["from"], "to": m["to"], "vector_mm": m["vector_mm"],
                          "class": m["class"], "band_mm": _limit(band, m["class"])} for m in ms]}
    if len(ms) == 1:
        machine.update(ref=ms[0]["ref"], **{"from": ms[0]["from"]}, to=ms[0]["to"], vector_mm=ms[0]["vector_mm"],
                       band_mm=_limit(band, ms[0]["class"]), **{"class": ms[0]["class"]})
    rip = cand.get("attached_copper") if cand.get("action") == "move_reroute" else []
    if rip:
        machine["rerouted_nets"] = [r["net"] for r in cand.get("reroutes") or []]
    decision = "; ".join(f"move {m['ref']} from {_fmt_xy(m['from'])} to {_fmt_xy(m['to'])}" for m in ms)
    if rip:
        decision += (f"; rip its attached copper ({len(rip)} item(s)) and re-route "
                     f"{', '.join(machine['rerouted_nets']) or 'it'} plus {net} in the same transaction")
    revert = " and ".join(f"{m['ref']} back to {_fmt_xy(m['from'])}" for m in ms)
    return (f"## {did}: In-band move {moved} to route {net}   ({when}, phase {phase})\n"
            f"- Decided by: agent, within the owner-set autonomy band (layout.yaml autonomous_moves: {limits})\n"
            f"- Decision: {decision}\n"
            f"- Options considered: {alt}\n"
            f"- Why: {net} could not be joined; why-blocked causes: {causes}. A reachability re-check confirmed "
            f"the move opens the route" + ("; the ripped copper was re-routed and confirmed" if rip else "")
            + "; local clearance check passed"
            + ("; native refill/DRC passed.\n" if native else "; native refill/DRC not run (--no-native).\n")
            + f"- Consequences: placement-only (plus copper re-route); no schematic, rule or clearance change. Revert by "
            f"moving {revert}" + (" and re-routing the ripped nets" if rip else "") + ".\n"
            f"- PR / ref: {tool}\n"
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
    if cand.get("plan") is not None and cand["action"] in ("move_reroute", "move_parts"):
        return _apply_plan_candidate(cfg, rep, cand, band, dry_run=dry_run, native=native, goal=goal, tool=tool)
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


def _apply_plan_candidate(cfg: dict, rep: dict, cand: dict, band: dict, *, dry_run: bool, native: bool,
                          goal: str | None, tool: str) -> dict:
    """In-band move(s) + re-route as ONE apply-changes transaction; gate: no touched net gains islands and the
    target net loses at least one."""
    from . import reroute

    net = rep.get("net")
    board_path = Path(cfg["board"])
    board = L.load(board_path)
    rules = cfg.get("rules_resolved") or {}
    ms = cand.get("moves") or [cand]
    out: dict = {"applied": False, "dry_run": dry_run, "native": native,
                 "moves": [{k: m[k] for k in ("ref", "class", "from", "to", "vector_mm", "distance_mm")} for m in ms]}
    for m in ms:
        fp = board.footprints.get(m["ref"])
        if fp is None or abs(fp.x - m["from"][0]) > 1e-4 or abs(fp.y - m["from"][1]) > 1e-4:
            out["reason"] = f"{m['ref']} moved since the diagnosis; re-run {tool}"
            return out
    moved = R.edited(board, moves=[(m["ref"], *m["to"]) for m in ms[:-1]])
    for k, m in enumerate(ms):
        others = R.edited(board, moves=[(x["ref"], *x["to"]) for j, x in enumerate(ms) if j != k])
        fp = board.footprints[m["ref"]]
        base_why = set(move_violations(board, rules, m["ref"], fp.x, fp.y))
        why = [w for w in move_violations(others, rules, m["ref"], *m["to"]) if w not in base_why]
        if why:
            out.update(reason="local clearance check failed", local_check=why)
            return out
    del moved
    out["local_check"] = "pass"
    plan = cand["plan"]
    nets = list(dict.fromkeys([net] + [d["net"] for d in plan.get("drop") or []]))
    before = {n: R.islands_in(cfg, board, n) for n in nets}

    def gate(candidate: Path) -> list[str]:
        cb = L.load(Path(candidate))
        fails = []
        for n in nets:
            k = R.islands_in(cfg, cb, n)
            if n == net and plan.get("add_tracks") and k >= before[n]:
                fails.append(f"{n}: still {k} islands (was {before[n]})")
            elif k > before[n]:
                fails.append(f"{n}: {k} islands (was {before[n]})")
        return fails

    res = reroute.apply_plan(cfg, plan, dry_run=dry_run, native=native, gate=gate, tag="unblock")
    out["transaction"] = res
    if not res.get("ok"):
        out["reason"] = res.get("error") or "transaction refused (board unchanged)"
        return out
    applied = bool(res.get("applied"))
    out["applied"] = applied
    when = date.today().isoformat()
    root = Path(cfg.get("root") or board_path.parent)
    if applied and band.get("require_decision_log", True):
        did, log = append_decision(root, lambda d: decision_entry(d, net, cand, band, rep, when, native=native,
                                                                  tool=f"ohmai layout {tool} --apply-unblock"))
        out["decision"] = {"id": did, "log": str(log)}
    else:
        did = "D-xxx"
        out["decision"] = None
    moved_txt = " + ".join(f"{m['ref']} ({m['vector_mm'][0]:+.2f}, {m['vector_mm'][1]:+.2f}) mm" for m in ms)
    out["summary"] = (f"{did}: moved {moved_txt}"
                      + (f", re-routed {len(plan.get('add_tracks') or [])} track(s) / {len(plan.get('add_vias') or [])} "
                         f"via(s)" if plan.get("add_tracks") else "")
                      + f" to {goal or 'route ' + str(net)} (one transaction"
                      + (", native DRC pass" if native else ", local writer only") + ")")
    if dry_run:
        out["summary"] = "[dry run] " + out["summary"]
    return out
