"""MCP server over stdio. One tool: every extra tool description costs context."""

from __future__ import annotations

from pathlib import Path
from threading import Lock

from mcp.server import MCPServer
from mcp_types import ToolAnnotations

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


def serve(root: Path) -> None:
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

    server.run("stdio")
