# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Keep hand-placed content that `ohmai schematic build` does not own.

The generator rewrites every sheet and the root from the placement YAML. Symbols placed by hand afterwards
(for example mounting holes on the root sheet) are not in the YAML, so a rebuild used to drop them together with
their lib_symbols entries. Before a generated file replaces an existing one, the existing file's symbol instances
whose reference the generator does not produce, and the lib_symbols definitions they use, are carried over."""
from __future__ import annotations


def _top_blocks(text: str) -> list[tuple[int, int]]:
    """(start, end) of each direct child expression of the root expression, as offsets into text."""
    out = []
    depth = 0
    i, n = 0, len(text)
    start = None
    in_str = False
    while i < n:
        c = text[i]
        if in_str:
            if c == "\\":
                i += 2
                continue
            if c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "(":
            depth += 1
            if depth == 2:
                start = i
        elif c == ")":
            if depth == 2 and start is not None:
                out.append((start, i + 1))
                start = None
            depth -= 1
        i += 1
    return out


def _head(block: str) -> str:
    return block[1:].lstrip().split(None, 1)[0].rstrip(")") if len(block) > 1 else ""


def _children(block: str) -> list[str]:
    return [block[a:b] for a, b in _top_blocks(block)]


def _quoted_after(block: str, key: str) -> str | None:
    for ch in _children(block):
        if _head(ch) == key:
            rest = ch[1:].lstrip()[len(key):].strip()
            if rest.startswith('"'):
                j, buf = 1, []
                while j < len(rest) and rest[j] != '"':
                    if rest[j] == "\\" and j + 1 < len(rest):
                        buf.append(rest[j + 1])
                        j += 2
                        continue
                    buf.append(rest[j])
                    j += 1
                return "".join(buf)
            return rest.rstrip(")").strip()
    return None


def _strings(block: str) -> list[str]:
    """Quoted strings of an expression, in order (nested expressions excluded: only the head line matters)."""
    out, j, n = [], 0, len(block)
    while j < n:
        c = block[j]
        if c == '"':
            k, buf = j + 1, []
            while k < n and block[k] != '"':
                if block[k] == "\\" and k + 1 < n:
                    buf.append(block[k + 1])
                    k += 2
                    continue
                buf.append(block[k])
                k += 1
            out.append("".join(buf))
            j = k + 1
        elif c == "(" and j > 0:
            break
        else:
            j += 1
    return out


GENERATED_PROP = "ohmai_generated"


def _symbol_prop(block: str, name: str) -> str:
    for ch in _children(block):
        if _head(ch) == "property":
            vals = _strings(ch)
            if len(vals) >= 2 and vals[0] == name:
                return vals[1]
    return ""


def _symbol_ref(block: str) -> str:
    return _symbol_prop(block, "Reference")


def _is_power_or_flag(ref: str) -> bool:
    return not ref or ref.startswith(("#PWR", "#FLG"))


def _is_generated(block: str) -> bool:
    return _symbol_prop(block, GENERATED_PROP).lower() in ("yes", "true", "1")


def _lib_names(lib_block: str) -> dict[str, str]:
    out = {}
    for ch in _children(lib_block):
        if _head(ch) == "symbol":
            names = _strings(ch)
            name = names[0] if names else None
            if name:
                out[name] = ch
    return out


def preserve_unowned(
    old_text: str,
    new_text: str,
    *,
    keep_refs: set[str] | list[str] | None = None,
    keep_unmarked: bool = True,
) -> tuple[str, list[str]]:
    """new_text plus hand-placed symbol instances of old_text not produced in new_text, and their
    lib_symbols definitions when missing. Returns (text, kept references).

    Always skips power/flag symbols (#PWR*, #FLG*) and generator-marked symbols (ohmai_generated=yes).
    When keep_unmarked is False (sub-sheets owned by YAML), only symbols whose Reference is explicitly
    listed in keep_refs are carried over."""
    old_blocks = [(a, b, old_text[a:b]) for a, b in _top_blocks(old_text)]
    new_spans = _top_blocks(new_text)
    new_blocks = [new_text[a:b] for a, b in new_spans]
    owned = {_symbol_ref(b) for b in new_blocks if _head(b) == "symbol"}
    explicit = set(keep_refs or ())
    keep = []
    for _, _, b in old_blocks:
        if _head(b) != "symbol":
            continue
        ref = _symbol_ref(b)
        if _is_power_or_flag(ref) or ref in owned or _is_generated(b):
            continue
        if keep_unmarked or ref in explicit:
            keep.append(b)
    if not keep:
        return new_text, []
    old_libs: dict[str, str] = {}
    for _, _, b in old_blocks:
        if _head(b) == "lib_symbols":
            old_libs = _lib_names(b)
    new_lib_span = next(((a, b) for a, b in new_spans if _head(new_text[a:b]) == "lib_symbols"), None)
    new_libs = _lib_names(new_text[new_lib_span[0]:new_lib_span[1]]) if new_lib_span else {}
    need = []
    for sym in keep:
        lid = _quoted_after(sym, "lib_id")
        if lid and lid in old_libs and lid not in new_libs and lid not in need:
            need.append(lid)
    text = new_text
    if need and new_lib_span:
        close = new_lib_span[1] - 1          # the ')' closing lib_symbols
        insert = "".join("\n\t\t" + old_libs[n].strip() for n in need) + "\n\t"
        before = text[:close].rstrip(" \t\n")
        text = before + insert + text[close:]
    # place kept symbols before sheet_instances (or before the final closing paren)
    spans = _top_blocks(text)
    anchor = next((a for a, b in spans if _head(text[a:b]) in ("sheet_instances", "embedded_fonts")), None)
    if anchor is None:
        anchor = text.rstrip().rfind(")")
    kept_txt = "".join("\t" + k.strip() + "\n" for k in keep)
    text = text[:anchor] + kept_txt + text[anchor:]
    return text, [_symbol_ref(k) for k in keep]
