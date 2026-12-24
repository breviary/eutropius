"""Turn a compiled program into text that can be indexed: assembly, or C++ with Ghidra."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import zipfile
from collections.abc import Iterable
from pathlib import Path

SCRIPT = Path(__file__).parent / "ghidra" / "ExportProgram.java"
LOG_LINES = 15
FUNCTIONS_PER_FILE = 400


class BinaryError(Exception):
    pass


def find_ghidra(given: Path | None) -> Path:
    """The program that runs Ghidra without a window."""
    name = "analyzeHeadless.bat" if os.name == "nt" else "analyzeHeadless"
    places = [given, os.environ.get("GHIDRA_INSTALL_DIR")]
    if started := shutil.which("ghidraRun"):
        places.append(str(Path(started).resolve().parent))
    for place in filter(None, places):
        if (program := Path(place) / "support" / name).is_file():
            return program
    raise BinaryError("Ghidra not found: pass --ghidra FOLDER or set GHIDRA_INSTALL_DIR")


def _check(program: Path, folder: Path) -> None:
    if not program.is_file():
        raise BinaryError(f"no such file: {program}")
    if folder.exists() and any(folder.iterdir()):
        raise BinaryError(f"folder is not empty: {folder}")


def disassemble(program: Path, folder: Path) -> int:
    """Write the program to `folder` as assembly and return the number of files."""
    from .image import ImageError, read_image
    from .machine import Program

    _check(program, folder)
    data = program.read_bytes()
    if data[:4] == b"dex\n" or data[:2] == b"PK":
        return _app(data, program, folder)
    if data[:4] == b"\0asm":
        return _module(data, program, folder)
    try:
        read = Program(read_image(data))
    except ImageError as error:
        raise BinaryError(f"{program}: {error}") from error
    functions = [["", f"# {f.start:x}", *read.write(f)] for f in read.written]
    return _listing(folder, functions, read.write_data(), read.write_imports())


def _listing(
    folder: Path, functions: list[list[str]], data: Iterable[str], imports: Iterable[str]
) -> int:
    folder.mkdir(parents=True, exist_ok=True)
    for first in range(0, len(functions), FUNCTIONS_PER_FILE):
        lines = [line for one in functions[first : first + FUNCTIONS_PER_FILE] for line in one]
        _write(folder / f"functions_{first // FUNCTIONS_PER_FILE:04}.s", lines)
    _write(folder / "data.s", data)
    _write(folder / "imports.s", imports)
    return len(list(folder.glob("*.s")))


def _module(data: bytes, program: Path, folder: Path) -> int:
    from .wasm import Listing, Module, WasmError

    try:
        listing = Listing(Module.read(data))
        functions = list(listing.functions())
    except WasmError as error:
        raise BinaryError(f"{program}: {error}") from error
    return _listing(folder, functions, listing.data(), listing.imports())


def _app(data: bytes, program: Path, folder: Path) -> int:
    from .dex import DexError, read_dex, write_smali

    try:
        files = list(write_smali(read_dex(data)))
    except (DexError, zipfile.BadZipFile) as error:
        raise BinaryError(f"{program}: {error}") from error
    for path, lines in files:
        place = folder / path
        place.parent.mkdir(parents=True, exist_ok=True)
        _write(place, lines)
    return len(files)


def _write(path: Path, lines: Iterable[str]) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", errors="replace", newline="\n")


def decompile(program: Path, folder: Path, ghidra: Path | None = None) -> int:
    """Write the program to `folder` as C++ and return the number of files."""
    _check(program, folder)
    headless = find_ghidra(ghidra)
    with tempfile.TemporaryDirectory() as project:
        run = subprocess.run(
            [
                str(headless), project, "program", "-import", str(program.resolve()),
                "-scriptPath", str(SCRIPT.parent), "-postScript", SCRIPT.name, str(folder.resolve()),
                "-deleteProject",
            ],
            stdin=subprocess.DEVNULL,  # it asks for a JDK if it finds none
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
    files = len(list(folder.glob("*.cpp"))) if folder.exists() else 0
    if not files:
        log = run.stdout.decode("utf-8", "replace").strip().splitlines()
        raise BinaryError("\n".join(["Ghidra wrote nothing:", *log[-LOG_LINES:]]))
    return files
