"""#702 A8：Daemon /git_sync/status、/search/invalidate 与 daemon status --json 透出测试。"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from jfox.daemon import process, search_holder, server
from jfox.git_sync.state import MountAutoSyncState, RepoSyncState, update_git_sync_state
from jfox.global_config import GlobalConfigManager

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_daemon_git_sync_status_and_invalidate_endpoints(tmp_path, monkeypatch):
    search_holder.reset_for_tests()
    try:
        cfg_path = tmp_path / "zk_config.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "default": "default",
                    "knowledge_bases": {
                        "default": {
                            "path": str(tmp_path / "default"),
                            "created": "2026-01-01T00:00:00",
                        },
                        "jfox": {"path": str(tmp_path / "jfox"), "created": "2026-01-01T00:00:00"},
                        "peer-kb": {
                            "path": str(tmp_path / "peer-kb"),
                            "created": "2026-01-01T00:00:00",
                            "readonly": True,
                            "mount_type": "git",
                        },
                    },
                    "git_sync": {
                        "enabled": True,
                        "repos": {"jfox": {"enabled": True, "interval_minutes": 15}},
                        "mount_sync": {"enabled": False},
                    },
                }
            ),
            encoding="utf-8",
        )
        state_dir = tmp_path / "state"
        monkeypatch.setenv("JFOX_GIT_SYNC_DIR", str(state_dir))
        gm = GlobalConfigManager(config_path=cfg_path)
        monkeypatch.setattr("jfox.git_sync.loop.get_global_config_manager", lambda: gm)

        def _seed(st):
            st.repos["jfox"] = RepoSyncState(
                last_sync_at="2026-12-24T23:00:00",
                last_attempt_at="2026-12-24T23:00:00",
                last_ok=True,
                last_commit="abc12345",
                last_action="pushed",
            )
            st.mounts["peer-kb"] = MountAutoSyncState(
                last_sync_at="2026-12-24T23:05:00",
                last_attempt_at="2026-12-24T23:05:00",
                last_ok=True,
                last_commit="def67890",
                last_action="degraded",
                semantic_skipped=True,
                semantic_pending_count=3,
            )

        update_git_sync_state(_seed, state_dir=state_dir)

        primary = MagicMock()
        peer = MagicMock()
        search_holder.init_daemon_search(kb="default", engine_factory=lambda: primary)
        search_holder.get_or_init_daemon_search(kb="peer-kb", engine_factory=lambda: peer)

        client = TestClient(server.app)

        resp = client.get("/git_sync/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["enabled"] is True
        assert body["repos"]["jfox"]["last_ok"] is True
        assert body["repos"]["jfox"]["last_commit"] == "abc12345"
        assert body["mounts"]["peer-kb"]["last_action"] == "degraded"
        assert body["mounts"]["peer-kb"]["semantic_skipped"] is True
        assert body["mounts"]["peer-kb"]["semantic_pending_count"] == 3

        # 失效非主库成功
        inv1 = client.post("/search/invalidate", json={"kb": "peer-kb"})
        assert inv1.status_code == 200
        assert inv1.json() == {"status": "ok", "kb": "peer-kb", "invalidated": True}
        assert search_holder.get_daemon_search_for_kb("peer-kb") is None

        # 主库拒绝被摘除
        inv2 = client.post("/search/invalidate", json={"kb": "default"})
        assert inv2.status_code == 200
        assert inv2.json()["invalidated"] is False
        assert search_holder.get_daemon_search() is primary

        # 空库名返回 422
        inv_bad = client.post("/search/invalidate", json={"kb": "  "})
        assert inv_bad.status_code == 422
    finally:
        search_holder.reset_for_tests()


def test_get_daemon_status_and_cli_surface_git_sync(monkeypatch):
    monkeypatch.setattr(
        process, "_read_pid_file", lambda: {"pid": 42, "host": "127.0.0.1", "port": 18700}
    )
    monkeypatch.setattr(
        process, "_http_health_check", lambda *a, **kw: {"pid": 42, "model": "m", "dimension": 8}
    )

    class _Resp:
        def __init__(self, payload: dict):
            self._payload = payload

        def read(self):
            return json.dumps(self._payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(url, timeout=1.0):
        if str(url).endswith("/search/status"):
            return _Resp({"ready": True, "kb": "default", "bm25_docs": 1, "chroma_count": 1})
        if str(url).endswith("/git_sync/status"):
            return _Resp(
                {
                    "enabled": True,
                    "mount_sync_enabled": False,
                    "task_running": True,
                    "repos": {"jfox": {"last_ok": True, "last_commit": "abcdef12"}},
                    "mounts": {},
                }
            )
        raise OSError("unexpected url")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    status = process.get_daemon_status()
    assert status is not None
    assert status["git_sync"]["enabled"] is True
    assert status["git_sync"]["task_running"] is True
    assert status["git_sync"]["repos"]["jfox"]["last_commit"] == "abcdef12"

    # CLI `jfox daemon status --json` 双层透出 git_sync
    from jfox.cli import app

    monkeypatch.setattr("jfox.daemon.process.get_daemon_status", lambda: status)
    runner = CliRunner()
    res = runner.invoke(app, ["daemon", "status", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["success"] is True
    assert payload["git_sync"]["enabled"] is True
    assert payload["daemon"]["git_sync"]["repos"]["jfox"]["last_ok"] is True
