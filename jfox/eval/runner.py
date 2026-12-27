"""隔离检索评测运行器（#452，供 scripts/eval_retrieval.py 与后续 #719 共同复用）。

隔离保证：
- 临时 BM25 与 ChromaDB 索引一律构建在 TemporaryDirectory 内，绝不写入冻结语料目录与生产 ~/.zettelkasten；
- 笔记按 note.id 字典序排序入库，消除跨平台文件系统顺序差异，保证同一快照重复评测结果完全一致；
- mode="keyword" 时零导入 ChromaDB / embedding_backend，可在无 [embed] 精简环境中直接运行。
"""

from __future__ import annotations

import logging
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .golden import GoldenSet, compute_golden_sha256, validate_golden_set
from .metrics import EvalSummary, aggregate_eval_results, evaluate_query
from .snapshot import CorpusManifest, compute_corpus_manifest

logger = logging.getLogger(__name__)

VALID_EVAL_MODES: Tuple[str, ...] = ("hybrid", "semantic", "keyword", "all")


class _DisabledVectorStore:
    """mode='keyword' 专用禁用哨兵，避免构造 HybridSearchEngine 时触发 chromadb 导入（#452）。"""

    last_dimension_warning: Optional[str] = None
    last_embed_warning: Optional[str] = None

    def search(self, *args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
        return []


@dataclass(frozen=True)
class EvalReport:
    """一次完整评测运行的不可变报告对象。"""

    mode: str
    top_k: int
    rrf_k: int
    distance_threshold: float
    generated_at: str
    golden_sha256: str
    golden_query_count: int
    corpus_id: Optional[str]
    corpus_sha256: Optional[str]
    corpus_note_count: Optional[int]
    modes: Mapping[str, EvalSummary]
    warnings: Tuple[str, ...] = ()
    runtime_model: Optional[str] = None
    runtime_fingerprint: Optional[str] = None
    runtime_dimension: Optional[int] = None
    runtime_source: Optional[str] = None
    extra_meta: Mapping[str, Any] = field(default_factory=dict)

    @property
    def primary_summary(self) -> EvalSummary:
        if self.mode in self.modes:
            return self.modes[self.mode]
        if "hybrid" in self.modes:
            return self.modes["hybrid"]
        return next(iter(self.modes.values()))


def _resolve_target_modes(mode: str) -> Tuple[str, ...]:
    norm = mode.strip().lower()
    if norm not in VALID_EVAL_MODES:
        raise ValueError(f"不支持的评测模式 {mode!r}，仅允许: {', '.join(VALID_EVAL_MODES)}")
    if norm == "all":
        return ("hybrid", "semantic", "keyword")
    return (norm,)


def _evaluate_with_search_fn(
    golden: GoldenSet,
    target_modes: Sequence[str],
    search_fn: Callable[[str, int, str], Sequence[Mapping[str, Any]]],
    *,
    top_k: int,
    distance_threshold: float,
) -> Dict[str, EvalSummary]:
    summaries: Dict[str, EvalSummary] = {}
    for m in target_modes:
        per_query = [
            evaluate_query(
                q,
                search_fn(q.query, top_k, m),
                k=top_k,
                distance_threshold=distance_threshold,
            )
            for q in golden.queries
        ]
        summaries[m] = aggregate_eval_results(per_query, distance_threshold=distance_threshold)
    return summaries


def run_retrieval_eval(
    golden: GoldenSet,
    *,
    corpus_dir: Optional[Path] = None,
    mode: str = "hybrid",
    top_k: int = 10,
    rrf_k: int = 60,
    include_archived: bool = False,
    distance_threshold: float = 0.45,
    strict_corpus: bool = False,
    engine: Any = None,
    search_fn: Optional[Callable[[str, int, str], Sequence[Mapping[str, Any]]]] = None,
    backend: Any = None,
) -> EvalReport:
    """执行确定性隔离检索评测并返回 EvalReport。

    优先级：
    1. 显式传入 search_fn(query, top_k, mode) → 直接执行（零磁盘 IO，供离线单测）；
    2. 显式传入 engine（具备 search(query, top_k, mode, include_archived)）→ 直接执行；
    3. 基于冻结语料目录在 TemporaryDirectory 内构建隔离 BM25 +（按需）ChromaDB 索引并执行。
    """
    if top_k <= 0:
        raise ValueError(f"top_k 必须为正整数，收到 {top_k}")
    target_modes = _resolve_target_modes(mode)
    warnings: List[str] = []

    val_res = validate_golden_set(golden)
    if not val_res.ok:
        raise ValueError("golden set 校验失败: " + "; ".join(val_res.errors))
    warnings.extend(val_res.warnings)

    golden_sha = compute_golden_sha256(golden)
    manifest: Optional[CorpusManifest] = None
    runtime_model: Optional[str] = None
    runtime_fp: Optional[str] = None
    runtime_dim: Optional[int] = None
    runtime_source: Optional[str] = None

    if search_fn is not None:
        summaries = _evaluate_with_search_fn(
            golden,
            target_modes,
            search_fn,
            top_k=top_k,
            distance_threshold=distance_threshold,
        )
        return EvalReport(
            mode=mode.strip().lower(),
            top_k=top_k,
            rrf_k=rrf_k,
            distance_threshold=distance_threshold,
            generated_at=datetime.now(timezone.utc).isoformat(),
            golden_sha256=golden_sha,
            golden_query_count=len(golden.queries),
            corpus_id=golden.corpus_id,
            corpus_sha256=golden.corpus_sha256,
            corpus_note_count=None,
            modes=summaries,
            warnings=tuple(warnings),
        )

    if engine is not None:
        from ..search_engine import SearchMode

        def _engine_search(q: str, k: int, m: str) -> Sequence[Mapping[str, Any]]:
            return engine.search(
                q,
                top_k=k,
                mode=SearchMode(m),
                include_archived=include_archived,
            )

        summaries = _evaluate_with_search_fn(
            golden,
            target_modes,
            _engine_search,
            top_k=top_k,
            distance_threshold=distance_threshold,
        )
        return EvalReport(
            mode=mode.strip().lower(),
            top_k=top_k,
            rrf_k=rrf_k,
            distance_threshold=distance_threshold,
            generated_at=datetime.now(timezone.utc).isoformat(),
            golden_sha256=golden_sha,
            golden_query_count=len(golden.queries),
            corpus_id=golden.corpus_id,
            corpus_sha256=golden.corpus_sha256,
            corpus_note_count=None,
            modes=summaries,
            warnings=tuple(warnings),
        )

    resolved_corpus = golden.resolve_corpus_dir(corpus_dir)
    if resolved_corpus is None:
        raise ValueError(
            "必须通过 --corpus 参数或在 golden_set.yaml 的 corpus.path 中指定冻结语料目录"
        )

    manifest = compute_corpus_manifest(resolved_corpus, include_archived=include_archived)
    if manifest.note_count == 0:
        raise ValueError(f"语料目录中未发现任何有效笔记: {resolved_corpus}")

    if golden.corpus_sha256 and golden.corpus_sha256 != manifest.corpus_sha256:
        drift_msg = (
            "语料快照内容已发生漂移："
            f"golden 声明 sha256={golden.corpus_sha256[:12]}，"
            f"实际扫描 sha256={manifest.corpus_sha256[:12]}"
        )
        if strict_corpus:
            raise ValueError(drift_msg)
        warnings.append(drift_msg)

    corpus_val = validate_golden_set(golden, corpus_note_ids=set(manifest.note_ids))
    if not corpus_val.ok:
        raise ValueError("golden set 与语料库不一致: " + "; ".join(corpus_val.errors))

    needs_semantic = any(m in ("hybrid", "semantic") for m in target_modes)
    if needs_semantic and backend is None:
        from ..embedding_backend import format_embed_hint, is_embedding_service_available

        if not is_embedding_service_available():
            raise RuntimeError(
                f"{format_embed_hint('执行语义/混合检索评测')}（若仅需评测 BM25 关键词检索，请使用 --mode keyword）"
            )

    from ..bm25_index import BM25Index
    from ..config import ZKConfig
    from ..mount.filters import load_mounted_note
    from ..note_index import NoteIndex
    from ..search_engine import SearchMode, create_search_engine_for_kb

    notes = []
    for entry in manifest.files:
        loaded = load_mounted_note(resolved_corpus / entry.rel_path)
        if loaded is not None:
            notes.append(loaded)
    # 严格按 note.id 字典序入库，保证跨平台索引确定性
    notes.sort(key=lambda n: n.id)

    with tempfile.TemporaryDirectory(prefix="jfox_eval_", ignore_cleanup_errors=True) as tmp_dir:
        tmp_root = Path(tmp_dir)
        cfg = ZKConfig(
            base_dir=resolved_corpus,
            notes_dir_override=resolved_corpus,
            zk_dir_override=tmp_root / ".zk",
            readonly=True,
        )
        cfg.ensure_dirs()

        note_index = NoteIndex(cfg)
        note_index.rebuild()

        bm25 = BM25Index(index_dir=cfg.zk_dir)
        if not bm25.rebuild_from_notes(notes):
            raise RuntimeError("隔离 BM25 索引构建失败")

        vs: Any = None
        try:
            if needs_semantic:
                from ..embedding_backend import (
                    get_backend,
                    resolve_runtime_identity_from_backend,
                )
                from ..vector_store import VectorStore

                vs = VectorStore(persist_directory=cfg.chroma_dir, backend=backend)
                vs.init()
                indexed_ok = 0
                for note in notes:
                    if vs.add_note(note):
                        indexed_ok += 1
                if indexed_ok != len(notes):
                    raise RuntimeError(
                        f"隔离向量索引构建不完整：{indexed_ok}/{len(notes)} 篇成功"
                        + (f"（{vs.last_dimension_warning}）" if vs.last_dimension_warning else "")
                    )
                eff_backend = backend if backend is not None else get_backend()
                rt = resolve_runtime_identity_from_backend(eff_backend)
                runtime_model = rt.model
                runtime_fp = rt.adapter_fingerprint
                runtime_dim = rt.dimension
                runtime_source = rt.source

            isolated_engine = create_search_engine_for_kb(
                resolved_corpus,
                rrf_k=rrf_k,
                kb_cfg=cfg,
                vector_store=vs if needs_semantic else _DisabledVectorStore(),
                bm25_index=bm25,
                note_index=note_index,
            )

            def _isolated_search(q: str, k: int, m: str) -> Sequence[Mapping[str, Any]]:
                return isolated_engine.search(
                    q,
                    top_k=k,
                    mode=SearchMode(m),
                    include_archived=include_archived,
                )

            summaries = _evaluate_with_search_fn(
                golden,
                target_modes,
                _isolated_search,
                top_k=top_k,
                distance_threshold=distance_threshold,
            )
        finally:
            if vs is not None:
                try:
                    vs.close()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("关闭隔离 VectorStore 失败（忽略）: %s", exc)

    return EvalReport(
        mode=mode.strip().lower(),
        top_k=top_k,
        rrf_k=rrf_k,
        distance_threshold=distance_threshold,
        generated_at=datetime.now(timezone.utc).isoformat(),
        golden_sha256=golden_sha,
        golden_query_count=len(golden.queries),
        corpus_id=golden.corpus_id or resolved_corpus.name,
        corpus_sha256=manifest.corpus_sha256,
        corpus_note_count=manifest.note_count,
        modes=summaries,
        warnings=tuple(warnings),
        runtime_model=runtime_model,
        runtime_fingerprint=runtime_fp,
        runtime_dimension=runtime_dim,
        runtime_source=runtime_source,
    )
