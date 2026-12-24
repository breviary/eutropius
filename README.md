<h1 align="center">eutropius</h1>

<p align="center"><strong>Your coding agent reads too much. Give it the breviary.</strong></p>

<p align="center">
One call. The right code, its exact lines, and everyone who uses it.<br>
Answers <strong>9x smaller</strong> than the files they replace. 100% local. Never stale.
</p>

---

Watch an agent look for something: search, open a file, search again, open three more. Every one
of those files stays in its context, and you pay for it again on every turn.

**eutropius ends the hunt.** It turns your project into a living code graph and hands your agent
the one page it needs.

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

## src/eutropius/store.py::Snapshot.aliases_of L422-424 (method)
def aliases_of(self, name: str) -> set[str]:
        rows = self.db.execute("SELECT DISTINCT alias FROM imports WHERE name = ?", (name,))
        return {row[0] for row in rows}
used by: src/eutropius/resolve.py: Resolver.callers L69, Resolver._default_names L106
```

Source, line range and callers in a single answer. Ask by name, by path, or in plain words.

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
- **One tool.** Not forty. Tool descriptions cost context too.

## Numbers

| | Project A (TypeScript) | Project B (Python) |
|---|---:|---:|
| Median answer | 4,384 chars | 10,350 chars |
| Files the change really touched | 41,220 chars | 93,106 chars |
| **Smaller by** | **9.4x** | **9.0x** |
| Answer names a file that had to change | 94% | 99% |
| Answer already contains code from such a file | 63% | 63% |

**244 of 245** relations stated as fact in a random sample of Python calls agree with
[jedi](https://github.com/davidhalter/jedi), an independent analyser.

<sub>80 real commits per project. The question is the commit subject, asked against the code as it
was before the commit. These measure single answers, not the tokens of whole agent sessions.
Both projects are private; the scripts are in <a href="bench">bench</a>, so run them on yours.</sub>

## How it works

1. **Facts per file.** tree-sitter extracts symbols, references, imports and declared types. An
   edit replaces the facts of that file and nothing else.
2. **Relations on demand.** References are resolved while answering. There are no stored edges, so
   there are no stale ones.
3. **Coverage, not ranking.** Every word is weighed by how much it tells apart in *your* project.
   Symbols are added while they explain something the answer does not explain yet.

## Good to know

Early release. Python, JavaScript and TypeScript, on Windows, macOS and Linux, with Python 3.11
or newer and git.

- Return types are not inferred: `make().run()` is a `maybe`.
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
