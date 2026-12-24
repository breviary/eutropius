"""Turn one source file into facts. Never looks at any other file."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from functools import cache
from pathlib import PurePosixPath
from typing import ClassVar

import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_typescript
from tree_sitter import Language as Grammar
from tree_sitter import Node, Parser, Query, QueryCursor

from .assembly import extract_assembly
from .cpp import extract_cpp
from .go import extract_go
from .java import extract_java
from .model import (
    DEFAULT_EXPORT,
    RETURN,
    STAR,
    UNKNOWN,
    BindingFact,
    FileFacts,
    ImportFact,
    Language,
    RefFact,
    RefKind,
    SymbolFact,
    SymbolKind,
)
from .rust import extract_rust
from .smali import extract_smali

SUFFIXES: dict[str, Language] = {
    ".py": Language.PYTHON,
    ".pyi": Language.PYTHON,
    ".js": Language.JAVASCRIPT,
    ".jsx": Language.JAVASCRIPT,
    ".mjs": Language.JAVASCRIPT,
    ".cjs": Language.JAVASCRIPT,
    ".ts": Language.TYPESCRIPT,
    ".mts": Language.TYPESCRIPT,
    ".cts": Language.TYPESCRIPT,
    ".tsx": Language.TSX,
    ".rs": Language.RUST,
    ".s": Language.ASSEMBLY,
    ".java": Language.JAVA,
    ".go": Language.GO,
    ".smali": Language.SMALI,
    ".asm": Language.INTEL_ASSEMBLY,
    ".nasm": Language.INTEL_ASSEMBLY,
    **dict.fromkeys(
        (".c", ".h", ".cc", ".cpp", ".cxx", ".c++", ".hh", ".hpp", ".hxx", ".h++", ".inl", ".ipp", ".tpp"),
        Language.CPP,
    ),
}

GRAMMARS: dict[Language, Grammar] = {
    Language.PYTHON: Grammar(tree_sitter_python.language()),
    Language.JAVASCRIPT: Grammar(tree_sitter_javascript.language()),
    Language.TYPESCRIPT: Grammar(tree_sitter_typescript.language_typescript()),
    Language.TSX: Grammar(tree_sitter_typescript.language_tsx()),
}

_IDENTIFIER = re.compile(r"[^\W\d][\w$]*")
_DOTTED = re.compile(r"[^\W\d][\w$]*(\.#?[^\W\d][\w$]*)*")
_CHAIN = re.compile(r"[^\W\d][\w$]*(\(\))?(\.#?[^\W\d][\w$]*(\(\))?)*")
"""A receiver: names, and calls without their arguments, as in `make().parts`."""


def language_of(path: str) -> Language | None:
    return SUFFIXES.get(PurePosixPath(path).suffix.lower())


def extract(source: bytes, language: Language) -> FileFacts:
    if language is Language.RUST:
        return extract_rust(source)
    if language in {Language.ASSEMBLY, Language.INTEL_ASSEMBLY}:
        return extract_assembly(source, is_intel=language is Language.INTEL_ASSEMBLY)
    if language is Language.JAVA:
        return extract_java(source)
    if language is Language.GO:
        return extract_go(source)
    if language is Language.SMALI:
        return extract_smali(source)
    if language is Language.CPP:
        return extract_cpp(source)
    extractor = PythonExtractor if language is Language.PYTHON else ScriptExtractor
    grammar = GRAMMARS[language]
    return extractor(source).run(Parser(grammar).parse(source).root_node, grammar)


@cache
def _query(grammar: Grammar, types: tuple[str, ...]) -> Query:
    """Grammars differ in the node types they know, JavaScript has no interfaces for one."""
    known = [name for name in types if grammar.id_for_node_kind(name, True) is not None]
    return Query(grammar, "[" + " ".join(f"({name})" for name in known) + "] @node")


def text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node and node.text else ""


_COLLECTIONS = (
    "list|dict|set|frozenset|tuple|deque|defaultdict|OrderedDict|Counter"
    "|List|Dict|Set|FrozenSet|Tuple|Deque|DefaultDict|Sequence|MutableSequence|Mapping"
    "|MutableMapping|Iterable|Collection|Array|ReadonlyArray|Map|ReadonlyMap|ReadonlySet|WeakMap"
    "|WeakSet|Record"
)
_CONTENTS = re.compile(rf"\b({_COLLECTIONS})\s*[\[<][^\[\]<>]*[\]>]")
_INLINE_TYPE = re.compile(r"\{[^{}]*\}")
_WRAPPERS = frozenset({
    "non_null_expression", "parenthesized_expression", "as_expression", "await_expression",
})
_FUNCTIONS = frozenset({
    "function_declaration", "generator_function_declaration", "method_definition",
    "arrow_function", "function_expression", "generator_function",
})


class Extractor(ABC):
    self_receivers: ClassVar[frozenset[str]]
    literal_types: ClassVar[dict[str, str]]
    """Node type -> the built-in class it creates."""

    def __init__(self, source: bytes) -> None:
        self.source = source
        self.facts = FileFacts()
        self.scope: int | None = None
        self.literals: set[tuple[int | None, str]] = set()
        self.unknown: set[tuple[int | None, str]] = set()
        self.called: set[str] = set()
        self.hiding: set[tuple[int | None, str]] = set()
        self.returns: dict[int, list[tuple[str, ...]]] = {}

    @property
    @abstractmethod
    def handlers(self) -> dict[str, Callable[[Node], int | None]]:
        """Node type -> handler. A handler returns the scope for the node's children."""

    def run(self, root: Node, grammar: Grammar) -> FileFacts:
        """Visit the nodes that have a handler, parents first.

        The query engine finds them without creating Python objects for all other nodes,
        which are the large majority.
        """
        handlers = self.handlers
        captures = QueryCursor(_query(grammar, tuple(handlers))).captures(root)
        nodes = sorted(
            (node for group in captures.values() for node in group),
            key=lambda node: (node.start_byte, -node.end_byte, -node.descendant_count),
        )
        enclosing: list[tuple[int, int | None]] = [(root.end_byte, None)]
        for node in nodes:
            while len(enclosing) > 1 and enclosing[-1][0] <= node.start_byte:
                enclosing.pop()
            self.scope = enclosing[-1][1]
            scope = handlers[node.type](node)
            if scope != self.scope:
                enclosing.append((node.end_byte, scope))
        self.finish()
        return self.facts

    def finish(self) -> None:
        """What only the whole file can tell."""
        self.facts.refs = [ref for ref in self.facts.refs if not self.is_local(ref)]
        attributes = {place for place in self.unknown if "." in place[1]}
        # Without this, a name with an unknown value would pass for an outer one that is known.
        told = self.called | {b.variable for b in self.facts.bindings}
        told |= {symbol.name for symbol in self.facts.symbols}
        told -= self.self_receivers
        called = {place for place in self.unknown if place[1] in told}
        for scope, variable in sorted(
            attributes | called | (self.unknown & self.literals),
            key=lambda place: (place[0] or 0, place[1]),
        ):
            self.add_binding(scope, variable, (UNKNOWN,))
        declared = {b.scope for b in self.facts.bindings if b.variable == RETURN}
        for function, returned in self.returns.items():
            if function not in declared and all(returned):
                types = tuple(dict.fromkeys(name for types in returned for name in types))
                self.add_binding(function, RETURN, types)

    def is_local(self, ref: RefFact) -> bool:
        """A parameter or variable that hides whatever else has its name."""
        scope = ref.scope if ref.receiver is None and ref.kind is not RefKind.INHERIT else None
        while scope is not None:
            place = (scope, ref.name)
            holds = not self.facts.symbols[scope].kind.has_members
            if holds and place in self.hiding:
                return True
            scope = self.facts.symbols[scope].parent
        return False

    def owns_scope(self, node: Node) -> bool:
        """False inside a callback, which has no symbol and hides names only for itself."""
        return True

    def hide(self, node: Node, variable: str) -> None:
        if self.scope is not None and self.owns_scope(node):
            self.hiding.add((self.scope, variable))

    def values(self, node: Node) -> int | None:
        """Functions and classes that are stored or handed on without a call."""
        for child in node.named_children:
            if child.type in {"identifier", "shorthand_property_identifier"}:
                self.facts.refs.append(
                    RefFact(
                        RefKind.REFERENCE, text(child), None, self.scope, child.start_point[0] + 1
                    )
                )
        return self.scope

    def unpacked(self, target: Node | None) -> None:
        """Every name in a pattern gets a value whose type nobody writes down."""
        for name in _DOTTED.finditer(text(target)):
            if target:
                self.hide(target, name.group())
            self.unknown.add((self.binding_scope(name.group()), name.group()))

    def returned(self, function: int | None, value: Node | None) -> None:
        """Remember what `function` returns. An unknown value spoils the inference."""
        if function is None or value is None or value.type in {"none", "null", "undefined"}:
            return
        symbol = self.facts.symbols[function]
        wrapped = [w for w in symbol.signature.split() if w.startswith("@")]
        if symbol.kind.has_members or any(not w.endswith(("property", "method")) for w in wrapped):
            return
        types = self.value_types(value)
        self.called.update(name.partition("()")[0].partition(".")[0] for name in types)
        self.returns.setdefault(function, []).append(types)

    def value_types(self, value: Node) -> tuple[str, ...]:
        if value.type in {"await", "await_expression"} and value.named_children:
            value = value.named_children[0]
        if literal := self.literal_types.get(value.type):
            return (literal,)
        if value.type in {"identifier", "this"}:
            name = text(value)
            return (name,) if name in self.self_receivers else self.types_of(name)
        return self.produced_types(value)

    # -- recording ---------------------------------------------------------

    def add_symbol(self, kind: SymbolKind, name: str, node: Node, body: Node | None) -> int:
        """`node` is the full span (decorators and `export` included)."""
        parent = self.facts.symbols[self.scope] if self.scope is not None else None
        if kind is SymbolKind.FUNCTION and parent and parent.kind.has_members:
            kind = SymbolKind.METHOD
        head_end = body.start_byte if body else node.end_byte
        head = self.source[node.start_byte : head_end].decode("utf-8", "replace")
        self.facts.symbols.append(
            SymbolFact(
                kind=kind,
                name=name,
                qualname=f"{parent.qualname}.{name}" if parent else name,
                parent=self.scope,
                start_line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
                start_byte=node.start_byte,
                end_byte=node.end_byte,
                signature=" ".join(head.split()).rstrip("{: "),
                visible=self.block_of(node),
            )
        )
        return len(self.facts.symbols) - 1

    def block_of(self, node: Node) -> tuple[int, int] | None:
        """Lines of the block that limits where a name is visible, if the language has blocks."""
        return None

    def add_ref(self, kind: RefKind, target: Node | None, scope: int | None = None) -> None:
        split = self.split_target(target)
        if split:
            receiver, name = split
            if receiver and "()" in receiver:
                self.called.add(receiver.partition("()")[0].partition(".")[0])
            # A chained call starts lines above the name that is called.
            line = target.end_point[0] + 1 if target else 0
            self.facts.refs.append(
                RefFact(kind, name, receiver, self.scope if scope is None else scope, line)
            )

    def add_binding(
        self,
        scope: int | None,
        variable: str,
        types: tuple[str, ...],
        declared: Node | None = None,
    ) -> None:
        """`declared` is the declaration, which limits where the variable is visible."""
        if variable and types:
            visible = self.block_of(declared) if declared else None
            self.facts.bindings.append(BindingFact(scope, variable, types, visible))

    def bind_value(
        self, variable: str, value: Node | None, declared: Node | None = None
    ) -> None:
        """Record `x = Foo()`, `x = make()` and `self.x = param`, which reveal a type."""
        if value is None:
            return
        types = self.value_types(value)
        self.called.update(name.partition("()")[0].partition(".")[0] for name in types)
        place = (self.binding_scope(variable), variable)
        if not types:
            self.unknown.add(place)
        elif value.type in self.literal_types:
            self.literals.add(place)
        if value.type == "identifier":
            self.add_ref(RefKind.REFERENCE, value)
        if declared:
            self.hide(declared, variable)
        self.add_binding(*place, types, declared)

    def binding_scope(self, variable: str) -> int | None:
        """`self.x` belongs to the class; anything else to the current scope."""
        if variable.split(".")[0] in self.self_receivers:
            return self.enclosing_class()
        return self.scope

    def enclosing_class(self) -> int | None:
        scope = self.scope
        while scope is not None and self.facts.symbols[scope].kind is not SymbolKind.CLASS:
            scope = self.facts.symbols[scope].parent
        return scope

    def types_of(self, variable: str) -> tuple[str, ...]:
        return next(
            (
                binding.types
                for binding in reversed(self.facts.bindings)
                if binding.scope == self.scope and binding.variable == variable
            ),
            (),
        )

    def attribute(self, node: Node) -> int | None:
        """`a.b` that is neither called nor assigned to. Those are recorded as such."""
        parent = node.parent
        recorded = parent and any(
            parent.child_by_field_name(field) == node
            for field in ("function", "constructor", "left")
        )
        if not recorded and not (parent and parent.type == "decorator"):
            self.add_ref(RefKind.ATTRIBUTE, node)
        return self.scope

    def arguments(self, node: Node) -> int | None:
        """Functions handed over as values (callbacks, dependencies) are uses too."""
        for child in node.named_children:
            if child.type == "keyword_argument":
                child = child.child_by_field_name("value") or child
            if child.type == "identifier":
                self.add_ref(RefKind.REFERENCE, child)
        return self.scope

    # -- language specific -------------------------------------------------

    @abstractmethod
    def split_target(self, node: Node | None) -> tuple[str | None, str] | None:
        """`a.b.c` -> ("a.b", "c"); `f` -> (None, "f")."""

    @abstractmethod
    def produced_types(self, value: Node) -> tuple[str, ...]:
        """The class or function that is called, dotted as written. Resolving tells which."""

    @staticmethod
    @abstractmethod
    def receiver_text(node: Node | None) -> str:
        """The names and calls a member is taken from. Empty: something else."""


def type_names(annotation: Node | None) -> tuple[str, ...]:
    """Every type named, except what a collection contains: a `list[Item]` is not an `Item`."""
    written = _INLINE_TYPE.sub("Record", text(annotation))
    while (shorter := _CONTENTS.sub(r"\1", written)) != written:
        written = shorter
    return tuple(dict.fromkeys(m.group() for m in _DOTTED.finditer(written)))


class PythonExtractor(Extractor):
    self_receivers = frozenset({"self", "cls"})
    literal_types: ClassVar[dict[str, str]] = {
        "string": "str",
        "concatenated_string": "str",
        "list": "list",
        "list_comprehension": "list",
        "dictionary": "dict",
        "dictionary_comprehension": "dict",
        "set": "set",
        "set_comprehension": "set",
        "tuple": "tuple",
        "integer": "int",
        "float": "float",
        "true": "bool",
        "false": "bool",
    }

    @property
    def handlers(self) -> dict[str, Callable[[Node], int | None]]:
        return {
            "function_definition": self.function,
            "class_definition": self.class_,
            "call": self.call,
            "attribute": self.attribute,
            "argument_list": self.arguments,
            "decorator": self.decorator,
            "import_statement": self.import_,
            "import_from_statement": self.import_from,
            "assignment": self.assignment,
            "as_pattern": self.with_alias,
            "typed_parameter": self.parameter,
            "typed_default_parameter": self.parameter,
            "parameters": self.untyped,
            "for_statement": self.loop,
            **dict.fromkeys(
                ("list", "tuple", "set", "pair", "conditional_expression", "boolean_operator"),
                self.values,
            ),
            "return_statement": self.return_,
        }

    @staticmethod
    def span(node: Node) -> Node:
        parent = node.parent
        return parent if parent and parent.type == "decorated_definition" else node

    def function(self, node: Node) -> int:
        name = text(node.child_by_field_name("name"))
        symbol = self.add_symbol(
            SymbolKind.FUNCTION, name, self.span(node), node.child_by_field_name("body")
        )
        self.add_binding(symbol, RETURN, type_names(node.child_by_field_name("return_type")))
        return symbol

    def return_(self, node: Node) -> int | None:
        self.returned(self.scope, node.named_children[0] if node.named_children else None)
        return self.values(node)

    def untyped(self, node: Node) -> int | None:
        for child in node.named_children:
            if child.type == "default_parameter":
                child = child.child_by_field_name("name") or child
            self.unknown.add((self.scope, text(child)))
            self.hide(child, text(child))
        return self.scope

    def loop(self, node: Node) -> int | None:
        self.unpacked(node.child_by_field_name("left"))
        return self.scope

    def with_alias(self, node: Node) -> int | None:
        """`with open_it() as x`"""
        alias = node.child_by_field_name("alias")
        if alias and node.named_children:
            self.bind_value(self.receiver_text(alias), node.named_children[0])
        return self.scope

    def class_(self, node: Node) -> int:
        name = text(node.child_by_field_name("name"))
        symbol = self.add_symbol(
            SymbolKind.CLASS, name, self.span(node), node.child_by_field_name("body")
        )
        bases = node.child_by_field_name("superclasses")
        for base in bases.named_children if bases else ():
            self.add_ref(RefKind.INHERIT, base, symbol)
        return symbol

    def call(self, node: Node) -> int | None:
        self.add_ref(RefKind.CALL, node.child_by_field_name("function"))
        return self.scope

    def decorator(self, node: Node) -> int | None:
        for child in node.named_children:
            if child.type != "call":
                self.add_ref(RefKind.REFERENCE, child)
        return self.scope

    def import_(self, node: Node) -> int | None:
        for child in node.children_by_field_name("name"):
            if child.type == "aliased_import":
                module = text(child.child_by_field_name("name"))
                alias = text(child.child_by_field_name("alias"))
                self.facts.imports.append(ImportFact(alias, module, None))
            else:
                module = text(child)
                self.facts.imports.append(ImportFact(module, module, None))
                package = module.partition(".")[0]
                if package != module:  # `import a.b` makes `a` usable as well
                    self.facts.imports.append(ImportFact(package, package, None))
        return self.scope

    def import_from(self, node: Node) -> int | None:
        module = text(node.child_by_field_name("module_name"))
        if any(child.type == "wildcard_import" for child in node.named_children):
            self.facts.imports.append(ImportFact(STAR, module, STAR))
        for child in node.children_by_field_name("name"):
            aliased = child.type == "aliased_import"
            name = text(child.child_by_field_name("name") if aliased else child)
            alias = text(child.child_by_field_name("alias")) if aliased else name
            self.facts.imports.append(ImportFact(alias, module, name))
        return self.scope

    def assignment(self, node: Node) -> int | None:
        left = node.child_by_field_name("left")
        variable = self.receiver_text(left)
        if not variable or left is None:
            if left and left.type in {"pattern_list", "tuple_pattern", "list_pattern"}:
                self.unpacked(left)
            return self.scope
        statement = node.parent
        if self.scope is None and left.type == "identifier" and statement and statement.parent:
            if statement.parent.type == "module":
                self.add_symbol(SymbolKind.VARIABLE, variable, node, None)
        annotation = node.child_by_field_name("type")
        in_class = (
            self.scope is not None and self.facts.symbols[self.scope].kind is SymbolKind.CLASS
        )
        if annotation:
            member = f"self.{variable}" if in_class else variable
            self.add_binding(self.binding_scope(member), member, type_names(annotation))
        else:
            self.bind_value(variable, node.child_by_field_name("right"))
        self.hide(node, variable)
        return self.scope

    def parameter(self, node: Node) -> int | None:
        name = node.child_by_field_name("name") or node.named_children[0]
        self.hide(node, text(name))
        self.add_binding(self.scope, text(name), type_names(node.child_by_field_name("type")))
        return self.scope

    def split_target(self, node: Node | None) -> tuple[str | None, str] | None:
        if node is None:
            return None
        if node.type == "identifier":
            return None, text(node)
        if node.type == "attribute":
            owner = node.child_by_field_name("object")
            receiver = "super" if text(owner).startswith("super(") else self.receiver_text(owner)
            return receiver, text(node.child_by_field_name("attribute"))
        if node.type == "subscript":  # Generic[T]
            return self.split_target(node.child_by_field_name("value"))
        return None

    @staticmethod
    def receiver_text(node: Node | None) -> str:
        parts: list[str] = []
        while node:
            if node.type == "attribute":
                parts.append("." + text(node.child_by_field_name("attribute")))
                node = node.child_by_field_name("object")
            elif node.type == "call":
                called = node.child_by_field_name("function")
                arguments = node.child_by_field_name("arguments")
                if text(called) == "type" and arguments and len(arguments.named_children) == 1:
                    parts.append(".__class__")
                    node = arguments.named_children[0]
                else:
                    parts.append("()")
                    node = called
            elif node.type in {"parenthesized_expression", "await"} and node.named_children:
                node = node.named_children[0]
            else:
                literal = PythonExtractor.literal_types.get(node.type)
                parts.append(f"{literal}()" if literal else text(node))
                break
        value = "".join(reversed(parts))
        return value if _CHAIN.fullmatch(value) else ""

    def produced_types(self, value: Node) -> tuple[str, ...]:
        if value.type != "call":
            return ()
        called = self.receiver_text(value.child_by_field_name("function"))
        return (called,) if called else ()


class ScriptExtractor(Extractor):
    """JavaScript and TypeScript, with or without JSX."""

    self_receivers = frozenset({"this"})
    literal_types: ClassVar[dict[str, str]] = {
        "string": "String",
        "template_string": "String",
        "array": "Array",
        "number": "Number",
        "regex": "RegExp",
        "true": "Boolean",
        "false": "Boolean",
    }
    function_values: ClassVar[frozenset[str]] = frozenset(
        {"arrow_function", "function_expression", "generator_function"}
    )

    @property
    def handlers(self) -> dict[str, Callable[[Node], int | None]]:
        return {
            "function_declaration": self.function,
            "generator_function_declaration": self.function,
            "method_definition": self.function,
            "class_declaration": self.class_,
            "abstract_class_declaration": self.class_,
            "class": self.class_,
            "abstract_method_signature": self.function,
            "method_signature": self.signature_method,
            "property_signature": self.signature_member,
            "interface_declaration": self.type_,
            "type_alias_declaration": self.type_,
            "enum_declaration": self.type_,
            "variable_declarator": self.variable,
            "public_field_definition": self.field,
            "field_definition": self.field,
            "assignment_expression": self.assignment,
            "required_parameter": self.parameter,
            "optional_parameter": self.parameter,
            "call_expression": self.call,
            "member_expression": self.attribute,
            "new_expression": self.new,
            "arguments": self.arguments,
            "jsx_opening_element": self.element,
            "jsx_self_closing_element": self.element,
            "import_statement": self.import_,
            "export_statement": self.export,
            "return_statement": self.return_,
            "formal_parameters": self.parameters,
            "arrow_function": self.single_parameter,
            "for_in_statement": self.loop,
            **dict.fromkeys(
                ("array", "pair", "object", "ternary_expression", "binary_expression",
                 "jsx_expression"),
                self.values,
            ),
        }

    @staticmethod
    def span(node: Node) -> Node:
        parent = node.parent
        return parent if parent and parent.type == "export_statement" else node

    def function(self, node: Node) -> int | None:
        name = text(node.child_by_field_name("name"))
        if not name:
            return self.scope
        symbol = self.add_symbol(
            SymbolKind.FUNCTION, name, self.span(node), node.child_by_field_name("body")
        )
        self.add_binding(symbol, RETURN, type_names(node.child_by_field_name("return_type")))
        return symbol

    def class_(self, node: Node) -> int | None:
        name = text(node.child_by_field_name("name"))
        if not name:
            return self.scope
        symbol = self.add_symbol(
            SymbolKind.CLASS, name, self.span(node), node.child_by_field_name("body")
        )
        for heritage in (c for c in node.named_children if c.type == "class_heritage"):
            for base in self.heritage(heritage):
                self.add_ref(RefKind.INHERIT, base, symbol)
        return symbol

    @staticmethod
    def heritage(node: Node) -> Iterator[Node]:
        for child in node.named_children:
            if child.type in {"extends_clause", "implements_clause"}:
                yield from child.named_children
            else:
                yield child

    def type_(self, node: Node) -> int | None:
        name = text(node.child_by_field_name("name"))
        body = node.child_by_field_name("body") or node.child_by_field_name("value")
        symbol = self.add_symbol(SymbolKind.TYPE, name, self.span(node), body)
        for clause in (c for c in node.named_children if c.type == "extends_type_clause"):
            for base in clause.named_children:
                self.add_ref(RefKind.INHERIT, base, symbol)
        return symbol

    @staticmethod
    def in_named_type(node: Node) -> bool:
        """Whether a member belongs to `type X` or `interface X` itself, not to an object type
        written inside it or anywhere else, which has no name to find it by."""
        owner = node.parent.parent if node.parent else None
        while owner and owner.type in {
            "union_type", "intersection_type", "parenthesized_type", "readonly_type"
        }:
            owner = owner.parent
        return bool(owner) and owner.type in {"type_alias_declaration", "interface_declaration"}

    def signature_method(self, node: Node) -> int | None:
        """`run(): void` in a type, or an overload in a class."""
        in_class = node.parent is not None and node.parent.type == "class_body"
        return self.function(node) if in_class or self.in_named_type(node) else self.scope

    def signature_member(self, node: Node) -> int | None:
        """`run: () => void` in a type is called like a method, other members are data."""
        if not self.in_named_type(node):
            return self.scope
        name = text(node.child_by_field_name("name"))
        annotation = node.child_by_field_name("type")
        if annotation and annotation.named_children:
            if annotation.named_children[0].type == "function_type":
                return self.add_symbol(SymbolKind.FUNCTION, name, node, None)
            self.add_binding(self.scope, f"this.{name}", type_names(annotation))
        return self.scope

    def block_of(self, node: Node) -> tuple[int, int] | None:
        """Callbacks have no symbol of their own, so their `const` must not leak out."""
        owner = self.facts.symbols[self.scope] if self.scope is not None else None
        block = node.parent
        limits = {"statement_block", "program", *self.function_values}
        while block and block.type not in limits:
            block = block.parent
        if block is None or block.type == "program":
            return None
        if owner and block.start_byte <= owner.start_byte:
            return None
        return block.start_point[0] + 1, block.end_point[0] + 1

    def variable(self, node: Node) -> int | None:
        name = node.child_by_field_name("name")
        value = node.child_by_field_name("value")
        required = self.required_module(value)
        if required:
            self.require(name, required)
            return self.scope
        if name is None or name.type != "identifier":
            return self.scope
        variable = text(name)
        function = self.function_in(value)
        declaration = node.parent or node
        if function:
            symbol = self.add_symbol(
                SymbolKind.FUNCTION,
                variable,
                self.span(declaration),
                function.child_by_field_name("body"),
            )
            returned = function.child_by_field_name("return_type")
            self.add_binding(symbol, RETURN, type_names(returned))
            return symbol
        outer = self.span(declaration).parent
        if self.scope is None and outer and outer.type == "program":
            body = value if value and value.type in {"object", "array"} else None
            self.add_symbol(SymbolKind.VARIABLE, variable, self.span(declaration), body)
        annotation = node.child_by_field_name("type")
        if annotation:
            self.add_binding(self.scope, variable, type_names(annotation), node)
        elif not (value and value.type in self.literal_types) or self.is_constant(declaration):
            self.bind_value(variable, value, node)
        return self.scope

    def parameters(self, node: Node) -> int | None:
        for child in node.named_children:
            if child.type in {"required_parameter", "optional_parameter"}:
                if child.child_by_field_name("type"):
                    continue
                child = child.child_by_field_name("pattern") or child
            self.unpacked(child)
        return self.scope

    def single_parameter(self, node: Node) -> int | None:
        self.unpacked(node.child_by_field_name("parameter"))
        return self.scope

    def loop(self, node: Node) -> int | None:
        self.unpacked(node.child_by_field_name("left"))
        return self.scope

    @staticmethod
    def is_constant(declaration: Node) -> bool:
        return bool(declaration.children) and declaration.children[0].type == "const"

    def return_(self, node: Node) -> int | None:
        if self.owns_scope(node):
            self.returned(self.scope, node.named_children[0] if node.named_children else None)
        return self.values(node)

    def owns_scope(self, node: Node) -> bool:
        around = node.parent
        while around and around.type not in _FUNCTIONS:
            around = around.parent
        if around and self.scope is not None:
            symbol = self.facts.symbols[self.scope]
            name = text(around.child_by_field_name("name"))
            holder = around.parent
            if holder and holder.type in {"variable_declarator", "public_field_definition"}:
                name = text(holder.child_by_field_name("name"))
            return name == symbol.name
        return False

    def function_in(self, value: Node | None) -> Node | None:
        """The function itself, or the one wrapped by a call such as `memo(() => ...)`."""
        if value is None:
            return None
        if value.type in self.function_values:
            return value
        if value.type == "call_expression":
            arguments = value.child_by_field_name("arguments")
            first = arguments.named_children[0] if arguments and arguments.named_children else None
            return first if first and first.type in self.function_values else None
        return None

    def field(self, node: Node) -> int | None:
        name = text(node.child_by_field_name("name") or node.child_by_field_name("property"))
        value = node.child_by_field_name("value")
        if value and value.type in self.function_values:
            return self.add_symbol(
                SymbolKind.FUNCTION, name, node, value.child_by_field_name("body")
            )
        annotation = node.child_by_field_name("type")
        if annotation:
            self.add_binding(self.scope, f"this.{name}", type_names(annotation))
        else:
            self.bind_value(f"this.{name}", value)
        return self.scope

    def assignment(self, node: Node) -> int | None:
        variable = self.receiver_text(node.child_by_field_name("left"))
        if variable:
            self.bind_value(variable, node.child_by_field_name("right"))
        return self.scope

    def parameter(self, node: Node) -> int | None:
        name = text(node.child_by_field_name("pattern"))
        types = type_names(node.child_by_field_name("type"))
        self.hide(node, name)
        self.add_binding(self.scope, name, types, node)
        if any(child.type == "accessibility_modifier" for child in node.named_children):
            self.add_binding(self.enclosing_class(), f"this.{name}", types)
        return self.scope

    def call(self, node: Node) -> int | None:
        self.add_ref(RefKind.CALL, node.child_by_field_name("function"))
        return self.scope

    def new(self, node: Node) -> int | None:
        self.add_ref(RefKind.CALL, node.child_by_field_name("constructor"))
        return self.scope

    def element(self, node: Node) -> int | None:
        name = node.child_by_field_name("name")
        if text(name)[:1].isupper():  # lower case is an HTML tag by JSX definition
            self.add_ref(RefKind.CALL, name)
        return self.scope

    def import_(self, node: Node) -> int | None:
        module = self.string(node.child_by_field_name("source"))
        for clause in (c for c in node.named_children if c.type == "import_clause"):
            for child in clause.named_children:
                if child.type == "identifier":
                    self.facts.imports.append(ImportFact(text(child), module, DEFAULT_EXPORT))
                elif child.type == "namespace_import":
                    alias = text(child.named_children[0])
                    self.facts.imports.append(ImportFact(alias, module, None))
                else:
                    self.specifiers(child, module)
        return self.scope

    def export(self, node: Node) -> int | None:
        source = node.child_by_field_name("source")
        module = self.string(source)
        clauses = [child for child in node.named_children if child.type == "export_clause"]
        for clause in clauses:
            self.specifiers(clause, module)
        if source and not clauses:
            self.facts.imports.append(ImportFact(STAR, module, STAR))
        if any(child.type == "default" for child in node.children):
            declared = node.child_by_field_name("declaration")
            value = node.child_by_field_name("value")
            name = text(declared.child_by_field_name("name")) if declared else text(value)
            if _IDENTIFIER.fullmatch(name):
                self.facts.imports.append(ImportFact(DEFAULT_EXPORT, "", name))
        return self.scope

    def specifiers(self, clause: Node, module: str) -> None:
        for item in clause.named_children:
            name = text(item.child_by_field_name("name"))
            alias = text(item.child_by_field_name("alias")) or name
            if name and (module or alias != name):
                self.facts.imports.append(ImportFact(alias, module, name))

    def required_module(self, value: Node | None) -> str:
        """`require("./x")` and `await import("./x")`"""
        if value and value.type == "await_expression" and value.named_children:
            value = value.named_children[0]
        if value is None or value.type != "call_expression":
            return ""
        if text(value.child_by_field_name("function")) not in {"require", "import"}:
            return ""
        arguments = value.child_by_field_name("arguments")
        return self.string(arguments.named_children[0]) if arguments and arguments.named_children else ""

    def require(self, pattern: Node | None, module: str) -> None:
        if pattern is None:
            return
        if pattern.type == "identifier":
            self.facts.imports.append(ImportFact(text(pattern), module, None))
        for item in pattern.named_children:
            if item.type == "shorthand_property_identifier_pattern":
                self.facts.imports.append(ImportFact(text(item), module, text(item)))
            elif item.type == "pair_pattern":
                key = text(item.child_by_field_name("key"))
                alias = text(item.child_by_field_name("value"))
                self.facts.imports.append(ImportFact(alias, module, key))

    @staticmethod
    def string(node: Node | None) -> str:
        return text(node).strip("'\"`")

    @staticmethod
    def receiver_text(node: Node | None) -> str:
        """`a!.b`, `a?.b` and `(a as T).b` all mean `a.b` here."""
        parts: list[str] = []
        while node:
            if node.type in _WRAPPERS:
                node = node.named_children[0] if node.named_children else None
            elif node.type == "member_expression":
                parts.append("." + text(node.child_by_field_name("property")))
                node = node.child_by_field_name("object")
            elif node.type in {"call_expression", "new_expression"}:
                parts.append("()")
                is_new = node.type == "new_expression"
                node = node.child_by_field_name("constructor" if is_new else "function")
            else:
                literal = ScriptExtractor.literal_types.get(node.type)
                parts.append(f"{literal}()" if literal else text(node))
                break
        value = "".join(reversed(parts))
        return value if _CHAIN.fullmatch(value) else ""

    def split_target(self, node: Node | None) -> tuple[str | None, str] | None:
        if node is None:
            return None
        if node.type in {"identifier", "type_identifier"}:
            return None, text(node)
        if node.type == "super":
            return "super", "constructor"
        if node.type == "member_expression":
            owner = node.child_by_field_name("object")
            return self.receiver_text(owner), text(node.child_by_field_name("property"))
        if node.type == "generic_type":
            return self.split_target(node.child_by_field_name("name"))
        return None

    def produced_types(self, value: Node) -> tuple[str, ...]:
        if value.type not in {"new_expression", "call_expression"}:
            return ()
        field = "constructor" if value.type == "new_expression" else "function"
        called = self.receiver_text(value.child_by_field_name(field))
        return (called,) if called else ()
