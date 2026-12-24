"""One SQLite file per project. Holds the facts, the search indexes and the indexed source.

Source text lives next to the facts and everything is replaced in one transaction, so an
answer can never combine new source with old relations.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache, cached_property
from pathlib import Path

from . import history
from .extract import language_of
from .model import (
    BindingFact,
    File,
    ImportFact,
    Language,
    Package,
    Ref,
    RefKind,
    Symbol,
    SymbolKind,
)
from .prepare import Content, Job, Prepared, prepare_all, words

SCHEMA = """
CREATE TABLE files (
    id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, language TEXT NOT NULL,
    size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, indexed_ns INTEGER NOT NULL,
    digest BLOB NOT NULL, source BLOB NOT NULL
);
CREATE TABLE symbols (
    id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES files ON DELETE CASCADE,
    parent_id INTEGER, kind TEXT NOT NULL, name TEXT NOT NULL, qualname TEXT NOT NULL,
    start_line INTEGER, end_line INTEGER, start_byte INTEGER, end_byte INTEGER, signature TEXT,
    visible_from INTEGER, visible_to INTEGER
);
CREATE TABLE packages (
    path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, name TEXT, dependencies TEXT, main TEXT
);
CREATE INDEX symbols_name ON symbols(name);
CREATE INDEX symbols_place ON symbols(file_id, name, parent_id);
CREATE INDEX symbols_parent ON symbols(parent_id);
CREATE TABLE refs (
    file_id INTEGER NOT NULL REFERENCES files ON DELETE CASCADE,
    symbol_id INTEGER, kind TEXT NOT NULL, name TEXT NOT NULL, receiver TEXT, line INTEGER
);
CREATE INDEX refs_name ON refs(name);
CREATE INDEX refs_symbol ON refs(symbol_id);
CREATE INDEX refs_file ON refs(file_id);
CREATE TABLE imports (
    file_id INTEGER NOT NULL REFERENCES files ON DELETE CASCADE,
    alias TEXT NOT NULL, module TEXT NOT NULL, name TEXT
);
CREATE INDEX imports_file ON imports(file_id, alias);
CREATE INDEX imports_name ON imports(name);
CREATE TABLE bindings (
    file_id INTEGER NOT NULL REFERENCES files ON DELETE CASCADE,
    symbol_id INTEGER, variable TEXT NOT NULL, types TEXT NOT NULL,
    visible_from INTEGER, visible_to INTEGER
);
CREATE INDEX bindings_file ON bindings(file_id, variable);
CREATE VIRTUAL TABLE symbol_names USING fts5(
    words, content='', contentless_delete=1, tokenize='porter unicode61'
);
CREATE VIRTUAL TABLE symbol_texts USING fts5(
    words, content='', contentless_delete=1, tokenize='porter unicode61'
);
CREATE VIRTUAL TABLE file_paths USING fts5(
    words, content='', contentless_delete=1, tokenize='porter unicode61'
);
CREATE VIRTUAL TABLE file_texts USING fts5(
    words, content='', contentless_delete=1, tokenize='porter unicode61'
);
CREATE TABLE history (head TEXT NOT NULL);
CREATE TABLE commits (id INTEGER PRIMARY KEY, words INTEGER NOT NULL, files INTEGER NOT NULL);
CREATE TABLE commit_files (path TEXT NOT NULL, commit_id INTEGER NOT NULL);
CREATE INDEX commit_files_path ON commit_files(path, commit_id);
CREATE INDEX commit_files_commit ON commit_files(commit_id, path);
CREATE VIRTUAL TABLE commit_texts USING fts5(
    words, content='', contentless_delete=1, tokenize='porter unicode61'
);
"""

TABLES = re.findall(r"CREATE (?:VIRTUAL )?TABLE (\w+)", SCHEMA)[::-1]
"""Children before the `files` table they reference."""

SYMBOL_COLUMNS = """
    s.id, s.parent_id, s.kind, s.name, s.qualname, s.start_line, s.end_line,
    s.start_byte, s.end_byte, s.signature, f.id, f.path, f.language,
    s.visible_from
"""

FILE_TABLES = ("file_paths", "file_texts")
MANIFESTS = frozenset({"package.json", "deno.json", "Cargo.toml", "go.mod"})
LISTING = ("ls-files", "-z", "--cached", "--others", "--exclude-standard")

LOCK_PATIENCE_SECONDS = 60
"""Long enough for another session to write a first index of a large project."""

PLAIN_FOLDER_LIMIT = 20_000
"""Source files in a folder without git. More is rarely one project: a home folder has 60,000."""

MINIMUM_SQLITE = (3, 43, 0)
"""First release with `contentless_delete`."""

BM25_K1, BM25_B = 1.2, 0.75
"""The values built into SQLite's bm25(), so that all evidence is on one scale."""

RACY_WINDOW_NS = 2_000_000_000
"""FAT stores mtimes in 2 s steps, the coarsest in use. A file indexed this soon after its
mtime may have changed again without the mtime moving, so it is hashed instead of trusted."""


class FolderError(Exception):
    """The folder is not a project that can be indexed."""


def code_version() -> str:
    """Fingerprint of this package: changed extraction code invalidates old indexes."""
    digest = hashlib.sha256()
    for path in sorted(Path(__file__).parent.glob("*.py")):
        digest.update(path.read_bytes())
    return digest.hexdigest()


def cache_home() -> Path:
    if override := os.environ.get("EUTROPIUS_HOME"):
        return Path(override)
    match sys.platform:
        case "win32":
            base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        case "darwin":
            base = Path.home() / "Library" / "Caches"
        case _:
            base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "eutropius"


@dataclass(frozen=True, slots=True)
class SyncReport:
    files: int
    changed: int
    removed: int
    seconds: float


@dataclass(frozen=True, slots=True)
class KnownFile:
    id: int
    size: int
    mtime_ns: int
    indexed_ns: int
    digest: bytes

    def is_current(self, stat: os.stat_result) -> bool:
        return (
            (self.size, self.mtime_ns) == (stat.st_size, stat.st_mtime_ns)
            and self.indexed_ns - self.mtime_ns > RACY_WINDOW_NS
        )


def _read_crate(path: Path) -> tuple[str, str, str]:
    """Name, dependencies and library file of a `Cargo.toml`."""
    try:
        content = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", "", ""
    package, library = content.get("package", {}), content.get("lib", {})
    name = library.get("name") or package.get("name") or ""
    return name, " ".join(content.get("dependencies", {})), library.get("path") or "src/lib.rs"


def _read_module(path: Path) -> str:
    """The import path that a `go.mod` gives its folder."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return ""
    words = (line.partition("//")[0].split() for line in lines)
    return next((w[1].strip('"`') for w in words if len(w) == 2 and w[0] == "module"), "")


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        key = hashlib.sha256(os.path.normcase(self.root).encode()).hexdigest()[:16]
        self.path = cache_home() / f"{self.root.name}-{key}.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = self._open()

    def _open(self) -> sqlite3.Connection:
        if sqlite3.sqlite_version_info < MINIMUM_SQLITE:
            needed = ".".join(map(str, MINIMUM_SQLITE))
            raise RuntimeError(
                f"SQLite {needed} or newer is required, this Python has {sqlite3.sqlite_version}. "
                "A Python installed by uv includes a recent one."
            )
        db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        db.execute(f"PRAGMA busy_timeout = {LOCK_PATIENCE_SECONDS * 1000}")
        self._use_wal(db)
        db.execute("PRAGMA synchronous = NORMAL")
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        version = code_version()
        try:
            db.execute("CREATE TABLE IF NOT EXISTS meta (version TEXT NOT NULL)")
            row = db.execute("SELECT version FROM meta").fetchone()
            if row is None or row[0] != version:
                for table in TABLES:
                    db.execute(f"DROP TABLE IF EXISTS {table}")
                for statement in SCHEMA.split(";"):
                    db.execute(statement)
                db.execute("DELETE FROM meta")
                db.execute("INSERT INTO meta VALUES (?)", (version,))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        return db

    @staticmethod
    def _use_wal(db: sqlite3.Connection) -> None:
        """SQLite does not apply the busy timeout to this switch, so sessions that create the
        index together have to wait for each other here."""
        deadline = time.monotonic() + LOCK_PATIENCE_SECONDS
        while True:
            try:
                db.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as error:
                busy = error.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
                if not busy or time.monotonic() > deadline:
                    raise
            time.sleep(0.01)

    # -- writing -----------------------------------------------------------

    def sync(self) -> SyncReport:
        """Bring the index up to the working tree, uncommitted edits included.

        Files are read and parsed before the write lock is taken, so other sessions keep
        answering meanwhile. Two sessions may prepare the same file; the second one finds the
        digest already stored and skips it.
        """
        started = time.perf_counter()
        head = history.ask_head(self.root)
        listing = self._ask_files()
        # Both git processes answer while the files already known are being looked at.
        known = self._known()
        stats = {path: self._stat(path) for path in known}
        listed = self._read_files(listing)
        self._sync_packages([p for p in listed if p.rpartition("/")[2] in MANIFESTS])
        present = {
            path: language
            for path in listed
            if (language := language_of(path)) and self._remembered(stats, path)
        }
        gone = known.keys() - present.keys()
        jobs = [
            Job(self.root, path, language, stat.st_size, row.digest if row else None)
            for path, language in present.items()
            if (stat := stats[path]) and not ((row := known.get(path)) and row.is_current(stat))
        ]
        prepared = [item for item in prepare_all(jobs) if item]
        changed = self._write(prepared, gone) if prepared or gone else 0
        self._sync_history(history.read_head(head))
        return SyncReport(len(present), changed, len(gone), time.perf_counter() - started)

    def _sync_packages(self, paths: list[str]) -> None:
        found = {path: stat for path in paths if (stat := self._stat(path))}
        rows = self.db.execute("SELECT path, size, mtime_ns FROM packages").fetchall()
        if {row[0]: row[1:] for row in rows} == {
            path: (stat.st_size, stat.st_mtime_ns) for path, stat in found.items()
        }:
            return
        packages: list[tuple[object, ...]] = []
        for path, stat in found.items():
            if path.endswith(".toml"):
                row = (path, stat.st_size, stat.st_mtime_ns, *_read_crate(self.root / path))
                packages.append(row)
                continue
            if path.endswith(".mod"):
                row = (path, stat.st_size, stat.st_mtime_ns, _read_module(self.root / path), "", "")
                packages.append(row)
                continue
            try:
                content = json.loads((self.root / path).read_bytes())
            except (OSError, ValueError):
                content = {}
            content = content if isinstance(content, dict) else {}
            installed = [
                name
                for field, names in content.items()
                if field.lower().endswith("dependencies") and isinstance(names, dict)
                for name in names
            ]
            # An import map mixes own folders with packages; only the latter have a scheme.
            mapped = content.get("imports")
            if isinstance(mapped, dict):
                installed += [n for n, to in mapped.items() if isinstance(to, str) and ":" in to]
            name = str(content.get("name") or "")
            packages.append((path, stat.st_size, stat.st_mtime_ns, name, " ".join(installed), ""))
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("DELETE FROM packages")
            self.db.executemany("INSERT INTO packages VALUES (?,?,?,?,?,?)", packages)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _sync_history(self, new: str | None) -> None:
        """Append new commits. Start over when the branch no longer contains the old ones."""
        row = self.db.execute("SELECT head FROM history").fetchone()
        old = row[0] if row else None
        if new == old:
            return
        extends = bool(old and new and history.follows(self.root, old, new))
        # History supports the code, so it may not outgrow it.
        limit = self.db.execute("SELECT coalesce(sum(size), 0) FROM files").fetchone()[0]
        revisions = [f"{old}..{new}"] if extends else [new] if new else []
        found = list(history.commits(self.root, revisions, limit)) if revisions else []
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT head FROM history").fetchone()
            if (row[0] if row else None) == old:  # otherwise another session was faster
                self._write_history(found, new, keep=extends)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _write_history(self, found: list[history.Commit], new: str | None, *, keep: bool) -> None:
        if not keep:
            for table in ("commits", "commit_files", "commit_texts"):
                self.db.execute(f"DELETE FROM {table}")
        first = self.db.execute("SELECT coalesce(max(id), 0) + 1 FROM commits").fetchone()[0]
        for commit_id, commit in enumerate(found, first):
            terms = words(commit.subject)
            self.db.execute(
                "INSERT INTO commits VALUES (?,?,?)", (commit_id, len(terms), len(commit.paths))
            )
            self.db.execute(
                "INSERT INTO commit_texts (rowid, words) VALUES (?,?)", (commit_id, " ".join(terms))
            )
            self.db.executemany(
                "INSERT INTO commit_files VALUES (?,?)", [(p, commit_id) for p in commit.paths]
            )
        self.db.execute("DELETE FROM history")
        if new:
            self.db.execute("INSERT INTO history VALUES (?)", (new,))

    def _known(self) -> dict[str, KnownFile]:
        rows = self.db.execute("SELECT path, id, size, mtime_ns, indexed_ns, digest FROM files")
        return {row[0]: KnownFile(*row[1:]) for row in rows}

    def _write(self, prepared: list[Prepared], gone: set[str]) -> int:
        changed = 0
        self.db.execute("BEGIN IMMEDIATE")
        try:
            known = self._known()  # another session may have written since
            for path in gone & known.keys():
                self._remove(known[path].id)
            for item in prepared:
                row = known.get(item.path)
                if row and row.digest == item.digest:
                    self.db.execute(
                        "UPDATE files SET size = ?, mtime_ns = ?, indexed_ns = ? WHERE id = ?",
                        (item.size, item.mtime_ns, item.read_ns, row.id),
                    )
                elif item.content:
                    if row:
                        self._remove(row.id)
                    self._insert(item, item.content)
                    changed += 1
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        return changed

    def _stat(self, path: str) -> os.stat_result | None:
        try:
            return os.stat(f"{self.root}{os.sep}{path}")
        except OSError:
            return None

    def _remembered(
        self, stats: dict[str, os.stat_result | None], path: str
    ) -> os.stat_result | None:
        if path not in stats:
            stats[path] = self._stat(path)
        return stats[path]

    def _ask_files(self) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            ["git", "-C", str(self.root), *LISTING],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    def _read_files(self, listing: subprocess.Popen[bytes]) -> list[str]:
        """Git decides what belongs to the project, also in folders that are not repositories."""
        output = listing.communicate()[0]
        plain = listing.returncode != 0
        if plain:
            if Path.home().resolve().is_relative_to(self.root):
                raise FolderError(
                    f"{self.root} is or contains your home folder, not a project. "
                    "Start in a project folder, or name one with --root."
                )
            output = subprocess.run(
                [
                    "git", f"--git-dir={self._empty_repository()}", f"--work-tree={self.root}",
                    *LISTING,
                ],
                capture_output=True,
                cwd=self.root,
                check=True,
            ).stdout
        paths = list(dict.fromkeys(p for p in output.decode("utf-8", "replace").split("\0") if p))
        if plain and (count := sum(1 for p in paths if language_of(p))) > PLAIN_FOLDER_LIMIT:
            raise FolderError(
                f"{self.root} has {count:,} source files and is not a git repository. "
                "Name the project folder with --root, or run `git init` if this is one project."
            )
        return paths

    def _empty_repository(self) -> Path:
        """Lets git apply ignore rules in a plain folder. Renamed into place when complete,
        so sessions starting together never see half of it."""
        empty = self.path.parent / "empty.git"
        if not empty.exists():
            with tempfile.TemporaryDirectory(dir=self.path.parent) as folder:
                fresh = Path(folder) / "empty.git"
                subprocess.run(["git", "init", "-q", "--bare", str(fresh)], check=True)
                try:
                    fresh.rename(empty)
                except OSError:
                    if not empty.exists():
                        raise
        return empty

    def _remove(self, file_id: int) -> None:
        for table in ("symbol_names", "symbol_texts"):
            self.db.execute(
                f"DELETE FROM {table} WHERE rowid IN (SELECT id FROM symbols WHERE file_id = ?)",
                (file_id,),
            )
        for table in FILE_TABLES:
            self.db.execute(f"DELETE FROM {table} WHERE rowid = ?", (file_id,))
        self.db.execute("DELETE FROM files WHERE id = ?", (file_id,))

    def _insert(self, item: Prepared, content: Content) -> None:
        facts = content.facts
        file_id = self.db.execute(
            "INSERT INTO files (path, language, size, mtime_ns, indexed_ns, digest, source)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                item.path, item.language, item.size, item.mtime_ns, item.read_ns, item.digest,
                content.packed_source,
            ),
        ).lastrowid
        first = self.db.execute("SELECT coalesce(max(id), 0) + 1 FROM symbols").fetchone()[0]

        def row_id(index: int | None) -> int | None:
            return first + index if index is not None else None

        self.db.executemany(
            "INSERT INTO symbols VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    first + index, file_id, row_id(s.parent), s.kind, s.name, s.qualname,
                    s.start_line, s.end_line, s.start_byte, s.end_byte, s.signature,
                    *(s.visible or (None, None)),
                )
                for index, s in enumerate(facts.symbols)
            ],
        )
        for table, texts in (
            ("symbol_names", content.name_words),
            ("symbol_texts", content.text_words),
        ):
            self.db.executemany(
                f"INSERT INTO {table} (rowid, words) VALUES (?, ?)", enumerate(texts, first)
            )
        for table, text in zip(FILE_TABLES, (content.path_words, content.file_words), strict=True):
            self.db.execute(f"INSERT INTO {table} (rowid, words) VALUES (?, ?)", (file_id, text))
        self.db.executemany(
            "INSERT INTO refs VALUES (?,?,?,?,?,?)",
            [(file_id, row_id(r.scope), r.kind, r.name, r.receiver, r.line) for r in facts.refs],
        )
        self.db.executemany(
            "INSERT INTO imports VALUES (?,?,?,?)",
            [(file_id, i.alias, i.module, i.name) for i in facts.imports],
        )
        self.db.executemany(
            "INSERT INTO bindings VALUES (?,?,?,?,?,?)",
            [
                (
                    file_id, row_id(b.scope), b.variable, " ".join(b.types),
                    *(b.visible or (None, None)),
                )
                for b in facts.bindings
            ],
        )

    # -- reading -----------------------------------------------------------

    @contextmanager
    def snapshot(self) -> Iterator[Snapshot]:
        """Every read inside sees one revision, even if another process syncs meanwhile."""
        self.db.execute("BEGIN")
        try:
            yield Snapshot(self.db)
        finally:
            self.db.execute("COMMIT")

    def close(self) -> None:
        self.db.close()


class Snapshot:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self._sizes: dict[str, int] = {}
        # Nothing changes within a snapshot, and resolving asks the same things repeatedly.
        self.symbols_named = cache(self.symbols_named)
        self.symbols_in = cache(self.symbols_in)
        self.imports = cache(self.imports)
        self.bindings = cache(self.bindings)
        self.bases = cache(self.bases)
        self._file_source = cache(self._file_source)
        self.aliases_of = cache(self.aliases_of)

    @cached_property
    def files(self) -> dict[str, File]:
        rows = self.db.execute("SELECT id, path, language FROM files ORDER BY path")
        return {path: File(id_, path, Language(language)) for id_, path, language in rows}

    def _symbols(self, condition: str, *values: object) -> list[Symbol]:
        rows = self.db.execute(
            f"SELECT {SYMBOL_COLUMNS} FROM symbols s JOIN files f ON f.id = s.file_id"
            f" WHERE {condition} ORDER BY f.path, s.start_byte",
            values,
        )
        return [
            Symbol(
                id=r[0], parent_id=r[1], kind=SymbolKind(r[2]), name=r[3], qualname=r[4],
                start_line=r[5], end_line=r[6], start_byte=r[7], end_byte=r[8], signature=r[9],
                file=File(r[10], r[11], Language(r[12])), visible_from=r[13],
            )
            for r in rows
        ]

    def symbol(self, symbol_id: int) -> Symbol:
        return self._symbols("s.id = ?", symbol_id)[0]

    def homes(self) -> dict[int, tuple[int, int]]:
        """Symbol id -> (position in the project, file id).

        Ids depend on the order in which files were indexed. Positions do not, so ties
        broken by position give the same answer on every machine.
        """
        rows = self.db.execute(
            "SELECT s.id, s.file_id FROM symbols s JOIN files f ON f.id = s.file_id"
            " ORDER BY f.path, s.start_byte, s.end_byte DESC"
        )
        return {symbol_id: (place, file_id) for place, (symbol_id, file_id) in enumerate(rows)}

    def lookup(self, written: str) -> list[Symbol]:
        """Symbols that `path::Class.name`, `Class.name` or `name` can mean."""
        path, _, qualname = written.rpartition("::")
        found = [
            symbol
            for symbol in self.symbols_named(qualname.rpartition(".")[2])
            if symbol.qualname == qualname or symbol.qualname.endswith(f".{qualname}")
        ] or self._symbols(  # a label can have dots in its own name: `shapes.Square.area`
            "s.name = ? OR substr(s.name, -length(?) - 1) = '.' || ?", qualname, qualname, qualname
        )
        return [symbol for symbol in found if not path or symbol.file.path == path]

    def symbols_named(self, name: str) -> list[Symbol]:
        return self._symbols("s.name = ?", name)

    def symbols_in(
        self, file: File, name: str, parent: int | None, line: int | None = None
    ) -> list[Symbol]:
        """Those visible from `line`, innermost last. Without a line: from anywhere."""
        return self._symbols(
            "s.file_id = ? AND s.name = ? AND s.parent_id IS ?"
            " AND (s.visible_from IS NULL OR ? BETWEEN s.visible_from AND s.visible_to)",
            file.id, name, parent, line,
        )

    @cached_property
    def packages(self) -> list[Package]:
        rows = self.db.execute("SELECT path, name, dependencies, main FROM packages ORDER BY path")
        return [
            Package(path, name, frozenset(dependencies.split()), main)
            for path, name, dependencies, main in rows
        ]

    def top_level(self, file: File) -> list[Symbol]:
        return self._symbols("s.file_id = ? AND s.parent_id IS NULL", file.id)

    def members(self, symbol: Symbol) -> list[Symbol]:
        return self._symbols("s.parent_id = ?", symbol.id)

    def source(self, symbol: Symbol) -> str:
        source = self._file_source(symbol.file.id)
        return source[symbol.start_byte : symbol.end_byte].decode("utf-8", "replace")

    def line(self, file: File, number: int) -> str:
        lines = self._file_source(file.id).split(b"\n", number)
        return lines[number - 1].decode("utf-8", "replace").strip() if number <= len(lines) else ""

    def _file_source(self, file_id: int) -> bytes:
        row = self.db.execute("SELECT source FROM files WHERE id = ?", (file_id,)).fetchone()
        return zlib.decompress(row[0])

    def _refs(self, condition: str, *values: object) -> list[Ref]:
        rows = self.db.execute(
            "SELECT f.id, f.path, f.language, r.symbol_id, r.kind, r.name, r.receiver, r.line"
            f" FROM refs r JOIN files f ON f.id = r.file_id WHERE {condition}"
            " ORDER BY f.path, r.line",
            values,
        )
        return [
            Ref(File(r[0], r[1], Language(r[2])), r[3], RefKind(r[4]), r[5], r[6], r[7])
            for r in rows
        ]

    def refs_named(self, name: str) -> list[Ref]:
        return self._refs("r.name = ?", name)

    def texts(self, words: str) -> list[Ref]:
        """Strings that contain `words`."""
        return self._refs("r.kind = ? AND instr(lower(r.name), lower(?))", RefKind.TEXT, words)

    def refs_within(self, symbol: Symbol) -> list[Ref]:
        return self._refs(
            "r.symbol_id IN (WITH RECURSIVE inner(id) AS (SELECT ? UNION ALL"
            " SELECT s.id FROM symbols s JOIN inner ON s.parent_id = inner.id)"
            " SELECT id FROM inner)",
            symbol.id,
        )

    def bases(self, symbol: Symbol) -> list[Ref]:
        return self._refs("r.symbol_id = ? AND r.kind = ?", symbol.id, RefKind.INHERIT)

    def imports(self, file: File, alias: str) -> list[ImportFact]:
        rows = self.db.execute(
            "SELECT alias, module, name FROM imports WHERE file_id = ? AND alias = ?",
            (file.id, alias),
        )
        return [ImportFact(*row) for row in rows]

    def aliases_of(self, name: str) -> set[str]:
        rows = self.db.execute("SELECT DISTINCT alias FROM imports WHERE name = ?", (name,))
        return {row[0].rpartition("::")[2] for row in rows}

    def imports_from(self, module: str) -> list[tuple[File, ImportFact]]:
        rows = self.db.execute(
            "SELECT f.path, i.alias, i.module, i.name FROM imports i"
            " JOIN files f ON f.id = i.file_id WHERE i.module = ? ORDER BY f.path, i.alias",
            (module,),
        )
        return [(self.files[path], ImportFact(*fact)) for path, *fact in rows]

    def bindings(self, file: File, variable: str) -> list[BindingFact]:
        rows = self.db.execute(
            "SELECT symbol_id, variable, types, visible_from, visible_to FROM bindings"
            " WHERE file_id = ? AND variable = ?",
            (file.id, variable),
        )
        return [
            BindingFact(
                scope, name, tuple(types.split()), None if first is None else (first, last)
            )
            for scope, name, types, first, last in rows
        ]

    def scores(self, table: str, term: str) -> dict[int, float]:
        """BM25 of one term for every row that contains it.

        A term found in more than half of the rows tells nothing apart. BM25 gives it no
        weight, so neither stop words nor project jargon need a list.
        """
        rows = self.db.execute(
            f"SELECT rowid, -rank FROM {table} WHERE {table} MATCH ?", (f'"{term}"',)
        ).fetchall()
        return dict(rows) if len(rows) * 2 <= self._size(table) else {}

    @cached_property
    def _subject_lengths(self) -> dict[int, int]:
        """File id -> words in the subjects of all commits that touched it."""
        rows = self.db.execute(
            "SELECT f.id, sum(c.words) FROM files f JOIN commit_files t ON t.path = f.path"
            " JOIN commits c ON c.id = t.commit_id GROUP BY f.id"
        )
        return dict(rows.fetchall())

    def history_scores(self, term: str) -> dict[int, float]:
        """BM25 of one term, where a file's text is the subjects of its commits."""
        lengths = self._subject_lengths
        counts = dict(
            self.db.execute(
                "SELECT f.id, count(*) FROM commit_texts x JOIN commit_files t"
                " ON t.commit_id = x.rowid JOIN files f ON f.path = t.path"
                " WHERE x.commit_texts MATCH ? GROUP BY f.id",
                (f'"{term}"',),
            ).fetchall()
        )
        if not counts or len(counts) * 2 > self._size("file_texts"):
            return {}
        rarity = math.log((len(lengths) - len(counts) + 0.5) / (len(counts) + 0.5) + 1)
        average = sum(lengths.values()) / len(lengths)
        return {
            file_id: rarity
            * count
            * (BM25_K1 + 1)
            / (count + BM25_K1 * (1 - BM25_B + BM25_B * lengths[file_id] / average))
            for file_id, count in counts.items()
        }

    def changed_with(self, file_id: int) -> dict[int, float]:
        """Share of this file's commits that also changed the other file.

        A commit that touches many files says little about each pair, so it is split.
        """
        rows = self.db.execute(
            "SELECT other.id, sum(1.0 / (c.files - 1)) / (SELECT count(*) FROM commit_files"
            " WHERE path = f.path) FROM files f JOIN commit_files a ON a.path = f.path"
            " JOIN commits c ON c.id = a.commit_id AND c.files > 1"
            " JOIN commit_files b ON b.commit_id = a.commit_id AND b.path <> a.path"
            " JOIN files other ON other.path = b.path WHERE f.id = ? GROUP BY other.id",
            (file_id,),
        )
        return dict(rows.fetchall())

    def _size(self, table: str) -> int:
        if table not in self._sizes:
            owner = "files" if table in FILE_TABLES else "symbols"
            self._sizes[table] = self.db.execute(f"SELECT count(*) FROM {owner}").fetchone()[0]
        return self._sizes[table]

    def files_with_tests(self) -> set[int]:
        """Files that define a `test...` function or method, or call `test(...)` or `it(...)`.

        Not those of Rust, which marks tests one by one, often next to the code: `test_symbols`.
        In assembly, `test` is an instruction. Tests of C++ hide in macros, so there the path tells.
        Those of Java have annotations such as `@Test`, or stand in a folder for tests.
        """
        rows = self.db.execute(
            "SELECT file_id FROM symbols WHERE name GLOB 'test*' AND kind IN (?, ?)"
            " UNION SELECT file_id FROM refs WHERE name IN ('test', 'it') AND kind = ?"
            " EXCEPT SELECT id FROM files WHERE language IN (?, ?, ?, ?, ?, ?)"
            " UNION SELECT id FROM files WHERE language = ? AND path LIKE '%test%'"
            " UNION SELECT r.file_id FROM refs r JOIN files f ON f.id = r.file_id"
            " WHERE r.name GLOB '*Test' AND r.kind = ? AND f.language = ?"
            " AND EXISTS (SELECT 1 FROM imports i WHERE i.file_id = f.id AND i.alias = r.name"
            " AND i.module LIKE '%junit%' OR i.file_id = f.id AND i.module LIKE '%.testng%')"
            " UNION SELECT id FROM files WHERE language = ? AND '/' || path LIKE '%/test/%'"
            " UNION SELECT id FROM files WHERE language = ? AND path GLOB '*_test.go'",
            (
                SymbolKind.FUNCTION, SymbolKind.METHOD, RefKind.CALL,
                Language.RUST, Language.ASSEMBLY, Language.INTEL_ASSEMBLY,
                Language.CPP, Language.SMALI, Language.GO, Language.CPP,
                RefKind.REFERENCE, Language.JAVA, Language.JAVA, Language.GO,
            ),
        )
        return {file_id for (file_id,) in rows}

    def test_symbols(self) -> set[int]:
        """Rust symbols behind `#[test]` or `#[cfg(test)]`, with everything inside them."""
        rows = self.db.execute(
            "WITH RECURSIVE inner(id) AS (SELECT s.id FROM symbols s JOIN files f"
            " ON f.id = s.file_id WHERE f.language = ? AND substr(s.signature, 1, instr(s.signature, ']')) GLOB '#[[]*test*'"
            " UNION SELECT s.id FROM symbols s JOIN inner ON s.parent_id = inner.id)"
            " SELECT id FROM inner",
            (Language.RUST,),
        )
        return {symbol_id for (symbol_id,) in rows}

    def files_without_symbols(self) -> list[File]:
        rows = self.db.execute(
            "SELECT path FROM files f WHERE NOT EXISTS"
            " (SELECT 1 FROM symbols s WHERE s.file_id = f.id) ORDER BY path"
        )
        return [self.files[path] for (path,) in rows]

    def file_size(self, file: File) -> int:
        return self.db.execute("SELECT size FROM files WHERE id = ?", (file.id,)).fetchone()[0]

    def counts(self) -> dict[str, int]:
        return {
            table: self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("files", "symbols", "refs", "imports", "bindings")
        }
