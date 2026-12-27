"""检索质量评测纯函数指标与基线对比单测（#452 A1）。

命名严格避开 conftest.py 慢测自动打标关键词，确保全量进入 Fast CI（0 deselected）。
"""

from __future__ import annotations

import math

import pytest

from jfox.eval.golden import GoldenQuery
from jfox.eval.metrics import (
    aggregate_eval_results,
    compare_eval_reports,
    evaluate_query,
    extract_min_distance,
    mrr_at_k,
    ndcg_at_k,
    recall_at_k,
    unique_notes_at_k,
    unjudged_rate_at_k,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class TestRankingMetricFormulas:
    """手算真值校验 NDCG@K、Recall@K、MRR@K、去重唯一数与未标注率。"""

    def test_ndcg_exact_math_and_duplicate_non_inflation(self):
        judgments = {"a": 2, "b": 1, "c": 0}
        # 完美排序 [a, b, c] → NDCG == 1.0
        assert ndcg_at_k(["a", "b", "c"], judgments, k=10) == pytest.approx(1.0)

        # 次优排序 [c, b, a]：
        # DCG = 0 + (2^1 - 1)/log2(3) + (2^2 - 1)/log2(4) = 1/log2(3) + 3/2
        # IDCG = 3/log2(2) + 1/log2(3) = 3 + 1/log2(3)
        expected = (1.0 / math.log2(3) + 3.0 / math.log2(4)) / (3.0 + 1.0 / math.log2(3))
        assert ndcg_at_k(["c", "b", "a"], judgments, k=10) == pytest.approx(expected)

        # 重复 ID [a, a, b]：第 2 位的重复 a 增益记 0（不刷高 NDCG，且推后 b 到第 3 位）
        expected_dup = (3.0 + 1.0 / math.log2(4)) / (3.0 + 1.0 / math.log2(3))
        dup_score = ndcg_at_k(["a", "a", "b"], judgments, k=10)
        assert dup_score is not None
        assert dup_score < 1.0
        assert dup_score == pytest.approx(expected_dup)

        # 无正例（如 no_answer）返回 None
        assert ndcg_at_k(["c"], {"c": 0}, k=10) is None
        assert ndcg_at_k(["c"], {}, k=10) is None

    def test_recall_mrr_unique_and_unjudged_rates(self):
        judgments = {"d1": 2, "d2": 1, "d3": 0}
        ranked = ["d3", "d2", "d2", "u1", "d1", "u2"]

        # Recall@5 与 Recall@10 均去重，不因重复 d2 超过 1.0
        assert recall_at_k(ranked, judgments, k=2) == pytest.approx(0.5)
        assert recall_at_k(ranked, judgments, k=5) == pytest.approx(1.0)
        assert recall_at_k(ranked, {"d3": 0}, k=5) is None

        # MRR 命中第 2 位的 d2 → 0.5；全未命中 → 0.0；无正例 → None
        assert mrr_at_k(ranked, judgments, k=10) == pytest.approx(0.5)
        assert mrr_at_k(["d3", "u1"], judgments, k=10) == pytest.approx(0.0)
        assert mrr_at_k(["d3"], {"d3": 0}, k=10) is None

        # 唯一笔记数去重 d2：6 个位置里仅 5 篇唯一笔记
        assert unique_notes_at_k(ranked, k=10) == 5
        assert unique_notes_at_k([], k=10) == 0

        # 未标注率：d3=0 属已标注，只有 u1、u2 计入未标注 → 2/6
        rate, unjudged = unjudged_rate_at_k(ranked, judgments, k=10)
        assert rate == pytest.approx(2.0 / 6.0)
        assert unjudged == ("u1", "u2")
        assert unjudged_rate_at_k([], judgments, k=10) == (0.0, ())

    def test_min_distance_ignores_non_finite_and_bool(self):
        rows = [
            {"id": "x1", "distance": True},
            {"id": "x2", "distance": float("nan")},
            {"id": "x3", "distance": float("inf")},
            {"id": "x4", "distance": 0.62},
            {"id": "x5", "distance": 0.48},
        ]
        assert extract_min_distance(rows, k=10) == pytest.approx(0.48)
        assert extract_min_distance([{"id": "kw_only", "score": 3.2}], k=10) is None


class TestStratifiedAggregationAndBaselineDelta:
    """校验分层汇总、无答案距离分布与基线对比漂移告警。"""

    def test_aggregate_excludes_no_answer_from_ndcg_and_tracks_fp_rate(self):
        q_rare = GoldenQuery(
            query_id="q1",
            query="Louvain",
            query_type="rare_term",
            judgments={"n1": 2, "n2": 0},
        )
        q_na1 = GoldenQuery(
            query_id="q2",
            query="量子表面码",
            query_type="no_answer",
            judgments={"n1": 0},
        )
        q_na2 = GoldenQuery(
            query_id="q3",
            query="拜占庭共识",
            query_type="no_answer",
            judgments={"n2": 0},
        )

        r1 = evaluate_query(
            q_rare, [{"id": "n1", "distance": 0.25}, {"id": "u9", "distance": 0.55}]
        )
        r2 = evaluate_query(q_na1, [{"id": "n1", "distance": 0.40}], distance_threshold=0.45)
        r3 = evaluate_query(q_na2, [{"id": "n2", "distance": 0.60}], distance_threshold=0.45)

        summary = aggregate_eval_results([r1, r2, r3], distance_threshold=0.45)
        # 仅 1 条可答项计入 NDCG/Recall/MRR，不被 2 条 no_answer 拉低
        assert summary.overall.query_count == 3
        assert summary.overall.answerable_count == 1
        assert summary.overall.ndcg_at_10 == pytest.approx(1.0)
        assert summary.overall.recall_at_5 == pytest.approx(1.0)
        assert summary.overall.mrr == pytest.approx(1.0)
        assert summary.by_type["no_answer"].ndcg_at_10 is None

        # no_answer 距离分布：0.40 < 0.45 为误报，0.60 >= 0.45 为正常拒识 → 1/2 = 0.5
        na = summary.no_answer_stats
        assert na.query_count == 2
        assert na.distance_count == 2
        assert na.min_distance == pytest.approx(0.40)
        assert na.median_distance == pytest.approx(0.50)
        assert na.max_distance == pytest.approx(0.60)
        assert na.false_positive_count == 1
        assert na.false_positive_rate == pytest.approx(0.5)
        assert summary.unjudged_by_query == {"q1": ("u9",)}

    def test_compare_eval_reports_computes_delta_and_warns_on_sha_drift(self):
        baseline = {
            "mode": "hybrid",
            "corpus": {"sha256": "aaaa1111bbbb2222"},
            "golden": {"sha256": "cccc3333dddd4444"},
            "modes": {
                "hybrid": {
                    "overall": {
                        "ndcg_at_10": 0.80,
                        "recall_at_5": 0.70,
                        "recall_at_10": 0.85,
                        "mrr": 0.90,
                        "unique_notes_at_10": 10.0,
                        "unjudged_rate_at_10": 0.0,
                    },
                    "by_type": {
                        "rare_term": {
                            "ndcg_at_10": 0.90,
                            "recall_at_5": 0.80,
                            "recall_at_10": 0.90,
                            "mrr": 1.0,
                            "unique_notes_at_10": 10.0,
                            "unjudged_rate_at_10": 0.0,
                        }
                    },
                    "no_answer_stats": {"min_distance": 0.46, "false_positive_rate": 0.0},
                }
            },
        }
        current = {
            "mode": "hybrid",
            "corpus": {"sha256": "9999888877776666"},
            "golden": {"sha256": "cccc3333dddd4444"},
            "modes": {
                "hybrid": {
                    "overall": {
                        "ndcg_at_10": 0.88,
                        "recall_at_5": 0.77,
                        "recall_at_10": 0.90,
                        "mrr": 0.95,
                        "unique_notes_at_10": 10.0,
                        "unjudged_rate_at_10": 0.05,
                    },
                    "by_type": {
                        "rare_term": {
                            "ndcg_at_10": 0.95,
                            "recall_at_5": 0.85,
                            "recall_at_10": 0.95,
                            "mrr": 1.0,
                            "unique_notes_at_10": 10.0,
                            "unjudged_rate_at_10": 0.0,
                        }
                    },
                    "no_answer_stats": {"min_distance": 0.52, "false_positive_rate": 0.0},
                }
            },
        }
        diff = compare_eval_reports(current, baseline)
        assert diff["overall"]["ndcg_at_10"]["delta"] == pytest.approx(0.08)
        assert diff["overall"]["ndcg_at_10"]["rel_pct"] == pytest.approx(10.0)
        assert diff["by_type"]["rare_term"]["ndcg_at_10"]["delta"] == pytest.approx(0.05)
        assert diff["no_answer_stats"]["min_distance"]["delta"] == pytest.approx(0.06)
        assert any("语料快照 SHA-256" in w for w in diff["warnings"])

    def test_cutoff_consistency_and_reaggregated_threshold(self):
        # k=20 时 @_10 指标仍严格按 10 截断；k=2 且有 4 个正例时不虚高 IDCG@10
        judgments = {f"d{i}": 2 for i in range(1, 5)}
        many_rows = [{"id": f"x{i}", "distance": 0.5} for i in range(1, 15)] + [
            {"id": "d1", "distance": 0.2}
        ]
        res_20 = evaluate_query(
            GoldenQuery(query_id="q1", query="t", query_type="rare_term", judgments=judgments),
            many_rows,
            k=20,
        )
        assert res_20.unique_notes_at_10 == 10
        assert res_20.recall_at_10 == pytest.approx(0.0)  # d1 在第 15 位，不计入 @10

        res_2 = evaluate_query(
            GoldenQuery(query_id="q2", query="t", query_type="rare_term", judgments=judgments),
            [{"id": "d1"}, {"id": "d2"}],
            k=2,
        )
        assert res_2.ndcg_at_10 is not None
        assert res_2.ndcg_at_10 < 1.0  # 4 个正例只回 2 个，IDCG@10 未被截断到 2

        # k <= 0 容错为空，不负向切片
        assert extract_min_distance(many_rows, k=-1) is None
        res_zero = evaluate_query(
            GoldenQuery(query_id="q3", query="t", query_type="rare_term", judgments=judgments),
            many_rows,
            k=0,
        )
        assert res_zero.retrieved_ids == ()

        # aggregate_eval_results 直接按自身 distance_threshold 重算 fp_count
        na_item = evaluate_query(
            GoldenQuery(query_id="na1", query="none", query_type="no_answer", judgments={}),
            [{"id": "x1", "distance": 0.50}],
            distance_threshold=0.45,
        )
        agg = aggregate_eval_results([na_item], distance_threshold=0.60)
        assert agg.no_answer_stats.false_positive_count == 1
        assert agg.no_answer_stats.false_positive_rate == pytest.approx(1.0)
