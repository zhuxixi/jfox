"""Issue #536 单元测试：jfox mount CLI 全流程、跨库检索 readonly 标注与 daemon 多库池挂载 (A6, A7)。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from jfox.daemon import search_holder, server
from jfox.global_config import GlobalConfigManager, KnowledgeBaseEntry

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_cli(args, *, cfg_path: Path, kb_root: Path):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_REPO_ROOT)
    env["ZK_CONFIG_PATH"] = str(cfg_path)
    env["ZK_KB_ROOT"] = str(kb_root)
    env["JFOX_SEARCH_LOCAL"] = "1"
    env.pop("JFOX_KB", None)
    return subprocess.run(
        [sys.executable, "-m", "jfox", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def _write_note_md(path: Path, note_id: str, title: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nid: '{note_id}'\ntitle: {title}\ntype: permanent\ntags: [mount]\n---\n\n# {title}\n\n{body}\n",
        encoding="utf-8",
    )


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout.strip()


def test_mount_cli_full_lifecycle_and_cross_kb_readonly_badge(tmp_path):
    cfg_path = tmp_path / "zk_config.json"
    kb_root = tmp_path / "kbs"
    default_dir = kb_root / "default"
    (default_dir / "notes" / "permanent").mkdir(parents=True)
    (default_dir / ".zk").mkdir(parents=True)

    # 本地默认库写一条笔记
    _write_note_md(
        default_dir / "notes" / "permanent" / "20261222000001-local.md",
        "20261222000001",
        "Local Architecture Note",
        "cross_mount_token local design note",
    )
    from jfox.bm25_index import BM25Index
    from jfox.mount.filters import load_mounted_note

    local_note = load_mounted_note(default_dir / "notes" / "permanent" / "20261222000001-local.md")
    assert local_note is not None
    BM25Index(index_dir=default_dir / ".zk").rebuild_from_notes([local_note])

    # 外部 Git 仓库（含共享目录 + 应排除的 desktop 目录 + 无 frontmatter README）
    peer_repo = tmp_path / "laptop_git_repo"
    peer_repo.mkdir()
    _git(peer_repo, "init")
    _git(peer_repo, "config", "user.email", "t@e.com")
    _git(peer_repo, "config", "user.name", "T")
    _write_note_md(
        peer_repo / "shared" / "20261222000001-peer.md",
        "20261222000001",  # 故意与本地库同 ID 验证跨库防碰撞
        "Laptop Shared Note",
        "cross_mount_token laptop shared insight",
    )
    _write_note_md(
        peer_repo / "hosts" / "desktop" / "20261222000002-desktop-map.md",
        "20261222000002",
        "Desktop Exclusive Map",
        "cross_mount_token desktop excluded map",
    )
    (peer_repo / "README.md").write_text("# Ignore me\n", encoding="utf-8")
    _git(peer_repo, "add", ".")
    _git(peer_repo, "commit", "-m", "init")

    # 1. mount add（带 --exclude，不触碰源仓）
    p_add = _run_cli(
        [
            "mount",
            "add",
            "laptop",
            str(peer_repo),
            "--exclude",
            "hosts/desktop/**",
            "--owner",
            "laptop",
            "--json",
        ],
        cfg_path=cfg_path,
        kb_root=kb_root,
    )
    assert p_add.returncode == 0, p_add.stderr + p_add.stdout
    add_data = json.loads(p_add.stdout)
    assert add_data["success"] is True
    assert add_data["mount"]["readonly"] is True
    assert add_data["mount"]["mount_type"] == "git"
    assert add_data["sync"]["added"] == 1
    assert add_data["sync"]["skipped_non_notes"] == 1
    assert _git(peer_repo, "status", "--porcelain") == ""

    # 2. mount list & info
    p_list = _run_cli(["mount", "list", "--json"], cfg_path=cfg_path, kb_root=kb_root)
    assert p_list.returncode == 0
    assert json.loads(p_list.stdout)["total"] == 1

    p_info = _run_cli(["mount", "info", "laptop", "--json"], cfg_path=cfg_path, kb_root=kb_root)
    assert p_info.returncode == 0
    assert json.loads(p_info.stdout)["mount"]["owner"] == "laptop"

    # 3. 跨库检索 --all-kb --json：同时命中 default 与 laptop，laptop 带 readonly=True 且 desktop 被排除
    p_cross = _run_cli(
        ["search", "cross_mount_token", "--mode", "keyword", "--all-kb", "--json"],
        cfg_path=cfg_path,
        kb_root=kb_root,
    )
    assert p_cross.returncode == 0, p_cross.stderr
    cross_data = json.loads(p_cross.stdout)
    assert cross_data["kbs"] == ["default", "laptop"]
    assert cross_data["total"] == 2
    by_kb = {r["kb"]: r for r in cross_data["results"]}
    assert by_kb["default"].get("readonly") is None
    assert by_kb["laptop"]["readonly"] is True
    assert by_kb["laptop"]["title"] == "Laptop Shared Note"

    # 4. table 模式展示 [laptop:ro]，show --kb laptop 打开源仓文件
    p_tbl = _run_cli(
        ["search", "cross_mount_token", "--mode", "keyword", "--all-kb"],
        cfg_path=cfg_path,
        kb_root=kb_root,
    )
    assert p_tbl.returncode == 0
    assert "[laptop:ro]" in p_tbl.stdout

    p_show = _run_cli(
        ["show", "20261222000001", "--kb", "laptop", "--json"],
        cfg_path=cfg_path,
        kb_root=kb_root,
    )
    assert p_show.returncode == 0, p_show.stderr
    assert json.loads(p_show.stdout)["title"] == "Laptop Shared Note"

    # 5. 只读护栏：add / delete / index rebuild / kb switch 全部明确拒写
    p_wr_add = _run_cli(
        ["add", "illegal", "--title", "Bad", "--kb", "laptop", "--json"],
        cfg_path=cfg_path,
        kb_root=kb_root,
    )
    assert p_wr_add.returncode == 1
    assert json.loads(p_wr_add.stdout)["code"] == "kb_readonly"

    p_wr_idx = _run_cli(
        ["index", "rebuild-bm25", "--kb", "laptop", "--json"],
        cfg_path=cfg_path,
        kb_root=kb_root,
    )
    assert p_wr_idx.returncode == 1
    assert json.loads(p_wr_idx.stdout)["code"] == "kb_readonly"

    # 6. 源 Git 仓新增一条提交后执行 mount sync --no-pull --json 走 git_diff 增量
    _write_note_md(
        peer_repo / "shared" / "20261222000003-new.md",
        "20261222000003",
        "Laptop Second Note",
        "second_delta_token incremental sync",
    )
    _git(peer_repo, "add", ".")
    _git(peer_repo, "commit", "-m", "add second note")

    p_sync = _run_cli(
        ["mount", "sync", "laptop", "--no-pull", "--json"],
        cfg_path=cfg_path,
        kb_root=kb_root,
    )
    assert p_sync.returncode == 0, p_sync.stderr
    sync_data = json.loads(p_sync.stdout)
    assert sync_data["synced"][0]["strategy"] == "git_diff"
    assert sync_data["synced"][0]["added"] == 1

    # 7. mount remove 清理缓存且保留源仓
    p_rm = _run_cli(["mount", "remove", "laptop", "--json"], cfg_path=cfg_path, kb_root=kb_root)
    assert p_rm.returncode == 0
    assert (peer_repo / "shared" / "20261222000003-new.md").is_file()
    assert not (kb_root / ".mounts" / "laptop").exists()


def test_daemon_pool_resolves_mounted_kb_to_isolated_cache_cfg(tmp_path, monkeypatch):
    """A7: daemon 多库池懒加载挂载库时使用 ZKConfig.for_entry，zk_dir 落在 .mounts 缓存而非源仓。"""
    cfg_file = tmp_path / "zk_config.json"
    kb_root = tmp_path / "kbs"
    ext_dir = tmp_path / "ext_mounted"
    ext_dir.mkdir(parents=True)

    mgr = GlobalConfigManager(config_path=cfg_file)
    mgr.add_mounted_kb(
        KnowledgeBaseEntry(
            name="peer_ro",
            path=str(ext_dir),
            created="2026-12-22",
            readonly=True,
            mount_type="dir",
        )
    )

    monkeypatch.setattr("jfox.global_config.DEFAULT_KB_PATH", kb_root)
    monkeypatch.setattr("jfox.global_config.get_global_config_manager", lambda: mgr)

    captured_cfgs = []

    class _StubEngine:
        _cfg = object()
        last_embed_warning = None
        last_dimension_warning = None
        bm25_index = type("B", (), {"check_stale_and_reload": lambda self: None})()

        def search(self, query, **kwargs):
            return [{"id": "ro-1", "score": 0.9, "metadata": {"title": "RO Hit"}}]

    def fake_factory(kb_path, rrf_k=60, *, shared_singletons=False, kb_cfg=None):
        captured_cfgs.append(kb_cfg)
        return _StubEngine()

    search_holder.reset_for_tests()
    try:
        search_holder.init_daemon_search(kb="default", engine_factory=_StubEngine)
        monkeypatch.setattr("jfox.search_engine.create_search_engine_for_kb", fake_factory)
        res = server.search(server.SearchRequest(query="q", kb="peer_ro"))
        assert res["kb"] == "peer_ro"
        assert res["results"][0]["id"] == "ro-1"
        assert len(captured_cfgs) == 1
        assert captured_cfgs[0].readonly is True
        assert captured_cfgs[0].zk_dir == kb_root / ".mounts" / "peer_ro" / ".zk"
    finally:
        search_holder.reset_for_tests()
