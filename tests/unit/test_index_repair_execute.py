"""execute_repair 编排单测（#387：依赖注入 fake，验证顺序、调用次数、失败聚合）。"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from jfox.indexer import RepairPlan, execute_repair


class FakeVectorStore:
    def __init__(self):
        self.deleted = []
        self.upserted = []
        self.delete_ok = True
        self.fail_ids = set()

    def delete_notes_batch(self, ids):
        self.deleted.append(list(ids))
        return self.delete_ok

    def add_or_update_note(self, note):
        if note.id in self.fail_ids:
            raise RuntimeError(f"encode failed for {note.id}")
        self.upserted.append(note)
        return True


class FakeBM25:
    def __init__(self):
        self.added = []
        self.removed = []
        self.add_ok = True
        self.remove_ok = True

    def add_documents_batch(self, docs):
        self.added.append(list(docs))
        return self.add_ok

    def remove_documents_batch(self, ids):
        self.removed.append(list(ids))
        return self.remove_ok


def _note(nid, title="t", content="c", ntype="permanent"):
    return SimpleNamespace(id=nid, title=title, content=content, type=SimpleNamespace(value=ntype))


@pytest.fixture
def patched_note_loader(monkeypatch):
    """让 find_note_file / load_note 不碰磁盘；missing id 一律能找到。"""
    calls = {"find": [], "load": []}

    def fake_find(cfg, nid):
        calls["find"].append(nid)
        return f"/fake/{nid}.md" if not nid.startswith("nofile-") else None

    def fake_load(path):
        calls["load"].append(path)
        nid = path.rsplit("/", 1)[-1].replace(".md", "")
        return _note(nid, title=f"title-{nid}", content=f"body-{nid}")

    monkeypatch.setattr("jfox.note.NoteManager.find_note_file", staticmethod(fake_find))
    monkeypatch.setattr("jfox.note.NoteManager.load_note", staticmethod(fake_load))
    return calls


class TestExecuteRepair:
    def test_noop_zero_writes_zero_model(self, patched_note_loader):
        vs, bm = FakeVectorStore(), FakeBM25()
        plan = RepairPlan(noop=True)
        report = execute_repair(plan, vs, bm, config=SimpleNamespace())

        assert report.noop is True and report.bm25_saved is True
        assert vs.deleted == [] and vs.upserted == []
        assert bm.added == [] and bm.removed == []
        assert patched_note_loader["find"] == []

    def test_noop_still_carries_passthrough_fields(self):
        vs, bm = FakeVectorStore(), FakeBM25()
        plan = RepairPlan(noop=True, duplicate_ids=[{"id": "d"}], unreadable_files=["u.md"])
        report = execute_repair(plan, vs, bm, config=SimpleNamespace())
        assert report.duplicate_ids == [{"id": "d"}]
        assert report.unreadable_files == ["u.md"]

    def test_orphan_removal_does_not_call_encode(self, monkeypatch, patched_note_loader):
        """A3：orphan 路径纯 ID 删除，backend.encode 必须零调用。"""
        encode = MagicMock()
        monkeypatch.setattr(
            "jfox.embedding_backend.get_backend", lambda: SimpleNamespace(encode=encode)
        )

        vs, bm = FakeVectorStore(), FakeBM25()
        plan = RepairPlan(to_remove=["x", "y"])
        report = execute_repair(plan, vs, bm, config=SimpleNamespace())

        assert report.removed == ["x", "y"]
        assert vs.deleted == [["x", "y"]]
        assert bm.removed == [["x", "y"]]
        assert report.bm25_removed == 2
        assert report.repaired == []
        encode.assert_not_called()

    def test_missing_reindexed_and_bm25_added_once(self, patched_note_loader):
        vs, bm = FakeVectorStore(), FakeBM25()
        plan = RepairPlan(to_index=["a", "b"])
        report = execute_repair(plan, vs, bm, config=SimpleNamespace())

        assert report.repaired == ["a", "b"]
        assert [n.id for n in vs.upserted] == ["a", "b"]
        assert len(bm.added) == 1  # 一次批量
        assert bm.added[0] == [
            ("a", "title-a body-a", "permanent"),
            ("b", "title-b body-b", "permanent"),
        ]
        assert report.bm25_added == 2

    def test_mixed_removes_before_indexes(self, patched_note_loader):
        vs, bm = FakeVectorStore(), FakeBM25()
        order = []
        vs.delete_notes_batch = lambda ids: order.append("vector_del") or True
        bm.remove_documents_batch = lambda ids: order.append("bm25_rm") or True
        bm.add_documents_batch = lambda docs: order.append("bm25_add") or True

        plan = RepairPlan(to_index=["a"], to_remove=["x"])
        execute_repair(plan, vs, bm, config=SimpleNamespace())

        assert order == ["vector_del", "bm25_rm", "bm25_add"]

    def test_file_not_found_goes_to_failed_and_continues(self, patched_note_loader):
        vs, bm = FakeVectorStore(), FakeBM25()
        plan = RepairPlan(to_index=["nofile-a", "b"])
        report = execute_repair(plan, vs, bm, config=SimpleNamespace())

        assert report.repaired == ["b"]
        assert report.failed == [{"id": "nofile-a", "stage": "index", "error": "file not found"}]
        assert len(bm.added) == 1 and bm.added[0][0][0] == "b"

    def test_encode_failure_goes_to_failed_and_continues(self, patched_note_loader):
        vs, bm = FakeVectorStore(), FakeBM25()
        vs.fail_ids = {"a"}
        plan = RepairPlan(to_index=["a", "b"])
        report = execute_repair(plan, vs, bm, config=SimpleNamespace())

        assert report.repaired == ["b"]
        assert report.failed[0]["id"] == "a"
        assert report.failed[0]["stage"] == "index"
        assert "encode failed" in report.failed[0]["error"]

    def test_store_delete_failure_marks_whole_lot_failed(self, patched_note_loader):
        vs, bm = FakeVectorStore(), FakeBM25()
        vs.delete_ok = False
        plan = RepairPlan(to_remove=["x", "y"])
        report = execute_repair(plan, vs, bm, config=SimpleNamespace())

        assert report.removed == []
        assert report.failed == [
            {"id": None, "stage": "vector_remove", "error": "vector delete failed for 2 id(s)"}
        ]
        # 向量删失败时 BM25 仍同步删，避免幽灵关键词结果
        assert bm.removed == [["x", "y"]]

    def test_bm25_add_failure_keeps_store_fixes(self, patched_note_loader):
        vs, bm = FakeVectorStore(), FakeBM25()
        bm.add_ok = False
        plan = RepairPlan(to_index=["a"])
        report = execute_repair(plan, vs, bm, config=SimpleNamespace())

        assert report.repaired == ["a"]
        assert report.bm25_saved is False
        assert report.failed == [{"id": None, "stage": "bm25_add", "error": "BM25 add failed"}]

    def test_bm25_remove_failure_marks_not_saved(self, patched_note_loader):
        vs, bm = FakeVectorStore(), FakeBM25()
        bm.remove_ok = False
        plan = RepairPlan(to_remove=["x"])
        report = execute_repair(plan, vs, bm, config=SimpleNamespace())

        assert report.removed == ["x"]
        assert report.bm25_saved is False
        assert report.failed == [
            {"id": None, "stage": "bm25_remove", "error": "BM25 remove failed"}
        ]

    def test_skipped_passthrough_when_not_noop(self):
        vs, bm = FakeVectorStore(), FakeBM25()
        plan = RepairPlan(to_remove=["x"], skipped_no_embedding=["a", "b"])
        report = execute_repair(plan, vs, bm, config=SimpleNamespace())
        assert report.skipped_no_embedding == ["a", "b"]
        assert report.removed == ["x"]
