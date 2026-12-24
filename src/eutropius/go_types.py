"""The types of Go expressions, as far as the project declares them.

Packages from outside, the standard library included, are not read. What they return can only be of
a type of the project if they were given one: `Loose`.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from functools import cache, cached_property

from .go import (
    ALIAS,
    DOT,
    EMBEDDED,
    GENERICS,
    IMPORT,
    PACKAGE,
    RECEIVER,
    TYPE,
    Expression,
)
from .model import Answer, File, Language, Ref, RefKind, Symbol, SymbolKind
from .store import Snapshot

TESTS = "_test"


@dataclass(frozen=True, slots=True)
class Folder:
    """A package: files in one folder with the same package clause."""

    path: str
    name: str


@dataclass(frozen=True, slots=True)
class Named:
    symbol: Symbol
    arguments: tuple[Type, ...] = ()


@dataclass(frozen=True, slots=True)
class Outside:
    """A basic type, or a package or type that is not in the project."""

    name: str
    arguments: tuple[Type, ...] = ()


@dataclass(frozen=True, slots=True)
class Items:
    """Slice, array or channel."""

    item: Type
    is_channel: bool = False


@dataclass(frozen=True, slots=True)
class Pairs:
    """Map."""

    key: Type
    value: Type


@dataclass(frozen=True, slots=True)
class Function:
    given: tuple[Type, ...]
    returned: tuple[Type, ...]
    is_variadic: bool = False
    owner: int | None = field(default=None, compare=False)
    """The generic function whose type parameters the arguments tell."""


@dataclass(frozen=True, slots=True)
class Plain:
    """A struct or interface without a name."""

    parts: tuple[tuple[str, Type], ...]


@dataclass(frozen=True, slots=True)
class Parameter:
    owner: int
    name: str


@dataclass(frozen=True, slots=True)
class Several:
    """The results of a call."""

    kinds: tuple[Type, ...]


@dataclass(frozen=True, slots=True)
class Loose:
    """Made by code outside the project, from values of these types."""

    kinds: tuple[Type, ...] = ()
    is_open: bool = False
    is_told: bool = False
    """Whether the types are its type arguments, and not just those of the values it was given."""


Type = Folder | Named | Outside | Items | Pairs | Function | Plain | Parameter | Several | Loose
UNKNOWN = Loose(is_open=True)
Given = dict[Parameter, Type]
FIRST_ARGUMENT = frozenset({"make", "new", "append", "min", "max"})
"""Built-in functions that return something of the type of their first argument."""


@dataclass(slots=True)
class Contents:
    names: dict[str, list[Symbol]] = field(default_factory=lambda: defaultdict(list))
    methods: dict[str, dict[str, list[Symbol]]] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(list))
    )


class GoTypes:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.members = cache(snapshot.members)
        self.symbol = cache(snapshot.symbol)
        self.bindings = cache(snapshot.bindings)
        self.imports = cache(snapshot.imports)
        self._import = cache(self._import)
        self._imported = cache(self._imported)
        self.implementers = cache(self.implementers)
        self._running: set[object] = set()
        self._values: dict[tuple[int, str], Type] = {}

    # -- packages ----------------------------------------------------------

    @cached_property
    def _home(self) -> dict[int, Folder]:
        """The package of every file."""
        return {
            file.id: Folder(
                file.path.rpartition("/")[0],
                next((fact.module for fact in self.imports(file, PACKAGE)), ""),
            )
            for file in self.snapshot.files.values() if file.language is Language.GO
        }

    @cached_property
    def _packages(self) -> dict[Folder, Contents]:
        found: dict[Folder, Contents] = defaultdict(Contents)
        for file in self.snapshot.files.values():
            if file.language is Language.GO:
                contents = found[self._home[file.id]]
                for symbol in self.snapshot.top_level(file):
                    if symbol.kind is SymbolKind.METHOD:
                        owner = symbol.qualname.rpartition(".")[0]
                        contents.methods[owner][symbol.name].append(symbol)
                    else:
                        contents.names[symbol.name].append(symbol)
        return found

    @cached_property
    def _folders(self) -> dict[str, Folder]:
        """The package that others import, by folder. Tests and scripts can stand next to it."""
        count = Counter(self._home.values())
        found: dict[str, Folder] = {}
        for package, _ in sorted(count.items(), key=lambda item: (item[1], item[0].name)):
            if not package.name.endswith(TESTS):
                found[package.path] = package
        return found

    def _import(self, path: str) -> Folder | None:
        modules = [p for p in self.snapshot.packages if p.is_go and f"{path}/".startswith(f"{p.name}/")]
        for module in sorted(modules, key=lambda p: -len(p.name)):
            inner = path[len(module.name) :].strip("/")
            if found := self._folders.get("/".join(filter(None, [module.folder, inner]))):
                return found
        return self._folders.get(f"vendor/{path}")

    def _imported(self, file: File, name: str) -> Folder | Outside | None:
        """The package that a name stands for in a file."""
        for fact in self.imports(file, name):
            return self._import(fact.module) or Outside(fact.module)
        for fact in self.imports(file, IMPORT):
            found = self._import(fact.module)
            if found and found.name == name:
                return found
            if not found and _is_named(fact.module, name):
                return Outside(fact.module)
        return None

    # -- names -------------------------------------------------------------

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

    def _find(self, name: str, place: Symbol | None, file: File) -> list[Symbol]:
        """What a plain name means: a type inside the function, or something of the package."""
        inner, _, line = name.partition(":")
        if line:
            return [
                m for scope in self._scopes(place) for m in self.members(scope)
                if m.name == inner and m.start_line == int(line)
            ]
        home = self._home[file.id]
        if found := self._packages[home].names.get(name):
            return _near(found, file)
        for fact in self.imports(file, DOT):
            package = self._import(fact.module)
            if package and (found := self._packages[package].names.get(name)):
                return _near(found, file)
        return []

    def _parameter(self, name: str, place: Symbol | None) -> Parameter | None:
        for scope in self._scopes(place):
            if name in self._bound(scope, GENERICS):
                return Parameter(scope.id, name)
            for written in self._bound(scope, RECEIVER):
                names = [a[1] for a in written[2] if a[0] == "N"]
                if name in names:
                    owner = self.owner(scope)
                    own = self._bound(owner, GENERICS) if owner else []
                    if owner and names.index(name) < len(own):
                        return Parameter(owner.id, own[names.index(name)])
        return None

    def owner(self, method: Symbol) -> Symbol | None:
        """The type of a method, which can stand in another file."""
        if method.parent_id is not None:
            return self.symbol(method.parent_id)
        found = self._packages[self._home[method.file.id]].names.get(method.qualname.rpartition(".")[0], [])
        return next((s for s in found if s.kind is SymbolKind.CLASS), None)

    # -- types -------------------------------------------------------------

    def type(self, x: Expression, place: Symbol | None, file: File) -> Type:
        match x:
            case ["N", name, arguments]:
                given = tuple(self.type(a, place, file) for a in arguments)
                before, _, last = name.rpartition(".")
                if before:
                    package = self._imported(file, before)
                    found = self._packages[package].names.get(last, []) if isinstance(package, Folder) else []
                    return self._instance(found, given) or Outside(name, given)
                if parameter := self._parameter(name, place):
                    return parameter
                return self._instance(self._find(name, place, file), given) or Outside(name, given)
            case ["S", item]:
                return Items(self.type(item, place, file))
            case ["C", item]:
                return Items(self.type(item, place, file), is_channel=True)
            case ["M", key, value]:
                return Pairs(self.type(key, place, file), self.type(value, place, file))
            case ["F", given, returned, is_variadic]:
                return Function(
                    tuple(self.type(a, place, file) for a in given),
                    tuple(self.type(a, place, file) for a in returned), is_variadic,
                )
            case ["U", parts]:
                return Plain(tuple((name, self.type(kind, place, file)) for name, kind in parts))
        return UNKNOWN

    def _instance(self, found: list[Symbol], given: tuple[Type, ...]) -> Type | None:
        symbol = next((s for s in found if s.kind is SymbolKind.CLASS), None)
        if symbol is None:
            return None
        if ("alias", symbol.id) not in self._running and (alias := self._bound(symbol, ALIAS)):
            self._running.add(("alias", symbol.id))
            kind = self.value(alias[0], symbol, symbol.file)
            self._running.discard(("alias", symbol.id))
            return _replace(kind, self._given(Named(symbol, given)))
        return Named(symbol, given)

    def _given(self, kind: Named) -> Given:
        names = self._bound(kind.symbol, GENERICS)
        return {
            Parameter(kind.symbol.id, name): argument
            for name, argument in zip(names, kind.arguments, strict=False)
        }

    def _under(self, kind: Type) -> Type:
        """What a type is made of, with names and type parameters taken away."""
        for _ in range(len(self._running) + 100):
            if isinstance(kind, Parameter):
                owner = self.symbol(kind.owner)
                bound = self._bound(owner, f"[{kind.name}]")
                kind = self.type(bound[0], owner, owner.file) if bound else UNKNOWN
            elif isinstance(kind, Named) and (written := self._bound(kind.symbol, TYPE)):
                kind = _replace(self.value(written[0], kind.symbol, kind.symbol.file), self._given(kind))
            else:
                break
        return kind

    # -- members -----------------------------------------------------------

    def select(self, kind: Type, name: str) -> tuple[list[Symbol], Type] | None:
        """The field or method `name`, the one with the least embedding first."""
        level: list[Type] = [kind]
        seen: set[int] = set()
        while level:
            below: list[Type] = []
            for one in level:
                if isinstance(one, Parameter):
                    one = self._under(one)
                if isinstance(one, Plain):
                    for part, held in one.parts:
                        if part == name:
                            return [], held
                if not isinstance(one, Named) or one.symbol.id in seen:
                    continue
                seen.add(one.symbol.id)
                given = self._given(one)
                if found := self._methods(one.symbol).get(name):
                    return found, _replace(self._held(found[0]), given)
                holder = one
                under = self._under(one)
                if isinstance(under, Named) and under.symbol.id != one.symbol.id:
                    holder, given = under, self._given(under)  # `type Mine Theirs` keeps the fields
                elif isinstance(under, Plain):
                    below.append(under)
                for member in self.members(holder.symbol):
                    if member.name == name and member.kind is not SymbolKind.CLASS:
                        return [member], _replace(self._held(member), given)
                    below += [
                        _replace(self.type(w, member, member.file), given)
                        for w in self._bound(member, EMBEDDED)
                    ]
                below += [
                    _replace(self.type(w, holder.symbol, holder.symbol.file), given)
                    for w in self._bound(holder.symbol, EMBEDDED)
                ]
            level = below
        return None

    def _methods(self, symbol: Symbol) -> dict[str, list[Symbol]]:
        if symbol.parent_id is not None:
            return {}
        return self._packages[self._home[symbol.file.id]].methods.get(symbol.name, {})

    def _held(self, symbol: Symbol) -> Type:
        """The type of a field, variable or function."""
        key = ("held", symbol.id)
        if key in self._running:
            return UNKNOWN
        self._running.add(key)
        written = self._bound(symbol, TYPE)
        kind = self.value(written[0], symbol, symbol.file) if written else UNKNOWN
        self._running.discard(key)
        if isinstance(kind, Function) and self._bound(symbol, GENERICS):
            return Function(kind.given, kind.returned, kind.is_variadic, symbol.id)
        return kind

    # -- expressions -------------------------------------------------------

    def entity(self, x: Expression, place: Symbol | None, file: File) -> tuple[list[Symbol], Type, bool]:
        """What a name stands for, its type, and whether that is certain."""
        if x[0] == "n":
            if found := self._find(x[1], place, file):
                return found, self._of(found[0]), True
            if parameter := self._parameter(x[1], place):
                return [], parameter, True
            return [], self._imported(file, x[1]) or Outside(x[1]), True
        _, before, name = x
        kind = self.value(before, place, file)
        if isinstance(kind, Several) and kind.kinds:
            kind = kind.kinds[0]
        if isinstance(kind, Folder):
            found = _near(self._packages[kind].names.get(name, []), file)
            return found, self._of(found[0]) if found else UNKNOWN, True
        if isinstance(kind, Loose):
            for one in kind.kinds:
                if selected := self.select(one, name):
                    return *selected, kind.is_told
            return [], kind, not kind.is_open and (kind.is_told or not kind.kinds)
        if isinstance(kind, Outside):
            return [], Loose(_parts([kind]), is_told=True) if kind.arguments else Outside(f"{kind.name}.{name}"), True
        if selected := self.select(kind, name):
            return *selected, True
        return [], Loose(), True  # from an embedded type outside the project

    def _of(self, symbol: Symbol) -> Type:
        return self._instance([symbol], ()) or self._held(symbol)

    def value(self, x: Expression, place: Symbol | None, file: File) -> Type:
        match x:
            case ["v", number]:
                return self._numbered(file, str(number))
            case ["t", kind]:
                return self.type(kind, place, file)
            case ["n" | "f", *_]:
                return self.entity(x, place, file)[1]
            case ["c", called, given]:
                return self._call(called, given, place, file)
            case ["g", called, given]:
                return self._with(called, tuple(self.type(a, place, file) for a in given), place, file)
            case ["i", inner]:
                return self._item(self.value(inner, place, file))
            case ["K", inner]:
                kind = self._under(self.value(inner, place, file))
                return kind.key if isinstance(kind, Pairs) else UNKNOWN
            case ["o", inner, index]:
                return self._looped(self._under(self.value(inner, place, file)), index)
            case ["r", inner, index]:
                kind = self.value(inner, place, file)
                if isinstance(kind, Several):
                    return kind.kinds[index] if index < len(kind.kinds) else UNKNOWN
                return kind if index == 0 or isinstance(kind, Loose) else Outside("bool")
            case ["b", left, right]:
                kind = self.value(left, place, file)
                return self.value(right, place, file) if isinstance(kind, Outside) else kind
        return UNKNOWN

    def _numbered(self, file: File, number: str) -> Type:
        key = (file.id, number)
        if key in self._values:
            return self._values[key]
        if key in self._running:
            return UNKNOWN
        self._running.add(key)
        kind: Type = UNKNOWN
        for fact in self.bindings(file, number):
            place = self.symbol(fact.scope) if fact.scope is not None else None
            kind = self.value(json.loads(fact.types[0]), place, file)
        self._running.discard(key)
        if not self._running:
            self._values[key] = kind  # while something else is running, it may be incomplete
        return kind

    def _item(self, kind: Type) -> Type:
        kind = self._under(kind)
        if isinstance(kind, Items):
            return kind.item
        if isinstance(kind, Pairs):
            return kind.value
        return self._inner(kind)

    def _looped(self, kind: Type, index: int) -> Type:
        if isinstance(kind, Items):
            return kind.item if index or kind.is_channel else Outside("int")
        if isinstance(kind, Pairs):
            return kind.value if index else kind.key
        if isinstance(kind, Function) and kind.given and isinstance(made := self._under(kind.given[0]), Function):
            return made.given[index] if index < len(made.given) else UNKNOWN  # `func(yield func(K, V) bool)`
        return self._inner(kind)

    def _inner(self, kind: Type) -> Type:
        """Items of something from outside: `slices.Values(items)` has those of `items`."""
        if not isinstance(kind, Loose):
            return _loose([kind])
        under = [u for k in kind.kinds if isinstance(u := self._under(k), Items | Pairs)]
        return Loose(_parts([kind, *under]), kind.is_open, kind.is_told)

    def _with(self, called: Expression, given: tuple[Type, ...], place: Symbol | None, file: File) -> Type:
        kind = self.value(called, place, file)
        if isinstance(kind, Named):
            return Named(kind.symbol, given)
        if isinstance(kind, Function) and kind.owner is not None:
            names = self._bound(self.symbol(kind.owner), GENERICS)
            stands = {Parameter(kind.owner, n): g for n, g in zip(names, given, strict=False)}
            replaced = _replace(kind, stands)
            assert isinstance(replaced, Function)
            is_whole = len(given) == len(names)
            return Function(
                replaced.given, replaced.returned, replaced.is_variadic, None if is_whole else kind.owner
            )
        if isinstance(kind, Outside):
            return Outside(kind.name, given)
        return self._item(kind)

    def _call(self, called: Expression, given: list[Expression], place: Symbol | None, file: File) -> Type:
        kind = self.value(called, place, file)
        if self._is_type(called, place, file):
            return kind
        if isinstance(kind, Outside) and called[0] == "n" and called[1] in FIRST_ARGUMENT and given:
            return self.value(given[0], place, file)
        under = self._under(kind)
        if isinstance(under, Function):
            if under.owner is not None:
                stands: Given = {}
                expected = list(under.given)
                if under.is_variadic and isinstance(last := expected[-1], Items):
                    expected[-1:] = [last.item] * max(len(given) - len(expected) + 1, 0)
                for one, x in zip(expected, given, strict=False):
                    self._infer(one, self.value(x, place, file), under.owner, stands)
                names = self._bound(self.symbol(under.owner), GENERICS)
                for name in names:
                    stands.setdefault(Parameter(under.owner, name), UNKNOWN)
                under = _replace(under, stands)
                assert isinstance(under, Function)
            return under.returned[0] if len(under.returned) == 1 else Several(under.returned)
        if kind == UNKNOWN:
            return UNKNOWN
        if isinstance(kind, Outside) and kind.arguments or isinstance(kind, Loose) and kind.is_told:
            return _loose([kind])
        before = [self.value(called[1], place, file)] if called[0] == "f" else []
        return _loose([kind, *before, *(self.value(x, place, file) for x in given)])

    def _is_type(self, x: Expression, place: Symbol | None, file: File) -> bool:
        """`Name(x)` converts if `Name` is a type."""
        if x[0] == "g":
            return self._is_type(x[1], place, file)
        if x[0] == "t":
            return x[1][0] != "F"  # a function literal that is called right away
        if x[0] in {"n", "f"}:
            found, kind, _ = self.entity(x, place, file)
            return any(s.kind is SymbolKind.CLASS for s in found) or not found and isinstance(kind, Parameter)
        return False

    def _infer(self, expected: Type, kind: Type, owner: int, stands: Given) -> None:
        if kind == UNKNOWN:
            return
        match expected:
            case Parameter() if expected.owner == owner:
                stands.setdefault(expected, kind)
            case Items(item):
                kind = self._under(kind)
                if isinstance(kind, Items):
                    self._infer(item, kind.item, owner, stands)
            case Pairs(key, value):
                kind = self._under(kind)
                if isinstance(kind, Pairs):
                    self._infer(key, kind.key, owner, stands)
                    self._infer(value, kind.value, owner, stands)
            case Function(given, returned):
                kind = self._under(kind)
                if isinstance(kind, Function):
                    for one, other in zip((*given, *returned), (*kind.given, *kind.returned), strict=False):
                        self._infer(one, other, owner, stands)
            case Named(symbol, arguments) if isinstance(kind, Named) and kind.symbol.id == symbol.id:
                for one, other in zip(arguments, kind.arguments, strict=False):
                    self._infer(one, other, owner, stands)
            case Named() if arguments_of(expected):
                under = self._under(expected)
                if isinstance(under, Function | Items | Pairs):
                    self._infer(under, kind, owner, stands)

    # -- interfaces --------------------------------------------------------

    def _is_interface(self, symbol: Symbol) -> bool:
        return symbol.kind is SymbolKind.CLASS and symbol.signature.endswith("interface")

    def _wanted(self, interface: Symbol, seen: frozenset[int] = frozenset()) -> dict[str, Type]:
        """The methods that a type needs, those of embedded interfaces included."""
        found = {
            m.name: self._held(m) for m in self.members(interface) if m.kind is SymbolKind.METHOD
        }
        for written in self._bound(interface, EMBEDDED):
            kind = self.type(written, interface, interface.file)
            if isinstance(kind, Named) and kind.symbol.id not in seen and self._is_interface(kind.symbol):
                inner = self._wanted(kind.symbol, seen | {interface.id})
                found |= {name: _replace(k, self._given(kind)) for name, k in inner.items()}
        return found

    def implementers(self, interface: Symbol) -> tuple[Symbol, ...]:
        """Types with all methods of an interface. Go asks for no more than that."""
        wanted = self._wanted(interface)
        if not wanted:
            return ()
        rarest = min((self._with_method(name) for name in wanted), key=len)
        return tuple(s for s in rarest.values() if s.id != interface.id and self._has(s, wanted))

    def _with_method(self, name: str) -> dict[int, Symbol]:
        """Types that have a method, also those that get it from an embedded one."""
        found: dict[int, Symbol] = {}
        pending = [
            owner for s in self.snapshot.symbols_named(name)
            if s.file.language is Language.GO and s.kind is SymbolKind.METHOD and (owner := self.owner(s))
        ]
        while pending:
            symbol = pending.pop()
            if symbol.id in found:
                continue
            found[symbol.id] = symbol
            pending += self._embedders.get(symbol.id, [])
        return {k: s for k, s in found.items() if not self._is_interface(s)}

    @cached_property
    def _embedders(self) -> dict[int, list[Symbol]]:
        found: dict[int, list[Symbol]] = defaultdict(list)
        for contents in self._packages.values():
            for symbols in contents.names.values():
                for symbol in symbols:
                    if symbol.kind is not SymbolKind.CLASS:
                        continue
                    for holder in (symbol, *self.members(symbol)):
                        for written in self._bound(holder, EMBEDDED):
                            kind = self.type(written, holder, holder.file)
                            if isinstance(kind, Named):
                                found[kind.symbol.id].append(symbol)
        return found

    def _has(self, symbol: Symbol, wanted: dict[str, Type]) -> bool:
        for name, kind in wanted.items():
            found = self.select(Named(symbol), name)
            if not found or not found[0] or found[0][0].kind is not SymbolKind.METHOD:
                return False
            if not _agree(found[1], kind):
                return False
        return True

    def implementations(self, method: Symbol) -> list[Symbol]:
        """The methods behind a method of an interface."""
        interface = self.owner(method)
        if not interface or not self._is_interface(interface):
            return []
        found: dict[int, Symbol] = {}
        for symbol in self.implementers(interface):
            if selected := self.select(Named(symbol), method.name):
                found.update({s.id: s for s in selected[0]})
        found.pop(method.id, None)
        return list(found.values())

    def interfaces(self, method: Symbol) -> list[Symbol]:
        """The methods of interfaces that a method can be called through."""
        if method.kind is not SymbolKind.METHOD or method.parent_id is not None:
            return []
        return [
            s for s in self.snapshot.symbols_named(method.name)
            if s.file.language is Language.GO and s.kind is SymbolKind.METHOD and s.parent_id is not None
            and method in self.implementations(s)
        ]

    # -- uses --------------------------------------------------------------

    def resolve(self, ref: Ref) -> Answer:
        place = self.symbol(ref.symbol_id) if ref.symbol_id is not None else None
        x = json.loads(ref.receiver or '["?"]')
        match x:
            case ["N", name, _]:
                before, _, last = name.rpartition(".")
                if before:
                    package = self._imported(ref.file, before)
                    found = self._packages[package].names.get(last, []) if isinstance(package, Folder) else []
                    return Answer(tuple(_near(found, ref.file)), True)
                if self._parameter(name, place):
                    return Answer((), True)
                return Answer(tuple(self._find(name, place, ref.file)), True)
            case ["k", kind, other]:
                held = self.value(kind, place, ref.file)
                under = self._under(held)
                if isinstance(under, Named) and (found := self.select(under, ref.name)):
                    return Answer(tuple(found[0]), True)
                if isinstance(under, Named | Plain) or other[0] == "v":
                    return Answer((), True)
                # A constant as key of a map, or a field: only the package outside could tell.
                is_map = isinstance(under, Pairs | Items)
                return Answer(tuple(self.entity(other, place, ref.file)[0]), is_map)
            case ["n" | "f", *_]:
                found, _, is_certain = self.entity(x, place, ref.file)
                if not found and not is_certain:
                    wanted = {SymbolKind.METHOD} if ref.kind is RefKind.CALL else {SymbolKind.METHOD, SymbolKind.VARIABLE}
                    found = [
                        s for s in self.snapshot.symbols_named(ref.name)
                        if s.file.language is Language.GO and s.kind in wanted
                        and (s.kind is SymbolKind.METHOD or s.parent_id is not None)
                    ]
                return Answer(tuple(found), is_certain)
        return Answer((), True)


def arguments_of(kind: Type) -> tuple[Type, ...]:
    return kind.arguments if isinstance(kind, Named | Outside) else ()


def _is_named(path: str, name: str) -> bool:
    """Whether a package from outside goes by a name: `gopkg.in/yaml.v3`, `x/go-redis/v9`."""
    parts = path.split("/")
    if len(parts) > 1 and parts[-1][:1] == "v" and parts[-1][1:].isdigit():
        parts.pop()
    last = parts[-1].partition(".v")[0] if ".v" in parts[-1] else parts[-1]
    return name in {last, last.replace("-", "_"), last.replace("-", ""), *last.replace(".", "-").split("-")}


def _near(found: list[Symbol], file: File) -> list[Symbol]:
    """A name can be defined once for each platform. In the same file, that one is meant."""
    return [s for s in found if s.file.id == file.id] or found


def _agree(one: Type, other: Type) -> bool:
    """Whether two types can be the same. Type parameters can be anything."""
    if isinstance(one, Parameter | Loose) or isinstance(other, Parameter | Loose):
        return True
    match one, other:
        case Named(a), Named(b):
            return a.id == b.id
        case Outside(a), Outside(b):
            same = {"any": "interface{}", "byte": "uint8", "rune": "int32"}
            return same.get(a, a).rpartition(".")[2] == same.get(b, b).rpartition(".")[2]
        case Items(a), Items(b):
            return _agree(a, b)
        case Pairs(a, b), Pairs(c, d):
            return _agree(a, c) and _agree(b, d)
        case Function(a, b), Function(c, d):
            return len(a) == len(c) and len(b) == len(d) and all(map(_agree, (*a, *b), (*c, *d)))
        case Plain(), Plain():
            return True
    return False


def _replace(kind: Type, given: Given) -> Type:
    if not given:
        return kind
    match kind:
        case Parameter():
            return given.get(kind, kind)
        case Named(symbol, arguments) if arguments:
            return Named(symbol, tuple(_replace(a, given) for a in arguments))
        case Outside(name, arguments) if arguments:
            return Outside(name, tuple(_replace(a, given) for a in arguments))
        case Items(item, is_channel):
            return Items(_replace(item, given), is_channel)
        case Pairs(key, value):
            return Pairs(_replace(key, given), _replace(value, given))
        case Function(a, b, is_variadic, owner):
            return Function(
                tuple(_replace(k, given) for k in a), tuple(_replace(k, given) for k in b), is_variadic, owner
            )
        case Plain(parts):
            return Plain(tuple((name, _replace(k, given)) for name, k in parts))
    return kind


def _parts(kinds: Iterable[Type]) -> tuple[Type, ...]:
    """The types of the project inside these types."""
    found: dict[Type, None] = {}
    for kind in kinds:
        match kind:
            case Named(_, arguments):
                found[kind] = None
                inner = arguments
            case Parameter():
                found[kind] = None
                inner = ()
            case Outside(_, arguments):
                inner = arguments
            case Items(item):
                inner = (item,)
            case Pairs(key, value):
                inner = (key, value)
            case Function(_, returned):
                inner = returned
            case Several(inner) | Loose(inner):
                pass
            case _:
                inner = ()
        found.update(dict.fromkeys(_parts(inner)))
    return tuple(found)


def _loose(kinds: list[Type]) -> Loose:
    is_told = len(kinds) == 1 and (
        isinstance(kinds[0], Outside) or isinstance(kinds[0], Loose) and kinds[0].is_told
    )
    return Loose(_parts(kinds), any(isinstance(k, Loose) and k.is_open for k in kinds), is_told)
