"""
File system indexer with watchdog for auto-indexing Zettelkasten notes.

Provides:
- Real-time file monitoring
- Automatic indexing on file changes
- Batch indexing for initial setup
- Index status and statistics
"""

import fnmatch
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from .config import ZKConfig
from .vector_store import VectorStore

console = Console()


@dataclass
class IndexStats:
    """Statistics for the indexer."""

    total_indexed: int = 0
    last_indexed: Optional[datetime] = None
    pending_changes: int = 0
    errors: List[str] = field(default_factory=list)


@dataclass
class RepairPlan:
    """#387 增量修复计划：由 verify 差集分类得出，纯数据，不含 IO。"""

    to_index: List[str] = field(default_factory=list)  # 需重嵌的 note id
    to_remove: List[str] = field(default_factory=list)  # 需删除的孤儿 id
    skipped_no_embedding: List[str] = field(default_factory=list)  # 无编码能力时跳过
    duplicate_ids: List[Dict[str, Any]] = field(default_factory=list)
    unreadable_files: List[str] = field(default_factory=list)
    noop: bool = False


@dataclass
class RepairReport:
    """#387 修复执行报告。success = not failed and bm25_saved；失败必带顶层 error。"""

    repaired: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    failed: List[Dict[str, Any]] = field(default_factory=list)  # {"id", "stage", "error"}
    skipped_no_embedding: List[str] = field(default_factory=list)
    duplicate_ids: List[Dict[str, Any]] = field(default_factory=list)
    unreadable_files: List[str] = field(default_factory=list)
    bm25_added: int = 0
    bm25_removed: int = 0
    bm25_saved: bool = True
    noop: bool = True  # bare report = nothing done; execute_repair sets from plan.noop

    def to_dict(self) -> Dict[str, Any]:
        """JSON 契约：success:false 必带非空顶层 error（docs/json-schemas.md 分流规则）。"""
        success = not self.failed and self.bm25_saved
        d: Dict[str, Any] = {
            "success": success,
            "checked": "vector_store",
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

    def __init__(self, config: ZKConfig, vector_store: VectorStore, debounce_seconds: float = 1.0):
        self.config = config
        self.vector_store = vector_store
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

    def index_all(self, progress_callback: Optional[Callable[[int, int], None]] = None) -> int:
        """
        Perform full re-indexing of all notes.

        Args:
            progress_callback: Called with (current, total) for progress updates

        Returns:
            Number of notes indexed
        """
        from .note import NoteManager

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

        with Progress(
            SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console
        ) as progress:
            task = progress.add_task(f"Indexing {total} notes...", total=total)

            for i, note_file in enumerate(note_files):
                try:
                    note = NoteManager.load_note(note_file)
                    if note:
                        self.vector_store.add_or_update_note(note)
                        indexed += 1

                        if self._handler:
                            self._handler.stats.total_indexed += 1

                    progress.update(task, advance=1)

                    if progress_callback:
                        progress_callback(i + 1, total)

                except Exception as e:
                    console.print(f"[red]Failed to index {note_file}: {e}[/red]")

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

    def verify_index(self) -> Dict[str, Any]:
        """
        Verify the vector store against note files, reconciling by frontmatter
        note IDs. Filename format is irrelevant — legacy `14位时间戳-6位微秒-slug`
        files reconcile correctly as long as their frontmatter `id` matches.

        Returns:
            Dict with verification results (see unit tests for the contract).
        """
        from .note_index import _parse_frontmatter_only

        notes_dir = Path(self.config.notes_dir)
        if not notes_dir.is_dir():
            return {"error": "Notes directory not found"}

        # 按 frontmatter 真实 id 收集文件（文件名格式无关）
        # 解析失败的文件计入 unreadable，不参与对账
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
            {"id": nid, "files": paths}
            for nid, paths in sorted(id_to_files.items())
            if len(paths) > 1
        ]
        file_ids = set(id_to_files)

        try:
            indexed_ids = set(self.vector_store.get_all_ids(strict=True))
        except Exception as e:
            return {"error": f"Vector store read failed: {e}"}
        missing_from_index = sorted(file_ids - indexed_ids)
        orphaned_in_index = sorted(indexed_ids - file_ids)

        return {
            "total_files": len(note_files),
            "valid_files": sum(len(v) for v in id_to_files.values()),
            "unique_ids": len(file_ids),
            "total_indexed": len(indexed_ids),
            "unreadable_files": unreadable_files,
            "duplicate_ids": duplicate_ids,
            "missing_from_index": missing_from_index,
            "orphaned_in_index": orphaned_in_index,
            "healthy": not missing_from_index and not orphaned_in_index,
            "checked": "vector_store",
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
    """把 verify_index() 的结果分类为修复计划（#387，纯函数：不读磁盘、不碰索引、不加载模型）。

    Args:
        verification: verify_index() 的返回 dict
        embedding_available: 语义组件是否可用；False 时 missing 全部进 skipped_no_embedding

    Returns:
        RepairPlan

    Raises:
        ValueError: verification 含 "error" 键（目录不可读等执行错误）
    """
    if verification.get("error"):
        raise ValueError(str(verification["error"]))

    missing = list(verification.get("missing_from_index") or [])
    to_remove = list(verification.get("orphaned_in_index") or [])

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
        # 无编码能力时 missing 全进 skipped：此时不是「索引已一致」，不得判 noop
        noop=not to_index and not to_remove and not skipped,
    )


def execute_repair(
    plan: RepairPlan,
    vector_store: "VectorStore",
    bm25_index: Any,
    config: ZKConfig,
) -> RepairReport:
    """按 RepairPlan 执行修复（#387）。依赖经参数注入，便于 fake 替换；不取全局单例。

    顺序：先清 orphan（向量批量删 → BM25 批量删），再补 missing（逐条重嵌 → BM25 一次批量）。
    逐条失败不中断；BM25 批量失败不回滚向量侧已成功的修复。
    """
    from .note import NoteManager

    report = RepairReport(
        skipped_no_embedding=list(plan.skipped_no_embedding),
        duplicate_ids=list(plan.duplicate_ids),
        unreadable_files=list(plan.unreadable_files),
        noop=plan.noop,
    )
    if plan.noop:
        return report  # 零写入、零模型加载；保留透传字段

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
        removed_count = bm25_index.remove_documents_batch(plan.to_remove)
        if removed_count is None:
            report.bm25_saved = False
            report.failed.append(
                {"id": None, "stage": "bm25_remove", "error": "BM25 remove failed"}
            )
        else:
            report.bm25_removed = removed_count

    # ---- missing：逐条重嵌，收集后一次批量写 BM25 ----
    docs: List[tuple] = []
    for note_id in plan.to_index:
        try:
            note_file = NoteManager.find_note_file(config, note_id)
            if not note_file:
                raise FileNotFoundError("file not found")
            note = NoteManager.load_note(note_file)
            if note is None:
                raise ValueError("note parsed as None")
            if not vector_store.add_or_update_note(note):
                raise RuntimeError("vector store rejected note")
            report.repaired.append(note_id)
            # BM25 喂入拼接用空格，对齐 note.py / performance.py 既有约定
            docs.append(
                (
                    note.id,
                    f"{note.title} {note.content}",
                    note.type.value if note.type else None,
                )
            )
        except Exception as e:
            report.failed.append({"id": note_id, "stage": "index", "error": str(e)})

    if docs:
        added_count = bm25_index.add_documents_batch(docs)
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
