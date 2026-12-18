# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Handroute obstacle raster with identities (numpy / shapely; no KiCad).

`build` turns the foreign copper around one net into a list of `Obstacle`s. Each obstacle keeps the exact grid
cells it blocks (track centres per signal layer, and via centres), inflated by the pair clearance plus half the
track width or via diameter, the same way the handroute A* has always rasterized them. `rasterize` ANDs them into
the `free` / `viaok` arrays the router uses; `Counts` keeps per-cell obstacle counts so `ohmai layout why-blocked`
can take one obstacle away (or move a part) and re-check reachability without rebuilding everything.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

VIA = "via"   # mask target for via-centre legality; signal layers use their layer index


@dataclass
class Obstacle:
    oid: int
    kind: str                      # pad | track | via | zone | keepout | board_edge
    net: str | None = None
    ref: str | None = None
    pad: str | None = None
    layer: str | None = None
    geom: dict = field(default_factory=dict)
    clearance: float = 0.0
    clearance_rule: str | None = None   # net class (or footprint rule) that set a clearance above Default
    fresh: bool = False                 # laid earlier in this handroute call
    masks: list = field(default_factory=list)   # (target, ya, xa, bool ndarray)
    src: object = field(default=None, repr=False, compare=False)   # board Track / Via / Pad it came from

    @property
    def name(self) -> str:
        if self.kind == "pad":
            return f"pad {self.ref}.{self.pad} [{self.net or 'no net'}]"
        if self.kind == "board_edge":
            return "board edge"
        return f"{self.kind} [{self.net or 'no net'}]" + (f" on {self.layer}" if self.layer else "")

    def describe(self) -> dict:
        out = {"id": self.oid, "kind": self.kind, "net": self.net or None}
        if self.ref:
            out["ref"] = self.ref
        if self.pad:
            out["pad"] = self.pad
        if self.layer:
            out["layer"] = self.layer
        out.update(self.geom)
        if self.kind != "board_edge":
            out["clearance_mm"] = round(self.clearance, 4)
        if self.clearance_rule:
            out["clearance_rule"] = self.clearance_rule
        if self.fresh:
            out["fresh"] = True
        return out


# ---------------------------------------------------------------- cell masks (same cell maths as the router)
def _window(g, ix0, iy0, ix1, iy1, ordered=False):
    if not ordered:
        ix0, ix1 = sorted((ix0, ix1))
        iy0, iy1 = sorted((iy0, iy1))
    xa, xb = max(0, ix0), min(g.nx - 1, ix1)
    ya, yb = max(0, iy0), min(g.ny - 1, iy1)
    if xa <= xb and ya <= yb:
        return xa, ya, xb, yb
    return None


EPS = 1e-4   # a cell centre this close outside a grown rectangle still counts as blocked (coordinate rounding)


def _centre_span(lo: float, hi: float, origin: float, res: float) -> tuple[int, int]:
    """Indices of the cells whose centre lies in [lo, hi] (grown by EPS). Same rule as shape_mask: a track centre on
    a free cell centre clears the obstacle by its full clearance, so pin escapes with an exact fit stay open."""
    lo, hi = min(lo, hi), max(lo, hi)
    return (math.ceil((lo - EPS - origin) / res - 0.5 - 1e-9), math.floor((hi + EPS - origin) / res - 0.5 + 1e-9))


def _cells(g, x0, y0, x1, y1):
    ix0, ix1 = _centre_span(x0, x1, g.x0, g.res)
    iy0, iy1 = _centre_span(y0, y1, g.y0, g.res)
    if ix1 < ix0 or iy1 < iy0:
        return None
    return ix0, iy0, ix1, iy1


def rect_mask(g, x0, y0, x1, y1):
    c = _cells(g, x0, y0, x1, y1)
    if c is None:
        return None
    ix0, iy0, ix1, iy1 = c
    w = _window(g, ix0, iy0, ix1, iy1, ordered=True)
    if w is None:
        return None
    xa, ya, xb, yb = w
    return ya, xa, np.ones((yb - ya + 1, xb - xa + 1), dtype=bool)


def rects_mask(g, rects):
    wins = []
    for x0, y0, x1, y1 in rects:
        c = _cells(g, x0, y0, x1, y1)
        if c is None:
            continue
        w = _window(g, *c, ordered=True)
        if w is not None:
            wins.append(w)
    if not wins:
        return None
    xa, ya = min(w[0] for w in wins), min(w[1] for w in wins)
    xb, yb = max(w[2] for w in wins), max(w[3] for w in wins)
    m = np.zeros((yb - ya + 1, xb - xa + 1), dtype=bool)
    for wx0, wy0, wx1, wy1 in wins:
        m[wy0 - ya:wy1 - ya + 1, wx0 - xa:wx1 - xa + 1] = True
    return ya, xa, m


def thick_seg_mask(g, x0, y0, x1, y1, half):
    length = math.hypot(x1 - x0, y1 - y0)
    n = max(1, int(math.ceil(length / max(g.res * 0.5, 1e-6))))
    pts = [(x0 + i / n * (x1 - x0), y0 + i / n * (y1 - y0)) for i in range(n + 1)]
    return rects_mask(g, [(x - half, y - half, x + half, y + half) for x, y in pts])


def shape_mask(g, shape):
    from shapely import intersects_xy

    if shape.is_empty:
        return None
    x0, y0, x1, y1 = shape.bounds
    ix0, iy0 = g.cell(x0, y0)
    ix1, iy1 = g.cell(x1, y1)
    w = _window(g, ix0, iy0, ix1, iy1, ordered=True)
    if w is None:
        return None
    xa, ya, xb, yb = w
    ys, xs = np.mgrid[ya:yb + 1, xa:xb + 1]
    m = intersects_xy(shape, g.x0 + (xs + 0.5) * g.res, g.y0 + (ys + 0.5) * g.res)
    if not m.any():
        return None
    return ya, xa, np.asarray(m, dtype=bool)


def _add(ob: Obstacle, target, m) -> None:
    if m is not None:
        ob.masks.append((target, *m))


# ---------------------------------------------------------------- building
def _rule(rules: dict, net: str, other: str | None, ref: str | None = None) -> tuple[float, str | None]:
    from . import steps as S

    default = S._class_for_net(rules, "")["clearance"]
    mine, theirs = S._class_for_net(rules, net), S._class_for_net(rules, other)
    pair = max(mine["clearance"], theirs["clearance"])
    # Tracks and vias are not members of the pad's footprint: only one-sided pad_clearances apply.
    fp = S._footprint_clearance(rules, ref) if ref else 0.0
    if fp > pair + 1e-9:
        return fp, f"footprint rule {ref}"
    if pair > default + 1e-9:
        cls = mine if mine["clearance"] >= theirs["clearance"] else theirs
        return pair, f"net class {cls['name']}"
    return pair, None


def build(board, net_name: str, layers: list[str], rules: dict, g, edge_box, track_w: float, via_d: float,
          via_h: float, planes=(), fresh_tracks=(), fresh_vias=(), reservations=(),
          pour_vias: bool = False) -> list[Obstacle]:
    """Every foreign obstacle for routing net_name at track_w, with the cells it blocks.
    `reservations`: escape-plan sidecar entries (other nets' reserved stubs / via sites block like copper)."""
    from shapely.geometry import LineString, Polygon, box

    from . import steps as S

    obs: list[Obstacle] = []
    layer_idxs = list(range(len(layers)))
    hole_hole = float(rules.get("hole_hole", 0.25))

    def new(kind, **kw):
        ob = Obstacle(len(obs), kind, **kw)
        obs.append(ob)
        return ob

    # Board edge: cells too close to the outline for a track (per layer) or a via.
    xs = g.x0 + (np.arange(g.nx) + 0.5) * g.res
    ys = g.y0 + (np.arange(g.ny) + 0.5) * g.res

    def edge_legal(radius):
        margin = float(rules.get("edge") or 0) + radius
        return ((ys[:, None] >= edge_box[1] + margin) & (ys[:, None] <= edge_box[3] - margin)
                & (xs[None, :] >= edge_box[0] + margin) & (xs[None, :] <= edge_box[2] - margin))

    edge = new("board_edge", geom={"box": [round(v, 4) for v in edge_box]})
    for li in layer_idxs:
        m = ~edge_legal(track_w / 2)
        if m.any():
            edge.masks.append((li, 0, 0, m))
    m = ~edge_legal(via_d / 2)
    if m.any():
        edge.masks.append((VIA, 0, 0, m))

    for op in board.pads():
        if S._same_net(op.net, net_name):
            continue
        cl, why = _rule(rules, net_name, op.net, op.ref)
        ob = new("pad", net=op.net, ref=op.ref, pad=op.num, clearance=cl, clearance_rule=why, src=op,
                 geom={"at": [round(op.x, 4), round(op.y, 4)], "box": [round(v, 4) for v in op.box]})
        add_pad_masks(ob, op, g, layers, cl, track_w, via_d)

    gx0, gy0 = g.x0 - 2.0, g.y0 - 2.0
    gx1, gy1 = g.x0 + g.nx * g.res + 2.0, g.y0 + g.ny * g.res + 2.0

    def outside(x0, y0, x1, y1):
        return max(x0, x1) < gx0 or min(x0, x1) > gx1 or max(y0, y1) < gy0 or min(y0, y1) > gy1

    for seg in list(board.segments) + [_Seg(**s) for s in fresh_tracks]:
        if S._same_net(seg.net, net_name) or outside(seg.x0, seg.y0, seg.x1, seg.y1):
            continue
        # A through via spans every copper layer: copper on a layer this net may not route on (a declared
        # plane layer carrying legacy signal tracks, say) still blocks via sites.
        on_layer = seg.layer in layers
        if not on_layer and not str(seg.layer).endswith(".Cu"):
            continue
        cl, why = _rule(rules, net_name, seg.net)
        ob = new("track", net=seg.net, layer=seg.layer, clearance=cl, clearance_rule=why,
                 fresh=isinstance(seg, _Seg), src=seg,
                 geom={"from": [round(seg.x0, 4), round(seg.y0, 4)], "to": [round(seg.x1, 4), round(seg.y1, 4)],
                       "width": seg.width})
        if on_layer:
            _add(ob, layers.index(seg.layer),
                 thick_seg_mask(g, seg.x0, seg.y0, seg.x1, seg.y1, seg.width / 2 + cl + track_w / 2))
        _add(ob, VIA, shape_mask(g, LineString([(seg.x0, seg.y0), (seg.x1, seg.y1)]).buffer(
            seg.width / 2 + cl + via_d / 2)))

    for v in list(board.vias) + [_ViaRec(**v) for v in fresh_vias]:
        if S._same_net(v.net, net_name) or outside(v.x, v.y, v.x, v.y):
            continue
        cl, why = _rule(rules, net_name, v.net)
        ob = new("via", net=v.net, clearance=cl, clearance_rule=why, fresh=isinstance(v, _ViaRec), src=v,
                 geom={"at": [round(v.x, 4), round(v.y, 4)], "size": v.size, "drill": v.drill})
        r = v.size / 2 + cl + track_w / 2
        for li in layer_idxs:
            _add(ob, li, rect_mask(g, v.x - r, v.y - r, v.x + r, v.y + r))
        vr = max(v.size / 2 + cl + via_d / 2, v.drill / 2 + via_h / 2 + hole_hole)
        _add(ob, VIA, rect_mask(g, v.x - vr, v.y - vr, v.x + vr, v.y + vr))

    for r in reservations or ():
        if S._same_net(r.get("net"), net_name):
            continue
        cl, why = _rule(rules, net_name, r.get("net"))
        w = float(r.get("width", 0.15))
        ob = new("reservation", net=r.get("net"), ref=r.get("ref"), pad=str(r.get("pin")), layer=r.get("layer"),
                 clearance=cl, clearance_rule=why, geom={"stub": r.get("stub"), "via": r.get("via")})
        pts = r.get("stub") or []
        if r.get("layer") in layers:
            li = layers.index(r["layer"])
            for a, b2 in zip(pts, pts[1:], strict=False):
                _add(ob, li, thick_seg_mask(g, a[0], a[1], b2[0], b2[1], w / 2 + cl + track_w / 2))
        for a, b2 in zip(pts, pts[1:], strict=False):
            _add(ob, VIA, shape_mask(g, LineString([tuple(a), tuple(b2)]).buffer(w / 2 + cl + via_d / 2)))
        if r.get("via"):
            vx, vy = float(r["via"][0]), float(r["via"][1])
            size, drill = float(r.get("via_d", 0.45)), float(r.get("drill", 0.2))
            rr = size / 2 + cl + track_w / 2
            for li in layer_idxs:
                _add(ob, li, rect_mask(g, vx - rr, vy - rr, vx + rr, vy + rr))
            vr = max(size / 2 + cl + via_d / 2, drill / 2 + via_h / 2 + hole_hole)
            _add(ob, VIA, rect_mask(g, vx - vr, vy - vr, vx + vr, vy + vr))

    for z in getattr(board, "zones", []) or []:
        cl, why = _rule(rules, net_name, z.net)
        if getattr(z, "filled", True):
            # Foreign power pours as real polygons; the net's own pours and repourable planes never block.
            if S._same_net(z.net, net_name) or z.net in (planes or {}):
                continue
            points = getattr(z, "polygon", None)
            shape = Polygon(points) if points else box(*z.box)
            if not shape.is_valid:
                shape = shape.buffer(0)
            if shape.is_empty:
                continue
            ob = new("zone", net=z.net, layer=z.layer, clearance=cl, clearance_rule=why,
                     geom={"box": [round(c, 4) for c in z.box]})
            if z.layer in layers:
                _add(ob, layers.index(z.layer), shape_mask(g, shape.buffer(cl + track_w / 2)))
            if not pour_vias:
                # pour_vias: a via may pass a foreign filled pour; the native refill clears it (tracks still may not).
                _add(ob, VIA, shape_mask(g, shape.buffer(cl + via_d / 2)))
            continue
        if z.layer not in layers:
            continue
        ob = new("keepout", net=z.net, layer=z.layer, clearance=cl, clearance_rule=why,
                 geom={"box": [round(c, 4) for c in z.box]})
        gr = cl + track_w / 2
        _add(ob, layers.index(z.layer), rect_mask(g, z.box[0] - gr, z.box[1] - gr, z.box[2] + gr, z.box[3] + gr))
        vg = cl + via_d / 2
        _add(ob, VIA, rect_mask(g, z.box[0] - vg, z.box[1] - vg, z.box[2] + vg, z.box[3] + vg))
    return [o for o in obs if o.masks]


def add_pad_masks(ob: Obstacle, op, g, layers: list[str], cl: float, track_w: float, via_d: float) -> None:
    grow = cl + track_w / 2
    for li, lay in enumerate(layers):
        if (not op.layers) or lay in op.layers or "*.Cu" in op.layers:
            _add(ob, li, rect_mask(g, op.box[0] - grow, op.box[1] - grow, op.box[2] + grow, op.box[3] + grow))
    vg = cl + via_d / 2
    _add(ob, VIA, rect_mask(g, op.box[0] - vg, op.box[1] - vg, op.box[2] + vg, op.box[3] + vg))


@dataclass(frozen=True)
class _Seg:
    net: str
    layer: str
    x0: float
    y0: float
    x1: float
    y1: float
    width: float


@dataclass(frozen=True)
class _ViaRec:
    net: str
    x: float
    y: float
    size: float
    drill: float


def rasterize(obstacles: list[Obstacle], g, layer_idxs) -> tuple[dict, np.ndarray]:
    free = {li: np.ones((g.ny, g.nx), dtype=bool) for li in layer_idxs}
    viaok = np.ones((g.ny, g.nx), dtype=bool)
    for ob in obstacles:
        for target, ya, xa, m in ob.masks:
            arr = viaok if target == VIA else free.get(target)
            if arr is not None:
                arr[ya:ya + m.shape[0], xa:xa + m.shape[1]] &= ~m
    return free, viaok


class Counts:
    """Per-cell obstacle counts: add / remove single obstacles and read free / viaok."""

    def __init__(self, g, layer_idxs, obstacles=()):
        self.layer_idxs = list(layer_idxs)
        self.track = {li: np.zeros((g.ny, g.nx), dtype=np.int32) for li in self.layer_idxs}
        self.via = np.zeros((g.ny, g.nx), dtype=np.int32)
        for ob in obstacles:
            self.add(ob)

    def _apply(self, ob: Obstacle, sign: int) -> None:
        for target, ya, xa, m in ob.masks:
            arr = self.via if target == VIA else self.track.get(target)
            if arr is not None:
                arr[ya:ya + m.shape[0], xa:xa + m.shape[1]] += sign * m

    def add(self, ob: Obstacle) -> None:
        self._apply(ob, 1)

    def remove(self, ob: Obstacle) -> None:
        self._apply(ob, -1)

    def free(self) -> tuple[dict, np.ndarray]:
        return {li: a == 0 for li, a in self.track.items()}, self.via == 0


def covers(ob: Obstacle, target, y: int, x: int) -> bool:
    for t, ya, xa, m in ob.masks:
        if t == target and ya <= y < ya + m.shape[0] and xa <= x < xa + m.shape[1] and m[y - ya, x - xa]:
            return True
    return False
