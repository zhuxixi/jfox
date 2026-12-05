# #579 根因报告 + 设计：promote_note 恢复「链接目标不存在」排障信号

Drafted: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-12-05T09:24:00+08:00
Revised: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-12-05T09:29:00+08:00（处置 spec-cross-review 第 1 轮 5 条细化：R1-D1 计数口径、R1-D2 顺序断言、R1-D3 前缀断言、R1-D4 新增 A7、R1-D5 空链接断言）

- Issue: [#579](https://github.com/zhuxixi/jfox/issues/579) `bug(note): promote_note 迁移后丢失「链接目标不存在」的 logger.warning 排障信号`
- 路线: bug → 根因报告（`systematic-debugging`）
- 目标分支: `issue-579-restore-promote-link-warning`（worktree `.pi/worktrees/issue-579-restore-promote-link-warning`）
- 调研留痕: `research/01-现状与迁移史.md`

## 1. 问题

`promote_note()` 在计算 forward links 时，对「某个 `[[链接]]` 的所有候选标题都没命中任何笔记」的情况**不产生任何日志**。旧实现（`19305a0:jfox/note.py:611-612`）有一条 warning，`#574 / 2d00cdf` 重写链接构造时丢失（证据见调研 R1 第 1–3 节）。

影响：candidate 多由 LLM 合成，正文指向不存在标题很常见。晋升后 `links` 为空时，运维无法从日志区分三种情况——正文本来没有链接 / 链接全未命中 / 链接解析写了但落盘失败。这是该路径唯一的排障信号。

## 2. 根因

单一根因，无并发/时序成分：

1. `#458` 把契约从「单次 `find_by_title(title)`」改为「每个链接按候选序逐个 `find_by_title`，首个命中即止」。
2. 计划文档给出的替换片段（`docs/superpowers/plans/2026-10-15-wiki-link-hash-title.md:594`）只含候选迭代，**没有把旧的 `tm is None → logger.warning` 分支搬过来**。
3. 实现按计划原样落地；设计文档（`2026-10-15-wiki-link-hash-title-design.md:106`）只规定解析口径，从未要求静默。
4. 现有测试只覆盖命中路径，未命中路径无断言 → 缺口在 CI 中不可见。

## 3. 设计决策

| ID | 决策 | 依据 |
|---|---|---|
| D1 | 同一次 `promote_note` 调用内，未命中目标**聚合为一条** warning，不逐条刷屏 | issue 期望行为；candidate 未解析标题常见 |
| D2 | 聚合体按**出现顺序去重**（正文链接在前，`grounded_by` 在后） | 可预测、便于对账；避免同一目标重复出现 |
| D3 | 文本形态沿用旧前缀：`promote <id>: 链接目标 [[a]]、[[b]] 不存在，跳过` | 旧日志可按 `promote .*不存在，跳过` 检索；不引入新格式 |
| D4 | **自链不算未命中**：`find_by_title` 命中本笔记时保持既有「视同未命中、试下一候选」语义，但不进聚合列表 | 旧实现同样不对自链告警；自链是设计允许的写法，不是排障对象 |
| D5 | 锚点候选按「任一候选命中即已解析」判定：`[[标题#章节]]` 只要前缀命中就不告警 | 与 `split_wiki_target` 候选契约一致（#458） |
| D6 | `grounded_by` 的未命中同样纳入聚合（排在正文链接之后） | 旧实现把两类来源合并在同一列表判未命中；`grounded_by` 是 frontmatter 溯源字段，未命中同样是配置错误 |
| D7 | 空白候选不记录 | 与旧实现 `if not title: continue` 一致，避免 `[[]]` 噪声 |
| D8 | 聚合文本的渲染抽成模块级**纯函数** `_format_unresolved_targets(targets: List[str]) -> str` | 满足可测性拆分：去重/顺序/格式可独立单测，`promote_note` 只负责采集与一次 `logger.warning` |
| D9 | 日志级别 `WARNING`、logger `jfox.note`、**不阻塞**：`promote_note` 返回值与 links/backlinks 结果完全不变 | 旧实现即「警告不阻塞（round-4 issue-5）」；本 issue 只恢复信号，不改行为 |

### 行为规格（伪代码）

```python
idx = get_note_index()
target_ids: List[str] = []
unresolved: List[str] = []          # 采集：未命中的链接原文
for candidates in extract_wiki_link_targets(_strip_wiki_link_exclusions(n.content)):
    resolved = False
    for candidate in candidates:
        if not candidate:
            continue
        tm = idx.find_by_title(candidate)
        if tm is None:
            continue
        resolved = True             # 命中即已解析（含自链），D4/D5
        if tm.id == n.id:
            continue
        if tm.id not in target_ids:
            target_ids.append(tm.id)
        break
    if not resolved and candidates and candidates[0]:
        unresolved.append(candidates[0])   # D7
for raw in list(n.grounded_by or []):
    if not isinstance(raw, str) or not raw:
        continue
    tm = idx.find_by_title(raw)
    if tm is None:
        unresolved.append(raw)             # D6
        continue
    if tm.id == n.id:
        continue
    if tm.id not in target_ids:
        target_ids.append(tm.id)
if unresolved:                              # D1/D2/D9
    logger.warning(
        f"promote {note_id}: 链接目标 {_format_unresolved_targets(unresolved)} 不存在，跳过"
    )
```

纯函数：

```python
def _format_unresolved_targets(targets: List[str]) -> str:
    """把未命中的链接原文渲染为 `[[a]]、[[b]]`（保持出现顺序去重）。"""
    return "、".join(f"[[{t}]]" for t in dict.fromkeys(targets))
```

warning 在 `n` 的字段变更与落盘**之前**发出——即使后续 `update_note` 失败，未命中信息也已留在日志里。

## 4. 验收矩阵

| ID | 功能点 | 验收方式 | 具体验证 | 通过标准 |
|----|--------|----------|----------|----------|
| A1 | 单条未命中产生一条 warning | 自动化（unit） | `uv run pytest tests/unit/test_note_promote.py -q -k unresolved_link_target` | 通过；`caplog` 含 `[[这个标题不存在]]` 与 `不存在，跳过`，且记录以 `promote <c.id>: 链接目标` 开头（正则 `rf"promote {c.id}: 链接目标 .*不存在，跳过"`，钉住 D3 前缀与 note_id） |
| A2 | 多条未命中聚合、去重，已解析目标与自链不误报 | 自动化（unit） | `uv run pytest tests/unit/test_note_promote.py -q -k aggregates_unresolved` | 恰 1 条 warning；含 `[[缺一号]]`、`[[缺二号]]` 各 1 次；`msg.index("[[缺一号]]") < msg.index("[[缺二号]]")`（钉住 D2 正文先于 grounded_by）；不含已解析标题、自链标题与 `[[]]`（钉住 D7）；`links` 仍含真实目标 |
| A3 | 纯函数格式化（去重/顺序/空列表） | 自动化（unit） | `uv run pytest tests/unit/test_note_promote.py -q -k format_unresolved` | `["b","a","b"] → "[[b]]、[[a]]"`；`[] → ""` |
| A4 | 全部解析成功时不产生该 warning（负向分支） | 自动化（unit） | `uv run pytest tests/unit/test_note_promote.py -q -k no_warning_when_all_resolved` | `caplog` 无 `不存在，跳过` 记录 |
| A5 | 链接相关行为不回归 | 自动化（unit） | `uv run pytest tests/unit/test_note_promote.py tests/unit/test_wiki_link_resolution.py tests/unit/test_wiki_link_target.py tests/unit/test_note_index.py tests/unit/test_add_backfill_links.py tests/unit/test_apply_backlinks.py tests/unit/test_prompt_actions.py tests/unit/test_prompt_candidate.py -q` | 全绿且无新增 skip/xfail；`test_note_promote.py` 既有 24 个 test 函数（main 口径）全部通过 |
| A6 | 风格与静态检查 | 自动化（static） | `uv run ruff check jfox/note.py tests/unit/test_note_promote.py && uv run black --check jfox/note.py tests/unit/test_note_promote.py` | 均返回 0 |
| A7 | 落盘失败仍未命中信号仍在（失败分支） | 自动化（unit） | `uv run pytest tests/unit/test_note_promote.py -q -k warns_before_update_failure` | `monkeypatch jfox.note.update_note` 返回 `False` 时：`promote_note` 返回 `False`，且 `caplog` 仍含聚合 warning（钉住「warning 在落盘前发出」） |
| U1 | — | 不适用 | 本改动无用户可见 UI/输出变化，日志由 A1–A4/A7 直接断言 | — |

**用户实测项：无。** 理由：改动只在服务端日志，无 CLI/JSON 输出变化，`caplog` 足以证明行为；不需要人为观察。

## 5. 可测性拆分设计

| 单元 | 类型 | 副作用 | 测试边界 |
|---|---|---|---|
| `_format_unresolved_targets(targets)` | 新增纯函数（模块级，`jfox/note.py`） | 无 | 直接调用断言字符串：去重保序、空列表、单元素 |
| `promote_note()` 的采集与告警 | 既有函数内联逻辑 | `logger.warning`（仅一次）+ 既有落盘/索引 | 经公开入口驱动：`temp_kb_registered()` + `use_kb()` + `_make_candidate()`，用 `caplog.at_level(logging.WARNING, logger="jfox.note")` 断言记录条数与内容 |

- 采集逻辑不额外拆函数：它依赖 `idx.find_by_title` 的 I/O 边界与 `n.content`/`n.grounded_by`，拆出来只能得到一个带索引参数的半纯函数，收益低于新增的间接层；其正确性由 A1/A2/A4 经公开入口覆盖。
- 副作用隔离：唯一的对外副作用是 `logger.warning`，`caplog` 是其标准测试接口；不需要 monkeypatch `logging`。
- 既有夹具已保证测试秒级完成：`tests/unit/test_note_promote.py` 的 autouse `_mock_embedding_backend` 已 mock 嵌入后端（不加载真实模型）。

## 6. 非目标

- 不改 `find_by_title` / `split_wiki_target` 的解析契约。
- 不给 `add` / `edit` / `graph` 增加同款未命中告警（各自已有或另议）。
- 不把未命中目标写进 frontmatter、不新增 CLI 输出字段、不改 `docs/json-schemas.md`。
- 不改 warning 的日志级别配置（沿用项目默认）。
- 不处理 `_normalize_wiki_link_title` 等历史入口（已由 #574 删除）。

## 7. 保证边界与残留风险

- 该 warning 只在 `promote_note` 路径产生；candidate 若从未晋升，未命中链接不会被报告——本 issue 不解决全库悬空链接审计（见 #573）。
- `logger.warning` 是否可见取决于调用方日志配置（CLI 默认 WARNING 可见）；本设计不引入新的日志配置。
- 聚合体长度与未命中数量线性相关，极端情况（数百条未命中）会产生一条长日志；以 candidate 的实际体量，无截断设计。
- 行为不变性由 A5 的既有 `test_note_promote.py` 24 个 test 函数钉住，但「自链 href」等非链接语义不在本 issue 覆盖范围。

## 8. 部署与执行路径

- 测试与实现均在 worktree `WT=/home/elling/work/git-repo/jfox/.pi/worktrees/issue-579-restore-promote-link-warning`；worktree 内需 `uv sync --extra dev`（仅 dev 依赖，不加载嵌入模型）。
- 本 issue 无用户实测项，合并后无需部署动作；`jfox` 发布节奏另行处理（CLI 行为无变化）。
- 验证命令中的相对路径均在 worktree 根执行。
