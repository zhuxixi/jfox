"""月度模型巡检编排、幂等 GitHub Issue 提案与 Zima PJob 模板单元测试（#721）。

命名严格避开 tests/conftest.py 自动慢测打标关键词，确保 Fast CI 0 deselected。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import yaml
from typer.testing import CliRunner

from jfox.eval.bench_models import (
    DEFAULT_GATE_THRESHOLDS,
    EVAL_BENCH_SCHEMA_VERSION,
    BenchReport,
    Bm25BlindspotMetrics,
    CandidateBenchResult,
    ComplianceMeta,
    GateDecision,
    PerformanceMetrics,
    SimilaritySnapshot,
)
from jfox.eval.cli import eval_app
from jfox.eval.metrics import EvalSummary, NoAnswerStats, StratumMetrics
from jfox.eval.radar_ledger import load_ledger
from jfox.eval.radar_models import (
    DEFAULT_HARDWARE_ADMISSION_LIMITS,
    AdmissionResult,
    RadarDiscoverReport,
)
from jfox.eval.radar_proposals import (
    CreatedIssueRef,
    ExistingProposalIssue,
    GhCliIssueClient,
    check_github_proposal_dedup,
    parse_radar_meta_comment,
    render_proposal_issue_body,
    render_proposal_issue_title,
    render_radar_meta_comment,
    should_propose_candidate,
)
from jfox.eval.radar_run import radar_run_report_to_dict, run_radar_monthly


def _make_summary(ndcg: float, *, unjudged: float = 0.05, fp_rate: float = 0.0) -> EvalSummary:
    ov = StratumMetrics(
        query_count=22,
        answerable_count=22,
        ndcg_at_10=ndcg,
        recall_at_5=min(1.0, ndcg - 0.02),
        recall_at_10=min(1.0, ndcg + 0.02),
        mrr=ndcg,
        unique_notes_at_10=9.5,
        unjudged_rate_at_10=unjudged,
    )
    by_type = {
        "rare_term": ov,
        "common_query": ov,
        "long_chinese": ov,
        "mixed_lang": ov,
    }
    return EvalSummary(
        overall=ov,
        by_type=by_type,
        no_answer_stats=NoAnswerStats(
            query_count=4,
            distance_count=4,
            distance_threshold=0.45,
            min_distance=0.60,
            median_distance=0.70,
            p90_distance=0.80,
            max_distance=0.90,
            false_positive_count=0,
            false_positive_rate=fp_rate,
        ),
    )


def _make_bench_report(
    *,
    cand_model: str,
    cand_rev: str,
    verdict: str,
    hardware_profile: str = "gpu",
    base_model: str = "BAAI/bge-m3",
    unjudged: float = 0.05,
    checks: Optional[Mapping[str, Mapping[str, Any]]] = None,
    reasons: Sequence[str] = ("满足全部切换门槛",),
) -> BenchReport:
    base_cand = CandidateBenchResult(
        model_id=base_model,
        is_baseline=True,
        status="ok",
        quality={"hybrid": _make_summary(0.90), "semantic": _make_summary(0.88)},
        performance=PerformanceMetrics(
            cold_start_seconds=3.1,
            query_latency_p50_ms=10.0,
            query_latency_p95_ms=15.0,
            est_rebuild_4000_seconds=90.0,
            peak_rss_mb=1500.0,
            peak_vram_mb=2400.0,
        ),
        similarity=SimilaritySnapshot(
            p50=0.55,
            p75=0.64,
            p90=0.73,
            p95=0.78,
            p99=0.86,
            note_count=50,
            dimension=1024,
            default_pass_below=45,
        ),
        compliance=ComplianceMeta(
            license="mit",
            revision_sha="rev_base",
            dtype="float32",
            max_seq_length=8192,
            device="cuda",
        ),
        bm25_blindspot=Bm25BlindspotMetrics(
            query_count=7,
            bm25_ndcg_at_10=0.66,
            hybrid_ndcg_at_10=0.82,
            rescue_ndcg_gain=0.16,
        ),
        decision=GateDecision(verdict="keep_current", exit_code=0),
    )

    eff_checks = (
        dict(checks)
        if checks is not None
        else {
            "quality_gain": {"passed": verdict == "recommend_switch"},
            "unjudged_rate_at_10": {"passed": unjudged <= 0.20, "actual": unjudged},
        }
    )
    cand_exit = {"keep_current": 0, "recommend_switch": 10, "needs_manual_review": 20}.get(
        verdict, 30
    )
    cand = CandidateBenchResult(
        model_id=cand_model,
        is_baseline=False,
        status="ok",
        quality={
            "hybrid": _make_summary(0.95, unjudged=unjudged),
            "semantic": _make_summary(0.93, unjudged=unjudged),
        },
        performance=PerformanceMetrics(
            cold_start_seconds=4.2,
            query_latency_p50_ms=12.0,
            query_latency_p95_ms=19.5,
            est_rebuild_4000_seconds=115.0,
            peak_rss_mb=1700.0,
            peak_vram_mb=2600.0,
        ),
        similarity=SimilaritySnapshot(
            p50=0.62,
            p75=0.71,
            p90=0.81,
            p95=0.85,
            p99=0.91,
            note_count=50,
            dimension=1024,
            default_pass_below=45,
            calibration_note="p90 相对基线偏移 +0.08，建议重校 jfox similarity stats",
        ),
        compliance=ComplianceMeta(
            license="apache-2.0",
            revision_sha=cand_rev,
            dtype="bfloat16",
            max_seq_length=32768,
            profile_source="builtin",
            adapter_fingerprint="abcd1234ef567890",
            device="cuda",
        ),
        bm25_blindspot=Bm25BlindspotMetrics(
            query_count=7,
            bm25_ndcg_at_10=0.66,
            hybrid_ndcg_at_10=0.91,
            rescue_ndcg_gain=0.25,
        ),
        decision=GateDecision(
            verdict=verdict,  # type: ignore[arg-type]
            exit_code=cand_exit,
            reasons=tuple(reasons),
            checks=eff_checks,
        ),
    )

    return BenchReport(
        generated_at="2026-12-29T03:00:00+00:00",
        hardware_profile=hardware_profile,  # type: ignore[arg-type]
        device_requested="cuda",
        cpu_threads=None,
        top_k=10,
        rrf_k=60,
        distance_threshold=0.45,
        corpus_id="synth-50",
        corpus_sha256="corpus_sha_aaa111",
        corpus_note_count=50,
        golden_sha256="golden_sha_bbb222",
        golden_query_count=26,
        baseline_source="in_run_model",
        baseline_model=base_model,
        shared_bm25_seconds=0.12,
        shared_bm25_summary=_make_summary(0.84),
        bm25_blindspot_query_ids=("q1", "q2", "q3", "q4", "q5", "q6", "q7"),
        thresholds=DEFAULT_GATE_THRESHOLDS[hardware_profile],  # type: ignore[index]
        overall_verdict=verdict,  # type: ignore[arg-type]
        exit_code=cand_exit,
        recommended_model=cand_model if verdict == "recommend_switch" else None,
        candidates=(base_cand, cand),
    )


class _StubGitHubClient:
    """内存 GitHub Issue 客户端桩，零外网调用。"""

    def __init__(self, existing: Sequence[ExistingProposalIssue] = ()) -> None:
        self.existing = list(existing)
        self.created: List[Dict[str, Any]] = []
        self.list_calls = 0

    def list_radar_issues(self, repo: str) -> Sequence[ExistingProposalIssue]:
        self.list_calls += 1
        return list(self.existing)

    def create_issue(
        self,
        repo: str,
        *,
        title: str,
        body: str,
        labels: Sequence[str] = (),
    ) -> CreatedIssueRef:
        num = 900 + len(self.created) + 1
        url = f"https://github.com/{repo}/issues/{num}"
        self.created.append({"repo": repo, "title": title, "body": body, "labels": list(labels)})
        return CreatedIssueRef(number=num, url=url)


class TestProposalMetaAndRendering:
    """隐藏 metadata 往返解析、高潜筛选与完整证据包正文渲染。"""

    def test_meta_comment_roundtrip_and_invalid_body(self) -> None:
        comment = render_radar_meta_comment(
            model_id="Qwen/Qwen3-0.6B",
            revision_sha="rev_abc123",
            hardware_profile="gpu",
            snapshot_hash="snap0123456789ab",
            verdict="recommend_switch",
        )
        assert comment.startswith("<!-- jfox-model-radar-meta:")
        parsed = parse_radar_meta_comment(f"正文第一行\n\n{comment}\n")
        assert parsed is not None
        assert parsed["model_id"] == "Qwen/Qwen3-0.6B"
        assert parsed["revision"] == "rev_abc123"
        assert parsed["hardware_profile"] == "gpu"
        assert parsed["snapshot_hash"] == "snap0123456789ab"
        assert parsed["eval_schema_version"] == EVAL_BENCH_SCHEMA_VERSION

        assert parse_radar_meta_comment("普通正文无标记") is None
        assert parse_radar_meta_comment("<!-- jfox-model-radar-meta: {bad json} -->") is None

    def test_should_propose_candidate_rules(self) -> None:
        assert should_propose_candidate({"decision": {"verdict": "recommend_switch"}}) == (
            True,
            "recommend_switch",
        )
        assert should_propose_candidate({"decision": {"verdict": "keep_current"}}) == (False, None)
        assert should_propose_candidate({"decision": {"verdict": "incompatible"}}) == (False, None)

        # 高未标注率待补标 -> 高潜人工复核提案（消费 bench_gate.py 真实键名 unjudged_rate_at_10）
        high_unj = {
            "decision": {
                "verdict": "needs_manual_review",
                "checks": {"unjudged_rate_at_10": {"passed": False, "actual": 0.35}},
                "reasons": ["high_unjudged_rate: 未标注率@10 达 35.0%"],
            }
        }
        assert should_propose_candidate(high_unj, propose_manual_review=True) == (
            True,
            "high_potential_manual_review",
        )
        assert should_propose_candidate(high_unj, propose_manual_review=False) == (False, None)

        # 单纯外部基线漂移 -> 不开噪音提案（消费 bench_gate.py 真实 reason: baseline_snapshot_drift）
        drift_only = {
            "decision": {
                "verdict": "needs_manual_review",
                "checks": {"license": {"passed": True}},
                "reasons": [
                    "license_requires_review: 模型协议 'gemma'",
                    "baseline_snapshot_drift: 外部基线的语料或 Golden Set 哈希与当前运行不一致",
                ],
            }
        }
        assert should_propose_candidate(drift_only, propose_manual_review=True) == (False, None)

    def test_bench_gate_to_should_propose_real_contract(self) -> None:
        """端到端契约测试：直接消费真实 bench_gate.evaluate_gate_decision 输出。"""
        from jfox.eval.bench_gate import BaselineReference, evaluate_gate_decision

        thresholds = DEFAULT_GATE_THRESHOLDS["gpu"]
        base_ref = BaselineReference(
            source="in_run_model",
            model_id="BAAI/bge-m3",
            corpus_sha256="c1",
            golden_sha256="g1",
            hybrid_overall_ndcg=0.80,
            semantic_overall_ndcg=0.78,
            hybrid_by_type_ndcg={
                "rare_term": 0.80,
                "common_query": 0.80,
                "long_chinese": 0.80,
                "mixed_lang": 0.80,
            },
            hybrid_per_query_ndcg={},
            no_answer_fp_rate=0.0,
            query_latency_p95_ms=10.0,
        )
        fast_perf = PerformanceMetrics(
            query_latency_p95_ms=12.0,
            peak_rss_mb=1200.0,
            peak_vram_mb=2000.0,
            est_rebuild_4000_seconds=100.0,
        )
        slow_perf = PerformanceMetrics(
            query_latency_p95_ms=35.0,  # 3.5x > 2.5x 触发 latency_cost_benefit 复核
            peak_rss_mb=1200.0,
            peak_vram_mb=2000.0,
            est_rebuild_4000_seconds=100.0,
        )
        good_quality = {"hybrid": _make_summary(0.90), "semantic": _make_summary(0.88)}
        high_unj_quality = {
            "hybrid": _make_summary(0.90, unjudged=0.35),
            "semantic": _make_summary(0.88, unjudged=0.35),
        }

        # 1. 高未标注率 -> 高潜人工复核提案
        d_unj = evaluate_gate_decision(
            model_id="Org/high-unj",
            is_baseline=False,
            status="ok",
            error=None,
            error_code=None,
            quality=high_unj_quality,
            performance=fast_perf,
            compliance=ComplianceMeta(license="mit", profile_source="builtin"),
            bm25_blindspot=None,
            baseline=base_ref,
            thresholds=thresholds,
        )
        assert d_unj.verdict == "needs_manual_review"
        assert should_propose_candidate({"decision": d_unj.to_dict()}) == (
            True,
            "high_potential_manual_review",
        )

        # 2. 质量过线但延迟倍率 > 2.5x -> 高潜人工复核提案
        d_slow = evaluate_gate_decision(
            model_id="Org/slow-good",
            is_baseline=False,
            status="ok",
            error=None,
            error_code=None,
            quality=good_quality,
            performance=slow_perf,
            compliance=ComplianceMeta(license="mit", profile_source="builtin"),
            bm25_blindspot=None,
            baseline=base_ref,
            thresholds=thresholds,
        )
        assert d_slow.verdict == "needs_manual_review"
        assert should_propose_candidate({"decision": d_slow.to_dict()}) == (
            True,
            "high_potential_manual_review",
        )

        # 3. 质量过线但启用 Auto-Probe -> 高潜人工复核提案
        d_probe = evaluate_gate_decision(
            model_id="Org/auto-probe",
            is_baseline=False,
            status="ok",
            error=None,
            error_code=None,
            quality=good_quality,
            performance=fast_perf,
            compliance=ComplianceMeta(
                license="mit", profile_source="auto_probe", used_auto_probe=True
            ),
            bm25_blindspot=None,
            baseline=base_ref,
            thresholds=thresholds,
        )
        assert d_probe.verdict == "needs_manual_review"
        assert should_propose_candidate({"decision": d_probe.to_dict()}) == (
            True,
            "high_potential_manual_review",
        )

        # 4. 外部基线漂移 -> 不开噪音提案（即使同时有 Auto-Probe）
        d_drift = evaluate_gate_decision(
            model_id="Org/drifted",
            is_baseline=False,
            status="ok",
            error=None,
            error_code=None,
            quality=good_quality,
            performance=fast_perf,
            compliance=ComplianceMeta(
                license="mit", profile_source="auto_probe", used_auto_probe=True
            ),
            bm25_blindspot=None,
            baseline=base_ref,
            thresholds=thresholds,
            baseline_drifted=True,
        )
        assert d_drift.verdict == "needs_manual_review"
        assert should_propose_candidate({"decision": d_drift.to_dict()}) == (False, None)

        # 5. 基线缺失 -> 不开噪音提案
        d_nobase = evaluate_gate_decision(
            model_id="Org/no-base",
            is_baseline=False,
            status="ok",
            error=None,
            error_code=None,
            quality=good_quality,
            performance=fast_perf,
            compliance=ComplianceMeta(license="mit", profile_source="builtin"),
            bm25_blindspot=None,
            baseline=None,
            thresholds=thresholds,
        )
        assert d_nobase.verdict == "needs_manual_review"
        assert should_propose_candidate({"decision": d_nobase.to_dict()}) == (False, None)

    def test_render_proposal_issue_body_contains_full_evidence_pack(self) -> None:
        from jfox.eval.bench import bench_report_to_dict

        report = _make_bench_report(
            cand_model="Qwen/Qwen3-0.6B",
            cand_rev="rev_new_999",
            verdict="recommend_switch",
        )
        payload = bench_report_to_dict(report)
        title = render_proposal_issue_title(
            hardware_profile="gpu",
            baseline_model="BAAI/bge-m3",
            candidate_model="Qwen/Qwen3-0.6B",
            trigger_kind="recommend_switch",
        )
        assert "GPU" in title and "BAAI/bge-m3" in title and "Qwen/Qwen3-0.6B" in title

        body = render_proposal_issue_body(
            bench_payload=payload,
            candidate_dict=payload["candidates"][1],
            baseline_dict=payload["candidates"][0],
            snapshot_hash="snap1234567890ab",
            trigger_kind="recommend_switch",
            previous_wontfix_issue=777,
            archive_report_path="/tmp/bench_qwen.md",
        )
        for must_have in (
            "rare_term",
            "common_query",
            "long_chinese",
            "mixed_lang",
            "no_answer",
            "BM25 盲区",
            "4,000 篇预计重建耗时",
            "#714",
            "jfox/embedding_backend.py",
            "未修改任何默认模型代码",
            "#777",
        ):
            assert must_have in body
        meta = parse_radar_meta_comment(body)
        assert meta is not None
        assert meta["model_id"] == "Qwen/Qwen3-0.6B"
        assert meta["revision"] == "rev_new_999"


class TestGithubProposalDedup:
    """四路幂等去重逻辑（Open / wontfix / 同 rev 已关 / 新 rev 重触发）。"""

    def test_dedup_four_branches(self) -> None:
        open_body = render_radar_meta_comment(
            model_id="Org/m-open",
            revision_sha="rev_1",
            hardware_profile="gpu",
            snapshot_hash="s1",
            verdict="recommend_switch",
        )
        wontfix_body = render_radar_meta_comment(
            model_id="Org/m-wf",
            revision_sha="rev_old",
            hardware_profile="gpu",
            snapshot_hash="s1",
            verdict="recommend_switch",
        )
        closed_body = render_radar_meta_comment(
            model_id="Org/m-closed",
            revision_sha="rev_done",
            hardware_profile="gpu",
            snapshot_hash="s1",
            verdict="recommend_switch",
        )
        existing = [
            ExistingProposalIssue(
                number=101,
                title="open",
                state="OPEN",
                url="https://github.com/zhuxixi/jfox/issues/101",
                labels=("model-radar",),
                body=open_body,
            ),
            ExistingProposalIssue(
                number=102,
                title="wf",
                state="CLOSED",
                url="https://github.com/zhuxixi/jfox/issues/102",
                labels=("model-radar", "wontfix"),
                body=wontfix_body,
            ),
            ExistingProposalIssue(
                number=103,
                title="done",
                state="CLOSED",
                url="https://github.com/zhuxixi/jfox/issues/103",
                labels=("model-radar",),
                body=closed_body,
            ),
        ]

        # 1. 已有 Open 提案（即使新 revision 也跳过，避免同模型同硬件双开）
        r_open = check_github_proposal_dedup(
            existing, model_id="Org/m-open", revision_sha="rev_2", hardware_profile="gpu"
        )
        assert r_open.action == "skip_open_issue"
        assert r_open.existing_issue_number == 101

        # 2. 同 revision 曾被 wontfix 关闭 -> 跳过并要求同步回写本地账本
        r_wf = check_github_proposal_dedup(
            existing, model_id="Org/m-wf", revision_sha="rev_old", hardware_profile="gpu"
        )
        assert r_wf.action == "skip_wontfix"
        assert r_wf.sync_wontfix_to_ledger is True
        assert r_wf.existing_issue_number == 102

        # 3. 曾被 wontfix 关闭但上游发布新 revision -> 重新触发并引用历史 Issue
        r_new_rev = check_github_proposal_dedup(
            existing, model_id="Org/m-wf", revision_sha="rev_new", hardware_profile="gpu"
        )
        assert r_new_rev.action == "create"
        assert r_new_rev.previous_wontfix_issue == 102

        # 4. 同 revision 已关闭无 wontfix -> 跳过防刷屏
        r_closed = check_github_proposal_dedup(
            existing, model_id="Org/m-closed", revision_sha="rev_done", hardware_profile="gpu"
        )
        assert r_closed.action == "skip_closed_same_revision"

        # 5. 不同硬件档位互不干扰
        r_other_hw = check_github_proposal_dedup(
            existing, model_id="Org/m-open", revision_sha="rev_1", hardware_profile="cpu_8c"
        )
        assert r_other_hw.action == "create"


class TestRadarMonthlyOrchestrationAndTemplates:
    """无头编排全链路、--dry-run 预览、单模型失败隔离与 Zima PJob YAML 校验。"""

    def test_no_new_candidates_exits_silently(self, tmp_path: Path) -> None:
        bench_called = False
        gh = _StubGitHubClient()

        def fake_discover(**kwargs: Any) -> RadarDiscoverReport:
            return RadarDiscoverReport(
                generated_at="2026-12-29T03:00:00+00:00",
                hardware_profile="gpu",
                limits=DEFAULT_HARDWARE_ADMISSION_LIMITS["gpu"],
                snapshot_hash="snap000",
                eval_schema_version=EVAL_BENCH_SCHEMA_VERSION,
                ledger_path=str(tmp_path / "ledger.json"),
                offline=True,
                discovered_total=0,
                candidates=(),
                skipped=(),
                filtered=(),
            )

        def fake_bench(**kwargs: Any) -> BenchReport:
            nonlocal bench_called
            bench_called = True
            raise AssertionError("无新候选不应调用 bench")

        res = run_radar_monthly(
            golden_path=tmp_path / "golden.yaml",
            ledger_path=tmp_path / "ledger.json",
            archive_dir=tmp_path / "archive",
            discover_fn=fake_discover,
            bench_fn=fake_bench,
            github_client=gh,
        )
        assert res.status == "no_new_candidates"
        assert res.exit_code == 0
        assert bench_called is False
        assert gh.list_calls == 0
        assert (tmp_path / "archive" / "radar_run_summary.json").is_file()

    def test_dry_run_previews_proposal_without_creating_issue_or_writing_ledger(
        self, tmp_path: Path
    ) -> None:
        ledger_path = tmp_path / "ledger.json"
        archive_dir = tmp_path / "archive"
        gh = _StubGitHubClient()

        def fake_discover(**kwargs: Any) -> RadarDiscoverReport:
            assert kwargs["save_ledger"] is False
            return RadarDiscoverReport(
                generated_at="2026-12-29T03:00:00+00:00",
                hardware_profile="gpu",
                limits=DEFAULT_HARDWARE_ADMISSION_LIMITS["gpu"],
                snapshot_hash="snap111",
                eval_schema_version=EVAL_BENCH_SCHEMA_VERSION,
                ledger_path=str(ledger_path),
                offline=True,
                discovered_total=1,
                candidates=(
                    AdmissionResult(
                        model_id="Qwen/Qwen3-0.6B",
                        revision_sha="rev_dry_1",
                        status="admitted",
                        license="apache-2.0",
                    ),
                ),
                skipped=(),
                filtered=(),
            )

        def fake_bench(**kwargs: Any) -> BenchReport:
            return _make_bench_report(
                cand_model="Qwen/Qwen3-0.6B",
                cand_rev="rev_dry_1",
                verdict="recommend_switch",
            )

        res = run_radar_monthly(
            golden_path=tmp_path / "golden.yaml",
            ledger_path=ledger_path,
            archive_dir=archive_dir,
            dry_run=True,
            discover_fn=fake_discover,
            bench_fn=fake_bench,
            github_client=gh,
        )
        assert res.exit_code == 0
        assert res.dry_run is True
        assert len(res.proposals) == 1
        assert res.proposals[0].action == "dry_run_preview"
        assert res.proposals[0].preview_path is not None
        assert Path(res.proposals[0].preview_path).is_file()
        assert gh.created == []
        assert not ledger_path.exists()

    def test_single_model_failure_isolated_and_wontfix_synced_to_ledger(
        self, tmp_path: Path
    ) -> None:
        ledger_path = tmp_path / "ledger.json"
        archive_dir = tmp_path / "archive"
        wf_body = render_radar_meta_comment(
            model_id="Org/wf-model",
            revision_sha="rev_wf_1",
            hardware_profile="gpu",
            snapshot_hash="snap222",
            verdict="recommend_switch",
        )
        gh = _StubGitHubClient(
            existing=[
                ExistingProposalIssue(
                    number=555,
                    title="old wf",
                    state="CLOSED",
                    url="https://github.com/zhuxixi/jfox/issues/555",
                    labels=("wontfix",),
                    body=wf_body,
                )
            ]
        )

        def fake_discover(**kwargs: Any) -> RadarDiscoverReport:
            return RadarDiscoverReport(
                generated_at="2026-12-29T03:00:00+00:00",
                hardware_profile="gpu",
                limits=DEFAULT_HARDWARE_ADMISSION_LIMITS["gpu"],
                snapshot_hash="snap222",
                eval_schema_version=EVAL_BENCH_SCHEMA_VERSION,
                ledger_path=str(ledger_path),
                offline=False,
                discovered_total=3,
                candidates=(
                    AdmissionResult(
                        model_id="Org/boom-model",
                        revision_sha="rev_boom",
                        status="admitted",
                        license="mit",
                    ),
                    AdmissionResult(
                        model_id="Org/wf-model",
                        revision_sha="rev_wf_1",
                        status="admitted",
                        license="mit",
                    ),
                    AdmissionResult(
                        model_id="Org/winner-model",
                        revision_sha="rev_win_1",
                        status="admitted",
                        license="apache-2.0",
                    ),
                ),
                skipped=(),
                filtered=(),
            )

        def fake_bench(**kwargs: Any) -> BenchReport:
            target = kwargs["models"][-1]
            if target == "Org/boom-model":
                raise RuntimeError("simulated worker crash")
            if target == "Org/wf-model":
                return _make_bench_report(
                    cand_model="Org/wf-model",
                    cand_rev="rev_wf_1",
                    verdict="recommend_switch",
                )
            return _make_bench_report(
                cand_model="Org/winner-model",
                cand_rev="rev_win_1",
                verdict="recommend_switch",
            )

        res = run_radar_monthly(
            golden_path=tmp_path / "golden.yaml",
            ledger_path=ledger_path,
            archive_dir=archive_dir,
            dry_run=False,
            fail_on_partial_error=True,
            discover_fn=fake_discover,
            bench_fn=fake_bench,
            github_client=gh,
        )
        # 单模型崩溃未阻断后两个候选，且因 fail_on_partial_error 返回 exit_code=1 与非空顶层 error
        assert res.status == "completed_with_errors"
        assert res.partial_failure is True
        assert res.exit_code == 1
        res_dict = radar_run_report_to_dict(res)
        assert res_dict["success"] is False
        assert isinstance(res_dict.get("error"), str) and res_dict["error"].strip()
        assert [r.status for r in res.evaluated] == ["error", "ok", "ok"]

        by_prop = {p.model_id: p for p in res.proposals}
        assert by_prop["Org/wf-model"].action == "skip_wontfix"
        assert by_prop["Org/wf-model"].wontfix_synced is True
        assert by_prop["Org/winner-model"].action == "created"
        assert by_prop["Org/winner-model"].issue_number == 901
        assert len(gh.created) == 1

        # 验证本地账本同时记录了 winner 的 Issue 编号与 wf-model 的 wontfix 人工处置
        reloaded = load_ledger(ledger_path)
        assert "Org/wf-model||rev_wf_1||gpu" in reloaded.human_decisions
        assert reloaded.human_decisions["Org/wf-model||rev_wf_1||gpu"].decision == "wontfix"
        winner_entries = [e for e in reloaded.entries.values() if e.model_id == "Org/winner-model"]
        assert len(winner_entries) == 1
        assert winner_entries[0].issue_number == 901

    def test_cli_radar_run_invalid_format_returns_error_json(self, tmp_path: Path) -> None:
        runner = CliRunner()
        res = runner.invoke(
            eval_app,
            [
                "radar-run",
                "--golden",
                str(tmp_path / "missing.yaml"),
                "--offline",
                "--dry-run",
                "--json",
            ],
        )
        assert res.exit_code == 1
        data = json.loads(res.stdout)
        assert data["success"] is False

    def test_zima_pjob_templates_parse_as_valid_yaml(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        tmpl_dir = repo_root / "docs" / "zima-pjob" / "model-radar"
        expected = {
            "pjob.yaml": "PJob",
            "workflow.yaml": "Workflow",
            "agent.yaml": "Agent",
        }
        for filename, kind in expected.items():
            path = tmpl_dir / filename
            assert path.is_file(), f"缺少 Zima 模板文件: {path}"
            parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
            assert isinstance(parsed, dict)
            assert parsed.get("apiVersion") == "zima.io/v1"
            assert parsed.get("kind") == kind
            assert parsed.get("metadata", {}).get("code")
        assert (tmpl_dir / "monthly-cron.example").is_file()
        assert (tmpl_dir / "README.md").is_file()

    def test_worker_failed_status_propagates_to_errors_and_top_level_error(
        self, tmp_path: Path
    ) -> None:
        """隔离 worker OOM/崩溃正常返回 status='failed' 时必须透传 errors[]、非空 error 与 exit_code=1。"""
        ledger_path = tmp_path / "ledger.json"
        archive_dir = tmp_path / "archive"
        gh = _StubGitHubClient()

        def fake_discover(**kwargs: Any) -> RadarDiscoverReport:
            return RadarDiscoverReport(
                generated_at="2026-12-29T03:00:00+00:00",
                hardware_profile="gpu",
                limits=DEFAULT_HARDWARE_ADMISSION_LIMITS["gpu"],
                snapshot_hash="snap_oom",
                eval_schema_version=EVAL_BENCH_SCHEMA_VERSION,
                ledger_path=str(ledger_path),
                offline=True,
                discovered_total=1,
                candidates=(
                    AdmissionResult(
                        model_id="Org/oom-model",
                        revision_sha="rev_oom_1",
                        status="admitted",
                        license="mit",
                    ),
                ),
                skipped=(),
                filtered=(),
            )

        def fake_bench_oom(**kwargs: Any) -> BenchReport:
            failed_cand = CandidateBenchResult(
                model_id="Org/oom-model",
                is_baseline=False,
                status="failed",
                error="隔离评测子进程异常退出 (exit=-9, OOM)",
                error_code="worker_crashed",
                compliance=ComplianceMeta(license="mit", revision_sha="rev_oom_1"),
                decision=GateDecision(verdict="incompatible", exit_code=30),
            )
            return BenchReport(
                generated_at="2026-12-29T03:00:00+00:00",
                hardware_profile="gpu",
                device_requested="cuda",
                cpu_threads=None,
                top_k=10,
                rrf_k=60,
                distance_threshold=0.45,
                corpus_id="synth-50",
                corpus_sha256="c1",
                corpus_note_count=50,
                golden_sha256="g1",
                golden_query_count=26,
                baseline_source="none",
                baseline_model=None,
                shared_bm25_seconds=0.1,
                shared_bm25_summary=None,
                bm25_blindspot_query_ids=(),
                thresholds=DEFAULT_GATE_THRESHOLDS["gpu"],
                overall_verdict="incompatible",
                exit_code=30,
                recommended_model=None,
                candidates=(failed_cand,),
            )

        res = run_radar_monthly(
            golden_path=tmp_path / "golden.yaml",
            ledger_path=ledger_path,
            archive_dir=archive_dir,
            fail_on_partial_error=True,
            discover_fn=fake_discover,
            bench_fn=fake_bench_oom,
            github_client=gh,
        )
        assert res.status == "failed"
        assert res.partial_failure is True
        assert res.exit_code == 1
        assert res.evaluated[0].status == "failed"
        assert res.evaluated[0].error == "隔离评测子进程异常退出 (exit=-9, OOM)"
        assert any("worker_crashed" in e for e in res.errors)

        payload = radar_run_report_to_dict(res)
        assert payload["success"] is False
        assert isinstance(payload.get("error"), str) and "worker_crashed" in payload["error"]

    def test_gh_cli_client_skips_missing_labels_without_failing(self, monkeypatch: Any) -> None:
        """目标仓库未预建 model-radar 标签时，预检并跳过缺失标签完成创建且附带 warning。"""
        import subprocess

        calls: List[List[str]] = []

        def fake_run(cmd: List[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if cmd[:3] == ["gh", "label", "list"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps([{"name": "bug"}, {"name": "enhancement"}]), stderr=""
                )
            if cmd[:3] == ["gh", "issue", "create"]:
                assert "--label" not in cmd
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="https://github.com/zhuxixi/jfox/issues/999\n", stderr=""
                )
            raise AssertionError(f"unexpected cmd: {cmd}")

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = GhCliIssueClient()
        ref = client.create_issue(
            "zhuxixi/jfox",
            title="Test Proposal",
            body="body",
            labels=("model-radar",),
        )
        assert ref.number == 999
        assert ref.url == "https://github.com/zhuxixi/jfox/issues/999"
        assert any("model-radar" in w for w in ref.warnings)
        assert len(calls) == 2
