"""#702 A9：`jfox git-sync` 全套 CLI 命令与 #502 JSON 契约单元测试。"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jfox.cli import app
from jfox.global_config import GlobalConfigManager, KnowledgeBaseEntry
from jfox.mount.sync import git_clone_readonly

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _git(cwd: Path, *args: str) -> None:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _setup_cli_env(tmp_path: Path, monkeypatch):
    kb_root = tmp_path / "zk"
    kb_root.mkdir()
    state_dir = tmp_path / "git_sync_state"
    cfg_path = tmp_path / "zk_config.json"

    bare = tmp_path / "remote.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")

    git_kb = kb_root / "jfox"
    git_kb.mkdir()
    _git(git_kb, "init", "-b", "main")
    _git(git_kb, "config", "user.name", "Tester")
    _git(git_kb, "config", "user.email", "tester@example.com")
    _git(git_kb, "remote", "add", "origin", str(bare))
    (git_kb / "notes" / "permanent").mkdir(parents=True)
    (git_kb / "notes" / "permanent" / "20261224000001-a.md").write_text(
        "---\nid: '20261224000001'\ntitle: A\ntype: permanent\n"
        "created: '2026-12-24T10:00:00'\nupdated: '2026-12-24T10:00:00'\ntags: []\n---\n\n# A\n",
        encoding="utf-8",
    )
    _git(git_kb, "add", ".")
    _git(git_kb, "commit", "-m", "init")
    _git(git_kb, "push", "-u", "origin", "main")

    plain_kb = kb_root / "plain"
    plain_kb.mkdir()

    managed_mount = kb_root / ".mounts" / "peer" / "repo"
    git_clone_readonly(str(bare), managed_mount, branch="main")

    gm = GlobalConfigManager(config_path=cfg_path)
    gm.add_knowledge_base("jfox", git_kb, "Git KB")
    gm.add_knowledge_base("plain", plain_kb, "Non-git KB")
    gm.add_mounted_kb(
        KnowledgeBaseEntry(
            name="peer",
            path=str(managed_mount),
            created="2026-12-24T10:00:00",
            readonly=True,
            mount_type="git",
            mount_source=str(bare),
            mount_branch="main",
        )
    )

    monkeypatch.setenv("JFOX_GIT_SYNC_DIR", str(state_dir))
    monkeypatch.setattr("jfox.git_sync.cli.get_global_config_manager", lambda: gm)
    monkeypatch.setattr("jfox.git_sync.cli.DEFAULT_KB_PATH", kb_root)
    monkeypatch.setattr("jfox.git_sync.loop.get_global_config_manager", lambda: gm)
    monkeypatch.setattr("jfox.git_sync.loop.DEFAULT_KB_PATH", kb_root)
    monkeypatch.setattr("jfox.git_sync.cli._probe_live_task_running", lambda: None)
    return gm, git_kb, bare, kb_root


def test_cli_enable_rejects_invalid_targets_and_enables_valid_git_kb(tmp_path, monkeypatch):
    _gm, _git_kb, _bare, _kb_root = _setup_cli_env(tmp_path, monkeypatch)
    runner = CliRunner()

    # 1. 不存在的库
    r_missing = runner.invoke(app, ["git-sync", "enable", "ghost", "--json"])
    assert r_missing.exit_code == 1
    assert json.loads(r_missing.output)["success"] is False

    # 2. 只读挂载库拒绝
    r_ro = runner.invoke(app, ["git-sync", "enable", "peer", "--json"])
    assert r_ro.exit_code == 1
    assert json.loads(r_ro.output)["code"] == "kb_readonly"

    # 3. 非 Git 目录拒绝
    r_nogit = runner.invoke(app, ["git-sync", "enable", "plain", "--json"])
    assert r_nogit.exit_code == 1
    assert json.loads(r_nogit.output)["code"] == "not_git_repo"

    # 4. 禁区路径拒绝
    r_forbid = runner.invoke(app, ["git-sync", "enable", "jfox", "--path", ".zk", "--json"])
    assert r_forbid.exit_code == 1
    assert json.loads(r_forbid.output)["success"] is False

    # 5. 合法 Git 知识库开启成功
    r_ok = runner.invoke(
        app,
        ["git-sync", "enable", "jfox", "--interval", "10", "--debounce", "120", "--json"],
    )
    assert r_ok.exit_code == 0, r_ok.output
    data = json.loads(r_ok.output)
    assert data["success"] is True
    assert data["repo"]["interval_minutes"] == 10
    assert data["repo"]["debounce_seconds"] == 120
    assert "restart" in data["restart_hint"]


def test_cli_run_status_disable_and_mount_subcommands(tmp_path, monkeypatch):
    _gm, git_kb, _bare, _kb_root = _setup_cli_env(tmp_path, monkeypatch)
    runner = CliRunner()

    # 启用发布库 + 启用挂载定时同步
    assert runner.invoke(app, ["git-sync", "enable", "jfox", "--debounce", "300"]).exit_code == 0
    r_me = runner.invoke(app, ["git-sync", "mount", "enable", "--interval", "20", "--json"])
    assert r_me.exit_code == 0, r_me.output
    assert json.loads(r_me.output)["mount_sync"]["enabled"] is True

    # 写入新笔记，手动 run 默认立即跳过 debounce 完成提交推送
    (git_kb / "notes" / "permanent" / "20261224000002-b.md").write_text(
        "---\nid: '20261224000002'\ntitle: B\ntype: permanent\n"
        "created: '2026-12-24T11:00:00'\nupdated: '2026-12-24T11:00:00'\ntags: []\n---\n\n# B\n",
        encoding="utf-8",
    )
    r_run = runner.invoke(app, ["git-sync", "run", "--kb", "jfox", "--json"])
    assert r_run.exit_code == 0, r_run.output
    run_data = json.loads(r_run.output)
    assert run_data["success"] is True
    assert run_data["publish"][0]["action"] == "pushed"

    # 手动同步挂载侧（拉取刚推送的新提交）
    monkeypatch.setattr("jfox.embedding_backend.is_embedding_service_available", lambda: False)
    r_mrun = runner.invoke(app, ["git-sync", "run", "--mounts", "--json"])
    assert r_mrun.exit_code == 0, r_mrun.output
    mrun_data = json.loads(r_mrun.output)
    assert mrun_data["success"] is True
    assert mrun_data["mounts"][0]["name"] == "peer"
    assert mrun_data["mounts"][0]["added"] == 2
    assert mrun_data["mounts"][0]["action"] == "degraded"
    assert mrun_data["mounts"][0]["semantic_skipped"] is True
    assert mrun_data["mounts"][0]["semantic_pending_count"] == 2

    # status --json 与 table 正常输出，清晰体现 degraded 与 pending 计数
    r_st = runner.invoke(app, ["git-sync", "status", "--json"])
    assert r_st.exit_code == 0, r_st.output
    st_data = json.loads(r_st.output)
    assert st_data["success"] is True
    assert st_data["repos"]["jfox"]["last_ok"] is True
    assert st_data["mounts"]["peer"]["last_ok"] is True
    assert st_data["mounts"]["peer"]["last_action"] == "degraded"
    assert st_data["mounts"]["peer"]["semantic_skipped"] is True
    assert st_data["mounts"]["peer"]["semantic_pending_count"] == 2

    r_st_tbl = runner.invoke(app, ["git-sync", "status"], env={"COLUMNS": "160"})
    assert r_st_tbl.exit_code == 0
    assert "degraded (pending=2)" in r_st_tbl.output

    # error 且存在 pending 时，表格保留 error 动作名而不误显示为 degraded
    from jfox.git_sync.state import update_git_sync_state

    def _mark_err(st):
        st.mounts["peer"].last_ok = False
        st.mounts["peer"].last_action = "error"
        st.mounts["peer"].last_error = "network down"

    update_git_sync_state(_mark_err)
    r_st_err = runner.invoke(app, ["git-sync", "status"], env={"COLUMNS": "160"})
    assert r_st_err.exit_code == 0
    assert "error (pending=2)" in r_st_err.output
    assert "degraded (pending=2)" not in r_st_err.output

    # 单库禁用 & 挂载单库禁用 & 全局禁用
    assert runner.invoke(app, ["git-sync", "disable", "jfox", "--json"]).exit_code == 0
    r_md_one = runner.invoke(app, ["git-sync", "mount", "disable", "--name", "peer", "--json"])
    assert r_md_one.exit_code == 0
    assert json.loads(r_md_one.output)["mount_sync"]["overrides"]["peer"]["enabled"] is False

    r_md_all = runner.invoke(app, ["git-sync", "mount", "disable", "--json"])
    assert r_md_all.exit_code == 0
    assert json.loads(r_md_all.output)["mount_sync"]["enabled"] is False

    r_dis_all = runner.invoke(app, ["git-sync", "disable", "--all", "--json"])
    assert r_dis_all.exit_code == 0
    assert json.loads(r_dis_all.output)["enabled"] is False
