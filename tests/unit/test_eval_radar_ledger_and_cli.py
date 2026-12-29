"""模型雷达评测历史账本、五维防重测、人工否决与 CLI 契约单元测试（#720）。

命名严格避开 tests/conftest.py 自动慢测打标关键词，确保 Fast CI 0 deselected。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Mapping, Tuple

import pytest
from typer.testing import CliRunner

from jfox.eval.bench_models import EVAL_BENCH_SCHEMA_VERSION, load_model_meta_overrides
from jfox.eval.cli import eval_app
from jfox.eval.radar import build_bench_model_meta, run_radar_discover
from jfox.eval.radar_ledger import (
    ModelRadarLedger,
    check_ledger_skip,
    load_ledger,
    record_bench_report_into_ledger,
    record_human_decision,
    save_ledger,
    update_ledger,
)
from jfox.eval.radar_models import (
    HFHubSourceConfig,
    ManualCandidateSpec,
    RadarConfig,
    compute_snapshot_hash,
)


def _sample_bench_report(
    *,
    model_id: str = "Qwen/Qwen3-0.6B",
    revision_sha: str = "rev_aaa111",
    hardware_profile: str = "gpu",
    corpus_sha: str = "corpus_sha_111",
    golden_sha: str = "golden_sha_222",
    verdict: str = "keep_current",
    status: str = "ok",
    schema_version: str = EVAL_BENCH_SCHEMA_VERSION,
) -> Dict[str, Any]:
    return {
        "success": True,
        "schema_version": 1,
        "eval_schema_version": schema_version,
        "generated_at": "2026-12-28T10:00:00+00:00",
        "hardware_profile": hardware_profile,
        "corpus": {"id": "synth-50", "sha256": corpus_sha, "note_count": 50},
        "golden": {"sha256": golden_sha, "query_count": 26},
        "baseline_model": "BAAI/bge-m3",
        "overall_verdict": verdict,
        "exit_code": 0 if verdict == "keep_current" else 10,
        "candidates": [
            {
                "model_id": "BAAI/bge-m3",
                "is_baseline": True,
                "status": "ok",
                "compliance": {"license": "mit", "revision_sha": "rev_base"},
                "decision": {"verdict": "keep_current", "exit_code": 0},
            },
            {
                "model_id": model_id,
                "is_baseline": False,
                "status": status,
                "quality": {
                    "hybrid": {"overall": {"ndcg_at_10": 0.92, "recall_at_10": 0.96}},
                    "semantic": {"overall": {"ndcg_at_10": 0.90, "recall_at_10": 0.94}},
                },
                "bm25_blindspot": {
                    "hybrid_ndcg_at_10": 0.88,
                    "rescue_ndcg_gain": 0.21,
                },
                "performance": {
                    "query_latency_p95_ms": 18.5,
                    "est_rebuild_4000_seconds": 120.0,
                    "peak_rss_mb": 1400.0,
                    "peak_vram_mb": 2100.0,
                },
                "compliance": {
                    "license": "apache-2.0",
                    "gated": False,
                    "max_seq_length": 32768,
                    "revision_sha": revision_sha,
                },
                "decision": {"verdict": verdict, "exit_code": 0},
            },
        ],
    }


class TestModelRadarLedger:
    """五维主键防重测、人工否决新 revision 重触发与原子落盘保护。"""

    def test_five_dimension_dedup_and_retrigger(self) -> None:
        ledger = ModelRadarLedger()
        bench = _sample_bench_report()
        recorded = record_bench_report_into_ledger(ledger, bench, issue_number=801)
        assert len(recorded) == 1
        assert recorded[0].model_id == "Qwen/Qwen3-0.6B"
        assert recorded[0].issue_number == 801
        assert recorded[0].metrics_summary["hybrid_ndcg_at_10"] == 0.92

        snap = compute_snapshot_hash("corpus_sha_111", "golden_sha_222")

        # 完全相同的五元组应跳过
        hit = check_ledger_skip(
            ledger,
            model_id="Qwen/Qwen3-0.6B",
            revision_sha="rev_aaa111",
            snapshot_hash=snap,
            hardware_profile="gpu",
            eval_schema_version=EVAL_BENCH_SCHEMA_VERSION,
        )
        assert hit is not None
        assert hit["skip_reason"] == "already_evaluated"
        assert hit["previous_verdict"] == "keep_current"
        assert hit["issue_number"] == 801

        # 任一维度变化均应重新入队
        assert (
            check_ledger_skip(
                ledger,
                model_id="Qwen/Qwen3-0.6B",
                revision_sha="rev_bbb222",
                snapshot_hash=snap,
                hardware_profile="gpu",
                eval_schema_version=EVAL_BENCH_SCHEMA_VERSION,
            )
            is None
        )
        assert (
            check_ledger_skip(
                ledger,
                model_id="Qwen/Qwen3-0.6B",
                revision_sha="rev_aaa111",
                snapshot_hash="different_snap_0",
                hardware_profile="gpu",
                eval_schema_version=EVAL_BENCH_SCHEMA_VERSION,
            )
            is None
        )
        assert (
            check_ledger_skip(
                ledger,
                model_id="Qwen/Qwen3-0.6B",
                revision_sha="rev_aaa111",
                snapshot_hash=snap,
                hardware_profile="cpu_8c",
                eval_schema_version=EVAL_BENCH_SCHEMA_VERSION,
            )
            is None
        )
        assert (
            check_ledger_skip(
                ledger,
                model_id="Qwen/Qwen3-0.6B",
                revision_sha="rev_aaa111",
                snapshot_hash=snap,
                hardware_profile="gpu",
                eval_schema_version="eval-bench-v2",
            )
            is None
        )

    def test_non_terminal_skipped_resource_allows_retry(self) -> None:
        ledger = ModelRadarLedger()
        bench = _sample_bench_report(status="skipped_resource", verdict="incompatible")
        record_bench_report_into_ledger(ledger, bench)
        snap = compute_snapshot_hash("corpus_sha_111", "golden_sha_222")
        assert (
            check_ledger_skip(
                ledger,
                model_id="Qwen/Qwen3-0.6B",
                revision_sha="rev_aaa111",
                snapshot_hash=snap,
                hardware_profile="gpu",
            )
            is None
        )

    def test_human_rejection_blocks_same_revision_and_allows_new_revision(self) -> None:
        ledger = ModelRadarLedger()
        record_human_decision(
            ledger,
            model_id="Org/candidate-x",
            revision_sha="rev_v1",
            decision="wontfix",
            hardware_profile="*",
            reason="延迟过高暂不切换",
            issue_number=799,
        )

        # 同 revision 在任意硬件档位均被拦住
        for hw in ("gpu", "cpu_8c", "cpu_4c"):
            hit = check_ledger_skip(
                ledger,
                model_id="Org/candidate-x",
                revision_sha="rev_v1",
                snapshot_hash="any_snap",
                hardware_profile=hw,  # type: ignore[arg-type]
            )
            assert hit is not None
            assert hit["skip_reason"] == "human_rejected"
            assert hit["human_decision"] == "wontfix"
            assert hit["issue_number"] == 799

        # 发布新 revision 后自动放行重新评估
        assert (
            check_ledger_skip(
                ledger,
                model_id="Org/candidate-x",
                revision_sha="rev_v2",
                snapshot_hash="any_snap",
                hardware_profile="gpu",
            )
            is None
        )

        # 仅针对 cpu_4c 的人工否决不影响 gpu
        record_human_decision(
            ledger,
            model_id="Org/candidate-y",
            revision_sha="rev_y1",
            decision="rejected_by_human",
            hardware_profile="cpu_4c",
        )
        assert (
            check_ledger_skip(
                ledger,
                model_id="Org/candidate-y",
                revision_sha="rev_y1",
                snapshot_hash="any_snap",
                hardware_profile="cpu_4c",
            )
            is not None
        )
        assert (
            check_ledger_skip(
                ledger,
                model_id="Org/candidate-y",
                revision_sha="rev_y1",
                snapshot_hash="any_snap",
                hardware_profile="gpu",
            )
            is None
        )

        # clear 可撤销人工处置
        record_human_decision(
            ledger,
            model_id="Org/candidate-x",
            revision_sha="rev_v1",
            decision="clear",
            hardware_profile="*",
        )
        assert (
            check_ledger_skip(
                ledger,
                model_id="Org/candidate-x",
                revision_sha="rev_v1",
                snapshot_hash="any_snap",
                hardware_profile="gpu",
            )
            is None
        )

    def test_atomic_persistence_and_corrupted_ledger_fail_closed(self, tmp_path: Path) -> None:
        ledger_path = tmp_path / "model_radar_ledger.json"
        # 不存在时返回空账本且不创建空文件
        empty = load_ledger(ledger_path)
        assert empty.entries == {}
        assert not ledger_path.exists()

        # 原子写入并验证持锁期间存在真实文件锁，且落盘后无临时 .tmp 残留
        lock_seen_inside = False

        def _mutate_and_check_lock(cur: ModelRadarLedger) -> None:
            nonlocal lock_seen_inside
            lock_seen_inside = (tmp_path / "model_radar_ledger.json.lock").exists()
            record_human_decision(
                cur,
                model_id="Org/demo",
                revision_sha="rev1",
                decision="wontfix",
                reason="manual test",
            )

        update_ledger(ledger_path, _mutate_and_check_lock)
        assert lock_seen_inside is True
        assert ledger_path.is_file()
        assert list(tmp_path.glob("model_radar_ledger.json.*.tmp")) == []
        reloaded = load_ledger(ledger_path)
        assert "Org/demo||rev1||*" in reloaded.human_decisions

        # 损坏文件明确抛错且不静默覆盖
        bad_path = tmp_path / "corrupt.json"
        bad_path.write_text("{broken json", encoding="utf-8")
        with pytest.raises(ValueError, match="JSON 损坏"):
            load_ledger(bad_path)

        bad_ver = tmp_path / "bad_ver.json"
        bad_ver.write_text(json.dumps({"schema_version": 99, "entries": {}}), encoding="utf-8")
        with pytest.raises(ValueError, match="schema_version"):
            load_ledger(bad_ver)

        # 正常保存再读取往返一致
        save_ledger(ledger_path, reloaded)
        assert (
            load_ledger(ledger_path).to_dict()["human_decisions"]
            == reloaded.to_dict()["human_decisions"]
        )


class TestRadarCliAndBenchInterop:
    """`jfox eval radar-discover` 与 `radar-ledger` CLI 契约及 `--model-meta` 互通。"""

    def test_discover_record_and_recheck_end_to_end(self, tmp_path: Path) -> None:
        ledger_path = tmp_path / "ledger.json"
        snap = compute_snapshot_hash("corpus_sha_111", "golden_sha_222")

        def fake_http(
            url: str, headers: Mapping[str, str], timeout: float, max_bytes: int
        ) -> Tuple[int, bytes]:
            if "/api/models/Qwen/Qwen3-0.6B" in url:
                return (
                    200,
                    json.dumps(
                        {
                            "id": "Qwen/Qwen3-0.6B",
                            "sha": "rev_aaa111",
                            "gated": False,
                            "cardData": {"license": "apache-2.0"},
                            "safetensors": {"total": 600_000_000},
                        }
                    ).encode("utf-8"),
                )
            if "/Qwen/Qwen3-0.6B/resolve/rev_aaa111/config.json" in url:
                return (
                    200,
                    json.dumps({"model_type": "qwen3", "max_position_embeddings": 32768}).encode(
                        "utf-8"
                    ),
                )
            return 404, b"not found"

        cfg = RadarConfig(
            hf_hub=HFHubSourceConfig(enabled=False),
            manual_models=(ManualCandidateSpec(model_id="Qwen/Qwen3-0.6B"),),
        )

        # 第 1 轮：候选通过准入并进入待测列表，产出兼容 #719 的 --model-meta
        r1 = run_radar_discover(
            config=cfg,
            hardware_profile="gpu",
            snapshot_hash=snap,
            ledger_path=ledger_path,
            offline=False,
            save_ledger=True,
            http_get=fake_http,
            installed_model_types={"qwen3"},
            use_detected_model_types=False,
        )
        assert r1.ledger_saved is True
        assert [c.model_id for c in r1.candidates] == ["Qwen/Qwen3-0.6B"]
        meta_path = tmp_path / "model_meta.json"
        meta_path.write_text(json.dumps(build_bench_model_meta(r1.candidates)), encoding="utf-8")
        parsed_meta = load_model_meta_overrides(meta_path)
        assert "Qwen/Qwen3-0.6B" in parsed_meta
        assert parsed_meta["Qwen/Qwen3-0.6B"].license == "apache-2.0"
        assert parsed_meta["Qwen/Qwen3-0.6B"].revision_sha == "rev_aaa111"
        assert parsed_meta["Qwen/Qwen3-0.6B"].params_b == 0.6

        # 回写 #719 bench 报告
        bench_file = tmp_path / "bench.json"
        bench_file.write_text(json.dumps(_sample_bench_report()), encoding="utf-8")
        runner = CliRunner()
        rec_res = runner.invoke(
            eval_app,
            [
                "radar-ledger",
                "record",
                "--bench-report",
                str(bench_file),
                "--ledger",
                str(ledger_path),
                "--issue-number",
                "812",
                "--json",
            ],
        )
        assert rec_res.exit_code == 0, rec_res.stdout
        rec_data = json.loads(rec_res.stdout)
        assert rec_data["success"] is True
        assert rec_data["recorded_count"] == 1

        # 第 2 轮：同 revision + 同 snapshot + 同硬件档位自动跳过
        r2 = run_radar_discover(
            config=cfg,
            hardware_profile="gpu",
            snapshot_hash=snap,
            ledger_path=ledger_path,
            offline=False,
            http_get=fake_http,
            installed_model_types={"qwen3"},
            use_detected_model_types=False,
        )
        assert r2.candidates == ()
        assert len(r2.skipped) == 1
        assert r2.skipped[0].skip_reason == "already_evaluated"
        assert r2.skipped[0].issue_number == 812

    def test_cli_discover_list_decide_and_error_json(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = CliRunner()
        ledger_path = tmp_path / "cli_ledger.json"
        meta_export = tmp_path / "exported_meta.json"
        report_out = tmp_path / "discover_report.md"

        # 伪造本地模型缓存使离线模式可完成架构预检
        fake_home = tmp_path / "home"
        cached_dir = fake_home / ".zettelkasten" / ".models" / "BAAI--bge-m3"
        cached_dir.mkdir(parents=True)
        (cached_dir / "config.json").write_text(
            json.dumps({"model_type": "xlm-roberta", "max_position_embeddings": 8192}),
            encoding="utf-8",
        )
        monkeypatch.setattr(Path, "home", lambda: fake_home)

        res = runner.invoke(
            eval_app,
            [
                "radar-discover",
                "--offline",
                "--manual",
                "BAAI/bge-m3",
                "--snapshot-hash",
                "snap_cli_1",
                "--ledger",
                str(ledger_path),
                "--export-model-meta",
                str(meta_export),
                "--save-ledger",
                "--json",
            ],
        )
        assert res.exit_code == 0, res.stdout
        payload = json.loads(res.stdout)
        assert payload["success"] is True
        assert payload["summary"]["candidates_count"] == 1
        assert payload["candidates"][0]["model_id"] == "BAAI/bge-m3"
        assert meta_export.is_file()
        assert "BAAI/bge-m3" in load_model_meta_overrides(meta_export)

        # 标记人工 wontfix
        dec_res = runner.invoke(
            eval_app,
            [
                "radar-ledger",
                "decide",
                "--model",
                "BAAI/bge-m3",
                "--revision",
                "unknown",
                "--decision",
                "wontfix",
                "--reason",
                "测试人工否决",
                "--ledger",
                str(ledger_path),
                "--json",
            ],
        )
        assert dec_res.exit_code == 0, dec_res.stdout
        dec_payload = json.loads(dec_res.stdout)
        assert dec_payload["success"] is True
        assert dec_payload["action"] == "recorded"

        # 再次运行 Markdown 输出，验证进入 skipped
        res_md = runner.invoke(
            eval_app,
            [
                "radar-discover",
                "--offline",
                "--manual",
                "BAAI/bge-m3",
                "--snapshot-hash",
                "snap_cli_1",
                "--ledger",
                str(ledger_path),
                "--output",
                str(report_out),
            ],
        )
        assert res_md.exit_code == 0, res_md.stdout
        assert "human_rejected" in res_md.stdout
        assert report_out.is_file()

        # 查看账本 list --json
        list_res = runner.invoke(
            eval_app,
            ["radar-ledger", "list", "--ledger", str(ledger_path), "--json"],
        )
        assert list_res.exit_code == 0, list_res.stdout
        list_data = json.loads(list_res.stdout)
        assert list_data["success"] is True
        assert list_data["entries_count"] == 1
        assert list_data["human_decisions_count"] == 1

        # 非法参数与非法处置按 #502 返回 {success: false, error} + exit 1（零外网请求）
        bad_hw = runner.invoke(
            eval_app,
            ["radar-discover", "--offline", "--hardware-profile", "tpu_v9", "--json"],
        )
        assert bad_hw.exit_code == 1
        bad_hw_json = json.loads(bad_hw.stdout)
        assert bad_hw_json["success"] is False

        bad_fmt = runner.invoke(
            eval_app,
            ["radar-discover", "--offline", "--format", "xml"],
        )
        assert bad_fmt.exit_code == 1

        bad_dec = runner.invoke(
            eval_app,
            [
                "radar-ledger",
                "decide",
                "--model",
                "BAAI/bge-m3",
                "--revision",
                "rev1",
                "--decision",
                "invalid_status",
                "--ledger",
                str(ledger_path),
                "--json",
            ],
        )
        assert bad_dec.exit_code == 1
        bad_dec_json = json.loads(bad_dec.stdout)
        assert bad_dec_json["success"] is False
        assert "不支持的 decision" in bad_dec_json["error"]
