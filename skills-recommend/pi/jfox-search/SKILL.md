---
name: jfox-search
description: |
  Search and retrieve notes from a Zettelkasten knowledge base.
  Use when user wants to search notes, find information, look up knowledge,
  query the knowledge graph, find related notes, discover backlinks, or get link suggestions.
  Triggers on: "搜索", "查找", "找一下", "查一下", "搜一下", "帮我找",
  "有没有关于", "跨库搜索", "全库搜索", "搜索挂载库", "search notes", "look up", "find",
  "find related notes", "search knowledge base", "notes about", "query knowledge graph",
  "backlinks", "suggest links", "cross-kb search", "all-kb".
---

# JFox Knowledge Base Search

Search and retrieve notes from the Zettelkasten knowledge base.

## Prerequisites

Knowledge base must be initialized (`jfox init`). If `jfox index verify` reports missing entries or orphans, run `jfox index repair` first (it fixes only those). Verify compares IDs, not content, and cannot tell why results are stale: if notes were changed outside the CLI with their IDs unchanged, re-save them with `jfox edit <id> --content-file <note path>`, or run `jfox index rebuild` to re-embed everything; if only keyword results are stale, run `jfox index rebuild-bm25`. `jfox index rebuild` is also for switching the embedding model, a `vector_dimension_warning` from repair (confirm the embedding model is consistent first), or ChromaDB `Error finding id`.

## Search Strategy Selection

Match search approach to user intent:

| User Intent | Strategy | Command |
|-------------|----------|---------|
| Exact keyword | Keyword (BM25) | `jfox search "<keyword>" --mode keyword --json` |
| Concept or idea (fuzzy) | Hybrid (BM25 + semantic) | `jfox search "<concept>" --mode hybrid --json` |
| Pure semantic similarity | Semantic | `jfox search "<idea>" --mode semantic --json` |
| Explore related topics | Graph traversal | `jfox query "<topic>" --depth 2 --json` |
| What links to note X | Backlinks | `jfox refs --search "<title>" --json` |
| What should I link to | Link suggestions | `jfox suggest-links "<content>" --json` |
| Filter by note type (e.g. permanent knowledge) | Type-filtered hybrid | `jfox search "<query>" --type permanent --mode hybrid --json` |
| Filter by permanent archetype (9 subtypes) | Subtype-filtered hybrid | `jfox search "<query>" --subtype gotcha --mode hybrid --json` |
| Audit unverified assumptions | Status filter (`hypothesis`) | `jfox search "<query>" --status hypothesis --json` |
| Archeology including obsolete notes | Include deprecated | `jfox search "<query>" --include-deprecated --json` |

**Default strategy**: `--mode hybrid` (best balance of precision and recall).

## Workflow

### Single Search

```bash
# Lookup permanent knowledge/reference (recommended default to avoid session noise)
jfox search "<query>" --type permanent --mode hybrid --top 10 --json

# Search across all note types (fleeting / literature / permanent / session)
jfox search "<query>" --mode hybrid --top 10 --json
```

> **Tip**: When searching for reusable knowledge or reference notes, add `--type permanent` to prevent high-volume `session` logs from diluting top results. Deprecated permanent notes (`status: deprecated`) are excluded by default — pass `--include-deprecated` (or `--status deprecated`) when digging into historical decisions. When a hit carries `status: "hypothesis"` (highlighted as `[hypothesis]` in table output), explicitly flag it as an unverified hypothesis and never cite it as established fact.

Parse JSON output and present as:

```
找到 N 条相关笔记：

1. [标题] (score: 0.85)
   类型: permanent | 标签: tag1, tag2
   摘要: 前100字...

2. [标题] (score: 0.72)
   ...
```

提示：使用 `jfox show <note_id>` 查看笔记完整内容。

### Graph-Aware Search

For exploring connections around a topic:

```bash
jfox query "<topic>" --top 10 --depth 2 --json
```

Returns both search results AND their graph neighbors for broader knowledge landscape view.

### Backlink Discovery

Find what references a specific note:

```bash
jfox refs --search "<title>" --json
```

### Link Recommendations

Find notes that should be linked from given content:

```bash
jfox suggest-links "<content>" --top 10 --threshold 0.6 --json
```

Default threshold: `0.6`. Lower to `0.3-0.5` for broader suggestions; raise to `0.7-0.8` for stricter matching.

## Full Command Reference

```bash
# Basic search
jfox search "<query>" --mode <hybrid|keyword|semantic> --top <N> --json

# Filter by note type, permanent archetype, or lifecycle status (#736)
jfox search "<query>" --type permanent --json
jfox search "<query>" --subtype <gotcha|playbook|mechanism|profile|adr|rule|eval|study|snapshot> --json
jfox search "<query>" --status <active|hypothesis|deprecated> --json
jfox search "<query>" --include-deprecated --json

# Graph query with traversal
jfox query "<query>" --top <N> --depth <D> --json

# Link suggestions
jfox suggest-links "<content>" --top <N> --threshold <T> --json

# Backlinks / references
jfox refs --search "<title>" --json
jfox refs --note "<note-id>" --json
```

## Multi-KB & Read-Only Mount Search

All search commands support `--kb <name>` to target a specific KB. `jfox search` additionally supports cross-KB search (RRF fused across local and mounted read-only KBs, with top-level `kbs` and per-result `kb` in JSON output; mounted hits include `"readonly": true` in JSON and `[<kb>:ro]` in table output):

```bash
jfox search "<query>" --kb work --json
jfox search "<query>" --kb default,private --json
jfox search "<query>" --all-kb --json
```

- **Default cross-KB scope**: To make plain `jfox search` query every `searchable: true` KB (local + mounted) without passing `--all-kb` each time, set `"search": {"default_scope": "all"}` in `~/.zk_config.json`.
- **Viewing cross-KB / mounted hits**: Always pass `--kb <hit.kb>` when reading a hit from a non-default or mounted KB (`jfox show <note_id> --kb <hit.kb>`), because different KBs can share identical note IDs.
- **Read-only boundary**: Hits with `"readonly": true` belong to mounted read-only KBs — never attempt `edit`, `delete`, `archive` (CLI rejects with `code: "kb_readonly"`), or `moc` writes (CLI rejects with `error` containing `"mounted read-only"`, without a `code` field), and never insert cross-KB `[[...]]` links from local notes into a mounted KB.
- **Refreshing stale mounted hits**: Mounted KBs do not accept `jfox index repair`; refresh or backfill their local index with `jfox mount sync <name>` (or `jfox mount sync --all`).

## Error Handling

- **"Index not found"**: Run `jfox index repair` to backfill the missing vector index entries; for BM25-only drift run `jfox index rebuild-bm25`; see Prerequisites for the remaining `rebuild` cases
- **Empty results**: Try broader query, switch to `hybrid` mode, or lower `--threshold`
- **Slow search**: First search loads embedding model (30-60s). Subsequent searches are fast. Use `jfox daemon start` to avoid repeated loading.
