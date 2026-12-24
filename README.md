<h1 align="center">eutropius: code graph MCP server for Claude Code</h1>

<p align="center"><strong>Who calls this? What breaks if I change it? One call. Half the tokens.</strong></p>

<p align="center">
A living code graph and call graph for Claude Code and any other MCP client.<br>
Callers, overrides and the impact of a change, with exact lines. 100% local. Never stale.
</p>

<p align="center">
Python · JavaScript · TypeScript · Go · Rust · C · C++ · Java · assembly<br>
and without source: <code>.exe</code> · <code>.dll</code> · <code>.so</code> · <code>.wasm</code> · <code>.apk</code> · <code>.dex</code>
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

## Reverse engineering: read a program without its source

`.exe`, `.dll` and `.so` files become assembly that your agent can ask about, `.wasm` files
too, and `.apk` and `.dex` files become smali. Nothing else has to be installed:

```console
eutro binary program.exe listing
eutro --root listing relations FUN_140006350
```

It finds the functions, also when all names were removed, and lists who calls what, which functions
stand in which virtual table, what is imported, the strings a function uses, and where it calls
through a pointer whose target is unknown. Ask for the text of a string to get the functions that use
it.

Claude Code with Sonnet answered 8 questions about a stripped program of 9,200 functions, such as who
reaches a function within two calls:

| | Claude Code | with eutropius |
|---|---:|---:|
| input tokens per question | 157,612 | **19,569** |
| answered without a mistake | 8 of 8 | 8 of 8 |

Both read the same listing. The truth came from another disassembler. The questions were drawn at
random and asked once.

In an Android app nearly every relation is a fact, because its code keeps full names and types.
A `native` method is joined with its function when the `.so` file is disassembled into the same
folder. Smali written by apktool can be indexed too.

In a `.wasm` file a call through a pointer can only reach functions of the right type. Those are listed
under a name of their own, such as `ANY_i32_to_i32`.

If you prefer C++ and have [Ghidra](https://github.com/NationalSecurityAgency/ghidra), add
`--ghidra /path/to/ghidra`.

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
| C: [lua](https://github.com/lua/lua), [zlib](https://github.com/madler/zlib), [cJSON](https://github.com/DaveGamble/cJSON) | clang, 13,360 uses | 98.1% listed: 97.4% as fact, 0.7% as `maybe` |
| C++: [pugixml](https://github.com/zeux/pugixml), [jsoncpp](https://github.com/open-source-parsers/jsoncpp), [tinyxml2](https://github.com/leethomason/tinyxml2), [yaml-cpp](https://github.com/jbeder/yaml-cpp), [fmt](https://github.com/fmtlib/fmt) | clang, 22,092 uses | 95.9% listed: 93.3% as fact, 2.6% as `maybe` |
| Java: [RxJava](https://github.com/ReactiveX/RxJava), [commons-lang](https://github.com/apache/commons-lang), [jsoup](https://github.com/jhy/jsoup) | bytecode from javac, 25,640 calls | 99.9% listed: 98.9% as fact, 1.0% as `maybe` |
| Go: [caddy](https://github.com/caddyserver/caddy), [client_golang](https://github.com/prometheus/client_golang), [gin](https://github.com/gin-gonic/gin), [bbolt](https://github.com/etcd-io/bbolt), [lo](https://github.com/samber/lo), [cobra](https://github.com/spf13/cobra), [bubbletea](https://github.com/charmbracelet/bubbletea), [chi](https://github.com/go-chi/chi) | the type checker of Go, 89,553 uses | all listed but 3: 99.9% as fact, 0.1% as `maybe` |
| Three stripped `.exe` files, x86-64 | the compiler's list of 18,570 functions | all found but one |
| | another disassembler, 39,408 pairs of caller and callee | all listed as fact but one |
| [NewPipe](https://github.com/TeamNewPipe/NewPipe) as `.apk`, 11,501 classes | dexdump, 289,063 pairs of method and what it uses | all listed as fact |
| [sql.js](https://github.com/sql-js/sql.js), [esbuild](https://github.com/evanw/esbuild), [resvg](https://github.com/thx/resvg-js) and [tree-sitter](https://github.com/tree-sitter/tree-sitter) as `.wasm` | wasm-tools, 7,785 functions and 38,035 pairs of caller and callee | all listed as fact |
| One library as `.so`, x86-64, ARM64 and x86 | its symbols, 833 functions | all found |
| [ring](https://github.com/briansmith/ring), GNU assembly | disassembly of 70 files, 1,416 uses it names | 100% listed as fact |
| ring, NASM | its 17 shipped objects, 126 functions | 100% of functions and of the 68 calls between them |

Of the facts it stated about Rust, 0.1% were wrong. bat was not used while building this: the first
run listed 99.6% as fact. The others guided the design. For assembly, a comparison leaves out what
only exists after macros are expanded.

Of the facts about C and C++, 0.4% were wrong. All those projects guided the design, so expect less
on yours: the first runs on unseen ones stated 76% to 93% as fact. Macros that change the syntax are
the usual reason.

Of the facts about Java, 0.1% differed from the bytecode. The comparison leaves out constructors that
the compiler adds. The first run on unseen jsoup listed 96% as fact.

None of the facts about Go were wrong. All eight projects guided the design in the end. The comparison
leaves out the fields of structs without a name, which are not indexed. Of 837 pairs of an interface
and a type that implements it, 835 were found.

One of the `.exe` files, [ripgrep](https://github.com/BurntSushi/ripgrep), was not used while
building this, and nothing was missing in it. In a 32-bit `.exe`, which has no table of functions, 97%
were found, and 82% on the first run.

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

Early release. Python, JavaScript, TypeScript, Go, Rust, C, C++, Java, smali and assembly (GNU, NASM
and MASM syntax), on Windows, macOS and Linux, with Python 3.11 or newer and git.

- Return types are followed when they are declared, or when every `return` makes its type plain.
- Rust needs no build: macros are read as written, so what a macro generates is not seen.
- C and C++ need no build either. Operators written as signs, such as `a << b`, are not listed.
- Java needs no build and no JDK. What a library returns is unknown, unless it comes from a type of
  yours, as in `List<Item>`. A constructor is asked for as `Item.<init>`, any use as `Item`.
- Go needs no build and no Go. A type is listed with the interfaces it satisfies. A name that is defined
  once for each platform is listed with all its versions.
- Programs are read for x86, x86-64 and ARM64. Packed or encrypted ones have to be unpacked first, and
  strings are not found in 32-bit `.so` files.
- Assembly labels are joined with the `extern` functions of Rust that call them. A jump to an address
  in a register has no name, and none is made up.
- A folder without git works too, up to 20,000 source files. Your home folder is refused.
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
uv run --with libclang python bench/libclang.py PROJECT -I FOLDER -- -std=c++17
uv run python bench/go_types.py PROJECT
uv run python bench/localize.py CLONE
```

The index lives in the user cache folder. Set `EUTROPIUS_HOME` to move it.

---

<sub>In the fourth century, Eutropius condensed a thousand years of Roman history into one short
book, the <em>Breviarium</em>. This does it to your codebase.</sub>
