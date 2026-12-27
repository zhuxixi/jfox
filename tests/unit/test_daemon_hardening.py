"""Isolated unit tests for #611 items 1, 2, and 4 (daemon hardening).

Naming avoids tests/conftest.py auto-mark substrings so CI Fast runs every test.
"""

import logging
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest
from fastapi import HTTPException

from jfox.config import _reset_singletons, config
from jfox.daemon import search_holder, server
from jfox.search_remote import SearchTransportError, _post_search
from jfox.vector_store import VectorStore, VectorStoreUnavailableError


class TestDaemonResetSingletons:
    """Item 1: _reset_singletons() keeps shared backend inside daemon process."""

    def test_skips_backend_reset_in_daemon_process(self, monkeypatch):
        called = []

        monkeypatch.setenv("JFOX_DAEMON_PROCESS", "1")
        monkeypatch.setattr("jfox.bm25_index.reset_bm25_index", lambda: called.append("bm25"))
        monkeypatch.setattr("jfox.search_engine.reset_search_engine", lambda: called.append("eng"))
        monkeypatch.setattr("jfox.vector_store.reset_vector_store", lambda: called.append("store"))
        monkeypatch.setattr(
            "jfox.embedding_backend.reset_backend", lambda: called.append("backend")
        )
        monkeypatch.setattr("jfox.note_index.reset_note_index", lambda: called.append("note_index"))

        _reset_singletons()

        assert "backend" not in called
        assert set(called) == {"bm25", "eng", "store", "note_index"}

    def test_resets_backend_outside_daemon_process(self, monkeypatch):
        called = []

        monkeypatch.delenv("JFOX_DAEMON_PROCESS", raising=False)
        monkeypatch.setattr("jfox.bm25_index.reset_bm25_index", lambda: called.append("bm25"))
        monkeypatch.setattr("jfox.search_engine.reset_search_engine", lambda: called.append("eng"))
        monkeypatch.setattr("jfox.vector_store.reset_vector_store", lambda: called.append("store"))
        monkeypatch.setattr(
            "jfox.embedding_backend.reset_backend", lambda: called.append("backend")
        )
        monkeypatch.setattr("jfox.note_index.reset_note_index", lambda: called.append("note_index"))

        _reset_singletons()

        assert set(called) == {"bm25", "eng", "store", "backend", "note_index"}


class TestChromaStoreReopen:
    """Item 2 (store layer): VectorStore.reopen() rebuilds client & collection safely."""

    def test_reopen_closes_old_client_before_opening_new_and_bumps_generation(
        self, tmp_path, monkeypatch
    ):
        store = VectorStore(persist_directory=tmp_path / "chroma")
        events = []

        old_client = MagicMock()
        old_client.close.side_effect = lambda: events.append("close_old")
        store.client = old_client
        store.collection = MagicMock()
        assert store.handle_generation == 0

        new_collection = MagicMock()
        new_client = MagicMock()
        new_client.get_or_create_collection.return_value = new_collection

        def _fake_persistent_client(**kwargs):
            events.append("open_new")
            return new_client

        monkeypatch.setattr(
            "jfox.vector_store.chromadb.PersistentClient",
            _fake_persistent_client,
        )

        did_reopen = store.reopen(expected_generation=0)

        assert did_reopen is True
        old_client.close.assert_called_once()
        # SharedSystemClient refcount must hit 0 before creating new PersistentClient (#724)
        assert events == ["close_old", "open_new"]
        assert store.client is new_client
        assert store.collection is new_collection
        assert store.handle_generation == 1

    def test_reopen_skips_duplicate_when_generation_advanced(self, tmp_path, monkeypatch):
        store = VectorStore(persist_directory=tmp_path / "chroma")
        created_clients = []

        def fake_client(**kwargs):
            client = MagicMock()
            client.get_or_create_collection.return_value = MagicMock()
            created_clients.append(client)
            return client

        monkeypatch.setattr("jfox.vector_store.chromadb.PersistentClient", fake_client)

        assert store.reopen(expected_generation=0) is True
        first_client = store.client
        assert store.handle_generation == 1

        # Second concurrent caller holding stale expected_generation=0 must not re-close first_client
        assert store.reopen(expected_generation=0) is False
        assert store.client is first_client
        assert len(created_clients) == 1
        first_client.close.assert_not_called()

    def test_reopen_clears_handles_and_closes_clients_on_failure(self, tmp_path, monkeypatch):
        store = VectorStore(persist_directory=tmp_path / "chroma")
        existing_client = MagicMock()
        existing_collection = MagicMock()
        store.client = existing_client
        store.collection = existing_collection

        bad_client = MagicMock()
        bad_client.get_or_create_collection.side_effect = RuntimeError("disk io error")
        monkeypatch.setattr(
            "jfox.vector_store.chromadb.PersistentClient",
            lambda **kwargs: bad_client,
        )

        with pytest.raises(RuntimeError, match="disk io error"):
            store.reopen()

        # Old client was closed before open so SharedSystemClient could stop;
        # handles must be cleared to None (not pointing at a closed client),
        # generation stays unchanged, and the partially constructed bad_client is closed.
        assert store.client is None
        assert store.collection is None
        assert store.handle_generation == 0
        existing_client.close.assert_called_once()
        bad_client.close.assert_called_once()

    def test_reopen_cleans_readonly_snapshot_after_swap(self, tmp_path, monkeypatch):
        store = VectorStore(persist_directory=tmp_path / "chroma")
        old_ro_client = MagicMock()
        ro_tempdir = tempfile.TemporaryDirectory(prefix="jfox-test-ro-")
        ro_path = Path(ro_tempdir.name)
        store.client = old_ro_client
        store.collection = MagicMock()
        store._owns_read_only_client = True
        store._read_only_tempdir = ro_tempdir
        store._read_only_snapshot = ro_path

        new_client = MagicMock()
        new_collection = MagicMock()
        new_client.get_or_create_collection.return_value = new_collection
        monkeypatch.setattr(
            "jfox.vector_store.chromadb.PersistentClient",
            lambda **kwargs: new_client,
        )

        assert store.reopen() is True
        assert store.client is new_client
        assert store.collection is new_collection
        assert store._owns_read_only_client is False
        assert store._read_only_tempdir is None
        assert store._read_only_snapshot is None
        assert store.handle_generation == 1
        old_ro_client.close.assert_called_once()
        assert not ro_path.exists()

    def test_reopen_blocks_concurrent_readers_until_new_handle_ready(self, tmp_path, monkeypatch):
        """Concurrent reader during close-before-open reopen() waits on lock and reads new handle."""
        store = VectorStore(persist_directory=tmp_path / "chroma")
        old_client = MagicMock()
        old_collection = MagicMock()
        store.client = old_client
        store.collection = old_collection

        entered_rebuild = threading.Event()
        release_rebuild = threading.Event()
        reader_started = threading.Event()
        reader_finished = threading.Event()
        reader_results = []
        reader_errors = []

        new_client = MagicMock()
        new_collection = MagicMock()
        new_collection.query.return_value = {
            "ids": [["n-new"]],
            "documents": [["doc"]],
            "metadatas": [[{"title": "new"}]],
            "distances": [[0.05]],
        }
        new_client.get_or_create_collection.return_value = new_collection

        def slow_persistent_client(**kwargs):
            entered_rebuild.set()
            assert release_rebuild.wait(timeout=5.0)
            return new_client

        class _FakeBackend:
            def encode_single(self, text):
                return np.zeros(4)

        monkeypatch.setattr("jfox.vector_store.chromadb.PersistentClient", slow_persistent_client)
        monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: _FakeBackend())

        reopen_errors = []

        def _do_reopen():
            try:
                store.reopen(expected_generation=0)
            except BaseException as exc:  # noqa: BLE001
                reopen_errors.append(exc)

        def _do_search():
            reader_started.set()
            try:
                reader_results.extend(store.search("hello", top_k=3))
            except BaseException as exc:  # noqa: BLE001
                reader_errors.append(exc)
            finally:
                reader_finished.set()

        t_reopen = threading.Thread(target=_do_reopen)
        t_reopen.start()
        t_reader = None
        try:
            assert entered_rebuild.wait(timeout=5.0)
            # Old client must already be closed before PersistentClient() runs (#724)
            old_client.close.assert_called_once()
            assert store.client is None
            assert store.collection is None

            t_reader = threading.Thread(target=_do_search)
            t_reader.start()
            assert reader_started.wait(timeout=5.0)
            # Reader must block waiting for _reopen_lock rather than failing or returning []
            assert not reader_finished.wait(timeout=0.05)
        finally:
            release_rebuild.set()
            t_reopen.join(timeout=5.0)
            if t_reader is not None:
                t_reader.join(timeout=5.0)

        assert not reopen_errors
        assert not reader_errors
        assert store.client is new_client
        assert store.collection is new_collection
        assert [item["id"] for item in reader_results] == ["n-new"]

    def test_real_chroma_error_finding_id_healed_by_single_reopen(self, tmp_path, monkeypatch):
        """Real ChromaDB cross-process write triggers 'Error finding id'; single reopen() heals it."""
        pytest.importorskip("chromadb")

        chroma_dir = tmp_path / "chroma_real"
        store = VectorStore(persist_directory=chroma_dir)

        class _FakeBackend:
            def encode_single(self, text):
                return np.array([1.0, 0.0, 0.2, 0.3], dtype=np.float32)

        monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: _FakeBackend())

        try:
            store.init()
            old_sys = store.client._system
            for i in range(10):
                store.collection.add(
                    ids=[f"n{i}"],
                    documents=[f"doc {i}"],
                    embeddings=[[float(i + 1), float(i % 5), 0.2, 0.3]],
                    metadatas=[{"type": "permanent", "title": f"t{i}"}],
                )
            # First filtered query loads the HNSW index into memory
            initial = store.search("hello", top_k=5, note_type="permanent")
            assert len(initial) == 5

            # External CLI process appends new permanent notes to the same chroma_dir
            worker = (
                "import chromadb; from chromadb.config import Settings; "
                f"c = chromadb.PersistentClient(path={str(chroma_dir)!r}, "
                "settings=Settings(anonymized_telemetry=False, allow_reset=True)); "
                "col = c.get_or_create_collection('notes', metadata={'hnsw:space': 'cosine'}); "
                "col.add("
                "ids=[f'n{i}' for i in range(10, 25)], "
                "documents=[f'doc {i}' for i in range(10, 25)], "
                "embeddings=[[float(i+1), float(i%5), 0.2, 0.3] for i in range(10, 25)], "
                "metadatas=[{'type': 'permanent', 'title': f't{i}'} for i in range(10, 25)]"
                "); c.close()"
            )
            subprocess.run([sys.executable, "-c", worker], check=True)

            # Stale in-memory HNSW handle raises real 'Error finding id' -> VectorStoreUnavailableError
            gen_before = store.handle_generation
            with pytest.raises(VectorStoreUnavailableError) as exc_info:
                store.search("hello", top_k=5, note_type="permanent")
            assert "error finding id" in str(exc_info.value).lower()
            assert "jfox index repair" in str(exc_info.value)

            # Single reopen() stops old SharedSystemClient System and reloads fresh HNSW from disk
            assert store.reopen(expected_generation=gen_before) is True
            assert store.client._system is not old_sys

            healed = store.search("hello", top_k=5, note_type="permanent")
            assert len(healed) == 5
        finally:
            store.close()

    def test_inflight_call_error_after_handle_swap_raises_unavailable(self, tmp_path, monkeypatch):
        """If reopen() swaps handles mid-flight and old handle errors without 'does not exist',
        search() must raise VectorStoreUnavailableError instead of swallowing to []."""
        store = VectorStore(persist_directory=tmp_path / "chroma")
        new_collection = MagicMock()

        class _SwappedOldCollection:
            def query(self, **kwargs):
                # Simulate concurrent reopen() swapping store.collection before old handle fails
                store.collection = new_collection
                raise RuntimeError("sqlite connection closed by concurrent stop")

        class _FakeBackend:
            def encode_single(self, text):
                return np.zeros(4)

        store.client = MagicMock()
        store.collection = _SwappedOldCollection()
        monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: _FakeBackend())

        with pytest.raises(VectorStoreUnavailableError, match="sqlite connection closed"):
            store.search("hello", top_k=3)


class _HealStubStore:
    def __init__(self, *, fail_reopen: bool = False):
        self.handle_generation = 0
        self.reopen_calls = []
        self._fail_reopen = fail_reopen

    def reopen(self, *, expected_generation=None):
        self.reopen_calls.append(expected_generation)
        if self._fail_reopen:
            raise RuntimeError("reopen failed")
        self.handle_generation += 1
        return True


class _HealStubEngine:
    last_embed_warning = None
    last_dimension_warning = None

    def __init__(self, outcomes, store=None):
        self._outcomes = list(outcomes)
        self.calls = 0
        self.bm25_index = type("B", (), {"check_stale_and_reload": lambda self: None})()
        if store is not None:
            self.vector_store = store

    def search(self, *args, **kwargs):
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def _pin_daemon_engine(monkeypatch):
    def _install(engine):
        search_holder.reset_for_tests()
        search_holder.init_daemon_search(kb="default", engine_factory=lambda: engine)
        monkeypatch.setattr(config, "base_dir", Path("/tmp/default"))
        return engine

    yield _install
    search_holder.reset_for_tests()


class TestDaemonEndpointStaleHeal:
    """Item 2 (endpoint layer): /search heals stale Chroma handle once and retries."""

    def test_endpoint_heals_stale_handle_and_retries_once(self, _pin_daemon_engine):
        store = _HealStubStore()
        engine = _HealStubEngine(
            [
                VectorStoreUnavailableError("Collection abc does not exist."),
                [{"id": "20260101000000", "score": 0.9}],
            ],
            store=store,
        )
        _pin_daemon_engine(engine)

        req = server.SearchRequest(query="hello", kb="default", mode="hybrid")
        body = server.search(req)

        assert body["engine"] == "daemon"
        assert body["results"] == [{"id": "20260101000000", "score": 0.9}]
        assert engine.calls == 2
        assert store.reopen_calls == [0]

    def test_endpoint_returns_500_when_reopen_raises(self, _pin_daemon_engine):
        store = _HealStubStore(fail_reopen=True)
        engine = _HealStubEngine(
            [VectorStoreUnavailableError("Collection abc does not exist.")],
            store=store,
        )
        _pin_daemon_engine(engine)

        req = server.SearchRequest(query="hello", kb="default", mode="hybrid")
        with pytest.raises(HTTPException) as exc_info:
            server.search(req)

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "chroma_handle_stale"
        assert engine.calls == 1
        assert store.reopen_calls == [0]

    def test_endpoint_returns_500_when_retry_still_stale(self, _pin_daemon_engine):
        store = _HealStubStore()
        engine = _HealStubEngine(
            [
                VectorStoreUnavailableError("Collection abc does not exist."),
                VectorStoreUnavailableError("Collection def does not exist."),
            ],
            store=store,
        )
        _pin_daemon_engine(engine)

        req = server.SearchRequest(query="hello", kb="default", mode="hybrid")
        with pytest.raises(HTTPException) as exc_info:
            server.search(req)

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "chroma_handle_stale"
        assert engine.calls == 2
        assert store.reopen_calls == [0]

    def test_endpoint_returns_500_when_store_has_no_reopen(self, _pin_daemon_engine):
        engine = _HealStubEngine(
            [VectorStoreUnavailableError("Collection abc does not exist.")],
            store=None,
        )
        _pin_daemon_engine(engine)

        req = server.SearchRequest(query="hello", kb="default", mode="hybrid")
        with pytest.raises(HTTPException) as exc_info:
            server.search(req)

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "chroma_handle_stale"
        assert engine.calls == 1

    def test_endpoint_returns_422_when_retry_raises_value_error(self, _pin_daemon_engine):
        store = _HealStubStore()
        engine = _HealStubEngine(
            [
                VectorStoreUnavailableError("Collection abc does not exist."),
                ValueError("bad parameter"),
            ],
            store=store,
        )
        _pin_daemon_engine(engine)

        req = server.SearchRequest(query="hello", kb="default", mode="hybrid")
        with pytest.raises(HTTPException) as exc_info:
            server.search(req)

        assert exc_info.value.status_code == 422
        assert engine.calls == 2

    def test_endpoint_heals_error_finding_id_and_retries_once(self, _pin_daemon_engine):
        store = _HealStubStore()
        engine = _HealStubEngine(
            [
                RuntimeError("Error executing plan: Internal error: Error finding id"),
                [{"id": "20260101000000", "score": 0.9, "search_mode": "hybrid"}],
            ],
            store=store,
        )
        _pin_daemon_engine(engine)

        req = server.SearchRequest(query="hello", kb="default", mode="hybrid")
        body = server.search(req)

        assert body["engine"] == "daemon"
        assert body["results"] == [{"id": "20260101000000", "score": 0.9, "search_mode": "hybrid"}]
        assert engine.calls == 2
        assert store.reopen_calls == [0]

    def test_endpoint_aborts_when_retry_still_errors_finding_id(self, _pin_daemon_engine, caplog):
        store = _HealStubStore()
        engine = _HealStubEngine(
            [
                VectorStoreUnavailableError(
                    "向量索引查询失败（Error executing plan: Internal error: Error finding id）。"
                    "请执行 jfox index repair 或 jfox index rebuild 修复。"
                ),
                VectorStoreUnavailableError(
                    "向量索引查询失败（Error executing plan: Internal error: Error finding id）。"
                    "请执行 jfox index repair 或 jfox index rebuild 修复。"
                ),
            ],
            store=store,
        )
        _pin_daemon_engine(engine)

        req = server.SearchRequest(query="hello", kb="default", mode="hybrid")
        with caplog.at_level(logging.WARNING, logger="jfox.daemon.server"):
            with pytest.raises(HTTPException) as exc_info:
                server.search(req)

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "chroma_handle_stale"
        assert engine.calls == 2
        assert store.reopen_calls == [0]
        assert any(
            "jfox index repair" in rec.message and "jfox index rebuild" in rec.message
            for rec in caplog.records
        )


class TestRemoteUtf8DecodeError:
    """Item 4: non-UTF-8 response body must raise SearchTransportError, not UnicodeDecodeError."""

    def test_post_wraps_invalid_utf8_as_transport_error(self, monkeypatch):
        class _BadUtf8Resp:
            def read(self):
                return b"\xff\xfe\xfd"

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: _BadUtf8Resp())

        with pytest.raises(SearchTransportError, match="invalid JSON"):
            _post_search({"query": "hello"}, timeout=1.0, url="http://127.0.0.1:9")
