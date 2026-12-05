"""
测试 indexer.verify_index 以 frontmatter 真实 ID 对账

Issue #407: legacy 文件名（14位时间戳-6位微秒-slug）无法从文件名解析 ID，
导致 candidate/legacy permanent 全部误报 orphaned。
"""

import os

import pytest

from jfox.config import ZKConfig
from jfox.indexer import Indexer, _list_note_files
from jfox.vector_store import VectorStore


class FakeVectorStore(VectorStore):
    """verify_index 只调用 get_all_ids()；假对象避开 ChromaDB/embedding 依赖"""

    def __init__(self, ids, strict_error=None):
        self._ids = list(ids)
        self._strict_error = strict_error

    def get_all_ids(self, strict=False):
        if strict and self._strict_error is not None:
            raise self._strict_error
        return list(self._ids)


@pytest.fixture
def indexer(tmp_path):
    """构造 notes 目录 + FakeVectorStore + Indexer"""
    cfg = ZKConfig(base_dir=tmp_path)
    cfg.ensure_dirs()
    return Indexer(cfg, FakeVectorStore([]))


def write_note(notes_dir, relpath, note_id, title="Test"):
    """手写含 frontmatter 的 md 文件，返回路径"""
    p = notes_dir / relpath
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f"---\nid: {note_id}\ntitle: {title}\ntype: permanent\n"
        "created: '2026-01-01T00:00:00'\n---\n\n# {title}\n\nbody\n",
        encoding="utf-8",
    )
    return p


class TestLegacyFilenameReconciliation:
    """legacy 14位-6位-slug 文件名不再误报（#407 核心）"""

    def test_legacy_candidate_filename(self, indexer):
        notes_dir = indexer.config.notes_dir
        nid = "20260628004828-286060"
        write_note(notes_dir, f"candidate/{nid}-jfox-embedding-daemon.md", nid)
        indexer.vector_store = FakeVectorStore([nid])

        result = indexer.verify_index()
        assert result["missing_from_index"] == []
        assert result["orphaned_in_index"] == []
        assert result["healthy"] is True

    def test_legacy_permanent_filename(self, indexer):
        notes_dir = indexer.config.notes_dir
        nid = "20260708002136-108471"
        write_note(notes_dir, f"permanent/{nid}-cc-plugin-版本号.md", nid)
        indexer.vector_store = FakeVectorStore([nid])

        result = indexer.verify_index()
        assert result["healthy"] is True
        assert result["unique_ids"] == 1
        assert result["valid_files"] == 1

    def test_current_formats_still_reconcile(self, indexer):
        """18位-slug / fleeting 8-10 / session 18位 回归"""
        notes_dir = indexer.config.notes_dir
        write_note(notes_dir, "permanent/202604120150293323-some-slug.md", "202604120150293323")
        write_note(notes_dir, "fleeting/20260412-0150293323.md", "202604120150293323")
        write_note(notes_dir, "session/202604120150293399-session-a.md", "202604120150293399")
        indexer.vector_store = FakeVectorStore(["202604120150293323", "202604120150293399"])

        result = indexer.verify_index()
        assert result["healthy"] is True
        assert result["unique_ids"] == 2
        assert result["total_files"] == 3


class TestUnreadableAndDuplicate:
    """unreadable / duplicate 单独报告，不混入 missing/orphaned"""

    def test_unreadable_file_reported_separately(self, indexer):
        notes_dir = indexer.config.notes_dir
        good_id = "202604120150293323"
        write_note(notes_dir, "permanent/good.md", good_id)
        broken = notes_dir / "permanent" / "broken.md"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("# no frontmatter here\n\njust body\n", encoding="utf-8")
        indexer.vector_store = FakeVectorStore([good_id])

        result = indexer.verify_index()
        assert result["unreadable_files"] == [str(broken)]
        assert result["missing_from_index"] == []
        assert result["orphaned_in_index"] == []
        assert result["total_files"] == 2
        assert result["valid_files"] == 1

    def test_frontmatter_without_id_is_unreadable(self, indexer):
        notes_dir = indexer.config.notes_dir
        p = notes_dir / "permanent" / "no-id.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("---\ntitle: No Id\ntype: permanent\n---\n\nbody\n", encoding="utf-8")

        result = indexer.verify_index()
        assert result["unreadable_files"] == [str(p)]
        assert result["healthy"] is True  # 对账无差集

    def test_duplicate_id_reported(self, indexer):
        notes_dir = indexer.config.notes_dir
        nid = "20260711104217-263635"
        f1 = write_note(notes_dir, f"permanent/{nid}-没爆就别修.md", nid, title="A")
        f2 = write_note(notes_dir, f"permanent/{nid}-代码审查务实原则.md", nid, title="B")
        indexer.vector_store = FakeVectorStore([nid])

        result = indexer.verify_index()
        assert len(result["duplicate_ids"]) == 1
        assert result["duplicate_ids"][0]["id"] == nid
        assert set(result["duplicate_ids"][0]["files"]) == {str(f1), str(f2)}
        assert result["missing_from_index"] == []
        assert result["orphaned_in_index"] == []
        assert result["unique_ids"] == 1
        assert result["valid_files"] == 2


class TestTrueDiff:
    """missing / orphaned 真值判定"""

    def test_missing_and_orphaned(self, indexer):
        notes_dir = indexer.config.notes_dir
        file_only = "202604120150293323"
        index_only = "202604120150293999"
        write_note(notes_dir, "permanent/file-only.md", file_only)
        indexer.vector_store = FakeVectorStore([index_only])

        result = indexer.verify_index()
        assert result["missing_from_index"] == [file_only]
        assert result["orphaned_in_index"] == [index_only]
        assert result["healthy"] is False
        assert result["checked"] == "vector_store"

    def test_empty_notes_dir(self, indexer):
        result = indexer.verify_index()
        assert result["total_files"] == 0
        assert result["healthy"] is True

    def test_missing_notes_dir(self, tmp_path):
        import shutil

        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        shutil.rmtree(cfg.notes_dir)
        idx = Indexer(cfg, FakeVectorStore([]))
        result = idx.verify_index()
        assert result == {"error": "Notes directory not found"}


class TestNoteFileEnumeration:
    """_list_note_files：递归枚举 + 失败即抛（#622 路径 B）"""

    def test_nested_sorted(self, tmp_path):
        (tmp_path / "permanent").mkdir()
        (tmp_path / "permanent" / "b.md").write_text("x", encoding="utf-8")
        (tmp_path / "sub" / "deep").mkdir(parents=True)
        (tmp_path / "sub" / "deep" / "a.md").write_text("x", encoding="utf-8")
        (tmp_path / "skip.txt").write_text("x", encoding="utf-8")

        files = _list_note_files(tmp_path)
        assert files == sorted(
            [tmp_path / "permanent" / "b.md", tmp_path / "sub" / "deep" / "a.md"]
        )

    def test_walk_error_raises(self, tmp_path, monkeypatch):
        import jfox.indexer as ix

        def fake_walk(path, onerror=None, **kwargs):
            onerror(PermissionError(13, "Permission denied", str(path)))
            return iter(())

        monkeypatch.setattr(ix.os, "walk", fake_walk)
        with pytest.raises(PermissionError):
            _list_note_files(tmp_path)

    @pytest.mark.skipif(os.name == "nt", reason="POSIX 大小写敏感断言")
    def test_uppercase_extension_posix_only(self, tmp_path):
        (tmp_path / "NOTE.MD").write_text("x", encoding="utf-8")
        assert _list_note_files(tmp_path) == []

    def test_uppercase_extension_under_windows_normcase(self, tmp_path, monkeypatch):
        """模拟 Windows 的 normcase：fnmatch 实现通过，字面 endswith('.md') 实现失败。"""
        (tmp_path / "NOTE.MD").write_text("x", encoding="utf-8")
        monkeypatch.setattr(os.path, "normcase", str.lower)
        assert _list_note_files(tmp_path) == [tmp_path / "NOTE.MD"]


class TestReadFailureFailsClosed:
    """#622：读取失败返回 error，绝不返回可被 repair 消费的差集"""

    def test_store_read_failure(self, indexer):
        indexer.vector_store = FakeVectorStore([], strict_error=RuntimeError("chroma read failed"))
        result = indexer.verify_index()
        assert result["error"].startswith("Vector store read failed:")
        assert "missing_from_index" not in result

    def test_dir_read_failure(self, indexer, monkeypatch):
        import jfox.indexer as ix

        def fake_walk(path, onerror=None, **kwargs):
            onerror(PermissionError(13, "Permission denied", str(path)))
            return iter(())

        monkeypatch.setattr(ix.os, "walk", fake_walk)
        result = indexer.verify_index()
        assert result["error"].startswith("Notes directory read failed:")
        assert "orphaned_in_index" not in result

    def test_file_read_failure(self, indexer, monkeypatch):
        import jfox.note_index as ni

        write_note(indexer.config.notes_dir, "permanent/a.md", "202601010000000001")

        def boom(*args, **kwargs):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(ni, "_parse_frontmatter_only", boom)
        result = indexer.verify_index()
        assert result["error"].startswith("Note file read failed:")
        assert "orphaned_in_index" not in result

    def test_dir_failure_wins_over_store_failure(self, indexer, monkeypatch):
        import jfox.indexer as ix

        def fake_walk(path, onerror=None, **kwargs):
            onerror(PermissionError(13, "Permission denied", str(path)))
            return iter(())

        monkeypatch.setattr(ix.os, "walk", fake_walk)
        indexer.vector_store = FakeVectorStore([], strict_error=RuntimeError("boom"))
        result = indexer.verify_index()
        assert result["error"].startswith("Notes directory read failed:")

    def test_notes_dir_is_file(self, tmp_path):
        import shutil

        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        shutil.rmtree(cfg.notes_dir)
        cfg.notes_dir.write_text("not a dir", encoding="utf-8")
        idx = Indexer(cfg, FakeVectorStore([]))
        assert idx.verify_index() == {"error": "Notes directory not found"}

    def test_parse_failure_orphans_indexed_id(self, indexer):
        """内容不可用（无 id）不 fail-closed：与 rebuild 一致，其索引 id 判孤儿。"""
        nid = "202601010000000002"
        p = write_note(indexer.config.notes_dir, "permanent/x.md", nid)
        indexer.vector_store = FakeVectorStore([nid])
        p.write_text("---\ntitle: no id\ntype: permanent\n---\n\nbody\n", encoding="utf-8")

        result = indexer.verify_index()
        assert nid in result["orphaned_in_index"]
        assert str(p) in result["unreadable_files"]
