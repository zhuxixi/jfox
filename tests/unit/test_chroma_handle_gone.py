"""C4 contract: a stale collection handle must surface, not become an empty result (#609)."""

import pytest

from jfox.daemon.server import _is_chroma_handle_error
from jfox.vector_store import (
    VectorStoreUnavailableError,
    _format_unavailable_message,
    _is_collection_gone,
    _is_hnsw_id_error,
    _is_stale_handle_error,
)


class _FakeNotFound(Exception):
    """Stands in for chromadb.errors.NotFoundError without importing chromadb internals."""


def test_is_collection_gone_matches_real_chromadb_message():
    # Exact wording from chromadb 1.5.6 api/segment.py:338
    assert _is_collection_gone(Exception("Collection 0739781e-abc does not exist."))


def test_is_collection_gone_rejects_unrelated_errors():
    assert not _is_collection_gone(Exception("connection reset by peer"))
    assert not _is_collection_gone(ValueError("bad query"))


def test_is_collection_gone_matches_chromadb_not_found_error():
    pytest.importorskip("chromadb")
    from chromadb.errors import NotFoundError

    assert _is_collection_gone(NotFoundError("Collection xyz does not exist."))


def test_is_collection_gone_does_not_match_error_finding_id():
    # reset_collection() relies on _is_collection_gone() to skip deleting absent collections;
    # "Error finding id" must NOT be misclassified as collection absent (#724).
    assert not _is_collection_gone(
        Exception("Error executing plan: Internal error: Error finding id")
    )


def test_is_hnsw_id_error_matches_real_message_and_case_variants():
    assert _is_hnsw_id_error(Exception("Error executing plan: Internal error: Error finding id"))
    assert _is_hnsw_id_error(RuntimeError("INTERNAL ERROR: ERROR FINDING ID"))
    assert not _is_hnsw_id_error(Exception("Collection abc does not exist."))
    assert not _is_hnsw_id_error(RuntimeError("timeout"))


def test_is_stale_handle_error_matches_both_gone_and_hnsw_id():
    assert _is_stale_handle_error(Exception("Collection 0739781e-abc does not exist."))
    assert _is_stale_handle_error(
        Exception("Error executing plan: Internal error: Error finding id")
    )
    assert not _is_stale_handle_error(RuntimeError("connection reset by peer"))


def test_format_unavailable_message_includes_repair_guidance_for_hnsw_id():
    raw = Exception("Error executing plan: Internal error: Error finding id")
    msg = _format_unavailable_message(raw)
    assert "Error finding id" in msg
    assert "jfox index repair" in msg
    assert "jfox index rebuild" in msg

    plain = Exception("Collection abc does not exist.")
    assert _format_unavailable_message(plain) == str(plain)


def test_is_chroma_handle_error_detects_typed_error():
    assert _is_chroma_handle_error(VectorStoreUnavailableError("gone"))


def test_is_chroma_handle_error_detects_message_fallback():
    assert _is_chroma_handle_error(Exception("Collection abc does not exist."))


def test_is_chroma_handle_error_detects_error_finding_id():
    assert _is_chroma_handle_error(
        Exception("Error executing plan: Internal error: Error finding id")
    )
    assert _is_chroma_handle_error(RuntimeError("ERROR FINDING ID"))


def test_is_chroma_handle_error_ignores_unrelated():
    assert not _is_chroma_handle_error(RuntimeError("timeout"))


def test_store_raises_when_collection_gone(tmp_path, monkeypatch):
    """A gone collection must raise VectorStoreUnavailableError, never return []."""
    import numpy as np

    from jfox.vector_store import VectorStore

    store = VectorStore(persist_directory=tmp_path / "chroma")

    class _BrokenCollection:
        def count(self):
            return 1

        def query(self, **kwargs):
            raise Exception("Collection 0739781e-abc does not exist.")

    class _FakeBackend:
        def encode_single(self, text):
            return np.zeros(4)

    store.collection = _BrokenCollection()
    # search() imports get_backend from jfox.embedding_backend at call time,
    # so the patch must land on that module, not on jfox.vector_store.
    monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: _FakeBackend())

    with pytest.raises(VectorStoreUnavailableError):
        store.search("anything", top_k=3)


def test_store_raises_unavailable_with_guidance_on_error_finding_id(tmp_path, monkeypatch):
    """Chroma 'Error finding id' must raise VectorStoreUnavailableError with repair guidance."""
    import numpy as np

    from jfox.vector_store import VectorStore

    store = VectorStore(persist_directory=tmp_path / "chroma")

    class _BrokenCollection:
        def query(self, **kwargs):
            raise RuntimeError("Error executing plan: Internal error: Error finding id")

    class _FakeBackend:
        def encode_single(self, text):
            return np.zeros(4)

    store.collection = _BrokenCollection()
    monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: _FakeBackend())

    with pytest.raises(VectorStoreUnavailableError) as exc_info:
        store.search("anything", top_k=3)

    msg = str(exc_info.value)
    assert "Error finding id" in msg
    assert "jfox index repair" in msg
    assert "jfox index rebuild" in msg


def test_engine_propagates_error_finding_id_without_keyword_fallback(tmp_path, monkeypatch):
    """Hybrid and semantic search must never silently degrade to keyword on 'Error finding id'."""
    import numpy as np

    from jfox.search_engine import HybridSearchEngine, SearchMode
    from jfox.vector_store import VectorStore

    store = VectorStore(persist_directory=tmp_path / "chroma")

    class _BrokenCollection:
        def query(self, **kwargs):
            raise RuntimeError("Error executing plan: Internal error: Error finding id")

    class _FakeBackend:
        def encode_single(self, text):
            return np.zeros(4)

    class _StubBM25:
        needs_rebuild = False

        def search(self, query, top_k=5, note_type=None):
            return [{"note_id": "20260101000000", "score": 1.0}]

    store.collection = _BrokenCollection()
    monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: _FakeBackend())

    engine = HybridSearchEngine(vector_store=store, bm25_index=_StubBM25())

    for mode in (SearchMode.HYBRID, SearchMode.SEMANTIC):
        with pytest.raises(VectorStoreUnavailableError) as exc_info:
            engine.search("anything", top_k=3, mode=mode)
        assert "jfox index repair" in str(exc_info.value)
