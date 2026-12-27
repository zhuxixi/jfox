# JFox

[![CI](https://github.com/zhuxixi/jfox/actions/workflows/integration-test.yml/badge.svg)](https://github.com/zhuxixi/jfox/actions/workflows/integration-test.yml)
![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)

> A local-first Zettelkasten knowledge management CLI.

JFox keeps your knowledge in plain Markdown files, connects notes with `[[wiki links]]`, and makes the resulting knowledge base searchable and navigable through local indexes and graph analysis.

## Table of Contents

- [What Is JFox?](#what-is-jfox)
- [Features](#features)
- [Quick Start](#quick-start)
- [Core Workflows](#core-workflows)
- [Note Model](#note-model)
- [Common Commands](#common-commands)
- [Architecture](#architecture)
- [Agent Integrations](#agent-integrations)
- [Installation and Development](#installation-and-development)
- [Privacy](#privacy)
- [License and Acknowledgments](#license-and-acknowledgments)

## What Is JFox?

JFox applies the [Zettelkasten method](https://en.wikipedia.org/wiki/Zettelkasten) to a local knowledge base. Your notes remain ordinary Markdown files with YAML frontmatter, so you can inspect, edit, back up, and move them with standard file-system tools.

Use `[[wiki links]]` to connect ideas. JFox resolves those links, maintains backlinks, and builds local indexes that support both exact-term and meaning-based retrieval. Knowledge graph and Map of Content (MOC) features help you navigate relationships instead of treating every note as an isolated document.

JFox is designed to keep its core knowledge-management workflow local rather than turning your notes into a hosted service. Optional integrations that communicate with external services are described separately in [Privacy](#privacy).

## Features

- **Markdown-first notes** — Store knowledge as portable Markdown files instead of an opaque database.
- **Distinct note types** — Capture quick ideas, reading notes, refined knowledge, agent sessions, reviewable candidates, and structure notes.
- **Bidirectional links** — Write `[[Note Title]]` once and let JFox maintain the corresponding backlinks.
- **Hybrid search** — Combine keyword matching with semantic search to find both exact terms and related ideas.
- **Knowledge graph navigation** — Inspect references, find orphans and hubs, traverse related notes, and understand the shape of your knowledge base.
- **MOCs and structure notes** — Organize dense topic clusters into navigable Maps of Content.
- **Knowledge refinement** — Record user prompts verbatim, classify them on demand with a configurable judge, and promote candidates into permanent notes.
- **Local bookshelf assets** — Keep PDFs, extracted bundles, and book metadata together without mixing them into the note index.
- **Multiple knowledge bases** — Separate work, personal, research, or project knowledge while keeping the same CLI.
- **Operational safeguards** — Use an embedding daemon, rolling backups, archive/unarchive, and optional coding-agent session auto-summary when you need them.

## Quick Start

The shortest useful workflow is:

```text
install → initialize → create a note → create a link → search
```

### Install

The default install is lightweight and CPU-friendly:

```bash
uv tool install "jfox-cli"
# or from source: uv tool install "git+https://github.com/zhuxixi/jfox.git"
```

It includes note CRUD, BM25 keyword search, and the knowledge graph. It does **not** include semantic vector search (no torch/CUDA download; zero nvidia dependencies on CPU-only machines).

#### Semantic search component (optional)

```bash
# GPU machines
uv tool install "jfox-cli[embed]"

# CPU-only machines (UV_TORCH_BACKEND=cpu makes uv resolve the CPU torch build, no CUDA)
UV_TORCH_BACKEND=cpu uv tool install "jfox-cli[embed]"

# pip users (on CPU machines run first: pip install torch --index-url https://download.pytorch.org/whl/cpu)
pip install "jfox-cli[embed]"
```

#### Upgrading from 1.x

Starting with 2.0, the default install no longer bundles the semantic search component. An in-place upgrade (pip/uv do not uninstall existing packages) usually keeps working unchanged; after rebuilding an environment, jfox prints the same install hint the first time a semantic feature is used. After installing the component, run `jfox index repair` to backfill the missing semantic index entries; missing entries alone do not need a full rebuild. Run `jfox index rebuild` instead when notes were edited while the component was missing (their old vectors stay in place), and in the other full-rebuild cases: after switching the embedding model, when repair reports `vector_dimension_warning` (confirm the embedding model is consistent first), or when ChromaDB reports `Error finding id`.

`jfox index repair` fixes only the missing-index entries and orphans reported by `index verify`, with cost proportional to the number of bad entries (repairing N entries triggers one BM25 rebuild per batch — a mixed orphan+missing run rebuilds and saves twice); prefer `repair` for everyday index inconsistency; use `rebuild` for a full re-embed after switching the embedding model, when `repair` reports `vector_dimension_warning` (confirm the embedding model is consistent first), on ChromaDB `Error finding id` corruption, or when notes were changed outside the CLI with their IDs unchanged (verify compares IDs only, so `repair` cannot refresh them; `jfox edit <id> --content-file <note path>` re-saves a single note from its file).

For local development, see [Installation and Development](#installation-and-development).

### Initialize a knowledge base

```bash
jfox init
```

### Create connected notes

```bash
jfox add "Atomic notes become useful when they are connected." \
  --title "Connected Notes" --type permanent

jfox add "See [[Connected Notes]] for the starting principle." \
  --title "A Linked Note" --type permanent
```

The `[[Connected Notes]]` reference connects the second note to the first. JFox resolves the link and updates the target's backlinks.

### Search your notes

```bash
jfox search "connected notes"
```

The default search combines keyword and semantic retrieval. Use [Common Commands](#common-commands) to find the commands for graph exploration, note organization, and advanced workflows.

## Core Workflows

### Capture and connect notes

Start with a note type that matches the maturity of the material:

- A `fleeting` note is a quick capture that may need further processing.
- A `literature` note records ideas from a book, paper, or other source.
- A `permanent` note expresses refined knowledge intended to remain useful.

Connect notes with `[[Note Title]]` references rather than copying context between files. JFox resolves each reference by note ID or title and maintains the corresponding backlink, so the connection can be followed in both directions.

**Duplicate protection.** Before saving a `permanent` note, `jfox add` runs a duplicate gate with two channels: an exact title match against non-archived notes, and a body-similarity check (cosine >= 0.95, configurable via the global `note_add.dedup_threshold`) that runs only while the embedding daemon is up. On a hit the note is not saved: JSON output reports `{"success": false, "skipped": "duplicate", ...}` and the exit code is 1. Pass `--force` to bypass the gate (backfills or intentional duplicates).

### Search and navigate knowledge

Keyword search is useful when you know the exact words you want. Semantic search uses embeddings to find notes with related meaning even when the wording differs. Hybrid search combines both paths for a broader retrieval workflow.

Use graph commands when the connection itself matters. Inspect references with `jfox refs`, view graph statistics with `jfox graph --stats`, explore a note's neighborhood with `jfox graph --note NOTE_ID --depth 2`, or combine search with graph traversal through `jfox query`.

For dense topic clusters, a structure note acts as a Map of Content: it gives a human-readable entry point into related permanent notes without replacing those notes.

### Record prompts and judge them on demand

JFox captures every user prompt from the supported agent integrations (pi extension, Antigravity plugin) verbatim and lets you classify them manually with an external judge (no background synthesis loop):

```text
user prompts (spool → daemon → user_prompts table)
    → jfox prompts judge (manual, external runner)
    → new: candidate note → human promote/reject
    → repeated: unresolved marker → explicit resolve
    → recorded / needs_review
```

The main command groups for this workflow are:

```bash
jfox prompts status                  # capture/judgment/pending counts
jfox prompts list / show ID          # browse recorded prompts
jfox prompts judge                   # classify pending prompts (manual)
jfox prompts promote ID              # promote a candidate
jfox prompts unresolved ID           # mark as an open problem
jfox candidates list                 # review candidates (three modes)
```

Judge execution is explicit: it runs only when you invoke `jfox prompts judge`. By default the judge runs a local `pi` binary with tools, sessions, extensions, and skills disabled; a remote runner requires explicit `--allow-remote` consent because full transcript context may leave the machine. The `gem-synth` background loop, anchor mining, dedup merges, and fragment classification were retired; historical `session_fragments` data remains readable via `jfox fragments list/show`, and `jfox prompts backfill --dry-run` previews importing old UserPromptSubmit events. Claude Code capture is covered here; pi-side capture is tracked in #462.

### Organize and preserve knowledge

Use `jfox archive` and `jfox unarchive` when a note should leave or return to the active workflow without being permanently deleted. Use multiple knowledge bases to keep unrelated contexts separate.

The backup system can create, verify, and restore rolling snapshots of your knowledge-base data. Use `jfox backup restore SNAPSHOT` to restore a knowledge-base state from a snapshot. The embedding daemon keeps the local model available between commands, while optional auto-summary can turn finished Claude Code / Kimi Code / pi sessions into `session` notes, and optional `jfox git-sync` automates periodic `commit & push` for opted-in Git-backed KBs as well as periodic incremental `mount sync` for read-only mounted KBs.

These operational features are opt-in or explicit actions. Review [Privacy](#privacy) before enabling auto-summary, and review [Installation and Development](#installation-and-development) for troubleshooting and model-download details.

#### Resident search engine

The daemon keeps the search engine resident in memory. When it is reachable, `jfox search`, `jfox query`, and `jfox suggest-links` run their retrieval inside the daemon instead of rebuilding the Chroma and BM25 stack in every CLI process, which cuts a single hybrid query from roughly 4.2 s of CPU to roughly 0.6 s.

- Inspect it: the `search_engine` field of `jfox daemon status --format json`
- Force the in-process path: `JFOX_SEARCH_LOCAL=1 jfox search ...`
- Adjust the request timeout: `JFOX_SEARCH_TIMEOUT=5.0` (seconds, default 10)
- Trace fallbacks: `JFOX_SEARCH_DEBUG=1` raises the fallback log from debug to warning

The resident engine serves the knowledge base the daemon was started with. If the daemon is down, serves a different KB, or answers with a protocol error, retrieval falls back silently to in-process execution — nothing breaks, you only lose the speedup.

### Manage books as local assets

The bookshelf keeps a book's original file, extracted bundle, and JFox metadata together as local assets:

```bash
jfox bookshelf add BOOK_FOLDER
jfox bookshelf list
jfox bookshelf show BOOK_SLUG
```

Bookshelf assets are intentionally separate from the note index. Adding a book to the shelf does not automatically make its pages searchable through `jfox search`.

## Note Model

Every note has a type that describes its role in the knowledge workflow.

| Value | Meaning |
|---|---|
| `fleeting` | A quick capture or temporary idea. |
| `literature` | Notes derived from reading or source material. |
| `permanent` | Refined knowledge intended to remain useful. |
| `session` | A record of an AI-agent session. |
| `candidate` | A synthesized proposal awaiting human review. |
| `structure` | A Map of Content (MOC) used to organize related notes. |

Candidate notes can also carry a knowledge-gem level:

```text
chipped → flawed → normal → flawless → perfect
```

The levels describe increasing maturity:

- `chipped` represents raw fragments and is not a note-file state.
- `flawed` is the current L3 candidate output.
- `normal`, `flawless`, and `perfect` represent progressively more mature knowledge.
- Promotion to `permanent` remains a human review decision.

### Permanent archetypes and lifecycle status

Permanent notes support two optional, orthogonal frontmatter dimensions so notes match their knowledge shape instead of sharing a single rigid outline:

- **Archetype (`subtype`)** — 9 built-in templates (`jfox template list`) covering engineering and cross-domain knowledge: `gotcha`, `playbook`, `mechanism`, `profile`, `adr`, `rule`, `eval`, `study`, and `snapshot` (paired with optional `as_of: YYYY-MM-DD`).
- **Lifecycle status (`status`)** — `active` (default, omitted from frontmatter), `hypothesis` (unverified assumption highlighted in retrieval output), and `deprecated` (excluded from default `list`/`search`, inspectable via `--include-deprecated` or `--status deprecated`, with optional `superseded_by` and `deprecated_reason` set through `jfox deprecate`).

### File format

Notes are Markdown files with YAML frontmatter followed by a generated title heading and the note body:

```markdown
---
id: '20260321011528'
title: Connected Notes
type: permanent
created: '2026-03-21T01:15:28'
updated: '2026-03-21T01:15:28'
tags:
  - knowledge-management
links:
  - '20260321011546'
backlinks:
  - '20260321011550'
---

# Connected Notes

Atomic notes become useful when they are connected.
```

Use standard Markdown editors to work with note files. JFox maintains the indexes and relationship metadata around those files.

## Common Commands

This is a curated overview, not an exhaustive command reference. Use it to find the main entry points by task:

| Task | Commands |
|---|---|
| Initialize and manage knowledge bases | `jfox init`, `jfox kb list`, `jfox kb info`, `jfox config` |
| Create and inspect notes | `jfox add`, `jfox list`, `jfox show`, `jfox edit` |
| Organize note lifecycle | `jfox archive`, `jfox unarchive`, `jfox deprecate`, `jfox delete`, `jfox redirect` |
| Search and navigate | `jfox search`, `jfox query`, `jfox refs`, `jfox graph`, `jfox moc` |
| Capture and review refinement | `jfox prompts`, `jfox candidates`, `jfox fragments` |
| Manage books and indexes | `jfox bookshelf`, `jfox index` |
| Run local services and safeguards | `jfox daemon`, `jfox backup`, `jfox auto-summary`, `jfox git-sync` |
| Maintain the installation | `jfox model`, `jfox check`, `jfox update` |

For the complete current command and option list, run:

```bash
jfox --help
jfox <command> --help
```

For the complete command and option reference, see the [CLI Reference](docs/cli-reference.md). You can also run `jfox --help` or `jfox <command> --help` for the installed CLI's runtime help. The README intentionally keeps only stable, representative examples; command existence and option details are defined by the installed CLI.

## Architecture

JFox keeps its core workflow local and separates durable storage from derived indexes and higher-level workflows:

```mermaid
graph TD
    U[Users and agent integrations]
    C[CLI and workflow orchestration]
    S[Markdown notes and bookshelf assets]
    I[Local indexes and embedding services]
    W[Search, graph, MOC, refinement, and preservation workflows]

    U --> C
    C --> S
    S --> I
    I --> W
    S --> W
```

- **Durable storage** contains Markdown notes, YAML frontmatter, and bookshelf assets.
- **Derived services** maintain keyword indexes, vector indexes, and optional embedding-daemon state.
- **Knowledge workflows** build on those layers for search, graph navigation, MOCs, candidate refinement, backups, and integrations.

The architecture description is intentionally conceptual. The complete implementation module map belongs in developer documentation rather than in this user-facing README.

## Agent Integrations

JFox can be used directly from the CLI or through agent-specific integrations:

- **pi coding agent & Antigravity (Skills)** — Recommended Agent Skills are maintained under [`skills-recommend/pi/`](skills-recommend/pi/) (shared by both Pi and Antigravity) for knowledge-base management, search, ingest, organization, MOCs, prompt judgment, promotion, bookshelf operations, CI, and CLI releases.
- **pi coding agent (Rules & Prompt Capture)** — [`packages/pi-plugin/`](packages/pi-plugin/) provides `jfox-rules.ts` (auto-exposed via root `package.json` to inject prefix-cache-safe static global rules from the single canonical file) and `jfox-prompt-capture.ts` (opt-in interactive prompt capture into JFox's spool and daemon API).
- **Antigravity (Rules & Prompt Capture)** — The native plugin in [`packages/antigravity-plugin/`](packages/antigravity-plugin/) bundles the canonical static rules (`rules/AGENTS.md`) and hooks `PreInvocation` to capture user prompts with offline spool fallback.

The integration packages are adapters around the JFox CLI. Their installation and supported capabilities can evolve independently from the core command-line application.

## Installation and Development

### Requirements

- Python 3.10 or later.
- `uv` is recommended for installation and development.
- The embedding model is downloaded on first use when it is not already cached.

### Install for development

```bash
git clone https://github.com/zhuxixi/jfox.git
cd jfox
uv sync --extra dev --extra embed
```

Verify the installation:

```bash
uv run jfox --help
uv run jfox --version
```

For upgrade, uninstall, Windows PATH setup, and Hugging Face mirrors, see [docs/installation.md](docs/installation.md). For model-download and other runtime issues, see [docs/troubleshooting.md](docs/troubleshooting.md). For pip-based development installation, see the [legacy pip instructions](docs/installation.md#legacy-pip).

### Run checks

The fast test suite skips embedding and slow tests:

```bash
uv run pytest tests/ -m "not embedding and not slow"
```

The repository also uses the following checks for code and documentation changes:

```bash
uv run ruff check jfox/ tests/
uv run black --check jfox/ tests/
npx --yes markdownlint-cli2 "**/*.md" "#node_modules" "#.venv"
```

The CLI reference at [docs/cli-reference.md](docs/cli-reference.md) is generated
from the live Typer command tree and `docs/cli-descriptions.yaml`. After
changing CLI commands or command descriptions, regenerate it and commit the
result:

```bash
uv run python scripts/generate_docs.py
```

CI fails when the committed reference is stale.

### Retrieval quality evaluation

Run deterministic retrieval benchmarks (`NDCG@10`, `Recall@5`, `Recall@10`, `MRR`, `unique_notes@10`, `unjudged_rate@10`, and `no_answer` distance stats) against the frozen benchmark corpus or your own frozen KB snapshot:

```bash
uv run python scripts/eval_retrieval.py --golden tests/data/golden_set.yaml
```

See [docs/retrieval-eval.md](docs/retrieval-eval.md) for baseline comparison (`--baseline`), private KB snapshot freezing (`freeze`), candidate pooling (`pool`), and incremental re-annotation workflows.

## Privacy

JFox is local-first, but not every optional integration is offline:

- Notes, indexes, and core note, search, and graph operations run locally by default.
- The embedding model may need to be downloaded the first time it is used. After that, it can be reused from the local cache.
- The optional auto-summary feature invokes `claude -p` to summarize finished coding-agent sessions (Claude Code, Kimi Code, pi).
- Auto-summary sends the selected session text to Anthropic through the Claude Code CLI. Enable it only when that data flow is acceptable to you.

You control which optional services to enable. Services that support knowledge-base selection expose their own target-knowledge-base settings.

## License and Acknowledgments

JFox is released under the MIT License.

JFox builds on:

- [Typer](https://typer.tiangolo.com/) for the CLI framework.
- [Rich](https://rich.readthedocs.io/) for terminal output.
- [sentence-transformers](https://www.sbert.net/) for text embeddings.
- [ChromaDB](https://www.trychroma.com/) for vector storage.
- [NetworkX](https://networkx.org/) for graph algorithms.
