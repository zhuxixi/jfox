"""ChromaDB 句柄生命周期释放与测试回收钩子单测（#683）。

文件名与测试函数名刻意避开 conftest.py 的自动慢标记关键字
（vector / embedding / semantic / search / suggest / query / bulk / batch / large / many），
确保本文件在 CI Fast job（`not embedding and not slow`）中始终执行。
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from jfox.vector_store import VectorStore, get_vector_store, reset_vector_store


class _FakeClient:
    def __init__(self, *, fail_on_close: bool = False):
        self.closed = 0
        self.fail_on_close = fail_on_close

    def close(self) -> None:
        self.closed += 1
        if self.fail_on_close:
            raise RuntimeError("boom on close")


class _FakeTempDir:
    def __init__(self, *, fail_on_cleanup: bool = False):
        self.cleaned = 0
        self.fail_on_cleanup = fail_on_cleanup

    def cleanup(self) -> None:
        self.cleaned += 1
        if self.fail_on_cleanup:
            raise OSError("busy tempdir")


class _FakeSystem:
    def __init__(self, *, fail_on_stop: bool = False):
        self.stopped = 0
        self.fail_on_stop = fail_on_stop

    def stop(self) -> None:
        self.stopped += 1
        if self.fail_on_stop:
            raise RuntimeError("stop failed")


class TestStoreCloseContract:
    """A1: VectorStore.close()、上下文管理器与 reset_vector_store() 契约。"""

    def test_close_is_idempotent_and_clears_state(self, tmp_path: Path):
        store = VectorStore(persist_directory=tmp_path / "chroma")
        fake_client = _FakeClient()
        fake_tempdir = _FakeTempDir()
        store.client = fake_client
        store.collection = object()
        store._read_only_tempdir = fake_tempdir  # type: ignore[assignment]
        store._owns_read_only_client = True

        store.close()
        assert fake_client.closed == 1
        assert fake_tempdir.cleaned == 1
        assert store.client is None
        assert store.collection is None
        assert store._read_only_tempdir is None
        assert store._owns_read_only_client is False

        # 二次调用幂等，不重复关闭
        store.close()
        assert fake_client.closed == 1
        assert fake_tempdir.cleaned == 1

    def test_close_swallows_client_and_tempdir_errors(self, tmp_path: Path):
        store = VectorStore(persist_directory=tmp_path / "chroma")
        fake_client = _FakeClient(fail_on_close=True)
        fake_tempdir = _FakeTempDir(fail_on_cleanup=True)
        store.client = fake_client
        store._read_only_tempdir = fake_tempdir  # type: ignore[assignment]

        # 即使 client.close 和 tempdir.cleanup 均抛错，close() 仍须静默完成清理
        store.close()
        assert fake_client.closed == 1
        assert fake_tempdir.cleaned == 1
        assert store.client is None
        assert store._read_only_tempdir is None

    def test_context_manager_closes_on_exit_and_exception(self, tmp_path: Path):
        fake_client = _FakeClient()
        with VectorStore(persist_directory=tmp_path / "c1") as store:
            store.client = fake_client
        assert fake_client.closed == 1

        fake_client_err = _FakeClient()
        with pytest.raises(ValueError, match="inner error"):
            with VectorStore(persist_directory=tmp_path / "c2") as store:
                store.client = fake_client_err
                raise ValueError("inner error")
        assert fake_client_err.closed == 1

    def test_reset_singleton_closes_previous_instance(self, tmp_path: Path, monkeypatch):
        from jfox import vector_store as vs_mod

        fake_client = _FakeClient()
        store = VectorStore(persist_directory=tmp_path / "c3")
        store.client = fake_client
        monkeypatch.setattr(vs_mod, "_vector_store", store)

        assert get_vector_store() is store
        reset_vector_store()
        assert fake_client.closed == 1
        assert vs_mod._vector_store is None

    def test_reset_singleton_does_not_close_daemon_pinned_store(self, tmp_path: Path, monkeypatch):
        """daemon 常驻池持有主库 VectorStore 时，use_kb -> reset_vector_store 绝不关闭其句柄。"""
        from jfox import vector_store as vs_mod
        from jfox.daemon import search_holder

        fake_client = _FakeClient()
        store = VectorStore(persist_directory=tmp_path / "daemon_pinned")
        store.client = fake_client
        store.collection = object()

        fake_engine = SimpleNamespace(vector_store=store)
        monkeypatch.setattr(vs_mod, "_vector_store", store)
        search_holder.reset_for_tests()
        try:
            search_holder.init_daemon_search(kb="default", engine_factory=lambda: fake_engine)
            assert search_holder.is_vector_store_pinned(store) is True

            # 模拟 auto-summary 触发 use_kb() -> reset_vector_store()
            reset_vector_store()
            assert vs_mod._vector_store is None
            assert fake_client.closed == 0
            assert store.client is fake_client
            assert store.collection is not None
        finally:
            search_holder.reset_for_tests()
            assert search_holder.is_vector_store_pinned(store) is False
            store.close()
            assert fake_client.closed == 1

    def test_real_chroma_close_releases_shared_system_cache(self, tmp_path: Path):
        chromadb = pytest.importorskip("chromadb")
        from chromadb.api.shared_system_client import SharedSystemClient

        _ = chromadb
        chroma_dir = tmp_path / "real_chroma"
        key = str(chroma_dir)
        before = set(SharedSystemClient._identifier_to_system.keys())

        with VectorStore(persist_directory=chroma_dir) as store:
            store.init()
            assert key in SharedSystemClient._identifier_to_system

        assert key not in SharedSystemClient._identifier_to_system
        assert set(SharedSystemClient._identifier_to_system.keys()) == before

    def test_dual_handles_same_path_refcount_safe(self, tmp_path: Path):
        """同路径双客户端打开时，关闭临时客户端仅递减 refcount，不破坏仍在使用的常驻客户端。"""
        chromadb = pytest.importorskip("chromadb")
        from chromadb.api.shared_system_client import SharedSystemClient
        from chromadb.config import Settings

        chroma_dir = tmp_path / "shared_chroma"
        key = str(chroma_dir)

        primary = VectorStore(persist_directory=chroma_dir)
        primary.init()
        rc_primary = SharedSystemClient._identifier_to_refcount.get(key, 0)
        assert rc_primary > 0

        probe = chromadb.PersistentClient(
            path=key,
            settings=Settings(anonymized_telemetry=False, allow_reset=True),
        )
        rc_both = SharedSystemClient._identifier_to_refcount.get(key, 0)
        assert rc_both > rc_primary

        probe.close()
        assert SharedSystemClient._identifier_to_refcount.get(key, 0) == rc_primary
        assert key in SharedSystemClient._identifier_to_system
        # 主客户端仍可正常读取集合
        assert primary.collection.count() == 0

        primary.close()
        assert key not in SharedSystemClient._identifier_to_system


class TestCallSiteOwnershipAndClose:
    """A2: 临时调用点在正常/异常路径均关闭客户端，且绝不关闭外部注入实例。"""

    def test_migration_check_closes_client_on_success_and_error(self, tmp_path: Path, monkeypatch):
        from jfox import embedding_migration

        kb1 = tmp_path / "kb1"
        kb2 = tmp_path / "kb2"
        (kb1 / ".zk" / "chroma_db").mkdir(parents=True)
        (kb2 / ".zk" / "chroma_db").mkdir(parents=True)

        fake_mgr = MagicMock()
        fake_mgr.list_knowledge_bases.return_value = [
            SimpleNamespace(name="kb1", path=str(kb1)),
            SimpleNamespace(name="kb2", path=str(kb2)),
        ]
        monkeypatch.setattr(embedding_migration, "_is_daemon_running", lambda: True)
        monkeypatch.setattr(
            embedding_migration, "_get_daemon_url", lambda: "http://127.0.0.1:18700"
        )
        monkeypatch.setattr(
            embedding_migration,
            "_DaemonClient",
            lambda _url: SimpleNamespace(
                available=True, dimension=1024, _dimension_from_health=True
            ),
        )
        monkeypatch.setattr(embedding_migration, "_GlobalConfigManager", lambda: fake_mgr)

        created_clients: list[MagicMock] = []

        def fake_persistent_client(path: str, settings=None):
            client = MagicMock()
            if "kb1" in path:
                col = MagicMock()
                col.count.return_value = 1
                col.peek.return_value = {"embeddings": [[0.1] * 384]}
                client.get_collection.return_value = col
            else:
                client.get_collection.side_effect = RuntimeError("corrupted db")
            created_clients.append(client)
            return client

        monkeypatch.setattr("chromadb.PersistentClient", fake_persistent_client)

        report = embedding_migration.check_dimension_mismatch()
        assert report is not None
        assert report.affected_kbs == ["kb1"]
        assert len(created_clients) == 2
        assert all(c.close.call_count == 1 for c in created_clients)

    def test_cli_warn_dimension_change_closes_client(self, tmp_path: Path, monkeypatch):
        from jfox import cli as cli_mod

        chroma_dir = tmp_path / "chroma_db"
        chroma_dir.mkdir()
        fake_cfg = SimpleNamespace(chroma_dir=chroma_dir)
        monkeypatch.setattr(cli_mod, "config", fake_cfg)

        created: list[MagicMock] = []

        def fake_persistent_client(path: str, settings=None):
            client = MagicMock()
            col = MagicMock()
            col.count.return_value = 0
            client.get_collection.return_value = col
            created.append(client)
            return client

        monkeypatch.setattr("chromadb.PersistentClient", fake_persistent_client)

        cli_mod._warn_dimension_change("BAAI/bge-m3")
        assert len(created) == 1
        assert created[0].close.call_count == 1

    def test_sync_mount_closes_owned_store_only(self, tmp_path: Path, monkeypatch):
        from jfox.global_config import KnowledgeBaseEntry
        from jfox.mount.sync import execute_mount_sync

        source = tmp_path / "src"
        source.mkdir()
        (source / "note.md").write_text(
            "---\nid: '20261225000001'\ntitle: T\ntype: permanent\n---\n\nbody\n",
            encoding="utf-8",
        )
        kb_root = tmp_path / "kb_root"
        kb_root.mkdir()

        # 场景 1：外部注入假 store → execute_mount_sync 绝不调用其 close()
        entry1 = KnowledgeBaseEntry(
            name="ro1",
            path=str(source),
            created="2026-12-25T00:00:00",
            readonly=True,
        )
        injected_store = MagicMock()
        injected_store.add_or_update_note.return_value = True
        execute_mount_sync(
            entry1,
            pull=False,
            kb_root=kb_root,
            vector_store=injected_store,
            embed_available_fn=lambda: True,
        )
        assert injected_store.close.call_count == 0

        # 场景 2：未注入 store（自建）→ execute_mount_sync 必须在退出前 close()
        entry2 = KnowledgeBaseEntry(
            name="ro2",
            path=str(source),
            created="2026-12-25T00:00:00",
            readonly=True,
        )
        owned_instances: list[MagicMock] = []

        def fake_store_ctor(persist_directory=None):
            inst = MagicMock()
            inst.add_or_update_note.return_value = True
            owned_instances.append(inst)
            return inst

        monkeypatch.setattr("jfox.vector_store.VectorStore", fake_store_ctor)
        execute_mount_sync(entry2, pull=False, kb_root=kb_root, embed_available_fn=lambda: True)
        assert len(owned_instances) == 1
        assert owned_instances[0].close.call_count == 1

    def test_startup_patrol_closes_owned_store_only(self, tmp_path: Path, monkeypatch):
        from jfox.config import ZKConfig
        from jfox.daemon import search_holder, server

        kb_dir = tmp_path / "kb_patrol"
        (kb_dir / "notes").mkdir(parents=True)
        cfg = ZKConfig(base_dir=kb_dir)

        # 无常驻引擎 → 巡检自建 VectorStore，完成后必须关闭
        monkeypatch.setattr(search_holder, "get_daemon_search", lambda: None)
        monkeypatch.setattr(search_holder, "get_daemon_search_kb", lambda: None)
        monkeypatch.setattr("jfox.backup.manager.BackupCoordinator.is_running", lambda: False)

        owned: list[MagicMock] = []

        def fake_store_ctor(persist_directory=None):
            inst = MagicMock()
            owned.append(inst)
            return inst

        monkeypatch.setattr("jfox.vector_store.VectorStore", fake_store_ctor)
        monkeypatch.setattr(
            "jfox.indexer.Indexer.verify_index",
            lambda self: {"error": "simulated verify error"},
        )

        result = server._run_startup_index_repair(kb_config=cfg)
        assert result is None
        assert len(owned) == 1
        assert owned[0].close.call_count == 1


class TestConftestIncrementalCleanup:
    """A3: conftest 增量回收 helper 纯逻辑单测。"""

    def test_releases_only_added_keys_and_preserves_before_keys(self):
        import conftest as root_conftest

        existing_sys = _FakeSystem()
        leaked_sys_1 = _FakeSystem(fail_on_stop=True)
        leaked_sys_2 = _FakeSystem()

        systems = {
            "/keep/session": existing_sys,
            "/tmp/leaked1": leaked_sys_1,
            "/tmp/leaked2": leaked_sys_2,
        }
        refcounts = {"/keep/session": 1, "/tmp/leaked1": 2, "/tmp/leaked2": 1}
        lock = threading.Lock()

        stopped = root_conftest._release_leaked_chroma_systems(
            systems, refcounts, lock, before_keys={"/keep/session"}
        )

        assert stopped == 2
        assert list(systems.keys()) == ["/keep/session"]
        assert list(refcounts.keys()) == ["/keep/session"]
        assert existing_sys.stopped == 0
        # 即使 leaked_sys_1.stop() 抛错，leaked_sys_2 仍被正常停止
        assert leaked_sys_1.stopped == 1
        assert leaked_sys_2.stopped == 1

    def test_noop_when_no_added_keys(self):
        import conftest as root_conftest

        existing_sys = _FakeSystem()
        systems = {"/keep": existing_sys}
        refcounts = {"/keep": 1}

        stopped = root_conftest._release_leaked_chroma_systems(
            systems, refcounts, None, before_keys={"/keep"}
        )
        assert stopped == 0
        assert existing_sys.stopped == 0
