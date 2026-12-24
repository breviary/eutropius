"""What a use in smali means: the class it names, or the nearest one above that has the member."""

from __future__ import annotations

import re
from functools import cache

from .assembly_names import ASSEMBLY, is_exported
from .model import Answer, Language, Ref, RefKind, Symbol, SymbolKind
from .smali import TYPE, simple_name
from .store import Snapshot

JAVA_PREFIX = "Java_"
"""Starts the names of functions that Java can call in a `.so` file."""


class SmaliNames:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.members = cache(snapshot.members)
        self.described = cache(self.described)
        self.bases = cache(self.bases)

    def resolve(self, ref: Ref) -> Answer:
        if ref.kind is RefKind.TEXT or ref.receiver is None:
            return Answer((), True)
        if ref.receiver.startswith("["):
            return Answer((), True)  # the methods of an array are not those of its items
        found = TYPE.match(ref.receiver)
        owner = self.described(found[1]) if found else None
        if owner is None:
            return Answer((), True)
        if ref.kind in {RefKind.INHERIT, RefKind.REFERENCE}:
            return Answer((owner,), True)
        member = self.member(owner, ref.name, ref.receiver[found.end() :])
        return Answer((member,) if member else (), True)

    def described(self, path: str) -> Symbol | None:
        """The class with this full name. The first counts, as on the device."""
        name = path.replace("/", ".")
        found = [
            s for s in self.snapshot.symbols_named(simple_name(path))
            if s.kind is SymbolKind.CLASS and s.qualname == name and s.file.language is Language.SMALI
        ]
        return found[0] if found else None

    def bases(self, owner: Symbol) -> tuple[Symbol, ...]:
        return tuple(t for ref in self.snapshot.bases(owner) for t in self.resolve(ref).targets)

    def member(self, owner: Symbol, name: str, kind: str) -> Symbol | None:
        """The nearest definition: the class, what it extends, then interfaces."""
        seen: set[int] = set()
        pending = [owner]
        while pending:
            current = pending.pop(0)
            if current.id in seen:
                continue
            seen.add(current.id)
            for found in self.members(current):
                if found.name == name and tail(found) == f"{name}{kind}":
                    return found
            pending += self.bases(current)
        return None

    def overridden(self, method: Symbol) -> list[Symbol]:
        """The same method in the classes and interfaces above. Calls can go through those."""
        if method.parent_id is None or method.name.startswith("<"):
            return []
        owner = self.snapshot.symbol(method.parent_id)
        found: dict[int, Symbol] = {}
        pending, seen = list(self.bases(owner)), {owner.id}
        while pending:
            current = pending.pop(0)
            if current.id in seen:
                continue
            seen.add(current.id)
            found.update({m.id: m for m in self.members(current) if tail(m) == tail(method)})
            pending += self.bases(current)
        return list(found.values())

    # -- native code -------------------------------------------------------

    def native(self, method: Symbol) -> list[Symbol]:
        """The function of a `.so` file behind a `native` method."""
        if " native " not in f" {method.signature} " or method.kind is not SymbolKind.METHOD:
            return []
        plain = JAVA_PREFIX + _mangled(method.qualname)
        return [
            s for name in (plain, f"{plain}__{_mangled(_parameters(method))}")
            for s in self.snapshot.symbols_named(name)
            if s.file.language in ASSEMBLY and is_exported(s)
        ]

    def declared(self, label: Symbol) -> list[Symbol]:
        """The `native` methods that a function of a `.so` file stands for."""
        if not label.name.startswith(JAVA_PREFIX) or label.file.language not in ASSEMBLY:
            return []
        written = label.name.removeprefix(JAVA_PREFIX).partition("__")[0]
        name = _plain(re.split(r"_(?!\d)", written)[-1])
        return [
            s for s in self.snapshot.symbols_named(name)
            if s.file.language is Language.SMALI and label in self.native(s)
        ]


def tail(member: Symbol) -> str:
    """Name and type, which together tell overloads apart: `add(II)V`."""
    return member.signature.partition(" = ")[0].rpartition(" ")[2]


def _parameters(method: Symbol) -> str:
    return tail(method).partition("(")[2].partition(")")[0]


def _mangled(name: str) -> str:
    def write(found: re.Match[str]) -> str:
        known = {".": "_", "/": "_", "_": "_1", ";": "_2", "[": "_3"}
        return known.get(found[0]) or f"_0{ord(found[0]):04x}"

    return re.sub(r"[^A-Za-z0-9]", write, name)


def _plain(written: str) -> str:
    written = re.sub(r"_0([0-9a-f]{4})", lambda m: chr(int(m[1], 16)), written)
    return written.replace("_1", "_").replace("_2", ";").replace("_3", "[")
