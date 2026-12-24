"""Compare every use in a Go project with the type checker of Go.

    go_types.py PROJECT

Needs Go. Uses of what is in no index, such as the fields of a struct without a name, are left out
and counted. A name that is defined once for each platform is right if all its versions are listed.
"""

from __future__ import annotations

import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

from eutropius.model import Confidence
from eutropius.resolve import Resolver
from eutropius.store import Store

Place = tuple[str, int]
Use = tuple[str, int, str]


def truth(project: Path) -> tuple[set[str], dict[Use, set[Place]]]:
    """The files that the type checker read, and where each used name is defined."""
    done = subprocess.run(
        ["go", "run", ".", str(project)],
        cwd=Path(__file__).parent / "golang", capture_output=True, encoding="utf-8", check=True,
    )
    print(done.stderr.strip())
    files: set[str] = set()
    uses: dict[Use, set[Place]] = defaultdict(set)
    for kind, path, *rest in (line.split("\t") for line in done.stdout.splitlines()):
        if kind == "F":
            files.add(path)
            continue
        line, name, target, target_line, *_ = rest
        uses[path, int(line), name] |= {(target, int(target_line))} if target else set()
    return files, uses


def main() -> None:
    project = Path(sys.argv[1]).resolve()
    files, uses = truth(project)
    count: Counter[str] = Counter()
    found: dict[Use, set[Place]] = defaultdict(set)
    is_sure: dict[Use, bool] = {}
    store = Store(project)
    store.sync()
    with store.snapshot() as snapshot:
        resolver = Resolver(snapshot)
        names = {name for _, _, name in uses}
        known = {(s.file.path, s.start_line) for name in names for s in snapshot.symbols_named(name)}
        for ref in (ref for name in names for ref in snapshot.refs_named(name)):
            if ref.file.path in files:
                use = (ref.file.path, ref.line, ref.name)
                resolution = resolver.resolve(ref)
                found[use] |= {(s.file.path, s.start_line) for s in resolution.targets}
                sure = resolution.confidence is Confidence.RESOLVED
                is_sure[use] = is_sure.get(use, True) and sure
    store.close()
    for use, targets in uses.items():
        wanted = targets & known
        where = "project" if targets else "outside"
        if targets and not wanted:
            count["not indexed"] += 1
            continue
        got = found.get(use, set())
        if not is_sure.get(use, True):
            verdict = "maybe" if wanted <= got else "missed"
        elif wanted <= got and (wanted or not got):
            verdict = "fact"
        else:
            verdict = "wrong" if got else "missed"
        count[f"{where}: {verdict}"] += 1
        if verdict in {"wrong", "missed"}:
            print(verdict, use, "is", sorted(wanted), "not", sorted(got)[:5])
    for name, number in sorted(count.items()):
        print(f"{number:8} {name}")


if __name__ == "__main__":
    main()
