"""ChromaDB 向量存储封装"""

import copy
import hashlib
import logging
import re
import shutil
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from unittest.mock import NonCallableMock

import chromadb
import numpy as np
from chromadb.config import Settings

from .config import config
from .embedding_backend import (
    EmbedDependencyMissingError,
    is_embedding_service_available,
    resolve_runtime_identity_from_backend,
)
from .encode_scheduler import (
    EncodeBudget,
    plan_length_bucketed_batches,
    query_cuda_memory_mb,
    resolve_encode_budget,
)
from .index_state import (
    STATE_FILENAME,
    IndexFingerprint,
    RuntimeModelIdentity,
    evaluate_index_compatibility,
    extract_index_fingerprint,
    format_fingerprint_mismatch_warning,
    merge_fingerprint_state,
    save_index_state,
)
from .models import Note

logger = logging.getLogger(__name__)

# 活跃数据库快照只做有限次尝试，避免写入持续进行时长时间阻塞命令。
_READ_ONLY_SNAPSHOT_ATTEMPTS = 3
_READ_ONLY_CLEANUP_ATTEMPTS = 3

# 批量编码与 ChromaDB 批量 upsert 的默认批大小（#691）
DEFAULT_VECTOR_BATCH_SIZE = 32

# ChromaDB metadata 中记录向量输入归一化摘要的键名（#693）
CONTENT_SHA256_KEY = "content_sha256"


def compute_note_content_sha256(title: str, content: str) -> str:
    """计算笔记向量输入（标题 + 正文）的归一化 SHA-256 十六进制摘要（纯函数，#693）。

    统一将 CRLF/CR 换行归一化为 LF，避免跨平台同步导致误重算。
    """
    normalized = f"{title or ''}\n{content or ''}".replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _build_note_metadata(note: Note) -> Dict[str, Any]:
    """构造单篇笔记写入 ChromaDB 的完整 metadata 字典（全写入口单一真源，#693）。"""
    return {
        "title": note.title,
        "type": note.type.value,
        "filepath": str(note.filepath),
        "tags": ",".join(note.tags),
        CONTENT_SHA256_KEY: compute_note_content_sha256(note.title, note.content),
    }


@dataclass
class BatchWriteResult:
    """批量向量写入的逐篇结果汇总（供 execute_repair 精确归因与 add_notes_batch 复用，#691）。"""

    succeeded_ids: List[str] = field(default_factory=list)
    failed: List[Dict[str, str]] = field(default_factory=list)
    aborted_reason: Optional[str] = None


def _validate_batch_size(batch_size: int) -> int:
    """校验批大小为正整数，非法值直接抛 ValueError。"""
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    return batch_size


def _chunk_items(items: Sequence[Any], batch_size: int) -> List[List[Any]]:
    """按固定 batch_size 将序列切分为批次列表（纯函数，无 I/O，#691）。"""
    size = _validate_batch_size(batch_size)
    seq = list(items)
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def _dedupe_batch_notes(notes: Sequence[Note]) -> List[Note]:
    """同批按 note.id 去重并保留最后一次出现，防止 ChromaDB upsert 报 DuplicateIDError（#691）。"""
    last_index_by_id: Dict[str, int] = {}
    for idx, n in enumerate(notes):
        last_index_by_id[n.id] = idx
    return [n for idx, n in enumerate(notes) if last_index_by_id.get(n.id) == idx]


def _safe_note_text_len(note: Any) -> int:
    """容错估算笔记编码文本长度（title + content），遇到畸形对象返回 0 不抛错（#776）。"""
    try:
        title = getattr(note, "title", "")
        content = getattr(note, "content", "")
        t_len = len(title) if isinstance(title, str) else 0
        c_len = len(content) if isinstance(content, str) else 0
        return t_len + c_len + 1
    except Exception:  # noqa: BLE001
        return 0


def _resolve_backend_encode_budget(backend: Any, batch_size: int) -> EncodeBudget:
    """从运行期后端只读探测硬件画像并解析动态切批预算（零 load、零 torch 导入，#776）。"""
    if backend is None or isinstance(backend, NonCallableMock):
        return resolve_encode_budget(None, max_batch_size=batch_size)

    device: Optional[str] = None
    free_vram_mb: Optional[int] = None
    max_seq_length: Optional[int] = None

    use_daemon = getattr(backend, "_use_daemon", None) is True
    daemon_client = getattr(backend, "_daemon_client", None)
    model_obj = getattr(backend, "model", None)

    if model_obj is None and use_daemon and daemon_client is not None:
        if not isinstance(daemon_client, NonCallableMock):
            raw_dev = getattr(daemon_client, "device", None)
            if isinstance(raw_dev, str) and raw_dev.strip():
                device = raw_dev.strip()
            raw_free = getattr(daemon_client, "vram_free_mb", None)
            if isinstance(raw_free, int) and not isinstance(raw_free, bool) and raw_free >= 0:
                free_vram_mb = raw_free
    elif model_obj is not None:
        raw_dev = getattr(backend, "resolved_device", None)
        if not isinstance(raw_dev, str) or raw_dev in ("", "unknown"):
            raw_dev = getattr(backend, "_resolved_device", None)
        if isinstance(raw_dev, str) and raw_dev.strip():
            device = raw_dev.strip()
            if device.lower().startswith("cuda"):
                free_vram_mb, _ = query_cuda_memory_mb(device)

    raw_seq = getattr(backend, "loaded_max_seq_length", None)
    if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq > 0:
        max_seq_length = raw_seq

    return resolve_encode_budget(
        device,
        free_vram_mb=free_vram_mb,
        max_batch_size=batch_size,
        max_seq_length=max_seq_length,
    )


def _build_batch_payload(
    notes: Sequence[Note],
) -> Tuple[List[str], List[str], List[Optional[str]], List[str], List[Dict[str, Any]]]:
    """将一批笔记组装为 ChromaDB 与文档编码器所需的并行列表（口径与 _write_note 一致，#691）。"""
    ids: List[str] = []
    documents: List[str] = []
    titles: List[Optional[str]] = []
    contents: List[str] = []
    metadatas: List[Dict[str, Any]] = []
    for n in notes:
        ids.append(n.id)
        documents.append(f"{n.title}\n{n.content}")
        titles.append(n.title)
        contents.append(n.content)
        metadatas.append(_build_note_metadata(n))
    return ids, documents, titles, contents, metadatas


def _normalize_batch_embeddings(raw_embeddings: Any, expected_count: int) -> List[List[float]]:
    """校验并规整批量编码返回值为二维 float 列表（纯函数，#691）。"""
    if isinstance(raw_embeddings, np.ndarray):
        if raw_embeddings.ndim != 2 or raw_embeddings.shape[0] != expected_count:
            raise ValueError(
                f"Batch embedding shape mismatch: expected ({expected_count}, D), "
                f"got {raw_embeddings.shape}"
            )
        if raw_embeddings.shape[1] == 0:
            raise ValueError("Batch embedding dimension must be positive")
        return raw_embeddings.tolist()

    if not isinstance(raw_embeddings, (list, tuple)) or len(raw_embeddings) != expected_count:
        got_len = len(raw_embeddings) if hasattr(raw_embeddings, "__len__") else "unknown"
        raise ValueError(
            f"Batch embedding count mismatch: expected {expected_count}, got {got_len}"
        )

    rows: List[List[float]] = []
    expected_dim: Optional[int] = None
    for row in raw_embeddings:
        if isinstance(row, np.ndarray):
            if row.ndim != 1:
                raise ValueError(f"Expected 1D row embedding, got shape {row.shape}")
            vec = row.tolist()
        elif isinstance(row, (list, tuple)):
            vec = list(row)
        else:
            raise ValueError(f"Unsupported row embedding type: {type(row).__name__}")
        if not vec:
            raise ValueError("Batch embedding dimension must be positive")
        if expected_dim is None:
            expected_dim = len(vec)
        elif len(vec) != expected_dim:
            raise ValueError(
                f"Inconsistent row embedding dimension: expected {expected_dim}, got {len(vec)}"
            )
        rows.append(vec)
    return rows


class VectorStoreReadError(RuntimeError):
    """读取现有向量集合失败。"""


class VectorStoreUnavailableError(RuntimeError):
    """Chroma 集合句柄失效（stale collection）时抛出。

    daemon 必须把它透传给客户端使其回退本地，
    而不是应答一个形似「无匹配」的空结果（#609 C4）。
    """


def _is_collection_gone(exc: BaseException) -> bool:
    """跨 chromadb 版本识别集合缺失（用于 reset_collection 跳过删除等场景）。"""
    try:
        from chromadb.errors import NotFoundError  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - older chromadb may not export it
        NotFoundError = None  # type: ignore[assignment]
    if NotFoundError is not None and isinstance(exc, NotFoundError):
        return True
    return "does not exist" in str(exc).lower()


def _is_hnsw_id_error(exc: BaseException) -> bool:
    """识别 ChromaDB HNSW/plan 层的 'Error finding id' 句柄脱节或索引损坏错误（#724）。"""
    return "error finding id" in str(exc).lower()


def _is_stale_handle_error(exc: BaseException) -> bool:
    """识别检索路径上需触发句柄重建（reopen）的 Chroma 异常（#609 / #724）。"""
    return _is_collection_gone(exc) or _is_hnsw_id_error(exc)


def _format_unavailable_message(exc: BaseException) -> str:
    """构造面向调用方与 CLI 的 VectorStoreUnavailableError 错误文案（#724）。"""
    if _is_hnsw_id_error(exc):
        return (
            f"向量索引查询失败（{exc}）。若重启 daemon 后仍复现，可能为磁盘索引损坏，"
            "请执行 jfox index repair 或 jfox index rebuild 修复。"
        )
    return str(exc)


class VectorStore:
    """向量存储封装"""

    def __init__(
        self,
        persist_directory: Optional[Path] = None,
        *,
        backend: Any = None,
    ):
        if persist_directory is None:
            persist_directory = config.chroma_dir

        self.persist_directory = persist_directory
        self._backend: Any = backend
        self.client: Any = None
        self.collection: Any = None
        self._read_only_tempdir: Optional[tempfile.TemporaryDirectory[str]] = None
        self._read_only_snapshot: Optional[Path] = None
        self._owns_read_only_client = False
        self._reopen_lock = threading.RLock()
        self._handle_generation: int = 0
        # Surfaced dimension-mismatch warning for CLI display (#442 / #718).
        # Set by add_note()/add_or_update_note()/search() when ChromaDB reports
        # dim mismatch or .zk/index_state.json model/adapter fingerprint mismatches;
        # CLI add/edit/search/repair commands surface it after their main work.
        self.last_dimension_warning: Optional[str] = None
        # #519 轻量化安装：语义组件缺失时由 add_note/search 设置，CLI 展示
        self.last_embed_warning: Optional[str] = None
        # #718 索引指纹缓存（单引用原子元组 (sig, parsed)，防多线程读到半更新状态）
        self._cached_index_state_entry: Optional[
            Tuple[Tuple[int, int, int], Optional[Dict[str, Any]]]
        ] = None

    def _resolve_backend(self) -> Any:
        """返回显式注入的嵌入后端，未注入时回退全局单例 get_backend()（#452/#719）。"""
        if self._backend is not None:
            return self._backend
        from .embedding_backend import get_backend

        return get_backend()

    def _index_state_path(self) -> Path:
        """返回与当前向量目录同级的 .zk/index_state.json 路径。"""
        return self.persist_directory.parent / STATE_FILENAME

    def _invalidate_index_state_cache(self) -> None:
        """清空内存中的 index_state.json 缓存（reset_collection / 指纹写入后调用）。"""
        self._cached_index_state_entry = None

    def _load_cached_index_state(self) -> Optional[Dict[str, Any]]:
        """按 (st_mtime_ns, st_size, st_ino) 缓存读取 index_state.json；缺失/损坏返回 None。"""
        import json

        path = self._index_state_path()
        try:
            st = path.stat()
        except OSError:
            self._invalidate_index_state_cache()
            return None

        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        cached = self._cached_index_state_entry
        if cached is not None and cached[0] == sig:
            return cached[1]

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._cached_index_state_entry = (sig, None)
            return None

        parsed = data if isinstance(data, dict) else None
        self._cached_index_state_entry = (sig, parsed)
        return parsed

    @staticmethod
    def _safe_collection_count(collection: Any) -> Optional[int]:
        """容错读取集合条目数：缺 count() 或返回 MagicMock/非整数时返回 None（#718）。"""
        if collection is None or isinstance(collection, NonCallableMock):
            return None
        count_fn = getattr(collection, "count", None)
        if not callable(count_fn):
            return None
        try:
            val = count_fn()
        except Exception:  # noqa: BLE001
            return None
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            return None
        return val

    def _check_index_fingerprint(
        self,
        backend: Any,
        *,
        observed_dim: Optional[int] = None,
        collection_count: Optional[int] = None,
    ) -> Optional[str]:
        """校验 .zk/index_state.json 落盘指纹与当前运行后端是否一致（#718）。

        无指纹文件或空集合（count == 0）返回 None，不干扰存量旧库与全量重建；
        失配时返回面向用户的统一中文告警文案。
        """
        state = self._load_cached_index_state()
        if state is None:
            return None
        stored = extract_index_fingerprint(state)
        if stored.is_empty():
            return None
        if collection_count == 0:
            return None

        runtime = resolve_runtime_identity_from_backend(backend)
        if not runtime.is_known():
            return None
        if (
            runtime.dimension is None
            and isinstance(observed_dim, int)
            and not isinstance(observed_dim, bool)
            and observed_dim > 0
        ):
            runtime = RuntimeModelIdentity(
                model=runtime.model,
                adapter_fingerprint=runtime.adapter_fingerprint,
                dimension=observed_dim,
                source=runtime.source,
            )

        check = evaluate_index_compatibility(
            stored,
            runtime,
            observed_dimension=None,
            index_count=collection_count,
        )
        if check.status == "mismatch":
            return format_fingerprint_mismatch_warning(stored, runtime, check)
        return None

    def _record_initial_fingerprint(
        self, backend: Any, *, observed_dim: Optional[int] = None
    ) -> None:
        """空集合首次写入向量成功后 best-effort 覆写初始模型指纹（绝不阻断主写路径）。"""
        try:
            runtime = resolve_runtime_identity_from_backend(backend)
            fp = runtime.to_index_fingerprint()
            if (
                fp.embedding_dimension is None
                and isinstance(observed_dim, int)
                and not isinstance(observed_dim, bool)
                and observed_dim > 0
            ):
                fp = IndexFingerprint(
                    embedding_model=fp.embedding_model,
                    adapter_fingerprint=fp.adapter_fingerprint,
                    embedding_dimension=observed_dim,
                )
            existing = self._load_cached_index_state()
            has_stale_fp = (
                existing is not None and not extract_index_fingerprint(existing).is_empty()
            )
            if not fp.has_model_identity() and not has_stale_fp:
                return
            zk_dir = self.persist_directory.parent
            if not zk_dir.exists():
                return

            class _ZkDirStub:
                def __init__(self, path: Path) -> None:
                    self.zk_dir = path

            merged = merge_fingerprint_state(existing, fp)
            save_index_state(merged, _ZkDirStub(zk_dir))  # type: ignore[arg-type]
            self._invalidate_index_state_cache()
        except Exception as exc:  # noqa: BLE001
            logger.debug("VectorStore 补录初始模型指纹失败（已忽略）: %s", exc)

    @staticmethod
    def _dimension_warning_text(error_msg: str) -> Optional[str]:
        """Build a user-facing warning when the error is a dim mismatch.

        Real chromadb (>=0.5) raises:
          "Embedding dimension 512 does not match collection dimensionality 384"
        (embedding/model dim first, collection dim second). Older versions and
        some wrappers emit the legacy "... dimension of 384, got 512" shape
        (collection dim first). Match both; keep a generic fallback.
        """
        msg_lower = error_msg.lower()
        # Keyword gate: any known dimension-mismatch phrasing
        if "dimension" not in msg_lower:
            return None
        if not any(kw in msg_lower for kw in ("does not match", "expecting", "dimensionality")):
            return None

        old, new = None, None
        # Real chromadb format: "Embedding dimension <model_dim> does not match
        # collection dimensionality <index_dim>" — model dim is group(1),
        # collection/index dim is group(2).
        m = re.search(
            r"Embedding dimension (\d+) does not match collection dimensionality (\d+)",
            error_msg,
            re.IGNORECASE,
        )
        if m:
            old, new = m.group(2), m.group(1)
        else:
            # Legacy/fake format: "dimension of X, got Y" — X is the collection dim
            m = re.search(r"dimension of (\d+).*got (\d+)", error_msg, re.IGNORECASE)
            if m:
                old, new = m.group(1), m.group(2)

        if old is not None and new is not None:
            return (
                f"索引维度({old})与当前 embedding 模型维度({new})不匹配。"
                f"请执行 jfox daemon restart 获取迁移引导，或 jfox index rebuild 重建索引。"
            )
        return (
            "索引维度与当前 embedding 模型维度不匹配。"
            "请执行 jfox daemon restart 获取迁移引导，或 jfox index rebuild 重建索引。"
        )

    def _open_persistent_handles(self) -> Tuple[Any, Any]:
        """构建新的 PersistentClient 与 notes 集合到局部变量，失败时尽力关闭新建客户端。"""
        # 确保目录存在
        self.persist_directory.mkdir(parents=True, exist_ok=True)

        new_client = chromadb.PersistentClient(
            path=str(self.persist_directory),
            settings=Settings(
                anonymized_telemetry=False,
                allow_reset=True,
            ),
        )
        try:
            new_collection = new_client.get_or_create_collection(
                name="notes", metadata={"hnsw:space": "cosine"}
            )
        except Exception:
            close_fn = getattr(new_client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as close_exc:  # noqa: BLE001 - best-effort cleanup
                    logger.debug("VectorStore 清理失败的新建客户端异常（忽略）: %s", close_exc)
            raise

        return new_client, new_collection

    def init(self):
        """初始化 ChromaDB（线程安全；局部变量构建完成后再写入实例属性）"""
        with self._reopen_lock:
            if self.client is not None and self.collection is not None:
                return

            new_client, new_collection = self._open_persistent_handles()
            self.client = new_client
            self.collection = new_collection

            logger.info(f"VectorStore initialized at {self.persist_directory}")

    def _get_or_init_collection(self) -> Any:
        """线程安全获取当前非空 collection；若为空则在锁内初始化，避免并发 reopen 期间读到 None。"""
        collection = self.collection
        if collection is not None:
            return collection
        with self._reopen_lock:
            if self.client is None or self.collection is None:
                self.init()
            assert self.collection is not None
            return self.collection

    @property
    def handle_generation(self) -> int:
        """当前 Chroma 句柄代际，每次 reopen 成功递增。"""
        return self._handle_generation

    def reopen(self, *, expected_generation: Optional[int] = None) -> bool:
        """重建 Chroma 客户端/集合句柄并释放旧句柄（#611 项 2 / #724）。

        ChromaDB 1.5.x 的 SharedSystemClient 按持久化目录做进程级引用计数缓存；
        若在关闭旧客户端前新建 PersistentClient，会直接复用同一陈旧 System 导致内存
        HNSW 索引无法从磁盘重载（#724）。因此必须在锁内先置空句柄并关闭旧客户端使引用
        计数归零触发 system.stop()，再新建客户端；并发读者在锁释放前经由
        _get_or_init_collection() 等待新句柄就绪，不会读到 None 或静默返回空列表。
        不改动 _get_existing_collection() 的只读快照读取路径。

        Args:
            expected_generation: 调用方观测到的旧代际。若期间已有其他线程完成重建，
                则直接返回 False，避免重复关闭刚建好的客户端。

        Returns:
            True 表示本次实际执行了重建；False 表示已被其他并发调用提前重建。
        """
        old_ro_tempdir: Optional[tempfile.TemporaryDirectory[str]] = None

        with self._reopen_lock:
            if expected_generation is not None and self._handle_generation != expected_generation:
                return False

            old_client = self.client
            old_ro_tempdir = self._read_only_tempdir
            old_owns_ro = self._owns_read_only_client

            # 先置空句柄并关闭旧客户端，使 SharedSystemClient 引用计数归零并停止旧 System；
            # 若后续新建失败，保持句柄为空而非残留已关闭客户端，便于下次调用重新 init()。
            self.client = None
            self.collection = None
            self._owns_read_only_client = False
            self._read_only_snapshot = None
            self._read_only_tempdir = None

            if old_client is not None:
                close_fn = getattr(old_client, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception as exc:  # noqa: BLE001 - best-effort close
                        if old_owns_ro:
                            logger.debug("VectorStore reopen 关闭旧只读客户端失败（忽略）: %s", exc)
                        else:
                            logger.debug(
                                "VectorStore reopen 关闭旧客户端失败（忽略并继续）: %s", exc
                            )

            try:
                new_client, new_collection = self._open_persistent_handles()
            except Exception:
                if old_ro_tempdir is not None:
                    try:
                        old_ro_tempdir.cleanup()
                    except Exception as cleanup_exc:  # noqa: BLE001 - best-effort cleanup
                        logger.debug(
                            "VectorStore reopen 失败路径清理旧只读快照目录失败（忽略）: %s",
                            cleanup_exc,
                        )
                raise

            self.client = new_client
            self.collection = new_collection
            self._handle_generation += 1
            new_gen = self._handle_generation

        # 只读快照临时目录在锁外清理，不阻塞读者线程
        if old_ro_tempdir is not None:
            try:
                old_ro_tempdir.cleanup()
            except Exception as exc:  # noqa: BLE001 - best-effort cleanup
                logger.debug("VectorStore reopen 清理旧只读快照目录失败（忽略）: %s", exc)

        logger.info(
            "VectorStore reopened at %s (generation=%d)",
            self.persist_directory,
            new_gen,
        )
        return True

    def close(self) -> None:
        """关闭底层 ChromaDB 客户端并清理可能持有的只读快照临时目录（幂等、线程安全）。

        ChromaDB 1.5.x 的 SharedSystemClient 会在进程级字典中按路径强引用缓存系统实例，
        仅丢弃引用等待 GC 无法释放文件描述符；必须显式调用 client.close() 递减引用计数并
        在归零时触发 system.stop()（#683）。
        """
        with self._reopen_lock:
            old_client = self.client
            old_ro_tempdir = self._read_only_tempdir
            self.client = None
            self.collection = None
            self._owns_read_only_client = False
            self._read_only_snapshot = None
            self._read_only_tempdir = None

        if old_client is not None:
            close_fn = getattr(old_client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as exc:  # noqa: BLE001 - best-effort cleanup
                    logger.debug("VectorStore close 关闭客户端失败（忽略）: %s", exc)

        if old_ro_tempdir is not None:
            try:
                old_ro_tempdir.cleanup()
            except Exception as exc:  # noqa: BLE001 - best-effort cleanup
                logger.debug("VectorStore close 清理只读快照目录失败（忽略）: %s", exc)

    def __enter__(self) -> "VectorStore":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def _write_note(self, note: Note, *, replace: bool) -> bool:
        """统一单篇向量写入：先编码并校验指纹，通过后再删旧写新（防污染与防误删 #519 / #718）。"""
        self.last_dimension_warning = None
        if self.collection is None:
            self.init()

        try:
            # 准备文档内容
            document = f"{note.title}\n{note.content}"

            # 1. 先编码：#519 组件缺失在任何删除前抛 EmbedDependencyMissingError；
            #    同时解析 auto 模型与 daemon 身份供下方指纹校验使用
            from .embedding_backend import encode_document_with_backend

            backend = self._resolve_backend()
            embedding = encode_document_with_backend(
                backend, document, title=note.title, content=note.content
            ).tolist()

            collection = self.collection
            assert collection is not None

            # 2. 在删旧与写入前校验索引模型指纹：同维度失配直接拦截，既不删旧向量也不混写新向量
            count_before = self._safe_collection_count(collection)
            fp_warning = self._check_index_fingerprint(
                backend,
                observed_dim=len(embedding),
                collection_count=count_before,
            )
            if fp_warning:
                logger.error(f"Embedding fingerprint mismatch for note {note.id}: {fp_warning}")
                self.last_dimension_warning = fp_warning
                return False

            # 3. 校验通过后才允许按 replace 删除旧行
            if replace:
                try:
                    collection.delete(ids=[note.id])
                except Exception:
                    pass  # 可能不存在，忽略错误

            # 4. 写入 ChromaDB
            collection.add(
                ids=[note.id],
                documents=[document],
                embeddings=[embedding],
                metadatas=[_build_note_metadata(note)],
            )

            # 5. 空集合首条写入成功（含 reset_collection 后的重建首篇）：覆写最新模型指纹
            if count_before == 0:
                self._record_initial_fingerprint(backend, observed_dim=len(embedding))

            logger.debug(f"Added note {note.id} to vector store")
            return True

        except EmbedDependencyMissingError as e:
            # #519：组件缺失是可降级事实，记录后原样上抛，由调用层决策
            self.last_embed_warning = str(e)
            raise
        except Exception as e:
            error_msg = str(e)
            warning = self._dimension_warning_text(error_msg)
            if warning:
                # Keep the log for debugging, surface to CLI via instance attr
                logger.error(f"Embedding dim mismatch for note {note.id}: {error_msg}")
                self.last_dimension_warning = warning
            else:
                logger.error(f"Failed to add note {note.id}: {error_msg}")
            return False

    def add_note(self, note: Note) -> bool:
        """添加笔记到向量存储"""
        return self._write_note(note, replace=False)

    def search(
        self,
        query: str,
        top_k: int = 5,
        note_type: Optional[str] = None,
        tags: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """语义搜索"""
        self.last_dimension_warning = None
        collection = self._get_or_init_collection()

        try:
            # 获取查询向量（非对称查询编码路径）
            from .embedding_backend import encode_query_with_backend

            backend = self._resolve_backend()
            query_embedding = encode_query_with_backend(backend, query).tolist()

            # 同维度换模型/适配指纹失配护栏（#718）：返回空列表由混合引擎平滑退回 BM25
            fp_warning = self._check_index_fingerprint(
                backend,
                observed_dim=len(query_embedding),
                collection_count=self._safe_collection_count(collection),
            )
            if fp_warning:
                logger.warning(f"Search skipped semantic path (fingerprint mismatch): {fp_warning}")
                self.last_dimension_warning = fp_warning
                return []

            # 构建过滤条件
            where = {}
            if note_type:
                where["type"] = note_type

            if tags:
                tag_clauses = [{"tags": {"$contains": t}} for t in tags]
                if where:
                    # 已有 note_type 条件，合并到 $and
                    combined = [where] + tag_clauses
                    where = {"$and": combined}
                elif len(tag_clauses) > 1:
                    where = {"$and": tag_clauses}
                else:
                    where = tag_clauses[0]

            # 搜索：取最新句柄引用，并在异常分支与 self.collection 比对以识别并发 reopen 切换
            collection = self._get_or_init_collection()
            results = collection.query(
                query_embeddings=[query_embedding],
                n_results=top_k,
                where=where if where else None,
                include=["documents", "metadatas", "distances"],
            )

            # 格式化结果
            formatted_results = []
            for i in range(len(results["ids"][0])):
                formatted_results.append(
                    {
                        "id": results["ids"][0][i],
                        "document": results["documents"][0][i],
                        "metadata": results["metadatas"][0][i],
                        "distance": results["distances"][0][i],
                        "score": 1 - results["distances"][0][i],  # 转换为相似度
                    }
                )

            return formatted_results

        except EmbedDependencyMissingError as e:
            # #519：组件缺失是可降级事实，记录后原样上抛，由调用层决策
            self.last_embed_warning = str(e)
            raise
        except Exception as e:
            if _is_stale_handle_error(e) or (
                collection is not None and self.collection is not collection
            ):
                logger.error(f"Search failed (stale handle or collection gone): {e}")
                raise VectorStoreUnavailableError(_format_unavailable_message(e)) from e
            warning = self._dimension_warning_text(str(e))
            if warning:
                logger.error(f"Search failed (dim mismatch): {e}")
                self.last_dimension_warning = warning
            else:
                logger.error(f"Search failed: {e}")
            return []

    def delete_note(self, note_id: str) -> bool:
        """删除笔记"""
        if self.collection is None:
            self.init()

        try:
            collection = self.collection
            assert collection is not None
            collection.delete(ids=[note_id])
            logger.debug(f"Deleted note {note_id} from vector store")
            return True
        except Exception as e:
            logger.error(f"Failed to delete note {note_id}: {e}")
            return False

    def delete_notes_batch(self, note_ids: List[str]) -> bool:
        """批量删除笔记（#387 索引修复的孤儿清理路径，一次 collection.delete 调用）

        空列表直接返回 True 且不触发 init()；不存在的 id 由 Chroma 静默忽略。
        """
        if not note_ids:
            return True

        if self.collection is None:
            self.init()

        try:
            collection = self.collection
            assert collection is not None
            collection.delete(ids=list(note_ids))
            logger.debug(f"Deleted {len(note_ids)} notes from vector store")
            return True
        except Exception as e:
            logger.error(f"Failed to delete notes {note_ids[:5]}...: {e}")
            return False

    def add_or_update_note(self, note: Note) -> bool:
        """添加或更新笔记（如果已存在则更新；编码与指纹校验通过前绝不删除既有行 #519 / #718）"""
        if self._backend is None and not is_embedding_service_available():
            return self.add_note(note)
        return self._write_note(note, replace=True)

    @staticmethod
    def _write_collection_batch(
        collection: Any,
        *,
        ids: List[str],
        documents: List[str],
        embeddings: List[List[float]],
        metadatas: List[Dict[str, Any]],
        skip_delete: bool,
    ) -> None:
        """执行底层集合批量落盘：优先使用 ChromaDB 原生 upsert，无 upsert 的自定义集合降级为 delete+add。"""
        upsert_fn = getattr(collection, "upsert", None)
        if callable(upsert_fn):
            upsert_fn(
                ids=ids,
                documents=documents,
                embeddings=embeddings,
                metadatas=metadatas,
            )
            return
        if not skip_delete:
            try:
                collection.delete(ids=ids)
            except Exception:
                pass
        collection.add(
            ids=ids,
            documents=documents,
            embeddings=embeddings,
            metadatas=metadatas,
        )

    def _fallback_write_single_batch(
        self,
        batch_notes: Sequence[Note],
        *,
        skip_delete: bool,
        result: BatchWriteResult,
    ) -> bool:
        """单批非确定性失败时降级为该批内逐篇写入，保留正常笔记并输出精确逐篇诊断（#691）。

        Returns:
            True 表示命中全局确定性错误（指纹/维度失配），调用方应立即中止后续批次。
        """
        replace = not skip_delete
        for idx, n in enumerate(batch_notes):
            note_id = getattr(n, "id", "<unknown>")
            try:
                ok = self._write_note(n, replace=replace)
            except EmbedDependencyMissingError as e:
                self.last_embed_warning = str(e)
                raise
            except Exception as e:
                result.failed.append({"id": str(note_id), "error": str(e)})
                continue

            if ok:
                result.succeeded_ids.append(n.id)
            else:
                dim_warn = self.last_dimension_warning
                err = dim_warn or "vector store rejected note"
                result.failed.append({"id": str(note_id), "error": err})
                if dim_warn:
                    result.aborted_reason = dim_warn
                    for rem in batch_notes[idx + 1 :]:
                        rem_id = getattr(rem, "id", "<unknown>")
                        result.failed.append({"id": str(rem_id), "error": dim_warn})
                    return True
        return False

    def upsert_notes_batch(
        self,
        notes: Sequence[Note],
        batch_size: int = DEFAULT_VECTOR_BATCH_SIZE,
        *,
        skip_delete: bool = False,
        on_batch_done: Optional[Callable[[int, int], None]] = None,
    ) -> BatchWriteResult:
        """按批次编码并批量 upsert 笔记到向量存储（#691）。

        保留全部安全契约：
        - 空列表零副作用快返回（不触发 init/模型加载）；
        - #519 语义依赖缺失记录 last_embed_warning 并原样上抛；
        - #718 同维度模型/适配指纹失配与 ChromaDB 维度不匹配记录 last_dimension_warning、
          设置 aborted_reason 并立即中止剩余批次，避免无意义重算；
        - 空集合首批写入成功后覆写初始模型指纹；
        - 单批出现非确定性编码/写入异常时自动降级为该批内逐篇写入，隔离单篇坏数据。
        """
        size = _validate_batch_size(batch_size)
        result = BatchWriteResult()
        note_list = list(notes)
        total = len(note_list)
        if total == 0:
            return result

        self.last_dimension_warning = None
        if self.collection is None:
            self.init()

        from .daemon.client import DaemonEncodeError
        from .embedding_backend import encode_documents_with_backend

        # 所有元素均具备合法字符串 id 时先跨入参去重（保留最后一次），防止长度重排颠倒新旧版本（#776）
        collapsed_dups = 0
        planning_notes = note_list
        if len(note_list) > 1 and all(isinstance(getattr(n, "id", None), str) for n in note_list):
            deduped_all = _dedupe_batch_notes(note_list)
            collapsed_dups = len(note_list) - len(deduped_all)
            planning_notes = deduped_all

        backend_for_budget = self._resolve_backend()
        budget = _resolve_backend_encode_budget(backend_for_budget, size)
        planned_groups = plan_length_bucketed_batches(planning_notes, _safe_note_text_len, budget)
        chunks = [[item for _, item in group] for group in planned_groups]
        processed = 0

        for chunk_idx, raw_batch in enumerate(chunks):
            chunk_advance = len(raw_batch) + (collapsed_dups if chunk_idx == len(chunks) - 1 else 0)
            try:
                deduped = _dedupe_batch_notes(raw_batch)
                ids, documents, titles, contents, metadatas = _build_batch_payload(deduped)
            except Exception as exc:
                logger.warning(
                    "Batch payload build failed for %d note(s), falling back to single writes: %s",
                    len(raw_batch),
                    exc,
                )
                aborted = self._fallback_write_single_batch(
                    raw_batch, skip_delete=skip_delete, result=result
                )
                processed += chunk_advance
                if on_batch_done is not None:
                    on_batch_done(processed, total)
                if aborted:
                    for rem_chunk in chunks[chunk_idx + 1 :]:
                        for rem in rem_chunk:
                            rem_id = getattr(rem, "id", "<unknown>")
                            result.failed.append(
                                {"id": str(rem_id), "error": result.aborted_reason or ""}
                            )
                    break
                continue

            try:
                # 1. 先批量编码：#519 依赖缺失在触碰集合前抛 EmbedDependencyMissingError
                backend = self._resolve_backend()
                raw_embeddings = encode_documents_with_backend(
                    backend,
                    documents,
                    batch_size=min(size, len(deduped)),
                    titles=titles,
                    contents=contents,
                )
                embeddings = _normalize_batch_embeddings(raw_embeddings, len(deduped))

                collection = self._get_or_init_collection()
                count_before = self._safe_collection_count(collection)

                # 2. 写入前校验索引模型指纹（#718）：失配为全局确定性错误，立即止损
                fp_warning = self._check_index_fingerprint(
                    backend,
                    observed_dim=len(embeddings[0]),
                    collection_count=count_before,
                )
                if fp_warning:
                    logger.error(
                        "Embedding fingerprint mismatch for batch (%d notes): %s",
                        len(deduped),
                        fp_warning,
                    )
                    self.last_dimension_warning = fp_warning
                    result.aborted_reason = fp_warning
                    for n in deduped:
                        result.failed.append({"id": n.id, "error": fp_warning})
                    for rem_chunk in chunks[chunk_idx + 1 :]:
                        for rem in rem_chunk:
                            rem_id = getattr(rem, "id", "<unknown>")
                            result.failed.append({"id": str(rem_id), "error": fp_warning})
                    processed += chunk_advance
                    if on_batch_done is not None:
                        on_batch_done(processed, total)
                    break

                # 3. 批量写入 ChromaDB（原生 upsert，无需前置 delete）
                self._write_collection_batch(
                    collection,
                    ids=ids,
                    documents=documents,
                    embeddings=embeddings,
                    metadatas=metadatas,
                    skip_delete=skip_delete,
                )

                # 4. 空集合首批写入成功后覆写初始模型指纹（#718）
                if count_before == 0:
                    self._record_initial_fingerprint(backend, observed_dim=len(embeddings[0]))

                result.succeeded_ids.extend(ids)
                logger.debug("Batch upserted %d notes to vector store", len(ids))

            except EmbedDependencyMissingError as e:
                self.last_embed_warning = str(e)
                raise
            except Exception as e:
                error_msg = str(e)
                warning = self._dimension_warning_text(error_msg)
                if warning:
                    logger.error(
                        "Batch embedding dim mismatch (%d notes): %s", len(deduped), error_msg
                    )
                    self.last_dimension_warning = warning
                    result.aborted_reason = warning
                    for n in deduped:
                        result.failed.append({"id": n.id, "error": warning})
                    for rem_chunk in chunks[chunk_idx + 1 :]:
                        for rem in rem_chunk:
                            rem_id = getattr(rem, "id", "<unknown>")
                            result.failed.append({"id": str(rem_id), "error": warning})
                    processed += chunk_advance
                    if on_batch_done is not None:
                        on_batch_done(processed, total)
                    break

                if len(deduped) == 1 and isinstance(e, DaemonEncodeError):
                    # 单篇在 daemon 上已明确失败（如 507 cuda_oom），直接记录失败，避免重复触发同一次单篇 OOM
                    logger.error("Single note %s failed on daemon: %s", deduped[0].id, error_msg)
                    result.failed.append({"id": deduped[0].id, "error": error_msg})
                    processed += chunk_advance
                    if on_batch_done is not None:
                        on_batch_done(processed, total)
                    continue

                logger.warning(
                    "Batch write failed for %d note(s) (%s), falling back to single writes",
                    len(deduped),
                    error_msg,
                )
                aborted = self._fallback_write_single_batch(
                    deduped, skip_delete=skip_delete, result=result
                )
                processed += chunk_advance
                if on_batch_done is not None:
                    on_batch_done(processed, total)
                if aborted:
                    for rem_chunk in chunks[chunk_idx + 1 :]:
                        for rem in rem_chunk:
                            rem_id = getattr(rem, "id", "<unknown>")
                            result.failed.append(
                                {"id": str(rem_id), "error": result.aborted_reason or ""}
                            )
                    break
                continue

            processed += chunk_advance
            if on_batch_done is not None:
                on_batch_done(processed, total)

        return result

    def add_notes_batch(
        self,
        notes: Sequence[Note],
        batch_size: int = DEFAULT_VECTOR_BATCH_SIZE,
        *,
        skip_delete: bool = False,
        on_batch_done: Optional[Callable[[int, int], None]] = None,
    ) -> int:
        """批量编码并 upsert 笔记到向量存储，返回成功写入篇数（#691）。

        同时满足 eval/_bench_worker.py 的 ``add_notes_batch(notes) -> int`` 契约。
        """
        result = self.upsert_notes_batch(
            notes,
            batch_size=batch_size,
            skip_delete=skip_delete,
            on_batch_done=on_batch_done,
        )
        return len(result.succeeded_ids)

    def update_note_filepath(self, note_id: str, new_filepath: str) -> bool:
        """仅更新向量元数据中的 filepath，不重算 embedding（挂载库 R100 重命名用，#536）。"""
        if self.collection is None:
            self.init()

        try:
            collection = self.collection
            assert collection is not None
            existing = collection.get(ids=[note_id], include=["metadatas"])
            ids = existing.get("ids") or []
            metadatas = existing.get("metadatas") or []
            if not ids or not metadatas:
                return False
            updated_meta = dict(metadatas[0] or {})
            updated_meta["filepath"] = str(new_filepath)
            collection.update(ids=[note_id], metadatas=[updated_meta])
            return True
        except Exception as e:
            logger.warning(f"Failed to update filepath metadata for {note_id}: {e}")
            return False

    def update_notes_metadata_batch(
        self,
        notes: Sequence[Note],
        batch_size: int = DEFAULT_VECTOR_BATCH_SIZE,
    ) -> bool:
        """仅更新未变更向量的 metadata（如 tags/type/filepath 漂移），不重算 embedding（#693）。

        空序列直接返回 True；底层集合缺少 update 方法或执行异常时返回 False 供调用方回退重算。
        """
        size = _validate_batch_size(batch_size)
        note_list = list(notes)
        if not note_list:
            return True

        if self.collection is None:
            self.init()

        collection = self.collection
        assert collection is not None
        update_fn = getattr(collection, "update", None)
        if not callable(update_fn):
            return False

        try:
            for raw_batch in _chunk_items(note_list, size):
                deduped = _dedupe_batch_notes(raw_batch)
                ids = [n.id for n in deduped]
                metadatas = [_build_note_metadata(n) for n in deduped]
                update_fn(ids=ids, metadatas=metadatas)
            return True
        except Exception as e:
            logger.warning("Batch metadata update failed (%d notes): %s", len(note_list), e)
            return False

    def get_all_metadatas(self, *, strict: bool = True) -> Dict[str, Dict[str, Any]]:
        """读取集合内全部笔记 ID 对应的 metadata 字典（#693 增量重建用）。

        单行 None metadata 规整为空字典 ``{}``；当集合不可读、非空 ids 缺 metadatas 或长度不一致时，
        ``strict=True`` 抛 ``VectorStoreReadError`` 触发上层 fail-closed 全量兜底。
        """
        if self.collection is None:
            self.init()

        try:
            collection = self.collection
            assert collection is not None
            result = collection.get(include=["metadatas"])
            if not isinstance(result, dict):
                raise VectorStoreReadError(
                    f"Unexpected collection.get result type: {type(result).__name__}"
                )
            raw_ids = result.get("ids")
            ids = list(raw_ids) if raw_ids is not None else []
            if not ids:
                return {}
            raw_metas = result.get("metadatas")
            if raw_metas is None or len(raw_metas) != len(ids):
                got_len = 0 if raw_metas is None else len(raw_metas)
                raise VectorStoreReadError(
                    f"Corrupt metadata response: ids={len(ids)}, metadatas={got_len}"
                )
            mapped: Dict[str, Dict[str, Any]] = {}
            for nid, meta in zip(ids, raw_metas):
                if meta is None:
                    mapped[str(nid)] = {}
                elif isinstance(meta, dict):
                    mapped[str(nid)] = dict(meta)
                else:
                    raise VectorStoreReadError(
                        f"Invalid metadata entry for note {nid}: {type(meta).__name__}"
                    )
            return mapped
        except VectorStoreReadError:
            if strict:
                raise
            return {}
        except Exception as e:
            if strict:
                raise VectorStoreReadError(f"Failed to read vector metadatas: {e}") from e
            logger.error(f"Failed to read vector metadatas: {e}")
            return {}

    def peek_dimension(self, *, strict: bool = True) -> Optional[int]:
        """探测集合首条向量的真实维度并检验集合健康可读（#693）。

        - 空集合返回 ``None``；
        - 非空集合返回正整数维度；若 peek 异常、缺 embeddings 或维度非法，
          ``strict=True`` 抛 ``VectorStoreReadError``。
        """
        if self.collection is None:
            self.init()

        try:
            collection = self.collection
            assert collection is not None
            peek_fn = getattr(collection, "peek", None)
            if not callable(peek_fn):
                raise VectorStoreReadError("Collection does not support peek()")
            res = peek_fn(limit=1)
            if not isinstance(res, dict):
                raise VectorStoreReadError(
                    f"Unexpected collection.peek result type: {type(res).__name__}"
                )
            raw_ids = res.get("ids")
            ids = list(raw_ids) if raw_ids is not None else []
            if not ids:
                return None
            embeddings = res.get("embeddings")
            if embeddings is None or len(embeddings) == 0:
                raise VectorStoreReadError("Collection peek returned ids without embeddings")
            first_vec = embeddings[0]
            dim = len(first_vec)
            if isinstance(dim, bool) or not isinstance(dim, int) or dim <= 0:
                raise VectorStoreReadError(f"Invalid vector dimension from peek: {dim!r}")
            return dim
        except VectorStoreReadError:
            if strict:
                raise
            return None
        except Exception as e:
            if strict:
                raise VectorStoreReadError(f"Failed to peek vector dimension: {e}") from e
            logger.error(f"Failed to peek vector dimension: {e}")
            return None

    def get_all_ids(self, strict: bool = False) -> List[str]:
        """获取所有索引的笔记 ID。

        Args:
            strict: True 时读取失败直接上抛（verify 对账用 fail-closed）；
                False（默认）保持历史语义：记日志并返回空列表。
        """
        if self.collection is None:
            self.init()

        try:
            # 获取所有数据
            collection = self.collection
            assert collection is not None
            result = collection.get(include=[])
            return result.get("ids") or []
        except Exception as e:
            if strict:
                raise
            logger.error(f"Failed to get all IDs: {e}")
            return []

    def get_vector_norms(
        self, batch_size: int = 512, *, strict: bool = True
    ) -> Tuple[List[str], List[float]]:
        """分块只读计算向量库中所有向量的 L2 范数（#731）。

        先拉取全量 ID，再按 ``batch_size`` 分批读取 ``embeddings`` 并逐批求
        ``float64`` 范数，控制大库峰值内存并保留 ``NaN``/``Inf`` 供上层检出。

        Args:
            batch_size: 单次 ``collection.get`` 读取的向量数，须 ``>= 1``。
            strict: ``True`` 时读取失败或向量结构损坏直接上抛（verify 用 fail-closed）；
                ``False`` 时记录错误并返回已收集结果或空列表。
        """
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")

        all_ids = self.get_all_ids(strict=strict)
        if not all_ids or self.collection is None:
            return [], []

        collection = self.collection
        norm_ids: List[str] = []
        norms: List[float] = []
        try:
            for start in range(0, len(all_ids), batch_size):
                batch_ids = all_ids[start : start + batch_size]
                result = collection.get(ids=batch_ids, include=["embeddings"])
                chunk_ids = list(result.get("ids") or [])
                raw_embeddings = result.get("embeddings")
                if not chunk_ids:
                    continue
                if raw_embeddings is None or len(raw_embeddings) != len(chunk_ids):
                    raise VectorStoreReadError(
                        "Corrupt vector batch: "
                        f"ids={len(chunk_ids)}, "
                        f"embeddings={0 if raw_embeddings is None else len(raw_embeddings)}"
                    )
                try:
                    arr = np.asarray(raw_embeddings, dtype=np.float64)
                except (TypeError, ValueError) as exc:
                    raise VectorStoreReadError(f"Invalid vector embeddings: {exc}") from exc
                if arr.ndim != 2 or arr.shape[0] != len(chunk_ids) or arr.shape[1] == 0:
                    raise VectorStoreReadError(
                        f"Invalid vector batch shape: ids={len(chunk_ids)}, shape={arr.shape}"
                    )
                chunk_norms = np.linalg.norm(arr, axis=1)
                norm_ids.extend(chunk_ids)
                norms.extend(float(v) for v in chunk_norms.tolist())
            return norm_ids, norms
        except Exception as e:
            if strict:
                raise
            logger.error(f"Failed to compute vector norms: {e}")
            return [], []

    def _recursive_file_manifest(self) -> Tuple[Tuple[str, int, int], ...]:
        """读取数据库目录的递归文件清单，用于检测复制期间的变化。"""
        entries = []
        for path in self.persist_directory.rglob("*"):
            if not path.is_file():
                continue
            stat = path.stat()
            entries.append(
                (
                    path.relative_to(self.persist_directory).as_posix(),
                    stat.st_size,
                    stat.st_mtime_ns,
                )
            )
        return tuple(sorted(entries))

    def _discard_read_only_snapshot(self) -> None:
        """关闭自有只读快照客户端并有限重试删除临时目录。"""
        client = self.client
        tempdir = self._read_only_tempdir
        owns_client = self._owns_read_only_client
        self.collection = None

        close_error: Optional[BaseException] = None
        base_exception: Optional[BaseException] = None
        if owns_client:
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as exc:
                    close_error = exc
                except BaseException as exc:
                    base_exception = exc

        self.client = None if owns_client else client
        self._owns_read_only_client = False
        self._read_only_snapshot = None
        self._read_only_tempdir = None

        cleanup_error: Optional[BaseException] = None
        if tempdir is not None:
            for _attempt in range(_READ_ONLY_CLEANUP_ATTEMPTS):
                try:
                    tempdir.cleanup()
                    cleanup_error = None
                    break
                except (OSError, RuntimeError) as exc:
                    cleanup_error = exc
                except Exception as exc:
                    cleanup_error = exc
                    break
                except BaseException as exc:
                    base_exception = exc
                    break

        if base_exception is not None:
            raise base_exception

        if close_error is not None or cleanup_error is not None:
            errors = []
            if close_error is not None:
                errors.append(f"client.close() 失败：{close_error}")
            if cleanup_error is not None:
                errors.append(f"临时目录清理失败：{cleanup_error}")
            message = (
                "无法释放向量库只读快照资源（可能有 daemon/indexer 持有文件），"
                f"请稍后重试：{'; '.join(errors)}"
            )
            error = close_error if close_error is not None else cleanup_error
            assert error is not None
            raise VectorStoreReadError(message) from error

    def _create_consistent_snapshot(self) -> Path:
        """在复制前后清单稳定时返回只读快照，否则有限重试。"""
        last_error: Optional[BaseException] = None
        for _attempt in range(_READ_ONLY_SNAPSHOT_ATTEMPTS):
            self._discard_read_only_snapshot()
            self._read_only_tempdir = tempfile.TemporaryDirectory(prefix="jfox-moc-chroma-")
            snapshot = Path(self._read_only_tempdir.name) / "chroma_db"
            try:
                manifest_before = self._recursive_file_manifest()
                shutil.copytree(self.persist_directory, snapshot)
                manifest_after = self._recursive_file_manifest()
                if manifest_before != manifest_after:
                    last_error = RuntimeError("数据库文件清单在复制期间发生变化")
                    continue
                self._read_only_snapshot = snapshot
                return snapshot
            except (OSError, RuntimeError) as exc:
                last_error = exc

        self._discard_read_only_snapshot()
        raise VectorStoreReadError(
            f"无法为 {self.persist_directory} 创建一致的向量库只读快照：{last_error}。"
            "可能有 daemon/indexer 正在写入，请稍后重试。"
        ) from last_error

    def _get_existing_collection(self):
        """通过只读快照打开现有 Chroma 集合，不创建或修改原始数据库。"""
        if self.collection is not None:
            return self.collection
        database_path = self.persist_directory / "chroma.sqlite3"
        if not database_path.is_file():
            raise VectorStoreReadError(f"Vector database does not exist: {database_path}")
        try:
            if self.client is None:
                # Chroma 即使只读集合也会写 SQLite，因此只打开清单稳定的快照。
                snapshot = self._create_consistent_snapshot()
                self.client = chromadb.PersistentClient(
                    path=str(snapshot),
                    settings=Settings(anonymized_telemetry=False, allow_reset=True),
                )
                self._owns_read_only_client = True
            self.collection = self.client.get_collection(name="notes")
            return self.collection
        except VectorStoreReadError:
            raise
        except Exception as exc:
            read_error = VectorStoreReadError(
                f"Unable to read vector collection at {self.persist_directory}: {exc}"
            )
            if self._owns_read_only_client or self._read_only_tempdir is not None:
                try:
                    self._discard_read_only_snapshot()
                except VectorStoreReadError as cleanup_error:
                    raise VectorStoreReadError(f"{read_error}; {cleanup_error}") from read_error
            else:
                self.collection = None
            raise read_error from exc

    def get_all_embeddings(
        self, note_type: Optional[str] = None
    ) -> Tuple[List[str], List[Optional[Dict[str, Any]]], np.ndarray]:
        """通过严格不创建数据的读取路径返回已存向量。"""
        collection = self._get_existing_collection()
        owns_snapshot = self._owns_read_only_client
        kwargs: Dict[str, Any] = {"include": ["embeddings", "metadatas"]}
        if note_type is not None:
            kwargs["where"] = {"type": note_type}

        primary_error: Optional[VectorStoreReadError] = None
        cleanup_error: Optional[VectorStoreReadError] = None
        values: Optional[Tuple[List[str], List[Optional[Dict[str, Any]]], np.ndarray]] = None
        try:
            try:
                result = collection.get(**kwargs)
                ids = copy.deepcopy(list(result.get("ids") or []))
                metadatas = copy.deepcopy(list(result.get("metadatas") or []))
                raw_embeddings = result.get("embeddings")
                if raw_embeddings is None or len(raw_embeddings) == 0:
                    embeddings = np.empty((0, 0), dtype=np.float32)
                else:
                    try:
                        embeddings = np.array(raw_embeddings, dtype=np.float32, copy=True)
                    except (TypeError, ValueError) as exc:
                        raise VectorStoreReadError(f"Invalid vector embeddings: {exc}") from exc
                values = (ids, metadatas, embeddings)
            except VectorStoreReadError as exc:
                primary_error = exc
            except Exception as exc:
                primary_error = VectorStoreReadError(f"Unable to read vector embeddings: {exc}")
        finally:
            if owns_snapshot:
                try:
                    self._discard_read_only_snapshot()
                except VectorStoreReadError as exc:
                    cleanup_error = exc

        if cleanup_error is not None:
            if primary_error is not None:
                raise VectorStoreReadError(f"{primary_error}; {cleanup_error}") from primary_error
            raise cleanup_error
        if primary_error is not None:
            raise primary_error
        assert values is not None
        return values

    def get_stats(self) -> Dict[str, Any]:
        """获取统计信息"""
        if self.collection is None:
            self.init()

        try:
            collection = self.collection
            assert collection is not None
            count = collection.count()
            return {
                "total_notes": count,
                "persist_directory": str(self.persist_directory),
            }
        except Exception as e:
            logger.error(f"Failed to get stats: {e}")
            return {"total_notes": 0, "error": str(e)}

    def clear(self) -> bool:
        """
        清空向量存储中的所有数据

        用于 index rebuild 时先清除旧数据，确保干净重建。

        Returns:
            是否成功清空
        """
        if self.collection is None:
            self.init()

        try:
            collection = self.collection
            assert collection is not None
            result = collection.get(include=[])
            ids = result.get("ids", [])
            if ids:
                collection.delete(ids=ids)
            logger.info(f"Cleared vector store ({len(ids)} notes removed)")
            return True
        except Exception as e:
            logger.error(f"Failed to clear vector store: {e}")
            return False

    def reset_collection(self) -> bool:
        """
        彻底删除并重建 collection（用于 index rebuild）

        与 clear() 不同，reset_collection() 会删除整个 collection 结构再重建，
        确保 embedding dimension 等元信息也被重置。
        适用于切换模型后需要 rebuild 的场景。

        Returns:
            是否成功重建
        """
        if self.client is None:
            self.init()

        try:
            client = self.client
            assert client is not None
            client.delete_collection("notes")
            logger.info("Deleted old collection 'notes'")
        except Exception as e:
            # 旧版 ChromaDB 抛 ValueError，1.5.x 抛 NotFoundError（均表示集合不存在）
            if isinstance(e, ValueError) or _is_collection_gone(e):
                logger.debug("Collection 'notes' did not exist, skipping delete")
            else:
                raise

        try:
            client = self.client
            assert client is not None
            self.collection = client.get_or_create_collection(
                name="notes", metadata={"hnsw:space": "cosine"}
            )
            self._invalidate_index_state_cache()
            logger.info("Recreated collection 'notes'")
            return True
        except Exception as e:
            logger.error(f"Failed to recreate collection: {e}")
            return False


# 全局向量存储实例与单例访问锁
_vector_store: Optional[VectorStore] = None
_singleton_lock = threading.Lock()


def _is_pinned_by_daemon_search(store: VectorStore) -> bool:
    """惰性检查 store 是否正被 daemon 常驻检索引擎池持有，避免误关在途句柄（#683）。"""
    holder = sys.modules.get("jfox.daemon.search_holder")
    if holder is None:
        return False
    check_fn = getattr(holder, "is_vector_store_pinned", None)
    if callable(check_fn):
        try:
            return bool(check_fn(store))
        except Exception:  # noqa: BLE001 - conservative fallback
            return False
    return False


def get_vector_store() -> VectorStore:
    """获取全局向量存储实例"""
    global _vector_store
    with _singleton_lock:
        if _vector_store is None:
            _vector_store = VectorStore()
        return _vector_store


def reset_vector_store():
    """重置全局向量存储实例（用于切换知识库时），并释放非 daemon 常驻旧实例的句柄。"""
    global _vector_store
    with _singleton_lock:
        old = _vector_store
        _vector_store = None
    if old is not None and not _is_pinned_by_daemon_search(old):
        old.close()
