"""Facts of one Rust file.

Rust writes most types down, and local variables have exact scopes. So this extractor walks the
whole tree with those scopes at hand, gives every local variable its own number, and records
receivers as small expressions that `rust_types` evaluates later.

An expression is a JSON list. Its first item says what it is:

    ["v", 7]                    local variable 7
    ["s"]                       self
    ["p", "a::B"]               a path
    ["t", "Vec<Item>"]          a value of that type
    ["f", x, "name"]            field of x
    ["m", x, "name", r, t, a]   method of x; r: results of closures passed to it, t: turbofish
                                types, a: other arguments
    ["c", x, args, t]           call of x
    ["l", x]                    what is inside x: `x?`, `x[0]`, `x.await`, the argument of a callback
    ["i", x]                    what iterating over x gives
    ["e", "Shape::Circle", 0, x]  a field that a pattern takes out of x
    ["o", x, y]                 either of them, as in the arms of a `match`
    ["?"]                       unknown
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import tree_sitter_rust
from tree_sitter import Language as Grammar
from tree_sitter import Node, Parser

from .model import (
    EXTERN,
    RETURN,
    STAR,
    BindingFact,
    FileFacts,
    ImportFact,
    RefFact,
    RefKind,
    SymbolFact,
    SymbolKind,
)

GRAMMAR = Grammar(tree_sitter_rust.language())

MACRO = "!"
"""Receiver of a macro call."""
MODULE = "mod"
"""Module of the import that stands for `mod name;`. A keyword, so no path starts with it."""
MACRO_USE = "macro"
"""Module of the import that stands for `#[macro_use] mod name;`."""
TESTS = "test"
"""Module of the import that stands for `#[cfg(test)] mod name;`."""
PARAMETERS = "<>"
"""Binding that lists the type parameters of a type."""
SELF_TYPE = "impl"
"""Binding of an `impl` block: the type it is for."""

Expression = list[object]
UNKNOWN: Expression = ["?"]
LITERALS = {
    "string_literal": "str",
    "raw_string_literal": "str",
    "char_literal": "char",
    "boolean_literal": "bool",
    "integer_literal": "i32",
    "float_literal": "f64",
}
ITEMS = frozenset(
    {"fn", "pub", "static", "struct", "enum", "union", "trait", "impl", "mod", "use", "const"}
    | {"type", "extern", "unsafe", "async", "if", "macro_rules", "#"}
)
"""First tokens of a macro that receives items, as `thread_local! { static ... }` does."""
PATTERN_ENDS = frozenset({"identifier", "token_tree", "integer_literal", "string_literal"})
"""What stands before `|` and `if` in a pattern, but not before a closure or an expression."""
COMPARISONS = frozenset({"==", "!=", "<", ">", "<=", ">=", "&&", "||"})
PATH_ROOTS = frozenset({"crate", "self", "super", "Self"})
_MARKS = re.compile(r"#!?\[(?!.*\bnot\s*\(\s*test).*\btest\b|#\[macro_(export|use)\b|#\[(unsafe\()?no_mangle\b", re.DOTALL)
"""Attributes that belong to the signature: they decide where an item counts."""


def parameter(name: str) -> str:
    """Binding that holds the bounds of a type parameter."""
    return f"<{name}>"


def associated(name: str) -> str:
    """Binding that holds an associated type."""
    return f"={name}"


def text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node and node.text else ""


def encode(expression: Expression) -> str:
    return json.dumps(expression, separators=(",", ":"), ensure_ascii=False)


def extract_rust(source: bytes) -> FileFacts:
    parser = Parser(GRAMMAR)
    plain, loose, macros = _open_macros(source, parser.parse(source).root_node)
    root = parser.parse(plain).root_node
    if root.has_error and (broken := _broken(root, macros)):
        # Not Rust between the brackets. Set apart, it cannot hide the code around it.
        opened, apart = bytearray(plain), bytearray(loose)
        for macro in broken:
            _set_apart(opened, apart, macro)
        plain, loose = bytes(opened), bytes(apart)
        root = parser.parse(plain).root_node
    return RustExtractor(source, macros).run(root, parser.parse(loose).root_node)


@dataclass(frozen=True, slots=True)
class Macro:
    name: str
    line: int
    start: int
    first: int
    """The bracket after the name."""
    end: int


def _broken(root: Node, macros: list[Macro]) -> list[Macro]:
    """The outermost macros around or inside the parts of the text that are not Rust."""
    errors: list[Node] = []
    pending = [root]
    while pending:
        node = pending.pop()
        if node.is_error or node.is_missing:
            errors.append(node)
        elif node.has_error:
            pending.extend(node.children)
    found = [
        m for m in macros
        if any(e.start_byte < m.end and m.start <= e.end_byte for e in errors)
    ]
    return [m for m in found if not any(o.start < m.start and m.end <= o.end for o in found)]


def _set_apart(opened: bytearray, loose: bytearray, macro: Macro) -> None:
    """Moves the arguments of a macro to a text of their own, on the same lines."""
    inside = opened[macro.first : macro.end]
    if inside[:1] == b"(":
        loose[macro.start : macro.start + 1] = b";"  # in place of the name: no line moves
        loose[macro.first : macro.end] = inside
    for at in range(macro.first + 1, macro.end - 1):
        if opened[at] not in b"\r\n":
            opened[at] = 32


def _open_macros(source: bytes, root: Node) -> tuple[bytes, bytes, list[Macro]]:
    """Turn `name!(a, b.c())` into `name (a, b.c())`, at the same positions.

    The grammar leaves what a macro receives as loose tokens. Most macros receive expressions,
    so written as a call they show what they use. A call cannot stand between items, so those
    are returned as a second text that has nothing else in it.
    """
    opened = bytearray(source)
    macros: list[Macro] = []
    between: list[Macro] = []

    def blank(start: int, end: int) -> None:
        for at in range(start, end):
            if opened[at : at + 1] not in (b"\n", b"\r"):
                opened[at] = 32

    def open_tokens(name: Node, start: int, tokens: Node, *, is_item: bool) -> None:
        macro = Macro(
            text(name), name.end_point[0] + 1, name.start_byte, tokens.start_byte, tokens.end_byte
        )
        macros.append(macro)
        blank(name.end_byte, tokens.start_byte)
        first, last = tokens.start_byte, tokens.end_byte - 1
        inside = [c.type for c in tokens.children[1:-1] if not c.type.endswith("_comment")]
        head = inside[0] if inside else ""
        if source[first : first + 1] == b"{" and (not is_item or head in ITEMS or not head):
            blank(start, tokens.start_byte)
            if is_item:
                blank(first, first + 1)
                blank(last, last + 1)
        else:
            separate(tokens)
            if is_item:
                blank(start, name.start_byte)
                between.append(macro)
        visit_tokens(tokens)

    def separate(tokens: Node) -> None:
        """Turns `name: value; key => value`, patterns and JSON into arguments of a call."""
        opened[tokens.start_byte : tokens.start_byte + 1] = b"("
        opened[tokens.end_byte - 1 : tokens.end_byte] = b")"
        in_closure = False
        before = ""
        for token in tokens.children:
            start, end = token.start_byte, token.end_byte
            if token.type == "|":
                in_closure = not in_closure and before not in PATTERN_ENDS
            elif in_closure:
                pass
            elif token.type in {";", ":"}:
                opened[start:end] = b","
            elif token.type == "=>" or token.type == "if" and before in PATTERN_ENDS:
                opened[start:end] = b", "
            elif text(token) == "_":
                opened[start:end] = b"0"
            elif token.type == "token_tree" and token.child_count > 2:
                bracket, head, after, last = (token.children[at].type for at in (0, 1, 2, -2))
                is_json = (head, after) == ("string_literal", ":")
                if bracket == "(" or bracket == "{" and is_json:
                    separate(token)
                elif bracket == "{" and last == "..":
                    blank(token.children[-2].start_byte, token.children[-2].end_byte)
                elif bracket == "[":
                    separate(token)
                    opened[start : start + 1], opened[end - 1 : end] = b"[", b"]"
            before = token.type

    def visit_tokens(tokens: Node) -> None:
        children = tokens.children
        for at, token in enumerate(children):
            if token.type != "token_tree":
                continue
            if at > 1 and children[at - 1].type == "!" and children[at - 2].type == "identifier":
                name = children[at - 2]
                open_tokens(name, name.start_byte, token, is_item=False)
            else:
                visit_tokens(token)

    pending = [root]
    while pending:
        node = pending.pop()
        if node.type == "macro_definition":
            continue
        if node.type == "macro_invocation":
            name = node.child_by_field_name("macro")
            tokens = next((c for c in node.children if c.type == "token_tree"), None)
            if name and tokens:
                last = name.child_by_field_name("name") or name
                place = node.parent.type if node.parent else ""
                if place == "expression_statement" and node.parent and node.parent.parent:
                    place = node.parent.parent.type
                is_item = place in {"source_file", "declaration_list"}
                open_tokens(last, name.start_byte, tokens, is_item=is_item)
            continue
        pending.extend(node.named_children)
    loose = bytearray(b if b in b"\r\n" else 32 for b in source)
    for macro in between:
        _set_apart(opened, loose, macro)
        blank(macro.start, macro.end)
    return bytes(opened), bytes(loose) + b";", macros


class RustExtractor:
    def __init__(self, source: bytes, macros: list[Macro]) -> None:
        self.source = source
        self.macros = macros
        self.macro_names = {macro.start for macro in macros}
        self.facts = FileFacts()
        self.scope: int | None = None
        self.locals: list[dict[str, int]] = []
        self.generics: list[set[str]] = []
        self.untyped: set[int] = set()
        self.variables = 0
        self.receiving: Expression = UNKNOWN
        """What a closure in the arguments being visited is called with."""
        self.handlers: dict[str, Callable[[Node], Expression]] = {
            "use_declaration": self.use,
            "extern_crate_declaration": self.extern_crate,
            "mod_item": self.module,
            "struct_item": self.struct,
            "union_item": self.struct,
            "enum_item": self.enum,
            "trait_item": self.trait,
            "impl_item": self.impl,
            "function_item": self.function,
            "function_signature_item": self.function,
            "const_item": self.constant,
            "static_item": self.constant,
            "type_item": self.alias,
            "associated_type": self.alias,
            "macro_definition": self.macro,
            "attribute_item": self.skip,
            "inner_attribute_item": self.skip,
            "identifier": self.name,
            "self": lambda _: ["s"],
            "scoped_identifier": self.path,
            "generic_function": self.generic_function,
            "field_expression": self.field,
            "call_expression": self.call,
            "struct_expression": self.struct_value,
            "reference_expression": self.same,
            "parenthesized_expression": self.same,
            "unary_expression": self.same,
            "unsafe_block": self.same,
            "expression_statement": self.same,
            "try_expression": self.inside,
            "await_expression": self.inside,
            "index_expression": self.inside,
            "type_cast_expression": self.cast,
            "binary_expression": self.binary,
            "assignment_expression": self.assignment,
            "closure_expression": self.closure,
            "block": self.block,
            "if_expression": self.if_,
            "while_expression": self.while_,
            "match_expression": self.match,
            "for_expression": self.for_,
            "let_declaration": self.let,
            "let_condition": self.let_condition,
            "tuple_expression": self.tuple,
            "array_expression": self.array,
        }

    def run(self, root: Node, loose: Node) -> FileFacts:
        self.visit(root)
        for statement in loose.named_children:
            self.within(self.scope_at(statement.start_byte), [statement])
        for macro in self.macros:
            scope = self.scope_at(macro.start)
            self.facts.refs.append(RefFact(RefKind.CALL, macro.name, MACRO, scope, macro.line))
        return self.facts

    def scope_at(self, position: int) -> int | None:
        around = [
            (symbol.end_byte - symbol.start_byte, index)
            for index, symbol in enumerate(self.facts.symbols)
            if symbol.start_byte <= position < symbol.end_byte
        ]
        return min(around)[1] if around else None

    def visit(self, node: Node | None) -> Expression:
        if node is None:
            return UNKNOWN
        if handler := self.handlers.get(node.type):
            return handler(node)
        if literal := LITERALS.get(node.type):
            return ["t", literal]
        if node.type.endswith("_type") or node.type in {"type_identifier", "type_arguments"}:
            self.type(node)
            return UNKNOWN
        for child in node.named_children:
            self.visit(child)
        return UNKNOWN

    def skip(self, _: Node) -> Expression:
        return UNKNOWN

    # -- recording ---------------------------------------------------------

    def add_symbol(
        self, kind: SymbolKind, name: str, node: Node, body: Node | None, written: str = ""
    ) -> int:
        parent = self.facts.symbols[self.scope] if self.scope is not None else None
        head_end = body.start_byte if body else node.end_byte
        head = self.source[node.start_byte : head_end].decode("utf-8", "replace")
        marks = self.marks(node)
        is_declared = node.type == "function_signature_item" and kind is SymbolKind.FUNCTION
        declared = EXTERN.split() if is_declared else []
        shown = written or name
        self.facts.symbols.append(
            SymbolFact(
                kind=kind,
                name=name,
                qualname=f"{parent.qualname}.{shown}" if parent else shown,
                parent=self.scope,
                start_line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
                start_byte=node.start_byte,
                end_byte=node.end_byte,
                signature=" ".join([*marks, *declared, *head.split()]).rstrip("{; "),
                visible=self.block_of(node),
            )
        )
        return len(self.facts.symbols) - 1

    @staticmethod
    def marks(node: Node) -> list[str]:
        """`#[test]`, `#[tokio::test]`, `#[cfg(test)]` or `#[macro_export]` before an item."""
        found: list[str] = []
        before = node.prev_named_sibling
        while before and before.type in {"attribute_item", "line_comment", "block_comment"}:
            if before.type == "attribute_item" and _MARKS.match(text(before)):
                found.append(" ".join(text(before).split()))
            before = before.prev_named_sibling
        return sorted(found[::-1], key=lambda mark: "test" not in mark)

    @staticmethod
    def block_of(node: Node) -> tuple[int, int] | None:
        """Lines of the block around an item. None: it belongs to a module or a type."""
        around = node.parent
        while around and around.type not in {
            "block", "source_file", "declaration_list", "enum_variant_list"
        }:
            around = around.parent
        if around is None or around.type != "block":
            return None
        return around.start_point[0] + 1, around.end_point[0] + 1

    def bind(self, scope: int | None, variable: str, value: str) -> None:
        if value:
            self.facts.bindings.append(BindingFact(scope, variable, (value,)))

    def add_ref(self, kind: RefKind, name: str, receiver: str | None, node: Node) -> None:
        line = node.end_point[0] + 1
        self.facts.refs.append(RefFact(kind, name, receiver, self.scope, line))

    def within(self, scope: int | None, nodes: list[Node]) -> None:
        """Visit items that belong to `scope`. They do not see the local variables around it."""
        outer = self.scope, self.locals
        self.scope, self.locals = scope, [{}]
        for node in nodes:
            self.visit(node)
        self.scope, self.locals = outer

    def children(self, node: Node, field: str = "body") -> list[Node]:
        body = node.child_by_field_name(field)
        return body.named_children if body else []

    def prefix(self) -> str:
        """Imports belong to a module or a function. Inside a file, they carry its name."""
        scope = self.scope
        while scope is not None:
            symbol = self.facts.symbols[scope]
            if symbol.kind in {SymbolKind.MODULE, SymbolKind.FUNCTION, SymbolKind.METHOD}:
                return symbol.qualname.replace(".", "::") + "::"
            scope = symbol.parent
        return ""

    # -- items -------------------------------------------------------------

    def use(self, node: Node) -> Expression:
        argument = node.child_by_field_name("argument")
        if argument:
            for path, alias in self.used(argument, ""):
                module, _, name = path.rpartition("::")
                self.facts.imports.append(ImportFact(self.prefix() + alias, module, name))
        return UNKNOWN

    def used(self, node: Node, before: str) -> Iterator[tuple[str, str]]:
        """Paths and the names they get, out of `a::{self, b::C as D, e::*}`."""
        match node.type:
            case "use_as_clause":
                alias = text(node.child_by_field_name("alias"))
                for path, _ in self.used(node.child_by_field_name("path") or node, before):
                    yield path, alias
            case "use_list":
                for child in node.named_children:
                    yield from self.used(child, before)
            case "scoped_use_list":
                path = self.plain(node.child_by_field_name("path"))
                inner = node.child_by_field_name("list")
                if inner:
                    yield from self.used(inner, f"{before}{path}::" if path else before)
            case "use_wildcard":
                path = self.plain(node.named_children[0]) if node.named_children else ""
                yield f"{before}{path}::{STAR}" if path else f"{before}{STAR}", STAR
            case "self" if before:
                path = before.removesuffix("::")
                yield path, path.rpartition("::")[2]
            case "identifier" | "scoped_identifier" | "crate" | "super" | "self":
                path = before + self.plain(node)
                yield path, path.rpartition("::")[2]

    def extern_crate(self, node: Node) -> Expression:
        name = text(node.child_by_field_name("name"))
        alias = text(node.child_by_field_name("alias")) or name
        self.facts.imports.append(ImportFact(self.prefix() + alias, "", name))
        return UNKNOWN

    def module(self, node: Node) -> Expression:
        name = text(node.child_by_field_name("name"))
        body = node.child_by_field_name("body")
        if body:
            self.within(self.add_symbol(SymbolKind.MODULE, name, node, body), body.named_children)
            return UNKNOWN
        path = ""
        before = node.prev_named_sibling
        while before and before.type == "attribute_item":
            if found := re.match(r'#\[path\s*=\s*"([^"]+)"', text(before)):
                path = found[1]
            before = before.prev_named_sibling
        self.facts.imports.append(ImportFact(self.prefix() + name, MODULE, path or None))
        for mark in self.marks(node):
            about = MACRO_USE if "macro_use" in mark else TESTS
            self.facts.imports.append(ImportFact(self.prefix() + name, about, name))
        return UNKNOWN

    def enter_generics(self, node: Node) -> list[tuple[str, str]]:
        """Type parameters with their bounds. The caller leaves them again."""
        parameters = node.child_by_field_name("type_parameters")
        declared = [
            p for p in (parameters.named_children if parameters else ())
            if p.type in {"type_parameter", "const_parameter"}
        ]
        names = [text(p.child_by_field_name("name")) for p in declared]
        self.generics.append(set(names))
        bounds = {name: [] for name in names}
        for p, name in zip(declared, names, strict=True):
            if limits := p.child_by_field_name("bounds"):
                bounds[name].append(self.type(limits))
            self.type(p.child_by_field_name("default_type"))
        for clause in node.named_children:
            if clause.type != "where_clause":
                continue
            for predicate in clause.named_children:
                left = self.type(predicate.child_by_field_name("left"))
                limits = self.type(predicate.child_by_field_name("bounds"))
                if any(left in names for names in self.generics):
                    bounds.setdefault(left, []).append(limits)
        return [(name, "+".join(filter(None, found))) for name, found in bounds.items()]

    def leave_generics(self, symbol: int, bounds: list[tuple[str, str]]) -> None:
        self.generics.pop()
        for name, limits in bounds:
            self.bind(symbol, parameter(name), limits or "_")

    def struct(self, node: Node) -> Expression:
        body = node.child_by_field_name("body")
        name = text(node.child_by_field_name("name"))
        symbol = self.add_symbol(SymbolKind.CLASS, name, node, body)
        outer, self.scope = self.scope, symbol
        bounds = self.enter_generics(node)
        self.fields(symbol, body)
        self.leave_generics(symbol, bounds)
        self.scope = outer
        self.parameters_of(symbol, node)
        return UNKNOWN

    def parameters_of(self, symbol: int, node: Node) -> None:
        parameters = node.child_by_field_name("type_parameters")
        names = [
            text(p.child_by_field_name("name"))
            for p in (parameters.named_children if parameters else ())
            if p.type in {"type_parameter", "const_parameter"}
        ]
        self.bind(symbol, PARAMETERS, ",".join(names))

    def fields(self, symbol: int, body: Node | None) -> None:
        if body is None:
            return
        if body.type == "field_declaration_list":
            for field in body.named_children:
                if field.type == "field_declaration":
                    name = text(field.child_by_field_name("name"))
                    self.bind(symbol, name, self.type(field.child_by_field_name("type")))
        else:
            for position, kind in enumerate(body.children_by_field_name("type")):
                self.bind(symbol, str(position), self.type(kind))

    def enum(self, node: Node) -> Expression:
        body = node.child_by_field_name("body")
        name = text(node.child_by_field_name("name"))
        symbol = self.add_symbol(SymbolKind.CLASS, name, node, body)
        outer, self.scope = self.scope, symbol
        bounds = self.enter_generics(node)
        for variant in body.named_children if body else ():
            if variant.type == "enum_variant":
                name = text(variant.child_by_field_name("name"))
                self.scope = symbol
                self.scope = self.add_symbol(SymbolKind.VARIABLE, name, variant, None)
                self.fields(self.scope, variant.child_by_field_name("body"))
        self.leave_generics(symbol, bounds)
        self.scope = outer
        self.parameters_of(symbol, node)
        return UNKNOWN

    def trait(self, node: Node) -> Expression:
        body = node.child_by_field_name("body")
        name = text(node.child_by_field_name("name"))
        symbol = self.add_symbol(SymbolKind.CLASS, name, node, body)
        outer, self.scope = self.scope, symbol
        bounds = self.enter_generics(node)
        limits = node.child_by_field_name("bounds")
        for base in limits.named_children if limits else ():
            self.inherit(base)
        self.within(symbol, body.named_children if body else [])
        self.leave_generics(symbol, bounds)
        self.scope = outer
        self.parameters_of(symbol, node)
        return UNKNOWN

    def inherit(self, base: Node, kind: RefKind = RefKind.INHERIT) -> None:
        written = self.type(base, silent=True).partition("<")[0]
        path, _, name = written.rpartition("::")
        if name.isidentifier():
            self.add_ref(kind, name, path or None, base)
        if path:
            self.use_path(path, base, RefKind.REFERENCE)
        for part in base.named_children:
            if part.type in {"type_arguments", "parameters"}:
                self.type(part)
        self.type(base.child_by_field_name("return_type"))

    def impl(self, node: Node) -> Expression:
        body = node.child_by_field_name("body")
        target = node.child_by_field_name("type")
        self.generics.append(set())
        plain = self.type(target, silent=True)
        self.generics.pop()
        shown = plain.partition("<")[0].rpartition("::")[2] or plain
        symbol = self.add_symbol(SymbolKind.IMPL, "impl", node, body, shown)
        outer, self.scope = self.scope, symbol
        bounds = self.enter_generics(node)
        self.bind(symbol, SELF_TYPE, plain)
        if target and not (shown in self.generics[-1]):
            self.inherit(target, RefKind.IMPLEMENT)
        if base := node.child_by_field_name("trait"):
            self.inherit(base)
            for argument in base.named_children[1:] if base.type == "generic_type" else ():
                self.type(argument)
        self.within(symbol, body.named_children if body else [])
        self.leave_generics(symbol, bounds)
        self.scope = outer
        return UNKNOWN

    def function(self, node: Node) -> Expression:
        parent = self.facts.symbols[self.scope] if self.scope is not None else None
        body = node.child_by_field_name("body")
        member = parent and parent.kind in {SymbolKind.CLASS, SymbolKind.IMPL}
        symbol = self.add_symbol(
            SymbolKind.METHOD if member else SymbolKind.FUNCTION,
            text(node.child_by_field_name("name")), node, body,
        )
        outer = self.scope, self.locals
        self.scope, self.locals = symbol, [{}]
        bounds = self.enter_generics(node)
        parameters = node.child_by_field_name("parameters")
        for p in parameters.named_children if parameters else ():
            if p.type == "parameter":
                kind = self.type(p.child_by_field_name("type"))
                self.pattern(p.child_by_field_name("pattern"), ["t", kind])
        self.bind(symbol, RETURN, self.type(node.child_by_field_name("return_type")) or "()")
        self.visit(body)
        self.leave_generics(symbol, bounds)
        self.scope, self.locals = outer
        return UNKNOWN

    def constant(self, node: Node) -> Expression:
        name = text(node.child_by_field_name("name"))
        symbol = self.add_symbol(SymbolKind.VARIABLE, name, node, node.child_by_field_name("value"))
        outer, self.scope = self.scope, symbol
        self.bind(symbol, RETURN, self.type(node.child_by_field_name("type")))
        self.visit(node.child_by_field_name("value"))
        self.scope = outer
        return UNKNOWN

    def alias(self, node: Node) -> Expression:
        name = text(node.child_by_field_name("name"))
        parent = self.facts.symbols[self.scope] if self.scope is not None else None
        if parent and parent.kind in {SymbolKind.CLASS, SymbolKind.IMPL}:
            value = node.child_by_field_name("type") or node.child_by_field_name("bounds")
            self.bind(self.scope, associated(name), self.type(value) or "_")
            return UNKNOWN
        symbol = self.add_symbol(SymbolKind.TYPE, name, node, None)
        outer, self.scope = self.scope, symbol
        bounds = self.enter_generics(node)
        self.bind(symbol, RETURN, self.type(node.child_by_field_name("type")))
        self.leave_generics(symbol, bounds)
        self.scope = outer
        self.parameters_of(symbol, node)
        return UNKNOWN

    def macro(self, node: Node) -> Expression:
        body = next((c for c in node.named_children if c.type == "macro_rule"), None)
        self.add_symbol(SymbolKind.FUNCTION, text(node.child_by_field_name("name")), node, body)
        return UNKNOWN

    # -- types -------------------------------------------------------------

    def type(self, node: Node | None, *, silent: bool = False) -> str:
        """The type without spaces, references and lifetimes. Records the names it uses."""
        if node is None:
            return ""
        inner = [c for c in node.named_children if c.type not in {"lifetime", "mutable_specifier"}]
        match node.type:
            case "type_identifier" | "identifier" | "scoped_type_identifier" | "scoped_identifier":
                if node.type.startswith("scoped") and (first := node.child_by_field_name("path")):
                    if first.type == "bracketed_type":
                        name = text(node.child_by_field_name("name"))
                        return f"{self.type(first, silent=silent)}::{name}"
                path = self.plain(node)
                if not silent:
                    self.use_path(path, node, RefKind.REFERENCE)
                return path
            case "generic_type":
                name = self.type(node.child_by_field_name("type"), silent=silent)
                arguments = node.child_by_field_name("type_arguments")
                found = [
                    self.type(a, silent=silent)
                    for a in (arguments.named_children if arguments else ())
                    if a.type != "lifetime"
                ]
                return f"{name}<{','.join(found)}>" if found else name
            case "type_binding":
                return self.type(node.child_by_field_name("type"), silent=silent)
            case "qualified_type":
                self.type(node.child_by_field_name("alias"), silent=silent)
                return self.type(node.child_by_field_name("type"), silent=silent)
            case "tuple_type":
                return f"({','.join(self.type(c, silent=silent) or '_' for c in inner)})"
            case "unit_type":
                return "()"
            case "array_type":
                self.visit(node.child_by_field_name("length"))
                return f"[{self.type(node.child_by_field_name('element'), silent=silent)}]"
            case "function_type":
                for c in self.children(node, "parameters"):
                    self.type(c, silent=silent)
                result = self.type(node.child_by_field_name("return_type"), silent=silent)
                return f"Fn<{result or '()'}>"
            case "trait_bounds" | "bounded_type":
                return "+".join(filter(None, (self.type(c, silent=silent) for c in inner)))
            case "primitive_type" | "self" | "metavariable":
                return text(node)
            case "removed_trait_bound" | "lifetime" | "never_type":
                return ""
        found = [self.type(c, silent=silent) for c in inner]
        return next(filter(None, reversed(found)), "")

    def plain(self, node: Node | None) -> str:
        """A path without type arguments: `Vec::<u8>::new` is `Vec::new`."""
        if node is None:
            return ""
        match node.type:
            case "scoped_identifier" | "scoped_type_identifier":
                before = self.plain(node.child_by_field_name("path"))
                name = text(node.child_by_field_name("name"))
                return f"{before}::{name}" if before else name
            case "generic_type" | "generic_type_with_turbofish":
                return self.plain(node.child_by_field_name("type"))
            case "bracketed_type":
                return self.type(node, silent=True).partition("<")[0].partition("+")[0]
        return text(node).removeprefix("r#")

    def use_path(self, path: str, node: Node, kind: RefKind) -> None:
        """A use of every part: `Shape::new` uses `Shape` too."""
        parts = path.split("::")
        if parts[0] in (g for names in self.generics for g in names) and len(parts) == 1:
            return
        for position, name in enumerate(parts):
            if name in PATH_ROOTS or not name:
                continue
            before = "::".join(parts[:position])
            is_last = position == len(parts) - 1
            self.add_ref(kind if is_last else RefKind.REFERENCE, name, before or None, node)

    # -- expressions -------------------------------------------------------

    def local(self, name: str) -> int | None:
        return next((names[name] for names in reversed(self.locals) if name in names), None)

    def declare(self, name: str, value: Expression) -> None:
        self.variables += 1
        if not self.locals:
            self.locals.append({})
        self.locals[-1][name] = self.variables
        if value[0] in {"?", "c"}:
            self.untyped.add(self.variables)
        if value[0] != "?":
            self.bind(self.scope, f"v{self.variables}", encode(value))

    def name(self, node: Node, kind: RefKind = RefKind.VALUE) -> Expression:
        name = self.plain(node)
        if (number := self.local(name)) is not None:
            return ["v", number]
        if node.start_byte not in self.macro_names:
            self.use_path(name, node, kind)
        return ["p", name]

    def path(self, node: Node, kind: RefKind = RefKind.VALUE) -> Expression:
        first = node
        while (before := first.child_by_field_name("path")) is not None:
            if before.type in {"generic_type", "bracketed_type"}:
                for child in before.named_children[before.type == "generic_type" :]:
                    self.type(child)
                break
            first = before
        path = self.plain(node)
        name = node.child_by_field_name("name")
        if name is None or name.start_byte not in self.macro_names:
            self.use_path(path, node, kind)
        return ["p", path]

    def generic_function(self, node: Node) -> Expression:
        self.type(node.child_by_field_name("type_arguments"))
        return self.visit(node.child_by_field_name("function"))

    def field(self, node: Node) -> Expression:
        value = self.visit(node.child_by_field_name("value"))
        return ["f", value, text(node.child_by_field_name("field"))]

    def call(self, node: Node) -> Expression:
        function = node.child_by_field_name("function")
        written: list[str] = []
        if function and function.type == "generic_function":
            arguments = function.child_by_field_name("type_arguments")
            written = [self.type(a) for a in (arguments.named_children if arguments else ())]
            function = function.child_by_field_name("function")
        if function and function.type == "field_expression":
            value = self.visit(function.child_by_field_name("value"))
            field = function.child_by_field_name("field")
            name = text(field)
            self.add_ref(RefKind.CALL, name, encode(value), field or function)
            given = self.arguments(node, ["l", value])
            results = [g[1] for g in given if g[0] == "k"]
            if value[0] == "v" and value[1] in self.untyped:
                for g in given:
                    if g[0] not in {"k", "t", "?"}:  # `list.push(item)` tells what is in it
                        self.bind(self.scope, f"v{value[1]}+", encode(g))
            others = [g for g in given if g[0] not in {"k", "?"}]
            return ["m", value, name, results, written, others]
        if function and function.type in {"identifier", "scoped_identifier"}:
            called = (self.name if function.type == "identifier" else self.path)(
                function, RefKind.CALL
            )
        else:
            called = self.visit(function)
        given = self.arguments(node, UNKNOWN)
        return ["c", called, [g[1] if g[0] == "k" else g for g in given], written]

    def arguments(self, node: Node, receiving: Expression) -> list[Expression]:
        outer, given = self.receiving, []
        for child in self.children(node, "arguments"):
            self.receiving = receiving
            given.append(self.visit(child))
        self.receiving = outer
        return given

    def closure(self, node: Node) -> Expression:
        receiving, self.receiving = self.receiving, UNKNOWN
        self.locals.append({})
        for p in self.children(node, "parameters"):
            if p.type == "parameter":
                kind = self.type(p.child_by_field_name("type"))
                self.pattern(p.child_by_field_name("pattern"), ["t", kind] if kind else receiving)
            else:
                self.pattern(p, receiving)
        returned = self.type(node.child_by_field_name("return_type"))
        result = self.visit(node.child_by_field_name("body"))
        self.locals.pop()
        return ["k", ["t", returned] if returned else result]

    def struct_value(self, node: Node) -> Expression:
        kind = self.type(node.child_by_field_name("name"))
        self.visit(node.child_by_field_name("body"))
        return ["t", kind]

    def same(self, node: Node) -> Expression:
        found = UNKNOWN
        for child in node.named_children:
            if child.type not in {"mutable_specifier", "line_comment", "block_comment"}:
                found = self.visit(child)
        return found

    def inside(self, node: Node) -> Expression:
        found = [self.visit(child) for child in node.named_children]
        return ["l", found[0]] if found else UNKNOWN

    def cast(self, node: Node) -> Expression:
        self.visit(node.child_by_field_name("value"))
        return ["t", self.type(node.child_by_field_name("type"))]

    def binary(self, node: Node) -> Expression:
        left = self.visit(node.child_by_field_name("left"))
        self.visit(node.child_by_field_name("right"))
        operator = text(node.child_by_field_name("operator"))
        return ["t", "bool"] if operator in COMPARISONS else left

    def assignment(self, node: Node) -> Expression:
        left = self.visit(node.child_by_field_name("left"))
        right = self.visit(node.child_by_field_name("right"))
        if left[0] == "v" and left[1] in self.untyped and right[0] != "?":
            self.bind(self.scope, f"v{left[1]}", encode(right))
        return ["t", "()"]

    def tuple(self, node: Node) -> Expression:
        return ["c", ["p", "()"], [self.visit(child) for child in node.named_children], []]

    def array(self, node: Node) -> Expression:
        found = [self.visit(child) for child in node.named_children]
        return ["c", ["p", "[]"], found[:1], []]

    def block(self, node: Node) -> Expression:
        self.locals.append({})
        result = UNKNOWN
        for child in node.named_children:
            if child.type not in {"line_comment", "block_comment"}:
                found = self.visit(child)
                ends = child.type != "expression_statement" or not text(child).endswith(";")
                result = found if ends else ["t", "()"]
        self.locals.pop()
        return result

    def if_(self, node: Node) -> Expression:
        self.locals.append({})
        self.visit(node.child_by_field_name("condition"))
        first = self.visit(node.child_by_field_name("consequence"))
        self.locals.pop()
        other = node.child_by_field_name("alternative")
        return ["o", first, self.same(other)] if other else UNKNOWN

    def while_(self, node: Node) -> Expression:
        self.locals.append({})
        for child in node.named_children:
            self.visit(child)
        self.locals.pop()
        return UNKNOWN

    def for_(self, node: Node) -> Expression:
        value = self.visit(node.child_by_field_name("value"))
        self.locals.append({})
        self.pattern(node.child_by_field_name("pattern"), ["i", value])
        self.visit(node.child_by_field_name("body"))
        self.locals.pop()
        return UNKNOWN

    def match(self, node: Node) -> Expression:
        value = self.visit(node.child_by_field_name("value"))
        results: list[object] = []
        for arm in self.children(node):
            if arm.type != "match_arm":
                continue
            self.locals.append({})
            if pattern := arm.child_by_field_name("pattern"):
                condition = pattern.child_by_field_name("condition")
                for child in pattern.named_children:
                    if child != condition:
                        self.pattern(child, value)
                self.visit(condition)
            result = self.visit(arm.child_by_field_name("value"))
            if result[0] != "?" and result not in results:
                results.append(result)
            self.locals.pop()
        return ["o", *results] if results else UNKNOWN

    def let(self, node: Node) -> Expression:
        kind = self.type(node.child_by_field_name("type"))
        value = self.visit(node.child_by_field_name("value"))
        self.visit(node.child_by_field_name("alternative"))
        if kind and "_" in re.split(r"\W+", kind) and value[0] != "?":
            value = ["o", value, ["t", kind]]
        elif kind:
            value = ["t", kind]
        self.pattern(node.child_by_field_name("pattern"), value)
        return UNKNOWN

    def let_condition(self, node: Node) -> Expression:
        value = self.visit(node.child_by_field_name("value"))
        self.pattern(node.child_by_field_name("pattern"), value)
        return ["t", "bool"]

    def pattern(self, node: Node | None, value: Expression) -> None:
        """Declare the variables of a pattern that `value` is matched with."""
        if node is None:
            return
        match node.type:
            case "identifier" | "shorthand_field_identifier":
                name = self.plain(node)
                if name[:1].isupper():  # a constant or a variant
                    self.use_path(name, node, RefKind.REFERENCE)
                else:
                    self.declare(name, value)
            case "tuple_pattern":
                for position, child in enumerate(node.named_children):
                    self.pattern(child, ["f", value, str(position)])
            case "tuple_struct_pattern":
                kind = node.child_by_field_name("type")
                path = self.type(kind)
                children = [c for c in node.named_children if c != kind]
                for position, child in enumerate(children):
                    self.pattern(child, ["e", path, str(position), value])
            case "struct_pattern":
                path = self.type(node.child_by_field_name("type"))
                for field in node.named_children:
                    if field.type == "field_pattern":
                        name = field.child_by_field_name("name")
                        inner = field.child_by_field_name("pattern") or name
                        self.pattern(inner, ["e", path, text(name), value])
            case "scoped_identifier":
                self.path(node)
            case "slice_pattern":
                for child in node.named_children:
                    self.pattern(child, ["l", value])
            case "mut_pattern" | "ref_pattern" | "reference_pattern" | "or_pattern" | (
                "captured_pattern"
            ) | "match_pattern":
                for child in node.named_children:
                    self.pattern(child, value)
            case _:
                self.visit(node)
