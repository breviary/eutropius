from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from eutropius.explore import Explorer
from eutropius.prepare import words
from eutropius.store import Store

PROJECT = {
    "app/db.py": """
class Base:
    def close(self): ...

class Database(Base):
    def fetch(self, key: str) -> str:
        return key
""",
    "app/__init__.py": "from .db import Database\n",
    "app/service.py": """
from app import Database as Db
from .helpers import *

class Service:
    def __init__(self, db: Db):
        self.db = db

    def load(self):
        value = self.db.fetch("a")
        self.db.close()
        return shout(value)

def run(thing):
    thing.fetch("b")
""",
    "app/helpers.py": "def shout(value):\n    return value.upper()\n",
    "web/api.ts": "export class Api { get(path: string) { return path } }\nexport default function boot() {}\n",
    "web/index.ts": "export { Api as Client } from './api.js'\n",
    "web/main.tsx": """
import start from './api'
import { Client } from '@/web'
const client = new Client()
export const Page = () => { start(); return <Row value={client.get('/')} /> }
function Row() { return null }
""",
}


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("EUTROPIUS_HOME", str(tmp_path / "cache"))
    root = tmp_path / "project"
    for name, source in PROJECT.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return root


@pytest.fixture
def store(project: Path) -> Iterator[Store]:
    store = Store(project)
    yield store
    store.close()


def ask(store: Store, query: str) -> str:
    store.sync()
    with store.snapshot() as snapshot:
        return Explorer(snapshot).explore(query)


def test_words_split_identifiers() -> None:
    assert words("getUserID snake_case") == [
        "getuserid", "get", "user", "id", "snake_case", "snake", "case",
    ]


def test_call_through_declared_type_alias_and_package(store: Store) -> None:
    answer = ask(store, "Database.fetch")
    assert "used by: app/service.py: Service.load L10" in answer
    assert "maybe used by (name match only): app/service.py: run L15" in answer


def test_inherited_member_and_star_import(store: Store) -> None:
    assert "used by: app/service.py: Service.load L11" in ask(store, "Base.close")
    assert "used by: app/service.py: Service.load L12" in ask(store, "shout")


def test_script_default_export_reexport_and_jsx(store: Store) -> None:
    assert "web/main.tsx: Page L5" in ask(store, "boot")
    assert "used by: web/main.tsx: Page L5" in ask(store, "Api.get")
    assert "used by: web/main.tsx: Page L5" in ask(store, "Row")


def test_uncommitted_edits_show_at_once(store: Store, project: Path) -> None:
    assert "Service.load" in ask(store, "shout")
    helpers = project / "app/helpers.py"
    helpers.write_text("def yell(value):\n    return value.upper()\n", encoding="utf-8")
    service = project / "app/service.py"
    service.write_text(service.read_text().replace("shout(", "yell("), encoding="utf-8")
    assert "used by: app/service.py: Service.load L12" in ask(store, "yell")
    assert ask(store, "shout").startswith("No symbol matches")
    helpers.unlink()
    assert "helpers.py" not in ask(store, "yell value")


def test_question_costs_less_than_reading(store: Store, project: Path) -> None:
    answer = ask(store, "where is a value fetched by key")
    assert "app/db.py::Database.fetch" in answer
    assert len(answer) < sum((project / name).stat().st_size for name in PROJECT)


def test_sessions_indexing_at_once_agree(project: Path) -> None:
    for number in range(200):
        source = f"class C{number}:\n" + "".join(
            f"    def m{number}_{i}(self):\n        return self.m{number}_{i - 1}()\n"
            for i in range(1, 60)
        )
        (project / f"app/generated{number}.py").write_text(source, encoding="utf-8")
    command = [sys.executable, "-m", "eutropius", "--root", str(project), "index"]
    sessions = [subprocess.Popen(command, stdout=subprocess.PIPE, text=True) for _ in range(4)]
    counts = {session.communicate(timeout=60)[0].splitlines()[0] for session in sessions}
    assert [session.returncode for session in sessions] == [0] * 4
    assert len(counts) == 1 and next(iter(counts)).startswith("207 files")


def test_mcp_round_trip(project: Path, tmp_path: Path) -> None:
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "eutropius", "--root", str(project), "mcp"],
        env={"EUTROPIUS_HOME": str(tmp_path / "cache")},
    )

    async def call() -> tuple[list[str], str]:
        async with stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            tools = await session.list_tools()
            result = await session.call_tool("explore", {"query": "Database.fetch"})
            return [tool.name for tool in tools.tools], result.content[0].text

    names, answer = anyio.run(call)
    assert names == ["explore"]
    assert "Service.load L10" in answer
