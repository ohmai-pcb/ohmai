# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Project layout config: `hardware/layout.yaml` (or the file named by ohmai.yaml `layout.config`).

Everything project-specific for the layout steps lives in that file: plane nets and layers, inner signal layer,
escape / stitching / fanout settings, DSN edits for the autorouter, pour limits, hand-route rules and manual
geometry, escape-room rules. Board rules (net class clearances and widths, via size, hole and edge clearances)
come from the board's .kicad_pro; the file may override them. Unknown keys are errors (typos would silently do
nothing otherwise). Coordinates are KiCad board mm.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import yaml

OPEN = object()   # marker: a mapping whose keys are free (net names, refs, class names, manual entry names)

DEFAULTS: dict = {
    "board": None,                 # .kicad_pcb, default ohmai.yaml hardware.pcb
    "build": None,                 # argv that regenerates the unrouted board ("{python}" = KiCad Python)
    "work_dir": "out/layout",
    "base": "hardware/layout/routes-base.json",     # frozen autorouter copper (handroute freeze)
    "routes": "hardware/layout/handroute.json",     # rips + hand routes (handroute route / manual)
    "grid": {"res": 0.05, "diagnose_res": 0.025},   # diagnose_res: why-blocked / rehome / reroute-region raster
    "copper": None,                # copper layer names, default all of the board's
    "signal_layers": ["F.Cu", "B.Cu"],
    "inner_signal_layer": None,    # an inner (pour) layer that may carry signals
    "planes": OPEN,                # net -> plane layer
    "via": {"d": None, "h": None},
    "classes": OPEN,               # {class: {clearance, width}} over the .kicad_pro classes
    "rules": {"margin": 0.03, "via_hole_cu": None, "pth_hole_trk": None, "hole_hole": None, "edge": None},
    "fanout": {"clearance": None, "hole_trk": None, "hole_hole": None, "edge": None, "pad_gap": 0.12,
               "track_w": 0.25, "bridge_reach": 2.6, "steps": [0.30, 0.45, 0.65, 0.9, 1.2], "angles": 24,
               "nets": None, "exclude_near": [], "exclude_pads": [],
               "channel": None, "escape": [], "stitch": None},
    "autoroute": {"lock": "toolchain.lock.yaml", "passes": 30, "timeout": "00:10:00", "via_costs": 50,
                  "opt_passes": 2, "threads": None, "netns": True, "inner_nets": None,
                  "dsn": {"drop_pins": [], "keepouts": [], "grow_cutouts": 0.25, "plane_keepout_margin": 0.025,
                          "plane_via_keepout": 0.5, "class_split": None, "widen_padstacks": [],
                          "inner_class": {"name": "InnerOk", "width": 0.15, "clearance": 0.1}}},
    "pour": None,                  # {net, layer, zone_clearance, edge, attach, min_neck, local_neck, local}
    "handroute": {"via_cost": 1.6, "plane_window": 4.0, "search_margin": 8.0, "neck_w": 0.15,
                  "neck_classes": ["Default"], "residual_neck": True, "alt_widths": OPEN, "no_inner": [], "no_rip": [], "rip_cap": 4,
                  "rip_pen": 0.4, "inner": {"cost": 3.0, "max_run": 2.5, "wide_w": 1.4, "narrow_pen": 0.3},
                  # Layer weights / project layer rules (docs/LAYOUT.md "Routing layers"): inner signal layers cost
                  # inner.cost (3: outer layers first); layer_cost {layer: mult} overrides it; layer_rules
                  # [{name, layers, box | ref, margin, nets, forbid | cost}]. pour_area_cost: foreign nets inside
                  # another net's inner-layer pour area (hull of its fill) pay this multiplier ("forbid" blocks,
                  # 0 off); skipped on layers a layer_rule names.
                  "layer_cost": OPEN, "layer_rules": [], "pour_vias": True, "pour_area_cost": 8.0,
                  "diagnose_seconds": 30.0,      # why-blocked wall clock per net (A* confirmations stop after)
                  "budget_seconds": 60.0, "max_searches": 128, "max_total_expand": 2500000,
                  "max_expand": 2500000, "solid_pads": OPEN, "manual": OPEN, "diagnose_nets": 4},
    # Regional rip-up and replan (`ohmai layout reroute-region`, docs/LAYOUT.md "Regional rip-up").
    "reroute": {"margin": 2.0, "rounds": 3, "fanout_stub": 1.5,
                "time_budget": 60.0,           # s wall clock for the whole replan (status: timeout, board untouched)
                "max_expand": 20000000,        # total A* expansions across the replan
                "search_expand": 400000,       # A* expansions per single search
                # --rip-fanout never rips protected nets (only an explicit --ripup, which warns).
                "power_classes": ["POWER", "PWR", "BATT", "HV", "GND", "SW", "SWITCH", "VBUS", "VIN"],
                "power_nets": [],              # extra regexes treated as power / protected
                "protected_nets": [],          # extra regexes that --rip-fanout must never rip
                "protected_names": [           # switching / gate-drive / REGN even when class is Default
                    r"(^|[^A-Za-z])(SW[0-9]*_NODE|HIDRV[0-9]*|LODRV[0-9]*|REGN)([^A-Za-z]|$)"],
                "via_stack": 3,                # max foreign vias moved jointly to free a still-split net (0 = off)
                "via_stack_share": 0.4},       # fraction of the time/expansion budget reserved to run via-stack first
    # Small layout moves the agent may make without asking (docs/LAYOUT.md "Autonomy bands"). 0 = off: every
    # move becomes an owner question. In-band moves are applied with native DRC and logged as D-entries.
    "autonomous_moves": {"passives_mm": 0.0, "ics_mm": 0.0, "require_decision_log": True,
                         "passive_prefixes": ["R", "C", "L", "FB"], "ic_prefixes": ["U", "IC", "Q"],
                         "steps": [0.25, 0.5, 0.75]},
    # Escape planning for fine-pitch ICs (docs/LAYOUT.md "Escape planning"; check `escape-plan`).
    "escape_plan": {
        "refs": [],                    # parts the escape-plan check covers (empty: check skipped)
        "pour_nets": None,             # regex list; default: layout planes + nets with a filled zone
        "skip_nets": [],               # regex list of nets that need no escape (e.g. handled by fanout)
        "keep_nets": [],               # regex list: --unrouted keeps these nets' copper (like locked copper)
        "prefer": "via",               # via | stub: what a pin takes when both are free
        "stub_len": 1.0,               # mm beyond the toe for a stub to open space
        "via_reach": 1.6,              # mm: farthest via site from the toe
        "lateral": 1.0,                # mm: farthest sideways offset of a via site from the pin axis
        "step": 0.1,                   # candidate grid, mm
        "open_reach": 2.5,             # mm from the part courtyard that counts as open space
        "via_in_courtyard": False,     # allow via sites inside other parts' courtyards
        "reservations": "hardware/layout/escape-reservations.json",
        "max_parts": 6,                # passives tried by placement feedback
    },
    "escape_room": None,
    "placement": None,
    "silk": None,                  # reference-designator policy and bounded label nudge (see layout/silk.py)
    "critical_loops": [],
    "keepouts": [],
    "layout_checklist": [],
}
POUR_DEFAULTS = {"net": None, "box": None, "layer": None, "zone_clearance": 0.2, "edge": 0.2, "attach": 0.25, "min_neck": 0.5,
                 "local_neck": 0.8, "local": {"refs": [], "margin": 2.0, "decoupler_prefix": "C", "decoupler_dist": 2.0}}


class ConfigError(ValueError):
    pass


def _merge(default, given, where: str):
    if default is OPEN:
        if given is not None and not isinstance(given, dict):
            raise ConfigError(f"{where}: expected a mapping")
        return dict(given or {})
    if isinstance(default, dict) and default:
        if given is None:
            return {k: _merge(v, None, f"{where}.{k}") for k, v in default.items()}
        if not isinstance(given, dict):
            raise ConfigError(f"{where}: expected a mapping")
        unknown = sorted(set(given) - set(default))
        if unknown:
            raise ConfigError(f"{where}: unknown key(s) {', '.join(unknown)} (known: {', '.join(default)})")
        return {k: _merge(v, given.get(k), f"{where}.{k}") for k, v in default.items()}
    return copy.deepcopy(default) if given is None else given


def config_path(project) -> Path:
    lay = (project.config or {}).get("layout") or {}
    return project.root / (lay.get("config") if isinstance(lay, dict) and lay.get("config") else "hardware/layout.yaml")


def load(project, path: Path | None = None) -> dict:
    """Merged config with absolute paths and the board rules resolved (`rules_resolved`)."""
    path = path or config_path(project)
    given = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else {}
    cfg = _merge(DEFAULTS, given or {}, "layout")
    cfg["_signal_layers_explicit"] = "signal_layers" in (given or {})
    if cfg["pour"] is not None:
        cfg["pour"] = _merge({**POUR_DEFAULTS, "local": POUR_DEFAULTS["local"]}, cfg["pour"], "layout.pour")
    _check_autonomy(cfg["autonomous_moves"])
    _check_escape_plan(cfg["escape_plan"])
    _check_layer_rules(cfg["handroute"])
    _check_budgets(cfg)
    cfg["_file"] = str(path) if path.is_file() else None
    root = project.root
    cfg["root"] = str(root)
    cfg["board"] = str(root / cfg["board"]) if cfg["board"] else str(project.pcb)
    for k in ("work_dir", "base", "routes"):
        cfg[k] = str(root / cfg[k])
    cfg["project_file"] = str(Path(cfg["board"]).with_suffix(".kicad_pro"))
    cfg["rules_resolved"] = resolve_rules(cfg)
    return cfg


MAX_AUTONOMOUS_MM = 2.0


def _check_autonomy(band: dict) -> None:
    for key in ("passives_mm", "ics_mm"):
        v = band[key]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= MAX_AUTONOMOUS_MM:
            raise ConfigError(f"layout.autonomous_moves.{key}: expected a number 0..{MAX_AUTONOMOUS_MM} mm, got {v!r}")
    if not isinstance(band["require_decision_log"], bool):
        raise ConfigError("layout.autonomous_moves.require_decision_log: expected true or false")
    steps = band["steps"]
    if (not isinstance(steps, list) or not steps
            or any(isinstance(s, bool) or not isinstance(s, (int, float)) or not 0 < s <= MAX_AUTONOMOUS_MM for s in steps)):
        raise ConfigError(f"layout.autonomous_moves.steps: expected a list of mm values in (0, {MAX_AUTONOMOUS_MM}]")
    for key in ("passive_prefixes", "ic_prefixes"):
        if not isinstance(band[key], list) or not all(isinstance(p, str) and p for p in band[key]):
            raise ConfigError(f"layout.autonomous_moves.{key}: expected a list of reference prefixes")


def _check_budgets(cfg: dict) -> None:
    hr, rr = cfg["handroute"], cfg["reroute"]
    pac = hr.get("pour_area_cost")
    if not (pac == "forbid" or (not isinstance(pac, bool) and isinstance(pac, (int, float)) and (pac == 0 or pac >= 1.0))):
        raise ConfigError(f"layout.handroute.pour_area_cost: expected 0, a number >= 1.0, or 'forbid', got {pac!r}")
    for where, d, key in (("handroute", hr, "diagnose_seconds"), ("reroute", rr, "time_budget"),
                          ("reroute", rr, "max_expand"), ("reroute", rr, "search_expand")):
        v = d.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
            raise ConfigError(f"layout.{where}.{key}: expected a positive number, got {v!r}")
    vs = rr.get("via_stack", 3)
    if isinstance(vs, bool) or not isinstance(vs, (int, float)) or vs < 0 or vs > 6:
        raise ConfigError(f"layout.reroute.via_stack: expected 0..6, got {vs!r}")
    sh = rr.get("via_stack_share", 0.4)
    if isinstance(sh, bool) or not isinstance(sh, (int, float)) or not 0 <= float(sh) < 1:
        raise ConfigError(f"layout.reroute.via_stack_share: expected 0..1, got {sh!r}")
    for key in ("power_classes", "power_nets", "protected_nets", "protected_names"):
        if not isinstance(rr.get(key, []), list) or not all(isinstance(x, str) for x in rr.get(key, [])):
            raise ConfigError(f"layout.reroute.{key}: expected a list of strings")


def _check_layer_rules(hr: dict) -> None:
    """Validate handroute.layer_cost and handroute.layer_rules (list of mappings). Each rule names layers
    and sets exactly one of forbid: true or cost: N; the area is box, ref (+ margin) or the whole board;
    nets limits it to matching nets."""
    for layer, mult in (hr.get("layer_cost") or {}).items():
        if isinstance(mult, bool) or not isinstance(mult, (int, float)) or not 0 < mult <= 100:
            raise ConfigError(f"layout.handroute.layer_cost.{layer}: expected a number in (0, 100], got {mult!r}")
    rules = hr.get("layer_rules")
    if rules is None:
        hr["layer_rules"] = []
        return
    if not isinstance(rules, list):
        raise ConfigError("layout.handroute.layer_rules: expected a list")
    known = {"name", "layers", "layer", "box", "ref", "margin", "nets", "forbid", "cost"}
    for i, r in enumerate(rules):
        where = f"layout.handroute.layer_rules[{i}]"
        if not isinstance(r, dict):
            raise ConfigError(f"{where}: expected a mapping")
        unknown = sorted(set(r) - known)
        if unknown:
            raise ConfigError(f"{where}: unknown key(s) {', '.join(unknown)} (known: {', '.join(sorted(known))})")
        layers = r.get("layers", [r["layer"]] if isinstance(r.get("layer"), str) else None)
        if not isinstance(layers, list) or not layers or not all(isinstance(x, str) for x in layers):
            raise ConfigError(f"{where}.layers: expected a non-empty list of layer names")
        r.setdefault("layers", layers)
        if r.get("box") is not None and (not isinstance(r["box"], list) or len(r["box"]) != 4
                                         or not all(isinstance(v, (int, float)) for v in r["box"])):
            raise ConfigError(f"{where}.box: expected [x0, y0, x1, y1]")
        if r.get("ref") is not None and not isinstance(r["ref"], str):
            raise ConfigError(f"{where}.ref: expected a reference")
        forbid = r.get("forbid", False)
        if not isinstance(forbid, bool):
            raise ConfigError(f"{where}.forbid: expected true or false")
        if forbid == ("cost" in r):
            raise ConfigError(f"{where}: set exactly one of forbid: true or cost: N")
        if "cost" in r and (isinstance(r["cost"], bool) or not isinstance(r["cost"], (int, float)) or r["cost"] < 1.0):
            raise ConfigError(f"{where}.cost: expected a number >= 1.0")
        nets = r.get("nets")
        if nets is not None and not (isinstance(nets, str) or (isinstance(nets, list) and all(isinstance(x, str) for x in nets))):
            raise ConfigError(f"{where}.nets: expected a regex or a list of regexes")

def _check_escape_plan(ep: dict) -> None:
    if ep["prefer"] not in ("via", "stub"):
        raise ConfigError(f"layout.escape_plan.prefer: expected via or stub, got {ep['prefer']!r}")
    for key in ("stub_len", "via_reach", "lateral", "step", "open_reach"):
        v = ep[key]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 10:
            raise ConfigError(f"layout.escape_plan.{key}: expected a number of mm in (0, 10], got {v!r}")
    if ep["step"] < 0.02:
        raise ConfigError("layout.escape_plan.step: at least 0.02 mm")
    for key in ("refs", "skip_nets", "keep_nets"):
        if not isinstance(ep[key], list) or not all(isinstance(x, str) for x in ep[key]):
            raise ConfigError(f"layout.escape_plan.{key}: expected a list of strings")
    if ep["pour_nets"] is not None and (not isinstance(ep["pour_nets"], list)
                                        or not all(isinstance(x, str) for x in ep["pour_nets"])):
        raise ConfigError("layout.escape_plan.pour_nets: expected a list of regexes")
    if not isinstance(ep["via_in_courtyard"], bool):
        raise ConfigError("layout.escape_plan.via_in_courtyard: expected true or false")


def resolve_rules(cfg: dict) -> dict:
    """Board rules from the .kicad_pro (net classes, patterns, via, hole and edge minimums) with config overrides."""
    pro = Path(cfg["project_file"])
    data = json.loads(pro.read_text(encoding="utf-8")) if pro.is_file() else {}
    ns = data.get("net_settings", {})
    classes = {c["name"]: {"clearance": c.get("clearance", 0.1), "width": c.get("track_width", 0.15),
                           "via_d": c.get("via_diameter"), "via_h": c.get("via_drill")} for c in ns.get("classes", [])}
    for c in ns.get("classes", []):
        minimum = c.get("min_width", c.get("min_track_width"))
        if minimum is not None:
            classes[c["name"]]["min_width"] = minimum
    classes.setdefault("Default", {"clearance": 0.1, "width": 0.15, "via_d": 0.45, "via_h": 0.2})
    for name, over in (cfg.get("classes") or {}).items():
        classes.setdefault(name, dict(classes["Default"])).update(over or {})
    r = (data.get("board", {}).get("design_settings", {}).get("rules", {}))
    rules = cfg["rules"]
    via_hole_cu = rules["via_hole_cu"] if rules["via_hole_cu"] is not None else r.get("min_hole_clearance", 0.25)
    # Board-setup via floors (KiCad DRC via_diameter / drill_out_of_range). Prefer netclass sizes
    # when present, but never emit below these mins. .kicad_dru may raise them further.
    min_track_w = max(0.127, float(r.get("min_track_width") or 0.0))
    min_connection = float(r.get("min_connection") or 0.0)
    edge_clearance = float(rules["edge"] if rules["edge"] is not None else r.get("min_copper_edge_clearance", 0.2))
    min_via_d = float(r.get("min_via_diameter") or 0.0)
    min_via_h = float(r.get("min_through_hole_diameter") or 0.0)
    min_via_ann = float(r.get("min_via_annular_width") or 0.0)
    pad_clearances = {}
    pad_clearances_pair = {}
    dru_path = Path(cfg["project_file"]).with_suffix(".kicad_dru")
    if dru_path.is_file():
        import re as _re
        dru = dru_path.read_text(encoding="utf-8", errors="replace")
        from .. import sexp
        # Conservative subset: positive footprint selectors. Apply their minimum to
        # the whole footprint, not just the condition's narrower object pairing.
        clean = _re.sub(r"(?m)^\s*#.*$", "", dru)
        tree = sexp.parse("(rules " + clean + ")")
        for constraint in sexp.walk(tree, "constraint"):
            if constraint[1] in {"track_width", "edge_clearance"}:
                minimum = sexp.first(constraint, "min")
                if minimum and _re.fullmatch(r"[0-9.]+mm", str(minimum[1])):
                    # Conservative: conditional track minima may raise the global
                    # floor but can never lower a class or board manufacturing rule.
                    value = float(str(minimum[1])[:-2])
                    if constraint[1] == "track_width":
                        min_track_w = max(min_track_w, value)
                    else:
                        edge_clearance = max(edge_clearance, value)
        for rule in sexp.find(tree, "rule"):
            cond = sexp.first(rule, "condition")
            if not cond:
                continue
            text = str(cond[1])
            a_refs = _re.findall(r"A\.memberOfFootprint\('([^']+)'\)", text)
            b_refs = _re.findall(r"B\.memberOfFootprint\('([^']+)'\)", text)
            # Both A and B in the same footprint: KiCad applies the rule only between that
            # footprint's own items, not to foreign copper near those pads.
            both = [r for r in a_refs if r in b_refs]
            one = [r for r in a_refs + b_refs if r not in both]
            for constraint in sexp.find(rule, "constraint"):
                if constraint[1] != "clearance":
                    continue
                minimum = sexp.first(constraint, "min")
                if not minimum:
                    continue
                value = str(minimum[1])
                if not _re.fullmatch(r"[0-9.]+mm", value):
                    continue
                mm = float(value[:-2])
                for ref in both:
                    pad_clearances_pair[ref] = max(pad_clearances_pair.get(ref, 0), mm)
                for ref in one:
                    pad_clearances[ref] = max(pad_clearances.get(ref, 0), mm)
        for m in _re.finditer(
            r'\(constraint\s+via_diameter\s*\(min\s+([0-9.]+)\s*mm\)\)', dru
        ):
            min_via_d = max(min_via_d, float(m.group(1)))
        for m in _re.finditer(
            r'\(constraint\s+hole_size\s*\(min\s+([0-9.]+)\s*mm\)\)\s*'
            r'\(condition\s+"A\.Type\s*==\s*\'Via\'"\)',
            dru,
        ):
            min_via_h = max(min_via_h, float(m.group(1)))
        for m in _re.finditer(
            r'\(constraint\s+annular_width\s*\(min\s+([0-9.]+)\s*mm\)\)\s*'
            r'\(condition\s+"A\.Type\s*==\s*\'Via\'"\)',
            dru,
        ):
            min_via_ann = max(min_via_ann, float(m.group(1)))
    out = {
        "min_track_width": min_track_w,
        "min_connection": min_connection,
        "pad_clearances": pad_clearances,
        "pad_clearances_pair": pad_clearances_pair,
        "classes": classes,
        "patterns": [(p["pattern"], p["netclass"]) for p in ns.get("netclass_patterns", []) or []],
        "via_d": cfg["via"]["d"] or classes["Default"].get("via_d") or 0.45,
        "via_h": cfg["via"]["h"] or classes["Default"].get("via_h") or 0.2,
        "min_via_d": min_via_d,
        "min_via_h": min_via_h,
        "min_via_annular": min_via_ann,
        "margin": rules["margin"],
        "via_hole_cu": via_hole_cu,
        "pth_hole_trk": rules["pth_hole_trk"] if rules["pth_hole_trk"] is not None else via_hole_cu,
        "hole_hole": rules["hole_hole"] if rules["hole_hole"] is not None else r.get("min_hole_to_hole", 0.25),
        "edge": edge_clearance,
    }
    fo = cfg["fanout"]
    maxcl = max(c["clearance"] for c in classes.values())
    out["fanout"] = {
        "clearance": fo["clearance"] if fo["clearance"] is not None else round(maxcl + 0.02, 4),
        "hole_trk": fo["hole_trk"] if fo["hole_trk"] is not None else round(out["pth_hole_trk"] + 0.02, 4),
        "hole_hole": fo["hole_hole"] if fo["hole_hole"] is not None else round(out["hole_hole"] + 0.05, 4),
        "edge": fo["edge"] if fo["edge"] is not None else round(out["edge"] + 0.05, 4),
        "pad_gap": fo["pad_gap"], "track_w": fo["track_w"],
    }
    out["clearance"] = classes["Default"]["clearance"]
    out["track_w"] = classes["Default"]["width"]
    out["hole_to_hole"] = out["hole_hole"]
    out["plane_nets"] = sorted(cfg.get("planes") or {})
    return out
