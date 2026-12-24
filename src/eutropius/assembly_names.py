"""What a name in assembly means, and which Rust declarations stand for a label."""

from __future__ import annotations

from collections.abc import Iterator
from functools import cached_property
from pathlib import PurePosixPath

from .assembly import GLOBAL, MACRO
from .model import (
    EXTERN,
    STAR,
    Answer,
    File,
    Language,
    Ref,
    RefKind,
    Symbol,
    SymbolKind,
)
from .store import Snapshot

ASSEMBLY = frozenset({Language.ASSEMBLY, Language.INTEL_ASSEMBLY})


class AssemblyNames:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot

    def resolve(self, ref: Ref) -> Answer:
        """The file itself, then what it includes, then what other files export."""
        if ref.kind is RefKind.TEXT:
            return Answer((), True)
        for name in _spellings(ref.name):
            named = [
                s for s in self.snapshot.symbols_named(name)
                if s.file.language in ASSEMBLY and (ref.receiver != MACRO or _is_macro(s))
            ]
            own = [s for s in named if s.file.id == ref.file.id]
            inner = [s for s in own if s.parent_id is not None and s.parent_id == ref.symbol_id]
            if found := inner or own:
                return _answer(found)
            joined = self._joined(ref.file)
            if found := [s for s in named if s.file.id in joined]:
                return _answer(found)
            if exported := [s for s in named if is_exported(s)]:
                folder = PurePosixPath(ref.file.path).parent
                near = [s for s in exported if PurePosixPath(s.file.path).parent == folder]
                return _answer(near or exported)
            if ref.receiver != MACRO and (functions := self._rust(name, is_declared=False)):
                return _answer(functions)
        return Answer((), True)

    def declarations(self, label: Symbol) -> list[Symbol]:
        """`extern` functions of Rust that the linker joins with a label."""
        if label.file.language not in ASSEMBLY or not is_exported(label):
            return []
        return [f for name in _spellings(label.name) for f in self._rust(name, is_declared=True)]

    def definitions(self, declared: Symbol) -> list[Symbol]:
        """The labels, one for every processor, behind an `extern` function of Rust."""
        if declared.file.language is not Language.RUST or not declared.signature.startswith(EXTERN):
            return []
        return self._exported(declared.name)

    def passed_on(self, ref: Ref) -> Answer:
        """A Rust name that nothing defines. A macro can turn it into the name of a label."""
        is_plain = ref.receiver is None or ref.file.language is Language.CPP and "::" not in ref.receiver
        if not is_plain or ref.kind not in {RefKind.CALL, RefKind.VALUE}:
            return Answer((), True)
        if ref.file.language is Language.CPP:
            found = self._exported(ref.name) if ref.receiver is None or ref.receiver.startswith('["c"') else []
            return Answer(tuple(found), True)
        return Answer(tuple(self._exported(ref.name)), False)

    def _exported(self, name: str) -> list[Symbol]:
        return [
            s
            for spelled in (name, f"_{name}")
            for s in self.snapshot.symbols_named(spelled)
            if s.file.language in ASSEMBLY and is_exported(s)
        ]

    def _rust(self, name: str, *, is_declared: bool) -> list[Symbol]:
        return [
            s for s in self.snapshot.symbols_named(name)
            if s.file.language is Language.RUST
            and s.kind is SymbolKind.FUNCTION
            and (s.signature.startswith(EXTERN) if is_declared else "no_mangle" in s.signature)
        ]

    def _joined(self, file: File) -> set[int]:
        """Files that end up in one text with `file`: what it includes, and what includes it."""
        seen = {file.id}
        for links in (self._includes, self._included_by):
            pending = [file.id]
            while pending:
                for other in links.get(pending.pop(), ()):
                    if other not in seen:
                        seen.add(other)
                        pending.append(other)
        return seen

    @cached_property
    def _includes(self) -> dict[int, set[int]]:
        found: dict[int, set[int]] = {}
        for file in self.snapshot.files.values():
            if file.language in ASSEMBLY:
                for fact in self.snapshot.imports(file, STAR):
                    found.setdefault(file.id, set()).update(f.id for f in self._files(file, fact.module))
        return found

    @cached_property
    def _included_by(self) -> dict[int, set[int]]:
        found: dict[int, set[int]] = {}
        for file, others in self._includes.items():
            for other in others:
                found.setdefault(other, set()).add(file)
        return found

    def _files(self, file: File, written: str) -> Iterator[File]:
        path = PurePosixPath(written.replace("\\", "/"))
        beside = self.snapshot.files.get(str(PurePosixPath(file.path).parent / path))
        if beside:
            yield beside
            return
        ending = "/".join(part for part in path.parts if part not in {".", ".."})
        for other in self.snapshot.files.values():
            if other.language in ASSEMBLY and f"/{other.path}".endswith(f"/{ending}"):
                yield other


def is_exported(symbol: Symbol) -> bool:
    return symbol.signature.startswith(GLOBAL)


def _is_macro(symbol: Symbol) -> bool:
    return symbol.kind is SymbolKind.FUNCTION and not symbol.signature.rstrip().endswith(":")


def _spellings(name: str) -> tuple[str, ...]:
    """macOS puts `_` before every name that comes from another language."""
    return (name, name[1:]) if name.startswith("_") and len(name) > 1 else (name,)


def _answer(found: list[Symbol]) -> Answer:
    return Answer(tuple(found), len(found) < 2)
