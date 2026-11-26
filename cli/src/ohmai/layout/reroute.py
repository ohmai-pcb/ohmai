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
        ops.append({"id": f"{tag}-move-{k}-{m['ref']}", "op": "footprint.move", "ref": m["ref"],
                    "expect": {"at": [fp.x, fp.y], "rotation": float(fp.rot)}, "to": [float(v) for v in m["to"]]})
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
    for m in plan.get("moves") or []:
        L.stage_move(dst, dst, m["ref"], float(m["to"][0]), float(m["to"][1]))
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


def rip_set(board, index, nets: list[str], box, *, rip_fanout: bool, stub_max: float, region_refs: list[str]):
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
                if not p.net:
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
                   moves: bool = True, rounds: int | None = None, time_budget: float | None = None) -> dict:
    """Plan a regional rip-up (nothing is written; see `commit`) inside a wall-clock + A* expansion budget
    (`reroute.time_budget` s, `reroute.max_expand` total, `reroute.search_expand` per search). A spent budget
    gives status `timeout`; nets that stay split without hitting it give `no_path`. Neither is ever committed."""
    rcfg = cfg.get("reroute") or {}
    seconds = float(time_budget if time_budget is not None else rcfg.get("time_budget", 60.0))
    with R.budget_scope(seconds, int(rcfg.get("max_expand", 20_000_000)),
                        int(rcfg.get("search_expand", 400_000))) as bud:
        rep = _reroute_region(cfg, region, nets, margin=margin, rip_fanout=rip_fanout, moves=moves, rounds=rounds)
        rep["budget"] = R.budget_report(bud)
    split = [p["net"] for p in rep["per_net"] if p["islands_after"] > 1]
    if bud.reason and (split or rep["status"] in ("unchanged", "regression")):
        rep["status"] = "timeout"
        rep["timeout"] = (f"{bud.reason}: {rep['budget']['used_s']} s / {rep['budget']['expanded']} A* expansions "
                          f"used; still split: {', '.join(split) or 'none'}; nothing is written")
    elif rep["status"] == "unchanged" and split:
        rep["status"] = "no_path"
    tracks = rep["plan"]["add_tracks"]
    rep["layer_mm"] = R.layer_lengths(tracks)
    return rep


def _reroute_region(cfg: dict, region: str, nets: list[str], *, margin: float | None = None, rip_fanout: bool = False,
                    moves: bool = True, rounds: int | None = None) -> dict:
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
    objs, nets, skipped = rip_set(board, index, nets, box, rip_fanout=rip_fanout, stub_max=stub_max,
                                  region_refs=region_refs)
    rep["nets"] = nets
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
    band = B.band_of(cfg)
    ep_refs = set((cfg.get("escape_plan") or {}).get("refs") or [])
    ics = [r for r in region_refs if r in ep_refs
           or (B.part_class(r, band) == "ic" and len(board.footprints[r].pads) >= 8)]
    seeds: dict[str, list[dict]] = {}
    other_res: list[dict] = []
    plans = {}
    for ref in ics:
        try:
            res = E.Plan(cfg, ripped, ref).solve()
        except ValueError:
            continue
        plans[ref] = res
        for row in res["pins"]:
            if row["kind"] not in ("via", "stub"):
                continue
            row = {**row, "ref": ref}
            (seeds.setdefault(row["net"], []) if row["net"] in nets else other_res).append(row)
    sidecar = [r for r in E.active_reservations(cfg, ripped) if r.get("net") not in nets
               and not any(o["ref"] == r.get("ref") and str(o["pin"]) == str(r.get("pin")) for o in other_res)]
    blockers_t, blockers_v = _fresh(other_res + sidecar)
    rep["reservations"] = {"parts": ics, "seeded": [{"net": n, "ref": r["ref"], "pin": r["pin"], "kind": r["kind"]}
                                                    for n, rows in seeds.items() for r in rows],
                           "held_for_other_nets": len(other_res) + len(sidecar)}

    def width_key(n):
        from . import steps as S

        return (float(S._class_for_net(cfg.get("rules_resolved") or {}, n).get("width", 0.15)), n)

    order = sorted(nets, key=width_key)
    best = None
    failed_first: list[str] = []
    for rnd in range(max(1, rounds)):
        if rnd and R.out_of_budget():
            break
        seq = failed_first + [n for n in order if n not in failed_first]
        b = ripped
        added: dict[str, dict] = {}
        pruned: list[str] = []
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
            if res["seeded"]:
                # Keep only the seed pieces the route uses.
                keep_t, keep_v = list(st), list(sv)
                b_full = R.edited(b, add_tracks=keep_t + tracks, add_vias=keep_v + vias)
                n_full = R.islands_in(cfg, b_full, net, scope(net))
                for row in seeds.get(net, []):
                    rt, rv = _seed_copper(row)
                    trial_t = [t for t in keep_t if t not in rt]
                    trial_v = [v for v in keep_v if v not in rv]
                    if R.islands_in(cfg, R.edited(b, add_tracks=trial_t + tracks, add_vias=trial_v + vias), net,
                                    scope(net)) <= n_full:
                        keep_t, keep_v = trial_t, trial_v
                        pruned.append(f"{row['ref']}.{row['pin']}")
                tracks, vias = keep_t + tracks, keep_v + vias
            b = R.edited(b, add_tracks=tracks, add_vias=vias)
            added[net] = {"tracks": tracks, "vias": vias, "islands_after": R.islands_in(cfg, b, net, scope(net)),
                          "seeded": res["seeded"]}
        split = [n for n in seq if added[n]["islands_after"] > 1]
        score = (sum(added[n]["islands_after"] for n in seq), sum(len(a["tracks"]) for a in added.values()))
        if best is None or score < best["score"]:
            best = {"score": score, "board": b, "added": added, "pruned": pruned, "round": rnd + 1, "split": split}
        if not split:
            break
        failed_first = split
    b, added = best["board"], best["added"]
    plan = {"moves": [], "drop": [R.describe_obj(o) for o in objs],
            "add_tracks": [t for n in nets for t in added[n]["tracks"]],
            "add_vias": [v for n in nets for v in added[n]["vias"]]}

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
    rep["moves"] = move_log
    rep["owner_questions"] = owner_q
    rep["plan"] = plan
    rep["escape_before"] = {ref: sorted(res["unescaped"]) for ref, res in plans.items()}
    rep["regressions"] = [p["net"] for p in per_net if p["islands_after"] > p["islands_before"]]
    rep["improved"] = [p["net"] for p in per_net if p["islands_after"] < p["islands_before"]]
    rep["status"] = ("regression" if rep["regressions"] else "connected" if all(p["islands_after"] <= 1 for p in per_net)
                     else "improved" if rep["improved"] else "unchanged")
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
             + (f"; kept {len(rep['ripped']['kept'])} (arc / non-through)" if rep["ripped"]["kept"] else "")]
    rs = rep.get("reservations") or {}
    if rs.get("parts"):
        lines.append(f"  escape-plan seeds from {', '.join(rs['parts'])}: {len(rs['seeded'])} for the replanned nets, "
                     f"{rs['held_for_other_nets']} held for other nets; pruned unused: "
                     f"{', '.join(rep.get('seeds_pruned') or []) or 'none'}")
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
