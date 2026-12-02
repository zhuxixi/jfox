"""BM25Index.remove_documents_batch() 单元测试（#387：孤儿批量清理只 1 次 rebuild + 1 次 save）。"""

from unittest.mock import MagicMock, patch

import pytest

from jfox.bm25_index import BM25Index


@pytest.fixture
def bm25(tmp_path):
    """提供干净的 BM25Index 实例，索引目录指向临时目录；_save 被 mock 阻止真实 IO。"""
    with patch.object(BM25Index, "_load", return_value=False):
        idx = BM25Index(index_dir=tmp_path)
    idx._save = MagicMock(return_value=True)
    return idx


# 类名不能含 batch/bulk/large/many：conftest 会把 nodeid 转小写后自动打 slow+bulk 标记，
# 导致这些纯内存单测在 Fast CI（not embedding and not slow）被整体跳过。
class TestRemoveDocumentsLot:
    def test_removes_only_requested_ids(self, bm25):
        bm25.add_documents_batch([("a", "alpha text"), ("b", "beta text"), ("c", "gamma text")])
        bm25._save.reset_mock()

        assert bm25.remove_documents_batch(["a", "c"]) is True

        assert bm25.doc_ids == ["b"]
        assert set(bm25.doc_mapping) == {"b"}
        assert bm25.doc_mapping["b"] == 0
        assert bm25.doc_types == [None]

    def test_one_rebuild_one_save(self, bm25):
        bm25.add_documents_batch([("a", "alpha"), ("b", "beta"), ("c", "gamma")])
        bm25._rebuild_index = MagicMock()
        bm25._save = MagicMock(return_value=True)

        bm25.remove_documents_batch(["a", "b", "c"])

        bm25._rebuild_index.assert_called_once()
        bm25._save.assert_called_once()

    def test_empty_list_is_noop(self, bm25):
        bm25._rebuild_index = MagicMock()
        bm25._save = MagicMock(return_value=True)

        assert bm25.remove_documents_batch([]) is True
        bm25._rebuild_index.assert_not_called()
        bm25._save.assert_not_called()

    def test_all_ids_absent_is_noop(self, bm25):
        bm25.add_documents_batch([("a", "alpha")])
        bm25._rebuild_index = MagicMock()
        bm25._save = MagicMock(return_value=True)

        assert bm25.remove_documents_batch(["x", "y"]) is True
        bm25._rebuild_index.assert_not_called()
        bm25._save.assert_not_called()
        assert bm25.doc_ids == ["a"]

    def test_partial_absent_removes_existing_only(self, bm25):
        bm25.add_documents_batch([("a", "alpha"), ("b", "beta")])
        bm25._rebuild_index = MagicMock()
        bm25._save = MagicMock(return_value=True)

        assert bm25.remove_documents_batch(["a", "zzz"]) is True
        bm25._rebuild_index.assert_called_once()
        assert bm25.doc_ids == ["b"]

    def test_records_pending_ops(self, bm25):
        bm25.add_documents_batch([("a", "alpha"), ("b", "beta")])
        bm25._pending_ops.clear()

        bm25.remove_documents_batch(["a"])

        assert bm25._pending_ops == [("remove", "a", "", None)]

    def test_duplicate_ids_remove_once(self, bm25):
        bm25.add_documents_batch([("a", "alpha"), ("b", "beta"), ("c", "gamma")])
        bm25._save = MagicMock(return_value=True)

        assert bm25.remove_documents_batch(["a", "a", "c"]) is True
        assert bm25.doc_ids == ["b"]
        bm25._save.assert_called_once()

    def test_save_failure_rolls_back_memory_and_pending(self, bm25):
        bm25.add_documents_batch([("a", "alpha"), ("b", "beta"), ("c", "gamma")])
        saved_docs = list(bm25.documents)
        saved_ids = list(bm25.doc_ids)
        saved_types = list(bm25.doc_types)
        saved_mapping = dict(bm25.doc_mapping)
        pending_len = len(bm25._pending_ops)
        bm25._save = MagicMock(return_value=False)

        assert bm25.remove_documents_batch(["a", "c"]) is False

        assert bm25.documents == saved_docs
        assert bm25.doc_ids == saved_ids
        assert bm25.doc_types == saved_types
        assert bm25.doc_mapping == saved_mapping
        assert len(bm25._pending_ops) == pending_len

    def test_save_failure_restores_write_version_token(self, bm25):
        """save 失败回滚时，_loaded_write_version 令牌须恢复到批次前值（#396 issue-1）。"""
        bm25.add_documents_batch([("a", "alpha"), ("b", "beta")])
        saved_bm25 = bm25.bm25
        saved_needs_rebuild = bm25.needs_rebuild
        saved_version = bm25._loaded_write_version

        def save_bumps_token_then_fails():
            bm25._loaded_write_version = saved_version + 1
            return False

        bm25._save = MagicMock(side_effect=save_bumps_token_then_fails)

        assert bm25.remove_documents_batch(["a"]) is False

        assert bm25._loaded_write_version == saved_version
        assert bm25.bm25 is saved_bm25
        assert bm25.needs_rebuild == saved_needs_rebuild
