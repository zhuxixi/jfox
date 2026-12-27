"""#563：全量重建路径不传硬上限 limit=10000，确保超限笔记不被静默截断。"""

from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

from jfox.models import NoteType
from jfox.note_index import NoteIndex, NoteMeta


def test_rebuild_backlinks_impl_loads_all_notes_without_limit():
    """_rebuild_backlinks_impl 必须以 limit=None 读取全部笔记。"""
    from jfox.cli import _rebuild_backlinks_impl

    with patch("jfox.cli.note.list_notes", return_value=[]) as mock_list:
        stats = _rebuild_backlinks_impl(output_format="json")

    assert stats["backlinks_rebuilt"] is True
    mock_list.assert_called_once_with(limit=None, include_deprecated=True)


def test_index_rebuild_bm25_loads_all_notes_without_limit():
    """jfox index rebuild-bm25 必须以 limit=None, include_archived=True 读取全部笔记。"""
    from jfox.cli import app

    fake_bm25 = MagicMock()
    fake_bm25.rebuild_from_notes.return_value = True

    with (
        patch("jfox.bm25_index.get_bm25_index", return_value=fake_bm25),
        patch("jfox.note.list_notes", return_value=[]) as mock_list,
        patch("jfox.index_state.save_index_state"),
    ):
        res = CliRunner().invoke(app, ["index", "rebuild-bm25", "--json"])

    assert res.exit_code == 0, res.output
    mock_list.assert_called_once_with(limit=None, include_archived=True, include_deprecated=True)


def test_index_rebuild_loads_all_notes_for_bm25_without_limit():
    """jfox index rebuild 的 BM25 重建分支必须以 limit=None, include_archived=True, include_deprecated=True 读取全部笔记。"""
    from jfox.cli import app

    fake_bm25 = MagicMock()
    fake_bm25.rebuild_from_notes.return_value = True

    with (
        patch("jfox.embedding_backend.is_embedding_service_available", return_value=False),
        patch("jfox.bm25_index.get_bm25_index", return_value=fake_bm25),
        patch("jfox.note.list_notes", return_value=[]) as mock_list,
        patch("jfox.index_state.save_index_state"),
    ):
        res = CliRunner().invoke(app, ["index", "rebuild", "--json"])

    assert res.exit_code == 0, res.output
    mock_list.assert_called_once_with(limit=None, include_archived=True, include_deprecated=True)


def test_hybrid_engine_rebuild_bm25_loads_all_notes_without_limit():
    """HybridSearchEngine.rebuild_bm25_index 必须以 limit=None, include_archived=True, include_deprecated=True 读取全部笔记。"""
    from jfox.search_engine import HybridSearchEngine

    fake_vs = MagicMock()
    fake_bm25 = MagicMock()
    fake_bm25.needs_rebuild = False
    fake_bm25.rebuild_from_notes.return_value = True

    engine = HybridSearchEngine(vector_store=fake_vs, bm25_index=fake_bm25)
    with patch("jfox.note.list_notes", return_value=[]) as mock_list:
        assert engine.rebuild_bm25_index() is True

    mock_list.assert_called_once_with(limit=None, include_archived=True, include_deprecated=True)


def test_note_index_list_meta_none_limit_returns_all_filtered_items():
    """NoteIndex.list_meta(limit=None) 在 tags / include_archived 过滤后返回全部条目不截断。"""
    idx = NoteIndex.__new__(NoteIndex)
    idx._by_id = {}
    idx._by_type = {t: [] for t in NoteType}
    idx._by_title = {}
    idx._invalid_files = []

    for i in range(15):
        meta = NoteMeta(
            id=f"202601010000{i:02d}",
            title=f"Note {i}",
            type=NoteType.PERMANENT,
            tags=["alpha"] if i < 12 else ["beta"],
            archived=(i % 3 == 0),
        )
        idx._by_id[meta.id] = meta
        idx._by_type[meta.type].append(meta)

    # 不含归档 + tag=alpha：i in {1,2,4,5,7,8,10,11} 共 8 条
    assert len(idx.list_meta(tags=["alpha"], limit=None)) == 8
    # 含归档 + tag=alpha：i in 0..11 共 12 条，均不被截断
    assert len(idx.list_meta(tags=["alpha"], limit=None, include_archived=True)) == 12
    # 显式 limit 仍生效
    assert len(idx.list_meta(tags=["alpha"], limit=5, include_archived=True)) == 5
