# Issue #579 实现计划：promote_note 恢复「链接目标不存在」排障信号

- 设计文档：`docs/superpowers/specs/2026-12-05-promote-link-warning-design.md`
- Issue：[#579](https://github.com/zhuxixi/jfox/issues/579)
- 分支：`issue-579-restore-promote-link-warning`
- 目标：恢复 `promote_note()` 对未命中链接目标的 warning，同一次晋升聚合为一条；不改变任何落盘/链接结果。

## 验收追溯

| 验收 ID | 归属 task |
|---|---|
| A1 单条未命中告警（含 `promote <id>:` 前缀） | T1（实现）+ T2（断言） |
| A2 聚合/去重/顺序/自链/空链接 | T1（实现）+ T2（断言） |
| A3 纯函数格式化 | T1（实现）+ T2（断言） |
| A4 全命中时不告警 | T1（实现）+ T2（断言） |
| A5 链接相关回归 | T3 |
| A6 ruff / black | T3 |
| A7 落盘失败仍留信号 | T1（顺序保证）+ T2（断言） |

## Task 1：实现采集与聚合告警

**Files**

- Modify: `jfox/note.py`（新增模块级 `_format_unresolved_targets`；改 `promote_note()` 的 links 计算段）

**Steps**

1. 在 `promote_note` 之前新增纯函数：

   ```python
   def _format_unresolved_targets(targets: List[str]) -> str:
       """把未命中的链接原文渲染为 [[a]]、[[b]]（保持出现顺序去重）。"""
       return "、".join(f"[[{t}]]" for t in dict.fromkeys(targets))
   ```

2. `promote_note()` 的正文候选循环改为「`resolved` 标记 + 未命中收集」：命中（含自链）即置 `resolved=True`；
   循环结束仍 `resolved=False` 且首个候选非空时，把候选原文加入 `unresolved`。
3. `grounded_by` 循环：`find_by_title` 返回 `None` 时加入 `unresolved` 并 `continue`，自链仍静默跳过。
4. 在两个循环之后、`n.type` 变更之前：

   ```python
   if unresolved:
       logger.warning(
           f"promote {note_id}: 链接目标 {_format_unresolved_targets(unresolved)} 不存在，跳过"
       )
   ```

   位置必须在字段变更与 `update_note` 之前（A7）。

**Verify**

```bash
uv run python -c "import jfox.note; print(jfox.note._format_unresolved_targets(['b','a','b']))"
# 期望：[[b]]、[[a]]
```

## Task 2：补齐单测（A1–A4、A7）

**Files**

- Modify: `tests/unit/test_note_promote.py`（新增 `import re`；文件末尾追加 5 个 `def test_*`）

**Steps**

| 用例 | 覆盖 | 关键断言 |
|---|---|---|
| `test_promote_warns_on_unresolved_link_target` | A1 / D3 | `re.search(rf"promote {c.id}: 链接目标 .*不存在，跳过", caplog.text)` |
| `test_promote_aggregates_unresolved_warnings` | A2 / D2 / D4 / D5 / D7 | 恰 1 条；`缺一号` 去重；`index(缺一号) < index(缺二号)`；不含已解析标题、自链、`[[]]` |
| `test_format_unresolved_targets` | A3 | `["b","a","b"] → "[[b]]、[[a]]"`；`[] → ""` |
| `test_promote_no_warning_when_all_resolved` | A4 | `"不存在，跳过" not in caplog.text` |
| `test_promote_warns_before_update_failure` | A7 | `monkeypatch jfox.note.update_note → False`；返回 `False` 且 warning 仍存在 |

统一用 `caplog.at_level(logging.WARNING, logger="jfox.note")` 捕获；夹具沿用模块级 `_make_candidate` +
autouse `_mock_embedding_backend`（不加载真实模型）。

**Verify**

```bash
uv run pytest tests/unit/test_note_promote.py -q
# 期望：29 passed（既有 24 + 新增 5）
```

## Task 3：回归与静态检查

**Files**：无（只跑命令）

**Verify**

```bash
uv run pytest tests/unit/test_note_promote.py tests/unit/test_wiki_link_resolution.py \
  tests/unit/test_wiki_link_target.py tests/unit/test_note_index.py \
  tests/unit/test_add_backfill_links.py tests/unit/test_apply_backlinks.py \
  tests/unit/test_prompt_actions.py tests/unit/test_prompt_candidate.py -q
# 期望：134 passed

uv run ruff check jfox/note.py tests/unit/test_note_promote.py
uv run black --check jfox/note.py tests/unit/test_note_promote.py
# 期望：均退出 0
```

## Task 4：文档与提交

**Files**

- 新增：`docs/superpowers/specs/2026-12-05-promote-link-warning-design.md`（已在首个 commit）
- 本文件：`docs/superpowers/plans/2026-12-05-promote-link-warning.md`

**Steps**

1. `npx --yes markdownlint-cli2` 覆盖新增 md。
2. 实现单独 commit：`fix(note): restore promote link-target warning (#579)`。
3. push 分支、开 PR、打 `zima:needs-review`（步 9）。

**Verify**

```bash
npx --yes markdownlint-cli2 "docs/superpowers/**/*.md"
# 期望：0 issues
```
