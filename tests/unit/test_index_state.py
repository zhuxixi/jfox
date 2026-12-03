"""#539 index_state 状态文件读写单测（.zk/index_state.json）。"""

import json
from datetime import datetime
from pathlib import Path

from jfox.index_state import (
    build_rebuild_state,
    build_repair_state,
    load_index_state,
    merge_repair_state,
    save_index_state,
)


class _CfgStub:
    """仅提供 zk_dir 属性的最小配置桩（鸭子类型）。"""

    def __init__(self, root: Path):
        self.zk_dir = root / ".zk"


def test_load_missing_returns_none(tmp_path):
    assert load_index_state(_CfgStub(tmp_path)) is None


def test_load_corrupt_json_returns_none(tmp_path):
    cfg = _CfgStub(tmp_path)
    cfg.zk_dir.mkdir(parents=True)
    (cfg.zk_dir / "index_state.json").write_text("{broken", encoding="utf-8")
    assert load_index_state(cfg) is None


def test_load_non_dict_returns_none(tmp_path):
    cfg = _CfgStub(tmp_path)
    cfg.zk_dir.mkdir(parents=True)
    (cfg.zk_dir / "index_state.json").write_text("[1, 2]", encoding="utf-8")
    assert load_index_state(cfg) is None


def test_save_then_load_roundtrip(tmp_path):
    cfg = _CfgStub(tmp_path)
    state = build_rebuild_state(semantic=False, notes=3, now=datetime(2026, 10, 9, 21, 0, 0))
    assert save_index_state(state, cfg) is True
    assert load_index_state(cfg) == state


def test_save_atomic_leaves_no_temp_files(tmp_path):
    cfg = _CfgStub(tmp_path)
    save_index_state(build_rebuild_state(semantic=True, notes=1), cfg)
    assert [p for p in cfg.zk_dir.iterdir() if p.suffix == ".tmp"] == []
    assert (
        json.loads((cfg.zk_dir / "index_state.json").read_text(encoding="utf-8"))["semantic"]
        is True
    )


def test_build_rebuild_state_shape():
    s = build_rebuild_state(semantic=True, notes=9, now=datetime(2026, 10, 9, 8, 0, 0))
    assert s == {"last_rebuild": "2026-10-09T08:00:00", "semantic": True, "notes": 9}


def test_build_repair_state_fields():
    from datetime import datetime as _dt

    frag = build_repair_state(repaired=3, removed=2, now=_dt(2026, 12, 2, 12, 0, 0))
    assert frag == {"last_repair": "2026-12-02T12:00:00", "repaired": 3, "removed": 2}


def test_merge_repair_state_keeps_last_rebuild():
    existing = {"last_rebuild": "2026-10-01T00:00:00", "semantic": True, "notes": 10}
    frag = {"last_repair": "2026-12-02T12:00:00", "repaired": 3, "removed": 0}
    merged = merge_repair_state(existing, frag)
    assert merged["last_rebuild"] == "2026-10-01T00:00:00"
    assert merged["semantic"] is True
    assert merged["last_repair"] == "2026-12-02T12:00:00"
    assert merged["repaired"] == 3


def test_merge_repair_state_does_not_mutate_inputs():
    existing = {"last_rebuild": "x"}
    frag = {"last_repair": "y", "repaired": 1, "removed": 0}
    merged = merge_repair_state(existing, frag)
    assert merged is not existing
    assert existing == {"last_rebuild": "x"}
    assert frag == {"last_repair": "y", "repaired": 1, "removed": 0}


def test_merge_repair_state_handles_none_existing():
    frag = {"last_repair": "y", "repaired": 1, "removed": 0}
    assert merge_repair_state(None, frag) == frag


def test_merge_repair_state_handles_non_dict_existing():
    frag = {"last_repair": "y", "repaired": 1, "removed": 0}
    assert merge_repair_state([1, 2], frag) == frag
