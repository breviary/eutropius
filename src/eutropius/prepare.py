"""Everything about one file that can be computed without the database.

Preparing a file touches no shared state, so files can be prepared on every core without a
lock. Threads would not help: parsing results are built under the interpreter lock.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import zlib
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from .extract import extract
from .model import FileFacts, Language

_WORD = re.compile(r"\w+")
_SUBWORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+|[^\W\d_a-zA-Z]+")


def words(value: str) -> list[str]:
    """Whole identifiers plus their camelCase and snake_case parts."""
    return [part for word in _WORD.findall(value) for part in _parts(word)]


@cache
def _parts(word: str) -> tuple[str, ...]:
    """Cached, because source code repeats its vocabulary all the time."""
    parts = _SUBWORD.findall(word)
    return (word.lower(), *(part.lower() for part in parts)) if len(parts) > 1 else (word.lower(),)


@dataclass(frozen=True, slots=True)
class Job:
    root: Path
    path: str
    language: Language
    size: int
    known_digest: bytes | None


@dataclass(frozen=True, slots=True)
class Content:
    packed_source: bytes
    facts: FileFacts
    path_words: str
    file_words: str
    name_words: list[str]
    text_words: list[str]


@dataclass(frozen=True, slots=True)
class Prepared:
    path: str
    language: Language
    size: int
    mtime_ns: int
    read_ns: int
    digest: bytes
    content: Content | None
    """None when the file still has the known digest."""


def prepare(job: Job) -> Prepared | None:
    """None when the file cannot be read, which includes having just been deleted."""
    try:
        stat = (job.root / job.path).stat()
        read_ns = time.time_ns()
        source = (job.root / job.path).read_bytes()
    except OSError:
        return None
    digest = hashlib.sha256(source).digest()
    content = None if digest == job.known_digest else _content(job, source)
    return Prepared(
        job.path, job.language, stat.st_size, stat.st_mtime_ns, read_ns, digest, content
    )


def _content(job: Job, source: bytes) -> Content:
    facts = extract(source, job.language)
    children: dict[int, list[tuple[int, int]]] = {}
    for symbol in facts.symbols:
        if symbol.parent is not None:
            children.setdefault(symbol.parent, []).append((symbol.start_byte, symbol.end_byte))
    texts: list[str] = []
    for index, symbol in enumerate(facts.symbols):
        own, cursor = b"", symbol.start_byte
        for start, end in children.get(index, ()):
            own += source[cursor:start]
            cursor = max(cursor, end)
        texts.append(_joined(own + source[cursor : symbol.end_byte]))
    path_words = " ".join(words(job.path))
    return Content(
        zlib.compress(source),
        facts,
        path_words,
        f"{path_words} {_joined(source)}",
        [" ".join(words(f"{job.path} {symbol.qualname}")) for symbol in facts.symbols],
        texts,
    )


def _joined(source: bytes) -> str:
    return " ".join(words(source.decode("utf-8", "replace")))


STARTUP_SECONDS = time.process_time()
"""What this process spent on starting and importing. A worker has to spend the same."""


def usable_cpus() -> int:
    """Honours CPU limits such as `taskset` where the platform reports them."""
    if hasattr(os, "sched_getaffinity"):
        return len(os.sched_getaffinity(0))
    return os.cpu_count() or 1


def prepare_all(jobs: list[Job]) -> Iterator[Prepared | None]:
    """Work alone, and call in the other cores once the rest would outlast their startup."""
    jobs = sorted(jobs, key=lambda job: job.size)
    pending = list(jobs)
    cpus = usable_cpus()
    started = time.perf_counter()
    done_bytes = 0
    for done, job in enumerate(jobs, 1):
        pending.pop(0)
        yield prepare(job)
        done_bytes += job.size
        elapsed = time.perf_counter() - started
        # Small files come first. Per byte they look slow, per file they look fast, so the
        # lower of the two estimates never calls for help too early.
        remaining = elapsed * min(
            sum(j.size for j in pending) / max(done_bytes, 1), len(pending) / done
        )
        workers = min(cpus, len(pending))
        if workers > 1 and remaining > STARTUP_SECONDS + remaining / workers:
            with ProcessPoolExecutor(workers) as pool:
                yield from pool.map(prepare, reversed(pending))  # largest first
            return
