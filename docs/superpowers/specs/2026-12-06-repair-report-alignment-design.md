# 批次设计：#620 / #623 / #624 — repair/status 报告口径一次性对齐

Drafted: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-12-06T14:32:00+08:00
Revised: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-12-06T14:50:00+08:00
Revised: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-12-06T15:05:00+08:00
Baseline: main@3a3fa63

## 1. 背景

三条 issue 都来自 #618（`jfox index repair` 首版）的报告层：修复动作本身正确，但报告
要么丢字段（#620）、要么把提交数当变更数（#623）、要么把已写入的计数藏着（#624）。
用户拿到的结论不足以判断「索引现在到底健康不健康、下次该跑 repair 还是 rebuild」。

合批理由：三条改同一段 CLI 分支、同一行 `docs/json-schemas.md`、同一批精确集合断言；
拆成三个 PR 要三次改同一行、过三轮同样的门禁。

## 2. 问题与根因（每条一句话）

- **#620**：`add` 把写路径告警并入 JSON（`cli.py:896-903`），`repair` 分支没做；
  维度不匹配时 `failed[]` 只有 `vector store rejected note`，真正的修法
  （`index rebuild`）藏在 `vector_store.last_dimension_warning` 里没人读。
- **#623**：`execute_repair` 写 `bm25_removed = len(plan.to_remove)`、`bm25_added = len(docs)`，
  都是**提交数**；`BM25Index.remove_documents_batch` 内部过滤了不存在的 id 却只回 `bool`，
  BM25 已漂移时报告虚高（1127 vs 实际 300）。`add_documents_batch` 对空分词文档同样跳过。
- **#624**：`build_repair_state` 写了 `repaired`/`removed`，`_index_status_payload` 只读
  `last_repair`；skipped-only 成功时时间戳刷新、计数为 0 却看不见 → 用户以为「刚修好」。

## 3. 目标

repair / status 的输出足以回答三个问题：**修了什么、修成多少、上次到底有没有实际修复**；
不改变修复动作本身的行为（写什么、删什么、何时熔断，全部不动）。

## 4. 非目标

- #621 的 8 份 SKILL.md / README 文案替换（下一批）。
- #625 的「repair 纳入写入侧缺失巡检」（方案未定）。
- verify 成功但结果可疑时的 repair 熔断（`~/.pi/agent/deferred-todos.md` 2026-12-05 条）。
- `repair` table 模式新增 bm25 计数展示（JSON 契约优先，table 保持现有行）。
- `add` / `edit` 的输出形状变更（只允许内部复用新纯函数，字段与文案不变）。
- 把 `repaired`/`removed` 嵌成 `last_repair{at,repaired,removed}` 的破坏性重排。

## 5. 设计决策

**D1｜批量 API 返回 `Optional[int]`，`None` = 失败。**
`add_documents_batch` / `remove_documents_batch` 返回「实际写入/删除的文档数」，
失败仍走既有回滚后返回 `None`。理由：`bool` 丢计数；`int + -1` 哨兵需要额外约定；
`tuple[bool,int]` 让所有调用点 unpack，收益不抵成本。破坏面已核：两个 API 均 #618 新增，
读返回值的调用方只有 `execute_repair`（`performance.bulk_import_notes` 忽略返回值）。
约定：调用方一律 `is None` 判失败，不得用 truthiness（0 是合法值）。

**D2｜`add_documents_batch` 的计数口径 = 实际进入索引的文档数。**
分词为空的文档被 `continue` 跳过，不计入；已存在 id 的覆盖算一次写入。
例外：覆盖已有 id 但新内容分词为空 → 旧条目已被内联移除、新内容又跳过，实际未入索引，计 0
（净效果为索引少一条）。

**D3｜失败时计数保持 0，失败由既有 `bm25_saved:false` + `failed[]` 表达。**
不新增 `bm25_failed` 字段，不把批量失败拆成逐条。

**D4｜repair JSON 复用 add 的字段名与条件写入语义**：
`vector_dimension_warning`（维度不匹配）、`semantic_index_warning`（编码不可用/中途掉线），
仅非空时出现，不改变 `success` 判定。

**D5｜抽纯函数 `_write_path_warnings(vs)` 统一 add / repair 的 JSON 告警字段。**
入参 duck-typed（`getattr`），返回 dict；add 与 repair 都 `result.update(...)`。
add 的 table 文案（含「笔记已保存，但未进入向量索引。」）保持逐字不变。

**D6｜status 加两个平铺键 `last_repair_repaired` / `last_repair_removed`（`int|None`）。**
从既有 `index_state.json` 的 `repaired`/`removed` 原样读取；缺失即 `None`。
不改 `last_repair` 时间键 → 加键而非重排，非破坏变更。

**D7｜skipped-only 成功仍推进 `last_repair`（保留 spec D10）。**
误导由 `(0 repaired, 0 removed)` 消除；不引入 `last_repair_skipped` / `no-op` 标记。

**D8｜table 的 `Last Repair` 行格式 `<iso> (<n> repaired, <m> removed)`；无记录仍 `Never`。**
回退：`last_repair` 存在但 `repaired`/`removed` 任一为 `None`（旧版 state / 手工编辑）时，退化为
裸 `<iso>`，不把 `None` 渲染成字面量。

**D9｜repair table 在失败明细之前打印告警行**，措辞与 add 对齐：
`⚠ <warning>`（维度不匹配时追加一行「笔记已保存，但未进入向量索引」不适用于 repair——
repair 的语义是索引侧失败，改为「向量索引写入被拒绝，需 index rebuild」提示）。

**D10｜新增测试命名纪律**：conftest 先对 nodeid `lower()` 再做子串匹配（类名也算），三组规则必须全部避开：
`vector`/`semantic`/`embedding`（→ embedding+very_slow）、`search`/`suggest`/`query`（→ slow）、
`bulk`/`batch`/`large`/`many`（→ slow+bulk）。命中任一组即被 Fast CI（`not embedding and not slow`）
静默 deselect，见 #622 教训。本批新增断言放在 `tests/unit/test_bm25_add_count.py`
与 `tests/unit/test_index_write_warnings.py`（两者都不命中任何组）。
**字段原名也不能照抄**：待断言的 `vector_dimension_warning` / `semantic_index_warning` 本身就带黑名单词，
用例/类名统一改用 `dim` / `embed`（如 `test_dim_warning_in_repair_json`），否则新用例同样进不了 Fast CI。

## 6. 契约变更

| 位置 | 变更前 | 变更后 | 兼容性 |
|---|---|---|---|
| `BM25Index.add_documents_batch` | `-> bool` | `-> Optional[int]` | 破坏（仓内 1 处读返回值，另 1 处忽略） |
| `BM25Index.remove_documents_batch` | `-> bool` | `-> Optional[int]` | 破坏（仓内仅 repair） |
| `index repair --json` | 无告警键 | + 可选 `vector_dimension_warning`、`semantic_index_warning` | 加键，非破坏 |
| `index repair --json` | `bm25_added/removed` = 提交数 | = 实际变更数 | 值语义修正，形状不变 |
| `index status --json` | 5 键（含 success） | + `last_repair_repaired`、`last_repair_removed` | 加键，非破坏 |
| `index status` table | `Last Repair: <iso>` | `Last Repair: <iso> (n repaired, m removed)` | 展示变更 |
| `docs/json-schemas.md` | 见 §8 | 同步上述三类 | — |

## 7. 数据流

```
verify_index() ──► plan_repair() ──► execute_repair(plan, vs, bm25, cfg)
                                        │
                                        ├─ orphan: vs.delete_notes_batch(ids) → report.removed
                                        │           bm25.remove_documents_batch(ids)
                                        │             ├─ None → bm25_saved=False + failed[bm25_remove]
                                        │             └─ n    → report.bm25_removed = n   ← #623
                                        └─ missing: 逐条 encode → report.repaired + docs
                                                    bm25.add_documents_batch(docs)
                                                      ├─ None → bm25_saved=False + failed[bm25_add]
                                                      └─ n    → report.bm25_added = n     ← #623

CLI repair 分支:
  result = report.to_dict()
  result.update(_write_path_warnings(vs))            ← #620（仅 json）
  success → save_index_state(build_repair_state(len(repaired), len(removed)))

index status:
  payload = _index_status_payload(vs_stats, bm25_stats, state)
    + last_repair_repaired / last_repair_removed      ← #624
```

## 8. 涉及文件（实现级）

- `jfox/bm25_index.py`：两个批量 API 的返回类型、docstring、成功/失败分支返回值。
- `jfox/indexer.py`：`execute_repair` 两处计数与失败判定。
- `jfox/cli.py`：新增纯函数 `_write_path_warnings`；add 的 JSON 分支改用它；
  repair 分支 `result.update(...)` + table 告警行；`_index_status_payload` 加两键；
  status table 渲染计数。
- `docs/json-schemas.md`：第 57 行 status/repair 子句；如需，§特殊语义说明不加条目
  （本次无新的「成功/失败」歧义）。
- 测试（改动）：`tests/unit/test_bm25_batch.py`、`tests/unit/test_bm25_remove_lot.py`、
  `tests/unit/test_bm25_concurrency.py`（`:216` 的 `is False` → `is None`）、
  `tests/unit/test_index_repair_execute.py`、`tests/unit/test_index_status_payload.py`、
  `tests/unit/schema_contract/test_index.py`、`tests/integration/test_index_repair_cli.py`、
  `tests/integration/test_index_status_persist.py`。
- 测试（新增）：`tests/unit/test_bm25_add_count.py`（add 侧新计数断言，命名避开 conftest 自动标记）、
  `tests/unit/test_index_write_warnings.py`。

## 9. 验收矩阵

| ID | 功能点 | 验收方式 | 具体验证 | 通过标准 |
|----|--------|----------|----------|----------|
| A1 | remove 批量返回实际删除数（含漂移、空列表、全缺席、失败） | 自动化（unit） | `uv run pytest tests/unit/test_bm25_remove_lot.py -q` | 1 条 absent 的提交数 2 → 返回 1；全缺席 → 0；失败 → None |
| A2 | add 批量返回实际写入数（空分词跳过、失败 None）且既有断言同步 | 自动化（unit） | `uv run pytest tests/unit/test_bm25_add_count.py tests/unit/test_bm25_batch.py tests/unit/test_bm25_concurrency.py -q` | 新文件（Fast CI 可见）：3 条全入 → 3、含 1 条空分词 → 2、`_save` 失败 → None；既有两文件 `is True/False` 断言改计数/None 后全绿。`test_bm25_batch.py` 整文件命中 `batch` 被 Fast CI 排除；`test_bm25_concurrency.py` 仅 `test_batch_rollback_restores_version_token`（`:216` 断言所在）命中 `batch` 被 deselect，故两文件须本机显式执行一次 |
| A3 | execute_repair 报告实际变更数，失败仍 `bm25_saved:false` | 自动化（unit） | `uv run pytest tests/unit/test_index_repair_execute.py -q` | BM25 返回 0 → `bm25_removed==0` 且 success 仍 true；返回 None → 既有 failed 条目 |
| A4 | repair JSON 透出两类告警（仅非空） | 自动化（integration） | `uv run pytest tests/integration/test_index_repair_cli.py -k warning -q` | 注入 dim/embed 告警后 JSON 含对应键；无告警时两键均不出现 |
| A5 | repair table 打印告警行 | 自动化（integration） | 同上文件 `-k table` 用例 | 输出含 `⚠` 与告警原文 |
| A6 | repair JSON 的 `bm25_removed` 不再虚报 | 自动化（integration） | 同上文件 `-k count` 用例（ghost orphan + BM25 返回 0） | `bm25_removed == 0` 且 `success is true` |
| A7 | `_write_path_warnings` 纯函数四组合 | 自动化（unit） | `uv run pytest tests/unit/test_index_write_warnings.py -q` | 两空→{}；单维→1 键；单 embed→1 键；双有→2 键 |
| A8 | status payload 两新键取值与默认 None | 自动化（unit） | `uv run pytest tests/unit/test_index_status_payload.py -q` | 精确集合含两键；state 有值/缺值两态 |
| A9 | status JSON 精确键集 + table 计数 + 旧 state 回退 | 自动化（integration） | `uv run pytest tests/integration/test_index_status_persist.py -q` | 集合断言同步；table 含 `(1 repaired, 0 removed)` 形态；`last_repair` 有值而计数键缺失时 table 只显示裸 `<iso>`，不出现 `None` |
| A10 | docs 与实现不漂移（status + repair 两个子句） | 自动化（static） | `uv run pytest tests/unit/schema_contract/ -q` | status 行子串断言更新后通过；同时新增一条 repair 子句断言（含两个可选告警键与「实际变更数」措辞） |
| A11 | add 输出形状不变 | 自动化（integration） | `uv run pytest tests/integration/test_no_embed_degradation.py -q`（前置：无 sentence-transformers 环境——本机 `is_local_embed_available()==False` 可直跑；装了 `--extra embed` 时改用 `.venv-noembed/bin/python -m pytest`；CI Fast job 天然满足） | `semantic_index_warning` 仍在，且输出非整文件 skip |
| A12 | 门禁 | 自动化（static/build） | `uv run black --check jfox tests`、`uv run ruff check jfox tests`、`npx --yes markdownlint-cli2` | 全绿 |

自动化验证全部为 `unit`/`integration`/`static` 三级，无 `用户实测` 项：三条 issue 都是
一次性 CLI 进程内的输出契约，没有外部服务或人工观察面。

## 10. 可测性拆分设计（硬约束）

1. **`_write_path_warnings(vs) -> dict`（纯函数，`jfox/cli.py`）**
   - 只读 `last_dimension_warning` / `last_embed_warning`，不取单例、不打印；
   - 单测直接传 `SimpleNamespace`/`None` 四组合；CLI 接线由 A4/A5 覆盖。
2. **`_index_status_payload(vs_stats, bm25_stats, state)`（既有纯函数，加两键）**
   - 仅扩键，不引入 IO；A8 用 dict 直测。
3. **`BM25Index.*_documents_batch`（对象方法，副作用隔离在 `_save`）**
   - 计数在方法内由 `len(present)` / 实际 append 次数得出；测试用既有 fixture
     （`_load` patch + `_save` mock）注入空分词（`_tokenize` 返回 `[]`）与落盘失败。
4. **`execute_repair`（依赖注入编排）**
   - FakeBM25 返回 0 / None 两个分支，断言 report 字段；不碰真实索引。
5. **CLI 接线**：`CliRunner` + patch `Indexer.verify_index` / `execute_repair`
   （注入 warning、返回构造好的 `RepairReport`），全程 encode-free。

测试边界：计数口径只在 BM25 单测证明；report 字段只在 execute 单测证明；
JSON/table 形状只在 CLI 集成证明。不在 CLI 测试里重新证明计数算法。

## 11. 风险

| 风险 | 处置 |
|---|---|
| 残留 `if api(...)` truthiness 调用 → 0 变更被当失败 | 生产读返回值调用点 3 处（`indexer.py:495`、`:528`、`performance.py:280` 忽略返回值）+ 测试断言点（`test_bm25_concurrency.py:216` 等）；改前用 `rg -n "(add\|remove)_documents_batch" jfox tests` 与 `rg -n "is (True\|False)" tests/unit/test_bm25_*.py` 全量枚举，逐一改 `is None`；D1 写进 docstring |
| 既有测试 `return_value=False` 变成「成功但 0 条」而静默失去测试意义 | A3/A6 明确要求改成 `None`；PR 描述里点名这两个用例 |
| status 精确集合断言（2 文件 + 1 契约行）漏改 → Fast CI 红 | A8/A9/A10 作为同一 task 的验证命令 |
| 测试命名撞 conftest 自动标记被 Fast CI 排除 | D10；新文件命名 `test_index_write_warnings.py` |
| `docs/json-schemas.md` 单行表格过长触发 markdownlint | 行宽规则已在 `.markdownlint-cli2.jsonc` 禁用；A12 兜底 |

## 12. 回滚

三处改动互相独立，可按文件回滚；`bm25_*` 返回值语义变化只在仓内 3 个调用点，
回滚时同步改回 `bool` 即可。状态文件加键不影响旧版本读取（旧版本忽略未知键）。
