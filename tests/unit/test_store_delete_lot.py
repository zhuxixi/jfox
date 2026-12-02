"""VectorStore.delete_notes_batch() 单元测试（#387：孤儿向量一次批量删除）。"""

from unittest.mock import MagicMock

from jfox.vector_store import VectorStore


class TestDeleteNotesLot:
    def test_calls_delete_once_with_all_ids(self, tmp_path):
        vs = VectorStore.__new__(VectorStore)
        vs.collection = MagicMock()

        assert vs.delete_notes_batch(["a", "b", "c"]) is True
        vs.collection.delete.assert_called_once_with(ids=["a", "b", "c"])

    def test_empty_list_returns_true_without_touching_collection(self, tmp_path):
        vs = VectorStore.__new__(VectorStore)
        vs.collection = MagicMock()
        vs.init = MagicMock()

        assert vs.delete_notes_batch([]) is True
        vs.collection.delete.assert_not_called()
        vs.init.assert_not_called()

    def test_exception_returns_false(self, tmp_path):
        vs = VectorStore.__new__(VectorStore)
        vs.collection = MagicMock()
        vs.collection.delete.side_effect = RuntimeError("boom")

        assert vs.delete_notes_batch(["a"]) is False

    def test_initializes_collection_when_none(self, tmp_path):
        vs = VectorStore.__new__(VectorStore)
        vs.collection = None
        fake = MagicMock()
        vs.init = MagicMock(side_effect=lambda: setattr(vs, "collection", fake))

        assert vs.delete_notes_batch(["a"]) is True
        vs.init.assert_called_once()
        fake.delete.assert_called_once_with(ids=["a"])
