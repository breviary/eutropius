"""Command line entry point: `eutro index | explore | mcp`."""

from __future__ import annotations

import argparse
import sys
from io import TextIOWrapper
from pathlib import Path

from .explore import Explorer
from .store import Store


def main() -> None:
    parser = argparse.ArgumentParser(prog="eutro", description="Local code graph for AI coding agents")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="project folder")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("index", help="update the index and print its size")
    explore = commands.add_parser("explore", help="ask what the agent would ask")
    explore.add_argument("query", nargs="+")
    explore.add_argument("--budget", type=int, metavar="CHARS")
    mcp = commands.add_parser("mcp", help="serve the tools over stdio")
    mcp.add_argument("--timeout", type=float, default=300, metavar="SECONDS", help="per test run")
    mcp.add_argument(
        "--check", nargs=argparse.REMAINDER, default=[], metavar="COMMAND",
        help="last option: test command, to which the paths of related tests are added",
    )
    options = parser.parse_args()

    if options.command == "mcp":
        from .server import serve

        serve(options.root, options.check, options.timeout)
        return
    if isinstance(sys.stdout, TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    store = Store(options.root)
    report = store.sync()
    with store.snapshot() as snapshot:
        if options.command == "index":
            counts = ", ".join(f"{count} {name}" for name, count in snapshot.counts().items())
            print(counts)
            print(f"{report.changed} changed, {report.removed} removed, {report.seconds:.2f} s")
            print(store.path)
        else:
            print(Explorer(snapshot).explore(" ".join(options.query), options.budget))
    store.close()
