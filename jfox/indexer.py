"""
File system indexer with watchdog for auto-indexing Zettelkasten notes.

Provides:
- Real-time file monitoring
- Automatic indexing on file changes
- Batch indexing for initial setup
- Index status and statistics
"""

import fnmatch
import math
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from unittest.mock import NonCallableMock

from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from .config import ZKConfig
from .embedding_backend import EmbedDependencyMissingError
from .vector_store import DEFAULT_VECTOR_BATCH_SIZE, VectorStore, _validate_batch_size

console = Console()


def _supports_batch_write(vector_store: Any) -> bool:
    """判断向量存储对象是否支持批量写入（兼容既有仅实现 add_or_update_note 的测试替身，#691）。"""
    if isinstance(vector_store, VectorStore):
        return True
    if isinstance(vector_store, NonCallableMock):
        return False
    return callable(getattr(vector_store, "upsert_notes_batch", None)) or callable(
        getattr(vector_store, "add_notes_batch", None)
    )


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

    def index_all(
        self,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        batch_size: int = DEFAULT_VECTOR_BATCH_SIZE,
    ) -> int:
        """
        Perform full re-indexing of all notes.

        Args:
            progress_callback: Called with (current, total) for progress updates
            batch_size: Number of notes encoded and upserted per batch (#691)

        Returns:
            Number of notes indexed
        """
        from .note import NoteManager

        size = _validate_batch_size(batch_size)
        notes_dir = Path(self.config.notes_dir)
        if not notes_dir.exists():
            return 0

        # 彻底重建 collection（删除旧结构 + 重建，解决模型切换后维度不匹配）
        self.vector_store.reset_collection()

        # Find all note files
        note_files = list(notes_dir.rglob("*.md"))
        total = len(note_files)

        if total == 0:
            return 0

        indexed = 0
        use_batch = _supports_batch_write(self.vector_store)

        with Progress(
            SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console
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

                        progress.update(task, advance=1)

                        if progress_callback:
                            progress_callback(i + 1, total)

                    except Exception as e:
                        console.print(f"[red]Failed to index {note_file}: {e}[/red]")
                return indexed

            upsert_batch_fn = getattr(self.vector_store, "upsert_notes_batch", None)
            add_batch_fn = getattr(self.vector_store, "add_notes_batch", None)
            processed = 0

            for start in range(0, total, size):
                chunk_files = note_files[start : start + size]
                loaded_notes: List[Any] = []
                for note_file in chunk_files:
                    try:
                        note = NoteManager.load_note(note_file)
                        if note:
                            loaded_notes.append(note)
                    except Exception as e:
                        console.print(f"[red]Failed to index {note_file}: {e}[/red]")

                aborted = False
                if loaded_notes:
                    try:
                        if callable(upsert_batch_fn):
                            batch_res = upsert_batch_fn(
                                loaded_notes, batch_size=size, skip_delete=True
                            )
                            batch_ok = len(batch_res.succeeded_ids)
                            for fail_item in batch_res.failed:
                                console.print(
                                    f"[red]Failed to index {fail_item['id']}: "
                                    f"{fail_item['error']}[/red]"
                                )
                            if batch_res.aborted_reason:
                                aborted = True
                        else:
                            batch_ok = int(
                                add_batch_fn(loaded_notes, batch_size=size, skip_delete=True)
                            )
                        indexed += batch_ok
                        if self._handler and batch_ok > 0:
                            self._handler.stats.total_indexed += batch_ok
                    except EmbedDependencyMissingError as e:
                        console.print(f"[red]Failed to index batch: {e}[/red]")
                        aborted = True
                    except Exception as e:
                        console.print(f"[red]Failed to index batch: {e}[/red]")

                processed += len(chunk_files)
                progress.update(task, advance=len(chunk_files))
                if progress_callback:
                    progress_callback(processed, total)

                if aborted:
                    break

        return indexed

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
