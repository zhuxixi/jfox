"""Issue #536 单元测试：只读护栏、卸载保源、0o555 只读目录与备份排除 .mounts (A5)。"""

from __future__ import annotations

import os
import stat
import tarfile
from datetime import datetime
from pathlib import Path

import pytest

from jfox import note as note_module
from jfox.backup.manager import BackupManager
from jfox.bm25_index import BM25Index
from jfox.config import use_kb
from jfox.global_config import GlobalConfigManager, KnowledgeBaseEntry
from jfox.kb_manager import KnowledgeBaseManager
from jfox.models import Note, NoteType
from jfox.mount.guard import ReadOnlyKnowledgeBaseError
from jfox.mount.sync import execute_mount_sync


def _make_mounted_env(tmp_path: Path, monkeypatch):
    cfg_file = tmp_path / "zk_config.json"
    kb_root = tmp_path / "kbs"
    default_dir = kb_root / "default"
    (default_dir / "notes" / "permanent").mkdir(parents=True)
    ext_dir = tmp_path / "external_source"
    (ext_dir / "shared").mkdir(parents=True)

    note_file = ext_dir / "shared" / "20261222000001-readonly.md"
    note_file.write_text(
        "---\nid: '20261222000001'\ntitle: External Note\ntype: permanent\ntags: []\n---\n\n# External Note\n\nBody\n",
        encoding="utf-8",
    )

    mgr = GlobalConfigManager(config_path=cfg_file)
    mgr.get_config().knowledge_bases["default"].path = str(default_dir)
    mgr._save()
    entry = KnowledgeBaseEntry(
        name="peer",
        path=str(ext_dir),
        created="2026-12-22",
        readonly=True,
        mount_type="dir",
    )
    mgr.add_mounted_kb(entry)

    kb_mgr = KnowledgeBaseManager(config_manager=mgr)
    monkeypatch.setattr("jfox.global_config.DEFAULT_KB_PATH", kb_root)
    monkeypatch.setattr("jfox.kb_manager.DEFAULT_KB_PATH", kb_root)
    monkeypatch.setattr("jfox.kb_manager.get_kb_manager", lambda: kb_mgr)
    monkeypatch.setattr("jfox.global_config.get_global_config_manager", lambda: mgr)
    return mgr, kb_mgr, kb_root, ext_dir, entry, note_file


def test_storage_write_operations_blocked_on_readonly_mount(tmp_path, monkeypatch):
    _, _, _, _, _, _ = _make_mounted_env(tmp_path, monkeypatch)
    dummy = Note(
        id="20261222000099",
        title="Illegal Write",
        content="nope",
        type=NoteType.PERMANENT,
        created=datetime(2026, 12, 22),
        updated=datetime(2026, 12, 22),
    )

    with use_kb("peer"):
        with pytest.raises(ReadOnlyKnowledgeBaseError):
            note_module.save_note(dummy)
        with pytest.raises(ReadOnlyKnowledgeBaseError):
            note_module.update_note(dummy)
        with pytest.raises(ReadOnlyKnowledgeBaseError):
            note_module.delete_note("20261222000001")
        with pytest.raises(ReadOnlyKnowledgeBaseError):
            note_module.archive_note("20261222000001")
        with pytest.raises(ReadOnlyKnowledgeBaseError):
            note_module.unarchive_note("20261222000001")


def test_kb_manager_switch_rejected_and_remove_never_deletes_external_source(tmp_path, monkeypatch):
    _, kb_mgr, kb_root, ext_dir, _, note_file = _make_mounted_env(tmp_path, monkeypatch)

    ok_sw, msg_sw = kb_mgr.switch("peer")
    assert ok_sw is False
    assert "read-only" in msg_sw

    # 建一点本机缓存，验证 remove 清理缓存但绝不删除外部源目录（即使 delete_data=True）
    cache_dir = kb_root / ".mounts" / "peer" / ".zk"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "dummy.txt").write_text("cached", encoding="utf-8")

    ok_rm, _ = kb_mgr.remove("peer", delete_data=True)
    assert ok_rm is True
    assert not (kb_root / ".mounts" / "peer").exists()
    assert ext_dir.is_dir()
    assert note_file.is_file()


def test_readonly_filesystem_source_dir_syncs_without_writes(tmp_path):
    """源目录设为只读权限（0o555/0o444）时，sync 零写入尝试且成功。"""
    ext_dir = tmp_path / "ro_src"
    kb_root = tmp_path / "zk_root"
    (ext_dir / "shared").mkdir(parents=True)
    note_file = ext_dir / "shared" / "20261222000001-ro.md"
    note_file.write_text(
        "---\nid: '20261222000001'\ntitle: RO Note\ntype: permanent\ntags: []\n---\n\n# RO Note\n\nContent\n",
        encoding="utf-8",
    )

    if os.name != "nt":
        note_file.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        (ext_dir / "shared").chmod(0o555)
        ext_dir.chmod(0o555)

    try:
        entry = KnowledgeBaseEntry(
            name="ro_peer",
            path=str(ext_dir),
            created="2026-12-22",
            readonly=True,
            mount_type="dir",
        )
        bm25 = BM25Index(index_dir=kb_root / ".mounts" / "ro_peer" / ".zk")
        rep = execute_mount_sync(
            entry,
            no_pull=True,
            kb_root=kb_root,
            bm25_index=bm25,
            embed_available_fn=lambda: False,
        )
        assert rep.added == 1
        assert rep.semantic_skipped is True
        assert not (ext_dir / ".zk").exists()
    finally:
        if os.name != "nt":
            ext_dir.chmod(0o755)
            (ext_dir / "shared").chmod(0o755)
            note_file.chmod(0o644)


def test_backup_excludes_mounts_cache_directory(tmp_path):
    kb_root = tmp_path / "zettelkasten"
    (kb_root / "default" / "notes" / "permanent").mkdir(parents=True)
    (kb_root / "default" / "notes" / "permanent" / "a.md").write_text("mine", encoding="utf-8")
    (kb_root / ".mounts" / "peer" / "repo").mkdir(parents=True)
    (kb_root / ".mounts" / "peer" / "repo" / "big.md").write_text("external", encoding="utf-8")
    cfg_path = tmp_path / "zk_config.json"
    cfg_path.write_text("{}", encoding="utf-8")

    bm = BackupManager(
        backup_root=tmp_path / "backups",
        kb_root=kb_root,
        config_path=cfg_path,
    )
    archive = bm.backup()
    with tarfile.open(archive, "r:gz") as tar:
        names = tar.getnames()
    assert any("default/notes/permanent/a.md" in n for n in names)
    assert not any(".mounts" in n for n in names)
