"""ChromaDB 向量存储封装"""

import copy
import logging
import re
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import chromadb
import numpy as np
from chromadb.config import Settings

from .config import config
from .embedding_backend import EmbedDependencyMissingError, is_embedding_service_available
from .models import Note

logger = logging.getLogger(__name__)

# 活跃数据库快照只做有限次尝试，避免写入持续进行时长时间阻塞命令。
_READ_ONLY_SNAPSHOT_ATTEMPTS = 3
_READ_ONLY_CLEANUP_ATTEMPTS = 3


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

    def __init__(self, persist_directory: Optional[Path] = None):
        if persist_directory is None:
            persist_directory = config.chroma_dir

        self.persist_directory = persist_directory
        self.client: Any = None
        self.collection: Any = None
        self._read_only_tempdir: Optional[tempfile.TemporaryDirectory[str]] = None
        self._read_only_snapshot: Optional[Path] = None
        self._owns_read_only_client = False
        self._reopen_lock = threading.RLock()
        self._handle_generation: int = 0
        # Surfaced dimension-mismatch warning for CLI display (#442).
        # Set by add_note()/search() when ChromaDB reports dim mismatch;
        # CLI add/search commands print it after their main work.
        self.last_dimension_warning: Optional[str] = None
        # #519 轻量化安装：语义组件缺失时由 add_note/search 设置，CLI 展示
        self.last_embed_warning: Optional[str] = None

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

    def add_note(self, note: Note) -> bool:
        """添加笔记到向量存储"""
        if self.collection is None:
            self.init()

        try:
            # 准备文档内容
            document = f"{note.title}\n{note.content}"

            # 获取 embedding（文档编码路径）
            from .embedding_backend import encode_document_with_backend, get_backend

            backend = get_backend()
            embedding = encode_document_with_backend(
                backend, document, title=note.title, content=note.content
            ).tolist()

            # 添加到 ChromaDB
            collection = self.collection
            assert collection is not None
            collection.add(
                ids=[note.id],
                documents=[document],
                embeddings=[embedding],
                metadatas=[
                    {
                        "title": note.title,
                        "type": note.type.value,
                        "filepath": str(note.filepath),
                        "tags": ",".join(note.tags),
                    }
                ],
            )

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

    def search(
        self,
        query: str,
        top_k: int = 5,
        note_type: Optional[str] = None,
        tags: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """语义搜索"""
        collection = self._get_or_init_collection()

        try:
            # 获取查询向量（非对称查询编码路径）
            from .embedding_backend import encode_query_with_backend, get_backend

            backend = get_backend()
            query_embedding = encode_query_with_backend(backend, query).tolist()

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
        """添加或更新笔记（如果已存在则更新）"""
        # #519 不变量：编码成功前不得删除既有行。服务不可用时直接走 add_note
        # （它会抛 EmbedDependencyMissingError 且不产生任何删除副作用）。
        if not is_embedding_service_available():
            return self.add_note(note)
        # 先尝试删除旧的（如果存在）
        try:
            collection = self.collection
            assert collection is not None
            collection.delete(ids=[note.id])
        except Exception:
            pass  # 可能不存在，忽略错误

        # 添加新的
        return self.add_note(note)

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
