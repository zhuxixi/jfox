"""#755 A1/A3：daemon 双模块实例根治、规范入口委托与挂载跳过文案区分单元测试。

注意：文件名、类名与用例名严格规避 conftest.py 自动打标词，确保全部用例纳入 Fast CI。
"""

from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from jfox import embedding_backend as eb_mod
from jfox.bm25_index import BM25Index
from jfox.git_sync import loop as gs_loop
from jfox.git_sync.consumer import MountAutoSyncResult
from jfox.global_config import GlobalConfigManager, KnowledgeBaseEntry
from jfox.mount import sync as mount_sync

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _write_note(path: Path, note_id: str, title: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nid: '{note_id}'\ntitle: {title}\ntype: permanent\n"
        f"created: '2026-12-29T10:00:00'\nupdated: '2026-12-29T10:00:00'\ntags: []\n---\n\n"
        f"# {title}\n\n{body}\n",
        encoding="utf-8",
    )


def test_has_loaded_backend_states(monkeypatch):
    """覆盖未初始化、已构造未 load(model=None) 与已加载三种状态。"""
    monkeypatch.setattr(eb_mod, "_backend", None)
    assert eb_mod.has_loaded_backend() is False

    unloaded = types.SimpleNamespace(model=None)
    monkeypatch.setattr(eb_mod, "_backend", unloaded)
    assert eb_mod.has_loaded_backend() is False

    loaded = types.SimpleNamespace(model=object())
    monkeypatch.setattr(eb_mod, "_backend", loaded)
    assert eb_mod.has_loaded_backend() is True


def test_resolve_daemon_embed_ready_survives_dual_module_split(tmp_path, monkeypatch):
    """显式模拟 __main__._backend 非空但 jfox.daemon.server._backend 为 None 的双模块分裂场景。"""
    from jfox.daemon import server as canonical_server

    fake_backend = types.SimpleNamespace(model=object())
    fake_main = types.ModuleType("__main__")
    fake_main._backend = fake_backend

    monkeypatch.setitem(sys.modules, "__main__", fake_main)
    monkeypatch.setattr(canonical_server, "_backend", None)
    monkeypatch.setattr(eb_mod, "_backend", fake_backend)

    assert sys.modules["__main__"]._backend is fake_backend
    assert canonical_server._backend is None
    assert gs_loop.resolve_daemon_embedding_available() is True

    # 验证 _tick_once 在未显式传入开关时也会判定为 True 并透传给 run_mount_auto_sync
    kb_root = tmp_path / "zk"
    m1_repo = kb_root / ".mounts" / "peer1" / "repo"
    m1_repo.mkdir(parents=True)
    cfg_path = tmp_path / "zk_config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "default": "default",
                "knowledge_bases": {
                    "default": {
                        "path": str(kb_root / "default"),
                        "created": "2026-01-01T00:00:00",
                    },
                    "peer1": {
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
            }
        ),
        encoding="utf-8",
    )
    gm = GlobalConfigManager(config_path=cfg_path)
    holder = MagicMock()
    holder.get_daemon_search_for_kb.return_value = None

    observed_flags: list[object] = []

    def fake_mount_sync(entry: KnowledgeBaseEntry, **kw):
        observed_flags.append(kw.get("embedding_available"))
        return MountAutoSyncResult(name=entry.name, ok=True, action="synced", added=1)

    monkeypatch.setattr(gs_loop, "run_mount_auto_sync", fake_mount_sync)

    gs_loop._tick_once(
        gm=gm,
        state_dir=tmp_path / "state",
        kb_root=kb_root,
        search_holder_mod=holder,
    )
    assert observed_flags == [True]


def test_resolve_daemon_embed_ready_fallback_degraded_and_fail_closed():
    """覆盖规范 server._backend 回退、降级态 False 与异常隔离 fail-closed。"""
    srv_ready = types.SimpleNamespace(_backend=object())
    srv_empty = types.SimpleNamespace(_backend=None)

    # 主探测 False -> 回退到 server._backend
    assert (
        gs_loop.resolve_daemon_embedding_available(
            has_loaded_fn=lambda: False,
            server_mod=srv_ready,
        )
        is True
    )
    # 降级启动（已 reset_backend 且 server._backend is None）-> False
    assert (
        gs_loop.resolve_daemon_embedding_available(
            has_loaded_fn=lambda: False,
            server_mod=srv_empty,
        )
        is False
    )

    def _boom() -> bool:
        raise RuntimeError("probe boom")

    # 主探测抛异常不阻断回退探测
    assert (
        gs_loop.resolve_daemon_embedding_available(
            has_loaded_fn=_boom,
            server_mod=srv_ready,
        )
        is True
    )

    class _BadServer:
        @property
        def _backend(self):
            raise RuntimeError("server boom")

    # 双路均异常 -> fail-closed 返回 False
    assert (
        gs_loop.resolve_daemon_embedding_available(
            has_loaded_fn=_boom,
            server_mod=_BadServer(),
        )
        is False
    )


def _run_module_entry_probe(module_name: str) -> dict:
    """在冷启动独立子进程中执行 runpy.run_module 并检查 uvicorn 绑定的模块身份。"""
    probe_code = f"""
import json
import runpy
import sys
import types

calls = []

class FakeConfig:
    def __init__(self, app, host="127.0.0.1", port=18700, log_level="warning"):
        self.app = app
        self.host = host
        self.port = port
        self.log_level = log_level

class FakeServer:
    def __init__(self, config):
        self.config = config
        self.should_exit = False

    def run(self):
        srv_mod = sys.modules.get("jfox.daemon.server")
        main_mod = sys.modules.get("__main__")
        calls.append({{
            "canonical_present": srv_mod is not None,
            "app_is_canonical": (srv_mod is not None and self.config.app is srv_mod.app),
            "server_ref_on_canonical": (srv_mod is not None and srv_mod._server is self),
            "canonical_logger_name": (srv_mod.logger.name if srv_mod is not None else None),
            "main_same_as_canonical": (main_mod is srv_mod),
        }})

fake_uvicorn = types.ModuleType("uvicorn")
fake_uvicorn.Config = FakeConfig
fake_uvicorn.Server = FakeServer
sys.modules["uvicorn"] = fake_uvicorn
sys.argv = ["{module_name}", "--host", "127.0.0.1", "--port", "19999"]

runpy.run_module("{module_name}", run_name="__main__")
print(json.dumps({{"call_count": len(calls), "first": calls[0] if calls else None}}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


def test_python_m_daemon_server_delegates_to_canonical_module():
    """冷启动 `python -m jfox.daemon.server` 必须委托规范模块，杜绝双实例。"""
    result = _run_module_entry_probe("jfox.daemon.server")
    assert result["call_count"] == 1
    first = result["first"]
    assert first["canonical_present"] is True
    assert first["app_is_canonical"] is True
    assert first["server_ref_on_canonical"] is True
    assert first["canonical_logger_name"] == "jfox.daemon.server"


def test_python_m_daemon_pkg_entry_uses_canonical_module():
    """冷启动 `python -m jfox.daemon` 仍单次调用规范模块入口，无重复执行。"""
    result = _run_module_entry_probe("jfox.daemon")
    assert result["call_count"] == 1
    first = result["first"]
    assert first["canonical_present"] is True
    assert first["app_is_canonical"] is True
    assert first["server_ref_on_canonical"] is True
    assert first["canonical_logger_name"] == "jfox.daemon.server"


def test_mount_skip_reason_and_hint_wording(tmp_path, monkeypatch):
    """区分缺包（精简安装）与本地已装包但当前上下文跳过两类提示文案，并验证早退 pending 计数。"""
    assert (
        mount_sync.classify_mount_semantic_skip_reason(
            local_embed_installed=False, dependency_missing=False
        )
        == "dependency_missing"
    )
    assert (
        mount_sync.classify_mount_semantic_skip_reason(
            local_embed_installed=True, dependency_missing=False
        )
        == "runtime_unavailable"
    )
    assert (
        mount_sync.classify_mount_semantic_skip_reason(
            local_embed_installed=True, dependency_missing=True
        )
        == "dependency_missing"
    )
    assert (
        mount_sync.classify_mount_semantic_skip_reason(
            local_embed_installed=False, dependency_missing=True
        )
        == "dependency_missing"
    )

    src = tmp_path / "src_dir"
    kb_root = tmp_path / "zk_root"
    _write_note(src / "notes" / "a.md", "9001", "Alpha", "alpha content")
    entry = KnowledgeBaseEntry(
        name="hint_peer",
        path=str(src),
        created="2026-12-29",
        readonly=True,
        mount_type="dir",
    )
    zk_dir = kb_root / ".mounts" / "hint_peer" / ".zk"
    bm25 = BM25Index(index_dir=zk_dir)

    # 1. 本地未安装 [embed] -> 输出精简安装指引
    monkeypatch.setattr(eb_mod, "is_local_embed_available", lambda: False)
    rep_missing = mount_sync.execute_mount_sync(
        entry,
        kb_root=kb_root,
        bm25_index=bm25,
        embed_available_fn=lambda: False,
    )
    assert rep_missing.semantic_skipped is True
    assert rep_missing.semantic_pending_count == 1
    assert any("精简安装" in w for w in rep_missing.warnings)
    assert any("jfox mount sync hint_peer" in w for w in rep_missing.warnings)
    assert not any("jfox index repair" in w for w in rep_missing.warnings)

    # 2. 本地已安装 [embed]，但当前上下文跳过 -> 不得误导重装包
    monkeypatch.setattr(eb_mod, "is_local_embed_available", lambda: True)
    rep_ctx = mount_sync.execute_mount_sync(
        entry,
        kb_root=kb_root,
        bm25_index=bm25,
        embed_available_fn=lambda: False,
    )
    assert rep_ctx.semantic_skipped is True
    assert rep_ctx.semantic_pending_count == 1
    assert not any("精简安装" in w for w in rep_ctx.warnings)
    assert not any("uv tool install" in w for w in rep_ctx.warnings)
    assert any("jfox daemon status" in w for w in rep_ctx.warnings)
    assert any("jfox mount sync hint_peer" in w for w in rep_ctx.warnings)

    # 3. 运行中抛出 EmbedDependencyMissingError -> 仍输出精简安装指引
    class _MissingStore:
        def add_or_update_note(self, _note):
            raise eb_mod.EmbedDependencyMissingError("missing dep")

    rep_err = mount_sync.execute_mount_sync(
        entry,
        kb_root=kb_root,
        vector_store=_MissingStore(),
        bm25_index=bm25,
    )
    assert rep_err.semantic_skipped is True
    assert rep_err.semantic_pending_count == 1
    assert any("精简安装" in w for w in rep_err.warnings)

    # 4. force_full 下检查点落盘失败早退 -> semantic_pending_count 反映磁盘原有待补计数
    class _ResettableStore:
        def __init__(self):
            self.reset_called = False

        def reset_collection(self):
            self.reset_called = True

    reset_store = _ResettableStore()
    monkeypatch.setattr(mount_sync, "save_mount_state", lambda *_a, **_kw: False)
    rep_abort = mount_sync.execute_mount_sync(
        entry,
        force_full=True,
        kb_root=kb_root,
        vector_store=reset_store,
        bm25_index=bm25,
    )
    assert reset_store.reset_called is False
    assert rep_abort.semantic_pending_count == 1
    assert any("aborted full" in e for e in rep_abort.errors)
