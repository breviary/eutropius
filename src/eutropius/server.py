"""MCP server over stdio. Few tools: every tool description costs context."""

from __future__ import annotations

from pathlib import Path
from threading import Lock

from mcp.server import MCPServer
from mcp_types import ToolAnnotations

from .check import Affected, Runner, changes
from .explore import Explorer
from .store import Store

INSTRUCTIONS = (
    "Local code graph of this project (Python, JavaScript, TypeScript), always in step with "
    "uncommitted edits. Call `explore` before searching or reading files: one call returns the "
    "relevant source, its line numbers, and who uses it."
)

DESCRIPTION = """\
Find code and its relations in this project. Use it instead of grep and whole-file reads.

query: symbol names (`Store.sync`, `src/app.py::main`), a file path for its outline, or a
question. For a question, add identifiers the code is likely to contain.

Returns source with file and line ranges, then `used by` and `uses`. Those relations were
resolved through scopes, imports or declared types. `maybe` relations matched by name only:
check them before relying on them. For text that is not in a symbol, use grep."""


CHECK_DESCRIPTION = """\
Run the tests that your uncommitted edits can break. Call it after editing, before you finish.

It finds those tests by itself, runs them, and returns `passed` or the failures. Fix what your
edits broke and call it again. Tests may also have failed before your edits, or contradict what
the user asked for: then say so instead of changing correct code."""


def serve(root: Path, test_command: list[str], timeout: float) -> None:
    store = Store(root)
    lock = Lock()
    server = MCPServer("eutropius", instructions=INSTRUCTIONS, log_level="WARNING")

    @server.tool(
        description=DESCRIPTION,
        annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True),
        structured_output=False,
    )
    def explore(query: str, budget_chars: int | None = None) -> str:
        with lock:
            store.sync()
            with store.snapshot() as snapshot:
                return Explorer(snapshot).explore(query, budget_chars)

    if test_command:
        runner = Runner(store.root, tuple(test_command), timeout)

        @server.tool(
            description=CHECK_DESCRIPTION,
            annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
            structured_output=False,
        )
        def check() -> str:
            edits = changes(store.root)
            if not edits:
                return "no uncommitted edits"
            with lock:
                store.sync()
                with store.snapshot() as snapshot:
                    tests = Affected(snapshot).select(edits)
            return runner.run(tests) if tests else "no related tests found"

    server.run("stdio")
