"""Issue #534 单元测试与快速集成测试：CLI 多库检索与多格式输出 (A7, A9)。"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from typer.testing import CliRunner

from jfox.bm25_index import BM25Index
from jfox.cli import app
from jfox.config import ZKConfig
from jfox.global_config import GlobalConfigManager
from jfox.models import Note, NoteType

runner = CliRunner()
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_note_to_kb(kb_dir: Path, note_obj: Note) -> None:
    cfg = ZKConfig.for_kb(kb_dir)
    target = cfg.notes_dir / note_obj.type.value / note_obj.filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(note_obj.to_markdown(), encoding="utf-8")


def _setup_two_kbs(tmp_path: Path):
    cfg_path = tmp_path / "zk_config.json"
    kb_root = tmp_path / "kbs"
    alpha_dir = kb_root / "alpha"
    beta_dir = kb_root / "beta"
    hidden_dir = kb_root / "test_hidden"
    for d in (alpha_dir, beta_dir, hidden_dir):
        (d / "notes" / "permanent").mkdir(parents=True, exist_ok=True)
        (d / ".zk").mkdir(parents=True, exist_ok=True)

    mgr = GlobalConfigManager(config_path=cfg_path)
    cfg = mgr.get_config()
    cfg.default = "alpha"
    cfg.knowledge_bases.clear()
    mgr._save()
    mgr.add_knowledge_base("alpha", alpha_dir, "Alpha KB")
    mgr.add_knowledge_base("beta", beta_dir, "Beta KB")
    mgr.add_knowledge_base("test_hidden", hidden_dir, "Hidden test KB")
    mgr.set_default("alpha")
    mgr.set_kb_searchable("test_hidden", False)

    # 故意在 alpha 和 beta 使用相同 note_id 验证跨库防碰撞与 paths 定位
    n_alpha = Note(
        id="20261221000001",
        title="JFox Multi KB Architecture",
        content="quantum_alpha shared_keyword architecture note in alpha",
        type=NoteType.PERMANENT,
        created=datetime(2026, 12, 21, 10, 0, 0),
        updated=datetime(2026, 12, 21, 10, 0, 0),
    )
    n_beta = Note(
        id="20261221000001",
        title="Private Evaluation Note",
        content="quantum_beta shared_keyword confidential note in beta",
        type=NoteType.PERMANENT,
        created=datetime(2026, 12, 21, 10, 0, 0),
        updated=datetime(2026, 12, 21, 10, 0, 0),
    )
    n_hidden = Note(
        id="20261221000002",
        title="Hidden Noise",
        content="shared_keyword noise inside test_hidden",
        type=NoteType.PERMANENT,
        created=datetime(2026, 12, 21, 10, 0, 0),
        updated=datetime(2026, 12, 21, 10, 0, 0),
    )
    _write_note_to_kb(alpha_dir, n_alpha)
    _write_note_to_kb(beta_dir, n_beta)
    _write_note_to_kb(hidden_dir, n_hidden)

    for d, note_obj in ((alpha_dir, n_alpha), (beta_dir, n_beta), (hidden_dir, n_hidden)):
        bm25 = BM25Index(index_dir=d / ".zk")
        bm25.rebuild_from_notes([note_obj])

    return cfg_path, kb_root, alpha_dir, beta_dir


def _run_cli_subprocess(args, *, cfg_path: Path, kb_root: Path, extra_env=None):
    import os

    env = dict(os.environ)
    env["PYTHONPATH"] = str(_REPO_ROOT)
    env["ZK_CONFIG_PATH"] = str(cfg_path)
    env["ZK_KB_ROOT"] = str(kb_root)
    env["JFOX_SEARCH_LOCAL"] = "1"
    env.pop("JFOX_KB", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "jfox", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


class TestCliMultiKbIntegration:
    """A7 & A9: 跨库 CLI 选项、所有输出格式、错误退出码与隔离沙盒端到端验证。"""

    def test_integration_multi_kb_json_csv_table_paths_and_all_kb(self, tmp_path):
        cfg_path, kb_root, alpha_dir, beta_dir = _setup_two_kbs(tmp_path)

        # 1. --kb alpha,beta --json：同 ID 两库均召回且各自带正确 kb
        proc = _run_cli_subprocess(
            ["search", "shared_keyword", "--mode", "keyword", "--kb", "alpha,beta", "--json"],
            cfg_path=cfg_path,
            kb_root=kb_root,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["success"] is True
        assert data["kbs"] == ["alpha", "beta"]
        assert data["total"] == 2
        assert {(r["kb"], r["title"]) for r in data["results"]} == {
            ("alpha", "JFox Multi KB Architecture"),
            ("beta", "Private Evaluation Note"),
        }

        # 2. --all-kb：自动跳过 searchable=False 的 test_hidden
        proc_all = _run_cli_subprocess(
            ["search", "shared_keyword", "--mode", "keyword", "--all-kb", "--json"],
            cfg_path=cfg_path,
            kb_root=kb_root,
        )
        assert proc_all.returncode == 0, proc_all.stderr
        data_all = json.loads(proc_all.stdout)
        assert data_all["kbs"] == ["alpha", "beta"]
        assert all(r["kb"] != "test_hidden" for r in data_all["results"])

        # 3. 重复 --kb 与 --format paths：跨库同 ID 解析到各自真实路径
        proc_paths = _run_cli_subprocess(
            [
                "search",
                "shared_keyword",
                "--mode",
                "keyword",
                "--kb",
                "alpha",
                "--kb",
                "beta",
                "--format",
                "paths",
            ],
            cfg_path=cfg_path,
            kb_root=kb_root,
        )
        assert proc_paths.returncode == 0, proc_paths.stderr
        lines = [ln.strip() for ln in proc_paths.stdout.splitlines() if ln.strip()]
        assert len(lines) == 2
        assert any(str(alpha_dir) in ln for ln in lines)
        assert any(str(beta_dir) in ln for ln in lines)

        # 4. --format table 与 --format csv 展示来源 kb
        proc_table = _run_cli_subprocess(
            ["search", "shared_keyword", "--mode", "keyword", "--kb", "alpha,beta"],
            cfg_path=cfg_path,
            kb_root=kb_root,
        )
        assert proc_table.returncode == 0, proc_table.stderr
        assert "[alpha]" in proc_table.stdout
        assert "[beta]" in proc_table.stdout

        proc_csv = _run_cli_subprocess(
            [
                "search",
                "shared_keyword",
                "--mode",
                "keyword",
                "--kb",
                "alpha,beta",
                "--format",
                "csv",
            ],
            cfg_path=cfg_path,
            kb_root=kb_root,
        )
        assert proc_csv.returncode == 0, proc_csv.stderr
        assert proc_csv.stdout.splitlines()[0].startswith("kb,id,title,type,score,search_mode")

    def test_integration_default_scope_all_and_errors(self, tmp_path):
        cfg_path, kb_root, _, _ = _setup_two_kbs(tmp_path)

        # 互斥校验：--kb 与 --all-kb 同时传入返回非零
        proc_mutex = _run_cli_subprocess(
            ["search", "shared_keyword", "--kb", "alpha", "--all-kb", "--json"],
            cfg_path=cfg_path,
            kb_root=kb_root,
        )
        assert proc_mutex.returncode == 1
        assert json.loads(proc_mutex.stdout)["success"] is False

        # 未知库 fail-fast
        proc_unknown = _run_cli_subprocess(
            ["search", "shared_keyword", "--kb", "alpha,ghost", "--json"],
            cfg_path=cfg_path,
            kb_root=kb_root,
        )
        assert proc_unknown.returncode == 1
        assert "ghost" in json.loads(proc_unknown.stdout)["error"]

        # 将 search.default_scope 改为 "all"，不传 --kb 即默认跨库
        mgr = GlobalConfigManager(config_path=cfg_path)
        assert mgr.update_search_config(default_scope="all") is True

        proc_default_all = _run_cli_subprocess(
            ["search", "shared_keyword", "--mode", "keyword", "--json"],
            cfg_path=cfg_path,
            kb_root=kb_root,
        )
        assert proc_default_all.returncode == 0, proc_default_all.stderr
        data = json.loads(proc_default_all.stdout)
        assert data["kbs"] == ["alpha", "beta"]
        assert data["total"] == 2

    def test_cli_runner_rejects_mutually_exclusive_flags(self):
        result = runner.invoke(app, ["search", "q", "--kb", "default", "--all-kb", "--json"])
        assert result.exit_code == 1
        assert "cannot be used together" in result.stdout
