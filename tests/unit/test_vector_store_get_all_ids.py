"""get_all_ids 的 strict 语义单测（#622）：默认吞错、strict 上抛。"""

import pytest

from jfox.vector_store import VectorStore

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _RaisingCollection:
    def get(self, include=None):
        raise RuntimeError("chroma read failed")


class _IdsCollection:
    def get(self, include=None):
        return {"ids": ["a", "b"]}


def _store_with(collection):
    """绕过 Chroma 初始化：get_all_ids 只读 self.collection。"""
    store = VectorStore.__new__(VectorStore)
    store.collection = collection
    return store


def test_strict_raises_on_collection_error():
    store = _store_with(_RaisingCollection())
    with pytest.raises(RuntimeError, match="chroma read failed"):
        store.get_all_ids(strict=True)


def test_default_swallows_and_returns_empty():
    store = _store_with(_RaisingCollection())
    assert store.get_all_ids() == []


def test_returns_ids_when_available():
    store = _store_with(_IdsCollection())
    assert store.get_all_ids(strict=True) == ["a", "b"]
