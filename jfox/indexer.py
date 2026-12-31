"""
File system indexer with watchdog for auto-indexing Zettelkasten notes.

Provides:
- Real-time file monitoring
- Automatic indexing on file changes
- Batch indexing for initial setup
- Index status and statistics
"""

import fnmatch
import logging
import math
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, Sequence, Tuple
from unittest.mock import NonCallableMock

from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from .config import ZKConfig
from .embedding_backend import EmbedDependencyMissingError
from .encode_scheduler import (
    sort_note_files_by_size_bucket,
    sort_notes_by_length_bucket,
)
from .index_state import (
    RuntimeModelIdentity,
    evaluate_index_compatibility,
    extract_index_fingerprint,
    load_index_state,
)
from .vector_store import (
    CONTENT_SHA256_KEY,
    DEFAULT_VECTOR_BATCH_SIZE,
    VectorStore,
    _build_note_metadata,
    _dedupe_batch_notes,
    _safe_note_text_len,
    _validate_batch_size,
)

console = Console()
logger = logging.getLogger(__name__)


def _supports_batch_write(vector_store: Any) -> bool:
    """判断向量存储对象是否支持批量写入（兼容既有仅实现 add_or_update_note 的测试替身，#691）。"""
    if isinstance(vector_store, VectorStore):
        return True
    if isinstance(vector_store, NonCallableMock):
        return False
    return callable(getattr(vector_store, "upsert_notes_batch", None)) or callable(
        getattr(vector_store, "add_notes_batch", None)
    )


def _supports_metadata_probe(vector_store: Any) -> bool:
    """判断向量存储对象是否支持增量重建所需的 metadata 与维度探测（过滤 Mock 与轻量桩，#693）。"""
    if isinstance(vector_store, VectorStore):
        return True
    if isinstance(vector_store, NonCallableMock):
        return False
    return callable(getattr(vector_store, "get_all_metadatas", None)) and callable(
        getattr(vector_store, "peek_dimension", None)
    )


@dataclass(frozen=True)
class RebuildDecision:
    """`index rebuild` 模式决策结果（纯数据，#693）。"""

    mode: Literal["incremental", "full"]
    reasons: Tuple[str, ...] = ()


@dataclass
class IncrementalRebuildPlan:
    """基于 content_sha256 计算出的增量重建计划（纯数据，#693）。

    注意：`reused_ids` 包含 `metadata_only_updates` 中的 ID（二者共同代表零 embedding 复用）；
    若后续 `update_notes_metadata_batch()` 失败，执行层会将对应笔记移入 `to_index` 并从 `reused` 扣减。
    """

    to_index: List[Any] = field(default_factory=list)
    reused_ids: List[str] = field(default_factory=list)
    metadata_only_updates: List[Any] = field(default_factory=list)
    to_remove: List[str] = field(default_factory=list)


@dataclass
class RebuildReport:
    """`Indexer.rebuild_index()` 执行结果汇总（#693）。"""

    mode: Literal["incremental", "full"] = "full"
    fallback_reasons: List[str] = field(default_factory=list)
    indexed: int = 0
    reused: int = 0
    removed: int = 0
    metadata_updated: int = 0
    failed: int = 0
    total_files: int = 0
    reset_performed: bool = False
    aborted_reason: Optional[str] = None


def decide_rebuild_mode(
    stored_state: Optional[Mapping[str, Any]],
    current_runtime: RuntimeModelIdentity,
    *,
    force: bool = False,
    collection_readable: bool = True,
    existing_count: Optional[int] = None,
    observed_dimension: Optional[int] = None,
) -> RebuildDecision:
    """按 fail-closed 原则决定本次 rebuild 走增量还是清库全量重算（纯函数，无 IO，#693）。

    仅当满足全部条件时才返回 ``mode="incremental"``：
    1. 未显式传 ``force=True``；
    2. 向量集合健康可读（``collection_readable=True``）且非空；
    3. ``evaluate_index_compatibility()`` 严格返回 ``status="consistent"``；
    4. 身份比对条件完整：``observed_dimension`` 与 ``current_runtime.dimension`` 均为正整数，
       且当存量记录了 ``adapter_fingerprint`` 时 ``current_runtime.adapter_fingerprint`` 亦非空。
    其余所有场景一律回退 ``mode="full"`` 并附带明确原因码。
    """
    stored_fp = extract_index_fingerprint(stored_state)
    if force:
        check = evaluate_index_compatibility(
            stored_fp,
            current_runtime,
            observed_dimension=observed_dimension,
            index_count=existing_count,
        )
        return RebuildDecision(mode="full", reasons=("force", *check.reasons))

    if not collection_readable:
        return RebuildDecision(mode="full", reasons=("collection_unreadable",))

    if existing_count == 0:
        return RebuildDecision(mode="full", reasons=("empty_collection",))

    check = evaluate_index_compatibility(
        stored_fp,
        current_runtime,
        observed_dimension=observed_dimension,
        index_count=existing_count,
    )
    if check.status == "mismatch":
        return RebuildDecision(mode="full", reasons=check.reasons)
    if check.status == "legacy_unknown":
        return RebuildDecision(mode="full", reasons=("legacy_unknown",))
    if check.status == "runtime_unknown":
        return RebuildDecision(mode="full", reasons=("runtime_unknown",))
    if check.status != "consistent":
        return RebuildDecision(mode="full", reasons=("empty_collection",))

    obs_dim_ok = (
        isinstance(observed_dimension, int)
        and not isinstance(observed_dimension, bool)
        and observed_dimension > 0
    )
    cur_dim_ok = (
        isinstance(current_runtime.dimension, int)
        and not isinstance(current_runtime.dimension, bool)
        and current_runtime.dimension > 0
    )
    fp_complete = stored_fp.adapter_fingerprint is None or bool(current_runtime.adapter_fingerprint)
    if not (obs_dim_ok and cur_dim_ok and fp_complete):
        return RebuildDecision(mode="full", reasons=("runtime_incomplete",))

    return RebuildDecision(mode="incremental", reasons=())


def plan_incremental_rebuild(
    disk_notes: Sequence[Any],
    existing_metadatas: Mapping[str, Mapping[str, Any]],
    *,
    allow_deletions: bool = True,
) -> IncrementalRebuildPlan:
    """比对磁盘笔记与既有向量 metadata，规划增量写入、零重算复用与孤儿清理（纯函数，#693）。"""
    deduped = _dedupe_batch_notes(disk_notes)
    to_index: List[Any] = []
    reused_ids: List[str] = []
    metadata_only_updates: List[Any] = []
    disk_ids: set[str] = set()

    for note in deduped:
        disk_ids.add(note.id)
        expected_meta = _build_note_metadata(note)
        stored_meta = existing_metadatas.get(note.id)
        if stored_meta is None:
            to_index.append(note)
            continue

        stored_sha = stored_meta.get(CONTENT_SHA256_KEY)
        if not isinstance(stored_sha, str) or stored_sha != expected_meta[CONTENT_SHA256_KEY]:
            to_index.append(note)
            continue

        reused_ids.append(note.id)
        if any(
            stored_meta.get(key) != expected_meta[key]
            for key in ("title", "type", "filepath", "tags")
        ):
            metadata_only_updates.append(note)

    to_remove = sorted(set(existing_metadatas.keys()) - disk_ids) if allow_deletions else []
    return IncrementalRebuildPlan(
        to_index=to_index,
        reused_ids=reused_ids,
        metadata_only_updates=metadata_only_updates,
        to_remove=to_remove,
    )


def _safe_load_index_state(cfg: Any) -> Optional[Dict[str, Any]]:
    """容错读取 index_state.json（兼容仅设置 notes_dir 的测试 MagicMock config，#693）。"""
    zk_dir = getattr(cfg, "zk_dir", None)
    if not isinstance(zk_dir, (str, Path)):
        return None
    return load_index_state(cfg)


def _resolve_rebuild_runtime_identity(vector_store: Any) -> RuntimeModelIdentity:
    """轻量解析当前运行期模型身份，尽量避免加载本地模型权重（#693）。

    优先复用已加载/注入后端；对未探测 daemon 的 ``EmbeddingBackend`` 执行一次轻量 ``_check_daemon()``
    （仅读 ``/health``）；若无 daemon 且配置为 ``auto``，仅按设备与内置画像推导身份而不加载权重。
    """
    from .embedding_backend import EmbeddingBackend, resolve_runtime_identity_from_backend
    from .model_adapter import compute_adapter_fingerprint, resolve_model_profile

    if isinstance(vector_store, NonCallableMock):
        return RuntimeModelIdentity(source="unknown")

    resolve_fn = getattr(vector_store, "_resolve_backend", None)
    if not callable(resolve_fn):
        return RuntimeModelIdentity(source="unknown")

    try:
        backend = resolve_fn()
    except Exception:  # noqa: BLE001
        return RuntimeModelIdentity(source="unknown")

    if backend is None or isinstance(backend, NonCallableMock):
        return RuntimeModelIdentity(source="unknown")

    if isinstance(backend, EmbeddingBackend):
        if backend.model is None and backend._use_daemon is None and backend._allow_daemon:
            try:
                backend._check_daemon()
            except Exception:  # noqa: BLE001
                pass

        rt = resolve_runtime_identity_from_backend(backend)
        if rt.is_known() or backend._use_daemon is True:
            return rt

        raw_model = backend.model_name
        if backend.model is None and (
            raw_model is None
            or (isinstance(raw_model, str) and raw_model.strip().lower() == "auto")
        ):
            try:
                device = (
                    backend._resolved_device
                    if backend._resolved_device is not None
                    else backend._resolve_device()
                )
                resolved_model = backend._resolve_model_name(device)
                prof = resolve_model_profile(
                    resolved_model,
                    explicit_profile=backend._explicit_profile,
                    allow_remote_code=backend._allow_remote_code,
                )
                if prof.source != "fallback":
                    dim = (
                        prof.truncate_dim
                        if prof.truncate_dim is not None
                        else prof.default_dimension
                    )
                    return RuntimeModelIdentity(
                        model=resolved_model,
                        adapter_fingerprint=compute_adapter_fingerprint(prof),
                        dimension=dim,
                        source="config",
                    )
                return RuntimeModelIdentity(model=resolved_model, source="config")
            except Exception:  # noqa: BLE001
                return RuntimeModelIdentity(source="unknown")
        return rt

    return resolve_runtime_identity_from_backend(backend)


@dataclass
class IndexStats:
    """Statistics for the indexer."""

    total_indexed: int = 0
    last_indexed: Optional[datetime] = None
    pending_changes: int = 0
    errors: List[str] = field(default_factory=list)


@dataclass
class RepairPlan:
    """#387/#616 增量修复计划：由 verify 差集分类得出，纯数据，不含 IO。"""

    to_index: List[str] = field(default_factory=list)  # 需重嵌的 note id（向量缺失）
    to_remove: List[str] = field(default_factory=list)  # 需删除的向量孤儿 id
    skipped_no_embedding: List[str] = field(default_factory=list)  # 无编码能力时跳过
    duplicate_ids: List[Dict[str, Any]] = field(default_factory=list)
    unreadable_files: List[str] = field(default_factory=list)
    bm25_to_add: List[str] = field(default_factory=list)  # BM25 侧缺失的 note id（#616）
    bm25_to_remove: List[str] = field(default_factory=list)  # BM25 侧孤儿 id（#616）
    checked: str = "vector_store"  # 对账覆盖范围（"vector_store" / "vector_store+bm25"）
    noop: bool = False


@dataclass
class RepairReport:
    """#387/#616 修复执行报告。success = not failed and bm25_saved；失败必带顶层 error。"""

    repaired: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    failed: List[Dict[str, Any]] = field(default_factory=list)  # {"id", "stage", "error"}
    skipped_no_embedding: List[str] = field(default_factory=list)
    duplicate_ids: List[Dict[str, Any]] = field(default_factory=list)
    unreadable_files: List[str] = field(default_factory=list)
    bm25_added: int = 0
    bm25_removed: int = 0
    bm25_saved: bool = True
    checked: str = "vector_store"
    noop: bool = True  # bare report = nothing done; execute_repair sets from plan.noop
    aborted: bool = False  # stop_event / should_pause 提前中止时置 True（不进入 CLI JSON schema）

    def to_dict(self) -> Dict[str, Any]:
        """JSON 契约：success:false 必带非空顶层 error（docs/json-schemas.md 分流规则）。"""
        success = not self.failed and self.bm25_saved
        d: Dict[str, Any] = {
            "success": success,
            "checked": self.checked,
            "noop": self.noop,
            "repaired": list(self.repaired),
            "removed": list(self.removed),
            "failed": list(self.failed),
            "skipped_no_embedding": list(self.skipped_no_embedding),
            "duplicate_ids": list(self.duplicate_ids),
            "unreadable_files": list(self.unreadable_files),
            "bm25_added": self.bm25_added,
            "bm25_removed": self.bm25_removed,
            "bm25_saved": self.bm25_saved,
        }
        if not success:
            if self.failed:
                d["error"] = f"repair finished with {len(self.failed)} failed entry(ies)"
            else:
                # 防御性分支：execute_repair 保证 BM25 失败必追加 failed，正常路径不可达
                d["error"] = "BM25 sync failed, vector fixes kept"
        return d


class NoteEventHandler(FileSystemEventHandler):
    """
    Handles file system events for note files.

    Debounces rapid file changes and batches indexing operations.
    """

    def __init__(
        self,
        vector_store: VectorStore,
        config: ZKConfig,
        debounce_seconds: float = 1.0,
        callback: Optional[Callable[[str, str], None]] = None,
    ):
        self.vector_store = vector_store
        self.config = config
        self.debounce_seconds = debounce_seconds
        self.callback = callback

        self._pending: Dict[str, float] = {}
        self._lock = threading.Lock()
        self._timer: Optional[threading.Timer] = None
        self.stats = IndexStats()

    def on_modified(self, event):
        if event.is_directory:
            return
        if not event.src_path.endswith(".md"):
            return

        with self._lock:
            self._pending[event.src_path] = time.time()
            self._schedule_process()

    on_created = on_modified  # Treat creation same as modification

    def on_deleted(self, event):
        if event.is_directory:
            return
        if not event.src_path.endswith(".md"):
            return

        # Remove from vector store
        note_id = Path(event.src_path).stem
        try:
            self.vector_store.delete_note(note_id)
            if self.callback:
                self.callback("deleted", note_id)
        except Exception as e:
            self.stats.errors.append(f"Failed to delete {note_id}: {e}")

    def _schedule_process(self):
        """Schedule processing of pending changes."""
        if self._timer:
            self._timer.cancel()

        self._timer = threading.Timer(self.debounce_seconds, self._process_pending)
        self._timer.daemon = True
        self._timer.start()

    def _process_pending(self):
        """Process all pending file changes."""
        with self._lock:
            now = time.time()
            ready = [
                path
                for path, timestamp in self._pending.items()
                if now - timestamp >= self.debounce_seconds
            ]

            for path in ready:
                del self._pending[path]

            self.stats.pending_changes = len(self._pending)

        for path in ready:
            self._index_file(path)

    def _index_file(self, file_path: str):
        """Index a single note file."""
        from .note import NoteManager

        try:
            note = NoteManager.load_note(Path(file_path))
            if not note:
                return

            # Index in vector store
            self.vector_store.add_or_update_note(note)

            self.stats.total_indexed += 1
            self.stats.last_indexed = datetime.now()

            if self.callback:
                self.callback("indexed", note.id)

        except Exception as e:
            error_msg = f"Failed to index {file_path}: {e}"
            self.stats.errors.append(error_msg)
            if self.callback:
                self.callback("error", error_msg)


class Indexer:
    """
    Manages file system monitoring and indexing for Zettelkasten notes.

    Usage:
        indexer = Indexer(config, vector_store)
        indexer.start()  # Start watching
        ...
        indexer.stop()   # Stop watching
    """

    def __init__(
        self,
        config: ZKConfig,
        vector_store: VectorStore,
        debounce_seconds: float = 1.0,
        bm25_index: Optional[Any] = None,
    ):
        self.config = config
        self.vector_store = vector_store
        self.bm25_index = bm25_index
        self.debounce_seconds = debounce_seconds

        self._observer: Optional[Observer] = None
        self._handler: Optional[NoteEventHandler] = None
        self._running = False

    def start(self, callback: Optional[Callable[[str, str], None]] = None):
        """
        Start the file system observer.

        Args:
            callback: Optional callback for events (event_type, message)
        """
        if self._running:
            return

        notes_dir = Path(self.config.notes_dir)
        if not notes_dir.exists():
            console.print(f"[yellow]Notes directory not found: {notes_dir}[/yellow]")
            return

        self._handler = NoteEventHandler(
            self.vector_store, self.config, self.debounce_seconds, callback
        )

        self._observer = Observer()
        self._observer.schedule(self._handler, str(notes_dir), recursive=True)
        self._observer.start()

        self._running = True
        console.print(f"[green]Started indexer watching: {notes_dir}[/green]")

    def stop(self):
        """Stop the file system observer."""
        if not self._running:
            return

        if self._observer:
            self._observer.stop()
            self._observer.join()

        self._running = False
        console.print("[green]Indexer stopped[/green]")

    def is_running(self) -> bool:
        """Check if the indexer is running."""
        return self._running

    def get_stats(self) -> IndexStats:
        """Get indexer statistics."""
        if self._handler:
            return self._handler.stats
        return IndexStats()

    def _write_notes_in_batches(
        self,
        notes: Sequence[Any],
        *,
        batch_size: int,
        skip_delete: bool,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        task_description: str = "Indexing",
        quiet: bool = False,
    ) -> Tuple[int, int, Optional[str]]:
        """将已加载笔记列表分批写入向量库，返回 (indexed, failed, aborted_reason)。"""
        total = len(notes)
        if total == 0:
            return 0, 0, None

        indexed = 0
        failed = 0
        aborted_reason: Optional[str] = None
        use_batch = _supports_batch_write(self.vector_store)

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
            disable=quiet,
        ) as progress:
            task = progress.add_task(f"{task_description} {total} notes...", total=total)

            if not use_batch:
                for i, note in enumerate(notes):
                    try:
                        if self.vector_store.add_or_update_note(note):
                            indexed += 1
                            if self._handler:
                                self._handler.stats.total_indexed += 1
                        else:
                            failed += 1
                            dim_warn = getattr(self.vector_store, "last_dimension_warning", None)
                            if dim_warn:
                                aborted_reason = str(dim_warn)
                                failed += total - i - 1
                                progress.update(task, advance=total - i)
                                if progress_callback:
                                    progress_callback(total, total)
                                break
                    except EmbedDependencyMissingError as e:
                        if quiet:
                            logger.error("Failed to index %s: %s", note.id, e)
                        else:
                            console.print(f"[red]Failed to index {note.id}: {e}[/red]")
                        aborted_reason = str(e)
                        failed += total - i
                        progress.update(task, advance=total - i)
                        if progress_callback:
                            progress_callback(total, total)
                        break
                    except Exception as e:
                        if quiet:
                            logger.error("Failed to index %s: %s", note.id, e)
                        else:
                            console.print(f"[red]Failed to index {note.id}: {e}[/red]")
                        failed += 1

                    progress.update(task, advance=1)
                    if progress_callback:
                        progress_callback(i + 1, total)

                return indexed, failed, aborted_reason

            upsert_batch_fn = getattr(self.vector_store, "upsert_notes_batch", None)
            add_batch_fn = getattr(self.vector_store, "add_notes_batch", None)
            processed = 0
            ordered_notes = (
                sort_notes_by_length_bucket(notes, _safe_note_text_len)
                if total > 1
                else list(notes)
            )

            for start in range(0, total, batch_size):
                chunk = list(ordered_notes[start : start + batch_size])
                aborted = False
                try:
                    if callable(upsert_batch_fn):
                        batch_res = upsert_batch_fn(
                            chunk, batch_size=batch_size, skip_delete=skip_delete
                        )
                        batch_ok = len(batch_res.succeeded_ids)
                        failed += len(batch_res.failed)
                        for fail_item in batch_res.failed:
                            if quiet:
                                logger.error(
                                    "Failed to index %s: %s", fail_item["id"], fail_item["error"]
                                )
                            else:
                                console.print(
                                    f"[red]Failed to index {fail_item['id']}: "
                                    f"{fail_item['error']}[/red]"
                                )
                        if batch_res.aborted_reason:
                            aborted = True
                            aborted_reason = batch_res.aborted_reason
                            failed += total - (start + len(chunk))
                    else:
                        batch_ok = int(
                            add_batch_fn(chunk, batch_size=batch_size, skip_delete=skip_delete)
                        )
                        if batch_ok < len(chunk):
                            failed += len(chunk) - batch_ok
                    indexed += batch_ok
                    if self._handler and batch_ok > 0:
                        self._handler.stats.total_indexed += batch_ok
                except EmbedDependencyMissingError as e:
                    if quiet:
                        logger.error("Failed to index batch: %s", e)
                    else:
                        console.print(f"[red]Failed to index batch: {e}[/red]")
                    aborted = True
                    aborted_reason = str(e)
                    failed += total - start
                except Exception as e:
                    if quiet:
                        logger.error("Failed to index batch: %s", e)
                    else:
                        console.print(f"[red]Failed to index batch: {e}[/red]")
                    failed += len(chunk)

                processed += len(chunk)
                progress.update(task, advance=len(chunk))
                if progress_callback:
                    progress_callback(processed, total)

                if aborted:
                    break

        return indexed, failed, aborted_reason

    def _execute_full_rebuild(
        self,
        notes_dir: Path,
        reasons: Sequence[str],
        *,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        batch_size: int = DEFAULT_VECTOR_BATCH_SIZE,
        quiet: bool = False,
    ) -> RebuildReport:
        """执行清库全量重建，严格保留 index_all() 全部既有不变量（#691/#693）。"""
        from .note import NoteManager

        # 彻底重建 collection（删除旧结构 + 重建，解决模型切换后维度不匹配）
        reset_ok = self.vector_store.reset_collection()
        if reset_ok is False:
            logger.error("VectorStore.reset_collection() returned False; aborting full rebuild")
            return RebuildReport(
                mode="full",
                fallback_reasons=list(reasons),
                total_files=0,
                reset_performed=False,
                aborted_reason="reset_collection failed",
            )

        note_files = _list_note_files(notes_dir)
        total = len(note_files)
        if total == 0:
            return RebuildReport(
                mode="full",
                fallback_reasons=list(reasons),
                total_files=0,
                reset_performed=True,
            )

        indexed = 0
        failed = 0
        aborted_reason: Optional[str] = None
        use_batch = _supports_batch_write(self.vector_store)

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
            disable=quiet,
        ) as progress:
            task = progress.add_task(f"Indexing {total} notes...", total=total)

            if not use_batch:
                for i, note_file in enumerate(note_files):
                    try:
                        note = NoteManager.load_note(note_file)
                        if note:
                            if self.vector_store.add_or_update_note(note):
                                indexed += 1
                                if self._handler:
                                    self._handler.stats.total_indexed += 1
                            else:
                                failed += 1

                        progress.update(task, advance=1)
                        if progress_callback:
                            progress_callback(i + 1, total)

                    except Exception as e:
                        if quiet:
                            logger.error("Failed to index %s: %s", note_file, e)
                        else:
                            console.print(f"[red]Failed to index {note_file}: {e}[/red]")
                        failed += 1
                return RebuildReport(
                    mode="full",
                    fallback_reasons=list(reasons),
                    indexed=indexed,
                    failed=failed,
                    total_files=total,
                    reset_performed=True,
                )

            upsert_batch_fn = getattr(self.vector_store, "upsert_notes_batch", None)
            add_batch_fn = getattr(self.vector_store, "add_notes_batch", None)
            processed = 0
            # 按文件大小粗分桶：短文件保持原字母序满批编码，长文件集中在末尾由 VectorStore 缩批隔离（#776）
            ordered_files = sort_note_files_by_size_bucket(note_files)

            for start in range(0, total, batch_size):
                chunk_files = ordered_files[start : start + batch_size]
                loaded_notes: List[Any] = []
                for note_file in chunk_files:
                    try:
                        note = NoteManager.load_note(note_file)
                        if note:
                            loaded_notes.append(note)
                    except Exception as e:
                        if quiet:
                            logger.error("Failed to index %s: %s", note_file, e)
                        else:
                            console.print(f"[red]Failed to index {note_file}: {e}[/red]")

                aborted = False
                if loaded_notes:
                    try:
                        if callable(upsert_batch_fn):
                            batch_res = upsert_batch_fn(
                                loaded_notes, batch_size=batch_size, skip_delete=True
                            )
                            batch_ok = len(batch_res.succeeded_ids)
                            failed += len(batch_res.failed)
                            for fail_item in batch_res.failed:
                                if quiet:
                                    logger.error(
                                        "Failed to index %s: %s",
                                        fail_item["id"],
                                        fail_item["error"],
                                    )
                                else:
                                    console.print(
                                        f"[red]Failed to index {fail_item['id']}: "
                                        f"{fail_item['error']}[/red]"
                                    )
                            if batch_res.aborted_reason:
                                aborted = True
                                aborted_reason = batch_res.aborted_reason
                        else:
                            batch_ok = int(
                                add_batch_fn(loaded_notes, batch_size=batch_size, skip_delete=True)
                            )
                            if batch_ok < len(loaded_notes):
                                failed += len(loaded_notes) - batch_ok
                        indexed += batch_ok
                        if self._handler and batch_ok > 0:
                            self._handler.stats.total_indexed += batch_ok
                    except EmbedDependencyMissingError as e:
                        if quiet:
                            logger.error("Failed to index batch: %s", e)
                        else:
                            console.print(f"[red]Failed to index batch: {e}[/red]")
                        aborted = True
                        aborted_reason = str(e)
                        failed += len(loaded_notes)
                    except Exception as e:
                        if quiet:
                            logger.error("Failed to index batch: %s", e)
                        else:
                            console.print(f"[red]Failed to index batch: {e}[/red]")
                        failed += len(loaded_notes)

                processed += len(chunk_files)
                progress.update(task, advance=len(chunk_files))
                if progress_callback:
                    progress_callback(processed, total)

                if aborted:
                    break

        return RebuildReport(
            mode="full",
            fallback_reasons=list(reasons),
            indexed=indexed,
            reused=0,
            removed=0,
            failed=failed,
            total_files=total,
            reset_performed=True,
            aborted_reason=aborted_reason,
        )

    def _execute_incremental_rebuild(
        self,
        notes_dir: Path,
        existing_metadatas: Mapping[str, Mapping[str, Any]],
        *,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        batch_size: int = DEFAULT_VECTOR_BATCH_SIZE,
        quiet: bool = False,
    ) -> RebuildReport:
        """执行基于 content_sha256 的增量重建：未变更零编码、孤儿批删、元数据漂移轻量同步（#693）。"""
        from .note import NoteManager

        note_files = _list_note_files(notes_dir)
        total_files = len(note_files)
        disk_notes: List[Any] = []
        unreadable_count = 0

        for note_file in note_files:
            try:
                note = NoteManager.load_note(note_file)
                if note is None:
                    unreadable_count += 1
                else:
                    disk_notes.append(note)
            except Exception as e:
                unreadable_count += 1
                if quiet:
                    logger.error("Failed to load %s: %s", note_file, e)
                else:
                    console.print(f"[red]Failed to load {note_file}: {e}[/red]")

        # #622 fail-closed：读不到 != 已删除，存在任意不可读文件时禁止本轮孤儿删除
        plan = plan_incremental_rebuild(
            disk_notes,
            existing_metadatas,
            allow_deletions=(unreadable_count == 0),
        )

        reused = len(plan.reused_ids)
        removed = 0
        metadata_updated = 0
        failed = 0

        if plan.to_remove:
            if self.vector_store.delete_notes_batch(plan.to_remove):
                removed = len(plan.to_remove)
            else:
                failed += len(plan.to_remove)
                logger.error(
                    "Incremental rebuild failed to delete %d orphan vector(s)",
                    len(plan.to_remove),
                )

        to_index = list(plan.to_index)
        if plan.metadata_only_updates:
            update_meta_fn = getattr(self.vector_store, "update_notes_metadata_batch", None)
            if callable(update_meta_fn) and update_meta_fn(
                plan.metadata_only_updates, batch_size=batch_size
            ):
                metadata_updated = len(plan.metadata_only_updates)
            else:
                # 回退为重新写入该批笔记，并从 reused 扣减避免重复计数
                to_index.extend(plan.metadata_only_updates)
                reused -= len(plan.metadata_only_updates)

        indexed = 0
        aborted_reason: Optional[str] = None
        if to_index:
            indexed, write_failed, aborted_reason = self._write_notes_in_batches(
                to_index,
                batch_size=batch_size,
                skip_delete=False,
                progress_callback=progress_callback,
                task_description="Re-indexing",
                quiet=quiet,
            )
            failed += write_failed
        elif progress_callback and total_files > 0:
            progress_callback(total_files, total_files)

        return RebuildReport(
            mode="incremental",
            fallback_reasons=[],
            indexed=indexed,
            reused=reused,
            removed=removed,
            metadata_updated=metadata_updated,
            failed=failed,
            total_files=total_files,
            reset_performed=False,
            aborted_reason=aborted_reason,
        )

    def rebuild_index(
        self,
        *,
        force: bool = False,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        batch_size: int = DEFAULT_VECTOR_BATCH_SIZE,
        quiet: bool = False,
    ) -> RebuildReport:
        """重建向量索引：默认按 content_sha256 增量跳过，不安全或 --force 时回退清库全量（#693）。"""
        size = _validate_batch_size(batch_size)
        notes_dir = Path(self.config.notes_dir)
        if not notes_dir.exists():
            return RebuildReport(
                mode="full",
                fallback_reasons=["force"] if force else ["notes_dir_missing"],
                total_files=0,
                reset_performed=False,
            )

        if force:
            return self._execute_full_rebuild(
                notes_dir,
                ("force",),
                progress_callback=progress_callback,
                batch_size=size,
                quiet=quiet,
            )

        existing_metadatas: Dict[str, Dict[str, Any]] = {}
        observed_dim: Optional[int] = None
        collection_readable = False

        if _supports_metadata_probe(self.vector_store):
            try:
                existing_metadatas = self.vector_store.get_all_metadatas(strict=True)
                if existing_metadatas:
                    observed_dim = self.vector_store.peek_dimension(strict=True)
                collection_readable = True
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Vector collection health check failed; falling back to full rebuild: %s",
                    exc,
                )
                collection_readable = False

        stored_state = _safe_load_index_state(self.config)
        runtime_id = (
            _resolve_rebuild_runtime_identity(self.vector_store)
            if (collection_readable and existing_metadatas)
            else RuntimeModelIdentity(source="unknown")
        )
        decision = decide_rebuild_mode(
            stored_state,
            runtime_id,
            force=False,
            collection_readable=collection_readable,
            existing_count=len(existing_metadatas) if collection_readable else None,
            observed_dimension=observed_dim,
        )

        if decision.mode == "incremental":
            return self._execute_incremental_rebuild(
                notes_dir,
                existing_metadatas,
                progress_callback=progress_callback,
                batch_size=size,
                quiet=quiet,
            )

        return self._execute_full_rebuild(
            notes_dir,
            decision.reasons,
            progress_callback=progress_callback,
            batch_size=size,
            quiet=quiet,
        )

    def index_all(
        self,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        batch_size: int = DEFAULT_VECTOR_BATCH_SIZE,
    ) -> int:
        """
        Perform full re-indexing of all notes (always resets collection, #691/#693).

        Args:
            progress_callback: Called with (current, total) for progress updates
            batch_size: Number of notes encoded and upserted per batch (#691)

        Returns:
            Number of notes indexed
        """
        report = self.rebuild_index(
            force=True,
            progress_callback=progress_callback,
            batch_size=batch_size,
        )
        return report.indexed

    def index_note(self, note_id: str) -> bool:
        """
        Index a specific note by ID.

        Args:
            note_id: The note ID to index

        Returns:
            True if successful
        """
        from .note import NoteManager

        note_file = NoteManager.find_note_file(self.config, note_id)
        if not note_file:
            return False

        try:
            note = NoteManager.load_note(note_file)
            if note:
                self.vector_store.add_or_update_note(note)
                return True
        except Exception as e:
            console.print(f"[red]Failed to index {note_id}: {e}[/red]")

        return False

    def verify_index(self, *, check_norms: bool = False) -> Dict[str, Any]:
        """
        Verify the vector store (and BM25 index when injected, #616) against note
        files, reconciling by frontmatter note IDs. Filename format is irrelevant —
        legacy `14位时间戳-6位微秒-slug` files reconcile correctly as long as their
        frontmatter `id` matches.

        Args:
            check_norms: True 时额外对 ChromaDB 逐行向量 L2 范数做只读异常审计（#731）；
                默认 False 以保持 `index repair`、daemon 启动巡检及轻量 ID 对账开销不变。

        Returns:
            Dict with verification results (see unit tests for the contract).
        """
        scanned = _scan_note_file_ids(Path(self.config.notes_dir))
        if "error" in scanned:
            return scanned

        file_ids: set[str] = scanned["file_ids"]
        try:
            indexed_ids = set(self.vector_store.get_all_ids(strict=True))
        except Exception as e:
            return {"error": f"Vector store read failed: {e}"}

        missing_from_index = sorted(file_ids - indexed_ids)
        orphaned_in_index = sorted(indexed_ids - file_ids)
        vector_healthy = not missing_from_index and not orphaned_in_index

        norm_report: Optional[Dict[str, Any]] = None
        if check_norms:
            get_norms = getattr(self.vector_store, "get_vector_norms", None)
            if not callable(get_norms):
                return {
                    "error": (
                        "Vector norm check failed: vector store does not support get_vector_norms"
                    )
                }
            try:
                norm_ids, norm_values = get_norms(strict=True)
                norm_report = audit_vector_norms(norm_ids, norm_values)
            except Exception as e:
                return {"error": f"Vector norm check failed: {e}"}
            vector_healthy = vector_healthy and norm_report["healthy"]

        result: Dict[str, Any] = {
            "total_files": scanned["total_files"],
            "valid_files": scanned["valid_files"],
            "unique_ids": len(file_ids),
            "total_indexed": len(indexed_ids),
            "unreadable_files": scanned["unreadable_files"],
            "duplicate_ids": scanned["duplicate_ids"],
            "missing_from_index": missing_from_index,
            "orphaned_in_index": orphaned_in_index,
            "healthy": vector_healthy,
            "checked": "vector_store",
        }
        if norm_report is not None:
            result["vector_norms"] = norm_report

        if self.bm25_index is not None:
            bm25_diff = _reconcile_bm25_ids(file_ids, self.bm25_index)
            if "error" in bm25_diff:
                return bm25_diff
            result["vector_healthy"] = vector_healthy
            result.update(bm25_diff)
            result["healthy"] = vector_healthy and bm25_diff["bm25_healthy"]
            result["checked"] = "vector_store+bm25"

        return result


def audit_vector_norms(
    ids: Sequence[str],
    norms: Sequence[float],
    *,
    unit_tol: float = 0.05,
    zero_eps: float = 1e-6,
    high_norm_threshold: float = 2.0,
    spread_ratio_threshold: float = 1.5,
    relative_dev_threshold: float = 0.25,
) -> Dict[str, Any]:
    """逐行审计向量 L2 范数分布并检出空间混杂或损坏向量（#731，纯函数，无 IO）。

    检出四类异常：
    1. ``nonfinite_or_zero``：含 ``NaN``/``Inf`` 或零向量（``norm <= zero_eps``）；
    2. ``mixed_norm_scales``：同一集合中混存单位范数（``[1 - unit_tol, 1 + unit_tol]``）
       与非单位范数向量（如 CLS+Normalize 与未归一化 Mean Pooling 混写）；
    3. ``non_unit_high_norm``：存在显著大于单位范数的未归一化向量（``norm > high_norm_threshold``）；
    4. ``heterogeneous_norm_spread``：非单位向量内部跨度过大（``max / min > spread_ratio_threshold``）。

    均匀小范数向量（如单测 mock 固定生成的小向量）不会误报。
    """
    if len(ids) != len(norms):
        raise ValueError(f"ids and norms length mismatch: {len(ids)} != {len(norms)}")
    if not ids:
        return {
            "checked": 0,
            "healthy": True,
            "abnormal_count": 0,
            "nonfinite_or_zero_count": 0,
            "abnormal_ids": [],
            "reasons": [],
            "min_norm": None,
            "median_norm": None,
            "max_norm": None,
        }

    bad_nonfinite_or_zero: List[str] = []
    valid: List[tuple[str, float]] = []
    for note_id, raw_val in zip(ids, norms):
        val = float(raw_val)
        if not math.isfinite(val) or val <= zero_eps:
            bad_nonfinite_or_zero.append(note_id)
        else:
            valid.append((note_id, val))

    abnormal_id_set = set(bad_nonfinite_or_zero)
    reasons: set[str] = set()
    if bad_nonfinite_or_zero:
        reasons.add("nonfinite_or_zero")

    min_norm: Optional[float] = None
    median_norm: Optional[float] = None
    max_norm: Optional[float] = None

    if valid:
        vals_sorted = sorted(val for _, val in valid)
        min_raw = vals_sorted[0]
        max_raw = vals_sorted[-1]
        mid = len(vals_sorted) // 2
        median_raw = (
            vals_sorted[mid]
            if len(vals_sorted) % 2 == 1
            else (vals_sorted[mid - 1] + vals_sorted[mid]) / 2.0
        )
        min_norm = round(min_raw, 6)
        median_norm = round(median_raw, 6)
        max_norm = round(max_raw, 6)

        unit_flags = [abs(val - 1.0) <= unit_tol for _, val in valid]
        has_unit = any(unit_flags)
        has_non_unit = not all(unit_flags)

        if has_unit and has_non_unit:
            reasons.add("mixed_norm_scales")
            for (note_id, _), is_unit in zip(valid, unit_flags):
                if not is_unit:
                    abnormal_id_set.add(note_id)

        high_ids = [note_id for note_id, val in valid if val > high_norm_threshold]
        if high_ids:
            reasons.add("non_unit_high_norm")
            abnormal_id_set.update(high_ids)

        if not (has_unit and has_non_unit) and (max_raw / min_raw) > spread_ratio_threshold:
            reasons.add("heterogeneous_norm_spread")
            flagged_spread = [
                note_id
                for note_id, val in valid
                if abs(val - median_raw) / median_raw > relative_dev_threshold
            ]
            if flagged_spread:
                abnormal_id_set.update(flagged_spread)
            else:
                abnormal_id_set.update(
                    note_id for note_id, val in valid if val == min_raw or val == max_raw
                )

    abnormal_ids = sorted(abnormal_id_set)
    return {
        "checked": len(ids),
        "healthy": len(abnormal_ids) == 0,
        "abnormal_count": len(abnormal_ids),
        "nonfinite_or_zero_count": len(bad_nonfinite_or_zero),
        "abnormal_ids": abnormal_ids,
        "reasons": sorted(reasons),
        "min_norm": min_norm,
        "median_norm": median_norm,
        "max_norm": max_norm,
    }


def _scan_note_file_ids(notes_dir: Path) -> Dict[str, Any]:
    """按 frontmatter 真实 id 扫描笔记目录（含 archived 软删除，#407/#622 fail-closed）。"""
    from .note_index import _parse_frontmatter_only

    if not notes_dir.is_dir():
        return {"error": "Notes directory not found"}

    try:
        note_files = _list_note_files(notes_dir)
    except OSError as e:
        return {"error": f"Notes directory read failed: {e}"}

    id_to_files: Dict[str, List[str]] = {}
    unreadable_files: List[str] = []
    for f in note_files:
        try:
            fm = _parse_frontmatter_only(f, strict=True)
        except OSError as e:
            return {"error": f"Note file read failed: {e}"}
        if fm is None or not fm.get("id"):
            unreadable_files.append(str(f))
            continue
        note_id = str(fm["id"])
        id_to_files.setdefault(note_id, []).append(str(f))

    duplicate_ids = [
        {"id": nid, "files": paths} for nid, paths in sorted(id_to_files.items()) if len(paths) > 1
    ]
    return {
        "total_files": len(note_files),
        "valid_files": sum(len(v) for v in id_to_files.values()),
        "file_ids": set(id_to_files),
        "unreadable_files": unreadable_files,
        "duplicate_ids": duplicate_ids,
    }


def _reconcile_bm25_ids(file_ids: set[str], bm25_index: Any) -> Dict[str, Any]:
    """只读计算 BM25 与笔记文件 ID 双向差集（#616；磁盘损坏时 fail-closed）。"""
    try:
        reload_fn = getattr(bm25_index, "check_stale_and_reload", None)
        if callable(reload_fn):
            reload_fn()
        if getattr(bm25_index, "load_status", None) == "invalid":
            return {"error": "BM25 index read failed: index on disk is corrupt"}
        bm25_ids = set(bm25_index.doc_ids)
    except Exception as e:
        return {"error": f"BM25 index read failed: {e}"}

    bm25_missing = sorted(file_ids - bm25_ids)
    bm25_orphaned = sorted(bm25_ids - file_ids)
    return {
        "bm25_total_indexed": len(bm25_ids),
        "bm25_missing_from_index": bm25_missing,
        "bm25_orphaned_in_index": bm25_orphaned,
        "bm25_healthy": not bm25_missing and not bm25_orphaned,
    }


def verify_bm25_index(config: ZKConfig, bm25_index: Any) -> Dict[str, Any]:
    """独立只读 BM25 id 级差集诊断（不触碰向量库，口径与 verify_index 一致，#616）。"""
    scanned = _scan_note_file_ids(Path(config.notes_dir))
    if "error" in scanned:
        return scanned
    file_ids: set[str] = scanned["file_ids"]
    bm25_diff = _reconcile_bm25_ids(file_ids, bm25_index)
    if "error" in bm25_diff:
        return bm25_diff
    return {
        "total_files": scanned["total_files"],
        "valid_files": scanned["valid_files"],
        "unique_ids": len(file_ids),
        "unreadable_files": scanned["unreadable_files"],
        "duplicate_ids": scanned["duplicate_ids"],
        **bm25_diff,
        "healthy": bm25_diff["bm25_healthy"],
        "checked": "bm25",
    }


def _list_note_files(notes_dir: Path) -> List[Path]:
    """递归列出笔记文件；任一目录枚举失败即抛 OSError（#622 fail-closed）。

    Path.rglob() 在子目录不可读时静默跳过该子树（实测 Python 3.13），把
    「读不到」伪装成「没有笔记」，repair 据此会把整棵子树的 id 判成孤儿。
    os.walk 的 onerror 能拿到 PermissionError，因此用它枚举并 fail-closed。
    """
    errors: List[OSError] = []
    files: List[Path] = []
    for root, _dirs, names in os.walk(notes_dir, onerror=errors.append):
        for name in names:
            if fnmatch.fnmatch(name, "*.md"):
                files.append(Path(root) / name)
    if errors:
        raise errors[0]
    files.sort()
    return files


def plan_repair(verification: Dict[str, Any], embedding_available: bool) -> RepairPlan:
    """把 verify_index() 的结果分类为修复计划（#387/#616，纯函数：不读磁盘、不碰索引、不加载模型）。

    Args:
        verification: verify_index() 的返回 dict
        embedding_available: 语义组件是否可用；False 时向量 missing 全部进 skipped_no_embedding
            （BM25 侧不依赖语义组件，始终可执行）

    Returns:
        RepairPlan

    Raises:
        ValueError: verification 含 "error" 键（目录不可读等执行错误）
    """
    if verification.get("error"):
        raise ValueError(str(verification["error"]))

    missing = list(verification.get("missing_from_index") or [])
    to_remove = list(verification.get("orphaned_in_index") or [])
    bm25_to_add = list(verification.get("bm25_missing_from_index") or [])
    bm25_to_remove = list(verification.get("bm25_orphaned_in_index") or [])
    checked = str(verification.get("checked") or "vector_store")

    if embedding_available:
        to_index, skipped = missing, []
    else:
        to_index, skipped = [], missing

    return RepairPlan(
        to_index=to_index,
        to_remove=to_remove,
        skipped_no_embedding=skipped,
        duplicate_ids=list(verification.get("duplicate_ids") or []),
        unreadable_files=list(verification.get("unreadable_files") or []),
        bm25_to_add=bm25_to_add,
        bm25_to_remove=bm25_to_remove,
        checked=checked,
        # 无编码能力时 missing 全进 skipped：此时不是「索引已一致」，不得判 noop；
        # 存在纯 BM25 差集时也不得判 noop（#616）
        noop=(
            not to_index
            and not to_remove
            and not skipped
            and not bm25_to_add
            and not bm25_to_remove
        ),
    )


def execute_repair(
    plan: RepairPlan,
    vector_store: "VectorStore",
    bm25_index: Any,
    config: ZKConfig,
    *,
    stop_event: Optional[threading.Event] = None,
    should_pause: Optional[Callable[[], bool]] = None,
    batch_size: int = DEFAULT_VECTOR_BATCH_SIZE,
) -> RepairReport:
    """按 RepairPlan 执行修复（#387/#616/#625/#691）。依赖经参数注入，便于 fake 替换；不取全局单例。

    顺序：先清 orphan（向量批量删 → BM25 一次批量删），再补 missing（按 batch_size 分批向量
    upsert + 纯 BM25 缺失加载 → BM25 一次批量写，仅触发 1 次 _rebuild_index + 1 次 _save）。
    逐条失败不中断；BM25 批量失败不回滚向量侧已成功的修复。
    可选 stop_event / should_pause 允许后台调用方（daemon shutdown / 备份静默）
    在批次间安全边界提前中止，未处理条目留待下次巡检。
    """
    from .note import NoteManager

    size = _validate_batch_size(batch_size)

    def _should_abort() -> bool:
        if stop_event is not None and stop_event.is_set():
            return True
        if should_pause is not None and should_pause():
            return True
        return False

    def _bm25_tuple(n: Any) -> Tuple[str, str, Optional[str]]:
        # BM25 喂入拼接用空格，对齐 note.py / performance.py 既有约定
        return (
            n.id,
            f"{n.title} {n.content}",
            n.type.value if n.type else None,
        )

    report = RepairReport(
        skipped_no_embedding=list(plan.skipped_no_embedding),
        duplicate_ids=list(plan.duplicate_ids),
        unreadable_files=list(plan.unreadable_files),
        checked=plan.checked,
        noop=plan.noop,
    )
    if plan.noop:
        return report  # 零写入、零模型加载；保留透传字段
    if _should_abort():
        report.aborted = True
        return report

    # ---- orphan：纯 ID 删除，不加载模型 ----
    if plan.to_remove:
        if vector_store.delete_notes_batch(plan.to_remove):
            report.removed = list(plan.to_remove)
        else:
            report.failed.append(
                {
                    "id": None,
                    "stage": "vector_remove",
                    "error": f"vector delete failed for {len(plan.to_remove)} id(s)",
                }
            )

    bm25_remove_ids = list(dict.fromkeys([*plan.to_remove, *plan.bm25_to_remove]))
    if bm25_remove_ids:
        if should_pause is not None and should_pause():
            report.aborted = True
            return report
        removed_count = bm25_index.remove_documents_batch(bm25_remove_ids)
        if removed_count is None:
            report.bm25_saved = False
            report.failed.append(
                {"id": None, "stage": "bm25_remove", "error": "BM25 remove failed"}
            )
        else:
            report.bm25_removed = removed_count

    if _should_abort():
        report.aborted = True
        return report

    # ---- missing：按 batch_size 批量重嵌 + 纯 BM25 缺失加载，汇总后一次批量写 BM25 ----
    bm25_docs_by_id: Dict[str, tuple] = {}
    bm25_wanted = set(plan.bm25_to_add)

    if plan.to_index and not _supports_batch_write(vector_store):
        for note_id in plan.to_index:
            if _should_abort():
                report.aborted = True
                break
            loaded_note = None
            try:
                note_file = NoteManager.find_note_file(config, note_id)
                if not note_file:
                    raise FileNotFoundError("file not found")
                loaded_note = NoteManager.load_note(note_file)
                if loaded_note is None:
                    raise ValueError("note parsed as None")
                if not vector_store.add_or_update_note(loaded_note):
                    raise RuntimeError("vector store rejected note")
                report.repaired.append(note_id)
                bm25_docs_by_id[loaded_note.id] = _bm25_tuple(loaded_note)
            except Exception as e:
                report.failed.append({"id": note_id, "stage": "index", "error": str(e)})
                # 若该 id 也在 BM25 缺失清单且文件已读成功，仍补齐 BM25（向量失败不阻断关键词修复）
                if loaded_note is not None and note_id in bm25_wanted:
                    bm25_docs_by_id[loaded_note.id] = _bm25_tuple(loaded_note)
    elif plan.to_index:
        upsert_batch_fn = getattr(vector_store, "upsert_notes_batch", None)
        add_batch_fn = getattr(vector_store, "add_notes_batch", None)
        total_missing = len(plan.to_index)

        for start in range(0, total_missing, size):
            if _should_abort():
                report.aborted = True
                break

            batch_ids = plan.to_index[start : start + size]
            loaded_pairs: List[Tuple[str, Any]] = []
            for note_id in batch_ids:
                try:
                    note_file = NoteManager.find_note_file(config, note_id)
                    if not note_file:
                        raise FileNotFoundError("file not found")
                    loaded_note = NoteManager.load_note(note_file)
                    if loaded_note is None:
                        raise ValueError("note parsed as None")
                    loaded_pairs.append((note_id, loaded_note))
                except Exception as e:
                    report.failed.append({"id": note_id, "stage": "index", "error": str(e)})

            if not loaded_pairs:
                continue

            if _should_abort():
                report.aborted = True
                break

            notes_only = [n for _, n in loaded_pairs]
            remaining_ids = plan.to_index[start + size :]

            if callable(upsert_batch_fn):
                try:
                    batch_res = upsert_batch_fn(notes_only, batch_size=size, skip_delete=False)
                except EmbedDependencyMissingError as e:
                    err_text = str(e)
                    for req_id, loaded_note in loaded_pairs:
                        report.failed.append({"id": req_id, "stage": "index", "error": err_text})
                        if req_id in bm25_wanted:
                            bm25_docs_by_id[loaded_note.id] = _bm25_tuple(loaded_note)
                    for rem_id in remaining_ids:
                        report.failed.append({"id": rem_id, "stage": "index", "error": err_text})
                    break
                except Exception as e:
                    err_text = str(e)
                    for req_id, loaded_note in loaded_pairs:
                        report.failed.append({"id": req_id, "stage": "index", "error": err_text})
                        if req_id in bm25_wanted:
                            bm25_docs_by_id[loaded_note.id] = _bm25_tuple(loaded_note)
                    continue

                succeeded_set = set(batch_res.succeeded_ids)
                fail_map = {item["id"]: item["error"] for item in batch_res.failed}
                for req_id, loaded_note in loaded_pairs:
                    if loaded_note.id in succeeded_set:
                        report.repaired.append(req_id)
                        bm25_docs_by_id[loaded_note.id] = _bm25_tuple(loaded_note)
                    else:
                        err_text = fail_map.get(
                            loaded_note.id,
                            batch_res.aborted_reason or "vector store rejected note",
                        )
                        report.failed.append({"id": req_id, "stage": "index", "error": err_text})
                        if req_id in bm25_wanted:
                            bm25_docs_by_id[loaded_note.id] = _bm25_tuple(loaded_note)

                if batch_res.aborted_reason:
                    for rem_id in remaining_ids:
                        report.failed.append(
                            {"id": rem_id, "stage": "index", "error": batch_res.aborted_reason}
                        )
                    break
            else:
                # 仅实现了 add_notes_batch 的自定义桩：全批成功直接提交，否则批内回退逐条诊断
                batch_ok = -1
                try:
                    batch_ok = int(add_batch_fn(notes_only, batch_size=size, skip_delete=False))
                except EmbedDependencyMissingError as e:
                    err_text = str(e)
                    for req_id, loaded_note in loaded_pairs:
                        report.failed.append({"id": req_id, "stage": "index", "error": err_text})
                        if req_id in bm25_wanted:
                            bm25_docs_by_id[loaded_note.id] = _bm25_tuple(loaded_note)
                    for rem_id in remaining_ids:
                        report.failed.append({"id": rem_id, "stage": "index", "error": err_text})
                    break
                except Exception:
                    batch_ok = -1

                if batch_ok == len(loaded_pairs):
                    for req_id, loaded_note in loaded_pairs:
                        report.repaired.append(req_id)
                        bm25_docs_by_id[loaded_note.id] = _bm25_tuple(loaded_note)
                else:
                    for req_id, loaded_note in loaded_pairs:
                        try:
                            if not vector_store.add_or_update_note(loaded_note):
                                raise RuntimeError("vector store rejected note")
                            report.repaired.append(req_id)
                            bm25_docs_by_id[loaded_note.id] = _bm25_tuple(loaded_note)
                        except Exception as e:
                            report.failed.append({"id": req_id, "stage": "index", "error": str(e)})
                            if req_id in bm25_wanted:
                                bm25_docs_by_id[loaded_note.id] = _bm25_tuple(loaded_note)

    if not report.aborted:
        for note_id in plan.bm25_to_add:
            if _should_abort():
                report.aborted = True
                break
            if note_id in bm25_docs_by_id:
                continue
            try:
                note_file = NoteManager.find_note_file(config, note_id)
                if not note_file:
                    raise FileNotFoundError("file not found")
                loaded_note = NoteManager.load_note(note_file)
                if loaded_note is None:
                    raise ValueError("note parsed as None")
                bm25_docs_by_id[loaded_note.id] = (
                    loaded_note.id,
                    f"{loaded_note.title} {loaded_note.content}",
                    loaded_note.type.value if loaded_note.type else None,
                )
            except Exception as e:
                report.failed.append({"id": note_id, "stage": "bm25_load", "error": str(e)})

    # 备份运行中（should_pause）时不写 BM25，防止 tar 快照期间落盘；仅 shutdown 中断时冲刷已收集批次
    if bm25_docs_by_id:
        if should_pause is not None and should_pause():
            report.aborted = True
        else:
            added_count = bm25_index.add_documents_batch(list(bm25_docs_by_id.values()))
            if added_count is None:
                report.bm25_saved = False
                report.failed.append({"id": None, "stage": "bm25_add", "error": "BM25 add failed"})
            else:
                report.bm25_added = added_count

    return report


class IndexerDaemon:
    """
    Daemon wrapper for running indexer in background.

    Usage:
        daemon = IndexerDaemon(config, vector_store)
        daemon.run()  # Blocks until stopped
    """

    def __init__(self, config: ZKConfig, vector_store: VectorStore):
        self.indexer = Indexer(config, vector_store)
        self._stop_event = threading.Event()

    def run(self):
        """Run the daemon until stopped."""
        self.indexer.start(callback=self._on_event)

        try:
            while not self._stop_event.is_set():
                self._stop_event.wait(1)
        except KeyboardInterrupt:
            pass
        finally:
            self.indexer.stop()

    def stop(self):
        """Signal the daemon to stop."""
        self._stop_event.set()

    def _on_event(self, event_type: str, message: str):
        """Handle indexer events."""
        timestamp = datetime.now().strftime("%H:%M:%S")
        if event_type == "error":
            console.print(f"[{timestamp}] [red]Error: {message}[/red]")
        else:
            console.print(f"[{timestamp}] [green]{event_type}: {message}[/green]")
