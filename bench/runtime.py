"""Compare relations with the calls that really happened while a test suite ran.

    python bench/runtime.py record PROJECT TRACE COMMAND...
    python bench/runtime.py compare PROJECT TRACE
"""

from __future__ import annotations

import atexit
import json
import os
import subprocess
import sys
import tempfile
import threading
from collections import Counter, defaultdict
from pathlib import Path
from types import FrameType

TRACE, ROOT = "EUTROPIUS_TRACE", "EUTROPIUS_TRACE_ROOT"


def install() -> None:
    """Runs inside every traced Python process. Must not import eutropius."""
    root = os.path.normcase(os.environ[ROOT])
    known: dict[str, bool] = {}
    calls: set[tuple[str, int, str, int, str]] = set()

    def inside(path: str) -> bool:
        if path not in known:
            is_file = not path.startswith("<")  # `<frozen os>`, `<string>`
            known[path] = is_file and os.path.normcase(os.path.abspath(path)).startswith(root)
        return known[path]

    def on_event(frame: FrameType, event: str, _: object) -> None:
        caller = frame.f_back
        if event != "call" or caller is None:
            return
        code, source = frame.f_code, caller.f_code.co_filename
        if inside(code.co_filename) and inside(source):
            calls.add(
                (source, caller.f_lineno, code.co_filename, code.co_firstlineno, code.co_name)
            )

    def save() -> None:
        sys.setprofile(None)
        target = Path(f"{os.environ[TRACE]}.{os.getpid()}")
        target.write_text(json.dumps(sorted(calls)), encoding="utf-8")

    atexit.register(save)
    threading.setprofile(on_event)
    sys.setprofile(on_event)


def record(root: Path, trace: Path, command: list[str]) -> int:
    with tempfile.TemporaryDirectory() as folder:
        here = str(Path(__file__).resolve().parent)
        hook = f"import sys\nsys.path.append({here!r})\nimport runtime\nruntime.install()\n"
        (Path(folder) / "sitecustomize.py").write_text(hook, encoding="utf-8")
        paths = [folder, os.environ.get("PYTHONPATH", "")]
        env = os.environ | {
            "PYTHONPATH": os.pathsep.join(filter(None, paths)),
            TRACE: str(trace.resolve()),
            ROOT: str(root),
        }
        return subprocess.run(command, env=env, check=False).returncode


def compare(root: Path, trace: Path) -> None:
    from eutropius.resolve import Resolver
    from eutropius.store import Store

    happened: defaultdict[tuple[str, int, str], set[tuple[str, int]]] = defaultdict(set)
    for part in trace.parent.glob(f"{trace.name}.*"):
        for source, line, target, start, name in json.loads(part.read_text(encoding="utf-8")):
            try:
                place = Path(source).resolve().relative_to(root).as_posix()
                callee = Path(target).resolve().relative_to(root).as_posix()
                happened[place, line, name].add((callee, start))
            except ValueError:
                continue  # generated code
    store = Store(root)
    store.sync()
    tally: Counter[str] = Counter()
    with store.snapshot() as snapshot:
        resolver = Resolver(snapshot)
        for (path, line, name), real in happened.items():
            refs = [r for r in snapshot.refs_named(name) if (r.file.path, r.line) == (path, line)]
            if len(refs) != 1:
                continue  # called under another name, or by the interpreter itself
            answer = resolver.resolve(refs[0])
            hit = any(
                symbol.file.path == target and symbol.start_line <= start <= symbol.end_line
                for symbol in answer.targets
                for target, start in real
            )
            label = "that function" if hit else "another of that name"
            tally[f"{answer.confidence}: {label}" if answer.targets else "missed"] += 1
    store.close()
    total = sum(tally.values()) or 1
    for label, count in sorted(tally.items()):
        print(f"{count:6} {count / total:6.1%} {label}")


def main() -> None:
    match sys.argv[1:]:
        case ["record", root, trace, *command] if command:
            sys.exit(record(Path(root).resolve(), Path(trace), command))
        case ["compare", root, trace]:
            compare(Path(root).resolve(), Path(trace))
        case _:
            sys.exit(__doc__)


if __name__ == "__main__":
    main()
