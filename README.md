<h1 align="center">eutropius</h1>

<p align="center"><strong>Your coding agent reads too much. Give it the breviary.</strong></p>

<p align="center">
One call. The right code, its exact lines, and everyone who uses it.<br>
Answers <strong>7x to 28x smaller</strong> than the files they replace. 100% local. Never stale.
</p>

---

Watch an agent look for something: search, open a file, search again, open three more.

**eutropius answers in one call.** It turns your project into a living code graph and hands your
agent the one page it asked for. After the edit, it runs the tests that the edit can break.

## Start in 30 seconds

```console
uv tool install git+https://github.com/breviary/eutropius
cd your-project
claude mcp add eutropius -- eutro mcp
```

That is all. No server, no Docker, no API key, no configuration. Works with any MCP client.

## What your agent sees

```text
> explore("Snapshot.aliases_of")

## src/eutropius/store.py::Snapshot.aliases_of L605-607 (method)
def aliases_of(self, name: str) -> set[str]:
        rows = self.db.execute("SELECT DISTINCT alias FROM imports WHERE name = ?", (name,))
        return {row[0] for row in rows}
used by: src/eutropius/resolve.py: Resolver.callers L70, Resolver._default_names L108
```

Source, line range and callers in a single answer. Ask by name, by path, or in plain words.

## Check the edit

Give eutropius your test command, and your agent gets a second tool, `check`:

```console
claude mcp add eutropius -- eutro mcp --check pytest -q
```

```text
> check()

FAILED (exit 1) in 2.4 s: tests/test_service.py tests/test_db.py
...
```

It takes the uncommitted edits, finds the tests that depend on them, runs those, and returns
`passed` or the failures. `--check` comes last, because everything after it is your command. The
paths of the test files are added at the end. The agent cannot change the command.

In 54 Django commits, the 5 test files it picked included one that the commit itself changed in
**72%** of cases, out of about 850 test files. It is a fast first check, not a
replacement for your full test run.

## Why eutropius

- **Never stale.** Edit a file, ask a second later, get the new code *and* the new callers. No
  watcher to wait for, no commit needed. Source and relations always come from one revision.
- **Never bluffs.** Relations followed through scopes, imports, inheritance and types are stated
  as facts. Anything matched by name alone is marked `maybe`. Your agent knows the difference.
- **Never pads.** There is no "top 10 results". Each answer grows only while it still explains
  more of your question, then stops.
- **Uses the machine you paid for.** Parsing spreads over every core when that wins, and stays
  out of the way when it does not. Several agents can share one index.
- **Stays home.** One process, one SQLite file. Your code never leaves your computer.
- **One tool, or two.** Not forty. Tool descriptions cost context too.

## Numbers

Real commits from public projects. The question is nothing but the commit subject, asked against
the code as it was before the commit.

| | [click](https://github.com/pallets/click) | [httpx](https://github.com/encode/httpx) | [hono](https://github.com/honojs/hono) | [zustand](https://github.com/pmndrs/zustand) |
|---|---:|---:|---:|---:|
| Median answer | 5,857 chars | 2,399 chars | 4,532 chars | 1,458 chars |
| Files the commit changed | 168,242 chars | 42,348 chars | 32,724 chars | 21,187 chars |
| **Smaller by** | **28x** | **17x** | **7x** | **14x** |
| Answer contains code from a changed file | 84% | 60% | 74% | 64% |
| Changed files that the answer names | 80% | 69% | 78% | 75% |

In random samples of 500 calls each from click and httpx, **468 of 470** relations stated as fact
agree with [jedi](https://github.com/davidhalter/jedi), an independent analyser. For the other two,
jedi finds no definition inside the project.

<sub>50 commits per project. The scripts are in <a href="bench">bench</a>, so run them on your own
code.</sub>

### Whole sessions: not cheaper yet

Small answers do not make a small session. We gave Claude Code (Sonnet) real Django fixes and
graded its edits with the tests of the original commit, one session per task:

| | without | with |
|---|---:|---:|
| `explore`: solved, of 30 | 17 | 18 |
| `explore`: input tokens per session | 58,089 | 81,450 |
| `check`: solved, of 20 | 10 | 11 |
| `check`: input tokens per session | 112,801 | 107,730 |

`explore` used **40% more** tokens, because the agent still opens a file before it edits it. The
differences in solved tasks, and the tokens of `check`, are within chance. In the `check` rows the
agent could run tests by itself in both columns.

## How it works

1. **Facts per file.** tree-sitter extracts symbols, references, imports and types. An
   edit replaces the facts of that file and nothing else.
2. **Relations on demand.** References are resolved while answering. There are no stored edges, so
   there are no stale ones.
3. **Coverage, not ranking.** Every word is weighed by how much it tells apart in *your* project.
   Symbols are added while they explain something the answer does not explain yet.
4. **History is evidence.** Commit messages describe code in words the code itself lacks, and files
   that change together belong together. Both help to find the right place.

## Good to know

Early release. Python, JavaScript and TypeScript, on Windows, macOS and Linux, with Python 3.11
or newer and git.

- Declared return types are followed, undeclared ones are not inferred. `make().run()` in one
  expression is a `maybe`.
- Reflection, dependency injection and other dynamic calls are invisible.
- Questions match words, not meaning. Include identifiers the code is likely to contain.

## Develop

```console
uv run pytest
uv run python bench/edges.py PROJECT
uv run python bench/localize.py CLONE
```

The index lives in the user cache folder. Set `EUTROPIUS_HOME` to move it.

---

<sub>In the fourth century, Eutropius condensed a thousand years of Roman history into one short
book, the <em>Breviarium</em>. This does it to your codebase.</sub>
