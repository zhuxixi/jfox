"""
混合搜索引擎

结合 BM25 关键词搜索和语义搜索，使用 RRF (Reciprocal Rank Fusion) 融合结果。
"""

from __future__ import annotations

import logging
import sys
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from .models import NoteType, PermanentStatus

if TYPE_CHECKING:
    from .bm25_index import BM25Index
    from .config import ZKConfig
    from .note_index import NoteIndex
    from .vector_store import VectorStore

logger = logging.getLogger(__name__)


def _is_vector_store_unavailable(exc: BaseException) -> bool:
    """判定异常是否为 VectorStoreUnavailableError，且不触发 vector_store/chromadb 导入（#678）。"""
    mod_name = f"{__package__}.vector_store" if __package__ else "jfox.vector_store"
    mod = sys.modules.get(mod_name)
    if mod is None:
        return False
    err_cls = getattr(mod, "VectorStoreUnavailableError", None)
    return isinstance(err_cls, type) and isinstance(exc, err_cls)


class SearchMode(Enum):
    """搜索模式"""

    HYBRID = "hybrid"  # 混合搜索（默认）
    SEMANTIC = "semantic"  # 纯语义搜索
    KEYWORD = "keyword"  # 纯关键词搜索 (BM25)


class HybridSearchEngine:
    """
    混合搜索引擎

    结合 BM25 和语义搜索，使用 RRF 融合算法。
    支持错误回退机制。
    """

    def __init__(
        self,
        vector_store: Optional[VectorStore] = None,
        bm25_index: Optional[BM25Index] = None,
        rrf_k: int = 60,
        *,
        cfg: Optional[ZKConfig] = None,
        note_index: Optional[NoteIndex] = None,
    ):
        """
        初始化混合搜索引擎

        Args:
            vector_store: 向量存储实例，None 时在传入 cfg 时按 cfg.chroma_dir 独立构造，
                否则取全局单例
            bm25_index: BM25 索引实例。仅当为 None 时自建或自取全局单例并做一次
                stale 检查（磁盘较新则 reload，见 BM25Index.check_stale_and_reload）——
                显式传入的实例归调用方所有，不产生隐式 reload 副作用；
                stale 检查只在构造时执行一次，长驻进程需自行周期重建引擎或调用检查
            rrf_k: RRF 融合常数
            cfg: 可选的显式知识库配置（#534）。传入时引擎所有读写与笔记加载均绑定该库，
                不读取模块级全局 config 单例
            note_index: 可选的显式元数据索引（用于隔离或测试注入）
        """
        self._cfg = cfg
        self._note_index = note_index

        if vector_store is None:
            if cfg is not None:
                from .vector_store import VectorStore as VectorStoreCls

                self.vector_store = VectorStoreCls(persist_directory=cfg.chroma_dir)
            else:
                from .vector_store import get_vector_store

                self.vector_store = get_vector_store()
        else:
            self.vector_store = vector_store
        if bm25_index is None:
            if cfg is not None:
                from .bm25_index import BM25Index as BM25IndexCls

                self.bm25_index = BM25IndexCls(index_dir=cfg.zk_dir)
                self.bm25_index.check_stale_and_reload()
            else:
                from .bm25_index import get_bm25_index

                # 长驻进程（daemon）的查询路径：磁盘被别的进程写过时自动刷新单例，
                # 避免 hybrid 搜索长期基于过期快照（#391）。
                # 仅对自取单例做刷新：显式传入的实例归调用方所有，不产生隐式 reload 副作用（#396）
                self.bm25_index = get_bm25_index()
                self.bm25_index.check_stale_and_reload()
        else:
            self.bm25_index = bm25_index
        self.rrf_k = rrf_k
        # #519 轻量化安装：semantic/hybrid 路径遇组件缺失时写入，CLI 展示
        self.last_embed_warning: Optional[str] = None

        # 若 BM25 索引需要全量重建（v1 迁移回填 doc_types 或磁盘损坏自愈 #385），自动触发重建
        if self.bm25_index.needs_rebuild:
            if self.rebuild_bm25_index():
                self.bm25_index.needs_rebuild = False
            else:
                logger.warning(
                    "Failed to auto-rebuild BM25 index (migration or corruption recovery), will retry next time"
                )

    def _get_note_index(self):
        """获取当前引擎绑定的 NoteIndex。

        优先使用显式注入的 note_index；否则走 note_index.get_note_index(self._cfg)
        的多库热缓存（同进程写走 O(1) 增量同步，跨进程写走单条 mtime 校验，绝不全量扫盘）。
        """
        if self._note_index is not None:
            return self._note_index
        from .note_index import get_note_index

        if self._cfg is not None:
            return get_note_index(self._cfg)
        return get_note_index()

    @staticmethod
    def _lookup_note_meta(idx: Any, note_id: str) -> Any:
        """优先做 O(1) 单条 mtime 校验刷新（感知跨进程归档），兼容无该方法的 fake 对象。"""
        refresh_fn = getattr(idx, "refresh_note_if_stale", None)
        if callable(refresh_fn):
            return refresh_fn(note_id)
        return idx.find_by_id(note_id)

    @property
    def last_dimension_warning(self) -> Optional[str]:
        """代理向量库的维度不匹配告警（#442）。

        存在的意义是让 RemoteSearchEngine 与 HybridSearchEngine 接口兼容，
        cli.py 读取告警时不必触碰 get_vector_store()（#609）。
        """
        return getattr(self.vector_store, "last_dimension_warning", None)

    @staticmethod
    def _meta_matches_filters(
        meta_or_note: Any,
        *,
        include_archived: bool = False,
        include_deprecated: bool = False,
        subtype: Optional[str] = None,
        status: Optional[str] = None,
    ) -> bool:
        """判断 NoteMeta / Note 是否满足归档与永久笔记原型/状态过滤条件（#736）。"""
        status_norm = status.strip().lower() if isinstance(status, str) and status.strip() else None
        subtype_norm = (
            subtype.strip().lower() if isinstance(subtype, str) and subtype.strip() else None
        )

        if meta_or_note is None:
            # 索引缺失时：有显式 subtype/status 筛选则不能通过；否则保守保留（#259 契约）
            return not (subtype_norm or status_norm)

        if not include_archived and bool(getattr(meta_or_note, "archived", False)):
            return False

        note_type = getattr(meta_or_note, "type", None)
        note_status = getattr(meta_or_note, "status", None)
        note_subtype = getattr(meta_or_note, "subtype", None)
        is_deprecated = (
            note_type == NoteType.PERMANENT and note_status == PermanentStatus.DEPRECATED.value
        )

        effective_include_deprecated = (
            include_deprecated or status_norm == PermanentStatus.DEPRECATED.value
        )
        if not effective_include_deprecated and is_deprecated:
            return False

        if subtype_norm and (note_subtype or "").lower() != subtype_norm:
            return False

        if status_norm:
            if status_norm == PermanentStatus.ACTIVE.value:
                if note_type != NoteType.PERMANENT or (
                    note_status is not None and note_status != PermanentStatus.ACTIVE.value
                ):
                    return False
            elif status_norm in (
                PermanentStatus.HYPOTHESIS.value,
                PermanentStatus.DEPRECATED.value,
            ):
                if note_type != NoteType.PERMANENT or note_status != status_norm:
                    return False
            elif note_status != status_norm:
                return False

        return True

    @staticmethod
    def _enrich_result_with_meta(result: Dict[str, Any], meta_or_note: Any) -> Dict[str, Any]:
        """将永久笔记的 subtype / status / superseded_by / deprecated_reason / as_of 注入结果（#736）。"""
        if meta_or_note is None or getattr(meta_or_note, "type", None) != NoteType.PERMANENT:
            return result

        meta_dict = result.get("metadata")
        if not isinstance(meta_dict, dict):
            meta_dict = {}
            result["metadata"] = meta_dict

        subtype = getattr(meta_or_note, "subtype", None)
        if subtype:
            meta_dict["subtype"] = subtype
            result["subtype"] = subtype

        note_status = getattr(meta_or_note, "status", None)
        if note_status in (
            PermanentStatus.HYPOTHESIS.value,
            PermanentStatus.DEPRECATED.value,
        ):
            meta_dict["status"] = note_status
            result["status"] = note_status

        superseded_by = getattr(meta_or_note, "superseded_by", None)
        if superseded_by:
            meta_dict["superseded_by"] = superseded_by
            result["superseded_by"] = superseded_by

        deprecated_reason = getattr(meta_or_note, "deprecated_reason", None)
        if deprecated_reason:
            meta_dict["deprecated_reason"] = deprecated_reason
            result["deprecated_reason"] = deprecated_reason

        as_of = getattr(meta_or_note, "as_of", None)
        if as_of:
            meta_dict["as_of"] = as_of
            result["as_of"] = as_of

        return result

    @staticmethod
    def _filter_archived_results(
        results: List[Dict[str, Any]],
        include_archived: bool,
        note_index: Any = None,
        *,
        include_deprecated: bool = False,
        subtype: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """根据归档、过时、原型与状态条件过滤搜索结果，并富化永久笔记元数据（#259/#736）。"""
        if note_index is None:
            from .note_index import get_note_index

            idx = get_note_index()
        else:
            idx = note_index

        filtered = []
        for r in results:
            note_id = r.get("id") or r.get("note_id")
            if not note_id:
                continue
            meta = HybridSearchEngine._lookup_note_meta(idx, note_id)
            if not HybridSearchEngine._meta_matches_filters(
                meta,
                include_archived=include_archived,
                include_deprecated=include_deprecated,
                subtype=subtype,
                status=status,
            ):
                continue
            filtered.append(HybridSearchEngine._enrich_result_with_meta(r, meta))
        return filtered

    @staticmethod
    def _has_post_filter(
        *,
        include_archived: bool,
        include_deprecated: bool,
        subtype: Optional[str],
        status: Optional[str],
    ) -> bool:
        """是否存在需要 over-fetch 补偿的后过滤条件。"""
        status_norm = status.strip().lower() if isinstance(status, str) and status.strip() else None
        effective_include_deprecated = (
            include_deprecated or status_norm == PermanentStatus.DEPRECATED.value
        )
        return (
            not include_archived
            or not effective_include_deprecated
            or bool(subtype)
            or bool(status_norm)
        )

    def search(
        self,
        query: str,
        top_k: int = 5,
        mode: SearchMode = SearchMode.HYBRID,
        note_type: Optional[str] = None,
        tags: Optional[List[str]] = None,
        include_archived: bool = False,
        include_deprecated: bool = False,
        subtype: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        执行搜索

        Args:
            query: 搜索查询
            top_k: 返回结果数量
            mode: 搜索模式
            note_type: 笔记类型筛选
            tags: 标签筛选
            include_archived: 是否包含已归档笔记，默认排除
            include_deprecated: 是否包含已过时永久笔记，默认排除（#736）
            subtype: 永久笔记原型筛选（#736）
            status: 永久笔记状态筛选（#736）

        Returns:
            搜索结果列表
        """
        self.last_embed_warning = None
        if mode == SearchMode.SEMANTIC:
            return self._semantic_search(
                query,
                top_k,
                note_type,
                tags,
                include_archived=include_archived,
                include_deprecated=include_deprecated,
                subtype=subtype,
                status=status,
            )
        elif mode == SearchMode.KEYWORD:
            return self._keyword_search(
                query,
                top_k,
                note_type,
                tags,
                include_archived=include_archived,
                include_deprecated=include_deprecated,
                subtype=subtype,
                status=status,
            )
        else:  # HYBRID
            return self._hybrid_search(
                query,
                top_k,
                note_type,
                tags,
                include_archived=include_archived,
                include_deprecated=include_deprecated,
                subtype=subtype,
                status=status,
            )

    def _semantic_search(
        self,
        query: str,
        top_k: int,
        note_type: Optional[str] = None,
        tags: Optional[List[str]] = None,
        include_archived: bool = False,
        include_deprecated: bool = False,
        subtype: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """纯语义搜索"""
        try:
            has_filter = self._has_post_filter(
                include_archived=include_archived,
                include_deprecated=include_deprecated,
                subtype=subtype,
                status=status,
            )
            # 存在后过滤条件时需要多取一些结果，过滤后再截断
            search_k = max(top_k * 5, 20) if has_filter else top_k
            results = self.vector_store.search(
                query, top_k=search_k, note_type=note_type, tags=tags
            )
            # 添加搜索模式标记
            for r in results:
                r["search_mode"] = "semantic"
            filtered = self._filter_archived_results(
                results,
                include_archived,
                note_index=self._get_note_index(),
                include_deprecated=include_deprecated,
                subtype=subtype,
                status=status,
            )

            # 高密度过滤场景下，初次过滤结果可能不足 top_k，二次扩大检索回填
            if has_filter and len(filtered) < top_k:
                search_k = max(top_k * 10, 50)
                results = self.vector_store.search(
                    query, top_k=search_k, note_type=note_type, tags=tags
                )
                for r in results:
                    r["search_mode"] = "semantic"
                filtered = self._filter_archived_results(
                    results,
                    include_archived,
                    note_index=self._get_note_index(),
                    include_deprecated=include_deprecated,
                    subtype=subtype,
                    status=status,
                )

            return filtered[:top_k]
        except Exception as e:
            from .embedding_backend import EmbedDependencyMissingError, format_embed_hint

            if isinstance(e, EmbedDependencyMissingError):
                self.last_embed_warning = format_embed_hint("语义检索")
                return []
            if _is_vector_store_unavailable(e):
                # 索引句柄失效必须上抛，由 daemon 映射为 500 让客户端回退本地（#609 C4）
                raise
            logger.error(f"Semantic search failed: {e}")
            return []

    def _keyword_search(
        self,
        query: str,
        top_k: int,
        note_type: Optional[str] = None,
        tags: Optional[List[str]] = None,
        include_archived: bool = False,
        include_deprecated: bool = False,
        subtype: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """纯关键词搜索 (BM25)"""
        try:
            has_filter = bool(tags) or self._has_post_filter(
                include_archived=include_archived,
                include_deprecated=include_deprecated,
                subtype=subtype,
                status=status,
            )
            # 请求更多结果以补偿标签/归档/状态过滤后的数量损失（note_type 已在 BM25 层过滤）
            search_k = max(top_k * 5, 20) if has_filter else top_k
            bm25_results = self.bm25_index.search(query, top_k=search_k, note_type=note_type)

            results = self._build_keyword_results(
                bm25_results,
                tags,
                include_archived,
                include_deprecated=include_deprecated,
                subtype=subtype,
                status=status,
            )

            # 高密度过滤场景下，初次过滤结果可能不足 top_k，二次扩大检索回填
            if has_filter and len(results) < top_k:
                search_k = max(top_k * 10, 50)
                bm25_results = self.bm25_index.search(query, top_k=search_k, note_type=note_type)
                results = self._build_keyword_results(
                    bm25_results,
                    tags,
                    include_archived,
                    include_deprecated=include_deprecated,
                    subtype=subtype,
                    status=status,
                )

            return results[:top_k]
        except Exception as e:
            if _is_vector_store_unavailable(e):
                # 索引句柄失效必须上抛，由 daemon 映射为 500 让客户端回退本地（#609 C4）
                raise
            logger.error(f"Keyword search failed: {e}")
            return []

    def _load_note(self, note_id: str):
        """按引擎绑定索引/配置加载笔记；未显式绑定 cfg 时保持单参调用兼容既有 mock 测试。"""
        if self._note_index is not None:
            meta = self._lookup_note_meta(self._note_index, note_id)
            if meta is None or not getattr(meta, "filepath", None):
                return None
            filepath = Path(meta.filepath)
            if getattr(self._cfg, "readonly", False) is True:
                from .mount.filters import load_mounted_note

                return load_mounted_note(filepath)
            from . import note as note_module

            return note_module.load_note(filepath)

        from . import note as note_module

        if self._cfg is not None:
            return note_module.load_note_by_id(note_id, cfg=self._cfg)
        return note_module.load_note_by_id(note_id)

    def _build_keyword_results(
        self,
        bm25_results: List[Dict[str, Any]],
        tags: Optional[List[str]] = None,
        include_archived: bool = False,
        include_deprecated: bool = False,
        subtype: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """将 BM25 搜索结果转换为统一格式并过滤归档/过时/原型/状态/标签"""
        results = []
        for r in bm25_results:
            note = self._load_note(r["note_id"])
            if note:
                if not self._meta_matches_filters(
                    note,
                    include_archived=include_archived,
                    include_deprecated=include_deprecated,
                    subtype=subtype,
                    status=status,
                ):
                    continue
                # 如果有标签筛选，检查是否匹配所有标签
                if tags and not all(t in note.tags for t in tags):
                    continue
                item = {
                    "id": r["note_id"],
                    "document": (
                        note.content[:300] + "..." if len(note.content) > 300 else note.content
                    ),
                    "metadata": {
                        "title": note.title,
                        "type": note.type.value,
                        "tags": ",".join(note.tags),
                    },
                    "score": r["score"],
                    "search_mode": "keyword",
                }
                results.append(self._enrich_result_with_meta(item, note))
        return results

    def _hybrid_search_with_k(
        self,
        query: str,
        top_k: int,
        search_k: int,
        note_type: Optional[str] = None,
        tags: Optional[List[str]] = None,
        include_archived: bool = False,
        include_deprecated: bool = False,
        subtype: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """使用指定 search_k 执行一次混合搜索（RRF 融合）"""
        semantic_results = []
        bm25_results = []

        try:
            semantic_results = self.vector_store.search(
                query, top_k=search_k, note_type=note_type, tags=tags
            )
        except Exception as e:
            from .embedding_backend import EmbedDependencyMissingError, format_embed_hint

            if isinstance(e, EmbedDependencyMissingError):
                # #519：组件缺失 → BM25-only 融合（RRF 自然退化），写告警供 CLI 展示
                self.last_embed_warning = format_embed_hint("语义检索")
                semantic_results = []
            elif _is_vector_store_unavailable(e):
                # 索引句柄失效必须上抛，由 daemon 映射为 500 让客户端回退本地（#609 C4）
                raise
            else:
                logger.warning(f"Semantic search failed in hybrid mode: {e}")

        try:
            bm25_results = self.bm25_index.search(query, top_k=search_k, note_type=note_type)
        except Exception as e:
            logger.warning(f"BM25 search failed in hybrid mode: {e}")

        has_bm25_filter = bool(tags) or self._has_post_filter(
            include_archived=include_archived,
            include_deprecated=include_deprecated,
            subtype=subtype,
            status=status,
        )
        # 对 BM25 结果做 tags / 归档 / 状态 / 原型过滤
        bm25_notes_cache: Dict[str, Any] = {}
        if bm25_results and has_bm25_filter:
            filtered = []
            for r in bm25_results:
                note = self._load_note(r["note_id"])
                if note:
                    bm25_notes_cache[r["note_id"]] = note
                    if not self._meta_matches_filters(
                        note,
                        include_archived=include_archived,
                        include_deprecated=include_deprecated,
                        subtype=subtype,
                        status=status,
                    ):
                        continue
                    if tags and not all(t in note.tags for t in tags):
                        continue
                    filtered.append(r)
            bm25_results = filtered

        # 如果一种搜索失败，回退到另一种
        if not semantic_results and not bm25_results:
            return []
        elif not semantic_results:
            return self._keyword_search(
                query,
                top_k,
                note_type,
                tags,
                include_archived=include_archived,
                include_deprecated=include_deprecated,
                subtype=subtype,
                status=status,
            )
        elif not bm25_results:
            filtered = self._filter_archived_results(
                semantic_results,
                include_archived,
                note_index=self._get_note_index(),
                include_deprecated=include_deprecated,
                subtype=subtype,
                status=status,
            )
            for r in filtered[:top_k]:
                r["search_mode"] = "semantic"
            return filtered[:top_k]

        # RRF 融合
        fused_scores: Dict[str, float] = {}
        result_data: Dict[str, Dict] = {}

        # 处理语义搜索结果
        for rank, result in enumerate(semantic_results, start=1):
            note_id = result.get("id")
            if note_id:
                fused_scores[note_id] = fused_scores.get(note_id, 0) + 1 / (self.rrf_k + rank)
                result_data[note_id] = result

        # 处理 BM25 搜索结果
        for rank, result in enumerate(bm25_results, start=1):
            note_id = result.get("note_id")
            if note_id:
                fused_scores[note_id] = fused_scores.get(note_id, 0) + 1 / (self.rrf_k + rank)
                # 如果没有语义搜索结果，使用 BM25 的数据
                if note_id not in result_data:
                    note = bm25_notes_cache.get(note_id)
                    if note is None:
                        note = self._load_note(note_id)
                    if note:
                        result_data[note_id] = {
                            "id": note_id,
                            "document": (
                                note.content[:300] + "..."
                                if len(note.content) > 300
                                else note.content
                            ),
                            "metadata": {
                                "title": note.title,
                                "type": note.type.value,
                                "tags": ",".join(note.tags),
                            },
                        }

        # 排序并按归档/过时/原型/状态过滤后返回 top_k
        sorted_ids = sorted(fused_scores.keys(), key=lambda x: fused_scores[x], reverse=True)

        idx = self._get_note_index()
        results = []
        for note_id in sorted_ids:
            meta = self._lookup_note_meta(idx, note_id)
            if meta is None and note_id in bm25_notes_cache:
                meta = bm25_notes_cache[note_id]
            if not self._meta_matches_filters(
                meta,
                include_archived=include_archived,
                include_deprecated=include_deprecated,
                subtype=subtype,
                status=status,
            ):
                continue
            data = result_data.get(note_id, {})
            data["score"] = fused_scores[note_id]
            data["search_mode"] = "hybrid"
            self._enrich_result_with_meta(data, meta)
            results.append(data)
            if len(results) >= top_k:
                break

        return results

    def _hybrid_search(
        self,
        query: str,
        top_k: int,
        note_type: Optional[str] = None,
        tags: Optional[List[str]] = None,
        include_archived: bool = False,
        include_deprecated: bool = False,
        subtype: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        混合搜索：RRF 融合

        公式: score = Σ 1 / (k + rank)
        """
        has_filter = self._has_post_filter(
            include_archived=include_archived,
            include_deprecated=include_deprecated,
            subtype=subtype,
            status=status,
        )
        if not has_filter:
            search_k = max(top_k * 2, 10)
            return self._hybrid_search_with_k(
                query,
                top_k,
                search_k,
                note_type,
                tags,
                include_archived,
                include_deprecated=include_deprecated,
                subtype=subtype,
                status=status,
            )

        # 存在后过滤条件时，先按 5 倍 over-fetch；结果不足则二次扩大到 10 倍
        search_k = max(top_k * 5, 20)
        results = self._hybrid_search_with_k(
            query,
            top_k,
            search_k,
            note_type,
            tags,
            include_archived,
            include_deprecated=include_deprecated,
            subtype=subtype,
            status=status,
        )
        if len(results) < top_k:
            search_k = max(top_k * 10, 50)
            results = self._hybrid_search_with_k(
                query,
                top_k,
                search_k,
                note_type,
                tags,
                include_archived,
                include_deprecated=include_deprecated,
                subtype=subtype,
                status=status,
            )
        return results

    def rebuild_bm25_index(self) -> bool:
        """
        重建 BM25 索引

        Returns:
            是否成功重建
        """
        try:
            from . import note as note_module

            # 重建时包含归档与过时笔记且不设硬上限（#563/#736），搜索时再通过状态过滤
            if self._cfg is not None:
                notes = note_module.list_notes(
                    limit=None, cfg=self._cfg, include_archived=True, include_deprecated=True
                )
            else:
                notes = note_module.list_notes(
                    limit=None, include_archived=True, include_deprecated=True
                )
            return self.bm25_index.rebuild_from_notes(notes)
        except Exception as e:
            logger.error(f"Failed to rebuild BM25 index: {e}")
            return False


# 全局搜索引擎实例
_search_engine: Optional[HybridSearchEngine] = None


def _probe_daemon_alive() -> bool:
    """对 PID 文件发现的 daemon URL 做一次 200ms 健康探测（#609）。

    复用 _get_daemon_url() 而非发明第二个地址解析器
    （避免 #600 双语义陷阱）。绝不抛异常。
    """
    try:
        from urllib.parse import urlparse

        from .daemon import DEFAULT_HOST, DEFAULT_PORT
        from .daemon.process import _get_daemon_url, _http_health_check

        parsed = urlparse(_get_daemon_url())
        host = parsed.hostname or DEFAULT_HOST
        port = parsed.port or DEFAULT_PORT
        return _http_health_check(host, port, timeout=0.2) is not None
    except Exception:  # noqa: BLE001
        return False


def get_search_engine():
    """返回当前知识库的搜索引擎（#609）。

    多态：daemon 为同一知识库持有常驻引擎时返回 RemoteSearchEngine，
    否则返回本地 HybridSearchEngine。两者都暴露
    search() 与 last_embed_warning / last_dimension_warning，
    所有调用方保持不变。
    """
    global _search_engine
    if _search_engine is not None:
        return _search_engine

    import os

    from .search_remote import RemoteSearchEngine, should_use_daemon_search

    in_daemon = bool(os.environ.get("JFOX_DAEMON_PROCESS"))
    forced_local = bool(os.environ.get("JFOX_SEARCH_LOCAL"))
    daemon_alive = False if (in_daemon or forced_local) else _probe_daemon_alive()

    if should_use_daemon_search(
        in_daemon=in_daemon, forced_local=forced_local, daemon_alive=daemon_alive
    ):
        logger.info("使用 daemon 常驻检索引擎")
        _search_engine = RemoteSearchEngine()
    else:
        _search_engine = HybridSearchEngine()
    return _search_engine


def create_search_engine_for_kb(
    kb_path: Path,
    rrf_k: int = 60,
    *,
    shared_singletons: bool = False,
    kb_cfg: Optional[ZKConfig] = None,
    vector_store: Optional[Any] = None,
    bm25_index: Optional[BM25Index] = None,
    note_index: Optional[NoteIndex] = None,
) -> HybridSearchEngine:
    """为指定知识库路径或显式 ZKConfig 构造独立的 HybridSearchEngine（#534 / #536 / #452）。

    Args:
        kb_path: 目标知识库根目录
        rrf_k: RRF 融合常数
        shared_singletons: True 时在当前全局 config.base_dir 与目标库一致且未显式注入组件
            的前提下复用全局 VectorStore / BM25Index 单例，避免双 PersistentClient；
            若不一致则安全回退独立构造分支以防静默串库。
        kb_cfg: 可选的预构建 ZKConfig（如只读挂载库或隔离评测目录，其 zk_dir 指向
            独立缓存目录而 notes_dir 指向只读源目录）。
        vector_store: 可选的显式向量存储实例（或禁用哨兵），传入时不触发默认构造。
        bm25_index: 可选的显式 BM25Index 实例。
        note_index: 可选的显式 NoteIndex 实例（隔离评测时避免触碰全局索引缓存）。
    """
    from .config import ZKConfig, config

    resolved_cfg = kb_cfg if kb_cfg is not None else ZKConfig.for_kb(kb_path)
    has_injected = vector_store is not None or bm25_index is not None or note_index is not None
    if shared_singletons and not resolved_cfg.readonly and not has_injected:
        try:
            same_kb = Path(config.base_dir).resolve() == Path(resolved_cfg.base_dir).resolve()
        except OSError:
            same_kb = False
        if same_kb:
            from .bm25_index import get_bm25_index
            from .vector_store import get_vector_store

            bm25 = get_bm25_index()
            bm25.check_stale_and_reload()
            return HybridSearchEngine(
                vector_store=get_vector_store(),
                bm25_index=bm25,
                rrf_k=rrf_k,
                cfg=resolved_cfg,
            )
    return HybridSearchEngine(
        vector_store=vector_store,
        bm25_index=bm25_index,
        rrf_k=rrf_k,
        cfg=resolved_cfg,
        note_index=note_index,
    )


def reset_search_engine():
    """重置全局搜索引擎实例（用于切换知识库时）"""
    global _search_engine
    _search_engine = None
