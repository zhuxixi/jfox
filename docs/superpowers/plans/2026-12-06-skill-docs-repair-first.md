# Skill Docs Repair-First Implementation Plan（#621）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 9 份 SKILL.md、README、`docs/installation.md`、`docs/troubleshooting.md` 对「索引不一致该跑什么」只有一个 repair-first 口径，并用一条静态测试守住被删掉的旧措辞不再回来。

**Architecture:** 纯文档逐句替换（repair-first 口径 + repair 的边界与 rebuild 的保留场景，按文件类型分层；终审后见 spec v3 §8）+ 新增一个静态测试模块 `tests/unit/test_skill_docs_repair_first.py`：纯函数 `find_stale_lines` 负责旧措辞的子串匹配，`iter_skill_docs` / `EXTRA_DOCS` 负责文件集，正面断言用逐文件子串与「命令 + 注释」多行 regex 成对钉住，先汇总全部违规再一次断言。无运行时代码改动，无 JSON / CLI 契约变更。

**Tech Stack:** Markdown、markdownlint-cli2 v0.23.2、pytest（unit + static 断言）、black / ruff。

**Spec:** `docs/superpowers/specs/2026-12-06-skill-docs-repair-first-design.md`

> **Fix wave 1（终审后）**：Task 2 / Task 3 写入的措辞按 spec v3 §8 整体替换（见 `.superpowers/sdd/2026-12-06-skill-docs-repair-first/fix-wave-1-brief.md`，未入库）；下方任务块保留执行时的原文，仅作历史记录。

## Global Constraints

- 基线 main@`96f8c2a`；行号以 spec §8 为准，动手前先 `rg -n` 复核。
- rebuild 触发条件只有一份清单，中文定句与英文定句逐字取自 spec §8 开头，不得按受众裁剪。
- 保持每个文件的原有语言与句末标点风格：cc-plugin manage 中文 / search 英文；kimi-plugin jfox-manage 中文 / jfox-search 英文 / using-jfox 中文；pi 版 jfox-common 中文、jfox-search 英文；kimi-cli 两份英文。pi 与 kimi-cli 版 search 的错误列表不带句末句点，cc / kimi 版带。
- 健康检查命令清单的注释列宽度以该文件现有清单为准（jfox-manage 更宽）；`jfox index rebuild-bm25`（jfox-manage:484）与 `jfox-manage:433` 切换模型句不动。
- 新增测试的文件名、函数名不得含 `vector` / `semantic` / `embedding` / `search` / `suggest` / `query` / `bulk` / `batch` / `large` / `many`（conftest 按 nodeid 子串自动打标，命中即被 Fast CI 静默 deselect）；不按被测文件 parametrize。
- 技能子树只从 `REPO_ROOT/packages` 与 `REPO_ROOT/skills-recommend` rglob `SKILL.md`，不从 `REPO_ROOT` 整树 rglob。
- 不改运行时代码、生成文档（`docs/cli-reference.md`、`docs/plugin-inventory.md`）、CLAUDE.md / AGENTS.md；不 bump 插件版本号。
- commit 用英文 conventional commits；`git add` 按文件，不用 `git add -A`。
- 门禁命令（Task 3 末尾逐一执行）：`uv run pytest tests/unit/test_skill_docs_repair_first.py -m "not embedding and not slow" -q` → `3 passed` 且无 `deselected`；`uv run pytest tests/integration/test_plugin_inventory.py -q`；`uv run python scripts/generate_docs.py && git diff --exit-code -- docs/cli-reference.md docs/plugin-inventory.md`；`npx --yes markdownlint-cli2@0.23.2 "**/*.md" "#node_modules" "#.venv"`；`uv run black --check tests/unit/test_skill_docs_repair_first.py`；`uv run ruff check tests/unit/test_skill_docs_repair_first.py`。
- 所有命令在 worktree 根目录执行：`Work from: /home/elling/work/git-repo/jfox/.pi/worktrees/issue-621-skill-docs-repair-first`。

## Review Focus

1. 英文文件里混入中文句、或中文文件里混入英文句——Task 3 的 A2 逐文件精确子串能拦住；reviewer 对照上面的语言表再看一眼 diff。
2. pi / kimi-cli 版 search 的错误行被误加句末句点，或 cc / kimi 版被误删句点——A2 用不带句点的前缀断言，钉不住这一点，Task 2 的 reviewer 核对 diff。
3. jfox-manage 健康检查清单的注释列被照抄成 cc manage 的宽度（错位）——无自动化，Task 2 的 reviewer 核对。
4. 过度删除：`rebuild-bm25` 行、`:433` 切换模型句、README:83 的 repair-first 片段被顺手改掉——Task 3 的 `KEEP_SUBSTRINGS` 断言钉住。
5. 新测试被 conftest 自动打标后从 Fast CI 消失——Task 3 最后一步的 `-m "not embedding and not slow"` 运行结果钉住。

---

### Task 1: 静态防漂移测试骨架 + 纯函数单测

**Files:**

- Create: `tests/unit/test_skill_docs_repair_first.py`
- Test: `tests/unit/test_skill_docs_repair_first.py`（本任务只含 A3 的纯函数用例；A1 / A2 的文件级断言在 Task 3 接线）

**Interfaces:**

- Consumes: 无
- Produces（Task 3 直接追加使用，名称不得改）：
  - `REPO_ROOT: Path`（`Path(__file__).resolve().parents[2]`）
  - `STALE_PHRASES: tuple[str, ...]`（8 条旧措辞，顺序固定）
  - `SKILL_TREES: tuple[Path, ...]`、`EXTRA_DOCS: tuple[Path, ...]`
  - `find_stale_lines(text: str) -> list[int]`（1-based 行号，升序）
  - `iter_skill_docs() -> list[Path]`（排序）

- [ ] **Step 1: 写失败的纯函数用例**

新建 `tests/unit/test_skill_docs_repair_first.py`，只放模块 docstring、`REPO_ROOT`、`STALE_PHRASES` 与底部的测试函数，**先不定义** `find_stale_lines`：

```python
"""技能文档 repair-first 口径的静态防漂移测试（#621）。

只做子串匹配、不做语义判定：守住 #618 之后被删掉的旧措辞不再回来，
并确认 repair-first 的新句与合法的 rebuild 保留句都还在。

命名纪律：conftest 按 nodeid 子串自动打标（search/suggest/query → slow；
vector/semantic/embedding → embedding+very_slow；bulk/batch/large/many → slow+bulk），
命中即被 Fast CI 的 ``not embedding and not slow`` 静默 deselect。本文件的
文件名与函数名都避开这些子串，且不按被测文件 parametrize（id 含 skills/search/
会中招），文件遍历在函数内循环。
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# 被废弃的旧措辞：出现即失败（逐行、大小写敏感的子串匹配）。
STALE_PHRASES: tuple[str, ...] = (
    "If search index is stale, run `jfox index rebuild`",
    '**"Index not found"**: Run `jfox index rebuild`',
    "| Index stale or verify failure | Run `jfox index rebuild` |",
    "- Fix: `jfox index rebuild`",
    "索引过时或 `jfox index verify` 异常 | 运行 `jfox index rebuild`",
    "**修复**：`jfox index rebuild` 重建搜索索引",
    "`Index not found` / 索引异常 | `jfox index rebuild`",
    "run `jfox index rebuild` to backfill the semantic index",
)


def test_stale_line_matcher_is_pure() -> None:
    single = "ok\n" + STALE_PHRASES[4] + "\n"
    assert find_stale_lines(single) == [2]

    multi = "a\n" + STALE_PHRASES[0] + "\nb\n" + STALE_PHRASES[7] + "\n"
    assert find_stale_lines(multi) == [2, 4]

    fresh = "- **修复**：`jfox index repair` 按 verify 差集只修漏索引/孤儿\n"
    assert find_stale_lines(fresh) == []
    assert find_stale_lines("") == []
```

- [ ] **Step 2: 运行，确认失败**

Run: `uv run pytest tests/unit/test_skill_docs_repair_first.py -q`
Expected: FAIL，`NameError: name 'find_stale_lines' is not defined`（首次 `uv run` 会为 worktree 新建 `.venv`，需等待同步完成）。

- [ ] **Step 3: 补实现与文件集常量**

在 `STALE_PHRASES` 之后、测试函数之前加入：

```python
# 只扫这两棵技能子树：不从 REPO_ROOT 整树 rglob，否则主 checkout 下
# .pi/worktrees/ 里其他分支的陈旧副本会被扫进来。
SKILL_TREES: tuple[Path, ...] = (REPO_ROOT / "packages", REPO_ROOT / "skills-recommend")

# 技能之外的受守文档：旧措辞第 8 条只出现在 README 与 installation；troubleshooting 一并守门。
EXTRA_DOCS: tuple[Path, ...] = (
    REPO_ROOT / "README.md",
    REPO_ROOT / "docs" / "installation.md",
    REPO_ROOT / "docs" / "troubleshooting.md",
)


def find_stale_lines(text: str) -> list[int]:
    """返回含旧措辞的行号（1-based，升序）。纯函数：不读盘、不依赖仓库路径。"""
    hits: list[int] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if any(phrase in line for phrase in STALE_PHRASES):
            hits.append(number)
    return hits


def iter_skill_docs() -> list[Path]:
    """两棵技能子树下的全部 SKILL.md（排序）。"""
    found: list[Path] = []
    for tree in SKILL_TREES:
        found.extend(tree.rglob("SKILL.md"))
    return sorted(found)
```

- [ ] **Step 4: 运行，确认通过**

Run: `uv run black tests/unit/test_skill_docs_repair_first.py && uv run pytest tests/unit/test_skill_docs_repair_first.py -m "not embedding and not slow" -q && uv run black --check tests/unit/test_skill_docs_repair_first.py && uv run ruff check tests/unit/test_skill_docs_repair_first.py`
Expected: `1 passed`、无 `deselected`；`black --check` 与 ruff 无输出（第一步的 `black` 是写格式，把代码块重排成 black 的最终布局）。

- [ ] **Step 5: Commit**

```bash
git add tests/unit/test_skill_docs_repair_first.py
git commit -m "test(docs): add repair-first skill docs drift guard skeleton (#621)"
```

---

### Task 2: 9 份 SKILL.md 的旧指引替换

**Files:**

- Modify: `packages/cc-plugin/skills/manage/SKILL.md`（:262 / :382-383 / :408）
- Modify: `packages/kimi-plugin/skills/jfox-manage/SKILL.md`（:321 / :482-483 / :520；`:433`、`:484` 不动）
- Modify: `skills-recommend/pi/jfox-common/SKILL.md`（:270 / :392-393 / :418）
- Modify: `skills-recommend/kimi-cli/jfox-common/SKILL.md`（:234 / :327-328 / :346）
- Modify: `packages/cc-plugin/skills/search/SKILL.md`（:12 / :110）
- Modify: `packages/kimi-plugin/skills/jfox-search/SKILL.md`（:12 / :110）
- Modify: `skills-recommend/pi/jfox-search/SKILL.md`（:19 / :117）
- Modify: `skills-recommend/kimi-cli/jfox-search/SKILL.md`（:15 / :113）
- Modify: `packages/kimi-plugin/skills/using-jfox/SKILL.md`（:72-73 / :101）

**Interfaces:**

- Consumes: 无
- Produces: Task 3 的 `EXPECTED_SUBSTRINGS` 逐字依赖本任务写入的新句，所以新句必须与本任务的代码块逐字一致（含全角标点与空格）。

**定句（逐字使用）。** 中文条件：

```text
仅当切换了 embedding 模型、repair 报 `vector_dimension_warning`、或 ChromaDB 报 `Error finding id` 时才 `jfox index rebuild`
```

英文条件：

```text
run `jfox index rebuild` only after switching the embedding model, if repair reports `vector_dimension_warning`, or if ChromaDB reports `Error finding id`
```

- [ ] **Step 1: manage 类中文 3 份**

三份文件各改三处。cc manage 与 pi jfox-common 的注释列：`#` 与该文件 `jfox index verify … #` 行的 `#` 同列（`jfox index repair` 后 28 个空格）。jfox-manage 的注释列更宽：`#` 同样对齐到该文件 `jfox index verify … #` 行的 `#`（`jfox index repair` 后 30 个空格）。以文件实际列为准。

「索引失效」小节修复行：

```diff
-- **修复**：`jfox index rebuild` 重建搜索索引
+- **修复**：`jfox index repair` 按 verify 差集只修漏索引/孤儿；仅当切换了 embedding 模型、repair 报 `vector_dimension_warning`、或 ChromaDB 报 `Error finding id` 时才 `jfox index rebuild`
```

健康检查命令清单（两行互换顺序并改写 rebuild 注释；jfox-manage 原 rebuild 注释为「重建向量索引」，其余两份为「重建索引」）：

```diff
-jfox index rebuild                           # 重建索引
-jfox index repair                            # 按 verify 差集只修漏索引/孤儿（日常首选；切换 embedding 模型才用 rebuild）
+jfox index repair                            # 按 verify 差集只修漏索引/孤儿（日常首选）
+jfox index rebuild                           # 全量重建（日常不用；仅切换 embedding 模型 / repair 报 vector_dimension_warning / ChromaDB 报 Error finding id 时）
```

错误处理表行：

```diff
-| 索引过时或 `jfox index verify` 异常 | 运行 `jfox index rebuild` 重建搜索索引 |
+| 索引过时或 `jfox index verify` 异常 | 运行 `jfox index repair`（只修 verify 报出的漏索引/孤儿）；仅当切换了 embedding 模型、repair 报 `vector_dimension_warning`、或 ChromaDB 报 `Error finding id` 时才 `jfox index rebuild` |
```

- [ ] **Step 2: manage 类英文 1 份**

`skills-recommend/kimi-cli/jfox-common/SKILL.md`。清单的注释列对齐到该文件现有 `jfox index repair … #` 行的 `#`（`jfox index repair` 后 37 个空格），rebuild 新行的 `#` 与之同列。

```diff
-- Fix: `jfox index rebuild`
+- Fix: `jfox index repair` (fixes only the verify-reported gaps/orphans); run `jfox index rebuild` only after switching the embedding model, if repair reports `vector_dimension_warning`, or if ChromaDB reports `Error finding id`
```

```diff
-jfox index rebuild
-jfox index repair                                     # Fix only verify-reported gaps/orphans (preferred; rebuild only after switching embedding models)
+jfox index repair                                     # Fix only verify-reported gaps/orphans (preferred)
+jfox index rebuild                                    # Full rebuild (not for daily use: only after switching embedding models, when repair reports vector_dimension_warning, or on ChromaDB "Error finding id" corruption)
```

```diff
-| Index stale or verify failure | Run `jfox index rebuild` |
+| Index stale or verify failure | Run `jfox index repair` (fixes only the verify-reported gaps/orphans); run `jfox index rebuild` only after switching the embedding model, if repair reports `vector_dimension_warning`, or if ChromaDB reports `Error finding id` |
```

- [ ] **Step 3: search 类 4 份**

前置条件，4 份同句：

```diff
-Knowledge base must be initialized (`jfox init`). If search index is stale, run `jfox index rebuild` first.
+Knowledge base must be initialized (`jfox init`). If `jfox index verify` reports mismatches, run `jfox index repair` first; run `jfox index rebuild` only after switching the embedding model, if repair reports `vector_dimension_warning`, or if ChromaDB reports `Error finding id`.
```

错误处理 "Index not found" 行。cc 与 kimi 版带句末句点：

```diff
-- **"Index not found"**: Run `jfox index rebuild` to build the search index.
+- **"Index not found"**: Run `jfox index repair` to backfill the missing index entries; run `jfox index rebuild` only under the conditions listed in Prerequisites.
```

pi 与 kimi-cli 版不带句末句点：

```diff
-- **"Index not found"**: Run `jfox index rebuild`
+- **"Index not found"**: Run `jfox index repair` to backfill the missing index entries; run `jfox index rebuild` only under the conditions listed in Prerequisites
```

- [ ] **Step 4: using-jfox（kimi）**

命令速查在 verify 与 rebuild 之间插入 repair 一行（速查无注释风格，保持）：

```diff
 jfox index verify
+jfox index repair
 jfox index rebuild
```

错误处理速查表行：

```diff
-| `Index not found` / 索引异常 | `jfox index rebuild` |
+| `Index not found` / 索引异常 | `jfox index repair`（只修 verify 报出的漏索引/孤儿）；仅当切换了 embedding 模型、repair 报 `vector_dimension_warning`、或 ChromaDB 报 `Error finding id` 时才 `jfox index rebuild` |
```

- [ ] **Step 5: rg 复核剩余命中**

Run: `rg -n 'index rebuild' packages/cc-plugin/skills/manage/SKILL.md packages/kimi-plugin/skills/jfox-manage/SKILL.md skills-recommend/pi/jfox-common/SKILL.md skills-recommend/kimi-cli/jfox-common/SKILL.md packages/cc-plugin/skills/search/SKILL.md packages/kimi-plugin/skills/jfox-search/SKILL.md skills-recommend/pi/jfox-search/SKILL.md skills-recommend/kimi-cli/jfox-search/SKILL.md packages/kimi-plugin/skills/using-jfox/SKILL.md`
Expected（行号为改动后的近似位置，命中内容必须只有这些）：

- cc manage：3 处——「索引失效」修复行、清单 rebuild 行、错误处理表行
- jfox-manage：5 处——同上 3 处 + `:433`「切换后向量维度可能变化，建议随后运行 `jfox index rebuild` 重建索引」+ `:484` `jfox index rebuild-bm25`
- pi jfox-common：3 处；kimi-cli jfox-common：3 处（同 cc manage 的三类）
- search 4 份：各 2 处——前置条件行、"Index not found" 行
- using-jfox：2 处——速查清单的 `jfox index rebuild` 行、错误处理表行

任何额外命中（例如旧句残留）都是漏改，回到对应步骤。

- [ ] **Step 6: lint 改动文件**

Run: `npx --yes markdownlint-cli2@0.23.2 packages/cc-plugin/skills/manage/SKILL.md packages/kimi-plugin/skills/jfox-manage/SKILL.md skills-recommend/pi/jfox-common/SKILL.md skills-recommend/kimi-cli/jfox-common/SKILL.md packages/cc-plugin/skills/search/SKILL.md packages/kimi-plugin/skills/jfox-search/SKILL.md skills-recommend/pi/jfox-search/SKILL.md skills-recommend/kimi-cli/jfox-search/SKILL.md packages/kimi-plugin/skills/using-jfox/SKILL.md`
Expected: `Summary: 0 issues in 0 files`。

- [ ] **Step 7: Commit**

```bash
git add packages/cc-plugin/skills/manage/SKILL.md packages/kimi-plugin/skills/jfox-manage/SKILL.md skills-recommend/pi/jfox-common/SKILL.md skills-recommend/kimi-cli/jfox-common/SKILL.md packages/cc-plugin/skills/search/SKILL.md packages/kimi-plugin/skills/jfox-search/SKILL.md skills-recommend/pi/jfox-search/SKILL.md skills-recommend/kimi-cli/jfox-search/SKILL.md packages/kimi-plugin/skills/using-jfox/SKILL.md
git commit -m "docs(skill): make repair the first choice for stale indexes in 9 SKILL.md (#621)"
```

---

### Task 3: README / installation / troubleshooting + 接线文件级断言 + 终检

**Files:**

- Modify: `README.md`（:81 回填句、:83 条件子句）
- Modify: `docs/installation.md`（:85 回填句）
- Modify: `docs/troubleshooting.md`（:41 条件子句）
- Modify: `tests/unit/test_skill_docs_repair_first.py`（追加期望子串表与两个 static 断言）

**Interfaces:**

- Consumes: Task 1 的 `REPO_ROOT`、`STALE_PHRASES`、`EXTRA_DOCS`、`find_stale_lines`、`iter_skill_docs`；Task 2 写入的新句。
- Produces: 验收 A1–A8 的全部证据。

- [ ] **Step 1: 三份文档四处替换**

`README.md:81` 与 `docs/installation.md:85` 的句尾做同一替换（installation 句首为 "After installing the `[embed]` component"，其余相同）：

```diff
-After installing the component, run `jfox index rebuild` to backfill the semantic index.
+After installing the component, run `jfox index repair` to backfill the semantic index (no full rebuild needed).
```

`README.md:83` 句尾：

```diff
-prefer `repair` for everyday index inconsistency and use `rebuild` only when switching the embedding model or when ChromaDB reports `Error finding id` corruption.
+prefer `repair` for everyday index inconsistency; use `rebuild` only when switching the embedding model, when `repair` reports `vector_dimension_warning`, or when ChromaDB reports `Error finding id` corruption.
```

`docs/troubleshooting.md:41` 句尾：

```diff
-Use `jfox index rebuild` for a full rebuild after switching the embedding model, or when ChromaDB reports `Error finding id` corruption.
+Use `jfox index rebuild` for a full rebuild after switching the embedding model, when `repair` reports `vector_dimension_warning`, or when ChromaDB reports `Error finding id` corruption.
```

两行的前半句（repair 的成本说明）不动。

- [ ] **Step 2: 追加期望子串表与两个 static 断言**

在 `tests/unit/test_skill_docs_repair_first.py` 的 `iter_skill_docs` 之后、`test_stale_line_matcher_is_pure` 之前插入：

```python
# ---- 期望子串（正面断言）----

_ZH_CONDITION = (
    "仅当切换了 embedding 模型、repair 报 `vector_dimension_warning`、"
    "或 ChromaDB 报 `Error finding id` 时才 `jfox index rebuild`"
)
_EN_CONDITION = (
    "run `jfox index rebuild` only after switching the embedding model, "
    "if repair reports `vector_dimension_warning`, or if ChromaDB reports `Error finding id`"
)

_MANAGE_ZH = (
    "- **修复**：`jfox index repair` 按 verify 差集只修漏索引/孤儿；" + _ZH_CONDITION,
    "| 索引过时或 `jfox index verify` 异常 | 运行 `jfox index repair`（只修 verify 报出的漏索引/孤儿）；"
    + _ZH_CONDITION
    + " |",
    "# 按 verify 差集只修漏索引/孤儿（日常首选）",
    "# 全量重建（日常不用；仅切换 embedding 模型 / repair 报 vector_dimension_warning / "
    "ChromaDB 报 Error finding id 时）",
)
_MANAGE_EN = (
    "- Fix: `jfox index repair` (fixes only the verify-reported gaps/orphans); " + _EN_CONDITION,
    "| Index stale or verify failure | Run `jfox index repair` (fixes only the verify-reported gaps/orphans); "
    + _EN_CONDITION
    + " |",
    "# Fix only verify-reported gaps/orphans (preferred)\n",
    '# Full rebuild (not for daily use: only after switching embedding models, when repair reports '
    'vector_dimension_warning, or on ChromaDB "Error finding id" corruption)',
)
_SEARCH_EN = (
    "If `jfox index verify` reports mismatches, run `jfox index repair` first; " + _EN_CONDITION + ".",
    "Run `jfox index repair` to backfill the missing index entries; "
    "run `jfox index rebuild` only under the conditions listed in Prerequisites",
)
_USING_JFOX = (
    "\njfox index repair\n",
    "| `Index not found` / 索引异常 | `jfox index repair`（只修 verify 报出的漏索引/孤儿）；"
    + _ZH_CONDITION
    + " |",
)
_BACKFILL = "run `jfox index repair` to backfill the semantic index (no full rebuild needed)."
_README_83 = (
    "prefer `repair` for everyday index inconsistency; use `rebuild` only when switching the embedding "
    "model, when `repair` reports `vector_dimension_warning`, or when ChromaDB reports `Error finding id` "
    "corruption."
)
_TROUBLESHOOTING_41 = (
    "Use `jfox index rebuild` for a full rebuild after switching the embedding model, when `repair` reports "
    "`vector_dimension_warning`, or when ChromaDB reports `Error finding id` corruption."
)


def _p(*parts: str) -> Path:
    return REPO_ROOT.joinpath(*parts)


# (文件, 该文件必须包含的子串)——按文件语言分组，逐文件钉死。
EXPECTED_SUBSTRINGS: tuple[tuple[Path, tuple[str, ...]], ...] = (
    (_p("packages", "cc-plugin", "skills", "manage", "SKILL.md"), _MANAGE_ZH),
    (_p("packages", "kimi-plugin", "skills", "jfox-manage", "SKILL.md"), _MANAGE_ZH),
    (_p("skills-recommend", "pi", "jfox-common", "SKILL.md"), _MANAGE_ZH),
    (_p("skills-recommend", "kimi-cli", "jfox-common", "SKILL.md"), _MANAGE_EN),
    (_p("packages", "cc-plugin", "skills", "search", "SKILL.md"), _SEARCH_EN),
    (_p("packages", "kimi-plugin", "skills", "jfox-search", "SKILL.md"), _SEARCH_EN),
    (_p("skills-recommend", "pi", "jfox-search", "SKILL.md"), _SEARCH_EN),
    (_p("skills-recommend", "kimi-cli", "jfox-search", "SKILL.md"), _SEARCH_EN),
    (_p("packages", "kimi-plugin", "skills", "using-jfox", "SKILL.md"), _USING_JFOX),
    (REPO_ROOT / "README.md", (_BACKFILL, _README_83)),
    (_p("docs", "installation.md"), (_BACKFILL,)),
    (_p("docs", "troubleshooting.md"), (_TROUBLESHOOTING_41,)),
)

# 合法的 rebuild 保留句：防过度删除。
KEEP_SUBSTRINGS: tuple[tuple[Path, tuple[str, ...]], ...] = (
    (_p("packages", "kimi-plugin", "skills", "jfox-manage", "SKILL.md"),
     ("切换后向量维度可能变化，建议随后运行 `jfox index rebuild` 重建索引",)),
    (_p("packages", "kimi-plugin", "skills", "jfox-manage", "SKILL.md"), ("jfox index rebuild-bm25",)),
    (REPO_ROOT / "README.md", ("prefer `repair` for everyday index inconsistency",)),
)
```

在文件末尾追加两个断言：

```python
def test_no_stale_rebuild_guidance() -> None:
    violations: list[str] = []
    for path in [*iter_skill_docs(), *EXTRA_DOCS]:
        lines = path.read_text(encoding="utf-8").splitlines()
        for number in find_stale_lines("\n".join(lines)):
            violations.append(f"{path.relative_to(REPO_ROOT)}:{number}: {lines[number - 1].strip()}")
    assert violations == [], "旧措辞仍在:\n" + "\n".join(violations)


def test_repair_first_sentences_present() -> None:
    missing: list[str] = []
    for path, fragments in [*EXPECTED_SUBSTRINGS, *KEEP_SUBSTRINGS]:
        content = path.read_text(encoding="utf-8")
        for fragment in fragments:
            if fragment not in content:
                missing.append(f"{path.relative_to(REPO_ROOT)}: 缺少 {fragment[:70]!r}")
    assert missing == [], "repair-first 新句或保留句缺失:\n" + "\n".join(missing)
```

- [ ] **Step 3: 跑新测试（A1–A4）**

Run: `uv run pytest tests/unit/test_skill_docs_repair_first.py -m "not embedding and not slow" -q`
Expected: `3 passed`，汇总行不含 `deselected`。失败信息会逐条列出 `文件:行: 原句` 或 `文件: 缺少 '…'`，按提示回到 Step 1 或 Task 2 修正。

- [ ] **Step 4: plugin_inventory 门禁（A5）**

Run: `uv run pytest tests/integration/test_plugin_inventory.py -q`
Expected: 全部 passed。

- [ ] **Step 5: 生成文档门禁（A6）**

Run: `uv run python scripts/generate_docs.py && git diff --exit-code -- docs/cli-reference.md docs/plugin-inventory.md && git status --short -- docs/cli-reference.md docs/plugin-inventory.md`
Expected: 无 diff、无输出（README 是生成器输入，改它不得让生成物漂移）。

- [ ] **Step 6: markdownlint 全仓（A7）**

Run: `npx --yes markdownlint-cli2@0.23.2 "**/*.md" "#node_modules" "#.venv"`
Expected: `Summary: 0 issues in 0 files`（含本计划与 spec）。

- [ ] **Step 7: 格式门禁（A8）**

Run: `uv run black tests/unit/test_skill_docs_repair_first.py && uv run black --check tests/unit/test_skill_docs_repair_first.py && uv run ruff check tests/unit/test_skill_docs_repair_first.py`
Expected: `--check` 与 ruff 无输出（开头的 `black` 是写格式；它只动代码布局，不改字符串内容，之后要重跑一次 Step 3 确认仍是 `3 passed`）。

- [ ] **Step 8: Commit**

```bash
git add README.md docs/installation.md docs/troubleshooting.md tests/unit/test_skill_docs_repair_first.py
git commit -m "docs: finish repair-first guidance and wire the drift guard (#621)"
```

---

## Final gate（Task 3 之后）

在 worktree 根目录依次执行并记录输出，全部通过才算 A1–A8 齐备：

1. `uv run pytest tests/unit/test_skill_docs_repair_first.py -m "not embedding and not slow" -q` → `3 passed`
2. `uv run pytest tests/integration/test_plugin_inventory.py -q` → passed
3. `uv run python scripts/generate_docs.py && git diff --exit-code -- docs/cli-reference.md docs/plugin-inventory.md` → 退出码 0
4. `npx --yes markdownlint-cli2@0.23.2 "**/*.md" "#node_modules" "#.venv"` → 0 issues
5. `uv run black --check tests/unit/test_skill_docs_repair_first.py && uv run ruff check tests/unit/test_skill_docs_repair_first.py` → 无输出
6. `git -C /home/elling/work/git-repo/jfox/.pi/worktrees/issue-621-skill-docs-repair-first status --short` → 除 `.venv/` 等忽略项外为空
