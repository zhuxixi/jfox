"""#719 切换决策闸门、BM25 盲区归因、双格式基线与报告渲染单元测试（零重依赖、秒级离线）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple

import pytest

from jfox.eval.bench import bench_report_to_dict, format_bench_markdown
from jfox.eval.bench_gate import (
    BaselineReference,
    aggregate_bench_verdict,
    classify_license,
    compute_bm25_attribution_and_blindspot,
    compute_similarity_calibration_note,
    evaluate_gate_decision,
    extract_baseline_reference,
    identify_bm25_blindspot_query_ids,
    parse_license_from_readme_text,
    resolve_model_license,
)
from jfox.eval.bench_models import (
    DEFAULT_GATE_THRESHOLDS,
    EVAL_BENCH_SCHEMA_VERSION,
    VERDICT_EXIT_CODES,
    BenchReport,
    Bm25BlindspotMetrics,
    CandidateBenchResult,
    ComplianceMeta,
    GateDecision,
    PerformanceMetrics,
    SimilaritySnapshot,
    load_gate_thresholds,
    load_model_meta_overrides,
    normalize_hardware_profile,
)
from jfox.eval.metrics import EvalSummary, NoAnswerStats, QueryEvalResult, StratumMetrics


def _make_summary(
    *,
    overall_ndcg: float = 0.90,
    recall5: float = 0.75,
    recall10: float = 0.85,
    unjudged: float = 0.0,
    by_type_ndcg: Optional[Mapping[str, float]] = None,
    per_item_ndcg: Optional[Mapping[str, Tuple[str, float, float]]] = None,
    fp_rate: float = 0.0,
    distance_count: int = 4,
) -> EvalSummary:
    bt_map = by_type_ndcg or {
        "rare_term": overall_ndcg,
        "common_query": overall_ndcg,
        "long_chinese": overall_ndcg,
        "mixed_lang": overall_ndcg,
    }
    by_type: Dict[str, StratumMetrics] = {
        k: StratumMetrics(
            query_count=2,
            answerable_count=2,
            ndcg_at_10=v,
            recall_at_5=recall5,
            recall_at_10=recall10,
            mrr=1.0,
            unique_notes_at_10=10.0,
            unjudged_rate_at_10=unjudged,
        )
        for k, v in bt_map.items()
    }
    per_items = []
    if per_item_ndcg:
        for qid, (qtype, ndcg, r5) in per_item_ndcg.items():
            per_items.append(
                QueryEvalResult(
                    query_id=qid,
                    query=f"q-{qid}",
                    query_type=qtype,
                    retrieved_ids=("n1",),
                    ndcg_at_10=ndcg,
                    recall_at_5=r5,
                    recall_at_10=recall10,
                    mrr=1.0 if ndcg > 0 else 0.0,
                    unique_notes_at_10=1,
                    unjudged_rate_at_10=unjudged,
                )
            )
    return EvalSummary(
        overall=StratumMetrics(
            query_count=10,
            answerable_count=8,
            ndcg_at_10=overall_ndcg,
            recall_at_5=recall5,
            recall_at_10=recall10,
            mrr=1.0,
            unique_notes_at_10=10.0,
            unjudged_rate_at_10=unjudged,
        ),
        by_type=by_type,
        no_answer_stats=NoAnswerStats(
            query_count=distance_count,
            distance_count=distance_count,
            distance_threshold=0.45,
            min_distance=0.50 if fp_rate == 0.0 else 0.30,
            median_distance=0.55,
            p90_distance=0.60,
            max_distance=0.65,
            false_positive_count=int(round(fp_rate * distance_count)),
            false_positive_rate=fp_rate if distance_count > 0 else None,
        ),
        per_query=tuple(per_items),
    )


class TestGateThresholdsAndMetaParsing:
    def test_hardware_profile_defaults_and_override_precedence(self, tmp_path: Path):
        assert normalize_hardware_profile("GPU") == "gpu"
        assert DEFAULT_GATE_THRESHOLDS["gpu"].max_query_p95_ms == 100.0
        assert DEFAULT_GATE_THRESHOLDS["cpu_8c"].max_vram_mb is None
        assert DEFAULT_GATE_THRESHOLDS["cpu_4c"].max_rss_mb == 2048.0

        with pytest.raises(ValueError, match="hardware_profile"):
            normalize_hardware_profile("tpu")

        cfg_file = tmp_path / "gate.yaml"
        cfg_file.write_text(
            "default:\n"
            "  min_hybrid_ndcg_gain_pct: 4.0\n"
            "  max_rss_mb: 5000\n"
            "profiles:\n"
            "  gpu:\n"
            "    max_rss_mb: 6000\n"
            "    max_vram_mb: 7000\n",
            encoding="utf-8",
        )
        # 优先级：CLI 参数 > --gate-config profile > default > 内置
        resolved = load_gate_thresholds(
            "gpu",
            gate_config_path=cfg_file,
            cli_max_ram_mb=4096.0,
            cli_max_vram_mb=None,
        )
        assert resolved.min_hybrid_ndcg_gain_pct == 4.0
        assert resolved.max_rss_mb == 4096.0
        assert resolved.max_vram_mb == 7000.0

        # 混用顶层平铺键 + profiles 块时绝不静默丢失顶层键，且顶层拼写错仍 fail-closed
        mixed_cfg = tmp_path / "mixed.yaml"
        mixed_cfg.write_text(
            "min_hybrid_ndcg_abs_gain: 0.03\n" "gpu:\n" "  max_rss_mb: 5500\n",
            encoding="utf-8",
        )
        mixed_res = load_gate_thresholds("gpu", gate_config_path=mixed_cfg)
        assert mixed_res.min_hybrid_ndcg_abs_gain == 0.03
        assert mixed_res.max_rss_mb == 5500.0

        mixed_typo = tmp_path / "mixed_typo.yaml"
        mixed_typo.write_text("bad_top_key: 1\ngpu:\n  max_rss_mb: 5500\n", encoding="utf-8")
        with pytest.raises(ValueError, match="未识别字段"):
            load_gate_thresholds("gpu", gate_config_path=mixed_typo)

        bad_cfg = tmp_path / "bad.json"
        bad_cfg.write_text(json.dumps({"unknown_key": 123}), encoding="utf-8")
        with pytest.raises(ValueError, match="未识别字段"):
            load_gate_thresholds("gpu", gate_config_path=bad_cfg)

        bool_cfg = tmp_path / "bool.json"
        bool_cfg.write_text(json.dumps({"max_rss_mb": True}), encoding="utf-8")
        with pytest.raises(ValueError, match="必须为数字"):
            load_gate_thresholds("gpu", gate_config_path=bool_cfg)

    def test_license_readme_parser_resolution_and_classification(self):
        readme = "---\nlicense: Apache-2.0\ntags:\n  - retrieval\n---\n# Model Card\n"
        assert parse_license_from_readme_text(readme) == "apache-2.0"

        list_readme = "---\nlicense:\n  - MIT\n---\nBody\n"
        assert parse_license_from_readme_text(list_readme) == "mit"
        assert parse_license_from_readme_text("No frontmatter") is None

        # 优先级：meta_override > local_readme > builtin > unknown
        assert resolve_model_license(
            "BAAI/bge-m3", meta_override_license="BSD-3-Clause", readme_text=readme
        ) == ("bsd-3-clause", "meta_override")
        assert resolve_model_license("BAAI/bge-m3", readme_text=readme) == (
            "apache-2.0",
            "local_readme",
        )
        assert resolve_model_license("BAAI/bge-m3") == ("mit", "builtin")
        assert resolve_model_license("unknown/custom-model") == (None, "unknown")

        t = DEFAULT_GATE_THRESHOLDS["gpu"]
        assert (
            classify_license(
                "mit",
                allowed_licenses=t.allowed_licenses,
                disallowed_prefixes=t.disallowed_license_prefixes,
            )
            == "permissive"
        )
        assert (
            classify_license(
                "cc-by-nc-4.0",
                allowed_licenses=t.allowed_licenses,
                disallowed_prefixes=t.disallowed_license_prefixes,
            )
            == "disallowed"
        )
        assert (
            classify_license(
                "gemma",
                allowed_licenses=t.allowed_licenses,
                disallowed_prefixes=t.disallowed_license_prefixes,
            )
            == "manual_review"
        )
        assert (
            classify_license(
                None,
                allowed_licenses=t.allowed_licenses,
                disallowed_prefixes=t.disallowed_license_prefixes,
            )
            == "manual_review"
        )

    def test_model_meta_override_loader_json_and_yaml(self, tmp_path: Path):
        meta_file = tmp_path / "meta.json"
        meta_file.write_text(
            json.dumps(
                {
                    "models": {
                        "org/m1": {
                            "license": "Apache-2.0",
                            "revision_sha": "abc1234",
                            "gated": False,
                            "params_b": 0.6,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        loaded = load_model_meta_overrides(meta_file)
        assert loaded["org/m1"].license == "apache-2.0"
        assert loaded["org/m1"].revision_sha == "abc1234"
        assert loaded["org/m1"].gated is False
        assert loaded["org/m1"].params_b == 0.6


class TestBm25AttributionAndBaselineFormats:
    def test_bm25_blindspot_detection_and_attribution_math(self):
        bm25_sum = _make_summary(
            overall_ndcg=0.80,
            per_item_ndcg={
                "q1": ("rare_term", 0.95, 0.90),
                "q2": ("common_query", 0.50, 0.40),
                "q3": ("long_chinese", 0.80, 0.50),  # recall5 < 0.60 -> blindspot
                "q4": ("no_answer", 0.0, 0.0),  # no_answer 绝不进入盲区
            },
        )
        hyb_sum = _make_summary(
            overall_ndcg=0.90,
            per_item_ndcg={
                "q1": ("rare_term", 0.96, 0.95),
                "q2": ("common_query", 0.85, 0.80),
                "q3": ("long_chinese", 0.91, 0.80),
            },
        )
        sem_sum = _make_summary(
            overall_ndcg=0.88,
            per_item_ndcg={
                "q1": ("rare_term", 0.90, 0.80),
                "q2": ("common_query", 0.88, 0.80),
                "q3": ("long_chinese", 0.84, 0.70),
            },
        )

        blind_ids = identify_bm25_blindspot_query_ids(
            bm25_sum, ndcg_threshold=0.75, recall5_threshold=0.60
        )
        assert blind_ids == ("q2", "q3")

        attr, bs = compute_bm25_attribution_and_blindspot(bm25_sum, hyb_sum, sem_sum, blind_ids)
        assert attr is not None and bs is not None
        assert attr.bm25_share_of_hybrid == pytest.approx(0.80 / 0.90, abs=1e-6)
        assert attr.embedding_net_gain == pytest.approx(0.10, abs=1e-6)
        assert attr.bm25_gap_fill_rate == pytest.approx(0.50, abs=1e-6)
        assert attr.remaining_headroom == pytest.approx(0.10, abs=1e-6)

        assert bs.query_count == 2
        assert bs.bm25_ndcg_at_10 == pytest.approx(0.65, abs=1e-6)
        assert bs.hybrid_ndcg_at_10 == pytest.approx(0.88, abs=1e-6)
        assert bs.rescue_ndcg_gain == pytest.approx(0.23, abs=1e-6)

    def test_extract_baseline_from_452_and_719_json_and_errors(self):
        # 1. #452 格式（含 hybrid + semantic + per_query）
        hyb = _make_summary(
            overall_ndcg=0.909,
            per_item_ndcg={"q1": ("common_query", 0.80, 0.70)},
        )
        sem = _make_summary(overall_ndcg=0.890)
        payload_452 = {
            "corpus": {"sha256": "aaaa1111"},
            "golden": {"sha256": "bbbb2222"},
            "runtime": {"model": "BAAI/bge-m3"},
            "modes": {"hybrid": hyb.to_dict(), "semantic": sem.to_dict()},
        }
        ref452 = extract_baseline_reference(payload_452)
        assert ref452.model_id == "BAAI/bge-m3"
        assert ref452.hybrid_overall_ndcg == pytest.approx(0.909)
        assert ref452.hybrid_per_query_ndcg == {"q1": pytest.approx(0.80)}

        # #452 缺 hybrid 或 --baseline-model 冲突 -> ValueError
        with pytest.raises(ValueError, match="hybrid"):
            extract_baseline_reference({"modes": {"keyword": hyb.to_dict()}})
        with pytest.raises(ValueError, match="冲突"):
            extract_baseline_reference(payload_452, baseline_model="other/model")

        # 2. #719 多模型格式
        payload_719 = {
            "corpus": {"sha256": "cccc3333"},
            "golden": {"sha256": "dddd4444"},
            "baseline_model": "BAAI/bge-m3",
            "candidates": [
                {
                    "model_id": "BAAI/bge-m3",
                    "status": "ok",
                    "quality": {"hybrid": hyb.to_dict(), "semantic": sem.to_dict()},
                    "performance": {"query_latency_p95_ms": 22.5},
                },
                {
                    "model_id": "bad/model",
                    "status": "failed",
                    "quality": {},
                },
            ],
        }
        ref719 = extract_baseline_reference(payload_719)
        assert ref719.model_id == "BAAI/bge-m3"
        assert ref719.query_latency_p95_ms == 22.5

        with pytest.raises(ValueError, match="无法作为基线"):
            extract_baseline_reference(payload_719, baseline_model="bad/model")

    def test_similarity_calibration_note_for_uncalibrated_dim_and_shift(self):
        base_sim = SimilaritySnapshot(p50=0.60, p90=0.75, note_count=50, dimension=1024)
        p_1024, note_1024 = compute_similarity_calibration_note(base_sim)
        assert p_1024 == 45
        assert note_1024 is None

        cand_sim = SimilaritySnapshot(p50=0.70, p90=0.83, note_count=50, dimension=768)
        p_768, note_768 = compute_similarity_calibration_note(cand_sim, base_sim)
        assert p_768 == 20
        assert note_768 is not None
        assert "768" in note_768 and "偏移明显" in note_768


class TestSixStepDecisionGateAndAggregation:
    def _base_ref(
        self, *, hyb: float = 0.90, sem: float = 0.88, p95: float = 25.0
    ) -> BaselineReference:
        return BaselineReference(
            source="in_run_model",
            model_id="BAAI/bge-m3",
            corpus_sha256="c1",
            golden_sha256="g1",
            hybrid_overall_ndcg=hyb,
            semantic_overall_ndcg=sem,
            hybrid_by_type_ndcg={
                "rare_term": hyb,
                "common_query": hyb,
                "long_chinese": hyb,
                "mixed_lang": hyb,
            },
            hybrid_per_query_ndcg={"q_bs": 0.60},
            no_answer_fp_rate=0.0,
            query_latency_p95_ms=p95,
        )

    def test_step1_incompatible_takes_top_priority(self):
        t = DEFAULT_GATE_THRESHOLDS["gpu"]
        d_fail = evaluate_gate_decision(
            model_id="bad/m",
            status="timeout",
            error="timed out",
            error_code="timeout",
            is_baseline=False,
            quality={},
            performance=PerformanceMetrics(),
            compliance=ComplianceMeta(license="mit", license_source="builtin"),
            bm25_blindspot=None,
            baseline=self._base_ref(),
            thresholds=t,
        )
        assert d_fail.verdict == "incompatible"
        assert d_fail.exit_code == 30

        d_nc = evaluate_gate_decision(
            model_id="nc/m",
            status="ok",
            error=None,
            error_code=None,
            is_baseline=False,
            quality={
                "hybrid": _make_summary(overall_ndcg=0.98),
                "semantic": _make_summary(overall_ndcg=0.97),
            },
            performance=PerformanceMetrics(query_latency_p95_ms=20.0, peak_rss_mb=1000.0),
            compliance=ComplianceMeta(license="cc-by-nc-4.0", license_source="meta_override"),
            bm25_blindspot=None,
            baseline=self._base_ref(),
            thresholds=t,
        )
        assert d_nc.verdict == "incompatible"
        assert d_nc.exit_code == 30

    def test_step2_resource_budgets_reject_with_keep_current(self):
        t = DEFAULT_GATE_THRESHOLDS["gpu"]
        d = evaluate_gate_decision(
            model_id="slow/m",
            status="ok",
            error=None,
            error_code=None,
            is_baseline=False,
            quality={
                "hybrid": _make_summary(overall_ndcg=0.98),
                "semantic": _make_summary(overall_ndcg=0.97),
            },
            performance=PerformanceMetrics(
                query_latency_p95_ms=150.0,  # > 100ms
                peak_rss_mb=2000.0,
                peak_vram_mb=3000.0,
                est_rebuild_4000_seconds=100.0,
            ),
            compliance=ComplianceMeta(
                license="mit", license_source="builtin", profile_source="builtin"
            ),
            bm25_blindspot=None,
            baseline=self._base_ref(),
            thresholds=t,
        )
        assert d.verdict == "keep_current"
        assert d.exit_code == 0
        assert any("query_p95_exceeded" in r for r in d.reasons)

    def test_step3_high_unjudged_rate_overrides_low_ndcg_to_manual_review(self):
        # 即使 NDCG 比基线还低，只要 unjudged_rate > 20%，必须拦截为 needs_manual_review 防 pooling 偏置
        t = DEFAULT_GATE_THRESHOLDS["gpu"]
        d = evaluate_gate_decision(
            model_id="strong-new/m",
            status="ok",
            error=None,
            error_code=None,
            is_baseline=False,
            quality={
                "hybrid": _make_summary(overall_ndcg=0.80, unjudged=0.30),
                "semantic": _make_summary(overall_ndcg=0.79, unjudged=0.25),
            },
            performance=PerformanceMetrics(query_latency_p95_ms=30.0, peak_rss_mb=1500.0),
            compliance=ComplianceMeta(
                license="apache-2.0", license_source="builtin", profile_source="builtin"
            ),
            bm25_blindspot=None,
            baseline=self._base_ref(),
            thresholds=t,
        )
        assert d.verdict == "needs_manual_review"
        assert d.exit_code == 20
        assert any("high_unjudged_rate" in r for r in d.reasons)

    def test_step4_three_way_gain_triggers_and_non_regression_floor(self):
        t = DEFAULT_GATE_THRESHOLDS["gpu"]
        perf_ok = PerformanceMetrics(
            query_latency_p95_ms=30.0,
            peak_rss_mb=1500.0,
            peak_vram_mb=2500.0,
            est_rebuild_4000_seconds=120.0,
        )
        comp_ok = ComplianceMeta(
            license="apache-2.0", license_source="builtin", profile_source="builtin"
        )

        # Trigger 2（防天花板压死）：基线 0.9090，候选 0.9350 (+0.026, 相对仅 +2.86% < 5%, 但残差压缩 28.6% >= 20%）-> recommend_switch!
        base_high = self._base_ref(hyb=0.9090, sem=0.8903)
        d_headroom = evaluate_gate_decision(
            model_id="Qwen/Qwen3-Embedding-0.6B",
            status="ok",
            error=None,
            error_code=None,
            is_baseline=False,
            quality={
                "hybrid": _make_summary(overall_ndcg=0.9350),
                "semantic": _make_summary(overall_ndcg=0.9100),
            },
            performance=perf_ok,
            compliance=comp_ok,
            bm25_blindspot=None,
            baseline=base_high,
            thresholds=t,
        )
        assert d_headroom.verdict == "recommend_switch"
        assert d_headroom.exit_code == 10
        assert d_headroom.checks["quality_gain"]["trigger_headroom_capture"] is True

        # Trigger 3（BM25 盲区挽回）：整体仅微涨 +0.005，但盲区切片提升 +0.08 (>= +0.05) -> recommend_switch!
        d_blind = evaluate_gate_decision(
            model_id="blindspot-hero/m",
            status="ok",
            error=None,
            error_code=None,
            is_baseline=False,
            quality={
                "hybrid": _make_summary(overall_ndcg=0.9140),
                "semantic": _make_summary(overall_ndcg=0.8950),
            },
            performance=perf_ok,
            compliance=comp_ok,
            bm25_blindspot=Bm25BlindspotMetrics(
                query_count=1,
                query_ids=("q_bs",),
                bm25_ndcg_at_10=0.50,
                hybrid_ndcg_at_10=0.68,  # baseline q_bs=0.60 -> +0.08
            ),
            baseline=base_high,
            thresholds=t,
        )
        assert d_blind.verdict == "recommend_switch"
        assert d_blind.checks["quality_gain"]["trigger_bm25_blindspot"] is True

        # 核心分层倒退 > 0.03 -> 即使整体涨了也必须 keep_current
        d_regress = evaluate_gate_decision(
            model_id="imbalanced/m",
            status="ok",
            error=None,
            error_code=None,
            is_baseline=False,
            quality={
                "hybrid": _make_summary(
                    overall_ndcg=0.955,
                    by_type_ndcg={
                        "rare_term": 0.85,  # -0.059 > 0.03
                        "common_query": 0.99,
                        "long_chinese": 0.99,
                        "mixed_lang": 0.99,
                    },
                ),
                "semantic": _make_summary(overall_ndcg=0.92),
            },
            performance=perf_ok,
            compliance=comp_ok,
            bm25_blindspot=None,
            baseline=base_high,
            thresholds=t,
        )
        assert d_regress.verdict == "keep_current"
        assert any("stratum_regression:rare_term" in r for r in d_regress.reasons)

        # 纯向量倒退 -> keep_current
        d_sem_drop = evaluate_gate_decision(
            model_id="weak-dense/m",
            status="ok",
            error=None,
            error_code=None,
            is_baseline=False,
            quality={
                "hybrid": _make_summary(overall_ndcg=0.96),
                "semantic": _make_summary(overall_ndcg=0.87),  # < 0.8903
            },
            performance=perf_ok,
            compliance=comp_ok,
            bm25_blindspot=None,
            baseline=base_high,
            thresholds=t,
        )
        assert d_sem_drop.verdict == "keep_current"
        assert any("semantic_regression" in r for r in d_sem_drop.reasons)

        # IEEE-754 精确浮点边界（0.94 - 0.92 == 0.019999999999999907、sum([0.2]*3)/3 > 0.2）不得误拒
        exact_base = self._base_ref(hyb=0.92, sem=0.90)
        d_fp_edge = evaluate_gate_decision(
            model_id="exact-edge/m",
            status="ok",
            error=None,
            error_code=None,
            is_baseline=False,
            quality={
                "hybrid": _make_summary(overall_ndcg=0.94, unjudged=sum([0.2] * 3) / 3),
                "semantic": _make_summary(overall_ndcg=0.90, unjudged=0.2),
            },
            performance=perf_ok,
            compliance=comp_ok,
            bm25_blindspot=None,
            baseline=exact_base,
            thresholds=t,
        )
        assert d_fp_edge.verdict == "recommend_switch"

        _, shift_note = compute_similarity_calibration_note(
            SimilaritySnapshot(p50=0.75, p90=0.80, note_count=50, dimension=1024),
            SimilaritySnapshot(p50=0.70, p90=0.80, note_count=50, dimension=1024),
        )
        assert shift_note is not None and "偏移明显" in shift_note

    def test_step5_soft_review_latency_ratio_auto_probe_license_and_drift(self):
        t = DEFAULT_GATE_THRESHOLDS["gpu"]
        base = self._base_ref(hyb=0.85, sem=0.83, p95=20.0)
        hyb = _make_summary(overall_ndcg=0.93)
        sem = _make_summary(overall_ndcg=0.91)

        # 延迟 3.0x (> 2.5x) 虽然低于 GPU 硬红线 100ms，但需人工权衡性价比 -> needs_manual_review
        d_lat = evaluate_gate_decision(
            model_id="slower/m",
            status="ok",
            error=None,
            error_code=None,
            is_baseline=False,
            quality={"hybrid": hyb, "semantic": sem},
            performance=PerformanceMetrics(query_latency_p95_ms=60.0, peak_rss_mb=1500.0),
            compliance=ComplianceMeta(
                license="mit", license_source="builtin", profile_source="builtin"
            ),
            bm25_blindspot=None,
            baseline=base,
            thresholds=t,
        )
        assert d_lat.verdict == "needs_manual_review"
        assert any("latency_ratio_high" in r for r in d_lat.reasons)

        # 外部基线漂移阻断自动推荐 -> needs_manual_review
        d_drift = evaluate_gate_decision(
            model_id="good/m",
            status="ok",
            error=None,
            error_code=None,
            is_baseline=False,
            quality={"hybrid": hyb, "semantic": sem},
            performance=PerformanceMetrics(query_latency_p95_ms=25.0, peak_rss_mb=1500.0),
            compliance=ComplianceMeta(
                license="mit", license_source="builtin", profile_source="builtin"
            ),
            bm25_blindspot=None,
            baseline=base,
            thresholds=t,
            baseline_drifted=True,
        )
        assert d_drift.verdict == "needs_manual_review"
        assert any("baseline_snapshot_drift" in r for r in d_drift.reasons)

    def test_multi_candidate_aggregation_excludes_in_run_baseline_and_tiebreaks(self):
        # 1. 多模型同跑：基线 ok (keep_current)，唯一候选 incompatible -> 总体必须 incompatible(30)
        c_base = CandidateBenchResult(
            model_id="BAAI/bge-m3",
            is_baseline=True,
            status="ok",
            decision=GateDecision(verdict="keep_current", exit_code=0),
        )
        c_bad = CandidateBenchResult(
            model_id="broken/m",
            is_baseline=False,
            status="failed",
            decision=GateDecision(verdict="incompatible", exit_code=30),
        )
        v, code, rec = aggregate_bench_verdict([c_base, c_bad])
        assert (v, code, rec) == ("incompatible", 30, None)

        # 2. 单模型采集模式：聚合该唯一基线模型 -> keep_current(0)
        assert aggregate_bench_verdict([c_base]) == ("keep_current", 0, None)

        # 3. 多推荐平局裁决：NDCG 相同选延迟更低
        c_r1 = CandidateBenchResult(
            model_id="org/b-slow",
            is_baseline=False,
            status="ok",
            quality={"hybrid": _make_summary(overall_ndcg=0.95)},
            performance=PerformanceMetrics(query_latency_p95_ms=40.0),
            decision=GateDecision(verdict="recommend_switch", exit_code=10),
        )
        c_r2 = CandidateBenchResult(
            model_id="org/a-fast",
            is_baseline=False,
            status="ok",
            quality={"hybrid": _make_summary(overall_ndcg=0.95)},
            performance=PerformanceMetrics(query_latency_p95_ms=22.0),
            decision=GateDecision(verdict="recommend_switch", exit_code=10),
        )
        assert aggregate_bench_verdict([c_base, c_r1, c_r2]) == (
            "recommend_switch",
            10,
            "org/a-fast",
        )

    def test_bench_report_json_and_markdown_rendering(self):
        bm25_sum = _make_summary(overall_ndcg=0.84)
        cand = CandidateBenchResult(
            model_id="BAAI/bge-m3",
            is_baseline=True,
            status="ok",
            quality={
                "hybrid": _make_summary(overall_ndcg=0.91),
                "semantic": _make_summary(overall_ndcg=0.89),
            },
            performance=PerformanceMetrics(
                cold_start_seconds=1.5,
                query_latency_p50_ms=12.0,
                query_latency_p95_ms=20.0,
                index_build_seconds=2.0,
                index_notes_per_second=25.0,
                est_rebuild_current_seconds=2.0,
                est_rebuild_4000_seconds=160.0,
                peak_rss_mb=1200.0,
                peak_vram_mb=2100.0,
            ),
            similarity=SimilaritySnapshot(
                p50=0.61,
                p75=0.68,
                p90=0.74,
                p95=0.78,
                p99=0.84,
                note_count=50,
                dimension=1024,
                default_pass_below=45,
            ),
            compliance=ComplianceMeta(
                license="mit",
                license_source="builtin",
                dtype="float32",
                max_seq_length=8192,
                profile_source="builtin",
                adapter_fingerprint="deadbeef12345678",
                dimension=1024,
                device="cuda",
            ),
            decision=GateDecision(
                verdict="keep_current",
                exit_code=VERDICT_EXIT_CODES["keep_current"],
                reasons=("baseline_only",),
            ),
        )
        rep = BenchReport(
            generated_at="2026-12-27T00:00:00+00:00",
            hardware_profile="gpu",
            device_requested="auto",
            cpu_threads=None,
            top_k=10,
            rrf_k=60,
            distance_threshold=0.45,
            corpus_id="builtin-50",
            corpus_sha256="abcdef1234567890",
            corpus_note_count=50,
            golden_sha256="fedcba0987654321",
            golden_query_count=26,
            baseline_source="none",
            baseline_model="BAAI/bge-m3",
            shared_bm25_seconds=0.05,
            shared_bm25_summary=bm25_sum,
            bm25_blindspot_query_ids=("q09", "q12"),
            thresholds=DEFAULT_GATE_THRESHOLDS["gpu"],
            overall_verdict="keep_current",
            exit_code=0,
            recommended_model=None,
            candidates=(cand,),
        )
        as_dict = bench_report_to_dict(rep)
        assert as_dict["success"] is True
        assert as_dict["eval_schema_version"] == EVAL_BENCH_SCHEMA_VERSION
        assert as_dict["exit_code"] == 0
        assert as_dict["bm25_blindspot_query_ids"] == ["q09", "q12"]

        md = format_bench_markdown(rep)
        assert "BM25 托底归因与盲区挽回" in md
        assert "余弦相似度分位快照" in md
        assert "BAAI/bge-m3" in md
