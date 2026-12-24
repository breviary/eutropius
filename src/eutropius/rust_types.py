"""What a Rust reference points at: paths through modules, methods through types.

Types are followed, not checked. A type from outside the project is known by name and by its
arguments only, so `items.iter().next().unwrap()` stays "something made of an Item", and a method
that `Item` has is taken to be that one.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from functools import cache, cached_property
from pathlib import PurePosixPath

from .model import (
    RETURN,
    STAR,
    Answer,
    File,
    ImportFact,
    Language,
    Ref,
    RefKind,
    Symbol,
    SymbolKind,
)
from .rust import (
    MACRO,
    MACRO_USE,
    MODULE,
    PARAMETERS,
    PATH_ROOTS,
    SELF_TYPE,
    TESTS,
    Expression,
    associated,
    parameter,
)
from .store import Snapshot

DEREF = frozenset(
    {"Box", "Rc", "Arc", "Cow", "Pin", "Ref", "RefMut", "MutexGuard", "RwLockReadGuard"}
    | {"RwLockWriteGuard", "ManuallyDrop", "LazyLock", "LazyCell"}
)
"""Outside types whose value is used as if it were the value inside."""
PLAIN = frozenset(
    {"str", "String", "char", "bool", "()", "Path", "PathBuf", "OsStr", "OsString", "f32", "f64"}
    | {f"{sign}{size}" for sign in "iu" for size in ("8", "16", "32", "64", "128", "size")}
)
"""Outside types that hold nothing else."""
DEPTH = 60
"""Nesting of expressions and types to follow. Beyond it lies recursion."""


@dataclass(frozen=True, slots=True)
class Module:
    file: File
    symbol: Symbol | None = None
    """An inline module. None: the file."""


Entity = Module | Symbol
Seen = set[tuple[int, int | None, str, bool]]
"""Names being looked up, because modules can import from each other in circles."""


@dataclass(frozen=True, slots=True)
class Type:
    name: str
    symbol: Symbol | None = None
    """None: a type from outside the project."""
    arguments: tuple[Type | None, ...] = ()
    """None: unknown."""

    @property
    def is_known(self) -> bool:
        """Whether no type inside it is hidden from us."""
        if self.symbol is None and not self.arguments and self.name not in PLAIN:
            return False
        return all(a is not None and a.is_known for a in self.arguments)

    def mentions(self) -> Iterator[Type]:
        """The project types in it, outermost first."""
        if self.symbol:
            yield self
        for argument in self.arguments:
            if argument:
                yield from argument.mentions()


LOOSE = "~"
"""Name of a type that is only known to be made of its arguments."""
EITHER = "+"
"""Name of a type that has the members of all its arguments, as in `impl Read + Seek`."""
UNIT = Type("()")


@dataclass(frozen=True, slots=True)
class Place:
    """Where something is written, which decides what the names in it mean."""

    file: File
    scope: int | None
    myself: Type | None = None
    given: tuple[tuple[str, Type | None], ...] = field(default=())
    """Type parameters with the types they stand for."""
    line: int | None = None
    """Items inside a block are visible only there."""


NOTHING = Answer((), True)


class RustTypes:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        # A snapshot does not change, and types ask it the same things over and over.
        self.symbols_in = cache(snapshot.symbols_in)
        self.symbols_named = cache(snapshot.symbols_named)
        self.refs_named = cache(snapshot.refs_named)
        self.imports = cache(snapshot.imports)
        self.aliases_of = cache(snapshot.aliases_of)
        self.bindings = cache(snapshot.bindings)
        self.bases = cache(snapshot.bases)
        self._symbols: dict[int, Symbol] = {}
        self._impls: dict[int, list[Symbol]] = {}
        self._values: dict[tuple[int, int | None, int | None, str], Type | None] = {}
        self._evaluating: set[tuple[int, int | None, int | None, str]] = set()
        self._finding_impls: set[int] = set()
        self._depth = 0
        self._cuts = 0
        """How often a circle or the depth limit ended a search: such answers are not kept."""

    # -- references --------------------------------------------------------

    def resolve(self, ref: Ref) -> Answer:
        place = Place(ref.file, ref.symbol_id, line=ref.line)
        if ref.receiver == MACRO:
            return self._macro(ref)
        if ref.receiver and ref.receiver.startswith('["'):
            return self._method(place, json.loads(ref.receiver), ref.name)
        path = [*(ref.receiver.split("::") if ref.receiver else ()), ref.name]
        wants_value = ref.kind in {RefKind.CALL, RefKind.VALUE}
        found = self._path(place, path, wants_value=wants_value)
        if not wants_value:
            found = [entity for entity in found if not _is_function(entity)]
        targets = tuple(e for e in found if isinstance(e, Symbol))
        return Answer(targets, len(targets) < 2)

    def _macro(self, ref: Ref) -> Answer:
        """The scope of `macro_rules!` follows the text: what comes later, submodules included."""
        macros = [s for s in self._named(ref.name) if _is_macro(s)]
        near = [
            s for s in macros
            if s.file.id == ref.file.id and s.start_line <= ref.line and self._sees(ref, s)
        ]
        if near:
            return Answer((near[-1],), True)
        above = {file.id for file in self._ancestors(ref.file)}
        aliases = {fact.name for fact in self.imports(ref.file, ref.name)}
        found = [
            s for s in macros
            if s.file.id != ref.file.id
            and (
                s.file.id in above
                or "macro_export" in s.signature.partition("macro_rules!")[0]
                or s.file.id in self._macro_files
                or s.name in aliases
            )
        ]
        crate = self._crate(ref.file)
        mine = [s for s in found if self._crate(s.file) == crate]
        if aliases and not mine and not self._is_ours(ref):
            return NOTHING
        if mine or aliases:
            return Answer(tuple(mine or found), len(mine or found) < 2)
        # Of another crate: only a guess, because the standard library has macros by many names.
        return Answer(tuple(s for s in found if "macro_export" in s.signature), False)

    def _is_ours(self, ref: Ref) -> bool:
        """Whether an import of this name starts at one of our crates."""
        roots = {fact.module.partition("::")[0] for fact in self.imports(ref.file, ref.name)}
        return bool(roots & (self._crates.keys() | {"crate", "self", "super"}))

    def _sees(self, ref: Ref, macro: Symbol) -> bool:
        around = {s.id for s in self._scopes(ref.symbol_id)}
        return macro.parent_id is None or macro.parent_id in around

    def _ancestors(self, file: File) -> Iterator[File]:
        seen: set[int] = set()
        while (above := self._parents.get(file.id)) and file.id not in seen:
            seen.add(file.id)
            file = above.file
            yield file

    @cached_property
    def _macro_files(self) -> set[int]:
        return self._marked(MACRO_USE)

    def _marked(self, mark: str) -> set[int]:
        """Files behind `#[macro_use] mod name;` or `#[cfg(test)] mod name;`."""
        children = (
            self._child(Module(file), fact.alias, replace(fact, name=None))
            for file, fact in self.snapshot.imports_from(mark)
        )
        return {child.id for child in children if child}

    @cached_property
    def test_files(self) -> set[int]:
        """Files that only tests are built from, with the modules below them."""
        folders = tuple(f"{p.folder}/tests/".lstrip("/") for p in self.snapshot.packages if p.is_crate)
        roots = self._marked(TESTS)
        return {
            file.id
            for file in self.snapshot.files.values()
            if file.language is Language.RUST
            and (
                file.path.startswith(folders)
                or file.id in roots
                or any(above.id in roots for above in self._ancestors(file))
            )
        }

    def _method(self, place: Place, value: Expression, name: str) -> Answer:
        kind = self._value(place, value)
        if kind:
            for owner in self._owners(kind):
                if found := self._members(owner, name):
                    methods = tuple(s for s in found if s.kind is SymbolKind.METHOD)
                    return Answer(methods, len(methods) < 2)
        if kind and not kind.symbol and (added := self._added(kind.name, name)):
            return Answer(added, len(added) < 2)
        if kind and not kind.symbol:
            # `Lazy<Settings>` may give access to what is inside. Other outside types do not.
            for inside in kind.mentions():
                if found := [m for m in self._members(inside, name) if m.kind is SymbolKind.METHOD]:
                    return Answer(tuple(found), False)
        named = [s for s in self._named(name) if s.kind is SymbolKind.METHOD]
        if kind and (kind.is_known or kind.symbol):
            # The type does not have it. A trait of ours can still add it to any type.
            named = [s for s in named if self._is_trait(self._parent(s))]
        return Answer(tuple(named), False) if named else NOTHING

    def _named(self, name: str) -> list[Symbol]:
        return [s for s in self.symbols_named(name) if s.file.language is Language.RUST]

    def _parent(self, symbol: Symbol) -> Symbol | None:
        return self._symbol(symbol.parent_id) if symbol.parent_id is not None else None

    def _symbol(self, symbol_id: int) -> Symbol:
        if symbol_id not in self._symbols:
            self._symbols[symbol_id] = self.snapshot.symbol(symbol_id)
        return self._symbols[symbol_id]

    @staticmethod
    def _is_trait(symbol: Symbol | None) -> bool:
        return bool(symbol) and "trait" in symbol.signature.partition(symbol.name)[0].split()

    def _scopes(self, scope: int | None) -> Iterator[Symbol]:
        while scope is not None:
            symbol = self._symbol(scope)
            yield symbol
            scope = symbol.parent_id

    # -- members -----------------------------------------------------------

    def _owners(self, kind: Type) -> Iterator[Type]:
        """The project types whose members `kind` has, in the order Rust tries them."""
        if kind.symbol:
            yield kind
            for block in self.impls(kind.symbol):
                for written in self._written(block, associated("Target")):
                    if inner := self._type(Place(block.file, block.id, kind), written):
                        yield from self._owners(inner)
        elif kind.name in DEREF and kind.arguments:
            if kind.arguments[0]:
                yield from self._owners(kind.arguments[0])
        elif kind.name == EITHER:
            for argument in kind.arguments:
                if argument:
                    yield from self._owners(argument)
        elif kind.name == LOOSE:
            for argument in kind.arguments:
                if argument:
                    yield from self._owners(argument)
                    if argument.arguments:
                        yield from self._owners(_loose(argument.arguments))

    def _members(self, kind: Type, name: str) -> list[Symbol]:
        """Members called `name`: its own, then those that its traits provide."""
        symbol = kind.symbol
        if symbol is None:
            return []
        if own := self.symbols_in(symbol.file, name, symbol.id):
            return own
        blocks = self.impls(symbol)
        found = [
            (bool(self.bases(block)), member)
            for block in blocks
            for member in self.symbols_in(block.file, name, block.id)
        ]
        if found:
            first = min(from_trait for from_trait, _ in found)
            return [member for from_trait, member in found if from_trait == first]
        for block in (symbol, *blocks):
            for trait in self._traits(block, set()):
                if provided := self.symbols_in(trait.file, name, trait.id):
                    return provided
        return []

    def _added(self, kind: str, name: str) -> tuple[Symbol, ...]:
        """Members that `impl OurTrait for Vec<u8>` adds to a type from outside."""
        added: list[Symbol] = []
        for ref in self.refs_named(kind):
            if ref.kind is not RefKind.IMPLEMENT or ref.symbol_id is None:
                continue
            if self.resolve(ref).targets:
                continue
            block = self._symbol(ref.symbol_id)
            traits = list(self._traits(block, set()))
            for owner in (block, *traits):
                if found := self.symbols_in(owner.file, name, owner.id):
                    added += found if traits else ()  # `impl From<Ours> for Theirs` is one of many
                    break
        return tuple(dict.fromkeys(added))

    def _traits(self, symbol: Symbol, seen: set[int]) -> Iterator[Symbol]:
        for base in self.bases(symbol):
            for trait in self.resolve(base).targets:
                if trait.id not in seen and trait.kind is SymbolKind.CLASS:
                    seen.add(trait.id)
                    yield trait
                    yield from self._traits(trait, seen)

    def impls(self, symbol: Symbol) -> list[Symbol]:
        """The `impl` blocks of a type."""
        if symbol.id in self._finding_impls:
            self._cuts += 1
        elif symbol.id not in self._impls:
            self._impls[symbol.id] = []
            self._finding_impls.add(symbol.id)
            names = {symbol.name} | self.aliases_of(symbol.name)
            self._impls[symbol.id] = [
                self._symbol(ref.symbol_id)
                for name in sorted(names)
                for ref in self.refs_named(name)
                if ref.kind is RefKind.IMPLEMENT
                and ref.symbol_id is not None
                and symbol in self.resolve(ref).targets
            ]
            self._finding_impls.discard(symbol.id)
        return self._impls[symbol.id]

    def _written(self, symbol: Symbol, variable: str) -> list[str]:
        return [
            b.types[0]
            for b in self.bindings(symbol.file, variable)
            if b.scope == symbol.id
        ]

    # -- values ------------------------------------------------------------

    def _value(self, place: Place, value: Expression) -> Type | None:
        key = (place.file.id, place.scope, place.line, json.dumps(value))
        if key in self._values:
            return self._values[key]
        if key in self._evaluating or self._depth > DEPTH:
            self._cuts += 1
            return None
        cuts = self._cuts
        self._evaluating.add(key)
        self._depth += 1
        try:
            found = self._evaluate(place, value)
        finally:
            self._depth -= 1
            self._evaluating.discard(key)
        if not self._depth or cuts == self._cuts:
            self._values[key] = found
        return found

    def _evaluate(self, place: Place, value: Expression) -> Type | None:
        match value:
            case ["v", number]:
                return self._variable(place, f"v{number}")
            case ["s"]:
                return self._myself(place)
            case ["t", written]:
                return self._type(place, str(written)) if written else None
            case ["p", path]:
                return self._constant(place, str(path).split("::"))
            case ["f", inner, name]:
                kind = self._value(place, inner)
                return self._field(kind, str(name)) if kind else None
            case ["m", inner, name, results, written, given]:
                return self._returned(place, inner, str(name), results, written, given)
            case ["c", ["p", path], given, written]:
                return self._called(place, str(path).split("::"), given, written)
            case ["c", called, _, _]:
                kind = self._value(place, called)
                return _loosen(kind) if kind and not kind.symbol else None
            case ["l", inner]:
                kind = self._value(place, inner)
                return self._inside(kind, "Output") if kind else None
            case ["i", inner]:
                kind = self._value(place, inner)
                return self._inside(kind, "Item") if kind else None
            case ["e", path, name, inner]:
                return self._taken(place, str(path), str(name), inner)
            case ["o", *options]:
                kinds = [self._value(place, option) for option in options]
                return max(filter(None, kinds), key=_weight, default=None)
        return None

    def _variable(self, place: Place, variable: str) -> Type | None:
        bindings = self.bindings(place.file, variable)
        kinds = [self._value(replace(place, scope=b.scope), json.loads(b.types[0])) for b in bindings]
        kind = max(filter(None, kinds), key=_weight, default=None)
        if kind and not kind.symbol and not kind.is_known:
            contents = [
                self._value(replace(place, scope=b.scope), json.loads(b.types[0]))
                for b in self.bindings(place.file, variable + "+")
            ]
            if found := tuple(c for c in contents if c):
                known = (*filter(None, kind.arguments), *found)
                return _loose(known) if kind.name == LOOSE else Type(kind.name, None, known)
        return kind

    def _myself(self, place: Place) -> Type | None:
        """What `self` and `Self` are."""
        if place.myself:
            return place.myself
        for symbol in self._scopes(place.scope):
            if symbol.kind is SymbolKind.IMPL:
                for written in self._written(symbol, SELF_TYPE):
                    return self._type(Place(symbol.file, symbol.id), written)
            if symbol.kind is SymbolKind.CLASS:
                return Type(symbol.name, symbol)
        return None

    def _constant(self, place: Place, path: list[str]) -> Type | None:
        for entity in self._path(place, path, wants_value=True):
            if isinstance(entity, Symbol):
                return self._result(entity, None, ())
        return None

    def _result(
        self, symbol: Symbol, owner: Type | None, given: tuple[tuple[str, Type | None], ...]
    ) -> Type | None:
        """The type of a constant, a variant or a type itself, or what a function returns."""
        if symbol.kind is SymbolKind.CLASS:
            return Type(symbol.name, symbol)
        parent = self._parent(symbol)
        if symbol.kind is SymbolKind.VARIABLE and parent and parent.kind is SymbolKind.CLASS:
            if not self._is_trait(parent):
                return owner or Type(parent.name, parent)
        place = Place(symbol.file, symbol.id, owner, (*given, *self._given(parent, owner)))
        for written in self._written(symbol, RETURN):
            return self._type(place, written)
        return None

    def _given(
        self, block: Symbol | None, owner: Type | None
    ) -> tuple[tuple[str, Type | None], ...]:
        """Type parameters of an `impl` block, matched with the arguments of the type."""
        if not block or not owner or not owner.arguments:
            return ()
        if block.kind is SymbolKind.IMPL:
            names = next(iter(self._written(block, SELF_TYPE)), "").partition("<")[2].rstrip(">")
        else:
            names = next(iter(self._written(block, PARAMETERS)), "")
        return tuple(zip(names.split(","), owner.arguments, strict=False)) if names else ()

    def _returned(
        self, place: Place, inner: Expression, name: str, results: list[Expression],
        written: list[str], given: list[Expression],
    ) -> Type | None:
        kind = self._value(place, inner)
        if kind is None:
            return None
        turbofish = [self._type(place, w) for w in written if w != "_"]
        for owner in self._owners(kind):
            for member in self._members(owner, name):
                if member.kind is SymbolKind.METHOD:
                    return self._result(member, owner, ())
        # Outside code hands back something made of what it got.
        made = [self._value(place, result) for result in results]
        others = [self._value(place, argument) for argument in given]
        return _loose((*turbofish, *made, kind, *others))

    def _called(
        self, place: Place, path: list[str], given: list[Expression], written: list[str]
    ) -> Type | None:
        for entity in self._path(place, path, wants_value=True):
            if isinstance(entity, Symbol):
                owner = self._qualifier(place, path)
                return self._result(entity, owner, ())
        arguments = [self._value(place, g) for g in given]
        if len(path) > 1:
            owner = self._qualifier(place, path)
            if owner and owner.symbol:  # derived, such as `Shape::default()`
                return owner
            if owner and owner.name[:1].isupper():
                return Type(owner.name, None, tuple(arguments) or owner.arguments)
        turbofish = [self._type(place, w) for w in written if w != "_"]
        name = path[-1] if path[-1] in {"()", "[]"} or path[-1][:1].isupper() else LOOSE
        found = (*turbofish, *arguments)
        return _loose(found) if name == LOOSE else Type(name, None, found)

    def _qualifier(self, place: Place, path: list[str]) -> Type | None:
        """The type before the last part of a path: `Shape` in `Shape::new`."""
        if len(path) < 2:
            return None
        return self._type(place, "::".join(path[:-1]))

    def _field(self, kind: Type, name: str) -> Type | None:
        for owner in self._owners(kind):
            if owner.symbol:
                place = Place(
                    owner.symbol.file, owner.symbol.id, owner, self._given(owner.symbol, owner)
                )
                for written in self._written(owner.symbol, name):
                    return self._type(place, written)
        if kind.name == "()" and name.isdigit():
            return kind.arguments[int(name)] if int(name) < len(kind.arguments) else None
        return kind if kind.name == LOOSE else None

    def _taken(self, place: Place, path: str, name: str, inner: Expression) -> Type | None:
        for entity in self._path(place, path.split("::"), wants_value=False):
            if isinstance(entity, Symbol):
                kind = self._value(place, inner)
                owner = entity
                if entity.kind is SymbolKind.VARIABLE:
                    owner = self._parent(entity) or entity
                elif entity.kind is not SymbolKind.CLASS:
                    return self._field(kind, name) if kind else None
                mine = kind if kind and kind.symbol == owner else None
                scope = Place(entity.file, entity.id, mine, self._given(owner, mine))
                for written in self._written(entity, name):
                    return self._type(scope, written)
                return None
        kind = self._value(place, inner)
        if kind and kind.name == "Result" and len(kind.arguments) == 2:
            return kind.arguments[path == "Err"]
        return self._inside(kind, "") if kind else None

    def _inside(self, kind: Type, item: str) -> Type | None:
        """What indexing, iterating, `?` or a pattern gets out of a value."""
        if kind.name in DEREF and kind.arguments and kind.arguments[0]:
            return self._inside(kind.arguments[0], item)
        if kind.symbol:
            blocks = self.impls(kind.symbol)
            for block in (kind.symbol, *blocks):
                for written in self._written(block, associated(item)):
                    place = Place(block.file, block.id, kind, self._given(block, kind))
                    return self._type(place, written)
            return None
        if kind.name == LOOSE:
            return kind
        # A closure given to a `Result` gets the value or the error.
        if len(kind.arguments) == 1 or (kind.name == "Result" and item != "Output"):
            return kind.arguments[0] if kind.arguments else None
        return _loosen(kind)

    # -- written types -----------------------------------------------------

    def _type(self, place: Place, written: str) -> Type | None:
        if self._depth > DEPTH:
            self._cuts += 1
            return None
        self._depth += 1
        try:
            parts = _split(written, "+")
            if len(parts) > 1:
                return Type(EITHER, None, tuple(self._type(place, part) for part in parts))
            if written.startswith(("(", "[")):
                name = "()" if written[0] == "(" else "[]"
                inside = [p for p in _split(written[1:-1], ",") if p]
                return Type(name, None, tuple(self._type(place, part) for part in inside))
            head, _, rest = written.partition("<")
            arguments = tuple(self._type(place, p) for p in _split(rest[:-1], ",") if rest)
            return self._written_name(place, head.split("::"), arguments)
        finally:
            self._depth -= 1

    def _written_name(
        self, place: Place, path: list[str], arguments: tuple[Type | None, ...]
    ) -> Type | None:
        first = path[0]
        if first in {"_", ""}:
            return None
        if path == ["Self"]:
            return self._myself(place)
        if len(path) == 1:
            for name, kind in place.given:
                if name == first and kind:
                    return kind
            for symbol in self._scopes(place.scope):
                if limits := self._written(symbol, parameter(first)):
                    known = [self._type(Place(symbol.file, symbol.id), w) for w in limits if w != "_"]
                    return Type(EITHER, None, tuple(known)) if known else None
        for entity in self._path(place, path, wants_value=False):
            if isinstance(entity, Module):
                return None
            if entity.kind is SymbolKind.TYPE:
                names = next(iter(self._written(entity, PARAMETERS)), "").split(",")
                given = tuple(zip(names, arguments, strict=False))
                return self._result(entity, None, given)
            if entity.kind is SymbolKind.CLASS:
                return Type(entity.name, entity, arguments)
            return self._result(entity, None, ())
        if len(path) > 1:
            before = self._written_name(place, path[:-1], ())
            if before and (found := self._associated(before, path[-1])):
                return found
            if first in PATH_ROOTS or (before and before.symbol):
                return None
        return Type(path[-1], None, arguments)

    def _associated(self, kind: Type, name: str) -> Type | None:
        """`Item` in `<Lines as Iterator>::Item`."""
        for owner in self._owners(kind):
            if owner.symbol:
                traits = self._traits(owner.symbol, set())
                for block in (owner.symbol, *self.impls(owner.symbol), *traits):
                    for written in self._written(block, associated(name)):
                        if written != "_":
                            return self._type(Place(block.file, block.id, owner), written)
        return None

    # -- paths -------------------------------------------------------------

    def _path(self, place: Place, path: list[str], *, wants_value: bool) -> list[Entity]:
        if self._depth > DEPTH:
            self._cuts += 1
            return []
        self._depth += 1
        try:
            here = self._module_of(place)
            first, *rest = path
            found = self._first(place, here, first, wants_value=wants_value and not rest)
            if wants_value and not rest and found and isinstance(found[0], Module):
                found = []
            if rest and any(_is_function(entity) for entity in found):
                found = []  # a crate or a module by the name of a function
            for position, name in enumerate(rest):
                is_last = position == len(rest) - 1
                following: list[Entity] = []
                for before in found:
                    following = self._step(
                        before, name, wants_value=wants_value and is_last, is_last=is_last
                    )
                    if following:
                        break
                found = following
            return found or self._outside(path)
        finally:
            self._depth -= 1

    def _first(
        self, place: Place, here: Module, name: str, *, wants_value: bool
    ) -> list[Entity]:
        match name:
            case "crate":
                return [Module(self._crate(place.file))]
            case "self":
                return [self._module_of(Place(here.file, here.symbol.id))] if here.symbol else [here]
            case "super":
                return [above] if (above := self._above(here)) else []
            case "Self":
                myself = self._myself(place)
                owners = self._owners(myself) if myself else ()
                return [owner.symbol for owner in owners if owner.symbol]
        for symbol in self._scopes(place.scope):
            if symbol.kind in {SymbolKind.FUNCTION, SymbolKind.METHOD}:
                if inner := self.symbols_in(place.file, name, symbol.id, place.line):
                    return inner[-1:]
                found = self._in_module(
                    Module(place.file, symbol), name, set(), wants_value=wants_value,
                    line=place.line,
                )
                if found is None:
                    return []
                if found:
                    return found
            if limits := self._written(symbol, parameter(name)):
                kinds = [self._type(Place(symbol.file, symbol.id), w) for w in limits if w != "_"]
                return [o.symbol for k in kinds if k for o in self._owners(k) if o.symbol]
        found = self._in_module(here, name, set(), wants_value=wants_value, line=place.line)
        if found or found is None:
            return found or []
        root = self._crates.get(name)
        return [Module(root)] if root else []

    def _step(
        self, before: Entity, name: str, *, wants_value: bool, is_last: bool = False
    ) -> list[Entity]:
        if isinstance(before, Symbol) and before.kind is SymbolKind.MODULE:
            before = Module(before.file, before)
        if isinstance(before, Module):
            if name == "super":
                return [above] if (above := self._above(before)) else []
            if name == "self":
                return [before]
            return self._in_module(before, name, set(), wants_value=wants_value) or []
        if before.kind is SymbolKind.TYPE:
            kind = self._result(before, None, ())
        else:
            kind = Type(before.name, before)
        if kind:
            for owner in self._owners(kind):
                if found := self._members(owner, name):
                    return list(found)
            # `Self::Item` leads on to a type, but the name itself means the associated type.
            if not is_last and (inner := self._associated(kind, name)):
                return [owner.symbol for owner in self._owners(inner) if owner.symbol][:1]
        return []

    def _outside(self, path: list[str]) -> list[Entity]:
        return list(self._added(path[-2], path[-1])) if len(path) > 1 else []

    def _in_module(
        self, module: Module, name: str, seen: Seen, *,
        wants_value: bool, line: int | None = None,
    ) -> list[Entity] | None:
        """What `name` is in a module. None: it is imported from outside the project."""
        key = (module.file.id, module.symbol.id if module.symbol else None, name, wants_value)
        if key in seen:
            return []
        seen.add(key)
        parent = module.symbol.id if module.symbol else None
        values = {SymbolKind.FUNCTION, SymbolKind.VARIABLE}
        found = self.symbols_in(module.file, name, parent, line)
        own = [s for s in found if not _is_macro(s)]
        own.sort(key=lambda s: (s.kind in values) == wants_value)
        if own and (own[-1].kind in values) == wants_value:
            # Several in one place: `#[cfg(unix)]` and `#[cfg(windows)]` choose between them.
            return [s for s in own if (s.kind, s.visible_from) == (own[-1].kind, own[-1].visible_from)]
        prefix = f"{module.symbol.qualname.replace('.', '::')}::" if module.symbol else ""
        facts = self.imports(module.file, prefix + name)
        is_imported = False
        # A module and a function can share a name. Modules are declared, not imported.
        for fact in sorted(facts, key=lambda fact: (fact.module == MODULE) == wants_value):
            if fact.module in {MACRO_USE, TESTS}:
                continue
            if fact.module == MODULE:
                if child := self._child(module, prefix + name, fact):
                    return [Module(child)]
            else:
                is_imported = True
                if found := self._imported(module, fact, seen, wants_value=wants_value):
                    return found
        if is_imported and not own:
            return None
        for fact in self.imports(module.file, prefix + STAR):
            for source in self._imported_from(module, fact, seen):
                if isinstance(source, Module):
                    found = self._in_module(source, name, seen, wants_value=wants_value)
                else:
                    # `use Shape::*` brings the variants, not the methods.
                    found = [
                        e for e in self._step(source, name, wants_value=wants_value)
                        if isinstance(e, Symbol) and e.kind is not SymbolKind.METHOD
                    ]
                if found:
                    return found
        return list(own[-1:])

    def _imported(
        self, module: Module, fact: ImportFact, seen: Seen, *,
        wants_value: bool,
    ) -> list[Entity]:
        name = fact.name or ""
        if not fact.module:
            if name in {"crate", "self", "super"}:
                return self._first(Place(module.file, None), module, name, wants_value=False)
            if found := self._around(module, name, seen, wants_value=wants_value):
                return found
            root = self._crates.get(name)
            return [Module(root)] if root else []
        for source in self._imported_from(module, fact, seen):
            if isinstance(source, Module):
                return self._in_module(source, name, seen, wants_value=wants_value) or []
            return self._step(source, name, wants_value=wants_value)
        return []

    def _around(
        self, module: Module, name: str, seen: Seen, *, wants_value: bool
    ) -> list[Entity]:
        """A name in an import: from the functions around it, or from the module."""
        scopes: list[Module] = [
            Module(module.file, s)
            for s in (self._scopes(module.symbol.id) if module.symbol else ())
            if s.kind in {SymbolKind.FUNCTION, SymbolKind.METHOD}
        ]
        line = module.symbol.end_line if scopes and module.symbol else None
        inner = module.symbol.id if module.symbol else None
        for scope in (*scopes, self._module_of(Place(module.file, inner))):
            found = self._in_module(scope, name, seen, wants_value=wants_value, line=line)
            if found is None:
                return []
            if found:
                return [e for e in found if not _is_function(e) or wants_value]
        return []

    def _imported_from(
        self, module: Module, fact: ImportFact, seen: Seen
    ) -> list[Entity]:
        first, *rest = fact.module.split("::")
        if first in {"crate", "self", "super"}:
            found = self._first(Place(module.file, None), module, first, wants_value=False)
        else:
            found = self._around(module, first, set(seen), wants_value=False)
            if not found and (root := self._crates.get(first)):
                found = [Module(root)]
        for name in rest:
            following: list[Entity] = []
            for before in found[:1]:
                if isinstance(before, Module) and name != "super":
                    following = self._in_module(before, name, set(seen), wants_value=False) or []
                else:
                    following = self._step(before, name, wants_value=False)
            found = following
        return found[:1]

    # -- modules -----------------------------------------------------------

    def _module_of(self, place: Place) -> Module:
        inline = next((s for s in self._scopes(place.scope) if s.kind is SymbolKind.MODULE), None)
        return Module(place.file, inline)

    def _above(self, module: Module) -> Module | None:
        if module.symbol:
            inner = module.symbol.kind is SymbolKind.MODULE
            around = self._module_of(Place(module.file, module.symbol.parent_id))
            return around if inner else self._above(around)
        return self._parents.get(module.file.id)

    def _crate(self, file: File) -> File:
        """The file that is not a module of any other."""
        return next(reversed(list(self._ancestors(file))), file)

    @cached_property
    def _parents(self) -> dict[int, Module]:
        """File -> the module that declares it with `mod name;`."""
        found: dict[int, Module] = {}
        # Crates often have a `main.rs` next to `lib.rs`. The library owns the modules.
        for file, fact in self.snapshot.imports_from(MODULE):
            prefix, _, _ = fact.alias.rpartition("::")
            inline = next(
                (s for s in self.snapshot.lookup(prefix.replace("::", "."))
                 if s.file.id == file.id and s.kind is SymbolKind.MODULE),
                None,
            ) if prefix else None
            module = Module(file, inline)
            child = self._child(module, fact.alias, fact)
            if child and (child.id not in found or file.path.endswith("lib.rs")):
                found[child.id] = module
        return found

    def _child(self, module: Module, name: str, fact: ImportFact) -> File | None:
        folder, stem = PurePosixPath(module.file.path).parent, module.file.path.rpartition("/")[2]
        if fact.name:
            return self.snapshot.files.get(_normal(folder / fact.name))
        inner = name.split("::")
        folders = [folder / stem.removesuffix(".rs"), folder]
        if stem in {"mod.rs", "lib.rs", "main.rs"}:
            folders.reverse()
        for base in folders:
            for path in (f"{'/'.join(inner)}.rs", f"{'/'.join(inner)}/mod.rs"):
                if file := self.snapshot.files.get(str(base / path)):
                    return file
        return None

    @cached_property
    def _crates(self) -> dict[str, File]:
        """The libraries of this project by the name that code uses."""
        found: dict[str, File] = {}
        for package in self.snapshot.packages:
            if package.is_crate and package.name:
                root = self.snapshot.files.get(_normal(PurePosixPath(package.folder) / package.main))
                if root:
                    found[package.name.replace("-", "_")] = root
        return found


def _is_function(entity: Entity) -> bool:
    return isinstance(entity, Symbol) and entity.kind is SymbolKind.FUNCTION


def _is_macro(symbol: Symbol) -> bool:
    return symbol.kind is SymbolKind.FUNCTION and "macro_rules!" in symbol.signature


def _normal(path: PurePosixPath) -> str:
    parts: list[str] = []
    for part in path.parts:
        if part == ".." and parts:
            parts.pop()
        elif part != ".":
            parts.append(part)
    return "/".join(parts)


def _loosen(kind: Type) -> Type:
    return kind if kind.name == LOOSE else _loose(kind.arguments)


def _loose(parts: Iterable[Type | None]) -> Type:
    """Something made of `parts`. Flat and without repetition, however long the chain of calls."""
    flat: dict[Type | None, None] = {}
    for part in parts:
        flat |= dict.fromkeys(part.arguments if part and part.name == LOOSE else (part,))
    return Type(LOOSE, None, tuple(flat))


def _weight(kind: Type) -> tuple[bool, bool, bool]:
    """Of several types for one value, the one that tells most."""
    return kind.symbol is not None, any(kind.mentions()), kind.is_known


def _split(written: str, separator: str) -> list[str]:
    """Split at `separator`, but not inside brackets."""
    parts, depth, start = [], 0, 0
    for at, letter in enumerate(written):
        if letter in "<([":
            depth += 1
        elif letter in ">)]":
            depth -= 1
        elif letter == separator and not depth:
            parts.append(written[start:at])
            start = at + 1
    return [*parts, written[start:]]
