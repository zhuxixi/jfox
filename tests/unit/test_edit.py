"""
测试类型: 单元测试
目标模块: jfox.note (update_note 函数)
预估耗时: < 1秒
依赖要求: 无外部依赖
"""

import json
import time

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]
from unittest.mock import patch

from jfox.config import ZKConfig
from jfox.models import NoteType
from jfox.note import create_note, load_note_by_id, save_note, update_note


class TestUpdateNote:
    """测试 update_note 函数"""

    def _make_config(self, tmp_path):
        """创建临时配置"""
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        return cfg

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_update_content_preserves_id_and_created(
        self, mock_global_config, mock_note_config, tmp_path
    ):
        """更新内容时保留 ID 和创建时间"""
        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        # 创建笔记
        n = create_note("original content", title="Test", note_type=NoteType.PERMANENT)
        save_note(n, add_to_index=False)

        original_id = n.id
        original_created = n.created

        # 确保更新时间与创建时间不同（避免微秒级竞争）
        time.sleep(0.001)
        n.content = "updated content"
        updated = update_note(n, add_to_index=False)

        assert updated is True
        # 重新加载验证
        loaded = load_note_by_id(original_id, cfg=cfg)
        assert loaded is not None
        assert loaded.id == original_id
        assert loaded.created == original_created
        assert loaded.content == "updated content"
        assert loaded.updated > original_created

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_update_title_renames_file(self, mock_global_config, mock_note_config, tmp_path):
        """更新标题时重命名文件"""
        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        n = create_note("content", title="Old Title", note_type=NoteType.PERMANENT)
        save_note(n, add_to_index=False)

        # 记录旧路径
        old_filepath = n.filepath
        assert old_filepath.exists()

        # 修改标题
        n.title = "New Title"

        updated = update_note(n, add_to_index=False)
        assert updated is True

        # 旧文件应该不存在
        assert not old_filepath.exists()
        # 新文件应该存在
        loaded = load_note_by_id(n.id, cfg=cfg)
        assert loaded is not None
        assert loaded.title == "New Title"

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_update_tags(self, mock_global_config, mock_note_config, tmp_path):
        """更新标签"""
        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        n = create_note("content", title="Test", note_type=NoteType.PERMANENT, tags=["old"])
        save_note(n, add_to_index=False)

        n.tags = ["new1", "new2"]
        updated = update_note(n, add_to_index=False)
        assert updated is True

        loaded = load_note_by_id(n.id, cfg=cfg)
        assert loaded.tags == ["new1", "new2"]

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_update_nonexistent_note_returns_false(
        self, mock_global_config, mock_note_config, tmp_path
    ):
        """更新不存在的笔记返回 False"""
        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        n = create_note("content", title="Ghost", note_type=NoteType.PERMANENT)
        # 不调用 save_note，文件不存在

        updated = update_note(n, add_to_index=False)
        assert updated is False


class TestEditImpl:
    """测试 _edit_impl 内部实现"""

    def _make_config(self, tmp_path):
        """创建临时配置"""
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        return cfg

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_content(self, mock_global_config, mock_note_config, tmp_path):
        """通过 --content 编辑笔记内容"""
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        # 创建笔记
        n = create_note("original", title="EditMe", note_type=NoteType.PERMANENT)
        save_note(n, add_to_index=False)

        _edit_impl(
            note_id=n.id,
            content="updated content",
            content_file=None,
            title=None,
            tags=None,
            note_type=None,
            source=None,
            output_format="json",
        )

        loaded = load_note_by_id(n.id, cfg=cfg)
        assert loaded is not None
        assert loaded.content == "updated content"
        assert loaded.id == n.id
        assert loaded.title == "EditMe"

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_title(self, mock_global_config, mock_note_config, tmp_path):
        """编辑笔记标题"""
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        n = create_note("content", title="OldTitle", note_type=NoteType.PERMANENT)
        save_note(n, add_to_index=False)

        _edit_impl(
            note_id=n.id,
            content=None,
            content_file=None,
            title="NewTitle",
            tags=None,
            note_type=None,
            source=None,
            output_format="json",
        )

        loaded = load_note_by_id(n.id, cfg=cfg)
        assert loaded is not None
        assert loaded.title == "NewTitle"

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_multiple_fields(self, mock_global_config, mock_note_config, tmp_path):
        """同时编辑多个字段"""
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        n = create_note("old content", title="Old", note_type=NoteType.LITERATURE, tags=["a"])
        save_note(n, add_to_index=False)

        _edit_impl(
            note_id=n.id,
            content="new content",
            content_file=None,
            title="New Title",
            tags=["x", "y"],
            note_type="permanent",
            source="book",
            output_format="json",
        )

        loaded = load_note_by_id(n.id, cfg=cfg)
        assert loaded is not None
        assert loaded.content == "new content"
        assert loaded.title == "New Title"
        assert loaded.tags == ["x", "y"]
        assert loaded.type == NoteType.PERMANENT
        assert loaded.source == "book"

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_nonexistent_note_raises(self, mock_global_config, mock_note_config, tmp_path):
        """编辑不存在的笔记抛出异常"""
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        with pytest.raises(ValueError, match="笔记不存在"):
            _edit_impl(
                note_id="9999999999999999",
                content="x",
                content_file=None,
                title=None,
                tags=None,
                note_type=None,
                source=None,
                output_format="json",
            )

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_no_fields_specified_raises(self, mock_global_config, mock_note_config, tmp_path):
        """未指定任何编辑字段时抛出异常"""
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        n = create_note("content", title="NoEdit", note_type=NoteType.PERMANENT)
        save_note(n, add_to_index=False)

        with pytest.raises(ValueError, match="至少指定一个"):
            _edit_impl(
                note_id=n.id,
                content=None,
                content_file=None,
                title=None,
                tags=None,
                note_type=None,
                source=None,
                output_format="json",
            )

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_with_wiki_links_resolves(self, mock_global_config, mock_note_config, tmp_path):
        """编辑内容中的 [[链接]] 被解析"""
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        # 创建目标笔记
        target = create_note("target note", title="TargetNote", note_type=NoteType.PERMANENT)
        save_note(target, add_to_index=False)

        # 创建源笔记
        source = create_note("source note", title="SourceNote", note_type=NoteType.PERMANENT)
        save_note(source, add_to_index=False)

        # 编辑源笔记，添加 wiki link
        _edit_impl(
            note_id=source.id,
            content="see [[TargetNote]] for details",
            content_file=None,
            title=None,
            tags=None,
            note_type=None,
            source=None,
            output_format="json",
        )

        loaded = load_note_by_id(source.id, cfg=cfg)
        assert loaded is not None
        assert target.id in loaded.links

        # 验证反向链接
        target_loaded = load_note_by_id(target.id, cfg=cfg)
        assert target_loaded is not None
        assert source.id in target_loaded.backlinks

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_removes_backlink_when_link_removed(
        self, mock_global_config, mock_note_config, tmp_path
    ):
        """编辑内容移除 [[链接]] 时，反向链接也被移除"""
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        # 创建目标笔记
        target = create_note("target note", title="TargetNote", note_type=NoteType.PERMANENT)
        save_note(target, add_to_index=False)

        # 创建源笔记，带链接
        source = create_note(
            "see [[TargetNote]] for details",
            title="SourceNote",
            note_type=NoteType.PERMANENT,
            links=[target.id],
        )
        save_note(source, add_to_index=False)

        # 给目标笔记添加反向链接
        target.backlinks.append(source.id)
        save_note(target, add_to_index=False)

        # 编辑源笔记，移除链接
        _edit_impl(
            note_id=source.id,
            content="no more links here",
            content_file=None,
            title=None,
            tags=None,
            note_type=None,
            source=None,
            output_format="json",
        )

        loaded = load_note_by_id(source.id, cfg=cfg)
        assert loaded is not None
        assert target.id not in loaded.links

        # 验证反向链接也被移除
        target_loaded = load_note_by_id(target.id, cfg=cfg)
        assert target_loaded is not None
        assert source.id not in target_loaded.backlinks

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_type_changes_directory(self, mock_global_config, mock_note_config, tmp_path):
        """编辑笔记类型时文件移动到新目录"""
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        # 创建 literature 笔记
        n = create_note("some content", title="DirMove", note_type=NoteType.LITERATURE)
        save_note(n, add_to_index=False)

        old_filepath = load_note_by_id(n.id, cfg=cfg).filepath
        assert old_filepath.exists()
        assert "literature" in str(old_filepath)

        # 修改类型为 permanent
        _edit_impl(
            note_id=n.id,
            content=None,
            content_file=None,
            title=None,
            tags=None,
            note_type="permanent",
            source=None,
            output_format="json",
        )

        # 旧文件应该不存在
        assert not old_filepath.exists()

        # 新文件应该在 permanent 目录
        loaded = load_note_by_id(n.id, cfg=cfg)
        assert loaded is not None
        assert loaded.type == NoteType.PERMANENT
        assert "permanent" in str(loaded.filepath)
        assert loaded.filepath.exists()

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_content_file_reads_content(self, mock_global_config, mock_note_config, tmp_path):
        """通过 --content-file 编辑笔记内容"""
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        # 创建笔记
        n = create_note("original", title="FileEdit", note_type=NoteType.PERMANENT)
        save_note(n, add_to_index=False)

        # 写入临时文件
        content_file = tmp_path / "content.txt"
        content_file.write_text("content from file", encoding="utf-8")

        _edit_impl(
            note_id=n.id,
            content=None,
            content_file=str(content_file),
            title=None,
            tags=None,
            note_type=None,
            source=None,
            output_format="json",
        )

        loaded = load_note_by_id(n.id, cfg=cfg)
        assert loaded is not None
        assert loaded.content == "content from file"

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_content_file_not_exists_raises(
        self, mock_global_config, mock_note_config, tmp_path
    ):
        """--content-file 指向不存在的文件时报错"""
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        n = create_note("content", title="NoFile", note_type=NoteType.PERMANENT)
        save_note(n, add_to_index=False)

        with pytest.raises(ValueError, match="文件不存在"):
            _edit_impl(
                note_id=n.id,
                content=None,
                content_file=str(tmp_path / "nonexistent.txt"),
                title=None,
                tags=None,
                note_type=None,
                source=None,
                output_format="json",
            )

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_content_and_content_file_exclusive(
        self, mock_global_config, mock_note_config, tmp_path
    ):
        """--content 和 --content-file 不能同时指定"""
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        n = create_note("content", title="Exclusive", note_type=NoteType.PERMANENT)
        save_note(n, add_to_index=False)

        content_file = tmp_path / "content.txt"
        content_file.write_text("from file", encoding="utf-8")

        with pytest.raises(ValueError, match="不能同时指定"):
            _edit_impl(
                note_id=n.id,
                content="from arg",
                content_file=str(content_file),
                title=None,
                tags=None,
                note_type=None,
                source=None,
                output_format="json",
            )

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_content_file_with_special_chars(
        self, mock_global_config, mock_note_config, tmp_path
    ):
        """--content-file 正确处理反引号、换行、特殊字符"""
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        n = create_note("original", title="SpecialChars", note_type=NoteType.PERMANENT)
        save_note(n, add_to_index=False)

        special_content = (
            "包含 `jfox rebuild` 命令\n" '还有 $variable 和 "引号"\n' "以及 [[WikiLink]]"
        )
        content_file = tmp_path / "special.txt"
        content_file.write_text(special_content, encoding="utf-8")

        _edit_impl(
            note_id=n.id,
            content=None,
            content_file=str(content_file),
            title=None,
            tags=None,
            note_type=None,
            source=None,
            output_format="json",
        )

        loaded = load_note_by_id(n.id, cfg=cfg)
        assert loaded is not None
        assert loaded.content == special_content

    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_content_file_empty(self, mock_global_config, mock_note_config, tmp_path):
        """--content-file 空文件将内容清空"""
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir

        n = create_note("has content", title="EmptyFile", note_type=NoteType.PERMANENT)
        save_note(n, add_to_index=False)

        content_file = tmp_path / "empty.txt"
        content_file.write_text("", encoding="utf-8")

        _edit_impl(
            note_id=n.id,
            content=None,
            content_file=str(content_file),
            title=None,
            tags=None,
            note_type=None,
            source=None,
            output_format="json",
        )

        loaded = load_note_by_id(n.id, cfg=cfg)
        assert loaded is not None
        assert loaded.content == ""


class TestEditJSONLinks:
    """#577：edit --json 输出 links/backlinks 与本次边差异。"""

    def _make_config(self, tmp_path):
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        return cfg

    @patch("jfox.vector_store.get_vector_store")
    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_json_links_added(
        self, mock_global_config, mock_note_config, mock_vs, tmp_path, capsys
    ):
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir
        mock_vs.return_value.last_embed_warning = None

        target = create_note("target", title="LinkTarget", note_type=NoteType.PERMANENT)
        save_note(target, add_to_index=False)
        source = create_note("no links yet", title="LinkSource", note_type=NoteType.PERMANENT)
        save_note(source, add_to_index=False)

        _edit_impl(
            note_id=source.id,
            content=f"see [[{target.id}|LinkTarget]] twice [[{target.id}|LinkTarget]]",
            content_file=None,
            title=None,
            tags=None,
            note_type=None,
            source=None,
            output_format="json",
        )

        data = json.loads(capsys.readouterr().out)
        assert data["note"]["links"] == [target.id]
        assert data["note"]["backlinks"] == []
        # duplicate [[...]] collapses: no repeated id in the delta
        assert data["links_added"] == [target.id]
        assert data["links_removed"] == []
        # existing side effect must survive: the target gains the backlink
        target_loaded = load_note_by_id(target.id, cfg=cfg)
        assert source.id in target_loaded.backlinks

    @patch("jfox.vector_store.get_vector_store")
    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_json_links_self_link_ignored(
        self, mock_global_config, mock_note_config, mock_vs, tmp_path, capsys
    ):
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir
        mock_vs.return_value.last_embed_warning = None

        source = create_note("no links yet", title="SelfLink", note_type=NoteType.PERMANENT)
        save_note(source, add_to_index=False)

        _edit_impl(
            note_id=source.id,
            content=f"self reference [[{source.id}|SelfLink]]",
            content_file=None,
            title=None,
            tags=None,
            note_type=None,
            source=None,
            output_format="json",
        )

        data = json.loads(capsys.readouterr().out)
        assert data["note"]["links"] == []
        assert data["links_added"] == []
        assert data["links_removed"] == []

    @patch("jfox.vector_store.get_vector_store")
    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_json_links_removed(
        self, mock_global_config, mock_note_config, mock_vs, tmp_path, capsys
    ):
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir
        mock_vs.return_value.last_embed_warning = None

        target = create_note("target", title="DropTarget", note_type=NoteType.PERMANENT)
        save_note(target, add_to_index=False)
        source = create_note(
            f"links [[{target.id}|DropTarget]]",
            title="DropSource",
            note_type=NoteType.PERMANENT,
            links=[target.id],
        )
        save_note(source, add_to_index=False)
        target.backlinks.append(source.id)
        save_note(target, add_to_index=False)

        _edit_impl(
            note_id=source.id,
            content="no more links",
            content_file=None,
            title=None,
            tags=None,
            note_type=None,
            source=None,
            output_format="json",
        )

        data = json.loads(capsys.readouterr().out)
        assert data["note"]["links"] == []
        assert data["links_added"] == []
        assert data["links_removed"] == [target.id]
        # the existing side effect must survive: target loses the backlink
        target_loaded = load_note_by_id(target.id, cfg=cfg)
        assert source.id not in target_loaded.backlinks

    @patch("jfox.vector_store.get_vector_store")
    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_json_title_only_unchanged(
        self, mock_global_config, mock_note_config, mock_vs, tmp_path, capsys
    ):
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir
        mock_vs.return_value.last_embed_warning = None

        keep = create_note("keep", title="KeepTarget", note_type=NoteType.PERMANENT)
        save_note(keep, add_to_index=False)
        source = create_note(
            f"links [[{keep.id}|KeepTarget]]",
            title="TitleOnly",
            note_type=NoteType.PERMANENT,
            links=[keep.id],
        )
        save_note(source, add_to_index=False)

        _edit_impl(
            note_id=source.id,
            content=None,
            content_file=None,
            title="TitleOnlyRenamed",
            tags=None,
            note_type=None,
            source=None,
            output_format="json",
        )

        data = json.loads(capsys.readouterr().out)
        # keys must exist even when content was not touched
        assert data["note"]["links"] == [keep.id]
        assert data["note"]["backlinks"] == []
        assert data["links_added"] == []
        assert data["links_removed"] == []

    @patch("jfox.vector_store.get_vector_store")
    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_json_links_removed_order_multi(
        self, mock_global_config, mock_note_config, mock_vs, tmp_path, capsys
    ):
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir
        mock_vs.return_value.last_embed_warning = None

        t1 = create_note("target one", title="OrderTargetOne", note_type=NoteType.PERMANENT)
        save_note(t1, add_to_index=False)
        t2 = create_note("target two", title="OrderTargetTwo", note_type=NoteType.PERMANENT)
        save_note(t2, add_to_index=False)
        source = create_note(
            f"links [[{t1.id}|OrderTargetOne]] [[{t2.id}|OrderTargetTwo]]",
            title="OrderSource",
            note_type=NoteType.PERMANENT,
            links=[t1.id, t2.id],
        )
        save_note(source, add_to_index=False)

        _edit_impl(
            note_id=source.id,
            content="no more links",
            content_file=None,
            title=None,
            tags=None,
            note_type=None,
            source=None,
            output_format="json",
        )

        data = json.loads(capsys.readouterr().out)
        assert data["links_added"] == []
        # pre-edit order, not set iteration order
        assert data["links_removed"] == [t1.id, t2.id]

    @patch("jfox.vector_store.get_vector_store")
    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_json_links_added_order_multi(
        self, mock_global_config, mock_note_config, mock_vs, tmp_path, capsys
    ):
        from jfox.cli import _edit_impl

        cfg = self._make_config(tmp_path)
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir
        mock_vs.return_value.last_embed_warning = None

        t1 = create_note("target one", title="AddTargetOne", note_type=NoteType.PERMANENT)
        save_note(t1, add_to_index=False)
        t2 = create_note("target two", title="AddTargetTwo", note_type=NoteType.PERMANENT)
        save_note(t2, add_to_index=False)
        source = create_note("no links yet", title="AddSource", note_type=NoteType.PERMANENT)
        save_note(source, add_to_index=False)

        _edit_impl(
            note_id=source.id,
            content=f"first [[{t2.id}|AddTargetTwo]] then [[{t1.id}|AddTargetOne]]",
            content_file=None,
            title=None,
            tags=None,
            note_type=None,
            source=None,
            output_format="json",
        )

        data = json.loads(capsys.readouterr().out)
        assert data["note"]["links"] == [t2.id, t1.id]
        assert data["links_added"] == [t2.id, t1.id]
        assert data["links_removed"] == []

    @patch("jfox.vector_store.get_vector_store")
    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_preserves_frontmatter_only_links_and_drops_removed_body_link(
        self, mock_global_config, mock_note_config, mock_vs, tmp_path, capsys
    ):
        """#470：edit 保留仅在 frontmatter 中的活链接，同时移除正文中主动删掉的链接"""
        from jfox.cli import _edit_impl
        from jfox.note_index import reset_note_index

        cfg = self._make_config(tmp_path)
        mock_global_config.base_dir = cfg.base_dir
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir
        mock_vs.return_value.last_embed_warning = None
        reset_note_index()

        manual_target = create_note("manual", title="ManualTarget", note_type=NoteType.PERMANENT)
        save_note(manual_target, add_to_index=False)
        body_target = create_note("body", title="BodyTarget", note_type=NoteType.PERMANENT)
        save_note(body_target, add_to_index=False)
        new_target = create_note("new", title="NewTarget", note_type=NoteType.PERMANENT)
        save_note(new_target, add_to_index=False)

        source = create_note(
            "only references [[BodyTarget]] in body",
            title="MixedSource",
            note_type=NoteType.PERMANENT,
            links=[manual_target.id, manual_target.id, body_target.id],
        )
        save_note(source, add_to_index=False)
        manual_target.backlinks.append(source.id)
        save_note(manual_target, add_to_index=False)
        body_target.backlinks.append(source.id)
        save_note(body_target, add_to_index=False)
        reset_note_index()

        _edit_impl(
            note_id=source.id,
            content="now references [[NewTarget]] instead",
            content_file=None,
            title=None,
            tags=None,
            note_type=None,
            source=None,
            output_format="json",
        )

        data = json.loads(capsys.readouterr().out)
        assert data["note"]["links"] == [manual_target.id, new_target.id]
        assert data["links_added"] == [new_target.id]
        assert data["links_removed"] == [body_target.id]

        # manual_target 反向链接必须保留；body_target 反向链接被移除；new_target 新增反向链接
        assert source.id in load_note_by_id(manual_target.id, cfg=cfg).backlinks
        assert source.id not in load_note_by_id(body_target.id, cfg=cfg).backlinks
        assert source.id in load_note_by_id(new_target.id, cfg=cfg).backlinks

    @patch("jfox.vector_store.get_vector_store")
    @patch("jfox.note.config")
    @patch("jfox.config.config")
    def test_edit_json_exposes_ambiguous_title_warning_even_when_logging_disabled(
        self, mock_global_config, mock_note_config, mock_vs, tmp_path, capsys
    ):
        """#470 CR：--json 模式禁用 logging 时，同名标题歧义告警仍通过 JSON 字段暴露"""
        import logging

        from jfox.cli import _edit_impl
        from jfox.note_index import reset_note_index

        cfg = self._make_config(tmp_path)
        mock_global_config.base_dir = cfg.base_dir
        mock_global_config.notes_dir = cfg.notes_dir
        mock_note_config.notes_dir = cfg.notes_dir
        mock_vs.return_value.last_embed_warning = None
        reset_note_index()

        perm = create_note("perm body", title="同名词条", note_type=NoteType.PERMANENT)
        save_note(perm, add_to_index=False)
        cand = create_note("cand body", title="同名词条", note_type=NoteType.CANDIDATE)
        save_note(cand, add_to_index=False)
        source = create_note("initial", title="源笔记", note_type=NoteType.PERMANENT)
        save_note(source, add_to_index=False)
        reset_note_index()

        logging.disable(logging.CRITICAL)
        try:
            _edit_impl(
                note_id=source.id,
                content="引用 [[同名词条]]",
                content_file=None,
                title=None,
                tags=None,
                note_type=None,
                source=None,
                output_format="json",
            )
        finally:
            logging.disable(logging.NOTSET)

        data = json.loads(capsys.readouterr().out)
        assert data["note"]["links"] == [perm.id]
        assert "warnings" in data
        assert "Ambiguous links" in data["warnings"]
        assert "ambiguous_links" in data
        assert len(data["ambiguous_links"]) == 1
        assert perm.id in data["ambiguous_links"][0]
