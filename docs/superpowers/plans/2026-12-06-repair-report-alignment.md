# repair/status Report Alignment Implementation Plan（#620 / #623 / #624）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 `jfox index repair` 与 `jfox index status` 的报告如实反映「实际修了什么、修了多少、上次有没有真的修」，不改变修复动作本身。

**Architecture:** 三处独立改动落在同一批文件上——(1) BM25 批量 API 从 `bool` 改为 `Optional[int]`（实际变更数 / None=失败），(2) `execute_repair` 报告真实计数，(3) CLI 抽出纯函数 `_write_path_warnings(vs)` 供 add / repair 共用并在 repair JSON/table 透出告警，status payload 增加两个计数键。文档与静态契约断言同步。

**Tech Stack:** Python 3.10+、Typer、pytest、rich（table）、markdownlint-cli2。

**Spec:** `docs/superpowers/specs/2026-12-06-repair-report-alignment-design.md`

## Global Constraints

- 不改变修复动作本身：verify/plan/删除顺序/熔断条件一行不动。
- 失败语义保持不变：`success:false` 必带非空 `error`，退出码 1（JSON 先打印再退出）。
- 批量 API 调用方一律用 `is None` 判失败，禁止 truthiness（0 是合法计数）。
- 新增测试的文件名/类名/函数名必须避开 conftest 三组关键词：`vector`/`semantic`/`embedding`、`search`/`suggest`/`query`、`bulk`/`batch`/`large`/`many`；断言 `vector_dimension_warning` 的用例用 `dim` 命名，`semantic_index_warning` 的用 `embed` 命名。
- Markdown 改动须过 `npx --yes markdownlint-cli2`。

## Review Focus

- 批量 API 返回 0 时被 truthiness 当失败：`execute_repair` 必须用 `is None`，由 Task 2 的 `test_remove_zero_actual_keeps_success` 钉住。
- 覆盖已有 id 且新内容分词为空：旧条目已被内联移除、新内容跳过，计数必须为 0（净效果少一条），由 Task 1 的 `test_overwrite_with_empty_tokens_counts_zero` 钉住。
- `bm25_saved:false` 时计数仍为 0 且 `failed[]` 有 `bm25_*` 条目、退出码 1，由 Task 2 的失败用例与 Task 4 的 CLI 用例钉住。
- 旧版 `index_state.json` 有 `last_repair` 但无 `repaired`/`removed`：status 报 `null`、table 退回裸 ISO，不出现 `None` 字面量，由 Task 5 钉住。
- 同时命中维度告警与编码告警时两个字段都要出现（且不互相覆盖），由 Task 3/4 钉住。

---

### Task 1: BM25 批量 API 返回实际变更数

**Files:**

- Modify: `jfox/bm25_index.py:625-790`（两个批量 API）
- Test: `tests/unit/test_bm25_add_count.py`（新建）、`tests/unit/test_bm25_batch.py`、`tests/unit/test_bm25_remove_lot.py`、`tests/unit/test_bm25_concurrency.py:216`

**Interfaces:**

- Produces: `BM25Index.add_documents_batch(documents) -> Optional[int]`；`BM25Index.remove_documents_batch(note_ids) -> Optional[int]`。成功返回实际写入/删除条数（`int >= 0`），失败（异常或落盘失败回滚后）返回 `None`。空输入返回 `0`。

- [ ] **Step 1: 写失败测试（新文件，命名避开 conftest 关键词）**

`tests/unit/test_bm25_add_count.py`：

```python
"""#623 BM25 add_documents_batch 返回实际写入数（命名避开 conftest 自动标记关键词）。"""

from unittest.mock import MagicMock, patch

import pytest

from jfox.bm25_index import BM25Index


@pytest.fixture
def idx(tmp_path):
    with patch.object(BM25Index, "_load", return_value=False):
        inst = BM25Index(index_dir=tmp_path)
    inst._save = MagicMock(return_value=True)
    return inst


def test_add_returns_written_count(idx):
    assert idx.add_documents_batch([("a", "alpha"), ("b", "beta"), ("c", "gamma")]) == 3


def test_add_skips_empty_tokens_without_counting(idx):
    idx._tokenize = MagicMock(side_effect=lambda text: [] if text == "!!!" else ["tok"])
    assert idx.add_documents_batch([("a", "alpha"), ("b", "!!!")]) == 1
    assert idx.doc_ids == ["a"]


def test_overwrite_with_empty_tokens_counts_zero(idx):
    assert idx.add_documents_batch([("a", "alpha")]) == 1
    idx._tokenize = MagicMock(return_value=[])
    assert idx.add_documents_batch([("a", "!!!")]) == 0
    assert idx.doc_ids == []


def test_add_empty_input_returns_zero(idx):
    idx._rebuild_index = MagicMock()
    assert idx.add_documents_batch([]) == 0
    idx._rebuild_index.assert_not_called()


def test_add_save_failure_returns_none(idx):
    idx._save = MagicMock(return_value=False)
    assert idx.add_documents_batch([("a", "alpha")]) is None
    assert idx.doc_ids == []
```

- [ ] **Step 2: 运行新测试确认失败**

Run: `uv run pytest tests/unit/test_bm25_add_count.py -q`
Expected: FAIL（`True == 3` 断言失败、`is None` 失败）

- [ ] **Step 3: 修改 `add_documents_batch`**

签名与返回：

```python
    def add_documents_batch(
        self,
        documents: List[Union[Tuple[str, str], Tuple[str, str, Optional[str]]]],
    ) -> Optional[int]:
        """...
        Returns:
            实际写入索引的文档数（分词为空而跳过的文档不计；覆盖已有 id 计一次写入，
            但覆盖时新内容分词为空等价于移除，计 0）；失败返回 None（已回滚到批次前状态）。
        """
        if not documents:
            return 0
```

在 `with self._mem_lock:` 内、循环前初始化 `written = 0`；在 `self._pending_ops.append(("add", ...))` 之后（即真正 append 进 `documents/doc_ids/doc_types` 的那一支）执行 `written += 1`；空分词 `continue` 分支不计数。成功分支：

```python
                logger.info(f"Batch added {written} documents to BM25 index")
                return written
```

异常分支 `return None`（其余回滚代码不变）。

- [ ] **Step 4: 修改 `remove_documents_batch`**

```python
    def remove_documents_batch(self, note_ids: List[str]) -> Optional[int]:
        """...
        Returns:
            实际移除的文档数（提交列表中不存在的 id 不计）；空列表或全部 id 不存在时
            返回 0 且不触发重建/落盘；失败返回 None（已回滚到批次前状态）。
        """
        if not note_ids:
            return 0
```

`present` 计算后 `if not present: return 0`；成功分支：

```python
                logger.info(f"Batch removed {len(present)} documents from BM25 index")
                return len(present)
```

异常分支 `return None`。

- [ ] **Step 5: 同步既有断言**

`tests/unit/test_bm25_batch.py`：`assert result is True` → `assert result == 3/1/...` 按用例实际条数；`test_empty_batch_returns_true` 改名 `test_empty_batch_returns_zero` 并断言 `== 0`；`test_handles_duplicate_ids` 内两次调用改为不依赖返回值（或断言 `== 1`）；`test_returns_false_on_error` 改名 `test_returns_none_on_error` 并断言 `is None`；`test_save_failure_rolls_back` 断言 `is None`。

`tests/unit/test_bm25_remove_lot.py`：`is True` → 对应实际删除数（`["a","c"]` → `== 2`；`[]` → `== 0`；`["x","y"]` → `== 0`；`["a","zzz"]` → `== 1`；`["a","a","c"]` → `== 2`）；两个 `is False` → `is None`。

`tests/unit/test_bm25_concurrency.py:216`：`is False` → `is None`。

- [ ] **Step 6: 运行四个文件**

Run: `uv run pytest tests/unit/test_bm25_add_count.py tests/unit/test_bm25_batch.py tests/unit/test_bm25_remove_lot.py tests/unit/test_bm25_concurrency.py -q`
Expected: PASS（后两个文件带 slow/bulk 标记，Fast CI 不选，本机须显式跑一次）

- [ ] **Step 7: Commit**

```bash
git add jfox/bm25_index.py tests/unit/test_bm25_add_count.py tests/unit/test_bm25_batch.py tests/unit/test_bm25_remove_lot.py tests/unit/test_bm25_concurrency.py
git commit -m "refactor(bm25): return actual change counts from batch APIs (#623)"
```

---

### Task 2: execute_repair 报告真实变更数

**Files:**

- Modify: `jfox/indexer.py:461-535`
- Test: `tests/unit/test_index_repair_execute.py`

**Interfaces:**

- Consumes: Task 1 的 `Optional[int]` 返回值。
- Produces: `RepairReport.bm25_removed` / `.bm25_added` 为实际变更数；失败路径仍 `bm25_saved=False` + `failed[]` 条目（计数保持 0）。

- [ ] **Step 1: 写失败测试**

`tests/unit/test_index_repair_execute.py` 的 `FakeBM25` 改为返回计数：

```python
class FakeBM25:
    def __init__(self):
        self.added = []
        self.removed = []
        self.add_result = 0  # None 表示失败
        self.remove_result = 0

    def add_documents_batch(self, docs):
        self.added.append(list(docs))
        if self.add_result is None:
            return None
        return len(docs) if self.add_result == "auto" else self.add_result

    def remove_documents_batch(self, ids):
        self.removed.append(list(ids))
        if self.remove_result is None:
            return None
        return len(ids) if self.remove_result == "auto" else self.remove_result
```

既有用例里 `bm.add_ok` / `bm.remove_ok` 改为 `bm.add_result = None` / `bm.remove_result = None`；
`order` 用例的 lambda 改为 `return "auto"` 语义（`lambda ids: order.append(...) or "auto"`）。

新增：

```python
def test_remove_reports_actual_count_not_submitted(patched_note_loader):
    """BM25 漂移：提交 2 条、实际只删 1 条 → 报告 1，且 success 仍为 true。"""
    vs, bm = FakeVectorStore(), FakeBM25()
    bm.remove_result = 1
    plan = RepairPlan(to_remove=["x", "y"])
    report = execute_repair(plan, vs, bm, config=SimpleNamespace())

    assert report.removed == ["x", "y"]
    assert report.bm25_removed == 1
    assert report.bm25_saved is True
    assert report.failed == []


def test_remove_zero_actual_keeps_success(patched_note_loader):
    """实际删除 0 条不是失败：0 不得被 truthiness 误判。"""
    vs, bm = FakeVectorStore(), FakeBM25()
    bm.remove_result = 0
    report = execute_repair(RepairPlan(to_remove=["ghost"]), vs, bm, config=SimpleNamespace())

    assert report.bm25_removed == 0
    assert report.bm25_saved is True
    assert report.failed == []
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/unit/test_index_repair_execute.py -q`
Expected: FAIL（`bm25_removed == 2` 等用例与新增用例失败）

- [ ] **Step 3: 修改 orphan 分支**

```python
        removed_count = bm25_index.remove_documents_batch(plan.to_remove)
        if removed_count is None:
            report.bm25_saved = False
            report.failed.append(
                {"id": None, "stage": "bm25_remove", "error": "BM25 remove failed"}
            )
        else:
            report.bm25_removed = removed_count
```

- [ ] **Step 4: 修改 missing 分支**

```python
    if docs:
        added_count = bm25_index.add_documents_batch(docs)
        if added_count is None:
            report.bm25_saved = False
            report.failed.append({"id": None, "stage": "bm25_add", "error": "BM25 add failed"})
        else:
            report.bm25_added = added_count
```

- [ ] **Step 5: 运行单测**

Run: `uv run pytest tests/unit/test_index_repair_execute.py tests/unit/test_index_repair_report.py -q`
Expected: PASS

- [ ] **Step 6: 同步 CLI 集成测试里的 patch 返回值**

`tests/integration/test_index_repair_cli.py` 中两处
`patch("jfox.bm25_index.BM25Index.add_documents_batch", return_value=False)` → `return_value=None`
（否则 `False` 会被当成「成功且 0 条」，用例语义静默失效）。

Run: `uv run pytest tests/integration/test_index_repair_cli.py -q -m "not embedding"`
Expected: PASS

- [ ] **Step 7: Commit**

```bash
git add jfox/indexer.py tests/unit/test_index_repair_execute.py tests/integration/test_index_repair_cli.py
git commit -m "fix(index): report actual bm25 change counts in repair (#623)"
```

---

### Task 3: `_write_path_warnings` 纯函数 + add 复用

**Files:**

- Modify: `jfox/cli.py:204-211` 附近新增函数；`jfox/cli.py:893-905` add 的 JSON 分支
- Test: `tests/unit/test_index_write_warnings.py`（新建）

**Interfaces:**

- Produces: `_write_path_warnings(vs) -> dict`，键为 `vector_dimension_warning` / `semantic_index_warning`，仅非空时出现；入参 duck-typed（`getattr`，缺属性视为无告警）。

- [ ] **Step 1: 写失败测试**

```python
"""#620 写路径告警字段组装（纯函数；命名避开 conftest 自动标记关键词）。"""

from types import SimpleNamespace

from jfox.cli import _write_path_warnings


def test_no_warnings_returns_empty():
    assert _write_path_warnings(SimpleNamespace()) == {}


def test_dim_warning_only():
    vs = SimpleNamespace(last_dimension_warning="dim mismatch")
    assert _write_path_warnings(vs) == {"vector_dimension_warning": "dim mismatch"}


def test_embed_warning_only():
    vs = SimpleNamespace(last_embed_warning="no torch")
    assert _write_path_warnings(vs) == {"semantic_index_warning": "no torch"}


def test_both_warnings_kept_separately():
    vs = SimpleNamespace(last_dimension_warning="dim mismatch", last_embed_warning="no torch")
    assert _write_path_warnings(vs) == {
        "vector_dimension_warning": "dim mismatch",
        "semantic_index_warning": "no torch",
    }
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/unit/test_index_write_warnings.py -q`
Expected: FAIL（`ImportError: cannot import name '_write_path_warnings'`）

- [ ] **Step 3: 实现纯函数**

放在 `_index_status_payload` 之后：

```python
def _write_path_warnings(vs) -> dict:
    """#620 写路径告警字段（add / repair JSON 共用；条件写入，空值不出现）。

    入参 duck-typed：缺属性或值为 None 视为无告警。
    """
    warnings = {}
    dim_warning = getattr(vs, "last_dimension_warning", None)
    if dim_warning:
        warnings["vector_dimension_warning"] = dim_warning
    embed_warning = getattr(vs, "last_embed_warning", None)
    if embed_warning:
        warnings["semantic_index_warning"] = embed_warning
    return warnings
```

- [ ] **Step 4: add 的 JSON 分支改用它**

`jfox/cli.py` 的 add JSON 分支：

```python
        if output_format == "json":
            result.update(_write_path_warnings(get_vector_store()))
            print(output_json(result))
```

删除原先两段 `dim_warning` / `embed_warning` 的 if 块（table 分支的文案逐字保留，不动）。

- [ ] **Step 5: 运行单测 + add 回归**

Run: `uv run pytest tests/unit/test_index_write_warnings.py -q`
Expected: PASS

Run: `uv run pytest tests/integration/test_no_embed_degradation.py -q`
Expected: PASS（前置：无 sentence-transformers 环境；本机 `is_local_embed_available()` 为 False 可直接跑，装了 embed extra 时用 `.venv-noembed/bin/python -m pytest`；输出不得是整文件 skip）

- [ ] **Step 6: Commit**

```bash
git add jfox/cli.py tests/unit/test_index_write_warnings.py
git commit -m "refactor(cli): share write-path warning fields between add and repair (#620)"
```

---

### Task 4: repair CLI 透出告警（JSON + table）

**Files:**

- Modify: `jfox/cli.py:3120-3200` repair 分支
- Test: `tests/integration/test_index_repair_cli.py`

**Interfaces:**

- Consumes: Task 3 的 `_write_path_warnings`。
- Produces: `index repair --json` 出现可选 `vector_dimension_warning` / `semantic_index_warning`；table 模式打印 `⚠ <原文>`。

- [ ] **Step 1: 写失败测试**

在 `tests/integration/test_index_repair_cli.py` 增加（命名避开 `vector`/`semantic`）：

```python
def _fake_execute_with_warnings(dim=None, embed=None):
    from jfox.indexer import RepairReport

    def fake(plan, vs, bm, cfg):
        vs.last_dimension_warning = dim
        vs.last_embed_warning = embed
        return RepairReport(noop=True)

    return fake


class TestRepairWarnings:
    def test_dim_warning_in_json(self, cli):
        _reset_global_config_cache()
        with patch("jfox.indexer.execute_repair", side_effect=_fake_execute_with_warnings(dim="维度不匹配")):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        assert r.exit_code == 0, r.output
        assert json.loads(r.output)["vector_dimension_warning"] == "维度不匹配"

    def test_embed_warning_in_json(self, cli):
        _reset_global_config_cache()
        with patch("jfox.indexer.execute_repair", side_effect=_fake_execute_with_warnings(embed="无 torch")):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        assert json.loads(r.output)["semantic_index_warning"] == "无 torch"

    def test_no_warning_keys_when_clean(self, cli):
        _reset_global_config_cache()
        r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        data = json.loads(r.output)
        assert "vector_dimension_warning" not in data
        assert "semantic_index_warning" not in data

    def test_table_shows_dim_warning(self, cli):
        _reset_global_config_cache()
        with patch("jfox.indexer.execute_repair", side_effect=_fake_execute_with_warnings(dim="维度不匹配")):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name])
        assert "维度不匹配" in r.output
        assert "⚠" in r.output

    def test_actual_count_in_json(self, cli):
        """ghost orphan + BM25 实际删除 0 → bm25_removed 0，不虚报。"""
        _reset_global_config_cache()

        def fake_verify(self):
            return {
                "total_files": 0, "valid_files": 0, "unique_ids": 0, "total_indexed": 1,
                "unreadable_files": [], "duplicate_ids": [],
                "missing_from_index": [], "orphaned_in_index": ["ghost"],
                "healthy": False, "checked": "vector_store",
            }

        with (
            patch("jfox.indexer.Indexer.verify_index", fake_verify),
            patch("jfox.vector_store.VectorStore.get_all_ids", return_value=["ghost"]),
            patch("jfox.vector_store.VectorStore.delete_notes_batch", return_value=True),
            patch("jfox.bm25_index.BM25Index.remove_documents_batch", return_value=0),
            patch("jfox.embedding_backend.is_embedding_service_available", return_value=True),
        ):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        assert r.exit_code == 0, r.output
        data = json.loads(r.output)
        assert data["bm25_removed"] == 0
        assert data["success"] is True
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/integration/test_index_repair_cli.py -q -k "warning or count"`
Expected: FAIL（字段缺失）

- [ ] **Step 3: JSON 分支接线**

`jfox/cli.py` repair 分支，在 `result = report.to_dict()` 之后：

```python
            result.update(_write_path_warnings(vector_store))
```

- [ ] **Step 4: table 分支打印告警**

在 table 输出的统计行之后、`_print_repair_id_list` 之前：

```python
                for warning in result.get("vector_dimension_warning"), result.get(
                    "semantic_index_warning"
                ):
                    if warning:
                        console.print(f"  [yellow]⚠ {warning}[/yellow]")
                if result.get("vector_dimension_warning"):
                    console.print(
                        "  [yellow]向量索引写入被拒绝，需 `jfox index rebuild`（先确认 embedding 模型一致）[/yellow]"
                    )
```

- [ ] **Step 5: 运行集成测试**

Run: `uv run pytest tests/integration/test_index_repair_cli.py -q -m "not embedding"`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add jfox/cli.py tests/integration/test_index_repair_cli.py
git commit -m "feat(index): surface write-path warnings from repair (#620)"
```

---

### Task 5: status 计数透出 + 文档 + 静态契约

**Files:**

- Modify: `jfox/cli.py:204-211`（`_index_status_payload`）、`jfox/cli.py:2940-2952`（status table）
- Modify: `docs/json-schemas.md:57`（status 与 repair 两个子句）
- Test: `tests/unit/test_index_status_payload.py`、`tests/integration/test_index_status_persist.py`、`tests/unit/schema_contract/test_index.py`

**Interfaces:**

- Consumes: `index_state.json` 既有 `repaired` / `removed` 键。
- Produces: status payload 平铺 `last_repair_repaired` / `last_repair_removed`（`int|None`）；table `Last Repair` 形如 `2026-12-03T08:45:00 (12 repaired, 0 removed)`，计数任一为 None 时退回裸 ISO。

- [ ] **Step 1: 写失败测试**

`tests/unit/test_index_status_payload.py` 新增/修改：

```python
def test_payload_repair_counts_default_none():
    payload = _index_status_payload({}, {}, None)
    assert payload["last_repair_repaired"] is None
    assert payload["last_repair_removed"] is None


def test_payload_repair_counts_from_state():
    payload = _index_status_payload(
        {}, {}, {"last_repair": "2026-12-02T12:00:00", "repaired": 3, "removed": 1}
    )
    assert payload["last_repair_repaired"] == 3
    assert payload["last_repair_removed"] == 1
```

并把 `test_payload_fields_and_none_state` 的精确集合改为：

```python
    assert set(payload) == {
        "vector_store",
        "bm25_indexed",
        "last_rebuild",
        "last_repair",
        "last_repair_repaired",
        "last_repair_removed",
    }
```

`tests/integration/test_index_status_persist.py`：

- `test_status_json_fields_no_dead_fields` 的 `set(data)` 加入 `last_repair_repaired`、`last_repair_removed`，并断言两者为 `None`。
- 新增 table 计数与旧 state 回退：

```python
    def test_status_table_shows_repair_counts(self, cli):
        self._reset_global_config_cache()
        from jfox.config import config, use_kb

        with use_kb(cli.kb_name):
            from jfox.index_state import save_index_state

            save_index_state(
                {"last_repair": "2026-12-03T08:45:00", "repaired": 12, "removed": 0}, config
            )
        r = runner.invoke(app, ["index", "status", "--kb", cli.kb_name])
        assert "(12 repaired, 0 removed)" in r.output

    def test_status_table_legacy_state_without_counts(self, cli):
        self._reset_global_config_cache()
        from jfox.config import config, use_kb

        with use_kb(cli.kb_name):
            from jfox.index_state import save_index_state

            save_index_state({"last_repair": "2026-12-03T08:45:00"}, config)
        r = runner.invoke(app, ["index", "status", "--kb", cli.kb_name])
        assert "2026-12-03T08:45:00" in r.output
        assert "None repaired" not in r.output
        assert "None removed" not in r.output
```

`tests/unit/schema_contract/test_index.py`：status 子串改为新字段，并新增 repair 子句断言：

```python
def test_index_status_fields_documented():
    text = DOC.read_text(encoding="utf-8")
    assert (
        "`status`：`success, vector_store, bm25_indexed, last_rebuild, last_repair, "
        "last_repair_repaired, last_repair_removed`" in text
    )


def test_index_repair_fields_documented():
    text = DOC.read_text(encoding="utf-8")
    assert "vector_dimension_warning, semantic_index_warning" in text
    assert "实际变更数" in text
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/unit/test_index_status_payload.py tests/integration/test_index_status_persist.py tests/unit/schema_contract/test_index.py -q`
Expected: FAIL（键缺失 / 子串不匹配）

- [ ] **Step 3: 扩 payload**

```python
def _index_status_payload(vs_stats: dict, bm25_stats: dict, state: Optional[dict]) -> dict:
    """#539 组装 index status 输出（纯函数，JSON/table 两态共用取数源）。"""
    state = state or {}
    return {
        "vector_store": vs_stats,
        "bm25_indexed": bm25_stats.get("indexed", 0),
        "last_rebuild": state.get("last_rebuild"),
        "last_repair": state.get("last_repair"),
        "last_repair_repaired": state.get("repaired"),
        "last_repair_removed": state.get("removed"),
    }
```

- [ ] **Step 4: table 渲染**

```python
                repaired = payload.get("last_repair_repaired")
                removed = payload.get("last_repair_removed")
                last_repair = payload.get("last_repair")
                if last_repair and repaired is not None and removed is not None:
                    last_repair_display = f"{last_repair} ({repaired} repaired, {removed} removed)"
                else:
                    last_repair_display = str(last_repair or "Never")
                table.add_row("Last Repair", last_repair_display)
```

- [ ] **Step 5: 改文档**

`docs/json-schemas.md:57` 同一行两处：

- status 子句：`status`：`success, vector_store, bm25_indexed, last_rebuild, last_repair, last_repair_repaired, last_repair_removed`（后两键为上次 repair 的计数，int 或 null）；
- repair 子句：在 `bm25_added, bm25_removed, bm25_saved` 前补「`bm25_added`/`bm25_removed` 为实际变更数（非提交数）」，并在末尾补「+ 可选 `vector_dimension_warning, semantic_index_warning`」。

- [ ] **Step 6: 跑静态契约 + 全量相关 + lint**

Run: `uv run pytest tests/unit/test_index_status_payload.py tests/integration/test_index_status_persist.py tests/unit/schema_contract/ -q`
Expected: PASS

Run: `npx --yes markdownlint-cli2`
Expected: 0 error

- [ ] **Step 7: Commit**

```bash
git add jfox/cli.py docs/json-schemas.md tests/unit/test_index_status_payload.py tests/integration/test_index_status_persist.py tests/unit/schema_contract/test_index.py
git commit -m "feat(index): surface last repair counts in status (#624)"
```

---

## Final gate（Task 5 之后）

- [ ] `uv run black --check jfox tests`
- [ ] `uv run ruff check jfox tests`
- [ ] `npx --yes markdownlint-cli2`
- [ ] `uv run pytest tests/unit/test_bm25_add_count.py tests/unit/test_bm25_batch.py tests/unit/test_bm25_remove_lot.py tests/unit/test_bm25_concurrency.py tests/unit/test_index_repair_execute.py tests/unit/test_index_repair_plan.py tests/unit/test_index_repair_report.py tests/unit/test_index_status_payload.py tests/unit/test_index_write_warnings.py tests/unit/schema_contract/ -q`
- [ ] `uv run pytest tests/integration/test_index_repair_cli.py -q -m "not embedding"`
- [ ] `uv run pytest tests/integration/test_no_embed_degradation.py -q`（需无 embed 环境）
- [ ] 逐条对账 spec §9 A1–A12 并记录实际命令与结果
