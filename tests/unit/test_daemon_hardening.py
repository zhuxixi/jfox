"""Isolated unit tests for #611 items 1, 2, and 4 (daemon hardening).

Naming avoids tests/conftest.py auto-mark substrings so CI Fast runs every test.
"""

from pathlib import Path
from unittest.mock import MagicMock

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

    def test_reopen_closes_old_client_and_bumps_generation(self, tmp_path, monkeypatch):
        store = VectorStore(persist_directory=tmp_path / "chroma")
        old_client = MagicMock()
        store.client = old_client
        store.collection = MagicMock()
        assert store.handle_generation == 0

        new_collection = MagicMock()
        new_client = MagicMock()
        new_client.get_or_create_collection.return_value = new_collection
        monkeypatch.setattr(
            "jfox.vector_store.chromadb.PersistentClient",
            lambda **kwargs: new_client,
        )

        did_reopen = store.reopen(expected_generation=0)

        assert did_reopen is True
        old_client.close.assert_called_once()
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

    def test_reopen_clears_half_init_state_on_failure(self, tmp_path, monkeypatch):
        store = VectorStore(persist_directory=tmp_path / "chroma")
        bad_client = MagicMock()
        bad_client.get_or_create_collection.side_effect = RuntimeError("disk io error")
        monkeypatch.setattr(
            "jfox.vector_store.chromadb.PersistentClient",
            lambda **kwargs: bad_client,
        )

        with pytest.raises(RuntimeError, match="disk io error"):
            store.reopen()

        assert store.client is None
        assert store.collection is None
        assert store.handle_generation == 0

    def test_reopen_discards_readonly_snapshot_before_reinit(self, tmp_path, monkeypatch):
        store = VectorStore(persist_directory=tmp_path / "chroma")
        store._owns_read_only_client = True
        discarded = []
        monkeypatch.setattr(store, "_discard_read_only_snapshot", lambda: discarded.append(True))

        new_client = MagicMock()
        new_client.get_or_create_collection.return_value = MagicMock()
        monkeypatch.setattr(
            "jfox.vector_store.chromadb.PersistentClient",
            lambda **kwargs: new_client,
        )

        assert store.reopen() is True
        assert discarded == [True]
        assert store.client is new_client
        assert store.handle_generation == 1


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
