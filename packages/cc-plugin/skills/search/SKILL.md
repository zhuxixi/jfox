---
name: search
description: Use when user wants to search notes, find information, look up knowledge in their Zettelkasten (including cross-KB and mounted read-only KBs). Triggers on "搜索", "查找", "找一下", "查一下", "搜一下", "帮我找", "有没有关于", "跨库搜索", "全库搜索", "搜索挂载库", "search notes", "look up", "find", "find related notes", "search knowledge base", "notes about", "cross-kb search", "all-kb".
---

# JFox Knowledge Base Search

Search and retrieve notes from the Zettelkasten knowledge base.

## Prerequisites

Knowledge base must be initialized (`jfox init`). If `jfox index verify` reports missing entries or orphans, run `jfox index repair` first (it fixes only those). Verify compares IDs, not content, and cannot tell why results are stale: if notes were changed outside the CLI with their IDs unchanged, re-save them with `jfox edit <id> --content-file <note path>`, or run `jfox index rebuild` to re-embed everything; if only keyword results are stale, run `jfox index rebuild-bm25`. `jfox index rebuild` is also for switching the embedding model, a `vector_dimension_warning` from repair (confirm the embedding model is consistent first), or ChromaDB `Error finding id`.

## Search Strategy Selection

Choose the right search approach based on user intent:

| User Intent | Strategy | Command |
|-------------|----------|---------|
| Exact keyword or term | Keyword (BM25) | `jfox search "<keyword>" --mode keyword --format json` |
| Concept or idea (fuzzy) | Hybrid (BM25+semantic) | `jfox search "<concept>" --mode hybrid --format json` |
| Pure semantic similarity | Semantic | `jfox search "<idea>" --mode semantic --format json` |
| Explore related topics | Graph traversal | `jfox query "<topic>" --depth 2 --json` |
| What links to note X | Backlinks | `jfox refs --search "<title>" --format json` |
| What should I link to | Link suggestions | `jfox suggest-links "<content>" --format json` |
| Filter by note type (e.g. permanent knowledge) | Type-filtered hybrid | `jfox search "<query>" --type permanent --mode hybrid --format json` |

**Default strategy**: `--mode hybrid` (best balance of precision and recall).

## Workflow

### Single Search

```bash
# Lookup permanent knowledge/reference (recommended default to avoid session noise)
jfox search "<query>" --type permanent --mode hybrid --top 10 --format json

# Search across all note types (fleeting / literature / permanent / session)
jfox search "<query>" --mode hybrid --top 10 --format json
```

> **Tip**: When searching for reusable knowledge or reference notes, add `--type permanent` to prevent high-volume `session` logs from diluting top results.

Parse the JSON output and present results as:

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

This returns both search results AND their graph neighbors, giving a broader view of the knowledge landscape.

### Backlink Discovery

To find what references a specific note:

```bash
jfox refs --search "<title>" --format json
```

### Link Recommendations

To find notes that should be linked from given content:

```bash
jfox suggest-links "<content>" --top 10 --threshold 0.6 --format json
```

Default threshold is `0.6`. Lower to `0.3-0.5` for broader suggestions, raise to `0.7-0.8` for stricter matching.

## All Search Commands Reference

```bash
# Basic search
jfox search "<query>" --mode <hybrid|keyword|semantic> --top <N> --format json

# Filter by note type (fleeting|permanent)
jfox search "<query>" --type permanent --format json

# Graph query with traversal
jfox query "<query>" --top <N> --depth <D> --json

# Link suggestions
jfox suggest-links "<content>" --top <N> --threshold <T> --format json

# Backlinks/references
jfox refs --search "<title>" --format json
jfox refs --note "<note-id>" --format json
```

## Multi-KB & Read-Only Mount Search

All search commands support `--kb <name>` to target a specific knowledge base. `jfox search` additionally supports cross-KB search (RRF fused across local and mounted read-only KBs, with top-level `kbs` and per-result `kb` in JSON output; mounted hits include `"readonly": true` in JSON and `[<kb>:ro]` in table output):

```bash
jfox search "<query>" --kb work --format json
jfox search "<query>" --kb default,private --format json
jfox search "<query>" --all-kb --format json
```

- **Default cross-KB scope**: To make plain `jfox search` query every `searchable: true` KB (local + mounted) without passing `--all-kb` each time, set `"search": {"default_scope": "all"}` in `~/.zk_config.json`.
- **Viewing cross-KB / mounted hits**: Always pass `--kb <hit.kb>` when reading a hit from a non-default or mounted KB (`jfox show <note_id> --kb <hit.kb>`), because different KBs can share identical note IDs.
- **Read-only boundary**: Hits with `"readonly": true` belong to mounted read-only KBs — never attempt `edit`, `delete`, `archive` (CLI rejects with `code: "kb_readonly"`), or `moc` writes (CLI rejects with `error` containing `"mounted read-only"`, without a `code` field), and never insert cross-KB `[[...]]` links from local notes into a mounted KB.
- **Refreshing stale mounted hits**: Mounted KBs do not accept `jfox index repair`; refresh or backfill their local index with `jfox mount sync <name>` (or `jfox mount sync --all`).

## Error Handling

- **"Index not found"**: Run `jfox index repair` to backfill the missing vector index entries; for BM25-only drift run `jfox index rebuild-bm25`; see Prerequisites for the remaining `rebuild` cases.
- **Empty results**: Try broader query, switch mode to `hybrid`, or lower `--threshold`.
- **Slow search**: First search loads embedding model (30-60s). Subsequent searches are fast. 可通过 `jfox daemon start` 启动守护进程避免重复加载。
