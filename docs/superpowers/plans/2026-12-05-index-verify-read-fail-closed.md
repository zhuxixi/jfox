# verify 读失败 fail-closed 实现计划（#622）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 `Indexer.verify_index()` 在目录枚举、单文件读取、向量库 id 清单任一读取失败时返回 `error`，使 `jfox index repair` 在该状态下零写入。

**Architecture:** 把三处「吞掉读取失败」的实现改成可选严格语义（`get_all_ids(strict=)`、`_parse_frontmatter_only(strict=)`、新增 `_list_note_files()` 用 `os.walk(onerror=)`），`verify_index()` 捕获后返回 `{"error": ...}`。既有链路 `plan_repair()` 抛 `ValueError` → CLI `{success:false}` + exit 1，无需改动。

**Tech Stack:** Python 3.10+、pytest、Typer CliRunner、`os.walk` / `fnmatch`（标准库）。

**Spec:** `docs/superpowers/specs/2026-12-05-index-verify-read-fail-closed-design.md`

## Global Constraints

- 不新增依赖、不改 JSON 契约、不改 CLI 参数与退出码、无数据迁移。
- `get_all_ids()` 与 `_parse_frontmatter_only()` 的**默认**行为必须与现状逐字节等价（吞错）。
- `jfox/indexer.py` 模块顶层新增 `import os`、`import fnmatch`；禁止把 `import os` 写进函数体（A5 的 monkeypatch 目标依赖模块属性）。
- 错误文案固定：`Notes directory read failed: <e>` / `Note file read failed: <e>` / `Vector store read failed: <e>`；`notes_dir` 非目录仍是 `Notes directory not found`。
- 测试全部走 fake / monkeypatch，不加载 embedding、不启动 daemon、不依赖真实权限（CI 可能是 root 或 Windows）。
- 工作目录：`/home/elling/work/git-repo/jfox/.pi/worktrees/issue-622-index-verify-read-fail-closed`，所有命令在该目录执行。
- commit message 用 conventional commits（英文）。

## Review Focus

1. **不可读子目录**：`notes_dir` 下某个子目录 `chmod 000` 时，用户期望 `verify` 报错并说明原因，而不是把它当成「这些笔记不存在」。
2. **单文件不可读**：一个笔记文件读失败时，期望 `verify` 指出该文件，而不是把它的索引条目判成孤儿。
3. **向量库读异常**：Chroma 抛错时，期望 `repair` 零写入，而不是全库重嵌。
4. **`notes_dir` 被文件顶替**（路径配错）：期望报 `Notes directory not found`，而不是「0 文件 → 全 orphan」。
5. **Windows 上 `.MD` 笔记**：期望与 `rglob("*.md")` 同样的可见性（大小写不敏感），不能因为换实现而漏枚举。

---

### Task 1: `VectorStore.get_all_ids(strict=)`（A1, A2）

**Files:**

- Modify: `jfox/vector_store.py:315-327`
- Test: `tests/unit/test_vector_store_get_all_ids.py`（新建）

**Interfaces:**

- Produces: `VectorStore.get_all_ids(strict: bool = False) -> List[str]`；`strict=True` 时读取异常原样上抛，默认吞错返回 `[]`。

- [ ] **Step 1: 写失败测试**

```python
"""get_all_ids 的 strict 语义单测（#622）：默认吞错、strict 上抛。"""

import pytest

from jfox.vector_store import VectorStore

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _RaisingCollection:
    def get(self, include=None):
        raise RuntimeError("chroma read failed")


class _IdsCollection:
    def get(self, include=None):
        return {"ids": ["a", "b"]}


def _store_with(collection):
    """绕过 Chroma 初始化：get_all_ids 只读 self.collection。"""
    store = VectorStore.__new__(VectorStore)
    store.collection = collection
    return store


def test_strict_raises_on_collection_error():
    store = _store_with(_RaisingCollection())
    with pytest.raises(RuntimeError, match="chroma read failed"):
        store.get_all_ids(strict=True)


def test_default_swallows_and_returns_empty():
    store = _store_with(_RaisingCollection())
    assert store.get_all_ids() == []


def test_returns_ids_when_available():
    store = _store_with(_IdsCollection())
    assert store.get_all_ids(strict=True) == ["a", "b"]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_vector_store_get_all_ids.py -q`
Expected: FAIL（`get_all_ids` 收到未知关键字 `strict`）

- [ ] **Step 3: 实现**

```python
    def get_all_ids(self, strict: bool = False) -> List[str]:
        """获取所有索引的笔记 ID。

        Args:
            strict: True 时读取失败直接上抛（verify 对账用 fail-closed）；
                False（默认）保持历史语义：记日志并返回空列表。
        """
        if self.collection is None:
            self.init()

        try:
            # 获取所有数据
            collection = self.collection
            assert collection is not None
            result = collection.get(include=[])
            return result.get("ids") or []
        except Exception as e:
            if strict:
                raise
            logger.error(f"Failed to get all IDs: {e}")
            return []
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_vector_store_get_all_ids.py -q`
Expected: 3 passed

- [ ] **Step 5: 提交**

```bash
git add jfox/vector_store.py tests/unit/test_vector_store_get_all_ids.py
git commit -m "fix(index): add strict mode to VectorStore.get_all_ids (#622)"
```

---

### Task 2: `_list_note_files()` 枚举函数（A3, A3b, A3c, A4）

**Files:**

- Modify: `jfox/indexer.py:11-13`（imports）、`jfox/indexer.py` 模块级新增函数（放在 `plan_repair` 之前）
- Test: `tests/unit/test_indexer_verify.py`（追加 `TestNoteFileEnumeration`）

**Interfaces:**

- Produces: `jfox.indexer._list_note_files(notes_dir: Path) -> List[Path]`；排序、只含 `.md`、任一目录枚举失败抛 `OSError`。

- [ ] **Step 1: 写失败测试**

在 `tests/unit/test_indexer_verify.py` 顶部 import 追加：

```python
import os

from jfox.indexer import Indexer, _list_note_files
```

（保留原有 `from jfox.indexer import Indexer`，合并成一行。）

追加测试类：

```python
class TestNoteFileEnumeration:
    """_list_note_files：递归枚举 + 失败即抛（#622 路径 B）"""

    def test_nested_sorted(self, tmp_path):
        (tmp_path / "permanent").mkdir()
        (tmp_path / "permanent" / "b.md").write_text("x", encoding="utf-8")
        (tmp_path / "sub" / "deep").mkdir(parents=True)
        (tmp_path / "sub" / "deep" / "a.md").write_text("x", encoding="utf-8")
        (tmp_path / "skip.txt").write_text("x", encoding="utf-8")

        files = _list_note_files(tmp_path)
        assert files == sorted(
            [tmp_path / "permanent" / "b.md", tmp_path / "sub" / "deep" / "a.md"]
        )

    def test_walk_error_raises(self, tmp_path, monkeypatch):
        import jfox.indexer as ix

        def fake_walk(path, onerror=None, **kwargs):
            onerror(PermissionError(13, "Permission denied", str(path)))
            return iter(())

        monkeypatch.setattr(ix.os, "walk", fake_walk)
        with pytest.raises(PermissionError):
            _list_note_files(tmp_path)

    @pytest.mark.skipif(os.name == "nt", reason="POSIX 大小写敏感断言")
    def test_uppercase_extension_posix_only(self, tmp_path):
        (tmp_path / "NOTE.MD").write_text("x", encoding="utf-8")
        assert _list_note_files(tmp_path) == []

    def test_windows_semantics_via_normcase(self, tmp_path, monkeypatch):
        """模拟 Windows 的 normcase：fnmatch 实现通过，字面 endswith('.md') 实现失败。"""
        (tmp_path / "NOTE.MD").write_text("x", encoding="utf-8")
        monkeypatch.setattr(os.path, "normcase", str.lower)
        assert _list_note_files(tmp_path) == [tmp_path / "NOTE.MD"]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_indexer_verify.py::TestNoteFileEnumeration -q`
Expected: FAIL（`ImportError: cannot import name '_list_note_files'`）

- [ ] **Step 3: 实现**

顶部 import 区改为：

```python
import fnmatch
import os
import threading
import time
```

在 `def plan_repair(` 之前新增：

```python
def _list_note_files(notes_dir: Path) -> List[Path]:
    """递归列出笔记文件；任一目录枚举失败即抛 OSError（#622 fail-closed）。

    Path.rglob() 在子目录不可读时静默跳过该子树（实测 Python 3.13），把
    「读不到」伪装成「没有笔记」，repair 据此会把整棵子树的 id 判成孤儿。
    os.walk 的 onerror 能拿到 PermissionError，因此用它枚举并 fail-closed。
    """
    errors: List[OSError] = []
    files: List[Path] = []
    for root, _dirs, names in os.walk(notes_dir, onerror=errors.append):
        for name in names:
            if fnmatch.fnmatch(name, "*.md"):
                files.append(Path(root) / name)
    if errors:
        raise errors[0]
    files.sort()
    return files
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_indexer_verify.py::TestNoteFileEnumeration -q`
Expected: 4 passed（POSIX）或 3 passed + 1 skipped（Windows）

- [ ] **Step 5: 提交**

```bash
git add jfox/indexer.py tests/unit/test_indexer_verify.py
git commit -m "fix(index): add fail-closed note file enumeration (#622)"
```

---

### Task 3: `_parse_frontmatter_only(strict=)`（A14）

**Files:**

- Modify: `jfox/note_index.py:91-127`
- Test: `tests/unit/test_note_index.py`（追加 `TestParseFrontmatterStrict`）

**Interfaces:**

- Produces: `_parse_frontmatter_only(filepath: Path, strict: bool = False) -> Optional[dict]`；`strict=True` 时 `OSError` 上抛，YAML / Unicode / AttributeError 仍返回 `None`。

- [ ] **Step 1: 写失败测试**

追加：

```python
class TestParseFrontmatterStrict:
    """#622：strict=True 只让读取失败上抛，内容失败仍返回 None"""

    def _note(self, tmp_path, name="a.md"):
        p = tmp_path / name
        p.write_text(
            "---\nid: '1'\ntitle: t\ntype: permanent\n---\n\nbody\n", encoding="utf-8"
        )
        return p

    def test_strict_raises_on_oserror(self, tmp_path, monkeypatch):
        p = self._note(tmp_path)

        def boom(*args, **kwargs):
            raise PermissionError(13, "Permission denied", str(p))

        monkeypatch.setattr("builtins.open", boom)
        with pytest.raises(PermissionError):
            _parse_frontmatter_only(p, strict=True)

    def test_default_swallows_oserror(self, tmp_path, monkeypatch):
        p = self._note(tmp_path)

        def boom(*args, **kwargs):
            raise PermissionError(13, "Permission denied", str(p))

        monkeypatch.setattr("builtins.open", boom)
        assert _parse_frontmatter_only(p) is None

    def test_strict_keeps_yaml_error_as_none(self, tmp_path):
        p = tmp_path / "bad.md"
        p.write_text("---\nid: [unclosed\ntype: permanent\n---\n\nbody\n", encoding="utf-8")
        assert _parse_frontmatter_only(p, strict=True) is None

    def test_strict_keeps_unicode_error_as_none(self, tmp_path):
        p = tmp_path / "bad-encoding.md"
        p.write_bytes(b"---\nid: \xff\xfe\ntype: permanent\n---\n\nbody\n")
        assert _parse_frontmatter_only(p, strict=True) is None
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_note_index.py::TestParseFrontmatterStrict -q`
Expected: FAIL（未知关键字 `strict`）

- [ ] **Step 3: 实现**

```python
def _parse_frontmatter_only(filepath: Path, strict: bool = False) -> Optional[dict]:
    """只读取 frontmatter 部分，不解析正文内容。

    Args:
        filepath: 笔记文件路径
        strict: True 时读取失败（OSError）原样上抛（verify 对账用 fail-closed，
            #622）；False（默认）任何异常都返回 None。

    Returns:
        解析后的 frontmatter dict，解析失败返回 None
    """
    try:
        with open(filepath, "r", encoding="utf-8-sig") as f:
            ...（函数体不变）...
    except (yaml.YAMLError, UnicodeDecodeError, OSError, AttributeError) as e:
        if strict and isinstance(e, OSError):
            raise
        return None
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_note_index.py -q`
Expected: 全绿（含新增 4 条）

- [ ] **Step 5: 提交**

```bash
git add jfox/note_index.py tests/unit/test_note_index.py
git commit -m "fix(index): add strict mode to frontmatter-only parser (#622)"
```

---

### Task 4: `verify_index()` 接线（A5, A6, A7, A11, A12, A15）

**Files:**

- Modify: `jfox/indexer.py:342-395`（`verify_index`）
- Test: `tests/unit/test_indexer_verify.py`（扩展 `FakeVectorStore`，追加 `TestReadFailureFailsClosed`）

**Interfaces:**

- Consumes: `_list_note_files`（Task 2）、`_parse_frontmatter_only(strict=True)`（Task 3）、`get_all_ids(strict=True)`（Task 1）。
- Produces: `verify_index()` 在四类读失败下返回 `{"error": "<文案>: <原因>"}`；成功路径返回结构与现状一致。

- [ ] **Step 1: 扩展 fake + 写失败测试**

把 `FakeVectorStore` 改为：

```python
class FakeVectorStore(VectorStore):
    """verify_index 只调用 get_all_ids()；假对象避开 ChromaDB/embedding 依赖"""

    def __init__(self, ids, strict_error=None):
        self._ids = list(ids)
        self._strict_error = strict_error

    def get_all_ids(self, strict=False):
        if strict and self._strict_error is not None:
            raise self._strict_error
        return list(self._ids)
```

在文件末尾追加：

```python
class TestReadFailureFailsClosed:
    """#622：读取失败返回 error，绝不返回可被 repair 消费的差集"""

    def test_vector_read_failure(self, indexer):
        indexer.vector_store = FakeVectorStore(
            [], strict_error=RuntimeError("chroma read failed")
        )
        result = indexer.verify_index()
        assert result["error"].startswith("Vector store read failed:")
        assert "missing_from_index" not in result

    def test_dir_read_failure(self, indexer, monkeypatch):
        import jfox.indexer as ix

        def fake_walk(path, onerror=None, **kwargs):
            onerror(PermissionError(13, "Permission denied", str(path)))
            return iter(())

        monkeypatch.setattr(ix.os, "walk", fake_walk)
        result = indexer.verify_index()
        assert result["error"].startswith("Notes directory read failed:")
        assert "orphaned_in_index" not in result

    def test_file_read_failure(self, indexer, monkeypatch):
        import jfox.note_index as ni

        write_note(indexer.config.notes_dir, "permanent/a.md", "202601010000000001")

        def boom(*args, **kwargs):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(ni, "_parse_frontmatter_only", boom)
        result = indexer.verify_index()
        assert result["error"].startswith("Note file read failed:")
        assert "orphaned_in_index" not in result

    def test_dir_failure_wins_over_vector_failure(self, indexer, monkeypatch):
        import jfox.indexer as ix

        def fake_walk(path, onerror=None, **kwargs):
            onerror(PermissionError(13, "Permission denied", str(path)))
            return iter(())

        monkeypatch.setattr(ix.os, "walk", fake_walk)
        indexer.vector_store = FakeVectorStore([], strict_error=RuntimeError("boom"))
        result = indexer.verify_index()
        assert result["error"].startswith("Notes directory read failed:")

    def test_notes_dir_is_file(self, tmp_path):
        import shutil

        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        shutil.rmtree(cfg.notes_dir)
        cfg.notes_dir.write_text("not a dir", encoding="utf-8")
        idx = Indexer(cfg, FakeVectorStore([]))
        assert idx.verify_index() == {"error": "Notes directory not found"}

    def test_parse_failure_orphans_indexed_id(self, indexer):
        """内容不可用（无 id）不 fail-closed：与 rebuild 一致，其索引 id 判孤儿。"""
        nid = "202601010000000002"
        p = write_note(indexer.config.notes_dir, "permanent/x.md", nid)
        indexer.vector_store = FakeVectorStore([nid])
        p.write_text("---\ntitle: no id\ntype: permanent\n---\n\nbody\n", encoding="utf-8")

        result = indexer.verify_index()
        assert nid in result["orphaned_in_index"]
        assert str(p) in result["unreadable_files"]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_indexer_verify.py::TestReadFailureFailsClosed -q`
Expected: FAIL（fake 的 strict 参数尚未被生产代码调用；目录/文件失败路径仍返回差集）

- [ ] **Step 3: 实现**

`verify_index()` 主体改为：

```python
        notes_dir = Path(self.config.notes_dir)
        if not notes_dir.is_dir():
            return {"error": "Notes directory not found"}

        # 按 frontmatter 真实 id 收集文件（文件名格式无关）
        # 解析失败的文件计入 unreadable，不参与对账
        try:
            note_files = _list_note_files(notes_dir)
        except OSError as e:
            return {"error": f"Notes directory read failed: {e}"}

        id_to_files: Dict[str, List[str]] = {}
        unreadable_files: List[str] = []
        for f in note_files:
            try:
                fm = _parse_frontmatter_only(f, strict=True)
            except OSError as e:
                return {"error": f"Note file read failed: {e}"}
            if fm is None or not fm.get("id"):
                unreadable_files.append(str(f))
                continue
            note_id = str(fm["id"])
            id_to_files.setdefault(note_id, []).append(str(f))
        ...
        try:
            indexed_ids = set(self.vector_store.get_all_ids(strict=True))
        except Exception as e:
            return {"error": f"Vector store read failed: {e}"}
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_indexer_verify.py -q`
Expected: 全绿（既有 14 条 + 新增 6 条）

- [ ] **Step 5: 提交**

```bash
git add jfox/indexer.py tests/unit/test_indexer_verify.py
git commit -m "fix(index): fail closed when verify cannot read dir/file/vector ids (#622)"
```

---

### Task 5: 传导链路测试（A8, A9）

**Files:**

- Test: `tests/unit/test_index_repair_plan.py`（追加参数化用例）
- Test: `tests/integration/test_index_repair_cli.py`（追加 CLI 接线用例）

**Interfaces:**

- Consumes: `verify_index()` 的 error 文案（Task 4）、`plan_repair()` 现状、CLI repair 分支现状。

- [ ] **Step 1: 写失败测试**

`tests/unit/test_index_repair_plan.py` 的 `TestPlanRepair` 内追加：

```python
    @pytest.mark.parametrize(
        "message",
        [
            "Notes directory read failed: [Errno 13] Permission denied: '/notes'",
            "Note file read failed: [Errno 13] Permission denied: '/notes/a.md'",
            "Vector store read failed: chroma boom",
        ],
    )
    def test_verify_read_failure_messages_propagate(self, message):
        with pytest.raises(ValueError) as excinfo:
            plan_repair({"error": message}, embedding_available=True)
        assert str(excinfo.value) == message
```

`tests/integration/test_index_repair_cli.py` 追加（顶部 import 补 `MagicMock`：`from unittest.mock import MagicMock, patch`）：

```python
    def test_verify_error_never_calls_execute_repair(self, cli, monkeypatch):
        """A9：verify 返回 error 时 repair 必须零写入（不进入 execute_repair）。"""
        _reset_global_config_cache()
        import jfox.indexer as ix

        calls = MagicMock()
        monkeypatch.setattr(ix, "execute_repair", calls)
        monkeypatch.setattr(
            ix.Indexer,
            "verify_index",
            lambda self: {"error": "Vector store read failed: boom"},
        )

        r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])

        assert r.exit_code == 1
        assert json.loads(r.output) == {
            "success": False,
            "error": "Vector store read failed: boom",
        }
        assert calls.call_count == 0
```

- [ ] **Step 2: 跑测试确认（应直接通过或暴露接线缺口）**

Run:
`uv run pytest tests/unit/test_index_repair_plan.py tests/integration/test_index_repair_cli.py -q`
Expected: 全绿。若 `test_verify_error_never_calls_execute_repair` 失败（`execute_repair` 被调用），说明 CLI 接线与 spec §5.5 不符，**停下报告**，不得改测试迁就实现。

- [ ] **Step 3: 提交**

```bash
git add tests/unit/test_index_repair_plan.py tests/integration/test_index_repair_cli.py
git commit -m "test(index): pin verify read-failure propagation and zero-write repair (#622)"
```

---

### Task 6: 全量门禁（A10）

**Files:** 无（只跑检查）

- [ ] **Step 1: 相关测试套件**

Run:

```bash
uv run pytest tests/unit/test_indexer_verify.py tests/unit/test_vector_store_get_all_ids.py \
  tests/unit/test_note_index.py tests/unit/test_index_repair_plan.py \
  tests/unit/test_index_repair_execute.py tests/integration/test_index_repair_cli.py -q
```

Expected: 全绿

- [ ] **Step 2: lint + 格式 + 文档**

```bash
uv run ruff check jfox/ tests/
uv run black --check jfox/ tests/
uv run python scripts/generate_docs.py && git diff --exit-code && \
  test -z "$(git ls-files --others --exclude-standard -- docs/cli-reference.md docs/plugin-inventory.md)"
npx --yes markdownlint-cli2@0.23.2 "**/*.md" "#node_modules" "#.venv"
```

Expected: 全部通过

- [ ] **Step 3: 无改动则无需提交；若 black 自动修复过，单独提交**

```bash
git status --short
```
