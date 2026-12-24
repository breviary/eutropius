from __future__ import annotations

import base64
import re
import subprocess
import sys
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from eutropius.binary import BinaryError, disassemble
from eutropius.check import Affected, Change, Runner, changes
from eutropius.explore import Explorer
from eutropius.prepare import words
from eutropius.relations import Direction, Relations
from eutropius.rust import extract_rust
from eutropius.store import FolderError, Store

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


def test_home_folder_is_refused(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(project / "app"))
    for root in (project / "app", project):
        store = Store(root)
        with pytest.raises(FolderError, match="home folder"):
            store.sync()
        store.close()
    store = Store(project / "web")
    assert store.sync().files == 3
    store.close()
    git(project, "init", "-q")
    store = Store(project)
    assert store.sync().files == 7
    store.close()


def test_large_folder_needs_git(
    store: Store, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("eutropius.store.PLAIN_FOLDER_LIMIT", 6)
    with pytest.raises(FolderError, match="7 source files"):
        store.sync()
    git(project, "init", "-q")
    assert store.sync().files == 7


def test_agent_learns_why_a_folder_is_refused(project: Path) -> None:
    async def call() -> tuple[bool | None, str]:
        server = StdioServerParameters(
            command=sys.executable,
            args=["-m", "eutropius", "--root", str(project), "mcp"],
            env={
                "EUTROPIUS_HOME": str(project.parent / "cache"),
                "HOME": str(project),
                "USERPROFILE": str(project),
            },
        )
        async with stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            result = await session.call_tool("relations", {"target": "Database.fetch"})
            return result.is_error, result.content[0].text

    failed, answer = anyio.run(call)
    assert failed
    assert "home folder" in answer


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
        assert users("show").endswith("  and in the tests of 1 files")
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


RUST = {
    "Cargo.toml": '[workspace]\nmembers = ["shapes", "paint"]\n',
    "shapes/Cargo.toml": '[package]\nname = "my-shapes"\n',
    "shapes/src/lib.rs": """
mod circle;
#[cfg(test)]
mod checks;
pub mod prelude { pub use super::circle::*; }
pub use circle::Circle as Round;

pub trait Area {
    fn area(&self) -> f64;
    fn double(&self) -> f64 { self.area() * 2.0 }
}

#[macro_export]
macro_rules! total { ($($x:expr),*) => { 0.0 $(+ $x.area())* } }

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn has_area() { assert!(matches!(Round::new(1.0).area(), x if x > 0.0)); }
}
""",
    "shapes/src/checks.rs": "use crate::Round;\nfn check() { Round::new(2.0); }\n",
    "shapes/src/circle.rs": """
use std::ops::Deref;
use crate::Area;

pub struct Point { pub x: f64 }
impl Point { pub fn shift(&self) {} }

pub struct Circle { center: Point, radius: f64 }
impl Circle {
    pub fn new(radius: f64) -> Self { Self { center: Point { x: 0.0 }, radius } }
    pub fn grow(self) -> Option<Self> { Some(self) }
}
impl Area for Circle { fn area(&self) -> f64 { self.radius } }
impl Deref for Circle { type Target = Point; fn deref(&self) -> &Point { &self.center } }
""",
    "paint/Cargo.toml": '[package]\nname = "paint"\n',
    "paint/src/main.rs": """
use my_shapes::{prelude::Circle, total, Area, Round};
use other::Point;

fn largest(all: &[Circle]) -> Option<&Circle> { all.iter().max_by(|a, b| a.area().total_cmp(&b.area())) }

fn main() {
    let circle = Circle::new(1.0).grow().unwrap();
    circle.shift();
    let all = vec![circle, Round::new(2.0)];
    if let Some(best) = largest(&all) { println!("{}", best.double()); }
    for one in &all { total!(one.area()); }
    Point::new();
}

fn any<T: Area>(thing: T, stranger: Point) { thing.double(); stranger.shift(); }
""",
    "paint/tests/whole.rs": "use my_shapes::Round;\n#[test]\nfn whole() { Round::new(3.0); }\n",
}


def test_rust_types_traits_macros_and_tests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EUTROPIUS_HOME", str(tmp_path / "cache"))
    root = tmp_path / "project"
    for path, source in RUST.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(source, encoding="utf-8")
    store = Store(root)
    store.sync()
    with store.snapshot() as snapshot:
        relations = Relations(snapshot)

        def users(target: str, tests: bool = False) -> str:
            return relations.answer(target, Direction.USERS, tests=tests)

        assert "main L8,10" in users("Circle.new")
        assert users("Circle.new").endswith("  and in the tests of 3 files")
        assert "tests.has_area L20" in users("Circle.new", tests=True)
        assert "main L8" in users("Circle.grow")
        shift = users("Point.shift")  # through `Deref`, and not that of another crate's `Point`
        assert "main L9" in shift and "any" not in shift.partition("maybe")[0]
        assert "largest L5" in users("Circle.area") and "main L12" in users("Circle.area")
        assert "may be called through:\n  shapes/src/lib.rs: Area.area L9" in users("Circle.area")
        assert "implemented for:\n  shapes/src/circle.rs: Circle L13" in users("Area")
        assert "main L11, any L16" in users("my_shapes::Area::double")
        assert "main L12" in users("total")
        assert "Point L5" in relations.answer("Circle", Direction.USES)
    store.close()


def test_rust_macros_do_not_hide_the_code_around_them() -> None:
    facts = extract_rust(b"""
fn before() {}
fn odd() { weird!(a b c => { ] never } ); json!({ "key": helper(), "list": [other()] }); }
html! { <p>{ text() }</p> }
fn after() { if matches!(kind, Kind::Round { .. } | Kind::Flat(_) if ready()) { end() } }
""")
    assert {"before", "odd", "after"} <= {symbol.name for symbol in facts.symbols}
    lines = {ref.name: ref.line for ref in facts.refs}
    assert (lines["helper"], lines["other"], lines["ready"], lines["end"]) == (3, 3, 5, 5)


ASSEMBLY = {
    "Cargo.toml": '[package]\nname = "fast"\n',
    "src/lib.rs": """
unsafe extern "C" { fn fast_sum(data: *const u8) -> u64; }
pub fn sum(data: &[u8]) -> u64 { unsafe { fast_sum(data.as_ptr()) } }
""",
    "src/names.h.s": "#define GLOBL(name) .globl name\n.macro save reg\n push \\reg\n.endm\n",
    "src/sum_x64.s": """
#include "names.h.s"
#define GLOBL(name) .globl name
.text
GLOBL(fast_sum)
.type fast_sum,@function
fast_sum:  /* call nothing: */
    save %rbx
    leaq .Ltable(%rip), %rax # not a use of helper
.Lloop:
    call helper; jnz .Lloop
    test %rax, %rax
    ret
.size fast_sum,.-fast_sum
helper:
    call *%rax
    ret
.section .rodata
.Ltable: .quad fast_sum
""",
    "src/sum_arm.s": ".global fast_sum\nfast_sum:\n    bl helper\n    ret\n",
    "win/sum.asm": """
%define SIZE 8
%macro twice 1
    call %1
%endmacro
global fast_max
section .text
fast_max: ; call other
    mov dword [rax], SIZE
.loop:
    twice other
    jmp .loop
other:
    mov eax, [limit]
.loop:
    jmp .loop
limit dd 7
""",
}


CPP = {
    "geo/shape.h": """
#pragma once
#include <memory>
#include <vector>
#define API __declspec(dllexport)
namespace geo {
class Shape {
 public:
  virtual ~Shape();
  virtual double area() const = 0;
  void draw(int times = 1);
  void draw(const char* name, int times);
};
struct Circle : public Shape {
  API double area() const override;
  std::vector<Shape*> parts;
};
std::unique_ptr<Shape> make(int kind);
enum Color { RED, BLUE };
}
""",
    "geo/shape.cpp": """
#include "shape.h"
namespace geo {
static int helper(int x) { return x + RED; }
double Circle::area() const { return helper(3); }
void Shape::draw(int times) { area(); }
void Shape::draw(const char* name, int times) { draw(times); }
std::unique_ptr<Shape> make(int kind) { return std::make_unique<Circle>(); }
}
""",
    "main.cpp": """
#include "geo/shape.h"
static int helper(int x) { return x; }
int main() {
  auto shape = geo::make(helper(1));
  shape->draw("a", 2);
  auto circle = std::make_unique<geo::Circle>();
  for (auto* part : circle->parts) part->area();
  circle->area();
}
""",
}


def test_cpp_types_overloads_and_headers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ask = _asker(CPP, tmp_path, monkeypatch)
    area = ask("Shape::area")
    assert "overridden in" in area and "geo.Circle L15" in area
    assert "geo.Shape.draw L6" in area and "main.cpp: main L8" in area
    assert "main.cpp: main L9" in ask("Circle::area")
    assert "geo/shape.cpp: geo.Circle.area L5" in ask("geo/shape.cpp::geo.helper")
    assert "main.cpp: main L5" in ask("main.cpp::helper")
    first, second = ask("geo::Shape::draw").split("\n\n")
    assert "geo.Shape.draw L7" in first and "main" not in first
    assert "main.cpp: main L6" in second
    assert "geo.helper L4" in ask("RED")
    assert "shape.cpp: geo.make L8" in ask("main", Direction.USES)


DECOMPILED = {
    "ghidra/program.h": """
extern void *Shape::vftable[2];
ulonglong FUN_140001000(undefined1 (*param_1) [32]);
void thunk_FUN_140001000(...);
""",
    "ghidra/functions_0000.cpp": """
#include "program.h"
// 140001000
ulonglong FUN_140001000(undefined1 (*param_1) [32])
{
  (**(code **)(*(longlong *)param_1 + 0x10))(param_1);
  return 0;
}
// 140001100
void thunk_FUN_140001000(...)
{
  FUN_140001000();
}
// 140001200
undefined8 * FUN_140001200(undefined8 *param_1)
{
  ulonglong uVar1;
  *param_1 = Shape::vftable;
  if ((param_1 != (undefined8 *)0x0) &&
     (uVar1 = FUN_140001000((undefined1 (*) [32])param_1),
     (int)uVar1 != 0)) {
    KERNEL32.DLL::OutputDebugStringA("bad shape");
  }
  return param_1;
}
""",
    "ghidra/tables.cpp": """
#include "program.h"
void *Shape::vftable[2] = {
  &FUN_140001000,
  &FUN_140001200
};
""",
    "ida/program.c": """
__int64 __fastcall sub_401000(__int64 a1, unsigned int a2);
_BOOL8 __usercall sub_401200@<rax>(int a1@<ecx>);
int (__fastcall *off_403010[2])(__int64) = { &sub_401000, &sub_401200 }; // idb
//----- (0000000000401000) ----
__int64 __fastcall sub_401000(__int64 a1, unsigned int a2)
{
  *(_QWORD *)a1 = &Shape::`vftable';
  return sub_401200(a2);
}
//----- (0000000000401200) ----
_BOOL8 __usercall sub_401200@<rax>(int a1@<ecx>)
{
  return a1 == '`';
}
""",
}


def test_decompiled_programs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ask = _asker(DECOMPILED, tmp_path, monkeypatch)
    users = ask("FUN_140001000")
    assert "FUN_140001200 L20" in users and "thunk_FUN_140001000 L12" in users
    assert "tables.cpp: Shape.vftable L4" in users and "maybe" not in users
    assert "calls through pointers, target unknown: L6" in ask("FUN_140001000", Direction.USES)
    assert 'strings: "bad shape"' in ask("FUN_140001200", Direction.USES)
    assert "FUN_140001200 L22" in ask("bad shape")
    assert "sub_401000 L9" in ask("sub_401200") and "off_403010 L4" in ask("sub_401200")


def _asker(
    files: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., str]:
    monkeypatch.setenv("EUTROPIUS_HOME", str(tmp_path / "cache"))
    root = tmp_path / "project"
    for path, source in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(source, encoding="utf-8")

    def ask(target: str, direction: Direction = Direction.USERS) -> str:
        store = Store(root)
        store.sync()
        with store.snapshot() as snapshot:
            answer = Relations(snapshot).answer(target, direction)
        store.close()
        return answer

    return ask


def test_assembly_labels_macros_and_rust(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EUTROPIUS_HOME", str(tmp_path / "cache"))
    root = tmp_path / "project"
    for path, source in ASSEMBLY.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(source, encoding="utf-8")
    store = Store(root)
    store.sync()
    with store.snapshot() as snapshot:
        relations = Relations(snapshot)

        def ask(target: str, direction: Direction = Direction.USERS) -> str:
            return relations.answer(target, direction)

        called = ask("src/sum_x64.s::fast_sum")
        assert "called by:\n  src/lib.rs: sum L3" in called
        assert "taken, no call, by:\n  src/sum_x64.s: .Ltable L19" in called
        assert "src/sum_x64.s: fast_sum L11" in ask("helper")
        assert "sum_arm" not in ask("helper")  # its `helper` is in no file
        assert "src/sum_x64.s: fast_sum L8" in ask("save")
        uses = ask("src/lib.rs::fast_sum", Direction.USES)
        assert "sum_x64.s: fast_sum L7" in uses and "sum_arm.s: fast_sum L2" in uses
        assert "win/sum.asm: fast_max L11" in ask("other") and "fast_max L9" in ask("SIZE")
        assert "win/sum.asm: other L14" in ask("limit")
        assert "maybe" not in ask("limit") + ask("other") + ask("helper")
    store.close()


# Stripped libraries for Linux, built by clang from this:
#   static int twice(int x) { return x * 2 + puts("twice called"); }
#   struct Shape { virtual int area(); int side; };     int Shape::area() { return twice(side); }
#   struct Square : Shape { int area() override; };     int Square::area() { return side * side; }
#   int total(Shape* s) { return s->area() + twice(3); }  void make(Square* s) { *s = Square(); }
LIBRARIES = {
    "x86_64": (
    "c-qxhZ)jUp6u&RYn%5?_ul`L|v0+lMnS^xgPnoN9vaTHtU6)bnHc8)-"
    "7ZXjJn7r0>R9l%yM;!$E!7=(_{sHT!iXsYAEQVqIQpOMw{1QJ19fAyWS}6FuH#xWO+`H7~!@hXo=9l-o=bU@)x#yjG-"
    "*n&cqYgzOygA9!#C{^A7jWH!xo+a7zb&MhG|*=kl9O>(5m5zR0llr-"
    "*+vnGX6x;seFXRszlbwLM6AbrErVXUQ^d=Ph+NMBdb3Tij-ZG)h=_cBCw?{KY<<H($asW^$YU``^%}^%YkqqvLSxIkpE"
    "Pd9Z3pnzXm2GR(hckL0sl*dZy;s25FT;|<W))jW2MR$f};FmFz+nP3+BiH;ETXN417D-"
    "8IkM{C{=%MgMn7yF95GVoOc2L4A}p~Z?B)VkHG)+PSMYsVCQkL(*b-"
    "B*je<8`<(**Q_223*ynl1{cnPG1*CPo2>b~tZZ610hC7)}hto^Sy$2~V6Cgg7zHjgOs6_8!rWCHove0;GZ=v1XyD_!$X"
    "4B2fJ;wZ@>xZtjc75>kpSN6}sefd(h1l2EyW5u>#^;lrZ_l57ef8Txf7`16i}$CmOr8JUTs^qt`ZDzFlSkXU@BU4qr=Q"
    "!OPwH7Czc0dIubwmXz6p{YH}hz4f8^D1I>JZIjH#!|sQ!w<WV*u9Xsl4s&!r~1x(?9)X+58hnv+>0ni@-"
    "Fx|oI}wuk=Dr?!whH6;4f$GBrPxS{Q)u1G~{YKjXJr@-"
    "V;9e#_`h$idvupX&n^?Oo}V5QyewDa46>d89dohWa49?N`T3!VgPpAX5PSjTzuA>NJn0OA{w{U;FLgye@2kB&MrfOs$B"
    "*U)<JLwq<`o1Z~^Gvc#|$8}l@;yR7aUc^6u?d-"
    "PeDL%jDRK6?cw$G%xlEZv06*B@cJ)Jh<7600tPaOe&R9c)z*j`aIS&S$aDRxu*kmU%)Wwr+tf1r4p;u`q>AV06ppCn2_"
    "Q`)?4wWw5M^(gIEHT&#hH8f27f(Ckro3#s$lg%o`_BcD=H9Jq3JoD=v4bGd2{Haa(DR$0lc8zBo^Lt9OW6b7ZYj{}`<I"
    "daMwECMTkqEW4zg2mTT-"
    "+GA)U*1#Wvva;$4jo^Go_aHUNYCOwk$1|ijjdix20VyeZyXgwN=Zql%LL&62<TOD_)dJ#gbs(+INLU%j#I5zs!!+!Jd<"
    "B=vJ9(lmAKMdlGIC&sBaOYb4@1`3T^O+rFpaaVLMTcZ+$%=ixPE1?+nyeV$WcC_=neY=Hcof2<6{MQ82x@cW_MeuVo03"
    "7JO0B%zlwW+<Dce{x1zul|cqj^)i92^q;~BBzfU(PW%H#dT9>LZMs+gsEIrcyg5585<8J^?cG+tBmQRsTc|6lhmN8pQD"
    "NyX6GL4S3kteA;pnnS+Vy)LHo($`#kM`SyqPY^Eh&xCE`6wmFC|GwjI(waokYuzVG7JgYHx~?>O?jljrxLTHu0vCC)>R"
    "J|dn2vi<~&?SW^0ujV*T{@edu(iyzf_XUx@FL--F(!Z*T_?0BD*6;_P#hc$@@S;W}dHEaUAxVE3^p`<Du#J8g-"
    "5rGQInZC+#{U@1?UdeE{+)M2sw1l8hg+JT*O_5YZU5!@(?}P$0_eZ7&Hn!jXrRx;"
    ),
    "aarch64": (
    "c-qxhZ)jUp6hAM?+SexQ(yd~<>hhclT1QAn-O5}sN;^9g-"
    "PTg3RMNNf%>>gXHm|i^J6BPpA3G|nh>ki3woq6>WgSBug+T==GPNHRrG5~m_@Pjzlv?Ax$+^wBca4d#FJ8F$z5MR^oqO"
    "(m=l*$Tnw~l2&@>Rm36~-"
    "J4<LwG@1a~h6tmxLPzFWpzl+$ZIHJj@Bd?(@SBaI#2;Qu23vI8G@nevY>UgY1Y39FCBjdOxqtH1}H;=mc8X3O=8O8XH{"
    "A_pf@f}A(#YT`(%*9crD}p;$s<K0o3LoZnDA|}d5%*PA%fSu(IKE2ce@gR3uv9Ef58OigX2pI=%kZ-"
    "`vi&aXcLMtrX|*5uY2@pW_o1H&#ecJwiDwz(DM$Vd<TV`7Zseat|2M1T`Th{&uUF!{fqw2sKMx|`fPR*gd5a?do8o^A{"
    "ToXBr8uq*g?|zGQ6(N1<|4<P+^56ofu-O9MhqKJsk8O=ekHRAKEXwSv~4lY?>1KLy0xMC*Gq4VH&|l_uOGZxUi-oKzyI"
    "R;NMA{K-wl6yz20}pVSO_2@LOZ;rx)gqR#h)lUA}PUouN}-"
    "*b4_Pxn})O?>SWMIrk@oUU+t2GGZpI<fAPd>dYR?Z0dtVubm`~`&wS<Wi6uBj@xDoy3Cg?Zc`fwg~I*)=80%uZS8*c95"
    "a*2kUfyFLecJ%@mj7>%=WV9WHg6mYnvQX6Xy<Z!nNh=I&IamsZt)8+yy1u3W!_oMs`_PgoRigE<BP#4AUimdC89q2iZ^"
    "R3GXC%JDP)^&A|r=PtS)*!qffnIN^&4-$D2i;y*(8Qer<&csJok2v3ecc!=;@37^QpUn6`O;b#a>_vs^q-"
    "%j{p!tbDd9>Md<1=9Jgrt)n$mp_vVN)G$gXxK8sW-MlPrsJ!2KGukPPzBqZ+Zo=&Fv0h3hT{xd8BX&#X7~-"
    "y6^1t%zRmD2`4|T6)G^S8c4^ffUz+3l<%~DG|31L#9#$`UGYE}kMziN$W6X8F=smsF<1?De;OifM;M!K6Pu}eN<k|?U6"
    "J9)bByGE-"
    "9c6Wz^vk)6sC5x;mfL!jJB}W_!ro2A`rv0%D{fd_cf#2fC)D^1=eN+8^4`aW4z3;U6?brTeQ<8_nlrShGYy>9tNAn4=@"
    "4Aiwcsjfk1ui`9WZ?C*Hr2p%L+;F)8Pt7QI`ilpJHLnlrJ`|dN26T8V=tg?_bn(+jp#OF4G48lOooBph!NK#eGg(BgHv"
    ";H{yJ8_MS)EokEZ6szT{U>_PMB->vAkh<Gpo#9p(8_P72{#nbzm^S_OA8SfY1x2=8~{4d3Ae<H>ndaRh4dFmYKPTD=-"
    "w<4jFJ!Y2`igdDnou+MaBY#gEjhS7>c%X~<>F)JM%w!}hOShR_(J=Uv5$4b~PcUJe`?&+}>nWTwhcb@>m$dAA(8&7~^Z"
    "OjDf22}zp%?QgaD?1*X+DUu6MZ|B_atylyZydQO9Q!+(YzBV@=oo)lI#&KyqD5E6j(|6-"
    "MWds58L+Qe{nAt*bDz2|8C?&{JFkQK>0oq<#|Ovq09KCVy|x!k4Dzf#&;Yp)Hn0=e^*v-"
    "&~>ql`ha4uegg$iFP7iN_aH9R$vp9gF?ONf_%1A!zXzR)-b?loZIgXw95)gpPyaEZrDYcNujP6F{{Rr;_Sy"
    ),
}


@pytest.mark.parametrize("processor", LIBRARIES)
def test_binary_without_symbols(processor: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    program = tmp_path / "library.so"
    program.write_bytes(zlib.decompress(base64.b85decode(LIBRARIES[processor])))
    assert disassemble(program, tmp_path / "out") == 3
    monkeypatch.setenv("EUTROPIUS_HOME", str(tmp_path / "cache"))
    store = Store(tmp_path / "out")
    store.sync()
    with store.snapshot() as snapshot:
        ask = Relations(snapshot).answer
        hidden = re.search(r"FUN_[0-9a-f]+", ask("total", Direction.USES))
        assert hidden, "the function without a name is found"
        assert "calls through pointers, target unknown: L" in ask("total", Direction.USES)
        users = ask(hidden[0], Direction.USERS)
        assert "shapes.Shape.area L" in users and "total L" in users
        assert "shapes.Square.area" not in users
        assert "puts L" in ask(hidden[0], Direction.USES)
        assert "twice called" in ask(hidden[0], Direction.USES)
        assert hidden[0] in ask("twice called", Direction.USERS)
        assert "shapes.Square.vtable L" in ask("shapes.Square.area", Direction.USERS)
        assert "shapes.Square.area L" in ask("Square.vtable", Direction.USES)
    store.close()


def test_binary_errors(tmp_path: Path) -> None:
    program = tmp_path / "program"
    for content, reason in ((b"text", "not a PE file"), (b"\x7fELF\x02\x01" + bytes(8), "damaged")):
        program.write_bytes(content)
        with pytest.raises(BinaryError, match=reason):
            disassemble(program, tmp_path / "out")


# An app, built by javac and d8 from this:
#   package app;
#   interface Shape { int area(); }
#   class Square implements Shape {
#       int side;
#       Square(int side) { this.side = side; }
#       public int area() { return twice(side); }
#       static int twice(int x) { System.out.println("twice called"); return x * 2; }
#       static long twice(long x) { return x * 2; }
#   }
#   class Main {
#       static native int fast_sum(int[] values);
#       static int total(Shape shape) {
#           switch (shape.area()) { case 1: return 5; case 2: return 9; case 3: return 12; default: return fast_sum(new int[] {1, 2, 3}); }
#       }
#       static int make() {
#           try { return total(new Square(3)); } catch (IllegalStateException error) { return 0; }
#       }
#   }
APP = (
    "c-m!@O>7%Q6vyApe#Eg|yme?x3qtOeW8B!r#dcCvDuP2IBdSIUpAs4Gj^l0Y^~SpisSr_$gai^2a6ue^J3``A2?V`x<A"
    "69JK%BU6;06+R_|MKdcFRh?eKYfB=KbI7?DOSezV_r5`tpZsU;J_JyI*eq`OWojPyO8g@T2!%u0MLWLN-xEM2B0=GG))"
    "UMf4cy@gn#g<bcD7xEhBoz#hXIu)o57k478L1K1;Q2fPj51@D0mz$f5y@D=zG{0%IV=sc)`8fbzxxC)*IU2qe;0JcFNj"
    "6ee30tihoDh*o5bS{ECX^l$%Dew?DO?v+H;hBBW(0Qom#$0<_>C4s(482D_^Odr;TI*!($k1BOr5Y?clg6;JSOzU+F&|"
    "DXr$<P~DyKQv={)nK&**$=&D2`R?rfT)b)WWy%>Ii<*-P53bFlyK?__>+ZoSHR>c4Ky&W2~FrOwaAigG=wSjcwIG181n"
    "P+H3N$zv{Kc0uW$p5NnO;+W{?jk41)&QbYdW9c-N8;wf^dZJb!hZl`Khov)0#*$Ga^<Kogyje1s+LLB_BPXAJNj^8O^x"
    "wn>*mD*#O)7VGaz1KB5B&@50)>@DsQ-;~UgGA-4E>GIqW>x9P^7=jbbtFK?n_L?X4%<J{Vcm@Y>ph+SA#G}t`S=&zOLv"
    "J+aSKNLHVwTqLt@F5Ux=nZEp@lB-f~@JA3<Lg5H_#EpZ@Lg7M0YNf0KR$wZ3L8eP=GLlN$*tPh8BM+`R;k;rEcJsBmz7"
    "@L;oraa%fCB5YSF>DotI}eQAjuVOP*%t9F$ldA^e`TFaND-9li#T~L-XD=U61$R&@qR)Jk&-nG$&3SEl9h}TF@$+N@FW"
    "#eQ}F~8`t%t)I(nx4hT9X~t_*#5)%E3}yX<=7Q4|b?Qe7R5eF?`z4yA}CoC6V8y@B+05jS>M`(hZ&Wp@;WRS^a5YJJ&_"
    "2clZX8qpGdy)9a`=2Nv^tJCpo&2~dJJ1wtX>xkBsUcc4v)P1$-ft<vMhDGhm_1fi5)t3kEoBDDcADj0q_6|OL?rW3f{!"
    ";ginRif5815li@ZYt0?jMWgKDKT4Q}&yr{{}s9AEvdF&(%+3u7;X4tD_dpYN<`Ldde#LZmXKg96e9{r@W%~S9O*udcOM"
    "S4M)d*RZYy=s*e8$HUH4`"
)


def test_android_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    program = tmp_path / "classes.dex"
    program.write_bytes(zlib.decompress(base64.b85decode(APP)))
    assert disassemble(program, tmp_path / "out") == 2
    (tmp_path / "out/library.s").write_text(".globl Java_app_Main_fast_1sum\nJava_app_Main_fast_1sum:\n  ret\n")
    monkeypatch.setenv("EUTROPIUS_HOME", str(tmp_path / "cache"))
    store = Store(tmp_path / "out")
    store.sync()
    with store.snapshot() as snapshot:
        ask = Relations(snapshot).answer
        assert "app.Main.total L" in ask("app.Shape.area", Direction.USERS)
        assert "app.Shape.area L" in ask("app.Square.area", Direction.USERS).partition("overrides")[2]
        numbers, longs = ask("app.Square.twice", Direction.USERS).split("\n\n")
        assert "twice(I)I" in numbers and "app.Square.area L" in numbers
        assert "twice(J)J" in longs and "app.Square.area L" not in longs
        assert "app.Square.twice L" in ask("twice called", Direction.USERS)
        assert "java.io.PrintStream.println L" in ask("app.Square.twice", Direction.USES)
        assert "app.Main.total L" in ask("Java_app_Main_fast_1sum", Direction.USERS)
    store.close()


JAVA = {
    "src/main/java/shapes/Shape.java": """package shapes;

public interface Shape {
    int area();
    default int twice() { return area() * 2; }
}
""",
    "src/main/java/shapes/Square.java": """package shapes;

public class Square implements Shape {
    final int side;
    public Square(int side) { this.side = side; }
    public Square(String side) { this(Integer.parseInt(side)); }
    @Override public int area() { return side * side; }
    public Square grow(int by) { return new Square(side + by); }
    public Square grow(String by) { return new Square(by); }
}
""",
    "src/main/java/shapes/Box.java": """package shapes;

public abstract class Box<T extends Shape, B extends Box<T, B>> {
    abstract B self();
    abstract T content();
    B check() { return self(); }
    <R> R with(Visitor<? super T, R> visitor) { return visitor.visit(content()); }
    interface Visitor<A, R> { R visit(A value); }
}
""",
    "src/main/java/app/Main.java": """package app;

import java.util.*;
import shapes.*;
import static app.Names.label;

record Size(int width, long depth) { }

class Main {
    private final Map<String, List<Square>> groups = new HashMap<>();

    int listed(String name) {
        return groups.get(name).stream().filter(s -> s.area() > 1).findFirst().get().grow(1).side;
    }

    int looped(Collection<? extends Shape> shapes) {
        int sum = 0;
        for (var shape : shapes) sum += shape.twice();
        return sum;
    }

    <B extends Box<Square, B>> void boxed(B box) {
        box.check().check().with(square -> square.grow("2"));
    }

    String named(Object value) {
        Shape made = new Shape() { public int area() { return hidden(); } };
        if (value instanceof Size size && size.depth() > 1) return label(size.width());
        return label(made.area() + ", " + value);
    }

    private int hidden() { return 1; }
}
""",
    "src/main/java/app/Names.java": """package app;

class Names {
    static String label(int number) { return "" + number; }
    static String label(String text) { return text; }
}
""",
    "src/test/java/app/MainTest.java": """package app;

class MainTest { void sum() { new Main().looped(null); } }
""",
}


def test_java(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for path, content in JAVA.items():
        (tmp_path / "code" / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "code" / path).write_text(content)
    monkeypatch.setenv("EUTROPIUS_HOME", str(tmp_path / "cache"))
    store = Store(tmp_path / "code")
    store.sync()

    with store.snapshot() as snapshot:
        relations = Relations(snapshot)

        def users(name: str, words: str = "") -> str:
            """Of the overload whose first line has these words."""
            parts = relations.answer(name, Direction.USERS).split("\n\n")
            return next(part for part in parts if words in part.partition("\n")[0])

        assert "Main.listed L" in users("Square.grow", "int by")
        assert "Main.boxed" not in users("Square.grow", "int by")
        assert "Main.boxed L" in users("Square.grow", "String by"), "bounds and lambdas give types"
        assert "Main.boxed L" in users("Box.with") and "Main.boxed L" in users("Box.check")
        assert "Main.looped L" in users("Shape.twice"), "wildcards and `var`"
        assert "Main.named L" in users("Shape.area") and "Shape.twice L" in users("Shape.area")
        above = users("Square.area").partition("overrides, and may be called through:")[2]
        assert "Shape.area L" in above and "Main.listed L" in above
        assert "Main.named.$Shape L" in users("Shape.area").partition("overridden in")[2]
        assert "Main.named.$Shape.area L" in users("Main.hidden")
        assert "Square.grow L" in users("Square.<init>", "int side")
        assert "Square.<init> L" in users("Square.<init>", "int side"), "this(...)"
        assert "Main.named L" in users("Names.label", "int number").replace("L24", "L")
        assert "Main.named L" in users("Names.label", "String text")
        assert "Main.named L" in users("Size.depth"), "the parts of a record can be called"
        assert "in the tests of 1 files" in users("Main.looped")
        assert "maybe" not in "".join(map(users, ("Shape.area", "Square.area", "Box.with", "Size.width")))
    store.close()


GO = {
    "go.mod": "module example.com/shop // the name of this folder\n\ngo 1.26\n",
    "store/store.go": """package store

type Item struct{ Name string }

func (i *Item) Label() string { return i.Name }

type Shelf[T any] struct {
	base
	items []T
}

type base struct{ size int }

func (b base) Size() int { return b.size }

func (s *Shelf[T]) All() []T { return s.items }

type Labeled interface {
	Label() string
}

func Map[A, B any](from []A, change func(A) B) (to []B) {
	for _, one := range from {
		to = append(to, change(one))
	}
	return
}
""",
    "store/other.go": """package store

type Box struct{ Item }

type Number int

func (n Number) Label() int { return int(n) }
""",
    "main.go": """package main

import (
	"slices"
	"strings"

	stock "example.com/shop/store"
)

const low, high = 1, 2

func looped(s stock.Shelf[*stock.Item]) int {
	for _, item := range s.All() {
		item.Label()
	}
	return s.Size() + high
}

func mapped(s *stock.Shelf[stock.Item]) {
	boxes := stock.Map[stock.Item, stock.Box](s.All(), func(i stock.Item) stock.Box { return stock.Box{Item: i} })
	boxes[0].Label()
	told := stock.Map(boxes, func(b stock.Box) stock.Number { return 1 })
	told[0].Label()
}

func outside(items []stock.Item, l stock.Labeled) {
	slices.Values(items)
	var b strings.Builder
	b.Label()
	l.Label()
}

func switched(x any) {
	type args struct{ name string }
	switch v := x.(type) {
	case stock.Number:
		v.Label()
	case *stock.Item:
		v.Label()
	}
	_ = new(args{name: "new takes a value since Go 1.26"}.name)
}
""",
    "main_test.go": """package main

func TestLooped() { looped(nil) }
""",
}


def test_go(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for path, content in GO.items():
        (tmp_path / "code" / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "code" / path).write_text(content)
    monkeypatch.setenv("EUTROPIUS_HOME", str(tmp_path / "cache"))
    store = Store(tmp_path / "code")
    store.sync()

    with store.snapshot() as snapshot:
        relations = Relations(snapshot)

        def users(name: str) -> str:
            return relations.answer(name, Direction.USERS)

        item, number = users("Item.Label"), users("Number.Label")
        assert "looped L" in item, "type arguments reach what a method returns"
        assert "mapped L21" in item, "through an embedded struct"
        assert "switched L" in item and "switched L" in number, "each case has its own type"
        assert "mapped L23" in number, "type parameters are inferred from a function literal"
        assert "outside" not in number, "a method of the library"
        above = item.partition("satisfies, and may be called through:")[2]
        assert "Labeled.Label L" in above and "satisfies" not in number, "returns another type"
        implemented = users("Labeled").partition("implemented by:")[2].partition("step 1")[0]
        assert "Item L" in implemented and "Box L" in implemented and "Number" not in implemented
        assert "outside L" in users("Labeled.Label")
        assert "looped L" in users("base.Size") and "looped L" in users("high")
        assert "mapped L" in users("Map") and "mapped L" in users("Box.Item")
        assert "switched L" in users("args"), "a file with syntax the grammar does not know"
        assert "in the tests of 1 files" in users("looped")
        assert "maybe" not in "".join(map(users, ("Item.Label", "base.Size", "Map", "Shelf.All")))
    store.close()


# A module without names, built by clang from this:
#   void print(const char *text);
#   static int twice(int x) { print("twice called"); return x * 2; }
#   static int square(int x) { return x * x; }
#   static int (*const table[])(int) = {twice, square};
#   int total(int which) { return table[which & 1](3) + 1; }
#   int make(void) { return twice(4); }
MODULE = (
    "c-kF~!485j5JYFYttgE~V?1~;!JEI)t6u@Z9#9I1jm8sA^x$V(*u&dQW_L0u9*zLeigOxhh(Hb+#FE%HPu2BR<3X$>1R"
    "xc4#H^Sgl0DCyb#4C^P`>p=4U(?7S%}4)U`Pv==~*6OIE(Ubgg=Q8z5$yM2NMikbqXWbpHb;8%x}C{Pv-dMbrN@mTI)k"
    "h4MFPNSU9$Ue^sT;%A&6A1%J2TCxZ"
)


def test_webassembly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    program = tmp_path / "module.wasm"
    program.write_bytes(zlib.decompress(base64.b85decode(MODULE)))
    assert disassemble(program, tmp_path / "out") == 3
    monkeypatch.setenv("EUTROPIUS_HOME", str(tmp_path / "cache"))
    store = Store(tmp_path / "out")
    store.sync()
    with store.snapshot() as snapshot:
        ask = Relations(snapshot).answer
        hidden = re.search(r"FUN_\d+", ask("make", Direction.USES))
        assert hidden, "the function without a name is found"
        assert "print L" in ask(hidden[0], Direction.USES)
        assert hidden[0] in ask("twice called", Direction.USERS)
        assert "ANY_i32_to_i32 L" in ask("total", Direction.USES), "a call through a pointer"
        assert hidden[0] in ask("ANY_i32_to_i32", Direction.USES), "what the pointer can stand for"
    store.close()
