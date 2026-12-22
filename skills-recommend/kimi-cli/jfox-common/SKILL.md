---
name: jfox-common
description: |
  Manage and maintain Zettelkasten knowledge bases through jfox CLI.
  Use when user wants to create a knowledge base, switch between knowledge bases, check knowledge base status, run health checks, diagnose problems, or perform any knowledge base management operations.
  Triggers on: "创建知识库", "初始化", "知识库管理", "检查知识库", "知识库健康", "知识库体检", "health check", "create knowledge base", "init", "kb management", "知识库诊断", "switch kb", "list kb", "remove kb", "挂载知识库", "只读挂载", "同步挂载", "卸载知识库", "mount kb", "jfox mount".
---

# JFox Knowledge Base Management & Health Check

Manage the full lifecycle of knowledge bases: create, switch, inspect status, and run periodic health checks with decay signal detection.

## Prerequisites

Confirm jfox is installed:

```bash
jfox --version
```

If not installed: `uv tool install jfox-cli`

## Knowledge Base Path Convention

All knowledge bases live under `~/.zettelkasten/`:

| Command | KB Name | Path |
|---------|---------|------|
| `jfox init` | default | `~/.zettelkasten/default/` |
| `jfox init --name work` | work | `~/.zettelkasten/work/` |
| `jfox init --name research` | research | `~/.zettelkasten/research/` |

Custom paths must be under `~/.zettelkasten/` (enforced by CLI).

> **Read-only mounted KBs (`jfox mount`, #536)**: External local directories or Git repositories mounted via `jfox mount add` keep their external source path untouched (zero writes to the source) and store isolated local cache/indexes under `~/.zettelkasten/.mounts/<name>/.zk/` (remote Git URL clones live under `~/.zettelkasten/.mounts/<name>/repo/`).

## Knowledge Base Management

### List Existing Knowledge Bases

```bash
jfox kb list --format json
```

If knowledge bases exist, inform the user and ask whether to use an existing one or create a new one.

### Create Knowledge Base

**Default (first-time use):**

```bash
jfox init
```

**Named knowledge base:**

```bash
jfox init --name <name> --desc "<description>"
```

Examples:

```bash
jfox init --name work --desc "Work notes"
jfox init --name research --desc "Research notes"
jfox init --name personal --desc "Personal knowledge base"
```

**Custom path (must be under ~/.zettelkasten/):**

```bash
jfox init --name <name> --path ~/.zettelkasten/<custom-path>
```

### Verify After Creation

```bash
jfox kb current --format json
jfox status --format json
```

Confirm the KB is registered, directory structure is created, and status shows 0 notes.

### Management Commands

```bash
jfox kb switch <name>               # Switch active KB
jfox kb info <name> --format json   # View details
jfox kb current --format json       # Current KB
jfox kb rename <old> <new>          # Rename
jfox kb remove <name>               # Unregister (keep files)
jfox kb remove <name> --force       # Delete (irreversible)
```

### Read-Only External / Git KB Mount (`jfox mount`)

Mount external directories or Git repositories (e.g., cross-machine laptop/desktop sync or shared team KBs) in strict read-only mode with zero source writes and incremental local indexing:

```bash
# Mount a local dir, local Git repo, or remote Git URL (--type auto detects git vs dir)
jfox mount add <name> <source> --json
jfox mount add laptop git@github.com:me/laptop-kb.git --branch main --owner laptop --json
jfox mount add peer /path/to/repo --include "shared/**" --exclude "hosts/desktop/**" --json

# Optional flags: --no-sync (register only), --no-default-search (searchable=false, excluded from --all-kb)
jfox mount list --json              # List mounted read-only KBs (with indexed_notes / last_commit)
jfox mount info <name> --json       # Inspect mount metadata, filter rules, and cache path

# Incremental sync (prefers git diff with zero re-embed on R100 renames; falls back to sha256 scan)
jfox mount sync <name> --json             # Managed remote clones pull by default; local Git sources never pull unless --pull
jfox mount sync <name> --pull --json      # Explicitly opt-in to git pull --ff-only on a local Git source
jfox mount sync <name> --no-pull --json   # Skip pull (even for remote clones), index disk state only
jfox mount sync <name> --full --json      # Force full local cache rebuild
jfox mount sync --all --json              # Sync all registered mounts

# Unmount (cleans ~/.zettelkasten/.mounts/<name>/ only; never deletes external local source dir)
jfox mount remove <name> --json
```

**Read-only boundary & sync rules:**

- **No writes or switching**: `add`, `edit`, `delete`, `archive`, `unarchive`, `index repair/rebuild`, `ingest-log`, `bulk-import`, and `redirect` reject mounted KBs with `code: "kb_readonly"` (exit 1); `kb switch` and `moc` write commands are also rejected (exit 1, `error` contains `"mounted read-only"`, without a `code` field).
- **Cross-KB read-only access**: View mounted notes via `jfox show <id_or_title> --kb <mount>`; never link local notes to mounted KBs with `[[...]]`.
- **Index backfill & refresh**: Do not run `jfox index repair` on mounted KBs; run `jfox mount sync <name>` (automatically retries `semantic_pending` entries once embeddings are available, or `--full` for a full rebuild).
- **Filtering & frontmatter**: `--exclude` overrides `--include`; `.git`, `.zk`, and `bookshelf` are always excluded; only `.md` files with valid jfox YAML frontmatter (`id`) are indexed (plain `README.md` files are skipped).

## Note CRUD

### JSON Output & `jq` Conventions (#502 / #560)

Every `--json` / `--format json` response is a JSON object with a top-level boolean `"success": true/false`. Never iterate the top-level object with `.[]` (it hits `success` and fails with `Cannot index boolean`). Both `jfox search --json` and `jfox suggest-links --json` expose isomorphic `.results[]` items with top-level `.id`, `.title`, `.type`, and `.score` (`suggest-links` also retains `.suggestions[]` for backward compatibility). Note that `suggest-links` mixes two score scales (`semantic` cosine vs `keyword` 0.3–0.6), so rely on `--threshold` or filter by `.match_type` rather than a blanket `select(.score >= 0.6)`:

```bash
jfox search "keyword" --type permanent --json | jq -r '.results[] | "\(.id)\t\(.title)\t\(.score)"'
jfox suggest-links "summary" --json | jq -r '.results[] | "\(.id)\t\(.title)\t\(.match_type)\t\(.score)"'
```

### Add Note

```bash
# Quick add
jfox add "Note content with [[Other Note Title]] links" --title "Note Title"

# Specify type and tags
jfox add "Content" --title "Title" --type permanent --tag design --tag backend

# From file (v0.2.1+, for long text)
jfox add --content-file notes/draft.md --title "Title" --type literature

# From stdin
cat notes.txt | jfox add --content-file - --title "Title"

# Use template
jfox add --template meeting --title "Weekly Meeting Notes"
```

**Session agent provenance (#578):**

```bash
jfox add "<content>" --type session --topic <topic> \
  --agent pi-coding-agent \
  --session-path "$PI_SESSION_FILE" \
  --agent-model "provider/model"
```

- `--agent` — coding agent that produced the session (`claude-code` / `kimi-code` / `pi-coding-agent`)
- `--session-path` — absolute path to the agent's session file (`~` is expanded; existence is not checked)
- `--agent-model` — model used by the session, as `provider/modelId`

Note types:

- `fleeting` (default) — quick capture, refine later
- `literature` — reading notes
- `permanent` — distilled knowledge

### Edit Note

```bash
jfox edit <note_id> --content "New content" --title "New Title"
jfox edit <note_id> --content-file updated.md
jfox edit <note_id> --tag new-tag1 --tag new-tag2 --type permanent
jfox edit <note_id> --kb work --content "New content"
```

Editing preserves original note ID and creation time.

### Delete & Archive Note

```bash
jfox delete <note_id>               # Confirm required
jfox delete <note_id> --force       # Skip confirmation (hard delete, irreversible)
jfox archive <note_id>              # Archive (soft delete): file kept, hidden from default list/search
jfox unarchive <note_id>            # Restore archived note
jfox list --archived --json         # List archived notes (find IDs before restore)
```

> Prefer archive (recoverable) for cleaning up source notes after refinement; use delete --force only for permanent removal.

### List & View Notes

```bash
jfox list --format json --limit 50
jfox list --type permanent --format json
jfox daily --json
jfox daily --date 2026-04-01 --json
jfox refs --search "<title>" --format json
jfox show <id_or_title>
```

All commands support `--kb <name>` to target a specific KB.

## Health Check

Collect metrics from multiple jfox commands and synthesize a health assessment. No single "health" command exists — data must be gathered and analyzed.

> If user specifies a target KB name, append `--kb <name>` to all commands below. Omit if unspecified to use the current default KB.

### 6 Metric Collection Commands

```bash
# 1. Overall status
jfox status --format json [--kb <name>]

# 2. Graph metrics
jfox graph --stats --json [--kb <name>]

# 3. Orphaned notes
jfox graph --orphans --json [--kb <name>]

# 4. Index integrity
jfox index verify [--kb <name>]

# 5. Note inventory
jfox list --format json --limit 500 [--kb <name>]

# 6. Unprocessed inbox
jfox inbox --json --limit 100 [--kb <name>]
```

### Health Metrics Table

| Metric | Source | Healthy | Warning | Danger |
|--------|--------|---------|---------|--------|
| **Orphan ratio** | `isolated_nodes / total_nodes` | < 20% | 20-40% | > 40% |
| **Avg degree** | `avg_degree` (graph stats) | > 2.0 | 1.0-2.0 | < 1.0 |
| **Inbox backlog** | fleeting note count | < 10 | 10-30 | > 30 |
| **Index integrity** | `jfox index verify` result | All pass | — | Any failure |
| **Connectivity** | `(total - isolated) / total` | > 0.8 | 0.6-0.8 | < 0.6 |
| **Type balance** | fleeting / total ratio | < 30% | 30-50% | > 50% |

### Decay Signal Detection

Analyze metrics to detect 5 decay patterns:

**1. Knowledge islands (high orphan ratio)**

- Signal: > 40% notes have no links
- Cause: Notes recorded but not connected to existing knowledge
- Fix: Use `jfox-organize` skill to find and add links

**2. Inbox backlog (too many unprocessed)**

- Signal: > 30 fleeting notes
- Cause: Capturing ideas without reflection
- Fix: Use `jfox-organize` skill to process inbox

**3. Low connectivity (avg degree too low)**

- Signal: Avg links per note < 1.0
- Cause: Not using `[[links]]` syntax when adding notes
- Fix: Use `jfox suggest-links` to find connections

**4. Index stale (out of sync)**

- Signal: `jfox index verify` reports missing entries or orphans
- Cause: Files added or deleted outside jfox CLI
- Fix: `jfox index repair` fixes only the verify-reported gaps/orphans (preferred). repair cannot help in three cases: `jfox index verify` itself errors — repair will not run, fix the reported file / directory / lock problem first; verify passes but results are stale — verify cannot tell why (it compares IDs, not content): if the content changed outside the CLI with the ID unchanged, re-save the note with `jfox edit <id> --content-file <note path>`, or run `jfox index rebuild` for many notes; BM25-only drift — inspect with `jfox index bm25-status`, rebuild with `jfox index rebuild-bm25`. `jfox index rebuild` is also for: switching the embedding model; repair reporting `vector_dimension_warning` (confirm the embedding model is consistent first); ChromaDB reporting `Error finding id`.

**5. Hub dependency (fragile structure)**

- Signal: Top 3 hubs hold > 50% of all edges
- Cause: Over-reliance on few hub notes
- Fix: Create intermediate notes to distribute connections

### Scoring System

```
Score = 100
- min(orphan_ratio * 100, 40)
- min(max(0, 2.0 - avg_degree) * 10, 20)
- min(max(0, inbox_count - 10), 20)
- (0 if verify_result["healthy"] else 20)
```

| Score | Grade | Status |
|-------|-------|--------|
| 90-100 | A | Excellent — healthy and well-connected |
| 75-89 | B | Good — minor issues |
| 60-74 | C | Fair — decay signals detected |
| 40-59 | D | Poor — significant decay |
| 0-39 | F | Critical — immediate action needed |

### Report Format

```
📊 Knowledge Base Health Report [KB: {kb_name}]

Overall Score: {grade} ({score}/100)

✅ Index Integrity: {pass/fail}
✅ Total Notes: {N} (permanent: {X}, fleeting: {Y})
⚠️ Orphaned Notes: {orphans}/{total} ({ratio}%) — {recommendation}
⚠️ Avg Degree: {degree} — {recommendation}
⚠️ Inbox: {inbox_count} unprocessed — {recommendation}

Detailed Metrics:
- Clusters: {clusters}
- Top Hubs: {hub_list}
- Connectivity: {connectivity_ratio}

Recommended Actions:
1. {highest priority action}
2. {secondary action}
3. {optional optimization}
```

Use emoji indicators: ✅ healthy, ⚠️ warning, ❌ danger.

### When to Run

- **Weekly**: Regular knowledge management health check
- **After bulk import**: Verify index and connections
- **Before organizing**: Identify priority areas
- **When stuck**: Detect specific decay patterns

## Command Reference

```bash
# KB Management
jfox init --name <name> --desc "<desc>"
jfox kb list --format json
jfox kb switch <name>
jfox kb info <name> --format json
jfox kb current --format json
jfox kb rename <old> <new>
jfox kb remove <name>
jfox kb remove <name> --force
jfox status --format json

# Read-Only Mounts
jfox mount add <name> <source> [--include ...] [--exclude ...] --format json
jfox mount list --format json
jfox mount info <name> --format json
jfox mount sync <name> [--pull|--no-pull] [--full] --format json
jfox mount sync --all --format json
jfox mount remove <name> --format json

# Note CRUD
jfox add "<content>" --title "<title>" --type <type> --tag <tags>
jfox add --content-file <path> --title "<title>"
jfox edit <id> --content "<new>" --title "<title>"
jfox edit <id> --content-file <path>
jfox delete <id> --force
jfox archive <id>                                     # Archive (soft delete, restorable via unarchive)
jfox unarchive <id>                                   # Restore archived note
jfox show <id_or_title>
jfox list --format json --limit <N>
jfox daily --json
jfox daily --date YYYY-MM-DD --json
jfox refs --search "<title>" --format json

# Import & Health
jfox ingest-log <repo-path> --limit <N> --type fleeting --kb <name>
jfox bulk-import <file.json> --type fleeting --kb <name>
jfox graph --stats --json
jfox graph --orphans --json
jfox index verify
jfox index repair                                     # Fix only verify-reported gaps/orphans (preferred)
jfox index rebuild                                    # Full rebuild (not for daily use: switching embedding models / repair reports vector_dimension_warning / ChromaDB "Error finding id" corruption / many notes changed outside the CLI)
jfox inbox --json --limit <N>

# Daemon
jfox daemon start
jfox daemon stop
jfox daemon status
```

All commands support `--kb <name>` and `--format json` (or `--json`).

## Error Handling

| Scenario | Resolution |
|----------|------------|
| "Knowledge base already exists" | Use `jfox kb switch <name>` or create with a different name |
| "Path is outside managed directory" | All KBs must be under `~/.zettelkasten/` |
| `jfox: command not found` | Install: `uv tool install jfox-cli` |
| `jfox index verify` reports missing entries or orphans | Run `jfox index repair` (fixes only the verify-reported gaps/orphans; preferred) |
| `jfox index verify` itself errors | Repair will not run: fix the reported file / directory / lock problem first, then verify → repair |
| Verify passes but results are stale | Verify cannot tell why (it compares IDs, not content): if the content changed outside the CLI with the ID unchanged, re-save the note with `jfox edit <id> --content-file <note path>`, or run `jfox index rebuild` for many notes; if only keyword results are stale, see the next row |
| BM25-only drift | Inspect with `jfox index bm25-status`, rebuild with `jfox index rebuild-bm25` |
| When `jfox index rebuild` is needed | Switching the embedding model; repair reporting `vector_dimension_warning` (confirm the embedding model is consistent first); ChromaDB reporting `Error finding id` |
| `code: "kb_readonly"` or `error` containing `"mounted read-only"` | Target KB is a read-only mount; writes, switching, and `index repair/rebuild` are blocked — inspect with `jfox show <id> --kb <mount>` and refresh indexes with `jfox mount sync <name>` (or `--full`) |
| `ingest-log` "Not a git repository" | Provide correct Git repository path |
