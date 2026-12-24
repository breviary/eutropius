"""Facts of one Java file.

The extractor knows the scopes of a method and gives every local variable its own number. What stands
before a call, and its arguments, are recorded as expressions that `java_types` evaluates.

    ["v", 7]              local variable 7
    ["n", "a"]            a name that is no local variable: a field, a class or a package
    ["s", "A"] ["S", "A"] this and super, `A.this` and `A.super`; without a name: the nearest class
    ["t", T]              a value of type T
    ["k", T]              `T.class`
    ["f", x, "name"]      field of x
    ["m", x, "name", [args]]  method of x. x is null for a bare name, args is null for `x::name`
    ["i", x]              item of the array x
    ["o", x]              item of a loop over x
    ["e", 7]              the call that got number 7, because something inside it refers to it
    ["p", c, n, i]        parameter i of the lambda that is argument n of the call c
    ["P", x, i]           parameter i of a lambda that becomes x
    ["l", n, x]           lambda with n parameters that returns x
    ["b", op, x, y]       operator
    ["c", x, y]           one of both
    ["r", x, i]           part i of the record x
    ["0"] ["?"]           null, unknown

Types are `["T", "a.B", [arguments]]` and `["A", T]` for an array of T.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable

import tree_sitter_java
from tree_sitter import Language as Grammar
from tree_sitter import Node, Parser

from .model import (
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

GRAMMAR = Grammar(tree_sitter_java.language())
Expression = list
UNKNOWN: Expression = ["?"]
PACKAGE = "package"
"""Alias of the import that names the package of the file. A keyword, so no class can have it."""
PARAMETERS = "()"
"""Binding that holds the types of the parameters. The last one is `["V", T]` for `T...`."""
GENERICS = "<>"
"""Binding that holds the names of the type parameters. Each has one for its bound, as `<T>`."""
VALUE = "="
"""Binding that holds the type of a field, or the expression for it."""
EXTENDS = "extends"
IMPLEMENTS = "implements"
"""Also what an interface extends, and the one type of `new Shape() { ... }`, which can be either."""
CONSTRUCTOR = "<init>"
OBJECT: Expression = ["T", "Object", []]

_TYPES = {
    "class_declaration": "class", "interface_declaration": "interface", "enum_declaration": "enum",
    "record_declaration": "record", "annotation_type_declaration": "@interface",
}
_LITERALS = {
    "decimal_integer_literal": "int", "hex_integer_literal": "int", "octal_integer_literal": "int",
    "binary_integer_literal": "int", "decimal_floating_point_literal": "double",
    "hex_floating_point_literal": "double", "true": "boolean", "false": "boolean",
    "character_literal": "char", "string_literal": "String",
}
_TYPE_NODES = frozenset({
    "type_identifier", "scoped_type_identifier", "generic_type", "array_type", "integral_type",
    "floating_point_type", "boolean_type", "void_type", "annotated_type", "wildcard",
})
_TRUTH = frozenset({"==", "!=", "<", ">", "<=", ">=", "&&", "||"})
_BLOCKS = frozenset({
    "block", "constructor_body", "for_statement", "enhanced_for_statement", "catch_clause",
    "try_with_resources_statement", "switch_block_statement_group", "switch_rule",
})


def extract_java(source: bytes) -> FileFacts:
    return _Extractor(source).run()


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node and node.text else ""


def _dump(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


class _Extractor:
    def __init__(self, source: bytes) -> None:
        self.source = source
        self.facts = FileFacts()
        self.owner: int | None = None
        """The innermost class, method or field."""
        self.scopes: list[dict[str, int]] = [{}]
        self.returns: list[list[Expression]] = []
        self.count = 0
        self.result: Expression | None = None
        """The type that `return` has to give, for lambdas behind it."""

    def run(self) -> FileFacts:
        self._visit_all(Parser(GRAMMAR).parse(self.source).root_node)
        return self.facts

    # -- facts -------------------------------------------------------------

    def _number(self) -> int:
        self.count += 1
        return self.count

    def _bind(self, scope: int | None, variable: str, *types: object) -> None:
        self.facts.bindings.append(BindingFact(scope, variable, tuple(map(_dump, types))))

    def _local(self, name: str, value: Expression) -> None:
        number = self._number()
        self.scopes[-1][name] = number
        self._bind(self.owner, str(number), value)

    def _use(self, kind: RefKind, name: str, receiver: object, node: Node) -> None:
        line = node.start_point.row + 1
        self.facts.refs.append(RefFact(kind, name, _dump(receiver), self.owner, line))

    def _symbol(self, node: Node, kind: SymbolKind, name: str, body: Node | None) -> int:
        parent = self.owner
        above = self.facts.symbols[parent].qualname + "." if parent is not None else ""
        end = body.start_byte if body else node.end_byte
        start = next((c for c in node.children if c.type == "modifiers"), None)
        words = [_text(c) for c in start.children if "annotation" not in c.type] if start else []
        first = start.end_byte if start else node.start_byte
        shown = self.source[first:end].decode("utf-8", "replace")
        self.facts.symbols.append(SymbolFact(
            kind=kind, name=name, qualname=above + name, parent=parent,
            start_line=node.start_point.row + 1, end_line=node.end_point.row + 1,
            start_byte=node.start_byte, end_byte=node.end_byte,
            signature=" ".join(" ".join([*words, shown]).split()).rstrip(" ;{"),
        ))
        return len(self.facts.symbols) - 1

    # -- types -------------------------------------------------------------

    def _type(self, node: Node | None, kind: RefKind = RefKind.REFERENCE) -> Expression:
        """The type as an expression. Every class it names is a use."""
        if node is None:
            return OBJECT
        match node.type:
            case "array_type":
                return self._array(self._type(node.child_by_field_name("element"), kind), node)
            case "generic_type":
                inner = node.named_children
                arguments = [
                    self._type(c) for c in inner[-1].named_children if c.type in _TYPE_NODES
                ] if inner[-1].type == "type_arguments" else []
                return [*self._type(inner[0], kind)[:2], arguments]
            case "annotated_type":
                for child in node.named_children[:-1]:
                    self._visit(child)
                return self._type(node.named_children[-1], kind)
            case "wildcard":
                bound = next((c for c in node.named_children if c.type in _TYPE_NODES), None)
                return self._type(bound)
            case "type_identifier" | "scoped_type_identifier" | "scoped_identifier" | "identifier":
                name = _path(node)
                if name not in {"var", "String", "Object"}:
                    self._use(kind, name.rpartition(".")[2], ["T", name, []], node)
                return ["T", name, []]
        return ["T", _text(node), []]

    def _array(self, kind: Expression, node: Node | None) -> Expression:
        sizes = [node] if node and node.type == "dimensions" else [
            c for c in node.children if c.type in {"dimensions", "dimensions_expr"}
        ] if node else []
        for size in sizes:
            for _ in range(max(_text(size).count("["), 1)):
                kind = ["A", kind]
        return kind

    def _generics(self, owner: int, node: Node | None) -> None:
        names: list[str] = []
        for parameter in node.named_children if node else ():
            if parameter.type != "type_parameter":
                continue
            name = next(_text(c) for c in parameter.named_children if "identifier" in c.type)
            names.append(name)
            bounds = [c for c in parameter.named_children if c.type == "type_bound"]
            types = [self._type(c) for b in bounds for c in b.named_children]
            self._bind(owner, f"<{name}>", *(types or [OBJECT]))
        if names:
            self._bind(owner, GENERICS, *names)

    # -- declarations ------------------------------------------------------

    def _visit_all(self, node: Node | None) -> None:
        for child in node.named_children if node else ():
            self._visit(child)

    def _inside(self, owner: int, work: Callable[[], None]) -> None:
        before = self.owner, self.returns, self.result
        self.owner, self.returns, self.result = owner, [], None
        self.scopes.append({})
        work()
        self.scopes.pop()
        self.owner, self.returns, self.result = before

    def _import(self, node: Node) -> None:
        words = {c.type for c in node.children}
        path = _path(next(c for c in node.named_children if "identifier" in c.type))
        module, _, name = path.rpartition(".")
        prefix = "static " if "static" in words else ""
        if "asterisk" in words:
            self.facts.imports.append(ImportFact(prefix + STAR, path, None))
        else:
            self.facts.imports.append(ImportFact(prefix + name, module, name))

    def _class(self, node: Node) -> None:
        body = node.child_by_field_name("body")
        name = _text(node.child_by_field_name("name"))
        owner = self._symbol(node, SymbolKind.CLASS, name, body)

        def inner() -> None:
            self._annotations(node)
            self._generics(owner, node.child_by_field_name("type_parameters"))
            for child in node.named_children:
                if child.type in {"superclass", "super_interfaces", "extends_interfaces"}:
                    relation = EXTENDS if child.type == "superclass" else IMPLEMENTS
                    for base in _listed(child):
                        self._bind(owner, relation, self._type(base, RefKind.INHERIT))
            if node.type == "record_declaration":
                self._record(owner, node)
            self._visit_all(body)

        self._inside(owner, inner)

    def _record(self, owner: int, node: Node) -> None:
        """Every part of a record is a field and a method."""
        parts = [c for c in _parameters(node) if c.type in {"formal_parameter", "spread_parameter"}]
        kinds: list[Expression] = []
        for part in parts:
            name, kind = self._parameter(part)
            kinds.append(kind)
            field = self._symbol(part, SymbolKind.VARIABLE, name, None)
            self._bind(field, VALUE, ["t", _plain(kind)])
        self._bind(owner, PARAMETERS, *kinds)

    def _anonymous(self, kind: Expression, node: Node, body: Node) -> int:
        """`new Shape() { ... }` and enum constants with a body."""
        name = "$" + str(kind[1]).rpartition(".")[2] if kind[0] == "T" else "$"
        owner = self._symbol(node, SymbolKind.CLASS, name, body)

        def inner() -> None:
            self._use(RefKind.INHERIT, name[1:], ["T", kind[1], []], node)
            self._bind(owner, IMPLEMENTS, kind)
            self._visit_all(body)

        self._inside(owner, inner)
        return owner

    def _method(self, node: Node) -> None:
        body = node.child_by_field_name("body")
        is_constructor = "constructor" in node.type
        name = CONSTRUCTOR if is_constructor else _text(node.child_by_field_name("name"))
        owner = self._symbol(node, SymbolKind.METHOD, name, body)

        def inner() -> None:
            self._annotations(node)
            self._generics(owner, node.child_by_field_name("type_parameters"))
            if not is_constructor:
                result = self._type(node.child_by_field_name("type"))
                result = self._array(result, node.child_by_field_name("dimensions"))
                self._bind(owner, RETURN, result)
                self.result = ["t", result]
            if node.type == "compact_constructor_declaration":
                record = self.facts.symbols[owner].parent
                given = next(
                    b for b in self.facts.bindings if b.scope == record and b.variable == PARAMETERS
                )
                self._bind(owner, PARAMETERS, *map(json.loads, given.types))
                fields = [
                    s.name for s in self.facts.symbols
                    if s.parent == record and s.kind is SymbolKind.VARIABLE
                ]
                for field, kind in zip(fields, given.types, strict=False):
                    self._local(field, ["t", _plain(json.loads(kind))])
            else:
                kinds = []
                for parameter in _parameters(node):
                    if parameter.type in {"formal_parameter", "spread_parameter"}:
                        written, kind = self._parameter(parameter)
                        kinds.append(kind)
                        self._local(written, ["t", _plain(kind)])
                self._bind(owner, PARAMETERS, *kinds)
            for child in node.named_children:
                if child.type == "throws":
                    for thrown in child.named_children:
                        self._type(thrown)
            self._visit_all(body)
            if value := node.child_by_field_name("value"):
                self._visit(value)

        self._inside(owner, inner)

    def _annotations(self, node: Node) -> None:
        for child in node.named_children:
            if child.type == "modifiers":
                self._visit_all(child)

    def _parameter(self, node: Node) -> tuple[str, Expression]:
        self._annotations(node)
        if node.type == "spread_parameter":
            kind = next(c for c in node.named_children if c.type in _TYPE_NODES)
            name = next(c for c in node.named_children if c.type == "variable_declarator")
            return _text(name.child_by_field_name("name")), ["V", self._type(kind)]
        kind = self._type(node.child_by_field_name("type"))
        name = _text(node.child_by_field_name("name"))
        return name, self._array(kind, node.child_by_field_name("dimensions"))

    def _fields(self, node: Node) -> None:
        kind = node.child_by_field_name("type")
        for declarator in node.children_by_field_name("declarator"):
            name = _text(declarator.child_by_field_name("name"))
            owner = self._symbol(declarator, SymbolKind.VARIABLE, name, None)
            fact = self.facts.symbols[owner]
            shown = self.source[node.start_byte : declarator.start_byte].decode("utf-8", "replace")
            words = " ".join(w for w in shown.split() if not w.startswith("@"))
            self.facts.symbols[owner] = SymbolFact(
                kind=fact.kind, name=name, qualname=fact.qualname, parent=fact.parent,
                start_line=fact.start_line, end_line=fact.end_line, start_byte=fact.start_byte,
                end_byte=fact.end_byte, signature=f"{words} {fact.signature.partition(chr(10))[0]}",
            )

            def inner(declarator: Node = declarator, owner: int = owner) -> None:
                self._annotations(node)
                held = self._array(self._type(kind), declarator.child_by_field_name("dimensions"))
                self._bind(owner, VALUE, ["t", held])
                self._value(declarator.child_by_field_name("value"), ["t", held])

            self._inside(owner, inner)

    def _constant(self, node: Node) -> None:
        above = self.facts.symbols[self.owner].name if self.owner is not None else ""
        body = node.child_by_field_name("body")
        owner = self._symbol(node, SymbolKind.VARIABLE, _text(node.child_by_field_name("name")), body)
        kind = ["T", above, []]

        def inner() -> None:
            self._annotations(node)
            self._bind(owner, VALUE, ["t", kind])
            self._call(["t", kind], CONSTRUCTOR, node.child_by_field_name("arguments"), node)
            if body:
                self._anonymous(kind, node, body)

        self._inside(owner, inner)

    # -- statements --------------------------------------------------------

    def _visit(self, node: Node | None) -> Expression:
        """Records what the node uses. Returns what it is, for an expression."""
        if node is None:
            return UNKNOWN
        if node.type in _LITERALS:
            text = _text(node)
            kind = _LITERALS[node.type]
            if kind == "int" and text[-1] in "lL":
                kind = "long"
            elif kind == "double" and text[-1] in "fF":
                kind = "float"
            if kind == "String":
                self._visit_all(node)
            return ["t", ["T", kind, []]]
        if node.type in _TYPES:
            self._class(node)
        elif node.type in _TYPE_NODES:
            return ["t", self._type(node)]
        elif node.type in _BLOCKS:
            self.scopes.append({})
            self._statement(node)
            self.scopes.pop()
        elif handler := getattr(self, f"_on_{node.type}", None):
            return handler(node)
        else:
            self._visit_all(node)
        return UNKNOWN

    def _statement(self, node: Node) -> None:
        if node.type == "enhanced_for_statement":
            value = self._visit(node.child_by_field_name("value"))
            self._use(RefKind.CALL, "iterator", ["m", value, "iterator", []], node)
            self._declare(node, ["o", value])
            self._visit(node.child_by_field_name("body"))
        elif node.type == "catch_clause":
            caught = node.named_children[0]
            kinds = next(c for c in caught.named_children if c.type == "catch_type").named_children
            types = [self._type(kind) for kind in kinds]
            value = ["t", types[0]]
            for kind in types[1:]:
                value = ["c", value, ["t", kind]]
            self._local(_text(caught.child_by_field_name("name")), value)
            self._visit(node.child_by_field_name("body"))
        else:
            self._visit_all(node)

    def _declare(self, node: Node, value: Expression) -> None:
        written = node.child_by_field_name("type")
        name = _text(node.child_by_field_name("name"))
        if written is None or _text(written) == "var":
            self._local(name, value)
        else:
            kind = self._array(self._type(written), node.child_by_field_name("dimensions"))
            self._local(name, ["t", kind])

    def _on_import_declaration(self, node: Node) -> Expression:
        self._import(node)
        return UNKNOWN

    def _on_package_declaration(self, node: Node) -> Expression:
        name = next(c for c in node.named_children if "identifier" in c.type)
        self.facts.imports.append(ImportFact(PACKAGE, _path(name), None))
        return UNKNOWN

    def _on_method_declaration(self, node: Node) -> Expression:
        self._method(node)
        return UNKNOWN

    _on_constructor_declaration = _on_method_declaration
    _on_compact_constructor_declaration = _on_method_declaration
    _on_annotation_type_element_declaration = _on_method_declaration

    def _on_field_declaration(self, node: Node) -> Expression:
        self._fields(node)
        return UNKNOWN

    _on_constant_declaration = _on_field_declaration

    def _on_enum_constant(self, node: Node) -> Expression:
        self._constant(node)
        return UNKNOWN

    def _on_local_variable_declaration(self, node: Node) -> Expression:
        self._annotations(node)
        written = node.child_by_field_name("type")
        is_inferred = _text(written) == "var"
        base = UNKNOWN if is_inferred else self._type(written)
        for declarator in node.children_by_field_name("declarator"):
            name = _text(declarator.child_by_field_name("name"))
            value = declarator.child_by_field_name("value")
            if is_inferred:
                self._local(name, self._visit(value))
            else:
                held = ["t", self._array(base, declarator.child_by_field_name("dimensions"))]
                self._local(name, held)
                self._value(value, held)
        return UNKNOWN

    def _on_resource(self, node: Node) -> Expression:
        if node.child_by_field_name("name"):
            value = self._visit(node.child_by_field_name("value"))
            self._declare(node, value)
            self._use(RefKind.CALL, "close", ["m", value, "close", []], node)
        else:
            self._visit_all(node)
        return UNKNOWN

    def _on_return_statement(self, node: Node) -> Expression:
        if node.named_children:
            value = self._value(node.named_children[0], self.result)
            if self.returns:
                self.returns[-1].append(value)
        return UNKNOWN

    def _on_labeled_statement(self, node: Node) -> Expression:
        for child in node.named_children[1:]:
            self._visit(child)
        return UNKNOWN

    def _on_break_statement(self, node: Node) -> Expression:
        return UNKNOWN

    _on_continue_statement = _on_break_statement

    # -- expressions -------------------------------------------------------

    def _value(self, node: Node | None, target: Expression | None) -> Expression:
        """An expression where the type is known that it has to be, which gives a lambda its types."""
        while node and node.type == "parenthesized_expression":
            node = node.named_children[0]
        if node and node.type == "lambda_expression":
            return self._lambda(node, lambda i: ["P", target, i] if target else UNKNOWN)
        if node and node.type == "array_initializer":
            for child in node.named_children:
                self._value(child, ["i", target] if target else None)
            return target or UNKNOWN
        if node and node.type == "ternary_expression":
            self._visit(node.child_by_field_name("condition"))
            return [
                "c", self._value(node.child_by_field_name("consequence"), target),
                self._value(node.child_by_field_name("alternative"), target),
            ]
        return self._visit(node)

    def _on_identifier(self, node: Node) -> Expression:
        name = _text(node)
        for scope in reversed(self.scopes):
            if name in scope:
                return ["v", scope[name]]
        self._use(RefKind.VALUE, name, ["n", name], node)
        return ["n", name]

    def _on_this(self, node: Node) -> Expression:
        return ["s"]

    def _on_super(self, node: Node) -> Expression:
        return ["S"]

    def _on_null_literal(self, node: Node) -> Expression:
        return ["0"]

    def _on_parenthesized_expression(self, node: Node) -> Expression:
        return self._visit(node.named_children[0]) if node.named_children else UNKNOWN

    def _on_field_access(self, node: Node) -> Expression:
        before = node.child_by_field_name("object")
        field = node.child_by_field_name("field")
        if field and field.type == "this" or any(c.type == "super" for c in node.children[1:]):
            self._type(before)
            kind = "s" if field and field.type == "this" else "S"
            name = _path(before) if before else ""
            if kind == "S" and field and field.type == "identifier":
                self._use(RefKind.ATTRIBUTE, _text(field), ["f", [kind, name], _text(field)], field)
                return ["f", [kind, name], _text(field)]
            return [kind, name]
        value = ["f", self._visit(before), _text(field)]
        if field:
            self._use(RefKind.ATTRIBUTE, _text(field), value, field)
        return value

    def _on_scoped_identifier(self, node: Node) -> Expression:
        return self._on_dotted(_path(node), node)

    def _on_dotted(self, path: str, node: Node) -> Expression:
        first, *rest = path.split(".")
        value: Expression = ["n", first]
        self._use(RefKind.VALUE, first, value, node)
        for name in rest:
            value = ["f", value, name]
            self._use(RefKind.ATTRIBUTE, name, value, node)
        return value

    def _on_array_access(self, node: Node) -> Expression:
        value = self._visit(node.child_by_field_name("array"))
        self._visit(node.child_by_field_name("index"))
        return ["i", value]

    def _on_method_invocation(self, node: Node) -> Expression:
        before = node.child_by_field_name("object")
        is_super = before is not None and any(c.type == "super" for c in node.children[1:])
        if is_super and before is not None:
            self._type(before)
            receiver: Expression | None = ["S", _path(before)]
        else:
            receiver = self._visit(before) if before else None
        if written := node.child_by_field_name("type_arguments"):
            for kind in written.named_children:
                self._type(kind)
        name = node.child_by_field_name("name")
        return self._call(receiver, _text(name), node.child_by_field_name("arguments"), name or node)

    def _call(
        self, receiver: Expression | None, name: str, arguments: Node | None, node: Node
    ) -> Expression:
        number = 0
        given: list[Expression] = []
        for index, argument in enumerate(_expressions(arguments)):
            if argument.type == "lambda_expression":
                number = number or self._number()
                call = ["e", number]
                given.append(self._lambda(argument, lambda i, c=call, n=index: ["p", c, n, i]))
            else:
                given.append(self._visit(argument))
        value: Expression = ["m", receiver, name, given]
        self._use(RefKind.CALL, name, value, node)
        if number:
            self._bind(self.owner, str(number), value)
            return ["e", number]
        return value

    def _lambda(self, node: Node, parameter: Callable[[int], Expression]) -> Expression:
        parameters = node.child_by_field_name("parameters")
        self.scopes.append({})
        if parameters and parameters.type == "formal_parameters":
            typed = [c for c in parameters.named_children if "parameter" in c.type]
            for index, one in enumerate(typed):
                if _text(one.child_by_field_name("type")) == "var":
                    self._local(_text(one.child_by_field_name("name")), parameter(index))
                else:
                    name, kind = self._parameter(one)
                    self._local(name, ["t", _plain(kind)])
            count = len(typed)
        else:
            names = [parameters] if parameters and parameters.type == "identifier" else (
                [c for c in parameters.named_children if c.type == "identifier"] if parameters else []
            )
            for index, name_node in enumerate(names):
                self._local(_text(name_node), parameter(index))
            count = len(names)
        body = node.child_by_field_name("body")
        before, self.result = self.result, None
        if body and body.type == "block":
            self.returns.append([])
            self._visit(body)
            found = self.returns.pop()
            value = found[0] if found else ["t", ["T", "void", []]]
            for other in found[1:]:
                value = ["c", value, other]
        else:
            value = self._visit(body)
        self.result = before
        self.scopes.pop()
        return ["l", count, value]

    def _on_lambda_expression(self, node: Node) -> Expression:
        return self._lambda(node, lambda _: UNKNOWN)

    def _on_method_reference(self, node: Node) -> Expression:
        before = node.named_children[0] if node.named_children else None
        if any(c.type == "super" for c in node.children):
            receiver: Expression = ["S"]
        else:
            receiver = self._visit(before)
        last = node.children[-1]
        name = CONSTRUCTOR if last.type == "new" else _text(last)
        value = ["m", receiver, name, None]
        self._use(RefKind.CALL, name, value, last)
        return value

    def _on_object_creation_expression(self, node: Node) -> Expression:
        written = node.child_by_field_name("type")
        before = node.named_children[0] if node.named_children else None
        kind: Expression
        if before and written and before.start_byte < written.start_byte and before.type not in {
            "type_arguments", "marker_annotation", "annotation",
        }:
            outer = self._visit(before)
            name = _path(written)
            kind = ["I", outer, name]  # `outer.new Inner()`
            self._use(RefKind.REFERENCE, name, kind, written)
        else:
            kind = self._type(written)
        self._call(["t", kind], CONSTRUCTOR, node.child_by_field_name("arguments"), written or node)
        body = next((c for c in node.named_children if c.type == "class_body"), None)
        if body and kind[0] == "T":
            self._anonymous(kind, node, body)
        return ["t", kind]

    def _on_explicit_constructor_invocation(self, node: Node) -> Expression:
        which = node.child_by_field_name("constructor")
        receiver = ["S"] if _text(which) == "super" else ["s"]
        if before := node.child_by_field_name("object"):
            self._visit(before)
        return self._call(receiver, CONSTRUCTOR, node.child_by_field_name("arguments"), which or node)

    def _on_array_creation_expression(self, node: Node) -> Expression:
        kind = self._array(self._type(node.child_by_field_name("type")), node)
        for child in node.named_children:
            if child.type == "dimensions_expr":
                self._visit_all(child)
        self._value(node.child_by_field_name("value"), ["t", kind])
        return ["t", kind]

    def _on_cast_expression(self, node: Node) -> Expression:
        kinds = [self._type(c) for c in node.children_by_field_name("type")]
        value = ["t", kinds[0]] if kinds else UNKNOWN
        self._value(node.child_by_field_name("value"), value)
        return value

    def _on_class_literal(self, node: Node) -> Expression:
        return ["k", self._type(node.named_children[0])]

    def _on_ternary_expression(self, node: Node) -> Expression:
        return self._value(node, None)

    def _on_assignment_expression(self, node: Node) -> Expression:
        held = self._visit(node.child_by_field_name("left"))
        self._value(node.child_by_field_name("right"), held)
        return held

    def _on_binary_expression(self, node: Node) -> Expression:
        left = self._visit(node.child_by_field_name("left"))
        right = self._visit(node.child_by_field_name("right"))
        operator = _text(node.child_by_field_name("operator"))
        if operator in _TRUTH:
            return ["t", ["T", "boolean", []]]
        return ["b", operator, left, right]

    def _on_unary_expression(self, node: Node) -> Expression:
        value = self._visit(node.child_by_field_name("operand"))
        return ["b", "+", value, ["t", ["T", "int", []]]] if _text(node)[0] in "+-~" else value

    def _on_update_expression(self, node: Node) -> Expression:
        return self._visit(node.named_children[0])

    def _on_instanceof_expression(self, node: Node) -> Expression:
        value = self._visit(node.child_by_field_name("left"))
        if pattern := node.child_by_field_name("pattern"):
            self._pattern(pattern, value)
        elif right := node.child_by_field_name("right"):
            kind = self._type(right)
            if name := node.child_by_field_name("name"):
                self._local(_text(name), ["t", kind])
        return ["t", ["T", "boolean", []]]

    def _on_pattern(self, node: Node) -> Expression:
        self._pattern(node.named_children[0], UNKNOWN)
        return UNKNOWN

    def _pattern(self, node: Node, value: Expression) -> None:
        if node.type == "record_pattern":
            kind = ["t", self._type(node.named_children[0])]
            parts = [c for c in node.named_children[-1].named_children if "pattern" in c.type]
            for index, part in enumerate(parts):
                self._pattern(part, ["r", kind, index])
            return
        children = node.named_children
        if len(children) == 1 and "pattern" in children[0].type:
            self._pattern(children[0], value)
        elif len(children) >= 2 and children[-1].type == "identifier":
            is_inferred = _text(children[-2]) == "var"
            self._local(_text(children[-1]), value if is_inferred else ["t", self._type(children[-2])])

    def _on_switch_expression(self, node: Node) -> Expression:
        value = self._visit(node.child_by_field_name("condition"))
        found: list[Expression] = []
        for group in _of(node.child_by_field_name("body")):
            self.scopes.append({})
            for child in group.named_children:
                if child.type == "switch_label":
                    self._label(child, value)
                elif child.type == "expression_statement":
                    found.append(self._visit(child.named_children[0]))
                else:
                    self._visit(child)
            self.scopes.pop()
        result = found[0] if found else UNKNOWN
        for other in found[1:]:
            result = ["c", result, other]
        return result

    def _label(self, node: Node, value: Expression) -> None:
        for child in node.named_children:
            if child.type == "identifier":
                # `case RED`: a constant of the type of the switch, or one in sight
                self._use(RefKind.VALUE, _text(child), ["c", ["f", value, _text(child)], ["n", _text(child)]], child)
            else:
                self._visit(child)

    def _on_marker_annotation(self, node: Node) -> Expression:
        self._type(node.child_by_field_name("name"))
        for pair in _of(node.child_by_field_name("arguments")):
            self._visit(pair)
        return UNKNOWN

    _on_annotation = _on_marker_annotation

    def _on_element_value_pair(self, node: Node) -> Expression:
        self._visit(node.child_by_field_name("value"))
        return UNKNOWN


def _path(node: Node) -> str:
    """`a.B` without annotations, type arguments and spaces."""
    if node.type in {"scoped_type_identifier", "scoped_identifier", "field_access"}:
        parts = [c for c in node.named_children if "annotation" not in c.type]
        return ".".join(_path(c) for c in parts)
    if node.type == "generic_type":
        return _path(node.named_children[0])
    return _text(node)


def _plain(kind: Expression) -> Expression:
    """Inside the method, `T... x` is an array."""
    return ["A", kind[1]] if kind[0] == "V" else kind


def _of(node: Node | None) -> list[Node]:
    return [c for c in node.named_children if "comment" not in c.type] if node else []


def _expressions(node: Node | None) -> Iterable[Node]:
    return _of(node)


def _parameters(node: Node) -> list[Node]:
    return _of(node.child_by_field_name("parameters"))


def _listed(node: Node) -> list[Node]:
    inner = _of(node)
    return _of(inner[0]) if inner and inner[0].type == "type_list" else inner
