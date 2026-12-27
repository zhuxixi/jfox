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


# 保留子包公开接口，但仅在调用方访问具体聚类符号时加载重依赖。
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


def __getattr__(name: str) -> Any:
    """按需加载聚类接口，避免普通 CLI 启动加载重依赖。"""
    if name not in _CLUSTER_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    cluster_module = import_module(".cluster", __name__)
    value = getattr(cluster_module, name)
    globals()[name] = value
    return value


__all__ = [
    "ClusterMember",
    "ClusterSummary",
    "CoverageReport",
    "DEFAULT_K",
    "DEFAULT_LINK_WEIGHT",
    "DEFAULT_MAX_SIZE",
    "DEFAULT_RESOLUTION",
    "DEFAULT_RESOLUTIONS",
    "DEFAULT_SEED",
    "MocDiagnoseError",
    "MocDiagnoseReport",
    "OrphanNote",
    "OrphanSummary",
    "ResolutionSummary",
    "STABILITY_SEEDS",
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
]
