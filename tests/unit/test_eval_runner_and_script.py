"""隔离评测运行器、eval_retrieval.py CLI 与零重依赖导入单测（#452 A3）。

命名严格避开 conftest.py 慢测自动打标关键词，确保全量进入 Fast CI（0 deselected）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from jfox.eval.golden import load_golden_set, parse_golden_data
from jfox.eval.metrics import compare_eval_reports
from jfox.eval.report import format_report_markdown, report_to_dict
from jfox.eval.runner import run_retrieval_eval

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "eval_retrieval.py"


class _DeterministicStubEncoder:
    """基于字符哈希的确定性离线 8 维编码桩（不加载任何 ML 权重）。"""

    model = object()
    model_name = "stub/deterministic-8d"
    adapter_fingerprint = "1122334455667788"
    _resolved_dim = 8
    dimension = 8

    @staticmethod
    def _vec(text: str) -> np.ndarray:
        arr = np.zeros(8, dtype=np.float32)
        for ch in text.lower():
            arr[ord(ch) % 8] += 1.0
        norm = float(np.linalg.norm(arr))
        return arr / norm if norm > 0 else np.ones(8, dtype=np.float32) / np.sqrt(8.0)

    def encode_document(self, text: str, *, title=None, content=None, daemon_only=False):
        return self._vec(text)

    def encode_query(self, text: str, *, daemon_only=False):
        return self._vec(text)


class TestEvalRunnerAndDeterminism:
    """校验离线回调运行、BM25 确定性重复运行、stub 后端全模式与漂移/降级错误边界。"""

    def test_runner_with_injected_callback_and_markdown_render(self):
        golden = parse_golden_data(
            [
                {
                    "id": "q01",
                    "query": "RRF 融合",
                    "type": "rare_term",
                    "judgments": {"n1": 2, "n2": 1},
                },
                {
                    "id": "q02",
                    "query": "量子计算",
                    "type": "no_answer",
                    "judgments": {"n2": 0},
                },
            ]
        )

        def _fake_fn(text: str, k: int, mode: str):
            if "RRF" in text:
                return [
                    {"id": "n1", "distance": 0.21},
                    {"id": "n2", "distance": 0.35},
                ][:k]
            return [{"id": "n2", "distance": 0.68}][:k]

        rep = run_retrieval_eval(golden, mode="all", top_k=10, search_fn=_fake_fn)
        assert set(rep.modes) == {"hybrid", "semantic", "keyword"}
        assert rep.primary_summary.overall.ndcg_at_10 == pytest.approx(1.0)
        assert rep.primary_summary.no_answer_stats.false_positive_count == 0

        payload = report_to_dict(rep)
        assert payload["schema_version"] == 1
        md = format_report_markdown(rep)
        assert "JFox 检索质量评测报告" in md
        assert "`rare_term`" in md
        assert "`no_answer`" in md

    def test_builtin_corpus_lexical_mode_is_deterministic_without_embed(self):
        golden = load_golden_set(REPO_ROOT / "tests" / "data" / "golden_set.yaml")
        # 即使无语义服务，keyword 模式也完全不碰向量库且两次结果 100% 一致
        with patch("jfox.embedding_backend.is_embedding_service_available", return_value=False):
            r1 = run_retrieval_eval(golden, mode="keyword", top_k=10)
            r2 = run_retrieval_eval(golden, mode="keyword", top_k=10)

        d1 = report_to_dict(r1)
        d2 = report_to_dict(r2)
        assert d1["overall"] == d2["overall"]
        assert d1["by_type"] == d2["by_type"]
        diff = compare_eval_reports(d2, d1)
        assert diff["overall"]["ndcg_at_10"]["delta"] == pytest.approx(0.0)
        assert diff["overall"]["recall_at_10"]["delta"] == pytest.approx(0.0)
        assert d1["overall"]["ndcg_at_10"] > 0.7

    def test_runner_all_modes_with_injected_stub_backend_and_drift_guard(self, tmp_path: Path):
        corpus = tmp_path / "mini_corpus"
        (corpus / "notes" / "permanent").mkdir(parents=True)
        for nid, title, body in (
            ("n1", "Louvain 算法", "Louvain 社区发现算法通过模块度优化划分图谱社区"),
            ("n2", "BM25 分词", "BM25 词频饱和和文档长度归一化提升关键词召回"),
            ("n3", "原子写入", "原子文件写入先写临时文件再 replace 防止崩溃损坏"),
        ):
            (corpus / "notes" / "permanent" / f"{nid}.md").write_text(
                f"---\nid: '{nid}'\ntitle: {title}\ntype: permanent\n---\n\n# {title}\n\n{body}\n",
                encoding="utf-8",
            )

        golden = parse_golden_data(
            {
                "version": 1,
                "corpus": {"id": "mini", "path": str(corpus), "sha256": "wrong_sha_for_drift"},
                "queries": [
                    {
                        "id": "q01",
                        "query": "Louvain 社区发现",
                        "type": "rare_term",
                        "judgments": {"n1": 2, "n2": 0, "n3": 0},
                    },
                    {
                        "id": "q02",
                        "query": "量子计算表面码",
                        "type": "no_answer",
                        "judgments": {"n1": 0, "n2": 0, "n3": 0},
                    },
                ],
            }
        )

        # strict_corpus=True 拦截语料漂移
        with pytest.raises(ValueError, match="语料快照内容已发生漂移"):
            run_retrieval_eval(golden, mode="keyword", strict_corpus=True)

        # 注入离线 stub backend 跑完 hybrid/semantic/keyword 三模式，不碰全局单例
        rep = run_retrieval_eval(
            golden,
            mode="all",
            top_k=3,
            backend=_DeterministicStubEncoder(),
        )
        assert set(rep.modes) == {"hybrid", "semantic", "keyword"}
        assert rep.runtime_model == "stub/deterministic-8d"
        assert rep.runtime_dimension == 8
        assert any("语料快照内容已发生漂移" in w for w in rep.warnings)
        # 源语料目录绝不被写入 .zk
        assert not (corpus / ".zk").exists()

    def test_runner_fails_clearly_when_dense_service_missing(self):
        golden = load_golden_set(REPO_ROOT / "tests" / "data" / "golden_set.yaml")
        with patch("jfox.embedding_backend.is_embedding_service_available", return_value=False):
            with pytest.raises(RuntimeError, match="--mode keyword"):
                run_retrieval_eval(golden, mode="hybrid")


class TestEvalScriptCliAndLazyImports:
    """校验 scripts/eval_retrieval.py 命令行子命令与零重依赖导入契约。"""

    def test_eval_module_lazy_import_has_no_heavy_deps(self):
        script = (
            "import sys; from pathlib import Path; sys.path.insert(0, str(Path.cwd()))\n"
            "import jfox.eval  # noqa: F401\n"
            "heavy = [m for m in ('chromadb', 'torch', 'sentence_transformers', 'numpy') "
            "if m in sys.modules]\n"
            "print(','.join(heavy))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(REPO_ROOT),
            check=True,
            capture_output=True,
            text=True,
        )
        assert proc.stdout.strip() == ""

    def test_script_validate_run_baseline_freeze_and_pool_end_to_end(self, tmp_path: Path, capsys):
        import importlib.util

        spec = importlib.util.spec_from_file_location("eval_retrieval_script", SCRIPT_PATH)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        golden_file = REPO_ROOT / "tests" / "data" / "golden_set.yaml"
        corpus_dir = REPO_ROOT / "tests" / "data" / "eval_corpus"

        # 1. validate
        assert mod.main(["validate", "--golden", str(golden_file), "--strict-types", "--json"]) == 0
        val_out = json.loads(capsys.readouterr().out)
        assert val_out["ok"] is True
        assert val_out["query_count"] == 26

        # 2. 直接传 --golden（默认 run 子命令）+ 输出 baseline JSON
        base_json = tmp_path / "base.json"
        rc = mod.main(
            [
                "--golden",
                str(golden_file),
                "--mode",
                "keyword",
                "--output",
                str(base_json),
                "--format",
                "json",
            ]
        )
        assert rc == 0
        out1 = json.loads(capsys.readouterr().out)
        assert out1["mode"] == "keyword"
        assert base_json.is_file()

        # 3. --baseline 对比输出 delta
        rc2 = mod.main(
            [
                "--golden",
                str(golden_file),
                "--mode",
                "keyword",
                "--baseline",
                str(base_json),
            ]
        )
        assert rc2 == 0
        md_out = capsys.readouterr().out
        assert "NDCG@10 (Δ)" in md_out
        assert "+0.0000" in md_out

        # 4. freeze 冻结快照到临时目录
        snap_dir = tmp_path / "frozen_copy"
        rc3 = mod.main(
            ["freeze", "--source-dir", str(corpus_dir), "--output", str(snap_dir), "--json"]
        )
        assert rc3 == 0
        freeze_out = json.loads(capsys.readouterr().out)
        assert freeze_out["ok"] is True
        assert freeze_out["note_count"] == 50

        # 5. pool --mode keyword --merge-into 增量合并
        draft_out = tmp_path / "draft.yaml"
        rc4 = mod.main(
            [
                "pool",
                "--corpus",
                str(snap_dir),
                "--merge-into",
                str(golden_file),
                "--output",
                str(draft_out),
                "--mode",
                "keyword",
                "--json",
            ]
        )
        assert rc4 == 0
        pool_out = json.loads(capsys.readouterr().out)
        assert pool_out["ok"] is True
        assert pool_out["existing_judgments"] >= 400
        assert draft_out.is_file()

    def test_lexical_mode_imports_no_chroma_and_touches_no_global_index_cache(self):
        script = (
            "import sys; from pathlib import Path; sys.path.insert(0, str(Path.cwd()))\n"
            "import jfox.note_index as ni\n"
            "from jfox.eval import load_golden_set, run_retrieval_eval\n"
            "gs = load_golden_set(Path('tests/data/golden_set.yaml'))\n"
            "rep = run_retrieval_eval(gs, mode='keyword', top_k=10)\n"
            "leaked = [m for m in ('chromadb', 'jfox.vector_store', 'jfox.embedding_backend') "
            "if m in sys.modules]\n"
            "assert not leaked, f'leaked modules: {leaked}'\n"
            "assert ni._index_cache is None and not ni._index_caches, 'global note_index mutated'\n"
            "print('CLEAN_ISOLATED_LEXICAL', rep.primary_summary.overall.ndcg_at_10)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(REPO_ROOT),
            check=True,
            capture_output=True,
            text=True,
        )
        assert "CLEAN_ISOLATED_LEXICAL" in proc.stdout
