from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from eutropius.check import Affected, Change, Runner, changes
from eutropius.explore import Explorer
from eutropius.prepare import words
from eutropius.relations import Direction, Relations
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


def test_class_that_inherits_through_its_own_name(store: Store, project: Path) -> None:
    (project / "app/page.py").write_text(
        "class Page(Page.Base):\n    def show(self):\n        self.render()\n", encoding="utf-8"
    )
    assert "## app/page.py::Page.show L2-3" in ask(store, "Page.show")


def test_types_from_calls_with_and_return_annotations(store: Store, project: Path) -> None:
    (project / "app/flow.py").write_text(
        "import app\nfrom app import db\n"
        "def make() -> 'app.Database': ...\n"
        "def one():\n    x = db.Database()\n    x.fetch('1')\n"
        "def two():\n    with app.Database() as x:\n        x.fetch('2')\n"
        "async def three():\n    x = await make()\n    x.fetch('3')\n"
        "def four():\n    import app.db\n    app.Database().fetch('5')\n    app.Database\n"
        "def loop():\n    x = loop()\n    x.fetch('4')\n",
        encoding="utf-8",
    )
    answer = ask(store, "Database.fetch")
    certain, _, maybe = answer.partition("maybe used by")
    assert all(name in certain for name in ("one L6", "two L9", "three L12"))
    assert "loop L19" in maybe


def test_script_blocks_shapes_and_packages(store: Store, project: Path) -> None:
    files = {
        "package.json": '{"name": "kit"}',
        "src/cat.ts": "export class Cat {\n  speak() {}\n}\n",
        "src/dog.ts": "export class Dog {\n  speak() {}\n}\n",
        "plugin/package.json": '{"name": "plugin"}',
        "plugin/cat.ts": "export class Cat {\n  speak() {}\n}\n",
        "src/use.ts": (
            "import { Cat } from 'kit/cat'\nimport { Dog } from './dog'\n"
            "group(() => {\n  const pet = new Cat()\n  pet.speak()\n})\n"
            "group(() => {\n  const pet = new Dog()\n  pet!.speak()\n})\n"
            "let line: { speak: () => void } | null\n"
            "function other() {\n  line!.speak()\n}\n"
        ),
    }
    for path, content in files.items():
        (project / path).parent.mkdir(exist_ok=True)
        (project / path).write_text(content, encoding="utf-8")
    cat, dog = ask(store, "src/cat.ts::Cat.speak"), ask(store, "src/dog.ts::Dog.speak")
    assert "used by: src/use.ts: (module) L5\n" in cat + "\n"
    assert "used by: src/use.ts: (module) L9\n" in dog + "\n"
    assert "maybe" not in cat + dog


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


def test_answer_does_not_depend_on_indexing_order(store: Store, project: Path) -> None:
    for name in ("zeta", "alpha", "mid"):
        (project / f"app/{name}.py").write_text(f"def parse_{name}():\n    return 'token'\n")
        store.sync()
    grown = ask(store, "parse token")
    store.path = store.path.with_name("fresh.db")
    store.close()
    store.db = store._open()
    assert ask(store, "parse token") == grown


def test_history_finds_code_that_lacks_the_words(store: Store, project: Path) -> None:
    def git(*arguments: str) -> None:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", "-C", str(project), *identity, *arguments], check=True)

    git("init", "-q")
    git("add", "app/db.py")
    git("commit", "-q", "-m", "Repair teleportation of penguins")
    git("add", ".")
    git("commit", "-q", "-m", "Everything else")
    assert ask(store, "fetch teleportation").startswith("## app/db.py::Database.fetch")


def test_paths_and_files_without_symbols_are_found(store: Store, project: Path) -> None:
    for name in ("linear", "trie"):
        (project / name).mkdir()
        (project / name / "router.py").write_text("def match():\n    return 'route'\n")
    (project / "lint.config.js").write_text("export default setup({ strict: true })\n")
    assert ask(store, "fix linear router").startswith("## linear/router.py::match")
    assert "lint.config.js: whole file" in ask(store, "lint config")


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
        args=["-m", "eutropius", "--root", str(project), "mcp", "--explore"],
        env={"EUTROPIUS_HOME": str(tmp_path / "cache")},
    )

    async def call() -> tuple[list[str], str]:
        async with stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            tools = await session.list_tools()
            texts = [
                (await session.call_tool(name, arguments)).content[0].text
                for name, arguments in (
                    ("explore", {"query": "Database.fetch"}),
                    ("relations", {"target": "Database.fetch"}),
                )
            ]
            return [tool.name for tool in tools.tools], "\n".join(texts)

    names, answer = anyio.run(call)
    assert names == ["relations", "explore"]
    assert answer.count("Service.load L10") == 2


def git(project: Path, *arguments: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", *identity, *arguments], cwd=project, check=True, capture_output=True)


def test_check_selects_tests_of_edited_code(store: Store, project: Path) -> None:
    (project / "tests").mkdir()
    (project / "tests/test_service.py").write_text(
        "from app.service import Service\ndef test_load():\n    Service(None).load()\n"
    )
    (project / "tests/test_web.py").write_text("def test_nothing(): pass\n")
    git(project, "init", "-q")
    git(project, "add", ".")
    git(project, "commit", "-qm", "start")
    assert changes(project) == []
    helpers = project / "app/helpers.py"
    helpers.write_text(helpers.read_text().replace("upper", "lower"))
    (project / "app/fresh.py").write_text("x = 1\n")
    assert changes(project) == [Change("app/helpers.py", (range(2, 3),)), Change("app/fresh.py", ())]
    store.sync()
    with store.snapshot() as snapshot:
        assert Affected(snapshot).select(changes(project))[0] == "tests/test_service.py"


def test_check_reports_failures_and_stops_hanging_tests(tmp_path: Path) -> None:
    def run(code: str, timeout: float = 60) -> str:
        return Runner(tmp_path, (sys.executable, "-c", code), timeout).run(["-x.py"])

    assert run("import sys; print('noise'); assert sys.argv[1] == './-x.py'").startswith("passed")
    failed = run("print('early ' * 2000); print('last line'); raise SystemExit(3)")
    assert failed.startswith("FAILED (exit 3)") and "last line" in failed
    assert "[full output: " in failed and len(failed) < 5000
    assert run("import time; time.sleep(60)", timeout=1).startswith("stopped after 1 s")
    assert Runner(tmp_path, ("no-such-program",), 1).run([]).startswith("cannot start")


def test_check_over_mcp(project: Path, tmp_path: Path) -> None:
    git(project, "init", "-q")
    (project / "test_helpers.py").write_text(
        "from app.helpers import shout\ndef test_shout():\n    assert shout('a') == 'A'\n"
    )
    git(project, "add", ".")
    git(project, "commit", "-qm", "start")
    server = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m", "eutropius", "--root", str(project), "mcp",
            "--check", sys.executable, "-m", "pytest", "-q",
        ],
        env={"EUTROPIUS_HOME": str(tmp_path / "cache")},
    )
    helpers = project / "app/helpers.py"
    good = helpers.read_text()

    async def call() -> list[str]:
        async with stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            answers = []
            for source in (good, good.replace("upper", "lower"), good + "# fixed\n"):
                helpers.write_text(source)
                result = await session.call_tool("check", {})
                answers.append(result.content[0].text)
            return answers

    clean, broken, fixed = anyio.run(call)
    assert clean == "no uncommitted edits"
    assert broken.startswith("FAILED (exit 1)") and "test_shout" in broken
    assert fixed.startswith("passed") and "test_helpers.py" in fixed


def test_relations_follow_steps_overrides_and_properties(store: Store, project: Path) -> None:
    (project / "app/shapes.py").write_text(
        "class Shape:\n"
        "    @property\n    def empty(self): ...\n"
        "    def draw(self):\n        return self.empty\n"
        "class Box(Shape):\n    pass\n"
        "class Cube(Box):\n    def draw(self):\n        return paint(self)\n"
        "def paint(x: Box):\n    return x.empty\n"
        "def show():\n    return paint(Cube())\n"
        "def other(y):\n    return y.draw, y.empty\n",
        encoding="utf-8",
    )
    (project / "test_shapes.py").write_text(
        "from app.shapes import show\ndef test_show():\n    show()\n", encoding="utf-8"
    )
    (project / "web/shape.ts").write_text(
        "class Shape {\n  get size() { return 1 }\n  grow() { return this.size }\n}\n",
        encoding="utf-8",
    )
    store.sync()
    with store.snapshot() as snapshot:
        relations = Relations(snapshot)

        def users(target: str, steps: int = 1, tests: bool = False) -> str:
            return relations.answer(target, Direction.USERS, steps, tests)

        assert "overridden in, directly and indirectly:\n  app/shapes.py: Cube L9" in users("Shape.draw")
        assert "Box L6, Cube L8" in users("app/shapes.py::Shape")
        certain, _, maybe = users("Shape.empty").partition("maybe")
        assert "Shape.draw L5, paint L12" in certain and "other L16: return y.draw, y.empty" in maybe
        assert "other L" not in users("Shape.draw")  # an attribute is not a call
        assert "other uses of the name `draw`, checked, that mean another one: 1" in users("Shape.draw")
        assert "step 2: paint used by:\n  app/shapes.py: Cube.draw L10, show L14" in users("empty", 2)
        assert users("show").endswith("  and in 1 test files")
        assert "test_shapes.py: test_show L3" in users("show", tests=True)
        assert "web/shape.ts: Shape.grow L3" in users("size")
        assert "2 symbols match" in users("draw")
        assert "app/shapes.py: paint L11" in relations.answer("show", Direction.USES)
        assert users("nothing").startswith("no symbol")


def test_types_through_chains_returns_and_values(store: Store, project: Path) -> None:
    (project / "app/chain.py").write_text(
        "class Part:\n    def turn(self): ...\n    def append(self, x): ...\n"
        "class Tool:\n"
        "    part = Part()\n"
        "    @property\n    def first(self):\n        return Part()\n"
        "    def me(self):\n        return self\n"
        "def build():\n    return Tool()\n"
        "tool = build()\n"
        "def chained():\n    build().me().first.turn()\n"
        "def shared():\n    tool.part.turn()\n"
        "def listed():\n    found = []\n    found.append(1)\n"
        "def unsure(found=None):\n    found = found or []\n    found.append(1)\n"
        "def called(make):\n    make().turn()\n"
        "def hidden(build):\n    return build\n"
        "TABLE = {'build': build}\n",
        encoding="utf-8",
    )
    store.sync()
    with store.snapshot() as snapshot:
        relations = Relations(snapshot)
        certain, _, maybe = relations.answer("Part.turn", Direction.USERS).partition("maybe")
        assert "chained L15, shared L17" in certain and "called L25" in maybe
        appended = relations.answer("Part.append", Direction.USERS)
        assert "listed" not in appended and "unsure L23" in appended
        built = relations.answer("build", Direction.USERS)
        assert "(module) L13,28" in built and "hidden" not in built


def test_what_nobody_knows_is_maybe_and_not_dismissed(store: Store, project: Path) -> None:
    (project / "app/unknown.py").write_text(
        "from copy import copy\n"
        "class Base:\n    def go(self): ...\n"
        "class Mixin:\n    def go(self):\n        super().go()\n        self.stop()\n"
        "class Both(Mixin, Base):\n    def stop(self): ...\n"
        "    def again(self):\n        other = type(self)()\n        other.stop()\n"
        "class Holder:\n    item = ()\n"
        "    def __init__(self, item): self.item = item\n"
        "class Lists(Holder):\n"
        "    def fill(self): self.item = [1]\n"
        "    def use(self): self.item.stop()\n"
        "def outside(x):\n    copy(x).stop()\n    next(x).stop()\n"
        "    item = x[0]\n    item.stop()\n",
        encoding="utf-8",
    )
    store.sync()
    with store.snapshot() as snapshot:
        relations = Relations(snapshot)
        certain, _, maybe = relations.answer("Both.stop", Direction.USERS).partition("maybe")
        assert "Both.again L12" in certain
        for line in (7, 18, 20, 21, 23):
            assert f"L{line}: " in maybe
        assert "Mixin.go L6: super().go()" in relations.answer("Base.go", Direction.USERS)
