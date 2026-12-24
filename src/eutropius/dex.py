"""Write the code of an Android app, `.dex` or `.apk`, as smali that can be indexed.

A dex file keeps the names and types of everything it calls, so nothing has to be guessed. What the
app uses from outside, such as Android itself, is written as declarations without a body.
"""

from __future__ import annotations

import io
import json
import struct
import zipfile
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import Enum, auto

NO_INDEX = 0xFFFFFFFF


class DexError(Exception):
    """The file is not a dex file that can be read."""


class Names(Enum):
    """What the index in an instruction refers to."""

    NOTHING = auto()
    STRING = auto()
    TYPE = auto()
    FIELD = auto()
    METHOD = auto()
    PROTOTYPE = auto()
    OTHER = auto()


@dataclass(frozen=True, slots=True)
class Operation:
    name: str
    form: str
    """As in the documentation of Dalvik: units, registers, and what the rest is."""
    names: Names = Names.NOTHING


def _operations() -> dict[int, Operation]:
    table: dict[int, Operation] = {}

    def add(code: int, form: str, written: str, names: Names = Names.NOTHING) -> None:
        for shift, name in enumerate(written.split()):
            table[code + shift] = Operation(name, form, names)

    kinds = ("", "-wide", "-object", "-boolean", "-byte", "-char", "-short")
    math = "add sub mul div rem and or xor shl shr ushr"
    binary = " ".join(
        [f"{m}-{kind}" for kind in ("int", "long") for m in math.split()]
        + [f"{m}-{kind}" for kind in ("float", "double") for m in math.split()[:5]]
    )
    add(0x00, "10x", "nop")
    for code, name in ((0x01, "move"), (0x04, "move-wide"), (0x07, "move-object")):
        add(code, "12x", name)
        add(code + 1, "22x", f"{name}/from16")
        add(code + 2, "32x", f"{name}/16")
    add(0x0A, "11x", "move-result move-result-wide move-result-object move-exception")
    add(0x0E, "10x", "return-void")
    add(0x0F, "11x", "return return-wide return-object")
    add(0x12, "11n", "const/4")
    add(0x13, "21s", "const/16")
    add(0x14, "31i", "const")
    add(0x15, "21h", "const/high16")
    add(0x16, "21s", "const-wide/16")
    add(0x17, "31i", "const-wide/32")
    add(0x18, "51l", "const-wide")
    add(0x19, "21h", "const-wide/high16")
    add(0x1A, "21c", "const-string", Names.STRING)
    add(0x1B, "31c", "const-string/jumbo", Names.STRING)
    add(0x1C, "21c", "const-class", Names.TYPE)
    add(0x1D, "11x", "monitor-enter monitor-exit")
    add(0x1F, "21c", "check-cast", Names.TYPE)
    add(0x20, "22c", "instance-of", Names.TYPE)
    add(0x21, "12x", "array-length")
    add(0x22, "21c", "new-instance", Names.TYPE)
    add(0x23, "22c", "new-array", Names.TYPE)
    add(0x24, "35c", "filled-new-array", Names.TYPE)
    add(0x25, "3rc", "filled-new-array/range", Names.TYPE)
    add(0x26, "31t", "fill-array-data")
    add(0x27, "11x", "throw")
    add(0x28, "10t", "goto")
    add(0x29, "20t", "goto/16")
    add(0x2A, "30t", "goto/32")
    add(0x2B, "31t", "packed-switch sparse-switch")
    add(0x2D, "23x", "cmpl-float cmpg-float cmpl-double cmpg-double cmp-long")
    add(0x32, "22t", "if-eq if-ne if-lt if-ge if-gt if-le")
    add(0x38, "21t", "if-eqz if-nez if-ltz if-gez if-gtz if-lez")
    add(0x44, "23x", " ".join(f"{to}{kind}" for to in ("aget", "aput") for kind in kinds))
    add(0x52, "22c", " ".join(f"{to}{kind}" for to in ("iget", "iput") for kind in kinds), Names.FIELD)
    add(0x60, "21c", " ".join(f"{to}{kind}" for to in ("sget", "sput") for kind in kinds), Names.FIELD)
    calls = ("virtual", "super", "direct", "static", "interface")
    add(0x6E, "35c", " ".join(f"invoke-{call}" for call in calls), Names.METHOD)
    add(0x74, "3rc", " ".join(f"invoke-{call}/range" for call in calls), Names.METHOD)
    add(0x7B, "12x", "neg-int not-int neg-long not-long neg-float neg-double"
        " int-to-long int-to-float int-to-double long-to-int long-to-float long-to-double"
        " float-to-int float-to-long float-to-double double-to-int double-to-long double-to-float"
        " int-to-byte int-to-char int-to-short")
    add(0x90, "23x", binary)
    add(0xB0, "12x", " ".join(f"{name}/2addr" for name in binary.split()))
    literal = "add-int rsub-int mul-int div-int rem-int and-int or-int xor-int"
    add(0xD0, "22s", " ".join(name if name == "rsub-int" else f"{name}/lit16" for name in literal.split()))
    add(0xD8, "22b", " ".join(f"{name}/lit8" for name in f"{literal} shl-int shr-int ushr-int".split()))
    add(0xFA, "45cc", "invoke-polymorphic", Names.METHOD)
    add(0xFB, "4rcc", "invoke-polymorphic/range", Names.METHOD)
    add(0xFC, "35c", "invoke-custom", Names.OTHER)
    add(0xFD, "3rc", "invoke-custom/range", Names.OTHER)
    add(0xFE, "21c", "const-method-handle", Names.OTHER)
    add(0xFF, "21c", "const-method-type", Names.PROTOTYPE)
    return table


OPERATIONS = _operations()
FLAGS = {
    0x1: "public", 0x2: "private", 0x4: "protected", 0x8: "static", 0x10: "final",
    0x200: "interface", 0x400: "abstract", 0x1000: "synthetic", 0x2000: "annotation", 0x4000: "enum",
}
METHOD_FLAGS = {
    0x20: "synchronized", 0x40: "bridge", 0x80: "varargs", 0x100: "native", 0x800: "strictfp",
    0x10000: "constructor", 0x20000: "declared-synchronized",
}


@dataclass(frozen=True, slots=True)
class Member:
    owner: str
    name: str
    kind: str
    """`(I)V` of a method, `I` of a field."""

    def __str__(self) -> str:
        return f"{self.owner}->{self.name}{'' if self.kind.startswith('(') else ':'}{self.kind}"


@dataclass(slots=True)
class Outside:
    """What the app uses but does not contain."""

    types: set[str] = field(default_factory=set)
    members: dict[str, set[Member]] = field(default_factory=lambda: defaultdict(set))


class Dex:
    def __init__(self, data: bytes) -> None:
        if data[:4] != b"dex\n":
            raise DexError("not a dex file")
        self.data = data
        try:
            sizes = struct.unpack_from("<14I", data, 0x38)
        except struct.error as error:
            raise DexError("the file is cut off") from error
        (strings, strings_at, types, types_at, protos, protos_at, fields, fields_at,
         methods, methods_at, self.class_count, self.classes_at, _, _) = sizes
        self.strings = [self._string(at) for (at,) in self._rows("<I", strings_at, strings)]
        self.types = [self.strings[index] for (index,) in self._rows("<I", types_at, types)]
        self.prototypes = [
            f"({''.join(self._type_list(given))}){self.types[returned]}"
            for _, returned, given in self._rows("<III", protos_at, protos)
        ]
        self.fields = [
            Member(self.types[owner], self.strings[name], self.types[kind])
            for owner, kind, name in self._rows("<HHI", fields_at, fields)
        ]
        self.methods = [
            Member(self.types[owner], self.strings[name], self.prototypes[kind])
            for owner, kind, name in self._rows("<HHI", methods_at, methods)
        ]

    def _rows(self, form: str, start: int, count: int) -> Iterator[tuple[int, ...]]:
        return struct.iter_unpack(form, self.data[start : start + struct.calcsize(form) * count])

    def _number(self, at: int) -> tuple[int, int]:
        value = shift = 0
        while True:
            byte = self.data[at]
            at += 1
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value, at
            shift += 7

    def _string(self, at: int) -> str:
        _, at = self._number(at)
        raw = self.data[at : self.data.index(b"\0", at)].replace(b"\xc0\x80", b"\0")
        text = raw.decode("utf-8", "surrogatepass")  # pairs of surrogates are written one by one
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")

    def _type_list(self, at: int) -> list[str]:
        if not at:
            return []
        count = struct.unpack_from("<I", self.data, at)[0]
        return [self.types[index] for (index,) in self._rows("<H", at + 4, count)]

    # -- classes -----------------------------------------------------------

    def classes(self) -> Iterator[tuple[str, list[str]]]:
        """The name of every class and its lines."""
        for row in self._rows("<8I", self.classes_at, self.class_count):
            kind, flags, base, interfaces, source, _, members, _ = row
            name = self.types[kind]
            lines = [f".class {_flags(flags, FLAGS)}{name}"]
            if base != NO_INDEX:
                lines.append(f".super {self.types[base]}")
            if source != NO_INDEX:
                lines.append(f".source {json.dumps(self.strings[source])}")
            lines += [f".implements {interface}" for interface in self._type_list(interfaces)]
            if members:
                lines += self._members(members)
            yield name, lines

    def _members(self, at: int) -> Iterator[str]:
        counts = []
        for _ in range(4):
            count, at = self._number(at)
            counts.append(count)
        for number in counts[:2]:
            index = 0
            for _ in range(number):
                step, at = self._number(at)
                flags, at = self._number(at)
                index += step
                found = self.fields[index]
                yield f".field {_flags(flags, FLAGS)}{found.name}:{found.kind}"
        for number in counts[2:]:
            index = 0
            for _ in range(number):
                step, at = self._number(at)
                flags, at = self._number(at)
                code, at = self._number(at)
                index += step
                found = self.methods[index]
                yield ""
                yield f".method {_flags(flags, FLAGS | METHOD_FLAGS)}{found.name}{found.kind}"
                if code:
                    yield from self._code(code)
                yield ".end method"

    # -- instructions ------------------------------------------------------

    def _code(self, at: int) -> Iterator[str]:
        registers, _, _, tries, _, size = struct.unpack_from("<HHHHII", self.data, at)
        yield f"  .registers {registers}"
        units = struct.unpack_from(f"<{size}H", self.data, at + 16)
        found = list(self._instructions(units))
        targets: dict[int, None] = {}
        for _, _, _, target in found:
            if target is not None:
                targets[target] = None
        labels = {place: f":L{number}" for number, place in enumerate(sorted(targets))}
        for place, name, operands, target in found:
            if place in labels:
                yield f"  {labels[place]}"
            shown = [*filter(None, [operands]), *([labels[target]] if target is not None else [])]
            yield f"  {name} {', '.join(shown)}".rstrip()
        if tries:
            for caught in self._caught(at + 16 + 2 * (size + size % 2), tries):
                yield f"  .catch {caught}"

    def _caught(self, at: int, tries: int) -> list[str]:
        """The types of exceptions that the method handles."""
        at += 8 * tries
        count, at = self._number(at)
        found: dict[str, None] = {}
        for _ in range(count):
            size, at = self._number(at)
            # Signed: zero or less means that everything else is caught as well.
            length = 7 * max((size.bit_length() + 6) // 7, 1)
            signed = size - (1 << length) if size >> (length - 1) & 1 else size
            for _ in range(abs(signed)):
                kind, at = self._number(at)
                _, at = self._number(at)
                found[self.types[kind]] = None
            if signed <= 0:
                _, at = self._number(at)
        return list(found)

    def _instructions(self, units: tuple[int, ...]) -> Iterator[tuple[int, str, str, int | None]]:
        """Place, name, operands and the place it jumps to."""
        at = 0
        while at < len(units):
            unit = units[at]
            code, high = unit & 0xFF, unit >> 8
            if not code and high in {1, 2, 3}:  # the table of a `switch` or an array
                if high == 3:
                    size = units[at + 2] | units[at + 3] << 16
                    at += 4 + (units[at + 1] * size + 1) // 2
                else:
                    at += 4 + 2 * units[at + 1] if high == 1 else 2 + 4 * units[at + 1]
                continue
            if (operation := OPERATIONS.get(code)) is None:
                raise DexError(f"unknown instruction {code:#x}: the file is damaged or encrypted")
            form = operation.form
            length = int(form[0])
            rest = units[at + 1 : at + length]
            operands, target = self._operands(operation, high, rest)
            yield at, operation.name, operands, None if target is None else at + target
            at += length

    def _operands(self, operation: Operation, high: int, rest: tuple[int, ...]) -> tuple[str, int | None]:
        low, top = high & 15, high >> 4
        named = lambda index: self._named(operation.names, index)  # noqa: E731
        match operation.form:
            case "10x":
                return "", None
            case "12x":
                return f"v{low}, v{top}", None
            case "11n":
                return f"v{low}, {_signed(top, 4):#x}", None
            case "11x":
                return f"v{high}", None
            case "10t":
                return "", _signed(high, 8)
            case "20t":
                return "", _signed(rest[0], 16)
            case "30t":
                return "", _signed(rest[0] | rest[1] << 16, 32)
            case "22x":
                return f"v{high}, v{rest[0]}", None
            case "32x":
                return f"v{rest[0]}, v{rest[1]}", None
            case "21t":
                return f"v{high}", _signed(rest[0], 16)
            case "22t":
                return f"v{low}, v{top}", _signed(rest[0], 16)
            case "21s" | "21h":
                return f"v{high}, {_signed(rest[0], 16):#x}{'0000' if operation.form == '21h' else ''}", None
            case "21c":
                return f"v{high}, {named(rest[0])}", None
            case "22c":
                return f"v{low}, v{top}, {named(rest[0])}", None
            case "23x":
                return f"v{high}, v{rest[0] & 0xFF}, v{rest[0] >> 8}", None
            case "22s":
                return f"v{low}, v{top}, {_signed(rest[0], 16):#x}", None
            case "22b":
                return f"v{high}, v{rest[0] & 0xFF}, {_signed(rest[0] >> 8, 8):#x}", None
            case "31i":
                return f"v{high}, {_signed(rest[0] | rest[1] << 16, 32):#x}", None
            case "31t":
                return f"v{high}", None
            case "31c":
                return f"v{high}, {named(rest[0] | rest[1] << 16)}", None
            case "51l":
                return f"v{high}, {_signed(sum(unit << 16 * n for n, unit in enumerate(rest)), 64):#x}", None
            case "35c" | "45cc":
                given = [rest[1] >> shift & 15 for shift in (0, 4, 8, 12)] + [low]
                return f"{{{', '.join(f'v{register}' for register in given[:top])}}}, {named(rest[0])}", None
            case "3rc" | "4rcc":
                last = rest[1] + high - 1
                shown = f"v{rest[1]} .. v{last}" if high else ""
                return f"{{{shown}}}, {named(rest[0])}", None
        raise DexError(f"unknown form {operation.form}")

    def _named(self, names: Names, index: int) -> str:
        match names:
            case Names.STRING:
                return json.dumps(self.strings[index], ensure_ascii=False)
            case Names.TYPE:
                return self.types[index]
            case Names.FIELD:
                return str(self.fields[index])
            case Names.METHOD:
                return str(self.methods[index])
            case Names.PROTOTYPE:
                return self.prototypes[index]
        return f"other@{index}"


def _signed(value: int, bits: int) -> int:
    return value - (1 << bits) if value >> (bits - 1) & 1 else value


def _flags(flags: int, names: dict[int, str]) -> str:
    return "".join(f"{name} " for bit, name in names.items() if flags & bit)


def read_dex(data: bytes) -> list[Dex]:
    """All dex files in a dex file or an app."""
    if data[:2] != b"PK":
        return [Dex(data)]
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = [name for name in archive.namelist() if name.endswith(".dex") and "/" not in name]
        if not names:
            raise DexError("no code in the archive: it has no classes.dex")
        return [Dex(archive.read(name)) for name in sorted(names)]


def write_smali(files: list[Dex]) -> Iterator[tuple[str, list[str]]]:
    """Path and lines, one file per package, and one with declarations of what is outside."""
    packages: dict[str, list[str]] = defaultdict(list)
    inside: set[str] = set()
    outside = Outside()
    for dex in files:
        for name, lines in dex.classes():
            if name in inside:
                continue  # Android takes the first
            inside.add(name)
            packages[name[1:-1].rpartition("/")[0] or "default"] += [*lines, ""]
    for dex in files:
        outside.types.update(kind.lstrip("[") for kind in dex.types if kind.lstrip("[").startswith("L"))
        for member in (*dex.methods, *dex.fields):
            outside.members[member.owner.lstrip("[")].add(member)
    for package, lines in packages.items():
        yield f"{package}.smali", lines
    declared: list[str] = []
    for name in sorted(outside.types - inside):
        declared.append(f".class outside {name}")
        for member in sorted(outside.members.get(name, ()), key=str):
            if member.kind.startswith("("):
                declared += [f".method outside {member.name}{member.kind}", ".end method"]
            else:
                declared.append(f".field outside {member.name}:{member.kind}")
        declared.append("")
    yield "outside.smali", declared
