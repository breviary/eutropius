"""What past commits say about files: the words used for them, and what changed together."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .extract import language_of


@dataclass(frozen=True, slots=True)
class Commit:
    subject: str
    paths: tuple[str, ...]


def ask_head(root: Path) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        ["git", "-C", str(root), "rev-parse", "--verify", "-q", "HEAD"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )


def read_head(process: subprocess.Popen[bytes]) -> str | None:
    """None outside a repository, and in one without commits."""
    return process.communicate()[0].decode().strip() or None


def follows(root: Path, old: str, new: str) -> bool:
    """False after a rebase, and when switching to a branch that lacks `old`."""
    return (
        subprocess.run(
            ["git", "-C", str(root), "merge-base", "--is-ancestor", old, new], capture_output=True
        ).returncode
        == 0
    )


def commits(root: Path, revisions: list[str], byte_limit: int) -> Iterator[Commit]:
    """Newest first. History older than `byte_limit` allows is not even read from git."""
    command = [
        "git", "-C", str(root), "-c", "core.quotepath=off", "log", "--no-merges", "--relative",
        "--name-only", "--format=%x00%s", *revisions,
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        assert process.stdout
        subject: str | None = None
        paths: list[str] = []
        read = 0
        for raw in process.stdout:
            read += len(raw)
            line = raw.decode("utf-8", "replace").rstrip("\n")
            if line.startswith("\0"):
                if subject is not None and paths:
                    yield Commit(subject, tuple(paths))
                subject, paths = line[1:], []
                if read > byte_limit:
                    process.kill()
                    return
            elif language_of(line):
                paths.append(line)
        if subject is not None and paths:
            yield Commit(subject, tuple(paths))
