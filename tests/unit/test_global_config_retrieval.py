"""Issue #534 单元测试：GlobalConfigManager 的 SearchConfig 与 searchable 字段 (A5)。"""

from __future__ import annotations

import json

from jfox.global_config import GlobalConfig, GlobalConfigManager, KnowledgeBaseEntry, SearchConfig


def test_kb_entry_flag_backward_compatible_and_sanitized():
    old_entry = KnowledgeBaseEntry.from_dict("default", {"path": "/tmp/default"})
    assert old_entry.searchable is True

    explicit_false = KnowledgeBaseEntry.from_dict(
        "test_tmp", {"path": "/tmp/test", "searchable": False}
    )
    assert explicit_false.searchable is False

    # 非 bool 脏值回落 True
    dirty = KnowledgeBaseEntry.from_dict("dirty", {"path": "/tmp/d", "searchable": "false"})
    assert dirty.searchable is True


def test_retrieval_scope_config_sanitization():
    assert SearchConfig().default_scope == "default"
    assert SearchConfig(default_scope=" ALL ").default_scope == "all"
    assert SearchConfig(default_scope=[" default ", "private", "default", ""]).default_scope == [
        "default",
        "private",
    ]
    # 非法输入全部回落 "default"
    assert SearchConfig(default_scope="invalid_mode").default_scope == "default"
    assert SearchConfig(default_scope=[]).default_scope == "default"
    assert SearchConfig(default_scope=[123]).default_scope == "default"  # type: ignore[list-item]
    assert SearchConfig.from_dict("not-a-dict").default_scope == "default"  # type: ignore[arg-type]


def test_global_config_round_trip_and_manager_helpers(tmp_path):
    cfg_file = tmp_path / "zk_config.json"
    # 模拟旧版无 search / searchable 字段的配置
    raw = {
        "default": "default",
        "knowledge_bases": {
            "default": {
                "name": "default",
                "path": str(tmp_path / "default"),
                "created": "2026-01-01",
            },
            "private": {
                "name": "private",
                "path": str(tmp_path / "private"),
                "created": "2026-01-01",
            },
            "test_old": {
                "name": "test_old",
                "path": str(tmp_path / "test_old"),
                "created": "2026-01-01",
            },
        },
    }
    cfg_file.write_text(json.dumps(raw), encoding="utf-8")

    mgr = GlobalConfigManager(config_path=cfg_file)
    assert mgr.get_search_config().default_scope == "default"
    assert all(entry.searchable is True for entry in mgr.list_knowledge_bases())

    assert mgr.update_search_config(default_scope="all") is True
    assert mgr.set_kb_searchable("test_old", False) is True
    assert mgr.set_kb_searchable("nonexistent", False) is False

    reloaded = GlobalConfigManager(config_path=cfg_file)
    assert reloaded.get_search_config().default_scope == "all"
    kbs = reloaded.get_config().knowledge_bases
    assert kbs["default"].searchable is True
    assert kbs["private"].searchable is True
    assert kbs["test_old"].searchable is False

    # GlobalConfig.from_dict 非 dict 容错不崩溃
    assert GlobalConfig.from_dict("corrupt").search.default_scope == "default"
