"""#719 后端离线隔离、资源探针、防误删缓存清理、子进程强杀与 CLI 契约单元测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from typer.testing import CliRunner

from jfox.embedding_backend import EmbeddingBackend, ModelNotCachedError
from jfox.eval._bench_worker import _classify_exception, _compute_similarity_snapshot_from_store
from jfox.eval.bench import (
    ModelBenchTask,
    RawModelBenchOutcome,
    run_eval_bench,
    run_model_in_subprocess,
)
from jfox.eval.bench_models import (
    CandidateBenchResult,
    ComplianceMeta,
    GateDecision,
    PerformanceMetrics,
    SimilaritySnapshot,
)
from jfox.eval.bench_resources import (
    _parse_linux_meminfo_available_kb,
    _parse_linux_proc_status_kb,
    cleanup_unselected_caches,
    compute_throughput_metrics,
    resolve_protected_models,
    snapshot_model_cache_state,
)
from jfox.eval.cli import eval_app
from jfox.eval.metrics import EvalSummary, NoAnswerStats, QueryEvalResult, StratumMetrics

REPO_ROOT = Path(__file__).resolve().parents[2]
BUILTIN_GOLDEN = REPO_ROOT / "tests" / "data" / "golden_set.yaml"


def _stub_summary(ndcg: float, *, unjudged: float = 0.0) -> EvalSummary:
    st = StratumMetrics(
        query_count=26,
        answerable_count=22,
        ndcg_at_10=ndcg,
        recall_at_5=0.75,
        recall_at_10=0.85,
        mrr=1.0,
        unique_notes_at_10=10.0,
        unjudged_rate_at_10=unjudged,
    )
    by_type = {k: st for k in ("rare_term", "common_query", "long_chinese", "mixed_lang")}
    return EvalSummary(
        overall=st,
        by_type=by_type,
        no_answer_stats=NoAnswerStats(
            query_count=4,
            distance_count=4,
            distance_threshold=0.45,
            min_distance=0.50,
            median_distance=0.55,
            p90_distance=0.62,
            max_distance=0.66,
            false_positive_count=0,
            false_positive_rate=0.0,
        ),
        per_query=(
            QueryEvalResult(
                query_id="q09",
                query="stub",
                query_type="common_query",
                retrieved_ids=("n1",),
                ndcg_at_10=ndcg,
                recall_at_5=0.8,
                recall_at_10=0.9,
                mrr=1.0,
                unique_notes_at_10=1,
                unjudged_rate_at_10=unjudged,
            ),
        ),
    )


class TestBackendIsolationAndResourceProbes:
    def test_backend_use_daemon_false_and_offline_blocks_downloader_and_repair(
        self, tmp_path: Path, monkeypatch
    ):
        # 1. use_daemon=False 绝不检测在线 daemon
        backend_no_daemon = EmbeddingBackend(
            model_name="BAAI/bge-m3", device="cpu", use_daemon=False, offline=True
        )
        assert backend_no_daemon._check_daemon() is False

        # 2. offline=True 未命中缓存时直接抛 ModelNotCachedError，且绝不调用 ensure_cached
        mock_st_module = SimpleNamespace(SentenceTransformer=MagicMock())
        monkeypatch.setitem(sys.modules, "sentence_transformers", mock_st_module)
        with (
            patch.object(EmbeddingBackend, "_get_local_model_path", return_value=None),
            patch("jfox.model_downloader.find_hf_hub_snapshot_dir", return_value=None),
            patch("jfox.model_downloader.ModelDownloader.ensure_cached") as mock_ensure,
        ):
            with pytest.raises(ModelNotCachedError):
                backend_no_daemon.load()
            mock_ensure.assert_not_called()

        # 3. offline=True 命中本地缓存时，向 _guard_incomplete_local_model_dir 传 attempt_repair=False，
        #    并实测读取 loaded_dtype 与 loaded_max_seq_length
        local_dir = tmp_path / "cached_model"
        local_dir.mkdir()
        (local_dir / "config.json").write_text(
            json.dumps({"model_type": "xlm-roberta", "hidden_size": 1024}),
            encoding="utf-8",
        )
        (local_dir / "model.safetensors").write_bytes(b"fake-weight")

        fake_param = SimpleNamespace(dtype="torch.float32")
        fake_st_instance = MagicMock()
        fake_st_instance.parameters.return_value = iter([fake_param])
        fake_st_instance.max_seq_length = 4096
        fake_st_instance.get_sentence_embedding_dimension.return_value = 1024
        mock_st_cls = MagicMock(return_value=fake_st_instance)
        monkeypatch.setitem(
            sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=mock_st_cls)
        )

        backend_ok = EmbeddingBackend(
            model_name="BAAI/bge-m3", device="cpu", use_daemon=False, offline=True
        )
        with (
            patch.object(EmbeddingBackend, "_get_local_model_path", return_value=local_dir),
            patch.object(
                EmbeddingBackend, "_guard_incomplete_local_model_dir", return_value=local_dir
            ) as mock_guard,
            patch("jfox.embedding_backend.get_installed_model_types", return_value={"xlm-roberta"}),
        ):
            backend_ok.load()
            mock_guard.assert_called_once_with(local_dir, attempt_repair=False)
            assert backend_ok.loaded_dtype == "float32"
            assert backend_ok.loaded_max_seq_length == 4096
            assert backend_ok.loaded_probe_dir == local_dir

    def test_linux_proc_parsers_and_4k_throughput_extrapolation(self):
        status_text = "Name:\tpython\nVmPeak:\t512000 kB\nVmHWM:\t262144 kB\nVmRSS:\t131072 kB\n"
        assert _parse_linux_proc_status_kb(status_text) == 262144.0
        assert _parse_linux_proc_status_kb("VmRSS:\t102400 kB\n") == 102400.0
        assert _parse_linux_proc_status_kb("nothing") is None

        meminfo_text = "MemTotal:       16384000 kB\nMemFree:         1000000 kB\nMemAvailable:    8192000 kB\n"
        assert _parse_linux_meminfo_available_kb(meminfo_text) == 8192000.0

        nps, est_4k = compute_throughput_metrics(50, 2.0, target_notes=4000)
        assert nps == 25.0
        assert est_4k == 160.0
        assert compute_throughput_metrics(0, 1.0) == (None, None)

    def test_cleanup_unselected_cache_four_layer_safety_guard(self, tmp_path: Path):
        hf_cache = tmp_path / "hf_hub"
        local_root = tmp_path / "local_models"
        hf_cache.mkdir()
        local_root.mkdir()

        # 1. 运行前已存在的缓存（必须永久保留，即使 verdict=keep_current）
        pre_dir = hf_cache / "models--org--preexisting"
        pre_dir.mkdir()
        (pre_dir / "model.safetensors").write_bytes(b"x" * 2048)

        # 2. 受保护生产/基线模型（即使本轮新建也绝不删除）
        models = [
            "org/preexisting",
            "BAAI/bge-m3",
            "org/winner",
            "org/manual",
            "org/loser-new",
            "org/broken-new",
        ]
        snaps = snapshot_model_cache_state(
            models, hf_hub_cache=hf_cache, local_model_root=local_root
        )

        # 模拟评测期间新下载的目录
        for m_dir in (
            hf_cache / "models--BAAI--bge-m3",
            hf_cache / "models--org--winner",
            hf_cache / "models--org--manual",
            hf_cache / "models--org--loser-new",
            local_root / "org--broken-new",
        ):
            m_dir.mkdir()
            (m_dir / "model.safetensors").write_bytes(b"w" * 4096)

        verdicts = {
            "org/preexisting": "keep_current",
            "BAAI/bge-m3": "keep_current",
            "org/winner": "recommend_switch",
            "org/manual": "needs_manual_review",
            "org/loser-new": "keep_current",
            "org/broken-new": "incompatible",
        }
        per_model, summary = cleanup_unselected_caches(
            snaps,
            verdicts,
            protected_models={"BAAI/bge-m3"},
            hf_hub_cache=hf_cache,
            local_model_root=local_root,
        )

        # 受保护项全部完好
        assert pre_dir.is_dir()
        assert (hf_cache / "models--BAAI--bge-m3").is_dir()
        assert (hf_cache / "models--org--winner").is_dir()
        assert (hf_cache / "models--org--manual").is_dir()
        assert per_model["org/preexisting"]["skipped_reason"] == "preexisting_cache_preserved"
        assert per_model["BAAI/bge-m3"]["skipped_reason"] == "protected_model"
        assert per_model["org/winner"]["skipped_reason"] == "retained_verdict:recommend_switch"
        assert per_model["org/manual"]["skipped_reason"] == "retained_verdict:needs_manual_review"

        # 仅本轮新下载的 keep_current 与 incompatible 目录被删除
        assert not (hf_cache / "models--org--loser-new").exists()
        assert not (local_root / "org--broken-new").exists()
        assert summary["removed_dir_count"] == 2
        assert summary["reclaimed_bytes"] == 8192

    def test_resolve_protected_models_reads_kb_config_and_index_state(self, tmp_path: Path):
        # 1. 正常自定义模型 + index_state.json 双重保护
        kb1 = tmp_path / "kb_custom"
        (kb1 / ".zk").mkdir(parents=True)
        (kb1 / ".zk" / "config.yaml").write_text(
            "embedding_model: org/prod-custom\n", encoding="utf-8"
        )
        (kb1 / ".zk" / "index_state.json").write_text(
            json.dumps({"embedding_model": "org/indexed-prod"}), encoding="utf-8"
        )
        prot1 = resolve_protected_models(kb_base_dir=kb1)
        assert "org/prod-custom" in prot1
        assert "org/indexed-prod" in prot1

        # 2. 空/畸形 config.yaml 时回落内置默认模型，且绝不跳过 index_state.json 保护
        kb2 = tmp_path / "kb_empty_cfg"
        (kb2 / ".zk").mkdir(parents=True)
        (kb2 / ".zk" / "config.yaml").write_text("", encoding="utf-8")
        (kb2 / ".zk" / "index_state.json").write_text(
            json.dumps({"embedding_model": "org/still-protected"}), encoding="utf-8"
        )
        prot2 = resolve_protected_models(kb_base_dir=kb2)
        assert "BAAI/bge-m3" in prot2
        assert "BAAI/bge-small-zh-v1.5" in prot2
        assert "org/still-protected" in prot2

    def test_worker_exception_classification_avoids_gated_substring_false_positive(self):
        status, code, gated, _ = _classify_exception(RuntimeError("error propagated from backend"))
        assert (status, code, gated) == ("failed", "runtime_error", False)

        status2, code2, gated2, _ = _classify_exception(
            RuntimeError("Cannot access gated repo for url")
        )
        assert (status2, code2, gated2) == ("incompatible", "gated", True)


class TestBenchOrchestratorAndSubprocessIsolation:
    def test_orch_shared_bm25_blindspot_and_fault_isolation(self, tmp_path: Path):
        meta_file = tmp_path / "meta.json"
        meta_file.write_text(
            json.dumps(
                {
                    "gated/model": {"gated": True, "license": "mit"},
                    "org/strong": {"license": "apache-2.0", "revision_sha": "rev999"},
                }
            ),
            encoding="utf-8",
        )

        invoked: list[str] = []

        def fake_runner(task: ModelBenchTask) -> RawModelBenchOutcome:
            invoked.append(task.model_id)
            if task.model_id == "BAAI/bge-m3":
                return RawModelBenchOutcome(
                    model_id=task.model_id,
                    status="ok",
                    quality={
                        "hybrid": _stub_summary(0.90),
                        "semantic": _stub_summary(0.88),
                    },
                    performance=PerformanceMetrics(
                        cold_start_seconds=1.2,
                        query_latency_p50_ms=14.0,
                        query_latency_p95_ms=24.0,
                        index_build_seconds=1.5,
                        index_notes_per_second=33.3,
                        est_rebuild_current_seconds=1.5,
                        est_rebuild_4000_seconds=120.0,
                        peak_rss_mb=1200.0,
                        peak_vram_mb=2200.0,
                    ),
                    similarity=SimilaritySnapshot(
                        p50=0.60,
                        p75=0.66,
                        p90=0.73,
                        p95=0.78,
                        p99=0.83,
                        note_count=50,
                        dimension=1024,
                    ),
                    compliance=ComplianceMeta(
                        license="mit",
                        license_source="builtin",
                        profile_source="builtin",
                        dimension=1024,
                    ),
                )
            if task.model_id == "crash/model":
                return RawModelBenchOutcome(
                    model_id=task.model_id,
                    status="failed",
                    error_code="oom",
                    error="CUDA out of memory",
                )
            return RawModelBenchOutcome(
                model_id=task.model_id,
                status="ok",
                quality={
                    "hybrid": _stub_summary(0.95),
                    "semantic": _stub_summary(0.93),
                },
                performance=PerformanceMetrics(
                    cold_start_seconds=1.4,
                    query_latency_p50_ms=18.0,
                    query_latency_p95_ms=32.0,
                    index_build_seconds=1.8,
                    index_notes_per_second=27.8,
                    est_rebuild_current_seconds=1.8,
                    est_rebuild_4000_seconds=144.0,
                    peak_rss_mb=1400.0,
                    peak_vram_mb=2600.0,
                ),
                similarity=SimilaritySnapshot(
                    p50=0.62, p75=0.68, p90=0.75, p95=0.80, p99=0.85, note_count=50, dimension=1024
                ),
                compliance=ComplianceMeta(
                    license="apache-2.0",
                    license_source="meta_override",
                    profile_source="builtin",
                    dimension=1024,
                    revision_sha="rev999",
                ),
            )

        report = run_eval_bench(
            golden_path=BUILTIN_GOLDEN,
            models=["BAAI/bge-m3,gated/model,crash/model,org/strong,org/strong"],
            model_meta_path=meta_file,
            hardware_profile="gpu",
            model_runner=fake_runner,
            hf_hub_cache=tmp_path / "hf",
            local_model_root=tmp_path / "local",
            protected_models_override=["BAAI/bge-m3"],
        )

        # gated/model 在拉起 runner 前已被元数据预检零下载拦截；重复项 org/strong 被去重
        assert invoked == ["BAAI/bge-m3", "crash/model", "org/strong"]
        assert report.shared_bm25_summary is not None
        assert len(report.bm25_blindspot_query_ids) >= 1
        assert report.overall_verdict == "recommend_switch"
        assert report.exit_code == 10
        assert report.recommended_model == "org/strong"

        by_id = {c.model_id: c for c in report.candidates}
        assert by_id["gated/model"].decision is not None
        assert by_id["gated/model"].decision.verdict == "incompatible"
        assert by_id["crash/model"].decision is not None
        assert by_id["crash/model"].decision.verdict == "incompatible"
        assert by_id["org/strong"].bm25_attribution is not None
        assert by_id["org/strong"].bm25_attribution.bm25_share_of_hybrid is not None

    def test_subprocess_worker_real_timeout_kill_and_crash_recovery(
        self, tmp_path: Path, monkeypatch
    ):
        # 构造两个极简假 worker 模块（睡眠超时 vs 非零崩溃）验证真实子进程强杀与崩溃隔离
        pkg_dir = tmp_path / "fake_workers"
        pkg_dir.mkdir()
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
        (pkg_dir / "hang.py").write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
        (pkg_dir / "crash.py").write_text(
            "import sys\nsys.stderr.write('boom-worker\\n')\nsys.exit(7)\n",
            encoding="utf-8",
        )

        existing_pp = os.environ.get("PYTHONPATH", "")
        monkeypatch.setenv(
            "PYTHONPATH",
            f"{tmp_path}{os.pathsep}{existing_pp}" if existing_pp else str(tmp_path),
        )

        base_task = ModelBenchTask(
            model_id="org/test-sub",
            hardware_profile="cpu_4c",
            device="cpu",
            cpu_threads=2,
            cuda_visible_devices=None,
            corpus_dir=tmp_path,
            golden_path=BUILTIN_GOLDEN,
            shared_zk_dir=tmp_path / "shared",
            model_zk_dir=tmp_path / "m1" / ".zk",
            top_k=10,
            rrf_k=60,
            distance_threshold=0.45,
            include_archived=False,
            allow_remote_code=False,
            offline=True,
            timeout_seconds=1,
            min_free_ram_mb=None,
            min_free_vram_mb=None,
        )

        timeout_res = run_model_in_subprocess(base_task, worker_module="fake_workers.hang")
        assert timeout_res.status == "timeout"
        assert timeout_res.error_code == "timeout"

        crash_task = ModelBenchTask(
            **{
                **base_task.__dict__,
                "model_zk_dir": tmp_path / "m2" / ".zk",
                "timeout_seconds": 15,
            }
        )
        crash_res = run_model_in_subprocess(crash_task, worker_module="fake_workers.crash")
        assert crash_res.status == "failed"
        assert crash_res.error_code == "worker_crash"
        assert "boom-worker" in (crash_res.error or "")

    def test_worker_similarity_snapshot_matches_jfox_similarity_math(self):
        from jfox.similarity import QUANTILE_POINTS, nearest_neighbor_scores, quantiles

        rng = np.random.default_rng(42)
        mat = rng.normal(size=(8, 16)).astype(np.float32)
        # 故意打乱顺序验证 worker 内部按 note_id 确定性排序
        ids = ["n08", "n01", "n05", "n03", "n07", "n02", "n06", "n04"]

        class _StubStore:
            def get_all_embeddings(self, note_type=None):
                return list(ids), [{} for _ in ids], mat.copy()

        snap = _compute_similarity_snapshot_from_store(_StubStore(), dimension=16)
        order = sorted(range(len(ids)), key=lambda i: ids[i])
        expected_q = quantiles(nearest_neighbor_scores(mat[order]), QUANTILE_POINTS)
        assert snap.note_count == 8
        assert snap.sampled is False
        assert snap.dimension == 16
        assert snap.p50 == pytest.approx(expected_q["p50"], abs=1e-5)
        assert snap.p90 == pytest.approx(expected_q["p90"], abs=1e-5)
        assert snap.p95 == pytest.approx(expected_q["p95"], abs=1e-5)


class TestEvalBenchCliContracts:
    @pytest.mark.parametrize(
        ("verdict", "expected_code"),
        [
            ("keep_current", 0),
            ("recommend_switch", 10),
            ("needs_manual_review", 20),
            ("incompatible", 30),
        ],
    )
    def test_cli_verdict_exit_codes_json_purity_and_output_file(
        self, tmp_path: Path, verdict: str, expected_code: int
    ):
        runner = CliRunner()
        out_file = tmp_path / f"report_{verdict}.json"

        fake_cand = CandidateBenchResult(
            model_id="BAAI/bge-m3",
            is_baseline=True,
            status="ok",
            quality={"hybrid": _stub_summary(0.91), "semantic": _stub_summary(0.89)},
            decision=GateDecision(verdict=verdict, exit_code=expected_code),  # type: ignore[arg-type]
        )
        from jfox.eval.bench_models import DEFAULT_GATE_THRESHOLDS, BenchReport

        fake_report = BenchReport(
            generated_at="2026-12-27T00:00:00+00:00",
            hardware_profile="gpu",
            device_requested="auto",
            cpu_threads=None,
            top_k=10,
            rrf_k=60,
            distance_threshold=0.45,
            corpus_id="c",
            corpus_sha256="a" * 64,
            corpus_note_count=50,
            golden_sha256="b" * 64,
            golden_query_count=26,
            baseline_source="none",
            baseline_model="BAAI/bge-m3",
            shared_bm25_seconds=0.05,
            shared_bm25_summary=_stub_summary(0.84),
            bm25_blindspot_query_ids=("q09",),
            thresholds=DEFAULT_GATE_THRESHOLDS["gpu"],
            overall_verdict=verdict,  # type: ignore[arg-type]
            exit_code=expected_code,
            recommended_model="BAAI/bge-m3" if verdict == "recommend_switch" else None,
            candidates=(fake_cand,),
        )

        with patch("jfox.eval.bench.run_eval_bench", return_value=fake_report):
            res = runner.invoke(
                eval_app,
                [
                    "bench",
                    "--golden",
                    str(BUILTIN_GOLDEN),
                    "--models",
                    "BAAI/bge-m3",
                    "--json",
                    "--output",
                    str(out_file),
                ],
            )
        assert res.exit_code == expected_code
        parsed = json.loads(res.stdout)
        assert parsed["success"] is True
        assert parsed["overall_verdict"] == verdict
        assert parsed["exit_code"] == expected_code
        assert json.loads(out_file.read_text(encoding="utf-8"))["overall_verdict"] == verdict

    def test_cli_invalid_format_emits_502_error_json(self):
        runner = CliRunner()
        res = runner.invoke(
            eval_app,
            [
                "bench",
                "--golden",
                str(BUILTIN_GOLDEN),
                "--models",
                "BAAI/bge-m3",
                "--hardware-profile",
                "bad_hw",
                "--json",
            ],
        )
        assert res.exit_code == 1
        parsed = json.loads(res.stdout)
        assert parsed["success"] is False
        assert "hardware_profile" in parsed["error"]

    def test_cli_eval_help_and_lazy_import_stay_clean(self):
        script = (
            "import sys\n"
            "sys.path.insert(0, " + repr(str(REPO_ROOT)) + ")\n"
            "import jfox.cli\n"
            "import jfox.eval\n"
            "heavy = [m for m in ('chromadb', 'torch', 'sentence_transformers', 'numpy') if m in sys.modules]\n"
            "print(','.join(heavy) or 'CLEAN')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            check=True,
            capture_output=True,
            text=True,
        )
        assert proc.stdout.strip() == "CLEAN"
