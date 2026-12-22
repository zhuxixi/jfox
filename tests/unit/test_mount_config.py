"""Issue #536 单元测试：挂载注册表兼容与 ZKConfig.for_entry 路径分离 (A2)。"""

from __future__ import annotations

import json

from jfox.config import ZKConfig, config, use_kb
from jfox.global_config import GlobalConfigManager, KnowledgeBaseEntry


def test_entry_backward_compatibility_and_mount_round_trip(tmp_path):
    cfg_file = tmp_path / "zk_config.json"
    old_data = {
        "default": "default",
        "knowledge_bases": {
            "default": {
                "name": "default",
                "path": str(tmp_path / "default"),
                "created": "2026-01-01",
            }
        },
    }
    cfg_file.write_text(json.dumps(old_data), encoding="utf-8")

    mgr = GlobalConfigManager(config_path=cfg_file)
    default_entry = mgr.get_kb_entry("default")
    assert default_entry is not None
    assert default_entry.readonly is False
    assert "readonly" not in default_entry.to_dict()

    mount_dir = tmp_path / "external_peer"
    mount_dir.mkdir()
    mounted = KnowledgeBaseEntry(
        name="laptop",
        path=str(mount_dir),
        created="2026-12-22T10:00:00",
        readonly=True,
        mount_type="git",
        mount_source="git@github.com:demo/laptop-kb.git",
        mount_branch="main",
        mount_include=["shared/**"],
        mount_exclude=["hosts/desktop/**"],
        owner="laptop",
    )
    assert mgr.add_mounted_kb(mounted) is True
    # 拒绝把只读挂载库设为默认库
    assert mgr.set_default("laptop") is False

    reloaded = GlobalConfigManager(config_path=cfg_file)
    got = reloaded.get_kb_entry("laptop")
    assert got is not None
    assert got.readonly is True
    assert got.mount_type == "git"
    assert got.mount_include == ["shared/**"]
    assert got.mount_exclude == ["hosts/desktop/**"]
    assert got.owner == "laptop"


def test_zkconfig_for_entry_separates_source_and_cache_dirs(tmp_path):
    kb_root = tmp_path / "zk_root"
    ext_with_notes = tmp_path / "ext_a"
    (ext_with_notes / "notes").mkdir(parents=True)
    ext_custom_layout = tmp_path / "ext_b"
    (ext_custom_layout / "shared").mkdir(parents=True)

    e_a = KnowledgeBaseEntry(
        name="peer_a",
        path=str(ext_with_notes),
        created="2026-12-22",
        readonly=True,
        mount_type="git",
        mount_exclude=["hosts/desktop/**"],
    )
    cfg_a = ZKConfig.for_entry(e_a, kb_root=kb_root)
    assert cfg_a.readonly is True
    assert cfg_a.base_dir == ext_with_notes
    assert cfg_a.notes_dir == ext_with_notes / "notes"
    assert cfg_a.zk_dir == kb_root / ".mounts" / "peer_a" / ".zk"
    assert cfg_a.chroma_dir == kb_root / ".mounts" / "peer_a" / ".zk" / "chroma_db"
    assert cfg_a.exclude_patterns == ("hosts/desktop/**",)

    # ensure_dirs 只建本机缓存，绝不触碰外部源目录
    cfg_a.ensure_dirs()
    assert cfg_a.zk_dir.is_dir()
    assert not (ext_with_notes / ".zk").exists()

    e_b = KnowledgeBaseEntry(
        name="peer_b",
        path=str(ext_custom_layout),
        created="2026-12-22",
        readonly=True,
        mount_type="dir",
    )
    cfg_b = ZKConfig.for_entry(e_b, kb_root=kb_root)
    assert cfg_b.notes_dir == ext_custom_layout


def test_use_kb_sets_and_restores_readonly_flags(tmp_path, monkeypatch):
    cfg_file = tmp_path / "zk_config.json"
    kb_root = tmp_path / "kbs"
    ext_dir = tmp_path / "ext_repo"
    ext_dir.mkdir(parents=True)

    mgr = GlobalConfigManager(config_path=cfg_file)
    mgr.add_mounted_kb(
        KnowledgeBaseEntry(
            name="peer",
            path=str(ext_dir),
            created="2026-12-22",
            readonly=True,
            mount_type="dir",
            mount_exclude=["hosts/desktop/**"],
        )
    )
    monkeypatch.setattr("jfox.global_config.DEFAULT_KB_PATH", kb_root)
    monkeypatch.setattr(
        "jfox.kb_manager.get_kb_manager",
        lambda: type("M", (), {"config_manager": mgr})(),
    )

    assert config.readonly is False
    with use_kb("peer"):
        assert config.readonly is True
        assert config.zk_dir == kb_root / ".mounts" / "peer" / ".zk"
        assert config.exclude_patterns == ("hosts/desktop/**",)
    assert config.readonly is False
    assert config.exclude_patterns == ()
