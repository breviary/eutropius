"""Run the tests that uncommitted edits can break, and report only what failed."""

from __future__ import annotations

import heapq
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .model import Symbol
from .prepare import words
from .resolve import Resolver, same_family
from .store import Snapshot

TEST_WORDS = frozenset({"test", "tests", "spec"})
"""How pytest, unittest, jest, vitest and mocha recognise test files."""

RELATED = 5
"""Related test files per run. In 54 Django commits, the first 3 included a test that the commit
changed in 70% of cases and the first 5 in 72%, so more would mostly cost time."""

RANK_OFFSET = 10
"""Reciprocal rank fusion: the higher, the less a first place counts."""

EXPANSIONS = 200
"""Symbols whose users are looked up, strongest link first."""

OUTPUT_CHARS = 4000
"""Shown of a failed run. Test runners put failures and the summary last."""

_HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@")
_ESCAPES = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CMD_SPECIAL = re.compile(r'[&|<>^%!"()]')


@dataclass(frozen=True, slots=True)
class Change:
    path: str
    lines: tuple[range, ...]
    """Empty for a new file: all of it changed."""


def changes(root: Path) -> list[Change]:
    """Edits since the last commit, with their lines as they are now."""

    def git(*arguments: str) -> str:
        command = ["git", "-C", str(root), "-c", "core.quotepath=off", *arguments]
        return subprocess.run(
            command, capture_output=True, stdin=subprocess.DEVNULL
        ).stdout.decode("utf-8", "replace")

    found: dict[str, list[range]] = {}
    path = None
    diff = git("diff", "HEAD", "--relative", "--no-ext-diff", "--no-color", "--no-prefix", "-U0")
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[4:].rstrip("\t")
            found[path] = []
        elif path and (hunk := _HUNK.match(line)):
            start, count = int(hunk[1]), int(hunk[2] or 1)
            # A pure deletion has no lines left. It sits between `start` and the next line.
            found[path].append(range(start, start + max(count, 2 if not count else 1)))
    found.pop("/dev/null", None)
    new = git("ls-files", "--others", "--exclude-standard", "-z").split("\0")
    return [Change(p, tuple(r)) for p, r in found.items()] + [Change(p, ()) for p in new if p]


def named_like_test(path: str) -> bool:
    *folders, name = path.lower().split("/")
    return not TEST_WORDS.isdisjoint(words(name)) or "__tests__" in folders


class Affected:
    """Which test files depend on edited code, most dependent first."""

    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.resolver = Resolver(snapshot)
        # Helpers carry the same names, so a test file also has to contain a test.
        containing = snapshot.files_with_tests()
        self.all_tests = {
            file.id: file
            for file in snapshot.files.values()
            if file.id in containing and named_like_test(file.path)
        }
        self.tests = self.all_tests

    def select(self, edits: list[Change]) -> list[str]:
        """Edited tests, then the best of three rankings that miss different things."""
        files = [f for edit in edits if (f := self.snapshot.files.get(edit.path))]
        self.tests = {
            id_: test
            for id_, test in self.all_tests.items()
            if any(same_family(test, file) for file in files)
        }
        ranks: dict[str, float] = defaultdict(float)
        edited = self._edited(edits)
        for scores in (self._by_use(edited), self._by_text(edited), self._by_history(edits)):
            ordered = sorted(scores, key=lambda id_: (-scores[id_], self.tests[id_].path))
            for place, file_id in enumerate(ordered):
                ranks[self.tests[file_id].path] += 1 / (RANK_OFFSET + place)
        own = [file.path for file in files if file.id in self.tests]
        best = sorted(ranks, key=lambda path: (-ranks[path], path))[:RELATED]
        return list(dict.fromkeys(own + best))

    def _edited(self, edits: list[Change]) -> list[Symbol]:
        """The innermost symbols that contain an edited line."""
        found: dict[int, Symbol] = {}
        for edit in edits:
            file = self.snapshot.files.get(edit.path)
            if not file or file.id in self.tests:
                continue
            level = self.snapshot.top_level(file)
            while level:
                deeper: list[Symbol] = []
                for symbol in level:
                    touched = [
                        r for r in edit.lines
                        if r.start <= symbol.end_line and r.stop > symbol.start_line
                    ]
                    if edit.lines and not touched:
                        continue
                    found[symbol.id] = symbol
                    members = self.snapshot.members(symbol)
                    if members and edit.lines and all(
                        any(m.start_line <= r.start and r.stop - 1 <= m.end_line for m in members)
                        for r in touched
                    ):
                        del found[symbol.id]
                    deeper += members
                level = deeper
        return list(found.values())

    def _by_use(self, edited: list[Symbol]) -> dict[int, float]:
        """Follow uses backwards. A guess among n equal targets is worth 1/n of a fact."""
        best: dict[int, float] = {}
        tests: dict[int, float] = defaultdict(float)
        queue = [(-1.0, s.id, s) for s in edited]
        heapq.heapify(queue)
        while queue and len(best) < EXPANSIONS:
            weight, _, symbol = heapq.heappop(queue)
            if symbol.id in best:
                continue
            best[symbol.id] = -weight
            links = self.resolver.callers(symbol)
            for link in links:
                worth = -weight / link.alternatives
                if link.file.id in self.tests:
                    tests[link.file.id] += worth / len(links)
                elif link.symbol and link.symbol.id not in best:
                    heapq.heappush(queue, (-worth / len(links) ** 0.5, link.symbol.id, link.symbol))
        return dict(tests)

    def _by_text(self, edited: list[Symbol]) -> dict[int, float]:
        """Test files that use the words of the edited symbols' names."""
        tests: dict[int, float] = defaultdict(float)
        for term in {w for s in edited for w in words(s.qualname)}:
            for file_id, score in self.snapshot.scores("file_texts", term).items():
                if file_id in self.tests:
                    tests[file_id] += score
        return dict(tests)

    def _by_history(self, edits: list[Change]) -> dict[int, float]:
        """Test files that past commits changed together with the edited files."""
        tests: dict[int, float] = defaultdict(float)
        for edit in edits:
            file = self.snapshot.files.get(edit.path)
            if file and file.id not in self.tests:
                for other, share in self.snapshot.changed_with(file.id).items():
                    if other in self.tests:
                        tests[other] += share
        return dict(tests)


@dataclass(frozen=True, slots=True)
class Runner:
    """The test command that the user configured. Nothing the agent says becomes part of it."""

    root: Path
    command: tuple[str, ...]
    timeout: float

    def run(self, tests: list[str]) -> str:
        program = shutil.which(self.command[0]) or self.command[0]
        # A name from the repository must not be read as an option.
        files = [f"./{path}" if path.startswith("-") else path for path in tests]
        if Path(program).suffix.lower() in {".bat", ".cmd"}:
            # cmd.exe would run what follows such a character.
            files = [path for path in files if not _CMD_SPECIAL.search(path)]
        log = Path(tempfile.gettempdir()) / f"eutropius-check-{os.getpid()}.log"
        started = time.perf_counter()
        # A file, because a pipe stays open as long as any process the tests left behind.
        with log.open("wb") as output:
            try:
                process = subprocess.Popen(
                    [program, *self.command[1:], *files],
                    cwd=self.root,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except OSError as error:
                return f"cannot start `{self.command[0]}`: {error}"
            try:
                code = process.wait(self.timeout)
            except subprocess.TimeoutExpired:
                _stop(process)
                code = None
        verdict = {0: "passed", None: f"stopped after {self.timeout:.0f} s"}.get(
            code, f"FAILED (exit {code})"
        )
        head = f"{verdict} in {time.perf_counter() - started:.1f} s: {' '.join(files)}"
        if code == 0:
            return head
        text = _ESCAPES.sub("", log.read_bytes().decode("utf-8", "replace")).strip()
        shown = text[-OUTPUT_CHARS:]
        if len(shown) < len(text):
            shown = f"[full output: {log}]\n{shown.partition(chr(10))[2]}"
        return f"{head}\n{shown}"


def _stop(process: subprocess.Popen[bytes]) -> None:
    """Including the workers that the test runner started."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
    else:
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()
