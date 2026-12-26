"""纯语义聚类辅助函数的测试。"""

from pathlib import Path
from unittest.mock import MagicMock, patch

import networkx as nx
import numpy as np
import pytest

from jfox.bm25_index import BM25Index
from jfox.config import ZKConfig
from jfox.moc.cluster import (
    DEFAULT_K,
    DEFAULT_RESOLUTION,
    MAX_DENSE_CLUSTER_NOTES,
    MocDiagnoseError,
    ResolutionSummary,
    adjusted_rand_index,
    build_knn_graph,
    build_resolution_summary,
    classify_vector_id,
    cluster_labels,
    compute_similarity,
    diagnose_moc_density,
    find_clusters,
    semantic_orphan_indices,
    similarity_floor,
)
from jfox.models import NoteType
from jfox.note_index import NoteMeta

assert MAX_DENSE_CLUSTER_NOTES == 5000


VECTORS = np.array(
    [
        [1.0, 0.0, 0.0],
        [0.99, 0.01, 0.0],
        [0.0, 1.0, 0.0],
        [0.01, 0.99, 0.0],
        [0.0, 0.0, 1.0],
    ],
    dtype=np.float32,
)


def test_compute_similarity_normalizes_rows_and_zeros_diagonal():
    similarity = compute_similarity(VECTORS)

    assert similarity.shape == (5, 5)
    np.testing.assert_allclose(np.diag(similarity), 0.0)
    assert similarity[0, 1] > 0.99
    assert similarity[0, 2] < 0.1


def test_similarity_floor_computes_upper_triangle_percentile():
    similarity = np.array(
        [
            [0.0, 0.2, 0.8],
            [0.2, 0.0, 0.5],
            [0.8, 0.5, 0.0],
        ],
        dtype=np.float32,
    )

    assert similarity_floor(similarity, 50) == pytest.approx(0.5)
    assert similarity_floor(similarity, 0) == pytest.approx(0.2)
    assert similarity_floor(similarity, 100) == pytest.approx(0.8)


def test_similarity_floor_handles_small_matrix_and_invalid_inputs():
    assert similarity_floor(np.zeros((0, 0), dtype=np.float32), 90) == float("-inf")
    assert similarity_floor(np.zeros((1, 1), dtype=np.float32), 90) == float("-inf")
    with pytest.raises(ValueError, match="between 0 and 100"):
        similarity_floor(np.eye(2), -1)
    with pytest.raises(ValueError, match="between 0 and 100"):
        similarity_floor(np.eye(2), 101)
    with pytest.raises(ValueError, match="square"):
        similarity_floor(np.zeros((2, 3)), 50)


def test_build_knn_graph_requires_mutual_neighbors():
    # 0、1、2 构成紧密小团，3 的唯一近邻是 0，但 0 的 top-2 是 {1, 2} 不含 3 -> (0, 3) 不应连边。
    similarity = np.array(
        [
            [0.0, 0.9, 0.85, 0.4],
            [0.9, 0.0, 0.88, 0.1],
            [0.85, 0.88, 0.0, 0.1],
            [0.4, 0.1, 0.1, 0.0],
        ],
        dtype=np.float32,
    )

    graph = build_knn_graph(similarity, k=2)

    assert sorted(graph.edges()) == [(0, 1), (0, 2), (1, 2)]
    assert graph.degree(3) == 0


def test_build_knn_graph_clamps_k_and_filters_min_sim_and_non_positive():
    similarity = np.array(
        [
            [0.0, 0.9, 0.3, -0.5, 0.0],
            [0.9, 0.0, 0.2, 0.0, 0.0],
            [0.3, 0.2, 0.0, 0.0, 0.0],
            [-0.5, 0.0, 0.0, 0.0, 0.0],
            [0.0, 0.0, 0.0, 0.0, 0.0],
        ],
        dtype=np.float32,
    )

    graph = build_knn_graph(similarity, k=50)
    assert sorted(graph.edges()) == [(0, 1), (0, 2), (1, 2)]
    assert graph.degree(3) == 0
    assert graph.degree(4) == 0

    filtered = build_knn_graph(similarity, k=50, min_sim=0.5)
    assert sorted(filtered.edges()) == [(0, 1)]


def test_build_knn_graph_rejects_invalid_inputs():
    with pytest.raises(ValueError, match="at least 1"):
        build_knn_graph(np.eye(2), k=0)
    with pytest.raises(ValueError, match="square"):
        build_knn_graph(np.zeros((2, 3)), k=1)


def test_find_clusters_returns_two_pairs_and_one_semantic_orphan():
    similarity = compute_similarity(VECTORS)

    clusters = find_clusters(similarity, k=2, resolution=1.0, min_size=2)

    assert clusters == [[0, 1], [2, 3]]
    assert semantic_orphan_indices(5, clusters) == [4]


def test_find_clusters_sorted_by_size_then_first_member():
    similarity = compute_similarity(
        np.array(
            [
                [1.0, 0.0],
                [0.99, 0.01],
                [0.98, 0.02],
                [0.0, 1.0],
                [0.01, 0.99],
            ],
            dtype=np.float32,
        )
    )

    assert find_clusters(similarity, k=2, resolution=1.0, min_size=2) == [
        [0, 1, 2],
        [3, 4],
    ]


def test_compute_similarity_empty_matrix():
    similarity = compute_similarity(np.empty((0, 0), dtype=np.float32))

    assert similarity.shape == (0, 0)
    assert similarity.dtype == np.float32


def test_compute_similarity_zero_vector_is_finite():
    similarity = compute_similarity(np.array([[0.0, 0.0], [1.0, 0.0]], dtype=np.float32))

    assert np.isfinite(similarity).all()
    np.testing.assert_allclose(similarity, np.zeros((2, 2), dtype=np.float32))


def test_compute_similarity_rejects_non_matrix_input():
    with pytest.raises(ValueError, match="two-dimensional"):
        compute_similarity(np.array([1.0, 0.0], dtype=np.float32))


def test_find_clusters_rejects_invalid_inputs():
    with pytest.raises(ValueError, match="at least 2"):
        find_clusters(np.eye(2), k=1, resolution=1.0, min_size=1)

    with pytest.raises(ValueError, match="positive"):
        find_clusters(np.eye(2), k=1, resolution=0.0, min_size=2)

    with pytest.raises(ValueError, match="at least 1"):
        find_clusters(np.eye(2), k=0, resolution=1.0, min_size=2)

    with pytest.raises(ValueError, match="square"):
        find_clusters(np.zeros((2, 3)), k=1, resolution=1.0, min_size=2)


def test_find_clusters_all_unrelated_returns_no_clusters():
    similarity = np.zeros((3, 3), dtype=np.float32)

    assert find_clusters(similarity, k=2, resolution=1.0, min_size=2) == []
    assert semantic_orphan_indices(3, []) == [0, 1, 2]


def test_find_clusters_all_similar_returns_one_cluster():
    similarity = np.full((3, 3), 0.9, dtype=np.float32)
    np.fill_diagonal(similarity, 0.0)

    assert find_clusters(similarity, k=2, resolution=1.0, min_size=2) == [[0, 1, 2]]


def test_find_clusters_reuses_precomputed_graph():
    similarity = compute_similarity(VECTORS)
    graph = build_knn_graph(similarity, k=2)

    with patch("jfox.moc.cluster.build_knn_graph") as builder:
        clusters = find_clusters(similarity, k=2, resolution=1.0, min_size=2, graph=graph)

    builder.assert_not_called()
    assert clusters == [[0, 1], [2, 3]]


def test_ari_identical_and_relabeled_partitions_equal_one():
    assert adjusted_rand_index([0, 0, 1, 1, 2], [0, 0, 1, 1, 2]) == pytest.approx(1.0)
    assert adjusted_rand_index([0, 0, 1, 1, 2], [5, 5, 7, 7, 9]) == pytest.approx(1.0)


def test_ari_matches_hand_calculated_values():
    assert adjusted_rand_index([0, 0, 1, 1], [0, 0, 1, 2]) == pytest.approx(4 / 7)
    assert adjusted_rand_index([0, 0, 1, 1], [0, 1, 0, 1]) == pytest.approx(-0.5)
    assert adjusted_rand_index([0, 0, 0], [1, 2, 3]) == pytest.approx(0.0)


def test_ari_handles_degenerate_short_and_invalid_inputs():
    assert adjusted_rand_index([], []) == pytest.approx(1.0)
    assert adjusted_rand_index([0], [9]) == pytest.approx(1.0)
    assert adjusted_rand_index([0, 1, 2], [7, 8, 9]) == pytest.approx(1.0)
    assert adjusted_rand_index([0, 0, 0], [5, 5, 5]) == pytest.approx(1.0)
    with pytest.raises(ValueError, match="equal length"):
        adjusted_rand_index([0, 1], [0, 1, 2])


def test_cluster_labels_assigns_unique_labels_to_orphans():
    labels = cluster_labels(5, [[0, 1]])
    assert labels[0] == labels[1]
    assert len(set(labels[2:].tolist())) == 3
    assert labels[0] not in set(labels[2:].tolist())


def test_build_resolution_summary_reports_cluster_orphan_and_stability():
    similarity = compute_similarity(VECTORS)

    summary = build_resolution_summary(similarity, resolution=1.0, min_size=2, k=2)

    assert isinstance(summary, ResolutionSummary)
    assert summary.resolution == 1.0
    assert summary.cluster_count == 2
    assert summary.max_cluster_size == 2
    assert summary.orphan_count == 1
    assert summary.clusters == [[0, 1], [2, 3]]
    assert summary.stability_ari == pytest.approx(1.0)

    no_stability = build_resolution_summary(
        similarity, resolution=1.0, min_size=2, k=2, compute_stability=False
    )
    assert no_stability.stability_ari is None


def _permanent_meta(note_id: str, title: str, *, archived: bool = False) -> NoteMeta:
    return NoteMeta(
        id=note_id,
        title=title,
        type=NoteType.PERMANENT,
        filepath=str(Path(f"/notes/{note_id}.md")),
        archived=archived,
    )


class TestClassifyVectorId:
    """classify_vector_id 的三分判定（ghost / archived / live）。"""

    def test_classify_vector_id_ghost_when_id_not_in_permanent_meta(self):
        assert classify_vector_id("missing", {}) == "ghost"

    def test_classify_vector_id_ghost_when_permanent_meta_empty(self):
        assert classify_vector_id("p0", {}) == "ghost"

    def test_classify_vector_id_archived_when_meta_marked_archived(self):
        meta = _permanent_meta("a1", "A1", archived=True)
        assert classify_vector_id("a1", {"a1": meta}) == "archived"

    def test_classify_vector_id_live_when_meta_not_archived(self):
        meta = _permanent_meta("p0", "P0")
        assert classify_vector_id("p0", {"p0": meta}) == "live"


def test_diagnose_sorting_is_independent_of_vector_store_order():
    config = ZKConfig(base_dir=Path("/tmp/moc-test"))
    metas = [_permanent_meta("p0", "P0"), _permanent_meta("p1", "P1")]
    note_index = MagicMock()
    note_index.get_all_meta.return_value = metas
    graph = MagicMock()
    graph.build.return_value = graph
    graph.graph.in_degree.return_value = 0
    graph.graph.out_degree.return_value = 0
    bm25 = MagicMock(index_path=Path("x"), metadata_path=Path("y"), doc_ids=[], doc_types=[])

    def run(ids):
        vectors = {"p0": [1.0, 0.0], "p1": [0.99, 0.01]}
        store = MagicMock()
        store.get_all_embeddings.return_value = (
            ids,
            [None for _ in ids],
            np.array([vectors[note_id] for note_id in ids], dtype=np.float32),
        )
        with (
            patch("jfox.moc.cluster.get_note_index", return_value=note_index),
            patch("jfox.moc.cluster.VectorStore", return_value=store),
            patch("jfox.moc.cluster.BM25Index", return_value=bm25),
            patch("jfox.moc.cluster.KnowledgeGraph", return_value=graph),
        ):
            report = diagnose_moc_density(config, [1.0], 2, 1.0, 10)
        from jfox.moc.cli import report_to_dict

        return report_to_dict(report, kb="test")

    assert run(["p0", "p1"]) == run(["p1", "p0"])


def test_diagnose_filters_archived_and_orphan_vectors_and_enriches_graph():
    config = ZKConfig(base_dir=Path("/tmp/moc-test"))
    live_meta = [_permanent_meta(f"p{i}", f"Permanent {i}") for i in range(5)]
    archived = _permanent_meta("archived", "Archived", archived=True)
    vector_ids = [f"p{i}" for i in range(5)] + ["archived", "ghost"]
    vector_meta = [{"title": f"Vector {note_id}"} for note_id in vector_ids]
    embeddings = np.array(
        [
            [1.0, 0.0, 0.0],
            [0.99, 0.01, 0.0],
            [0.0, 1.0, 0.0],
            [0.01, 0.99, 0.0],
            [0.0, 0.0, 1.0],
            [1.0, 0.0, 0.0],
            [0.0, 1.0, 0.0],
        ],
        dtype=np.float32,
    )
    graph = MagicMock()
    graph.build.return_value = graph
    graph.graph.in_degree.side_effect = lambda note_id: {"p0": 4, "p1": 1}.get(note_id, 0)
    graph.graph.out_degree.side_effect = lambda note_id: 0

    bm25 = MagicMock(
        doc_ids=["p0", "p1", "p2", "p3", "p3", "archived", "ghost", "p4"],
        doc_types=[
            "permanent",
            "permanent",
            "permanent",
            "permanent",
            "permanent",
            "permanent",
            "permanent",
            "session",
        ],
    )
    note_index = MagicMock()
    note_index.get_all_meta.return_value = live_meta + [archived]
    vector_store = MagicMock()
    vector_store.get_all_embeddings.return_value = (vector_ids, vector_meta, embeddings)

    with (
        patch("jfox.moc.cluster.get_note_index", return_value=note_index),
        patch("jfox.moc.cluster.VectorStore", return_value=vector_store),
        patch("jfox.moc.cluster.BM25Index", return_value=bm25),
        patch("jfox.moc.cluster.KnowledgeGraph", return_value=graph),
    ):
        report = diagnose_moc_density(
            config,
            resolutions=[1.0],
            min_size=2,
            suggest_resolution=1.0,
            top=10,
            k=2,
        )

    assert report.coverage.filesystem == 5
    assert report.coverage.vector == 7
    assert report.coverage.vector_orphans == 1  # 仅 ghost
    assert report.coverage.archived_in_index == 1
    assert any(
        "Vector index contains 1 permanent orphan(s)" in warning
        for warning in report.coverage.warnings
    )
    assert report.coverage.bm25 == 4
    assert report.coverage.bm25_coverage_ratio == 0.8
    assert report.suggest is not None
    assert report.suggest.clusters[0].hub is not None
    assert all(
        member.id not in {"archived", "ghost"}
        for cluster in report.suggest.clusters
        for member in cluster.members
    )
    assert (
        report.suggest.clusters[0].hub.link_degree
        >= report.suggest.clusters[0].members[-1].link_degree
    )
    p2_orphan = next(note for note in report.orphans.notes if note.id == "p2")
    assert p2_orphan.mean_similarity > 0.0


def test_diagnose_graph_failure_falls_back_to_mean_similarity():
    config = ZKConfig(base_dir=Path("/tmp/moc-test"))
    metas = [_permanent_meta("p0", "P0"), _permanent_meta("p1", "P1")]
    graph = MagicMock()
    graph.build.side_effect = RuntimeError("graph unavailable")
    bm25 = MagicMock(doc_ids=[], doc_types=[])
    note_index = MagicMock()
    note_index.get_all_meta.return_value = metas
    vector_store = MagicMock()
    vector_store.get_all_embeddings.return_value = (
        ["p0", "p1"],
        [{"title": "P0"}, {"title": "P1"}],
        np.array([[1.0, 0.0], [0.99, 0.01]], dtype=np.float32),
    )

    with (
        patch("jfox.moc.cluster.get_note_index", return_value=note_index),
        patch("jfox.moc.cluster.VectorStore", return_value=vector_store),
        patch("jfox.moc.cluster.BM25Index", return_value=bm25),
        patch("jfox.moc.cluster.KnowledgeGraph", return_value=graph),
    ):
        report = diagnose_moc_density(
            config,
            resolutions=[1.0],
            min_size=2,
            suggest_resolution=1.0,
            top=10,
        )

    assert any("graph" in warning.lower() for warning in report.warnings)
    assert report.suggest is not None
    assert report.suggest.clusters[0].hub is not None
    assert report.suggest.clusters[0].hub.mean_similarity == max(
        member.mean_similarity for member in report.suggest.clusters[0].members
    )
    assert report.suggest.clusters[0].hub.mean_similarity > 0.9


def test_diagnose_all_orphan_vectors_returns_empty_clusters():
    config = ZKConfig(base_dir=Path("/tmp/moc-test"))
    metas = [_permanent_meta("p0", "P0", archived=True)]
    note_index = MagicMock()
    note_index.get_all_meta.return_value = metas
    vector_store = MagicMock()
    vector_store.get_all_embeddings.return_value = (
        ["p0", "ghost"],
        [None, {"title": "Ghost"}],
        np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32),
    )
    graph = MagicMock()
    graph.build.return_value = graph

    with (
        patch("jfox.moc.cluster.get_note_index", return_value=note_index),
        patch("jfox.moc.cluster.VectorStore", return_value=vector_store),
        patch(
            "jfox.moc.cluster.BM25Index",
            return_value=MagicMock(index_path=Path("x"), metadata_path=Path("y")),
        ),
        patch("jfox.moc.cluster.KnowledgeGraph", return_value=graph),
    ):
        report = diagnose_moc_density(config, [1.0], 2, 1.0, 10)

    assert report.coverage.vector_orphans == 1  # 仅 ghost；p0 是 archived
    assert report.coverage.archived_in_index == 1
    assert report.suggest is not None
    assert report.suggest.clusters == []
    assert report.resolution_sweep[0].orphan_count == 0
    assert report.resolution_sweep[0].stability_ari is None


def test_diagnose_counts_duplicate_live_rows_as_orphans():
    """live id 在 vector 索引中重复出现 → 计真孤儿（索引异常），不算 archived。"""
    config = ZKConfig(base_dir=Path("/tmp/moc-test"))
    metas = [_permanent_meta("p0", "P0")]
    note_index = MagicMock()
    note_index.get_all_meta.return_value = metas
    vector_store = MagicMock()
    vector_store.get_all_embeddings.return_value = (
        ["p0", "p0"],
        [None, None],
        np.array([[1.0, 0.0], [1.0, 0.0]], dtype=np.float32),
    )
    graph = MagicMock()
    graph.build.return_value = graph
    graph.graph.in_degree.return_value = 0
    graph.graph.out_degree.return_value = 0
    with (
        patch("jfox.moc.cluster.get_note_index", return_value=note_index),
        patch("jfox.moc.cluster.VectorStore", return_value=vector_store),
        patch(
            "jfox.moc.cluster.BM25Index",
            return_value=MagicMock(doc_ids=[], doc_types=[]),
        ),
        patch("jfox.moc.cluster.KnowledgeGraph", return_value=graph),
    ):
        report = diagnose_moc_density(config, [1.0], 2, 1.0, 10)

    assert report.coverage.vector_orphans == 1
    assert report.coverage.archived_in_index == 0


def test_diagnose_archived_only_rows_emit_no_orphan_warning():
    """vector 索引仅多含 archived 笔记时：不计孤儿、不发 orphan 警告。"""
    config = ZKConfig(base_dir=Path("/tmp/moc-test"))
    metas = [_permanent_meta("p0", "P0"), _permanent_meta("a1", "A1", archived=True)]
    note_index = MagicMock()
    note_index.get_all_meta.return_value = metas
    vector_store = MagicMock()
    vector_store.get_all_embeddings.return_value = (
        ["p0", "a1"],
        [None, None],
        np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32),
    )
    graph = MagicMock()
    graph.build.return_value = graph
    graph.graph.in_degree.return_value = 0
    graph.graph.out_degree.return_value = 0
    with (
        patch("jfox.moc.cluster.get_note_index", return_value=note_index),
        patch("jfox.moc.cluster.VectorStore", return_value=vector_store),
        patch(
            "jfox.moc.cluster.BM25Index",
            return_value=MagicMock(doc_ids=[], doc_types=[]),
        ),
        patch("jfox.moc.cluster.KnowledgeGraph", return_value=graph),
    ):
        report = diagnose_moc_density(config, [1.0], 2, 1.0, 10)

    assert report.coverage.vector_orphans == 0
    assert report.coverage.archived_in_index == 1
    assert not any(
        warning.startswith("Vector index contains") for warning in report.coverage.warnings
    )


def test_diagnose_includes_missing_vector_link_orphan_and_flags():
    config = ZKConfig(base_dir=Path("/tmp/moc-test"))
    metas = [_permanent_meta(f"p{i}", f"P{i}") for i in range(5)]
    note_index = MagicMock()
    note_index.get_all_meta.return_value = metas
    vector_store = MagicMock()
    vector_store.get_all_embeddings.return_value = (
        ["p0", "p1", "p2", "p4"],
        [None, None, None, None],
        np.array([[1.0, 0.0], [0.99, 0.01], [0.0, 1.0], [0.0, 0.0]], dtype=np.float32),
    )
    graph = MagicMock()
    graph.build.return_value = graph
    graph.graph.in_degree.side_effect = lambda note_id: {"p0": 1, "p1": 1, "p2": 1}.get(note_id, 0)
    graph.graph.out_degree.return_value = 0
    bm25 = MagicMock(index_path=Path("x"), metadata_path=Path("y"), doc_ids=[], doc_types=[])

    with (
        patch("jfox.moc.cluster.get_note_index", return_value=note_index),
        patch("jfox.moc.cluster.VectorStore", return_value=vector_store),
        patch("jfox.moc.cluster.BM25Index", return_value=bm25),
        patch("jfox.moc.cluster.KnowledgeGraph", return_value=graph),
    ):
        report = diagnose_moc_density(config, [1.0], 2, 1.0, 10, k=1)

    orphan = {note.id: note for note in report.orphans.notes}
    assert orphan["p2"].semantic_orphan is True
    assert orphan["p2"].link_orphan is False
    assert orphan["p3"].semantic_orphan is False
    assert orphan["p3"].link_orphan is True
    assert orphan["p4"].semantic_orphan is True
    assert orphan["p4"].link_orphan is True


def test_diagnose_graph_degree_covers_missing_vector_notes():
    config = ZKConfig(base_dir=Path("/tmp/moc-test"))
    metas = [
        _permanent_meta("p0", "P0"),
        _permanent_meta("p1", "P1"),
        _permanent_meta("linked-no-vector", "Linked without vector"),
        _permanent_meta("orphan-no-vector", "Orphan without vector"),
    ]
    note_index = MagicMock()
    note_index.get_all_meta.return_value = metas
    vector_store = MagicMock()
    vector_store.get_all_embeddings.return_value = (
        ["p0", "p1"],
        [None, None],
        np.array([[1.0, 0.0], [0.99, 0.01]], dtype=np.float32),
    )
    graph = MagicMock()
    graph.build.return_value = graph
    graph.graph.in_degree.side_effect = lambda note_id: {
        "p0": 1,
        "p1": 1,
        "linked-no-vector": 1,
    }.get(note_id, 0)
    graph.graph.out_degree.return_value = 0
    bm25 = MagicMock(index_path=Path("x"), metadata_path=Path("y"), doc_ids=[], doc_types=[])

    with (
        patch("jfox.moc.cluster.get_note_index", return_value=note_index),
        patch("jfox.moc.cluster.VectorStore", return_value=vector_store),
        patch("jfox.moc.cluster.BM25Index", return_value=bm25),
        patch("jfox.moc.cluster.KnowledgeGraph", return_value=graph),
    ):
        report = diagnose_moc_density(config, [1.0], 2, 1.0, 10)

    orphan = {note.id: note for note in report.orphans.notes}
    assert "linked-no-vector" not in orphan
    assert orphan["orphan-no-vector"].link_orphan is True
    assert orphan["orphan-no-vector"].semantic_orphan is False
    assert orphan["orphan-no-vector"].link_degree == 0


def test_diagnose_filesystem_failure_skips_unverified_semantic_clusters():
    config = ZKConfig(base_dir=Path("/tmp/moc-test"))
    vector_store = MagicMock()
    vector_store.get_all_embeddings.return_value = (
        ["archived", "ghost"],
        [{"title": "Archived"}, {"title": "Ghost"}],
        np.array([[1.0, 0.0], [0.99, 0.01]], dtype=np.float32),
    )
    with (
        patch("jfox.moc.cluster.get_note_index", side_effect=OSError("notes unreadable")),
        patch("jfox.moc.cluster.VectorStore", return_value=vector_store),
        patch("jfox.moc.cluster.BM25Index", side_effect=OSError("bm25 unreadable")),
    ):
        report = diagnose_moc_density(config, [1.0], 2, 1.0, 10)

    assert report.coverage.filesystem is None
    assert report.suggest is not None
    assert report.suggest.clusters == []
    assert report.resolution_sweep[0].cluster_count == 0
    assert report.resolution_sweep[0].max_cluster_size == 0
    assert report.resolution_sweep[0].orphan_count == 0
    assert report.resolution_sweep[0].stability_ari is None
    assert report.orphans.notes == []
    assert any("permanent scope unavailable" in warning.lower() for warning in report.warnings)
    assert any("semantic clustering was skipped" in warning.lower() for warning in report.warnings)
    assert report.coverage.vector_orphans == 0
    assert report.coverage.archived_in_index == 0


def test_diagnose_malformed_bm25_metadata_reports_invalid_and_na_coverage(tmp_path):
    config = ZKConfig(base_dir=tmp_path)
    bm25 = BM25Index(index_dir=config.zk_dir)
    assert bm25.add_document("p0", "indexed content", "permanent")
    (config.zk_dir / BM25Index.METADATA_FILENAME).write_text("{malformed", encoding="utf-8")

    invalid = BM25Index(index_dir=config.zk_dir)
    assert invalid.load_status == "invalid"
    assert invalid.load_error

    note_index = MagicMock()
    note_index.get_all_meta.return_value = [_permanent_meta("p0", "P0")]
    vector_store = MagicMock()
    vector_store.get_all_embeddings.return_value = (
        ["p0"],
        [None],
        np.array([[1.0, 0.0]], dtype=np.float32),
    )

    with (
        patch("jfox.moc.cluster.get_note_index", return_value=note_index),
        patch("jfox.moc.cluster.VectorStore", return_value=vector_store),
    ):
        report = diagnose_moc_density(config, [1.0], 2, 1.0, 10)

    assert report.coverage.bm25 is None
    assert report.coverage.bm25_coverage_ratio is None
    assert any("BM25 coverage unavailable" in warning for warning in report.warnings)


def test_diagnose_rejects_vector_length_mismatch():
    config = ZKConfig(base_dir=Path("/tmp/moc-test"))
    note_index = MagicMock()
    note_index.get_all_meta.return_value = [_permanent_meta("p0", "P0")]
    vector_store = MagicMock()
    vector_store.get_all_embeddings.return_value = (
        ["p0"],
        [None],
        np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32),
    )
    with (
        patch("jfox.moc.cluster.get_note_index", return_value=note_index),
        patch("jfox.moc.cluster.VectorStore", return_value=vector_store),
    ):
        with pytest.raises(MocDiagnoseError, match="embeddings_shape"):
            diagnose_moc_density(config, [1.0], 2, 1.0, 10)


def _run_diagnose_with_vector_count(note_count: int, dense_limit: int):
    config = ZKConfig(base_dir=Path("/tmp/moc-limit-test"))
    metas = [_permanent_meta(f"p{i}", f"P{i}") for i in range(note_count)]
    note_index = MagicMock()
    note_index.get_all_meta.return_value = metas
    vector_store = MagicMock()
    vector_store.get_all_embeddings.return_value = (
        [meta.id for meta in metas],
        [None] * note_count,
        np.ones((note_count, 2), dtype=np.float32),
    )
    bm25 = MagicMock(doc_ids=[], doc_types=[])
    graph = MagicMock()
    graph.build.return_value = graph
    graph.graph.in_degree.return_value = 0
    graph.graph.out_degree.return_value = 0

    with (
        patch("jfox.moc.cluster.MAX_DENSE_CLUSTER_NOTES", dense_limit),
        patch("jfox.moc.cluster.get_note_index", return_value=note_index),
        patch("jfox.moc.cluster.VectorStore", return_value=vector_store),
        patch("jfox.moc.cluster.BM25Index", return_value=bm25),
        patch("jfox.moc.cluster.KnowledgeGraph", return_value=graph),
    ):
        return diagnose_moc_density(config, [1.0], 2, 1.0, 10)


def test_diagnose_dense_limit_includes_exact_boundary():
    report = _run_diagnose_with_vector_count(note_count=2, dense_limit=2)

    assert report.coverage.filesystem == 2
    assert report.resolution_sweep[0].cluster_count == 1


def test_diagnose_dense_limit_rejects_above_boundary_without_truncation():
    with pytest.raises(MocDiagnoseError) as error:
        _run_diagnose_with_vector_count(note_count=3, dense_limit=2)

    message = str(error.value)
    assert "2" in message
    assert "稀疏" in message
    assert "分块" in message


def test_diagnose_dense_limit_counts_only_verified_unique_live_rows():
    config = ZKConfig(base_dir=Path("/tmp/moc-filtered-limit-test"))
    live = [_permanent_meta("p0", "P0"), _permanent_meta("p1", "P1")]
    archived = _permanent_meta("archived", "Archived", archived=True)
    vector_ids = ["p0", "p1", "p1"] + ["archived"] * 4 + [f"ghost-{i}" for i in range(5)]
    vector_store = MagicMock()
    vector_store.get_all_embeddings.return_value = (
        vector_ids,
        [None] * len(vector_ids),
        np.ones((len(vector_ids), 2), dtype=np.float32),
    )
    note_index = MagicMock()
    note_index.get_all_meta.return_value = live + [archived]
    graph = MagicMock()
    graph.build.return_value = graph
    graph.graph.in_degree.return_value = 0
    graph.graph.out_degree.return_value = 0

    with (
        patch("jfox.moc.cluster.MAX_DENSE_CLUSTER_NOTES", 2),
        patch("jfox.moc.cluster.get_note_index", return_value=note_index),
        patch("jfox.moc.cluster.VectorStore", return_value=vector_store),
        patch(
            "jfox.moc.cluster.BM25Index",
            return_value=MagicMock(doc_ids=[], doc_types=[]),
        ),
        patch("jfox.moc.cluster.KnowledgeGraph", return_value=graph),
        patch("jfox.moc.cluster.compute_similarity", wraps=compute_similarity) as compute,
    ):
        report = diagnose_moc_density(config, [1.0], 2, 1.0, 10)

    assert report.coverage.vector == len(vector_ids)
    assert report.coverage.vector_orphans == 6  # 1 live duplicate + 5 ghost
    assert report.coverage.archived_in_index == 4  # archived 重复 4 行如实计数
    assert compute.call_args.args[0].shape == (2, 2)
    assert report.resolution_sweep[0].cluster_count == 1


def test_diagnose_empty_vectors_raises_rebuild_hint():
    config = ZKConfig(base_dir=Path("/tmp/moc-test"))
    note_index = MagicMock()
    note_index.get_all_meta.return_value = [_permanent_meta("p0", "P0")]
    vector_store = MagicMock()
    vector_store.get_all_embeddings.return_value = ([], [], np.empty((0, 0), dtype=np.float32))

    with (
        patch("jfox.moc.cluster.get_note_index", return_value=note_index),
        patch("jfox.moc.cluster.VectorStore", return_value=vector_store),
    ):
        with pytest.raises(MocDiagnoseError, match="rebuild"):
            diagnose_moc_density(
                config,
                resolutions=[1.0],
                min_size=2,
                suggest_resolution=1.0,
                top=10,
            )


def test_find_clusters_splits_dense_cores_with_weak_bridge():
    """Louvain on mutual-kNN must split dense cores joined by a weak bridge."""
    similarity = np.zeros((10, 10), dtype=np.float32)
    for start in (0, 5):
        for left in range(start, start + 5):
            for right in range(left + 1, start + 5):
                similarity[left, right] = 0.8
                similarity[right, left] = 0.8
    similarity[2, 7] = 0.66
    similarity[7, 2] = 0.66

    clusters = find_clusters(similarity, k=DEFAULT_K, resolution=DEFAULT_RESOLUTION, min_size=3)

    assert clusters == [list(range(5)), list(range(5, 10))]


def test_find_clusters_complete_graph_stays_one_cluster():
    """A fully and strongly connected graph must not be over-split."""
    similarity = np.full((6, 6), 0.85, dtype=np.float32)
    np.fill_diagonal(similarity, 0.0)

    clusters = find_clusters(similarity, k=DEFAULT_K, resolution=DEFAULT_RESOLUTION, min_size=3)

    assert clusters == [list(range(6))]


def test_find_clusters_is_deterministic_and_uses_fixed_parameters():
    """The production call must be deterministic and use the selected Louvain settings."""
    similarity = np.zeros((10, 10), dtype=np.float32)
    for start in (0, 5):
        for left in range(start, start + 5):
            for right in range(left + 1, start + 5):
                similarity[left, right] = 0.8
                similarity[right, left] = 0.8
    similarity[2, 7] = 0.66
    similarity[7, 2] = 0.66

    with patch(
        "jfox.moc.cluster.community.louvain_communities",
        wraps=nx.community.louvain_communities,
    ) as louvain:
        runs = [
            find_clusters(similarity, k=DEFAULT_K, resolution=DEFAULT_RESOLUTION, min_size=3)
            for _ in range(3)
        ]

    assert runs[0] == runs[1] == runs[2]
    assert louvain.call_args.kwargs == {
        "weight": "weight",
        "resolution": 1.0,
        "seed": 42,
    }
