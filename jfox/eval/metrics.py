"""检索排序质量核心指标计算器与基线对比（100% 纯函数，#452 / #719）。

实现指标：
- NDCG@K（标准指数增益 (2^rel - 1) / log2(rank + 1)，重复 note_id 仅首次计分）
- Recall@5 / Recall@K（去重召回率）
- MRR@K（首个相关结果的倒数排名）
- unique_notes@K（top-K 唯一笔记数，服务 #445 MMR 去重）
- unjudged_rate@K（top-K 未标注率，防 pooling 偏置冤枉更强新模型，服务 #719）
- no_answer 最小向量距离分布（min/median/p90/max 与超阈误报率，服务 #444/#719）
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .golden import CANONICAL_QUERY_TYPES, GoldenQuery


@dataclass(frozen=True)
class QueryEvalResult:
    """单条查询的评测结果明细。"""

    query_id: str
    query: str
    query_type: str
    retrieved_ids: Tuple[str, ...]
    ndcg_at_10: Optional[float]
    recall_at_5: Optional[float]
    recall_at_10: Optional[float]
    mrr: Optional[float]
    unique_notes_at_10: int
    unjudged_rate_at_10: float
    unjudged_ids: Tuple[str, ...] = ()
    min_distance: Optional[float] = None
    no_answer_false_positive: Optional[bool] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.query_id,
            "query": self.query,
            "type": self.query_type,
            "retrieved_ids": list(self.retrieved_ids),
            "ndcg_at_10": self.ndcg_at_10,
            "recall_at_5": self.recall_at_5,
            "recall_at_10": self.recall_at_10,
            "mrr": self.mrr,
            "unique_notes_at_10": self.unique_notes_at_10,
            "unjudged_rate_at_10": self.unjudged_rate_at_10,
            "unjudged_ids": list(self.unjudged_ids),
            "min_distance": self.min_distance,
            "no_answer_false_positive": self.no_answer_false_positive,
        }


@dataclass(frozen=True)
class StratumMetrics:
    """单个分层（或整体）的聚合指标。"""

    query_count: int
    answerable_count: int
    ndcg_at_10: Optional[float]
    recall_at_5: Optional[float]
    recall_at_10: Optional[float]
    mrr: Optional[float]
    unique_notes_at_10: float
    unjudged_rate_at_10: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "query_count": self.query_count,
            "answerable_count": self.answerable_count,
            "ndcg_at_10": self.ndcg_at_10,
            "recall_at_5": self.recall_at_5,
            "recall_at_10": self.recall_at_10,
            "mrr": self.mrr,
            "unique_notes_at_10": self.unique_notes_at_10,
            "unjudged_rate_at_10": self.unjudged_rate_at_10,
        }


@dataclass(frozen=True)
class NoAnswerStats:
    """库内无答案查询（type=no_answer）的最小向量距离分布与误报统计（#444/#719）。"""

    query_count: int
    distance_count: int
    distance_threshold: float
    min_distance: Optional[float]
    median_distance: Optional[float]
    p90_distance: Optional[float]
    max_distance: Optional[float]
    false_positive_count: int
    false_positive_rate: Optional[float]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "query_count": self.query_count,
            "distance_count": self.distance_count,
            "distance_threshold": self.distance_threshold,
            "min_distance": self.min_distance,
            "median_distance": self.median_distance,
            "p90_distance": self.p90_distance,
            "max_distance": self.max_distance,
            "false_positive_count": self.false_positive_count,
            "false_positive_rate": self.false_positive_rate,
        }


@dataclass(frozen=True)
class EvalSummary:
    """单模式（hybrid / semantic / keyword）完整聚合结果。"""

    overall: StratumMetrics
    by_type: Mapping[str, StratumMetrics]
    no_answer_stats: NoAnswerStats
    per_query: Tuple[QueryEvalResult, ...] = ()
    unjudged_by_query: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "overall": self.overall.to_dict(),
            "by_type": {k: v.to_dict() for k, v in self.by_type.items()},
            "no_answer_stats": self.no_answer_stats.to_dict(),
            "per_query": [q.to_dict() for q in self.per_query],
            "unjudged_by_query": {k: list(v) for k, v in self.unjudged_by_query.items()},
        }


def _percentile(sorted_values: Sequence[float], q: float) -> Optional[float]:
    """线性插值百分位（0 <= q <= 100），零外部依赖。"""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = (q / 100.0) * (len(sorted_values) - 1)
    low = int(math.floor(pos))
    high = int(math.ceil(pos))
    if low == high:
        return float(sorted_values[low])
    weight = pos - low
    return float(sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight)


def _mean_optional(values: Sequence[Optional[float]]) -> Optional[float]:
    valid = [v for v in values if v is not None]
    if not valid:
        return None
    return sum(valid) / len(valid)


def ndcg_at_k(
    retrieved_ids: Sequence[str],
    judgments: Mapping[str, int],
    k: int = 10,
) -> Optional[float]:
    """计算分级 NDCG@K（指数增益 (2^rel - 1) / log2(rank + 1)）。

    - 若 judgments 中不存在正例（rel >= 1，如 no_answer 查询），返回 None；
    - 若同一 note_id 在 top-K 中重复出现，仅首次计分，后续重复占位增益为 0，
      防止重复分块刷高 NDCG 并准确反映去重收益。
    """
    if k <= 0:
        return None
    ideal_rels = sorted((rel for rel in judgments.values() if rel > 0), reverse=True)[:k]
    if not ideal_rels:
        return None

    idcg = sum((2**rel - 1) / math.log2(i + 2) for i, rel in enumerate(ideal_rels))
    if idcg <= 0.0:
        return None

    dcg = 0.0
    seen: Set[str] = set()
    for i, nid in enumerate(retrieved_ids[:k]):
        if not nid or nid in seen:
            continue
        seen.add(nid)
        rel = judgments.get(nid, 0)
        if rel > 0:
            dcg += (2**rel - 1) / math.log2(i + 2)

    return dcg / idcg


def recall_at_k(
    retrieved_ids: Sequence[str],
    judgments: Mapping[str, int],
    k: int = 10,
) -> Optional[float]:
    """计算 Recall@K（命中已知相关文档 rel >= 1 的去重比例；无正例返回 None）。"""
    if k <= 0:
        return None
    relevant = {nid for nid, rel in judgments.items() if rel >= 1}
    if not relevant:
        return None
    hits = {nid for nid in retrieved_ids[:k] if nid in relevant}
    return len(hits) / len(relevant)


def mrr_at_k(
    retrieved_ids: Sequence[str],
    judgments: Mapping[str, int],
    k: int = 10,
) -> Optional[float]:
    """计算 MRR@K（首个相关结果 rel >= 1 的倒数排名；无正例返回 None，未命中返回 0.0）。"""
    if k <= 0:
        return None
    relevant = {nid for nid, rel in judgments.items() if rel >= 1}
    if not relevant:
        return None
    for rank, nid in enumerate(retrieved_ids[:k], start=1):
        if nid in relevant:
            return 1.0 / rank
    return 0.0


def unique_notes_at_k(retrieved_ids: Sequence[str], k: int = 10) -> int:
    """计算 top-K 结果中的去重唯一笔记数（服务 #445 MMR 去重观测）。"""
    if k <= 0:
        return 0
    return len({nid for nid in retrieved_ids[:k] if nid})


def unjudged_rate_at_k(
    retrieved_ids: Sequence[str],
    judgments: Mapping[str, int],
    k: int = 10,
) -> Tuple[float, Tuple[str, ...]]:
    """计算 top-K 未标注率及未标注 note_id 列表（按首次出现保序去重）。

    注意：在 judgments 中显式标为 0（不相关）的文档属于「已标注」，不计入未标注率；
    只有完全不在 judgments 键集合中的文档才计入未标注（用于识别 pooling 偏置）。
    """
    if k <= 0:
        return 0.0, ()
    top = [nid for nid in retrieved_ids[:k] if nid]
    if not top:
        return 0.0, ()
    unjudged_slots = [nid for nid in top if nid not in judgments]
    unjudged_unique = tuple(dict.fromkeys(unjudged_slots))
    return len(unjudged_slots) / len(top), unjudged_unique


def extract_min_distance(
    results: Sequence[Mapping[str, Any]],
    k: int = 10,
) -> Optional[float]:
    """提取 top-K 结果中的最小有限向量距离（无距离字段如纯 BM25 时返回 None）。"""
    if k <= 0:
        return None
    distances: List[float] = []
    for item in results[:k]:
        raw = item.get("distance")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        val = float(raw)
        if math.isfinite(val):
            distances.append(val)
    return min(distances) if distances else None


def evaluate_query(
    query: GoldenQuery,
    results: Sequence[Mapping[str, Any]],
    *,
    k: int = 10,
    distance_threshold: float = 0.45,
) -> QueryEvalResult:
    """对单条查询的检索返回结果计算全套指标（纯函数）。

    所有命名带 @10 / @5 的指标严格按 10 / 5 截断计算（避免 top_k=20 算成 @20 或 top_k<10 截断 IDCG 虚高）；
    results 列表会按 k 截取（k<=0 时视为空结果）。
    """
    sliced_results = list(results[:k]) if k > 0 else []
    retrieved_ids: List[str] = []
    for item in sliced_results:
        raw_id = item.get("id") or item.get("note_id")
        if raw_id is not None:
            nid = str(raw_id).strip()
            if nid:
                retrieved_ids.append(nid)

    unjudged_rate, unjudged_ids = unjudged_rate_at_k(retrieved_ids, query.judgments, k=10)
    min_dist = extract_min_distance(sliced_results, k=10)

    no_answer_fp: Optional[bool] = None
    if query.query_type == "no_answer" and min_dist is not None:
        no_answer_fp = min_dist < distance_threshold

    return QueryEvalResult(
        query_id=query.query_id,
        query=query.query,
        query_type=query.query_type,
        retrieved_ids=tuple(retrieved_ids),
        ndcg_at_10=ndcg_at_k(retrieved_ids, query.judgments, k=10),
        recall_at_5=recall_at_k(retrieved_ids, query.judgments, k=5),
        recall_at_10=recall_at_k(retrieved_ids, query.judgments, k=10),
        mrr=mrr_at_k(retrieved_ids, query.judgments, k=10),
        unique_notes_at_10=unique_notes_at_k(retrieved_ids, k=10),
        unjudged_rate_at_10=unjudged_rate,
        unjudged_ids=unjudged_ids,
        min_distance=min_dist,
        no_answer_false_positive=no_answer_fp,
    )


def _aggregate_group(items: Sequence[QueryEvalResult]) -> StratumMetrics:
    answerable = [item for item in items if item.ndcg_at_10 is not None]
    n = len(items)
    unique_mean = sum(item.unique_notes_at_10 for item in items) / n if n > 0 else 0.0
    unjudged_mean = sum(item.unjudged_rate_at_10 for item in items) / n if n > 0 else 0.0
    return StratumMetrics(
        query_count=n,
        answerable_count=len(answerable),
        ndcg_at_10=_mean_optional([item.ndcg_at_10 for item in items]),
        recall_at_5=_mean_optional([item.recall_at_5 for item in items]),
        recall_at_10=_mean_optional([item.recall_at_10 for item in items]),
        mrr=_mean_optional([item.mrr for item in items]),
        unique_notes_at_10=unique_mean,
        unjudged_rate_at_10=unjudged_mean,
    )


def aggregate_eval_results(
    per_query: Sequence[QueryEvalResult],
    *,
    distance_threshold: float = 0.45,
) -> EvalSummary:
    """将单条查询评测结果汇总为整体指标、分层拆解与 no_answer 距离分布（纯函数）。"""
    grouped: Dict[str, List[QueryEvalResult]] = {}
    for item in per_query:
        grouped.setdefault(item.query_type, []).append(item)

    ordered_types: List[str] = [t for t in CANONICAL_QUERY_TYPES if t in grouped]
    ordered_types.extend(sorted(t for t in grouped if t not in CANONICAL_QUERY_TYPES))

    by_type: Dict[str, StratumMetrics] = {t: _aggregate_group(grouped[t]) for t in ordered_types}

    no_answer_items = grouped.get("no_answer", [])
    dists = sorted(
        item.min_distance
        for item in no_answer_items
        if item.min_distance is not None and math.isfinite(item.min_distance)
    )
    # 直接按汇总时的 distance_threshold 计算误报计数，确保与 NoAnswerStats.distance_threshold 严格一致
    fp_count = sum(1 for d in dists if d < distance_threshold)
    fp_rate = fp_count / len(dists) if dists else None
    no_answer_stats = NoAnswerStats(
        query_count=len(no_answer_items),
        distance_count=len(dists),
        distance_threshold=distance_threshold,
        min_distance=dists[0] if dists else None,
        median_distance=_percentile(dists, 50.0),
        p90_distance=_percentile(dists, 90.0),
        max_distance=dists[-1] if dists else None,
        false_positive_count=fp_count,
        false_positive_rate=fp_rate,
    )

    unjudged_by_query = {
        item.query_id: item.unjudged_ids for item in per_query if item.unjudged_ids
    }

    return EvalSummary(
        overall=_aggregate_group(per_query),
        by_type=by_type,
        no_answer_stats=no_answer_stats,
        per_query=tuple(per_query),
        unjudged_by_query=unjudged_by_query,
    )


_DELTA_METRIC_KEYS: Tuple[str, ...] = (
    "ndcg_at_10",
    "recall_at_5",
    "recall_at_10",
    "mrr",
    "unique_notes_at_10",
    "unjudged_rate_at_10",
)


def _clean_finite_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _diff_metric_block(
    current: Mapping[str, Any],
    baseline: Mapping[str, Any],
) -> Dict[str, Dict[str, Optional[float]]]:
    diffs: Dict[str, Dict[str, Optional[float]]] = {}
    for key in _DELTA_METRIC_KEYS:
        cur_f = _clean_finite_float(current.get(key))
        base_f = _clean_finite_float(baseline.get(key))
        if cur_f is not None and base_f is not None:
            delta = cur_f - base_f
            rel_pct = (delta / base_f * 100.0) if base_f != 0.0 else None
        else:
            delta = None
            rel_pct = None
        diffs[key] = {
            "baseline": base_f,
            "current": cur_f,
            "delta": delta,
            "rel_pct": rel_pct,
        }
    return diffs


def _compare_single_summary(
    cur_summary: Mapping[str, Any],
    base_summary: Mapping[str, Any],
) -> Dict[str, Any]:
    cur_overall = (
        cur_summary.get("overall") if isinstance(cur_summary.get("overall"), Mapping) else {}
    )
    base_overall = (
        base_summary.get("overall") if isinstance(base_summary.get("overall"), Mapping) else {}
    )

    cur_by_type = (
        cur_summary.get("by_type") if isinstance(cur_summary.get("by_type"), Mapping) else {}
    )
    base_by_type = (
        base_summary.get("by_type") if isinstance(base_summary.get("by_type"), Mapping) else {}
    )

    all_types: List[str] = [
        t for t in CANONICAL_QUERY_TYPES if t in cur_by_type or t in base_by_type
    ]
    all_types.extend(
        sorted(t for t in (set(cur_by_type) | set(base_by_type)) if t not in CANONICAL_QUERY_TYPES)
    )

    by_type_diff: Dict[str, Any] = {}
    for q_type in all_types:
        c_block = cur_by_type.get(q_type) if isinstance(cur_by_type.get(q_type), Mapping) else {}
        b_block = base_by_type.get(q_type) if isinstance(base_by_type.get(q_type), Mapping) else {}
        by_type_diff[q_type] = _diff_metric_block(c_block, b_block)

    cur_na = (
        cur_summary.get("no_answer_stats")
        if isinstance(cur_summary.get("no_answer_stats"), Mapping)
        else {}
    )
    base_na = (
        base_summary.get("no_answer_stats")
        if isinstance(base_summary.get("no_answer_stats"), Mapping)
        else {}
    )
    na_diff: Dict[str, Dict[str, Optional[float]]] = {}
    for key in ("min_distance", "median_distance", "p90_distance", "false_positive_rate"):
        c_f = _clean_finite_float(cur_na.get(key))
        b_f = _clean_finite_float(base_na.get(key))
        na_diff[key] = {
            "baseline": b_f,
            "current": c_f,
            "delta": (c_f - b_f) if (c_f is not None and b_f is not None) else None,
        }

    return {
        "overall": _diff_metric_block(cur_overall, base_overall),
        "by_type": by_type_diff,
        "no_answer_stats": na_diff,
    }


def compare_eval_reports(
    current: Mapping[str, Any],
    baseline: Mapping[str, Any],
) -> Dict[str, Any]:
    """对比当前评测报告与基线 JSON，输出整体/分层 delta 及语料/标注一致性警告（纯函数）。"""
    warnings: List[str] = []

    cur_corpus = current.get("corpus") if isinstance(current.get("corpus"), Mapping) else {}
    base_corpus = baseline.get("corpus") if isinstance(baseline.get("corpus"), Mapping) else {}
    cur_csha = cur_corpus.get("sha256")
    base_csha = base_corpus.get("sha256")
    if (
        isinstance(cur_csha, str)
        and isinstance(base_csha, str)
        and cur_csha
        and base_csha
        and cur_csha != base_csha
    ):
        warnings.append(
            "语料快照 SHA-256 与基线不一致"
            f"（baseline={base_csha[:12]} vs current={cur_csha[:12]}），"
            "delta 可能混入语料变化"
        )

    cur_golden = current.get("golden") if isinstance(current.get("golden"), Mapping) else {}
    base_golden = baseline.get("golden") if isinstance(baseline.get("golden"), Mapping) else {}
    cur_gsha = cur_golden.get("sha256")
    base_gsha = base_golden.get("sha256")
    if (
        isinstance(cur_gsha, str)
        and isinstance(base_gsha, str)
        and cur_gsha
        and base_gsha
        and cur_gsha != base_gsha
    ):
        warnings.append(
            "Golden set SHA-256 与基线不一致"
            f"（baseline={base_gsha[:12]} vs current={cur_gsha[:12]}）"
        )

    for param_key in ("top_k", "rrf_k", "distance_threshold"):
        cur_p = current.get(param_key)
        base_p = baseline.get(param_key)
        if cur_p is not None and base_p is not None and cur_p != base_p:
            warnings.append(
                f"评测参数 {param_key} 与基线不一致（baseline={base_p} vs current={cur_p}）"
            )

    cur_modes = current.get("modes") if isinstance(current.get("modes"), Mapping) else None
    base_modes = baseline.get("modes") if isinstance(baseline.get("modes"), Mapping) else None

    if cur_modes is None:
        cur_mode_name = str(current.get("mode") or "hybrid")
        cur_modes = {cur_mode_name: current}
    if base_modes is None:
        base_mode_name = str(baseline.get("mode") or "hybrid")
        base_modes = {base_mode_name: baseline}

    common_modes = [
        m for m in ("hybrid", "semantic", "keyword") if m in cur_modes and m in base_modes
    ]
    extra_modes = sorted(set(cur_modes) & set(base_modes) - set(common_modes))
    common_modes.extend(extra_modes)

    if not common_modes:
        warnings.append(
            f"当前评测模式 ({sorted(cur_modes)}) 与基线模式 ({sorted(base_modes)}) 无交集，无法计算 delta"
        )

    modes_diff: Dict[str, Any] = {}
    for m in common_modes:
        c_sum = cur_modes[m]
        b_sum = base_modes[m]
        if isinstance(c_sum, Mapping) and isinstance(b_sum, Mapping):
            modes_diff[m] = _compare_single_summary(c_sum, b_sum)

    result: Dict[str, Any] = {
        "warnings": warnings,
        "modes": modes_diff,
    }
    if len(modes_diff) == 1:
        sole = next(iter(modes_diff.values()))
        result["overall"] = sole["overall"]
        result["by_type"] = sole["by_type"]
        result["no_answer_stats"] = sole["no_answer_stats"]
    return result
