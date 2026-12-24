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
    files: list[File]
    """Relevant, but there is no symbol in them to show: settings, re-exports, scripts."""
    exact: bool
    """The query only spelled out names, so nothing had to be searched for."""


@dataclass(slots=True)
class Evidence:
    symbols: dict[int, dict[str, float]]
    """Symbol -> query term -> BM25 of its name and own text."""
    files: dict[int, float]
    """File -> BM25 of its path, of its text and of the subjects of its commits."""
    homes: dict[int, tuple[int, int]]

    def file_of(self, symbol_id: int) -> int:
        return self.homes[symbol_id][1]

    def worth(self) -> dict[int, dict[str, float]]:
        """A symbol counts as much as its file does: file evidence finds the right place more
        often, symbol evidence finds the right lines in it. In project order, so that `max`
        and `sorted` settle ties the same way every time."""
        ordered = sorted(self.symbols, key=lambda symbol_id: self.homes[symbol_id])
        best = max(self.files.values(), default=0.0)
        if not best:
            return {symbol_id: self.symbols[symbol_id] for symbol_id in ordered}
        worth = {
            symbol_id: {
                term: score * self.files.get(self.file_of(symbol_id), 0.0) / best
                for term, score in terms.items()
            }
            for symbol_id, terms in ((i, self.symbols[i]) for i in ordered)
        }
        return {i: terms for i, terms in worth.items() if any(terms.values())} or self.symbols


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


def fold(entries: dict[str, str]) -> list[str]:
    """`path: text` lines that write a shared folder once: `src/app/{a.py: x | b.py: y}`."""
    folders: dict[str, list[str]] = defaultdict(list)
    for path, text in entries.items():
        folder, slash, name = path.rpartition("/")
        folders[folder + slash].append(f"{name}: {text}")
    return [
        f"{folder}{{{' | '.join(files)}}}" if folder and len(files) > 1 else f"{folder}{file}"
        for folder, files in folders.items()
        for file in (files if len(files) == 1 or not folder else files[:1])
    ]


class Explorer:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.resolver = Resolver(snapshot)

    # -- selecting ---------------------------------------------------------

    def select(self, query: str) -> Selection:
        named, unmatched = self._named(query)
        if named and not unmatched:
            return Selection(named, [], [], exact=True)
        evidence = self._evidence(query)
        if not evidence.symbols:
            return Selection(named, [], self._bare_files(evidence, 0.0), exact=False)
        worth = evidence.worth()
        # What the first pick relates to is likely part of the answer: spread, then pick again.
        self._spread(evidence, self._cover(worth))
        worth = evidence.worth()
        totals = {symbol_id: sum(terms.values()) for symbol_id, terms in worth.items()}
        chosen = self._cover(worth)
        weakest = min(totals[i] for i in chosen)
        mentions = sorted(
            (i for i, total in totals.items() if total >= weakest and i not in chosen),
            key=lambda i: -totals[i],
        )
        return Selection(
            [self.resolver.symbol(i) for i in chosen],
            [self.resolver.symbol(i) for i in mentions],
            self._bare_files(
                evidence, min(evidence.files.get(evidence.file_of(i), 0.0) for i in chosen)
            ),
            exact=False,
        )

    def _bare_files(self, evidence: Evidence, weakest: float) -> list[File]:
        """Files without symbols that match at least as well as the weakest file shown."""
        score = {f: evidence.files.get(f.id, 0.0) for f in self.snapshot.files_without_symbols()}
        found = [f for f, value in score.items() if value and value >= weakest]
        return sorted(found, key=lambda f: -score[f])

    def _evidence(self, query: str) -> Evidence:
        symbols: dict[int, dict[str, float]] = defaultdict(dict)
        files: dict[int, float] = defaultdict(float)
        for term in dict.fromkeys(words(query)):
            for table in ("symbol_names", "symbol_texts"):
                for symbol_id, score in self.snapshot.scores(table, term).items():
                    symbols[symbol_id][term] = symbols[symbol_id].get(term, 0.0) + score
            for found in (
                self.snapshot.scores("file_paths", term),
                self.snapshot.scores("file_texts", term),
                self.snapshot.history_scores(term),
            ):
                for file_id, score in found.items():
                    files[file_id] += score
        return Evidence(symbols, files, self.snapshot.homes())

    def _spread(self, evidence: Evidence, seeds: list[int]) -> None:
        """Pass evidence on to callers, callees and files that usually change together."""
        origin = {seed: dict(evidence.symbols[seed]) for seed in seeds}
        for seed, terms in origin.items():
            symbol = self.resolver.symbol(seed)
            related = {
                link.symbol.id
                for link in (*self.resolver.callees(symbol), *self.resolver.callers(symbol))
                if link.symbol and link.confidence is Confidence.RESOLVED
            }
            for other in related:
                for term, score in terms.items():
                    received = score / (1 + len(related))
                    mine = evidence.symbols[other]
                    mine[term] = mine.get(term, 0.0) + received
        homes = dict.fromkeys(evidence.file_of(seed) for seed in seeds)
        strength = {file_id: evidence.files.get(file_id, 0.0) for file_id in homes}
        for file_id, score in strength.items():
            for other, share in self.snapshot.changed_with(file_id).items():
                evidence.files[other] += score * share

    @staticmethod
    def _cover(worth: dict[int, dict[str, float]]) -> list[int]:
        """Add the symbol that explains most of what is still unexplained.

        Stops once the next one would add less than an average match is worth by itself.
        Near duplicates add nothing, so they never take space.
        """
        totals = {symbol_id: sum(terms.values()) for symbol_id, terms in worth.items()}
        average = fmean(totals.values())
        first = max(totals, key=lambda i: totals[i])
        covered = dict(worth[first])
        chosen = [first]
        # A gain never exceeds the total and only shrinks, so what is too weak stays out.
        candidates = {i: worth[i] for i, total in totals.items() if total > average and i != first}
        while candidates:
            gains = {
                symbol_id: sum(
                    score - covered.get(term, 0.0)
                    for term, score in terms.items()
                    if score > covered.get(term, 0.0)
                )
                for symbol_id, terms in candidates.items()
            }
            best = max(gains, key=lambda i: gains[i])
            if gains[best] <= average:
                break
            chosen.append(best)
            for term, score in worth[best].items():
                covered[term] = max(covered.get(term, 0.0), score)
            candidates = {
                i: terms for i, terms in candidates.items() if gains[i] > average and i != best
            }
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
        if not selection.bodies and not selection.files:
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
            detail = self._detail(symbol, complete=selection.exact)
            if not shown:  # the best match is worth its relations even in a tiny file
                page.limit = min(max(page.limit, len(detail) + 1), CLIENT_LIMIT_CHARS)
            if not unshown and page.add(detail):
                shown.add(symbol.id)
            else:
                unshown.append(symbol)
        mentions = [s for s in (*unshown, *selection.mentions) if not self._inside(s, shown)]
        self._mention(page, mentions, selection.files)
        return "\n".join(page.parts)

    def _cost_of_reading(self, selection: Selection) -> int:
        """A searched answer may never cost more than reading the files it is about.

        A named symbol is different: its users live in other files and are the answer.
        """
        if selection.exact:
            return CLIENT_LIMIT_CHARS
        files = {*(symbol.file for symbol in selection.bodies), *selection.files}
        return sum(self.snapshot.file_size(file) for file in files)

    def _mention(self, page: Page, symbols: list[Symbol], files: list[File]) -> None:
        """One pointer per file, its best match. The path is the outline query for the rest."""
        best: dict[str, Symbol] = {}
        for symbol in symbols:
            best.setdefault(symbol.file.path, symbol)
        entries = {p: f"{s.qualname} L{s.start_line}-{s.end_line}" for p, s in best.items()}
        entries |= {file.path: "whole file" for file in files}
        title = "## Also relevant, not shown\n"
        for line in fold(entries):
            block = title + line
            if not page.parts:  # an answer names at least one place, even in a tiny file
                page.limit = max(page.limit, len(block) + 1)
            if not page.add(block):
                return
            title = ""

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
            entries: dict[str, str] = {}
            used = 0
            for path, names in places.items():
                entry = ", ".join(
                    f"{name} L{','.join(map(str, sorted(at)))}" if at_line else name
                    for name, at in names.items()
                )
                used += len(entry)
                if room is not None and entries and used > room:
                    break
                entries[path] = entry
            if entries:
                left = len(places) - len(entries)
                more = f"; +{left} more files" if left else ""
                lines.append(f"{label}: {'; '.join(fold(entries))}{more}")
        return lines
