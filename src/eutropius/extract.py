"""Turn one source file into facts. Never looks at any other file."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from pathlib import PurePosixPath
from typing import ClassVar

import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_typescript
from tree_sitter import Language as Grammar
from tree_sitter import Node, Parser

from .model import (
    DEFAULT_EXPORT,
    STAR,
    BindingFact,
    FileFacts,
    ImportFact,
    Language,
    RefFact,
    RefKind,
    SymbolFact,
    SymbolKind,
)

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
}

GRAMMARS: dict[Language, Grammar] = {
    Language.PYTHON: Grammar(tree_sitter_python.language()),
    Language.JAVASCRIPT: Grammar(tree_sitter_javascript.language()),
    Language.TYPESCRIPT: Grammar(tree_sitter_typescript.language_typescript()),
    Language.TSX: Grammar(tree_sitter_typescript.language_tsx()),
}

_IDENTIFIER = re.compile(r"[^\W\d][\w$]*")
_DOTTED = re.compile(r"[^\W\d][\w$]*(\.[^\W\d][\w$]*)*")


def language_of(path: str) -> Language | None:
    return SUFFIXES.get(PurePosixPath(path).suffix.lower())


def extract(source: bytes, language: Language) -> FileFacts:
    extractor = PythonExtractor if language is Language.PYTHON else ScriptExtractor
    return extractor(source).run(Parser(GRAMMARS[language]).parse(source).root_node)


def text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node and node.text else ""


class Extractor(ABC):
    """Pre-order walk with an explicit stack, so bundled files cannot hit the recursion limit."""

    self_receivers: ClassVar[frozenset[str]]

    def __init__(self, source: bytes) -> None:
        self.source = source
        self.facts = FileFacts()
        self.scope: int | None = None

    @property
    @abstractmethod
    def handlers(self) -> dict[str, Callable[[Node], int | None]]:
        """Node type -> handler. A handler returns the scope for the node's children."""

    def run(self, root: Node) -> FileFacts:
        handlers = self.handlers
        stack: list[tuple[Node, int | None]] = [(root, None)]
        while stack:
            node, self.scope = stack.pop()
            handler = handlers.get(node.type)
            scope = handler(node) if handler else self.scope
            stack.extend((child, scope) for child in reversed(node.named_children))
        return self.facts

    # -- recording ---------------------------------------------------------

    def add_symbol(self, kind: SymbolKind, name: str, node: Node, body: Node | None) -> int:
        """`node` is the full span (decorators and `export` included)."""
        parent = self.facts.symbols[self.scope] if self.scope is not None else None
        if kind is SymbolKind.FUNCTION and parent and parent.kind is SymbolKind.CLASS:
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
            )
        )
        return len(self.facts.symbols) - 1

    def add_ref(self, kind: RefKind, target: Node | None, scope: int | None = None) -> None:
        split = self.split_target(target)
        if split:
            receiver, name = split
            line = target.start_point[0] + 1 if target else 0
            self.facts.refs.append(
                RefFact(kind, name, receiver, self.scope if scope is None else scope, line)
            )

    def add_binding(self, scope: int | None, variable: str, types: tuple[str, ...]) -> None:
        if variable and types:
            self.facts.bindings.append(BindingFact(scope, variable, types))

    def bind_value(self, variable: str, value: Node | None) -> None:
        """Record `x = Foo()` and `self.x = param`, the two untyped forms that reveal a type."""
        if value is None:
            return
        types = self.constructed_types(value)
        if not types and value.type == "identifier":
            types = self.types_of(text(value))
        self.add_binding(self.binding_scope(variable), variable, types)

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
    def constructed_types(self, value: Node) -> tuple[str, ...]: ...

    @staticmethod
    def receiver_text(node: Node | None) -> str:
        value = text(node)
        return value if _DOTTED.fullmatch(value) else ""


def type_names(annotation: Node | None) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_IDENTIFIER.findall(text(annotation))))


class PythonExtractor(Extractor):
    self_receivers = frozenset({"self", "cls"})

    @property
    def handlers(self) -> dict[str, Callable[[Node], int | None]]:
        return {
            "function_definition": self.function,
            "class_definition": self.class_,
            "call": self.call,
            "argument_list": self.arguments,
            "decorator": self.decorator,
            "import_statement": self.import_,
            "import_from_statement": self.import_from,
            "assignment": self.assignment,
            "typed_parameter": self.parameter,
            "typed_default_parameter": self.parameter,
        }

    @staticmethod
    def span(node: Node) -> Node:
        parent = node.parent
        return parent if parent and parent.type == "decorated_definition" else node

    def function(self, node: Node) -> int:
        name = text(node.child_by_field_name("name"))
        return self.add_symbol(
            SymbolKind.FUNCTION, name, self.span(node), node.child_by_field_name("body")
        )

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
                self.facts.imports.append(ImportFact(text(child), text(child), None))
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
        return self.scope

    def parameter(self, node: Node) -> int | None:
        name = node.child_by_field_name("name") or node.named_children[0]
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

    def constructed_types(self, value: Node) -> tuple[str, ...]:
        if value.type != "call":
            return ()
        split = self.split_target(value.child_by_field_name("function"))
        return (split[1],) if split else ()


class ScriptExtractor(Extractor):
    """JavaScript and TypeScript, with or without JSX."""

    self_receivers = frozenset({"this"})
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
            "new_expression": self.new,
            "arguments": self.arguments,
            "jsx_opening_element": self.element,
            "jsx_self_closing_element": self.element,
            "import_statement": self.import_,
            "export_statement": self.export,
        }

    @staticmethod
    def span(node: Node) -> Node:
        parent = node.parent
        return parent if parent and parent.type == "export_statement" else node

    def function(self, node: Node) -> int | None:
        name = text(node.child_by_field_name("name"))
        if not name:
            return self.scope
        return self.add_symbol(
            SymbolKind.FUNCTION, name, self.span(node), node.child_by_field_name("body")
        )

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
        self.add_symbol(SymbolKind.TYPE, name, self.span(node), body)
        return self.scope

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
            return self.add_symbol(
                SymbolKind.FUNCTION,
                variable,
                self.span(declaration),
                function.child_by_field_name("body"),
            )
        outer = self.span(declaration).parent
        if self.scope is None and outer and outer.type == "program":
            body = value if value and value.type in {"object", "array"} else None
            self.add_symbol(SymbolKind.VARIABLE, variable, self.span(declaration), body)
        annotation = node.child_by_field_name("type")
        if annotation:
            self.add_binding(self.scope, variable, type_names(annotation))
        else:
            self.bind_value(variable, value)
        return self.scope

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
        self.add_binding(self.scope, name, types)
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
        if value is None or value.type != "call_expression":
            return ""
        if text(value.child_by_field_name("function")) != "require":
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

    def constructed_types(self, value: Node) -> tuple[str, ...]:
        if value.type != "new_expression":
            return ()
        split = self.split_target(value.child_by_field_name("constructor"))
        return (split[1],) if split else ()
