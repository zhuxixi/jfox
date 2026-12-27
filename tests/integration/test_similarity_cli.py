"""CLI contract tests for `jfox similarity` (deterministic stub, no model)."""

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from typer.testing import CliRunner

from jfox.cli import app
from jfox.config import ZKConfig
from jfox.global_config import SimilarityConfig, SimilarityPolicyOverride
from jfox.similarity import (
    DEFAULT_GRAY_BELOW,
    DEFAULT_PASS_BELOW,
    DEFAULT_PASS_BELOW_1024,
    DIMENSION_DEFAULT_PASS_BELOW,
    Baseline,
    LiveRecords,
)

pytestmark = [pytest.mark.integration, pytest.mark.fast]

runner = CliRunner()


def _cfg(tmp_path):
    cfg = ZKConfig(base_dir=tmp_path)
    cfg.ensure_dirs()
    return cfg


def _records():
    return LiveRecords(
        ids=["n0", "n1", "n2"],
        titles=["T0", "T1", "T2"],
        matrix=np.eye(3, dtype=np.float32),
    )


def _baseline():
    return Baseline(
        model="stub",
        dimension=3,
        note_count=3,
        sampled=False,
        quantiles={"p50": 0.6, "p75": 0.7, "p90": 0.8, "p95": 0.9, "p99": 0.95},
        nn_values=np.array([0.5, 0.6, 0.7, 0.8, 0.9, 0.95], dtype=np.float32),
        index_rebuilt_at=None,
        computed_at=datetime(2026, 10, 21, 0, 0, 0).isoformat(),
    )


class _StubBackend:
    def __init__(self, unit_vector):
        self.unit_vector = np.asarray(unit_vector, dtype=np.float32)

    def encode_single(self, text, *, daemon_only=False):
        return self.unit_vector


def _patch_common(
    monkeypatch,
    tmp_path,
    *,
    with_baseline=True,
    records=None,
    baseline=None,
    policy_config=None,
):
    cfg = _cfg(tmp_path)
    recs = records if records is not None else _records()
    base = (baseline if baseline is not None else _baseline()) if with_baseline else None
    monkeypatch.setattr("jfox.similarity_cli._current_config", lambda: cfg)
    monkeypatch.setattr("jfox.similarity_cli.current_kb_name", lambda: cfg.base_dir.name)
    monkeypatch.setattr("jfox.similarity_cli._current_similarity_config", lambda: policy_config)
    monkeypatch.setattr("jfox.similarity.load_live_records", lambda cfg: recs)
    monkeypatch.setattr(
        "jfox.similarity.compute_baseline",
        lambda cfg, **kwargs: base,
    )
    return cfg


def test_stats_json_contract(monkeypatch, tmp_path):
    _patch_common(monkeypatch, tmp_path)
    result = runner.invoke(app, ["similarity", "stats", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["success"] is True
    assert payload["note_count"] == 3
    assert payload["baseline"]["p99"] == pytest.approx(0.95)
    assert payload["policy"] == {"pass_below": DEFAULT_PASS_BELOW, "gray_below": DEFAULT_GRAY_BELOW}
    assert payload["policy_source"] == "default"


def test_check_option_defaults_match_core_constants():
    """CLI defaults stay None (lazy numpy + config/dimension resolution) and core constants stay pinned."""
    import inspect

    from jfox.similarity_cli import check_cmd

    params = inspect.signature(check_cmd).parameters
    assert params["pass_below"].default.default is None
    assert params["gray_below"].default.default is None
    assert DEFAULT_PASS_BELOW == 20
    assert DEFAULT_PASS_BELOW_1024 == 45
    assert DEFAULT_GRAY_BELOW == 90
    assert DIMENSION_DEFAULT_PASS_BELOW == {1024: 45}


def test_root_cli_import_keeps_numpy_lazy():
    """Importing jfox.cli (which registers similarity_app) must not pull numpy."""
    repo_root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": str(repo_root)}
    proc = subprocess.run(
        [sys.executable, "-c", "import sys, jfox.cli; print('numpy' in sys.modules)"],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    assert proc.stdout.strip() == "False"


def _records_1024():
    matrix = np.zeros((3, 1024), dtype=np.float32)
    matrix[0, 0] = 1.0
    matrix[1, 1] = 1.0
    matrix[2, 2] = 1.0
    return LiveRecords(ids=["n0", "n1", "n2"], titles=["T0", "T1", "T2"], matrix=matrix)


def _baseline_1024():
    return Baseline(
        model="auto",
        dimension=1024,
        note_count=6,
        sampled=False,
        quantiles={"p50": 0.6, "p75": 0.7, "p90": 0.8, "p95": 0.9, "p99": 0.95},
        nn_values=np.array([0.5, 0.6, 0.7, 0.8, 0.9, 0.95], dtype=np.float32),
        index_rebuilt_at=None,
        computed_at=datetime(2026, 12, 27, 0, 0, 0).isoformat(),
    )


def test_stats_and_check_use_1024_dimension_default_and_table_echo(monkeypatch, tmp_path):
    _patch_common(
        monkeypatch,
        tmp_path,
        records=_records_1024(),
        baseline=_baseline_1024(),
    )
    cand = np.zeros(1024, dtype=np.float32)
    cand[0] = 0.65  # p33.3 -> new under 45/90
    cand[3] = float(np.sqrt(1.0 - 0.65**2))
    monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: _StubBackend(cand))

    stats_json = runner.invoke(app, ["similarity", "stats", "--json"])
    assert stats_json.exit_code == 0, stats_json.output
    sp = json.loads(stats_json.output)
    assert sp["policy"] == {"pass_below": 45, "gray_below": 90}
    assert sp["policy_source"] == "dimension_default"

    stats_table = runner.invoke(app, ["similarity", "stats"])
    assert stats_table.exit_code == 0, stats_table.output
    assert "Policy: 45/90 (dimension_default)" in stats_table.output

    check_res = runner.invoke(
        app, ["similarity", "check", "--content", "新正文", "--title", "新标题", "--json"]
    )
    assert check_res.exit_code == 0, check_res.output
    cp = json.loads(check_res.output)
    assert cp["policy"] == {"pass_below": 45, "gray_below": 90}
    assert cp["policy_source"] == "dimension_default"
    assert cp["verdict"] == "new"


def test_cli_policy_precedence_config_and_flag_override(monkeypatch, tmp_path):
    sim_cfg = SimilarityConfig(
        pass_below=35,
        overrides={tmp_path.name: SimilarityPolicyOverride(pass_below=25)},
    )
    _patch_common(
        monkeypatch,
        tmp_path,
        records=_records_1024(),
        baseline=_baseline_1024(),
        policy_config=sim_cfg,
    )
    cand = np.zeros(1024, dtype=np.float32)
    cand[0] = 0.65  # p33.3 -> gray under kb override 25, new under CLI 40
    cand[3] = float(np.sqrt(1.0 - 0.65**2))
    monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: _StubBackend(cand))

    # KB config override wins over global & 1024-dim default
    res_cfg = runner.invoke(
        app, ["similarity", "check", "--content", "正文", "--title", "标题", "--json"]
    )
    assert res_cfg.exit_code == 0, res_cfg.output
    p_cfg = json.loads(res_cfg.output)
    assert p_cfg["policy"] == {"pass_below": 25, "gray_below": 90}
    assert p_cfg["policy_source"] == "kb_config"
    assert p_cfg["verdict"] == "gray"

    # Explicit CLI flag wins over KB config override
    res_cli = runner.invoke(
        app,
        [
            "similarity",
            "check",
            "--content",
            "正文",
            "--title",
            "标题",
            "--pass-below",
            "40",
            "--json",
        ],
    )
    assert res_cli.exit_code == 0, res_cli.output
    p_cli = json.loads(res_cli.output)
    assert p_cli["policy"] == {"pass_below": 40, "gray_below": 90}
    assert p_cli["policy_source"] == "cli"
    assert p_cli["verdict"] == "new"


def test_check_rejects_single_sided_invalid_cli_against_dimension_default(monkeypatch, tmp_path):
    _patch_common(
        monkeypatch,
        tmp_path,
        records=_records_1024(),
        baseline=_baseline_1024(),
    )
    res = runner.invoke(
        app,
        ["similarity", "check", "--content", "正文", "--gray-below", "40", "--json"],
    )
    assert res.exit_code == 1
    payload = json.loads(res.output)
    assert payload["success"] is False
    assert "pass_below" in payload["error"] or "pass-below" in payload["error"]


def test_cli_reuses_canonical_current_kb_name_for_kb_override(monkeypatch, tmp_path):
    """similarity_cli must reuse config.current_kb_name() (registry lookup > JFOX_KB > basename)."""
    import jfox.similarity_cli as sim_cli
    from jfox.config import config as global_cfg
    from jfox.global_config import GlobalConfigManager
    from jfox.kb_manager import KnowledgeBaseManager

    assert not hasattr(sim_cli, "_resolve_active_kb_name")

    custom_dir = tmp_path / "physical_folder_name"
    custom_dir.mkdir()
    cfg = _cfg(custom_dir)

    mgr = GlobalConfigManager(config_path=tmp_path / "zk_config.json")
    mgr.add_knowledge_base("work", custom_dir, "Work KB")
    kb_mgr = KnowledgeBaseManager(config_manager=mgr)

    monkeypatch.setattr("jfox.kb_manager.get_kb_manager", lambda: kb_mgr)
    monkeypatch.setattr(global_cfg, "base_dir", custom_dir)
    monkeypatch.setattr("jfox.similarity_cli._current_config", lambda: cfg)
    monkeypatch.setattr(
        "jfox.similarity_cli._current_similarity_config",
        lambda: SimilarityConfig(
            pass_below=35,
            overrides={"work": SimilarityPolicyOverride(pass_below=28)},
        ),
    )
    monkeypatch.setattr("jfox.similarity.load_live_records", lambda c: _records_1024())
    monkeypatch.setattr("jfox.similarity.compute_baseline", lambda c, **kwargs: _baseline_1024())

    # Even with JFOX_KB set to another name, canonical current_kb_name() resolves active base_dir
    # against the KB registry first -> "work" (not JFOX_KB, not folder basename).
    monkeypatch.setenv("JFOX_KB", "unrelated_env_kb")
    assert sim_cli.current_kb_name() == "work"

    monkeypatch.delenv("JFOX_KB", raising=False)
    stats_res = runner.invoke(app, ["similarity", "stats", "--json"])
    assert stats_res.exit_code == 0, stats_res.output
    payload = json.loads(stats_res.output)
    assert payload["kb"] == "work"
    assert payload["policy"] == {"pass_below": 28, "gray_below": 90}
    assert payload["policy_source"] == "kb_config"


def test_stats_unavailable_when_baseline_missing(monkeypatch, tmp_path):
    _patch_common(monkeypatch, tmp_path, with_baseline=False)
    result = runner.invoke(app, ["similarity", "stats", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["baseline"] is None
    assert payload["unavailable_reason"]


@pytest.mark.parametrize(
    ("unit_vector", "expected"),
    [
        # Negative second component keeps n0 top-1 while its cosine is 0.4 (p0 -> new).
        ([0.4, -0.916, 0.0], "new"),
        ([0.8, 0.6, 0.0], "gray"),
        ([1.0, 0.0, 0.0], "covered"),
    ],
)
def test_check_json_verdicts(monkeypatch, tmp_path, unit_vector, expected):
    _patch_common(monkeypatch, tmp_path)
    monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: _StubBackend(unit_vector))
    result = runner.invoke(
        app,
        ["similarity", "check", "--content", "草稿正文", "--title", "草稿标题", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["verdict"] == expected
    assert payload["top1"]["id"] == "n0"


def test_check_requires_exactly_one_content_source(monkeypatch, tmp_path):
    _patch_common(monkeypatch, tmp_path)
    result = runner.invoke(app, ["similarity", "check", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["success"] is False


def test_check_title_missing_warning(monkeypatch, tmp_path):
    _patch_common(monkeypatch, tmp_path)
    monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: _StubBackend([1.0, 0.0, 0.0]))
    result = runner.invoke(app, ["similarity", "check", "--content", "正文", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert "title missing" in payload["warnings"][0]


def test_stats_empty_library_is_unavailable(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr("jfox.similarity_cli._current_config", lambda: cfg)
    result = runner.invoke(app, ["similarity", "stats", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["success"] is True
    assert payload["baseline"] is None
    assert payload["unavailable_reason"]


def test_check_empty_library_is_unavailable(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr("jfox.similarity_cli._current_config", lambda: cfg)
    result = runner.invoke(app, ["similarity", "check", "--content", "正文", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["success"] is True
    assert payload["verdict"] == "unavailable"
    assert payload["unavailable_reason"]


def test_check_content_file_invalid_utf8_is_clean_error(monkeypatch, tmp_path):
    _patch_common(monkeypatch, tmp_path)
    bad = tmp_path / "bad.txt"
    bad.write_bytes(b"\xff\xfe\x00")
    result = runner.invoke(app, ["similarity", "check", "--content-file", str(bad), "--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    assert payload["success"] is False
