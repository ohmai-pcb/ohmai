# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Escape planning for fine-pitch ICs (`ohmai layout escape-plan`, check `escape-plan`).

Before power copper goes down, reserve one legal escape for every connected signal pin of a QFN/QFP/DFN/SOIC-class
part, jointly, so the reservations do not fight each other:

- the neck inside the pad comes first: class width, then the narrowest legal track, centred or shifted sideways;
  if no neck clears the neighbour pins, the pin is `pitch_clearance` (rules vs package, not placement);
- candidates per pin: a via site reached by a short F-layer stub from the pin toe (a grid of outward / lateral
  offsets, so staggered rings come out naturally), a stub straight out to open space, or a stub to a nearby
  same-net pad;
- every candidate is checked against fixed objects with the board's rules: pair / net-class / footprint-rule
  clearance to foreign pads, tracks, vias and pours, hole-to-hole, board edge, `layout.yaml` keepouts and unfilled
  zone outlines, other parts' courtyards (vias only, unless `via_in_courtyard`), and no via in a pad;
- the joint solve builds pairwise conflict matrices (copper clearance between nets, hole-to-hole between all
  vias), takes a most-constrained-first greedy assignment and, if pins are left over, a budgeted
  branch-and-bound with forward checking that escapes the most pins.

Power / ground pins whose net is poured (`planes`, filled zones, or `escape_plan.pour_nets`) are `pour`; exposed
pads, pins already carrying copper, no-connect and single-pin nets need no site. An unescaped pin reports why
(`clearance:copper` - foreign copper in the way, `clearance:rule` - the part's own neighbour pin under its rule,
`pitch_clearance` - the rule needs more than the pitch allows, with `required_mm` / `available_mm`, `packing`,
`keepout`, `courtyard`, `board_edge`, `no_open_space`) and the objects in the way (`blocker_ids`). Fixes never
include a rule change: rule-vs-pitch pins get a same-layer escape or a passive move to try instead.

`placement_feedback` then tries small cardinal moves of nearby passives (phase-1 machinery and autonomy bands in
`blocked.py`) and keeps the ones a re-run of the planner confirms. `--write-reservations` writes the plan to a
sidecar JSON that handroute and fanout treat as foreign copper, so power routing cannot eat the escape sites.
"""

from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path

import numpy as np

from . import blocked as B
from . import placement as L
from .config import DEFAULTS as _CONFIG_DEFAULTS

DEFAULTS = _CONFIG_DEFAULTS["escape_plan"]
VIA_COST = 1.0
MAX_DOMAIN = 60         # cheapest candidates per pin the joint search considers
NODE_BUDGET = 20000     # branch-and-bound nodes before the best assignment so far is kept
STUB_COST = 0.5


# ---------------------------------------------------------------- model
class _Ob:
    __slots__ = ("kind", "net", "ref", "pad", "layers", "geom", "drill", "center", "no_tracks", "no_vias", "name")

    def __init__(self, kind, geom, *, net=None, ref=None, pad=None, layers=None, drill=0.0, center=None,
                 no_tracks=True, no_vias=True, name=""):
        self.kind, self.geom, self.net, self.ref, self.pad = kind, geom, net, ref, pad
        self.layers, self.drill, self.center = layers, drill, center
        self.no_tracks, self.no_vias, self.name = no_tracks, no_vias, name

    def describe(self) -> dict:
        out = {"kind": self.kind, "name": self.name}
        if self.net:
            out["net"] = self.net
        if self.ref:
            out["ref"] = self.ref
        return out


_rot_box = L.rot_box


def _keepout_items(cfg: dict, board) -> list[_Ob]:
    from shapely.geometry import box

    out = []
    for item in cfg.get("keepouts") or []:
        if not isinstance(item, dict):
            continue
        ref = item.get("ref")
        fp = board.footprints.get(ref) if ref else None
        raw = item.get("box")
        if raw is not None:
            b4 = tuple(float(v) for v in raw)
            kbox = (min(b4[0], b4[2]), min(b4[1], b4[3]), max(b4[0], b4[2]), max(b4[1], b4[3]))
            if fp is not None and (item.get("relative") is True or (item.get("relative") is None
                                                                     and max(abs(v) for v in b4) < 25.0)):
                kbox = _rot_box(kbox, fp.x, fp.y, fp.rot)
        elif fp is not None and fp.courtyard is not None:
            kbox = fp.courtyard
        else:
            continue
        no_copper = bool(item.get("no_copper", "no_tracks" not in item and "no_vias" not in item))
        layers = set(item.get("layers") or ([fp.layer] if fp else ["F.Cu", "B.Cu"]))
        out.append(_Ob("keepout", box(*kbox), layers=layers, ref=ref,
                       no_tracks=bool(item.get("no_tracks", no_copper)), no_vias=bool(item.get("no_vias", no_copper)),
                       name=item.get("name") or f"keepout:{ref or 'box'}"))
    return out


def _fixed(board, cfg: dict, ic_ref: str) -> list[_Ob]:
    from shapely.geometry import LineString, Point, Polygon, box

    planes = set((cfg.get("planes") or {}).keys())
    obs: list[_Ob] = []
    for p in board.pads():
        obs.append(_Ob("pad", box(*p.box), net=p.net, ref=p.ref, pad=p.num, layers=L._cu(p.layers) or None,
                       drill=p.drill if p.hole else 0.0, center=(p.x, p.y), name=f"pad {p.ref}.{p.num}"))
    for s in board.segments:
        obs.append(_Ob("track", LineString([(s.x0, s.y0), (s.x1, s.y1)]).buffer(s.width / 2), net=s.net,
                       layers={s.layer}, name=f"track {s.net or 'no net'} {s.layer}"))
    for v in board.vias:
        obs.append(_Ob("via", Point(v.x, v.y).buffer(v.size / 2), net=v.net, layers=None, drill=v.drill,
                       center=(v.x, v.y), name=f"via {v.net or 'no net'} ({v.x:.2f},{v.y:.2f})"))
    for z in getattr(board, "zones", []) or []:
        pts = getattr(z, "polygon", None)
        shape = Polygon(pts) if pts else box(*z.box)
        if not shape.is_valid:
            shape = shape.buffer(0)
        if shape.is_empty:
            continue
        if getattr(z, "filled", True):
            if z.net in planes:
                continue        # repourable plane: vias and stubs may pierce it (refill clears them)
            obs.append(_Ob("zone", shape, net=z.net, layers={z.layer}, name=f"zone {z.net or 'no net'} {z.layer}"))
        else:
            obs.append(_Ob("keepout", box(*z.box), net=z.net, layers={z.layer},
                           name=f"zone outline {z.net or 'no net'} {z.layer}"))
    obs.extend(_keepout_items(cfg, board))
    for fp in board.footprints.values():
        if fp.ref == ic_ref:
            continue
        for cy in fp.courtyards or ([fp.courtyard] if fp.courtyard else []):
            obs.append(_Ob("courtyard", box(*cy), ref=fp.ref, layers={fp.layer}, name=f"courtyard {fp.ref}"))
    return obs


def _pour_nets(board, cfg: dict, ep: dict) -> list:
    if ep.get("pour_nets") is not None:
        return [re.compile(p) for p in ep["pour_nets"]]
    nets = set((cfg.get("planes") or {}).keys())
    nets.update(z.net for z in getattr(board, "zones", []) or [] if getattr(z, "filled", True) and z.net)
    return [re.compile("^" + re.escape(n) + "$") for n in sorted(nets)]


def _clearance(rules: dict, net: str, ob: _Ob, ic_ref: str) -> float:
    from . import steps as S

    cl = S._pair_clearance(rules, net, ob.net)
    if ob.kind == "pad":
        cl = max(cl, S._footprint_clearance(rules, ic_ref, ob.ref, pair_ok=True))
    return cl


# ---------------------------------------------------------------- planner
def _pin_geometry(fp, pin):
    """(outward unit vector, toe point) for a perimeter pin."""
    dx, dy = pin.x - fp.x, pin.y - fp.y
    if abs(dx) >= abs(dy):
        u = (1.0 if dx > 0 else -1.0, 0.0)
        toe = (pin.box[2] if dx > 0 else pin.box[0], pin.y)
    else:
        u = (0.0, 1.0 if dy > 0 else -1.0)
        toe = (pin.x, pin.box[3] if dy > 0 else pin.box[1])
    return u, toe


class Plan:
    def __init__(self, cfg: dict, board, ref: str):
        from shapely import STRtree

        from . import escape
        from . import steps as S

        self.cfg, self.board, self.ref = cfg, board, ref
        self.ep = {**DEFAULTS, **(cfg.get("escape_plan") or {})}
        self.rules = cfg.get("rules_resolved") or {}
        fp = board.footprints.get(ref)
        if fp is None:
            raise ValueError(f"escape-plan: no footprint {ref!r} on the board")
        self.fp = fp
        self.pins, self.epad = escape.body_pads(fp)
        self.obs = _fixed(board, cfg, ref)
        self.tree = STRtree([o.geom for o in self.obs])
        self.edge = board.edge_box
        self.hole_hole = float(self.rules.get("hole_hole", self.rules.get("hole_to_hole", 0.25)))
        self.edge_cl = float(self.rules.get("edge") or 0.0)
        self.pour = _pour_nets(board, cfg, self.ep)
        self.skip = [re.compile(p) for p in self.ep.get("skip_nets") or []]
        # escape_room.parts[].skip_nets for this part (nets fanout / hot-loop copper handles) count as skipped too.
        for part in ((cfg.get("escape_room") or {}).get("parts") or []):
            if isinstance(part, dict) and part.get("ref") == ref:
                self.skip += [re.compile(p) for p in part.get("skip_nets") or []]
        counts: dict[str, int] = {}
        for p in board.pads():
            if p.net:
                counts[p.net] = counts.get(p.net, 0) + 1
        self.net_pads = counts
        self.net_copper = {s.net for s in board.segments} | {v.net for v in board.vias}
        self.S = S
        self._open = None
        self._pitch: dict[str, dict] = {}

    # ------------------------------------------------------------ open space
    def _open_mask(self, track_w: float):
        """Free single-layer raster (all copper as obstacles) and which cells reach open space."""
        from . import grid as grid_mod
        from . import obstacles as O

        if self._open is not None:
            return self._open
        fp = self.fp
        cy = fp.courtyard or (min(p.box[0] for p in fp.pads), min(p.box[1] for p in fp.pads),
                              max(p.box[2] for p in fp.pads), max(p.box[3] for p in fp.pads))
        reach = float(self.ep["open_reach"])
        eb = self.edge or (cy[0] - 50, cy[1] - 50, cy[2] + 50, cy[3] + 50)
        win = (max(eb[0], cy[0] - reach - 1.0), max(eb[1], cy[1] - reach - 1.0),
               min(eb[2], cy[2] + reach + 1.0), min(eb[3], cy[3] + reach + 1.0))
        g = grid_mod.Grid.around(win, 0.05)
        layer = fp.layer
        obstacles = O.build(_clip_board(self.board, win), "", [layer], self.rules, g, eb, track_w, 0.45, 0.2,
                            planes=self.cfg.get("planes") or {})
        free, _ = O.rasterize(obstacles, g, [0])
        lab = B.label({0: free[0]}, np.zeros((g.ny, g.nx), dtype=bool))[0]
        xs = g.x0 + (np.arange(g.nx) + 0.5) * g.res
        ys = g.y0 + (np.arange(g.ny) + 0.5) * g.res
        far = ((xs[None, :] < cy[0] - reach) | (xs[None, :] > cy[2] + reach)
               | (ys[:, None] < cy[1] - reach) | (ys[:, None] > cy[3] + reach))
        open_labels = set(np.unique(lab[far & (lab >= 0)]).tolist())
        self._open = (g, lab, open_labels)
        return self._open

    def _is_open(self, x: float, y: float, track_w: float) -> bool:
        g, lab, open_labels = self._open_mask(track_w)
        ix, iy = g.cell(x, y)
        if not (0 <= ix < g.nx and 0 <= iy < g.ny):
            return True
        return int(lab[iy, ix]) in open_labels

    # ------------------------------------------------------------ candidates
    def _net_params(self, net: str) -> dict:
        S = self.S
        nc = S._class_for_net(self.rules, net)
        nc["min_width"] = max(nc["min_width"], float(self.rules.get("min_track_width") or 0.127))
        w = min(S._handroute_try_widths(self.cfg.get("handroute") or {}, nc, net))
        return {"w": w, "via_d": float(nc["via_d"]), "via_h": float(nc["via_h"])}

    def _check(self, pin, net, geoms, kind: str, prm: dict, layer: str):
        """Vectorized legality of candidate geometries (points for vias, lines for stubs).
        Returns (ok mask, reason index per candidate or -1)."""
        import shapely

        n = len(geoms)
        ok = np.ones(n, dtype=bool)
        why = np.full(n, -1, dtype=np.int64)
        arr = np.array(geoms, dtype=object)
        rv = prm["via_d"] / 2
        half = prm["w"] / 2
        bb = shapely.total_bounds(arr)
        region = shapely.box(bb[0] - 1.0, bb[1] - 1.0, bb[2] + 1.0, bb[3] + 1.0)
        for idx in self.tree.query(region):
            ob = self.obs[int(idx)]
            if kind == "via":
                if ob.kind == "courtyard":
                    if self.ep["via_in_courtyard"]:
                        continue
                    need = rv
                elif ob.kind == "keepout":
                    if not ob.no_vias:
                        continue
                    need = rv
                elif self.S._same_net(ob.net, net):
                    need = rv if ob.kind == "pad" else -1.0       # no via in (own-net) pad
                else:
                    need = rv + _clearance(self.rules, net, ob, self.ref)
                bad = np.zeros(n, dtype=bool)
                if need >= 0:
                    bad |= shapely.distance(ob.geom, arr) < need - 1e-6
                if ob.drill and ob.center is not None:
                    c = shapely.points(*ob.center)
                    bad |= shapely.distance(c, arr) < ob.drill / 2 + prm["via_h"] / 2 + self.hole_hole - 1e-6
            else:
                if ob.layers is not None and layer not in ob.layers:
                    continue
                if ob.kind == "courtyard":
                    continue
                if ob.kind == "keepout":
                    if not ob.no_tracks:
                        continue
                    need = half
                elif self.S._same_net(ob.net, net):
                    continue
                else:
                    need = half + _clearance(self.rules, net, ob, self.ref)
                bad = shapely.distance(ob.geom, arr) < need - 1e-6
            fresh = bad & ok
            why[fresh] = int(idx)
            ok &= ~bad
        if self.edge:
            e = self.edge
            m = (rv if kind == "via" else half) + self.edge_cl
            b = shapely.bounds(arr)
            bad = (b[:, 0] < e[0] + m) | (b[:, 1] < e[1] + m) | (b[:, 2] > e[2] - m) | (b[:, 3] > e[3] - m)
            why[bad & ok] = -2
            ok &= ~bad
        return ok, why

    def candidates(self, pin) -> tuple[list[dict], dict]:
        """Legal candidates for one pin (cheapest first) and the reasons the rest failed."""
        import shapely
        from shapely.geometry import LineString, Point

        net = pin.net
        prm = self._net_params(net)
        u, toe = _pin_geometry(self.fp, pin)
        v = (-u[1], u[0])
        layer = next(iter(sorted(L._cu(pin.layers) or {self.fp.layer})))
        step = float(self.ep["step"])
        out: list[dict] = []
        reasons: dict[int, int] = {}

        def tally(ok, why):
            for k in why[~ok].tolist():
                reasons[k] = reasons.get(k, 0) + 1

        # The neck (pad centre -> toe). Try the class width, then the narrowest legal track, each centred and
        # shifted sideways inside the pad. If a neighbour pin of this part still violates the clearance for
        # every option, no direction or placement move helps - the pitch is too fine for the rules.
        pw = (pin.box[3] - pin.box[1]) if u[0] else (pin.box[2] - pin.box[0])
        widths = sorted({round(prm["w"], 4), round(max(0.1, float(self.rules.get("min_track_width") or 0.127)), 4)},
                        reverse=True)
        necks = []
        for w in widths:
            lim = max(0.0, pw / 2 - w / 2)
            offs = [0.0]
            o = 0.0125
            while o <= lim + 1e-9:
                offs += [round(o, 4), round(-o, 4)]
                o += 0.0125
            necks += [(w, off) for off in offs]
        geoms = [LineString([(pin.x + v[0] * off, pin.y + v[1] * off), (toe[0] + v[0] * off, toe[1] + v[1] * off)])
                 for w, off in necks]
        found = None
        for w in widths:
            idx = [i for i, (ww, _) in enumerate(necks) if ww == w]
            ok_n, why_n = self._check(pin, net, [geoms[i] for i in idx], "stub", {**prm, "w": w}, layer)
            hit = next((i for j, i in enumerate(idx) if ok_n[j]), None)
            if hit is not None:
                found = necks[hit]
                break
            first = why_n[0]
        if found is None:
            ob = self.obs[int(first)] if first >= 0 else None
            if ob is not None and ob.kind == "pad" and ob.ref == self.ref:
                w = widths[-1]
                own = [o for o in self.obs if o.kind == "pad" and o.ref == self.ref and o.pad != pin.num
                       and not self.S._same_net(o.net, net) and (o.layers is None or layer in o.layers)]
                best = None             # (slack, pad, need, have) of the least-bad neck position
                for i, n in enumerate(necks):
                    if n[0] != w:
                        continue
                    worst = None
                    for o in own:
                        need = _clearance(self.rules, net, o, self.ref)
                        have = float(o.geom.distance(geoms[i])) - w / 2
                        if worst is None or have - need < worst[0]:
                            worst = (have - need, o, need, have)
                    if worst and (best is None or worst[0] > best[0]):
                        best = worst
                _, ob, need, have = best
                self._pitch[pin.num] = {"kind": "pitch_clearance", "neighbour": f"{ob.ref}.{ob.pad}",
                                        "neighbour_net": ob.net, "need_mm": round(need, 3), "have_mm": round(have, 3),
                                        "name": f"pin {ob.pad} [{ob.net}]: clearance {need:.3f} mm, the best "
                                                f"{w:.3f} mm neck leaves {have:.3f} mm"}
                return [], {-4: 1}
            found = (prm["w"], 0.0)
        w, off = found
        prm = {**prm, "w": w}
        c0 = (pin.x + v[0] * off, pin.y + v[1] * off)
        toe = (toe[0] + v[0] * off, toe[1] + v[1] * off)
        # Via sites on an outward x lateral grid; stub from the pad centre through the toe.
        sites = []
        d = step
        while d <= float(self.ep["via_reach"]) + 1e-9:
            lat = 0.0
            lats = [0.0]
            while lat < float(self.ep["lateral"]) - 1e-9:
                lat = round(lat + step, 6)
                lats += [lat, -lat]
            for la in lats:
                sites.append((round(toe[0] + u[0] * d + v[0] * la, 4), round(toe[1] + u[1] * d + v[1] * la, 4), d, la))
            d = round(d + step, 6)
        if sites:
            pts = [Point(x, y) for x, y, _, _ in sites]
            ok_v, why_v = self._check(pin, net, pts, "via", prm, layer)
            tally(ok_v, why_v)
            idx = np.flatnonzero(ok_v)
            if len(idx):
                lines = [LineString([c0, toe, (sites[i][0], sites[i][1])]) for i in idx]
                ok_s, why_s = self._check(pin, net, lines, "stub", prm, layer)
                tally(ok_s, why_s)
                for j, i in enumerate(idx):
                    if ok_s[j]:
                        x, y, dd, la = sites[i]
                        length = math.hypot(dd, la)
                        out.append({"kind": "via", "pin": pin.num, "net": net, "via": [x, y],
                                    "stub": [[round(toe[0], 4), round(toe[1], 4)], [x, y]], "layer": layer,
                                    "w": prm["w"], "via_d": prm["via_d"], "drill": prm["via_h"],
                                    "cost": VIA_COST + length + 0.05 * abs(la)})
        # Stubs straight (or slightly doglegged) out to open space.
        L_ = float(self.ep["stub_len"])
        ends = [(round(toe[0] + u[0] * L_ + v[0] * la, 4), round(toe[1] + u[1] * L_ + v[1] * la, 4), la)
                for la in (0.0, 0.2, -0.2, 0.4, -0.4)]
        lines = [LineString([c0, toe, (x, y)]) for x, y, _ in ends]
        ok_s, why_s = self._check(pin, net, lines, "stub", prm, layer)
        tally(ok_s, why_s)
        for j, (x, y, la) in enumerate(ends):
            if not ok_s[j]:
                continue
            if not self._is_open(x, y, prm["w"]):
                reasons[-3] = reasons.get(-3, 0) + 1
                continue
            out.append({"kind": "stub", "pin": pin.num, "net": net, "via": None,
                        "stub": [[round(toe[0], 4), round(toe[1], 4)], [x, y]], "layer": layer, "w": prm["w"],
                        "via_d": prm["via_d"], "drill": prm["via_h"],
                        "cost": STUB_COST + math.hypot(L_, la) + (2.0 if self.ep["prefer"] == "via" else 0.0)})
        # Direct stubs to a nearby same-net pad of another part on the pin's layer.
        reach = L_ + float(self.ep["via_reach"])
        direct = [q for q in self.board.pads() if q.net == net and q.ref != self.ref and layer in (L._cu(q.layers) or set())
                  and math.hypot(q.x - toe[0], q.y - toe[1]) <= reach]
        if direct:
            lines = [LineString([c0, toe, (q.x, q.y)]) for q in direct]
            ok_d, why_d = self._check(pin, net, lines, "stub", prm, layer)
            tally(ok_d, why_d)
            for j, q in enumerate(direct):
                if ok_d[j]:
                    out.append({"kind": "stub", "pin": pin.num, "net": net, "via": None, "to": f"{q.ref}.{q.num}",
                                "stub": [[round(toe[0], 4), round(toe[1], 4)], [round(q.x, 4), round(q.y, 4)]],
                                "layer": layer, "w": prm["w"], "via_d": prm["via_d"], "drill": prm["via_h"],
                                "cost": STUB_COST + math.hypot(q.x - toe[0], q.y - toe[1])})
        for c in out:
            c["_line"] = shapely.linestrings(c["stub"])
            c["_pt"] = shapely.points(*c["via"]) if c["via"] else None
        out.sort(key=lambda c: c["cost"])
        return out, reasons

    # ------------------------------------------------------------ conflicts
    def conflict(self, a: dict, b: dict) -> bool:
        import shapely

        if a["_pt"] is not None and b["_pt"] is not None:
            if shapely.distance(a["_pt"], b["_pt"]) < a["drill"] / 2 + b["drill"] / 2 + self.hole_hole - 1e-6:
                return True
        if self.S._same_net(a["net"], b["net"]):
            return False
        cl = self.S._pair_clearance(self.rules, a["net"], b["net"])
        if a["layer"] == b["layer"] and shapely.distance(a["_line"], b["_line"]) < cl + (a["w"] + b["w"]) / 2 - 1e-6:
            return True
        if a["_pt"] is not None and shapely.distance(a["_pt"], b["_line"]) < cl + a["via_d"] / 2 + b["w"] / 2 - 1e-6:
            return True
        if b["_pt"] is not None and shapely.distance(b["_pt"], a["_line"]) < cl + b["via_d"] / 2 + a["w"] / 2 - 1e-6:
            return True
        if (a["_pt"] is not None and b["_pt"] is not None
                and shapely.distance(a["_pt"], b["_pt"]) < cl + (a["via_d"] + b["via_d"]) / 2 - 1e-6):
            return True
        return False

    # ------------------------------------------------------------ classify + solve
    def classify(self, pin) -> str | None:
        if not pin.net:
            return "nc"
        if any(r.search(pin.net) for r in self.pour):
            return "pour"
        if any(r.search(pin.net) for r in self.skip):
            return "skipped"
        b = L.grow(pin.box, 0.01)
        touching = [s for s in self.board.segments
                    if s.net == pin.net and any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for x, y in ((s.x0, s.y0), (s.x1, s.y1)))]
        touching += [v for v in self.board.vias
                     if v.net == pin.net and b[0] - v.size / 2 <= v.x <= b[2] + v.size / 2
                     and b[1] - v.size / 2 <= v.y <= b[3] + v.size / 2]
        if touching:
            # Locked copper (or copper kept by escape_plan.keep_nets under --unrouted) is never re-planned.
            return "existing_locked" if any(getattr(o, "locked", False) for o in touching) else "existing"
        if self.net_pads.get(pin.net, 0) < 2 and pin.net not in self.net_copper:
            return "single_pin"
        return None

    def solve(self) -> dict:
        rows: dict[str, dict] = {}
        cands: dict[str, list[dict]] = {}
        reasons: dict[str, dict] = {}
        pins = sorted(self.pins, key=lambda p: _pin_order(p.num))
        for p in pins:
            kind = self.classify(p)
            if kind:
                rows[p.num] = {"pin": p.num, "net": p.net or None, "kind": kind}
                continue
            cands[p.num], reasons[p.num] = self.candidates(p)
        if self.epad is not None:
            rows[self.epad.num] = {"pin": self.epad.num, "net": self.epad.net or None, "kind": "exposed_pad"}
        chosen = self._search(cands)

        def free_of(c, skip=()):
            return [q for q, r in chosen.items() if q not in skip and self.conflict(c, r)]

        for k, cs in cands.items():
            if k in chosen:
                c = chosen[k]
                rows[k] = {"pin": k, "net": c["net"], "kind": c["kind"], "stub": c["stub"], "layer": c["layer"],
                           "width": c["w"], **({"via": c["via"], "via_d": c["via_d"], "drill": c["drill"]} if c["via"] else {}),
                           **({"to": c["to"]} if c.get("to") else {})}
                continue
            pin_net = next(p.net for p in self.pins if p.num == k)
            row = {"pin": k, "net": pin_net, "kind": "unescaped", "legal_sites": len(cs)}
            if cs:
                row["reason"] = "packing"
                blockers = sorted({q for c in cs for q in free_of(c)}, key=_pin_order)
                row["blocking"] = [{"kind": "reservation", "pin": q, "net": chosen[q]["net"]} for q in blockers[:6]]
            else:
                counts = {i: n for i, n in reasons[k].items() if not self._own(i, k)}
                ranked = sorted(counts.items(), key=lambda kv: -kv[1])
                row["reason"] = self._reason(ranked[0][0]) if ranked else "packing"
                row["blocking"] = ([self._pitch[k]] if k in self._pitch else
                                   [self._blocker(i) for i, _ in ranked[:4]])
                row["blocker_ids"] = [b.get("name") or b["kind"] for b in row["blocking"]]
                if k in self._pitch:
                    row["required_mm"] = self._pitch[k]["need_mm"]
                    row["available_mm"] = self._pitch[k]["have_mm"]
            rows[k] = row
        out_rows = [rows[k] for k in sorted(rows, key=_pin_order)]
        summary: dict[str, int] = {}
        for r in out_rows:
            summary[r["kind"]] = summary.get(r["kind"], 0) + 1
        via_sites = {tuple(c["via"]) for cs in cands.values() for c in cs if c["via"]}
        spacing = max([c["via_d"] for cs in cands.values() for c in cs if c["via"]] or [0.45])
        spacing += float(self.rules.get("clearance", 0.1))
        notes = []
        tight = [r["pin"] for r in out_rows if r.get("reason") == "pitch_clearance"]
        if tight:
            notes.append(f"pins {','.join(tight)}: the clearance rule needs more than the pin pitch leaves along the "
                         f"neck, so no planned stub or via site is legal. Try instead (no rule change is suggested): a "
                         f"same-layer escape on the pin's own layer that leaves the pad end-on from its outer end "
                         f"(handroute on that layer only), routing the net as part of locked/hot-loop copper "
                         f"(escape_room skip_nets or escape_plan.keep_nets), or moving the passive the pin connects "
                         f"to so a short end-on stub reaches it.")
        return {"ref": self.ref, "pins": out_rows, "summary": summary, "notes": notes,
                "escaped": sum(1 for r in out_rows if r["kind"] in ("via", "stub")),
                "unescaped": [r["pin"] for r in out_rows if r["kind"] == "unescaped"],
                "via_sites": len(via_sites), "via_slots": _pack(sorted(via_sites), spacing)}

    # ------------------------------------------------------------ joint assignment
    def _arrays(self, cs: list[dict]) -> dict:
        return {"via": np.array([c["via"] if c["via"] else (np.nan, np.nan) for c in cs], dtype=float),
                "hasv": np.array([bool(c["via"]) for c in cs]),
                "p0": np.array([c["stub"][0] for c in cs], dtype=float),
                "p1": np.array([c["stub"][-1] for c in cs], dtype=float),
                "w": np.array([c["w"] for c in cs], dtype=float), "vd": np.array([c["via_d"] for c in cs], dtype=float),
                "dr": np.array([c["drill"] for c in cs], dtype=float), "net": cs[0]["net"], "layer": cs[0]["layer"],
                "cost": np.array([c["cost"] for c in cs], dtype=float)}

    def _cmat(self, A: dict, B: dict) -> np.ndarray:
        """Pairwise conflicts between two pins' candidates (True = cannot both be reserved)."""
        eps = 1e-6
        hv = A["hasv"][:, None] & B["hasv"][None, :]
        va, vb = A["via"][:, None, :], B["via"][None, :, :]
        with np.errstate(invalid="ignore"):
            dvv = np.hypot(va[..., 0] - vb[..., 0], va[..., 1] - vb[..., 1])
            bad = hv & (dvv < (A["dr"][:, None] + B["dr"][None, :]) / 2 + self.hole_hole - eps)
            if self.S._same_net(A["net"], B["net"]):
                return bad
            cl = self.S._pair_clearance(self.rules, A["net"], B["net"])
            a0, a1 = A["p0"][:, None, :], A["p1"][:, None, :]
            b0, b1 = B["p0"][None, :, :], B["p1"][None, :, :]
            wa, wb = A["w"][:, None], B["w"][None, :]
            if A["layer"] == B["layer"]:
                bad |= _segdist(a0, a1, b0, b1) < cl + (wa + wb) / 2 - eps
            bad |= A["hasv"][:, None] & (_ptseg(va, b0, b1) < cl + A["vd"][:, None] / 2 + wb / 2 - eps)
            bad |= B["hasv"][None, :] & (_ptseg(vb, a0, a1) < cl + B["vd"][None, :] / 2 + wa / 2 - eps)
            bad |= hv & (dvv < cl + (A["vd"][:, None] + B["vd"][None, :]) / 2 - eps)
        return bad

    def _search(self, cands: dict[str, list[dict]]) -> dict[str, dict]:
        """Most-constrained-first greedy, then (if pins are left over) a budgeted branch-and-bound over the
        reservations of all pins with forward checking - escapes the most pins, staggering via rings."""
        keys = sorted((k for k in cands if cands[k]), key=_pin_order)
        if not keys:
            return {}
        doms = {k: cands[k][:MAX_DOMAIN] for k in keys}
        arr = {k: self._arrays(doms[k]) for k in keys}
        reach = max(float(np.max(a["vd"])) for a in arr.values()) + 2 * max(
            self.S._pair_clearance(self.rules, arr[k]["net"], arr[k]["net"]) for k in keys) + 0.5
        boxes = {}
        for k, a in arr.items():
            pts = np.vstack([a["p0"], a["p1"]])
            boxes[k] = (pts[:, 0].min() - reach, pts[:, 1].min() - reach, pts[:, 0].max() + reach, pts[:, 1].max() + reach)
        M: dict[tuple[str, str], np.ndarray] = {}
        nbr: dict[str, list[str]] = {k: [] for k in keys}
        for i, ki in enumerate(keys):
            for kj in keys[i + 1:]:
                bi, bj = boxes[ki], boxes[kj]
                if bi[2] < bj[0] or bj[2] < bi[0] or bi[3] < bj[1] or bj[3] < bi[1]:
                    continue
                m = self._cmat(arr[ki], arr[kj])
                if not m.any():
                    continue
                M[(ki, kj)], M[(kj, ki)] = m, m.T
                nbr[ki].append(kj)
                nbr[kj].append(ki)

        def assign(dom, k, c):
            new = dict(dom)
            for j in nbr[k]:
                if j in new:
                    new[j] = new[j] & ~M[(k, j)][c]
            del new[k]
            return new

        # Greedy incumbent.
        dom = {k: np.ones(len(doms[k]), dtype=bool) for k in keys}
        greedy: dict[str, int] = {}
        while dom:
            k = min(dom, key=lambda q: (int(dom[q].sum()), _pin_order(q)))
            idx = np.flatnonzero(dom[k])
            if len(idx):
                greedy[k] = int(idx[0])
                dom = assign(dom, k, int(idx[0]))
            else:
                del dom[k]
        best = {"sel": greedy, "skipped": len(keys) - len(greedy)}
        if best["skipped"]:
            nodes = [0]

            def dfs(dom, sel, skipped):
                nodes[0] += 1
                if nodes[0] > NODE_BUDGET or best["skipped"] == 0:
                    return
                empty = [q for q in dom if not dom[q].any()]
                if skipped + len(empty) >= best["skipped"]:
                    return
                if empty:
                    dom = {q: v for q, v in dom.items() if q not in empty}
                    skipped += len(empty)
                if not dom:
                    best["sel"], best["skipped"] = dict(sel), skipped
                    return
                k = min(dom, key=lambda q: (int(dom[q].sum()), _pin_order(q)))
                for c in np.flatnonzero(dom[k]).tolist():
                    sel[k] = c
                    dfs(assign(dom, k, c), sel, skipped)
                    del sel[k]
                    if nodes[0] > NODE_BUDGET or best["skipped"] == 0:
                        return
                rest = dict(dom)
                del rest[k]
                dfs(rest, sel, skipped + 1)

            dfs({k: np.ones(len(doms[k]), dtype=bool) for k in keys}, {}, 0)
            self.search_nodes = nodes[0]
        return {k: doms[k][c] for k, c in best["sel"].items()}

    def _own(self, i: int, pin: str) -> bool:
        return i >= 0 and self.obs[i].kind == "pad" and self.obs[i].ref == self.ref and self.obs[i].pad == pin

    def _reason(self, i: int) -> str:
        if i == -2:
            return "board_edge"
        if i == -3:
            return "no_open_space"
        if i == -4:
            return "pitch_clearance"
        ob = self.obs[i]
        if ob.kind in ("keepout", "courtyard"):
            return ob.kind
        # Specific tags: the IC's own neighbour pad under its (footprint / net-class) rule, else foreign copper.
        return "clearance:rule" if ob.kind == "pad" and ob.ref == self.ref else "clearance:copper"

    def _blocker(self, i: int) -> dict:
        if i == -2:
            return {"kind": "board_edge"}
        if i == -3:
            return {"kind": "no_open_space"}
        return self.obs[i].describe()


def _pack(points: list, spacing: float) -> int:
    """Greedy count of via slots: legal sites at least `spacing` apart (a lower bound on independent vias)."""
    if not points:
        return 0
    pts = np.array(points, dtype=float)
    free = np.ones(len(pts), dtype=bool)
    n = 0
    for i in range(len(pts)):
        if not free[i]:
            continue
        n += 1
        free &= np.hypot(pts[:, 0] - pts[i, 0], pts[:, 1] - pts[i, 1]) >= spacing - 1e-6
    return n


def _ptseg(p, a, b):
    """Distance from points p to segments a-b (broadcasting arrays, last axis = xy)."""
    ab = b - a
    ap = p - a
    l2 = (ab * ab).sum(-1)
    t = np.clip(np.where(l2 > 0, (ap * ab).sum(-1) / np.where(l2 > 0, l2, 1.0), 0.0), 0.0, 1.0)
    d = p - (a + t[..., None] * ab)
    return np.hypot(d[..., 0], d[..., 1])


def _segdist(a, b, c, d):
    """Distance between segments a-b and c-d (broadcasting)."""
    m = np.minimum(np.minimum(_ptseg(a, c, d), _ptseg(b, c, d)), np.minimum(_ptseg(c, a, b), _ptseg(d, a, b)))

    def orient(p, q, r):
        return (q[..., 0] - p[..., 0]) * (r[..., 1] - p[..., 1]) - (q[..., 1] - p[..., 1]) * (r[..., 0] - p[..., 0])

    cross = (orient(a, b, c) * orient(a, b, d) < 0) & (orient(c, d, a) * orient(c, d, b) < 0)
    return np.where(cross, 0.0, m)


def _clip_board(board, win):
    """Shallow copy of the board with only the objects near `win`, pours clipped to it (fast rasters)."""
    from shapely.geometry import Polygon, box

    w = (win[0] - 1.0, win[1] - 1.0, win[2] + 1.0, win[3] + 1.0)
    clip = box(*w)

    def near(b):
        return not (b[2] < w[0] or b[0] > w[2] or b[3] < w[1] or b[1] > w[3])

    out = copy.copy(board)
    out.footprints = {r: fp for r, fp in board.footprints.items() if any(near(p.box) for p in fp.pads)}
    out.segments = [s for s in board.segments
                    if near((min(s.x0, s.x1), min(s.y0, s.y1), max(s.x0, s.x1), max(s.y0, s.y1)))]
    out.vias = [v for v in board.vias if near((v.x, v.y, v.x, v.y))]
    zones = []
    for z in getattr(board, "zones", []) or []:
        if not near(z.box):
            continue
        pts = getattr(z, "polygon", None)
        if pts and getattr(z, "filled", True):
            shape = Polygon(pts)
            if not shape.is_valid:
                shape = shape.buffer(0)
            shape = shape.intersection(clip)
            if shape.is_empty:
                continue
            geoms = getattr(shape, "geoms", [shape])
            for part in geoms:
                if part.geom_type == "Polygon" and not part.is_empty:
                    zones.append(L.Zone(z.net, z.layer, part.bounds, True, tuple(part.exterior.coords)))
            continue
        zones.append(z)
    out.zones = zones
    return out


def _pin_order(num: str):
    m = re.match(r"(\d+)", str(num))
    return (0, int(m.group(1)), str(num)) if m else (1, 0, str(num))


def without_routing(board, cfg: dict):
    """Copy of the board without signal tracks and vias, as before routing. Pour nets keep theirs; locked copper and
    nets matching escape_plan.keep_nets stay too (marked locked, so their pins report `existing_locked`)."""
    ep = {**DEFAULTS, **(cfg.get("escape_plan") or {})}
    pour = _pour_nets(board, cfg, ep)

    def keep(net):
        return bool(net) and any(p.search(net) for p in pour)

    held = [re.compile(p) for p in ep.get("keep_nets") or []]

    def hold(o):
        return o.locked or bool(o.net) and any(p.search(o.net) for p in held)

    import dataclasses

    out = copy.copy(board)
    out.segments = [s if keep(s.net) else dataclasses.replace(s, locked=True) for s in board.segments
                    if keep(s.net) or hold(s)]
    out.vias = [v if keep(v.net) else dataclasses.replace(v, locked=True) for v in board.vias
                if keep(v.net) or hold(v)]
    return out


def plan(cfg: dict, ref: str, board=None) -> dict:
    board = board if board is not None else L.load(Path(cfg["board"]))
    return Plan(cfg, board, ref).solve()


# ---------------------------------------------------------------- placement feedback
def placement_feedback(cfg: dict, board, res: dict, *, include_ics: bool = False, steps_mm=None) -> list[dict]:
    """Small cardinal moves of nearby parts that the planner confirms escape more pins."""
    from shapely.geometry import Point

    movable = [r["pin"] for r in res["pins"] if r["kind"] == "unescaped" and r.get("reason") != "pitch_clearance"]
    if not movable:
        return []       # nothing, or only pins no placement move can help (net-class clearance vs pitch)
    band = B.band_of(cfg)
    ep = {**DEFAULTS, **(cfg.get("escape_plan") or {})}
    fp = board.footprints[res["ref"]]
    pins = {p.num: p for p in fp.pads}
    targets = [pins[k] for k in movable if k in pins]
    named = {b.get("ref") for r in res["pins"] if r["kind"] == "unescaped" for b in r.get("blocking", [])}
    reach = float(ep["via_reach"]) + 1.0
    refs = []
    for other in board.footprints.values():
        if other.ref == fp.ref:
            continue
        cls = B.part_class(other.ref, band)
        if cls != "passive" and not include_ics:
            continue
        near = min((Point(p.x, p.y).distance(Point(q.x, q.y)) for p in targets for q in other.pads), default=math.inf)
        if other.ref in named or near <= reach:
            refs.append((other.ref not in named, near, other.ref))
    refs = [r for _, _, r in sorted(refs)][: int(ep["max_parts"])]
    steps_mm = sorted(float(s) for s in (steps_mm or band.get("steps") or B.DEFAULT_STEPS))
    rules = cfg.get("rules_resolved") or {}
    before = set(res["unescaped"])
    out = []
    for ref in refs:
        part = board.footprints[ref]
        base_why = set(B.move_violations(board, rules, ref, part.x, part.y))
        attached = B._attached(board, ref)
        for dname, ux, uy in B.DIRECTIONS:
            best = None
            for step in steps_mm:
                nx_, ny_ = round(part.x + ux * step, 4), round(part.y + uy * step, 4)
                if [w for w in B.move_violations(board, rules, ref, nx_, ny_) if w not in base_why]:
                    continue
                moved = copy.deepcopy(board)
                L.move(moved, ref, nx_, ny_)
                after = Plan(cfg, moved, res["ref"]).solve()
                freed = sorted(before - set(after["unescaped"]), key=_pin_order)
                if not freed or len(after["unescaped"]) >= len(before):
                    continue
                if best is None or len(freed) > len(best[1]):
                    best = (step, freed, after, nx_, ny_)
                if len(after["unescaped"]) == 0 or set(freed) >= set(movable):
                    break           # smallest step that frees everything a move can free
            if best is None:
                continue
            step, freed, after, nx_, ny_ = best
            gained = after["via_slots"] - res["via_slots"]
            cls = B.part_class(ref, band)
            cand = {"action": "move_part", "ref": ref, "class": cls, "from": [round(part.x, 4), round(part.y, 4)],
                    "to": [nx_, ny_], "vector_mm": [round(ux * step, 4), round(uy * step, 4)],
                    "direction": {"+x": "E", "-x": "W", "+y": "S", "-y": "N"}[dname], "distance_mm": step,
                    "rotation": part.rot, "attached_copper": attached, "confirmed": True, "local_check": "pass",
                    "escapes_pins": freed, "via_slots_gained": gained, "still_unescaped": after["unescaped"],
                    "cost": round(1.0 + 2.0 * step + 0.5 * len(attached), 3)}
            slots = f"frees {gained} via slot(s), " if gained > 0 else ""
            cand["text"] = f"move {ref} {step:g} mm {cand['direction']} {slots}escapes pin(s) {','.join(freed)}"
            out.append(cand)
    _band(out, band, res["ref"])
    out.sort(key=lambda c: (-len(c["escapes_pins"]), c["cost"], c["ref"]))
    for i, c in enumerate(out, 1):
        c["rank"] = i
    return out


def _band(cands: list[dict], band: dict, ic: str) -> None:
    for c in cands:
        limit = band.get("passives_mm") if c["class"] == "passive" else band.get("ics_mm") if c["class"] == "ic" else 0.0
        limit = float(limit or 0.0)
        if limit > 0 and c["distance_mm"] <= limit + 1e-9:
            if c["attached_copper"]:
                c["autonomy"] = "needs_rip"
                c["how"] = f"rip {c['ref']}'s attached copper, then ohmai layout escape-plan {ic} --apply-unblock"
            else:
                c["autonomy"] = "in_band"
                c["how"] = f"ohmai layout escape-plan {ic} --apply-unblock (native refill/DRC via apply-changes)"
        else:
            c["autonomy"] = "owner_question"
            vec = c["vector_mm"]
            c["owner_question"] = (
                f"Move {c['ref']} by ({vec[0]:+.2f}, {vec[1]:+.2f}) mm, {B._fmt_xy(c['from'])} -> {B._fmt_xy(c['to'])}, "
                f"so {ic} pins {','.join(c['escapes_pins'])} can escape? Context: placement-only change, no schematic "
                f"or rule change; outside the autonomy band ({c['class']} limit {limit:.2f} mm in layout.yaml "
                f"autonomous_moves). A (recommended): allow the move - the escape planner confirmed it. "
                f"B: keep the placement - those pins stay unescaped and need another fix.")


# ---------------------------------------------------------------- reservations
def reservations_path(cfg: dict) -> Path:
    ep = {**DEFAULTS, **(cfg.get("escape_plan") or {})}
    p = Path(ep["reservations"])
    return p if p.is_absolute() else Path(cfg.get("root") or ".") / p


def write_reservations(cfg: dict, results: list[dict], board_path: Path) -> Path:
    from . import changes

    path = reservations_path(cfg)
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    items = [r for r in data.get("reservations", []) if r.get("ref") not in {res["ref"] for res in results}]
    for res in results:
        for row in res["pins"]:
            if row["kind"] not in ("via", "stub"):
                continue
            items.append({"ref": res["ref"], "pin": row["pin"], "net": row["net"], "kind": row["kind"],
                          "layer": row["layer"], "stub": row["stub"], "width": row["width"],
                          **({"via": row["via"], "via_d": row["via_d"], "drill": row["drill"]} if row.get("via") else {}),
                          **({"to": row["to"]} if row.get("to") else {})})
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        changes.backup(path)
    out = {"schema_version": 1, "tool": "ohmai layout escape-plan", "board_sha256": changes.digest(board_path),
           "note": "Escape reservations: handroute and fanout treat these as copper of the named net. Delete the "
                   "file (or an entry) to release them.", "reservations": items}
    path.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return path


def load_reservations(cfg: dict) -> list[dict]:
    path = reservations_path(cfg)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [r for r in data.get("reservations", []) if isinstance(r, dict) and r.get("net") and r.get("stub")]


def pin_routed(board, ref: str, pin, net: str | None = None) -> bool:
    """The pin already carries same-net copper (a track end or a via on the pad). Unknown pins count as unrouted
    (their reservation stays until the sidecar entry is deleted)."""
    fp = board.footprints.get(ref)
    pad = next((p for p in fp.pads if str(p.num) == str(pin)), None) if fp is not None else None
    if pad is None:
        return False
    net = net or pad.net
    b = L.grow(pad.box, 0.01)

    def inside(x, y):
        return b[0] <= x <= b[2] and b[1] <= y <= b[3]

    return (any(s.net == net and (inside(s.x0, s.y0) or inside(s.x1, s.y1)) for s in board.segments)
            or any(v.net == net and inside(v.x, v.y) for v in board.vias))


def active_reservations(cfg: dict, board=None) -> list[dict]:
    """Reservations still in force: entries whose pin is already routed are dropped automatically
    (the real copper takes over; a stale reservation would only block other nets)."""
    items = load_reservations(cfg)
    if board is None:
        return items
    return [r for r in items if not pin_routed(board, r.get("ref"), r.get("pin"), r.get("net"))]


def reservation_copper(reservations: list[dict]) -> tuple[list, list]:
    """Reservations as placement Track / Via objects (obstacles only, never written)."""
    tracks, vias = [], []
    for r in reservations:
        pts = r["stub"]
        for a, b in zip(pts, pts[1:], strict=False):
            tracks.append(L.Track(r["net"], r.get("layer", "F.Cu"), float(a[0]), float(a[1]), float(b[0]),
                                  float(b[1]), float(r.get("width", 0.15))))
        if r.get("via"):
            vias.append(L.Via(float(r["via"][0]), float(r["via"][1]), float(r.get("via_d", 0.45)), r["net"],
                              float(r.get("drill", 0.2))))
    return tracks, vias


# ---------------------------------------------------------------- text
def format_text(res: dict, feedback: list[dict] | None = None) -> str:
    s = res["summary"]
    lines = [f"escape-plan {res['ref']}: {res['escaped']} escaped "
             f"({s.get('via', 0)} via, {s.get('stub', 0)} stub), {len(res['unescaped'])} unescaped, "
             f"{s.get('pour', 0)} pour, {s.get('existing', 0)} already routed, {s.get('existing_locked', 0)} locked, "
             f"{s.get('nc', 0) + s.get('single_pin', 0) + s.get('skipped', 0)} not needed"]
    for r in res["pins"]:
        if r["kind"] == "unescaped":
            who = ", ".join(b.get("name") or f"{b['kind']} pin {b.get('pin', '')} [{b.get('net', '')}]"
                            for b in r.get("blocking", [])[:3])
            lines.append(f"  UNESCAPED pin {r['pin']} [{r['net']}]: {r['reason']}" + (f" ({who})" if who else ""))
    for n in res.get("notes") or []:
        lines.append(f"  note: {n}")
    for c in (feedback or [])[:6]:
        lines.append(f"  {c['rank']}. [{c['autonomy']}] {c['text']}")
    movable = [r for r in res["pins"] if r["kind"] == "unescaped" and r.get("reason") != "pitch_clearance"]
    if feedback is not None and movable and not feedback:
        lines.append("  no confirmed small placement move (tried nearby passives, steps from autonomous_moves.steps)")
    return "\n".join(lines)


# ---------------------------------------------------------------- apply (in-band only)
def decision_entry(did: str, ic: str, cand: dict, band: dict, res: dict, feedback: list[dict], when: str,
                   native: bool = True, phase: int = 8) -> str:
    vec = cand["vector_mm"]
    limit = band["passives_mm"] if cand["class"] == "passive" else band["ics_mm"]
    pins = ",".join(cand["escapes_pins"])
    others = [c for c in feedback if c is not cand][:3]
    alt = "; ".join(f"{c['text']} [{c['autonomy']}]" for c in others) or "none"
    machine = {"kind": "autonomous_move", "purpose": "escape", "ic": ic, "pins": cand["escapes_pins"],
               "ref": cand["ref"], "from": cand["from"], "to": cand["to"], "vector_mm": vec, "band_mm": limit,
               "class": cand["class"], "tool": "ohmai layout escape-plan"}
    reasons = sorted({r.get("reason", "?") for r in res["pins"] if r["kind"] == "unescaped"})
    return (f"## {did}: In-band move {cand['ref']} ({vec[0]:+.2f}, {vec[1]:+.2f}) mm to escape {ic} pins {pins}   "
            f"({when}, phase {phase})\n"
            f"- Decided by: agent, within the owner-set autonomy band (layout.yaml autonomous_moves: "
            f"{cand['class']} <= {float(limit):.2f} mm)\n"
            f"- Decision: move {cand['ref']} from {B._fmt_xy(cand['from'])} to {B._fmt_xy(cand['to'])}\n"
            f"- Options considered: {alt}\n"
            f"- Why: escape-plan left {len(res['unescaped'])} {ic} pin(s) unescaped ({', '.join(reasons)}); a re-run "
            f"of the planner confirmed the move escapes pins {pins} "
            f"({len(cand['still_unescaped'])} left); local clearance check passed"
            + ("; native refill/DRC passed.\n" if native else "; native refill/DRC not run (--no-native).\n")
            + f"- Consequences: placement-only; no schematic, rule or clearance change. Revert by moving "
            f"{cand['ref']} back to {B._fmt_xy(cand['from'])}.\n"
            f"- PR / ref: ohmai layout escape-plan {ic} --apply-unblock\n"
            f"- Supersedes: none\n"
            f"<!-- ohmai-decision: {json.dumps(machine, sort_keys=True)} -->\n")


def apply_feedback(cfg: dict, res: dict, feedback: list[dict], *, dry_run: bool = False, native: bool = True) -> dict:
    """Apply the best in-band placement-feedback move (apply-changes + D-entry); the rest stay questions."""
    ic = res["ref"]
    cand = next((c for c in feedback if c.get("autonomy") == "in_band"), None)
    goal = f"escape {ic} pins {','.join(cand['escapes_pins'])}" if cand else None
    return B.apply_unblock(cfg, {"candidates": feedback, "net": None}, dry_run=dry_run, native=native, goal=goal,
                           tool=f"escape-plan {ic}",
                           entry_fn=lambda did, c, band, when, nat: decision_entry(did, ic, c, band, res, feedback,
                                                                                   when, native=nat))
