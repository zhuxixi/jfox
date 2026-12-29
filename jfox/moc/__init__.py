"""MOC 诊断与结构笔记辅助功能。"""

from __future__ import annotations

from importlib import import_module
from typing import Any


class MocDiagnoseError(RuntimeError):
    """永久笔记向量数据无法安全诊断时抛出。"""


# 互为近邻图 + Louvain 的默认参数（纯原生常量，不触发重依赖加载，#710）。
DEFAULT_K = 15
DEFAULT_LINK_WEIGHT = 0.5
DEFAULT_RESOLUTION = 1.0
DEFAULT_RESOLUTIONS = (1.0, 1.5, 2.0, 3.0)
DEFAULT_MAX_SIZE = 150
DEFAULT_SEED = 42
STABILITY_SEEDS = (43, 44, 45, 46)

# 单条笔记 MOC 归属推荐默认参数（#751，纯原生常量，保持零重依赖）。
DEFAULT_ASSIGN_AUTO_SCORE = 0.60
DEFAULT_ASSIGN_AUTO_MARGIN = 0.25
DEFAULT_ASSIGN_AUTO_SUPPORT = 3
DEFAULT_ASSIGN_SUGGEST_SCORE = 0.25
DEFAULT_ASSIGN_SUGGEST_SUPPORT = 2
DEFAULT_ASSIGN_TOP = 5


# 保留子包公开接口，但仅在调用方访问具体聚类或归属符号时加载重依赖。
_CLUSTER_EXPORTS = {
    "ClusterMember",
    "ClusterSummary",
    "CoverageReport",
    "MocDiagnoseReport",
    "OrphanNote",
    "OrphanSummary",
    "ResolutionSummary",
    "SuggestedReport",
    "adjusted_rand_index",
    "build_knn_graph",
    "build_resolution_summary",
    "cluster_labels",
    "compute_similarity",
    "extract_permanent_link_edges",
    "find_clusters",
    "fuse_explicit_links",
    "semantic_orphan_indices",
    "similarity_floor",
}

_ASSIGN_EXPORTS = {
    "EvidenceNeighbor",
    "MocAssignCandidate",
    "MocAssignResult",
    "MocCandidateInfo",
    "assign_moc_for_note",
    "classify_overview_mocs",
    "compute_corpus_link_degrees",
    "find_local_mutual_knn",
    "resolve_draft_link_ids",
    "score_moc_candidates",
}


def __getattr__(name: str) -> Any:
    """按需加载聚类或归属推荐接口，避免普通 CLI 启动加载重依赖。"""
    if name in _CLUSTER_EXPORTS:
        module = import_module(".cluster", __name__)
    elif name in _ASSIGN_EXPORTS:
        module = import_module(".assign", __name__)
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(module, name)
    globals()[name] = value
    return value


__all__ = [
    "ClusterMember",
    "ClusterSummary",
    "CoverageReport",
    "DEFAULT_ASSIGN_AUTO_MARGIN",
    "DEFAULT_ASSIGN_AUTO_SCORE",
    "DEFAULT_ASSIGN_AUTO_SUPPORT",
    "DEFAULT_ASSIGN_SUGGEST_SCORE",
    "DEFAULT_ASSIGN_SUGGEST_SUPPORT",
    "DEFAULT_ASSIGN_TOP",
    "DEFAULT_K",
    "DEFAULT_LINK_WEIGHT",
    "DEFAULT_MAX_SIZE",
    "DEFAULT_RESOLUTION",
    "DEFAULT_RESOLUTIONS",
    "DEFAULT_SEED",
    "EvidenceNeighbor",
    "MocAssignCandidate",
    "MocAssignResult",
    "MocCandidateInfo",
    "MocDiagnoseError",
    "MocDiagnoseReport",
    "OrphanNote",
    "OrphanSummary",
    "ResolutionSummary",
    "STABILITY_SEEDS",
    "SuggestedReport",
    "adjusted_rand_index",
    "assign_moc_for_note",
    "build_knn_graph",
    "build_resolution_summary",
    "classify_overview_mocs",
    "cluster_labels",
    "compute_corpus_link_degrees",
    "compute_similarity",
    "extract_permanent_link_edges",
    "find_clusters",
    "find_local_mutual_knn",
    "fuse_explicit_links",
    "resolve_draft_link_ids",
    "score_moc_candidates",
    "semantic_orphan_indices",
    "similarity_floor",
]
