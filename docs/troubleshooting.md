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

If `index verify` passes but results are still stale, verify cannot see the cause (it compares IDs only): notes changed outside the CLI with their IDs unchanged need `jfox edit <id> --content-file <note path>` (one note) or `jfox index rebuild` (many notes); BM25-only drift is covered by `jfox index rebuild-bm25`.

`jfox index repair` fixes only the missing-index entries and orphans reported by `index verify`, with cost proportional to the number of bad entries (repairing N entries triggers one BM25 rebuild per batch — a mixed orphan+missing run rebuilds and saves twice); prefer `repair` for everyday index inconsistency. Use `jfox index rebuild` for a full rebuild after switching the embedding model, when `repair` reports `vector_dimension_warning` (confirm the embedding model is consistent first), on ChromaDB `Error finding id` corruption, or when notes were changed outside the CLI with their IDs unchanged.

## ChromaDB Lock File

If you see errors about ChromaDB lock files, ensure no other `jfox` process is running, then retry. The lock file is auto-cleaned on next startup.

## GPU VRAM Usage and Fragmentation (Linux CUDA)

During full `jfox index rebuild`, JFox automatically groups notes by length, shrinks batches for long notes based on available GPU memory, splits batches on CUDA OOM, and releases idle PyTorch CUDA caches afterward.

On Linux, the embedding daemon sets `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` by default (unless already configured) to reduce CUDA allocator fragmentation. If you manage the daemon via a custom `systemd` user unit, you can also pin it explicitly in `[Service]`:

```ini
Environment="PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True"
```
