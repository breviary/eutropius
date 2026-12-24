"""Does an answer contain the files a real change touched?

Replays the history of a clone: check out the parent of each commit, ask with the commit
subject, compare with the files the commit modified. Work happens in temporary worktrees.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import tempfile
import time
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean, median

from eutropius.explore import Explorer
from eutropius.extract import language_of
from eutropius.store import Store


BODY = re.compile(r"## (.+?)::.+ L(\d+)-(\d+) \((?!class)")
GAP = re.compile(r"\.\.\. L(\d+)-(\d+)")
HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))?")


@dataclass(frozen=True, slots=True)
class Case:
    commit: str
    subject: str
    files: frozenset[str]


@dataclass(frozen=True, slots=True)
class Outcome:
    file_shown: bool
    recall: float
    edits_shown: float | None
    answer_chars: int
    touched_chars: int
    seconds: float


def git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *arguments], capture_output=True, check=True)
    return result.stdout.decode("utf-8", "replace")


def cases(repo: Path, limit: int) -> list[Case]:
    log = git(
        repo, "log", "origin/HEAD", "--no-merges", "--min-parents=1", "--diff-filter=M",
        "--name-only", "--format=%x00%H%x09%s",
    )
    found: list[Case] = []
    for entry in log.split("\0")[1:]:
        head, *changed = entry.splitlines()
        commit, _, subject = head.partition("\t")
        files = frozenset(path for path in changed if language_of(path))
        if files:
            found.append(Case(commit, subject, files))
        if len(found) == limit:
            break
    return found


def run(repo: Path, case: Case) -> Outcome:
    git(repo, "checkout", "-q", "--force", f"{case.commit}^")
    store = Store(repo)
    started = time.perf_counter()
    store.sync()
    with store.snapshot() as snapshot:
        answer = Explorer(snapshot).explore(case.subject)
    seconds = time.perf_counter() - started
    store.close()
    shown = visible(answer)
    edits = edited_lines(repo, case.commit)
    return Outcome(
        file_shown=any(path in case.files for path, _ in shown),
        recall=sum(mentions(answer, path) for path in case.files) / len(case.files),
        edits_shown=(
            fmean(
                any((path, line) in shown for line in range(first, last + 1))
                for path, first, last in edits
            )
            if edits
            else None
        ),
        answer_chars=len(answer),
        touched_chars=sum((repo / path).stat().st_size for path in case.files),
        seconds=seconds,
    )


def visible(answer: str) -> set[tuple[str, int]]:
    """(path, line) of every source line in the answer, without what an excerpt left out."""
    lines: set[tuple[str, int]] = set()
    path = ""
    for text in answer.splitlines():
        if text.startswith("## "):
            match = BODY.match(text)
            path = match[1] if match else ""
            if match:
                lines |= {(path, n) for n in range(int(match[2]), int(match[3]) + 1)}
        elif match := GAP.fullmatch(text):
            lines -= {(path, n) for n in range(int(match[1]), int(match[2]) + 1)}
    return lines


def mentions(answer: str, path: str) -> bool:
    """Paths appear whole, or with their folder written once: `src/app/{a.py: ... | b.py: ...}`."""
    if re.search(rf"(?m)(^|[ ;]){re.escape(path)}:", answer):
        return True
    folder, slash, name = path.rpartition("/")
    groups = re.findall(rf"(?m)(?:^|[ ;]){re.escape(folder + slash)}\{{(.*?)\}}", answer)
    return any(re.search(rf"(^|\| ){re.escape(name)}: ", group) for group in groups)


def edited_lines(repo: Path, commit: str) -> list[tuple[str, int, int]]:
    """(path, first, last) of every hunk, in the line numbers before the commit."""
    edits: list[tuple[str, int, int]] = []
    path = ""
    for line in git(repo, "diff", "-U0", "--diff-filter=M", f"{commit}^", commit).splitlines():
        if line.startswith("--- a/"):
            path = line[6:]
        elif (match := HUNK.match(line)) and language_of(path):
            first, count = int(match[1]), int(match[2] or 1)
            edits.append((path, first, first + max(count, 1) - 1))
    return edits


def run_share(tree: Path, share: list[Case]) -> list[Outcome]:
    return [run(tree, case) for case in share]


@contextmanager
def worktrees(clone: Path, count: int) -> Iterator[list[Path]]:
    """Created one by one: git does not allow concurrent `worktree add` in one repository."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        trees = [Path(folder) / f"tree{number}" for number in range(count)]
        try:
            for tree in trees:
                git(clone, "worktree", "add", "-q", "--detach", "--no-checkout", str(tree), "origin/HEAD")
            yield trees
        finally:
            for tree in filter(Path.exists, trees):
                git(clone, "worktree", "remove", "--force", str(tree))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("clone", type=Path)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--jobs", type=int, default=4)
    options = parser.parse_args()
    found = cases(options.clone, options.limit)
    shares = [found[start :: options.jobs] for start in range(options.jobs)]
    with (
        worktrees(options.clone.resolve(), options.jobs) as trees,
        ProcessPoolExecutor(options.jobs) as pool,
    ):
        outcomes = [outcome for part in pool.map(run_share, trees, shares) for outcome in part]
    edits = [o.edits_shown for o in outcomes if o.edits_shown is not None]
    print(f"cases                       {len(outcomes)}")
    print(f"shows code of a changed file {fmean(o.file_shown for o in outcomes):.1%}")
    print(f"changed files named         {fmean(o.recall for o in outcomes):.1%}")
    print(f"edited places shown         {fmean(edits):.1%}")
    print(f"answer, median chars        {median(o.answer_chars for o in outcomes):.0f}")
    print(f"changed files, median chars {median(o.touched_chars for o in outcomes):.0f}")
    print(f"update and answer, median s {median(o.seconds for o in outcomes):.2f}")


if __name__ == "__main__":
    main()
