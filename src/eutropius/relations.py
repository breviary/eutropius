"""Who uses a symbol, what it uses, and who overrides it. Relations only, no source."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from enum import StrEnum

from .assembly import MACRO, SIZES
from .assembly_names import ASSEMBLY
from .cpp_types import is_constructor
from .explore import fold
from .model import INDIRECT, Confidence, File, Language, RefKind, Symbol, SymbolKind
from .resolve import Link, Resolver
from .store import Snapshot

GUESS_CHARS = 2000
"""Name matches are listed up to this length, the least ambiguous first. A name as common as
`get` matches everywhere, and a full list would tell nothing."""

LINE_CHARS = 100
LINES_SHOWN = 12
TEXT_CHARS = 400
POINTER_CALLS = frozenset({"call", "callq", "blr", "blx"})
SIZE_WORDS = SIZES | {"ptr"}
_MADE_UP = re.compile(r"_[0-9a-fA-F]{6,}$")
"""Names such as `FUN_140001000` and `sub_401000`. There, the strings tell the most."""


class Direction(StrEnum):
    USERS = "users"
    USES = "uses"


class Relations:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.resolver = Resolver(snapshot)
        self.test_files = snapshot.files_with_tests() | self.resolver.rust.test_files
        self.test_symbols = snapshot.test_symbols()

    def answer(self, target: str, direction: Direction, steps: int = 1, tests: bool = False) -> str:
        written = target.strip().replace("\\", "/")
        if file := self.snapshot.files.get(written):
            found = self.snapshot.top_level(file)
        else:
            found = self.snapshot.lookup(written) or self._lookup_path(written)
        if any(s.file.language is Language.CPP for s in found):
            if any(s.kind is SymbolKind.CLASS for s in found):
                found = [s for s in found if not is_constructor(s)]
            found = list({d.id: d for s in found for d in self.resolver.cpp.definitions(s)}.values())
        if not found and (texts := self.snapshot.texts(target.strip().strip("\"'"))):
            users: list[Link] = []
            for ref in texts:
                if ref.symbol_id is None:
                    continue
                symbol = self.resolver.symbol(ref.symbol_id)
                if symbol.file.language in ASSEMBLY and symbol.kind is SymbolKind.VARIABLE:
                    users += self.resolver.callers(symbol)  # a string in the data, with a label
                else:
                    users.append(Link(symbol, ref.file, ref.line, Confidence.RESOLVED))
            if users:
                return "\n".join(_section(f"strings that contain `{target}` are used by", users))
            return f"strings that contain `{target}` exist, but nothing in the code uses them"
        if not found:
            return f"no symbol `{target}` in the Python, JavaScript, TypeScript, Rust, C, C++, Java, Go, smali and assembly files"
        if len(found) > 1 and len({symbol.address for symbol in found}) == 1:
            # No address tells them apart: one method from several traits, or `#[cfg]` variants.
            return "\n\n".join("\n".join(self._walk(s, direction, steps, tests)) for s in found)
        if len(found) > 1:
            places = _by_path((s.file.path, f"{s.qualname} L{s.start_line}") for s in found)
            return "\n".join([f"{len(found)} symbols match, ask for one as `path::Name`:", *places])
        return "\n".join(self._walk(found[0], direction, steps, tests))

    def _lookup_path(self, written: str) -> list[Symbol]:
        """`crate::shapes::Circle::area`: only the last parts are names inside a file."""
        parts = written.split("::")
        for start in range(len(parts)):
            if found := self.snapshot.lookup(".".join(parts[start:])):
                return found
        return []

    def _is_test(self, file: File, symbol: Symbol | None) -> bool:
        return file.id in self.test_files or symbol is not None and symbol.id in self.test_symbols

    def _walk(self, start: Symbol, direction: Direction, steps: int, tests: bool) -> list[str]:
        lines = [f"{start.address} L{start.start_line}-{start.end_line}: {start.signature}"]
        label = "used by" if direction is Direction.USERS else "uses"
        if direction is Direction.USERS:
            lines += self._family(start, tests)
        seen = {start.id}
        level = [start]
        for step in range(1, steps + 1):
            following: list[Symbol] = []
            ends: list[str] = []
            for symbol in level:
                links = self._links(symbol, direction)
                shown = [link for link in links if tests or not self._is_test(link.file, link.symbol)]
                if step > 1 and not shown:
                    ends.append(symbol.qualname)
                calls = [link for link in shown if link.is_call]
                if symbol.file.language in ASSEMBLY and symbol.kind is SymbolKind.FUNCTION:
                    is_user = direction is Direction.USERS
                    lines += self._describe(
                        f"step {step}: {symbol.qualname} {'called by' if is_user else 'calls'}", calls
                    )
                    lines += self._describe(
                        f"step {step}: address of {symbol.qualname} taken, no call, by" if is_user
                        else f"step {step}: {symbol.qualname} uses the address of",
                        [link for link in shown if not link.is_call],
                    )
                    shown = calls
                else:
                    lines += self._describe(f"step {step}: {symbol.qualname} {label}", shown)
                if step == 1 and direction is Direction.USERS:
                    lines += self._others(symbol, links, tests)
                elif direction is Direction.USES:
                    lines += self._unnamed(symbol)
                hidden = {k.file.id for k in links if not tests and self._is_test(k.file, k.symbol)}
                if step == 1 and hidden:
                    lines.append(f"  and in the tests of {len(hidden)} files")
                for link in shown:
                    if (
                        link.symbol
                        and link.confidence is Confidence.RESOLVED
                        and link.symbol.id not in seen
                    ):
                        seen.add(link.symbol.id)
                        if not link.symbol.kind.is_container:
                            following.append(link.symbol)
            if ends:
                lines.append(f"step {step}: nothing for {', '.join(ends)}")
            level = following
        return lines if len(lines) > 1 else [*lines, "no relations found"]

    def _links(self, symbol: Symbol, direction: Direction) -> list[Link]:
        if direction is Direction.USERS:
            return self.resolver.callers(symbol)
        return self.resolver.callees(symbol)

    def _describe(self, title: str, links: list[Link]) -> list[str]:
        lines = _section(title, [link for link in links if link.confidence is Confidence.RESOLVED])
        guesses = {
            (link.file.path, link.line): link
            for link in links
            if link.confidence is Confidence.GUESS
        }
        ranked = sorted(guesses.items(), key=lambda item: (item[1].alternatives, item[0]))
        shown: list[str] = []
        for (path, line), link in ranked:
            name = link.symbol.qualname if link.symbol else "(module)"
            code = self.snapshot.line(link.file, line)[:LINE_CHARS]
            entry = f"  {path}: {name} L{line}: {code}"
            if _length(shown) + len(entry) > GUESS_CHARS:
                break
            shown.append(entry)
        if shown:
            lines += [f"{title}, maybe (type unknown, judge by the line):", *shown]
        if left := len(ranked) - len(shown):
            lines.append(f"  and {left} more places where only the name matches")
        return lines

    def _unnamed(self, symbol: Symbol) -> list[str]:
        """What a function does that has no name: calls of pointers, and its strings."""
        if symbol.file.language in ASSEMBLY and symbol.kind is SymbolKind.FUNCTION:
            return self._unnamed_in_assembly(symbol)
        if symbol.file.language not in {Language.CPP, Language.SMALI} or symbol.kind.is_container:
            return []
        refs = self.snapshot.refs_within(symbol)
        if symbol.file.language is Language.SMALI:
            return _nameless(set(), [r.name for r in refs if r.kind is RefKind.TEXT])
        texts = [r.name for r in refs if r.kind is RefKind.TEXT] if _MADE_UP.search(symbol.name) else []
        return _nameless({r.line for r in refs if r.name == INDIRECT}, texts)

    def _unnamed_in_assembly(self, symbol: Symbol) -> list[str]:
        calls: set[int] = set()
        named: set[int] = set()
        texts: list[str] = []
        for ref in self.snapshot.refs_within(symbol):
            if ref.receiver == MACRO:
                if ref.name in POINTER_CALLS:
                    calls.add(ref.line)
            elif targets := self.resolver.resolve(ref).targets:
                named.add(ref.line)
                texts += [
                    inner.name
                    for target in targets if target.kind is SymbolKind.VARIABLE
                    for inner in self.snapshot.refs_within(target) if inner.kind is RefKind.TEXT
                ]
            elif ref.name not in SIZE_WORDS:
                named.add(ref.line)
        return _nameless(calls - named, texts)

    def _others(self, symbol: Symbol, links: list[Link], tests: bool) -> list[str]:
        """Say what was looked at and dismissed, so that nobody has to search for it again."""
        listed = {(link.file.id, link.line) for link in links}
        others = {
            (ref.file.id, ref.line)
            for name in self.resolver.names(symbol)
            for ref in self.snapshot.refs_named(name)
            if ref.symbol_id != symbol.id
            and ref.kind is not RefKind.IMPLEMENT
            and (
                tests
                or ref.file.id not in self.test_files
                and ref.symbol_id not in self.test_symbols
            )
        } - listed
        if not others:
            return []
        return [f"  other uses of the name `{symbol.name}`, checked, that mean another one: {len(others)}"]

    def _family(self, symbol: Symbol, tests: bool) -> list[str]:
        """Subclasses of a class. For a method, the subclasses that define their own version."""
        if symbol.file.language is Language.GO:
            return self._satisfied(symbol, tests)
        owner = symbol
        if symbol.kind is SymbolKind.METHOD and symbol.file.language is Language.CPP:
            owner = self.resolver.cpp.owner(symbol) or symbol
        elif symbol.kind is SymbolKind.METHOD and symbol.parent_id is not None:
            owner = self.resolver.symbol(symbol.parent_id)
        if owner.kind is SymbolKind.IMPL and owner is not symbol:
            return self._implemented(symbol, owner)
        if owner.kind is not SymbolKind.CLASS:
            return []
        is_trait = owner.file.language is Language.RUST
        above: list[str] = []
        rules = {Language.SMALI: self.resolver.smali, Language.JAVA: self.resolver.java}.get(symbol.file.language)
        if owner is not symbol and rules:
            entries = [
                (m.file.path, f"{m.qualname} L{m.start_line}") for m in rules.overridden(symbol)
            ]
            above = ["overrides, and may be called through:", *_by_path(entries)] if entries else []
        below = [
            child
            for child in self._subclasses(owner, {}).values()
            if tests or not self._is_test(child.file, child)
        ]
        if owner is symbol:
            title = "implemented for:" if is_trait else "subclasses, direct and indirect:"
            entries = [(c.file.path, f"{c.qualname} L{c.start_line}") for c in below]
        else:
            title = "implemented in:" if is_trait else "overridden in, directly and indirectly:"
            entries = [
                (child.file.path, f"{child.qualname} L{member.start_line}")
                for child in below
                for member in self.snapshot.members(child)
                if member.name == symbol.name
                and (not rules or symbol in rules.overridden(member))
            ]
            if rules:
                return [*above, title, *_by_path(sorted(entries))] if entries else above
            related = {owner.id, *(child.id for child in below)}
            others = [
                s
                for s in self.snapshot.symbols_named(symbol.name)
                if s.kind is SymbolKind.METHOD
                and self._owner_id(s) not in related
                and (tests or not self._is_test(s.file, s))
            ]
            if entries and others and not is_trait:
                return [
                    title,
                    *_by_path(sorted(entries)),
                    f"  classes with a `{symbol.name}` that do not inherit from {owner.name},"
                    f" checked: {len(others)}",
                ]
        return [title, *_by_path(sorted(entries))] if entries else []

    def _satisfied(self, symbol: Symbol, tests: bool) -> list[str]:
        """Go types implement an interface by having its methods, without saying so."""
        rules = self.resolver.go
        for title, found in (
            ("satisfies, and may be called through:", rules.interfaces(symbol)),
            ("implemented in:", rules.implementations(symbol) if symbol.kind is SymbolKind.METHOD else []),
            ("implemented by:", rules.implementers(symbol) if symbol.kind is SymbolKind.CLASS else []),
        ):
            entries = [
                (s.file.path, f"{s.qualname} L{s.start_line}")
                for s in found if tests or not self._is_test(s.file, s)
            ]
            if entries:
                return [title, *_by_path(sorted(entries))]
        return []

    def _owner_id(self, method: Symbol) -> int | None:
        if method.file.language is Language.CPP and (owner := self.resolver.cpp.owner(method)):
            return owner.id
        return method.parent_id

    def _implemented(self, method: Symbol, block: Symbol) -> list[str]:
        """The trait method behind a method of `impl Trait for Type`. Calls can go through it."""
        entries = [
            (member.file.path, f"{member.qualname} L{member.start_line}")
            for base in self.snapshot.bases(block)
            for trait in self.resolver.resolve(base).targets
            for member in self.snapshot.members(trait)
            if member.name == method.name
        ]
        return ["implements, and may be called through:", *_by_path(entries)] if entries else []

    def _subclasses(self, symbol: Symbol, seen: dict[int, Symbol]) -> dict[int, Symbol]:
        for link in self.resolver.callers(symbol):
            child = link.symbol
            if (
                child
                and child.kind in {SymbolKind.CLASS, SymbolKind.IMPL}
                and child.id not in seen
                and any(
                    symbol in self.resolver.resolve(base).targets
                    for base in self.snapshot.bases(child)
                )
            ):
                seen[child.id] = child
                if child.kind is SymbolKind.CLASS:
                    self._subclasses(child, seen)
        return seen


def _nameless(calls: set[int], texts: list[str]) -> list[str]:
    lines: list[str] = []
    if calls:
        shown = ",".join(map(str, sorted(calls)[:LINES_SHOWN]))
        more = f" and {len(calls) - LINES_SHOWN} more" if len(calls) > LINES_SHOWN else ""
        lines.append(f"  calls through pointers, target unknown: L{shown}{more}")
    if written := ", ".join(f'"{t}"' for t in dict.fromkeys(texts)):
        lines.append(f"  strings: {written[:TEXT_CHARS]}")
    return lines


def _section(title: str, links: list[Link]) -> list[str]:
    lines: dict[tuple[str, str], set[int]] = defaultdict(set)
    for link in links:
        lines[link.file.path, link.symbol.qualname if link.symbol else "(module)"].add(link.line)
    entries = (
        (path, f"{name} L{','.join(map(str, sorted(at)))}") for (path, name), at in lines.items()
    )
    return [f"{title}:", *_by_path(entries)] if links else []


def _by_path(entries: Iterable[tuple[str, str]]) -> list[str]:
    paths: dict[str, list[str]] = defaultdict(list)
    for path, entry in entries:
        paths[path].append(entry)
    return [f"  {line}" for line in fold({path: ", ".join(found) for path, found in paths.items()})]


def _length(lines: list[str]) -> int:
    return sum(map(len, lines))
