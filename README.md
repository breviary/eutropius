<h1 align="center">eutropius</h1>

<p align="center"><strong>Who calls this? What breaks if I change it? One call. Half the tokens.</strong></p>

<p align="center">
A living graph of your code for Claude Code and any other MCP client.<br>
Callers, overrides and the reach of a change, with exact lines. 100% local. Never stale.
</p>

---

Ask an agent what a change reaches and watch it work: grep, open a file, grep the next name, throw
out the methods that merely share it, grep again. It gets there. You pay for every step.

**eutropius already knows.** It follows imports, types and inheritance, and answers in one short
list.

| 12 structure questions about Django | tokens read | cost | time | relations found |
|---|---:|---:|---:|---:|
| Claude Code | 67,458 | $0.104 | 30 s | 92% |
| Claude Code + CodeGraph | 83,818 | $0.133 | 30 s | 100% |
| **Claude Code + eutropius** | **33,822** | **$0.057** | **21 s** | **100%** |

## Start in 30 seconds

```console
uv tool install git+https://github.com/breviary/eutropius
cd your-project
claude mcp add eutropius -- eutro mcp
```

That is all. No server, no Docker, no API key, no configuration.

## What your agent sees

```text
> relations("Extractor.split_target")

src/eutropius/extract.py::Extractor.split_target L335-337: @abstractmethod def split_target(self, node: Node | None) -> tuple[str | None, str] | None
overridden in, directly and indirectly:
  src/eutropius/extract.py: PythonExtractor L509, ScriptExtractor L908
step 1: Extractor.split_target used by:
  src/eutropius/extract.py: Extractor.add_ref L249
  other uses of the name `split_target`, checked, that mean another one: 2
```

Follow it further with `steps`, turn it around with `direction: uses`, or add `tests`:

```text
> relations("Snapshot.lookup", steps=2)

src/eutropius/store.py::Snapshot.lookup L537-545: def lookup(self, written: str) -> list[Symbol]
step 1: Snapshot.lookup used by:
  src/eutropius/{explore.py: Explorer._lookup L222 | relations.py: Relations.answer L37}
step 2: Explorer._lookup used by:
  src/eutropius/explore.py: Explorer._named L213
step 2: Relations.answer used by:
  src/eutropius/{cli.py: main L60 | server.py: serve.relations L71}
```

## Why eutropius

- **Never stale.** Edit a file, ask a second later, get the new callers. No watcher to wait for, no
  commit needed.
- **Never bluffs.** Relations followed through scopes, imports, inheritance and types are stated as
  facts. Where the type is unknown it says `maybe` and shows the line of code. All other uses of
  the name are counted, so there is rarely a reason to search again.
- **Never pads.** Relations only, no source. Your agent opens the lines it needs.
- **Never in the way.** In 20 ordinary Django bug fixes the agent never needed it, never called it,
  and solved as many as without it.
- **Uses the machine you paid for.** Parsing spreads over every core when that wins. Several agents
  can share one index.
- **Stays home.** One process, one SQLite file. Your code never leaves your computer.

## Check the edit

Give eutropius your test command, and your agent gets a second tool, `check`:

```console
claude mcp add eutropius -- eutro mcp --check pytest -q
```

It takes the uncommitted edits, finds the tests that depend on them, runs those, and returns
`passed` or the failures. `--check` comes last, because everything after it is your command. The
paths of the test files are added at the end. The agent cannot change the command.

In 54 Django commits, the 5 test files it picked included one that the commit itself changed in
**72%** of cases, out of about 850 test files. It is a fast first check, not a replacement for your
full test run.

## Numbers

**Whole sessions.** Claude Code with Sonnet, one session per question, on Django (3,000 files). The
questions: which classes override a method, who uses a function, and what reaches it within two
calls. Targets were drawn at random. The answers were graded against the running classes of Django
and [jedi](https://github.com/davidhalter/jedi), not against eutropius. The table above shows 12
questions that did not guide its design. An earlier version, on these and 12 more, read **53% fewer**
tokens than Claude Code alone (95% interval: 35% to 64%). On 24 questions this version and that one
read the same.
The 92% comes from a single question, which Claude Code alone read differently.

**Relations.**

| | checked against | |
|---|---|---:|
| [Django](https://github.com/django/django) | 13,203 calls recorded while 2,433 of its tests ran | 99.5% listed: 62% as fact, 37% as `maybe` |
| [click](https://github.com/pallets/click), [httpx](https://github.com/encode/httpx) | jedi, 1,000 sampled calls | 462 of 465 stated facts agree |
| [hono](https://github.com/honojs/hono) | TypeScript compiler, 14,857 uses | 97% listed: 68% as fact, 29% as `maybe` |
| [zustand](https://github.com/pmndrs/zustand) | TypeScript compiler, 1,328 uses | 100% listed: 80% as fact, 20% as `maybe` |
| [bat](https://github.com/sharkdp/bat) | rust-analyzer, 4,391 uses | 100% listed, 99.7% as fact |
| [ripgrep](https://github.com/BurntSushi/ripgrep), [just](https://github.com/casey/just), [axum](https://github.com/tokio-rs/axum) | rust-analyzer, 51,771 uses | 99.8% listed: 98.7% as fact, 1.1% as `maybe` |
| [ring](https://github.com/briansmith/ring), GNU assembly | disassembly of 70 files, 1,416 uses it names | 100% listed as fact |
| ring, NASM | its 17 shipped objects, 126 functions | 100% of functions and of the 68 calls between them |

Of the facts it stated about Rust, 0.1% were wrong. bat was not used while building this: the first
run listed 99.6% as fact. The others guided the design. For assembly, a comparison leaves out what
only exists after macros are expanded.

**What it does not do.** It does not make ordinary bug fixes cheaper or better: 12 of 20 solved with
and without it, for 7% more tokens. `check` made no measurable difference either, 11 of 20 against
10 when the agent ran the tests by itself. Use eutropius for questions about structure.

## How it works

1. **Facts per file.** tree-sitter extracts symbols, references, imports and types. An edit replaces
   the facts of that file and nothing else.
2. **Relations on demand.** References are resolved while answering. There are no stored edges, so
   there are no stale ones.
3. **Certain or not, and it says which.** A name as common as `get` matches everywhere. Such matches
   are counted, not listed.

## Good to know

Early release. Python, JavaScript, TypeScript, Rust and assembly (GNU, NASM and MASM syntax), on
Windows, macOS and Linux, with Python 3.11 or newer and git.

- Return types are followed when they are declared, or when every `return` makes its type plain.
- Rust needs no build: macros are read as written, so what a macro generates is not seen.
- Assembly labels are joined with the `extern` functions of Rust that call them. A jump to an address
  in a register has no name, and none is made up.
- Reflection, dependency injection and other dynamic calls are invisible.
- `eutro mcp --explore` adds a search tool that returns source. It is off by default: in 30 Django
  fixes it cost 40% more tokens and solved 18 instead of 17.

## Develop

```console
uv run pytest
uv run python bench/edges.py PROJECT
uv run python bench/runtime.py record PROJECT TRACE COMMAND...
uv run python bench/runtime.py compare PROJECT TRACE
uv run python bench/rust_analyzer.py PROJECT INDEX
uv run python bench/localize.py CLONE
```

The index lives in the user cache folder. Set `EUTROPIUS_HOME` to move it.

---

<sub>In the fourth century, Eutropius condensed a thousand years of Roman history into one short
book, the <em>Breviarium</em>. This does it to your codebase.</sub>
