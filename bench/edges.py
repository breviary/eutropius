"""Compare resolved Python calls with jedi, an independent analyser."""

from __future__ import annotations

import argparse
import random
import re
from collections import Counter
from pathlib import Path

import jedi

from eutropius.model import Confidence, Language, RefKind
from eutropius.resolve import Resolver
from eutropius.store import Store


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--sample", type=int, default=600)
    parser.add_argument("--show", type=int, default=0)
    options = parser.parse_args()
    root: Path = options.root.resolve()
    store = Store(root)
    store.sync()
    # Without this, jedi would follow imports into copies installed next to this script.
    project = jedi.Project(root, sys_path=[str(root), str(root / "src")])
    tally: Counter[str] = Counter()
    examples: list[str] = []
    with store.snapshot() as snapshot:
        resolver = Resolver(snapshot)
        refs = [
            ref
            for ref in snapshot._refs("r.kind = ?", RefKind.CALL)
            if ref.file.language is Language.PYTHON
        ]
        random.Random(0).shuffle(refs)
        for ref in refs[: options.sample]:
            script = jedi.Script(path=root / ref.file.path, project=project)
            source_line = script._code_lines[ref.line - 1]
            place = re.search(rf"\b{re.escape(ref.name)}\b", source_line)
            if place is None:
                tally["skipped: call spans lines"] += 1
                continue
            try:
                names = script.goto(ref.line, place.start() + 1, follow_imports=True)
            except Exception:  # jedi fails on some inputs; that says nothing about us
                tally["skipped: jedi error"] += 1
                continue
            truth = {
                (Path(n.module_path).resolve().relative_to(root).as_posix(), n.name)
                for n in names
                if n.module_path and Path(n.module_path).resolve().is_relative_to(root)
                and n.type in {"function", "class"}
            }
            resolution = resolver.resolve(ref)
            ours = {(t.file.path, t.name) for t in resolution.targets}
            if resolution.confidence is Confidence.GUESS and ours:
                verdict = "guess"
            else:
                verdict = "resolved" if ours else "none"
            if truth:
                outcome = "right" if ours & truth else "missed" if not ours else "wrong"
            elif names:
                outcome = "jedi says external or local"
            else:
                outcome = "jedi does not know"
            tally[f"{verdict:8} | {outcome}"] += 1
            if outcome in {"wrong", "missed"} or (verdict == "resolved" and "external" in outcome):
                examples.append(f"{ref.file.path}:{ref.line} {ref.receiver}.{ref.name} {ours} {truth}")
    for key, count in sorted(tally.items()):
        print(f"{count:5} {key}")
    print(*examples[: options.show], sep="\n")
    store.close()


if __name__ == "__main__":
    main()
