"""Readable names for C++ symbols: `ns.Class.method`. Parameters are left out."""

from __future__ import annotations

import re

_OPERATORS = {"0": "", "1": "~"}


def readable(name: str) -> str:
    """The name itself if it is not mangled, or in a way that is not understood here."""
    if name.startswith(("_Z", "__Z")):
        return _itanium(name[name.index("Z") + 1 :]) or name
    if name.startswith("?"):
        return _microsoft(name) or name
    return name


def class_of_type(name: str) -> str | None:
    """The class in the name of a type: `N4YAML4NodeE` or `.?AVNode@YAML@@`."""
    if found := re.fullmatch(r"\.\?A[VU]([\w@$?]+)@@.*", name):
        parts = found[1].split("@")
        return ".".join(reversed(parts)) if all(re.fullmatch(r"\w+", p) for p in parts) else None
    return _itanium(name) if re.match(r"N?(St)?K?\d", name) else None


def _itanium(rest: str) -> str | None:
    parts: list[str] = []
    is_nested = rest.startswith("N")
    for prefix, shown in (("TV", "vtable."), ("TI", "typeinfo."), ("TS", "typename."), ("GV", "guard.")):
        if rest.startswith(prefix):
            inner = _itanium(rest[2:])
            return shown + inner if inner else None
    at = 1 if is_nested else 0
    while at < len(rest):
        if rest.startswith("St", at):
            parts.append("std")
            at += 2
        elif found := re.compile(r"\d+").match(rest, at):
            end = found.end() + int(found[0])
            parts.append(rest[found.end() : end])
            at = end
            if not is_nested:
                break
        elif is_nested and rest[at] in "rVKRO" and not parts:
            at += 1
        elif is_nested and parts and re.match(r"[CD]\d", rest[at:]):
            parts.append(parts[-1] if rest[at] == "C" else f"~{parts[-1]}")
            at += 2
        elif rest[at] == "L":
            at += 1
        elif is_nested and rest[at] == "E":
            break
        else:
            return None  # templates, operators and shortened names
    return ".".join(parts).replace("~", "destroy_") if parts else None


def _microsoft(name: str) -> str | None:
    found = re.match(r"\?(?:\?([01]))?([\w@]*?)@@", name)
    if not found or not found[2]:
        return None
    parts = [part for part in found[2].split("@") if part]
    if found[1]:
        parts.insert(0, ("destroy_" if found[1] == "1" else "") + parts[0])
    return ".".join(reversed(parts))
