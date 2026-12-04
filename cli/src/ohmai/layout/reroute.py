# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Regional rip-up and replan (`ohmai layout reroute-region`) and the one-transaction copper writer.

Rip the listed nets' copper inside a region (optionally every fanout there), replan them together with the
escape-plan reservations of the region's ICs as seeds (each net starts from its own staggered stub + via; unused
seeds are pruned), route them in rounds (failed nets first next round) and, when a net stays split, take an
in-band part move from why-blocked inside the same transaction (D-entry per move; out-of-band moves become owner
questions). The result is ONE apply-changes change list (footprint.move + track/via delete + add): native refill,
DRC guard and the gate (per-net islands, escape-plan) all pass or nothing is written.
"""

from __future__ import annotations

import json
import math
import re
import shutil
from datetime import date, datetime
from pathlib import Path

from ohmai import sexp

from . import placement as L
from . import rehome as R

TOL = 1e-3


# ---------------------------------------------------------------- board copper with uuids
def copper_index(pcb: Path) -> dict:
    """Every top-level segment / arc / via of the board file with its uuid and exact parsed values."""
    tree = sexp.parse(Path(pcb).read_text(encoding="utf-8"))
    nets = {str(n[1]): str(n[2]) for n in tree if isinstance(n, list) and n and n[0] == "net" and len(n) > 2}

    def net_of(node):
        n = sexp.first(node, "net")
        if not n:
            return ""
        return str(n[2]) if len(n) > 2 else nets.get(str(n[1]), str(n[1]) if not str(n[1]).isdigit() else "")

    def uid(node):
        u = sexp.first(node, "uuid") or sexp.first(node, "tstamp")
        return str(u[1]) if u and len(u) > 1 else None

    tracks, vias = [], []
    for kind in ("segment", "arc"):
        for t in sexp.find(tree, kind):
            st, en, w, lay = (sexp.first(t, k) for k in ("start", "end", "width", "layer"))
            if not (st and en):
                continue
            tracks.append({"kind": kind, "uuid": uid(t), "net": net_of(t), "layer": str(lay[1]) if lay else "",
                           "start": [float(st[1]), float(st[2])], "end": [float(en[1]), float(en[2])],
                           "width": float(w[1]) if w else 0.0})
    for v in sexp.find(tree, "via"):
        at, sz, dr, lay = (sexp.first(v, k) for k in ("at", "size", "drill", "layers"))
        vias.append({"kind": "via", "uuid": uid(v), "net": net_of(v), "at": [float(at[1]), float(at[2])],
                     "diameter": float(sz[1]) if sz else 0.0, "drill": float(dr[1]) if dr else 0.0,
                     "layers": [str(x) for x in lay[1:]] if lay else [],
                     "blind": any(isinstance(c, str) and str(c) in ("blind", "micro") for c in v[1:])})
    return {"tracks": tracks, "vias": vias}


def _match(index: dict, d: dict) -> dict | None:
    if d["kind"] == "track":
        a, b = d["from"], d["to"]
        for t in index["tracks"]:
            if t["net"] != d["net"] or t["layer"] != d["layer"]:
                continue
            s, e = t["start"], t["end"]
            if ((math.dist(s, a) < TOL and math.dist(e, b) < TOL) or (math.dist(s, b) < TOL and math.dist(e, a) < TOL)):
                return t
        return None
    for v in index["vias"]:
        if v["net"] == d["net"] and math.dist(v["at"], d["at"]) < TOL:
            return v
    return None


def is_arc(index: dict, obj) -> bool:
    if not hasattr(obj, "x0"):
        return False
    m = _match(index, R.describe_obj(obj))
    return bool(m and m["kind"] == "arc")


def operations(board, index: dict, plan: dict, tag: str = "rr") -> list[dict]:
    """Plan {moves, drop, add_tracks, add_vias} -> change-list operations (moves first, then deletes, then adds)."""
    ops: list[dict] = []
    for k, m in enumerate(plan.get("moves") or []):
        fp = board.footprints[m["ref"]]
        op = {"id": f"{tag}-move-{k}-{m['ref']}", "op": "footprint.move", "ref": m["ref"],
              "expect": {"at": [fp.x, fp.y], "rotation": float(fp.rot)}, "to": [float(v) for v in m["to"][:2]]}
        if m.get("rotation") is not None:
            op["rotation"] = m["rotation"]
        ops.append(op)
    seen = set()
    for k, d in enumerate(plan.get("drop") or []):
        hit = _match(index, d)
        if hit is None:
            raise ValueError(f"no board copper matches {d['kind']} {d['net']} "
                             f"{d.get('at') or (d.get('from'), d.get('to'))}")
        if hit["uuid"] in seen:
            continue
        seen.add(hit["uuid"])
        if hit["kind"] == "arc":
            raise ValueError(f"arc track of {d['net']} cannot be ripped by apply-changes (straight segments only)")
        if hit["kind"] == "via":
            if hit["blind"] or hit["layers"] != ["F.Cu", "B.Cu"]:
                raise ValueError(f"via of {d['net']} at {hit['at']} is not a through via; apply-changes cannot delete it")
            ops.append({"id": f"{tag}-del-via-{k}", "op": "via.delete", "uuid": hit["uuid"],
                        "expect": {"net": hit["net"], "at": hit["at"], "diameter": hit["diameter"],
                                   "drill": hit["drill"], "layers": ["F.Cu", "B.Cu"]}})
        else:
            ops.append({"id": f"{tag}-del-trk-{k}", "op": "track.delete", "uuid": hit["uuid"],
                        "expect": {"net": hit["net"], "start": hit["start"], "end": hit["end"], "width": hit["width"],
                                   "layer": hit["layer"]}})
    for k, t in enumerate(plan.get("add_tracks") or []):
        ops.append({"id": f"{tag}-add-trk-{k}", "op": "track.add", "net": t["net"], "start": [t["x0"], t["y0"]],
                    "end": [t["x1"], t["y1"]], "width": t["width"], "layer": t["layer"]})
    for k, v in enumerate(plan.get("add_vias") or []):
        ops.append({"id": f"{tag}-add-via-{k}", "op": "via.add", "net": v["net"], "at": [v["x"], v["y"]],
                    "diameter": v["size"], "drill": v["drill"], "layers": ["F.Cu", "B.Cu"]})
    return ops


def _cu_key(o) -> tuple:
    if hasattr(o, "x0"):
        a, b2 = (round(o.x0, 4), round(o.y0, 4)), (round(o.x1, 4), round(o.y1, 4))
        return ("t", o.net, o.layer, min(a, b2), max(a, b2), round(float(o.width), 4))
    return ("v", o.net, round(o.x, 4), round(o.y, 4), round(float(o.d), 4), round(float(getattr(o, "drill", 0)), 4))


def plan_from_boards(board, final, moves=()) -> dict:
    """The change list as the exact difference between the board on disk and the planned final board: drops are
    board copper that is gone, adds are copper that is new, and identical drop+add pairs (copper restored to its
    original geometry) cancel. Building it from the final board (instead of accumulating per-stage rows) means
    copper an earlier stage placed and a later stage moved again can never be lost or referenced stale."""
    have = {id(o) for o in list(final.segments) + list(final.vias)}
    orig = {id(o) for o in list(board.segments) + list(board.vias)}
    gone = [o for o in list(board.segments) + list(board.vias) if id(o) not in have]
    new = [o for o in list(final.segments) + list(final.vias) if id(o) not in orig]
    pool: dict = {}
    for o in new:
        pool.setdefault(_cu_key(o), []).append(o)
    drop = []
    for o in gone:
        same = pool.get(_cu_key(o))
        if same:
            same.pop()
            continue
        drop.append(R.describe_obj(o))
    add_t, add_v = [], []
    for rows in pool.values():
        for o in rows:
            if hasattr(o, "x0"):
                add_t.append({"net": o.net, "layer": o.layer, "x0": round(o.x0, 4), "y0": round(o.y0, 4),
                              "x1": round(o.x1, 4), "y1": round(o.y1, 4), "width": o.width})
            else:
                add_v.append({"net": o.net, "x": round(o.x, 4), "y": round(o.y, 4), "size": o.d,
                              "drill": getattr(o, "drill", 0.2)})
    return {"moves": list(moves), "drop": drop, "add_tracks": add_t, "add_vias": add_v}


def validate_refs(board, index: dict, plan: dict) -> list[str]:
    """Every reference a change list will carry must resolve on the board it is emitted against: each drop
    matches exactly one existing straight segment / through via (by net + geometry), no copper is deleted
    twice, and each moved footprint exists. Returns human-readable errors (empty = valid)."""
    errs, seen = [], {}
    for d in plan.get("drop") or []:
        hit = _match(index, d)
        where = d.get("at") or (d.get("from"), d.get("to"))
        if hit is None:
            errs.append(f"stale reference: no board copper matches {d['kind']} {d['net']} {where}")
            continue
        if hit["uuid"] in seen:
            continue
        seen[hit["uuid"]] = d
    for m in plan.get("moves") or []:
        if m.get("ref") not in board.footprints:
            errs.append(f"stale reference: footprint {m.get('ref')!r} is not on the board")
    return errs


def reconcile_plan(index: dict, plan: dict) -> tuple[dict, list[dict]]:
    """Drops that name copper this same plan adds (a via the via-stack moved, then moved again) cancel that add
    instead of deleting board copper; drops that match neither the board nor the plan are removed and returned
    (they named copper that never reached the board). Board drops are de-duplicated by uuid."""
    out = {**plan, "drop": [], "add_tracks": list(plan.get("add_tracks") or []),
           "add_vias": list(plan.get("add_vias") or [])}
    stale, seen = [], set()
    for d in plan.get("drop") or []:
        hit = _match(index, d)
        if hit is not None:
            if hit["uuid"] not in seen:
                seen.add(hit["uuid"])
                out["drop"].append(d)
            continue
        if _drop_added(out, d):
            continue
        stale.append(d)
    return out, stale


# ---------------------------------------------------------------- local writer (--no-native)
def write_local(src: Path, dst: Path, plan: dict, index: dict | None = None) -> Path:
    """Apply a plan to a copy of the board text (no refill, no DRC): deletes by uuid, appends nodes, moves parts."""
    index = index or copper_index(src)
    tree = sexp.parse(Path(src).read_text(encoding="utf-8"))
    nets = {str(n[2]): str(n[1]) for n in tree if isinstance(n, list) and n and n[0] == "net" and len(n) > 2}
    gone = set()
    for d in plan.get("drop") or []:
        hit = _match(index, d)
        if hit is None:
            raise ValueError(f"no board copper matches {d}")
        gone.add(hit["uuid"])

    def uid(node):
        u = sexp.first(node, "uuid") or sexp.first(node, "tstamp")
        return str(u[1]) if u and len(u) > 1 else None

    tree[:] = [n for n in tree if not (isinstance(n, list) and n and n[0] in ("segment", "arc", "via")
                                       and uid(n) in gone)]
    import uuid as _uuid

    def net_node(name):
        if nets and name in nets:
            return ["net", nets[name]]
        return ["net", sexp.Atom(name, quoted=True)] if hasattr(sexp, "Atom") else ["net", name]

    def q(s):
        return sexp.Atom(s, quoted=True) if hasattr(sexp, "Atom") else s

    tail = tree.pop() if tree and isinstance(tree[-1], list) and tree[-1] and tree[-1][0] == "embedded_fonts" else None
    for t in plan.get("add_tracks") or []:
        tree.append(["segment", ["start", f"{t['x0']:g}", f"{t['y0']:g}"], ["end", f"{t['x1']:g}", f"{t['y1']:g}"],
                     ["width", f"{t['width']:g}"], ["layer", q(t["layer"])], net_node(t["net"]),
                     ["uuid", q(str(_uuid.uuid4()))]])
    for v in plan.get("add_vias") or []:
        tree.append(["via", ["at", f"{v['x']:g}", f"{v['y']:g}"], ["size", f"{v['size']:g}"],
                     ["drill", f"{v['drill']:g}"], ["layers", q("F.Cu"), q("B.Cu")], net_node(v["net"]),
                     ["uuid", q(str(_uuid.uuid4()))]])
    if tail is not None:
        tree.append(tail)
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(sexp.dumps(tree) + "\n", encoding="utf-8")
    board0 = L.load(Path(src)) if any(m.get("rotation") is not None for m in plan.get("moves") or []) else None
    for m in plan.get("moves") or []:
        rot = None
        if m.get("rotation") is not None:
            rot = L.resolve_rotation(board0.footprints[m["ref"]].rot, m["rotation"])
        L.stage_move(dst, dst, m["ref"], float(m["to"][0]), float(m["to"][1]), rot)
    return dst


# ---------------------------------------------------------------- transaction
def apply_plan(cfg: dict, plan: dict, *, dry_run: bool = False, native: bool = True, gate=None,
               tag: str = "rr") -> dict:
    """One transaction for a plan. Native: apply-changes (refill, DRC guard, aggregate-regression refusal) with
    `gate(candidate_board) -> [failures]` run on the refilled candidate before anything is written. --no-native:
    local writer + gate on a staged copy, then an atomic replace (with backup). Nothing is written on failure."""
    from . import changes
    from .blocked import _git_head

    board_path = Path(cfg["board"])
    board = L.load(board_path)
    index = copper_index(board_path)
    out: dict = {"ok": False, "applied": False, "dry_run": dry_run, "native": native}
    errs = validate_refs(board, index, plan)
    if errs:
        out["error"] = "; ".join(errs[:5]) + (f" (+{len(errs) - 5} more)" if len(errs) > 5 else "")
        out["stale_refs"] = errs
        return out
    try:
        ops = operations(board, index, plan, tag)
    except (ValueError, KeyError) as e:
        out["error"] = str(e)
        return out
    out["operations"] = _op_counts(ops)
    if not ops:
        out.update(ok=True, error=None, note="nothing to change")
        return out
    work = Path(cfg.get("work_dir") or board_path.parent) / "reroute" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    work.mkdir(parents=True, exist_ok=True)
    base = work / "base.kicad_pcb"
    shutil.copy2(board_path, base)
    change = {"schema_version": 1,
              "base": {"commit": _git_head(Path(cfg.get("root") or board_path.parent)), "board_file": base.name,
                       "sha256": changes.digest(base)},
              "operations": ops}
    cl = work / "change-list.json"
    cl.write_text(json.dumps(change, indent=2) + "\n", encoding="utf-8")
    out["change_list"] = str(cl)
    if native:
        res = changes.apply(cfg, cl, dry_run=dry_run, gate=gate)
        out["apply_changes"] = {k: res.get(k) for k in ("ok", "applied", "evidence_dir", "error", "backup",
                                                         "aggregate_regressions", "conflicts", "gate")}
        out["ok"] = bool(res.get("ok"))
        out["applied"] = bool(res.get("applied"))
        if not out["ok"]:
            guard = res.get("guard") or {}
            why = [v.get("description", "") for v in (guard.get("new_copper_violations") or [])[:3]]
            why += [f"{k}: worse" for k in list(guard.get("worse_nets") or {})[:3]]
            why += [f"{k} regressed" for k in list(res.get("aggregate_regressions") or {})[:3]]
            out["error"] = res.get("error") or ("gate check failed: " + "; ".join(res["gate"]["failures"])
                                                if (res.get("gate") or {}).get("failures")
                                                else "native refill/DRC rejected the change (board unchanged)"
                                                + (": " + "; ".join(w for w in why if w) if why else ""))
        return out
    staged = write_local(board_path, work / "staged.kicad_pcb", plan, index)
    failures = list(gate(staged)) if gate else []
    out["gate"] = {"ok": not failures, "failures": failures}
    if failures:
        out["error"] = "gate check failed (board unchanged)"
        return out
    out["ok"] = True
    if not dry_run:
        out["backup"] = str(changes.backup(board_path))
        shutil.copy2(staged, board_path)
        out["applied"] = True
        out["warning"] = "local writer only: no native refill/DRC; run `ohmai layout refill` and DRC next"
    return out


def _op_counts(ops) -> dict:
    out: dict[str, int] = {}
    for op in ops:
        out[op["op"]] = out.get(op["op"], 0) + 1
    return out


# ---------------------------------------------------------------- region rip-up
def region_box(board, spec: str, margin: float) -> tuple[tuple, str]:
    spec = spec.strip()
    nums = re.fullmatch(r"\s*(-?[0-9.]+)\s*,\s*(-?[0-9.]+)\s*,\s*(-?[0-9.]+)\s*,\s*(-?[0-9.]+)\s*", spec)
    if nums:
        x0, y0, x1, y1 = (float(v) for v in nums.groups())
        return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)), "box"
    fp = board.footprints.get(spec)
    if fp is None:
        raise ValueError(f"--region {spec!r}: not a footprint reference or x0,y0,x1,y1 box")
    cy = fp.courtyard or (min(p.box[0] for p in fp.pads), min(p.box[1] for p in fp.pads),
                          max(p.box[2] for p in fp.pads), max(p.box[3] for p in fp.pads))
    return (cy[0] - margin, cy[1] - margin, cy[2] + margin, cy[3] + margin), f"{spec} courtyard + {margin:g} mm"


def _in_box(b, x, y) -> bool:
    return b[0] <= x <= b[2] and b[1] <= y <= b[3]


# Tokens that make a non-Default net class a power / HV / switching class.
_CLASS_TOKENS = ("POWER", "PWR", "BATT", "HV", "GND", "SW", "SWITCH", "VBUS", "VIN", "STEREO")

_DEFAULT_PROTECTED_NAMES = [
    r"(^|[^A-Za-z])(SW[0-9]*_NODE|HIDRV[0-9]*|LODRV[0-9]*|REGN)([^A-Za-z]|$)",
]
_DEFAULT_POWER_CLASSES = ["POWER", "PWR", "BATT", "HV", "GND", "SW", "SWITCH", "VBUS", "VIN"]

# Supply-name heuristic (not analog rails like VDDA / VCCA).
_SUPPLY_NAME = re.compile(
    r"^(GND([_/].*)?|AGND|PGND|DGND|VSS|VCC|VDD|VEE|VBUS([_/].*)?|VIN([_/].*)?|VSYS([_/].*)?"
    r"|VBATT|V_BATT|V[0-9].*|[+]?[0-9]+V.*)$", re.I)


def _pad_net(board, spec) -> str | None:
    """Resolve 'U1.28' / 'C19.1' to that pad's net, or None."""
    if not spec or "." not in str(spec):
        return None
    ref, _, pad = str(spec).partition(".")
    fp = getattr(board, "footprints", {}).get(ref)
    if fp is None:
        return None
    for p in fp.pads:
        if str(p.num) == str(pad):
            return p.net or None
    return None


def _class_is_protected(cname: str, tokens) -> bool:
    if not cname or cname.upper() == "DEFAULT":
        return False
    up = cname.upper()
    if up in tokens:
        return True
    parts = re.split(r"[^A-Z0-9]+", up)
    return any(t in tokens for t in parts if t)


def _hot_loop_pats(cfg: dict) -> list:
    """Regexes / exact names from hot-loop lists (escape_room inductors and skip_nets, hot_loops)."""
    pats: list[str] = []
    for key in ("hot_loops", "hot_loop_nets"):
        for item in cfg.get(key) or []:
            if isinstance(item, str):
                pats.append("^" + re.escape(item) + "$")
            elif isinstance(item, dict):
                pats.extend("^" + re.escape(n) + "$" for n in (item.get("nets") or []) if n)
                if item.get("net"):
                    pats.append("^" + re.escape(item["net"]) + "$")
    pl = cfg.get("placement") or {}
    if isinstance(pl, dict):
        for item in pl.get("hot_loops") or pl.get("hot_loop_nets") or []:
            if isinstance(item, str):
                pats.append("^" + re.escape(item) + "$")
            elif isinstance(item, dict):
                pats.extend("^" + re.escape(n) + "$" for n in (item.get("nets") or []) if n)
    er = cfg.get("escape_room") or {}
    if isinstance(er, dict):
        for ind in er.get("inductors") or []:
            if isinstance(ind, dict):
                pats.extend("^" + re.escape(n) + "$" for n in (ind.get("nets") or []) if n)
        for part in er.get("parts") or []:
            if isinstance(part, dict):
                pats.extend(part.get("skip_nets") or [])
    return pats


def _critical_loop_nets(cfg: dict, board) -> set[str]:
    nets: set[str] = set()
    loops = list(cfg.get("critical_loops") or [])
    pl = cfg.get("placement") or {}
    if isinstance(pl, dict):
        loops += list(pl.get("critical_loops") or [])
    for loop in loops:
        if not isinstance(loop, dict):
            continue
        for n in loop.get("nets") or []:
            if n:
                nets.add(n)
        if loop.get("net"):
            nets.add(loop["net"])
        for key in ("from", "to"):
            n = _pad_net(board, loop.get(key))
            if n:
                nets.add(n)
    return nets


def protected_reason(cfg: dict, board, net: str | None) -> str | None:
    """Why `net` is protected from --rip-fanout, or None. Explicit --ripup may still name it (and then warn)."""
    if not net:
        return None
    from . import escapeplan as E
    from . import grid as grid_mod

    rcfg = cfg.get("reroute") or {}
    if any(re.search(p, net) for p in rcfg.get("protected_nets") or []):
        return "protected_nets"
    if any(re.search(p, net) for p in rcfg.get("power_nets") or []):
        return "power_nets"
    names = rcfg["protected_names"] if "protected_names" in rcfg else _DEFAULT_PROTECTED_NAMES
    if any(re.search(p, net) for p in names or []):
        return "switching_name"
    planes = cfg.get("planes") or {}
    if net in planes:
        return "plane"
    ep = {**E.DEFAULTS, **(cfg.get("escape_plan") or {})}
    if any(r.search(net) for r in E._pour_nets(board, cfg, ep)):
        return "pour"
    if net in _critical_loop_nets(cfg, board):
        return "critical_loop"
    if any(re.search(p, net) for p in _hot_loop_pats(cfg) if p):
        return "hot_loop"
    if any(getattr(s, "locked", False) for s in board.segments if s.net == net) or any(
            getattr(v, "locked", False) for v in board.vias if v.net == net):
        return "locked_copper"
    rules = cfg.get("rules_resolved") or {}
    cname = grid_mod.netclass(rules.get("patterns") or [], net) if rules.get("patterns") else "Default"
    classes = rcfg["power_classes"] if "power_classes" in rcfg else _DEFAULT_POWER_CLASSES
    tokens = {c.upper() for c in (classes or [])} | set(_CLASS_TOKENS)
    if _class_is_protected(cname, tokens):
        return f"netclass:{cname}"
    if _SUPPLY_NAME.match(net):
        return "supply_name"
    return None


def is_protected_net(cfg: dict, board, net: str | None) -> bool:
    """Planes, pours, critical / hot loops, locked copper, power/switching classes, or listed names."""
    return protected_reason(cfg, board, net) is not None


def is_power_net(cfg: dict, board, net: str | None) -> bool:
    """Back-compat alias: protected nets are never ripped by --rip-fanout."""
    return is_protected_net(cfg, board, net)


def via_hits_foreign_pad(board, x: float, y: float, size: float, net: str | None):
    """The foreign pad (including an exposed pad) whose copper the via disk overlaps, or None."""
    from . import steps as S

    r = size / 2
    for p in board.pads():
        if S._same_net(p.net, net):
            continue
        if p.box[0] - r <= x <= p.box[2] + r and p.box[1] - r <= y <= p.box[3] + r:
            return {"ref": p.ref, "pad": p.num, "net": p.net, "at": [round(p.x, 4), round(p.y, 4)]}
    return None


def _seed_via_on_pad(board, row: dict):
    if not row.get("via"):
        return None
    return via_hits_foreign_pad(board, float(row["via"][0]), float(row["via"][1]),
                                float(row.get("via_d") or row.get("size") or 0.45), row.get("net"))


def rip_set(board, index, nets: list[str], box, *, rip_fanout: bool, stub_max: float, region_refs: list[str],
            skip_net=None):
    from shapely.geometry import LineString
    from shapely.geometry import box as sbox

    bb = sbox(*box)
    nets = list(nets)
    objs: list = []
    skipped: list[str] = []

    def take(o):
        if any(o is x for x in objs):
            return
        if hasattr(o, "x0") and is_arc(index, o):
            skipped.append(f"arc {o.net} ({o.x0:.3f},{o.y0:.3f})")
            return
        if not hasattr(o, "x0"):
            m = _match(index, R.describe_obj(o))
            if m and (m["blind"] or m["layers"] != ["F.Cu", "B.Cu"]):
                skipped.append(f"non-through via {o.net} ({o.x:.3f},{o.y:.3f})")
                return
        objs.append(o)

    if rip_fanout:
        for ref in region_refs:
            for p in board.footprints[ref].pads:
                if not p.net or (skip_net and skip_net(p.net)):
                    continue
                pb = L.grow(p.box, 0.01)
                for s in board.segments:
                    if s.net != p.net or math.dist((s.x0, s.y0), (s.x1, s.y1)) > stub_max + 1e-9:
                        continue
                    ends = ((s.x0, s.y0), (s.x1, s.y1))
                    if not any(_in_box(pb, *e) for e in ends):
                        continue
                    far = ends[1] if _in_box(pb, *ends[0]) else ends[0]
                    via = next((v for v in board.vias if v.net == s.net and math.dist((v.x, v.y), far) <= v.d / 2 + TOL),
                               None)
                    if via is not None and _in_box(box, via.x, via.y):
                        take(s)
                        take(via)
                        if p.net not in nets:
                            nets.append(p.net)
    for s in board.segments:
        if s.net in nets and LineString([(s.x0, s.y0), (s.x1, s.y1)]).intersects(bb):
            take(s)
    for v in board.vias:
        if v.net in nets and _in_box(box, v.x, v.y):
            take(v)
    return objs, nets, skipped


def _seed_copper(row: dict) -> tuple[list[dict], list[dict]]:
    pts = row.get("stub") or []
    tracks = [{"net": row["net"], "layer": row.get("layer", "F.Cu"), "x0": float(a[0]), "y0": float(a[1]),
               "x1": float(b[0]), "y1": float(b[1]), "width": float(row.get("width", 0.15))}
              for a, b in zip(pts, pts[1:], strict=False)]
    vias = ([{"net": row["net"], "x": float(row["via"][0]), "y": float(row["via"][1]),
              "size": float(row.get("via_d", 0.45)), "drill": float(row.get("drill", 0.2))}] if row.get("via") else [])
    return tracks, vias


def _fresh(rows) -> tuple[list[dict], list[dict]]:
    t, v = [], []
    for r in rows:
        a, b = _seed_copper(r)
        t += a
        v += b
    return t, v


def reroute_region(cfg: dict, region: str, nets: list[str], *, margin: float | None = None, rip_fanout: bool = False,
                   rip_fanout_power: bool = False, moves: bool = True, rounds: int | None = None,
                   via_stack: int | None = None, time_budget: float | None = None) -> dict:
    """Plan a regional rip-up (nothing is written; see `commit`) inside a wall-clock + A* expansion budget
    (`reroute.time_budget` s, `reroute.max_expand` total, `reroute.search_expand` per search). A spent budget
    gives status `timeout`; nets that stay split without hitting it give `no_path`. Neither is ever committed."""
    rcfg = cfg.get("reroute") or {}
    seconds = float(time_budget if time_budget is not None else rcfg.get("time_budget", 60.0))
    with R.budget_scope(seconds, int(rcfg.get("max_expand", 20_000_000)),
                        int(rcfg.get("search_expand", 400_000))) as bud:
        rep = _reroute_region(cfg, region, nets, margin=margin, rip_fanout=rip_fanout,
                              rip_fanout_power=rip_fanout_power, moves=moves, rounds=rounds, via_stack=via_stack)
        rep["budget"] = R.budget_report(bud)
    split = [p["net"] for p in rep["per_net"] if p["islands_after"] > 1]
    if bud.reason and (split or rep["status"] in ("unchanged", "regression")):
        rep["status"] = "timeout"
        rep["timeout"] = (f"{bud.reason}: {rep['budget']['used_s']} s / {rep['budget']['expanded']} A* expansions "
                          f"used; still split: {', '.join(split) or 'none'}; nothing is written")
    elif rep["status"] == "unchanged" and split:
        rep["status"] = "no_path"
    if rep["status"] == "restored" and bud.reason:
        rep["timeout"] = (f"{bud.reason}: {rep['budget']['used_s']} s / {rep['budget']['expanded']} A* expansions used")
    rep["failed"] = rep["status"] not in ("connected", "improved")
    tracks = rep["plan"]["add_tracks"]
    rep["layer_mm"] = R.layer_lengths(tracks)
    return rep




def _objs_as_dicts(objs, net=None) -> tuple[list[dict], list[dict]]:
    """Ripped board objects as fresh track/via dicts, optionally for one net."""
    tracks, vias = [], []
    for o in objs:
        if net is not None and o.net != net:
            continue
        d = R.describe_obj(o)
        if d["kind"] == "track":
            tracks.append({"net": d["net"], "layer": d["layer"], "x0": d["from"][0], "y0": d["from"][1],
                           "x1": d["to"][0], "y1": d["to"][1], "width": d["width"]})
        else:
            vias.append({"net": d["net"], "x": d["at"][0], "y": d["at"][1],
                         "size": d.get("size") or d.get("diameter") or 0.45, "drill": d.get("drill") or 0.2})
    return tracks, vias


def _insert_original(b, objs, net):
    """Re-insert the net's ripped copper. The original geometry is always a valid restore on the
    ripped board when no later copper has been placed on top of it."""
    t, v = _objs_as_dicts(objs, net)
    if not t and not v:
        return b, t, v
    return R.edited(b, add_tracks=t, add_vias=v), t, v


def _score(before: dict, added: dict, seq: list[str]) -> tuple:
    """Prefer plans that do not regress a previously-whole net, then fewer islands, then less copper."""
    whole_reg = sum(1 for n in seq if before.get(n, 1) <= 1 and added[n]["islands_after"] > 1)
    any_reg = sum(1 for n in seq if added[n]["islands_after"] > before.get(n, 1))
    islands = sum(added[n]["islands_after"] for n in seq)
    tracks = sum(len(added[n]["tracks"]) for n in seq)
    return (whole_reg, any_reg, islands, tracks)


def _assign_seed(planner, row: dict, nets: list[str], seeds: dict, other_res: list, board, notes: list) -> None:
    """Seed every requested net's pin; skip via sites that land on a foreign pad."""
    from . import escapeplan as E

    ref = planner.ref
    net = row.get("net")
    tagged = {**row, "ref": ref}
    if net not in nets:
        if row.get("kind") in ("via", "stub"):
            hit = _seed_via_on_pad(board, tagged)
            if hit:
                notes.append({"ref": ref, "pin": row.get("pin"), "net": net, "reason": "via_on_foreign_pad", **hit})
            else:
                other_res.append(tagged)
        return
    if row.get("kind") in ("via", "stub"):
        hit = _seed_via_on_pad(board, tagged)
        if not hit:
            if "width" not in tagged and tagged.get("w") is not None:
                tagged["width"] = tagged["w"]
            seeds.setdefault(net, []).append(tagged)
            return
        notes.append({"ref": ref, "pin": row.get("pin"), "net": net, "reason": "via_on_foreign_pad",
                      "fallback": True, **hit})
    elif row.get("kind") != "unescaped":
        return
    # Unescaped, or the assigned via sat on a foreign pad: cheapest leftover site, else a short toe stub.
    pin = next((p for p in planner.pins if str(p.num) == str(row.get("pin"))), None)
    if pin is None:
        notes.append({"ref": ref, "pin": row.get("pin"), "net": net, "reason": "no_pin"})
        return
    try:
        cands, _ = planner.candidates(pin)
    except Exception:
        cands = []
    for c in cands:
        c = {**c, "ref": ref, "fallback": True, "pin": row.get("pin"), "net": net,
             "width": c.get("width") or c.get("w") or 0.15}
        if _seed_via_on_pad(board, c):
            continue
        seeds.setdefault(net, []).append(c)
        notes.append({"ref": ref, "pin": row.get("pin"), "net": net, "reason": "fallback_candidate",
                      "kind": c.get("kind")})
        return
    u, toe = E._pin_geometry(planner.fp, pin)
    layer = next(iter(sorted(L._cu(pin.layers) or {planner.fp.layer})))
    end = (round(toe[0] + u[0] * 0.8, 4), round(toe[1] + u[1] * 0.8, 4))
    seeds.setdefault(net, []).append({
        "kind": "stub", "pin": row.get("pin"), "net": net, "ref": ref, "fallback": True,
        "stub": [[round(toe[0], 4), round(toe[1], 4)], list(end)],
        "layer": layer, "width": 0.15, "via": None,
    })
    notes.append({"ref": ref, "pin": row.get("pin"), "net": net, "reason": "fallback_toe_stub", "kind": "stub"})


def _via_xy_size(v):
    if isinstance(v, dict):
        return float(v["x"]), float(v["y"]), float(v.get("size") or v.get("d") or 0.45)
    return float(v.x), float(v.y), float(getattr(v, "size", None) or getattr(v, "d", 0.45))


def _drop_vias_on_pads(board, net, vias):
    keep, dropped = [], []
    for v in vias:
        x, y, size = _via_xy_size(v)
        hit = via_hits_foreign_pad(board, x, y, size, net)
        if hit:
            dropped.append(hit)
        else:
            keep.append(v)
    return keep, dropped



def _via_region_tracks(board, via, box) -> list:
    """Same-net tracks that touch this via and meet the region (not only short stubs)."""
    from shapely.geometry import LineString
    from shapely.geometry import box as sbox

    bb = sbox(*box)
    r = via.d / 2 + 1e-3
    out = []
    for s in board.segments:
        if s.net != via.net:
            continue
        if math.dist((s.x0, s.y0), (via.x, via.y)) > r and math.dist((s.x1, s.y1), (via.x, via.y)) > r:
            continue
        if LineString([(s.x0, s.y0), (s.x1, s.y1)]).intersects(bb):
            out.append(s)
    return out


def _stack_candidates(ripped, objs, box, requested, nets, power_of) -> list[dict]:
    """Foreign vias still on the ripped board, plus already-ripped vias of non-target nets."""
    seen: set[tuple] = set()
    out: list[dict] = []

    def take(v, source: str):
        key = (v.net, round(v.x, 4), round(v.y, 4))
        if key in seen:
            return
        if not (box[0] <= v.x <= box[2] and box[1] <= v.y <= box[3]):
            return
        seen.add(key)
        out.append({"via": v, "net": v.net, "at": [round(v.x, 4), round(v.y, 4)], "source": source})

    for o in objs:
        if not hasattr(o, "x0") and o.net and o.net not in requested:
            take(o, "ripped")
    for v in ripped.vias:
        if v.net not in nets and not power_of(v.net):
            take(v, "foreign")
    return out


def _via_stack_replan(cfg, ripped, b, added, before, nets, box, scope, objs, stack_n, power_of,
                      requested=None):
    """Jointly rip a small nearby set of vias, rehome them with still-split targets.

    Candidates are foreign vias still on the board and already-ripped vias of non-target nets
    (fanout-ripped). A candidate is kept only when a still-split requested net improves and no
    previously-whole net regresses. Via sites on a foreign pad / EPAD are refused.

    Returns (board, added, report, objs) where report always has candidates, tried, kept, reason.
    """
    from itertools import combinations

    requested = list(requested if requested is not None else nets)
    report = {"candidates": [], "tried": [], "kept": [], "reason": None}
    split = [n for n in nets if added[n]["islands_after"] > 1]
    if not split:
        report["reason"] = "targets_connected"
        return b, added, report, objs
    cands = _stack_candidates(ripped, objs, box, requested, nets, power_of)
    report["candidates"] = [{"net": c["net"], "at": c["at"], "source": c["source"]} for c in cands]
    if not cands:
        report["reason"] = "no_candidates"
        return b, added, report, objs
    anchors = []
    for n in split:
        for t in added[n]["tracks"]:
            anchors.append(((t["x0"] + t["x1"]) / 2, (t["y0"] + t["y1"]) / 2))
        for vv in added[n]["vias"]:
            anchors.append((vv["x"], vv["y"]))
    if not anchors:
        anchors = [((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)]

    def dist(c):
        v = c["via"]
        return min((v.x - ax) ** 2 + (v.y - ay) ** 2 for ax, ay in anchors)

    nearby = [c["via"] for c in sorted(cands, key=dist)[:8]]
    best_b, best_added, best_objs, best_score = b, added, objs, _score(before, added, nets)
    kept_any = False
    budget_hit = False
    for k in range(1, min(int(stack_n), len(nearby)) + 1):
        if R.out_of_budget():
            budget_hit = True
            break
        for combo in combinations(nearby, k):
            if R.out_of_budget():
                budget_hit = True
                break
            combo_nets = list(dict.fromkeys(v.net for v in combo if v.net))
            if not combo_nets:
                continue
            # Already-ripped vias are absent from `ripped`; dropping them is a no-op. Foreign ones are dropped here.
            stubs = [s for v in combo for s in _via_region_tracks(ripped, v, box)]
            drop = list(combo) + stubs
            base = R.edited(ripped, drop=drop)
            whole = [n for n in nets if before[n] <= 1]
            targets = [n for n in requested if before.get(n, 1) > 1] or [n for n in nets if before[n] > 1]
            foreign_n = [n for n in combo_nets if n not in requested]
            sequences = [whole + foreign_n + targets, whole + targets + foreign_n]
            trial_note = {"moved_vias": [{"net": v.net, "at": [round(v.x, 4), round(v.y, 4)]} for v in combo],
                          "outcome": "no_improvement"}
            improved = False
            for seq in sequences:
                if R.out_of_budget():
                    trial_note["outcome"] = "timeout"
                    budget_hit = True
                    break
                trial_added: dict = {}
                ok = True
                tb = base
                for n in seq:
                    if R.out_of_budget():
                        ok = False
                        trial_note["outcome"] = "timeout"
                        budget_hit = True
                        break
                    resn = R.connect(cfg, tb, n, window=scope(n) if n in nets else None, max_paths=8)
                    tracks, vias = list(resn["tracks"]), list(resn["vias"])
                    vias, dropped = _drop_vias_on_pads(ripped, n, vias)
                    if dropped:
                        ok = False
                        trial_note["outcome"] = "via_on_foreign_pad"
                        trial_note["pad"] = dropped
                        break
                    tb = R.edited(tb, add_tracks=tracks, add_vias=vias)
                    after = R.islands_in(cfg, tb, n, scope(n) if n in nets else None)
                    trial_added[n] = {"tracks": tracks, "vias": vias, "islands_after": after, "seeded": False}
                if not ok or R.out_of_budget():
                    continue
                if any(trial_added[n]["islands_after"] > 1
                       for n in seq if before.get(n, 1) <= 1 or n in combo_nets):
                    trial_note["outcome"] = "regression"
                    continue
                if not any(trial_added[n]["islands_after"] < added[n]["islands_after"]
                           for n in split if n in trial_added):
                    continue
                req_score = _score(before, trial_added, [n for n in nets if n in trial_added])
                if req_score >= best_score:
                    continue
                merged = {n: dict(added[n]) for n in nets}
                for n, row in trial_added.items():
                    merged[n] = row
                best_b, best_added, best_objs, best_score = tb, merged, list(objs) + [
                    d for d in drop if d not in objs], req_score
                trial_note = {**trial_note, "outcome": "kept",
                              "islands_after": {n: trial_added[n]["islands_after"] for n in trial_added}}
                report["kept"].append(trial_note)
                kept_any = True
                improved = True
                break
            report["tried"].append(trial_note)
            if improved:
                break
    if kept_any:
        report["reason"] = "kept"
        return best_b, best_added, report, best_objs
    if budget_hit and not report["tried"]:
        report["reason"] = "budget"
    elif not report["tried"]:
        report["reason"] = "no_candidates"
    else:
        report["reason"] = report["tried"][-1].get("outcome") or "no_improvement"
    return b, added, report, objs



def _cu_layers(layers) -> set[str]:
    out = set()
    for lay in layers or ():
        lay = str(lay)
        if lay.endswith(".Cu"):
            out |= {"*"} if lay.startswith("*") else {lay}
    return out


def copper_conflicts(cfg: dict, board, tracks, vias, *, tol: float = 0.002) -> list[dict]:
    """Clearance check of new copper against the FINAL copper set of `board` (which must already contain the
    new tracks / vias). A through via spans every copper layer, so it is checked against tracks on all copper
    layers (legacy signal copper on a declared plane layer included), every via (copper and hole-to-hole) and
    every pad. A track is checked against tracks on its layer, every via and the pads on its layer. Same-net
    copper never conflicts. Filled pours are refilled by the native transaction and are not checked here."""
    from shapely.geometry import LineString, Point
    from shapely.geometry import box as sbox
    from shapely.strtree import STRtree

    from .obstacles import _rule

    rules = cfg.get("rules_resolved") or {}
    hole_hole = float(rules.get("hole_hole", rules.get("hole_to_hole", 0.25)))
    if not tracks and not vias:
        return []
    items = []          # (shape, net, kind, layers:set|None('*'=all), ref, extra)
    for t in board.segments:
        items.append((LineString([(t.x0, t.y0), (t.x1, t.y1)]).buffer(t.width / 2, cap_style=1), t.net, "track",
                      {t.layer}, None, (t.x0, t.y0, t.x1, t.y1)))
    for v in board.vias:
        d = getattr(v, "d", None) or getattr(v, "size", 0.45)
        items.append((Point(v.x, v.y).buffer(d / 2), v.net, "via", {"*"}, None, (v.x, v.y, getattr(v, "drill", 0.0))))
    for pd in board.pads():
        lays = _cu_layers(pd.layers) or {"*"}
        items.append((sbox(*pd.box), pd.net, "pad", lays, f"{pd.ref}.{pd.num}", None))
    tree = STRtree([it[0] for it in items])
    out, seen = [], set()

    def check(shape, net, layers, kind, desc, xy):
        for idx in tree.query(shape.buffer(1.0)):
            o_shape, o_net, o_kind, o_layers, o_ref, extra = items[int(idx)]
            if o_net and o_net == net:
                continue
            if "*" not in layers and "*" not in o_layers and not (layers & o_layers):
                continue
            cl, _ = _rule(rules, net, o_net, o_ref.split(".")[0] if o_ref else None)
            gap = shape.distance(o_shape)
            bad = gap < cl - tol
            why = "clearance"
            if not bad and kind == "via" and o_kind == "via" and extra:
                cdist = math.dist(xy, extra[:2])
                if cdist < desc["drill"] / 2 + extra[2] / 2 + hole_hole - tol:
                    bad, why = True, "hole_to_hole"
            if not bad:
                continue
            key = (kind, net, tuple(round(c, 3) for c in xy), o_kind, o_net, o_ref,
                   tuple(round(c, 3) for c in (extra or ())))
            if key in seen:
                continue
            seen.add(key)
            row = {"kind": kind, "net": net, "at": [round(c, 4) for c in xy], "other_kind": o_kind,
                   "other_net": o_net or "", "gap_mm": round(gap, 4), "clearance_mm": round(cl, 4), "why": why}
            if kind == "track":
                row["layer"] = desc["layer"]
            if o_ref:
                row["other_pad"] = o_ref
            if o_kind == "track":
                row["other_layer"] = next(iter(o_layers))
            out.append(row)

    for v in vias:
        d = float(v.get("size") or v.get("diameter") or 0.45)
        xy = (float(v["x"]), float(v["y"]))
        check(Point(*xy).buffer(d / 2), v["net"], {"*"}, "via", {"drill": float(v.get("drill") or 0.2)}, xy)
    for t in tracks:
        a, b2 = (float(t["x0"]), float(t["y0"])), (float(t["x1"]), float(t["y1"]))
        shp = LineString([a, b2]).buffer(float(t["width"]) / 2, cap_style=1) if a != b2 else Point(*a).buffer(
            float(t["width"]) / 2)
        check(shp, t["net"], {t["layer"]}, "track", {"layer": t["layer"]}, (*a, *b2))
    return out


def _repair_conflicts(cfg, b, added, before, nets, scope, objs):
    """Re-route (on the final board) every net whose new copper breaks clearance with the final copper set.
    Targets (previously split) yield first; a previously-whole net falls back to its original copper when that
    is clear. Returns (board, added, remaining_conflicts, repaired_nets)."""
    repaired = []
    nets = [n for n in nets if n in added] + [n for n in added if n not in nets]
    before = {n: before.get(n, 1) for n in nets}
    for _ in range(max(1, len(nets))):
        new_t = [t for n in nets for t in added[n]["tracks"]]
        new_v = [v for n in nets for v in added[n]["vias"]]
        conf = copper_conflicts(cfg, b, new_t, new_v)
        if not conf:
            return b, added, [], repaired
        bad = {c["net"] for c in conf} | {c["other_net"] for c in conf}
        bad = [n for n in nets if n in bad and (added[n]["tracks"] or added[n]["vias"])]
        if not bad:
            return b, added, conf, repaired
        # Targets first, then previously-whole nets.
        n = sorted(bad, key=lambda k: (before[k] <= 1, k))[0]
        mine_t, mine_v = added[n]["tracks"], added[n]["vias"]
        gone = {id(o) for o in b.segments if any(_same_track(o, t) for t in mine_t)}
        gone |= {id(o) for o in b.vias if any(_same_via(o, v) for v in mine_v)}
        b0 = R.edited(b, drop=[o for o in list(b.segments) + list(b.vias) if id(o) in gone])
        choice = None
        if before[n] <= 1:
            b_o, ot, ov = _insert_original(b0, objs, n)
            if R.islands_in(cfg, b_o, n, scope(n)) <= 1 and not copper_conflicts(cfg, b_o, ot, ov):
                choice = (b_o, ot, ov)
        if choice is None and not R.out_of_budget():
            r_ = R.connect(cfg, b0, n, window=scope(n), max_paths=8)
            b_r = R.edited(b0, add_tracks=r_["tracks"], add_vias=r_["vias"])
            if not copper_conflicts(cfg, b_r, r_["tracks"], r_["vias"]):
                choice = (b_r, list(r_["tracks"]), list(r_["vias"]))
        if choice is None:
            choice = (b0, [], [])
        b, t_, v_ = choice
        added[n] = {**added[n], "tracks": t_, "vias": v_, "islands_after": R.islands_in(cfg, b, n, scope(n)),
                    "conflict_repaired": True}
        repaired.append(n)
    new_t = [t for n in nets for t in added[n]["tracks"]]
    new_v = [v for n in nets for v in added[n]["vias"]]
    return b, added, copper_conflicts(cfg, b, new_t, new_v), repaired


def _same_track(o, t) -> bool:
    if not hasattr(o, "x0") or o.net != t["net"] or o.layer != t["layer"]:
        return False
    a, b2 = (float(t["x0"]), float(t["y0"])), (float(t["x1"]), float(t["y1"]))
    return ((math.dist((o.x0, o.y0), a) < TOL and math.dist((o.x1, o.y1), b2) < TOL)
            or (math.dist((o.x0, o.y0), b2) < TOL and math.dist((o.x1, o.y1), a) < TOL))


def _same_via(o, v) -> bool:
    return (not hasattr(o, "x0")) and o.net == v["net"] and math.dist((o.x, o.y), (float(v["x"]), float(v["y"]))) < TOL


def _clamp_whole_nets(cfg, ripped, b, added, before, nets, objs, scope):
    """Never keep a plan that leaves a previously-whole net worse.

    Re-insert that net's original copper (always legal on the ripped board) and drop any
    later copper that only existed in a regressing plan. Targets that then stay split are
    reported as cannot_fit.
    """
    cannot = []
    if not any(before[n] <= 1 and added[n]["islands_after"] > 1 for n in nets):
        # Still record targets that stayed split while wholes are intact.
        cannot = [n for n in nets if before[n] > 1 and added[n]["islands_after"] > 1]
        return b, added, cannot
    # Rebuild from the ripped board: restore every previously-whole net from original copper,
    # then keep added copper of other nets only when it does not re-split a whole net.
    add_t, add_v = [], []
    new_added = {}
    tb = ripped
    for n, row in added.items():
        if n in nets:
            continue
        t_ = [t for t in row["tracks"] if not any(_same_track(o, t) for o in tb.segments)]
        v_ = [v for v in row["vias"] if not any(_same_via(o, v) for o in tb.vias)]
        if t_ or v_:
            tb = R.edited(tb, add_tracks=t_, add_vias=v_)
    for n in [n for n in nets if before[n] <= 1]:
        if added[n]["islands_after"] <= 1:
            # Intact: keep its own (already placed, already avoided) copper.
            tb = R.edited(tb, add_tracks=added[n]["tracks"], add_vias=added[n]["vias"])
            new_added[n] = {**added[n], "islands_after": R.islands_in(cfg, tb, n, scope(n))}
            continue
        tb, ot, ov = _insert_original(tb, objs, n)
        add_t += ot
        add_v += ov
        new_added[n] = {"tracks": ot, "vias": ov, "islands_after": R.islands_in(cfg, tb, n, scope(n)),
                        "seeded": False, "restored_original": True}
    # Every previously-whole net is now reserved on tb BEFORE any target via is (re)placed.
    for n in [n for n in nets if before[n] > 1]:
        def ok(board_, t_, v_):
            return (not any(R.islands_in(cfg, board_, w, scope(w)) > 1 for w in nets if before[w] <= 1)
                    and not copper_conflicts(cfg, board_, t_, v_))
        trial = R.edited(tb, add_tracks=added[n]["tracks"], add_vias=added[n]["vias"])
        if ok(trial, added[n]["tracks"], added[n]["vias"]):
            tb = trial
            new_added[n] = {**added[n], "islands_after": R.islands_in(cfg, tb, n, scope(n))}
        else:
            r_ = R.connect(cfg, tb, n, window=scope(n), max_paths=8) if not R.out_of_budget() else None
            t_r = R.edited(tb, add_tracks=r_["tracks"], add_vias=r_["vias"]) if r_ else None
            if r_ and (r_["tracks"] or r_["vias"]) and ok(t_r, r_["tracks"], r_["vias"]):
                tb = t_r
                new_added[n] = {**added[n], "tracks": list(r_["tracks"]), "vias": list(r_["vias"]),
                                "islands_after": R.islands_in(cfg, tb, n, scope(n)), "rerouted_on_restored": True}
            else:
                new_added[n] = {"tracks": [], "vias": [], "islands_after": R.islands_in(cfg, tb, n, scope(n)),
                                "seeded": added[n].get("seeded"), "dropped_to_keep_wholes": True}
        if new_added[n]["islands_after"] > 1:
            cannot.append(n)
    # Extra (non-requested) nets the via-stack moved: keep their copper on the rebuilt board too.
    for n, row in added.items():
        if n not in new_added:
            t_ = [t for t in row["tracks"] if not any(_same_track(o, t) for o in tb.segments)]
            v_ = [v for v in row["vias"] if not any(_same_via(o, v) for o in tb.vias)]
            if t_ or v_:
                tb = R.edited(tb, add_tracks=t_, add_vias=v_)
            new_added[n] = row
    return tb, new_added, cannot


def _reroute_region(cfg: dict, region: str, nets: list[str], *, margin: float | None = None, rip_fanout: bool = False,
                    rip_fanout_power: bool = False, moves: bool = True, rounds: int | None = None,
                    via_stack: int | None = None) -> dict:
    from . import blocked as B
    from . import escapeplan as E

    rcfg = cfg.get("reroute") or {}
    margin = float(rcfg.get("margin", 2.0) if margin is None else margin)
    rounds = int(rcfg.get("rounds", 3) if rounds is None else rounds)
    stub_max = float(rcfg.get("fanout_stub", 1.5))
    board_path = Path(cfg["board"])
    board = L.load(board_path)
    index = copper_index(board_path)
    box, how = region_box(board, region, margin)
    from shapely.geometry import box as sbox

    bb = sbox(*box)
    region_refs = [r for r, fp in board.footprints.items()
                   if fp.courtyard and sbox(*fp.courtyard).intersects(bb)]
    rep: dict = {"region": {"spec": region, "box": [round(v, 4) for v in box], "how": how, "parts": region_refs},
                 "nets_requested": list(nets)}
    unknown = [n for n in nets if not any(p.net == n for p in board.pads())]
    if unknown:
        raise ValueError(f"--ripup: no pad on net(s) {', '.join(unknown)}")
    skip_prot = (lambda n: is_protected_net(cfg, board, n)) if rip_fanout else None
    requested = list(nets)
    warned = []
    for n in requested:
        why = protected_reason(cfg, board, n)
        if why:
            warned.append({"net": n, "reason": why,
                           "text": f"--ripup names protected net {n} ({why}); ripped only because it was listed"})
    objs, nets, skipped = rip_set(board, index, nets, box, rip_fanout=rip_fanout, stub_max=stub_max,
                                  region_refs=region_refs, skip_net=skip_prot)
    if skip_prot and rip_fanout:
        extra = []
        for ref in region_refs:
            for p in board.footprints[ref].pads:
                if p.net and skip_prot(p.net):
                    extra.append(f"protected fanout {p.net} ({protected_reason(cfg, board, p.net)})")
        skipped = list(skipped) + extra
        seen, slim = set(), []
        for x in skipped:
            if x not in seen:
                seen.add(x)
                slim.append(x)
        skipped = slim
    rep["nets"] = nets
    rep["protected_warnings"] = warned
    rep["ripped"] = {"tracks": sum(1 for o in objs if hasattr(o, "x0")),
                     "vias": sum(1 for o in objs if not hasattr(o, "x0")),
                     "items": [R.describe_obj(o) for o in objs], "kept": skipped}
    pour = E._pour_nets(board, cfg, {**E.DEFAULTS, **(cfg.get("escape_plan") or {})})
    win = (box[0] - 3.0, box[1] - 3.0, box[2] + 3.0, box[3] + 3.0)

    def scope(net):
        return win if any(r.search(net) for r in pour) else None

    before = {n: R.islands_in(cfg, board, n, scope(n)) for n in nets}
    ripped = R.edited(board, drop=objs)
    after_rip = {n: R.islands_in(cfg, ripped, n, scope(n)) for n in nets}

    # Escape-plan reservations for the region's fine-pitch parts, planned on the ripped board.
    # Every requested net with a pin on those parts is seeded, even if the joint solve left the pin
    # unescaped (cheapest leftover site, else a short toe stub). Via sites on a foreign pad/EPAD are refused.
    band = B.band_of(cfg)
    ep_refs = set((cfg.get("escape_plan") or {}).get("refs") or [])
    ics = [r for r in region_refs if r in ep_refs
           or (B.part_class(r, band) == "ic" and len(board.footprints[r].pads) >= 8)]
    seeds: dict[str, list[dict]] = {}
    other_res: list[dict] = []
    plans = {}
    seed_notes: list[dict] = []
    for ref in ics:
        try:
            planner = E.Plan(cfg, ripped, ref)
            res = planner.solve()
        except ValueError:
            continue
        plans[ref] = res
        for row in res["pins"]:
            _assign_seed(planner, row, nets, seeds, other_res, ripped, seed_notes)
    sidecar = [r for r in E.active_reservations(cfg, ripped) if r.get("net") not in nets
               and not any(o["ref"] == r.get("ref") and str(o["pin"]) == str(r.get("pin")) for o in other_res)]
    blockers_t, blockers_v = _fresh(other_res + sidecar)
    rep["reservations"] = {"parts": ics, "seeded": [{"net": n, "ref": r["ref"], "pin": r["pin"], "kind": r["kind"],
                                                     **({"fallback": True} if r.get("fallback") else {})}
                                                    for n, rows in seeds.items() for r in rows],
                           "held_for_other_nets": len(other_res) + len(sidecar),
                           "seed_notes": seed_notes}

    def width_key(n):
        from . import steps as S

        return (float(S._class_for_net(cfg.get("rules_resolved") or {}, n).get("width", 0.15)), n)

    # Previously-whole nets (1 island before the rip) are restored first, before split targets.
    def net_order_key(n):
        return (0 if before[n] <= 1 else 1, width_key(n))

    order = sorted(nets, key=net_order_key)
    best = None
    failed_first: list[str] = []
    rcfg_local = cfg.get("reroute") or {}
    stack_n = int(rcfg_local.get("via_stack", 3) if via_stack is None else via_stack)
    requested = list(rep.get("nets_requested") or nets)
    stack_report = {"candidates": [], "tried": [], "kept": [], "reason": "via_stack_disabled" if not stack_n else None}
    added0 = {n: {"tracks": [], "vias": [], "islands_after": after_rip[n], "seeded": bool(seeds.get(n))}
              for n in nets}
    if stack_n and any(added0[n]["islands_after"] > 1 for n in requested):
        parent = R.current_budget()
        share = float(rcfg_local.get("via_stack_share", 0.4))
        if parent is not None and share > 0:
            left_s = max(0.1, getattr(parent, "seconds", 60.0) * share)
            left_e = max(1, int(parent.max_expand * share))
            per = getattr(parent, "per_search", None)
            with R.budget_scope(left_s, left_e, per) as child:
                b_s, added_s, stack_report, objs = _via_stack_replan(
                    cfg, ripped, ripped, added0, before, nets, box, scope, objs, stack_n,
                    lambda n: is_protected_net(cfg, board, n), requested=requested)
            # The nested scope does not charge the parent. Credit its expansions and keep the
            # remaining share of max_expand for the main replan; the parent deadline already
            # includes the wall clock spent here.
            parent.expanded += getattr(child, "expanded", 0)
            parent.max_expand = max(parent.expanded + 1, int(parent.max_expand * (1.0 - share)))
            if stack_report.get("reason") == "kept":
                ripped, added0 = b_s, added_s
                after_rip = {n: added0[n]["islands_after"] if n in added0 else after_rip[n] for n in nets}
                best = {"score": _score(before, added0, nets), "board": ripped, "added": added0,
                        "pruned": [], "seed_events": [], "round": 0, "split": [n for n in nets
                                                                               if added0[n]["islands_after"] > 1]}
        else:
            b_s, added_s, stack_report, objs = _via_stack_replan(
                cfg, ripped, ripped, added0, before, nets, box, scope, objs, stack_n,
                lambda n: is_protected_net(cfg, board, n), requested=requested)
            if stack_report.get("reason") == "kept":
                ripped, added0 = b_s, added_s
                best = {"score": _score(before, added0, nets), "board": ripped, "added": added0,
                        "pruned": [], "seed_events": [], "round": 0, "split": [n for n in nets
                                                                               if added0[n]["islands_after"] > 1]}
    for rnd in range(max(1, rounds)):
        if rnd and R.out_of_budget():
            break
        whole_fail = [n for n in failed_first if before[n] <= 1]
        other_fail = [n for n in failed_first if n not in whole_fail]
        seq = whole_fail + other_fail + [n for n in order if n not in failed_first]
        b = ripped
        added: dict[str, dict] = {}
        pruned: list[dict] = []
        seed_events: list[dict] = []
        for i, net in enumerate(seq):
            pending = [r for n in seq[i + 1:] for r in seeds.get(n, [])]
            pt, pv = _fresh(pending)
            fresh_t, fresh_v = blockers_t + pt, blockers_v + pv
            st, sv = _fresh(seeds.get(net, []))
            target = 1
            res = None
            for use_seed in ((True, False) if (st or sv) else (False,)):
                b_try = R.edited(b, add_tracks=st, add_vias=sv) if use_seed else b
                r_ = R.connect(cfg, b_try, net, window=scope(net), fresh_tracks=fresh_t, fresh_vias=fresh_v,
                               target=target, max_paths=8)
                r_["seeded"] = use_seed
                if res is None or r_["islands_after"] < res["islands_after"]:
                    res = r_
                if r_["ok"]:
                    break
            tracks, vias = list(res["tracks"]), list(res["vias"])
            restored = False
            if before[net] <= 1:
                b_try = R.edited(b, add_tracks=tracks, add_vias=vias)
                n_try = R.islands_in(cfg, b_try, net, scope(net))
                if n_try > 1:
                    b_orig, ot, ov = _insert_original(b, objs, net)
                    n_orig = R.islands_in(cfg, b_orig, net, scope(net))
                    if n_orig <= 1:
                        tracks, vias, res = ot, ov, {**res, "ok": True, "islands_after": n_orig, "seeded": False}
                        restored = True
            if res["seeded"] and not restored:
                # Keep only unused seeds of a *connected* net. Never prune a seed while the net is still split.
                keep_t, keep_v = list(st), list(sv)
                b_full = R.edited(b, add_tracks=keep_t + tracks, add_vias=keep_v + vias)
                n_full = R.islands_in(cfg, b_full, net, scope(net))
                for row in seeds.get(net, []):
                    rt, rv = _seed_copper(row)
                    trial_t = [t for t in keep_t if t not in rt]
                    trial_v = [v for v in keep_v if v not in rv]
                    n_without = R.islands_in(cfg, R.edited(b, add_tracks=trial_t + tracks, add_vias=trial_v + vias),
                                             net, scope(net))
                    info = {"ref": row["ref"], "pin": row["pin"], "net": net, "round": rnd + 1,
                            "islands_with": n_full, "islands_without": n_without,
                            "kind": row.get("kind"), "fallback": bool(row.get("fallback"))}
                    if row.get("blocking"):
                        info["blocking"] = row["blocking"]
                    if n_full > 1:
                        info["reason"] = "kept_net_still_split"
                    elif n_without <= n_full:
                        info["reason"] = "unused_after_connected_route"
                        keep_t, keep_v = trial_t, trial_v
                        pruned.append(info)
                    else:
                        info["reason"] = "kept_needed_for_connection"
                    seed_events.append(info)
                tracks, vias = keep_t + tracks, keep_v + vias
            # Drop any new via that landed on a foreign pad / EPAD.
            vias, dropped_pad = _drop_vias_on_pads(board, net, vias)
            if dropped_pad:
                seed_notes.extend({"net": net, "reason": "via_on_foreign_pad", **d} for d in dropped_pad)
            b = R.edited(b, add_tracks=tracks, add_vias=vias)
            added[net] = {"tracks": tracks, "vias": vias, "islands_after": R.islands_in(cfg, b, net, scope(net)),
                          "seeded": res["seeded"] or bool(seeds.get(net))}
        split = [n for n in seq if added[n]["islands_after"] > 1]
        score = _score(before, added, seq)
        if best is None or score < best["score"]:
            best = {"score": score, "board": b, "added": added, "pruned": pruned, "seed_events": seed_events, "round": rnd + 1, "split": split}
        if not split:
            break
        # Failed previously-whole nets stay at the front of the next round.
        failed_first = [n for n in split if before[n] <= 1] + [n for n in split if before[n] > 1]
    b, added = best["board"], best["added"]
    b, added, cannot_fit = _clamp_whole_nets(cfg, ripped, b, added, before, nets, objs, scope)
    rep["cannot_fit"] = cannot_fit
    if stack_n and any(added[n]["islands_after"] > 1 for n in requested) and not R.out_of_budget():
        b, added, end_rep, objs = _via_stack_replan(
            cfg, ripped, b, added, before, nets, box, scope, objs, stack_n,
            lambda n: is_protected_net(cfg, board, n), requested=requested)
        # Merge end-of-replan attempts into the first-pass report.
        if end_rep.get("candidates") and not stack_report.get("candidates"):
            stack_report["candidates"] = end_rep["candidates"]
        stack_report["tried"] = list(stack_report.get("tried") or []) + list(end_rep.get("tried") or [])
        stack_report["kept"] = list(stack_report.get("kept") or []) + list(end_rep.get("kept") or [])
        if end_rep.get("reason") == "kept":
            stack_report["reason"] = "kept"
        elif not stack_report.get("reason") or stack_report["reason"] in (None, "no_improvement", "no_candidates"):
            stack_report["reason"] = end_rep.get("reason") or stack_report.get("reason")
        b, added, cannot_fit = _clamp_whole_nets(cfg, ripped, b, added, before, nets, objs, scope)
        rep["cannot_fit"] = cannot_fit
    # Every new via / track is checked against the FINAL copper set (restored whole nets, legacy copper on
    # plane layers, the other replanned nets); offenders are re-routed on that final board.
    b, added, _left, repaired = _repair_conflicts(cfg, b, added, before, nets, scope, objs)
    rep["conflicts_repaired"] = repaired
    if repaired:
        rep["cannot_fit"] = sorted(set(rep.get("cannot_fit") or [])
                                   | {n for n in nets if before[n] > 1 and added[n]["islands_after"] > 1})
    plan = {"moves": [], "drop": [R.describe_obj(o) for o in objs],
            "add_tracks": [t for row in added.values() for t in row["tracks"]],
            "add_vias": [v for row in added.values() for v in row["vias"]]}
    rep["via_stack"] = stack_report

    # Still split: in-band part moves from why-blocked, inside the same transaction.
    owner_q: list[str] = []
    move_log: list[dict] = []
    if moves:
        for net in [n for n in nets if added[n]["islands_after"] > 1][:2]:
            if R.out_of_budget():
                break
            try:
                drep = B.diagnose(cfg, net, board=b)
            except Exception as e:   # diagnosis is advisory here
                rep.setdefault("diagnose_errors", []).append(f"{net}: {e}")
                continue
            cand = next((c for c in drep.get("candidates", []) if c.get("autonomy") == "in_band"
                         and c["action"] in ("move_part", "move_parts", "move_reroute")), None)
            top = (drep.get("candidates") or [None])[0]
            rep.setdefault("still_split", []).append({
                "net": net, "status": drep.get("status"), "causes": drep.get("by_category"),
                "best": B._cand_text(top) if top else None, "best_autonomy": top.get("autonomy") if top else None,
                "in_band_move": bool(cand)})
            if cand is None:
                owner_q += [c["owner_question"] for c in drep.get("candidates", []) if c.get("owner_question")][:1]
                continue
            mv = cand.get("moves") or [{k: cand[k] for k in ("ref", "class", "from", "to", "vector_mm", "distance_mm")}]
            cp = cand.get("plan") or {"moves": mv, "drop": [], "add_tracks": [], "add_vias": []}
            drops_new, b2_drop = [], []
            for d in cp.get("drop") or []:
                obj = _find_obj(b, d)
                if obj is not None:
                    b2_drop.append(obj)
                drops_new.append(d)
            b2 = R.edited(b, drop=b2_drop, add_tracks=cp.get("add_tracks") or [], add_vias=cp.get("add_vias") or [],
                          moves=[(m["ref"], *m["to"]) for m in mv])
            if cand["action"] in ("move_part", "move_parts"):
                r_ = R.connect(cfg, b2, net, window=scope(net), max_paths=8)
                b2 = R.edited(b2, add_tracks=r_["tracks"], add_vias=r_["vias"])
                extra_t, extra_v = r_["tracks"], r_["vias"]
            else:
                extra_t, extra_v = [], []
            n_after = R.islands_in(cfg, b2, net, scope(net))
            if n_after >= added[net]["islands_after"]:
                continue
            b = b2
            plan["moves"] += [{"ref": m["ref"], "to": m["to"]} for m in mv]
            for d in drops_new:
                if not _drop_added(plan, d):
                    plan["drop"].append(d)
            plan["add_tracks"] += list(cp.get("add_tracks") or []) + extra_t
            plan["add_vias"] += list(cp.get("add_vias") or []) + extra_v
            added[net]["islands_after"] = n_after
            move_log.append({"net": net, "candidate": cand, "moves": mv})
    # The change list is the exact board -> final-board difference (every stage, every via-stack pass).
    plan = plan_from_boards(board, b, plan["moves"])
    plan, stale = reconcile_plan(index, plan)
    # Nets the plan touches beyond the requested ones (via-stack moves) may not get worse either.
    touched = {d["net"] for d in plan["drop"]} | {t["net"] for t in plan["add_tracks"]} | {
        v["net"] for v in plan["add_vias"]}
    rep["foreign_regressions"] = []
    for n in sorted(touched - set(nets)):
        if not n:
            continue
        n0, n1 = R.islands_in(cfg, board, n, None), R.islands_in(cfg, b, n, None)
        if n1 > n0:
            rep["foreign_regressions"].append({"net": n, "islands_before": n0, "islands_after": n1})
    rep["stale_refs_removed"] = [{k: d.get(k) for k in ("kind", "net", "at", "from", "to", "layer") if d.get(k)}
                                 for d in stale]
    rep["plan_errors"] = validate_refs(board, index, plan)
    per_net = []
    for n in nets:
        per_net.append({"net": n, "scope": "region window" if scope(n) else "board",
                        "islands_before": before[n], "islands_after_rip": after_rip[n],
                        "islands_after": R.islands_in(cfg, b, n, scope(n)),
                        "seeded": added[n]["seeded"],
                        "layer_mm": R.layer_lengths([t for t in plan["add_tracks"] if t["net"] == n]),
                        "tracks": sum(1 for t in plan["add_tracks"] if t["net"] == n),
                        "vias": sum(1 for v in plan["add_vias"] if v["net"] == n),
                        "length_mm": R.copper_length([t for t in plan["add_tracks"] if t["net"] == n])})
    rep["per_net"] = per_net
    rep["round"] = best["round"]
    rep["seeds_pruned"] = best["pruned"]
    rep["seed_events"] = best.get("seed_events") or []
    rep["moves"] = move_log
    rep["owner_questions"] = owner_q
    rep["plan"] = plan
    rep["escape_before"] = {ref: sorted(res["unescaped"]) for ref, res in plans.items()}
    rep["regressions"] = [p["net"] for p in per_net if p["islands_after"] > p["islands_before"]] + [
        r["net"] for r in rep.get("foreign_regressions") or []]
    rep["improved"] = [p["net"] for p in per_net if p["islands_after"] < p["islands_before"]]
    rep["copper_conflicts"] = copper_conflicts(cfg, b, plan["add_tracks"], plan["add_vias"])
    rep["status"] = ("stale_refs" if rep["plan_errors"] else "conflict" if rep["copper_conflicts"] else
                     "regression" if rep["regressions"] else "connected" if all(p["islands_after"] <= 1 for p in per_net)
                     else "improved" if rep["improved"] else "unchanged")
    # Copper was ripped but the final board equals the original: the replan failed (no path, budget hit, nothing
    # fit) and every net was put back as it was. That is a failure, never "connected" / "nothing to change".
    ripped_n = rep["ripped"]["tracks"] + rep["ripped"]["vias"]
    noop = not (plan["drop"] or plan["add_tracks"] or plan["add_vias"] or plan["moves"])
    rep["restored_original"] = bool(ripped_n and noop and rep["status"] in ("connected", "improved", "unchanged"))
    if rep["restored_original"]:
        rep["status"] = "restored"
    return rep


def _find_obj(board, d):
    for o in (board.segments if d["kind"] == "track" else board.vias):
        if R.describe_obj(o)["net"] != d["net"]:
            continue
        if d["kind"] == "track":
            if o.layer == d["layer"] and ((math.dist((o.x0, o.y0), d["from"]) < TOL and math.dist((o.x1, o.y1), d["to"]) < TOL)
                                          or (math.dist((o.x0, o.y0), d["to"]) < TOL and math.dist((o.x1, o.y1), d["from"]) < TOL)):
                return o
        elif math.dist((o.x, o.y), d["at"]) < TOL:
            return o
    return None


def _drop_added(plan: dict, d: dict) -> bool:
    """A drop that hits copper this plan adds: remove it from the add lists instead of deleting board copper."""
    if d["kind"] == "track":
        for t in plan["add_tracks"]:
            if t["net"] == d["net"] and t["layer"] == d["layer"] and {(round(t["x0"], 3), round(t["y0"], 3)),
                                                                       (round(t["x1"], 3), round(t["y1"], 3))} == {
                    (round(d["from"][0], 3), round(d["from"][1], 3)), (round(d["to"][0], 3), round(d["to"][1], 3))}:
                plan["add_tracks"].remove(t)
                return True
        return False
    for v in plan["add_vias"]:
        if v["net"] == d["net"] and math.dist((v["x"], v["y"]), d["at"]) < TOL:
            plan["add_vias"].remove(v)
            return True
    return False


def gate_for(cfg: dict, rep: dict):
    """Gate run on the (refilled) candidate board: no replanned net may end with more islands than planned (or
    than before), and the escape-plan of every planned part may not lose an escape."""
    from . import escapeplan as E

    limits = {p["net"]: min(p["islands_after"], p["islands_before"]) for p in rep["per_net"]}
    box = rep["region"]["box"]
    win = (box[0] - 3.0, box[1] - 3.0, box[2] + 3.0, box[3] + 3.0)
    scopes = {p["net"]: (win if p["scope"] != "board" else None) for p in rep["per_net"]}
    esc_before = rep.get("escape_before") or {}

    def gate(candidate: Path) -> list[str]:
        cb = L.load(Path(candidate))
        fails = []
        for net, lim in limits.items():
            n = R.islands_in(cfg, cb, net, scopes[net])
            if n > lim:
                fails.append(f"{net}: {n} islands on the candidate (plan allows {lim})")
        for ref, was in esc_before.items():
            try:
                res = E.Plan(cfg, cb, ref).solve()
            except ValueError as e:
                fails.append(f"escape-plan {ref}: {e}")
                continue
            new = sorted(set(res["unescaped"]) - set(was))
            if new:
                fails.append(f"escape-plan {ref}: pins {', '.join(new)} lost their escape")
        return fails

    return gate


def commit(cfg: dict, rep: dict, *, dry_run: bool = False, native: bool = True) -> dict:
    """Write the plan as ONE transaction (or validate it with dry_run). D-entries for applied moves."""
    from . import blocked as B

    if rep.get("regressions"):
        return {"ok": False, "applied": False, "error": "plan regresses " + ", ".join(rep["regressions"])
                + "; nothing written"}
    if rep.get("status") == "restored":
        return {"ok": False, "applied": False, "status": "restored",
                "error": "the replan could not route the ripped nets; their original copper was restored and the "
                         "board is unchanged; nothing written"}
    if rep.get("status") in ("timeout", "no_path"):
        return {"ok": False, "applied": False, "status": rep["status"],
                "error": (rep.get("timeout") or "no path for " + ", ".join(
                    p["net"] for p in rep["per_net"] if p["islands_after"] > 1)) + "; nothing written"}
    if not rep["plan"]["drop"] and not rep["plan"]["add_tracks"] and not rep["plan"]["moves"]:
        return {"ok": True, "applied": False, "note": "nothing to change"}
    res = apply_plan(cfg, rep["plan"], dry_run=dry_run, native=native, gate=gate_for(cfg, rep))
    if res.get("applied") and rep.get("moves"):
        band = B.band_of(cfg)
        root = Path(cfg.get("root") or Path(cfg["board"]).parent)
        when = date.today().isoformat()
        res["decisions"] = []
        if band.get("require_decision_log", True):
            for m in rep["moves"]:
                did, log = B.append_decision(root, lambda d, m=m: B.decision_entry(
                    d, m["net"], m["candidate"], band, {"candidates": [], "by_category": {}}, when,
                    native=native, tool="ohmai layout reroute-region"))
                res["decisions"].append({"id": did, "log": str(log)})
    return res


def format_text(rep: dict, res: dict | None = None) -> str:
    r = rep["region"]
    lines = [f"reroute-region {r['spec']} ({r['how']}), box {tuple(r['box'])}: nets {', '.join(rep['nets'])}",
             f"  ripped {rep['ripped']['tracks']} track(s), {rep['ripped']['vias']} via(s)"
             + (f"; kept {len(rep['ripped']['kept'])} (arc / non-through / protected)" if rep["ripped"]["kept"] else "")]
    for w in rep.get("protected_warnings") or []:
        lines.append(f"  warning: {w['text']}")
    rs = rep.get("reservations") or {}
    if rs.get("parts"):
        fb = sum(1 for r in rs.get("seeded") or [] if r.get("fallback"))
        lines.append(f"  escape-plan seeds from {', '.join(rs['parts'])}: {len(rs['seeded'])} for the replanned nets"
                     + (f" ({fb} fallback)" if fb else "")
                     + f", {rs['held_for_other_nets']} held for other nets")
        def _ev(e):
            if isinstance(e, str):
                return e
            bit = f"{e.get('ref')}.{e.get('pin')} {e.get('net')} {e.get('reason', '')}"
            if e.get("round") is not None:
                bit += f" (round {e['round']}"
                if e.get("islands_with") is not None:
                    bit += f", islands {e['islands_with']}->{e['islands_without']}"
                if e.get("blocking"):
                    ids = []
                    for b in e["blocking"]:
                        ids.append(b.get("name") or b.get("kind") or (f"{b.get('ref')}.{b.get('pad')}" if isinstance(b, dict) else str(b)))
                    if ids:
                        bit += ", blocking " + ",".join(str(i) for i in ids)
                bit += ")"
            return bit
        pruned = rep.get("seeds_pruned") or []
        events = [e for e in (rep.get("seed_events") or []) if isinstance(e, dict) and e.get("reason", "").startswith("kept_")]
        lines.append("  seeds pruned: " + (", ".join(_ev(e) for e in pruned) if pruned else "none"))
        if events:
            lines.append("  seeds kept: " + ", ".join(_ev(e) for e in events))
        for n in rs.get("seed_notes") or []:
            if isinstance(n, dict) and n.get("reason"):
                lines.append(f"  seed note: {n.get('ref')}.{n.get('pin')} {n.get('net')} {n['reason']}")
    vs = rep.get("via_stack")
    if isinstance(vs, dict):
        n_c = len(vs.get("candidates") or [])
        n_t = len(vs.get("tried") or [])
        kept = vs.get("kept") or []
        if kept:
            mv = "; ".join(", ".join(f"{v['net']}@{v['at']}" for v in k.get("moved_vias") or []) for k in kept)
            lines.append(f"  via-stack: {n_c} candidate(s), {n_t} tried, kept {mv}")
        else:
            lines.append(f"  via-stack: {n_c} candidate(s), {n_t} tried, none kept"
                         + (f" ({vs.get('reason')})" if vs.get("reason") else ""))
        if vs.get("candidates") and not kept:
            sites = ", ".join(f"{c['net']}@{c['at']}" for c in vs["candidates"][:8])
            lines.append(f"  via-stack sites: {sites}")
    elif isinstance(vs, list):
        for n in vs:
            if isinstance(n, dict) and n.get("moved_vias"):
                mv = ", ".join(f"{v['net']}@{v['at']}" for v in n["moved_vias"])
                lines.append(f"  via-stack: moved {mv}")
    lines.append(f"  islands per net (before -> after rip -> after replan), best of round {rep.get('round')}:")
    for p in rep["per_net"]:
        per_layer = ", ".join(f"{k} {v}" for k, v in (p.get("layer_mm") or {}).items())
        lines.append(f"    {p['net']}: {p['islands_before']} -> {p['islands_after_rip']} -> {p['islands_after']}"
                     f"  ({p['tracks']} track(s), {p['vias']} via(s), {p['length_mm']} mm"
                     + (f" [{per_layer}]" if per_layer else "") + f"; {p['scope']})")
    if rep.get("layer_mm"):
        lines.append("  new copper per layer (mm): " + ", ".join(f"{k} {v}" for k, v in rep["layer_mm"].items()))
    bud = rep.get("budget")
    if bud:
        lines.append(f"  budget: {bud['used_s']} / {bud['seconds']} s, {bud['expanded']} A* expansions"
                     + (f" - HIT ({bud['hit']})" if bud.get("hit") else ""))
    if rep.get("timeout"):
        lines.append(f"  timeout: {rep['timeout']}")
    for m in rep.get("moves") or []:
        mv = ", ".join(f"{x['ref']} ({x['vector_mm'][0]:+.2f}, {x['vector_mm'][1]:+.2f}) mm" for x in m["moves"])
        lines.append(f"  in-band move for {m['net']}: {mv} (D-entry on apply)")
    for sp in rep.get("still_split") or []:
        lines.append(f"  still split {sp['net']}: why-blocked best = "
                     + (f"[{sp['best_autonomy']}] {sp['best']}" if sp["best"] else "no small unblock")
                     + ("" if sp["in_band_move"] else "; no in-band part move"))
    for q in rep.get("owner_questions") or []:
        lines.append(f"  owner question: {q}")
    if rep.get("cannot_fit"):
        lines.append("  cannot fit with previously-whole nets intact: " + ", ".join(rep["cannot_fit"]))
    if rep.get("conflicts_repaired"):
        lines.append("  re-routed on the final copper set (clearance): " + ", ".join(rep["conflicts_repaired"]))
    for c in (rep.get("copper_conflicts") or [])[:8]:
        lines.append(f"  copper conflict: new {c['kind']} {c['net']} at {c['at']} vs {c['other_kind']} "
                     f"{c['other_net'] or '<no net>'}" + (f" on {c['other_layer']}" if c.get("other_layer") else "")
                     + (f" ({c['other_pad']})" if c.get("other_pad") else "")
                     + f": {c['gap_mm']} mm < {c['clearance_mm']} mm ({c['why']})")
    if rep.get("stale_refs_removed"):
        lines.append(f"  dropped {len(rep['stale_refs_removed'])} stale ref(s) to copper that never reached the board")
    for e in rep.get("plan_errors") or []:
        lines.append(f"  plan error: {e}")
    if rep.get("status") == "restored":
        lines.append("  FAILED: the replan could not route the ripped nets; the original copper was restored "
                     "(the board is unchanged, nothing to apply)")
    lines.append(f"  status: {rep['status']}")
    if res is not None:
        if res.get("operations"):
            lines.append("  change list: " + ", ".join(f"{k} x{v}" for k, v in res["operations"].items()))
        if res.get("change_list"):
            lines.append(f"  change list file: {res['change_list']}")
        gate = res.get("gate") or (res.get("apply_changes") or {}).get("gate")
        if gate:
            lines.append(f"  gate: {'pass' if gate.get('ok') else 'FAIL: ' + '; '.join(gate.get('failures') or [])}")
        if res.get("applied"):
            lines.append("  applied as one transaction" + (" (native refill/DRC pass)" if res.get("native", True)
                                                          and not res.get("warning") else ""))
        elif res.get("dry_run") and res.get("ok"):
            lines.append("  [dry run] validated, nothing written")
        elif not res.get("ok"):
            lines.append(f"  not applied: {res.get('error')}")
        for d in res.get("decisions") or []:
            lines.append(f"  decision {d['id']} logged in {Path(d['log']).name}")
    return "\n".join(lines)
