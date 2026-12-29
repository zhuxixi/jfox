"""单条笔记 MOC 归属推荐纯逻辑与服务边界单元测试（#751）。

Naming discipline: keep filenames and test function names free of conftest
auto-mark keywords (search/suggest/query/bulk/batch/large/many/vector/semantic/embedding)
so Fast CI (`-m "not embedding and not slow"`) runs 100% of cases here.
"""

from __future__ import annotations

import math
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from jfox.config import ZKConfig
from jfox.moc import (
    DEFAULT_ASSIGN_AUTO_MARGIN,
    DEFAULT_ASSIGN_AUTO_SCORE,
    DEFAULT_ASSIGN_AUTO_SUPPORT,
    DEFAULT_K,
    DEFAULT_LINK_WEIGHT,
    MocDiagnoseError,
)
from jfox.moc.assign import (
    MocCandidateInfo,
    assign_moc_for_note,
    classify_overview_mocs,
    compute_corpus_link_degrees,
    find_local_mutual_knn,
    resolve_draft_link_ids,
    score_moc_candidates,
)
from jfox.moc.cluster import build_knn_graph, compute_similarity
from jfox.models import Note, NoteType

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _meta(
    note_id: str,
    title: str,
    *,
    note_type: NoteType = NoteType.PERMANENT,
    archived: bool = False,
    links: list[str] | None = None,
    filepath: str = "/tmp/dummy.md",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=note_id,
        title=title,
        type=note_type,
        archived=archived,
        links=list(links or []),
        filepath=filepath,
    )


class TestOverviewMocFilter:
    """L0 总览地图识别边界测试（A1）。"""

    def test_overview_requires_at_least_two_active_structure_links(self) -> None:
        structs = {
            "l0": _meta("l0", "总览", note_type=NoteType.STRUCTURE, links=["l1_a", "l1_b"]),
            "l1_a": _meta("l1_a", "专题 A", note_type=NoteType.STRUCTURE, links=["l1_b", "p1"]),
            "l1_b": _meta("l1_b", "专题 B", note_type=NoteType.STRUCTURE, links=["l1_b", "p2"]),
            "l0_archived_targets": _meta(
                "l0_archived_targets",
                "仅指归档",
                note_type=NoteType.STRUCTURE,
                links=["arch_s1", "arch_s2"],
            ),
            "arch_s1": _meta("arch_s1", "旧 MOC 1", note_type=NoteType.STRUCTURE, archived=True),
            "arch_s2": _meta("arch_s2", "旧 MOC 2", note_type=NoteType.STRUCTURE, archived=True),
        }

        overview = classify_overview_mocs(structs)

        assert overview == {"l0"}

    def test_overview_ignores_archived_l0_and_self_loops(self) -> None:
        structs = {
            "l0_arch": _meta(
                "l0_arch",
                "已归档总览",
                note_type=NoteType.STRUCTURE,
                archived=True,
                links=["l1_a", "l1_b"],
            ),
            "l1_a": _meta("l1_a", "专题 A", note_type=NoteType.STRUCTURE, links=["l1_a", "l1_b"]),
            "l1_b": _meta("l1_b", "专题 B", note_type=NoteType.STRUCTURE, links=[]),
        }

        assert classify_overview_mocs(structs) == set()


class TestLocalMutualKnn:
    """局部 mKNN 与全量 build_knn_graph 等价性及异常边界（A1）。"""

    @pytest.mark.parametrize("k", [1, 3, 5, 12])
    def test_mknn_matches_full_build_knn_graph_edges(self, k: int) -> None:
        rng = np.random.default_rng(751)
        matrix = rng.standard_normal((24, 16)).astype(np.float32)
        full_sim = compute_similarity(matrix)
        full_graph = build_knn_graph(full_sim, k=k)

        for idx in range(matrix.shape[0]):
            local = find_local_mutual_knn(matrix[idx], matrix, k=k, exclude_index=idx)
            local_map = {nbr: sim for nbr, sim in local}
            expected_nbrs = set(full_graph.neighbors(idx))
            assert set(local_map.keys()) == expected_nbrs
            for nbr, sim in local_map.items():
                assert math.isclose(
                    sim, float(full_graph[idx][nbr]["weight"]), rel_tol=1e-5, abs_tol=1e-6
                )

    def test_mknn_excludes_self_and_handles_ties_deterministically(self) -> None:
        # 全等向量在 N > k 时，前 k 个索引互为近邻，末尾追加新查询被按稳定顺序截断
        matrix = np.ones((6, 4), dtype=np.float32)
        new_query = np.ones(4, dtype=np.float32)

        assert find_local_mutual_knn(new_query, matrix, k=3) == []
        # 当 k >= N 时，所有有效节点都在前 k 名内
        all_mutual = find_local_mutual_knn(new_query, matrix, k=6)
        assert [idx for idx, _ in all_mutual] == [0, 1, 2, 3, 4, 5]

    def test_mknn_zero_norm_nan_and_empty_corpus(self) -> None:
        matrix = np.array([[1.0, 0.0], [0.0, 1.0], [0.0, 0.0]], dtype=np.float32)
        assert find_local_mutual_knn(np.array([0.0, 0.0], dtype=np.float32), matrix, k=2) == []
        assert (
            find_local_mutual_knn(np.array([float("nan"), 1.0], dtype=np.float32), matrix, k=2)
            == []
        )
        assert (
            find_local_mutual_knn(
                np.array([1.0, 0.0], dtype=np.float32), np.empty((0, 2), dtype=np.float32), k=2
            )
            == []
        )

    def test_mknn_invalid_arguments_raise(self) -> None:
        matrix = np.eye(3, dtype=np.float32)
        with pytest.raises(ValueError, match="k must be at least 1"):
            find_local_mutual_knn(matrix[0], matrix, k=0)
        with pytest.raises(ValueError, match="dimension"):
            find_local_mutual_knn(np.ones(2, dtype=np.float32), matrix, k=2)
        with pytest.raises(ValueError, match="exclude_index"):
            find_local_mutual_knn(matrix[0], matrix, k=2, exclude_index=9)


class TestCorpusLinkDegrees:
    """活跃 P↔P 显式链接度计算（零泄漏）。"""

    def test_degrees_exclude_target_archived_structure_and_dedup_bidirectional(self) -> None:
        live_ids = ["p0", "p1", "p2", "p3"]
        live_meta = {
            "p0": _meta("p0", "P0", links=["p1", "p2", "s0", "arch"]),
            "p1": _meta("p1", "P1", links=["p0", "p1", "p2", "missing"]),
            "p2": _meta("p2", "P2", links=["p3"]),
            "p3": _meta("p3", "P3", links=[]),
            "s0": _meta("s0", "MOC", note_type=NoteType.STRUCTURE, links=["p0", "p1"]),
            "arch": _meta("arch", "Old", archived=True, links=["p0"]),
        }

        full_deg = compute_corpus_link_degrees(live_ids, live_meta)
        # 无向边: (0,1), (0,2), (1,2), (2,3) -> 度数 [2, 2, 3, 1]
        assert full_deg.tolist() == [2, 2, 3, 1]

        loo_deg = compute_corpus_link_degrees(live_ids, live_meta, exclude_index=0)
        # 剔除 p0 后仅剩 (1,2), (2,3) -> 度数 [0, 1, 2, 1]
        assert loo_deg.tolist() == [0, 1, 2, 1]


class TestScoreMocCandidates:
    """投票聚合、sem_degsqrt 显式链接与三档判定测试（A2）。"""

    def _mocs(self) -> list[MocCandidateInfo]:
        return [
            MocCandidateInfo(
                id="m0", title="MOC Alpha", member_ids=frozenset({"n0", "n1", "n2", "n3"})
            ),
            MocCandidateInfo(id="m1", title="MOC Beta", member_ids=frozenset({"n4", "n5", "n6"})),
        ]

    def test_decision_auto_mount_when_score_margin_and_support_pass(self) -> None:
        mocs = self._mocs()
        node_ids = [f"n{i}" for i in range(7)]
        node_titles = [f"Note {i}" for i in range(7)]
        memberships = [[0], [0], [0], [0], [1], [1], []]

        res = score_moc_candidates(
            mknn_neighbors=[(0, 0.9), (1, 0.8), (2, 0.8), (4, 0.5)],
            explicit_link_targets=[],
            corpus_link_degrees=np.zeros(7, dtype=np.int32),
            moc_memberships=memberships,
            mocs=mocs,
            node_ids=node_ids,
            node_titles=node_titles,
            link_weight=0.5,
        )

        # m0 = 2.5 / 3.0 = 0.8333, m1 = 0.5 / 3.0 = 0.1667, margin = 0.6667, support = 3
        assert res.decision == "auto_mount"
        assert res.recommended_moc is not None
        assert res.recommended_moc.moc_id == "m0"
        assert math.isclose(res.recommended_moc.score, 2.5 / 3.0, rel_tol=1e-6)
        assert math.isclose(res.margin, 2.0 / 3.0, rel_tol=1e-6)
        assert res.recommended_moc.support_count == 3

    def test_decision_blocks_auto_mount_when_support_below_three(self) -> None:
        mocs = self._mocs()
        node_ids = [f"n{i}" for i in range(7)]
        node_titles = [f"Note {i}" for i in range(7)]
        memberships = [[0], [0], [0], [0], [1], [1], []]

        res = score_moc_candidates(
            mknn_neighbors=[(0, 0.9), (1, 0.85)],
            explicit_link_targets=[],
            corpus_link_degrees=np.zeros(7, dtype=np.int32),
            moc_memberships=memberships,
            mocs=mocs,
            node_ids=node_ids,
            node_titles=node_titles,
        )

        # 仅有 2 个互近邻，尽管 share=1.00、margin=1.00，仍被 support>=3 拦截进二级档
        assert res.decision == "suggest"
        assert res.recommended_moc is not None
        assert res.recommended_moc.score == 1.0
        assert res.recommended_moc.support_count == 2

    def test_decision_none_when_uncovered_neighbors_dilute_share(self) -> None:
        mocs = self._mocs()
        node_ids = [f"n{i}" for i in range(10)]
        node_titles = [f"Note {i}" for i in range(10)]
        memberships = [[0], [0], [], [], [], [], [], [], [], []]

        res = score_moc_candidates(
            mknn_neighbors=[(0, 0.8), (2, 0.8), (3, 0.8), (4, 0.8), (5, 0.8), (6, 0.8)],
            explicit_link_targets=[],
            corpus_link_degrees=np.zeros(10, dtype=np.int32),
            moc_memberships=memberships,
            mocs=mocs,
            node_ids=node_ids,
            node_titles=node_titles,
        )

        # m0 得票占比仅 1/6 = 0.167 < 0.25 且 support=1 -> 自然弃权
        assert res.decision == "none"
        assert res.recommended_moc is None
        assert len(res.candidates) == 1
        assert math.isclose(res.candidates[0].score, 1.0 / 6.0, rel_tol=1e-6)
        assert math.isclose(res.candidates[0].covered_share, 1.0, rel_tol=1e-6)

    def test_link_vote_sem_degsqrt_suppresses_high_degree_hub_and_splits_multi_moc(self) -> None:
        mocs = self._mocs()
        node_ids = ["hub", "leaf", "both"]
        node_titles = ["Hub", "Leaf", "Both"]
        memberships = [[1], [0], [0, 1]]
        # hub 度数为 99（+1=100），leaf 度数为 0（+1=1）
        degrees = np.array([99, 0, 3], dtype=np.int32)

        res = score_moc_candidates(
            mknn_neighbors=[],
            explicit_link_targets=[(0, 0.8), (1, 0.8), (2, 0.8)],
            corpus_link_degrees=degrees,
            moc_memberships=memberships,
            mocs=mocs,
            node_ids=node_ids,
            node_titles=node_titles,
            link_weight=0.5,
        )

        # deg_q = 3:
        # w(hub) = 0.5 * 0.8 / sqrt(3 * 100) = 0.4 / sqrt(300)
        # w(leaf) = 0.5 * 0.8 / sqrt(3 * 1) = 0.4 / sqrt(3)  (10x larger than hub!)
        # w(both) = 0.5 * 0.8 / sqrt(3 * 4) = 0.4 / sqrt(12) -> split 50/50 between m0 and m1
        w_hub = 0.4 / math.sqrt(300.0)
        w_leaf = 0.4 / math.sqrt(3.0)
        w_both = 0.4 / math.sqrt(12.0)
        expected_m0 = w_leaf + w_both / 2.0
        expected_m1 = w_hub + w_both / 2.0
        by_id = {c.moc_id: c for c in res.candidates}

        assert math.isclose(by_id["m0"].link_vote, expected_m0, rel_tol=1e-6)
        assert math.isclose(by_id["m1"].link_vote, expected_m1, rel_tol=1e-6)
        assert by_id["m0"].score > by_id["m1"].score
        assert by_id["m0"].evidence_neighbors[0].sources == ("link",)

    def test_link_vote_zero_weight_matches_pure_mknn(self) -> None:
        mocs = self._mocs()
        node_ids = [f"n{i}" for i in range(5)]
        node_titles = [f"Note {i}" for i in range(5)]
        memberships = [[0], [0], [0], [1], [1]]

        with_zero = score_moc_candidates(
            mknn_neighbors=[(0, 0.8), (1, 0.8), (2, 0.8)],
            explicit_link_targets=[(3, 0.9), (4, 0.9)],
            corpus_link_degrees=np.zeros(5, dtype=np.int32),
            moc_memberships=memberships,
            mocs=mocs,
            node_ids=node_ids,
            node_titles=node_titles,
            link_weight=0.0,
        )
        pure = score_moc_candidates(
            mknn_neighbors=[(0, 0.8), (1, 0.8), (2, 0.8)],
            explicit_link_targets=[],
            corpus_link_degrees=np.zeros(5, dtype=np.int32),
            moc_memberships=memberships,
            mocs=mocs,
            node_ids=node_ids,
            node_titles=node_titles,
            link_weight=0.5,
        )

        assert with_zero.decision == pure.decision == "auto_mount"
        assert with_zero.candidates == pure.candidates


class TestResolveDraftLinks:
    """草稿正文 wiki-link 解析与同名歧义防呆（A3）。"""

    def test_draft_links_parse_id_title_alias_ignore_code_and_warn_ambiguous(self) -> None:
        live_meta = {
            "p1": _meta("p1", "索引架构"),
            "p2": _meta("p2", "含 #710 标题"),
            "p3": _meta("p3", "重复标题"),
            "p4": _meta("p4", "重复标题"),
            "p5": _meta("p5", "仅显式指定"),
            "s1": _meta("s1", "专题地图", note_type=NoteType.STRUCTURE),
            "arch": _meta("arch", "归档笔记", archived=True),
        }
        draft = (
            "参考 [[索引架构]] 与 [[p2|别称]]，也不要解析 `[[p5]]`。\n"
            "```markdown\n[[仅显式指定]]\n```\n"
            "歧义 [[重复标题]]、地图 [[专题地图]] 与 [[归档笔记]] 均应跳过。\n"
        )

        ids, warnings = resolve_draft_link_ids(
            draft,
            explicit_link_ids=["p5", "s1", "arch", "p1"],
            live_meta=live_meta,
            exclude_id="p_self",
        )

        assert ids == ["p1", "p2", "p5"]
        assert any("重复标题" in w for w in warnings)
        assert any("s1" in w for w in warnings)
        assert any("arch" in w for w in warnings)


class TestAssignMocService:
    """服务层 assign_moc_for_note 集成与 fail-closed 边界测试（A4）。"""

    def _build_fixture(self, tmp_path: Path):
        cfg = ZKConfig(base_dir=tmp_path)
        meta_list = [
            _meta("p0", "Alpha 0", links=["p1", "p2"]),
            _meta("p1", "Alpha 1", links=["p0"]),
            _meta("p2", "Alpha 2", links=["p0"]),
            _meta("p3", "Alpha 3", links=["p0"]),
            _meta("p4", "Beta 0", links=["p5"]),
            _meta("p5", "Beta 1", links=["p4"]),
            _meta("m_a", "MOC Alpha", note_type=NoteType.STRUCTURE, links=["p0", "p1", "p2", "p3"]),
            _meta("m_b", "MOC Beta", note_type=NoteType.STRUCTURE, links=["p4", "p5"]),
            _meta(
                "m_l0",
                "Overview L0",
                note_type=NoteType.STRUCTURE,
                links=["m_a", "m_b", "p0", "p1", "p2"],
            ),
            _meta("arch_p", "Archived", archived=True),
        ]
        vecs = np.array(
            [
                [1.0, 0.0, 0.0, 0.0],
                [0.98, 0.1, 0.0, 0.0],
                [0.97, -0.1, 0.0, 0.0],
                [0.96, 0.05, 0.05, 0.0],
                [0.0, 0.0, 1.0, 0.0],
                [0.0, 0.0, 0.98, 0.1],
            ],
            dtype=np.float32,
        )
        vec_ids = ["p0", "p1", "p2", "p3", "p4", "p5"]
        vec_metas = [{"type": "permanent"} for _ in vec_ids]
        return cfg, meta_list, vec_ids, vec_metas, vecs

    def test_note_id_mode_auto_mounts_and_excludes_l0_overview(self, tmp_path: Path) -> None:
        cfg, meta_list, vec_ids, vec_metas, vecs = self._build_fixture(tmp_path)
        fake_index = SimpleNamespace(get_all_meta=lambda: meta_list)
        fake_vs = SimpleNamespace(get_all_embeddings=lambda _t: (vec_ids, vec_metas, vecs))

        with (
            patch("jfox.moc.assign.get_note_index", return_value=fake_index),
            patch("jfox.moc.assign.VectorStore", return_value=fake_vs),
        ):
            payload = assign_moc_for_note(cfg, note_id="p0", kb_name="jfox")

        assert payload["success"] is True
        assert payload["mode"] == "note_id"
        assert payload["decision"] == "auto_mount"
        assert payload["recommended_moc"]["moc_id"] == "m_a"
        assert payload["stats"]["excluded_overview_mocs"] == [
            {"moc_id": "m_l0", "title": "Overview L0"}
        ]
        assert payload["stats"]["already_in_mocs"] == ["m_a", "m_l0"]
        assert payload["params"]["k"] == DEFAULT_K
        assert payload["params"]["link_weight"] == DEFAULT_LINK_WEIGHT
        assert payload["params"]["auto_min_score"] == DEFAULT_ASSIGN_AUTO_SCORE
        assert payload["params"]["auto_min_margin"] == DEFAULT_ASSIGN_AUTO_MARGIN
        assert payload["params"]["auto_min_support"] == DEFAULT_ASSIGN_AUTO_SUPPORT

    def test_draft_mode_encodes_and_returns_unavailable_when_daemon_fails(
        self, tmp_path: Path
    ) -> None:
        cfg, meta_list, vec_ids, vec_metas, vecs = self._build_fixture(tmp_path)
        fake_index = SimpleNamespace(get_all_meta=lambda: meta_list)
        fake_vs = SimpleNamespace(get_all_embeddings=lambda _t: (vec_ids, vec_metas, vecs))

        with (
            patch("jfox.moc.assign.get_note_index", return_value=fake_index),
            patch("jfox.moc.assign.VectorStore", return_value=fake_vs),
            patch(
                "jfox.embedding_backend.encode_document_with_backend",
                side_effect=RuntimeError("daemon offline"),
            ),
        ):
            payload = assign_moc_for_note(
                cfg,
                title="新草稿",
                content="引用 [[Alpha 1]]",
                kb_name="jfox",
                backend=object(),
            )

        assert payload["success"] is True
        assert payload["mode"] == "draft"
        assert payload["decision"] == "unavailable"
        assert "daemon offline" in payload["unavailable_reason"]

    def test_note_id_missing_from_chroma_falls_back_to_live_encode(self, tmp_path: Path) -> None:
        cfg, meta_list, vec_ids, vec_metas, vecs = self._build_fixture(tmp_path)
        new_note_path = tmp_path / "p_new.md"
        meta_list.append(_meta("p_new", "Alpha New", links=["p1"], filepath=str(new_note_path)))
        fake_index = SimpleNamespace(get_all_meta=lambda: meta_list)
        fake_vs = SimpleNamespace(get_all_embeddings=lambda _t: (vec_ids, vec_metas, vecs))
        now = datetime(2026, 12, 28, 0, 0, 0)
        loaded_note = Note(
            id="p_new",
            title="Alpha New",
            content="body",
            type=NoteType.PERMANENT,
            created=now,
            updated=now,
        )

        with (
            patch("jfox.moc.assign.get_note_index", return_value=fake_index),
            patch("jfox.moc.assign.VectorStore", return_value=fake_vs),
            patch("jfox.note.load_note", return_value=loaded_note),
            patch(
                "jfox.embedding_backend.encode_document_with_backend",
                return_value=np.array([0.99, 0.02, 0.0, 0.0], dtype=np.float32),
            ),
            patch("jfox.moc.assign.load_index_state", return_value=None),
        ):
            payload = assign_moc_for_note(cfg, note_id="p_new", kb_name="jfox", backend=object())

        assert payload["decision"] == "auto_mount"
        assert payload["recommended_moc"]["moc_id"] == "m_a"
        assert any("encoded via daemon" in w for w in payload["warnings"])

    def test_draft_mode_fingerprint_mismatch_returns_unavailable(self, tmp_path: Path) -> None:
        cfg, meta_list, vec_ids, vec_metas, vecs = self._build_fixture(tmp_path)
        fake_index = SimpleNamespace(get_all_meta=lambda: meta_list)
        fake_vs = SimpleNamespace(get_all_embeddings=lambda _t: (vec_ids, vec_metas, vecs))
        fake_fp = SimpleNamespace(has_model_identity=lambda: True)
        fake_check = SimpleNamespace(status="mismatch")

        with (
            patch("jfox.moc.assign.get_note_index", return_value=fake_index),
            patch("jfox.moc.assign.VectorStore", return_value=fake_vs),
            patch(
                "jfox.embedding_backend.encode_document_with_backend",
                return_value=np.array([0.99, 0.02, 0.0, 0.0], dtype=np.float32),
            ),
            patch("jfox.moc.assign.load_index_state", return_value={"model_name": "m1"}),
            patch("jfox.moc.assign.extract_index_fingerprint", return_value=fake_fp),
            patch(
                "jfox.embedding_backend.resolve_runtime_identity_from_backend",
                return_value=object(),
            ),
            patch("jfox.moc.assign.evaluate_index_compatibility", return_value=fake_check),
            patch(
                "jfox.moc.assign.format_fingerprint_mismatch_warning",
                return_value="model fingerprint mismatch",
            ),
        ):
            payload = assign_moc_for_note(
                cfg,
                title="新草稿",
                content="正文",
                kb_name="jfox",
                backend=object(),
            )

        assert payload["success"] is True
        assert payload["decision"] == "unavailable"
        assert "model fingerprint mismatch" in payload["unavailable_reason"]

    def test_note_id_rejects_missing_archived_and_non_permanent(self, tmp_path: Path) -> None:
        cfg, meta_list, vec_ids, vec_metas, vecs = self._build_fixture(tmp_path)
        fake_index = SimpleNamespace(get_all_meta=lambda: meta_list)
        fake_vs = SimpleNamespace(get_all_embeddings=lambda _t: (vec_ids, vec_metas, vecs))

        with (
            patch("jfox.moc.assign.get_note_index", return_value=fake_index),
            patch("jfox.moc.assign.VectorStore", return_value=fake_vs),
        ):
            with pytest.raises(ValueError, match="Note not found"):
                assign_moc_for_note(cfg, note_id="does_not_exist")
            with pytest.raises(ValueError, match="archived"):
                assign_moc_for_note(cfg, note_id="arch_p")
            with pytest.raises(ValueError, match="not a permanent note"):
                assign_moc_for_note(cfg, note_id="m_a")
            with pytest.raises(ValueError, match="Invalid note id"):
                assign_moc_for_note(cfg, note_id="../escape")

    def test_corrupt_store_raises_moc_diagnose_error(self, tmp_path: Path) -> None:
        cfg, meta_list, vec_ids, _, vecs = self._build_fixture(tmp_path)
        fake_index = SimpleNamespace(get_all_meta=lambda: meta_list)
        fake_vs = SimpleNamespace(get_all_embeddings=lambda _t: (vec_ids, [], vecs))

        with (
            patch("jfox.moc.assign.get_note_index", return_value=fake_index),
            patch("jfox.moc.assign.VectorStore", return_value=fake_vs),
        ):
            with pytest.raises(MocDiagnoseError, match="Corrupt permanent"):
                assign_moc_for_note(cfg, note_id="p0")

    def test_lazy_import_jfox_moc_stays_heavy_dep_free(self) -> None:
        code = (
            "import sys, jfox.moc; "
            "assert jfox.moc.DEFAULT_ASSIGN_AUTO_SCORE == 0.60; "
            "heavy = [m for m in ('numpy', 'networkx', 'chromadb') if m in sys.modules]; "
            "assert not heavy, f'loaded heavy deps: {heavy}'"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=False
        )
        assert proc.returncode == 0, proc.stderr
