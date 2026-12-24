"""Facts extracted from source files, and the typed rows read back from the store."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class Language(StrEnum):
    PYTHON = "python"
    JAVASCRIPT = "javascript"
    TYPESCRIPT = "typescript"
    TSX = "tsx"
    RUST = "rust"
    ASSEMBLY = "assembly"
    INTEL_ASSEMBLY = "intel assembly"
    """The syntax of NASM and MASM."""
    CPP = "c++"
    """C too, and what decompilers write."""
    JAVA = "java"
    GO = "go"
    SMALI = "smali"
    """The bytecode of Android as text."""


class SymbolKind(StrEnum):
    FUNCTION = "function"
    METHOD = "method"
    CLASS = "class"
    TYPE = "type"
    VARIABLE = "variable"
    MODULE = "module"
    """A module written inside a file. Rust only."""
    IMPL = "impl"
    """A block that adds methods to a type which may be in another file. Rust only."""

    @property
    def is_container(self) -> bool:
        """Containers hold members and are shown as an outline, not as a body."""
        return self in {SymbolKind.CLASS, SymbolKind.MODULE, SymbolKind.IMPL}

    @property
    def has_members(self) -> bool:
        return self in {SymbolKind.CLASS, SymbolKind.TYPE}


class RefKind(StrEnum):
    CALL = "call"
    INHERIT = "inherit"
    IMPLEMENT = "implement"
    """From an `impl` block to the type it is for. Not a use."""
    REFERENCE = "reference"
    VALUE = "value"
    """A name where only a value can stand, for languages where types can share its name."""
    ATTRIBUTE = "attribute"
    """Read without a call. That uses a method only if it is a property."""
    TEXT = "text"
    """A string. In a decompiled program, often the only words left."""


class Confidence(StrEnum):
    """RESOLVED followed scopes, imports or declared types. GUESS only matched a name."""

    RESOLVED = "resolved"
    GUESS = "guess"


DEFAULT_EXPORT = "default"
STAR = "*"
UNKNOWN = "?"
"""Type of a variable that also gets a value nobody can name."""
RETURN = "return"
"""Binding name for what a function returns. A keyword, so no variable can have it."""


@dataclass(frozen=True, slots=True)
class SymbolFact:
    kind: SymbolKind
    name: str
    qualname: str
    parent: int | None
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    signature: str
    visible: tuple[int, int] | None = None
    """First and last line of the block that contains it. None: the whole parent."""


@dataclass(frozen=True, slots=True)
class RefFact:
    kind: RefKind
    name: str
    receiver: str | None
    """None: bare name. Empty: an expression whose text says nothing about its type."""
    scope: int | None
    line: int


@dataclass(frozen=True, slots=True)
class ImportFact:
    alias: str
    module: str
    """Module as written in the source. Empty means this very file (default exports)."""
    name: str | None
    """None: the module itself is bound to the alias."""


@dataclass(frozen=True, slots=True)
class BindingFact:
    """`variable` holds an instance of one of `types`, or what they return, inside `scope`."""

    scope: int | None
    variable: str
    types: tuple[str, ...]
    visible: tuple[int, int] | None = None
    """First and last line of the block that contains it. None: the whole scope."""


@dataclass(frozen=True, slots=True)
class Package:
    """A `package.json`, `Cargo.toml` or `go.mod`: the name its folder is imported by, and what it installs."""

    manifest: str
    name: str
    dependencies: frozenset[str]
    main: str = ""
    """Of a crate: the root file of its library, relative to the folder."""

    @property
    def folder(self) -> str:
        return self.manifest.rpartition("/")[0]

    @property
    def is_crate(self) -> bool:
        return self.manifest.endswith(".toml")

    @property
    def is_go(self) -> bool:
        return self.manifest.endswith(".mod")

    @property
    def is_script(self) -> bool:
        return self.manifest.endswith(".json")


@dataclass(slots=True)
class FileFacts:
    symbols: list[SymbolFact] = field(default_factory=list)
    refs: list[RefFact] = field(default_factory=list)
    imports: list[ImportFact] = field(default_factory=list)
    bindings: list[BindingFact] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class File:
    id: int
    path: str
    language: Language


@dataclass(frozen=True, slots=True)
class Symbol:
    id: int
    file: File
    parent_id: int | None
    kind: SymbolKind
    name: str
    qualname: str
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    signature: str
    visible_from: int | None = None
    """First line of the block that contains it. None: the whole parent."""

    @property
    def address(self) -> str:
        """The identifier agents pass back in follow-up queries."""
        return f"{self.file.path}::{self.qualname}"


@dataclass(frozen=True, slots=True)
class Answer:
    targets: tuple[Symbol, ...]
    is_certain: bool


DECLARED = "declared: "
"""Starts the signature of a C or C++ symbol whose body or value is elsewhere."""
INDIRECT = "(pointer)"
"""Name of a call whose target is a value: `(*table[3])(x)`."""
EXTERN = "extern { "
"""Starts the signature of a Rust function that is declared here and defined elsewhere."""


@dataclass(frozen=True, slots=True)
class Ref:
    file: File
    symbol_id: int | None
    kind: RefKind
    name: str
    receiver: str | None
    line: int
