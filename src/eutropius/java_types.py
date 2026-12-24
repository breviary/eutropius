"""The types of Java expressions, as far as the project declares them.

Code from outside the project, such as the JDK, is not read. What it returns can only be of a type
that it was given, so `items.stream().findFirst().get()` on a `List<Item>` is an `Item` or something
that holds one: `Loose`.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from functools import cache, cached_property

from .java import (
    CONSTRUCTOR,
    EXTENDS,
    GENERICS,
    IMPLEMENTS,
    PACKAGE,
    PARAMETERS,
    VALUE,
    Expression,
)
from .model import (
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

NUMBERS = ("byte", "short", "int", "long", "float", "double")
"""Each fits into those after it."""
BOXES = {
    "Byte": "byte", "Short": "short", "Integer": "int", "Long": "long", "Float": "float",
    "Double": "double", "Character": "char", "Boolean": "boolean",
}
ABOVE_STRING = frozenset({"String", "Object", "CharSequence", "Comparable", "Serializable", "Constable", "ConstantDesc"})
ABOVE_BOXES = ABOVE_STRING - {"String", "CharSequence"}
PRIMITIVES = frozenset(BOXES.values()) | {"void"}


@dataclass(frozen=True, slots=True)
class Known:
    """A class of the project."""

    symbol: Symbol
    arguments: tuple[Type, ...] = ()


@dataclass(frozen=True, slots=True)
class Outside:
    """A primitive type, or a class that is not in the project."""

    name: str
    arguments: tuple[Type, ...] = ()

    @property
    def simple(self) -> str:
        return self.name.rpartition(".")[2]


@dataclass(frozen=True, slots=True)
class Array:
    item: Type


@dataclass(frozen=True, slots=True)
class Parameter:
    """`T` of a generic class or method."""

    owner: int
    name: str
    find: Callable[[], Type] = field(compare=False, repr=False)

    @property
    def bound(self) -> Type:
        """Looked up when needed, because `T extends Shape<T>` has itself in its bound."""
        return self.find()


@dataclass(frozen=True, slots=True)
class Loose:
    """Made by code outside the project, from values of these types."""

    kinds: tuple[Type, ...] = ()
    is_open: bool = False
    """Something of unknown type went in as well."""


@dataclass(frozen=True, slots=True)
class Function:
    """A lambda or `x::name`."""

    count: int | None
    result: Type


@dataclass(frozen=True, slots=True)
class Nothing:
    """`null`"""


Type = Known | Outside | Array | Parameter | Loose | Function | Nothing
UNKNOWN = Loose(is_open=True)
OBJECT = Outside("Object")
STRING = Outside("String")
Given = dict[tuple[int, str], Type]
"""What the type parameters stand for."""


@dataclass(frozen=True, slots=True)
class Call:
    targets: tuple[Symbol, ...]
    is_certain: bool
    result: Type
    given: tuple[tuple[tuple[int, str], Type], ...] = ()


class JavaTypes:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.members = cache(snapshot.members)
        self.symbol = cache(snapshot.symbol)
        self.bindings = cache(snapshot.bindings)
        self.imports = cache(snapshot.imports)
        self.named = cache(self.named)
        self.bases = cache(self.bases)
        self.erased = cache(self.erased)
        self._bound_of = cache(self._bound_of)
        self._running: set[object] = set()
        self._values: dict[tuple[int, str], Type] = {}
        self._calls: dict[tuple[int | None, str], Call] = {}

    # -- names -------------------------------------------------------------

    @cached_property
    def _packages(self) -> dict[int, str]:
        return {
            file.id: next((fact.module for fact in self.imports(file, PACKAGE)), "")
            for file in self.snapshot.files.values() if file.language is Language.JAVA
        }

    @cached_property
    def _classes(self) -> dict[tuple[str, str], list[Symbol]]:
        found: dict[tuple[str, str], list[Symbol]] = defaultdict(list)
        for file in self.snapshot.files.values():
            if file.language is Language.JAVA:
                for symbol in self.snapshot.top_level(file):
                    found[self._packages[file.id], symbol.name].append(symbol)
        return found

    def _class(self, package: str, name: str, file: File) -> Symbol | None:
        """Modules can repeat a class: the nearest file counts."""
        found = self._classes.get((package, name), [])
        return max(found, key=lambda s: _shared(s.file.path, file.path), default=None)

    def _full(self, path: str, file: File) -> Symbol | None:
        """The class with this name, package included."""
        parts = path.split(".")
        for size in range(len(parts) - 1, -1, -1):
            if found := self._class(".".join(parts[:size]), parts[size], file):
                return self._nested(found, parts[size + 1 :])
        return None

    def _nested(self, owner: Symbol | None, names: Iterable[str]) -> Symbol | None:
        for name in names:
            owner = owner and self._member_class(owner, name)
        return owner

    def _member_class(self, owner: Symbol, name: str) -> Symbol | None:
        for kind in self.lineage(Known(owner)):
            for member in self.members(kind.symbol):
                if member.name == name and member.kind is SymbolKind.CLASS:
                    return member
        return None

    def named(
        self, path: str, place: Symbol | None, file: File, is_base: bool = False
    ) -> Symbol | Parameter | None:
        """What a type name means here. None: it is outside the project."""
        first, *rest = path.split(".")
        for scope in self._scopes(place):
            if not rest and (found := self._parameter(scope, first)):
                return found
            if scope.kind is SymbolKind.CLASS and scope.name == first:
                return self._nested(scope, rest)
            if not (is_base and scope is place):
                inner = self._member_class(scope, first) if scope.kind is SymbolKind.CLASS else next(
                    (m for m in self.members(scope) if m.name == first and m.kind is SymbolKind.CLASS),
                    None,
                )
                if inner:
                    return self._nested(inner, rest)
        for alias in (first, f"static {first}"):
            for fact in self.imports(file, alias):
                if found := self._full(f"{fact.module}.{first}" if fact.module else first, file):
                    return self._nested(found, rest)
                if alias == first:
                    return None
        if found := self._class(self._packages[file.id], first, file):
            return self._nested(found, rest)
        for alias in (STAR, f"static {STAR}"):
            for fact in self.imports(file, alias):
                if found := self._full(f"{fact.module}.{first}", file):
                    return self._nested(found, rest)
        return self._full(path, file) if rest else None

    def _scopes(self, place: Symbol | None) -> Iterator[Symbol]:
        while place is not None:
            yield place
            place = self.symbol(place.parent_id) if place.parent_id is not None else None

    def _bound(self, symbol: Symbol, variable: str) -> list[Expression]:
        return [
            json.loads(written)
            for fact in self.bindings(symbol.file, variable) if fact.scope == symbol.id
            for written in fact.types
        ]

    def _parameter(self, scope: Symbol, name: str) -> Parameter | None:
        if name not in self._bound(scope, GENERICS):
            return None
        return Parameter(scope.id, name, lambda: self._bound_of(scope, name))

    def _bound_of(self, scope: Symbol, name: str) -> Type:
        return self.type(self._bound(scope, f"<{name}>")[0], scope)

    # -- types -------------------------------------------------------------

    def type(self, written: Expression, place: Symbol | None, file: File | None = None,
             is_base: bool = False) -> Type:
        file = file or place.file  # type: ignore[union-attr]
        if written[0] in {"A", "V"}:
            return Array(self.type(written[1], place, file))
        if written[0] == "I":
            outer = self.value(written[1], place, file)
            found = self._member_class(outer.symbol, written[2]) if isinstance(outer, Known) else None
            return Known(found) if found else UNKNOWN
        arguments = tuple(self.type(a, place, file) for a in written[2])
        found = None if written[1] in PRIMITIVES else self.named(written[1], place, file, is_base)
        if isinstance(found, Parameter):
            return found
        return Known(found, arguments) if found else Outside(written[1], arguments)

    def bases(self, kind: Known) -> tuple[Type, ...]:
        symbol = kind.symbol
        if ("bases", symbol.id) in self._running:
            return ()
        self._running.add(("bases", symbol.id))
        given = self._given(kind)
        found = tuple(
            _replace(self.type(base, symbol, is_base=True), given)
            for base in (*self._bound(symbol, EXTENDS), *self._bound(symbol, IMPLEMENTS))
        )
        self._running.discard(("bases", symbol.id))
        return found

    def _given(self, kind: Known) -> Given:
        names = self._bound(kind.symbol, GENERICS)
        return {
            (kind.symbol.id, name): argument
            for name, argument in zip(names, kind.arguments, strict=False)
        }

    def _lines(self, kind: Type) -> Iterator[Type]:
        """The type and all above it, nearest first."""
        seen: set[object] = set()
        pending = [kind]
        while pending:
            current = pending.pop(0)
            key = current.symbol.id if isinstance(current, Known) else current
            if key in seen:
                continue
            seen.add(key)
            yield current
            if isinstance(current, Known):
                pending += self.bases(current)

    def lineage(self, kind: Known) -> Iterator[Known]:
        return (above for above in self._lines(kind) if isinstance(above, Known))

    def _outside_bases(self, kind: Type) -> list[Outside]:
        return [above for above in self._lines(kind) if isinstance(above, Outside)]

    # -- members -----------------------------------------------------------

    def _field(self, kind: Type, name: str) -> tuple[Symbol, Type] | None:
        for owner in self.lineage(kind) if isinstance(kind, Known) else ():
            for member in self.members(owner.symbol):
                if member.name == name and member.kind is SymbolKind.VARIABLE:
                    return member, _replace(self._held(member), self._given(owner))
        return None

    def _held(self, field: Symbol) -> Type:
        written = self._bound(field, VALUE)
        return self.value(written[0], field) if written else UNKNOWN

    def _methods(self, kind: Known, name: str) -> list[tuple[Symbol, Known]]:
        """All with this name, without those that a nearer class overrides."""
        found: list[tuple[Symbol, Known]] = []
        for owner in [kind] if name == CONSTRUCTOR else self.lineage(kind):
            for member in self.members(owner.symbol):
                if (
                    member.name == name and member.kind is SymbolKind.METHOD
                    and _is_inherited(member, kind.symbol)
                ) and not any(
                    self._matches(nearer, member, self._given(owner)) for nearer, _ in found
                ):
                    found.append((member, owner))
        return found

    def parameters(self, method: Symbol) -> list[Type]:
        return [self.type(written, method) for written in self._bound(method, PARAMETERS)]

    def _is_variable(self, method: Symbol) -> bool:
        written = self._bound(method, PARAMETERS)
        return bool(written) and written[-1][0] == "V"

    def erased(self, method: Symbol) -> tuple[str, ...]:
        return tuple(_simple(kind) for kind in self.parameters(method))

    def _matches(self, below: Symbol, above: Symbol, given: Given) -> bool:
        """Whether a method overrides another one of the same name."""
        theirs = self.parameters(above)
        mine = self.erased(below)
        return len(mine) == len(theirs) and all(
            a in {_simple(b), _simple(_replace(b, given))}
            for a, b in zip(mine, theirs, strict=True)
        )

    def overridden(self, method: Symbol) -> list[Symbol]:
        """The same method in the classes and interfaces above. Calls can go through those."""
        if method.kind is not SymbolKind.METHOD or method.name == CONSTRUCTOR or method.parent_id is None:
            return []
        if _is_private(method):
            return []
        owner = Known(self.symbol(method.parent_id))
        return [
            member
            for above in self.lineage(owner) if above.symbol.id != owner.symbol.id
            for member in self.members(above.symbol)
            if member.name == method.name and member.kind is SymbolKind.METHOD
            and not _is_private(member) and self._matches(method, member, self._given(above))
        ]

    # -- expressions -------------------------------------------------------

    def value(self, x: Expression | None, place: Symbol | None, file: File | None = None) -> Type:
        file = file or place.file  # type: ignore[union-attr]
        match x:
            case ["v" | "e", number]:
                return self._numbered(file, str(number))
            case ["t", written]:
                return self.type(written, place, file)
            case ["k", written]:
                return Outside("Class", (self.type(written, place, file),))
            case ["n", _] | ["f", _, _]:
                return self._entity(x, place, file)[1]
            case ["s", *name]:
                return self._this(place, file, name[0] if name else "")
            case ["S", *name]:
                return self._super(place, file, name[0] if name else "")
            case ["m", _, name, given]:
                call = self.call(x, place, file)
                if given is not None:
                    return call.result
                return Function(None, self.value(x[1], place, file) if name == CONSTRUCTOR else call.result)
            case ["i", inner]:
                kind = _upper(self.value(inner, place, file))
                return kind.item if isinstance(kind, Array) else _loose([kind])
            case ["o", inner]:
                return self._item(self.value(inner, place, file))
            case ["p", call, number, index]:
                return self._lambda_parameter(call, number, index, file)
            case ["P", target, index]:
                return self._function_parameter(self.value(target, place, file), index)
            case ["l", count, result]:
                return Function(count, self.value(result, place, file))
            case ["b", operator, left, right]:
                return _operation(operator, self.value(left, place, file), self.value(right, place, file))
            case ["c", left, right]:
                return self._either(self.value(left, place, file), self.value(right, place, file))
            case ["r", inner, index]:
                kind = self.value(inner, place, file)
                if isinstance(kind, Known):
                    parts = self._bound(kind.symbol, PARAMETERS)
                    if index < len(parts):
                        return _replace(self.type(parts[index], kind.symbol), self._given(kind))
            case ["0"]:
                return Nothing()
        return UNKNOWN

    def _numbered(self, file: File, number: str) -> Type:
        key = (file.id, number)
        if key in self._values:
            return self._values[key]
        if key in self._running:
            return UNKNOWN
        self._running.add(key)
        found = UNKNOWN
        for fact in self.bindings(file, number):
            place = self.symbol(fact.scope) if fact.scope is not None else None
            found = self.value(json.loads(fact.types[0]), place, file)
        self._running.discard(key)
        if not self._running:
            self._values[key] = found  # while something else is running, it may be incomplete
        return found

    def _this(self, place: Symbol | None, file: File, name: str) -> Type:
        for scope in self._scopes(place):
            if scope.kind is SymbolKind.CLASS and name.rpartition(".")[2] in {"", scope.name}:
                names = self._bound(scope, GENERICS)
                own = tuple(p for n in names if (p := self._parameter(scope, n)))
                return Known(scope, own)
        return UNKNOWN

    def _super(self, place: Symbol | None, file: File, name: str) -> Type:
        """All bases are above, so a member is looked up in each of them."""
        if name and isinstance(found := self.named(name, place, file), Symbol):
            this = self._this(place, file, "")
            above = self.lineage(this) if isinstance(this, Known) else ()
            if this != Known(found) and (one := next((k for k in above if k.symbol == found), None)):
                return one  # `Shape.super.area()` of an interface
        this = self._this(place, file, name)
        if not isinstance(this, Known):
            return UNKNOWN
        bases = self.bases(this)
        is_plain = "class " in this.symbol.signature.partition(this.symbol.name)[0]
        return bases[0] if bases and (self._bound(this.symbol, EXTENDS) or not is_plain) else OBJECT

    def _entity(self, x: Expression, place: Symbol | None, file: File) -> tuple[Symbol | None, Type]:
        """The field or class that a name means, and its type."""
        if x[0] == "n":
            name = x[1]
            for scope in self._scopes(place):
                if scope.kind is SymbolKind.CLASS and (found := self._field(self._this(scope, file, ""), name)):
                    return found
            for fact in self.imports(file, f"static {name}"):
                owner = self._full(fact.module, file)
                if owner and (found := self._field(Known(owner), name)):
                    return found
            for fact in self.imports(file, f"static {STAR}"):
                owner = self._full(fact.module, file)
                if owner and (found := self._field(Known(owner), name)):
                    return found
            named = self.named(name, place, file)
            return (named, Known(named)) if isinstance(named, Symbol) else (None, Outside(name))
        _, before, name = x
        kind = _upper(self.value(before, place, file))
        for one in kind.kinds if isinstance(kind, Loose) else (kind,):
            if found := self._field(one, name):
                return found
            if isinstance(one, Known) and (inner := self._member_class(one.symbol, name)):
                return inner, Known(inner)
        if isinstance(kind, Outside) and before[0] in {"n", "f"}:
            path = f"{kind.name}.{name}"
            whole = self._full(path, file)
            return (whole, Known(whole)) if whole else (None, Outside(path))
        if isinstance(kind, Array):
            return None, Outside("int")
        return None, kind if isinstance(kind, Loose) else Loose()

    def _item(self, kind: Type) -> Type:
        kind = _upper(kind)
        if isinstance(kind, Array):
            return kind.item
        if isinstance(kind, Known):
            return _loose(self._outside_bases(kind))
        if isinstance(kind, Outside) and len(kind.arguments) == 1:
            return kind.arguments[0]
        return _loose([kind])

    def _either(self, left: Type, right: Type) -> Type:
        if left == right or isinstance(right, Nothing):
            return left
        if isinstance(left, Nothing) or self._fits(right, left):
            return right
        return left if self._fits(left, right) else _loose([left, right])

    # -- functions ---------------------------------------------------------

    def _abstract(self, kind: Known) -> tuple[Symbol, Known] | None:
        """The method that a lambda stands for."""
        for owner in self.lineage(kind):
            for member in self.members(owner.symbol):
                words = member.signature.partition("(")[0].split()
                if member.kind is SymbolKind.METHOD and not {"default", "static", "private"} & set(words):
                    return member, owner
        return None

    def _function_parameter(self, kind: Type, index: int) -> Type:
        kind = _upper(kind)
        if isinstance(kind, Known) and (found := self._abstract(kind)):
            method, owner = found
            kinds = self.parameters(method)
            return _replace(kinds[index], self._given(owner)) if index < len(kinds) else UNKNOWN
        if isinstance(kind, Outside) and kind.arguments:
            # `BiFunction<T, U, R>`, `Comparator<T>`: the parameters come first, in order.
            return kind.arguments[min(index, len(kind.arguments) - 1)]
        return _loose([kind])

    def _function_result(self, kind: Type) -> Type | None:
        if isinstance(kind, Known) and (found := self._abstract(kind)):
            method, owner = found
            return _replace(self._returned(method), self._given(owner))
        return kind.arguments[-1] if isinstance(kind, Outside) and kind.arguments else None

    def _lambda_parameter(self, call: Expression, number: int, index: int, file: File) -> Type:
        fact = next(iter(self.bindings(file, str(call[1]))))
        place = self.symbol(fact.scope) if fact.scope is not None else None
        written = json.loads(fact.types[0])
        found = self.call(written, place, file)
        kinds = []
        for target in found.targets:
            expected = self.parameters(target)
            if self._is_variable(target) and number >= len(expected) - 1:
                kind: Type = expected[-1].item  # type: ignore[union-attr]
            elif number < len(expected):
                kind = expected[number]
            else:
                continue
            kinds.append(self._function_parameter(_replace(kind, dict(found.given)), index))
        if kinds:
            first = kinds[0]
            return first if all(k == first for k in kinds) else _loose(kinds)
        if not found.is_certain:
            return UNKNOWN
        others = [self.value(a, place, file) for a in written[3] if a[0] != "l"]
        receiver = [self.value(written[1], place, file)] if written[1] else []
        return _loose([*(self._visible(k) for k in receiver), *others])

    def _visible(self, kind: Type) -> Type:
        """What outside code can take out of a value."""
        kind = _upper(kind)
        return Loose(_parts(self._outside_bases(kind))) if isinstance(kind, Known) else kind

    # -- calls -------------------------------------------------------------

    def call(self, x: Expression, place: Symbol | None, file: File) -> Call:
        key = (place.id if place else None, json.dumps(x))
        if key in self._calls:
            return self._calls[key]
        if key in self._running:
            return self._call(x, place, file, is_inner=True)
        self._running.add(key)
        found = self._call(x, place, file)
        self._running.discard(key)
        if not self._running:
            self._calls[key] = found
        return found

    def _call(self, x: Expression, place: Symbol | None, file: File, is_inner: bool = False) -> Call:
        _, receiver, name, written = x
        given = None if written is None else [
            # Inside a lambda, its own result says nothing yet.
            Function(a[1], UNKNOWN) if is_inner and a[0] == "l" else self._argument(a, place, file)
            for a in written
        ]
        if receiver is None:
            return self._bare(name, given or [], place, file)
        kind = _upper(self.value(receiver, place, file))
        if isinstance(kind, Loose):
            for one in kind.kinds:
                one = _upper(one)
                if isinstance(one, Known) and (methods := self._methods(one, name)):
                    return self._choose(methods, one, given)
            if kind.is_open:
                return Call(self._guess(name, given), False, UNKNOWN)
            return Call((), True, _loose([kind, *(given or ())]))
        if isinstance(kind, Known):
            methods = self._methods(kind, name)
            if not given and (part := self._part(kind, name, methods)):
                return part
            if methods:
                return self._choose(methods, kind, given)
            if name == CONSTRUCTOR:
                return Call((), True, kind)
            if name == "values" and not given:
                return Call((), True, Array(kind))
            if name == "valueOf":
                return Call((), True, kind)
        if isinstance(kind, Array) and name == "clone":
            return Call((), True, kind)
        return Call((), True, _loose([self._visible(kind), *(given or ())]))

    def _argument(self, x: Expression, place: Symbol | None, file: File) -> Type:
        """`Long.MAX_VALUE`: a name from outside says nothing about the type of its value."""
        if x[0] in {"n", "f"}:
            symbol, kind = self._entity(x, place, file)
            return kind if symbol or not isinstance(kind, Outside) or kind.name == "int" else Loose()
        return self.value(x, place, file)

    def _bare(self, name: str, given: list[Type], place: Symbol | None, file: File) -> Call:
        """A call without a receiver: the innermost class that has a method with the name."""
        is_certain = True
        for scope in self._scopes(place):
            if scope.kind is SymbolKind.CLASS and isinstance(this := self._this(scope, file, ""), Known):
                methods = self._methods(this, name)
                if not given and (part := self._part(this, name, methods)):
                    return part
                if methods:
                    found = self._choose(methods, this, given)
                    return found if is_certain else replace(found, is_certain=False)
                # The class may get a method of this name from outside, before those around it.
                above = [k for k in self.lineage(this) if self._bound(k.symbol, EXTENDS)]
                is_certain = is_certain and not any(isinstance(self.bases(k)[0], Outside) for k in above)
        for alias in (f"static {name}", f"static {STAR}"):
            for fact in self.imports(file, alias):
                owner = self._full(fact.module, file)
                if owner and (methods := self._methods(Known(owner), name)):
                    return self._choose(methods, Known(owner), given)
        this = self._this(place, file, "")
        return Call((), True, _loose([self._visible(this), *given]))

    def _part(self, kind: Known, name: str, methods: list[tuple[Symbol, Known]]) -> Call | None:
        """Reading a part of a record, which nobody has to write a method for."""
        if any(self._takes(method, 0) for method, _ in methods) or not self._bound(kind.symbol, PARAMETERS):
            return None
        part = self._field(kind, name)
        return Call((part[0],), True, part[1]) if part else None

    def _guess(self, name: str, given: list[Type] | None) -> tuple[Symbol, ...]:
        return tuple(
            s for s in self.snapshot.symbols_named(name)
            if s.file.language is Language.JAVA and s.kind is SymbolKind.METHOD
            and (given is None or self._takes(s, len(given)))
        )

    def _takes(self, method: Symbol, count: int) -> bool:
        size = len(self._bound(method, PARAMETERS))
        return count >= size - 1 if self._is_variable(method) else count == size

    def _choose(
        self, methods: list[tuple[Symbol, Known]], receiver: Known, given: list[Type] | None
    ) -> Call:
        """The overload that the compiler takes, as far as the arguments are known."""
        found = methods
        is_certain = True
        if given is None:
            is_certain = len(found) == 1
        elif len(found) > 1:
            found = [m for m in found if self._takes(m[0], len(given))] or found
            for is_boxed, is_variable in ((False, False), (True, False), (True, True)):
                fits = [
                    (m, self._fit(m, given, is_boxed, is_variable)) for m in found
                    if is_variable or len(self._bound(m[0], PARAMETERS)) == len(given)
                ]
                if possible := [(m, fit) for m, fit in fits if fit is not False]:
                    found = [m for m, _ in possible]
                    sure = all(fit for _, fit in possible)
                    exact = [m for m in found if self._is_exact(m, found, given)]
                    if len(exact) == 1:
                        found = exact
                    elif len(found) > 1:
                        best = [m for m in found if all(self._is_narrower(m, o) for o in found)]
                        found = best[:1] or found
                        is_certain = sure and bool(best)
                    if not is_certain:
                        found = [m for m, _ in possible]
                    break
        method, owner = found[0]
        stands = self._given(owner)
        if given is not None:
            for expected, kind in zip(self.parameters(method), given, strict=False):
                if self._is_variable(method) and isinstance(expected, Array) and not isinstance(kind, Array) \
                        and expected is self.parameters(method)[-1]:
                    expected = expected.item
                self._infer(_replace(expected, self._given(owner)), kind, method.id, stands)
        if method.name == CONSTRUCTOR:
            result: Type = receiver
        else:
            result = _replace(self._returned(method), stands)
            if len(found) > 1 and any(self._returned(m[0]) != self._returned(method) for m in found):
                result = UNKNOWN
        result = self._settled(result, method.id)
        return Call(tuple(m for m, _ in found), is_certain, result, tuple(stands.items()))

    def _returned(self, method: Symbol) -> Type:
        written = self._bound(method, RETURN)
        return self.type(written[0], method) if written else UNKNOWN

    def _settled(self, kind: Type, method: int) -> Type:
        """A type parameter of the method that no argument tells."""
        if isinstance(kind, Parameter) and kind.owner == method:
            return UNKNOWN if kind.bound == OBJECT else kind.bound
        return kind

    def _infer(self, expected: Type, kind: Type, method: int, stands: Given) -> None:
        if isinstance(kind, Nothing) or kind == UNKNOWN:
            return
        match expected:
            case Parameter(owner, name) if owner == method:
                if (owner, name) not in stands and not isinstance(kind, Function):
                    stands[owner, name] = kind
            case Array(item) if isinstance(kind, Array):
                self._infer(item, kind.item, method, stands)
            case Known() | Outside() if isinstance(kind, Function):
                if result := self._function_result(expected):
                    self._infer(result, kind.result, method, stands)
            case Known(symbol, arguments) if isinstance(kind, Known):
                for above in self.lineage(kind):
                    if above.symbol.id == symbol.id:
                        for one, other in zip(arguments, above.arguments, strict=False):
                            self._infer(one, other, method, stands)
            case Outside(_, arguments):
                kind = _upper(kind)
                same = [k for k in self._lines(kind) if isinstance(k, Outside)]
                for above in same[:1]:
                    if len(above.arguments) == len(arguments):
                        for one, other in zip(arguments, above.arguments, strict=True):
                            self._infer(one, other, method, stands)
                if isinstance(kind, Loose) and kind.kinds and len(arguments) == 1:
                    self._infer(arguments[0], kind, method, stands)

    # -- overloads ---------------------------------------------------------

    def _fit(
        self, method: tuple[Symbol, Known], given: list[Type], is_boxed: bool, is_variable: bool
    ) -> bool | None:
        """Whether the method takes these arguments. None: nobody can tell."""
        symbol, owner = method
        expected = [_replace(kind, self._given(owner)) for kind in self.parameters(symbol)]
        if is_variable and self._is_variable(symbol):
            last = expected.pop()
            assert isinstance(last, Array)
            expected += [last.item] * (len(given) - len(expected))
        if len(expected) != len(given):
            return False
        answers = [self._fits(e, g, is_boxed) for e, g in zip(expected, given, strict=True)]
        return False if False in answers else None if None in answers else True

    def _fits(self, expected: Type, kind: Type, is_boxed: bool = False) -> bool | None:
        expected = _upper(expected)
        kind = _upper(kind)
        wanted = expected.name if isinstance(expected, Outside) else ""
        if isinstance(kind, Loose) or isinstance(expected, Loose):
            # Code from outside cannot make a type of the project that it was not given.
            is_foreign = isinstance(kind, Loose) and not kind.kinds and not kind.is_open
            return False if is_foreign and isinstance(expected, Known) else None
        if wanted in PRIMITIVES or isinstance(kind, Outside) and kind.name in PRIMITIVES:
            have = kind.simple if isinstance(kind, Outside) else ""
            if wanted in PRIMITIVES and have in PRIMITIVES:
                return _widens(have, wanted)
            if isinstance(kind, Array | Nothing | Function) or not isinstance(expected, Outside):
                return False
            if not is_boxed:
                return False
            if wanted in PRIMITIVES:
                return _widens(BOXES[have], wanted) if have in BOXES else False
            if wanted in BOXES:
                return BOXES[wanted] == have
            return expected.simple in ABOVE_BOXES or expected.simple == "Number" and have in NUMBERS
        if isinstance(kind, Nothing):
            return True
        if isinstance(kind, Function):
            if wanted == "Object":
                return False
            if isinstance(expected, Known):
                found = self._abstract(expected)
                if not found or not expected.symbol.signature.partition("interface")[1]:
                    return False
                size = len(self._bound(found[0], PARAMETERS))
                return None if kind.count is None else size == kind.count
            return False if isinstance(expected, Array) or wanted == "String" else None
        if wanted == "Object":
            return True
        if isinstance(expected, Array) or isinstance(kind, Array):
            if isinstance(expected, Array) and isinstance(kind, Array):
                return self._fits(expected.item, kind.item)
            return False
        if isinstance(expected, Known):
            if isinstance(kind, Known):
                return any(above.symbol.id == expected.symbol.id for above in self.lineage(kind))
            return False  # a class from outside cannot know one of the project
        if isinstance(kind, Known):
            if expected.simple == "String" or expected.simple in BOXES:
                return False  # final classes
            bases = [base.simple for base in self._outside_bases(kind)]
            return expected.simple in bases or (None if bases else False)
        if expected.simple == kind.simple:
            return True
        if kind.simple == "String" or kind.simple in BOXES:
            above = ABOVE_STRING if kind.simple == "String" else ABOVE_BOXES
            return expected.simple in above or (expected.simple == "Number" and BOXES.get(kind.simple) in NUMBERS)
        return False if expected.simple == "String" or expected.simple in BOXES else None

    def _is_exact(
        self, one: tuple[Symbol, Known], others: list[tuple[Symbol, Known]], given: list[Type]
    ) -> bool:
        """Whether it wins whatever the unknown arguments are.

        Nothing is narrower than the very type of an argument. Where that is unknown, all have to
        expect the same.
        """
        kinds, *rest = (
            [_simple(_replace(k, self._given(m[1]))) for k in self.parameters(m[0])] for m in (one, *others)
        )
        return len(kinds) == len(given) and all(
            not isinstance(g, Loose | Nothing | Function) and kind == _simple(g)
            or all(len(other) == len(kinds) and other[n] == kind for other in rest)
            for n, (kind, g) in enumerate(zip(kinds, given, strict=True))
        )

    def _is_narrower(self, one: tuple[Symbol, Known], other: tuple[Symbol, Known]) -> bool:
        if one[0].id == other[0].id:
            return True
        mine, theirs = self.parameters(one[0]), self.parameters(other[0])
        return len(mine) == len(theirs) and all(
            self._fits(b, a) for a, b in zip(mine, theirs, strict=True)
        )

    # -- uses --------------------------------------------------------------

    def resolve(self, ref: Ref) -> Answer:
        place = self.symbol(ref.symbol_id) if ref.symbol_id is not None else None
        written = json.loads(ref.receiver or '["?"]')
        match written:
            case ["T", path, _]:
                is_base = ref.kind is RefKind.INHERIT
                found = self.named(path, place, ref.file, is_base)
                return Answer((found,) if isinstance(found, Symbol) else (), True)
            case ["I", *_]:
                kind = self.type(written, place, ref.file)
                return Answer((kind.symbol,) if isinstance(kind, Known) else (), True)
            case ["n" | "f", *_]:
                symbol, _ = self._entity(written, place, ref.file)
                return Answer((symbol,) if symbol else (), True)
            case ["c", constant, name]:
                symbol = self._entity(constant, place, ref.file)[0] or self._entity(name, place, ref.file)[0]
                return Answer((symbol,) if symbol else (), True)
            case ["m", *_]:
                call = self.call(written, place, ref.file)
                return Answer(call.targets, call.is_certain)
        return Answer((), True)


def _is_inherited(member: Symbol, owner: Symbol) -> bool:
    """Private members count only inside the file that has them."""
    return member.file.id == owner.file.id or not _is_private(member)


def _is_private(member: Symbol) -> bool:
    return "private" in member.signature.partition("(")[0].split()


def _shared(one: str, other: str) -> int:
    """How many folders two paths have in common."""
    count = 0
    for a, b in zip(one.split("/"), other.split("/"), strict=False):
        if a != b:
            break
        count += 1
    return count


def _upper(kind: Type) -> Type:
    """What is sure about a type parameter: its bound."""
    while isinstance(kind, Parameter):
        kind = kind.bound
    return kind


def _simple(kind: Type) -> str:
    """The name of the type without packages and arguments."""
    kind = _upper(kind)
    match kind:
        case Known(symbol):
            return symbol.name
        case Outside():
            return kind.simple
        case Array(item):
            return f"{_simple(item)}[]"
    return "?"


def _replace(kind: Type, given: Given) -> Type:
    if not given:
        return kind
    match kind:
        case Parameter(owner, name):
            return given.get((owner, name), kind)
        case Known(symbol, arguments) if arguments:
            return Known(symbol, tuple(_replace(a, given) for a in arguments))
        case Outside(name, arguments) if arguments:
            return Outside(name, tuple(_replace(a, given) for a in arguments))
        case Array(item):
            return Array(_replace(item, given))
    return kind


def _parts(kinds: Iterable[Type]) -> tuple[Type, ...]:
    """The types of the project inside these types."""
    found: dict[Type, None] = {}
    for kind in kinds:
        match kind:
            case Known(_, arguments):
                found[kind] = None
                found.update(dict.fromkeys(_parts(arguments)))
            case Parameter():
                if kind.bound != OBJECT:
                    found[kind] = None
            case Outside(_, arguments):
                found.update(dict.fromkeys(_parts(arguments)))
            case Array(item):
                found.update(dict.fromkeys(_parts([item])))
            case Loose(inner):
                found.update(dict.fromkeys(inner))
            case Function(_, result):
                found.update(dict.fromkeys(_parts([result])))
    return tuple(found)


def _loose(kinds: list[Type]) -> Loose:
    return Loose(_parts(kinds), any(_is_open(kind) for kind in kinds))


def _is_open(kind: Type) -> bool:
    match kind:
        case Loose(_, is_open):
            return is_open
        case Outside(_, arguments):
            return any(map(_is_open, arguments))
        case Function(_, result):
            return _is_open(result)
    return False


def _widens(kind: str, wanted: str) -> bool:
    if kind == wanted:
        return True
    if kind == "char":
        return wanted in NUMBERS[2:]
    return kind in NUMBERS and wanted in NUMBERS and NUMBERS.index(kind) <= NUMBERS.index(wanted)


def _operation(operator: str, left: Type, right: Type) -> Type:
    if operator == "+" and STRING in (left, right):
        return STRING
    names = [
        BOXES.get(kind.simple, kind.simple) if isinstance(kind, Outside) else "" for kind in (left, right)
    ]
    if "boolean" in names:
        return Outside("boolean")
    if operator in {"<<", ">>", ">>>"}:
        names = names[:1]
    if all(name in NUMBERS or name == "char" for name in names):
        sizes = [NUMBERS.index(name) if name in NUMBERS else 0 for name in names]
        return Outside(NUMBERS[max(2, *sizes)])
    return UNKNOWN
