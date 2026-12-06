"""#623 BM25 add_documents_batch 返回实际写入数（命名避开 conftest 自动标记关键词）。"""

from unittest.mock import MagicMock, patch

import pytest

from jfox.bm25_index import BM25Index


@pytest.fixture
def idx(tmp_path):
    with patch.object(BM25Index, "_load", return_value=False):
        inst = BM25Index(index_dir=tmp_path)
    inst._save = MagicMock(return_value=True)
    return inst


def test_add_returns_written_count(idx):
    assert idx.add_documents_batch([("a", "alpha"), ("b", "beta"), ("c", "gamma")]) == 3


def test_add_skips_empty_tokens_without_counting(idx):
    idx._tokenize = MagicMock(side_effect=lambda text: [] if text == "!!!" else ["tok"])
    assert idx.add_documents_batch([("a", "alpha"), ("b", "!!!")]) == 1
    assert idx.doc_ids == ["a"]


def test_overwrite_with_empty_tokens_counts_zero(idx):
    assert idx.add_documents_batch([("a", "alpha")]) == 1
    idx._tokenize = MagicMock(return_value=[])
    assert idx.add_documents_batch([("a", "!!!")]) == 0
    assert idx.doc_ids == []


def test_add_empty_batch_returns_zero(idx):
    idx._rebuild_index = MagicMock()
    assert idx.add_documents_batch([]) == 0
    idx._rebuild_index.assert_not_called()


def test_add_save_failure_returns_none(idx):
    idx._save = MagicMock(return_value=False)
    assert idx.add_documents_batch([("a", "alpha")]) is None
    assert idx.doc_ids == []
