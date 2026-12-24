"""What a C or C++ reference points at: names through scopes, methods through types.

Types are followed, not checked. Templates of the project are read with the arguments they were
given. A type from outside, such as `std::vector<Item>`, is known by its arguments only, so
`items.begin()->name()` is a call on "something made of an Item".
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from functools import cache, cached_property
from pathlib import PurePosixPath

from .cpp import GENERICS, PARAMETERS, USING, Expression, split_path
from .model import (
    DECLARED,
    INDIRECT,
    RETURN,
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

DEPTH = 40
"""Nesting of expressions and types to follow. Beyond it lies recursion."""
NOTHING = Answer((), True)
CALLABLE = frozenset({SymbolKind.FUNCTION, SymbolKind.METHOD})
TYPES = frozenset({SymbolKind.CLASS, SymbolKind.TYPE})
_USING = re.compile(r"using ([\w:]+)")
_CONST = re.compile(r"\)[^()]*\bconst\b[^()]*$")
_TOKEN = re.compile(r"[<>,]|[^<>,]+")


@dataclass(frozen=True, slots=True)
class Type:
    name: str
    symbol: Symbol | None = None
    """None: a type from outside the project."""
    arguments: tuple[Type | None, ...] = ()
    is_loose: bool = False
    """Only known to be made of its arguments, like what `items.begin()` returns."""

    def mentions(self) -> Iterator[Type]:
        if self.symbol:
            yield self
        for argument in self.arguments:
            if argument:
                yield from argument.mentions()


@dataclass(frozen=True, slots=True)
class Place:
    """Where something is written, which decides what the names in it mean."""

    file: File
    symbol: Symbol | None
    given: tuple[tuple[str, Type | None], ...] = ()
    """Template parameters with the types they stand for."""


@dataclass(frozen=True, slots=True)
class Written:
    """A type as written: `ns::Map<Key,Value>`."""

    path: str
    arguments: tuple[Written, ...] = ()


class CppTypes:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self._named = cache(self._named)
        self.bindings = cache(snapshot.bindings)
        self.members = cache(snapshot.members)
        self._lineages: dict[int, tuple[Symbol, ...]] = {}
        self.owner = cache(self.owner)
        self._usings = cache(self._usings)
        self._included = cache(self._included)
        self._written = cache(parse_type)
        self._symbols: dict[int, Symbol] = {}
        self._active: set[tuple[object, ...]] = set()

    # -- references --------------------------------------------------------

    def resolve(self, ref: Ref) -> Answer:
        if ref.kind is RefKind.TEXT or ref.name == INDIRECT:
            return NOTHING
        place = Place(ref.file, self._symbol(ref.symbol_id))
        if ref.receiver and ref.receiver.startswith("["):
            expression = json.loads(ref.receiver)
            match expression[0]:
                case "m":
                    return self._method(expression, place)
                case "c":
                    return self._called(expression, place)
                case _:
                    return self._field(expression, place)
        path = f"{ref.receiver}::{ref.name}" if ref.receiver else ref.name
        found = NOTHING
        if ref.kind in {RefKind.INHERIT, RefKind.REFERENCE}:
            found = self.find(place, path, lambda s: s.kind in TYPES)
        if not found.targets and ref.kind is not RefKind.INHERIT:
            found = self.find(place, path)
        return self._defined(found)

    def _method(self, expression: Expression, place: Place) -> Answer:
        _, value, name, given = expression
        kind = self.evaluate(value, place)
        if kind is None:
            named = [s for s in self._named(name) if s.kind is SymbolKind.METHOD]
            return self._defined(Answer(tuple(named), not named))
        for owner in self._holders(kind):
            if found := self.member(owner, name):
                return self._defined(self._overload(found, given, place))
        return NOTHING

    def _holders(self, kind: Type) -> list[Symbol]:
        if kind.symbol:
            return [kind.symbol]
        return [t.symbol for t in kind.mentions() if t.symbol] if kind.is_loose else []

    def _field(self, expression: Expression, place: Place) -> Answer:
        """A field is not a symbol. A method or a static member is."""
        kind = self.evaluate(expression[1], place)
        for owner in self._holders(kind) if kind else ():
            if found := self.member(owner, expression[2]):
                return self._defined(Answer(tuple(found), len(found) == 1))
        return NOTHING

    def _called(self, expression: Expression, place: Place) -> Answer:
        _, path, given, *_ = expression
        found = self.find(place, path)
        if not found.targets or not found.is_certain:
            for space in self._argument_spaces(given, place):
                near = [s for s in self._named(split_path(path)[-1]) if _space(s) == space]
                if near and "::" not in path:
                    found = Answer(tuple(near), True)
        functions = [s for s in found.targets if s.kind in CALLABLE]
        if not functions:
            return self._defined(found)
        chosen = self._overload(functions, given, place)
        is_one_name = found.is_certain or len({s.qualname for s in functions}) == 1
        return self._defined(Answer(chosen.targets, chosen.is_certain and is_one_name))

    def _argument_spaces(self, given: list[Expression], place: Place) -> set[str]:
        kinds = [self.evaluate(g, place) for g in given]
        return {_space(k.symbol) for k in kinds if k and k.symbol}

    # -- names -------------------------------------------------------------

    def _named(self, name: str) -> tuple[Symbol, ...]:
        found = self.snapshot.symbols_named(name)
        return tuple(s for s in found if s.file.language is Language.CPP)

    def _symbol(self, symbol_id: int | None) -> Symbol | None:
        if symbol_id is None:
            return None
        if symbol_id not in self._symbols:
            self._symbols[symbol_id] = self.snapshot.symbol(symbol_id)
        return self._symbols[symbol_id]

    def find(
        self, place: Place, path: str, accept: Callable[[Symbol], bool] = lambda _: True
    ) -> Answer:
        """From the innermost scope outwards, as the language does."""
        parts = split_path(path)
        if not parts:
            return NOTHING
        named = [
            s for s in self._named(parts[-1])
            if accept(s) and not is_constructor(s) and self._is_visible(s, place.file)
        ]
        named = _without_announcements(named)
        around = {s.id for s in self._around(place.symbol)}
        hidden = [
            s for s in named
            if (parent := self._symbol(s.parent_id)) and parent.kind in CALLABLE and parent.id not in around
        ]
        named = [s for s in named if s not in hidden]
        if len(parts) == 1 and (inner := [s for s in named if s.parent_id in around]):
            parents = [s.id for s in self._around(place.symbol)]
            nearest = min(parents.index(s.parent_id) for s in inner if s.parent_id is not None)
            found = [s for s in inner if s.parent_id == parents[nearest]]
            return Answer(tuple(found), self._is_one(found))
        tail = ".".join(parts)
        scopes = [""] if path.startswith("::") else list(_scopes(place.symbol))
        by_key: dict[str, list[Symbol]] = {}
        for symbol in named:
            for key in _keys(symbol):
                by_key.setdefault(key, []).append(symbol)
        for scope in scopes if named else ():
            if found := by_key.get(f"{scope}.{tail}" if scope else tail):
                return self._nearest(found, place.file)
            if len(parts) == 1 and (owner := self._class_at(scope, place.file)):
                members = self.member(owner, tail)
                if found := [s for s in members if accept(s) and not is_constructor(s)]:
                    return Answer(tuple(found), True)
        if len(parts) > 1:
            before = self.find(place, "::".join(parts[:-1]), lambda s: s.kind in TYPES)
            for holder in before.targets:
                kind = self._of_symbol(holder, place)
                for owner in self._holders(kind) if kind else ():
                    if found := [s for s in self.member(owner, parts[-1]) if accept(s)]:
                        return Answer(tuple(found), before.is_certain)
        for space in self._usings(place.file):
            if found := by_key.get(f"{space}.{tail}"):
                return self._nearest(found, place.file)
        # A macro can open a namespace, which leaves no trace in the names inside it.
        if len(parts) > 1 and parts[0] in self._hidden_spaces:
            return self.find(place, "::".join(("", *parts[1:])), accept)
        ended = [
            s for s in named
            if any(k.endswith(f".{tail}") for k in _keys(s))
            and (self.owner(s) is None or s.kind is SymbolKind.VARIABLE and len(_keys(s)) > 1)
        ]
        if ended:
            return Answer(tuple(ended), False)
        return NOTHING

    def _around(self, symbol: Symbol | None) -> Iterator[Symbol]:
        """The symbol, what contains it, and the class of a method defined outside of it."""
        while symbol:
            yield symbol
            symbol = self._symbol(symbol.parent_id) or self.owner(symbol)

    def _is_visible(self, symbol: Symbol, file: File) -> bool:
        """`static` things, and types of a source file, stay in it, unless it gets included."""
        if symbol.file.id == file.id or symbol.kind is SymbolKind.METHOD:
            return True
        if symbol.kind in TYPES:
            return is_header(symbol.file) or symbol.file.id in self._included(file)
        is_static = symbol.signature.removeprefix(DECLARED).startswith("static ")
        return not is_static or symbol.file.id in self._included(file)

    def _nearest(self, found: list[Symbol], file: File) -> Answer:
        """Programs in one repository can use the same name for different things."""
        if all(s.kind is SymbolKind.METHOD for s in found):
            return Answer(tuple(found), self._is_one(found))
        joined = {file.id, *self._included(file)}
        near = [s for s in found if s.file.id in joined]
        is_declared = any(is_header(s.file) or s.signature.startswith(DECLARED) for s in found)
        return Answer(tuple(near or found), bool(near or is_declared) and self._is_one(near or found))

    def _is_one(self, found: Iterable[Symbol]) -> bool:
        """Whether they are the same thing: declarations, or variants for several platforms."""
        found = list(found)
        if all(s.kind in TYPES for s in found) and len({s.qualname for s in found}) == 1:
            return True  # a template and its specializations
        whole = [s for s in found if not s.signature.startswith(DECLARED)]
        if len({s.file.id for s in whole}) > 1:
            return False
        return len({(s.qualname, self._shape(s)[0]) for s in found}) <= 1 or not any(
            s.kind in CALLABLE for s in found
        )

    def _defined(self, answer: Answer) -> Answer:
        targets: dict[int, Symbol] = {}
        is_certain = answer.is_certain
        for symbol in answer.targets:
            if used := _USING.fullmatch(symbol.signature):
                behind = self.find(Place(symbol.file, None), used[1])
                if behind.targets and symbol not in behind.targets:
                    answer = self._defined(behind)
                    is_certain &= answer.is_certain
                    targets.update((s.id, s) for s in answer.targets)
                    continue
            found = self.definitions(symbol)
            is_certain &= len({s.file.id for s in found}) == 1
            targets.update((s.id, s) for s in found)
        found = list(targets.values())
        if any(s.kind is SymbolKind.METHOD for s in found):
            is_certain &= len({s.address for s in found}) == 1  # `const` and not
        return Answer(tuple(found), is_certain)

    def definitions(self, symbol: Symbol) -> list[Symbol]:
        """The bodies behind a declaration, or the declaration if nothing in here has one."""
        if symbol.file.language is not Language.CPP or not symbol.signature.startswith(DECLARED):
            return [symbol]
        whole = [
            s for s in self._named(symbol.name)
            if s.qualname == symbol.qualname
            and s.kind is symbol.kind
            and (
                s.kind not in TYPES
                or not is_specialized(s) and (s.file.id == symbol.file.id or is_header(s.file))
            )
            and not s.signature.startswith(DECLARED)
            and self._is_visible(s, symbol.file)
        ]
        if whole and symbol.kind in CALLABLE:
            shape = self._shape(symbol)
            declared = {
                self._shape(s) for s in self._named(symbol.name)
                if s.qualname == symbol.qualname and s.signature.startswith(DECLARED)
            }
            whole = [s for s in whole if self._shape(s) == shape] or [
                s for s in whole  # the same types, written in another way
                if len(self._shape(s)[0]) == len(shape[0]) and self._shape(s) not in declared
            ]
        if not whole:
            twins = [
                s for s in self._named(symbol.name)
                if s.qualname == symbol.qualname and self._shape(s) == self._shape(symbol)
                and self._is_visible(s, symbol.file)
            ]
            return [min(twins or [symbol], key=lambda s: s.id)]
        return whole

    @cached_property
    def _hidden_spaces(self) -> set[str]:
        """Namespaces that only macros open: `#define BEGIN namespace fmt {`."""
        rows = self.snapshot.refs_named("namespace")
        makers = [self._symbol(r.symbol_id) for r in rows if r.file.language is Language.CPP]
        return {
            name
            for maker in makers if maker
            for name in re.findall(r"namespace\s+(\w+)", maker.signature)
        }

    def _usings(self, file: File) -> tuple[str, ...]:
        found: dict[str, None] = {}
        for other_id in (file.id, *self._included(file)):
            for fact in self.snapshot.imports(self._files[other_id], USING):
                found[fact.module.replace("::", ".").strip(".")] = None
        return tuple(found)

    @cached_property
    def _files(self) -> dict[int, File]:
        return {f.id: f for f in self.snapshot.files.values()}

    @cached_property
    def _by_name(self) -> dict[str, list[File]]:
        found: dict[str, list[File]] = {}
        for file in self.snapshot.files.values():
            if file.language is Language.CPP:
                found.setdefault(PurePosixPath(file.path).name, []).append(file)
        return found

    def _included(self, file: File) -> frozenset[int]:
        """Every file that ends up in `file`, through other headers too."""
        seen: set[int] = set()
        pending = [file]
        while pending:
            current = pending.pop()
            for fact in self.snapshot.imports(current, STAR):
                for other in self._behind(current, fact.module):
                    if other.id not in seen and other.id != file.id:
                        seen.add(other.id)
                        pending.append(other)
        return frozenset(seen)

    def _behind(self, file: File, written: str) -> list[File]:
        path = PurePosixPath(written.replace("\\", "/"))
        candidates = self._by_name.get(path.name, [])
        parts = [p for p in path.parts if p not in {".", ".."}]
        ending = "/" + "/".join(parts)
        fitting = [f for f in candidates if f"/{f.path}".endswith(ending)]
        folder = PurePosixPath(file.path).parent
        beside = [f for f in fitting if PurePosixPath(f.path) == folder / "/".join(parts)]
        return beside or fitting

    # -- classes -----------------------------------------------------------

    def _class_at(self, qualname: str, file: File) -> Symbol | None:
        found = [
            s for s in self._named(qualname.rpartition(".")[2])
            if s.kind is SymbolKind.CLASS and s.qualname == qualname
        ]
        return self._nearest(_without_announcements(found), file).targets[0] if found else None

    def owner(self, symbol: Symbol) -> Symbol | None:
        """The class of a member, also of one that is defined outside of it."""
        parent = self._symbol(symbol.parent_id)
        if parent:
            return parent if parent.kind is SymbolKind.CLASS else None
        before = symbol.qualname.rpartition(".")[0]
        return self._class_at(before, symbol.file) if before else None

    def lineage(self, owner: Symbol) -> tuple[Symbol, ...]:
        """The class and its base classes inside the project, nearest first."""
        if owner.id in self._lineages:
            return self._lineages[owner.id]
        self._lineages[owner.id] = (owner,)  # to find its base, a class needs no base
        found = {owner.id: owner}
        queue = [owner]
        while queue:
            for base in self.snapshot.bases(queue.pop(0)):
                for target in self.resolve(base).targets:
                    kind = self._of_symbol(target, Place(base.file, self._symbol(base.symbol_id)))
                    if kind and kind.symbol and kind.symbol.id not in found:
                        found[kind.symbol.id] = kind.symbol
                        queue.append(kind.symbol)
        self._lineages[owner.id] = tuple(found.values())
        return self._lineages[owner.id]

    def member(self, owner: Symbol, name: str) -> list[Symbol]:
        for place in self.lineage(owner):
            twins = {
                s.id for s in self._named(place.name)
                if s.kind is SymbolKind.CLASS and s.qualname == place.qualname
            }
            qualname = f"{place.qualname}.{name}"
            named = [s for s in self._named(name) if s.kind not in TYPES or s.parent_id in twins]
            if found := [s for s in named if s.parent_id in twins or s.qualname == qualname]:
                inside = [s for s in found if s.parent_id == place.id]
                return inside or found
        return []

    # -- overloads ---------------------------------------------------------

    def _parameters(self, symbol: Symbol) -> tuple[str, ...]:
        for fact in self.bindings(symbol.file, PARAMETERS):
            if fact.scope == symbol.id:
                written = " ".join(fact.types)
                return tuple(written.split("|")) if written != "-" else ()
        return ()

    def _shape(self, symbol: Symbol) -> tuple[tuple[str, ...], bool]:
        """What tells overloads apart, written alike in a declaration and its definition."""
        types = tuple(p.lstrip("=").rpartition("::")[2] for p in self._parameters(symbol))
        return types, bool(_CONST.search(symbol.signature))

    def _overload(self, found: Iterable[Symbol], given: list[Expression], place: Place) -> Answer:
        """By the number of arguments, then by the types that are known."""
        found = list(found)
        if self._is_one(found):
            return Answer(tuple(found), True)
        fitting = [s for s in found if _accepts(self._parameters(s), len(given))] or found
        if self._is_one(fitting):
            return Answer(tuple(fitting), True)
        kinds = [self.evaluate(g, place) for g in given]
        names = [k.name.rpartition("::")[2] if k else "" for k in kinds]
        scores = {s.id: self._score(self._parameters(s), names) for s in fitting}
        best = max(scores.values())
        chosen = [s for s in fitting if scores[s.id] == best]
        return Answer(tuple(chosen), best == 2 * len(names) and self._is_one(chosen))

    @staticmethod
    def _score(parameters: tuple[str, ...], names: list[str]) -> int:
        return sum(
            2 if name == written.lstrip("=").partition("<")[0].rpartition("::")[2] else 0
            for name, written in zip(names, parameters, strict=False)
            if name
        )

    # -- types -------------------------------------------------------------

    def evaluate(self, value: Expression, place: Place) -> Type | None:
        key = (json.dumps(value), place.file.id, place.symbol and place.symbol.id)
        if key in self._active or len(self._active) > DEPTH:
            return None
        self._active.add(key)
        try:
            return self._evaluate(value, place)
        finally:
            self._active.discard(key)

    def _evaluate(self, value: Expression, place: Place) -> Type | None:
        match value:
            case ["v", number]:
                return self._bound(place.file, place.symbol, f"v{number}", place)
            case ["s"]:
                owner = self._myself(place.symbol)
                return Type(owner.name, owner) if owner else None
            case ["t", written]:
                return self.type(written, place)
            case ["p", path]:
                return self._value(path, place)
            case ["a", inner]:
                return self._behind_arrow(self.evaluate(inner, place))
            case ["l", inner]:
                return self._inside(self.evaluate(inner, place))
            case ["f", inner, name]:
                return self._field_type(self.evaluate(inner, place), name)
            case ["m", inner, name, given]:
                kind = self.evaluate(inner, place)
                if kind is None:
                    return None
                for owner in self._holders(kind):
                    if found := self.member(owner, name):
                        chosen = self._overload(found, given, place).targets
                        return self._returned(chosen, kind)
                    return None
                return Type("", None, kind.arguments, True) if kind.arguments else None
            case ["c", path, given, *written]:
                return self._result(path, given, written, place)
        return None

    def _myself(self, symbol: Symbol | None) -> Symbol | None:
        while symbol:
            if symbol.kind is SymbolKind.CLASS:
                return symbol
            if owner := self.owner(symbol):
                return owner
            symbol = self._symbol(symbol.parent_id)
        return None

    def _bound(
        self, file: File, symbol: Symbol | None, variable: str, place: Place
    ) -> Type | None:
        scope = symbol.id if symbol else None
        for fact in self.bindings(file, variable):
            if fact.scope == scope:
                written = "".join(fact.types)
                if written.startswith("["):
                    return self.evaluate(json.loads(written), place)
                return self.type(written, place)
        return None

    def _value(self, path: str, place: Place) -> Type | None:
        if "::" not in path and (owner := self._myself(place.symbol)):
            if kind := self._field_type(Type(owner.name, owner), path):
                return kind
        for symbol in self.find(place, path).targets:
            if symbol.kind is SymbolKind.VARIABLE:
                parent = self._symbol(symbol.parent_id)
                if parent and parent.signature.startswith("enum"):
                    return Type(parent.name, parent)
                return self._bound(symbol.file, symbol, RETURN, Place(symbol.file, symbol))
            if symbol.kind in TYPES:
                return self._of_symbol(symbol, place)
        return None

    def _field_type(self, kind: Type | None, name: str) -> Type | None:
        if kind is None:
            return None
        for owner in self._holders(kind):
            for holder in self.lineage(owner):
                place = Place(holder.file, holder, self._given(holder, kind))
                if any(f.scope == holder.id for f in self.bindings(holder.file, name)):
                    return self._bound(holder.file, holder, name, place)
        # `first` and `second` of a pair, `value` of an entry
        return Type("", None, kind.arguments, True) if not kind.symbol and kind.arguments else None

    def _given(self, owner: Symbol, kind: Type) -> tuple[tuple[str, Type | None], ...]:
        if kind.symbol is None or owner.id != kind.symbol.id:
            return ()
        for fact in self.bindings(owner.file, GENERICS):
            if fact.scope == owner.id:
                return tuple(zip(fact.types[0].split(","), kind.arguments, strict=False))
        return ()

    def _behind_arrow(self, kind: Type | None) -> Type | None:
        if kind and kind.symbol and (found := self.member(kind.symbol, "operator->")):
            return self._returned(found, kind) or kind
        return self._inside(kind) if kind and not kind.symbol else kind

    def _inside(self, kind: Type | None) -> Type | None:
        """Pointers are not told from values, so what is inside a plain type is that type."""
        if kind is None:
            return None
        if kind.symbol:
            for operator in ("operator[]", "operator*"):
                if found := self.member(kind.symbol, operator):
                    return self._returned(found, kind)
            return kind
        if len(kind.arguments) == 1 and kind.arguments[0]:
            return kind.arguments[0]
        return Type("", None, kind.arguments, True) if kind.arguments else kind

    def _result(
        self, path: str, given: list[Expression], written: list[list[str]], place: Place
    ) -> Type | None:
        found = self.find(place, path)
        functions = [s for s in found.targets if s.kind in CALLABLE]
        if functions:
            return self._returned(self._overload(functions, given, place).targets, None)
        for symbol in found.targets:
            if symbol.kind in TYPES:
                return self._of_symbol(symbol, place)
        arguments = tuple(self.type(w, place) for w in (written[0] if written else ()))
        if not arguments:  # `std::move(x)`
            arguments = tuple(k for g in given if (k := self.evaluate(g, place)))
        return Type(path, None, arguments, True) if arguments else None

    def _returned(self, functions: Iterable[Symbol], kind: Type | None) -> Type | None:
        for function in functions:
            owner = self.owner(function)
            given = self._given(owner, kind) if owner and kind else ()
            if found := self._bound(
                function.file, function, RETURN, Place(function.file, function, given)
            ):
                return found
        return None

    def type(self, written: str, place: Place) -> Type | None:
        return self._as_type(self._written(written), place) if written not in {"", "?"} else None

    def _as_type(self, written: Written, place: Place) -> Type | None:
        for name, kind in place.given:
            if name == written.path:
                return kind
        if self._is_parameter(written.path, place.symbol):
            return None
        arguments = tuple(
            self._as_type(a, place) if a.path not in {"", "?"} else None for a in written.arguments
        )
        found = self.find(place, written.path, lambda s: s.kind in TYPES)
        if not found.targets:
            return Type(written.path, None, arguments)
        return self._of_symbol(found.targets[0], place, arguments)

    def _is_parameter(self, name: str, symbol: Symbol | None) -> bool:
        while symbol:
            for fact in self.bindings(symbol.file, GENERICS):
                if fact.scope == symbol.id and name in fact.types[0].split(","):
                    return True
            symbol = self._symbol(symbol.parent_id) or self.owner(symbol)
        return False

    def _of_symbol(
        self, symbol: Symbol, place: Place, arguments: tuple[Type | None, ...] = ()
    ) -> Type | None:
        """Through `typedef` and `using` to the type they name."""
        if symbol.kind is not SymbolKind.TYPE:
            return Type(symbol.name, symbol, arguments)
        key = ("alias", symbol.id)
        if key in self._active:
            return None
        self._active.add(key)
        try:
            return self._bound(symbol.file, symbol, RETURN, Place(symbol.file, symbol, place.given))
        finally:
            self._active.discard(key)


def parse_type(written: str) -> Written:
    """`a::Map<Key,Item<T>>::iterator` is a `a::Map::iterator` made of all of them."""
    tokens = _TOKEN.findall(written)

    def read(at: int) -> tuple[Written, int]:
        path = ""
        arguments: list[Written] = []
        while at < len(tokens) and tokens[at] not in {">", ","}:
            if tokens[at] == "<":
                while tokens[at] != ">":
                    argument, at = read(at + 1)
                    arguments.append(argument)
                    if at >= len(tokens):
                        return Written(path, tuple(arguments)), at
            else:
                path += tokens[at]
            at += 1
        return Written(path, tuple(arguments)), at

    return read(0)[0]


def _keys(symbol: Symbol) -> tuple[str, ...]:
    """Its full name, and for a constant the name without its `enum`."""
    plain = symbol.qualname.replace("(unnamed).", "")
    if symbol.kind is SymbolKind.VARIABLE and symbol.parent_id is not None and "(unnamed)" not in symbol.qualname:
        if not symbol.signature.startswith(("static", DECLARED)):  # a constant of an `enum`
            before = plain.rpartition(".")[0].rpartition(".")[0]
            return (plain, f"{before}.{symbol.name}" if before else symbol.name)
    return (plain,)


def is_constructor(symbol: Symbol) -> bool:
    before = symbol.qualname.split(".")[-2:-1]
    return symbol.kind is SymbolKind.METHOD and before == [symbol.name]


def is_specialized(symbol: Symbol) -> bool:
    """`struct Box<int>`"""
    return re.search(rf"\b{re.escape(symbol.name)}\s*<", symbol.signature) is not None


def _without_announcements(found: list[Symbol]) -> list[Symbol]:
    """`class Shape;` says nothing if the class itself is there."""
    whole = {
        s.qualname for s in found
        if s.kind is SymbolKind.CLASS and not s.signature.startswith(DECLARED) and not is_specialized(s)
    }
    return [
        s for s in found
        if s.kind is not SymbolKind.CLASS or not s.signature.startswith(DECLARED) or s.qualname not in whole
    ]


def is_header(file: File) -> bool:
    return PurePosixPath(file.path).suffix.lower() not in {".c", ".cc", ".cpp", ".cxx", ".c++"}


def _scopes(symbol: Symbol | None) -> Iterator[str]:
    scope = symbol.qualname if symbol else ""
    while scope:
        yield scope
        scope = scope.rpartition(".")[0]
    yield ""


def _space(symbol: Symbol) -> str:
    return symbol.qualname.rpartition(".")[0]


def _accepts(parameters: tuple[str, ...], count: int) -> bool:
    if "..." in parameters:
        return count >= sum(1 for p in parameters if p != "..." and not p.startswith("="))
    return sum(1 for p in parameters if not p.startswith("=")) <= count <= len(parameters)
