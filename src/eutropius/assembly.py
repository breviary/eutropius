"""Facts of one assembly file: labels, macros, and which names every statement mentions.

Covers the GNU syntax (`.s`, `.S`) and that of NASM and MASM (`.asm`), for any processor. What a
name means is decided by the grammar around it, never by a list of instructions or registers.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

from .model import STAR, FileFacts, ImportFact, RefFact, RefKind, SymbolFact, SymbolKind

MACRO = "!"
"""Receiver of the first word of a statement. Only a macro can be meant by it."""
GLOBAL = "global "
"""Starts the signature of a label that other files can see."""

_NAME = r"[A-Za-z_.$?@][\w.$?@]*"
_LABEL = re.compile(rf'\s*(?:(?P<wrap>[A-Za-z_]\w*)\(\s*(?P<inner>{_NAME})\s*\)|"?(?P<name>{_NAME})"?)\s*:(?!:?=)')
_NUMERIC = re.compile(r"\s*\d+\s*:")
_WORD = re.compile(
    r"""(?P<skip>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|0[xX][\da-fA-F]+|\d\w*|[%@\\][A-Za-z_]\w*)"""
    r"|(?P<name>[A-Za-z_.$?][\w.$?]*)"
)
_QUOTED = re.compile(r'"((?:[^"\\]|\\.){3,})"')
_GOES_TO = re.compile(r"[A-Za-z_.$?][\w.$?]*(?:@\w+)?")
"""The whole operand of `call name` and `jmp name@PLT`: control goes there."""
_WEB = re.compile(r"(?:[if](?:32|64)|v128|local|global|memory|table|ref|data|elem|atomic)\.\w+$")
"""Instructions of WebAssembly with a dot. Others can be the name of a macro."""
_COMMENT = re.compile(r'"(?:[^"\\\n]|\\.)*"|/\*.*?\*/', re.DOTALL)
_GNU_LINE_COMMENT = re.compile(r'("(?:[^"\\]|\\.)*")|//.*|(?:(?<=\s)|^)[#@](?=\s|[#@]|$).*')
_INTEL_LINE_COMMENT = re.compile(r"""("[^"]*"|'[^']*')|;.*""")
_DIRECTIVE = re.compile(r"\s*#\s*(define|include|undef)\b\s*(.*)", re.DOTALL)
_DEFINE = re.compile(r"([A-Za-z_]\w*)(\([^)]*\))?\s*(.*)", re.DOTALL)
_INCLUDE = re.compile(r"""\s*(?:[.%#]\s*)?include\s+["'<]?([^"'>\s]+)""", re.IGNORECASE)

EXPORTS = frozenset({".globl", ".global", ".weak", "global", "public", "export", "%globl"})
DATA = frozenset(
    {".byte", ".short", ".hword", ".half", ".word", ".long", ".int", ".quad", ".octa", ".xword"}
    | {".dword", ".2byte", ".4byte", ".8byte", ".ascii", ".asciz", ".string", ".zero", ".space"}
    | {".fill", ".skip", ".float", ".double", ".single"}
    | {"db", "dw", "dd", "dq", "dt", "do", "dy", "dz", "times", "byte", "word", "dword", "qword"}
    | {"resb", "resw", "resd", "resq", "real4", "real8", "dcb", "dcw", "dcd", "dcq", "space"}
)
SIZES = frozenset({"byte", "word", "dword", "qword"})
"""Data in `name dword 1`, but the size of an operand in `mov dword ptr [rax], 1`."""
"""Directives that put data in place, which can be the address of a label."""
CONSTANTS = frozenset({".set", ".equ", ".equiv", "equ", "textequ"})


@dataclass(slots=True)
class Label:
    name: str
    line: int
    start: int
    shown: str
    parent: Label | None = None
    kind: SymbolKind = SymbolKind.FUNCTION
    end: tuple[int, int] | None = None
    """Line and byte, once known."""
    is_macro: bool = False
    is_empty: bool = True
    """Nothing after it yet. Labels in a row are names for one place."""


@dataclass(slots=True)
class Statement:
    text: str
    line: int
    start: int
    end: int


@dataclass(slots=True)
class AssemblyExtractor:
    source: str
    is_intel: bool
    facts: FileFacts = field(default_factory=FileFacts)
    labels: list[Label] = field(default_factory=list)
    open: list[Label] = field(default_factory=list)
    """Labels for the place the next statement is at. The last label that is not local."""
    section: str = ""
    sections: list[str] = field(default_factory=list)
    """Sections to come back to, for `.previous` and `.popsection`."""
    left: dict[str, list[Label]] = field(default_factory=dict)
    """Section -> the labels that were open when the text went on to another section."""
    macro: Label | None = None
    exported: set[str] = field(default_factory=set)
    mentions: list[tuple[str, str | None, Label | None, int]] = field(default_factory=list)
    jumps: set[tuple[str, int, int]] = field(default_factory=set)
    """Name, scope and line of the statements that go to a name instead of using its address."""
    texts: list[tuple[str, Label | None, int]] = field(default_factory=list)
    parameters: frozenset[str] = frozenset()
    defined: dict[str, list[tuple[list[str], str]]] = field(default_factory=dict)
    """`#define` macros of this file with parameters and body, one for every `#if` branch."""
    last: Statement | None = None

    def run(self) -> FileFacts:
        for statement in self.statements():
            self.statement(statement)
            self.last = statement
        if self.last:
            self.close(self.last)
        self.nest()
        self.store()
        return self.facts

    # -- text --------------------------------------------------------------

    def statements(self) -> Iterator[Statement]:
        plain = _COMMENT.sub(
            lambda m: m[0] if m[0][0] == '"' else re.sub(r"[^\n]", " ", m[0]), self.source
        )
        comment = _INTEL_LINE_COMMENT if self.is_intel else _GNU_LINE_COMMENT
        at, line = 0, 1
        lines = plain.split("\n")
        number = 0
        while number < len(lines):
            first, whole = number, lines[number]
            while whole.rstrip().endswith("\\") and number + 1 < len(lines):
                number += 1
                whole = f"{whole.rstrip()[:-1]}\n{lines[number]}"
            size = sum(len(lines[n]) + 1 for n in range(first, number + 1))
            is_directive = not self.is_intel and _DIRECTIVE.match(whole)
            text = whole if is_directive else comment.sub(lambda m: m[1] or "", whole)
            offset = 0
            for part in [text] if self.is_intel or is_directive else text.split(";"):
                if part.strip():
                    skipped = len(part) - len(part.lstrip())
                    yield Statement(part.strip(), line, at + offset + skipped, at + size - 1)
                offset += len(part) + 1
            at, line, number = at + size, line + number - first + 1, number + 1

    # -- statements --------------------------------------------------------

    def statement(self, statement: Statement) -> None:
        text = statement.text
        if found := _DIRECTIVE.match(text):
            self.directive(statement, found[1], found[2])
            return
        if include := _INCLUDE.match(text):
            self.facts.imports.append(ImportFact(STAR, include[1], STAR))
            return
        while label := _LABEL.match(text) or _NUMERIC.match(text):
            if name := label.groupdict().get("name") or label.groupdict().get("inner"):
                self.label(name, statement)
            text = text[label.end() :].strip()
        if not text:
            return
        words = text.replace(",", " ").split()
        first, second = words[0].lower(), words[1].lower() if len(words) > 1 else ""
        if first in {".macro", "%macro", "%imacro", "macro"} and second:
            self.open_macro(words[1], statement, text)
        elif second == "macro":
            self.open_macro(words[0], statement, text)
        elif first in {".endm", "%endmacro", "endm", "mend"}:
            if self.macro:
                self.macro.end = statement.line, statement.end
            self.macro = None
        elif section := self.section_of(first, second, words):
            self.enter(section, statement)
        elif first in EXPORTS:
            self.exported.update(re.sub(r":.*", "", word).strip('|"') for word in words[1:])
        elif first in {".size", ".cfi_endproc"} or second == "endp" or first == "endp":
            name = words[1] if first == ".size" else words[0] if second == "endp" else None
            self.finish(name, statement)
        elif second in {"proc", "endp"}:
            self.label(words[0], statement)
        elif first in {"%define", "%xdefine", "%idefine", "%assign"} and second:
            self.define(statement, text.split(None, 1)[1])
        elif first in CONSTANTS and second:
            self.constant(words[1], statement, text.partition(",")[2])
        elif second in CONSTANTS or second == "=":
            self.constant(words[0], statement, text.split(None, 2)[2] if len(words) > 2 else "")
        elif self.is_intel and self.names_data(first, second, statement):
            self.label(words[0], statement)
            self.use(text.split(None, 1)[1], statement)
        elif words[0] in self.exported and len(words) == 1 and self.begins_line(statement):
            self.label(words[0], statement)
        elif not self.declares(text, statement):
            self.use(text, statement)

    def names_data(self, first: str, second: str, statement: Statement) -> bool:
        if first in DATA or second not in DATA:
            return False
        return second not in SIZES or self.begins_line(statement)

    def declares(self, text: str, statement: Statement) -> bool:
        """`GLOBL(name)`, when this file defines `GLOBL` as nothing but a directive."""
        found = re.fullmatch(r"([A-Za-z_]\w*)\(([^()]*)\)", text)
        if not found or found[1] not in self.defined:
            return False
        given = [argument.strip() for argument in found[2].split(",")]
        for parameters, body in self.defined[found[1]]:
            if body.strip() and not body.lstrip().startswith(".") or any(word in DATA for word in body.split()):
                return False
        self.mentions.append((found[1], MACRO, self.scope(), statement.line))
        for parameters, body in self.defined[found[1]]:
            values = dict(zip(parameters, given, strict=False))
            body = re.sub(r"\w+", lambda m: values.get(m[0], m[0]), body).replace("##", "")
            for part in filter(str.strip, body.split(";")):
                self.statement(Statement(part.strip(), statement.line, statement.start, statement.end))
        return True

    def section_of(self, first: str, second: str, words: list[str]) -> str | None:
        if first in {".text", ".data", ".bss", ".code", ".const", ".rdata"}:
            return first
        if first in {".section", ".pushsection", "section", "segment", "area"} and second:
            return words[1].strip('"|')
        if second == "segment":
            return words[0]
        if first in {".previous", ".popsection"} and self.sections:
            return self.sections.pop()
        return None

    def enter(self, section: str, statement: Statement) -> None:
        """What follows is somewhere else, and does not belong to the function before it."""
        for label in self.labels:
            if label.end is None:
                label.end = self.before(statement)
        self.left[self.section] = self.open
        if not statement.text.startswith((".previous", ".popsection")):
            self.sections.append(self.section)
        self.section, self.open = section, self.left.pop(section, [])
        for label in self.open:
            label.end = None

    def begins_line(self, statement: Statement) -> bool:
        """At the very start of a line, a label can stand without its colon."""
        before = self.source[statement.start - 1 : statement.start]
        return before in {"", "\n"} and not statement.text.startswith("%")

    def directive(self, statement: Statement, name: str, rest: str) -> None:
        if name == "define":
            self.define(statement, rest)
        elif name == "include":
            self.facts.imports.append(ImportFact(STAR, rest.strip().strip('"<>'), STAR))

    def define(self, statement: Statement, rest: str) -> None:
        if not (found := _DEFINE.match(rest)):
            return
        macro = Label(found[1], statement.line, statement.start, statement.text, is_macro=True)
        macro.end = statement.line + statement.text.count("\n"), statement.end
        self.labels.append(macro)
        parameters = re.findall(r"\w+", found[2] or "")
        if found[2]:
            self.defined.setdefault(found[1], []).append((parameters, found[3]))
        outer, self.parameters = self.parameters, frozenset(parameters)
        self.mention(found[3], macro, statement.line)
        self.parameters = outer

    def open_macro(self, name: str, statement: Statement, text: str) -> None:
        self.macro = Label(name, statement.line, statement.start, text, is_macro=True)
        self.labels.append(self.macro)

    def constant(self, name: str, statement: Statement, value: str) -> None:
        self.mention(value, self.scope(), statement.line)
        if self.macro is None and re.fullmatch(_NAME, name):
            constant = Label(name, statement.line, statement.start, statement.text)
            constant.kind, constant.end = SymbolKind.VARIABLE, (statement.line, statement.end)
            self.labels.append(constant)

    def label(self, name: str, statement: Statement) -> None:
        name = name.strip('|"').removeprefix("$")  # `$name` is NASM for a name, not a register
        if self.macro or not re.fullmatch(_NAME, name) or name == "@@":
            return
        label = Label(name, statement.line, statement.start, f"{name}:")
        around = self.scope()
        if is_local(name) and around and not is_local(around.name):
            label.parent = around
            for earlier in reversed(self.labels):
                if is_local(earlier.name) and earlier.end is None:
                    earlier.end = self.before(statement)
                    break
        else:
            if not all(other.is_empty for other in self.open):
                self.close(self.last or statement)
            self.open.append(label)
        self.labels.append(label)

    def before(self, statement: Statement) -> tuple[int, int]:
        end = self.last or statement
        return max(end.line, 1), end.end

    def close(self, statement: Statement) -> None:
        for label in self.labels:
            if label.end is None:
                label.end = statement.line, statement.end
        self.open = []

    def finish(self, name: str | None, statement: Statement) -> None:
        """An explicit end. It also covers labels that came after the one that ends here."""
        names = {label.name for label in self.open} if name is None else set(re.findall(_NAME, name))
        for label in reversed(self.labels):
            if label.name in names and not label.is_macro:
                inner = [o for o in self.labels if o.start > label.start and o.parent is None]
                for other in inner:
                    if not other.is_macro and other.kind is not SymbolKind.VARIABLE:
                        other.parent = label
                label.end = statement.line, statement.end
                self.close(statement)
                return

    # -- names -------------------------------------------------------------

    def scope(self) -> Label | None:
        return self.macro or (self.open[0] if self.open else None)

    def use(self, text: str, statement: Statement) -> None:
        first, *rest = text.split(None, 1)
        operands = rest[0] if rest else ""
        is_data = first.lower() in DATA
        if is_data:
            for written in _QUOTED.findall(operands):
                self.texts.append((written, self.scope(), statement.line))
        for label in self.open:
            if label.is_empty and is_data:
                label.kind = SymbolKind.VARIABLE
            label.is_empty = False
        if self.labels and is_data and self.labels[-1].line == statement.line:
            self.labels[-1].kind = SymbolKind.VARIABLE
        scope = self.scope()
        if is_data or not first.startswith((".", "%", "#")):
            if _WEB.match(first):
                self.mention(operands, scope, statement.line)
                return
            if called := re.match(r"[A-Za-z_]\w*", first):
                operands = f"{first[called.end():]} {operands}"
                if not is_data:
                    self.mentions.append((called[0], MACRO, scope, statement.line))
            self.mention(operands, scope, statement.line)
            if not is_data and first.lower() != "push" and re.fullmatch(_GOES_TO, operands.strip()):
                self.jumps.add((operands.strip().partition("@")[0], id(scope), statement.line))

    def mention(self, text: str, scope: Label | None, line: int) -> None:
        for word in _WORD.finditer(text):
            name = word["name"]
            if name and name not in self.parameters and name.strip(".$?"):
                at = line + text.count("\n", 0, word.start())
                self.mentions.append((name.removeprefix("$"), None, scope, at))

    # -- facts -------------------------------------------------------------

    def nest(self) -> None:
        for label in self.labels:
            if label.parent and label.parent.parent:
                label.parent = label.parent.parent

    def store(self) -> None:
        places: dict[int, int] = {}
        ordered = sorted(self.labels, key=lambda label: (label.parent is not None, label.start))
        for label in ordered:
            parent = places[id(label.parent)] if label.parent else None
            places[id(label)] = len(self.facts.symbols)
            shown = " ".join(label.shown.split())
            if label.name in self.exported:
                shown = GLOBAL + shown
            line, end = label.end or (label.line, label.start)
            self.facts.symbols.append(
                SymbolFact(
                    kind=label.kind,
                    name=label.name,
                    qualname=f"{label.parent.name}.{label.name}" if label.parent else label.name,
                    parent=parent,
                    start_line=label.line,
                    end_line=max(line, label.line),
                    start_byte=self.byte(label.start),
                    end_byte=self.byte(max(end, label.start)),
                    signature=shown,
                )
            )
        for name, receiver, scope, line in dict.fromkeys(
            (name, receiver, id(scope) if scope else None, line)
            for name, receiver, scope, line in self.mentions
        ):
            is_call = receiver or (name, scope or id(None), line) in self.jumps
            kind = RefKind.CALL if is_call else RefKind.VALUE
            within = places.get(scope) if scope else None
            self.facts.refs.append(RefFact(kind, name, receiver, within, line))

        for written, scope, line in self.texts:
            within = places.get(id(scope)) if scope else None
            self.facts.refs.append(RefFact(RefKind.TEXT, " ".join(written.split()), None, within, line))

    def byte(self, position: int) -> int:
        if self.source.isascii():
            return position
        return len(self.source[:position].encode("utf-8", "surrogateescape"))


def is_local(name: str) -> bool:
    """`.loop`, and on macOS `L$loop` or `L12`, belong to the label before them."""
    return bool(re.match(r"\.|\$?L(BB)?[$._\d]", name))


def extract_assembly(source: bytes, *, is_intel: bool) -> FileFacts:
    return AssemblyExtractor(source.decode("utf-8", "surrogateescape"), is_intel).run()
