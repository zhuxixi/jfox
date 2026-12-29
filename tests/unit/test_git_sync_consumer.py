"""#702 A5/A6：Phase 2 消费侧只读挂载筛选、增量同步与 search_holder 刷新测试。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from jfox.bm25_index import BM25Index
from jfox.config import ZKConfig
from jfox.daemon import search_holder
from jfox.git_sync.consumer import run_mount_auto_sync, select_auto_sync_mounts
from jfox.git_sync.state import load_git_sync_state
from jfox.global_config import KnowledgeBaseEntry, MountAutoSyncConfig, MountSyncOverride
from jfox.mount.state import load_mount_state
from jfox.mount.sync import git_clone_readonly

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _write_jfox_note(path: Path, note_id: str, title: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nid: '{note_id}'\ntitle: {title}\ntype: permanent\n"
        f"created: '2026-12-24T10:00:00'\nupdated: '2026-12-24T10:00:00'\ntags: []\n---\n\n"
        f"# {title}\n\n{body}\n",
        encoding="utf-8",
    )


def _setup_managed_mount(tmp_path: Path) -> tuple[Path, Path, Path, KnowledgeBaseEntry]:
    kb_root = tmp_path / "zettelkasten"
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")

    pub = tmp_path / "publisher"
    pub.mkdir()
    _git(pub, "init", "-b", "main")
    _git(pub, "config", "user.name", "Publisher")
    _git(pub, "config", "user.email", "pub@example.com")
    _git(pub, "remote", "add", "origin", str(bare))
    _write_jfox_note(
        pub / "notes" / "permanent" / "20261224000001-alpha.md",
        "20261224000001",
        "Alpha Note",
        "Initial alpha content",
    )
    _git(pub, "add", ".")
    _git(pub, "commit", "-m", "initial")
    _git(pub, "push", "-u", "origin", "main")

    managed_repo = kb_root / ".mounts" / "peer-kb" / "repo"
    git_clone_readonly(str(bare), managed_repo, branch="main")

    entry = KnowledgeBaseEntry(
        name="peer-kb",
        path=str(managed_repo),
        created="2026-12-24T10:00:00",
        readonly=True,
        mount_type="git",
        mount_source=str(bare),
        mount_branch="main",
    )
    return kb_root, bare, pub, entry


def test_select_auto_sync_mounts_rules(tmp_path):
    kb_root = tmp_path / "zk"
    managed_repo = kb_root / ".mounts" / "remote-a" / "repo"
    managed_repo.mkdir(parents=True)
    local_dir = tmp_path / "external_kb"
    local_dir.mkdir()

    entries = [
        KnowledgeBaseEntry(
            name="default", path=str(kb_root / "default"), created="t", readonly=False
        ),
        KnowledgeBaseEntry(
            name="remote-a", path=str(managed_repo), created="t", readonly=True, mount_type="git"
        ),
        KnowledgeBaseEntry(
            name="local-b", path=str(local_dir), created="t", readonly=True, mount_type="git"
        ),
        KnowledgeBaseEntry(
            name="local-c", path=str(local_dir), created="t", readonly=True, mount_type="dir"
        ),
    ]

    # 默认：仅选受管克隆（pull=None），本地外部跳过
    cfg_default = MountAutoSyncConfig(enabled=True)
    selected = select_auto_sync_mounts(entries, cfg_default, kb_root=kb_root)
    assert [(e.name, p) for e, p in selected] == [("remote-a", None)]

    # 开启 include_local_mounts：本地外部以 pull=False 纳入（绝不自动 git pull）
    cfg_with_local = MountAutoSyncConfig(enabled=True, include_local_mounts=True)
    selected2 = select_auto_sync_mounts(entries, cfg_with_local, kb_root=kb_root)
    assert [(e.name, p) for e, p in selected2] == [
        ("local-b", False),
        ("local-c", False),
        ("remote-a", None),
    ]

    # 单库覆盖优先
    cfg_override = MountAutoSyncConfig(
        enabled=True,
        overrides={
            "remote-a": MountSyncOverride(enabled=False),
            "local-b": MountSyncOverride(enabled=True, pull=True),
        },
    )
    selected3 = select_auto_sync_mounts(entries, cfg_override, kb_root=kb_root)
    assert [(e.name, p) for e, p in selected3] == [("local-b", True)]


def test_consumer_incremental_sync_does_not_touch_zk_config(tmp_path):
    kb_root, _bare, pub, entry = _setup_managed_mount(tmp_path)
    state_dir = tmp_path / "git_sync_state"
    fake_cfg = tmp_path / "zk_config.json"
    fake_cfg.write_text('{"marker": "untouched"}', encoding="utf-8")
    before = fake_cfg.read_bytes()

    # 首次同步
    res1 = run_mount_auto_sync(
        entry,
        pull=None,
        kb_root=kb_root,
        state_dir=state_dir,
        embedding_available=False,
    )
    assert res1.ok is True
    assert res1.added == 1
    assert res1.strategy == "initial_scan"

    # 发布端推送一篇新笔记
    _write_jfox_note(
        pub / "notes" / "permanent" / "20261224000002-beta.md",
        "20261224000002",
        "Beta Discovery",
        "UniqueKeywordQuantumSync",
    )
    _git(pub, "add", ".")
    _git(pub, "commit", "-m", "add beta")
    _git(pub, "push", "origin", "main")

    # 第二轮增量同步应走 git_diff 且更新 mount_state.json 与 git_sync state.json
    res2 = run_mount_auto_sync(
        entry,
        pull=None,
        kb_root=kb_root,
        state_dir=state_dir,
        embedding_available=False,
    )
    assert res2.ok is True
    assert res2.pulled is True
    assert res2.strategy == "git_diff"
    assert res2.added == 1

    cfg = ZKConfig.for_entry(entry, kb_root=kb_root)
    mstate = load_mount_state(cfg.zk_dir)
    assert mstate is not None
    assert mstate.last_synced == res2.synced_at
    assert len(mstate.files) == 2

    gs_state = load_git_sync_state(state_dir).mounts["peer-kb"]
    assert gs_state.last_ok is True
    assert gs_state.added == 1
    assert fake_cfg.read_bytes() == before


def test_consumer_holder_reuse_and_invalidation(tmp_path):
    search_holder.reset_for_tests()
    try:
        kb_root, _bare, pub, entry = _setup_managed_mount(tmp_path)
        state_dir = tmp_path / "git_sync_state"
        cfg = ZKConfig.for_entry(entry, kb_root=kb_root)
        cfg.ensure_dirs()

        # 安装主库与挂载库到 search_holder
        primary_engine = MagicMock()
        search_holder.init_daemon_search(kb="default", engine_factory=lambda: primary_engine)

        bm25 = BM25Index(index_dir=cfg.zk_dir)
        fake_vs = MagicMock()
        fake_vs.add_or_update_note.return_value = True
        mount_engine = MagicMock()
        mount_engine.bm25_index = bm25
        mount_engine.vector_store = fake_vs
        search_holder.get_or_init_daemon_search(kb="peer-kb", engine_factory=lambda: mount_engine)

        # 1. embedding 可用时复用常驻句柄，同步后 BM25 立即可检且 vector_store 被更新
        res1 = run_mount_auto_sync(
            entry,
            pull=None,
            kb_root=kb_root,
            state_dir=state_dir,
            cached_engine=mount_engine,
            embedding_available=True,
            on_invalidate=search_holder.invalidate_daemon_search_kb,
        )
        assert res1.ok is True
        assert res1.cache_refreshed is True
        assert fake_vs.add_or_update_note.call_count == 1
        hits = bm25.search("Alpha", top_k=5)
        assert any(h["note_id"] == "20261224000001" for h in hits)

        # 2. embedding 降级态时复用 BM25 但绝不调用 vector_store
        fake_vs.reset_mock()
        _write_jfox_note(
            pub / "notes" / "permanent" / "20261224000003-gamma.md",
            "20261224000003",
            "Gamma Degraded",
            "GammaFallbackToken",
        )
        _git(pub, "add", ".")
        _git(pub, "commit", "-m", "add gamma")
        _git(pub, "push", "origin", "main")

        res2 = run_mount_auto_sync(
            entry,
            pull=None,
            kb_root=kb_root,
            state_dir=state_dir,
            cached_engine=mount_engine,
            embedding_available=False,
            on_invalidate=search_holder.invalidate_daemon_search_kb,
        )
        assert res2.ok is True
        assert fake_vs.add_or_update_note.call_count == 0
        hits2 = bm25.search("GammaFallbackToken", top_k=5)
        assert any(h["note_id"] == "20261224000003" for h in hits2)

        # 3. invalidate_daemon_search_kb 只失效非主库，绝不失效主库
        assert search_holder.invalidate_daemon_search_kb("default") is False
        assert search_holder.get_daemon_search() is primary_engine
        assert search_holder.invalidate_daemon_search_kb("peer-kb") is True
        assert search_holder.get_daemon_search_for_kb("peer-kb") is None
    finally:
        search_holder.reset_for_tests()


def test_consumer_holder_hybrid_engine_sees_new_note_via_note_index_invalidation(
    tmp_path, monkeypatch
):
    """CR Blocking #1 回归：daemon 进程内已热缓存 NoteIndex 后，挂载同步新笔记立即可经 HybridSearchEngine 检索。"""
    from jfox.note_index import get_note_index, invalidate_note_index
    from jfox.search_engine import HybridSearchEngine, SearchMode

    monkeypatch.setenv("JFOX_DAEMON_PROCESS", "1")
    kb_root, _bare, pub, entry = _setup_managed_mount(tmp_path)
    state_dir = tmp_path / "git_sync_state"
    cfg = ZKConfig.for_entry(entry, kb_root=kb_root)
    cfg.ensure_dirs()

    try:
        bm25 = BM25Index(index_dir=cfg.zk_dir)
        fake_vs = MagicMock()
        fake_vs.search.return_value = []
        engine = HybridSearchEngine(vector_store=fake_vs, bm25_index=bm25, cfg=cfg)

        # 首次同步并触发一次真实 HybridSearchEngine.search()，预热进程内 NoteIndex 缓存
        res1 = run_mount_auto_sync(
            entry,
            pull=None,
            kb_root=kb_root,
            state_dir=state_dir,
            cached_engine=engine,
            embedding_available=False,
        )
        assert res1.ok is True
        hits1 = engine.search("Alpha", top_k=5, mode=SearchMode.KEYWORD)
        assert [h["id"] for h in hits1] == ["20261224000001"]
        assert get_note_index(cfg).find_by_id("20261224000001") is not None

        # 远端推送新笔记并执行第二轮挂载自动同步（复用同一个 cached_engine）
        _write_jfox_note(
            pub / "notes" / "permanent" / "20261224000099-delta.md",
            "20261224000099",
            "Delta Live Note",
            "DeltaSearchableKeyword",
        )
        _git(pub, "add", ".")
        _git(pub, "commit", "-m", "add delta")
        _git(pub, "push", "origin", "main")

        res2 = run_mount_auto_sync(
            entry,
            pull=None,
            kb_root=kb_root,
            state_dir=state_dir,
            cached_engine=engine,
            embedding_available=False,
        )
        assert res2.ok is True
        assert res2.added == 1

        # 未重启 daemon、复用同一引擎：NoteIndex 已失效重建，HybridSearchEngine.search 立即命中新笔记！
        hits2 = engine.search("DeltaSearchableKeyword", top_k=5, mode=SearchMode.KEYWORD)
        hit_map = {h["id"]: h for h in hits2}
        assert "20261224000099" in hit_map
        assert hit_map["20261224000099"]["metadata"]["title"] == "Delta Live Note"
    finally:
        invalidate_note_index(cfg.base_dir)


def test_consumer_fetch_failure_recorded_as_unhealthy(tmp_path):
    kb_root, _bare, _pub, entry = _setup_managed_mount(tmp_path)
    state_dir = tmp_path / "git_sync_state"
    # 破坏受管克隆的 origin URL 模拟离线/远端不可达
    _git(Path(entry.path), "remote", "set-url", "origin", str(tmp_path / "missing-remote.git"))

    res = run_mount_auto_sync(
        entry,
        pull=None,
        kb_root=kb_root,
        state_dir=state_dir,
        embedding_available=False,
    )
    assert res.ok is False
    assert res.error is not None
    assert "git fetch failed" in res.error.lower()
    st = load_git_sync_state(state_dir).mounts["peer-kb"]
    assert st.last_ok is False
    assert st.last_error is not None


def test_consumer_degraded_recovery_locked_exception_and_legacy_state(tmp_path, monkeypatch):
    """#755 A2：验证 degraded -> synced 收敛、locked/异常保留 pending 及旧版 state 兼容。"""
    from jfox.git_sync import consumer as gs_consumer
    from jfox.git_sync.state import MountAutoSyncState, acquire_sync_lock

    # 旧版 state.json 缺少新字段时向后兼容回退默认值
    legacy = MountAutoSyncState.from_dict({"last_ok": True, "last_action": "synced", "added": 2})
    assert legacy.semantic_skipped is False
    assert legacy.semantic_pending_count == 0
    bad_types = MountAutoSyncState.from_dict(
        {"semantic_skipped": "yes", "semantic_pending_count": "oops"}
    )
    assert bad_types.semantic_skipped is False
    assert bad_types.semantic_pending_count == 0

    kb_root, _bare, _pub, entry = _setup_managed_mount(tmp_path)
    state_dir = tmp_path / "git_sync_state"
    cfg = ZKConfig.for_entry(entry, kb_root=kb_root)
    cfg.ensure_dirs()

    # 1. 跳过索引且有待补项 -> ok=True, action="degraded", pending=1
    res_deg = run_mount_auto_sync(
        entry,
        pull=None,
        kb_root=kb_root,
        state_dir=state_dir,
        embedding_available=False,
    )
    assert res_deg.ok is True
    assert res_deg.action == "degraded"
    assert res_deg.semantic_skipped is True
    assert res_deg.semantic_pending_count == 1
    assert res_deg.to_dict()["semantic_skipped"] is True
    assert res_deg.to_dict()["semantic_pending_count"] == 1

    st_deg = load_git_sync_state(state_dir).mounts["peer-kb"]
    assert st_deg.last_ok is True
    assert st_deg.last_action == "degraded"
    assert st_deg.semantic_skipped is True
    assert st_deg.semantic_pending_count == 1

    # 2. 锁冲突 skipped_locked 不覆盖已有降级状态
    with acquire_sync_lock(state_dir, "mount", entry.name) as acquired:
        assert acquired is True
        res_locked = run_mount_auto_sync(
            entry,
            pull=None,
            kb_root=kb_root,
            state_dir=state_dir,
            embedding_available=False,
        )
    assert res_locked.ok is True
    assert res_locked.action == "skipped_locked"
    st_after_lock = load_git_sync_state(state_dir).mounts["peer-kb"]
    assert st_after_lock.last_action == "degraded"
    assert st_after_lock.semantic_pending_count == 1

    # 3. execute_mount_sync 抛前置异常 -> 记录 error，但保留既有 semantic_pending_count 不清零
    def _boom(*_a, **_kw):
        raise RuntimeError("transient io failure")

    with monkeypatch.context() as mp:
        mp.setattr(gs_consumer, "execute_mount_sync", _boom)
        res_err = run_mount_auto_sync(
            entry,
            pull=None,
            kb_root=kb_root,
            state_dir=state_dir,
            embedding_available=False,
        )
    assert res_err.ok is False
    assert res_err.action == "error"
    st_after_err = load_git_sync_state(state_dir).mounts["peer-kb"]
    assert st_after_err.last_ok is False
    assert st_after_err.last_action == "error"
    assert st_after_err.semantic_skipped is True
    assert st_after_err.semantic_pending_count == 1

    # 4. 后端恢复可用后再次同步 -> 自动补建待补项，收敛为 synced / pending=0
    bm25 = BM25Index(index_dir=cfg.zk_dir)
    fake_store = MagicMock()
    fake_store.add_or_update_note.return_value = True
    fake_engine = MagicMock()
    fake_engine.bm25_index = bm25
    fake_engine.vector_store = fake_store

    res_ok = run_mount_auto_sync(
        entry,
        pull=None,
        kb_root=kb_root,
        state_dir=state_dir,
        cached_engine=fake_engine,
        embedding_available=True,
    )
    assert res_ok.ok is True
    assert res_ok.action == "synced"
    assert res_ok.semantic_skipped is False
    assert res_ok.semantic_pending_count == 0
    assert fake_store.add_or_update_note.call_count == 1

    st_ok = load_git_sync_state(state_dir).mounts["peer-kb"]
    assert st_ok.last_ok is True
    assert st_ok.last_action == "synced"
    assert st_ok.semantic_skipped is False
    assert st_ok.semantic_pending_count == 0
