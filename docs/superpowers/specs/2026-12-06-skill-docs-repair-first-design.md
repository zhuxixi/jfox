# Spec：#621 — SKILL.md 与 README 的「索引过时 → rebuild」旧指引改为 repair-first

Drafted: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-06T21:14:00+08:00
Revised: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-06T21:31:00+08:00

Issue: <https://github.com/zhuxixi/jfox/issues/621>
Related: #387 / PR #618（repair 本体与 README / troubleshooting 口径）、#519 / PR #537（README 回填句来源）、#502（plugin_inventory）
调研留痕：`~/.github-issue-driven/zhuxixi/jfox/issue-621/research/research.md`
基线：main@`96f8c2a`（本文行号均以此为准）

> 修订说明（第 2 轮复核后，0 真缺口 / 4 细化，全部接受）：
> 采纳 R2-D1，§10.2 负面测试的文件集补上 README / installation / troubleshooting（`EXTRA_DOCS` 常量）；
> 采纳 R2-D2，§9 A1 的保留语境补 `jfox index rebuild-bm25`（jfox-manage:484）；
> 采纳 R2-D3，§8.1 注明注释列以各文件现有清单为准（jfox-manage 的列更宽）；
> 采纳 R2-D4 并扩一步，rebuild 触发条件统一为三项（新增 D7），README:83 与 troubleshooting.md:41 各补一个子句，范围 11 → 12 个文件。

## 1. 背景

PR #618 把 `jfox index repair` 定为日常索引不一致的首选：只修 verify 报出的漏索引条目与孤儿，
成本与坏条目数成正比；`rebuild` 只留给切换 embedding 模型与 ChromaDB `Error finding id` 损坏。
README 与 `docs/troubleshooting.md` 已按此口径更新，但 SKILL.md 只追加了一行 repair 描述，
旧的「rebuild」指引没删，同一份文件前后矛盾。这是 Zima 对 #618 整轮 review 的 out-of-scope 发现。

## 2. 问题与根因

| # | 问题 | 根因 |
|---|---|---|
| P1 | 4 份 manage 类 SKILL.md 的「索引失效」修复行、错误处理表行仍写 rebuild | #618 只追加未替换 |
| P2 | 4 份 search 类 SKILL.md 的前置条件与 "Index not found" 行仍写 rebuild | 同上 |
| P3 | `README.md:81` 与 `docs/installation.md:85` 的「补装组件后 rebuild 回填」 | 出自 #537，早于 repair 存在；与 README:83 及运行时提示 `format_embed_hint()` 矛盾 |
| P4 | `packages/kimi-plugin/skills/using-jfox/SKILL.md:101` 同类矛盾，`:72-73` 命令速查无 repair | Zima out-of-scope 发现的枚举遗漏（issue 基线 `fe24bab` 时该文件已存在） |
| P5 | `README.md:83`、`docs/troubleshooting.md:41` 的 rebuild 条件写 "only when 切换模型 / Error finding id"，漏了 repair 报 `vector_dimension_warning` | #618 时 repair 还不透出维度告警（#620 才补），文档没跟上运行时提示 `cli.py:3183` |

## 3. 目标

1. 技能文档与 README / installation / troubleshooting 对「索引不一致该跑什么」只有一个口径：repair-first，且 rebuild 的触发条件处处是同一份清单。
2. rebuild 的合法场景原样保留：切换 embedding 模型、repair 报 `vector_dimension_warning`、`Error finding id` 损坏、`--backlinks`。
3. 加一条静态防漂移测试，守住本次删掉的旧措辞不再回来（本 issue 本身就是 #618 之后的一次漂移）。

## 4. 非目标

- 不改任何运行时代码或提示文案。`jfox/moc/cluster.py:265`（"run `jfox index rebuild` first"）、`jfox/cli.py:1289` 等运行时提示不在范围：repair 同样能修，另议。
- 不改生成文档 `docs/cli-reference.md`、`docs/plugin-inventory.md`（由 `scripts/generate_docs.py` 产出）。
- 不改 CLAUDE.md / AGENTS.md（其中的 rebuild 均为合法场景）。
- 不改 "Index not found" 这个触发词本身：CLI 已不产生该字面量（全 `jfox/` 只有 `jfox/bm25_index.py:124` 的 INFO 日志），属另一议题。
- 不 bump cc-plugin / kimi-plugin 版本号、不发版：版本在独立的发版 PR 里 bump（惯例见 #628）。
- 不修 AGENTS.md 的 markdownlint 本地命令写法（已记 deferred-todos）。

## 5. 设计决策

**D1｜范围 = issue 的 9 处 + 3 处同类扩展，共 12 个文件。**

扩展一：`docs/installation.md:85`。它与 README:81 是同一句、同出处（#537），不改则两份文档分叉。
扩展二：`packages/kimi-plugin/skills/using-jfox/SKILL.md`。它是 Kimi 插件 sessionStart 自动注入的入口技能，
`:101` 与 search 类同句矛盾；`:72-73` 命令速查补一行 `jfox index repair`，与 #618 在 manage 类的做法一致。
扩展三：`README.md:83` 与 `docs/troubleshooting.md:41` 各补一个子句（见 D7）。
三处扩展都是「同一矛盾、同一验收意图」，不是功能夹带；每处都在 §8 逐句钉死，设计评审时可单独否掉。

**D2｜口径以 README:83 + troubleshooting.md:41 + 运行时提示为准，rebuild 的触发条件只有一份清单（见 D7 与 §6）。**

「索引过时 / verify 异常 / Index not found」→ 首选 `jfox index repair`。「切换 embedding 模型后」→ 保持 `rebuild`。
「补装 embed 组件后回填」→ `repair`，与 `format_embed_hint()` 的「补装后运行 `jfox index repair` 可补建语义索引（无需全量 rebuild）」一致。
「Index not found → repair」成立的前提已核：`VectorStore.init()`（`jfox/vector_store.py:131`）用
`get_or_create_collection`，collection 缺失 → 空 id 集 → verify 把全部笔记判为 missing → repair 补嵌。

**D3｜manage 类健康检查命令清单：repair 上移到 rebuild 之前，rebuild 的注释改为写明保留场景。**

现状是 `rebuild # 重建索引` 在前、`repair # …（日常首选；切换 embedding 模型才用 rebuild）` 在后：
两行各自看都对，但顺序把次选放在前面。调整为首选在前，并把 rebuild 的注释从无条件的「重建索引」
改成「全量重建（日常不用；仅切换 embedding 模型 / repair 报 vector_dimension_warning / ChromaDB 报 Error finding id 时）」。
注释列的对齐宽度以**各文件现有清单**为准：jfox-manage 的清单含 `rebuild-bm25` / `bm25-status` 等更长命令，注释列比
cc manage 与 pi jfox-common 宽，替换时不要照抄别处的空格数。

**D4｜保持各文件原有语言与句末标点风格，逐句替换、不改写段落。**

issue「注意」里「cc/kimi-cli 英文，pi/kimi-plugin 中文」与实际不符。实际语言：cc-plugin 的 manage 中文、
search 英文；kimi-plugin 的 jfox-manage 中文、jfox-search 英文、using-jfox 中文；pi 版 jfox-common 与
jfox-search 均英文；kimi-cli 两份均英文。
pi 版与 kimi-cli 版 search 技能的错误列表不带句末句点，cc / kimi 版带。替换句按每个文件的实际风格在 §8 逐句钉死。

**D5｜新增静态防漂移测试 `tests/unit/test_skill_docs_repair_first.py`，永久保留、进 Fast CI。**

两个断言面：

- 负面：`packages/*/skills/**/SKILL.md`、`skills-recommend/**/SKILL.md`、`README.md`、`docs/installation.md`、
  `docs/troubleshooting.md` 不含本次删除的 8 条旧措辞（逐行子串匹配，大小写敏感，清单见 §10）。
- 正面：9 份范围内 SKILL.md 均含 `jfox index repair`；README / installation 含新回填句；
  README:83 与 troubleshooting.md:41 含 `vector_dimension_warning` 子句且仍含 repair-first 句；
  `jfox-manage:433` 的切换模型句仍在（防过度删除）。

不选「一次性 rg 复核」的理由：本 issue 就是 #618 之后的漂移，AI 改写 SKILL.md 时从旧记忆复述旧措辞的
概率不低；一条子串测试的运行成本是毫秒级。
**保证边界**：只守已知旧措辞，不做语义判定；日后若新增合法的 rebuild 说明且恰好复用旧措辞，需同步改测试常量并在 PR 里说明。

**D6｜测试命名避开 conftest 自动打标的三组子串，且不按被测文件 parametrize。**

`tests/conftest.py:296-311` 对 nodeid 小写做子串匹配：`vector` / `semantic` / `embedding` → `embedding` + `very_slow`；
`search` / `suggest` / `query` → `slow`；`bulk` / `batch` / `large` / `many` → `slow` + `bulk`。
Fast CI 跑 `not embedding and not slow`，命中即静默 deselect（#622 / #633 教训）。
文件名 `test_skill_docs_repair_first.py` 与三个函数名均不含上述子串。若按被测文件 parametrize，
id 含 `skills/search/` 会命中 `search`，所以文件遍历放在测试函数内循环，汇总全部违规后一次断言。

**D7｜rebuild 的触发条件统一为三项，README:83 与 troubleshooting.md:41 各补一个子句。**

三项是：切换 embedding 模型后；repair 报 `vector_dimension_warning`；ChromaDB 报 `Error finding id`。
新写的每一句都原样使用这同一份清单（中文一句、英文一句，见 §8），不按受众裁剪。
前两项不能互相替代：切换模型后索引若仍一致，repair 是 no-op、不会报维度告警，只有 rebuild 能重嵌
（运行时迁移提示 `jfox/cli.py:1285-1289` 也直接要求 rebuild）；反之，维度告警也可能在没切换模型时出现
（索引由另一套模型配置的进程构建）。README:83 与 troubleshooting.md:41 现在只列两项且写的是 only when，
与 CLI repair table 的运行时提示（`jfox/cli.py:3183`「向量索引写入被拒绝，需 `jfox index rebuild`」）不一致，
各补一个子句即对齐。这两份文件不在 issue 清单里，属一致性扩展，与 D1 的前两处同性质。

## 6. 口径映射（变更前 → 变更后）

| 场景 | 变更前 | 变更后 |
|---|---|---|
| 索引过时 / `index verify` 报告不匹配 / "Index not found" | `jfox index rebuild` | 首选 `jfox index repair`；`jfox index rebuild` 只在三项条件之一成立时用（见 D7） |
| 切换 embedding_model 后 | `jfox index rebuild` | 不变 |
| 补装 embed 组件后回填语义索引 | `jfox index rebuild` | `jfox index repair` |
| `index rebuild --backlinks` | 无 | 不变（backlinks 重算，非索引修复） |
| README:83 / troubleshooting.md:41 列出的 rebuild 条件 | 两项：切换模型、`Error finding id` | 三项：切换模型、repair 报 `vector_dimension_warning`、`Error finding id` |

契约影响：无 JSON / CLI 契约变更；纯文档替换 + 新增一个测试文件。

## 7. 生效路径

- `skills-recommend/pi/*`、`skills-recommend/kimi-cli/*`：本机 pi 以本地路径包从主 checkout 加载，合并后 `git pull` 即生效，无需重装。
- `packages/cc-plugin/*`、`packages/kimi-plugin/*`：随插件分发，用户在插件更新时拿到；发版不在本 issue 范围。
- README / `docs/installation.md` / `docs/troubleshooting.md`：随仓库文档更新。README:81 只是把口径对齐到运行时提示
  `format_embed_hint()`，补装组件后是否需要重启 daemon 才能让 repair 拿到编码能力属于既有运行时行为（#519 / #618），不在本 issue 改动。

## 8. 涉及文件（实现级，逐句）

以下 diff 块里行首 `-` 为现句、`+` 为新句；行号为 `96f8c2a` 基线。
rebuild 触发条件的中文定句是「仅当切换了 embedding 模型、repair 报 `vector_dimension_warning`、或 ChromaDB 报 `Error finding id` 时才 `jfox index rebuild`」，
英文定句是 "run `jfox index rebuild` only after switching the embedding model, if repair reports `vector_dimension_warning`, or if ChromaDB reports `Error finding id`"。

### 8.1 manage 类中文 3 份

适用：`packages/cc-plugin/skills/manage/SKILL.md`（:262 / :382-383 / :408）、
`packages/kimi-plugin/skills/jfox-manage/SKILL.md`（:321 / :482-483 / :520；`:433` 切换模型行、`:484` `rebuild-bm25` 行不动）、
`skills-recommend/pi/jfox-common/SKILL.md`（:270 / :392-393 / :418）。

「索引失效」小节修复行：

```diff
-- **修复**：`jfox index rebuild` 重建搜索索引
+- **修复**：`jfox index repair` 按 verify 差集只修漏索引/孤儿；仅当切换了 embedding 模型、repair 报 `vector_dimension_warning`、或 ChromaDB 报 `Error finding id` 时才 `jfox index rebuild`
```

健康检查命令清单（两行互换顺序并改写 rebuild 注释；jfox-manage 原 rebuild 注释为「重建向量索引」，其余两份为「重建索引」；
新行的注释列宽度以该文件现有清单为准，jfox-manage 比 cc manage / pi jfox-common 宽）：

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

### 8.2 manage 类英文 1 份

适用：`skills-recommend/kimi-cli/jfox-common/SKILL.md`（:234 / :327-328 / :346）。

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

### 8.3 search 类 4 份

适用：`packages/cc-plugin/skills/search/SKILL.md`（:12 / :110）、`packages/kimi-plugin/skills/jfox-search/SKILL.md`（:12 / :110）、
`skills-recommend/pi/jfox-search/SKILL.md`（:19 / :117）、`skills-recommend/kimi-cli/jfox-search/SKILL.md`（:15 / :113）。

前置条件（4 份同句；本文件内完整的三项条件只在这里出现一次）：

```diff
-Knowledge base must be initialized (`jfox init`). If search index is stale, run `jfox index rebuild` first.
+Knowledge base must be initialized (`jfox init`). If `jfox index verify` reports mismatches, run `jfox index repair` first; run `jfox index rebuild` only after switching the embedding model, if repair reports `vector_dimension_warning`, or if ChromaDB reports `Error finding id`.
```

错误处理 "Index not found" 行引用前置条件，不重复条件清单。cc / kimi 版带句末句点：

```diff
-- **"Index not found"**: Run `jfox index rebuild` to build the search index.
+- **"Index not found"**: Run `jfox index repair` to backfill the missing index entries; run `jfox index rebuild` only under the conditions listed in Prerequisites.
```

pi / kimi-cli 版不带句末句点：

```diff
-- **"Index not found"**: Run `jfox index rebuild`
+- **"Index not found"**: Run `jfox index repair` to backfill the missing index entries; run `jfox index rebuild` only under the conditions listed in Prerequisites
```

### 8.4 README 与 installation

```diff
-After installing the component, run `jfox index rebuild` to backfill the semantic index.
+After installing the component, run `jfox index repair` to backfill the semantic index (no full rebuild needed).
```

`README.md:81` 与 `docs/installation.md:85` 做同一替换；installation 句首为 "After installing the `[embed]` component"，其余相同。

### 8.5 README:83 与 troubleshooting.md:41 补条件子句（D7）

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

两行各自的前半句（repair 的成本说明）不动。

### 8.6 using-jfox（kimi）

适用：`packages/kimi-plugin/skills/using-jfox/SKILL.md`。命令速查在 verify 与 rebuild 之间插入 repair（该速查无注释风格，保持）：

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

### 8.7 新增测试

`tests/unit/test_skill_docs_repair_first.py`，结构见 §10。

## 9. 验收矩阵

| ID | 功能点 | 验收方式 | 具体验证 | 通过标准 |
|----|--------|----------|----------|----------|
| A1 | 12 个文件不再含旧指引措辞（负面） | 自动化（static） | `uv run pytest tests/unit/test_skill_docs_repair_first.py -q` | `test_no_stale_rebuild_guidance` 通过；可人工复核 `rg -n 'index rebuild' <12 文件>`，剩余命中只落在保留语境：健康检查清单的 rebuild 行、`jfox index rebuild-bm25`（jfox-manage:484，BM25 重建，不在改动范围）、`jfox-manage:433` 切换模型句、带三项条件的新句、README:83 与 troubleshooting.md:41 的条件句 |
| A2 | 新口径句逐文件存在、合法 rebuild 句未被误删、语言未切换（正面） | 自动化（static） | 同上文件 | `test_repair_first_sentences_present` 通过：9 份 SKILL.md 含 `jfox index repair`；README / installation 含 "run `jfox index repair` to backfill the semantic index"；README 与 troubleshooting 含 "`repair` reports `vector_dimension_warning`" 且 README 仍含 "prefer `repair` for everyday index inconsistency"；jfox-manage 仍含 `:433` 句 |
| A3 | 旧措辞匹配器是纯函数 | 自动化（unit） | 同上文件 `-k pure` | 合成文本含一条旧句 → 返回该行号（1-based）；含多条 → 行号升序；替换后新句 → 空列表 |
| A4 | 新测试在 Fast CI 可见、未被自动打标 deselect | 自动化（static） | `uv run pytest tests/unit/test_skill_docs_repair_first.py -m "not embedding and not slow" -q` | 汇总行含 `3 passed`，不含 `deselected` |
| A5 | plugin_inventory 不漂移 | 自动化（integration） | `uv run pytest tests/integration/test_plugin_inventory.py -q` | 通过（issue 明确要求的门禁；SKILL.md 内容变更不影响目录枚举，此为守门） |
| A6 | 生成文档门禁 | 自动化（static/build） | `uv run python scripts/generate_docs.py && git diff --exit-code -- docs/cli-reference.md docs/plugin-inventory.md` | 退出码 0（README 是生成器输入） |
| A7 | markdownlint 门禁 | 自动化（static） | `npx --yes markdownlint-cli2@0.23.2 "**/*.md" "#node_modules" "#.venv"` | 退出码 0（含新增的 spec / plan 文档） |
| A8 | 格式门禁（新增测试文件） | 自动化（static） | `uv run black --check tests/unit/test_skill_docs_repair_first.py && uv run ruff check tests/unit/test_skill_docs_repair_first.py` | 通过 |

自动化验证全部为 `unit` / `integration` / `static` 三级，无 `用户实测` 项：改动是纯文本与一条静态测试，
没有运行时行为面；技能文档对 agent 行为的影响不是确定性验收目标，不设实测项。

## 10. 可测性拆分设计（硬约束）

1. **`find_stale_lines(text: str) -> list[int]`（纯函数，定义在测试模块内）**

   - 入参是文件全文；逐行对 `STALE_PHRASES` 做大小写敏感的子串匹配，返回命中行号（1-based，升序）。
   - 不读盘、不依赖仓库路径；A3 用合成字符串直测。
   - `STALE_PHRASES` 是元组常量，恰为以下 8 条：

   ```python
   STALE_PHRASES = (
       "If search index is stale, run `jfox index rebuild`",
       '**"Index not found"**: Run `jfox index rebuild`',
       "| Index stale or verify failure | Run `jfox index rebuild` |",
       "- Fix: `jfox index rebuild`",
       "索引过时或 `jfox index verify` 异常 | 运行 `jfox index rebuild`",
       "**修复**：`jfox index rebuild` 重建搜索索引",
       "`Index not found` / 索引异常 | `jfox index rebuild`",
       "run `jfox index rebuild` to backfill the semantic index",
   )
   ```

2. **`iter_skill_docs() -> list[Path]`（IO 隔离）与 `EXTRA_DOCS`**

   - 只在 `REPO_ROOT / "packages"` 与 `REPO_ROOT / "skills-recommend"` 两棵子树内 `rglob("SKILL.md")`，排序后返回。
   - 不得从 `REPO_ROOT` 整树 rglob：主 checkout 下 `.pi/worktrees/` 会有其他分支的陈旧副本。
   - `EXTRA_DOCS = (REPO_ROOT / "README.md", REPO_ROOT / "docs" / "installation.md", REPO_ROOT / "docs" / "troubleshooting.md")`。
   - 负面断言（A1）的文件集 = `iter_skill_docs() + list(EXTRA_DOCS)`；SKILL.md 之外的旧措辞（第 8 条）只出现在后两个文档里，
     不接线就守不住。
   - `REPO_ROOT = Path(__file__).resolve().parents[2]`。

3. **`test_no_stale_rebuild_guidance` / `test_repair_first_sentences_present`（static 断言）**

   - 先汇总全部违规再一次 `assert violations == []`，失败信息逐条列出 `文件:行: 原句`。
   - 正面断言的期望子串按文件语言分中 / 英两组常量；「保留项」断言（jfox-manage `:433`、README `:83`）单独成组。

4. 测试边界：匹配逻辑只在 A3 证明；文件内容只在 A1 / A2 证明；不在测试里证明「repair 比 rebuild 便宜」这类运行时事实。

## 11. 风险

| 风险 | 缓解 |
|---|---|
| 两套分发（packages / skills-recommend）漏改一套，行为分叉 | A1 覆盖两棵子树全部 SKILL.md |
| 日后合法新增的 rebuild 说明恰好复用旧措辞，被测试拦下 | 有意为之：旧措辞即被废弃的口径；确需新增时改 `STALE_PHRASES` 并在 PR 说明 |
| 正面断言钉住 README:83 片段，将来改写该句需同步测试 | 该片段是 repair-first 口径的锚点，改它本来就该过一遍本测试 |
| 三项条件句较长，表格单元格行宽增加 | MD013 已在 `.markdownlint-cli2.jsonc` 关闭；search 类用引用前置条件避免同文件重复 |
| 表格行长 | 同上 |
| pi 版技能从主 checkout 加载，合并前的 worktree 改动不影响在跑会话 | 无实测项，验收不依赖生效时点 |

## 12. 回滚

纯文档替换 + 一个新增测试文件，revert 单个 commit 即可；无数据、无契约迁移。
