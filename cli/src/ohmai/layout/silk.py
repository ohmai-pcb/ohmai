# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Silkscreen reference-designator policy (`ohmai layout silk`), read and written straight from the .kicad_pcb.

Policy (layout.yaml `silk:`): only *main* components keep their reference designator on the silkscreen (ICs,
connectors, inductors, power FETs, fuses, switches, LEDs, test/debug headers). Passives and small discretes keep
it on the fabrication layer only (F.Fab / B.Fab, hidden when the footprint already carries a `${REFERENCE}` text
there), so assembly drawings still have it. A main label that touches a pad, via, the board edge or another label
is nudged to the nearest free spot, but never further than `nudge.max_distance` mm from its parent footprint. When
no spot within that bound exists the label goes to the fabrication layer (`on_fail: fab`), is hidden (`hide`) or
stays (`keep`), and the report lists it: a label never wanders across a dense board.

Geometry is approximate (axis-aligned boxes; stroke-font width = characters x width x `char_width`), the same
conservative level as the placement model.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from ohmai import sexp
from ohmai.layout import placement as pl
from ohmai.sexp import Atom

Box = tuple[float, float, float, float]

DEFAULTS: dict = {
    "enabled": True,
    # a reference prefix (leading letters, e.g. `U` for U12, `LED` for LED3) is "main" when listed here ...
    "main_prefixes": ["U", "IC", "J", "JP", "P", "CN", "L", "Q", "SW", "S", "LED", "F", "FH"],
    # ... or when the footprint library nickname starts with one of these (connectors, LEDs, fuses, inductors, switches)
    "main_libs": ["Connector", "LED_", "Fuse", "Inductor_", "Button_Switch"],
    "main_refs": [],                       # always main
    "hide_refs": [],                       # never main (wins over everything else)
    # small signal parts of a main prefix (a SOT-23 `Q` is not a power FET): regexes on the footprint name
    "small_prefixes": ["Q"],
    "small_footprints": [r"^SOT-23", r"^SOT-323", r"^SOT-523", r"^SOT-723", r"^SC-70", r"^SOD-"],
    "nudge": {
        "enabled": True,
        "max_distance": 2.0,               # mm from the label box to the parent footprint box (courtyard, else pads)
        "step": 0.25,                      # candidate ring spacing and spacing along a ring, mm
        "clearance": 0.15,                 # label to pad / via / board edge / other label, mm
        "char_width": 0.9,                 # stroke-font advance as a fraction of the text width setting
        "on_fail": "fab",                  # fab | hide | keep when no free spot exists within max_distance
        "pull_back": True,                 # a free label already further than max_distance is pulled back into it
    },
}
ON_FAIL = ("fab", "hide", "keep")


@dataclass
class Label:
    ref: str
    fp: pl.Footprint
    fp_node: list
    node: list                 # the Reference property / fp_text node
    side: str                  # F or B (of the footprint)
    size: tuple[float, float]
    thick: float
    angle: float
    justify: tuple[str, str]   # (h, v) in {left,right,center} x {top,bottom,center}
    x: float                   # world position of the text anchor
    y: float
    layer: str
    hidden: bool
    is_property: bool


@dataclass
class Action:
    ref: str
    action: str                # keep | to_fab | to_silk | nudge | fab | hide | kept_in_conflict
    reason: str = ""
    dist: float | None = None
    dx: float = 0.0
    dy: float = 0.0


@dataclass
class Plan:
    actions: list[Action] = field(default_factory=list)
    main: list[str] = field(default_factory=list)
    demoted: list[str] = field(default_factory=list)
    problems: list[Action] = field(default_factory=list)       # labels that could not be placed in bound

    def as_dict(self) -> dict:
        def a(x: Action) -> dict:
            d = {"ref": x.ref, "action": x.action}
            if x.reason:
                d["reason"] = x.reason
            if x.dist is not None:
                d["distance_mm"] = round(x.dist, 3)
            if x.action == "nudge":
                d["moved_mm"] = [round(x.dx, 3), round(x.dy, 3)]
            return d

        counts: dict[str, int] = {}
        for x in self.actions:
            counts[x.action] = counts.get(x.action, 0) + 1
        return {"main": sorted(self.main), "to_fab_layer": sorted(self.demoted), "counts": counts,
                "actions": [a(x) for x in self.actions if x.action != "keep"],
                "unplaced": [a(x) for x in self.problems]}


def config(given: dict | None) -> dict:
    """DEFAULTS overlaid with the project's `silk:` mapping (unknown keys are errors)."""
    import copy

    out = copy.deepcopy(DEFAULTS)
    given = given or {}
    unknown = sorted(set(given) - set(DEFAULTS))
    if unknown:
        raise ValueError(f"silk: unknown key(s) {', '.join(unknown)} (known: {', '.join(DEFAULTS)})")
    for k, v in given.items():
        if k == "nudge":
            nk = sorted(set(v or {}) - set(DEFAULTS["nudge"]))
            if nk:
                raise ValueError(f"silk.nudge: unknown key(s) {', '.join(nk)} (known: {', '.join(DEFAULTS['nudge'])})")
            out["nudge"].update(v or {})
        else:
            out[k] = v
    if out["nudge"]["on_fail"] not in ON_FAIL:
        raise ValueError(f"silk.nudge.on_fail must be one of {', '.join(ON_FAIL)}")
    if float(out["nudge"]["max_distance"]) < 0 or float(out["nudge"]["step"]) <= 0:
        raise ValueError("silk.nudge: max_distance must be >= 0 and step > 0")
    return out


def ref_prefix(ref: str) -> str:
    m = re.match(r"[A-Za-z]+", ref)
    return m.group(0).upper() if m else ""


def is_main(ref: str, lib_fp: str, cfg: dict) -> bool:
    """Is `ref` (footprint id `lib:name`) a main component whose reference stays on the silkscreen?"""
    if ref in cfg["hide_refs"]:
        return False
    if ref in cfg["main_refs"]:
        return True
    lib, _, name = lib_fp.rpartition(":")
    prefix = ref_prefix(ref)
    if prefix in {p.upper() for p in cfg["small_prefixes"]} and any(re.search(r, name) for r in cfg["small_footprints"]):
        return False
    if prefix in {p.upper() for p in cfg["main_prefixes"]}:
        return True
    return bool(lib) and any(lib.startswith(p) for p in cfg["main_libs"])


# ------------------------------------------------------------------ board model

def _num(s) -> bool:
    try:
        float(s)
        return True
    except (TypeError, ValueError):
        return False


def _reference_node(fp_node: list) -> tuple[list | None, bool]:
    for prop in sexp.find(fp_node, "property"):
        if len(prop) > 2 and prop[1] == "Reference":
            return prop, True
    for t in sexp.find(fp_node, "fp_text"):
        if len(t) > 2 and t[1] == "reference":
            return t, False
    return None, False


def _is_hidden(node: list) -> bool:
    for c in node[1:]:
        if isinstance(c, list) and c and c[0] == "hide":
            return len(c) < 2 or str(c[1]).lower() in ("yes", "true")
        if not isinstance(c, list) and str(c) == "hide":
            return True
    return False


def _set_hidden(node: list, hidden: bool) -> None:
    node[:] = [c for c in node if not ((isinstance(c, list) and c and c[0] == "hide")
                                       or (not isinstance(c, list) and str(c) == "hide"))]
    if hidden:
        at = [i for i, c in enumerate(node) if isinstance(c, list) and c and c[0] in ("layer", "at")]
        node.insert((at[-1] + 1) if at else len(node), ["hide", "yes"])


def _set_layer(node: list, layer: str) -> None:
    lay = sexp.first(node, "layer")
    if lay is None:
        node.append(["layer", Atom(layer, True)])
    else:
        lay[1:] = [Atom(layer, True)]


def _font(node: list) -> tuple[tuple[float, float], float, tuple[str, str]]:
    eff = sexp.first(node, "effects")
    size, thick, jh, jv = (1.0, 1.0), 0.15, "center", "center"
    if eff:
        font = sexp.first(eff, "font")
        if font:
            s = sexp.first(font, "size")
            if s and len(s) >= 3 and _num(s[1]) and _num(s[2]):
                size = (float(s[1]), float(s[2]))
            t = sexp.first(font, "thickness")
            if t and len(t) >= 2 and _num(t[1]):
                thick = float(t[1])
        j = sexp.first(eff, "justify")
        if j:
            for w in j[1:]:
                if w in ("left", "right"):
                    jh = str(w)
                elif w in ("top", "bottom"):
                    jv = str(w)
    return size, thick, (jh, jv)


def read_labels(tree: list, board: pl.Board) -> list[Label]:
    out: list[Label] = []
    for f in sexp.find(tree, "footprint"):
        node, is_prop = _reference_node(f)
        if node is None:
            continue
        ref = str(node[2])
        fp = board.footprints.get(ref)
        if fp is None:
            continue
        at = sexp.first(node, "at")
        lx, ly = (float(at[1]), float(at[2])) if at and len(at) >= 3 else (0.0, 0.0)
        ang = float(at[3]) if at and len(at) > 3 and _num(at[3]) else 0.0
        dx, dy = pl.rotate(lx, ly, fp.rot)
        lay = sexp.first(node, "layer")
        size, thick, just = _font(node)
        out.append(Label(ref, fp, f, node, fp.side, size, thick, ang, just, fp.x + dx, fp.y + dy,
                         str(lay[1]) if lay and len(lay) > 1 else "", _is_hidden(node), is_prop))
    return out


def label_box(lb: Label, x: float, y: float, char_width: float) -> Box:
    w = len(lb.ref) * lb.size[0] * char_width + lb.thick
    h = lb.size[1] + lb.thick
    if round(lb.angle / 90) % 2:
        w, h = h, w
    jh, jv = lb.justify
    x0 = x - (0 if jh == "left" else w if jh == "right" else w / 2)
    y0 = y - (0 if jv == "top" else h if jv == "bottom" else h / 2)
    return (x0, y0, x0 + w, y0 + h)


def _grow(b: Box, d: float) -> Box:
    return (b[0] - d, b[1] - d, b[2] + d, b[3] + d)


def _hit(a: Box, b: Box) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _gap(a: Box, b: Box) -> float:
    dx = max(b[0] - a[2], a[0] - b[2], 0.0)
    dy = max(b[1] - a[3], a[1] - b[3], 0.0)
    return math.hypot(dx, dy)


def parent_box(fp: pl.Footprint) -> Box:
    boxes = list(fp.courtyards) or [p.box for p in fp.pads]
    if not boxes:
        return (fp.x - 0.5, fp.y - 0.5, fp.x + 0.5, fp.y + 0.5)
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


# ------------------------------------------------------------------ planning

def _fab_layer(side: str) -> str:
    return f"{side}.Fab"


def _silk_layer(side: str) -> str:
    return f"{side}.SilkS"


def _has_fab_reference_text(fp_node: list, side: str) -> bool:
    for t in sexp.find(fp_node, "fp_text"):
        if len(t) > 2 and t[1] == "user" and "${REFERENCE}" in str(t[2]):
            lay = sexp.first(t, "layer")
            if lay and len(lay) > 1 and str(lay[1]).endswith(".Fab"):
                return True
    return False


def plan_and_apply(tree: list, board: pl.Board, silk_cfg: dict | None, *, edge_margin: float = 0.3,
                   write: bool = True) -> Plan:
    """Decide (and, with write=True, edit `tree` in place) the silk reference policy."""
    cfg = config(silk_cfg)
    plan = Plan()
    if not cfg["enabled"]:
        return plan
    nu = cfg["nudge"]
    labels = read_labels(tree, board)
    side_obstacles: dict[str, list[Box]] = {"F": [], "B": []}
    for side in ("F", "B"):
        for p in board.pads(side):
            side_obstacles[side].append(p.box)
        for v in board.vias:
            side_obstacles[side].append((v.x - v.d / 2, v.y - v.d / 2, v.x + v.d / 2, v.y + v.d / 2))
    courtyards: dict[str, list[tuple[str, Box]]] = {"F": [], "B": []}
    for ref, fp in board.footprints.items():
        for b in fp.courtyards:
            courtyards[fp.side].append((ref, b))
    placed: dict[str, list[Box]] = {"F": [], "B": []}

    def apply_layer(lb: Label, layer: str, hidden: bool) -> None:
        if write:
            _set_layer(lb.node, layer)
            _set_hidden(lb.node, hidden)

    mains: list[Label] = []
    for lb in labels:
        if is_main(lb.ref, lb.fp.lib, cfg):
            mains.append(lb)
            plan.main.append(lb.ref)
            continue
        # not a main component: fabrication layer only
        want = _fab_layer(lb.side)
        has_fab = _has_fab_reference_text(lb.fp_node, lb.side)
        want_hidden = has_fab
        if lb.layer == want and lb.hidden == want_hidden:
            plan.actions.append(Action(lb.ref, "keep"))
            continue
        if lb.layer.endswith("SilkS") or lb.layer != want or lb.hidden != want_hidden:
            apply_layer(lb, want, want_hidden)
            plan.demoted.append(lb.ref)
            plan.actions.append(Action(lb.ref, "to_fab", "not a main component"))

    def collides(box: Box, strict: bool, lb: Label) -> bool:
        cb = _grow(box, nu["clearance"])
        if any(_hit(cb, o) for o in side_obstacles[lb.side]):
            return True
        if board.edge is not None:
            e = board.edge
            m = edge_margin
            if box[0] < e[0] + m or box[1] < e[1] + m or box[2] > e[2] - m or box[3] > e[3] - m:
                return True
        if any(_hit(cb, o) for o in placed[lb.side]):
            return True
        if strict and any(_hit(box, b) for r, b in courtyards[lb.side] if r != lb.ref):
            return True
        return False

    def cw(lb: Label, x: float, y: float) -> Box:
        return label_box(lb, x, y, nu["char_width"])

    # labels that are already fine claim their spot first, then the others look for one
    pending: list[Label] = []
    for lb in sorted(mains, key=lambda m: m.ref):
        cur = cw(lb, lb.x, lb.y)
        pbox = parent_box(lb.fp)
        in_bound = _gap(cur, pbox) <= nu["max_distance"] + 1e-9
        free = not collides(cur, False, lb)
        if free and (in_bound or not nu["pull_back"]) and not lb.hidden and lb.layer == _silk_layer(lb.side):
            placed[lb.side].append(cur)
            plan.actions.append(Action(lb.ref, "keep", dist=_gap(cur, pbox)))
        else:
            pending.append(lb)

    for lb in pending:
        silk = _silk_layer(lb.side)
        pbox = parent_box(lb.fp)
        cur = cw(lb, lb.x, lb.y)
        w, h = cur[2] - cur[0], cur[3] - cur[1]
        # offsets of the anchor from the box centre (justify), so a candidate box can be turned into an anchor
        cx, cy = (cur[0] + cur[2]) / 2, (cur[1] + cur[3]) / 2
        ax, ay = lb.x - cx, lb.y - cy
        current_free = not collides(cur, False, lb)
        in_bound = _gap(cur, pbox) <= nu["max_distance"] + 1e-9
        if current_free and (in_bound or not nu["pull_back"]):
            # only the layer / visibility was wrong: show it on the silkscreen where it already is
            apply_layer(lb, silk, False)
            placed[lb.side].append(cur)
            plan.actions.append(Action(lb.ref, "to_silk", "shown on the silkscreen", _gap(cur, pbox)))
            continue
        found = None
        if nu["enabled"]:
            found = _search(pbox, (cx, cy), w, h, nu, partial(collides, lb=lb))
        if found is not None:
            nx, ny, d = found[0] + ax, found[1] + ay, found[2]
            if write:
                lx, ly = pl.rotate(nx - lb.fp.x, ny - lb.fp.y, -lb.fp.rot)
                at = sexp.first(lb.node, "at")
                if at is not None:
                    at[1:3] = [f"{lx:.4f}".rstrip("0").rstrip("."), f"{ly:.4f}".rstrip("0").rstrip(".")]
            apply_layer(lb, silk, False)
            placed[lb.side].append(cw(lb, nx, ny))
            plan.actions.append(Action(lb.ref, "nudge", "moved to the nearest free spot", d, nx - lb.x, ny - lb.y))
            continue
        if current_free:      # nudging is off: leave it where it is
            apply_layer(lb, silk, False)
            placed[lb.side].append(cur)
            plan.actions.append(Action(lb.ref, "keep", "outside the nudge bound; nudge disabled", _gap(cur, pbox)))
            continue
        # conflict and no free spot within the bound
        how = nu["on_fail"]
        why = (f"no free spot within {nu['max_distance']:g} mm of {lb.fp.ref}" if nu["enabled"]
               else "label overlaps pads/edge/labels and nudge is disabled")
        if how == "fab":
            apply_layer(lb, _fab_layer(lb.side), _has_fab_reference_text(lb.fp_node, lb.side))
            act = Action(lb.ref, "fab", why)
        elif how == "hide":
            apply_layer(lb, lb.layer or silk, True)
            act = Action(lb.ref, "hide", why)
        else:
            apply_layer(lb, silk, False)
            placed[lb.side].append(cur)
            act = Action(lb.ref, "kept_in_conflict", why)
        plan.actions.append(act)
        plan.problems.append(act)
    return plan


def _search(pbox: Box, center: tuple[float, float], w: float, h: float, nu: dict, collides):
    """Nearest free label centre around the parent box within max_distance: (cx, cy, gap) or None."""
    step = float(nu["step"])
    dmax = float(nu["max_distance"])
    n_rings = int(dmax / step + 1e-9)
    gaps = [round(i * step, 6) for i in range(n_rings + 1)]
    if not gaps or gaps[-1] < dmax - 1e-9:
        gaps.append(dmax)
    for d in gaps:
        cands: list[tuple[float, float]] = []
        x0, y0, x1, y1 = pbox
        # label box edge sits exactly d from the parent box on the chosen side
        xs = _frange(x0 - w / 2, x1 + w / 2, step)
        ys = _frange(y0 - h / 2, y1 + h / 2, step)
        for x in xs:
            cands.append((x, y0 - d - h / 2))
            cands.append((x, y1 + d + h / 2))
        for y in ys:
            cands.append((x0 - d - w / 2, y))
            cands.append((x1 + d + w / 2, y))
        cands.sort(key=lambda c: math.hypot(c[0] - center[0], c[1] - center[1]))
        for strict in (True, False):
            for c in cands:
                box = (c[0] - w / 2, c[1] - h / 2, c[0] + w / 2, c[1] + h / 2)
                if not collides(box, strict):
                    return c[0], c[1], d
    return None


def _frange(a: float, b: float, step: float) -> list[float]:
    n = max(int((b - a) / step), 0)
    return [a + i * step for i in range(n + 1)] + ([b] if (b - a) > n * step + 1e-9 else [])


# ------------------------------------------------------------------ file level

def run(pcb: Path, silk_cfg: dict | None, dst: Path | None = None, *, apply: bool = False) -> Plan:
    """Plan the policy for `pcb`. Writes the result to `dst` (staged copy) or, with apply=True, over `pcb` after a
    timestamped .bak. Neither: dry run."""
    from datetime import datetime

    text = Path(pcb).read_text(encoding="utf-8")
    tree = sexp.parse(text)
    board = pl.load(Path(pcb))
    plan = plan_and_apply(tree, board, silk_cfg, write=bool(dst or apply))
    if dst is not None:
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        Path(dst).write_text(sexp.dumps(tree) + "\n", encoding="utf-8")
    elif apply:
        p = Path(pcb)
        p.with_name(p.name + datetime.now().strftime(".%Y-%m-%d_%H%M%S.bak")).write_text(text, encoding="utf-8")
        p.write_text(sexp.dumps(tree) + "\n", encoding="utf-8")
    return plan
