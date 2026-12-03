# Index Repair 实现计划（#387）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Work from:** `/home/elling/git-repo/github/jfox/.pi/worktrees/issue-387-index-repair`（所有路径基于此 worktree，禁碰 main checkout）

**Goal:** 新增 `jfox index repair`——按 `verify_index()` 的向量差集只修漏索引 / 孤儿，BM25 变更批量提交（修 N 条只触发 1 次重建 + 1 次落盘），无编码能力时只清孤儿不动既有向量行。

**Architecture:** 四个纯函数（`plan_repair` / `build_repair_state` / `merge_repair_state` / `RepairReport.to_dict`）+ 依赖注入的编排函数 `execute_repair` + 两个对称批量 API（`BM25Index.remove_documents_batch` / `VectorStore.delete_notes_batch`）+ CLI 接线。所有失败路径 `success:false` 必带非空顶层 `error`。

**Tech Stack:** Python 3.10+ stdlib（dataclasses）、Typer CLI、pytest（unit / integration in-process `runner.invoke`）、mock（`MagicMock` / fake collection）。

**Spec:** `docs/superpowers/specs/2026-12-01-index-repair-incremental-design.md`（验收矩阵 A1–A16 / U1–U2 见其 §8）

## Global Constraints

- 测试命令统一 `uv run --extra dev --extra embed pytest …`（裸 `uv run` 会反向重同步环境）。
- 语义探针相关测试必须 `patch("jfox.embedding_backend.is_embedding_service_available", return_value=…)` 钉住（防本机 daemon 环境分歧）。
- 纯函数硬约束：`plan_repair` / `build_repair_state` / `merge_repair_state` / `to_dict` 不读磁盘、不碰索引、不加载模型、不取全局单例；`execute_repair` 的 `vector_store` / `bm25_index` / `config` 必须经参数注入。实现不得把已拆分的纯逻辑重新耦合回 IO 函数。
- BM25 喂入拼接固定 `f"{note.title} {note.content}"`（空格，对齐 `note.py:187/766`、`performance.py:277`）；向量侧沿用 `add_note()` 内部的换行拼接，不改。
- `success:false` 必带非空顶层 `error`；`success:true` 不含 `error` 键。
- 任何 BM25 批量写都必须走既有 `_save()`（含乐观并发控制），禁止直写文件。
- 新建测试文件名与测试函数名**不得含** `vector` / `embedding` / `semantic` / `batch` / `search` / `suggest` / `query` / `bulk` / `large` / `many`——`tests/conftest.py:296-311` 按 nodeid（路径 + 类名 + 函数名）自动打 `embedding` / `slow` / `bulk` 标记，Fast CI 的 `-m "not embedding and not slow"` 会直接跳过它们（已验证：`test_bm25_batch.py` 在该过滤下 12 个全部 deselected）。用 `encode` / `store` / `lot` / `many` 等替代。既有文件 `test_bm25_batch.py` 只作回归运行、不改名。
- Python 行宽 100（black/ruff）；改动 md 过 `npx --yes markdownlint-cli2`；`git add` 按文件 stage，禁止 `git add -A`；commit message 英文 conventional 格式。
- 不碰 `Indexer.index_all()` / `index_note()` / `rebuild` / `rebuild-bm25` 的现有行为；不碰 `find_note_file()`。

---

### Task 1: `BM25Index.remove_documents_batch()` + 单测 [A4, A5]

**Files:**

- Modify: `jfox/bm25_index.py`（在 `add_documents_batch()` 之后、`search()` 之前插入）
- Test: `tests/unit/test_bm25_remove_lot.py`（新建）

**Interfaces:**

- Consumes: `self._mem_lock`、`self.documents` / `doc_ids` / `doc_types` / `doc_mapping` / `bm25` / `_pending_ops` / `needs_rebuild` / `_loaded_write_version`、`_rebuild_index()`、`_save()`
- Produces: `remove_documents_batch(self, note_ids: List[str]) -> bool`——`True` 已落盘；`False` 未落盘且已回滚。空列表或全部 id 不存在 → `True` 且零 rebuild / 零 save。

- [ ] **Step 1: 写失败测试**（新建 `tests/unit/test_bm25_remove_lot.py`，完整内容）

```python
"""BM25Index.remove_documents_batch() 单元测试（#387：孤儿批量清理只 1 次 rebuild + 1 次 save）。"""

from unittest.mock import MagicMock, patch

import pytest

from jfox.bm25_index import BM25Index


@pytest.fixture
def bm25(tmp_path):
    """提供干净的 BM25Index 实例，索引目录指向临时目录；_save 被 mock 阻止真实 IO。"""
    with patch.object(BM25Index, "_load", return_value=False):
        idx = BM25Index(index_dir=tmp_path)
    idx._save = MagicMock(return_value=True)
    return idx


class TestRemoveDocumentsBatch:
    def test_removes_only_requested_ids(self, bm25):
        bm25.add_documents_batch([("a", "alpha text"), ("b", "beta text"), ("c", "gamma text")])
        bm25._save.reset_mock()

        assert bm25.remove_documents_batch(["a", "c"]) is True

        assert bm25.doc_ids == ["b"]
        assert set(bm25.doc_mapping) == {"b"}
        assert bm25.doc_mapping["b"] == 0
        assert bm25.doc_types == [None]

    def test_one_rebuild_one_save(self, bm25):
        bm25.add_documents_batch([("a", "alpha"), ("b", "beta"), ("c", "gamma")])
        bm25._rebuild_index = MagicMock()
        bm25._save = MagicMock(return_value=True)

        bm25.remove_documents_batch(["a", "b", "c"])

        bm25._rebuild_index.assert_called_once()
        bm25._save.assert_called_once()

    def test_empty_list_is_noop(self, bm25):
        bm25._rebuild_index = MagicMock()
        bm25._save = MagicMock(return_value=True)

        assert bm25.remove_documents_batch([]) is True
        bm25._rebuild_index.assert_not_called()
        bm25._save.assert_not_called()

    def test_all_ids_absent_is_noop(self, bm25):
        bm25.add_documents_batch([("a", "alpha")])
        bm25._rebuild_index = MagicMock()
        bm25._save = MagicMock(return_value=True)

        assert bm25.remove_documents_batch(["x", "y"]) is True
        bm25._rebuild_index.assert_not_called()
        bm25._save.assert_not_called()
        assert bm25.doc_ids == ["a"]

    def test_partial_absent_removes_existing_only(self, bm25):
        bm25.add_documents_batch([("a", "alpha"), ("b", "beta")])
        bm25._rebuild_index = MagicMock()
        bm25._save = MagicMock(return_value=True)

        assert bm25.remove_documents_batch(["a", "zzz"]) is True
        bm25._rebuild_index.assert_called_once()
        assert bm25.doc_ids == ["b"]

    def test_records_pending_ops(self, bm25):
        bm25.add_documents_batch([("a", "alpha"), ("b", "beta")])
        bm25._pending_ops.clear()

        bm25.remove_documents_batch(["a"])

        assert bm25._pending_ops == [("remove", "a", "", None)]

    def test_save_failure_rolls_back_memory_and_pending(self, bm25):
        bm25.add_documents_batch([("a", "alpha"), ("b", "beta"), ("c", "gamma")])
        saved_docs = list(bm25.documents)
        saved_ids = list(bm25.doc_ids)
        saved_types = list(bm25.doc_types)
        saved_mapping = dict(bm25.doc_mapping)
        pending_len = len(bm25._pending_ops)
        bm25._save = MagicMock(return_value=False)

        assert bm25.remove_documents_batch(["a", "c"]) is False

        assert bm25.documents == saved_docs
        assert bm25.doc_ids == saved_ids
        assert bm25.doc_types == saved_types
        assert bm25.doc_mapping == saved_mapping
        assert len(bm25._pending_ops) == pending_len
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run --extra dev --extra embed pytest tests/unit/test_bm25_remove_lot.py -q`
Expected: FAIL — `AttributeError: 'BM25Index' object has no attribute 'remove_documents_batch'`

- [ ] **Step 3: 实现**（插入到 `jfox/bm25_index.py` 的 `add_documents_batch()` 结束之后，`search()` 之前）

```python
    def remove_documents_batch(self, note_ids: List[str]) -> bool:
        """
        批量移除文档（#387 索引修复的孤儿清理路径）

        与逐条调用 remove_document() 不同，此方法收集全部变更后只执行一次索引重建和一次保存。
        失败语义同 add_documents_batch：save 失败时**回滚**内存与 pending 到批次前快照。

        Args:
            note_ids: 待移除的笔记 ID 列表

        Returns:
            是否成功移除（并落盘）；空列表或全部 id 不存在时返回 True 且不触发重建/落盘
        """
        if not note_ids:
            return True

        with self._mem_lock:
            present = [nid for nid in note_ids if nid in self.doc_mapping]
            if not present:
                return True

            # 快照当前状态，失败时恢复（回滚必须在锁内执行，防半回滚状态被并发读）
            saved_docs = list(self.documents)
            saved_ids = list(self.doc_ids)
            saved_types = list(self.doc_types)
            saved_mapping = dict(self.doc_mapping)
            saved_bm25 = self.bm25
            saved_pending_len = len(self._pending_ops)
            saved_needs_rebuild = self.needs_rebuild
            saved_loaded_version = self._loaded_write_version

            try:
                # 按 doc_mapping 索引降序移除，避免 pop 后索引漂移
                for idx in sorted((self.doc_mapping[nid] for nid in present), reverse=True):
                    del self.doc_mapping[self.doc_ids[idx]]
                    self.documents.pop(idx)
                    self.doc_ids.pop(idx)
                    self.doc_types.pop(idx)
                for nid in present:
                    self._pending_ops.append(("remove", nid, "", None))
                self.doc_mapping = {doc_id: i for i, doc_id in enumerate(self.doc_ids)}

                # 一次性重建 + 一次性保存
                self._rebuild_index()
                if not self._save():
                    raise RuntimeError("BM25 batch remove save failed")

                logger.info(f"Batch removed {len(present)} documents from BM25 index")
                return True

            except Exception:
                self.documents = saved_docs
                self.doc_ids = saved_ids
                self.doc_types = saved_types
                self.doc_mapping = saved_mapping
                self.bm25 = saved_bm25
                self.needs_rebuild = saved_needs_rebuild
                self._loaded_write_version = saved_loaded_version
                del self._pending_ops[saved_pending_len:]
                logger.error(
                    f"Failed to batch remove {len(present)} documents from BM25 index",
                    exc_info=True,
                )
                return False
```

- [ ] **Step 4: 运行确认通过**

Run: `uv run --extra dev --extra embed pytest tests/unit/test_bm25_remove_lot.py -q`
Expected: 7 passed

- [ ] **Step 5: 回归既有 BM25 单测**

Run: `uv run --extra dev --extra embed pytest tests/unit/test_bm25_batch.py tests/unit/test_bm25_concurrency.py -q`
Expected: 全部 passed（未改动 `add_documents_batch` / `_save`）

- [ ] **Step 6: Commit**

```bash
git add jfox/bm25_index.py tests/unit/test_bm25_remove_lot.py
git commit -m "feat(bm25): add remove_documents_batch for one-shot orphan cleanup (#387)"
```

---

### Task 2: `VectorStore.delete_notes_batch()` + 单测 [A6]

**Files:**

- Modify: `jfox/vector_store.py:262-275`（紧随 `delete_note()` 之后）
- Test: `tests/unit/test_store_delete_lot.py`（新建）

**Interfaces:**

- Consumes: `self.collection`（Chroma collection，有 `.delete(ids=[...])`）
- Produces: `delete_notes_batch(self, note_ids: List[str]) -> bool`——一次 `collection.delete(ids=...)`；空列表 `True` 且**不触发 `init()`**；异常 `False` 不抛。

- [ ] **Step 1: 写失败测试**（新建 `tests/unit/test_store_delete_lot.py`，完整内容）

```python
"""VectorStore.delete_notes_batch() 单元测试（#387：孤儿向量一次批量删除）。"""

from unittest.mock import MagicMock

import pytest

from jfox.vector_store import VectorStore


class TestDeleteNotesBatch:
    def test_calls_delete_once_with_all_ids(self, tmp_path):
        vs = VectorStore.__new__(VectorStore)
        vs.collection = MagicMock()

        assert vs.delete_notes_batch(["a", "b", "c"]) is True
        vs.collection.delete.assert_called_once_with(ids=["a", "b", "c"])

    def test_empty_list_returns_true_without_touching_collection(self, tmp_path):
        vs = VectorStore.__new__(VectorStore)
        vs.collection = MagicMock()
        vs.init = MagicMock()

        assert vs.delete_notes_batch([]) is True
        vs.collection.delete.assert_not_called()
        vs.init.assert_not_called()

    def test_exception_returns_false(self, tmp_path):
        vs = VectorStore.__new__(VectorStore)
        vs.collection = MagicMock()
        vs.collection.delete.side_effect = RuntimeError("boom")

        assert vs.delete_notes_batch(["a"]) is False

    def test_initializes_collection_when_none(self, tmp_path):
        vs = VectorStore.__new__(VectorStore)
        vs.collection = None
        fake = MagicMock()
        vs.init = MagicMock(side_effect=lambda: setattr(vs, "collection", fake))

        assert vs.delete_notes_batch(["a"]) is True
        vs.init.assert_called_once()
        fake.delete.assert_called_once_with(ids=["a"])
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run --extra dev --extra embed pytest tests/unit/test_store_delete_lot.py -q`
Expected: FAIL — `AttributeError: 'VectorStore' object has no attribute 'delete_notes_batch'`

- [ ] **Step 3: 实现**（紧随 `delete_note()` 之后）

```python
    def delete_notes_batch(self, note_ids: List[str]) -> bool:
        """批量删除笔记（#387 索引修复的孤儿清理路径，一次 collection.delete 调用）

        空列表直接返回 True 且不触发 init()；不存在的 id 由 Chroma 静默忽略。
        """
        if not note_ids:
            return True

        if self.collection is None:
            self.init()

        try:
            collection = self.collection
            assert collection is not None
            collection.delete(ids=list(note_ids))
            logger.debug(f"Deleted {len(note_ids)} notes from vector store")
            return True
        except Exception as e:
            logger.error(f"Failed to delete notes {note_ids[:5]}...: {e}")
            return False
```

- [ ] **Step 4: 运行确认通过**

Run: `uv run --extra dev --extra embed pytest tests/unit/test_store_delete_lot.py -q`
Expected: 4 passed

- [ ] **Step 5: Commit**

```bash
git add jfox/vector_store.py tests/unit/test_store_delete_lot.py
git commit -m "feat(vector_store): add delete_notes_batch for orphan cleanup (#387)"
```

---

### Task 3: `plan_repair` + `RepairPlan` 纯函数 + 单测 [A1, A2, A10, A11]

**Files:**

- Modify: `jfox/indexer.py`（在 `IndexStats` dataclass 之后、`NoteEventHandler` 之前加 `RepairPlan`；在 `Indexer.verify_index()` 之后加模块级函数 `plan_repair`）
- Test: `tests/unit/test_index_repair_plan.py`（新建）

**Interfaces:**

- Consumes: `verify_index()` 返回 dict 的键 `orphaned_in_index` / `missing_from_index` / `duplicate_ids` / `unreadable_files` / `error`
- Produces:
  - `RepairPlan` dataclass：`to_index: List[str]`、`to_remove: List[str]`、`skipped_no_embedding: List[str]`、`duplicate_ids: List[Dict[str, Any]]`、`unreadable_files: List[str]`、`noop: bool`
  - `plan_repair(verification: Dict[str, Any], embedding_available: bool) -> RepairPlan`（纯函数；`verification["error"]` → `raise ValueError`）

- [ ] **Step 1: 写失败测试**（新建 `tests/unit/test_index_repair_plan.py`，完整内容）

```python
"""plan_repair 纯函数单测（#387：verify 差集 → 修复计划分类）。"""

import pytest

from jfox.indexer import RepairPlan, plan_repair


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
        dup = [{"id": "d1", "files": ["p1", "p2"]}]
        plan = plan_repair(
            _verify(missing=["a"], duplicate_ids=dup, unreadable_files=["u.md"]),
            embedding_available=True,
        )
        assert plan.duplicate_ids == dup
        assert plan.unreadable_files == ["u.md"]
        assert "d1" not in plan.to_index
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
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run --extra dev --extra embed pytest tests/unit/test_index_repair_plan.py -q`
Expected: FAIL — `ImportError: cannot import name 'RepairPlan' from 'jfox.indexer'`

- [ ] **Step 3: 实现**（`jfox/indexer.py`）

在 `IndexStats` 之后加 dataclass：

```python
@dataclass
class RepairPlan:
    """#387 增量修复计划：由 verify 差集分类得出，纯数据，不含 IO。"""

    to_index: List[str] = field(default_factory=list)  # 需重嵌的 note id
    to_remove: List[str] = field(default_factory=list)  # 需删除的孤儿 id
    skipped_no_embedding: List[str] = field(default_factory=list)  # 无编码能力时跳过
    duplicate_ids: List[Dict[str, Any]] = field(default_factory=list)
    unreadable_files: List[str] = field(default_factory=list)
    noop: bool = False
```

在 `Indexer.verify_index()` 方法之后、`class IndexerDaemon` 之前加模块级函数：

```python
def plan_repair(verification: Dict[str, Any], embedding_available: bool) -> RepairPlan:
    """把 verify_index() 的结果分类为修复计划（#387，纯函数：不读磁盘、不碰索引、不加载模型）。

    Args:
        verification: verify_index() 的返回 dict
        embedding_available: 语义组件是否可用；False 时 missing 全部进 skipped_no_embedding

    Returns:
        RepairPlan

    Raises:
        ValueError: verification 含 "error" 键（目录不可读等执行错误）
    """
    if verification.get("error"):
        raise ValueError(str(verification["error"]))

    missing = list(verification.get("missing_from_index") or [])
    to_remove = list(verification.get("orphaned_in_index") or [])

    if embedding_available:
        to_index, skipped = missing, []
    else:
        to_index, skipped = [], missing

    return RepairPlan(
        to_index=to_index,
        to_remove=to_remove,
        skipped_no_embedding=skipped,
        duplicate_ids=list(verification.get("duplicate_ids") or []),
        unreadable_files=list(verification.get("unreadable_files") or []),
        # 无编码能力时 missing 全进 skipped：此时不是「索引已一致」，不得判 noop
        noop=not to_index and not to_remove and not skipped,
    )
```

- [ ] **Step 4: 运行确认通过**

Run: `uv run --extra dev --extra embed pytest tests/unit/test_index_repair_plan.py -q`
Expected: 11 passed

- [ ] **Step 5: Commit**

```bash
git add jfox/indexer.py tests/unit/test_index_repair_plan.py
git commit -m "feat(index): add RepairPlan and plan_repair pure function (#387)"
```

---

### Task 4: `build_repair_state` + `merge_repair_state` 纯函数 + 单测 [A12]

**Files:**

- Modify: `jfox/index_state.py`（文件末尾追加）
- Test: `tests/unit/test_index_state.py`（追加）

**Interfaces:**

- Consumes: 无（`datetime` / `Optional` 已在模块内导入）
- Produces:
  - `build_repair_state(repaired: int, removed: int, now: Optional[datetime] = None) -> dict` → `{"last_repair": iso, "repaired": n, "removed": n}`
  - `merge_repair_state(existing: Optional[dict], fragment: dict) -> dict`（纯函数：返回新 dict，不改入参；`existing` 为 `None` / 非 dict 按 `{}`）

- [ ] **Step 1: 写失败测试**（追加到 `tests/unit/test_index_state.py` 末尾；同时把首行 import 改为）

```python
from jfox.index_state import (
    build_rebuild_state,
    build_repair_state,
    load_index_state,
    merge_repair_state,
    save_index_state,
)
```

追加测试：

```python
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
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run --extra dev --extra embed pytest tests/unit/test_index_state.py -q`
Expected: FAIL — `ImportError: cannot import name 'build_repair_state'`

- [ ] **Step 3: 实现**（`jfox/index_state.py` 末尾追加）

```python
def build_repair_state(repaired: int, removed: int, now: Optional[datetime] = None) -> dict:
    """构造一次成功 repair 的状态片段（#387，纯函数，now 可注入便于测试）。

    只含 repair 自己的键；与既有 state 的合并见 merge_repair_state。
    """
    ts = now or datetime.now()
    return {"last_repair": ts.isoformat(), "repaired": repaired, "removed": removed}


def merge_repair_state(existing: Optional[dict], fragment: dict) -> dict:
    """把 repair 状态片段合并进既有 index_state（#387，纯函数）。

    返回新 dict，不修改入参；existing 为 None / 非 dict 时按 {} 处理。
    保证 repair 写入不会丢掉 rebuild 留下的 last_rebuild / semantic / notes。
    """
    base = dict(existing) if isinstance(existing, dict) else {}
    base.update(fragment)
    return base
```

- [ ] **Step 4: 运行确认通过**

Run: `uv run --extra dev --extra embed pytest tests/unit/test_index_state.py -q`
Expected: 全部 passed（既有 7 个 + 新增 5 个）

- [ ] **Step 5: Commit**

```bash
git add jfox/index_state.py tests/unit/test_index_state.py
git commit -m "feat(index_state): add repair state fragment builder and merge helper (#387)"
```

---

### Task 5: `RepairReport` + `execute_repair` + 单测 [A2, A3, A7, A8, A9, A16]

**Files:**

- Modify: `jfox/indexer.py`（`RepairPlan` 之后加 `RepairReport`；`plan_repair` 之后加 `execute_repair`）
- Test: `tests/unit/test_index_repair_execute.py`、`tests/unit/test_index_repair_report.py`（均新建）

**Interfaces:**

- Consumes: `RepairPlan`（Task 3）；`vector_store.add_or_update_note(note) -> bool`、`vector_store.delete_notes_batch(ids) -> bool`（Task 2）；`bm25_index.add_documents_batch(docs) -> bool`、`bm25_index.remove_documents_batch(ids) -> bool`（Task 1）；`NoteManager.find_note_file(config, note_id)`、`NoteManager.load_note(path)`；`is_embedding_service_available()`（仅 CLI 调用，`execute_repair` 不触碰）
- Produces:
  - `RepairReport` dataclass：`repaired: List[str]`、`removed: List[str]`、`failed: List[Dict[str, Any]]`、`skipped_no_embedding: List[str]`、`duplicate_ids: List[Dict[str, Any]]`、`unreadable_files: List[str]`、`bm25_added: int`、`bm25_removed: int`、`bm25_saved: bool`、`noop: bool`、`to_dict() -> Dict[str, Any]`
  - `execute_repair(plan: RepairPlan, vector_store, bm25_index, config) -> RepairReport`（依赖注入；不取全局单例）

- [ ] **Step 1: 写失败测试 — 报告契约**（新建 `tests/unit/test_index_repair_report.py`，完整内容）

```python
"""RepairReport.to_dict() 契约单测（#387 A16：success:false 必带非空 error）。"""

from jfox.indexer import RepairReport


def test_success_true_has_no_error_key():
    r = RepairReport()
    d = r.to_dict()
    assert d["success"] is True
    assert "error" not in d
    assert d["checked"] == "vector_store"
    assert d["noop"] is True


def test_failed_entries_produce_error():
    r = RepairReport(failed=[{"id": "a", "stage": "index", "error": "boom"}], bm25_saved=True)
    d = r.to_dict()
    assert d["success"] is False
    assert d["error"] == "repair finished with 1 failed entry(ies)"


def test_multiple_failed_entries_counted():
    r = RepairReport(
        failed=[
            {"id": "a", "stage": "index", "error": "x"},
            {"id": None, "stage": "bm25_add", "error": "y"},
        ]
    )
    assert r.to_dict()["error"] == "repair finished with 2 failed entry(ies)"


def test_bm25_not_saved_without_failed_is_defensive_error():
    r = RepairReport(failed=[], bm25_saved=False)
    d = r.to_dict()
    assert d["success"] is False
    assert d["error"] == "BM25 sync failed, vector fixes kept"


def test_failed_takes_precedence_over_bm25_message():
    r = RepairReport(failed=[{"id": "a", "stage": "index", "error": "boom"}], bm25_saved=False)
    assert r.to_dict()["error"].startswith("repair finished with")
```

- [ ] **Step 2: 写失败测试 — 编排**（新建 `tests/unit/test_index_repair_execute.py`，完整内容）

```python
"""execute_repair 编排单测（#387：依赖注入 fake，验证顺序、调用次数、失败聚合）。"""

from dataclasses import dataclass, field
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
        plan = RepairPlan(
            noop=True, duplicate_ids=[{"id": "d"}], unreadable_files=["u.md"]
        )
        report = execute_repair(plan, vs, bm, config=SimpleNamespace())
        assert report.duplicate_ids == [{"id": "d"}]
        assert report.unreadable_files == ["u.md"]

    def test_orphan_removal_does_not_call_encode(self, monkeypatch, patched_note_loader):
        """A3：orphan 路径纯 ID 删除，backend.encode 必须零调用。"""
        encode = MagicMock()
        monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: SimpleNamespace(encode=encode))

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
        assert report.failed == [
            {"id": "nofile-a", "stage": "index", "error": "file not found"}
        ]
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
        assert report.failed == [{"id": None, "stage": "bm25_remove", "error": "BM25 remove failed"}]

    def test_skipped_passthrough_when_not_noop(self):
        vs, bm = FakeVectorStore(), FakeBM25()
        plan = RepairPlan(to_remove=["x"], skipped_no_embedding=["a", "b"])
        report = execute_repair(plan, vs, bm, config=SimpleNamespace())
        assert report.skipped_no_embedding == ["a", "b"]
        assert report.removed == ["x"]
```

- [ ] **Step 3: 运行确认失败**

Run: `uv run --extra dev --extra embed pytest tests/unit/test_index_repair_report.py tests/unit/test_index_repair_execute.py -q`
Expected: FAIL — `ImportError: cannot import name 'RepairReport'` / `execute_repair`

- [ ] **Step 4: 实现**（`jfox/indexer.py`）

在 `RepairPlan` 之后加：

```python
@dataclass
class RepairReport:
    """#387 修复执行报告。success = not failed and bm25_saved；失败必带顶层 error。"""

    repaired: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    failed: List[Dict[str, Any]] = field(default_factory=list)  # {"id", "stage", "error"}
    skipped_no_embedding: List[str] = field(default_factory=list)
    duplicate_ids: List[Dict[str, Any]] = field(default_factory=list)
    unreadable_files: List[str] = field(default_factory=list)
    bm25_added: int = 0
    bm25_removed: int = 0
    bm25_saved: bool = True
    noop: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """JSON 契约：success:false 必带非空顶层 error（docs/json-schemas.md 分流规则）。"""
        success = not self.failed and self.bm25_saved
        d: Dict[str, Any] = {
            "success": success,
            "checked": "vector_store",
            "noop": self.noop,
            "repaired": list(self.repaired),
            "removed": list(self.removed),
            "failed": list(self.failed),
            "skipped_no_embedding": list(self.skipped_no_embedding),
            "duplicate_ids": list(self.duplicate_ids),
            "unreadable_files": list(self.unreadable_files),
            "bm25_added": self.bm25_added,
            "bm25_removed": self.bm25_removed,
            "bm25_saved": self.bm25_saved,
        }
        if not success:
            if self.failed:
                d["error"] = f"repair finished with {len(self.failed)} failed entry(ies)"
            else:
                # 防御性分支：execute_repair 保证 BM25 失败必追加 failed，正常路径不可达
                d["error"] = "BM25 sync failed, vector fixes kept"
        return d
```

在 `plan_repair` 之后加：

```python
def execute_repair(
    plan: RepairPlan,
    vector_store: "VectorStore",
    bm25_index: Any,
    config: ZKConfig,
) -> RepairReport:
    """按 RepairPlan 执行修复（#387）。依赖经参数注入，便于 fake 替换；不取全局单例。

    顺序：先清 orphan（向量批量删 → BM25 批量删），再补 missing（逐条重嵌 → BM25 一次批量）。
    逐条失败不中断；BM25 批量失败不回滚向量侧已成功的修复。
    """
    from .note import NoteManager

    report = RepairReport(
        skipped_no_embedding=list(plan.skipped_no_embedding),
        duplicate_ids=list(plan.duplicate_ids),
        unreadable_files=list(plan.unreadable_files),
        noop=plan.noop,
    )
    if plan.noop:
        return report  # 零写入、零模型加载；保留透传字段

    # ---- orphan：纯 ID 删除，不加载模型 ----
    if plan.to_remove:
        if vector_store.delete_notes_batch(plan.to_remove):
            report.removed = list(plan.to_remove)
        else:
            report.failed.append(
                {
                    "id": None,
                    "stage": "vector_remove",
                    "error": f"vector delete failed for {len(plan.to_remove)} id(s)",
                }
            )
        if bm25_index.remove_documents_batch(plan.to_remove):
            report.bm25_removed = len(plan.to_remove)
        else:
            report.bm25_saved = False
            report.failed.append(
                {"id": None, "stage": "bm25_remove", "error": "BM25 remove failed"}
            )

    # ---- missing：逐条重嵌，收集后一次批量写 BM25 ----
    docs: List[tuple] = []
    for note_id in plan.to_index:
        try:
            note_file = NoteManager.find_note_file(config, note_id)
            if not note_file:
                raise FileNotFoundError("file not found")
            note = NoteManager.load_note(note_file)
            if note is None:
                raise ValueError("note parsed as None")
            if not vector_store.add_or_update_note(note):
                raise RuntimeError("vector store rejected note")
            report.repaired.append(note_id)
            # BM25 喂入拼接用空格，对齐 note.py / performance.py 既有约定
            docs.append(
                (
                    note.id,
                    f"{note.title} {note.content}",
                    note.type.value if note.type else None,
                )
            )
        except Exception as e:
            report.failed.append({"id": note_id, "stage": "index", "error": str(e)})

    if docs:
        if bm25_index.add_documents_batch(docs):
            report.bm25_added = len(docs)
        else:
            report.bm25_saved = False
            report.failed.append({"id": None, "stage": "bm25_add", "error": "BM25 add failed"})

    return report
```

- [ ] **Step 5: 运行确认通过**

Run: `uv run --extra dev --extra embed pytest tests/unit/test_index_repair_report.py tests/unit/test_index_repair_execute.py -q`
Expected: 5 + 11 = 16 passed

- [ ] **Step 6: Commit**

```bash
git add jfox/indexer.py tests/unit/test_index_repair_execute.py tests/unit/test_index_repair_report.py
git commit -m "feat(index): add RepairReport and execute_repair orchestration (#387)"
```

---

### Task 6: CLI 接线：`index repair` 分支 + `index status` 的 `last_repair` [A13, A14]

**Files:**

- Modify: `jfox/cli.py:204-210`（`_index_status_payload`）
- Modify: `jfox/cli.py:2926-2935`（status table 增 Last Repair 行）
- Modify: `jfox/cli.py:3085-3087`（Unknown action 提示串）
- Modify: `jfox/cli.py:3094`（action help）
- Modify: `jfox/cli.py:3024-3080`（verify 分支之后插入 repair 分支）
- Test: `tests/unit/test_index_status_payload.py:8-12`（集合断言）、`tests/integration/test_index_status_persist.py:31`（集合断言）、`tests/integration/test_index_repair_cli.py`（新建）

**Interfaces:**

- Consumes: `Indexer.verify_index()`、`plan_repair` / `execute_repair`（Task 3/5）、`is_embedding_service_available`（`from .embedding_backend import`）、`build_repair_state` / `merge_repair_state` / `load_index_state` / `save_index_state`（Task 4）、`get_bm25_index()`、`Indexer(config, vector_store)` 构造
- Produces: `jfox index repair [--kb] [--format json] [--json]`，JSON 字段 = `RepairReport.to_dict()`；`index status` 多出 `last_repair`

- [ ] **Step 1: 写失败测试 — status payload 集合**（改 `tests/unit/test_index_status_payload.py`）

把 `:10` 的集合断言改为：

```python
    assert set(payload) == {"vector_store", "bm25_indexed", "last_rebuild", "last_repair"}
```

并追加：

```python
def test_status_payload_last_repair_defaults_none():
    payload = _index_status_payload({"total_notes": 0}, {"indexed": 0}, None)
    assert payload["last_repair"] is None


def test_status_payload_last_repair_from_state():
    payload = _index_status_payload({}, {}, {"last_repair": "2026-12-02T12:00:00"})
    assert payload["last_repair"] == "2026-12-02T12:00:00"
```

- [ ] **Step 2: 写失败测试 — 集成**（新建 `tests/integration/test_index_repair_cli.py`，完整内容）

```python
"""#387 index repair CLI 集成测试（in-process runner，模式同 test_index_status_persist）。"""

import json
from unittest.mock import patch

from typer.testing import CliRunner

from jfox.cli import app

runner = CliRunner()


def _reset_global_config_cache():
    from jfox import global_config as gc
    from jfox import kb_manager as km

    km._kb_manager = None
    if gc._global_config_manager is not None:
        gc._global_config_manager._config = None
    gc._global_config_manager = None


def _load_state(kb_name):
    from jfox.config import config, use_kb

    with use_kb(kb_name):
        from jfox.index_state import load_index_state

        return load_index_state(config)


def _add_note(cli, title, content):
    r = runner.invoke(app, ["add", content, "--title", title, "--kb", cli.kb_name, "--json"])
    assert r.exit_code == 0, r.output
    return json.loads(r.output)["id"]


class TestRepairCli:
    def test_noop_on_healthy_index(self, cli):
        """差集为空 → noop:true、各计数 0、exit 0。"""
        _reset_global_config_cache()
        r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        assert r.exit_code == 0, r.output
        data = json.loads(r.output)
        assert data["success"] is True
        assert data["noop"] is True
        assert data["checked"] == "vector_store"
        for k in ("repaired", "removed", "failed", "skipped_no_embedding"):
            assert data[k] == []
        assert "error" not in data
        # noop 也写 state（success 路径）
        assert _load_state(cli.kb_name) is not None
        assert "last_repair" in _load_state(cli.kb_name)

    def test_missing_note_is_repaired(self, cli):
        """删掉一条向量行后 repair 补回；repaired 列出该 id。"""
        _reset_global_config_cache()
        nid = _add_note(cli, "repair-me", "some body text")
        from jfox.config import use_kb

        with use_kb(cli.kb_name):
            from jfox.vector_store import VectorStore

            VectorStore().delete_note(nid)

        r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        assert r.exit_code == 0, r.output
        data = json.loads(r.output)
        assert data["success"] is True
        assert data["noop"] is False
        assert data["repaired"] == [nid]
        assert data["bm25_added"] == 1

        v = runner.invoke(app, ["index", "verify", "--kb", cli.kb_name, "--json"])
        assert json.loads(v.output)["healthy"] is True

    def test_no_encode_skips_missing_but_still_writes_state(self, cli):
        """无编码能力：missing 全进 skipped、noop:false、success:true。"""
        _reset_global_config_cache()
        nid = _add_note(cli, "skip-me", "body")
        from jfox.config import use_kb

        with use_kb(cli.kb_name):
            from jfox.vector_store import VectorStore

            VectorStore().delete_note(nid)

        with patch("jfox.embedding_backend.is_embedding_service_available", return_value=False):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        assert r.exit_code == 0, r.output
        data = json.loads(r.output)
        assert data["success"] is True
        assert data["noop"] is False
        assert data["skipped_no_embedding"] == [nid]
        assert data["repaired"] == []
        assert _load_state(cli.kb_name)["repaired"] == 0

    def test_state_merge_keeps_last_rebuild(self, cli):
        """A12/A13：先 rebuild-bm25 再 repair，两键并存。"""
        _reset_global_config_cache()
        runner.invoke(app, ["index", "rebuild-bm25", "--kb", cli.kb_name, "--json"])
        runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])

        state = _load_state(cli.kb_name)
        assert state is not None
        assert isinstance(state["last_rebuild"], str)
        assert isinstance(state["last_repair"], str)

        s = runner.invoke(app, ["index", "status", "--kb", cli.kb_name, "--json"])
        data = json.loads(s.output)
        assert data["last_rebuild"] == state["last_rebuild"]
        assert data["last_repair"] == state["last_repair"]

    def test_status_table_shows_last_repair(self, cli):
        _reset_global_config_cache()
        runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        s = runner.invoke(app, ["index", "status", "--kb", cli.kb_name])
        assert "Last Repair" in s.output

    def test_format_json_without_json_flag_on_verify_error(self, cli, monkeypatch):
        """A13：verify-error 在 --format json（不带 --json）下仍输出 JSON 且 exit 1。"""
        _reset_global_config_cache()
        with patch.object(
            __import__("jfox.indexer", fromlist=["Indexer"]).Indexer,
            "verify_index",
            return_value={"error": "Notes directory not found"},
        ):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--format", "json"])
        assert r.exit_code == 1
        data = json.loads(r.output)
        assert data == {"success": False, "error": "Notes directory not found"}

    def test_failed_repair_exit_1_and_state_unchanged(self, cli, monkeypatch):
        """A13：BM25 批量写失败 → success:false + error 非空 + exit 1；state 不被覆盖。"""
        _reset_global_config_cache()
        nid = _add_note(cli, "fail-me", "body")
        from jfox.config import use_kb

        with use_kb(cli.kb_name):
            from jfox.vector_store import VectorStore

            VectorStore().delete_note(nid)

        with patch(
            "jfox.bm25_index.BM25Index.add_documents_batch", return_value=False
        ):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        assert r.exit_code == 1
        data = json.loads(r.output)
        assert data["success"] is False
        assert data["error"] == "repair finished with 1 failed entry(ies)"
        assert data["repaired"] == [nid]
        assert data["bm25_saved"] is False
        # 失败路径不写 state
        assert _load_state(cli.kb_name) is None

    def test_table_mode_shows_two_noop_wordings(self, cli):
        _reset_global_config_cache()
        r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name])
        assert "向量差集已一致" in r.output
        assert "BM25" in r.output  # 固定覆盖范围提示

    def test_table_mode_no_encode_wording(self, cli):
        _reset_global_config_cache()
        nid = _add_note(cli, "skip-table", "body")
        from jfox.config import use_kb

        with use_kb(cli.kb_name):
            from jfox.vector_store import VectorStore

            VectorStore().delete_note(nid)

        with patch("jfox.embedding_backend.is_embedding_service_available", return_value=False):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name])
        assert "语义组件不可用" in r.output
        assert "向量差集已一致" not in r.output

    def test_help_lists_repair(self):
        r = runner.invoke(app, ["index", "--help"])
        assert "repair" in r.output
```

- [ ] **Step 3: 运行确认失败**

Run: `uv run --extra dev --extra embed pytest tests/unit/test_index_status_payload.py tests/integration/test_index_repair_cli.py tests/integration/test_index_status_persist.py -q`
Expected: FAIL — payload 集合不含 `last_repair`；repair 分支报 Unknown action；persist 集合断言不含 `last_repair`

- [ ] **Step 4: 实现 CLI 改动**（`jfox/cli.py`）

4a. `_index_status_payload`（`:204`）追加一行：

```python
        "last_repair": (state or {}).get("last_repair"),
```

4b. status table（`:2926-2935` 附近，`Last Rebuild` 行之后）追加：

```python
                table.add_row(
                    "Last Repair",
                    str(payload.get("last_repair") or "Never"),
                )
```

4c. Unknown action 提示串（`:3085-3087`）：

```python
                "Use: status, rebuild, verify, repair, rebuild-bm25, bm25-status[/red]"
```

4d. `index()` 的 action help（`:3094`）：

```python
        "status", help="操作: status, rebuild, verify, repair, rebuild-bm25, bm25-status"
```

4e. 在 `_index_impl` 的 `elif action == "verify":` 分支结束之后（`bm25-status` 分支之前）插入：

```python
        elif action == "repair":
            from .bm25_index import get_bm25_index
            from .embedding_backend import is_embedding_service_available
            from .index_state import (
                build_repair_state,
                load_index_state,
                merge_repair_state,
                save_index_state,
            )
            from .indexer import execute_repair, plan_repair

            verification = indexer.verify_index()
            try:
                plan = plan_repair(verification, is_embedding_service_available())
            except ValueError as e:
                # 本分支内按 output_format 发射 JSON：通用处理器只认 --json 不认 --format json
                if output_format == "json":
                    print(output_json({"success": False, "error": str(e)}))
                else:
                    console.print(f"[red]✗[/red] {e}")
                raise typer.Exit(1)

            bm25_index = get_bm25_index()
            report = execute_repair(plan, indexer.vector_store, bm25_index, config)
            result = report.to_dict()

            if result["success"]:
                # 成功路径才落盘；merge 保证不丢 last_rebuild（#539 的 rebuild 留下的键）
                save_index_state(
                    merge_repair_state(
                        load_index_state(config),
                        build_repair_state(
                            repaired=len(report.repaired), removed=len(report.removed)
                        ),
                    ),
                    config,
                )

            if output_format == "json":
                print(output_json(result))
                if not result["success"]:
                    raise typer.Exit(1)
            else:
                if result["success"]:
                    console.print("[green]✓[/green] Index repair finished")
                else:
                    console.print(f"[red]✗[/red] {result['error']}")

                console.print(f"  Repaired: {len(report.repaired)}")
                console.print(f"  Removed:  {len(report.removed)}")
                console.print(f"  Failed:   {len(report.failed)}")
                console.print(f"  Skipped (no embedding): {len(report.skipped_no_embedding)}")

                _print_repair_id_list("Repaired", report.repaired)
                _print_repair_id_list("Removed", report.removed)
                _print_repair_id_list("Skipped", report.skipped_no_embedding)
                if report.failed:
                    console.print("\n[yellow]Failed entries:[/yellow]")
                    for f in report.failed[:5]:
                        console.print(f"  - {f['stage']}: {f.get('id') or '(batch)'} — {f['error']}")
                    if len(report.failed) > 5:
                        console.print(f"  ... and {len(report.failed) - 5} more")
                if report.duplicate_ids:
                    console.print(
                        f"\n[yellow]Duplicate IDs ({len(report.duplicate_ids)}):[/yellow]"
                    )
                    for d in report.duplicate_ids[:5]:
                        console.print(f"  - {d['id']}")
                if report.unreadable_files:
                    console.print(
                        f"\n[yellow]Unreadable files ({len(report.unreadable_files)}):[/yellow]"
                    )
                    for p in report.unreadable_files[:5]:
                        console.print(f"  - {p}")

                # noop 文案分两种情形（R2-G1）
                if report.noop:
                    if not report.skipped_no_embedding:
                        console.print("[green]向量差集已一致，无需修复[/green]")
                        if report.duplicate_ids or report.unreadable_files:
                            console.print(
                                f"[yellow]另有 {len(report.duplicate_ids)} 条重复 id / "
                                f"{len(report.unreadable_files)} 个不可读文件，见 `index verify`[/yellow]"
                            )
                elif not report.repaired and not report.removed and report.skipped_no_embedding:
                    console.print(
                        f"[yellow]无可执行的修复：{len(report.skipped_no_embedding)} 条 missing "
                        f"因语义组件不可用被跳过（见 skipped_no_embedding）[/yellow]"
                    )

                console.print(
                    "[dim]BM25 自身漂移不在本次覆盖范围，见 `jfox index bm25-status`[/dim]"
                )
```

4f. 在 `_index_impl` 之前（与 `_index_status_payload` 同层）加辅助函数：

```python
def _print_repair_id_list(label: str, ids: List[str]) -> None:
    """repair table 输出的 id 列表（最多 5 条，与 verify 一致）。"""
    if not ids:
        return
    console.print(f"\n[green]{label} ({len(ids)}):[/green]")
    for nid in ids[:5]:
        console.print(f"  - {nid}")
    if len(ids) > 5:
        console.print(f"  ... and {len(ids) - 5} more")
```

- [ ] **Step 5: 更新既有集成测试的集合断言**（`tests/integration/test_index_status_persist.py:31`）

```python
        assert set(data) == {"success", "vector_store", "bm25_indexed", "last_rebuild", "last_repair"}
```

并在该文件 `test_status_table_mode_renders` 追加一行断言（`Last Rebuild` 之后）：

```python
        assert "Last Repair" in result.output
```

- [ ] **Step 6: 运行确认通过**

Run: `uv run --extra dev --extra embed pytest tests/unit/test_index_status_payload.py tests/integration/test_index_repair_cli.py tests/integration/test_index_status_persist.py -q`
Expected: 全部 passed

- [ ] **Step 7: Commit**

```bash
git add jfox/cli.py tests/unit/test_index_status_payload.py tests/integration/test_index_repair_cli.py tests/integration/test_index_status_persist.py
git commit -m "feat(cli): add index repair action and last_repair in status (#387)"
```

---

### Task 7: 文档与契约同步 [A15]

**Files:**

- Modify: `docs/json-schemas.md:57`（index 行）、`:160` 附近（特殊语义说明追加 repair 例外）
- Modify: `tests/unit/schema_contract/test_index.py:15`（子串断言）
- Modify: `tests/test_json_schema_contract.py:158-161`（追加契约条目）
- Modify: `docs/cli-descriptions.yaml:84-85`
- Modify: `CLAUDE.md:72`
- Modify: `README.md`（index 命令段）
- Modify: `docs/troubleshooting.md`（索引不一致处置）
- Modify: `packages/cc-plugin/skills/manage/SKILL.md`、`packages/kimi-plugin/skills/jfox-manage/SKILL.md`、`skills-recommend/pi/jfox-common/SKILL.md`、`skills-recommend/kimi-cli/jfox-common/SKILL.md`
- Generate: `docs/cli-reference.md`（`scripts/generate_docs.py`）
- Test: `tests/unit/schema_contract/`、`tests/integration/test_cli_reference_generation.py`

**Interfaces:**

- Consumes: Task 6 的 CLI 契约（字段名、exit code、`--format json` 例外）
- Produces: 文档与实现一致，CI docs-drift 门禁通过

- [ ] **Step 1: 更新 `docs/json-schemas.md`**

`:57` 的 index 行改为（`status` 字段清单加 `last_repair`；追加 `repair` 子句）：

```
| `index <action>` | `rebuild`：`success, indexed, semantic_skipped, bm25_rebuilt, bm25_indexed[, backlinks_*]` + 可选 `warnings[]`（#519 无语义服务时 `semantic_skipped:true`、仅重建 BM25）；`rebuild-bm25`：`success, indexed`；`status`：`success, vector_store, bm25_indexed, last_rebuild, last_repair`；`bm25-status`：`success, bm25_index{...}`；`verify`：`success`（语义见特殊语义说明）+ 透传字段；`repair`：`success, checked, noop, repaired[], removed[], failed[]{id,stage,error}, skipped_no_embedding[], duplicate_ids[], unreadable_files[], bm25_added, bm25_removed, bm25_saved` + 失败时 `error` | 平铺 | `{success, error}`（错误分支需显式 `--json` 开启，见特殊语义说明；**例外**：`repair` 的 verify-error 分支在 `--format json` 下也输出 JSON） |
```

在特殊语义说明追加第 6 条：

```
6. **`index repair` 的错误分支例外**：其余 `index` 动作的错误 JSON 由 `--json` 标志触发；`repair` 的 verify-error 分支（目录不可读等）在 `--format json` 不带 `--json` 时同样输出 `{success:false, error}` 并 exit 1。`repair` 内部部分失败（`failed[]` 非空或 `bm25_saved:false`）走正常 JSON 输出，顶层 `success:false` 且 `error` 非空，退出码 1。
```

- [ ] **Step 2: 更新 `tests/unit/schema_contract/test_index.py:15`**

```python
    assert "`status`：`success, vector_store, bm25_indexed, last_rebuild, last_repair`" in text
```

- [ ] **Step 3: 更新 `tests/test_json_schema_contract.py:158-161`**

在 `("index-verify", ["index", "verify"], False),` 之后追加：

```python
        ("index-repair", ["index", "repair"], False),
```

- [ ] **Step 4: 更新 `docs/cli-descriptions.yaml:84-85`**

```yaml
  "jfox index":
    description: "Inspect, rebuild, verify, or repair the local note indexes."
```

- [ ] **Step 5: 更新 `CLAUDE.md:72`**

把该行中 `` `index rebuild`/`rebuild-bm25` 成功后落盘 `` 改为 `` `index rebuild`/`rebuild-bm25`/`repair` 成功后落盘 ``，并在 `` `last_rebuild`/`bm25_indexed` `` 后追加 `` /`last_repair` ``。

- [ ] **Step 6: 重新生成 `docs/cli-reference.md`**

Run: `uv run --extra dev --extra embed python scripts/generate_docs.py`
Expected: 生成的 reference 含 `index repair` 条目

- [ ] **Step 7: 更新 README / troubleshooting / 四份 SKILL.md**

README 的 index 命令段（搜索 `jfox index rebuild` 附近）追加一段：

```markdown
`jfox index repair` 按 `index verify` 的差集只修漏索引 / 孤儿，耗时与坏条数成正比（修 N 条只触发一次 BM25 重建）；日常索引不一致首选 `repair`，切换 embedding 模型才用 `rebuild`。
```

`docs/troubleshooting.md` 中索引不一致的处置把 `jfox index rebuild` 改为首选 `jfox index repair`，保留 `rebuild` 作为「切换 embedding 模型 / Error finding id 损坏」的兜底说明。

四份 `SKILL.md` 的 index 命令描述（搜索 `index rebuild`）各追加一行 `jfox index repair`，口径同 README。

- [ ] **Step 8: 验证**

Run: `uv run --extra dev --extra embed pytest tests/test_json_schema_contract.py tests/unit/schema_contract/ tests/integration/test_cli_reference_generation.py -q && npx --yes markdownlint-cli2`
Expected: 全部 passed；markdownlint 无错误

- [ ] **Step 9: Commit**

```bash
git add docs/json-schemas.md tests/unit/schema_contract/test_index.py tests/test_json_schema_contract.py docs/cli-descriptions.yaml CLAUDE.md docs/cli-reference.md README.md docs/troubleshooting.md packages/cc-plugin/skills/manage/SKILL.md packages/kimi-plugin/skills/jfox-manage/SKILL.md skills-recommend/pi/jfox-common/SKILL.md skills-recommend/kimi-cli/jfox-common/SKILL.md
git commit -m "docs(index): document index repair and last_repair contract (#387)"
```

---

### Task 8: 全量回归 + 契约门禁 [A13, A14, A15]

**Files:** 无新改动（只跑测试）

- [ ] **Step 1: 本 issue 相关全部测试**

Run: `uv run --extra dev --extra embed pytest tests/unit/test_bm25_remove_lot.py tests/unit/test_store_delete_lot.py tests/unit/test_index_repair_plan.py tests/unit/test_index_repair_execute.py tests/unit/test_index_repair_report.py tests/unit/test_index_state.py tests/unit/test_index_status_payload.py tests/integration/test_index_repair_cli.py tests/integration/test_index_status_persist.py tests/test_json_schema_contract.py tests/unit/schema_contract/ tests/integration/test_cli_reference_generation.py -q`
Expected: 全部 passed

- [ ] **Step 2: Fast CI 等价命令**（本地全量，约 3–5 分钟）

Run: `uv run --extra dev --extra embed pytest tests/ -m "not embedding and not slow" --timeout=180 -q`
Expected: 全部 passed，无新增 skip

- [ ] **Step 3: ruff / black**

Run: `uv run --extra dev --extra embed ruff check jfox/ tests/ && uv run --extra dev --extra embed black --check jfox/ tests/`
Expected: 无输出（干净）

- [ ] **Step 4: markdownlint**

Run: `npx --yes markdownlint-cli2`
Expected: 无错误

- [ ] **Step 5: 验收对账表**

逐项记录 A1–A16 的实际执行命令与结果（U1/U2 标 `pending`，待合并后用户授权执行）。

---

## 验收 ID ↔ Task 双向追溯

| 验收 ID | Task | 测试文件 |
|---|---|---|
| A1 | 3 | `test_index_repair_plan.py` |
| A2 | 3, 5 | `test_index_repair_plan.py`、`test_index_repair_execute.py` |
| A3 | 5 | `test_index_repair_execute.py` |
| A4 | 1 | `test_bm25_remove_lot.py` |
| A5 | 1 | `test_bm25_remove_lot.py` |
| A6 | 2 | `test_store_delete_lot.py` |
| A7 | 5 | `test_index_repair_execute.py` |
| A8 | 3, 5 | `test_index_repair_plan.py`、`test_index_repair_execute.py` |
| A9 | 5 | `test_index_repair_execute.py` |
| A10 | 3 | `test_index_repair_plan.py` |
| A11 | 3, 5 | `test_index_repair_plan.py`、`test_index_repair_execute.py` |
| A12 | 4, 6 | `test_index_state.py`、`test_index_repair_cli.py` |
| A13 | 6 | `test_index_repair_cli.py` |
| A14 | 6 | `test_index_status_payload.py`、`test_index_status_persist.py` |
| A15 | 7, 8 | `test_json_schema_contract.py`、`schema_contract/`、`test_cli_reference_generation.py`、markdownlint |
| A16 | 5 | `test_index_repair_report.py` |
| U1 | — | 合并后用户实测（`pending`） |
| U2 | — | 合并后用户实测（`pending`，需授权删数据） |

## Self-Review 记录

- Spec coverage：§3 决策 D1–D13 → Task 1（D3）、Task 2（D3）、Task 3（D4/D5/D6）、Task 5（D8/D9/D13）、Task 4（D10）、Task 6（D1/D11/D12）、Task 7（文档）；§4 组件契约逐条落到 Task 1–6；§6 错误表每行在 Task 5 测试中有对应用例；§7 可测性拆分与 Task 边界一致；§8 A1–A16 全部有归属。
- Placeholder scan：无 TBD / TODO；每个代码步骤均有完整代码。
- Type consistency：`remove_documents_batch(List[str]) -> bool`、`delete_notes_batch(List[str]) -> bool`、`plan_repair(Dict, bool) -> RepairPlan`、`execute_repair(RepairPlan, vs, bm25, config) -> RepairReport`、`build_repair_state(int, int, Optional[datetime]) -> dict`、`merge_repair_state(Optional[dict], dict) -> dict` 在各 Task 间一致。
- 测试文件命名已避开 `vector` / `embedding` / `semantic` / `batch` / `search` / `query` / `bulk`（conftest 自动标记规则）。
