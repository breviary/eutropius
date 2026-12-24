"""Does an answer contain the files a real change touched?

Replays the history of a clone: check out the parent of each commit, ask with the commit
subject, compare with the files the commit modified. Work happens in temporary worktrees.
"""

from __future__ import annotations

import argparse
import subprocess
import tempfile
import time
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, median

from eutropius.explore import Explorer
from eutropius.extract import language_of
from eutropius.store import Store


MENTIONS = "## Also relevant, not shown"


@dataclass(frozen=True, slots=True)
class Case:
    commit: str
    subject: str
    files: frozenset[str]


@dataclass(frozen=True, slots=True)
class Outcome:
    any_body: bool
    any_listed: bool
    recall: float
    answer_chars: int
    gold_chars: int
    seconds: float


def git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *arguments], capture_output=True, check=True)
    return result.stdout.decode("utf-8", "replace")


def cases(repo: Path, limit: int) -> list[Case]:
    found: list[Case] = []
    for line in git(repo, "log", "origin/HEAD", "--no-merges", "--min-parents=1", "--format=%H%x09%s").splitlines():
        commit, _, subject = line.partition("\t")
        changed = git(repo, "show", "--format=", "--name-only", "--diff-filter=M", commit)
        files = frozenset(path for path in changed.splitlines() if language_of(path))
        if files:
            found.append(Case(commit, subject, files))
    return found[:limit]


def run(repo: Path, case: Case) -> Outcome:
    git(repo, "checkout", "-q", "--force", f"{case.commit}^")
    store = Store(repo)
    started = time.perf_counter()
    store.sync()
    with store.snapshot() as snapshot:
        answer = Explorer(snapshot).explore(case.subject)
    seconds = time.perf_counter() - started
    store.close()
    lines = answer.splitlines()
    bodies = {line[3:].split("::")[0] for line in lines if line.startswith("## ") and "::" in line}
    mentions = lines[lines.index(MENTIONS) + 1 :] if MENTIONS in lines else []
    listed = bodies | {line.split(": ")[0] for line in mentions}
    return Outcome(
        any_body=bool(case.files & bodies),
        any_listed=bool(case.files & listed),
        recall=len(case.files & listed) / len(case.files),
        answer_chars=len(answer),
        gold_chars=sum((repo / path).stat().st_size for path in case.files),
        seconds=seconds,
    )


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
    print(f"cases            {len(outcomes)}")
    print(f"hit in bodies    {mean(o.any_body for o in outcomes):.1%}")
    print(f"hit anywhere     {mean(o.any_listed for o in outcomes):.1%}")
    print(f"file recall      {mean(o.recall for o in outcomes):.1%}")
    print(f"answer chars     median {median(o.answer_chars for o in outcomes):.0f}")
    print(f"touched files    median {median(o.gold_chars for o in outcomes):.0f} chars")
    print(f"seconds          median {median(o.seconds for o in outcomes):.2f}")


if __name__ == "__main__":
    main()
