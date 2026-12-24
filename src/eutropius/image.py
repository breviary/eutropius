"""What a compiled program says about itself: PE (`.exe`, `.dll`) and ELF (`.so`) files.

Read here: where code and data are loaded, where functions begin and end, which names are left, and
which places hold a pointer. A stripped file still has most of it, because the system needs it to
load the program and to unwind the stack.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import Enum


class ImageError(Exception):
    """The file is not a program that can be read."""


class Processor(Enum):
    X86 = "x86"
    X64 = "x86-64"
    ARM64 = "arm64"

    @property
    def pointer_size(self) -> int:
        return 4 if self is Processor.X86 else 8


@dataclass(frozen=True, slots=True)
class Segment:
    address: int
    data: bytes
    size: int
    """In memory. More than the data: the rest starts as zeros."""
    is_code: bool

    @property
    def end(self) -> int:
        return self.address + self.size


@dataclass(slots=True)
class Image:
    processor: Processor
    segments: list[Segment] = field(default_factory=list)
    functions: dict[int, list[tuple[int, int]]] = field(default_factory=dict)
    """Start -> the ranges it consists of. No ranges: only the start is known."""
    names: dict[int, str] = field(default_factory=dict)
    imports: dict[int, str] = field(default_factory=dict)
    """Place that the system fills with the address of something in another file -> its name."""
    pointers: dict[int, int] = field(default_factory=dict)
    code: list[tuple[int, int]] = field(default_factory=list)
    """Start and end of what can hold instructions. A segment of code can hold data as well."""
    is_relocated: bool = False
    """The file lists every absolute address in it."""
    offsets_from: int | None = None
    """Where 32-bit code for Linux counts from when it jumps through a table."""

    def segment(self, address: int) -> Segment | None:
        return next((s for s in self.segments if s.address <= address < s.end), None)

    def is_code(self, address: int) -> bool:
        return any(start <= address < end for start, end in self.code)

    def read(self, address: int, size: int) -> bytes:
        segment = self.segment(address)
        if segment is None:
            return b""
        at = address - segment.address
        return segment.data[at : at + size].ljust(min(size, segment.end - address), b"\0")

    def number(self, address: int, size: int) -> int:
        return int.from_bytes(self.read(address, size), "little")

    def text(self, address: int, limit: int = 4096) -> str:
        return self.read(address, limit).split(b"\0")[0].decode("utf-8", "replace")

    def find_pointers(self) -> None:
        """Without relocations: every aligned value in the data that is an address of the image."""
        step = self.processor.pointer_size
        form = "<I" if step == 4 else "<Q"
        low = min(s.address for s in self.segments)
        high = max(s.end for s in self.segments)
        for segment in self.segments:
            if segment.is_code:
                continue
            whole = segment.data[: len(segment.data) // step * step]
            for index, (value,) in enumerate(struct.iter_unpack(form, whole)):
                if low <= value < high and self.segment(value):
                    self.pointers[segment.address + index * step] = value


def read_image(data: bytes) -> Image:
    try:
        if data[:2] == b"MZ":
            return Portable(data).read()
        if data[:4] == b"\x7fELF":
            return Elf(data).read()
    except (struct.error, IndexError) as error:
        raise ImageError(f"the file is damaged or cut off: {error}") from error
    raise ImageError("not a PE file (.exe, .dll) or an ELF file (.so)")


# -- Windows ---------------------------------------------------------------

EXPORTS, IMPORTS, EXCEPTIONS, RELOCATIONS, DELAYED = 0, 1, 3, 5, 13
"""Places in the list of tables of a PE file."""
CHAINED = 4
"""Flag of unwind information: the range belongs to the function of another entry."""


class Portable:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def read(self) -> Image:
        data = self.data
        header = struct.unpack_from("<I", data, 0x3C)[0]
        if data[header : header + 4] != b"PE\0\0":
            raise ImageError("an MS-DOS or 16-bit program, not a PE file")
        machine, count, _, _, _, optional_size, _ = struct.unpack_from("<HHIIIHH", data, header + 4)
        processors = {0x14C: Processor.X86, 0x8664: Processor.X64, 0xAA64: Processor.ARM64}
        if machine not in processors:
            raise ImageError(f"unsupported processor in a PE file: {machine:#x}")
        self.image = image = Image(processors[machine])
        optional = header + 24
        is_wide = struct.unpack_from("<H", data, optional)[0] == 0x20B
        entry = struct.unpack_from("<I", data, optional + 16)[0]
        self.base = struct.unpack_from("<Q" if is_wide else "<I", data, optional + (24 if is_wide else 28))[0]
        tables = optional + (112 if is_wide else 96)
        tables_count = struct.unpack_from("<I", data, tables - 4)[0]
        self.tables = [struct.unpack_from("<II", data, tables + 8 * n) for n in range(tables_count)]
        if len(self.tables) > 14 and self.tables[14][0]:
            raise ImageError("a .NET program: it holds no machine code")
        for number in range(count):
            section = optional + optional_size + 40 * number
            size, address, raw_size, raw = struct.unpack_from("<IIII", data, section + 8)
            flags = struct.unpack_from("<I", data, section + 36)[0]
            size = max(size, raw_size) if not size else size
            content = data[raw : raw + min(raw_size, size)]
            image.segments.append(Segment(self.base + address, content, size, bool(flags & 0x20000000)))
            if flags & 0x20000000:
                image.code.append((self.base + address, self.base + address + len(content)))
        if entry:
            image.functions.setdefault(self.base + entry, [])
        self.exports()
        self.imports(IMPORTS, 20, 12, 0, 16)
        self.imports(DELAYED, 32, 4, 16, 12)
        self.unwind()
        self.relocations()
        return image

    def table(self, number: int) -> tuple[int, int]:
        address, size = self.tables[number] if number < len(self.tables) else (0, 0)
        return (self.base + address, size) if address and size else (0, 0)

    def exports(self) -> None:
        image = self.image
        start, size = self.table(EXPORTS)
        if not start:
            return
        ordinal, count, named, functions, names, ordinals = struct.unpack("<IIIIII", image.read(start + 16, 24))
        given = {
            image.number(self.base + ordinals + 2 * n, 2): image.text(
                self.base + image.number(self.base + names + 4 * n, 4)
            )
            for n in range(named)
        }
        for index in range(count):
            address = self.base + image.number(self.base + functions + 4 * index, 4)
            if address == self.base or start <= address < start + size:
                continue  # a hole, or something in another file
            image.names[address] = given.get(index, f"Ordinal_{ordinal + index}")
            if image.is_code(address):
                image.functions.setdefault(address, [])

    def imports(self, number: int, step: int, name_at: int, names_at: int, slots_at: int) -> None:
        image, pointer = self.image, self.image.processor.pointer_size
        at, _ = self.table(number)
        while at:
            entry = image.read(at, step)
            name, names, slots = (int.from_bytes(entry[p : p + 4], "little") for p in (name_at, names_at, slots_at))
            if not name or not slots:
                return
            index = 0
            while value := image.number(self.base + (names or slots) + index * pointer, pointer):
                if value >> (8 * pointer - 1):
                    library = image.text(self.base + name).rpartition(".")[0]
                    called = f"{library}_{value & 0xFFFF}"
                else:
                    called = image.text(self.base + (value & 0x7FFFFFFF) + 2)
                image.imports[self.base + slots + index * pointer] = called
                index += 1
            at += step

    def unwind(self) -> None:
        """Every function that uses the stack is listed, with its end. Not on 32-bit x86."""
        image = self.image
        start, size = self.table(EXCEPTIONS)
        if not start or image.processor is Processor.X86:
            return
        if image.processor is Processor.ARM64:
            for at in range(start, start + size, 8):
                begin, packed = struct.unpack("<II", image.read(at, 8))
                if not begin:
                    continue
                if packed & 3:
                    length = (packed >> 2 & 0x7FF) * 4
                else:
                    length = (image.number(self.base + packed, 4) & 0x3FFFF) * 4
                begin += self.base
                image.functions.setdefault(begin, []).append((begin, begin + length))
            return
        for at in range(start, start + size, 12):
            begin, end, info = struct.unpack("<III", image.read(at, 12))
            if not begin:
                continue
            owner = begin
            for _ in range(32):  # a chain is short, but a damaged file could hold a circle
                first, _, codes = image.read(self.base + info, 3)
                if not first >> 3 & CHAINED:
                    break
                owner, _, info = struct.unpack("<III", image.read(self.base + info + 4 + (codes + 1 & ~1) * 2, 12))
            image.functions.setdefault(self.base + owner, []).append((self.base + begin, self.base + end))

    def relocations(self) -> None:
        image = self.image
        at, size = self.table(RELOCATIONS)
        end = at + size
        image.is_relocated = bool(at)
        if not at:
            image.find_pointers()
        while at < end:
            page, length = struct.unpack("<II", image.read(at, 8))
            if length < 8:
                break
            for (entry,) in struct.iter_unpack("<H", image.read(at + 8, (length - 8) // 2 * 2)):
                if entry >> 12 in {3, 10}:
                    place = self.base + page + (entry & 0xFFF)
                    image.pointers[place] = image.number(place, 4 if entry >> 12 == 3 else 8)
            at += length


# -- Linux and Android -----------------------------------------------------


class Elf:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def read(self) -> Image:
        data = self.data
        if data[5] != 1:
            raise ImageError("big-endian ELF files are not supported")
        self.is_wide = data[4] == 2
        kind, machine = struct.unpack_from("<HH", data, 16)
        processors = {3: Processor.X86, 62: Processor.X64, 183: Processor.ARM64}
        if machine not in processors:
            raise ImageError(f"unsupported processor in an ELF file: number {machine}")
        self.image = image = Image(processors[machine])
        if self.is_wide:
            entry, programs, _ = struct.unpack_from("<QQQ", data, 24)
            size, count = struct.unpack_from("<HH", data, 54)
        else:
            entry, programs, _ = struct.unpack_from("<III", data, 24)
            size, count = struct.unpack_from("<HH", data, 42)
        dynamic = frames = 0
        for number in range(count):
            at = programs + size * number
            if self.is_wide:
                kind, flags, offset, address, _, in_file, in_memory, _ = struct.unpack_from("<IIQQQQQQ", data, at)
            else:
                kind, offset, address, _, in_file, in_memory, flags, _ = struct.unpack_from("<IIIIIIII", data, at)
            if kind == 1 and in_memory:
                image.segments.append(
                    Segment(address, data[offset : offset + in_file], in_memory, bool(flags & 1))
                )
            elif kind == 2:
                dynamic = address
            elif kind == 0x6474E550:
                frames = address
        if frames:
            self.frames(frames)
        self.sections()
        if not image.code:
            ends = [end for ranges in image.functions.values() for _, end in ranges]
            for segment in image.segments:
                if segment.is_code:
                    first = min((f for f in image.functions if segment.address <= f < segment.end), default=segment.address)
                    last = max((e for e in ends if e <= segment.end), default=segment.end)
                    image.code.append((first, last))
        if entry:
            image.functions.setdefault(entry, [])
        if dynamic:
            self.dynamic(dynamic)
        else:
            image.find_pointers()
        return image

    def sections(self) -> None:
        """Which parts are code, and all symbols if the file was not stripped.

        The system does not need this to run the program, so it can be missing.
        """
        data = self.data
        if self.is_wide:
            start, (size, count) = struct.unpack_from("<Q", data, 40)[0], struct.unpack_from("<HH", data, 58)
        else:
            start, (size, count) = struct.unpack_from("<I", data, 32)[0], struct.unpack_from("<HH", data, 46)
        if not start or start + size * count > len(data):
            return
        found = []
        for number in range(count):
            at = start + size * number
            form, first = ("<IIQQQQIIQQ", at) if self.is_wide else ("<IIIIIIIIII", at)
            found.append(struct.unpack_from(form, data, first))
            _, kind, flags, address, _, length, *_ = found[-1]
            if kind == 1 and flags & 4 and length:
                self.image.code.append((address, address + length))
        for _, kind, _, _, offset, length, link, _, _, _ in found:
            if kind == 2 and link < len(found):
                names = data[found[link][4] : found[link][4] + found[link][5]]
                self.symbols(data[offset : offset + length], names)

    def symbols(self, table: bytes, names: bytes) -> list[tuple[str, int]]:
        found: list[tuple[str, int]] = []
        for entry in struct.iter_unpack("<IBBHQQ" if self.is_wide else "<IIIBBH", table):
            if self.is_wide:
                name_at, info, _, section, address, size = entry
            else:
                name_at, address, size, info, _, section = entry
            name = names[name_at : names.find(b"\0", name_at)].decode("utf-8", "replace")
            found.append((name, address if section else 0))
            kind = info & 15
            if not section or not name or kind not in {1, 2, 10}:
                continue
            self.image.names.setdefault(address, name)
            if kind != 1 and self.image.is_code(address):
                ranges = self.image.functions.setdefault(address, [])
                if size and not ranges:
                    ranges.append((address, address + size))
        return found

    def dynamic(self, at: int) -> None:
        image = self.image
        word = 8 if self.is_wide else 4
        tags: dict[int, int] = {}
        while (tag := image.number(at, word)) != 0:
            tags.setdefault(tag, image.number(at + word, word))
            at += 2 * word
        image.is_relocated = any(tag in tags for tag in (7, 17, 35, 36, 0x6000000F, 0x60000011))
        if not self.is_wide:
            image.offsets_from = tags.get(3)
        symbols: list[tuple[str, int]] = []
        if (table := tags.get(6)) and (names := tags.get(5)):
            entry = tags.get(11, 24 if self.is_wide else 16)
            # No count is written anywhere, but the names follow the symbols in every linker.
            size = (names - table) // entry * entry if names > table else self.hashed(tags) * entry
            symbols = self.symbols(image.read(table, size), image.read(names, tags.get(10, 0)))
        image.pointers.update(self.relative(tags.get(36, 0) or tags.get(0x6FFFE000, 0),
                                            tags.get(35, 0) or tags.get(0x6FFFE001, 0), word))
        plain_size = 3 * word if tags.get(20, 7) == 7 else 2 * word
        lists = [
            (tags.get(7, 0), tags.get(8, 0), 3 * word),
            (tags.get(17, 0), tags.get(18, 0), 2 * word),
            (tags.get(23, 0), tags.get(2, 0), plain_size),
        ]
        entries = [e for start, size, step in lists if start for e in self.entries(start, size, step)]
        for start, size in ((0x60000011, 0x60000012), (0x6000000F, 0x60000010)):
            if start in tags:
                entries += self.packed(image.read(tags[start], tags.get(size, 0)))
        for place, info, addend in entries:
            index = info >> (32 if self.is_wide else 8)
            if index and index < len(symbols):
                name, address = symbols[index]
                if address:
                    image.pointers[place] = address + (addend or 0)
                elif name:
                    image.imports[place] = name
            elif not index:
                value = image.number(place, word) if addend is None else addend
                if image.segment(value):
                    image.pointers[place] = value

    def hashed(self, tags: dict[int, int]) -> int:
        return self.image.number(tags[4] + 4, 4) if 4 in tags else 0

    def entries(self, start: int, size: int, step: int) -> Iterator[tuple[int, int, int | None]]:
        word = 8 if self.is_wide else 4
        for at in range(start, start + size, step):
            addend = None
            if step == 3 * word:
                addend = int.from_bytes(self.image.read(at + 2 * word, word), "little", signed=True)
            yield self.image.number(at, word), self.image.number(at + word, word), addend

    def relative(self, start: int, size: int, word: int) -> dict[int, int]:
        """RELR: an address, then bitmaps for the words after it."""
        found: dict[int, int] = {}
        place = 0
        for at in range(start, start + size, word) if start else ():
            entry = self.image.number(at, word)
            if not entry & 1:
                found[entry] = self.image.number(entry, word)
                place = entry + word
                continue
            for bit in range(1, 8 * word):
                if entry >> bit & 1:
                    target = place + (bit - 1) * word
                    found[target] = self.image.number(target, word)
            place += (8 * word - 1) * word
        return found

    def packed(self, data: bytes) -> list[tuple[int, int, int | None]]:
        """The compressed relocations of Android: groups that share a step, a kind or an addend."""
        if data[:4] != b"APS2":
            return []
        numbers = _signed_numbers(data[4:])
        count, place = next(numbers), next(numbers)
        found: list[tuple[int, int, int | None]] = []
        addend = 0
        while len(found) < count:
            size, flags = next(numbers), next(numbers)
            step = next(numbers) if flags & 2 else None
            shared = next(numbers) if flags & 1 else None
            has_addend = bool(flags & 8)
            if has_addend and flags & 4:
                addend += next(numbers)
            elif not has_addend:
                addend = 0
            for _ in range(size):
                place += next(numbers) if step is None else step
                info = next(numbers) if shared is None else shared
                if has_addend and not flags & 4:
                    addend += next(numbers)
                found.append((place, info, addend if has_addend else None))
        return found

    def frames(self, header: int) -> None:
        """The table for unwinding the stack lists every function, in stripped files too."""
        image = self.image
        _, _, count_form, table_form = image.read(header, 4)
        if table_form != 0x3B or count_form != 0x03:
            return
        for index in range(image.number(header + 8, 4)):
            begin, frame = struct.unpack("<ii", image.read(header + 12 + 8 * index, 8))
            begin, frame = header + begin, header + frame
            length = image.number(frame + 12, 4)
            ranges = image.functions.setdefault(begin, [])
            if length and not ranges:
                ranges.append((begin, begin + length))


def _signed_numbers(data: bytes) -> Iterator[int]:
    value = shift = 0
    for byte in data:
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            yield value - (1 << shift) if byte & 0x40 else value
            value = shift = 0
