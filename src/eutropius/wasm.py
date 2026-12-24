"""Write a WebAssembly module, `.wasm`, as text that can be indexed.

A module says where its functions begin and which ones it calls. A call through a pointer can only
reach the functions in its table that have the right type, so those get a label of their own.
"""

from __future__ import annotations

import json
import re
import struct
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from enum import IntEnum
from functools import cached_property

from .mangled import readable

MAGIC = b"\0asm"
KINDS = {0x7F: "i32", 0x7E: "i64", 0x7D: "f32", 0x7C: "f64", 0x7B: "v128", 0x70: "funcref", 0x6F: "externref"}


class WasmError(Exception):
    """The file is not a module that can be read."""


class Section(IntEnum):
    CUSTOM = 0
    TYPE = 1
    IMPORT = 2
    FUNCTION = 3
    TABLE = 4
    MEMORY = 5
    GLOBAL = 6
    EXPORT = 7
    START = 8
    ELEMENT = 9
    CODE = 10
    DATA = 11


@dataclass(frozen=True, slots=True)
class Operation:
    name: str
    rest: str = ""
    """What follows the code of the instruction, a letter each: `u` a number, `s` a signed one,
    `f` a float, `d` a double, `b` the type of a block, `m` alignment and offset, `t` a list of
    labels, `T` a list of types, `v` sixteen bytes, `0` one byte, `F` a function."""
    ends: bool = False
    """Whether it leaves nothing for the next instruction, so that a new line can start."""


def _operations() -> dict[int, Operation]:
    table = {
        0x00: Operation("unreachable", ends=True), 0x01: Operation("nop", ends=True),
        0x02: Operation("block", "b", True), 0x03: Operation("loop", "b", True),
        0x04: Operation("if", "b", True), 0x05: Operation("else", ends=True),
        0x06: Operation("try", "b", True), 0x07: Operation("catch", "u", True),
        0x08: Operation("throw", "u", True), 0x09: Operation("rethrow", "u", True),
        0x0A: Operation("throw_ref", ends=True), 0x0B: Operation("end", ends=True),
        0x0C: Operation("br", "u", True), 0x0D: Operation("br_if", "u", True),
        0x0E: Operation("br_table", "t", True), 0x0F: Operation("return", ends=True),
        0x10: Operation("call", "F"), 0x11: Operation("call_indirect", "uu"),
        0x12: Operation("return_call", "F", True), 0x13: Operation("return_call_indirect", "uu", True),
        0x14: Operation("call_ref", "u"), 0x15: Operation("return_call_ref", "u", True),
        0x18: Operation("delegate", "u", True), 0x19: Operation("catch_all", ends=True),
        0x1A: Operation("drop", ends=True), 0x1B: Operation("select"), 0x1C: Operation("select", "T"),
        0x20: Operation("local.get", "u"), 0x21: Operation("local.set", "u", True),
        0x22: Operation("local.tee", "u"), 0x23: Operation("global.get", "u"),
        0x24: Operation("global.set", "u", True), 0x25: Operation("table.get", "u"),
        0x26: Operation("table.set", "u", True), 0x3F: Operation("memory.size", "u"),
        0x40: Operation("memory.grow", "u"), 0x41: Operation("i32.const", "s"),
        0x42: Operation("i64.const", "s"), 0x43: Operation("f32.const", "f"),
        0x44: Operation("f64.const", "d"), 0xD0: Operation("ref.null", "s"),
        0xD1: Operation("ref.is_null"), 0xD2: Operation("ref.func", "F"),
    }
    loads = (
        "i32.load i64.load f32.load f64.load i32.load8_s i32.load8_u i32.load16_s i32.load16_u"
        " i64.load8_s i64.load8_u i64.load16_s i64.load16_u i64.load32_s i64.load32_u"
    )
    stores = (
        "i32.store i64.store f32.store f64.store i32.store8 i32.store16 i64.store8 i64.store16 i64.store32"
    )
    compare = "eqz eq ne lt_s lt_u gt_s gt_u le_s le_u ge_s ge_u"
    whole = "clz ctz popcnt add sub mul div_s div_u rem_s rem_u and or xor shl shr_s shr_u rotl rotr"
    broken = "abs neg ceil floor trunc nearest sqrt add sub mul div min max copysign"
    plain = [
        *(f"{kind}.{name}" for kind in ("i32", "i64") for name in compare.split()),
        *(f"{kind}.{name}" for kind in ("f32", "f64") for name in "eq ne lt gt le ge".split()),
        *(f"{kind}.{name}" for kind in ("i32", "i64") for name in whole.split()),
        *(f"{kind}.{name}" for kind in ("f32", "f64") for name in broken.split()),
        *(
            "i32.wrap_i64 i32.trunc_f32_s i32.trunc_f32_u i32.trunc_f64_s i32.trunc_f64_u"
            " i64.extend_i32_s i64.extend_i32_u i64.trunc_f32_s i64.trunc_f32_u i64.trunc_f64_s"
            " i64.trunc_f64_u f32.convert_i32_s f32.convert_i32_u f32.convert_i64_s f32.convert_i64_u"
            " f32.demote_f64 f64.convert_i32_s f64.convert_i32_u f64.convert_i64_s f64.convert_i64_u"
            " f64.promote_f32 i32.reinterpret_f32 i64.reinterpret_f64 f32.reinterpret_i32"
            " f64.reinterpret_i64 i32.extend8_s i32.extend16_s i64.extend8_s i64.extend16_s i64.extend32_s"
        ).split(),
    ]
    table |= {0x28 + n: Operation(name, "m") for n, name in enumerate(loads.split())}
    table |= {0x36 + n: Operation(name, "m", True) for n, name in enumerate(stores.split())}
    table |= {0x45 + n: Operation(name) for n, name in enumerate(plain)}
    return table


OPERATIONS = _operations()
MORE = {
    **{
        n: Operation(f"{to}.trunc_sat_{of}_{sign}")
        for n, (to, of, sign) in enumerate(
            (to, of, sign) for to in ("i32", "i64") for of in ("f32", "f64") for sign in "su"
        )
    },
    8: Operation("memory.init", "uu", True), 9: Operation("data.drop", "u", True),
    10: Operation("memory.copy", "uu", True), 11: Operation("memory.fill", "u", True),
    12: Operation("table.init", "uu", True), 13: Operation("elem.drop", "u", True),
    14: Operation("table.copy", "uu", True), 15: Operation("table.grow", "u"),
    16: Operation("table.size", "u"), 17: Operation("table.fill", "u", True),
}


def _vector(code: int) -> Operation:
    """Instructions on 128 bits. They touch no names, so their numbers have to do."""
    name = f"v128.{code:#x}"
    if code <= 11 or code in {92, 93}:
        return Operation(name, "m", code == 11)
    if code in {12, 13}:
        return Operation(name, "v")
    if 21 <= code <= 34:
        return Operation(name, "0")
    return Operation(name, "m0", code >= 88) if 84 <= code <= 91 else Operation(name)


def _atomic(code: int) -> Operation:
    return Operation(f"atomic.{code:#x}", "0" if code == 3 else "m")


@dataclass(frozen=True, slots=True)
class Kind:
    """The type of a function."""

    given: tuple[str, ...]
    returned: tuple[str, ...]

    def __str__(self) -> str:
        return f"{'_'.join(self.given) or 'none'}_to_{'_'.join(self.returned) or 'none'}"


@dataclass(frozen=True, slots=True)
class Imported:
    module: str
    name: str


@dataclass(slots=True)
class Reader:
    data: bytes
    at: int = 0

    def byte(self) -> int:
        self.at += 1
        return self.data[self.at - 1]

    def number(self) -> int:
        value = shift = 0
        while True:
            byte = self.byte()
            value |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                return value

    def signed(self) -> int:
        value = shift = 0
        while True:
            byte = self.byte()
            value |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                return value - (1 << shift) if byte & 0x40 else value

    def take(self, size: int) -> bytes:
        found = self.data[self.at : self.at + size]
        if len(found) != size:
            raise WasmError("the file is cut off")
        self.at += size
        return found

    def text(self) -> str:
        return self.take(self.number()).decode("utf-8", "replace")

    def list(self, read: Callable[[], object]) -> list:
        return [read() for _ in range(self.number())]


@dataclass
class Module:
    data: bytes
    kinds: list[Kind] = field(default_factory=list)
    imports: list[Imported] = field(default_factory=list)
    """Only the functions. They come first when functions are counted."""
    kind_of: list[int] = field(default_factory=list)
    bodies: list[tuple[int, int]] = field(default_factory=list)
    given_names: dict[int, str] = field(default_factory=dict)
    exported: dict[int, list[str]] = field(default_factory=lambda: defaultdict(list))
    in_table: dict[int, None] = field(default_factory=dict)
    """The functions that a pointer can stand for."""
    memory: list[tuple[int, bytes]] = field(default_factory=list)

    @classmethod
    def read(cls, data: bytes) -> Module:
        if data[:8] != MAGIC + b"\1\0\0\0":
            raise WasmError("not a WebAssembly module of version 1")
        module = cls(data)
        reader = Reader(data, 8)
        try:
            while reader.at < len(data):
                section, size = reader.byte(), reader.number()
                end = reader.at + size
                module._section(section, reader, end)
                reader.at = end
        except (IndexError, struct.error) as error:
            raise WasmError("the file is damaged") from error
        return module

    def _section(self, section: int, reader: Reader, end: int) -> None:
        match section:
            case Section.CUSTOM:
                if reader.text() == "name":
                    while reader.at < end:
                        part, size = reader.byte(), reader.number()
                        after = reader.at + size
                        if part == 1:
                            self.given_names = dict(reader.list(lambda: (reader.number(), reader.text())))
                        reader.at = after
            case Section.TYPE:
                self.kinds = reader.list(lambda: self._kind(reader))
            case Section.IMPORT:
                reader.list(lambda: self._import(reader))
            case Section.FUNCTION:
                self.kind_of += reader.list(reader.number)
            case Section.EXPORT:
                for name, what, index in reader.list(lambda: (reader.text(), reader.byte(), reader.number())):
                    if what == 0:
                        self.exported[index].append(name)
            case Section.ELEMENT:
                reader.list(lambda: self._element(reader))
            case Section.CODE:
                for _ in range(reader.number()):
                    size = reader.number()
                    self.bodies.append((reader.at, reader.at + size))
                    reader.at += size
            case Section.DATA:
                reader.list(lambda: self._data(reader))

    def _kind(self, reader: Reader) -> Kind:
        if (form := reader.byte()) != 0x60:
            raise WasmError(f"types of the form {form:#x}, as garbage collected languages use, are not supported")
        read = lambda: KINDS.get(value := reader.byte(), f"t{value:x}")  # noqa: E731
        return Kind(tuple(reader.list(read)), tuple(reader.list(read)))

    def _import(self, reader: Reader) -> None:
        found = Imported(reader.text(), reader.text())
        match reader.byte():
            case 0:
                self.imports.append(found)
                self.kind_of.append(reader.number())
            case 1:
                reader.byte()
                self._limits(reader)
            case 2:
                self._limits(reader)
            case 3:
                reader.take(2)
            case 4:
                reader.byte()
                reader.number()

    @staticmethod
    def _limits(reader: Reader) -> None:
        has_most = reader.byte() & 1
        reader.number()
        if has_most:
            reader.number()

    def _constant(self, reader: Reader) -> tuple[str, int]:
        """What an expression before the program starts gives."""
        result = ("", 0)
        while True:
            code = reader.byte()
            match code:
                case 0x0B:
                    return result
                case 0x41 | 0x42:
                    result = ("number", reader.signed())
                case 0xD2:
                    result = ("function", reader.number())
                case 0x23:
                    result = ("global", reader.number())
                case 0xD0:
                    reader.signed()
                case 0x43:
                    reader.take(4)
                case 0x44:
                    reader.take(8)

    def _element(self, reader: Reader) -> None:
        form = reader.number()
        if not form & 1:
            if form & 2:
                reader.number()
            self._constant(reader)
        if form & 3:
            reader.byte()
        for _ in range(reader.number()):
            what, value = self._constant(reader) if form & 4 else ("function", reader.number())
            if what == "function":
                self.in_table[value] = None

    def _data(self, reader: Reader) -> None:
        form = reader.number()
        if form == 2:
            reader.number()
        place = ("", 0) if form == 1 else self._constant(reader)
        content = reader.take(reader.number())
        if place[0] == "number":
            self.memory.append((place[1], content))

    # -- names -------------------------------------------------------------

    @cached_property
    def names(self) -> list[str]:
        """Names for all functions. No two are the same."""
        taken: set[str] = set()
        names: list[str] = []
        for index in range(len(self.kind_of)):
            made_up = f"FUN_{index}"
            if index < len(self.imports):
                found = self.imports[index].name
            else:
                found = next(iter(self.exported.get(index, [])), "") or self.given_names.get(index, made_up)
            name = _label(readable(found))
            if name in taken:
                name = f"{name}_{index}"
            taken.add(name)
            names.append(name)
        return names

    def string(self, address: int) -> str | None:
        """The text that begins at an address, if a zero stands before and after it."""
        place = bisect_right(self._starts, address) - 1
        if place < 0:
            return None
        start, content = self._sorted[place]
        at = address - start
        end = content.find(b"\0", at)
        end = len(content) if end < 0 else end  # memory is zero where the module puts nothing
        if at >= end or at and content[at - 1]:
            return None
        try:
            text = content[at:end].decode("utf-8")
        except UnicodeDecodeError:
            return None
        return text if all(c.isprintable() or c in "\r\n\t" for c in text) else None

    @cached_property
    def _sorted(self) -> list[tuple[int, bytes]]:
        return sorted(self.memory)

    @cached_property
    def _starts(self) -> list[int]:
        return [start for start, _ in self._sorted]


def _label(name: str) -> str:
    name = re.sub(r"[^\w.$?]", "_", name)
    return name if re.match(r"[A-Za-z_?]", name) else f"_{name}"


class Listing:
    def __init__(self, module: Module) -> None:
        self.module = module
        self.strings: dict[int, str] = {}
        self.called: set[int] = set()
        """Types of the calls through pointers."""

    def functions(self) -> Iterator[list[str]]:
        first = len(self.module.imports)
        for number, (start, end) in enumerate(self.module.bodies):
            index = first + number
            name = self.module.names[index]
            kind = self.module.kinds[self.module.kind_of[index]]
            also = [_label(n) for n in self.module.exported.get(index, [])[1:]]
            yield [
                "", f"# {index}: ({', '.join(kind.given)}) -> ({', '.join(kind.returned)})",
                *(line for label in dict.fromkeys([name, *also]) for line in (f".globl {label}", f"{label}:")),
                *self._body(start, end),
            ]

    def _body(self, start: int, end: int) -> Iterator[str]:
        """One line for everything that belongs together, with a semicolon between instructions."""
        reader = Reader(self.module.data, start)
        reader.list(lambda: (reader.number(), reader.byte()))
        line: list[str] = []
        while reader.at < end:
            operation = self._operation(reader)
            line.append(self._write(operation, reader))
            if operation.ends or operation.name.startswith("call"):
                yield f"  {'; '.join(line)}"
                line = []
        if reader.at != end:
            raise WasmError(f"a function ends at {reader.at:#x} instead of {end:#x}")

    @staticmethod
    def _operation(reader: Reader) -> Operation:
        code = reader.byte()
        match code:
            case 0xFC:
                found = MORE.get(code := reader.number())
            case 0xFD:
                return _vector(reader.number())
            case 0xFE:
                return _atomic(reader.number())
            case _:
                found = OPERATIONS.get(code)
        if found is None:
            raise WasmError(f"unknown instruction {code:#x} at {reader.at:#x}")
        return found

    def _write(self, operation: Operation, reader: Reader) -> str:
        shown: list[str] = []
        for part in operation.rest:
            match part:
                case "u":
                    shown.append(str(reader.number()))
                case "s":
                    shown.append(self._number(operation, reader.signed()))
                case "f":
                    shown.append(f"{struct.unpack('<f', reader.take(4))[0]:g}")
                case "d":
                    shown.append(repr(struct.unpack("<d", reader.take(8))[0]))
                case "b":
                    if (kind := reader.signed()) != -64:
                        shown.append(KINDS.get(kind & 0x7F, "") if kind < 0 else str(self.module.kinds[kind]))
                case "m":
                    if reader.number() & 0x40:
                        reader.number()
                    if offset := reader.number():
                        shown.append(str(offset))
                case "t":
                    shown += map(str, [*reader.list(reader.number), reader.number()])
                case "T":
                    reader.list(reader.byte)
                case "v":
                    shown.append(reader.take(16).hex())
                case "0":
                    reader.byte()
                case "F":
                    shown.append(self.module.names[reader.number()])
        if "indirect" in operation.name:
            kind = int(shown[0])
            self.called.add(kind)
            return f"{operation.name} {self._table(self.module.kinds[kind])}"
        return f"{operation.name} {', '.join(shown)}".rstrip()

    def _number(self, operation: Operation, value: int) -> str:
        if operation.name == "i32.const" and value > 0:
            if value not in self.strings and (text := self.module.string(value)):
                self.strings[value] = text
            if value in self.strings:
                return f"STR_{value:x}"
        return str(value)

    @staticmethod
    def _table(kind: Kind) -> str:
        return f"ANY_{kind}"

    def data(self) -> Iterator[str]:
        """The strings, and for every type of call through a pointer the functions it can reach."""
        by_kind: dict[Kind, list[str]] = defaultdict(list)
        for index in self.module.in_table:
            by_kind[self.module.kinds[self.module.kind_of[index]]].append(self.module.names[index])
        for kind in dict.fromkeys([*(self.module.kinds[n] for n in sorted(self.called)), *by_kind]):
            yield f".globl {self._table(kind)}"
            yield f"{self._table(kind)}:"
            yield from (f"  .long {name}" for name in by_kind[kind])
        for address, text in sorted(self.strings.items()):
            yield f".globl STR_{address:x}"
            yield f"STR_{address:x}: .asciz {json.dumps(text, ensure_ascii=False)}"

    def imports(self) -> Iterator[str]:
        for index, found in enumerate(self.module.imports):
            name = self.module.names[index]
            yield f".globl {name}"
            yield f"{name}: .long 0  # {found.module}.{found.name}"
