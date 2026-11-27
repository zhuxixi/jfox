"""C4 contract: a stale collection handle must surface, not become an empty result (#609)."""

import pytest

from jfox.daemon.server import _is_chroma_handle_error
from jfox.vector_store import VectorStoreUnavailableError, _is_collection_gone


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


def test_is_chroma_handle_error_detects_typed_error():
    assert _is_chroma_handle_error(VectorStoreUnavailableError("gone"))


def test_is_chroma_handle_error_detects_message_fallback():
    assert _is_chroma_handle_error(Exception("Collection abc does not exist."))


def test_is_chroma_handle_error_ignores_unrelated():
    assert not _is_chroma_handle_error(RuntimeError("timeout"))


def test_vector_store_search_reraises_when_collection_gone(tmp_path, monkeypatch):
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
