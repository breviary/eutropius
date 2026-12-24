"""Compare with what clang says every name in a C or C++ project means.

    uv run --with libclang python bench/libclang.py PROJECT [-I FOLDER ...] [-- CLANG_ARGUMENT ...]

Every source file is parsed as the compiler would. A reference is one line that uses one function,
method, class, constant or global variable of the project. Uses that only exist after a macro is
expanded, and operators written as signs, are left out.
"""

from __future__ import annotations

import argparse
import random
import re
import shlex
import sys
from collections import Counter, defaultdict
from pathlib import Path

from clang.cindex import (
    Config,
    CursorKind,
    Index,
    TranslationUnit,
    TranslationUnitLoadError,
)

from eutropius.model import Confidence, Language, RefKind, Symbol
from eutropius.resolve import Resolver
from eutropius.store import Store

Use = tuple[str, int, str]
"""File, line and name."""
USES = {
    CursorKind.DECL_REF_EXPR, CursorKind.MEMBER_REF_EXPR, CursorKind.TYPE_REF,
    CursorKind.TEMPLATE_REF, CursorKind.OVERLOADED_DECL_REF, CursorKind.CALL_EXPR,
}
THINGS = {
    CursorKind.FUNCTION_DECL, CursorKind.CXX_METHOD, CursorKind.FUNCTION_TEMPLATE,
    CursorKind.CLASS_DECL, CursorKind.STRUCT_DECL, CursorKind.UNION_DECL, CursorKind.ENUM_DECL,
    CursorKind.CLASS_TEMPLATE, CursorKind.TYPEDEF_DECL, CursorKind.TYPE_ALIAS_DECL,
    CursorKind.ENUM_CONSTANT_DECL, CursorKind.VAR_DECL,
}
FUNCTIONS = {CursorKind.FUNCTION_DECL, CursorKind.CXX_METHOD, CursorKind.FUNCTION_TEMPLATE}


def parent_names(cursor) -> str:
    names = []
    while cursor is not None and cursor.kind != CursorKind.TRANSLATION_UNIT:
        if cursor.spelling and "(" not in cursor.spelling:
            names.append(cursor.spelling)
        cursor = cursor.semantic_parent
    return ".".join(reversed(names))


def is_local(cursor) -> bool:
    parent = cursor.semantic_parent
    return cursor.kind == CursorKind.VAR_DECL and parent is not None and parent.kind in {
        *FUNCTIONS, CursorKind.CONSTRUCTOR, CursorKind.DESTRUCTOR, CursorKind.LAMBDA_EXPR,
    }


class Truth:
    def __init__(self, root: Path, arguments: list[str]) -> None:
        self.root = root.resolve()
        self.arguments = arguments
        self.uses: dict[Use, set[tuple[str, int]]] = defaultdict(set)
        self.places: dict[str, set[tuple[str, int]]] = defaultdict(set)
        """Clang's identifier of a thing -> where it is declared or defined."""
        self.targets: dict[Use, set[str]] = defaultdict(set)
        self.same: dict[str, str] = {}
        """A `typedef` -> the thing of the same name behind it."""
        self.paths: dict[str, str | None] = {}
        self.lines: dict[str, list[str]] = {}
        self.errors = 0

    def relative(self, name: str) -> str | None:
        if name not in self.paths:
            path = Path(name).resolve()
            inside = path.is_relative_to(self.root)
            self.paths[name] = path.relative_to(self.root).as_posix() if inside else None
        return self.paths[name]

    def read(self, path: Path) -> None:
        options = TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD
        try:
            unit = Index.create().parse(str(path), args=self.arguments, options=options)
        except TranslationUnitLoadError:
            self.errors += 1
            return
        if not self.errors:
            for found in [d for d in unit.diagnostics if d.severity >= 3][:2]:
                print("clang:", found.spelling, file=sys.stderr)
        self.errors += sum(d.severity >= 3 for d in unit.diagnostics)
        pending = [unit.cursor]
        while pending:
            cursor = pending.pop()
            where = cursor.location.file
            if where is not None and self.relative(where.name) is None:
                continue
            children = list(cursor.get_children())
            owner = cursor.semantic_parent
            if owner and cursor.lexical_parent and owner != cursor.lexical_parent:
                # `Shape` of `double Shape::area() {`
                children = [
                    c for c in children
                    if c.kind != CursorKind.TYPE_REF or c.referenced != owner
                ]
            pending += children
            if where is None:
                continue
            if cursor.kind in THINGS:
                self.places[cursor.get_usr()].add((self.relative(where.name), cursor.location.line))
            elif cursor.kind in USES:
                self.use(cursor)

    def use(self, cursor) -> None:
        target = cursor.referenced
        if target is None or target.kind not in THINGS or is_local(target):
            return
        if target.location.file is None or self.relative(target.location.file.name) is None:
            return
        if target.kind in FUNCTIONS and target.spelling.startswith("operator"):
            return
        path = self.relative(cursor.location.file.name)
        line = cursor.location.line
        if path not in self.lines:
            self.lines[path] = (self.root / path).read_text("utf-8", "replace").split("\n")
        name = target.spelling
        written = self.lines[path][line - 1] if line <= len(self.lines[path]) else ""
        if name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", written[max(cursor.location.column - 1, 0) :]):
            key = target.get_usr()
            self.targets[path, line, name].add(key)
            self.places[key].add((self.relative(target.location.file.name), target.location.line))
            if target.kind == CursorKind.TYPEDEF_DECL:
                behind = target.underlying_typedef_type.get_declaration()
                if behind.spelling == name:  # `typedef struct State State;`
                    self.same[key] = behind.get_usr()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("-I", dest="include", action="append", default=[])
    parser.add_argument("--only", default="")
    parser.add_argument("--library", help="libclang to use, if the headers need a newer one")
    parser.add_argument("--show", type=int, default=0)
    own, _, passed = shlex.join(sys.argv[1:]).partition(" -- ")
    options = parser.parse_args(shlex.split(own))
    root = options.project.resolve()
    if options.library:
        Config.set_library_file(options.library)
    truth = Truth(root, [*(f"-I{root / folder}" for folder in options.include), *passed.split()])
    store = Store(root)
    store.sync()
    count: Counter[str] = Counter()
    examples: dict[str, list[str]] = defaultdict(list)
    with store.snapshot() as snapshot:
        for path, file in snapshot.files.items():
            is_source = Path(path).suffix.lower() in {".c", ".cc", ".cpp", ".cxx"}
            if file.language is Language.CPP and is_source and path.startswith(options.only):
                truth.read(root / path)
        resolver = Resolver(snapshot)
        found: dict[Use, dict[Confidence, list[Symbol]]] = defaultdict(lambda: defaultdict(list))
        for name in {name for _, _, name in truth.targets}:
            for ref in snapshot.refs_named(name):
                if ref.kind is not RefKind.TEXT:
                    resolution = resolver.resolve(ref)
                    use = (ref.file.path, ref.line, name)
                    found[use][resolution.confidence] += resolution.targets
        for use, keys in truth.targets.items():
            keys = keys | {truth.same[key] for key in keys if key in truth.same}
            places = {place for key in keys for place in truth.places[key]}

            def is_right(symbol: Symbol, places: set[tuple[str, int]] = places) -> bool:
                return any(
                    path == symbol.file.path and symbol.start_line <= line <= symbol.end_line
                    for path, line in places
                )

            facts, guesses = found[use][Confidence.RESOLVED], found[use][Confidence.GUESS]
            if any(map(is_right, facts)):
                verdict = "fact right"
            elif any(map(is_right, guesses)):
                verdict = "maybe"
            else:
                verdict = "missed"
            count[verdict] += 1
            right = {s.address for s in facts if is_right(s)}
            # `T& at()` and `const T& at() const` are one address.
            if any(s.address not in right for s in facts):
                count["fact wrong"] += 1
                examples["fact wrong"].append(describe(use, places, facts, truth))
            if verdict != "fact right":
                examples[verdict].append(describe(use, places, facts + guesses, truth))
    store.close()
    total = count["fact right"] + count["maybe"] + count["missed"]
    print(f"uses {total}, errors of clang {truth.errors}")
    for verdict in ("fact right", "maybe", "missed"):
        print(f"{verdict:12} {count[verdict]:6} {count[verdict] / total:7.1%}")
    stated = count["fact right"] + count["fact wrong"]
    print(f"{'fact wrong':12} {count['fact wrong']:6} {count['fact wrong'] / stated:7.2%} of facts")
    random.seed(1)
    for verdict, lines in examples.items():
        for line in random.sample(lines, min(options.show, len(lines))):
            print(verdict, "|", line)


def describe(use: Use, places: set, found: list[Symbol], truth: Truth) -> str:
    path, line, name = use
    ours = {f"{s.file.path}:{s.start_line}" for s in found}
    code = truth.lines[path][line - 1].strip()[:110]
    return f"{path}:{line} {name} is {sorted(places)[:2]} not {sorted(ours)[:3]}: {code}"


if __name__ == "__main__":
    main()
