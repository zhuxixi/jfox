"""MOC 密度诊断的纯逻辑辅助函数与结果模型。"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import networkx as nx
import numpy as np
from networkx.algorithms import community

from ..bm25_index import BM25Index
from ..config import ZKConfig
from ..graph import KnowledgeGraph
from ..models import NoteType
from ..note_index import get_note_index
from ..similarity import classify_vector_id  # noqa: F401
from ..vector_store import VectorStore, VectorStoreReadError
from . import (
    DEFAULT_K,
    DEFAULT_LINK_WEIGHT,
    DEFAULT_MAX_SIZE,  # noqa: F401
    DEFAULT_RESOLUTION,
    DEFAULT_RESOLUTIONS,  # noqa: F401
    DEFAULT_SEED,
    STABILITY_SEEDS,
    MocDiagnoseError,
)

# 当前算法会构造 N×N 稠密矩阵，限制规模以避免内存无界增长。
MAX_DENSE_CLUSTER_NOTES = 5000
# 按行分块构建互为近邻图的默认块大小与单批互近邻比对元素预算（控制临时张量约 <= 8 MB）。
_KNN_CHUNK_SIZE = 256
_MUTUAL_CHECK_ELEMENT_BUDGET = 2 * 1024 * 1024


@dataclass
class ClusterMember:
    """参与语义聚类的笔记。"""

    id: str
    title: str
    link_degree: int = 0
    mean_similarity: float = 0.0


@dataclass
class ClusterSummary:
    """建议建立 MOC 的聚类及其代表成员。"""

    size: int
    members: List[ClusterMember] = field(default_factory=list)
    hub: Optional[ClusterMember] = None


@dataclass
class ResolutionSummary:
    """单个 Louvain 分辨率下的聚类分布与种子稳定性摘要。"""

    resolution: float
    cluster_count: int
    max_cluster_size: int
    orphan_count: int
    stability_ari: Optional[float] = None
    clusters: List[List[int]] = field(default_factory=list)


@dataclass
class CoverageReport:
    """文件系统及各索引中的永久笔记数量。"""

    filesystem: Optional[int] = 0
    vector: Optional[int] = 0
    vector_orphans: int = 0
    archived_in_index: int = 0
    bm25: Optional[int] = 0
    bm25_coverage_ratio: Optional[float] = None
    warnings: List[str] = field(default_factory=list)


@dataclass
class OrphanNote:
    """带有明确孤立来源标记的活跃永久笔记。"""

    id: str
    title: str
    link_orphan: bool
    semantic_orphan: bool
    link_degree: int = 0
    mean_similarity: float = 0.0


@dataclass
class OrphanSummary:
    """在语义或显式链接上未形成连接的笔记。"""

    count: int = 0
    notes: List[OrphanNote] = field(default_factory=list)


@dataclass
class SuggestedReport:
    """建议分辨率下选出的聚类详情。"""

    resolution: float
    k: int = DEFAULT_K
    min_sim_percentile: Optional[float] = None
    link_weight: float = DEFAULT_LINK_WEIGHT
    clusters: List[ClusterSummary] = field(default_factory=list)


@dataclass
class MocDiagnoseReport:
    """MOC 密度诊断服务返回的完整报告。"""

    coverage: CoverageReport
    resolution_sweep: List[ResolutionSummary] = field(default_factory=list)
    suggest: Optional[SuggestedReport] = None
    orphans: OrphanSummary = field(default_factory=OrphanSummary)
    warnings: List[str] = field(default_factory=list)


def compute_similarity(embeddings: np.ndarray) -> np.ndarray:
    """计算已存向量行的余弦相似度矩阵。

    零范数行保持为零，避免产生 NaN；对角线清零，因为笔记不应成为自己的语义邻居。
    """
    matrix = np.asarray(embeddings, dtype=np.float32)
    if matrix.ndim != 2:
        raise ValueError("embeddings must be a two-dimensional matrix")
    if matrix.shape[0] == 0:
        return np.empty((0, 0), dtype=np.float32)

    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    normalized = np.divide(matrix, norms, out=np.zeros_like(matrix), where=norms != 0)
    similarity = normalized @ normalized.T
    np.fill_diagonal(similarity, 0.0)
    return similarity


def similarity_floor(similarity: np.ndarray, percentile: float) -> float:
    """返回相似度矩阵上三角（不含对角线）元素的百分位值。

    用作互为近邻图的可选边权下限，含义与 S2 查重的百分位校准一致（#586）。
    少于两篇笔记时没有笔记对，返回 ``-inf``（即不过滤）。
    """
    if not np.isfinite(percentile) or not 0 <= percentile <= 100:
        raise ValueError("percentile must be between 0 and 100")
    matrix = np.asarray(similarity)
    if matrix.ndim != 2 or matrix.shape[0] != matrix.shape[1]:
        raise ValueError("similarity must be a square matrix")
    count = matrix.shape[0]
    if count < 2:
        return float("-inf")
    mask = np.triu(np.ones((count, count), dtype=bool), k=1)
    return float(np.percentile(matrix[mask], percentile))


def _select_top_k_neighbors(
    matrix: np.ndarray,
    effective_k: int,
    *,
    chunk_size: int = _KNN_CHUNK_SIZE,
) -> np.ndarray:
    """按行分块提取每行前 ``effective_k`` 个邻居索引（同分按列索引升序）。

    语义与 ``np.argsort(-ranking, axis=1, kind="stable")[:, :effective_k]``（对角线置
    ``-inf``）逐元素完全一致，但不构造 ``N×N`` 浮点副本或 ``int64`` 全量排序矩阵。
    """
    count = matrix.shape[0]
    neighbors = np.empty((count, effective_k), dtype=np.int32)
    for start in range(0, count, chunk_size):
        end = min(start + chunk_size, count)
        block = matrix[start:end].copy()
        row_offsets = np.arange(end - start)
        block[row_offsets, row_offsets + start] = -np.inf
        np.negative(block, out=block)
        cutoffs = np.partition(block, effective_k - 1, axis=1)[:, effective_k - 1]
        for local_row in range(end - start):
            row = block[local_row]
            cutoff = cutoffs[local_row]
            if np.isnan(cutoff):
                better = np.flatnonzero(~np.isnan(row))
                need = effective_k - better.size
                tied = np.flatnonzero(np.isnan(row))[:need]
            else:
                better = np.flatnonzero(row < cutoff)
                need = effective_k - better.size
                tied = np.flatnonzero(row == cutoff)[:need]
            if better.size > 1:
                better = better[np.argsort(row[better], kind="stable")]
            neighbors[start + local_row, : better.size] = better
            neighbors[start + local_row, better.size :] = tied
    return neighbors


def _add_complete_knn_edges(
    graph: nx.Graph,
    matrix: np.ndarray,
    min_sim: Optional[float],
    *,
    chunk_size: int = _KNN_CHUNK_SIZE,
) -> None:
    """全连接退化（effective_k == count - 1）的分块上三角构边快路径。"""
    count = matrix.shape[0]
    for start in range(0, count, chunk_size):
        end = min(start + chunk_size, count)
        block = matrix[start:end]
        rows_local, cols = np.where(block > 0)
        rows = rows_local + start
        upper = rows < cols
        rows = rows[upper]
        cols = cols[upper]
        if rows.size == 0:
            continue
        weights = matrix[rows, cols]
        if min_sim is not None:
            valid = weights.astype(np.float64, copy=False) >= min_sim
            rows = rows[valid]
            cols = cols[valid]
            weights = weights[valid]
        if rows.size > 0:
            graph.add_weighted_edges_from(
                (int(row), int(col), float(weight))
                for row, col, weight in zip(rows.tolist(), cols.tolist(), weights.tolist())
            )


def _add_mutual_knn_edges(
    graph: nx.Graph,
    matrix: np.ndarray,
    neighbors: np.ndarray,
    min_sim: Optional[float],
    *,
    chunk_size: int = _KNN_CHUNK_SIZE,
) -> None:
    """按行分块并以内存受限批次完成互为近邻相交与构边。"""
    count, effective_k = neighbors.shape
    pair_batch = max(1, _MUTUAL_CHECK_ELEMENT_BUDGET // effective_k)
    for start in range(0, count, chunk_size):
        end = min(start + chunk_size, count)
        u_block = np.repeat(np.arange(start, end, dtype=np.int32), effective_k)
        v_block = neighbors[start:end].ravel()
        upper = u_block < v_block
        u_block = u_block[upper]
        v_block = v_block[upper]
        if u_block.size == 0:
            continue
        weights = matrix[u_block, v_block]
        valid = weights > 0
        if min_sim is not None:
            valid &= weights.astype(np.float64, copy=False) >= min_sim
        u_block = u_block[valid]
        v_block = v_block[valid]
        weights = weights[valid]
        for batch_start in range(0, u_block.size, pair_batch):
            batch_end = batch_start + pair_batch
            u_batch = u_block[batch_start:batch_end]
            v_batch = v_block[batch_start:batch_end]
            w_batch = weights[batch_start:batch_end]
            mutual = np.any(neighbors[v_batch] == u_batch[:, None], axis=1)
            if np.any(mutual):
                graph.add_weighted_edges_from(
                    (int(row), int(col), float(weight))
                    for row, col, weight in zip(
                        u_batch[mutual].tolist(),
                        v_batch[mutual].tolist(),
                        w_batch[mutual].tolist(),
                    )
                )


def build_knn_graph(similarity: np.ndarray, k: int, min_sim: Optional[float] = None) -> nx.Graph:
    """构造互为近邻（mutual-kNN）加权图。

    每篇笔记取相似度最高的 ``k`` 个邻居（同分按索引稳定排序，排除自身），
    A、B 互在对方前 ``k`` 名时才连边，边权为相似度。相似度 ``<= 0`` 的边丢弃，
    设置 ``min_sim`` 时再丢弃低于下限的边。``k`` 超过 ``n-1`` 时自动截断。
    输入已是 ``float32`` 或 ``float64`` 时零拷贝保持原精度并按行分块构图，
    避免在大矩阵上产生 ``N×N`` 排序或布尔临时内存峰值。
    """
    if k < 1:
        raise ValueError("k must be at least 1")
    raw = np.asarray(similarity)
    if raw.ndim != 2 or raw.shape[0] != raw.shape[1]:
        raise ValueError("similarity must be a square matrix")
    matrix = raw if raw.dtype in (np.float32, np.float64) else raw.astype(np.float32)

    count = matrix.shape[0]
    graph = nx.Graph()
    graph.add_nodes_from(range(count))
    effective_k = min(k, count - 1)
    if effective_k < 1:
        return graph

    if effective_k == count - 1 and all(
        bool(np.all(np.isfinite(matrix[start : start + _KNN_CHUNK_SIZE])))
        for start in range(0, count, _KNN_CHUNK_SIZE)
    ):
        _add_complete_knn_edges(graph, matrix, min_sim)
        return graph

    neighbors = _select_top_k_neighbors(matrix, effective_k)
    _add_mutual_knn_edges(graph, matrix, neighbors, min_sim)
    return graph


def extract_permanent_link_edges(
    live_ids: Sequence[str],
    live_meta: Mapping[str, Any],
) -> List[Tuple[int, int]]:
    """仅提取活跃已向量化永久笔记之间的去重无向显式链接边（#732，防 MOC 泄漏）。

    同时校验源端与目标端均为未归档的 ``NoteType.PERMANENT`` 且位于 ``live_ids`` 中，
    自动剔除 ``structure`` / ``session`` / ``archived`` 节点、悬空 ID 与自环。
    """
    index_by_id = {note_id: index for index, note_id in enumerate(live_ids)}
    edges: set[Tuple[int, int]] = set()
    for source_idx, note_id in enumerate(live_ids):
        meta = live_meta.get(note_id)
        if meta is None or meta.type != NoteType.PERMANENT or meta.archived:
            continue
        for target_id in meta.links or ():
            target_idx = index_by_id.get(target_id)
            if target_idx is None or target_idx == source_idx:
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
    return sorted(edges)


def fuse_explicit_links(
    graph: nx.Graph,
    similarity: np.ndarray,
    edges: Sequence[Tuple[int, int]],
    link_weight: float = DEFAULT_LINK_WEIGHT,
    *,
    in_place: bool = False,
) -> nx.Graph:
    """将活跃永久笔记的显式链接按 ``sem_degsqrt`` 加权叠加至语义图（#732）。

    边权公式：``w = link_weight * sim[u, v] / sqrt(deg[u] * deg[v])``，
    其中 ``deg`` 为去重无向显式链接子图上的节点度。相似度 ``<= 0`` 或非有限的边跳过；
    ``link_weight == 0`` 或 ``edges`` 为空时直接返回与纯 mKNN 逐边逐权一致的图。
    """
    if not np.isfinite(link_weight) or link_weight < 0:
        raise ValueError("link_weight must be non-negative")
    matrix = np.asarray(similarity)
    if matrix.ndim != 2 or matrix.shape[0] != matrix.shape[1]:
        raise ValueError("similarity must be a square matrix")

    target = graph if in_place else graph.copy()
    if link_weight == 0 or not edges:
        return target

    count = matrix.shape[0]
    undirected: set[Tuple[int, int]] = set()
    for raw_u, raw_v in edges:
        u = int(raw_u)
        v = int(raw_v)
        if u < 0 or v < 0 or u >= count or v >= count:
            raise ValueError(f"edge node index out of range for size {count}: ({u}, {v})")
        if u not in target or v not in target:
            raise ValueError(f"edge node missing from graph: ({u}, {v})")
        if u == v:
            continue
        undirected.add((u, v) if u < v else (v, u))

    if not undirected:
        return target

    degrees = np.zeros(count, dtype=np.int32)
    for u, v in undirected:
        degrees[u] += 1
        degrees[v] += 1

    weight_scale = float(link_weight)
    for u, v in sorted(undirected):
        sim_uv = float(matrix[u, v])
        if not math.isfinite(sim_uv) or sim_uv <= 0.0:
            continue
        boost = weight_scale * sim_uv / math.sqrt(int(degrees[u]) * int(degrees[v]))
        if boost <= 0.0:
            continue
        if target.has_edge(u, v):
            target[u][v]["weight"] = float(target[u][v].get("weight", 0.0)) + boost
        else:
            target.add_edge(u, v, weight=boost)
    return target


def _sorted_communities(
    graph: nx.Graph, resolution: float, seed: int, nodes: Optional[Sequence[int]] = None
) -> List[List[int]]:
    """在（子）图上运行 Louvain，按 (-规模, 最小索引) 排序返回社区。"""
    target = graph if nodes is None else graph.subgraph(nodes)
    if target.number_of_nodes() == 0:
        return []
    communities = community.louvain_communities(
        target, weight="weight", resolution=resolution, seed=seed
    )
    return sorted(
        (sorted(members) for members in communities),
        key=lambda members: (-len(members), members[0]),
    )


def find_clusters(
    similarity: np.ndarray,
    k: int = DEFAULT_K,
    resolution: float = DEFAULT_RESOLUTION,
    min_size: int = 3,
    seed: int = DEFAULT_SEED,
    min_sim: Optional[float] = None,
    graph: Optional[nx.Graph] = None,
) -> List[List[int]]:
    """互为近邻图 + Louvain 扁平聚类。

    仅当 A、B 互在对方相似度前 ``k`` 名且相似度 ``> 0``（并满足可选 ``min_sim``）时建边，
    边权为余弦相似度。固定 ``seed=42`` 使相同输入的社区划分可复现。成员数少于
    ``min_size`` 的社区不报告，其节点成为语义孤儿。可传入预构建的 ``graph`` 以便
    在多分辨率扫描或稳定性复算中复用建图结果。
    """
    if min_size < 2:
        raise ValueError("min_size must be at least 2")
    if not np.isfinite(resolution) or resolution <= 0:
        raise ValueError("resolution must be positive")

    if graph is None:
        graph = build_knn_graph(similarity, k, min_sim=min_sim)
    return [
        members
        for members in _sorted_communities(graph, resolution, seed)
        if len(members) >= min_size
    ]


def cluster_labels(node_count: int, clusters: Sequence[Sequence[int]]) -> np.ndarray:
    """把簇列表转成逐节点标签；孤儿各自获得唯一标签（视为单点簇）。"""
    labels = np.arange(node_count, dtype=np.int64) + node_count
    for label, members in enumerate(clusters):
        labels[list(members)] = label
    return labels


def adjusted_rand_index(labels_a: Sequence[int], labels_b: Sequence[int]) -> float:
    """计算两组标签的 Adjusted Rand Index（1.0 表示分组完全一致）。

    纯 numpy 实现，避免核心路径依赖 scikit-learn。两组划分都退化
    （期望值等于上界）时返回 1.0，与 scikit-learn 约定一致。
    """
    first = np.asarray(labels_a)
    second = np.asarray(labels_b)
    if first.shape != second.shape or first.ndim != 1:
        raise ValueError("labels must be one-dimensional sequences of equal length")
    count = first.shape[0]
    if count < 2:
        return 1.0

    _, first_index = np.unique(first, return_inverse=True)
    _, second_index = np.unique(second, return_inverse=True)
    contingency = np.zeros((first_index.max() + 1, second_index.max() + 1), dtype=np.int64)
    np.add.at(contingency, (first_index, second_index), 1)

    def pairs(values: np.ndarray) -> float:
        values = values.astype(np.float64)
        return float(np.sum(values * (values - 1) / 2))

    index = pairs(contingency)
    first_pairs = pairs(contingency.sum(axis=1))
    second_pairs = pairs(contingency.sum(axis=0))
    expected = first_pairs * second_pairs / (count * (count - 1) / 2)
    maximum = (first_pairs + second_pairs) / 2
    if np.isclose(maximum, expected):
        return 1.0
    return float((index - expected) / (maximum - expected))


def semantic_orphan_indices(node_count: int, clusters: Sequence[Sequence[int]]) -> List[int]:
    """返回未出现在任何合格 Louvain 社区中的已排序节点索引。"""
    if node_count < 0:
        raise ValueError("node_count must not be negative")

    clustered = {index for cluster in clusters for index in cluster}
    return [index for index in range(node_count) if index not in clustered]


def build_resolution_summary(
    similarity: np.ndarray,
    resolution: float,
    min_size: int,
    *,
    k: int = DEFAULT_K,
    min_sim: Optional[float] = None,
    graph: Optional[nx.Graph] = None,
    compute_stability: bool = True,
) -> ResolutionSummary:
    """构建单个分辨率的分布与种子稳定性摘要。"""
    matrix = np.asarray(similarity)
    if matrix.ndim != 2 or matrix.shape[0] != matrix.shape[1]:
        raise ValueError("similarity must be a square matrix")

    node_count = matrix.shape[0]
    if graph is None:
        graph = build_knn_graph(matrix, k, min_sim=min_sim)
    clusters = find_clusters(
        matrix,
        k=k,
        resolution=resolution,
        min_size=min_size,
        seed=DEFAULT_SEED,
        min_sim=min_sim,
        graph=graph,
    )
    orphan_count = len(semantic_orphan_indices(node_count, clusters))

    stability_ari: Optional[float] = None
    if compute_stability and node_count > 0:
        base_labels = cluster_labels(node_count, clusters)
        scores = [
            adjusted_rand_index(
                base_labels,
                cluster_labels(
                    node_count,
                    find_clusters(
                        matrix,
                        k=k,
                        resolution=resolution,
                        min_size=min_size,
                        seed=seed,
                        min_sim=min_sim,
                        graph=graph,
                    ),
                ),
            )
            for seed in STABILITY_SEEDS
        ]
        stability_ari = float(np.mean(scores))

    return ResolutionSummary(
        resolution=float(resolution),
        cluster_count=len(clusters),
        max_cluster_size=max((len(cluster) for cluster in clusters), default=0),
        orphan_count=orphan_count,
        stability_ari=stability_ari,
        clusters=clusters,
    )


def _mean_similarity(similarity: np.ndarray, indices: Sequence[int], index: int) -> float:
    """返回成员与同簇其他成员的平均相似度。"""
    peers = [peer for peer in indices if peer != index]
    if not peers:
        return 0.0
    return float(np.mean(similarity[index, peers]))


def _cluster_members(
    cluster: Sequence[int],
    ids: Sequence[str],
    titles: Sequence[str],
    similarity: np.ndarray,
    link_degrees: Dict[str, int],
    graph_available: bool,
) -> ClusterSummary:
    """构建聚类详情并以确定性规则选择中心笔记。"""
    members = [
        ClusterMember(
            id=ids[index],
            title=titles[index],
            link_degree=link_degrees.get(ids[index], 0),
            mean_similarity=_mean_similarity(similarity, cluster, index),
        )
        for index in cluster
    ]
    if graph_available:
        hub = max(members, key=lambda member: (member.link_degree, -len(member.title), member.id))
    else:
        hub = max(members, key=lambda member: (member.mean_similarity, member.id))
    return ClusterSummary(size=len(members), members=members, hub=hub)


def diagnose_moc_density(
    config: ZKConfig,
    resolutions: Sequence[float],
    min_size: int,
    suggest_resolution: float,
    top: int,
    *,
    k: int = DEFAULT_K,
    min_sim_percentile: Optional[float] = None,
    link_weight: float = DEFAULT_LINK_WEIGHT,
    compute_stability: bool = True,
) -> MocDiagnoseReport:
    """诊断活跃永久笔记之间的语义密度。

    此函数只读取笔记元数据、索引和已存向量，不调用向量后端，也不修改索引或笔记。
    """
    if min_size < 2:
        raise ValueError("min_size must be at least 2")
    if top < 1:
        raise ValueError("top must be at least 1")
    if k < 1:
        raise ValueError("k must be at least 1")
    if not resolutions:
        raise ValueError("resolutions must not be empty")
    if any(not np.isfinite(value) or value <= 0 for value in resolutions):
        raise ValueError("resolutions must be positive")
    if not np.isfinite(suggest_resolution) or suggest_resolution <= 0:
        raise ValueError("suggest_resolution must be positive")
    if not any(np.isclose(value, suggest_resolution, atol=1e-9) for value in resolutions):
        raise ValueError("suggest_resolution must be included in resolutions")
    if min_sim_percentile is not None and (
        not np.isfinite(min_sim_percentile) or not 0 <= min_sim_percentile <= 100
    ):
        raise ValueError("min_sim_percentile must be between 0 and 100")
    if not np.isfinite(link_weight) or link_weight < 0:
        raise ValueError("link_weight must be non-negative")

    warnings: List[str] = []
    try:
        note_index = get_note_index(config)
        permanent_meta = {
            meta.id: meta for meta in note_index.get_all_meta() if meta.type == NoteType.PERMANENT
        }
        live_meta = {note_id: meta for note_id, meta in permanent_meta.items() if not meta.archived}
        filesystem_count: Optional[int] = len(live_meta)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        permanent_meta = {}
        live_meta = {}
        filesystem_count = None
        warnings.append(f"Filesystem coverage unavailable: {exc}")

    coverage = CoverageReport(filesystem=filesystem_count, warnings=[])

    vector_store = VectorStore(persist_directory=config.chroma_dir)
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
    coverage.vector = len(vector_ids)
    if not vector_ids:
        raise MocDiagnoseError("No permanent-note embeddings found; run `jfox index rebuild` first")

    records = []
    seen_live_ids = set()
    orphan_count = 0
    archived_count = 0
    if filesystem_count is None:
        warnings.append("Permanent scope unavailable; semantic clustering was skipped")
        warnings.append(
            f"Vector index contains {len(vector_ids)} permanent row(s); orphan verification skipped"
        )
    else:
        for index, note_id in enumerate(vector_ids):
            metadata = vector_metadata[index]
            if metadata is None:
                metadata = {}
            elif not isinstance(metadata, dict):
                raise MocDiagnoseError(
                    f"Corrupt permanent vector metadata for {note_id}: expected an object"
                )
            classification = classify_vector_id(note_id, permanent_meta)
            if classification == "archived":
                archived_count += 1
                continue
            if classification == "ghost" or note_id in seen_live_ids:
                orphan_count += 1
                continue
            seen_live_ids.add(note_id)
            records.append((note_id, live_meta[note_id].title, raw_embeddings[index]))
    records.sort(key=lambda record: record[0])
    live_ids = [record[0] for record in records]
    live_titles = [record[1] for record in records]
    title_by_id = {note_id: meta.title for note_id, meta in live_meta.items()}
    live_embeddings = [record[2] for record in records]
    coverage.vector_orphans = orphan_count
    coverage.archived_in_index = archived_count

    live_note_count = len(live_embeddings)
    if live_note_count > MAX_DENSE_CLUSTER_NOTES:
        raise MocDiagnoseError(
            f"当前稠密聚类算法最多支持 {MAX_DENSE_CLUSTER_NOTES} 条活跃永久笔记，"
            f"本次共有 {live_note_count} 条；未生成不完整建议。"
            "未来需改用稀疏图或分块算法，请缩小知识库范围后重试。"
        )

    embeddings = np.asarray(live_embeddings, dtype=np.float32).reshape(
        (len(live_embeddings), raw_embeddings.shape[1])
    )
    similarity = compute_similarity(embeddings)

    if filesystem_count is None:
        coverage.bm25 = None
        coverage.bm25_coverage_ratio = None
        warnings.append("BM25 coverage unavailable: permanent scope unavailable")
    else:
        try:
            bm25_index = BM25Index(index_dir=config.zk_dir)
            load_status = getattr(bm25_index, "load_status", "loaded")
            load_error = getattr(bm25_index, "load_error", None)
            if load_status in {"missing", "invalid"}:
                raise OSError(load_error or f"BM25 index load status is {load_status}")
            if getattr(bm25_index, "needs_rebuild", False) is True:
                raise OSError("BM25 index needs rebuild")
            bm25_ids = list(bm25_index.doc_ids)
            bm25_types = list(bm25_index.doc_types)
            if len(bm25_ids) != len(bm25_types):
                raise ValueError("BM25 document IDs and types have different lengths")
            live_bm25_ids = {
                note_id
                for note_id, note_type in zip(bm25_ids, bm25_types)
                if note_type == NoteType.PERMANENT.value and note_id in live_meta
            }
            coverage.bm25 = len(live_bm25_ids)
            coverage.bm25_coverage_ratio = (
                coverage.bm25 / coverage.filesystem if coverage.filesystem else None
            )
            if coverage.bm25_coverage_ratio is not None and coverage.bm25_coverage_ratio < 0.9:
                warnings.append(f"BM25 permanent coverage {coverage.bm25_coverage_ratio:.0%} < 90%")
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            coverage.bm25 = None
            coverage.bm25_coverage_ratio = None
            warnings.append(f"BM25 coverage unavailable: {exc}")
    if coverage.vector_orphans:
        warnings.append(f"Vector index contains {coverage.vector_orphans} permanent orphan(s)")
    coverage.warnings = list(warnings)

    min_sim = (
        similarity_floor(similarity, min_sim_percentile) if min_sim_percentile is not None else None
    )
    knn_graph = build_knn_graph(similarity, k=k, min_sim=min_sim)
    if link_weight > 0 and live_ids:
        perm_edges = extract_permanent_link_edges(live_ids, live_meta)
        knn_graph = fuse_explicit_links(
            knn_graph,
            similarity,
            perm_edges,
            link_weight=link_weight,
            in_place=True,
        )
    resolution_sweep = [
        build_resolution_summary(
            similarity,
            resolution,
            min_size,
            k=k,
            min_sim=min_sim,
            graph=knn_graph,
            compute_stability=compute_stability,
        )
        for resolution in resolutions
    ]
    matching = [
        summary
        for summary in resolution_sweep
        if np.isclose(summary.resolution, suggest_resolution, atol=1e-9)
    ]
    suggested_summary = matching[0]

    graph_available = False
    link_degrees: Dict[str, int] = {}
    warnings = list(coverage.warnings)
    try:
        knowledge_graph = KnowledgeGraph(config).build()
        graph_available = True
        link_degrees = {
            note_id: knowledge_graph.graph.in_degree(note_id)
            + knowledge_graph.graph.out_degree(note_id)
            for note_id in live_meta
        }
    except Exception as exc:
        warnings.append(f"Knowledge graph unavailable: {exc}")

    detailed_clusters = [
        _cluster_members(
            cluster,
            live_ids,
            live_titles,
            similarity,
            link_degrees,
            graph_available,
        )
        for cluster in suggested_summary.clusters
    ]
    detailed_clusters.sort(
        key=lambda cluster: (
            -cluster.size,
            cluster.hub.title if cluster.hub else "",
            cluster.hub.id if cluster.hub else "",
        )
    )
    suggested = SuggestedReport(
        resolution=suggested_summary.resolution,
        k=k,
        min_sim_percentile=min_sim_percentile,
        link_weight=link_weight,
        clusters=detailed_clusters[:top],
    )

    semantic_orphan_indices_set = set(
        semantic_orphan_indices(len(live_ids), suggested_summary.clusters)
    )
    semantic_orphan_ids = {live_ids[index] for index in semantic_orphan_indices_set}
    graph_orphan_ids = {
        note_id for note_id in live_meta if graph_available and link_degrees.get(note_id, 0) == 0
    }
    orphan_ids = sorted(semantic_orphan_ids | graph_orphan_ids)
    vector_index_by_id = {note_id: index for index, note_id in enumerate(live_ids)}
    orphan_notes = []
    for note_id in orphan_ids:
        index = vector_index_by_id.get(note_id)
        mean_similarity = float(np.mean(similarity[index])) if index is not None else 0.0
        orphan_notes.append(
            OrphanNote(
                id=note_id,
                title=title_by_id.get(note_id, note_id),
                link_orphan=note_id in graph_orphan_ids,
                semantic_orphan=note_id in semantic_orphan_ids,
                link_degree=link_degrees.get(note_id, 0),
                mean_similarity=mean_similarity,
            )
        )

    return MocDiagnoseReport(
        coverage=coverage,
        resolution_sweep=resolution_sweep,
        suggest=suggested,
        orphans=OrphanSummary(count=len(orphan_notes), notes=orphan_notes),
        warnings=warnings,
    )
