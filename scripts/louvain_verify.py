#!/usr/bin/env python3
"""MOC 聚类算法评估脚本（#710）：旧「阈值图 + Louvain」对照新「互为近邻图 + Louvain」。

以知识库中已有的 structure 笔记（MOC）为标准答案，比较两种算法的分组质量，
用于标定新算法默认参数，并作为删除阈值模式前的评估闸门。只读，不修改任何笔记或索引。

评估指标：
    - 成对精确率 / 召回率 / F1：只在「至少属于一个 MOC」的笔记之间统计笔记对，
      两篇笔记共属任一 MOC 即为正例；预测中同簇即为预测正例（孤儿视为单点簇）。
    - ARI：只在「恰好属于一个 MOC」的笔记上计算，1.0 表示与 MOC 分组完全一致。
    - 全库指标：簇数、最大簇、超过护栏（默认 150）的簇数、孤儿率、
      种子稳定性（seed 43-46 与 42 的平均 ARI）。

注意：已有 MOC 可能部分由旧阈值算法生成，标准答案天然偏向旧算法，解读时需同时看精确率与召回率。

用法：
    uv run python scripts/louvain_verify.py
    uv run python scripts/louvain_verify.py --kb jfox --resolutions 1.0,1.5,2.0 --ks 10,15
    uv run python scripts/louvain_verify.py --min-sim-percentiles none,90 --show-titles 5
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import networkx as nx
import numpy as np
from networkx.algorithms import community

# 直接 python 运行时补充 jfox 包路径（uv run 环境下不需要）
repo_root = Path(__file__).parent.parent
sys.path.insert(0, str(repo_root))

from jfox.config import ZKConfig, use_kb  # noqa: E402
from jfox.config import config as jfox_config  # noqa: E402
from jfox.moc import (  # noqa: E402
    DEFAULT_K,
    DEFAULT_LINK_WEIGHT,
    DEFAULT_MAX_SIZE,
    DEFAULT_SEED,
    STABILITY_SEEDS,
)
from jfox.moc.cluster import (  # noqa: E402
    adjusted_rand_index,
    build_knn_graph,
    cluster_labels,
    compute_similarity,
    extract_permanent_link_edges,
    find_clusters,
    fuse_explicit_links,
    similarity_floor,
)
from jfox.models import NoteType  # noqa: E402
from jfox.note_index import get_note_index  # noqa: E402
from jfox.similarity import filter_live_records  # noqa: E402
from jfox.vector_store import VectorStore  # noqa: E402


@dataclass
class EvalRow:
    """单组参数的评估结果。"""

    label: str
    cluster_count: int
    max_size: int
    oversized: int
    orphan_rate: float
    stability: Optional[float]
    precision: float
    recall: float
    f1: float
    ari: float


def legacy_threshold_clusters(
    similarity: np.ndarray, threshold: float, resolution: float, min_size: int, seed: int
) -> List[List[int]]:
    """仅为对照复现 #710 之前的「阈值图 + Louvain」算法，不供生产代码使用。"""
    graph = nx.Graph()
    graph.add_nodes_from(range(similarity.shape[0]))
    rows, columns = np.where(np.triu(similarity > threshold, k=1))
    graph.add_weighted_edges_from(
        (int(row), int(column), float(similarity[row, column]))
        for row, column in zip(rows.tolist(), columns.tolist())
    )
    communities = community.louvain_communities(
        graph, weight="weight", resolution=resolution, seed=seed
    )
    clusters = [sorted(members) for members in communities if len(members) >= min_size]
    return sorted(clusters, key=lambda members: (-len(members), members[0]))


def load_corpus(
    kb: Optional[str],
) -> Tuple[List[str], List[str], np.ndarray, List[List[int]], List[str], List[Tuple[int, int]]]:
    """加载在库永久笔记向量、MOC 标准答案以及严格防泄漏的活跃 permanent 显式链接边。"""
    with use_kb(kb):
        active_config = ZKConfig.for_kb(jfox_config.base_dir)
        all_meta = get_note_index(active_config).get_all_meta()
        permanent_meta = {meta.id: meta for meta in all_meta if meta.type == NoteType.PERMANENT}
        vector_ids, vector_meta, embeddings = VectorStore(
            active_config.chroma_dir
        ).get_all_embeddings("permanent")
    records = filter_live_records(vector_ids, vector_meta, embeddings, permanent_meta)
    index_by_id = {note_id: index for index, note_id in enumerate(records.ids)}
    live_permanent_meta = {
        note_id: meta for note_id, meta in permanent_meta.items() if not meta.archived
    }
    perm_edges = extract_permanent_link_edges(records.ids, live_permanent_meta)

    moc_members: List[List[int]] = []
    moc_titles: List[str] = []
    for meta in sorted(all_meta, key=lambda item: item.id):
        if meta.type != NoteType.STRUCTURE or meta.archived:
            continue
        members = sorted({index_by_id[link] for link in meta.links if link in index_by_id})
        if len(members) >= 2:
            moc_members.append(members)
            moc_titles.append(meta.title)
    return records.ids, records.titles, records.matrix, moc_members, moc_titles, perm_edges


def pair_metrics(
    labels: np.ndarray, moc_members: Sequence[Sequence[int]]
) -> Tuple[float, float, float]:
    """在 MOC 覆盖的笔记之间计算成对精确率、召回率与 F1。"""
    covered = sorted({index for members in moc_members for index in members})
    if len(covered) < 2:
        return 0.0, 0.0, 0.0
    position = {index: offset for offset, index in enumerate(covered)}
    membership = np.zeros((len(covered), len(moc_members)), dtype=bool)
    for moc_index, members in enumerate(moc_members):
        for index in members:
            membership[position[index], moc_index] = True
    truth = (membership.astype(np.int64) @ membership.T.astype(np.int64)) > 0
    covered_labels = labels[covered]
    predicted = covered_labels[:, None] == covered_labels[None, :]
    upper = np.triu(np.ones_like(truth, dtype=bool), k=1)
    true_positive = int(np.sum(truth & predicted & upper))
    predicted_positive = int(np.sum(predicted & upper))
    actual_positive = int(np.sum(truth & upper))
    precision = true_positive / predicted_positive if predicted_positive else 0.0
    recall = true_positive / actual_positive if actual_positive else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return precision, recall, f1


def single_moc_ari(labels: np.ndarray, moc_members: Sequence[Sequence[int]]) -> float:
    """只在恰好属于一个 MOC 的笔记上计算预测分组与 MOC 分组的 ARI。"""
    owners: Dict[int, List[int]] = {}
    for moc_index, members in enumerate(moc_members):
        for index in members:
            owners.setdefault(index, []).append(moc_index)
    single = sorted(index for index, moc_list in owners.items() if len(moc_list) == 1)
    if len(single) < 2:
        return 0.0
    truth = [owners[index][0] for index in single]
    return adjusted_rand_index(truth, labels[single].tolist())


def evaluate(
    label: str,
    clusters: Sequence[Sequence[int]],
    node_count: int,
    moc_members: Sequence[Sequence[int]],
    max_size_guard: int,
    stability: Optional[float] = None,
) -> EvalRow:
    """汇总一组聚类结果的全库指标与 MOC 对照指标。"""
    labels = cluster_labels(node_count, clusters)
    clustered = sum(len(members) for members in clusters)
    precision, recall, f1 = pair_metrics(labels, moc_members)
    return EvalRow(
        label=label,
        cluster_count=len(clusters),
        max_size=max((len(members) for members in clusters), default=0),
        oversized=sum(1 for members in clusters if len(members) > max_size_guard),
        orphan_rate=(node_count - clustered) / node_count if node_count else 0.0,
        stability=stability,
        precision=precision,
        recall=recall,
        f1=f1,
        ari=single_moc_ari(labels, moc_members),
    )


def parse_floats(raw: str) -> List[float]:
    """解析逗号分隔的浮点数列表。"""
    return [float(value) for value in raw.split(",") if value.strip()]


def parse_percentiles(raw: str) -> List[Optional[float]]:
    """解析百分位下限列表，``none`` 表示不设下限。"""
    values: List[Optional[float]] = []
    for value in raw.split(","):
        stripped = value.strip().lower()
        if stripped:
            values.append(None if stripped == "none" else float(stripped))
    return values


def print_rows(rows: Sequence[EvalRow]) -> None:
    """以固定宽度表格打印评估结果。"""
    header = (
        f"{'algorithm':<34} {'clusters':>8} {'max':>5} {'over':>5} {'orphan':>7} "
        f"{'stab':>6} {'P':>6} {'R':>6} {'F1':>6} {'ARI':>6}"
    )
    print(header)
    print("-" * len(header))
    for row in rows:
        stability = f"{row.stability:.3f}" if row.stability is not None else "-"
        print(
            f"{row.label:<34} {row.cluster_count:>8} {row.max_size:>5} {row.oversized:>5} "
            f"{row.orphan_rate:>7.1%} {stability:>6} {row.precision:>6.3f} {row.recall:>6.3f} "
            f"{row.f1:>6.3f} {row.ari:>6.3f}"
        )


def main() -> None:
    """运行评估流程。"""
    parser = argparse.ArgumentParser(description="评估 MOC 聚类算法（以已有 MOC 为标准答案）")
    parser.add_argument("--kb", default=None, help="知识库名称（默认当前知识库）")
    parser.add_argument("--threshold", type=float, default=0.75, help="旧算法对照阈值")
    parser.add_argument("--legacy-resolution", type=float, default=1.0, help="旧算法 resolution")
    parser.add_argument("--resolutions", default="1.0,1.5,2.0,3.0", help="新算法 resolution 列表")
    parser.add_argument("--ks", default=str(DEFAULT_K), help="新算法 k 列表")
    parser.add_argument("--min-sim-percentiles", default="none", help="相似度下限百分位列表")
    parser.add_argument(
        "--link-weights",
        default=f"0,{DEFAULT_LINK_WEIGHT:g}",
        help="活跃 permanent 显式链接融合权重列表（0 表示纯语义 mKNN）",
    )
    parser.add_argument("--min-size", type=int, default=3)
    parser.add_argument("--max-size", type=int, default=DEFAULT_MAX_SIZE)
    parser.add_argument("--no-stability", action="store_true", help="跳过种子稳定性计算")
    parser.add_argument(
        "--show-titles", type=int, default=0, help="打印最佳参数下前 N 个簇的标题样本"
    )
    args = parser.parse_args()

    ids, titles, matrix, moc_members, moc_titles, perm_edges = load_corpus(args.kb)
    similarity = compute_similarity(matrix)
    node_count = len(ids)
    covered = len({index for members in moc_members for index in members})
    print(
        f"知识库: {args.kb or 'current'} | 在库永久笔记: {node_count} | "
        f"MOC: {len(moc_members)} | 活跃 P↔P 链接: {len(perm_edges)}"
    )
    print(
        f"MOC 覆盖笔记: {covered} | "
        + ", ".join(f"{title}({len(members)})" for title, members in zip(moc_titles, moc_members))
    )
    print()

    rows: List[EvalRow] = []
    legacy = legacy_threshold_clusters(
        similarity, args.threshold, args.legacy_resolution, args.min_size, DEFAULT_SEED
    )
    legacy_stability = None
    if not args.no_stability and node_count > 0:
        base = cluster_labels(node_count, legacy)
        legacy_stability = float(
            np.mean(
                [
                    adjusted_rand_index(
                        base,
                        cluster_labels(
                            node_count,
                            legacy_threshold_clusters(
                                similarity,
                                args.threshold,
                                args.legacy_resolution,
                                args.min_size,
                                seed,
                            ),
                        ),
                    )
                    for seed in STABILITY_SEEDS
                ]
            )
        )
    rows.append(
        evaluate(
            f"legacy thr={args.threshold} res={args.legacy_resolution}",
            legacy,
            node_count,
            moc_members,
            max_size_guard=args.max_size,
            stability=legacy_stability,
        )
    )

    best: Optional[Tuple[float, str, List[List[int]]]] = None
    link_weights = parse_floats(args.link_weights)
    for percentile in parse_percentiles(args.min_sim_percentiles):
        min_sim = similarity_floor(similarity, percentile) if percentile is not None else None
        for k in [int(value) for value in parse_floats(args.ks)]:
            base_graph = build_knn_graph(similarity, k, min_sim=min_sim)
            for link_weight in link_weights:
                graph = fuse_explicit_links(
                    base_graph, similarity, perm_edges, link_weight=link_weight
                )
                for resolution in parse_floats(args.resolutions):
                    clusters = find_clusters(
                        similarity,
                        k=k,
                        resolution=resolution,
                        min_size=args.min_size,
                        seed=DEFAULT_SEED,
                        min_sim=min_sim,
                        graph=graph,
                    )
                    stability = None
                    if not args.no_stability and node_count > 0:
                        base = cluster_labels(node_count, clusters)
                        stability = float(
                            np.mean(
                                [
                                    adjusted_rand_index(
                                        base,
                                        cluster_labels(
                                            node_count,
                                            find_clusters(
                                                similarity,
                                                k=k,
                                                resolution=resolution,
                                                min_size=args.min_size,
                                                seed=seed,
                                                min_sim=min_sim,
                                                graph=graph,
                                            ),
                                        ),
                                    )
                                    for seed in STABILITY_SEEDS
                                ]
                            )
                        )
                    pct_label = f" p{percentile:g}" if percentile is not None else ""
                    lw_label = f" lw={link_weight:g}" if link_weight > 0 else ""
                    label = f"mknn k={k} res={resolution:g}{pct_label}{lw_label}"
                    row = evaluate(
                        label,
                        clusters,
                        node_count,
                        moc_members,
                        max_size_guard=args.max_size,
                        stability=stability,
                    )
                    rows.append(row)
                    if best is None or row.f1 > best[0]:
                        best = (row.f1, label, clusters)

    print_rows(rows)
    if best is not None and args.show_titles > 0:
        print(f"\n最佳 F1 参数 {best[1]} 的前 {args.show_titles} 个簇：")
        for idx, members in enumerate(best[2][: args.show_titles]):
            sample = " / ".join(titles[index][:20] for index in members[:6])
            print(f"  [{idx}] {len(members)} 篇 | {sample}")


if __name__ == "__main__":
    main()
