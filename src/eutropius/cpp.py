"""Facts of one C or C++ file, written by a person or by a decompiler.

Like the one for Rust, this extractor knows the scopes of a function, gives every local variable
its own number, and records what stands before a call as an expression that `cpp_types` evaluates.

    ["v", 7]          local variable 7
    ["s"]             this
    ["p", "a::B"]     a name
    ["t", "Item<T>"]  a value of that type, or a pointer to one
    ["f", x, "name"]  field of x
    ["m", x, "name", args]  method of x
    ["c", "a::b", args]     call of a function, or a new value of a type
    ["l", x]          what is inside x: `x[0]`, `*x`, an item of a loop over x
    ["?"]             unknown
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections.abc import Callable, Iterable

import tree_sitter_cpp
from tree_sitter import Language as Grammar
from tree_sitter import Node, Parser

from .cpp_repair import repair
from .model import (
    DECLARED,
    INDIRECT,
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

GRAMMAR = Grammar(tree_sitter_cpp.language())
Expression = list
UNKNOWN: Expression = ["?"]
PARAMETERS = "()"
"""Binding that holds the types of the parameters, `...` for any number, `=` before optional ones."""
GENERICS = "<>"
USING = "using"
"""Alias of the namespaces that `using namespace` opens."""
TEXT_CHARS = 60

_NOTATION = [
    # IDA: `foo@<rax>(int a1@<ecx>)`. Calling conventions, which say nothing about relations.
    re.compile(rb"@<[^>\n]*>|\b__(?:cdecl|stdcall|fastcall|thiscall|vectorcall|usercall|userpurge|noreturn|spoils<[^>\n]*>|hidden|return_ptr|struct_ptr)\b"),
    # Headers: `class EXPORT Shape {`
    re.compile(rb"(?<=class|truct)\s+[A-Z][A-Z\d_]{2,}(?:\([^()\n]*\))?(?=\s+\w+(?:\s+final)?\s*[:{])"),
]
_MACRO = re.compile(
    # `static EXPORT void f()`, `EXPORT template <...>`: a macro and then a whole declaration
    rb"\b[A-Z][A-Z\d_]{2,}\b(?=\s+(?!operator\b)[A-Za-z_][\w:]*(?:<[^;{}()]*>)?[\s*&]+[A-Za-z_])"
    # `int WINAPI main(`: a type, a macro, a function
    rb"|(?<=[\w*&>]\s)(?<!const\s)(?<!static\s)(?<!extern\s)(?<!inline\s)(?<!return\s)(?<!constexpr\s)"
    rb"(?<!struct\s)(?<!class\s)(?<!union\s)(?<!enum\s)(?<!new\s)(?<!virtual\s)(?<!volatile\s)"
    rb"[A-Z][A-Z\d_]{2,}(?=\s+[\w:~]+\s*\()"
)
_QUOTED = re.compile(rb"(?<!')`[^`'\n]*(?:`[^`'\n]*'[^`'\n]*)*'")
"""IDA: names such as `vtable for'Shape and Shape::`vftable'."""
_ALONE = re.compile(rb"^[A-Z][A-Z\d_]{2,}(?=[ \t]*\r?$)", re.MULTILINE)
"""A macro that has a line for itself, such as `BEGIN_NAMESPACE`."""
_WRAPPED = re.compile(rb"^([A-Z][A-Z\d_]{2,}\()([\w:*&< >]+)\)(?=\s*\w+\s*\()", re.MULTILINE)
"""`API(int) f(`: a macro around the type."""
_BRANCH = re.compile(rb"\b(if\s+)([A-Z][A-Z\d_]+)(?=\s*\()")
_CLASS = re.compile(rb"\b(?:class|struct)\s+(\w+)(?=[^;()=]*\{)")
_TEMPLATE = re.compile(rb"\btemplate\s*<")
_CONDITION = re.compile(rb"(?<![\w:])[A-Z][A-Z\d_]{5,}\(")
_ARRAYS = {
    # Ghidra: `f(char (*x) [32])`, `(char [16])x`, `KERNEL32.DLL::Sleep`
    re.compile(rb"(?<=\w )(?<!return )\(\*(\w+)\) ?\[\d+\](?=[,);])"): rb"*\1",
    re.compile(rb"^(\w+) \(\*\) \[\d+\](?= \w+\()", re.MULTILINE): rb"\1 *",
    re.compile(rb"\((\w+) +\[\d+\]\)"): rb"(\1*)",
    # IDA: `__int64`
    re.compile(rb"\b__int(?:64|32|16)\b"): rb"int",
    re.compile(rb"\b__int8\b"): rb"char",
    re.compile(rb"\b(\w+)\.(DLL|dll)(?=::)"): rb"\1_\2",
}
_SEQUENCE = re.compile(rb"\(\w+ = [^;\n]*, ")
_BRACKETS = re.compile(rb"""//[^\n]*|/\*.*?\*/|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)+'|[();{]|,[ ]|,\r?\n[ ]{2}""", re.DOTALL)
_DIRECTIVE = re.compile(rb"\s*#\s*(if|el|end)")
_QUOTES = re.compile(rb"""//.*|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)+'""")
_OPENER = re.compile(rb"^[ \t]*#[ \t]*define[ \t]+(\w+)[ \t]+([^\n]*\bnamespace\b[^\n]*\{|[} \t]*\}[} \t]*)\r?$", re.MULTILINE)
"""Macros that open or close namespaces."""
_SPACES = re.compile(
    rb"""^[ \t]*\#(?:[^\n\\]|\\.)*|//[^\n]*|/\*.*?\*/|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)+'|"""
    rb"""\b(?P<inline>inline\s+)?namespace(?P<name>\s+[\w:]+)?\s*\{|[{}]""",
    re.DOTALL | re.MULTILINE,
)
_WORD = re.compile(r"[A-Za-z_]\w*")


def normalize(source: bytes) -> bytes:
    """Notation of decompilers as plain C++ of the same length, so that positions stay true."""
    for pattern in _NOTATION:
        source = pattern.sub(lambda m: re.sub(rb"[^\n]", b" ", m[0]), source)
    source = b"\n".join(
        line if line.lstrip().startswith((b"#", b"//", b"*")) or b'"' in line
        else _MACRO.sub(lambda m: b" " * len(m[0]), line)
        for line in _ALONE.sub(lambda m: b" " * len(m[0]), source).split(b"\n")
    )
    source = _WRAPPED.sub(lambda m: b" " * len(m[1]) + m[2] + b" ", source)
    source = _BRANCH.sub(lambda m: m[1] + b" " * len(m[2]), source)
    classes = b"|".join(sorted(set(_CLASS.findall(source))))
    if classes:
        maker = rb"\b[A-Z][A-Z\d_]{2,}(?=[ \t]+(?:operator\b|~?(?:%s)\())" % classes
        source = re.sub(maker, lambda m: b" " * len(m[0]), source)
    source = _one_branch(_conditions(source))
    if _SEQUENCE.search(source):
        source = _sequences(source)
    if b"`" in source:
        source = _QUOTED.sub(lambda m: re.sub(rb"\W", b"_", m[0]), source)
    for pattern, plain in _ARRAYS.items():
        source = pattern.sub(lambda m, plain=plain: m.expand(plain).ljust(len(m[0])), source)
    return source.replace(b"operator.new", b"operator_new").replace(b"operator.delete", b"operator_delete")


def _conditions(source: bytes) -> bytes:
    """`template <class T, ENABLE_IF(x)>`: a macro that stands for a parameter becomes one."""
    pieces: list[bytes] = []
    done = 0
    for header in _TEMPLATE.finditer(source):
        angles, rounds, at = 1, 0, header.end()
        while angles and at < len(source) and source[at] not in b";{":
            match source[at : at + 1]:
                case b"(":
                    rounds += 1
                case b")":
                    rounds -= 1
                case b"<" if not rounds:
                    angles += 1
                case b">" if not rounds and source[at - 1 : at] != b"-":
                    angles -= 1
                case _ if not rounds and (macro := _CONDITION.match(source, at)) and at >= done:
                    pieces += source[done:at], b"int =".ljust(len(macro[0]) - 1), b"("
                    done = at = macro.end()
                    rounds += 1
                    continue
            at += 1
    return b"".join([*pieces, source[done:]])


def _one_branch(source: bytes) -> bytes:
    """`#if`, `if (a) {`, `#else`, `if (b) {`, `#endif`: two openings for one end. Keep the first."""
    lines = source.split(b"\n")
    balances: list[list[int]] = []
    """For every open `#if`: braces opened minus closed, in each branch."""
    starts: list[list[int]] = []
    for number, line in enumerate(lines):
        if not (directive := _DIRECTIVE.match(line)):
            if balances:
                plain = _QUOTES.sub(b"", line)
                balances[-1][-1] += plain.count(b"{") - plain.count(b"}")
            continue
        if directive[1] == b"if":
            balances.append([0])
            starts.append([number])
        elif balances and directive[1] == b"el":
            balances[-1].append(0)
            starts[-1].append(number)
        elif balances:
            balance = balances.pop()
            begins = [*starts.pop(), number]
            if len(balance) > 1 and any(balance):
                for first, last in zip(begins[1:], begins[2:], strict=False):
                    for inside in range(first + 1, last):
                        lines[inside] = re.sub(rb"[^\r]", b" ", lines[inside])
            if balances:
                balances[-1][-1] += balance[0]
    return b"\n".join(lines)


def _sequences(source: bytes) -> bytes:
    """`(x = f(), x != 0)` as `(x = f()&& x != 0)`, which the grammar understands."""
    written = bytearray(source)
    groups: list[bool] = []
    for token in _BRACKETS.finditer(source):
        match token[0]:
            case b"(":
                before = source[max(token.start() - 12, 0) : token.start()].rstrip()
                is_call = before[-1:] in {b")", b"]", b">"} or before[-1:].isalnum() or before[-1:] == b"_"
                groups.append(not is_call or before.endswith((b" if", b"while", b"return")))
            case b")" if groups:
                groups.pop()
            case comma if comma[:1] == b"," and groups and groups[-1]:
                end = token.end()
                written[token.start()] = ord(" ")
                written[end - 2 : end] = b"&&"
            case b";" | b"{":
                groups.clear()
    return bytes(written)


def text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node and node.text else ""


def encode(value: Expression) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).replace(" ", "")


def extract_cpp(source: bytes) -> FileFacts:
    parser = Parser(GRAMMAR)
    plain = repair(normalize(source), parser)
    return CppExtractor(source, find_spaces(_one_branch(source))).run(parser.parse(plain).root_node)


def find_spaces(source: bytes) -> list[tuple[int, tuple[str, ...]]]:
    """Where which namespace begins. Counts braces, so it survives code that does not parse."""
    found: list[tuple[int, tuple[str, ...]]] = [(0, ())]
    opened: list[tuple[str, ...] | None] = []
    macros: dict[bytes, bytes] = {}
    for name, value in _OPENER.findall(source):  # `#define BEGIN namespace fmt {`
        macros.setdefault(name, value)
    tokens = _SPACES
    if macros:
        names = b"|".join(sorted(macros))
        tokens = re.compile(_SPACES.pattern + rb"|^[ \t]*(?P<macro>%s)\b" % names, _SPACES.flags | re.MULTILINE)
    pending = list(reversed([(token, token.end()) for token in tokens.finditer(source)]))
    while pending:
        token, end = pending.pop()
        path = found[-1][1]
        if macros and (macro := token.groupdict().get("macro")):
            pending += reversed([(inner, end) for inner in _SPACES.finditer(macros[macro])])
        elif token[0] == b"{":
            opened.append(None)
        elif token[0] == b"}":
            if opened and (before := opened.pop()) is not None:
                found.append((end, before))
        elif token[0].endswith(b"{") and b"namespace" in token[0]:
            opened.append(path)
            name = (token["name"] or b"").decode("utf-8", "replace").strip()
            found.append((end, path if token["inline"] else (*path, *split_path(name))))
    return found

class CppExtractor:
    def __init__(self, source: bytes, spaces: list[tuple[int, tuple[str, ...]]]) -> None:
        self.source = source
        self.spaces = spaces
        self.facts = FileFacts()
        self.scope: int | None = None
        self.path: tuple[str, ...] = ()
        self.locals: list[dict[str, int]] = []
        self.generics: list[set[str]] = []
        self.variables = 0
        self.handlers: dict[str, Callable[[Node], Expression]] = {
            "preproc_include": self.include,
            "preproc_def": self.define,
            "preproc_function_def": self.define,
            "namespace_definition": self.namespace,
            "template_declaration": self.template,
            "class_specifier": self.record,
            "struct_specifier": self.record,
            "union_specifier": self.record,
            "enum_specifier": self.enum,
            "function_definition": self.function,
            "declaration": self.declaration,
            "field_declaration": self.declaration,
            "type_definition": self.typedef,
            "alias_declaration": self.alias,
            "using_declaration": self.using,
            "friend_declaration": self.friend,
            "number_literal": self.number,
            "binary_expression": self.operation,
            "unary_expression": self.operation,
            "true": lambda _: ["t", "bool"],
            "false": lambda _: ["t", "bool"],
            "compound_statement": self.block,
            "for_statement": self.block,
            "if_statement": self.block,
            "while_statement": self.block,
            "for_range_loop": self.loop,
            "lambda_expression": self.lambda_,
            "catch_clause": self.catch,
            "identifier": self.name,
            "qualified_identifier": self.name,
            "template_function": self.name,
            "this": lambda _: ["s"],
            "call_expression": self.call,
            "new_expression": self.new,
            "field_expression": self.field,
            "cast_expression": self.cast,
            "compound_literal_expression": self.cast,
            "subscript_expression": self.element,
            "pointer_expression": self.pointer,
            "parenthesized_expression": self.same,
            "conditional_expression": self.conditional,
            "assignment_expression": self.assignment,
            "string_literal": self.string,
            "field_initializer": self.initializer,
            "type_descriptor": lambda n: ["t", self.type(n)],
            "type_identifier": lambda n: ["t", self.type(n)],
            "template_type": lambda n: ["t", self.type(n)],
        }

    def run(self, root: Node) -> FileFacts:
        self.visit(root)
        return self.facts

    # -- walking -----------------------------------------------------------

    def visit(self, node: Node | None) -> Expression:
        if node is None:
            return UNKNOWN
        if self.scope is None:
            place = bisect_right(self.spaces, node.start_byte, key=lambda space: space[0])
            self.path = self.spaces[place - 1][1]
        if handler := self.handlers.get(node.type):
            return handler(node)
        for child in node.named_children:
            self.visit(child)
        return UNKNOWN

    def nothing(self, _: Node) -> Expression:
        return UNKNOWN

    def within(self, scope: int | None, nodes: Iterable[Node | None]) -> None:
        outer, self.scope = self.scope, scope
        for node in nodes:
            self.visit(node)
        self.scope = outer

    def block(self, node: Node) -> Expression:
        self.locals.append({})
        for child in node.named_children:
            self.visit(child)
        self.locals.pop()
        return UNKNOWN

    # -- facts -------------------------------------------------------------

    def add_symbol(
        self, kind: SymbolKind, path: tuple[str, ...], node: Node, body: Node | None = None,
        *, prefix: str = "",
    ) -> int:
        end = body.start_byte if body else node.end_byte
        head = self.source[node.start_byte : end].decode("utf-8", "replace")
        self.facts.symbols.append(
            SymbolFact(
                kind=kind,
                name=path[-1],
                qualname=".".join(filter(None, path)),
                parent=self.scope,
                start_line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
                start_byte=node.start_byte,
                end_byte=node.end_byte,
                signature=prefix + " ".join(head.split()).rstrip("{; "),
            )
        )
        return len(self.facts.symbols) - 1

    def bind(self, scope: int | None, variable: str, value: str) -> None:
        if value:
            self.facts.bindings.append(BindingFact(scope, variable, (value,)))

    def ref(self, kind: RefKind, name: str, receiver: str | None, node: Node) -> None:
        line = node.start_point[0] + 1
        self.facts.refs.append(RefFact(kind, name, receiver, self.scope, line))

    def declare(self, name: str, value: Expression) -> None:
        self.variables += 1
        if not self.locals:
            self.locals.append({})
        self.locals[-1][name] = self.variables
        if value[0] != "?":
            self.bind(self.scope, f"v{self.variables}", encode(value))

    @property
    def in_function(self) -> bool:
        kinds = {SymbolKind.FUNCTION, SymbolKind.METHOD}
        return self.scope is not None and self.facts.symbols[self.scope].kind in kinds

    # -- items -------------------------------------------------------------

    def include(self, node: Node) -> Expression:
        written = text(node.child_by_field_name("path")).strip('<>"')
        self.facts.imports.append(ImportFact(STAR, written, STAR))
        return UNKNOWN

    def define(self, node: Node) -> Expression:
        name = text(node.child_by_field_name("name"))
        value = node.child_by_field_name("value")
        if not value:
            return UNKNOWN  # an include guard, or a switch
        parameters = set(_WORD.findall(text(node.child_by_field_name("parameters"))))
        symbol = self.add_symbol(SymbolKind.FUNCTION, (name,), node)
        outer, self.scope = self.scope, symbol
        for word in dict.fromkeys(_WORD.findall(re.sub(r'"(?:[^"\\]|\\.)*"', "", text(value)))):
            if word not in parameters:
                self.ref(RefKind.VALUE, word, None, node)
        self.scope = outer
        return UNKNOWN

    def namespace(self, node: Node) -> Expression:
        self.visit(node.child_by_field_name("body"))
        return UNKNOWN

    def using(self, node: Node) -> Expression:
        path = self.plain(node.named_children[0]) if node.named_children else ""
        if any(c.type == "namespace" for c in node.children):
            self.facts.imports.append(ImportFact(USING, path, None))
        elif "::" in path and not (self.scope is not None and self.facts.symbols[self.scope].kind is SymbolKind.CLASS):
            symbol = self.add_symbol(SymbolKind.TYPE, (*self.path, path.rpartition("::")[2]), node)
            self.bind(symbol, RETURN, path)
        return UNKNOWN

    def friend(self, node: Node) -> Expression:
        for child in node.named_children:
            if child.type in {"function_definition", "declaration"}:
                self.visit(child)
            else:
                self.type(child)
        return UNKNOWN

    @staticmethod
    def number(node: Node) -> Expression:
        written = text(node).lower()
        if written.startswith("0x") or not re.search(r"[.ef]", written):
            return ["t", "int"] if written.isdigit() else UNKNOWN
        return ["t", "float" if written.endswith("f") else "double"]

    def operation(self, node: Node) -> Expression:
        for child in node.named_children:
            self.visit(child)
        sign = text(node.child_by_field_name("operator"))
        return ["t", "bool"] if sign in {"==", "!=", "<", ">", "<=", ">=", "&&", "||", "!"} else UNKNOWN

    def template(self, node: Node) -> Expression:
        parameters = node.child_by_field_name("parameters")
        names: set[str] = set()
        for p in parameters.named_children if parameters else ():
            words = [text(c) for c in p.named_children if c.type in {"type_identifier", "identifier"}]
            names.update(words[-1:] if p.type.endswith("parameter_declaration") and "type" not in p.type else words[:1])
        self.generics.append(names)
        first = len(self.facts.symbols)
        for child in node.named_children:
            if child != parameters:
                self.visit(child)
        for p in parameters.named_children if parameters else ():
            scope = first if first < len(self.facts.symbols) else self.scope
            self.within(scope, p.named_children if p.type.startswith("optional") else p.named_children[1:])
        self.generics.pop()
        return UNKNOWN

    def record(self, node: Node) -> Expression:
        name, body = node.child_by_field_name("name"), node.child_by_field_name("body")
        if body is None:
            around = node.parent
            is_alone = around is not None and around.type in {
                "template_declaration", "translation_unit", "declaration_list",
            }
            if name and is_alone:  # `template <class T> struct Seq;` says what `Seq` is
                self.add_symbol(SymbolKind.CLASS, (*self.path, self.plain(name)), node, prefix=DECLARED)
                return UNKNOWN
            return ["t", self.type(name)] if name else UNKNOWN
        written = self.plain(name) if name else ""
        outer = self.path, self.scope, self.locals
        path = (*self.path, *written.split("::")) if written else (*self.path, "(unnamed)")
        symbol = self.add_symbol(SymbolKind.CLASS, path, node, body)
        self.path, self.scope, self.locals = path, symbol, []
        if name:
            self.template_arguments(name)
        if self.generics:
            self.bind(symbol, GENERICS, ",".join(sorted(self.generics[-1])))
        for clause in node.named_children:
            if clause.type == "base_class_clause":
                for base in clause.named_children:
                    if base.type in {"type_identifier", "qualified_identifier", "template_type"}:
                        written = self.type(base).partition("<")[0]
                        before, _, last = written.rpartition("::")
                        self.ref(RefKind.INHERIT, last, before or None, base)
        self.visit(body)
        self.path, self.scope, self.locals = outer
        return ["t", "::".join(filter(None, path))]

    def enum(self, node: Node) -> Expression:
        name, body = node.child_by_field_name("name"), node.child_by_field_name("body")
        if body is None:
            return ["t", self.type(name)] if name else UNKNOWN
        path = (*self.path, *(self.plain(name).split("::") if name else ("(unnamed)",)))
        symbol = self.add_symbol(SymbolKind.CLASS, path, node, body)
        outer, self.scope = self.scope, symbol
        for item in body.named_children:
            if item.type == "enumerator":
                constant = text(item.child_by_field_name("name"))
                self.add_symbol(SymbolKind.VARIABLE, (*path, constant), item)
                self.visit(item.child_by_field_name("value"))
        self.scope = outer
        return ["t", "::".join(filter(None, path))]

    def typedef(self, node: Node) -> Expression:
        written = node.child_by_field_name("type")
        has_body = written is not None and written.child_by_field_name("body") is not None
        kind = self.type(written, silent=not has_body)
        for declarator in node.children_by_field_name("declarator"):
            name = self.declared(declarator)
            if name and name != kind:
                symbol = self.add_symbol(SymbolKind.TYPE, (*self.path, name), node)
                outer, self.scope = self.scope, symbol
                self.bind(symbol, RETURN, kind)
                if not has_body:
                    self.type(written)
                self.scope = outer
        return UNKNOWN

    def alias(self, node: Node) -> Expression:
        name = text(node.child_by_field_name("name"))
        symbol = self.add_symbol(SymbolKind.TYPE, (*self.path, name), node)
        outer, self.scope = self.scope, symbol
        self.bind(symbol, RETURN, self.type(node.child_by_field_name("type")))
        self.scope = outer
        return UNKNOWN

    def function(self, node: Node) -> Expression:
        declarator = self.function_declarator(node.child_by_field_name("declarator"))
        if declarator is None:
            for child in node.named_children:
                self.visit(child)
            return UNKNOWN
        body = node.child_by_field_name("body")
        lists = [c for c in node.named_children if c.type == "field_initializer_list"]
        symbol = self.add_function(node, declarator, lists[0] if lists else body)
        outer = self.scope, self.locals, self.path
        self.scope, self.locals = symbol, [{}]
        self.parameters(declarator)
        for child in (*lists, body):
            self.visit(child)
        self.scope, self.locals, self.path = outer
        return UNKNOWN

    def add_function(self, node: Node, declarator: Node, body: Node | None) -> int:
        written = self.plain(declarator.child_by_field_name("declarator"))
        parts = split_path(written)
        owner = self.facts.symbols[self.scope] if self.scope is not None else None
        in_class = owner is not None and owner.kind is SymbolKind.CLASS
        kind = SymbolKind.METHOD if in_class or len(parts) > 1 else SymbolKind.FUNCTION
        is_defined = node.type == "function_definition"
        symbol = self.add_symbol(
            kind, (*self.path, *parts), node, body, prefix="" if is_defined else DECLARED
        )
        outer, self.scope = self.scope, symbol
        result = self.type(node.child_by_field_name("type"))
        for part in declarator.named_children:
            if part.type == "trailing_return_type":
                result = self.type(part)
        self.scope = outer
        if not is_defined:
            self.within(symbol, self.parameter_parts(declarator))
        self.bind(symbol, RETURN, result)
        self.bind(symbol, PARAMETERS, "|".join(self.parameter_types(declarator)) or "-")
        if self.generics:
            self.bind(symbol, GENERICS, ",".join(sorted(self.generics[-1])))
        return symbol

    def function_declarator(self, node: Node | None) -> Node | None:
        while node is not None:
            if node.type == "function_declarator":
                inner = node.child_by_field_name("declarator")
                if inner is None or inner.type == "parenthesized_declarator" and not (
                    inner.named_children and inner.named_children[0].type == "identifier"
                ):
                    return None  # a pointer to a function
                return node
            if node.type not in {"pointer_declarator", "reference_declarator", "attributed_declarator"}:
                return None
            node = node.child_by_field_name("declarator") or next(iter(node.named_children), None)
        return None

    @staticmethod
    def parameter_parts(declarator: Node) -> Iterable[Node | None]:
        parameters = declarator.child_by_field_name("parameters")
        for p in parameters.named_children if parameters else ():
            yield p.child_by_field_name("type")
            yield p.child_by_field_name("default_value")

    def parameter_types(self, declarator: Node) -> list[str]:
        found: list[str] = []
        parameters = declarator.child_by_field_name("parameters")
        for p in parameters.children if parameters else ():
            match p.type:
                case "parameter_declaration":
                    kind = self.type(p.child_by_field_name("type"), silent=True)
                    if kind != "void" or p.child_by_field_name("declarator"):
                        found.append(kind or "?")
                case "optional_parameter_declaration":
                    found.append("=" + (self.type(p.child_by_field_name("type"), silent=True) or "?"))
                case "variadic_parameter_declaration" | "variadic_parameter" | "...":
                    found.append("...")
        return found

    def parameters(self, declarator: Node) -> None:
        parameters = declarator.child_by_field_name("parameters")
        for p in parameters.named_children if parameters else ():
            if p.type.endswith("parameter_declaration"):
                kind = self.type(p.child_by_field_name("type"))
                if name := self.declared(p.child_by_field_name("declarator")):
                    self.declare(name, ["t", kind] if kind else UNKNOWN)
                self.visit(p.child_by_field_name("default_value"))

    def declared(self, node: Node | None) -> str:
        """The name in `**x[3]`, `&x` or `(*x)(int)`."""
        while node is not None:
            if node.type in {"identifier", "field_identifier", "type_identifier", "primitive_type"}:
                return text(node)
            if node.type == "qualified_identifier":
                return self.plain(node)
            node = node.child_by_field_name("declarator") or next(
                (c for c in node.named_children if c.type.endswith(("declarator", "identifier"))), None
            )
        return ""

    def declaration(self, node: Node) -> Expression:
        written = node.child_by_field_name("type")
        has_body = written is not None and written.child_by_field_name("body") is not None
        is_plain = self.in_function or has_body or not node.children_by_field_name("declarator")
        kind = self.type(written, silent=not is_plain)
        for declarator in node.children_by_field_name("declarator"):
            value = declarator.child_by_field_name("value")
            inner = declarator
            if declarator.type == "init_declarator":
                inner = declarator.child_by_field_name("declarator") or declarator
            function = self.function_declarator(inner)
            if function and not self.in_function:
                self.add_function(node, function, None)
                continue
            if inner.type == "structured_binding_declarator":
                found = self.visit(value)
                for name in inner.named_children:
                    self.declare(text(name), ["l", found])
                continue
            name = self.declared(inner)
            if not name:
                continue
            if self.in_function:
                found = self.visit(value)
                self.declare(name, ["t", kind] if kind else found)
            else:
                self.variable(node, name, kind, value, None if has_body else written)
            self.sizes(inner)
        self.visit(node.child_by_field_name("default_value"))
        return UNKNOWN

    def sizes(self, node: Node | None) -> None:
        """`SIZE` of `items[SIZE]`."""
        while node is not None and node.type.endswith("declarator"):
            self.visit(node.child_by_field_name("size"))
            node = node.child_by_field_name("declarator")

    def variable(
        self, node: Node, name: str, kind: str, value: Node | None, written: Node | None
    ) -> None:
        is_defined = value is not None or not text(node).startswith("extern")
        if self.scope is not None and self.facts.symbols[self.scope].kind is SymbolKind.CLASS:
            self.bind(self.scope, name, kind or "?")
            if not text(node).startswith("static"):
                self.type(written)
                self.visit(value)
                return
            is_defined = value is not None
        symbol = self.add_symbol(
            SymbolKind.VARIABLE, (*self.path, *split_path(name)), node, value,
            prefix="" if is_defined else DECLARED,
        )
        self.bind(symbol, RETURN, kind)
        outer, self.scope = self.scope, symbol
        self.type(written)
        self.visit(value)
        self.scope = outer

    # -- types -------------------------------------------------------------

    def type(self, node: Node | None, *, silent: bool = False) -> str:
        """The type without spaces, `const`, `*` and `&`. Empty for `auto`. Records its names."""
        if node is None:
            return ""
        match node.type:
            case "type_identifier" | "namespace_identifier" | "identifier":
                name = text(node)
                if not silent and not self.is_generic(name):
                    self.ref(RefKind.REFERENCE, name, None, node)
                return name
            case "primitive_type" | "sized_type_specifier":
                return text(node).replace(" ", "_")
            case "qualified_identifier" | "template_type" | "template_function":
                return self.path_type(node, silent=silent)
            case "class_specifier" | "struct_specifier" | "union_specifier" | "enum_specifier":
                if node.child_by_field_name("body") and not silent:
                    return str(self.visit(node)[-1])
                return self.type(node.child_by_field_name("name"), silent=silent)
            case "type_descriptor" | "trailing_return_type":
                inner = node.child_by_field_name("type")
                if inner is None and node.named_children:
                    inner = node.named_children[0]
                return self.type(inner, silent=silent)
            case "dependent_type":
                return self.type(next(iter(node.named_children), None), silent=silent)
            case "decltype":
                if not silent:
                    self.same(node)
        return ""

    def path_type(self, node: Node, *, silent: bool) -> str:
        parts: list[str] = []
        at: Node | None = node
        while at is not None:
            piece = at.child_by_field_name("scope") if at.type == "qualified_identifier" else at
            following = at.child_by_field_name("name") if at.type == "qualified_identifier" else None
            if piece is not None:
                shown = self.plain(piece)
                if not silent and shown and not self.is_generic(shown):
                    before = "::".join(p.partition("<")[0] for p in parts)
                    self.ref(RefKind.REFERENCE, shown, before or None, piece)
                arguments = piece.child_by_field_name("arguments")
                found = []
                for argument in arguments.named_children if arguments else ():
                    found.append(self.type(argument, silent=silent) or "?")
                    if not silent and argument.type.endswith("expression"):
                        self.visit(argument)
                parts.append(f"{shown}<{','.join(found)}>" if found else shown)
            at = following
        return "::".join(filter(None, parts))

    def is_generic(self, name: str) -> bool:
        return any(name in names for names in self.generics)

    def plain(self, node: Node | None) -> str:
        """A name without template arguments: `Box<int>::get` is `Box::get`."""
        if node is None:
            return ""
        match node.type:
            case "qualified_identifier":
                before = self.plain(node.child_by_field_name("scope"))
                name = self.plain(node.child_by_field_name("name"))
                return f"{before}::{name}" if before else name
            case "template_type" | "template_function" | "template_method":
                return self.plain(node.child_by_field_name("name"))
            case "dependent_name":
                return self.plain(node.named_children[0] if node.named_children else None)
            case "parenthesized_declarator":
                return self.plain(node.named_children[0] if node.named_children else None)
            case "destructor_name" | "operator_name" | "operator_cast":
                return re.sub(r"\s+", "", text(node))
        return text(node)

    # -- expressions -------------------------------------------------------

    def local(self, name: str) -> int | None:
        return next((names[name] for names in reversed(self.locals) if name in names), None)

    def name(self, node: Node, kind: RefKind = RefKind.VALUE, count: int | None = None) -> Expression:
        written = self.plain(node)
        if (number := self.local(written)) is not None:
            return ["v", number]
        self.template_arguments(node)
        before, _, last = written.rpartition("::")
        if last and not self.is_generic(last):
            if before:
                self.use_scopes(before, node)
            self.ref(kind, last, before or None, node)
        return ["p", written]

    def use_scopes(self, before: str, node: Node) -> None:
        parts = before.split("::")
        for position, part in enumerate(parts):
            if part and not self.is_generic(part):
                self.ref(RefKind.REFERENCE, part, "::".join(parts[:position]) or None, node)

    def template_arguments(self, node: Node | None) -> None:
        while node is not None:
            arguments = node.child_by_field_name("arguments")
            for argument in arguments.named_children if arguments else ():
                self.visit(argument)
            node = node.child_by_field_name("name")

    def call(self, node: Node) -> Expression:
        function = node.child_by_field_name("function")
        arguments = node.child_by_field_name("arguments")
        given = [self.visit(a) for a in (arguments.named_children if arguments else ())]
        if function is None:
            return UNKNOWN
        if function.type == "field_expression":
            value = self.visit(function.child_by_field_name("argument"))
            field = function.child_by_field_name("field")
            if "->" in [text(c) for c in function.children]:
                value = ["a", value]
            name = self.plain(field)
            if field and field.type == "template_method":
                self.template_arguments(field)
            called: Expression = ["m", value, name, given]
            self.ref(RefKind.CALL, name, encode(called), field or function)
            return called
        if function.type in {"identifier", "qualified_identifier", "template_function"}:
            written = self.plain(function)
            if self.local(written) is not None:
                self.ref(RefKind.CALL, INDIRECT, None, function)
                return UNKNOWN
            self.template_arguments(function)
            before, _, last = written.rpartition("::")
            if before:
                self.use_scopes(before, function)
            types = self.given_types(function)
            if last.endswith("_cast") and types:
                return ["t", types[0]]
            called = ["c", written, given, types] if types else ["c", written, given]
            if last and not self.is_generic(last):
                self.ref(RefKind.CALL, last, encode(called), function)
            return called
        if function.type in {"primitive_type", "sized_type_specifier"}:
            return ["t", text(function).replace(" ", "_")]
        self.visit(function)
        if function.type == "parenthesized_expression":
            self.ref(RefKind.CALL, INDIRECT, None, function)
        return UNKNOWN

    def given_types(self, function: Node) -> list[str]:
        """`Shape` of `make_unique<Shape>(...)`."""
        at: Node | None = function
        while at is not None and at.type == "qualified_identifier":
            at = at.child_by_field_name("name")
        arguments = at.child_by_field_name("arguments") if at is not None else None
        found = [self.type(a, silent=True) for a in (arguments.named_children if arguments else ())]
        return [kind for kind in found if kind]

    def new(self, node: Node) -> Expression:
        kind = self.type(node.child_by_field_name("type"))
        arguments = node.child_by_field_name("arguments")
        for argument in arguments.named_children if arguments else ():
            self.visit(argument)
        return ["t", kind] if kind else UNKNOWN

    def field(self, node: Node) -> Expression:
        value = self.visit(node.child_by_field_name("argument"))
        if "->" in [text(c) for c in node.children]:
            value = ["a", value]
        name = self.plain(node.child_by_field_name("field"))
        found: Expression = ["f", value, name]
        self.ref(RefKind.ATTRIBUTE, name, encode(found), node.child_by_field_name("field") or node)
        return found

    def cast(self, node: Node) -> Expression:
        kind = self.type(node.child_by_field_name("type"))
        self.visit(node.child_by_field_name("value"))
        return ["t", kind] if kind else UNKNOWN

    def element(self, node: Node) -> Expression:
        value = self.visit(node.child_by_field_name("argument"))
        self.visit(node.child_by_field_name("indices"))
        return ["l", value]

    def pointer(self, node: Node) -> Expression:
        value = self.visit(node.child_by_field_name("argument"))
        return ["l", value] if text(node).startswith("*") else value

    def same(self, node: Node) -> Expression:
        found = UNKNOWN
        for child in node.named_children:
            found = self.visit(child)
        return found

    def conditional(self, node: Node) -> Expression:
        self.visit(node.child_by_field_name("condition"))
        first = self.visit(node.child_by_field_name("consequence"))
        second = self.visit(node.child_by_field_name("alternative"))
        return second if first[0] == "?" else first

    def assignment(self, node: Node) -> Expression:
        found = self.visit(node.child_by_field_name("left"))
        self.visit(node.child_by_field_name("right"))
        return found

    def string(self, node: Node) -> Expression:
        written = " ".join(text(node).strip('"').split())
        if self.in_function and len(written) > 2:
            self.ref(RefKind.TEXT, written[:TEXT_CHARS], None, node)
        return ["t", "char"]

    def initializer(self, node: Node) -> Expression:
        """`: Base(1), field(2)` of a constructor."""
        first, *rest = node.named_children
        if first.type in {"field_identifier", "template_method", "qualified_identifier"}:
            self.ref(RefKind.REFERENCE, self.plain(first).rpartition("::")[2], None, first)
        for child in rest:
            self.visit(child)
        return UNKNOWN

    def lambda_(self, node: Node) -> Expression:
        self.locals.append({})
        captures = node.child_by_field_name("captures")
        self.visit(captures)
        if declarator := node.child_by_field_name("declarator"):
            self.parameters(declarator)
        self.visit(node.child_by_field_name("body"))
        self.locals.pop()
        return UNKNOWN

    def loop(self, node: Node) -> Expression:
        value = self.visit(node.child_by_field_name("right"))
        kind = self.type(node.child_by_field_name("type"))
        self.locals.append({})
        declarator = node.child_by_field_name("declarator")
        while declarator and declarator.type == "reference_declarator" and declarator.named_children:
            declarator = declarator.named_children[0]
        if declarator and declarator.type == "structured_binding_declarator":
            for name in declarator.named_children:
                self.declare(text(name), ["l", value])
        elif name := self.declared(declarator):
            self.declare(name, ["t", kind] if kind else ["l", value])
        self.visit(node.child_by_field_name("body"))
        self.locals.pop()
        return UNKNOWN

    def catch(self, node: Node) -> Expression:
        self.locals.append({})
        self.parameters(node)
        self.visit(node.child_by_field_name("body"))
        self.locals.pop()
        return UNKNOWN


def split_path(written: str) -> tuple[str, ...]:
    return tuple(part for part in written.split("::") if part)
