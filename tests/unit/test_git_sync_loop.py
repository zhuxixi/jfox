"""#702 A7：Daemon 后台循环、备份静默、并发状态锁与单库故障隔离测试。"""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from jfox.backup.manager import BackupCoordinator
from jfox.git_sync import loop as gs_loop
from jfox.git_sync.publisher import PublishSyncResult
from jfox.git_sync.state import RepoSyncState, load_git_sync_state, update_git_sync_state
from jfox.global_config import GlobalConfigManager, KnowledgeBaseEntry

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _make_gm(tmp_path: Path, payload: dict) -> GlobalConfigManager:
    cfg_path = tmp_path / "zk_config.json"
    cfg_path.write_text(json.dumps(payload), encoding="utf-8")
    return GlobalConfigManager(config_path=cfg_path)


def test_tick_once_skips_during_backup_quiesce(tmp_path, monkeypatch):
    gm = _make_gm(
        tmp_path,
        {
            "default": "kb1",
            "knowledge_bases": {
                "kb1": {"path": str(tmp_path / "kb1"), "created": "2026-01-01T00:00:00"}
            },
            "git_sync": {"enabled": True, "repos": {"kb1": {"enabled": True}}},
        },
    )
    called = []
    monkeypatch.setattr(gs_loop, "run_publish_sync", lambda *a, **kw: called.append(a))

    with BackupCoordinator.quiesce():
        msg = gs_loop._tick_once(gm=gm, state_dir=tmp_path / "state")

    assert "backup 进行中" in msg
    assert called == []


def test_tick_once_isolates_single_repo_failure_and_hot_reloads(tmp_path, monkeypatch):
    kb_a = tmp_path / "kb_a"
    kb_b = tmp_path / "kb_b"
    kb_a.mkdir()
    kb_b.mkdir()
    cfg_path = tmp_path / "zk_config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "default": "kb_a",
                "knowledge_bases": {
                    "kb_a": {"path": str(kb_a), "created": "2026-01-01T00:00:00"},
                    "kb_b": {"path": str(kb_b), "created": "2026-01-01T00:00:00"},
                },
                "git_sync": {
                    "enabled": True,
                    "repos": {
                        "kb_a": {"enabled": True, "interval_minutes": 1},
                        "kb_b": {"enabled": True, "interval_minutes": 1},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    gm = GlobalConfigManager(config_path=cfg_path)
    state_dir = tmp_path / "state"
    seen: list[str] = []

    def fake_publish(kb_name, repo_dir, repo_cfg, **kw):
        seen.append(kb_name)
        if kb_name == "kb_a":
            raise RuntimeError("simulated crash in repo A")
        return PublishSyncResult(
            kb_name=kb_name,
            ok=True,
            action="pushed",
            commit="deadbeef",
            synced_at=datetime(2026, 12, 24, 12, 0, 0).isoformat(),
        )

    monkeypatch.setattr(gs_loop, "run_publish_sync", fake_publish)

    msg = gs_loop._tick_once(
        gm=gm,
        state_dir=state_dir,
        now_fn=lambda: datetime(2026, 12, 24, 12, 0, 0),
    )
    # kb_a 抛异常不影响 kb_b 照常完成
    assert seen == ["kb_a", "kb_b"]
    assert "publish[kb_a]=exception" in msg
    assert "publish[kb_b]=pushed" in msg

    # 热更新：在磁盘上关闭 git_sync.enabled，下轮 tick 自动感知并跳过
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    raw["git_sync"]["enabled"] = False
    cfg_path.write_text(json.dumps(raw), encoding="utf-8")

    seen.clear()
    msg2 = gs_loop._tick_once(gm=gm, state_dir=state_dir)
    assert "已禁用" in msg2
    assert seen == []


def test_tick_once_runs_phase2_mount_with_holder_and_isolates_error(tmp_path, monkeypatch):
    kb_root = tmp_path / "zk"
    m1_repo = kb_root / ".mounts" / "m1" / "repo"
    m2_repo = kb_root / ".mounts" / "m2" / "repo"
    m1_repo.mkdir(parents=True)
    m2_repo.mkdir(parents=True)

    gm = _make_gm(
        tmp_path,
        {
            "default": "default",
            "knowledge_bases": {
                "default": {"path": str(kb_root / "default"), "created": "2026-01-01T00:00:00"},
                "m1": {
                    "path": str(m1_repo),
                    "created": "2026-01-01T00:00:00",
                    "readonly": True,
                    "mount_type": "git",
                },
                "m2": {
                    "path": str(m2_repo),
                    "created": "2026-01-01T00:00:00",
                    "readonly": True,
                    "mount_type": "git",
                },
            },
            "git_sync": {
                "enabled": False,
                "mount_sync": {"enabled": True, "interval_minutes": 15},
            },
        },
    )

    holder = MagicMock()
    holder.get_daemon_search_for_kb.side_effect = lambda name: {"m1": "eng1"}.get(name)
    calls = []

    def fake_mount_sync(entry: KnowledgeBaseEntry, **kw):
        calls.append((entry.name, kw["cached_engine"]))
        if entry.name == "m1":
            raise RuntimeError("boom m1")
        from jfox.git_sync.consumer import MountAutoSyncResult

        return MountAutoSyncResult(name=entry.name, ok=True, action="synced", added=2)

    monkeypatch.setattr(gs_loop, "run_mount_auto_sync", fake_mount_sync)

    msg = gs_loop._tick_once(
        gm=gm,
        state_dir=tmp_path / "state",
        kb_root=kb_root,
        search_holder_mod=holder,
        embedding_available=True,
    )
    assert calls == [("m1", "eng1"), ("m2", None)]
    assert "mount[m1]=exception" in msg
    assert "mount[m2]=synced(+2/~0/-0)" in msg


def test_git_sync_loop_exits_promptly_on_stop_event():
    stop_event = threading.Event()
    stop_event.set()
    asyncio.run(asyncio.wait_for(gs_loop.git_sync_loop(stop_event), timeout=2.0))


def test_state_lock_prevents_lost_updates_under_concurrent_writers(tmp_path):
    state_dir = tmp_path / "state"

    def _worker(idx: int) -> None:
        kb = f"kb_{idx}"

        def _mutate(st):
            st.repos[kb] = RepoSyncState(
                last_ok=True, last_action="pushed", last_commit=f"sha{idx}"
            )

        update_git_sync_state(_mutate, state_dir=state_dir)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_worker, range(16)))

    final = load_git_sync_state(state_dir)
    assert len(final.repos) == 16
    for i in range(16):
        assert final.repos[f"kb_{i}"].last_commit == f"sha{i}"


def test_tick_once_reports_degraded_mount_even_with_zero_file_delta(tmp_path, monkeypatch):
    """持续降级且本轮无文件改动时，摘要仍报告 degraded 与 pending 计数而非静默跳过。"""
    kb_root = tmp_path / "zk"
    m1_repo = kb_root / ".mounts" / "m1" / "repo"
    m1_repo.mkdir(parents=True)

    gm = _make_gm(
        tmp_path,
        {
            "default": "default",
            "knowledge_bases": {
                "default": {"path": str(kb_root / "default"), "created": "2026-01-01T00:00:00"},
                "m1": {
                    "path": str(m1_repo),
                    "created": "2026-01-01T00:00:00",
                    "readonly": True,
                    "mount_type": "git",
                },
            },
            "git_sync": {
                "enabled": False,
                "mount_sync": {"enabled": True, "interval_minutes": 15},
            },
        },
    )
    holder = MagicMock()
    holder.get_daemon_search_for_kb.return_value = None

    def fake_mount_sync(entry: KnowledgeBaseEntry, **_kw):
        from jfox.git_sync.consumer import MountAutoSyncResult

        return MountAutoSyncResult(
            name=entry.name,
            ok=True,
            action="degraded",
            added=0,
            updated=0,
            removed=0,
            semantic_skipped=True,
            semantic_pending_count=4,
        )

    monkeypatch.setattr(gs_loop, "run_mount_auto_sync", fake_mount_sync)

    msg = gs_loop._tick_once(
        gm=gm,
        state_dir=tmp_path / "state",
        kb_root=kb_root,
        search_holder_mod=holder,
        embedding_available=False,
    )
    assert "mount[m1]=degraded(+0/~0/-0, pending=4)" in msg
