"""#702 A1：git_sync 全局配置默认关闭、防御式解析与前向兼容单元测试。"""

from __future__ import annotations

import json

import pytest

from jfox.global_config import (
    GitSyncConfig,
    GitSyncRepoConfig,
    GlobalConfig,
    GlobalConfigManager,
    MountAutoSyncConfig,
    MountSyncOverride,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_git_sync_defaults_disabled_and_zero_credentials():
    cfg = GitSyncConfig()
    assert cfg.enabled is False
    assert cfg.tick_seconds == 60
    assert cfg.repos == {}
    assert cfg.mount_sync.enabled is False
    assert cfg.mount_sync.interval_minutes == 15
    assert cfg.mount_sync.include_local_mounts is False
    assert cfg.mount_sync.overrides == {}

    dumped = cfg.to_dict()
    for secret_key in ("token", "password", "secret", "credentials", "ssh_key"):
        assert secret_key not in dumped

    repo_dumped = GitSyncRepoConfig().to_dict()
    for secret_key in ("token", "password", "secret", "credentials", "ssh_key"):
        assert secret_key not in repo_dumped


def test_git_sync_roundtrip_and_unknown_keys_preserved(tmp_path):
    cfg_path = tmp_path / "zk_config.json"
    raw = {
        "default": "work",
        "knowledge_bases": {
            "work": {"path": str(tmp_path / "work"), "created": "2026-01-01T00:00:00"}
        },
        "git_sync": {
            "enabled": True,
            "tick_seconds": 45,
            "future_flag": "keep-me",
            "repos": {
                "work": {
                    "enabled": True,
                    "interval_minutes": 10,
                    "debounce_seconds": 120,
                    "remote": "upstream",
                    "branch": "main",
                    "allowed_paths": ["notes", "README.md", "./notes/"],
                    "max_file_size_mb": 8,
                    "commit_message_prefix": "sync: notes",
                }
            },
            "mount_sync": {
                "enabled": True,
                "interval_minutes": 20,
                "include_local_mounts": True,
                "overrides": {
                    "laptop": {"enabled": True, "pull": True},
                    "team": {"enabled": False, "pull": None},
                },
            },
        },
    }
    cfg_path.write_text(json.dumps(raw), encoding="utf-8")

    mgr = GlobalConfigManager(config_path=cfg_path)
    gs = mgr.get_git_sync_config()

    assert gs.enabled is True
    assert gs.tick_seconds == 45
    assert gs.repos["work"].interval_minutes == 10
    assert gs.repos["work"].debounce_seconds == 120
    assert gs.repos["work"].remote == "upstream"
    assert gs.repos["work"].branch == "main"
    assert gs.repos["work"].allowed_paths == ["notes", "README.md"]
    assert gs.repos["work"].max_file_size_mb == 8
    assert gs.mount_sync.enabled is True
    assert gs.mount_sync.interval_minutes == 20
    assert gs.mount_sync.include_local_mounts is True
    assert gs.mount_sync.overrides["laptop"] == MountSyncOverride(enabled=True, pull=True)
    assert gs.mount_sync.overrides["team"] == MountSyncOverride(enabled=False, pull=None)

    assert mgr.update_git_sync_config(tick_seconds=90) is True
    reloaded = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert reloaded["git_sync"]["tick_seconds"] == 90
    assert reloaded["git_sync"]["future_flag"] == "keep-me"
    assert reloaded["git_sync"]["repos"]["work"]["remote"] == "upstream"


def test_git_sync_malformed_values_clamped_without_wiping_registry(tmp_path):
    cfg_path = tmp_path / "zk_config.json"
    raw = {
        "default": "work",
        "knowledge_bases": {
            "work": {"path": str(tmp_path / "work"), "created": "2026-01-01T00:00:00"}
        },
        "git_sync": {
            "enabled": "false",
            "tick_seconds": 3,
            "repos": {
                "work": {
                    "interval_minutes": -5,
                    "debounce_seconds": -1,
                    "allowed_paths": ["..", "/etc/passwd", "."],
                    "max_file_size_mb": 0,
                }
            },
            "mount_sync": {
                "enabled": "no",
                "interval_minutes": "bad",
                "overrides": {"m1": False},
            },
        },
    }
    cfg_path.write_text(json.dumps(raw), encoding="utf-8")

    mgr = GlobalConfigManager(config_path=cfg_path)
    gcfg = mgr.get_config()

    assert gcfg.default == "work"
    assert "work" in gcfg.knowledge_bases
    assert gcfg.git_sync.enabled is False
    assert gcfg.git_sync.tick_seconds == 15
    repo = gcfg.git_sync.repos["work"]
    assert repo.interval_minutes == 15
    assert repo.debounce_seconds == 300
    assert repo.allowed_paths == ["notes"]
    assert repo.max_file_size_mb == 5
    assert gcfg.git_sync.mount_sync == MountAutoSyncConfig(
        enabled=False,
        interval_minutes=15,
        include_local_mounts=False,
        overrides={"m1": MountSyncOverride(enabled=False, pull=None)},
    )


def test_legacy_config_without_git_sync_section_loads_cleanly():
    cfg = GlobalConfig.from_dict({"default": "default", "knowledge_bases": {}})
    assert cfg.git_sync == GitSyncConfig()
