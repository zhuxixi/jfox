"""plan_repair 纯函数单测（#387：verify 差集 → 修复计划分类）。"""

import pytest

from jfox.indexer import RepairPlan, plan_repair  # noqa: F401 — 验证 RepairPlan 可导出


def _verify(missing=None, orphaned=None, **extra):
    base = {
        "total_files": 3,
        "valid_files": 3,
        "unique_ids": 3,
        "total_indexed": 3,
        "unreadable_files": [],
        "duplicate_ids": [],
        "missing_from_index": list(missing or []),
        "orphaned_in_index": list(orphaned or []),
        "healthy": not missing and not orphaned,
        "checked": "vector_store",
    }
    base.update(extra)
    return base


class TestPlanRepair:
    def test_missing_only_when_encode_available(self):
        plan = plan_repair(_verify(missing=["a", "b"]), embedding_available=True)
        assert plan.to_index == ["a", "b"]
        assert plan.to_remove == []
        assert plan.skipped_no_embedding == []
        assert plan.noop is False

    def test_orphaned_only(self):
        plan = plan_repair(_verify(orphaned=["x"]), embedding_available=True)
        assert plan.to_index == []
        assert plan.to_remove == ["x"]
        assert plan.noop is False

    def test_mixed(self):
        plan = plan_repair(_verify(missing=["a"], orphaned=["x"]), embedding_available=True)
        assert plan.to_index == ["a"]
        assert plan.to_remove == ["x"]
        assert plan.noop is False

    def test_empty_diff_is_noop(self):
        plan = plan_repair(_verify(), embedding_available=True)
        assert plan.noop is True
        assert plan.to_index == [] and plan.to_remove == []

    def test_no_encode_moves_missing_to_skipped(self):
        plan = plan_repair(_verify(missing=["a", "b"]), embedding_available=False)
        assert plan.to_index == []
        assert plan.skipped_no_embedding == ["a", "b"]
        assert plan.noop is False  # 有 skipped 不算 noop

    def test_no_encode_still_removes_orphans(self):
        plan = plan_repair(_verify(missing=["a"], orphaned=["x"]), embedding_available=False)
        assert plan.to_remove == ["x"]
        assert plan.skipped_no_embedding == ["a"]

    def test_no_encode_orphan_zero_is_not_noop(self):
        """本机真实形态：无编码能力 + orphan=0 + missing 非空 → 不得判 noop（R2-G1）。"""
        plan = plan_repair(_verify(missing=["a"]), embedding_available=False)
        assert plan.noop is False

    def test_error_raises_value_error(self):
        with pytest.raises(ValueError, match="Notes directory not found"):
            plan_repair({"error": "Notes directory not found"}, embedding_available=True)

    def test_duplicate_and_unreadable_pass_through(self):
        """钉住 D5 实际行为：verify 不把 duplicate 排除出差集，重复 id 在 missing 时按普通 missing 索引。"""
        dup = [{"id": "d1", "files": ["p1", "p2"]}]
        plan = plan_repair(
            _verify(missing=["a", "d1"], duplicate_ids=dup, unreadable_files=["u.md"]),
            embedding_available=True,
        )
        assert plan.to_index == ["a", "d1"]  # 重复 id 照常进修复（取 find_note_file 首个文件）
        assert plan.duplicate_ids == dup  # 仍原样透传供用户自行解决
        assert plan.unreadable_files == ["u.md"]
        assert "u.md" not in plan.to_index

    def test_missing_keys_default_to_empty(self):
        plan = plan_repair({"missing_from_index": ["a"]}, embedding_available=True)
        assert plan.to_remove == []
        assert plan.duplicate_ids == []
        assert plan.unreadable_files == []

    def test_archived_note_id_stays_in_missing_not_orphan(self):
        """D4：archived 是 frontmatter 软删除，文件仍在；其 id 出现在 missing 时按普通 missing 处理。"""
        plan = plan_repair(_verify(missing=["archived-1"]), embedding_available=True)
        assert plan.to_index == ["archived-1"]
        assert plan.to_remove == []

    @pytest.mark.parametrize(
        "message",
        [
            # 显式 id：param 值里的 "vector" 会命中 conftest 的 nodeid 子串过滤，
            # 被自动标成 embedding 后在 Fast CI（-m "not embedding and not slow"）里 deselect。
            pytest.param(
                "Notes directory read failed: [Errno 13] Permission denied: '/notes'",
                id="dir-read-failure",
            ),
            pytest.param(
                "Note file read failed: [Errno 13] Permission denied: '/notes/a.md'",
                id="file-read-failure",
            ),
            pytest.param("Vector store read failed: chroma boom", id="store-read-failure"),
        ],
    )
    def test_verify_read_failure_messages_propagate(self, message):
        with pytest.raises(ValueError) as excinfo:
            plan_repair({"error": message}, embedding_available=True)
        assert str(excinfo.value) == message
