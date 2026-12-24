"""Decide what a reference points at, while answering the query.

Relations are never stored. A changed file only replaces its own facts, so no other file
can keep a stale edge.
"""

from __future__ import annotations

import builtins
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache, cached_property
from pathlib import PurePosixPath

from .assembly_names import ASSEMBLY, AssemblyNames
from .cpp_types import CppTypes, is_constructor
from .extract import SUFFIXES, PythonExtractor, ScriptExtractor
from .go_types import GoTypes
from .java_types import JavaTypes
from .model import (
    DEFAULT_EXPORT,
    RETURN,
    STAR,
    UNKNOWN,
    Confidence,
    File,
    ImportFact,
    Language,
    Ref,
    RefKind,
    Symbol,
    SymbolKind,
)
from .rust_types import RustTypes
from .smali_names import SmaliNames
from .store import Snapshot


@dataclass(frozen=True, slots=True)
class Link:
    """One end of a relation. `alternatives` counts equally likely targets of a guess."""

    symbol: Symbol | None
    file: File
    line: int
    confidence: Confidence
    alternatives: int = 1
    is_call: bool = True
    """False only for assembly that uses an address without going there."""


@dataclass(frozen=True, slots=True)
class Resolution:
    targets: tuple[Symbol, ...]
    confidence: Confidence


NOTHING = Resolution((), Confidence.RESOLVED)

_CLASS_OF = {
    language: "__class__" if language is Language.PYTHON else "constructor" for language in Language
}
_PRIMITIVES = frozenset(
    {"string", "number", "boolean", "bigint", "symbol", "void", "null", "undefined", "never"}
)
_ANYTHING = frozenset({"Any", "any", "unknown", "object", "Object", "type"})
"""Types that say nothing about the value."""


def _is_class_name(language: Language, name: str) -> bool:
    """Whether something outside the project is a class, going by its name.

    An instance of an outside class is an outside object. What an outside *function* returns can
    be ours: `getattr`, `next` and `copy` hand back what they were given.
    """
    if name in _ANYTHING:
        return False
    if language is Language.PYTHON and hasattr(builtins, name):
        return isinstance(getattr(builtins, name), type)
    if language is not Language.PYTHON and name in _PRIMITIVES:
        return True
    return name.lstrip("_")[:1].isupper()

Entity = Symbol | File


def _is_call(ref: Ref) -> bool:
    return ref.file.language not in ASSEMBLY or ref.kind is RefKind.CALL


class Resolver:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self._symbols: dict[int, Symbol] = {}
        self._resolved: dict[tuple[int, int | None, str | None, str, int], Resolution] = {}
        self._lineages: dict[int, list[Symbol]] = {}
        self._users: dict[str, dict[int, list[tuple[Ref, Resolution]]]] = {}
        self.module = cache(self.module)
        self.rust = RustTypes(snapshot)
        self.cpp = CppTypes(snapshot)
        self.assembly = AssemblyNames(snapshot)
        self.go = GoTypes(snapshot)
        self.java = JavaTypes(snapshot)
        self.smali = SmaliNames(snapshot)
        self._by_stem: dict[str, list[File]] = {}
        for file in snapshot.files.values():
            stem = next(reversed(_module_parts(file)), "")
            self._by_stem.setdefault(stem, []).append(file)

    # -- relations ---------------------------------------------------------

    def callers(self, symbol: Symbol) -> list[Link]:
        """Uses of `symbol` anywhere in the project, itself excluded."""
        if symbol.file.language is Language.CPP and is_constructor(symbol):
            owner = self.cpp.owner(symbol)
            return self.callers(owner) if owner else []
        links = [
            link
            for declared in (*self.assembly.declarations(symbol), *self.smali.declared(symbol))
            for link in self.callers(declared)
        ]
        for name in sorted(self.names(symbol)):
            for ref, resolution in self._users_by_target(name).get(symbol.id, ()):
                if ref.symbol_id == symbol.id or ref.kind is RefKind.IMPLEMENT:
                    continue
                user = self.symbol(ref.symbol_id) if ref.symbol_id is not None else None
                links.append(
                    Link(
                        user, ref.file, ref.line, resolution.confidence, len(resolution.targets),
                        _is_call(ref),
                    )
                )
        return links

    def names(self, symbol: Symbol) -> set[str]:
        """What the symbol is called anywhere, renaming imports included."""
        return {symbol.name} | self.snapshot.aliases_of(symbol.name) | self._default_names(symbol)

    def _users_by_target(self, name: str) -> dict[int, list[tuple[Ref, Resolution]]]:
        """Resolves every use of a name once, however many symbols share that name."""
        if name not in self._users:
            users: dict[int, list[tuple[Ref, Resolution]]] = {}
            for ref in self.snapshot.refs_named(name):
                resolution = self.resolve(ref)
                for target in resolution.targets:
                    users.setdefault(target.id, []).append((ref, resolution))
            self._users[name] = users
        return self._users[name]

    def callees(self, symbol: Symbol) -> list[Link]:
        """Project symbols that `symbol` uses."""
        definitions = self.assembly.definitions(symbol) or self.smali.native(symbol)
        links = {
            s.id: Link(s, s.file, s.start_line, Confidence.RESOLVED, len(definitions))
            for s in definitions
        }
        for ref in sorted(self.snapshot.refs_within(symbol), key=_is_call, reverse=True):
            resolution = self.resolve(ref)
            for target in resolution.targets:
                is_own_label = target.parent_id == symbol.id and target.file.language in ASSEMBLY
                if target.id != symbol.id and target.id not in links and not is_own_label:
                    links[target.id] = Link(
                        target, target.file, target.start_line,
                        resolution.confidence, len(resolution.targets), _is_call(ref),
                    )
        return list(links.values())

    def _default_names(self, symbol: Symbol) -> set[str]:
        exported = self.snapshot.imports(symbol.file, DEFAULT_EXPORT)
        if any(fact.name == symbol.name for fact in exported):
            return self.snapshot.aliases_of(DEFAULT_EXPORT) - {DEFAULT_EXPORT}
        return set()

    def symbol(self, symbol_id: int) -> Symbol:
        if symbol_id not in self._symbols:
            self._symbols[symbol_id] = self.snapshot.symbol(symbol_id)
        return self._symbols[symbol_id]

    # -- references --------------------------------------------------------

    def resolve(self, ref: Ref) -> Resolution:
        """The same expression in the same place always means the same thing."""
        key = (ref.file.id, ref.symbol_id, ref.receiver, ref.name, ref.line)
        if key not in self._resolved:
            # `class Page(Page.Base)` needs its own base to find its base.
            self._resolved[key] = NOTHING
            self._resolved[key] = self._resolve(ref)
        return self._resolved[key]

    def _resolve(self, ref: Ref) -> Resolution:
        if names := self._own_rules(ref.file.language):
            answer = names.resolve(ref)
            if not answer.targets and ref.file.language in {Language.RUST, Language.CPP}:
                answer = self.assembly.passed_on(ref)
            sure = Confidence.RESOLVED if answer.is_certain else Confidence.GUESS
            return Resolution(answer.targets, sure)
        if ref.receiver is None:
            return self._certain(self._name(ref.file, ref.symbol_id, ref.name, ref.line))
        if ref.receiver == "super":
            owner = self._enclosing_class(ref.symbol_id)
            member = self._inherited(owner, ref.name, {owner.id}) if owner else None
            if member or not owner or self._has_outside_base(owner):
                return self._certain(member)
            # A mixin: the method belongs to a class it gets combined with.
        if ref.receiver in _self_receivers(ref.file.language):
            owner = self._enclosing_class(ref.symbol_id)
            member = self._member(owner, ref.name) if owner else None
            if member:
                return self._certain(member)
            if owner and self._holds(owner, ref.name):
                return NOTHING
        elif ref.receiver and ref.receiver != "super":
            known, owners = self._owners(ref.file, ref.symbol_id, ref.receiver, ref.line, frozenset())
            if known:
                found = next((f for o in owners if (f := self._attribute(o, ref.name))), None)
                held = ref.kind is RefKind.ATTRIBUTE and any(
                    isinstance(o, Symbol) and self._holds(o, ref.name) for o in owners
                )
                # A module shows all it has. A class can get more from a base outside the project.
                if found or held or all(isinstance(owner, File) for owner in owners):
                    return self._certain(found)
                # Ours, but the member is out of sight: say `maybe` rather than nothing.
        methods = tuple(
            s
            for s in self.snapshot.symbols_named(ref.name)
            if s.kind is SymbolKind.METHOD and same_family(s.file, ref.file)
            and (ref.kind is not RefKind.ATTRIBUTE or _is_property(s))
        )
        return Resolution(methods, Confidence.GUESS)

    def _own_rules(self, language: Language) -> RustTypes | AssemblyNames | CppTypes | GoTypes | JavaTypes | SmaliNames | None:
        if language in ASSEMBLY:
            return self.assembly
        return {
            Language.RUST: self.rust, Language.CPP: self.cpp, Language.JAVA: self.java,
            Language.GO: self.go, Language.SMALI: self.smali,
        }.get(language)

    @staticmethod
    def _certain(entity: Entity | None) -> Resolution:
        if isinstance(entity, Symbol):
            return Resolution((entity,), Confidence.RESOLVED)
        return NOTHING

    def _owners(
        self,
        file: File,
        scope: int | None,
        expression: str,
        line: int | None,
        seen: frozenset[tuple[int, str]],
    ) -> tuple[bool, list[Entity]]:
        """What a dotted expression is, or is an instance of.

        Returns whether it is understood, and the classes or module inside this project. A
        library object is understood and has none.
        """
        key = (file.id, expression)
        if key in seen:
            return False, []
        seen |= {key}
        if expression.endswith("()"):
            return self._instances(file, scope, [expression[:-2]], line, seen)
        for place in self._scopes(scope):
            if place is not None and place != scope and self.symbol(place).kind.has_members:
                continue  # `self.x` is looked up below, base classes included
            if types := self._types(file, place, expression, line):
                return self._instances(file, scope, types, line, seen)
        if imported := self.snapshot.imports(file, expression):
            entity = self._imported(file, imported[0], set())
            if entity is None:
                return True, []
            return self._held_by(entity, seen)
        head, _, last = expression.rpartition(".")
        if not head:
            entity = (
                self._enclosing_class(scope)
                if expression in _self_receivers(file.language)
                else self._name(file, scope, expression, line)
            )
            return self._held_by(entity, seen) if entity else (False, [])
        understood, owners = self._owners(file, scope, head, line, seen)
        if not owners or last == _CLASS_OF[file.language]:
            return understood, owners
        for owner in owners:
            held: list[tuple[bool, list[Entity]]] = []
            for place in self._lineage(owner) if isinstance(owner, Symbol) else ():
                if types := self._attribute_types(place, last):
                    held.append(
                        self._instances(place.file, place.id, types, place.start_line, seen)
                    )
                if self.snapshot.symbols_in(place.file, last, place.id):
                    break
            if held:
                found = [entity for _, entities in held for entity in entities]
                return bool(found) or all(known for known, _ in held), found
            if entity := self._attribute(owner, last):
                return self._held_by(entity, seen)
        return False, []

    def _held_by(self, entity: Entity, seen: frozenset[tuple[int, str]]) -> tuple[bool, list[Entity]]:
        """The entity itself, or what a variable or property holds."""
        if _has_members(entity):
            return True, [entity]
        if isinstance(entity, Symbol):
            if entity.kind is SymbolKind.VARIABLE:
                types = self._types(entity.file, None, entity.name)
            elif _is_property(entity):
                types = self._types(entity.file, entity.id, RETURN)
            else:
                types = []
            key = (entity.id, entity.name)
            if types and key not in seen:
                return self._instances(entity.file, entity.id, types, entity.start_line, seen | {key})
        return False, []

    def _has_outside_base(self, owner: Symbol) -> bool:
        return any(
            not self.resolve(base).targets and self._comes_from_outside(base)
            for place in self._lineage(owner)
            for base in self.snapshot.bases(place)
        )

    def _comes_from_outside(self, base: Ref) -> bool:
        """False for a base class that is a parameter or is computed."""
        first = (base.receiver or base.name).partition(".")[0].removesuffix("()")
        return hasattr(builtins, first) or bool(self.snapshot.imports(base.file, first))

    def _attribute_types(self, owner: Symbol, name: str) -> list[str]:
        """Types of `self.name`, wherever the class gives it a value."""
        written = (name, *(f"{me}.{name}" for me in _self_receivers(owner.file.language)))
        return [t for variable in written for t in self._types(owner.file, owner.id, variable)]

    def _holds(self, owner: Symbol, name: str) -> bool:
        return any(self._attribute_types(place, name) for place in self._lineage(owner))

    def _lineage(self, owner: Symbol) -> list[Symbol]:
        """The class and its base classes inside the project, nearest first."""
        if owner.id not in self._lineages:
            found = {owner.id: owner}
            queue = [owner]
            while queue:
                for base in self.snapshot.bases(queue.pop(0)):
                    for target in self.resolve(base).targets:
                        if target.id not in found and target.kind is SymbolKind.CLASS:
                            found[target.id] = target
                            queue.append(target)
            self._lineages[owner.id] = list(found.values())
        return self._lineages[owner.id]

    def _types(
        self, file: File, scope: int | None, variable: str, line: int | None = None
    ) -> list[str]:
        """Of the declarations visible from `line`, the innermost hides the others."""
        known = [b for b in self.snapshot.bindings(file, variable) if b.scope == scope]
        inner = [
            (last - first, -first, binding.types)
            for binding in known
            if binding.visible and line is not None
            for first, last in [binding.visible]
            if first <= line <= last
        ]
        if inner:
            closest = min(inner)[:2]
            return [n for *place, types in inner if tuple(place) == closest for n in types]
        return [name for binding in known if not binding.visible for name in binding.types]

    def _instances(
        self,
        file: File,
        scope: int | None,
        types: list[str],
        line: int | None,
        seen: frozenset[tuple[int, str]],
    ) -> tuple[bool, list[Entity]]:
        """Classes among `types`, and classes that functions among them declare to return."""
        found: list[Entity] = []
        understood = True
        for written in types:
            if written == UNKNOWN:
                understood = False
                continue
            if written.endswith("()"):  # `make()()`: nothing says what the result returns
                understood = False
                continue
            head, _, last = written.rpartition(".")
            if head:
                known, owners = self._owners(file, scope, head, line, seen)
                if owners and last == _CLASS_OF[file.language]:
                    found.extend(owners)
                    continue
                entity = next((e for o in owners if (e := self._attribute(o, last))), None)
                known = known and not owners and _is_class_name(file.language, last)
            elif written in _self_receivers(file.language):
                entity = self._enclosing_class(scope)
                known = entity is not None
            elif written == "super":
                owner = self._enclosing_class(scope)
                found.extend(self._lineage(owner)[1:2] if owner else ())
                continue
            else:
                entity = self._name(file, scope, written, line)
                known = _is_class_name(file.language, written) and not any(
                    self._types(file, place, written, line) for place in self._scopes(scope)
                )
            if isinstance(entity, Symbol) and not _has_members(entity):
                returned = self._types(entity.file, entity.id, RETURN)
                known, owners = (
                    self._instances(
                        entity.file,
                        entity.id,
                        returned,
                        entity.start_line,
                        seen | {(entity.id, RETURN)},
                    )
                    if returned and (entity.id, RETURN) not in seen
                    else (False, [])
                )
                found.extend(owners)
            elif entity:
                found.append(entity)
                known = True
            understood = understood and known
        return bool(found) or understood, found

    # -- names -------------------------------------------------------------

    def _name(
        self, file: File, symbol_id: int | None, name: str, line: int | None
    ) -> Entity | None:
        """A bare name: enclosing functions, then the module, then its imports."""
        for scope in self._scopes(symbol_id):
            if scope is not None and self.symbol(scope).kind is SymbolKind.CLASS:
                continue
            if found := self.snapshot.symbols_in(file, name, scope, line):
                return found[-1]
        return self._through_imports(file, name, set())

    def _scopes(self, symbol_id: int | None) -> Iterator[int | None]:
        while symbol_id is not None:
            yield symbol_id
            symbol_id = self.symbol(symbol_id).parent_id
        yield None

    def _enclosing_class(self, symbol_id: int | None) -> Symbol | None:
        for scope in self._scopes(symbol_id):
            if scope is not None and self.symbol(scope).kind is SymbolKind.CLASS:
                return self.symbol(scope)
        return None

    def _exported(self, file: File, name: str, seen: set[tuple[int, str]]) -> Entity | None:
        if (file.id, name) in seen:
            return None
        seen.add((file.id, name))
        if found := self.snapshot.symbols_in(file, name, None):
            return found[-1]
        return self._through_imports(file, name, seen)

    def _through_imports(
        self, file: File, name: str, seen: set[tuple[int, str]]
    ) -> Entity | None:
        for fact in self.snapshot.imports(file, name):
            if entity := self._imported(file, fact, seen):
                return entity
        for fact in self.snapshot.imports(file, STAR):
            module = self.module(file, fact.module)
            if module and (entity := self._exported(module, name, seen)):
                return entity
        return None

    def _imported(
        self, file: File, fact: ImportFact, seen: set[tuple[int, str]]
    ) -> Entity | None:
        module = self.module(file, fact.module) if fact.module else file
        if fact.name is None:
            return module
        if module and (entity := self._exported(module, fact.name, seen)):
            return entity
        if file.language is Language.PYTHON:  # `from package import module`
            separator = "" if fact.module.endswith(".") else "."
            return self.module(file, f"{fact.module}{separator}{fact.name}")
        return None

    # -- members -----------------------------------------------------------

    def _attribute(self, owner: Entity, name: str) -> Entity | None:
        if isinstance(owner, File):
            if found := self._exported(owner, name, set()):
                return found
            is_package = owner.path.endswith("__init__.py")
            return self.module(owner, f".{name}") if is_package else None
        return self._member(owner, name)

    def _member(self, owner: Symbol, name: str) -> Symbol | None:
        if found := self.snapshot.symbols_in(owner.file, name, owner.id):
            return found[-1]
        return self._inherited(owner, name, {owner.id})

    def _inherited(self, owner: Symbol, name: str, seen: set[int]) -> Symbol | None:
        for base in self.snapshot.bases(owner):
            for target in self.resolve(base).targets:
                if target.id in seen:
                    continue
                seen.add(target.id)
                if found := self.snapshot.symbols_in(target.file, name, target.id):
                    return found[-1]
                if inherited := self._inherited(target, name, seen):
                    return inherited
        return None

    # -- modules -----------------------------------------------------------

    def module(self, importer: File, written: str) -> File | None:
        if importer.language is Language.PYTHON:
            return self._python_module(importer, written)
        return self._script_module(importer, written)

    def _python_module(self, importer: File, written: str) -> File | None:
        name = written.lstrip(".")
        parts = name.split(".") if name else []
        dots = len(written) - len(name)
        if dots:
            base = PurePosixPath(importer.path)
            for _ in range(dots):
                base = base.parent
            return self._first_file(base.joinpath(*parts), ("__init__",))
        return self._by_suffix(importer, parts)

    def _script_module(self, importer: File, written: str) -> File | None:
        if written.startswith("."):
            parts: list[str] = []
            for part in (*PurePosixPath(importer.path).parent.parts, *written.split("/")):
                if part == "..":
                    if not parts:
                        return None
                    parts.pop()
                elif part not in {".", ""}:
                    parts.append(part)
            return self._first_file(PurePosixPath(*parts), ("index",))
        segments = written.split("/")
        size = 2 if written.startswith("@") and segments[0] != "@" else 1
        name, inner = "/".join(segments[:size]), segments[size:]
        packages = [p for p in self.snapshot.packages if p.is_script]
        if own := [package for package in packages if package.name == name]:
            return self._package_file(own[0].folder, inner)
        if ":" in name or any(name in package.dependencies for package in packages):
            return None
        # What is left is a path alias such as "@/lib/api": one segment before a real path.
        return self._by_suffix(importer, segments[1:])

    def _package_file(self, folder: str, inner: list[str]) -> File | None:
        """The source behind `package/inner`. Manifests name build output, which is not here,
        so this takes the shallowest file with that path inside the package."""
        wanted = tuple(inner)
        inside = (
            file
            for file, parts in self._package_files.get(folder, ())
            if parts[len(parts) - len(wanted) :] == wanted
            and (wanted or file.path.rpartition("/")[2].startswith("index."))
        )
        return min(inside, key=lambda f: (f.path.count("/"), len(f.path), f.path), default=None)

    @cached_property
    def _package_files(self) -> dict[str, list[tuple[File, tuple[str, ...]]]]:
        """Script files by package. Packages nest: a file belongs to the innermost one."""
        folders = {package.folder for package in self.snapshot.packages if package.is_script}
        found: dict[str, list[tuple[File, tuple[str, ...]]]] = defaultdict(list)
        for file in self.snapshot.files.values():
            if file.language in {Language.PYTHON, Language.RUST, Language.CPP, Language.GO, Language.JAVA, Language.SMALI, *ASSEMBLY}:
                continue
            folder = file.path.rpartition("/")[0]
            while folder and folder not in folders:
                folder = folder.rpartition("/")[0]
            if folder in folders:
                found[folder].append((file, _module_parts(file)))
        return found

    def _first_file(self, base: PurePosixPath, indexes: tuple[str, ...]) -> File | None:
        files = self.snapshot.files
        # TypeScript sources are imported under the ".js" name they compile to.
        stems = [str(base), *([str(base.with_suffix(""))] if base.suffix in SUFFIXES else [])]
        if str(base) in files:
            return files[str(base)]
        for stem in stems:
            for suffix in SUFFIXES:
                if file := files.get(stem + suffix):
                    return file
        for index in indexes:
            for suffix in SUFFIXES:
                if file := files.get(str(base / (index + suffix))):
                    return file
        return None

    def _by_suffix(self, importer: File, parts: list[str]) -> File | None:
        """The file whose path ends with `parts`; the one closest to the importer wins."""
        if not parts:
            return None
        wanted = tuple(parts[:-1]) + (PurePosixPath(parts[-1]).stem,)
        found = [
            file
            for file in self._by_stem.get(wanted[-1], ())
            if same_family(file, importer) and _module_parts(file)[-len(wanted) :] == wanted
        ]
        return max(found, key=lambda f: (_shared(f, importer), -len(f.path)), default=None)


def _is_property(symbol: Symbol) -> bool:
    """`@property`, `@functools.cached_property` and the like, or `get x()`."""
    if symbol.file.language is Language.PYTHON:
        return any(w.startswith("@") and w.endswith("property") for w in symbol.signature.split())
    return "get" in symbol.signature.partition("(")[0].split()[:-1]


def _has_members(entity: Entity) -> bool:
    return isinstance(entity, File) or entity.kind.has_members


def _self_receivers(language: Language) -> frozenset[str]:
    extractor = PythonExtractor if language is Language.PYTHON else ScriptExtractor
    return extractor.self_receivers


def same_family(a: File, b: File) -> bool:
    return _family(a.language) == _family(b.language)


def _family(language: Language) -> Language:
    """JavaScript and TypeScript use each other's code."""
    if language in {Language.TYPESCRIPT, Language.TSX}:
        return Language.JAVASCRIPT
    if language is Language.INTEL_ASSEMBLY:
        return Language.ASSEMBLY
    return language


def _module_parts(file: File) -> tuple[str, ...]:
    *parts, name = file.path.split("/")
    stem = name.rpartition(".")[0]
    return tuple(parts) if stem in {"__init__", "index"} else (*parts, stem)


def _shared(a: File, b: File) -> int:
    count = 0
    for left, right in zip(a.path.split("/"), b.path.split("/"), strict=False):
        if left != right:
            break
        count += 1
    return count
