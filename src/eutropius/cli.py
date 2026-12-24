"""Command line entry point: `eutro index | relations | explore | binary | mcp`."""

from __future__ import annotations

import argparse
import sys
from io import TextIOWrapper
from pathlib import Path

from .explore import Explorer
from .relations import Direction, Relations
from .store import FolderError, Store


def main() -> None:
    parser = argparse.ArgumentParser(prog="eutro", description="Local code graph for AI coding agents")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="project folder")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("index", help="update the index and print its size")
    relations = commands.add_parser("relations", help="who uses a symbol, or what it uses")
    relations.add_argument("target", help="`path::Class.method`, `Class.method` or `name`")
    relations.add_argument("direction", nargs="?", type=Direction, default=Direction.USERS,
                           choices=list(Direction))
    relations.add_argument("--steps", type=int, default=1)
    relations.add_argument("--tests", action="store_true", help="include uses in test files")
    explore = commands.add_parser("explore", help="ask what the agent would ask")
    explore.add_argument("query", nargs="+")
    explore.add_argument("--budget", type=int, metavar="CHARS")
    binary = commands.add_parser("binary", help="turn a compiled program into text, to index it")
    binary.add_argument("program", type=Path)
    binary.add_argument("folder", type=Path, help="new folder for the result")
    binary.add_argument("--ghidra", type=Path, metavar="FOLDER", help="write C++ instead of assembly")
    mcp = commands.add_parser("mcp", help="serve the tools over stdio")
    mcp.add_argument("--explore", action="store_true", help="also offer search with source")
    mcp.add_argument("--timeout", type=float, default=300, metavar="SECONDS", help="per test run")
    mcp.add_argument(
        "--check", nargs=argparse.REMAINDER, default=[], metavar="COMMAND",
        help="last option: test command, to which the paths of related tests are added",
    )
    options = parser.parse_args()

    if options.command == "mcp":
        from .server import serve

        serve(
            options.root,
            explore=options.explore,
            test_command=options.check,
            timeout=options.timeout,
        )
        return
    if options.command == "binary":
        from .binary import BinaryError, decompile, disassemble

        try:
            if options.ghidra:
                files = decompile(options.program, options.folder, options.ghidra)
            else:
                files = disassemble(options.program, options.folder)
        except BinaryError as error:
            sys.exit(str(error))
        print(f"{files} files in {options.folder}. Next: eutro --root {options.folder} index")
        return
    if isinstance(sys.stdout, TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    store = Store(options.root)
    try:
        report = store.sync()
    except FolderError as error:
        store.close()
        sys.exit(str(error))
    with store.snapshot() as snapshot:
        if options.command == "index":
            counts = ", ".join(f"{count} {name}" for name, count in snapshot.counts().items())
            print(counts)
            print(f"{report.changed} changed, {report.removed} removed, {report.seconds:.2f} s")
            print(store.path)
        elif options.command == "relations":
            relations = Relations(snapshot)
            print(relations.answer(options.target, options.direction, options.steps, options.tests))
        else:
            print(Explorer(snapshot).explore(" ".join(options.query), options.budget))
    store.close()
