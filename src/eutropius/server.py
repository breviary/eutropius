"""MCP server over stdio. Few tools: every tool description costs context."""

from __future__ import annotations

from pathlib import Path
from threading import Lock

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from .check import Affected, Runner, changes
from .explore import Explorer
from .relations import Direction, Relations
from .store import FolderError, Store

INSTRUCTIONS = (
    "Call `relations` for who uses, calls, overrides or subclasses something, or what a change "
    "reaches. It has followed imports, types and inheritance, so there is no need to grep again."
)

RELATIONS_DESCRIPTION = """\
Relations of one function, method, class or trait (Python, JavaScript, TypeScript, Rust,
C, C++, Go, Java, smali) or assembly label, also of a disassembled program, current with edits.

target: `path::Class.method`, `Class.method` or `name`. For a program without source also the text of a string.
direction: `users` (who calls or reads it, who overrides or subclasses it) or `uses`.
steps: follow the relation this many times, for example 2 for users of its users.
tests: include uses in test files.

Listed relations are resolved. Every other use of the name was looked at as well: `maybe` lists
those whose receiver has no known type, each with its line of code, and the rest is counted as
meaning another definition. Searching for the name again rarely finds more."""

EXPLORE_DESCRIPTION = """\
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


def serve(root: Path, *, explore: bool, test_command: list[str], timeout: float) -> None:
    store = Store(root)
    lock = Lock()

    def sync() -> None:
        try:
            store.sync()
        except FolderError as error:
            raise ToolError(str(error)) from error  # other errors reach the agent without text

    server = MCPServer("eutropius", instructions=INSTRUCTIONS, log_level="WARNING")

    @server.tool(
        description=RELATIONS_DESCRIPTION,
        annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True),
        structured_output=False,
    )
    def relations(
        target: str,
        direction: Direction = Direction.USERS,
        steps: int = 1,
        tests: bool = False,
    ) -> str:
        with lock:
            sync()
            with store.snapshot() as snapshot:
                return Relations(snapshot).answer(target, direction, steps, tests)

    if explore:
        @server.tool(
            name="explore",
            description=EXPLORE_DESCRIPTION,
            annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True),
            structured_output=False,
        )
        def explore_code(query: str, budget_chars: int | None = None) -> str:
            with lock:
                sync()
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
                sync()
                with store.snapshot() as snapshot:
                    tests = Affected(snapshot).select(edits)
            return runner.run(tests) if tests else "no related tests found"

    server.run("stdio")
