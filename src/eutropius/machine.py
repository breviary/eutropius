"""Find the functions of a program and write them as assembly that can be indexed.

A function is known from the tables of the file, because something calls it or points to it, or
because code follows where nothing else claims the place. In the text, every address has a name:
a function, a string, a table of functions, an import or a place in the data.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import Enum, auto
from functools import cached_property
from math import inf

import capstone

from .image import Image, Processor
from .mangled import class_of_type, readable

_ADDRESS = re.compile(r"#?0x([0-9a-f]+)$")
_NUMBER = re.compile(r"(?<![\w.])0x[0-9a-f]+\b")
_RELATIVE = re.compile(r"\brip ([+-]) (0x[0-9a-f]+|\d+)")
_FROM_TABLE = re.compile(r"dword ptr \[ebx \+ (0x[0-9a-f]+|\d+)\]$")
_WORD = re.compile(r"(?<![\w.#%])[a-z][a-z0-9.]*\b(?! ptr\b)")
_PAGE = re.compile(r"(\w+), #0x([0-9a-f]+)$")
_IN_PAGE = re.compile(r"^(?P<to>\w+), (?P<open>\[?)(?P<base>x\d+)(?:, #(?P<low>0x[0-9a-f]+|\d+))?\]?$")
_SCRATCH = re.compile(r"x1[67], ")
"""Registers that the ARM64 standard sets aside for code between caller and function."""
_KEYWORDS = frozenset({"ptr", "lsl", "lsr", "asr", "ror", "sxtw", "uxtw", "sxtx", "uxtx", "st"})
_TRAPS = frozenset({"int3", "ud2", "hlt", "brk", "udf"})
"""Instructions that never go on. The disassembler does not classify them."""
_FILLERS = frozenset({"int3", "nop", "udf"})
"""What compilers and linkers put between functions."""
_LANDINGS = frozenset({"endbr32", "endbr64", "bti"})
"""Mark where a jump may arrive, and do nothing else."""


class Flow(Enum):
    """Where the processor goes on after an instruction."""

    NEXT = auto()
    CALL = auto()
    MAYBE = auto()
    """A jump under a condition."""
    JUMP = auto()
    END = auto()


@dataclass(frozen=True, slots=True)
class Instruction:
    address: int
    size: int
    name: str
    operands: str
    flow: Flow

    @property
    def end(self) -> int:
        return self.address + self.size

    @property
    def is_last(self) -> bool:
        return self.flow in {Flow.JUMP, Flow.END}

    @property
    def is_padding(self) -> bool:
        return self.name in _FILLERS or self.name == "xchg" and self.operands == "ax, ax"

    @property
    def target(self) -> int | None:
        """Where it calls or jumps to, if that is written in the instruction."""
        if self.flow in {Flow.NEXT, Flow.END}:
            return None
        found = _ADDRESS.match(self.operands.rpartition(", ")[2])
        return int(found[1], 16) if found else None


@dataclass(slots=True)
class Function:
    start: int
    code: list[Instruction] = field(default_factory=list)


class Program:
    def __init__(self, image: Image) -> None:
        self.image = image
        machine, mode = {
            Processor.X86: (capstone.CS_ARCH_X86, capstone.CS_MODE_32),
            Processor.X64: (capstone.CS_ARCH_X86, capstone.CS_MODE_64),
            Processor.ARM64: (capstone.CS_ARCH_ARM64, capstone.CS_MODE_ARM),
        }[image.processor]
        self._capstone = capstone.Cs(machine, mode)
        self._detailed = capstone.Cs(machine, mode)
        self._detailed.detail = True
        self._flows: dict[tuple[str, int], Flow] = {}
        self.functions: dict[int, Function] = {}
        self._claimed: list[tuple[int, int, int]] = []
        """Start and end of a range, and the function it belongs to. Sorted."""
        self._guessed: set[int] = set()
        """Functions that nothing leads to. They give way when something leads into them."""
        self._find()

    # -- functions ---------------------------------------------------------

    def _find(self) -> None:
        image = self.image
        self._claimed = sorted((a, b, f) for f, ranges in image.functions.items() for a, b in ranges)
        for start, ranges in image.functions.items():
            if ranges:
                code = [i for a, b in sorted(ranges) for i in self._decode(a, b)]
                self.functions[start] = Function(start, code)
        pending = [start for start, ranges in image.functions.items() if not ranges]
        for function in self.functions.values():
            pending += self._leads_to(function)
        self._follow(pending)
        # In order: a pointer into the middle of a function, for a `switch`, comes after its start.
        for value in sorted({v for place, v in image.pointers.items() if not image.is_code(place)}):
            if value not in self.functions and image.is_code(value):
                self._follow([value])
        while found := list(self._unclaimed()):
            self._guessed.update(found)
            self._follow(found)

    def _follow(self, pending: list[int]) -> None:
        known = sorted({*pending, *self.functions})
        while pending:
            start = pending.pop()
            if start in self.functions or not self.image.is_code(start):
                continue
            if (owner := self.owner(start)) is not None:
                if owner not in self._guessed or start in self._guessed:
                    continue
                del self.functions[owner]
                self._claimed = [claim for claim in self._claimed if claim[2] != owner]
            following = known[at] if (at := bisect_right(known, start)) < len(known) else inf
            function = self._walk(start, following)
            if function is None or all(i.is_padding for i in function.code):
                continue
            self.functions[start] = function
            at = bisect_right(self._claimed, (start, inf, 0))
            self._claimed.insert(at, (start, function.code[-1].end, start))
            pending += self._leads_to(function)

    def _walk(self, start: int, following: int) -> Function | None:
        """Read up to the last instruction that a jump of the function can reach."""
        at = bisect_right(self._claimed, (start, inf, 0))
        limit = min(following, self._claimed[at][0] if at < len(self._claimed) else inf)
        function, reached = Function(start), start
        for instruction in self._decode(start, limit, stop=True):
            function.code.append(instruction)
            target, end = instruction.target, instruction.end
            if target is not None and end < target < limit:
                if instruction.flow is Flow.MAYBE:
                    reached = max(reached, target)
                elif instruction.flow is Flow.JUMP and not self._is_start(target, end):
                    reached = max(reached, target)
            if end <= reached:
                continue
            if instruction.is_last or instruction.flow is Flow.CALL and self._is_last(end, limit):
                return function
        return function if function.code and function.code[-1].end == limit else None

    def _is_start(self, target: int, end: int) -> bool:
        """Whether a jump ahead, from the last instruction before `end`, leaves the function."""
        if target % self._alignment:
            return False
        return not end % self._alignment or self._is_padded(end)

    @cached_property
    def _alignment(self) -> int:
        """What the addresses of most functions are a multiple of."""
        starts = [*self.image.functions, *self._swept[0]]
        step = 1
        while 2 * sum(start % (2 * step) == 0 for start in starts) > len(starts):
            step *= 2
        return step

    @cached_property
    def _swept(self) -> tuple[set[int], dict[int, int]]:
        """All targets of calls, and those of jumps with the last place that jumps there."""
        calls: set[int] = set()
        jumps: dict[int, int] = {}
        for start, end in self.image.code:
            for instruction in self._decode(start, end):
                if (target := instruction.target) is None:
                    continue
                if instruction.flow is Flow.CALL:
                    calls.add(target)
                else:
                    jumps[target] = instruction.address
        return {c for c in calls if self.image.is_code(c)}, jumps

    def _is_last(self, end: int, limit: float) -> bool:
        """After a call that never returns, there is only padding up to the next function."""
        start = next((i.address for i in self._decode(end, limit, stop=True) if not i.is_padding), end)
        if start == end or start % self._alignment:
            return False
        calls, jumps = self._swept
        return start in calls or jumps.get(start, 0) <= start  # a jump back: it is a loop

    def _is_padded(self, address: int) -> bool:
        return all(i.is_padding for i in self._decode(address, address + 1))

    def _decode(self, start: int, end: int, *, stop: bool = False) -> Iterator[Instruction]:
        segment = self.image.segment(start)
        if segment is None:
            return
        end = min(end, segment.end)
        at = start
        while at < end:
            size = min(end - at, 4096) if stop else end - at
            before = at
            for address, length, name, operands in self._capstone.disasm_lite(self.image.read(at, size), at):
                yield Instruction(address, length, name, operands, self._flow(address, length, name, operands))
                at = address + length
            if stop and at > before and size == 4096:
                continue  # an instruction can be cut in two where the piece ends
            if stop or at >= end:
                return
            at += 4 if self.image.processor is Processor.ARM64 else 1  # data between the code

    def _flow(self, address: int, size: int, name: str, operands: str) -> Flow:
        kind = (name, operands.count(","))
        if kind not in self._flows:
            self._flows[kind] = self._classify(next(self._detailed.disasm(self.image.read(address, size), address)))
        return self._flows[kind]

    @staticmethod
    def _classify(instruction: capstone.CsInsn) -> Flow:
        groups = {instruction.group_name(group) for group in instruction.groups}
        if "call" in groups:
            return Flow.CALL
        if groups & {"ret", "return", "iret"} or instruction.mnemonic in _TRAPS:
            return Flow.END
        if not groups & {"jump", "branch_relative"}:
            return Flow.NEXT
        return Flow.MAYBE if instruction.regs_read or len(instruction.operands) > 1 else Flow.JUMP

    def _leads_to(self, function: Function) -> list[int]:
        found: list[int] = []
        for instruction in function.code:
            target = instruction.target
            if target is None or target == function.start:
                continue
            if instruction.flow is Flow.CALL or self.owner(target) is None:
                found.append(target)
        for places in self.mentions(function).values():
            found += [a for a in places if self.image.is_code(a) and self.owner(a) is None]
        return found

    def _unclaimed(self) -> Iterator[int]:
        """The first instruction after the padding of every gap, if a function can be read there."""
        for at, end in self.image.code:
            ranges = [r for r in self._claimed if at <= r[0] < end]
            for start, stop, _ in [*ranges, (end, end, 0)]:
                if at < start and (first := self._after_padding(at, start)) is not None:
                    function = self._walk(first, start)
                    if function and not all(i.is_padding for i in function.code):
                        yield first
                at = max(at, stop)

    def _after_padding(self, start: int, end: int) -> int | None:
        if self.image.read(start, 1) == b"\xcc":  # what follows is code, also if it is a `nop`
            while start < end and self.image.read(start, 1) == b"\xcc":
                start += 1
            return start if start < end else None
        for instruction in self._decode(start, end):
            if not instruction.is_padding and self.image.read(instruction.address, 2) != b"\0\0":
                return instruction.address
        return None

    def owner(self, address: int) -> int | None:
        """The function whose code is at an address."""
        at = bisect_right(self._claimed, (address, inf, 0)) - 1
        if at >= 0 and self._claimed[at][0] <= address < self._claimed[at][1]:
            return self._claimed[at][2]
        return None

    # -- addresses ---------------------------------------------------------

    def mentions(self, function: Function) -> dict[int, list[int]]:
        """Address of an instruction -> the places in the program that its operands name."""
        found: dict[int, list[int]] = defaultdict(list)
        pages: dict[str, int] = {}
        for instruction in function.code:
            operands = instruction.operands
            if self.image.processor is Processor.ARM64:
                if instruction.name in {"adrp", "adr"} and (page := _PAGE.match(operands)):
                    pages[page[1]] = int(page[2], 16)
                    if instruction.name == "adr":
                        found[instruction.address].append(pages[page[1]])
                elif (used := _IN_PAGE.match(operands)) and used["base"] in pages:
                    if instruction.name in {"add", "ldr", "str", "ldrb", "strb", "ldrsw", "ldrh"}:
                        found[instruction.address].append(pages[used["base"]] + int(used["low"] or "0", 0))
                    if instruction.name in {"add", "ldr"}:
                        pages.pop(used["to"], None)
            elif used := _RELATIVE.search(operands):
                shift = int(used[2], 0) * (1 if used[1] == "+" else -1)
                found[instruction.address].append(instruction.end + shift)
            elif self.image.processor is Processor.X86 and self.image.is_relocated:
                places = range(instruction.address, instruction.end)
                found[instruction.address] += [v for p in places if (v := self.image.pointers.get(p)) is not None]
                if self.image.offsets_from and (used := _FROM_TABLE.match(operands)):
                    found[instruction.address].append(self.image.offsets_from + int(used[1], 0))
            elif instruction.target is None and "0x" in operands:
                values = [int(number, 16) for number in _NUMBER.findall(operands)]
                found[instruction.address] += [v for v in values if self.image.segment(v)]
        return found

    @cached_property
    def used(self) -> dict[int, dict[int, list[int]]]:
        return {start: self.mentions(function) for start, function in self.functions.items()}

    @cached_property
    def thunks(self) -> dict[int, int]:
        """Code that only jumps to where a place in the data points -> that place.

        Calls to other files, and in ELF files also many calls inside the file, go through it.
        """
        found: dict[int, int] = {}
        called = {t for f in self.functions.values() for i in f.code if (t := i.target) is not None}
        for start in {*called, *self.functions}:
            code: list[Instruction] = []
            for instruction in self._decode(start, inf, stop=True):
                code.append(instruction)
                if instruction.flow is not Flow.NEXT or not self._prepares_jump(instruction):
                    break
            if not code or code[-1].flow is not Flow.JUMP or code[-1].target is not None:
                continue
            for places in self.mentions(Function(start, code)).values():
                for place in places:
                    if place in self.image.imports or self.image.pointers.get(place) in self.functions:
                        found[start] = place
        return found

    def _prepares_jump(self, instruction: Instruction) -> bool:
        """On ARM the address of the place takes some instructions, in registers kept for this."""
        return instruction.name in _LANDINGS or bool(_SCRATCH.match(instruction.operands))

    @property
    def written(self) -> list[Function]:
        """What the program does itself, without the code that only leads elsewhere."""
        stubs = {self.owner(t) for t in self.thunks if t not in self.functions}
        return [f for start, f in sorted(self.functions.items()) if start not in self.thunks and start not in stubs]

    @cached_property
    def tables(self) -> dict[int, list[int]]:
        """Rows of pointers to functions, most of them the virtual methods of a class."""
        named = {a for places in self.used.values() for found in places.values() for a in found}
        step = self.image.processor.pointer_size
        found: dict[int, list[int]] = {}
        start, last = 0, 0
        for place, value in sorted(self.image.pointers.items()):
            if value not in self.functions or self.owner(place) is not None:
                continue
            if place == last + step and place not in named and found:
                found[start].append(value)
            else:
                start = place
                found[start] = [value]
            last = place
        return found

    @cached_property
    def names(self) -> dict[int, str]:
        """Names for all functions, tables, strings and places in the data. No two are the same."""
        names: dict[int, str] = {}
        taken: set[str] = set(self.imported)

        def give(address: int, name: str, instead: str) -> None:
            name = re.sub(r"[^\w.$?]", "_", name)
            if not re.match(r"[A-Za-z_?]", name):
                name = f"_{name}"
            if name in taken:
                name = f"{name}_{address:x}" if name != instead else f"{name}_"
            taken.add(name)
            names[address] = name

        for address in sorted(self.functions):
            if address not in self.thunks:
                made_up = f"FUN_{address:x}"
                give(address, readable(self.image.names.get(address, made_up)), made_up)
        for address in sorted(self.tables):
            made_up = f"TABLE_{address:x}"
            owner = self.class_of(address)
            give(address, f"{owner}.vtable" if owner else made_up, made_up)
        for places in self.used.values():
            for found in places.values():
                for address in found:
                    if address in names or address in self.image.imports or self.owner(address) is not None:
                        continue
                    kind = "STR" if self.string(address) else "DAT"
                    made_up = f"{kind}_{address:x}"
                    given = self.image.names.get(address)
                    give(address, readable(given) if given else made_up, made_up)
        return names

    @cached_property
    def imported(self) -> dict[str, str]:
        """Names from other files, as shown -> as written in the program."""
        return {re.sub(r"[^\w.$?]", "_", readable(name)): name for name in self.image.imports.values()}

    def class_of(self, table: int) -> str | None:
        """The class of a table of virtual methods, from the information for `dynamic_cast`."""
        image, step = self.image, self.image.processor.pointer_size
        above = image.pointers.get(table - step)
        if above is None:
            return None
        if place := image.pointers.get(above + step):  # Itanium: the type, then its name
            if name := class_of_type(image.text(place, 512)):
                return name
        if step == 4:
            described = image.pointers.get(above + 12, 0)
        else:
            base = min(s.address for s in image.segments) & ~0xFFFF
            described = base + image.number(above + 12, 4)
        return class_of_type(image.text(described + 2 * step, 512)) if described else None

    def string(self, address: int) -> str | None:
        """The text at an address that the code passes on. What it reads or writes is a value."""
        if address not in self._strings:
            self._strings[address] = self._text(address) if address in self._passed else None
        return self._strings[address]

    def _text(self, address: int) -> str | None:
        segment = self.image.segment(address)
        if segment is None:
            return None
        at = address - segment.address
        for width, coding in ((1, "utf-8"), (2, "utf-16-le")):
            end = segment.data.find(bytes(width), at)
            while width == 2 and end >= 0 and (end - at) % 2:
                end = segment.data.find(bytes(width), end + 1)
            if end <= at:
                continue
            try:
                text = segment.data[at:end].decode(coding)
            except UnicodeDecodeError:
                continue
            if all(c.isprintable() or c in "\r\n\t" for c in text) and (width == 1 or text.isascii()):
                return text
        return None

    @cached_property
    def _passed(self) -> set[int]:
        """Places whose address the code takes, instead of what is there."""
        found = {v for v in self.image.pointers.values()}
        for start, function in self.functions.items():
            for instruction in function.code:
                if places := self.used[start].get(instruction.address):
                    if instruction.name in {"lea", "add", "adr"} or "[" not in instruction.operands:
                        found.update(places)
        return found

    @cached_property
    def _strings(self) -> dict[int, str | None]:
        return {}

    def named(self, address: int) -> str | None:
        address = self.thunks.get(address, address)
        if name := self.image.imports.get(address):
            return re.sub(r"[^\w.$?]", "_", readable(name))
        if (address in self.tables or address not in self.names) and (value := self.image.pointers.get(address)):
            if len(self.tables.get(address, [0])) == 1 and value in self.functions and address in self.thunks.values():
                return self.names.get(value)
        if name := self.names.get(address):
            return name
        if (owner := self.owner(address)) is not None and owner in self.names:
            return f"{self.names[owner]} + {address - owner:#x}"
        return None

    # -- text --------------------------------------------------------------

    def write(self, function: Function) -> Iterator[str]:
        """The function in the syntax of GNU with `%` before registers. Labels are numbers."""
        addresses = {i.address for i in function.code}
        targets = sorted({t for i in function.code if (t := i.target) in addresses and i.flow is not Flow.CALL})
        labels = {address: number for number, address in enumerate(targets, 1)}
        yield f".globl {self.names[function.start]}"
        yield f"{self.names[function.start]}:"
        for instruction in function.code:
            if number := labels.get(instruction.address):
                yield f"{number}:"
            if not instruction.is_padding:
                yield f"  {self._line(instruction, labels, self.used[function.start])}"

    def _line(self, instruction: Instruction, labels: dict[int, int], used: dict[int, list[int]]) -> str:
        operands, notes = instruction.operands, []
        target = instruction.target
        places = used.get(instruction.address, [])
        shown = _WORD.sub(lambda m: m[0] if m[0] in _KEYWORDS else f"%{m[0]}", operands)
        if target is not None:
            before = shown.rpartition(", ")[0]
            if target in labels and instruction.flow is not Flow.CALL:
                name = f"{labels[target]}{'f' if target > instruction.address else 'b'}"
            else:
                name = self.named(target) or f"{target:#x}"
            shown = f"{before}, {name}" if before else name
        for place in places:
            name = self.named(place)
            if name is None:
                continue
            if self.image.processor is Processor.ARM64:
                notes.append(name)
            elif "%rip" in shown:
                shown = re.sub(r"%rip [+-] \w+", lambda _, name=name: name, shown)
            else:
                shown = re.sub(rf"\b{place:#x}\b", lambda _, name=name: name, shown)
            if text := self.string(place) if name.startswith("STR_") else None:
                notes.append(json.dumps(text, ensure_ascii=False))
        if self.image.processor is Processor.ARM64 and notes:
            shown, notes = f"{shown}, :lo12:{notes[0]}", notes[1:]
        return f"{instruction.name} {shown}".rstrip() + (f"  # {' '.join(notes)}" if notes else "")

    def write_data(self) -> Iterator[str]:
        form = ".long" if self.image.processor.pointer_size == 4 else ".quad"
        for address, name in sorted(self.names.items()):
            if address in self.functions:
                continue
            yield f".globl {name}"
            if row := self.tables.get(address):
                yield f"{name}:"
                for target in row:
                    yield f"  {form} {self.named(target)}"
            elif text := self.string(address):
                yield f"{name}: .asciz {json.dumps(text, ensure_ascii=False)}"
            elif (value := self.image.pointers.get(address)) and (target := self.named(value)):
                yield f"{name}: {form} {target}"
            else:
                yield f"{name}: {form} {self.image.number(address, self.image.processor.pointer_size):#x}"

    def write_imports(self) -> Iterator[str]:
        for shown, name in sorted(self.imported.items()):
            yield f".globl {shown}"
            yield f"{shown}: .quad 0" + (f"  # {name}" if name != shown else "")
