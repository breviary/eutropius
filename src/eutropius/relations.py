"""Who uses a symbol, what it uses, and who overrides it. Relations only, no source."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from enum import StrEnum

from .explore import fold
from .model import Confidence, Symbol, SymbolKind
from .resolve import Link, Resolver
from .store import Snapshot

GUESS_CHARS = 1000
"""Name matches are listed up to this length, or up to that of the resolved relations. A name
as common as `get` matches everywhere, and such a list tells nothing."""


class Direction(StrEnum):
    USERS = "users"
    USES = "uses"


class Relations:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.resolver = Resolver(snapshot)
        self.tests = snapshot.files_with_tests()

    def answer(self, target: str, direction: Direction, steps: int = 1, tests: bool = False) -> str:
        written = target.strip().replace("\\", "/")
        if file := self.snapshot.files.get(written):
            found = self.snapshot.top_level(file)
        else:
            found = self.snapshot.lookup(written)
        if not found:
            return f"no symbol `{target}` in the Python, JavaScript and TypeScript files"
        if len(found) > 1:
            places = _by_path((s.file.path, f"{s.qualname} L{s.start_line}") for s in found)
            return "\n".join([f"{len(found)} symbols match, ask for one as `path::Name`:", *places])
        return "\n".join(self._walk(found[0], direction, steps, tests))

    def _walk(self, start: Symbol, direction: Direction, steps: int, tests: bool) -> list[str]:
        lines = [f"{start.address} L{start.start_line}-{start.end_line}: {start.signature}"]
        label = "used by" if direction is Direction.USERS else "uses"
        if direction is Direction.USERS:
            lines += self._family(start, tests)
        seen = {start.id}
        level = [start]
        for step in range(1, steps + 1):
            following: list[Symbol] = []
            for symbol in level:
                links = self._links(symbol, direction)
                shown = [link for link in links if tests or link.file.id not in self.tests]
                lines += self._describe(f"step {step}: {symbol.qualname} {label}", shown)
                if step == 1 and len(shown) < len(links):
                    hidden = {link.file.id for link in links if link.file.id in self.tests}
                    lines.append(f"  and in {len(hidden)} test files")
                for link in shown:
                    if (
                        link.symbol
                        and link.confidence is Confidence.RESOLVED
                        and link.symbol.id not in seen
                    ):
                        seen.add(link.symbol.id)
                        if link.symbol.kind is not SymbolKind.CLASS:
                            following.append(link.symbol)
            level = following
        return lines if len(lines) > 1 else [*lines, "no relations found"]

    def _links(self, symbol: Symbol, direction: Direction) -> list[Link]:
        if direction is Direction.USERS:
            return self.resolver.callers(symbol)
        return self.resolver.callees(symbol)

    def _describe(self, title: str, links: list[Link]) -> list[str]:
        sure = [link for link in links if link.confidence is Confidence.RESOLVED]
        guesses = [link for link in links if link.confidence is Confidence.GUESS]
        lines = _section(title, sure)
        maybe = _section(f"{title}, maybe (only the name matches)", guesses)
        if _length(maybe) <= max(_length(lines), GUESS_CHARS):
            return lines + maybe
        return [*(lines or [f"{title}:"]), f"  and {len(guesses)} places where only the name matches"]

    def _family(self, symbol: Symbol, tests: bool) -> list[str]:
        """Subclasses of a class. For a method, the subclasses that define their own version."""
        owner = symbol
        if symbol.kind is SymbolKind.METHOD and symbol.parent_id is not None:
            owner = self.resolver.symbol(symbol.parent_id)
        if owner.kind is not SymbolKind.CLASS:
            return []
        below = [
            child
            for child in self._subclasses(owner, {}).values()
            if tests or child.file.id not in self.tests
        ]
        if owner is symbol:
            title = "subclasses, direct and indirect:"
            entries = [(c.file.path, f"{c.qualname} L{c.start_line}") for c in below]
        else:
            title = "overridden in, directly and indirectly:"
            entries = [
                (child.file.path, f"{child.qualname} L{member.start_line}")
                for child in below
                for member in self.snapshot.members(child)
                if member.name == symbol.name
            ]
        return [title, *_by_path(sorted(entries))] if entries else []

    def _subclasses(self, symbol: Symbol, seen: dict[int, Symbol]) -> dict[int, Symbol]:
        for link in self.resolver.callers(symbol):
            child = link.symbol
            if (
                child
                and child.kind is SymbolKind.CLASS
                and child.id not in seen
                and any(
                    symbol in self.resolver.resolve(base).targets
                    for base in self.snapshot.bases(child)
                )
            ):
                seen[child.id] = child
                self._subclasses(child, seen)
        return seen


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
