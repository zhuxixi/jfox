# Troubleshooting

## Model Download Slow or Failed

The embedding model (`BAAI/bge-small-zh-v1.5` on CPU) is downloaded from HuggingFace on first use. If download is slow:

```bash
# Use HuggingFace mirror (China users)
export HF_ENDPOINT=https://hf-mirror.com
jfox init
```

## Windows Console Encoding

JFox has built-in Windows UTF-8 handling. If you still see garbled text:

```bash
chcp 65001
set PYTHONUTF8=1
```

## Command Not Found

See [Windows PATH](installation.md#windows-path) in the installation guide.

## Index Issues

If search results seem stale or incomplete:

```bash
# Check index status
jfox index status

# Verify integrity
jfox index verify

# Repair only the missing/orphaned entries reported by verify (preferred)
jfox index repair
```

`jfox index repair` fixes only the missing-index entries and orphans reported by `index verify`, with cost proportional to the number of bad entries (repairing N entries triggers one BM25 rebuild per batch — a mixed orphan+missing run rebuilds and saves twice); prefer `repair` for everyday index inconsistency. Use `jfox index rebuild` for a full rebuild after switching the embedding model, when `repair` reports `vector_dimension_warning`, or when ChromaDB reports `Error finding id` corruption.

## ChromaDB Lock File

If you see errors about ChromaDB lock files, ensure no other `jfox` process is running, then retry. The lock file is auto-cleaned on next startup.
