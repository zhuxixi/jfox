"""单条笔记 MOC 归属推荐：局部互为近邻（local mutual-kNN）+ 显式双链投票（#751）。

上半部为纯逻辑数据模型与算法函数（无磁盘/Chroma/daemon 副作用），便于确定性单测；
下半部为只读服务函数 ``assign_moc_for_note``，负责读取索引、向量与可选实时编码。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence, Set, Tuple

import numpy as np

from ..config import ZKConfig
from ..index_state import (
    evaluate_index_compatibility,
    extract_index_fingerprint,
    format_fingerprint_mismatch_warning,
    load_index_state,
)
from ..models import NoteType
from ..note_index import (
    NoteMeta,
    _strip_wiki_link_exclusions,
    extract_wiki_link_targets,
    get_note_index,
)
from ..similarity import classify_vector_id, serialize_document
from ..vector_store import VectorStore, VectorStoreReadError
from . import (
    DEFAULT_ASSIGN_AUTO_MARGIN,
    DEFAULT_ASSIGN_AUTO_SCORE,
    DEFAULT_ASSIGN_AUTO_SUPPORT,
    DEFAULT_ASSIGN_SUGGEST_SCORE,
    DEFAULT_ASSIGN_SUGGEST_SUPPORT,
    DEFAULT_ASSIGN_TOP,
    DEFAULT_K,
    DEFAULT_LINK_WEIGHT,
    MocDiagnoseError,
)

AssignDecision = Literal["auto_mount", "suggest", "none"]
ServiceDecision = Literal["auto_mount", "suggest", "none", "unavailable"]

# 单条笔记 ID 合法性约束（与 moc add-member/remove-member 一致，拒绝路径分隔符与通配符）。
_ASSIGN_NOTE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_MAX_EVIDENCE_NEIGHBORS = 5


@dataclass(frozen=True)
class MocCandidateInfo:
    """参与单条归属投票的活跃 MOC 元信息。"""

    id: str
    title: str
    member_ids: frozenset[str]


@dataclass(frozen=True)
class EvidenceNeighbor:
    """支持某个 MOC 候选的单篇永久笔记证据。"""

    id: str
    title: str
    similarity: float
    sources: Tuple[str, ...]
    weight: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "similarity": round(self.similarity, 4),
            "sources": list(self.sources),
            "weight": round(self.weight, 4),
        }


@dataclass(frozen=True)
class MocAssignCandidate:
    """单个 MOC 候选的综合投票结果。"""

    moc_id: str
    title: str
    score: float
    covered_share: float
    semantic_vote: float
    link_vote: float
    support_count: int
    member_count: int
    evidence_neighbors: Tuple[EvidenceNeighbor, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "moc_id": self.moc_id,
            "title": self.title,
            "score": round(self.score, 4),
            "covered_share": round(self.covered_share, 4),
            "semantic_vote": round(self.semantic_vote, 4),
            "link_vote": round(self.link_vote, 4),
            "support_count": self.support_count,
            "member_count": self.member_count,
            "evidence_neighbors": [item.to_dict() for item in self.evidence_neighbors],
        }


@dataclass(frozen=True)
class MocAssignResult:
    """纯函数 ``score_moc_candidates`` 返回的归属判定结果。"""

    decision: AssignDecision
    recommended_moc: Optional[MocAssignCandidate]
    candidates: Tuple[MocAssignCandidate, ...]
    margin: float
    total_weight: float
    covered_weight: float
    mutual_neighbor_count: int
    explicit_link_count: int


def classify_overview_mocs(structure_meta: Mapping[str, Any]) -> Set[str]:
    """识别指向 ``>= 2`` 个其他活跃 ``structure`` 笔记的 L0 总览地图（#751）。

    平级 L1 MOC 间偶尔存在 1 条互引，不视为总览地图；仅当某张活跃 MOC 的 ``links``
    包含至少 2 个不同且非自身的活跃 ``structure`` 笔记时，才归类为 L0 总览地图。
    """
    active_ids = {
        note_id
        for note_id, meta in structure_meta.items()
        if meta is not None and meta.type == NoteType.STRUCTURE and not meta.archived
    }
    overview_ids: Set[str] = set()
    for note_id in active_ids:
        meta = structure_meta[note_id]
        linked_structs = {
            target_id
            for target_id in (meta.links or ())
            if target_id != note_id and target_id in active_ids
        }
        if len(linked_structs) >= 2:
            overview_ids.add(note_id)
    return overview_ids


def compute_corpus_link_degrees(
    live_ids: Sequence[str],
    live_meta: Mapping[str, Any],
    *,
    exclude_index: Optional[int] = None,
) -> np.ndarray:
    """计算活跃永久笔记内部去重无向显式链接的节点度（严格剔除 ``structure``/``session``/``archived``）。

    若指定 ``exclude_index``，同时剔除涉及该节点的全部显式链接，保证留一法与增量归属零泄漏。
    """
    count = len(live_ids)
    degrees = np.zeros(count, dtype=np.int32)
    if count == 0:
        return degrees
    if exclude_index is not None and not (0 <= exclude_index < count):
        raise ValueError(f"exclude_index out of range for size {count}: {exclude_index}")

    index_by_id = {note_id: idx for idx, note_id in enumerate(live_ids)}
    edges: Set[Tuple[int, int]] = set()
    for source_idx, note_id in enumerate(live_ids):
        if source_idx == exclude_index:
            continue
        meta = live_meta.get(note_id)
        if meta is None or meta.type != NoteType.PERMANENT or meta.archived:
            continue
        for target_id in meta.links or ():
            target_idx = index_by_id.get(target_id)
            if target_idx is None or target_idx == source_idx or target_idx == exclude_index:
                continue
            target_meta = live_meta.get(target_id)
            if (
                target_meta is None
                or target_meta.type != NoteType.PERMANENT
                or target_meta.archived
            ):
                continue
            edge = (source_idx, target_idx) if source_idx < target_idx else (target_idx, source_idx)
            edges.add(edge)

    for u, v in edges:
        degrees[u] += 1
        degrees[v] += 1
    return degrees


def _normalize_matrix_rows(matrix: np.ndarray) -> np.ndarray:
    """按行执行 L2 归一化；零范数或含非有限值的行清零避免产生 NaN。"""
    arr = np.asarray(matrix, dtype=np.float32)
    if arr.ndim != 2:
        raise ValueError("corpus_matrix must be two-dimensional")
    if arr.shape[0] == 0:
        return arr.copy()
    valid_rows = np.all(np.isfinite(arr), axis=1)
    safe = np.where(valid_rows[:, None], arr, 0.0)
    norms = np.linalg.norm(safe, axis=1, keepdims=True)
    return np.divide(safe, norms, out=np.zeros_like(safe), where=norms > 0)


def _normalize_vector(vector: np.ndarray) -> Optional[np.ndarray]:
    """对一维查询向量执行 L2 归一化；零范数或非有限值返回 ``None``。"""
    arr = np.asarray(vector, dtype=np.float32)
    if arr.ndim != 1:
        raise ValueError("query_vec must be one-dimensional")
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        return None
    norm = float(np.linalg.norm(arr))
    if not math.isfinite(norm) or norm <= 0.0:
        return None
    return arr / norm


def _select_top_k_indices_1d(scores: np.ndarray, effective_k: int) -> np.ndarray:
    """从一维分数数组中稳定提取前 ``effective_k`` 个索引（按分数降序、同分按索引升序）。"""
    neg = -scores
    cutoff = float(np.partition(neg, effective_k - 1)[effective_k - 1])
    if math.isnan(cutoff):
        better = np.flatnonzero(~np.isnan(neg))
        need = effective_k - better.size
        tied = np.flatnonzero(np.isnan(neg))[:need]
    else:
        better = np.flatnonzero(neg < cutoff)
        need = effective_k - better.size
        tied = np.flatnonzero(neg == cutoff)[:need]
    if better.size > 1:
        better = better[np.argsort(neg[better], kind="stable")]
    return np.concatenate([better, tied]).astype(np.int32, copy=False)


def find_local_mutual_knn(
    query_vec: np.ndarray,
    corpus_matrix: np.ndarray,
    k: int = DEFAULT_K,
    *,
    exclude_index: Optional[int] = None,
) -> List[Tuple[int, float]]:
    """计算单条查询向量在语料库中的精确局部互为近邻（local mutual-kNN）。

    复杂度为 ``O((N + k·N) · d)``，仅对查询的 top-``k`` 候选计算 ``k × N`` 相似度矩阵，
    与在全库矩阵上运行 ``build_knn_graph(..., k=k)`` 后取查询节点邻边逐边一致。
    """
    if k < 1:
        raise ValueError("k must be at least 1")
    corpus = np.asarray(corpus_matrix, dtype=np.float32)
    if corpus.ndim != 2:
        raise ValueError("corpus_matrix must be two-dimensional")
    query = np.asarray(query_vec, dtype=np.float32)
    if query.ndim != 1:
        raise ValueError("query_vec must be one-dimensional")
    if corpus.shape[0] == 0:
        return []
    if query.shape[0] != corpus.shape[1]:
        raise ValueError(
            f"query_vec dimension {query.shape[0]} does not match corpus {corpus.shape[1]}"
        )
    count = corpus.shape[0]
    if exclude_index is not None and not (0 <= exclude_index < count):
        raise ValueError(f"exclude_index out of range for size {count}: {exclude_index}")

    q_norm = _normalize_vector(query)
    if q_norm is None:
        return []
    corpus_norm = _normalize_matrix_rows(corpus)

    valid_count = count - (1 if exclude_index is not None else 0)
    if valid_count < 1:
        return []
    eff_k = min(k, valid_count)

    q_sims = corpus_norm @ q_norm
    q_sims = np.where(np.isfinite(q_sims), q_sims, -np.inf)
    if exclude_index is not None:
        q_sims[exclude_index] = -np.inf

    candidates = _select_top_k_indices_1d(q_sims, eff_k)
    cand_sims = corpus_norm[candidates] @ corpus_norm.T

    # 与 build_knn_graph 的稳定同分规则对齐：已有节点按原位置比索引，新草稿视为追加在末尾。
    col_indices = np.arange(count, dtype=np.int32)
    tie_pos = exclude_index if exclude_index is not None else count

    mutual: List[Tuple[int, float]] = []
    for row_idx, cand_idx in enumerate(candidates.tolist()):
        sim_qv = float(q_sims[cand_idx])
        if not math.isfinite(sim_qv) or sim_qv <= 0.0:
            continue
        row = cand_sims[row_idx]
        row[cand_idx] = -np.inf
        if exclude_index is not None:
            row[exclude_index] = -np.inf
        # 统计严格更优或同分且索引更靠前的竞争邻居数；少于 eff_k 即互为前 k 近邻。
        strictly_better = (row > sim_qv) | ((row == sim_qv) & (col_indices < tie_pos))
        if int(np.sum(strictly_better)) < eff_k:
            mutual.append((cand_idx, sim_qv))

    mutual.sort(key=lambda pair: (-pair[1], pair[0]))
    return mutual


def resolve_draft_link_ids(
    content: str,
    explicit_link_ids: Sequence[str],
    live_meta: Mapping[str, Any],
    *,
    exclude_id: Optional[str] = None,
) -> Tuple[List[str], List[str]]:
    """解析草稿正文 ``[[...]]`` 与显式 ``--link-id``，返回活跃 ``permanent`` 目标 ID 与告警。

    仅接受目标库内精确匹配的活跃永久笔记 ID 或全库唯一标题；同名标题歧义不猜测并记入告警。
    """
    active_perm_ids = {
        note_id
        for note_id, meta in live_meta.items()
        if meta is not None
        and meta.type == NoteType.PERMANENT
        and not meta.archived
        and note_id != exclude_id
    }
    by_title_cf: Dict[str, List[str]] = {}
    for note_id in sorted(active_perm_ids):
        title_cf = (live_meta[note_id].title or "").strip().casefold()
        if title_cf:
            by_title_cf.setdefault(title_cf, []).append(note_id)

    resolved: Set[str] = set()
    warnings: List[str] = []
    seen_ambiguous: Set[str] = set()

    if content:
        cleaned = _strip_wiki_link_exclusions(content)
        for candidates in extract_wiki_link_targets(cleaned):
            for target in candidates:
                if not target:
                    continue
                if target in active_perm_ids:
                    resolved.add(target)
                    break
                matches = by_title_cf.get(target.casefold(), [])
                if len(matches) == 1:
                    resolved.add(matches[0])
                    break
                if len(matches) > 1:
                    if target.casefold() not in seen_ambiguous:
                        seen_ambiguous.add(target.casefold())
                        warnings.append(
                            f"Ambiguous wiki-link title skipped: {target!r} ({len(matches)} matches)"
                        )
                    break

    for raw_id in explicit_link_ids:
        link_id = raw_id.strip()
        if not link_id:
            continue
        if link_id == exclude_id:
            continue
        if link_id in active_perm_ids:
            resolved.add(link_id)
        else:
            warnings.append(f"Explicit link target ignored (not active permanent): {link_id}")

    return sorted(resolved), warnings


def score_moc_candidates(
    *,
    mknn_neighbors: Sequence[Tuple[int, float]],
    explicit_link_targets: Sequence[Tuple[int, float]],
    corpus_link_degrees: np.ndarray,
    moc_memberships: Sequence[Sequence[int]],
    mocs: Sequence[MocCandidateInfo],
    node_ids: Sequence[str],
    node_titles: Sequence[str],
    link_weight: float = DEFAULT_LINK_WEIGHT,
    auto_min_score: float = DEFAULT_ASSIGN_AUTO_SCORE,
    auto_min_margin: float = DEFAULT_ASSIGN_AUTO_MARGIN,
    auto_min_support: int = DEFAULT_ASSIGN_AUTO_SUPPORT,
    suggest_min_score: float = DEFAULT_ASSIGN_SUGGEST_SCORE,
    suggest_min_support: int = DEFAULT_ASSIGN_SUGGEST_SUPPORT,
) -> MocAssignResult:
    """融合局部 mKNN 语义投票与 ``sem_degsqrt`` 显式链投票，输出排序候选与三档判定。

    分母 ``total_weight`` 计入所有有效邻居（含未归属任何 MOC 的邻居），使无关主题笔记自然弃权；
    多归属邻居的权重在其所属 MOC 之间均分，且每个支撑邻居按去重节点计数 ``support_count``。
    """
    if not math.isfinite(link_weight) or link_weight < 0:
        raise ValueError("link_weight must be non-negative")
    moc_count = len(mocs)
    if moc_count == 0:
        return MocAssignResult(
            decision="none",
            recommended_moc=None,
            candidates=(),
            margin=0.0,
            total_weight=0.0,
            covered_weight=0.0,
            mutual_neighbor_count=len(mknn_neighbors),
            explicit_link_count=len(explicit_link_targets),
        )

    sem_votes = np.zeros(moc_count, dtype=np.float64)
    link_votes = np.zeros(moc_count, dtype=np.float64)
    # moc_idx -> {node_idx: [sim, total_contrib, set(sources)]}
    evidence_map: List[Dict[int, Tuple[float, float, Set[str]]]] = [{} for _ in range(moc_count)]

    total_weight = 0.0
    covered_weight = 0.0
    valid_mknn_count = 0

    def _record_evidence(
        moc_idx: int, node_idx: int, sim_val: float, contrib: float, source: str
    ) -> None:
        existing = evidence_map[moc_idx].get(node_idx)
        if existing is None:
            evidence_map[moc_idx][node_idx] = (sim_val, contrib, {source})
        else:
            prev_sim, prev_contrib, prev_sources = existing
            prev_sources.add(source)
            evidence_map[moc_idx][node_idx] = (
                max(prev_sim, sim_val),
                prev_contrib + contrib,
                prev_sources,
            )

    for node_idx, raw_sim in mknn_neighbors:
        sim_val = float(raw_sim)
        if not math.isfinite(sim_val) or sim_val <= 0.0:
            continue
        valid_mknn_count += 1
        total_weight += sim_val
        belong_mocs = moc_memberships[node_idx]
        if belong_mocs:
            covered_weight += sim_val
            share = sim_val / len(belong_mocs)
            for moc_idx in belong_mocs:
                sem_votes[moc_idx] += share
                _record_evidence(moc_idx, node_idx, sim_val, share, "mknn")

    # 过滤有效显式链接（去重、sim > 0），deg_q 反映查询节点的有效显式链接出度。
    valid_links: List[Tuple[int, float]] = []
    seen_link_nodes: Set[int] = set()
    for node_idx, raw_sim in explicit_link_targets:
        sim_val = float(raw_sim)
        if node_idx in seen_link_nodes or not math.isfinite(sim_val) or sim_val <= 0.0:
            continue
        seen_link_nodes.add(node_idx)
        valid_links.append((node_idx, sim_val))

    if link_weight > 0.0 and valid_links:
        deg_q = len(valid_links)
        for node_idx, sim_val in valid_links:
            deg_v = max(1, int(corpus_link_degrees[node_idx]) + 1)
            w_link = float(link_weight) * sim_val / math.sqrt(deg_q * deg_v)
            if not math.isfinite(w_link) or w_link <= 0.0:
                continue
            total_weight += w_link
            belong_mocs = moc_memberships[node_idx]
            if belong_mocs:
                covered_weight += w_link
                share = w_link / len(belong_mocs)
                for moc_idx in belong_mocs:
                    link_votes[moc_idx] += share
                    _record_evidence(moc_idx, node_idx, sim_val, share, "link")

    if total_weight <= 0.0 or covered_weight <= 0.0:
        return MocAssignResult(
            decision="none",
            recommended_moc=None,
            candidates=(),
            margin=0.0,
            total_weight=float(total_weight),
            covered_weight=float(covered_weight),
            mutual_neighbor_count=valid_mknn_count,
            explicit_link_count=len(valid_links),
        )

    candidates: List[MocAssignCandidate] = []
    for moc_idx, moc_info in enumerate(mocs):
        total_vote = float(sem_votes[moc_idx] + link_votes[moc_idx])
        if total_vote <= 0.0:
            continue
        ev_items = [
            EvidenceNeighbor(
                id=node_ids[n_idx],
                title=node_titles[n_idx],
                similarity=sim_val,
                sources=tuple(sorted(sources)),
                weight=contrib,
            )
            for n_idx, (sim_val, contrib, sources) in evidence_map[moc_idx].items()
        ]
        ev_items.sort(key=lambda item: (-item.weight, -item.similarity, item.id))
        candidates.append(
            MocAssignCandidate(
                moc_id=moc_info.id,
                title=moc_info.title,
                score=total_vote / total_weight,
                covered_share=total_vote / covered_weight,
                semantic_vote=float(sem_votes[moc_idx]),
                link_vote=float(link_votes[moc_idx]),
                support_count=len(evidence_map[moc_idx]),
                member_count=len(moc_info.member_ids),
                evidence_neighbors=tuple(ev_items[:_MAX_EVIDENCE_NEIGHBORS]),
            )
        )

    if not candidates:
        return MocAssignResult(
            decision="none",
            recommended_moc=None,
            candidates=(),
            margin=0.0,
            total_weight=float(total_weight),
            covered_weight=float(covered_weight),
            mutual_neighbor_count=valid_mknn_count,
            explicit_link_count=len(valid_links),
        )

    candidates.sort(key=lambda item: (-item.score, -item.support_count, item.moc_id))
    top1 = candidates[0]
    top2_score = candidates[1].score if len(candidates) > 1 else 0.0
    margin = float(top1.score - top2_score)

    if (
        top1.score >= auto_min_score
        and margin >= auto_min_margin
        and top1.support_count >= auto_min_support
    ):
        decision: AssignDecision = "auto_mount"
        recommended: Optional[MocAssignCandidate] = top1
    elif top1.score >= suggest_min_score and top1.support_count >= suggest_min_support:
        decision = "suggest"
        recommended = top1
    else:
        decision = "none"
        recommended = None

    return MocAssignResult(
        decision=decision,
        recommended_moc=recommended,
        candidates=tuple(candidates),
        margin=margin,
        total_weight=float(total_weight),
        covered_weight=float(covered_weight),
        mutual_neighbor_count=valid_mknn_count,
        explicit_link_count=len(valid_links),
    )


def _encode_text_via_daemon(
    cfg: ZKConfig,
    title: str,
    content: str,
    expected_dim: int,
    *,
    kb_name: str,
    backend: Any = None,
) -> Tuple[Optional[np.ndarray], Optional[str]]:
    """通过 embedding daemon 编码文本，并执行维度与 ``#718`` 模型指纹兼容性校验。"""
    if backend is None:
        from ..embedding_backend import get_backend

        backend = get_backend()
    try:
        from ..embedding_backend import encode_document_with_backend

        vector = np.asarray(
            encode_document_with_backend(
                backend,
                serialize_document(title, content),
                title=title,
                content=content,
                daemon_only=True,
            ),
            dtype=np.float32,
        )
    except Exception as exc:
        return None, f"embedding unavailable: {exc}"

    if vector.ndim != 1 or vector.shape[0] != expected_dim:
        return None, "embedding dimension mismatch; run `jfox index rebuild`"

    stored_fp = extract_index_fingerprint(load_index_state(cfg))
    if stored_fp.has_model_identity():
        from ..embedding_backend import resolve_runtime_identity_from_backend

        runtime = resolve_runtime_identity_from_backend(backend)
        fp_check = evaluate_index_compatibility(
            stored_fp,
            runtime,
            observed_dimension=expected_dim,
        )
        if fp_check.status == "mismatch":
            return (
                None,
                format_fingerprint_mismatch_warning(
                    stored_fp,
                    runtime,
                    fp_check,
                    for_readonly_mount=bool(cfg.readonly),
                    kb_name=kb_name,
                ),
            )

    return vector, None


def _build_payload(
    *,
    kb_name: str,
    mode: Literal["note_id", "draft"],
    target: Dict[str, Any],
    decision: ServiceDecision,
    unavailable_reason: Optional[str],
    recommended_moc: Optional[MocAssignCandidate],
    margin: float,
    candidates: Sequence[MocAssignCandidate],
    k: int,
    link_weight: float,
    top: int,
    include_overview: bool,
    live_permanent_count: int,
    candidate_moc_count: int,
    excluded_overview_mocs: Sequence[Dict[str, str]],
    already_in_mocs: Sequence[str],
    mutual_neighbor_count: int,
    explicit_link_count: int,
    total_weight: float,
    covered_weight: float,
    warnings: Sequence[str],
) -> Dict[str, Any]:
    return {
        "success": True,
        "kb": kb_name,
        "mode": mode,
        "target": target,
        "decision": decision,
        "unavailable_reason": unavailable_reason,
        "recommended_moc": recommended_moc.to_dict() if recommended_moc is not None else None,
        "margin": round(margin, 4),
        "candidates": [item.to_dict() for item in candidates[:top]],
        "params": {
            "k": k,
            "link_weight": link_weight,
            "top": top,
            "include_overview": include_overview,
            "auto_min_score": DEFAULT_ASSIGN_AUTO_SCORE,
            "auto_min_margin": DEFAULT_ASSIGN_AUTO_MARGIN,
            "auto_min_support": DEFAULT_ASSIGN_AUTO_SUPPORT,
            "suggest_min_score": DEFAULT_ASSIGN_SUGGEST_SCORE,
            "suggest_min_support": DEFAULT_ASSIGN_SUGGEST_SUPPORT,
        },
        "stats": {
            "live_permanent_count": live_permanent_count,
            "candidate_moc_count": candidate_moc_count,
            "excluded_overview_mocs": list(excluded_overview_mocs),
            "already_in_mocs": list(already_in_mocs),
            "mutual_neighbor_count": mutual_neighbor_count,
            "explicit_link_count": explicit_link_count,
            "total_weight": round(total_weight, 4),
            "covered_weight": round(covered_weight, 4),
        },
        "warnings": list(warnings),
    }


def assign_moc_for_note(
    cfg: ZKConfig,
    *,
    note_id: Optional[str] = None,
    title: str = "",
    content: str = "",
    link_ids: Sequence[str] = (),
    exclude_id: Optional[str] = None,
    k: int = DEFAULT_K,
    link_weight: float = DEFAULT_LINK_WEIGHT,
    top: int = DEFAULT_ASSIGN_TOP,
    include_overview: bool = False,
    kb_name: Optional[str] = None,
    backend: Any = None,
) -> Dict[str, Any]:
    """为单条永久笔记（已有 ID 或草稿正文）推荐所属 MOC。

    只读服务：不修改笔记、索引或 MOC。参数错误、目标笔记不存在/已归档/非 permanent 或向量损坏抛异常；
    缺少向量、daemon 不可用、维度或模型指纹失配时以 ``decision="unavailable"`` 安全返回（fail-closed）。
    """
    if k < 1:
        raise ValueError("k must be at least 1")
    if not math.isfinite(link_weight) or link_weight < 0:
        raise ValueError("link_weight must be non-negative")
    if top < 1:
        raise ValueError("top must be at least 1")
    if note_id is not None and not _ASSIGN_NOTE_ID_RE.match(note_id):
        raise ValueError(f"Invalid note id: {note_id!r} (must match ^[A-Za-z0-9][A-Za-z0-9_-]*$)")
    if exclude_id is not None and not _ASSIGN_NOTE_ID_RE.match(exclude_id):
        raise ValueError(
            f"Invalid exclude_id: {exclude_id!r} (must match ^[A-Za-z0-9][A-Za-z0-9_-]*$)"
        )

    resolved_kb = kb_name or cfg.base_dir.name
    mode: Literal["note_id", "draft"] = "note_id" if note_id is not None else "draft"
    warnings: List[str] = []

    note_index = get_note_index(cfg)
    all_meta = note_index.get_all_meta()
    permanent_meta: Dict[str, NoteMeta] = {
        meta.id: meta for meta in all_meta if meta.type == NoteType.PERMANENT
    }
    live_meta: Dict[str, NoteMeta] = {
        nid: meta for nid, meta in permanent_meta.items() if not meta.archived
    }
    structure_meta: Dict[str, NoteMeta] = {
        meta.id: meta for meta in all_meta if meta.type == NoteType.STRUCTURE and not meta.archived
    }
    meta_by_id: Dict[str, NoteMeta] = {meta.id: meta for meta in all_meta}

    # 模式 A 严格校验目标笔记存在、活跃且为 permanent。
    target_meta: Optional[NoteMeta] = None
    if note_id is not None:
        target_meta = meta_by_id.get(note_id)
        if target_meta is None:
            raise ValueError(f"Note not found: {note_id}")
        if target_meta.archived:
            raise ValueError(f"Note is archived: {note_id}")
        if target_meta.type != NoteType.PERMANENT:
            raise ValueError(
                f"Note {note_id} is not a permanent note (type={target_meta.type.value})"
            )
        target_info: Dict[str, Any] = {
            "note_id": note_id,
            "title": target_meta.title,
        }
        effective_exclude_id: Optional[str] = note_id
    else:
        if not title:
            warnings.append("title missing; draft assignment may be less accurate")
        target_info = {
            "note_id": None,
            "title": title,
            "chars": len(content),
        }
        effective_exclude_id = exclude_id

    # 读取永久笔记向量快照。
    vector_store = VectorStore(persist_directory=cfg.chroma_dir)
    try:
        vector_ids, vector_metadata, raw_embeddings = vector_store.get_all_embeddings("permanent")
    except VectorStoreReadError as exc:
        raise MocDiagnoseError(str(exc)) from exc
    if len(vector_ids) != len(vector_metadata):
        raise MocDiagnoseError(
            f"Corrupt permanent vector data: ids={len(vector_ids)}, metadata={len(vector_metadata)}"
        )
    if raw_embeddings.ndim != 2 or raw_embeddings.shape[0] != len(vector_ids):
        raise MocDiagnoseError(
            f"Corrupt permanent vector data: ids={len(vector_ids)}, "
            f"embeddings_shape={raw_embeddings.shape}"
        )

    records: List[Tuple[str, str, np.ndarray]] = []
    seen_ids: Set[str] = set()
    for idx, vec_note_id in enumerate(vector_ids):
        if vec_note_id in seen_ids:
            continue
        if classify_vector_id(vec_note_id, permanent_meta) != "live":
            continue
        seen_ids.add(vec_note_id)
        records.append((vec_note_id, live_meta[vec_note_id].title, raw_embeddings[idx]))
    records.sort(key=lambda item: item[0])

    live_ids = [rec[0] for rec in records]
    live_titles = [rec[1] for rec in records]
    id_to_idx = {nid: idx for idx, nid in enumerate(live_ids)}
    already_in_mocs: List[str] = []
    if note_id is not None:
        already_in_mocs = sorted(
            moc_id for moc_id, meta in structure_meta.items() if note_id in (meta.links or ())
        )

    if not live_ids:
        return _build_payload(
            kb_name=resolved_kb,
            mode=mode,
            target=target_info,
            decision="unavailable",
            unavailable_reason="no permanent-note embeddings found; run `jfox index rebuild`",
            recommended_moc=None,
            margin=0.0,
            candidates=(),
            k=k,
            link_weight=link_weight,
            top=top,
            include_overview=include_overview,
            live_permanent_count=0,
            candidate_moc_count=0,
            excluded_overview_mocs=[],
            already_in_mocs=already_in_mocs,
            mutual_neighbor_count=0,
            explicit_link_count=0,
            total_weight=0.0,
            covered_weight=0.0,
            warnings=warnings,
        )

    corpus_matrix = np.asarray([rec[2] for rec in records], dtype=np.float32)
    expected_dim = int(corpus_matrix.shape[1])

    # 筛选候选 MOC（默认排除 L0 总览地图与无活跃永久成员的空 MOC）。
    overview_ids = classify_overview_mocs(structure_meta)
    excluded_overview_mocs: List[Dict[str, str]] = []
    candidate_mocs: List[MocCandidateInfo] = []
    for moc_id in sorted(structure_meta.keys()):
        meta = structure_meta[moc_id]
        if not include_overview and moc_id in overview_ids:
            excluded_overview_mocs.append({"moc_id": moc_id, "title": meta.title})
            continue
        # 剔除目标自身（若有），确保计算 MOC 成员与投票零泄漏。
        member_ids = frozenset(
            member_id
            for member_id in (meta.links or ())
            if member_id in id_to_idx and member_id != effective_exclude_id
        )
        if not member_ids:
            continue
        candidate_mocs.append(MocCandidateInfo(id=moc_id, title=meta.title, member_ids=member_ids))

    if not candidate_mocs:
        warnings.append("No active candidate MOCs with permanent members found in target KB")
        return _build_payload(
            kb_name=resolved_kb,
            mode=mode,
            target=target_info,
            decision="none",
            unavailable_reason=None,
            recommended_moc=None,
            margin=0.0,
            candidates=(),
            k=k,
            link_weight=link_weight,
            top=top,
            include_overview=include_overview,
            live_permanent_count=len(live_ids),
            candidate_moc_count=0,
            excluded_overview_mocs=excluded_overview_mocs,
            already_in_mocs=already_in_mocs,
            mutual_neighbor_count=0,
            explicit_link_count=0,
            total_weight=0.0,
            covered_weight=0.0,
            warnings=warnings,
        )

    # 获取查询向量与显式链接目标。
    exclude_index = (
        id_to_idx.get(effective_exclude_id) if effective_exclude_id is not None else None
    )
    if note_id is not None:
        assert target_meta is not None
        if note_id in id_to_idx:
            query_vec: Optional[np.ndarray] = corpus_matrix[id_to_idx[note_id]]
            encode_error: Optional[str] = None
        else:
            # 目标笔记尚未进入 ChromaDB：读取磁盘正文并通过 daemon 实时编码。
            from ..note import load_note

            loaded = load_note(Path(target_meta.filepath))
            if loaded is None:
                return _build_payload(
                    kb_name=resolved_kb,
                    mode=mode,
                    target=target_info,
                    decision="unavailable",
                    unavailable_reason=f"note file unreadable for live encoding: {note_id}",
                    recommended_moc=None,
                    margin=0.0,
                    candidates=(),
                    k=k,
                    link_weight=link_weight,
                    top=top,
                    include_overview=include_overview,
                    live_permanent_count=len(live_ids),
                    candidate_moc_count=len(candidate_mocs),
                    excluded_overview_mocs=excluded_overview_mocs,
                    already_in_mocs=already_in_mocs,
                    mutual_neighbor_count=0,
                    explicit_link_count=0,
                    total_weight=0.0,
                    covered_weight=0.0,
                    warnings=warnings,
                )
            warnings.append("note embedding missing from vector store; encoded via daemon")
            query_vec, encode_error = _encode_text_via_daemon(
                cfg,
                loaded.title,
                loaded.content,
                expected_dim,
                kb_name=resolved_kb,
                backend=backend,
            )
        explicit_ids = sorted(
            {
                lid
                for lid in (target_meta.links or ())
                if lid in id_to_idx and lid != effective_exclude_id
            }
        )
    else:
        query_vec, encode_error = _encode_text_via_daemon(
            cfg,
            title,
            content,
            expected_dim,
            kb_name=resolved_kb,
            backend=backend,
        )
        resolved_links, link_warnings = resolve_draft_link_ids(
            content,
            link_ids,
            live_meta,
            exclude_id=effective_exclude_id,
        )
        warnings.extend(link_warnings)
        explicit_ids = [lid for lid in resolved_links if lid in id_to_idx]

    if encode_error is not None or query_vec is None:
        return _build_payload(
            kb_name=resolved_kb,
            mode=mode,
            target=target_info,
            decision="unavailable",
            unavailable_reason=encode_error or "query vector unavailable",
            recommended_moc=None,
            margin=0.0,
            candidates=(),
            k=k,
            link_weight=link_weight,
            top=top,
            include_overview=include_overview,
            live_permanent_count=len(live_ids),
            candidate_moc_count=len(candidate_mocs),
            excluded_overview_mocs=excluded_overview_mocs,
            already_in_mocs=already_in_mocs,
            mutual_neighbor_count=0,
            explicit_link_count=len(explicit_ids),
            total_weight=0.0,
            covered_weight=0.0,
            warnings=warnings,
        )

    q_norm = _normalize_vector(query_vec)
    if q_norm is None:
        return _build_payload(
            kb_name=resolved_kb,
            mode=mode,
            target=target_info,
            decision="unavailable",
            unavailable_reason="query embedding has zero norm or non-finite values",
            recommended_moc=None,
            margin=0.0,
            candidates=(),
            k=k,
            link_weight=link_weight,
            top=top,
            include_overview=include_overview,
            live_permanent_count=len(live_ids),
            candidate_moc_count=len(candidate_mocs),
            excluded_overview_mocs=excluded_overview_mocs,
            already_in_mocs=already_in_mocs,
            mutual_neighbor_count=0,
            explicit_link_count=len(explicit_ids),
            total_weight=0.0,
            covered_weight=0.0,
            warnings=warnings,
        )

    mknn_neighbors = find_local_mutual_knn(
        q_norm,
        corpus_matrix,
        k=k,
        exclude_index=exclude_index,
    )

    corpus_norm = _normalize_matrix_rows(corpus_matrix)
    explicit_targets: List[Tuple[int, float]] = []
    for target_id in explicit_ids:
        t_idx = id_to_idx[target_id]
        sim_val = float(corpus_norm[t_idx] @ q_norm)
        if math.isfinite(sim_val) and sim_val > 0.0:
            explicit_targets.append((t_idx, sim_val))

    corpus_degrees = compute_corpus_link_degrees(
        live_ids,
        live_meta,
        exclude_index=exclude_index,
    )

    moc_memberships: List[List[int]] = [[] for _ in range(len(live_ids))]
    for moc_idx, moc_info in enumerate(candidate_mocs):
        for member_id in moc_info.member_ids:
            m_node_idx = id_to_idx.get(member_id)
            if m_node_idx is not None:
                moc_memberships[m_node_idx].append(moc_idx)

    result = score_moc_candidates(
        mknn_neighbors=mknn_neighbors,
        explicit_link_targets=explicit_targets,
        corpus_link_degrees=corpus_degrees,
        moc_memberships=moc_memberships,
        mocs=candidate_mocs,
        node_ids=live_ids,
        node_titles=live_titles,
        link_weight=link_weight,
    )

    return _build_payload(
        kb_name=resolved_kb,
        mode=mode,
        target=target_info,
        decision=result.decision,
        unavailable_reason=None,
        recommended_moc=result.recommended_moc,
        margin=result.margin,
        candidates=result.candidates,
        k=k,
        link_weight=link_weight,
        top=top,
        include_overview=include_overview,
        live_permanent_count=len(live_ids),
        candidate_moc_count=len(candidate_mocs),
        excluded_overview_mocs=excluded_overview_mocs,
        already_in_mocs=already_in_mocs,
        mutual_neighbor_count=result.mutual_neighbor_count,
        explicit_link_count=result.explicit_link_count,
        total_weight=result.total_weight,
        covered_weight=result.covered_weight,
        warnings=warnings,
    )
