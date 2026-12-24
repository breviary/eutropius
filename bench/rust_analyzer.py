"""Compares how eutropius resolves Rust with what rust-analyzer says about the same code.

    rust-analyzer scip path/to/project --output project.scip
    python bench/rust_analyzer.py path/to/project project.scip

Counted are the uses that rust-analyzer resolves to something defined in the project. Left out
are `use` lines, attributes, the bodies of `macro_rules!` and the headers of `impl` blocks.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Iterator
from functools import cache
from pathlib import Path

from tree_sitter import Parser

from eutropius.model import Confidence, Ref, RefKind
from eutropius.resolve import Resolver
from eutropius.rust import GRAMMAR
from eutropius.store import Snapshot, Store

DOCUMENTS, PATH, OCCURRENCES = 2, 1, 2
"""Field numbers of the SCIP format, https://github.com/sourcegraph/scip."""
RANGE, SYMBOL, ROLES = 1, 2, 3
DEFINITION = 1

SKIPPED = {"use_declaration", "attribute_item", "inner_attribute_item", "macro_definition"}

Use = tuple[str, int, str]
"""Path, line and name."""


def varint(data: bytes, at: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = data[at]
        value |= (byte & 127) << shift
        at, shift = at + 1, shift + 7
        if byte < 128:
            return value, at


def fields(data: bytes) -> Iterator[tuple[int, int | bytes]]:
    at = 0
    while at < len(data):
        key, at = varint(data, at)
        if key & 7 == 0:
            value, at = varint(data, at)
            yield key >> 3, value
        else:
            size, at = varint(data, at)
            yield key >> 3, data[at : at + size]
            at += size


def occurrence(data: bytes) -> tuple[list[int], str, bool]:
    found = dict(fields(data))
    place, at = [], 0
    while at < len(found.get(RANGE, b"")):
        number, at = varint(found[RANGE], at)
        place.append(number)
    return place, found.get(SYMBOL, b"").decode(), bool(found.get(ROLES, 0) & DEFINITION)


class Truth:
    def __init__(self, root: Path, index: Path) -> None:
        self.uses: dict[Use, set[str]] = defaultdict(set)
        self.definitions: dict[str, list[tuple[str, int]]] = defaultdict(list)
        for number, document in fields(index.read_bytes()):
            if number != DOCUMENTS:
                continue
            parts = list(fields(document))
            path = next(v for n, v in parts if n == PATH).decode().replace("\\", "/")
            if not (root / path).exists():
                continue
            source = (root / path).read_bytes()
            lines = source.decode("utf-8", "replace").split("\n")
            skipped = skipped_lines(source)
            for place, symbol, defines in (occurrence(v) for n, v in parts if n == OCCURRENCES):
                if symbol.startswith("local") or len(place) != 3:
                    continue
                line, start, end = place
                if defines:
                    self.definitions[symbol].append((path, line + 1))
                elif line + 1 not in skipped:
                    self.uses[path, line + 1, lines[line][start:end]].add(symbol)


def skipped_lines(source: bytes) -> set[int]:
    skipped: set[int] = set()
    pending = [Parser(GRAMMAR).parse(source).root_node]
    while pending:
        node = pending.pop()
        header = node.child_by_field_name("type") if node.type == "impl_item" else None
        for part in (node if node.type in SKIPPED else None, header):
            if part:
                skipped.update(range(part.start_point[0] + 1, part.end_point[0] + 2))
        pending.extend(node.named_children if node.type not in SKIPPED else ())
    return skipped


def compare(snapshot: Snapshot, truth: Truth) -> Counter[str]:
    resolver = Resolver(snapshot)
    named = cache(snapshot.symbols_named)

    @cache
    def refs(name: str) -> dict[tuple[str, int], list[Ref]]:
        found: dict[tuple[str, int], list[Ref]] = defaultdict(list)
        for ref in snapshot.refs_named(name):
            if ref.kind is not RefKind.IMPLEMENT:
                found[ref.file.path, ref.line].append(ref)
        return found

    def defined(use: Use, symbol: str) -> set[int]:
        found: set[int] = set()
        for path, line in truth.definitions[symbol]:
            around = [
                s for s in named(use[2])
                if s.file.path == path and s.start_line <= line <= s.end_line
            ]
            exact = [s for s in around if s.start_line == line]
            found |= {s.id for s in exact or around}
        return found

    counts: Counter[str] = Counter()
    for use, symbols in truth.uses.items():
        ids = set().union(*(defined(use, symbol) for symbol in symbols))
        if not ids and any(truth.definitions[symbol] for symbol in symbols):
            continue  # defined here, but not something eutropius lists, such as a field
        answers = [resolver.resolve(ref) for ref in refs(use[2]).get(use[:2], ())]
        answer = next((a for a in answers if a.targets), None)
        if answer is None:
            counts["missed"] += bool(ids)
            continue
        right = any(target.id in ids for target in answer.targets)
        is_fact = answer.confidence is Confidence.RESOLVED
        if is_fact:
            counts["fact right" if right else "fact wrong"] += 1
        elif ids:
            counts["maybe" if right else "missed"] += 1
        counts["missed"] += is_fact and bool(ids) and not right
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("index", type=Path)
    options = parser.parse_args()
    truth = Truth(options.project, options.index)
    store = Store(options.project)
    store.sync()
    with store.snapshot() as snapshot:
        counts = compare(snapshot, truth)
    store.close()
    uses = counts["fact right"] + counts["maybe"] + counts["missed"]
    for kind in ("fact right", "maybe", "missed"):
        print(f"{kind:<12}{counts[kind]:>8}{counts[kind] / uses:>8.1%}")
    facts = counts["fact right"] + counts["fact wrong"]
    print(f"{'fact wrong':<12}{counts['fact wrong']:>8}{counts['fact wrong'] / facts:>8.2%} of facts")


if __name__ == "__main__":
    main()
