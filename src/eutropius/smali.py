"""Smali: the readable form of Android's bytecode. Every use names the class and the full type."""

from __future__ import annotations

import re

from .model import (
    FileFacts,
    RefFact,
    RefKind,
    SymbolFact,
    SymbolKind,
)

TYPE = re.compile(r"L([^;()\s]+);")
_CLASS = re.compile(r"\.class\s.*?L([^;\s]+);\s*$")
_BASE = re.compile(r"\.(?:super|implements)\s+(L[^;\s]+;)")
_METHOD = re.compile(r"\.method\s+(?:[\w-]+\s+)*?(?P<name>[^\s()]+)(?P<kind>\([^)]*\)\S+)\s*$")
_FIELD = re.compile(r"\.field\s+(?:[\w-]+\s+)*?(?P<name>[^\s:]+):(?P<kind>[^\s=]+)")
_MEMBER = re.compile(r"(?P<owner>\[*(?:L[^;\s]+;|[A-Z]))->(?P<name>[^\s(:]+)(?P<kind>\([^)]*\)\S+|:\S+)")
_STRING = re.compile(r'^const-string(?:/jumbo)?\s+\S+\s+"((?:[^"\\]|\\.)*)"')
OUTSIDE = "class outside "
"""Starts the signature of a class that the app uses but does not contain."""


def extract_smali(source: bytes) -> FileFacts:
    facts = FileFacts()
    owner: int | None = None
    method: int | None = None
    ends: dict[int, tuple[int, int]] = {}
    starts: list[tuple[SymbolKind, str, str, int | None, int, int, str]] = []

    def begin(kind: SymbolKind, name: str, qualname: str, parent: int | None, shown: str) -> int:
        starts.append((kind, name, qualname, parent, number, at, shown.lstrip(".")))
        ends[len(starts) - 1] = (number, at + len(raw))
        return len(starts) - 1

    def use(kind: RefKind, name: str, receiver: str | None) -> None:
        facts.refs.append(RefFact(kind, name, receiver, method if method is not None else owner, number))

    def use_types(written: str) -> None:
        for path in TYPE.findall(written):
            use(RefKind.REFERENCE, simple_name(path), f"L{path};")

    at = 0
    qualname = ""
    for number, raw in enumerate(source.split(b"\n"), 1):
        line = raw.decode("utf-8", "replace").strip()
        if owner is not None and line:
            ends[owner] = (number, at + len(raw))
        if line.startswith("."):
            if found := _CLASS.match(line):
                qualname = found[1].replace("/", ".")
                method = None
                owner = begin(SymbolKind.CLASS, simple_name(found[1]), qualname, None, line)
            elif found := _BASE.match(line):
                path = found[1][1:-1]
                use(RefKind.INHERIT, simple_name(path), found[1])
            elif line.startswith(".method") and (found := _METHOD.match(line)):
                name = found["name"]
                method = begin(SymbolKind.METHOD, name, f"{qualname}.{name}", owner, line)
                use_types(found["kind"])
            elif line.startswith(".end method"):
                if method is not None:
                    ends[method] = (number, at + len(raw))
                method = None
            elif line.startswith(".field") and (found := _FIELD.match(line)):
                name = found["name"]
                field = begin(SymbolKind.VARIABLE, name, f"{qualname}.{name}", owner, line)
                method, outer = field, method
                use_types(found["kind"])
                method = outer
            elif line.startswith((".catch ", ".annotation ")):
                use_types(line)
        elif method is not None and line and line[0] not in "#:":
            if found := _STRING.match(line):
                if words := " ".join(found[1].split()):
                    use(RefKind.TEXT, words, None)
            elif found := _MEMBER.search(line):
                is_call = found["kind"].startswith("(")
                kind = RefKind.CALL if is_call else RefKind.ATTRIBUTE
                use(kind, found["name"], f"{found['owner']}{found['kind']}")
                if is_call and found["name"] == "<init>":
                    use_types(found["owner"])
            elif "L" in line:
                use_types(line.partition(" ")[2])
        at += len(raw) + 1
    for index, (kind, name, full, parent, line_number, start, shown) in enumerate(starts):
        last, end = ends[index]
        facts.symbols.append(SymbolFact(
            kind=kind, name=name, qualname=full, parent=parent, start_line=line_number,
            end_line=last, start_byte=start, end_byte=end, signature=shown,
        ))
    return facts


def simple_name(path: str) -> str:
    return path.rpartition("/")[2]
