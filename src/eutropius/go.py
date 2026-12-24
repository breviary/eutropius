"""Facts of one Go file.

The extractor knows the scopes of a function and gives every local variable its own number. What
stands before a name, and the arguments of a call, are expressions that `go_types` evaluates.

    ["v", 7]            local variable 7
    ["n", "a"]          a name that is no local variable. `a:7` is the type declared inside of a
                        function in line 7: there can be several with one name
    ["t", T]            a value of type T, or the type itself
    ["f", x, "name"]    x.name, where x can also be a package
    ["c", x, [args]]    a call of x, or a conversion to the type x
    ["g", x, [types]]   x[T], a generic function or type with its arguments
    ["i", x]            item of x: `x[0]`
    ["K", x]            key of the map x
    ["o", x, n]         what a loop over x gives, n is 0 for the first variable
    ["r", x, n]         part n of a call with several results
    ["k", x, y]         a key in a literal of type x: a field, or else the expression y
    ["b", x, y]         an operator between both
    ["?"]               unknown

Types are `["N", "a.B", [arguments]]`, `["S", T]` for slices and arrays, `["M", K, V]`, `["C", T]`
for channels, `["F", [parameters], [results], is_variadic]` and `["U", [["name", T], ...]]` for a
struct or an interface without a name. A pointer is not told from what it points to: both have the
same fields and methods.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable

import tree_sitter_go
from tree_sitter import Language as Grammar
from tree_sitter import Node, Parser

from .model import (
    BindingFact,
    FileFacts,
    ImportFact,
    RefFact,
    RefKind,
    SymbolFact,
    SymbolKind,
)

GRAMMAR = Grammar(tree_sitter_go.language())
Expression = list
UNKNOWN: Expression = ["?"]
PACKAGE = "package"
"""Alias of the import that holds the name in the package clause."""
IMPORT = "import"
"""Alias of an import that has none: it goes by the name of the package. Both are keywords."""
DOT = "."
GENERICS = "[]"
"""Binding with the names of the type parameters. Each has one for its constraint, as `[T]`."""
TYPE = "="
"""Binding with the type of a field, function or variable, or with what a type is defined as."""
ALIAS = "alias"
RECEIVER = "receiver"
EMBEDDED = "embedded"
"""Binding with an embedded type, of a field or of an interface."""

_NEW_VALUE = re.compile(rb"\bnew(?=\((?!\s*(?:\[|(?:map|struct|chan|interface|func)\b)))")
_STAND_IN = "nEw"
"""Go 1.26 allows `new(x + 1)`, where the grammar only takes a type. In a file that it cannot
read, `new` gets this name, which has the same length, and is read as any other function."""

_BASIC = {
    "int_literal": "int", "float_literal": "float64", "imaginary_literal": "complex128",
    "rune_literal": "rune", "interpreted_string_literal": "string", "raw_string_literal": "string",
    "true": "bool", "false": "bool", "iota": "int",
}
_TYPE_NODES = frozenset({
    "type_identifier", "qualified_type", "generic_type", "pointer_type", "slice_type", "array_type",
    "implicit_length_array_type", "map_type", "channel_type", "function_type", "struct_type",
    "interface_type", "parenthesized_type", "negated_type", "type_elem", "type_constraint",
})
_COMPARISONS = frozenset({"==", "!=", "<", ">", "<=", ">=", "&&", "||"})
_BLOCKS = frozenset({
    "block", "for_statement", "expression_case", "default_case", "communication_case",
    "expression_switch_statement", "select_statement",
})


def extract_go(source: bytes) -> FileFacts:
    return _Extractor(source).run()


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node and node.text else ""


def _basic(name: str) -> Expression:
    return ["t", ["N", name, []]]


def _of(node: Node | None) -> list[Node]:
    return [c for c in node.named_children if c.type != "comment"] if node else []


class _Extractor:
    def __init__(self, source: bytes) -> None:
        self.source = source
        self.facts = FileFacts()
        self.owner: int | None = None
        self.scopes: list[dict[str, int | str]] = []
        """Empty outside functions."""
        self.count = 0

    def run(self) -> FileFacts:
        root = Parser(GRAMMAR).parse(self.source).root_node
        if root.has_error:
            root = Parser(GRAMMAR).parse(_NEW_VALUE.sub(_STAND_IN.encode(), self.source)).root_node
        for node in root.named_children:
            self._visit(node)
        return self.facts

    # -- facts -------------------------------------------------------------

    def _bind(self, scope: int | None, variable: str, *values: object) -> None:
        written = tuple(json.dumps(v, separators=(",", ":"), ensure_ascii=False) for v in values)
        self.facts.bindings.append(BindingFact(scope, variable, written))

    def _use(self, kind: RefKind, name: str, receiver: Expression, node: Node) -> None:
        written = json.dumps(receiver, separators=(",", ":"), ensure_ascii=False)
        self.facts.refs.append(RefFact(kind, name, written, self.owner, node.start_point.row + 1))

    def _symbol(self, node: Node, kind: SymbolKind, name: str, shown: str, above: str = "") -> int:
        parent = self.owner
        if not above and parent is not None:
            above = self.facts.symbols[parent].qualname
        self.facts.symbols.append(SymbolFact(
            kind=kind, name=name, qualname=f"{above}.{name}" if above else name, parent=parent,
            start_line=node.start_point.row + 1, end_line=node.end_point.row + 1,
            start_byte=node.start_byte, end_byte=node.end_byte, signature=" ".join(shown.split()),
        ))
        return len(self.facts.symbols) - 1

    def _until(self, node: Node, end: Node | None) -> str:
        last = end.start_byte if end else node.end_byte
        return self.source[node.start_byte : last].decode("utf-8", "replace")

    def _inside(self, owner: int, work: Callable[[], None]) -> None:
        before, self.owner = self.owner, owner
        work()
        self.owner = before

    def _local(self, name: str, value: Expression) -> None:
        if name != "_" and self.scopes:  # none in code with syntax errors
            self.count += 1
            self.scopes[-1][name] = self.count
            self._bind(self.owner, str(self.count), value)

    # -- types -------------------------------------------------------------

    def _type(self, node: Node | None) -> Expression:
        """The type as an expression. Every type it names is a use."""
        if node is None:
            return ["N", "any", []]
        match node.type:
            case "type_identifier" | "identifier":
                held = self._held(_text(node))
                written = ["N", held[1] if held[0] == "n" else _text(node), []]
                self._use(RefKind.REFERENCE, _text(node), written, node)
                return written
            case "qualified_type":
                name = _text(node.child_by_field_name("name"))
                held = self._held(_text(node.child_by_field_name("package")))
                if held[0] == "v":  # `items[x.y](z)` is read as a type, but `x` is a variable
                    self._use(RefKind.ATTRIBUTE, name, ["f", held, name], node)
                    return ["N", "any", []]
                written = ["N", f"{_text(node.child_by_field_name('package'))}.{name}", []]
                self._use(RefKind.REFERENCE, name, written, node)
                return written
            case "generic_type":
                base = self._type(node.child_by_field_name("type"))
                given = [self._type(c) for c in _of(node.child_by_field_name("type_arguments"))]
                return [*base[:2], given]
            case "slice_type" | "array_type" | "implicit_length_array_type":
                self._visit(node.child_by_field_name("length"))
                return ["S", self._type(node.child_by_field_name("element"))]
            case "map_type":
                key = self._type(node.child_by_field_name("key"))
                return ["M", key, self._type(node.child_by_field_name("value"))]
            case "channel_type":
                return ["C", self._type(node.child_by_field_name("value"))]
            case "function_type":
                return self._signature(node)
            case "struct_type":
                return ["U", self._parts(node)]
            case "interface_type":
                parts = []
                for child in _of(node):
                    if child.type == "method_elem":
                        parts.append([_text(child.child_by_field_name("name")), self._signature(child)])
                    else:
                        self._type(child)
                return ["U", parts] if parts else ["N", "any", []]
            case "pointer_type" | "parenthesized_type" | "negated_type" | "type_elem" | "type_constraint":
                found = [self._type(child) for child in _of(node)]
                return found[0] if len(found) == 1 else ["N", "any", []]
        return ["N", "any", []]

    def _parts(self, node: Node) -> list:
        parts = []
        for field in _of(_of(node)[0]) if _of(node) else ():
            if field.type == "field_declaration":
                kind = self._type(field.child_by_field_name("type"))
                names = field.children_by_field_name("name")
                parts += [[_text(name), kind] for name in names] or [[_last(kind), kind]]
        return parts

    def _signature(self, node: Node, declare: bool = False) -> Expression:
        given, is_variadic = self._parameters(node.child_by_field_name("parameters"), declare)
        result = node.child_by_field_name("result")
        if result and result.type == "parameter_list":
            returned, _ = self._parameters(result, declare)
        else:
            returned = [self._type(result)] if result else []
        return ["F", given, returned, is_variadic]

    def _parameters(self, node: Node | None, declare: bool) -> tuple[list, bool]:
        kinds, is_variadic = [], False
        for one in _of(node):
            kind = self._type(one.child_by_field_name("type"))
            if one.type == "variadic_parameter_declaration":
                kind, is_variadic = ["S", kind], True
            names = one.children_by_field_name("name")
            kinds += [kind] * max(len(names), 1)
            if declare:
                for name in names:
                    self._local(_text(name), ["t", kind])
        return kinds, is_variadic

    def _generics(self, owner: int, node: Node | None) -> None:
        names = []
        for one in _of(node):
            kind = self._type(one.child_by_field_name("type"))
            for name in one.children_by_field_name("name"):
                names.append(_text(name))
                self._bind(owner, f"[{_text(name)}]", kind)
        if names:
            self._bind(owner, GENERICS, *names)

    # -- declarations ------------------------------------------------------

    def _on_package_clause(self, node: Node) -> Expression:
        self.facts.imports.append(ImportFact(PACKAGE, _text(_of(node)[0]), None))
        return UNKNOWN

    def _on_import_spec(self, node: Node) -> Expression:
        path = _text(node.child_by_field_name("path")).strip('"`')
        name = _text(node.child_by_field_name("name"))
        self.facts.imports.append(ImportFact(name or IMPORT, path, None))
        return UNKNOWN

    def _on_function_declaration(self, node: Node) -> Expression:
        name = _text(node.child_by_field_name("name"))
        body = node.child_by_field_name("body")
        kind, above = SymbolKind.FUNCTION, ""
        receiver = next(iter(_of(node.child_by_field_name("receiver"))), None)
        if receiver:
            kind = SymbolKind.METHOD
            above = _receiver(receiver.child_by_field_name("type"))
        owner = self._symbol(node, kind, name, self._until(node, body), above)

        def inner() -> None:
            self.scopes = [{}]
            if receiver:
                written = self._type(receiver.child_by_field_name("type"))
                self._bind(owner, RECEIVER, written)
                for held in receiver.children_by_field_name("name"):
                    self._local(_text(held), ["t", written])
            self._generics(owner, node.child_by_field_name("type_parameters"))
            self._bind(owner, TYPE, ["t", self._signature(node, declare=True)])
            self._visit_all(body)
            self.scopes = []

        self._inside(owner, inner)
        return UNKNOWN

    _on_method_declaration = _on_function_declaration

    def _on_type_spec(self, node: Node) -> Expression:
        kind = node.child_by_field_name("type")
        is_open = kind is not None and kind.type in {"struct_type", "interface_type"}
        shown = self._until(node, None)
        if is_open:
            shown = shown.partition("{")[0]
        name = _text(node.child_by_field_name("name"))
        if self.scopes:
            self.scopes[-1][name] = f"{name}:{node.start_point.row + 1}"
        owner = self._symbol(node, SymbolKind.CLASS, name, f"type {shown}")

        def inner() -> None:
            self._generics(owner, node.child_by_field_name("type_parameters"))
            if kind and kind.type == "struct_type":
                for field in _of(_of(kind)[0]) if _of(kind) else ():
                    if field.type == "field_declaration":
                        self._field(field)
            elif kind and kind.type == "interface_type":
                for child in _of(kind):
                    if child.type == "method_elem":
                        name = _text(child.child_by_field_name("name"))
                        method = self._symbol(child, SymbolKind.METHOD, name, self._until(child, None))
                        self._inside(
                            method, lambda m=method, c=child: self._bind(m, TYPE, ["t", self._signature(c)])
                        )
                    else:
                        self._bind(owner, EMBEDDED, self._type(child))
            else:
                self._bind(owner, ALIAS if node.type == "type_alias" else TYPE, ["t", self._type(kind)])

        self._inside(owner, inner)
        return UNKNOWN

    _on_type_alias = _on_type_spec

    def _field(self, node: Node) -> None:
        kind = node.child_by_field_name("type")
        names = [(_text(name), name) for name in node.children_by_field_name("name")]
        is_embedded = not names
        for name, place in names or [(_receiver(kind).rpartition(".")[2], node)]:
            shown = f"{name} {_text(kind)}" if names else _text(kind)
            owner = self._symbol(place, SymbolKind.VARIABLE, name, shown.partition("{")[0])

            def inner(owner: int = owner) -> None:
                written = self._type(kind)
                self._bind(owner, TYPE, ["t", written])
                if is_embedded:
                    self._bind(owner, EMBEDDED, written)

            self._inside(owner, inner)

    def _on_const_declaration(self, node: Node) -> Expression:
        before: Expression | None = None
        for spec in _of(node):
            if spec.type == "const_spec":
                if spec.child_by_field_name("value"):
                    before = None
                before = self._variables(spec, before)
        return UNKNOWN

    def _on_var_spec(self, node: Node) -> Expression:
        self._variables(node, None)
        return UNKNOWN

    def _variables(self, node: Node, repeated: Expression | None) -> Expression | None:
        """`var a, b T = x, y`, inside and outside of functions. Returns the type, if it is written."""
        nodes = [n for n in node.children_by_field_name("name") if n.is_named]  # commas are not
        names = [_text(name) for name in nodes]
        values = _of(node.child_by_field_name("value"))
        written = node.child_by_field_name("type")
        if self.scopes:
            held = ["t", self._type(written)] if written else repeated
            found = [self._visit(value) for value in values]
            for index, name in enumerate(names):
                self._local(name, held or _part(found, index, len(names)))
            return held
        kind = repeated
        shown = " ".join(self._until(node, None).split())
        for index, (name, place) in enumerate(zip(names, nodes, strict=False)):
            owner = self._symbol(place, SymbolKind.VARIABLE, name, shown.partition("{")[0])

            def inner(index: int = index, owner: int = owner) -> None:
                nonlocal kind
                if written:
                    kind = ["t", self._type(written)]
                self.scopes = [{}]
                if len(values) == len(names):
                    value = self._visit(values[index])
                else:
                    found = [self._visit(v) for v in values] if index == 0 or len(values) == 1 else []
                    value = _part(found, index, len(names))
                self.scopes = []
                self._bind(owner, TYPE, kind or value)

            self._inside(owner, inner)
        return kind

    # -- statements --------------------------------------------------------

    def _visit_all(self, node: Node | None) -> None:
        for child in node.named_children if node else ():
            self._visit(child)

    def _visit(self, node: Node | None) -> Expression:
        """Records what the node uses. Returns what it is, for an expression."""
        if node is None:
            return UNKNOWN
        if node.type in _BASIC:
            return _basic(_BASIC[node.type])
        if node.type == "generic_type":
            return self._instance(node, RefKind.VALUE)
        if node.type in _TYPE_NODES:
            return ["t", self._type(node)]
        if node.type in _BLOCKS:
            self.scopes.append({})
            self._visit_all(node)
            self.scopes.pop()
        elif handler := getattr(self, f"_on_{node.type}", None):
            return handler(node)
        else:
            self._visit_all(node)
        return UNKNOWN

    def _on_if_statement(self, node: Node) -> Expression:
        self.scopes.append({})
        self._visit_all(node)
        self.scopes.pop()
        return UNKNOWN

    def _on_labeled_statement(self, node: Node) -> Expression:
        for child in _of(node)[1:]:
            self._visit(child)
        return UNKNOWN

    def _on_short_var_declaration(self, node: Node) -> Expression:
        names = _of(node.child_by_field_name("left"))
        found = [self._visit(value) for value in _of(node.child_by_field_name("right"))]
        for index, name in enumerate(names):
            if not self.scopes or _text(name) not in self.scopes[-1]:  # otherwise it is an assignment
                self._local(_text(name), _part(found, index, len(names)))
        return UNKNOWN

    def _on_range_clause(self, node: Node) -> Expression:
        value = self._visit(node.child_by_field_name("right"))
        left = node.child_by_field_name("left")
        is_new = any(c.type == ":=" for c in node.children)
        for index, name in enumerate(_of(left)):
            if is_new:
                self._local(_text(name), ["o", value, index])
            else:
                self._visit(name)
        return UNKNOWN

    def _on_receive_statement(self, node: Node) -> Expression:
        value = self._visit(node.child_by_field_name("right"))
        names = _of(node.child_by_field_name("left"))
        is_new = any(c.type == ":=" for c in node.children)
        for index, name in enumerate(names):
            if is_new:
                self._local(_text(name), _part([value], index, len(names)))
            else:
                self._visit(name)
        return UNKNOWN

    def _on_type_switch_statement(self, node: Node) -> Expression:
        self.scopes.append({})
        self._visit(node.child_by_field_name("initializer"))
        value = self._visit(node.child_by_field_name("value"))
        alias = node.child_by_field_name("alias")
        for case in _of(node):
            if case.type not in {"type_case", "default_case"}:
                continue
            self.scopes.append({})
            kinds = case.children_by_field_name("type")
            types = [self._type(kind) for kind in kinds if kind.is_named]
            if alias:
                self._local(_text(alias), ["t", types[0]] if len(types) == 1 else value)
            for child in _of(case):
                if child not in kinds:
                    self._visit(child)
            self.scopes.pop()
        self.scopes.pop()
        return UNKNOWN

    # -- expressions -------------------------------------------------------

    def _on_identifier(self, node: Node) -> Expression:
        name = _text(node)
        found = self._held(name)
        if found[0] == "n" and name != "_":
            self._use(RefKind.VALUE, name, found, node)
        return found

    def _held(self, name: str) -> Expression:
        for scope in reversed(self.scopes):
            if name in scope:
                return ["v" if isinstance(scope[name], int) else "n", scope[name]]
        return ["n", name]

    def _on_nil(self, node: Node) -> Expression:
        return UNKNOWN

    def _on_parenthesized_expression(self, node: Node) -> Expression:
        return self._visit(_of(node)[0]) if _of(node) else UNKNOWN

    def _on_selector_expression(self, node: Node) -> Expression:
        return self._selector(node, RefKind.ATTRIBUTE)

    def _selector(self, node: Node, kind: RefKind) -> Expression:
        field = node.child_by_field_name("field")
        value = ["f", self._visit(node.child_by_field_name("operand")), _text(field)]
        self._use(kind, _text(field), value, field or node)
        return value

    def _on_call_expression(self, node: Node) -> Expression:
        called = node.child_by_field_name("function")
        while called and called.type == "parenthesized_expression" and _of(called):
            called = _of(called)[0]
        inner = called.child_by_field_name("operand") if called and called.type == "index_expression" else None
        value = self._called(inner or called)
        if inner and called:
            index = called.child_by_field_name("index")
            is_value = value[0] == "v" or value[0] == "f" and index and index.type != "identifier"
            value = ["i", value] if is_value else ["g", value, [self._argument(index)]]
        if written := node.child_by_field_name("type_arguments"):
            value = ["g", value, [self._type(c) for c in _of(written)]]
        given = [self._visit(argument) for argument in _of(node.child_by_field_name("arguments"))]
        return ["c", value, given]

    def _called(self, node: Node | None) -> Expression:
        if node and node.type == "selector_expression":
            return self._selector(node, RefKind.CALL)
        if node and node.type == "identifier":
            name = "new" if _text(node) == _STAND_IN else _text(node)
            found = self._held(name)
            if found[0] == "n":
                self._use(RefKind.CALL, name, found, node)
            return found
        return self._visit(node)

    def _argument(self, node: Node | None) -> Expression:
        """`F[Item](x)` is read as an index, so the type is an expression."""
        value = self._visit(node)
        match value:
            case ["n", name]:
                return ["N", name, []]
            case ["f", ["n", package], name]:
                return ["N", f"{package}.{name}", []]
            case ["t", kind]:
                return kind
        return ["N", "any", []]

    def _on_type_conversion_expression(self, node: Node) -> Expression:
        written = node.child_by_field_name("type")
        if written and written.type == "generic_type":
            kind = self._instance(written, RefKind.CALL)
        else:
            kind = ["t", self._type(written)]
        return ["c", kind, [self._visit(node.child_by_field_name("operand"))]]

    def _on_type_instantiation_expression(self, node: Node) -> Expression:
        first, *rest = _of(node)
        return ["g", self._visit(first), [self._type(c) for c in rest]]

    def _instance(self, node: Node, kind: RefKind) -> Expression:
        """`F[A, B]`, which is read as a type. It can be a function, and an item if `F` is a variable."""
        base = node.child_by_field_name("type")
        given = [self._type(c) for c in _of(node.child_by_field_name("type_arguments"))]
        if base and base.type == "qualified_type":
            name = _text(base.child_by_field_name("name"))
            before = self._held(_text(base.child_by_field_name("package")))
            value = ["f", before, name]
        else:
            name, before = _text(base), UNKNOWN
            value = self._held(name)
        if value[0] != "v":
            self._use(kind, name, value, node)
        return ["i", value] if "v" in {value[0], before[0]} else ["g", value, given]

    def _on_index_expression(self, node: Node) -> Expression:
        value = self._visit(node.child_by_field_name("operand"))
        self._visit(node.child_by_field_name("index"))
        return ["i", value]

    def _on_slice_expression(self, node: Node) -> Expression:
        value = self._visit(node.child_by_field_name("operand"))
        for child in _of(node)[1:]:
            self._visit(child)
        return value

    def _on_variadic_argument(self, node: Node) -> Expression:
        return ["i", self._visit(_of(node)[0])]

    def _on_type_assertion_expression(self, node: Node) -> Expression:
        self._visit(node.child_by_field_name("operand"))
        return ["t", self._type(node.child_by_field_name("type"))]

    def _on_unary_expression(self, node: Node) -> Expression:
        value = self._visit(node.child_by_field_name("operand"))
        operator = _text(node.child_by_field_name("operator"))
        return ["i", value] if operator == "<-" else _basic("bool") if operator == "!" else value

    def _on_binary_expression(self, node: Node) -> Expression:
        left = self._visit(node.child_by_field_name("left"))
        right = self._visit(node.child_by_field_name("right"))
        if _text(node.child_by_field_name("operator")) in _COMPARISONS:
            return _basic("bool")
        return ["b", left, right]

    def _on_func_literal(self, node: Node) -> Expression:
        self.scopes.append({})
        kind = self._signature(node, declare=True)
        self._visit_all(node.child_by_field_name("body"))
        self.scopes.pop()
        return ["t", kind]

    def _on_composite_literal(self, node: Node) -> Expression:
        kind = ["t", self._type(node.child_by_field_name("type"))]
        self._literal(node.child_by_field_name("body"), kind)
        return kind

    def _literal(self, node: Node | None, kind: Expression) -> None:
        for child in _of(node):
            if child.type == "keyed_element":
                key = next(iter(_of(child.child_by_field_name("key"))), None)
                if key and key.type == "identifier":
                    name = _text(key)
                    self._use(RefKind.ATTRIBUTE, name, ["k", kind, self._held(name)], key)
                else:
                    self._element(key, ["K", kind])
                child = child.child_by_field_name("value") or child
            self._element(next(iter(_of(child)), None), ["i", kind])

    def _element(self, node: Node | None, kind: Expression) -> None:
        if node and node.type == "literal_value":
            self._literal(node, kind)
        else:
            self._visit(node)


def _part(values: list[Expression], index: int, count: int) -> Expression:
    if len(values) == count:
        return values[index]
    return ["r", values[0], index] if values else UNKNOWN


def _receiver(node: Node | None) -> str:
    """The name of a type without pointer and arguments."""
    while node and node.type in {"pointer_type", "parenthesized_type", "generic_type"}:
        node = node.child_by_field_name("type") or next(iter(_of(node)), None)
    return _text(node)


def _last(kind: Expression) -> str:
    return kind[1].rpartition(".")[2] if kind[0] == "N" else "_"
