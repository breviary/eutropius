"""Answer one question with the least text that still lets the agent act.

How much to return is derived from the question and the project each time. There is no
result count, score threshold or stop word list to tune.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from statistics import fmean

from .model import Confidence, File, Symbol, SymbolKind
from .prepare import words
from .resolve import Link, Resolver
from .store import Snapshot

CLIENT_LIMIT_CHARS = 50_000
"""Claude Code moves longer MCP results into a file, which costs another read."""

_TOKEN = re.compile(r"[\w$./\\:-]+")


@dataclass(frozen=True, slots=True)
class Selection:
    bodies: list[Symbol]
    mentions: list[Symbol]
    exact: bool
    """The query only spelled out names, so nothing had to be searched for."""


@dataclass(slots=True)
class Page:
    limit: int
    parts: list[str] = field(default_factory=list)
    size: int = 0

    @property
    def room(self) -> int:
        return self.limit - self.size

    def add(self, block: str) -> bool:
        if len(block) + 1 > self.room:
            return False
        self.parts.append(block)
        self.size += len(block) + 1
        return True


class Explorer:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.resolver = Resolver(snapshot)

    # -- selecting ---------------------------------------------------------

    def select(self, query: str) -> Selection:
        named, unmatched = self._named(query)
        if named and not unmatched:
            return Selection(named, [], exact=True)
        worth = self._worth(query)
        if not worth:
            return Selection(named, [], exact=False)
        totals = {symbol_id: sum(terms.values()) for symbol_id, terms in worth.items()}
        chosen = self._cover(worth, average=fmean(totals.values()))
        weakest = min(totals[i] for i in chosen)
        mentions = sorted(
            (i for i, total in totals.items() if total >= weakest and i not in chosen),
            key=lambda i: (-totals[i], i),
        )
        return Selection(
            [self.resolver.symbol(i) for i in chosen],
            [self.resolver.symbol(i) for i in mentions],
            exact=False,
        )

    def _worth(self, query: str) -> dict[int, dict[str, float]]:
        """Symbol -> query term -> evidence, from its name, its own text and its file."""
        worth: dict[int, dict[str, float]] = defaultdict(dict)
        by_file: dict[str, dict[int, float]] = {}
        for term in dict.fromkeys(words(query)):
            by_file[term] = self.snapshot.scores("file_texts", term)
            for table in ("symbol_names", "symbol_texts"):
                for symbol_id, score in self.snapshot.scores(table, term).items():
                    worth[symbol_id][term] = worth[symbol_id].get(term, 0.0) + score
        file_of = self.snapshot.file_ids(worth)
        for symbol_id, terms in worth.items():
            for term, files in by_file.items():
                if score := files.get(file_of[symbol_id]):
                    terms[term] = terms.get(term, 0.0) + score
        return worth

    @staticmethod
    def _cover(worth: dict[int, dict[str, float]], average: float) -> list[int]:
        """Add the symbol that explains most of what is still unexplained.

        Stops once the next one would add less than an average match is worth by itself.
        Near duplicates add nothing, so they never take space.
        """
        covered: dict[str, float] = defaultdict(float)
        chosen: list[int] = []

        def gain(symbol_id: int) -> float:
            return sum(max(0.0, s - covered[t]) for t, s in worth[symbol_id].items())

        while True:
            best = max(worth, key=lambda i: (gain(i), -i))
            if gain(best) <= average and chosen:
                return chosen
            chosen.append(best)
            for term, score in worth[best].items():
                covered[term] = max(covered[term], score)
            if len(chosen) == len(worth):
                return chosen

    def _named(self, query: str) -> tuple[list[Symbol], bool]:
        """Symbols the query spells out, rarest names first, and whether words are left over."""
        groups: list[list[Symbol]] = []
        unmatched = False
        for token in _TOKEN.findall(query.replace("\\", "/")):
            token = token.strip(".:-/")
            if token:
                found = self._lookup(token)
                groups.append(found)
                unmatched |= not found
        groups.sort(key=len)
        return list({s.id: s for group in groups for s in group}.values()), unmatched

    def _lookup(self, token: str) -> list[Symbol]:
        path, separator, qualname = token.rpartition("::")
        if not separator and (file := self.snapshot.files.get(token)):
            return self.snapshot.top_level(file)
        name = qualname.rpartition(".")[2]
        return [
            symbol
            for symbol in self.snapshot.symbols_named(name)
            if (symbol.qualname == qualname or symbol.qualname.endswith(f".{qualname}"))
            and (not path or symbol.file.path == path)
        ]

    # -- answering ---------------------------------------------------------

    def explore(self, query: str, budget_chars: int | None = None) -> str:
        selection = self.select(query)
        if not selection.bodies:
            return (
                "No symbol matches. Only Python, JavaScript and TypeScript are indexed. "
                "Retry with identifiers the code is likely to contain, or use text search."
            )
        page = Page(min(budget_chars or self._cost_of_reading(selection), CLIENT_LIMIT_CHARS))
        shown: set[int] = set()
        unshown: list[Symbol] = []
        for symbol in selection.bodies:
            if self._inside(symbol, shown):
                continue
            if not unshown and page.add(self._detail(symbol, complete=selection.exact)):
                shown.add(symbol.id)
            else:
                unshown.append(symbol)
        mentions = [s for s in (*unshown, *selection.mentions) if not self._inside(s, shown)]
        self._mention(page, mentions)
        return "\n".join(page.parts)

    def _cost_of_reading(self, selection: Selection) -> int:
        """A searched answer may never cost more than reading the files it is about.

        A named symbol is different: its users live in other files and are the answer.
        """
        if selection.exact:
            return CLIENT_LIMIT_CHARS
        files = {symbol.file for symbol in selection.bodies}
        return sum(self.snapshot.file_size(file) for file in files)

    def _mention(self, page: Page, symbols: list[Symbol]) -> None:
        by_file: dict[File, list[Symbol]] = defaultdict(list)
        for symbol in symbols:
            by_file[symbol.file].append(symbol)
        if by_file:
            page.add("## Also relevant, not shown")
        for file, members in by_file.items():
            names = ", ".join(f"{s.qualname} L{s.start_line}-{s.end_line}" for s in members)
            if not page.add(f"{file.path}: {names}"):
                return

    def _inside(self, symbol: Symbol, shown: set[int]) -> bool:
        current: Symbol | None = symbol
        while current:
            if current.id in shown:
                return current is symbol or not current.kind.is_container
            parent = current.parent_id
            current = self.resolver.symbol(parent) if parent is not None else None
        return False

    def _detail(self, symbol: Symbol, *, complete: bool) -> str:
        lines = [f"## {symbol.address} L{symbol.start_line}-{symbol.end_line} ({symbol.kind})"]
        members = self.snapshot.members(symbol) if symbol.kind.is_container else []
        if members:
            lines.append(symbol.signature)
            lines.extend(f"  L{m.start_line}-{m.end_line} {m.signature}" for m in members)
        else:
            lines.append(self.snapshot.source(symbol))
        # Asked for by name: every relation. Found by search: no more relations than source.
        room = None if complete else sum(map(len, lines))
        lines.extend(self._links("used by", self.resolver.callers(symbol), room, at_line=True))
        if symbol.kind in {SymbolKind.FUNCTION, SymbolKind.METHOD}:
            lines.extend(self._links("uses", self.resolver.callees(symbol), room, at_line=False))
        return "\n".join(lines)

    def _links(
        self, title: str, links: list[Link], room: int | None, *, at_line: bool
    ) -> list[str]:
        certain = [link for link in links if link.confidence is Confidence.RESOLVED]
        guesses = [link for link in links if link.confidence is Confidence.GUESS]
        guesses.sort(key=lambda link: link.alternatives)
        lines: list[str] = []
        for label, group in ((title, certain), (f"maybe {title} (name match only)", guesses)):
            places: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
            for link in group:
                name = link.symbol.qualname if link.symbol else "(module)"
                places[link.file.path][name].add(link.line)
            entries: list[str] = []
            used = 0
            for path, names in places.items():
                inner = ", ".join(
                    f"{name} L{','.join(map(str, sorted(at)))}" if at_line else name
                    for name, at in names.items()
                )
                entry = f"{path}: {inner}"
                used += len(entry)
                if room is not None and entries and used > room:
                    entries.append(f"(+{len(places) - len(entries)} more files)")
                    break
                entries.append(entry)
            if entries:
                lines.append(f"{label}: {'; '.join(entries)}")
        return lines
