"""Turn a compiled program into C++ that can be indexed, with Ghidra."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).parent / "ghidra" / "ExportProgram.java"
LOG_LINES = 15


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


def decompile(program: Path, folder: Path, ghidra: Path | None = None) -> int:
    """Write the program to `folder` and return the number of files."""
    if not program.is_file():
        raise BinaryError(f"no such file: {program}")
    if folder.exists() and any(folder.iterdir()):
        raise BinaryError(f"folder is not empty: {folder}")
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
