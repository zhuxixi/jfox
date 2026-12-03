# Spec: `jfox index repair` —— 向量差集驱动的增量索引修复（#387）

Drafted: qwen-token-plan-individual-cn/qwen4-max (selected) · qwen-token-plan-individual-cn/qwen4-max (physical) @ 2026-12-01T08:22:00+08:00
Revised: qwen-token-plan-individual-cn/qwen4-max (selected) · qwen-token-plan-individual-cn/qwen4-max (physical) @ 2026-12-01T08:45:00+08:00
Revised: qwen-token-plan-individual-cn/qwen4-max (selected) · qwen-token-plan-individual-cn/qwen4-max (physical) @ 2026-12-01T09:05:00+08:00
Revised: qwen-token-plan-individual-cn/qwen4-max (selected) · qwen-token-plan-individual-cn/qwen4-max (physical) @ 2026-12-01T09:20:00+08:00

Issue: <https://github.com/zhuxixi/jfox/issues/387>
Follow-up: <https://github.com/zhuxixi/jfox/issues/616>（BM25 自身对账，本次不做）

## 1. 背景与目标

`jfox index rebuild` 是唯一修复路径，`Indexer.index_all()` 一进来就 `reset_collection()`
删整个 ChromaDB collection 再全量重嵌（`jfox/indexer.py:227`）。全量的唯一硬理由是切换
embedding 模型后维度不匹配（#161），但日常的漏索引与孤儿数据被裹挟着也走全量，成本与笔记
总量成正比而非与坏条数成正比。

实测（2026-12-01，默认 KB）：文件 3986 条、向量 3974 条、missing 12、orphan 0；
`index verify` 3.4 秒；单条 `encode_single` 65.3 ms；全量 rebuild 端到端约 20 分钟
（历史单价 ~300 ms/条 × 3986）。

**目标**：新增 `jfox index repair`，按 `verify_index()` 的向量差集只修不一致部分，
耗时与坏条数成正比。12 条 missing 场景目标 ≤ 15 秒（预估 ~8 秒）。

**关键约束（调研 R2 实测得出）**：BM25 单条 API `add_document()` / `remove_document()`
每次都做全库 `_rebuild_index()`（0.453 s）+ 全量 `_save()`（24.3 MB pkl，序列化 0.541 s），
约 1 s/条。**逐条调用会让 1127 条孤儿场景耗时约 19 分钟，增量收益归零。所有 BM25 变更必须批量提交。**

## 2. 非目标

- BM25 自身的 id 级差集诊断与修复（#616）。本次只顺带同步「向量差集涉及的那些条目」的 BM25。
- 索引内部损坏检测（#318，两边 id 都在但 embedding/metadata 不匹配），差集检测不到，仍靠全量 rebuild。
- 内容变更检测（hash / mtime 跟踪）。「哪些笔记不一致」由 verify 差集回答，不引入新存储。
- `--dry-run`。`index verify` 已是只读预览，再加一个旗标是重复功能。
- 切换 embedding 模型场景。仍必须 `rebuild`（维度不匹配）。
- 修改 `rebuild` / `rebuild-bm25` 的现有行为（含 #563 的 `list_notes` 硬上限）。

## 3. 决策表

| 编号 | 决策点 | 选择 | 理由 |
|---|---|---|---|
| D1 | CLI 入口 | 独立 action `jfox index repair` | 与 `rebuild` 语义分离；用户已确认 |
| D2 | 对账口径 | 只用 `verify_index()` 的向量差集 | 用户已确认 A 方案；BM25 对账拆 #616 |
| D3 | 批量层形态 | 对称补两个批量 API（`BM25Index.remove_documents_batch` + `VectorStore.delete_notes_batch`） | 改动局部、语义对称、各自可独立测；混合场景多一次落盘（~1.1 s）相对 20 分钟可忽略。用户已确认 |
| D4 | archived 笔记 | 计入 missing，**不当孤儿** | archived 是 frontmatter 软删除（`models.py:81`），文件留在原地；`verify_index()` 与 `index_all()` 均不过滤，`rebuild` 用 `include_archived=True` |
| D5 | duplicate / unreadable | 原样透传进报告；unreadable 不参与修复 | verify 把 duplicate 单列但**不**将其排除出差集——重复 id 若未入索引会出现在 missing_from_index，repair 会按 find_note_file 返回的第一个文件索引（与 rebuild 的 last-wins 同属任意选择，二者可能选中不同文件）；duplicate_ids 原样透传供用户自行解决。unreadable 文件不产生 id，天然不参与修复。 |
| D6 | 无编码能力（#519） | 只清 orphan，missing 全部进 `skipped_no_embedding` | 绝不删除或清空既有向量行，遵守 `add_or_update_note()` 的 #519 不变量 |
| D7 | 输入来源 | verify 差集 + `NoteManager.find_note_file()` 定位文件 | 绕开 `list_notes(limit=10000)`（#563）；定位面窄于 verify 的 rglob，保证边界见 §10.6 |
| D8 | 执行顺序 | 先清 orphan，再补 missing | 差集保证两集合不相交；先删后补避免同 id 顺序歧义 |
| D9 | 逐条失败 | 不中断，记入 `failed` 继续下一条 | 部分修复优于全放弃；报告如实呈现 |
| D10 | 索引状态 | 新增 `last_repair` 键，**读旧 state 后 merge 再写** | 复用 `last_rebuild` 会让「上次全量重建时间」失真；`save_index_state()` 是整体覆写，不 merge 会丢 `last_rebuild` |
| D11 | `index status` | 输出新增 `last_repair` 字段 | 否则写入的键无人可见 |
| D12 | 退出码 | `success:false` → exit 1 | 与 `verify` 的错误分支一致 |
| D13 | 并发保护 | 批量写复用 `_save()` 既有乐观并发控制 | 绕过会重新引入 #385 损坏风险（#391/#403/#404 的成果） |

## 4. 组件契约

### 4.1 `BM25Index.remove_documents_batch(note_ids: List[str]) -> bool`（新增）

位置：`jfox/bm25_index.py`，紧邻 `add_documents_batch()`。镜像其结构与失败语义。

- 空列表 → 返回 `True`，**不重建、不落盘**。
- 先过滤出 `doc_mapping` 中真实存在的 id；若一个都不存在 → 返回 `True`，**不重建、不落盘**（no-op 短路）。
- 在 `self._mem_lock` 内快照 `documents / doc_ids / doc_types / doc_mapping / bm25 /
  _pending_ops 长度 / needs_rebuild / _loaded_write_version`。
- 批量内存移除（内联，不触发单条路径的 rebuild/save），每条记 `_pending_ops.append(("remove", nid, "", None))`。
- **一次** `_rebuild_index()` + **一次** `_save()`。
- `_save()` 失败 → 锁内回滚全部快照（与 `add_documents_batch` 一致）→ 返回 `False`。
- 返回 `True` 表示已落盘；`False` 表示本次修改未落盘且已回滚。

### 4.2 `VectorStore.delete_notes_batch(note_ids: List[str]) -> bool`（新增）

位置：`jfox/vector_store.py`，紧邻 `delete_note()`。

- 空列表 → 返回 `True`，**不触碰 collection**（不触发 `init()`）。
- 一次 `collection.delete(ids=list(note_ids))`。不存在的 id 由 Chroma 静默忽略（与单条 `delete_note` 行为一致）。
- 异常 → `logger.error` + 返回 `False`，不抛。

### 4.3 `RepairPlan` 与 `plan_repair()`（新增，纯函数）

位置：`jfox/indexer.py`。

```python
@dataclass
class RepairPlan:
    to_index: List[str]            # 需重嵌的 note id
    to_remove: List[str]           # 需删除的孤儿 id
    skipped_no_embedding: List[str]  # 无编码能力时跳过的 missing
    duplicate_ids: List[Dict[str, Any]]
    unreadable_files: List[str]
    noop: bool


def plan_repair(verification: Dict[str, Any], embedding_available: bool) -> RepairPlan:
    """纯函数：不读磁盘、不碰索引、不加载模型。"""
```

- `verification` 含 `"error"` → 抛 `ValueError(error_text)`，由 CLI 转 `{success:false, error}`。
- `to_remove = verification["orphaned_in_index"]`（原样，保持排序）。
- `embedding_available=True` → `to_index = verification["missing_from_index"]`、`skipped_no_embedding = []`。
- `embedding_available=False` → `to_index = []`、`skipped_no_embedding = missing`。
- `duplicate_ids` / `unreadable_files` 原样透传（缺键按空列表）。
- `noop = not to_index and not to_remove and not skipped_no_embedding`（R2-G1：无编码能力时
  missing 全进 skipped，此时不是「索引已一致」，不得按 noop 短路丢弃 skipped 列表）。

### 4.4 `RepairReport` 与 `Indexer.execute_repair()`（新增，副作用隔离）

```python
@dataclass
class RepairReport:
    repaired: List[str]
    removed: List[str]
    failed: List[Dict[str, Any]]      # {"id": Optional[str], "stage": str, "error": str}
    skipped_no_embedding: List[str]
    duplicate_ids: List[Dict[str, Any]]
    unreadable_files: List[str]
    bm25_added: int
    bm25_removed: int
    bm25_saved: bool
    noop: bool

    def to_dict(self) -> Dict[str, Any]:
        """success = not failed and bm25_saved；附 checked="vector_store"。

        success:false 时必须附非空顶层 error（docs/json-schemas.md 分流规则 +
        tests/test_json_schema_contract.py:52-57 的 assert_json_shape 钉死）：
        - failed 非空 → error = f"repair finished with {len(failed)} failed entry(ies)"
        - failed 为空但 bm25_saved=False → error = "BM25 sync failed, vector fixes kept"
          （防御性分支：步骤 5 保证 BM25 失败必追加 failed，正常路径不可达）
        success:true 时不含 error 键。
        """
```

`execute_repair(plan, vector_store, bm25_index, config) -> RepairReport`：依赖经参数注入，
便于用 fake 替换；不在函数内部取全局单例。

执行顺序：

0. **构造报告时先从 plan 透传三字段**：`skipped_no_embedding` / `duplicate_ids` / `unreadable_files`
   原样拷入 `RepairReport`（R2-G1：这三字段不由步骤 2-5 产生，必须在此填充，否则 A8/A11 必然失败）。
1. `plan.noop` → 直接返回报告（`noop=True`、`bm25_saved=True`，**保留步骤 0 透传的三字段**），
   **零写入、零模型加载**。
2. orphan：`vector_store.delete_notes_batch(plan.to_remove)`；成功则整批记 `removed`，
   失败则整批记 `failed`（`id=None`、`stage="vector_remove"`）。
   随后 `bm25_index.remove_documents_batch(plan.to_remove)`，结果写 `bm25_removed` / `bm25_saved`。
3. missing：逐条 `NoteManager.find_note_file()` + `load_note()` + `vector_store.add_or_update_note()`；
   成功记 `repaired` 并收集 `(id, f"{note.title} {note.content}", type)`；失败记 `failed`（`stage="index"`）并继续。
   **BM25 喂入拼接用空格**，与 `note.py:187` / `note.py:766` / `performance.py:277` 三处既有约定一致（R1-D2）；
   向量侧仍由 `add_note()` 内部用 `f"{title}\n{content}"`（`vector_store.py:144`）——两条路径各自沿用既有约定，本次不统一。
4. 收集结果非空 → **一次** `bm25_index.add_documents_batch(docs)`，结果写 `bm25_added` / `bm25_saved`。
5. BM25 任一批量失败 → `bm25_saved=False`，追加 `failed`（`id=None`、`stage="bm25_remove"` 或 `"bm25_add"`）。
   **向量侧已成功的修复不回滚**，报告如实呈现「向量已修、BM25 未同步」。

`bm25_saved` 语义：本次无 BM25 变更时为 `True`；有变更时为最后一次批量调用的返回值；
两次批量都有且任一失败则为 `False`。

### 4.5 `build_repair_state()`（新增，纯函数）

位置：`jfox/index_state.py`。

```python
def build_repair_state(repaired: int, removed: int, now: Optional[datetime] = None) -> dict:
    return {"last_repair": ts.isoformat(), "repaired": repaired, "removed": removed}
```

merge 必须抽成纯函数，否则它内联在 CLI 里够不到单元测试（R1-G2）：

```python
def merge_repair_state(existing: Optional[dict], fragment: dict) -> dict:
    """纯函数：返回合并后的新 dict，不修改入参；existing 为 None / 非 dict 时按 {} 处理。"""
```

CLI 侧写入：`save_index_state(merge_repair_state(load_index_state(config), build_repair_state(...)), config)`。
**仅 `success:true` 时写**（与 #539 成功路径落盘一致）。

### 4.6 CLI 接线

- `jfox/cli.py:3094` 的 action help 追加 `repair`；**`cli.py:3086` 的 "Unknown action" 提示串同步追加**
  （action 列表两处硬编码，R2-D4）。
- `_index_impl()` 新增 `elif action == "repair":` 分支：
  `verify_index()` → `plan_repair(verification, is_embedding_service_available())` →
  `execute_repair(...)` → merge 写 state → 输出。
- **verify-error 与 `ValueError` 必须在本分支内发射 JSON**（R2-D1）：`index()` 的通用异常处理器
  （`cli.py:3115-3121`）只认 `--json` 旗标、不认 `--format json`，依赖它会让 `--format json` 的错误
  路径输出 table 文本。仿 verify 的模式（`cli.py:3029-3033`）按 `output_format == "json"` 用
  `output_json({"success": False, "error": ...})` 发射后 `raise typer.Exit(1)`。
- `index status` 新增 `last_repair`：改既有纯函数 `_index_status_payload()`（`jfox/cli.py:204`）追加
  `"last_repair": (state or {}).get("last_repair")`，JSON/table 两态共用取数源。
  table 模式同步增打 `Last Repair` 行（现有 table 只打 Last Rebuild，`cli.py:2926-2934`）。
- table 输出：repaired / removed / failed / skipped 计数，列表最多展示 5 条（与 verify 一致）；
  **duplicate / unreadable 列表同样展示（≤5 条）**，与 verify 的呈现对称（R3-D3）。
  **noop 文案分两种情形**（R2-G1）：`skipped_no_embedding` 为空 → 「向量差集已一致，无需修复」
  （若 duplicate / unreadable 非空，追加提示「另有 N 条重复 id / M 个不可读文件，见 `index verify`」）；
  非空 → 「无可执行的修复：N 条 missing 因语义组件不可用被跳过（见 skipped_no_embedding）」，
  不得宣称索引已一致。末尾固定提示「BM25 自身漂移不在本次覆盖范围，见 `index bm25-status`」。
- json 输出：`print(output_json(report.to_dict()))`；`success:false` → `raise typer.Exit(1)`。
- `--kb` 由现有 `index` 命令的 `use_kb(kb)` 上下文天然支持，无需新增参数。

## 5. 数据流

```text
jfox index repair [--kb X] [--format json]
  └─ Indexer.verify_index()            只读，3.4 s，不加载模型
       └─ plan_repair(verify, embed?)  纯函数，分类
            └─ execute_repair(plan, vs, bm25, config)
                 ├─ orphan: delete_notes_batch → remove_documents_batch
                 └─ missing: 逐条 encode+upsert → add_documents_batch（一次）
                      └─ RepairReport.to_dict()
                           └─ merge index_state（success 才写）
                                └─ table / json 输出 + 退出码
```

## 6. 错误处理与降级

| 情形 | 行为 | 报告体现 |
|---|---|---|
| verify 返回 error（目录不可读） | 不修复，exit 1 | `{success:false, error}` |
| 差集为空 | no-op，零写入零模型加载 | `noop:true`，各计数 0 |
| 无编码能力（#519） | 只清 orphan | `skipped_no_embedding` 列出全部 missing |
| 单条笔记文件找不到 / 解析失败 | 记 failed 继续 | `failed[{id, stage:"index", error}]` |
| 单条编码失败 | 记 failed 继续 | 同上 |
| Chroma 批量删除失败 | 整批记 failed | `failed[{id:null, stage:"vector_remove"}]` |
| BM25 批量失败 | 不回滚向量，标 `bm25_saved:false` | `failed[{id:null, stage:"bm25_*"}]` |
| duplicate / unreadable | 不猜文件：unreadable 不修复；duplicate 若在 missing 按普通 missing 索引（取 find_note_file 首个） | 对应字段原样列出 |

**失败输出形状**：任何 `success:false` 都必带非空顶层 `error`（见 §4.4 `to_dict()`），满足
`docs/json-schemas.md` 分流规则与 `tests/test_json_schema_contract.py` 的 `assert_json_shape`。
`failed[]` 保留明细，`error` 只做汇总。

## 7. 可测性拆分设计（实现阶段硬约束）

| 单元 | 职责 | 依赖 | 怎么测 | 测试边界 |
|---|---|---|---|---|
| `plan_repair()` | 差集分类 | 无（纯函数） | unit，直接传 dict | 不碰磁盘/索引/模型；含 error 抛 ValueError |
| `build_repair_state()` | 构造状态片段 | `now` 可注入 | unit，固定 now 断言 | 纯函数，不写文件 |
| `merge_repair_state()` | 合并既有 state | 无（纯函数） | unit，断言 `last_rebuild` 保留、入参不被修改 | 纯函数，不写文件 |
| `RepairReport.to_dict()` | 报告序列化 + success 判定 | 无 | unit，构造各失败组合 | 纯函数 |
| `remove_documents_batch()` | BM25 批量删 | 真 BM25 + 临时目录 | unit，monkeypatch 计数 `_rebuild_index` / `_save` | 只测批量语义与回滚，不测 Chroma |
| `delete_notes_batch()` | Chroma 批量删 | fake collection | unit，断言 `delete` 调用次数与入参 | 不测编码 |
| `execute_repair()` | 编排 | 注入 fake vs / bm25 | unit，断言调用次数、失败聚合、顺序 | 不加载真模型、不碰真 Chroma |
| CLI `repair` 分支 | 接线 + 输出 + 退出码 | 临时 KB 真子进程 | integration | 只测契约字段与退出码 |
| `_index_status_payload()` 的 `last_repair` | 组装 status 输出 | 无（纯函数） | unit（`test_index_status_payload.py` 集合断言）+ integration | 与既有 `last_rebuild` 断言并列 |

**硬约束**：`plan_repair` / `build_repair_state` / `to_dict` 必须保持纯函数；
`execute_repair` 的依赖必须经参数注入，不得在内部取全局单例；实现不得把已拆分的纯逻辑
重新耦合回 IO 函数。

## 8. 验收矩阵

| ID | 功能点 | 验收方式 | 具体验证 | 通过标准 |
|---|---|---|---|---|
| A1 | 差集分类正确（missing/orphan/混合/空） | 自动化验证（unit） | `uv run pytest tests/unit/test_index_repair_plan.py` | 4 种输入分类与 noop 判定全部断言通过 |
| A2 | 差集为空时零写入零模型加载 | 自动化验证（unit） | 同上 + `test_index_repair_execute.py` | fake vs/bm25 调用次数为 0，backend 未被触碰；有 skipped 时不判 noop |
| A3 | orphan 清理不加载 embedding 模型 | 自动化验证（unit） | `uv run pytest tests/unit/test_index_repair_execute.py` | monkeypatch backend 断言 encode 调用次数 0 |
| A4 | BM25 批量删：N 条只 1 次 rebuild + 1 次 save | 自动化验证（unit） | `uv run pytest tests/unit/test_bm25_batch_remove.py` | 计数断言各为 1；空列表/全不存在时为 0 |
| A5 | BM25 批量删 save 失败回滚 | 自动化验证（unit） | 同上 | 内存与 pending 恢复到批次前快照，返回 False |
| A6 | Chroma 批量删一次调用 | 自动化验证（unit） | `uv run pytest tests/unit/test_vector_store_batch_delete.py` | `collection.delete` 调用 1 次且入参为全量 id；空列表 0 次 |
| A7 | missing 逐条重嵌 + BM25 一次批量 | 自动化验证（unit） | `test_index_repair_execute.py` | encode 调用 N 次、`add_documents_batch` 1 次 |
| A8 | 无编码能力降级（含 orphan=0 的 noop 边界） | 自动化验证（unit） | 同上 | missing 全进 skipped 且**报告仍带 skipped 列表**（不因 noop 短路丢失），向量行零删除 |
| A9 | 逐条失败不中断 + 批次失败聚合 | 自动化验证（unit） | 同上 | failed 条目含 stage；后续条目仍被处理 |
| A10 | archived 计入 missing 不当孤儿 | 自动化验证（unit） | `test_index_repair_plan.py` + 临时 KB | archived 笔记出现在 to_index，不在 to_remove |
| A11 | duplicate / unreadable 透传不猜 | 自动化验证（unit） | `test_index_repair_plan.py` | duplicate/unreadable 原样透传；重复 id 仍在 missing 时按普通 missing 处理（不猜文件，取 find_note_file 首个）；unreadable 不进修复集合 |
| A12 | `build_repair_state` + `merge_repair_state` 两纯函数 | 自动化验证（unit） | `uv run pytest tests/unit/test_index_state.py` | 固定 now 的片段字段正确；合并后两键并存、入参不被修改、existing 为 None 时不抛 |
| A13 | CLI `index repair --json` 契约 + `--kb` + 退出码 + state 落盘 | 自动化验证（integration） | `uv run pytest tests/integration/test_index_repair_cli.py` | 字段齐全、`--kb` 生效、部分失败 exit 1 且 `error` 非空；先 rebuild 再 repair 后 `last_rebuild` 与 `last_repair` 并存；失败 repair 后 state 不变；verify-error 分支在 `--format json`（不带 `--json`）下仍输出 JSON 且 exit 1；table 模式含 duplicate/unreadable 列表与两种 noop 文案 |
| A14 | `index status` 输出 `last_repair` | 自动化验证（unit + integration） | `uv run pytest tests/unit/test_index_status_payload.py tests/integration/test_index_status_persist.py` | 两处精确集合断言含 `last_repair`；repair 后 status 出现该字段 |
| A15 | 文档与契约同步 | 自动化验证（static） | `uv run pytest tests/test_json_schema_contract.py tests/unit/schema_contract/ tests/integration/test_cli_reference_generation.py` + `npx --yes markdownlint-cli2` | 契约测试（含 schema_contract 防漂移）与 lint 全通过 |
| A16 | `RepairReport.to_dict()` 失败组合的 error 契约 | 自动化验证（unit） | `uv run pytest tests/unit/test_index_repair_report.py` | failed 非空 / bm25_saved=False 两分支均产出非空 error；success:true 时无 error 键 |
| U1 | 真实 KB 效果实测 | 用户实测 | 见下方步骤 | 12 条 missing 修复后 verify healthy，耗时 ≤ 15 s |
| U2 | 真实 KB 孤儿场景 | 用户实测 | 见下方步骤（需用户授权删数据） | 孤儿清理后 verify healthy，且未加载模型 |

**部署前置与时机（U1/U2 共用，R1-G3）**：本机裸 `jfox` 解析到
`~/.local/share/uv/tools/jfox-cli/`（实测为 `jfox_cli-1.18.0` 冻结快照，非 editable），
**不包含本功能**。两条合法执行路径，二选一：

- **合并后、发版前**：在主 checkout `git pull && uv sync --extra dev --extra embed`，
  用 `uv run jfox …`（repo venv 为 editable）执行。
- **发版后**：`uv tool upgrade jfox-cli`，再用裸 `jfox …`。

开始计时前先跑 `uv run jfox index --help`（或等价裸命令），确认 action 列表含 `repair`；
不含则说明跑在旧代码上，**停止实测**，不得记录结果。

**U1 步骤**（需用户明确同意后执行，会写真实知识库）：

1. 按上述前置确认 `repair` 在 action 列表内。
2. `uv run jfox index verify --json` 记录 missing 数。
3. `time uv run jfox index repair --json` 记录耗时与 repaired 列表。
4. 再跑 `uv run jfox index verify --json`，确认 `healthy:true`、missing 归零。
5. 通过标准：耗时 ≤ 15 秒，repaired 数等于步骤 2 的 missing 数，verify 转 healthy。

**U2 步骤**（本次默认 `pending`，需用户在真实 KB 上授权删除后才可执行）：

1. 按上述前置确认 `repair` 在 action 列表内。
2. 在真实 KB 上确认存在 orphan（当前为 0，需等自然出现或用户指定测试库）。
3. `time uv run jfox index repair --json`。
4. 通过标准（可观测等价物，R1-D4：daemon 的 `/encode` 无请求级日志、access log 关闭，
   「未收到 encode 请求」不可直接观测）：`removed` 数与 orphan 数一致、`repaired` 与
   `skipped_no_embedding` 均为空数组（missing 路径未走即无编码）、耗时 ≤ 30 秒、verify 转 healthy。

## 9. 文档与契约同步清单

| 文件 | 改什么 |
|---|---|
| `jfox/cli.py` | action help（`:3094`）与 Unknown action 提示串（`:3086`）均追加 `repair` |
| `docs/cli-reference.md` | 由 `scripts/generate_docs.py` 重新生成（CI docs-drift 门禁） |
| `docs/json-schemas.md` | `index <action>` 行追加 repair 字段；`status` 行追加 `last_repair`；**在错误分支括注或特殊语义说明里登记「仅 repair 的错误分支接受 `--format json`」为例外**（其余 index 动作维持 `--json` 约定，R3-D2） |
| `tests/test_json_schema_contract.py` | 追加 `("index-repair", ["index","repair"], False)` 契约条目 |
| `README.md` | index 命令段补 repair 与「日常 repair / 切模型 rebuild」分工 |
| `docs/troubleshooting.md` | 索引不一致处置改为首选 repair |
| `packages/cc-plugin/skills/manage/SKILL.md` | index 命令描述 |
| `packages/kimi-plugin/skills/jfox-manage/SKILL.md` | 同上 |
| `skills-recommend/pi/jfox-common/SKILL.md` | 同上 |
| `skills-recommend/kimi-cli/jfox-common/SKILL.md` | 同上 |
| `docs/cli-descriptions.yaml` | `jfox index` 描述补 repair（现为 "Inspect, rebuild, or verify…"，无门禁覆盖文本完备性） |
| `CLAUDE.md:72` | `index_state.py` 行的落盘来源补 `index repair` |
| `tests/unit/test_index_status_payload.py` | 精确集合断言补 `last_repair`（A14） |
| `tests/integration/test_index_status_persist.py` | `:31` 精确集合断言补 `last_repair`（A14） |
| `tests/unit/schema_contract/test_index.py` | `:15` 的 status 字段子串断言随文档同步改为含 `last_repair`（R3-D1；unit+fast 标记，进 PR Fast CI） |

全仓 `rg -n 'index rebuild|index verify'` 复核，确认无遗漏的 index 命令描述。

## 10. 风险与已知限制

1. **`rebuild` 会清掉 `last_repair`**：`save_index_state()` 是整体覆写，`rebuild` / `rebuild-bm25`
   仍按 #539 原语义写入三键。本次不改它们的覆写行为（非目标），故全量重建后 `last_repair` 会消失。
   repair 侧通过 merge 保证不丢 `last_rebuild`，反向不保证。
2. **BM25 自身漂移仍不可见**：报告固定提示覆盖范围，避免用户误判「修完就两份索引都准」。#616 跟进。
3. **性能数字是预估**：编码与 BM25 重建/序列化单价为实测，24 MB 磁盘写与持久化 Chroma 删除单价未实测。
   U1 的 15 秒阈值留了约 2 倍余量。
4. **混合场景两次落盘**：既缺又有孤儿时 BM25 落盘两次（~2.2 s），是 D3 的自觉取舍。
5. **`index_note()` 不复用**：它只写向量不写 BM25，直接复用会造成「宣称修好但 BM25 仍缺」。
   本次由 `execute_repair` 自行编排，`index_note()` 保持原样不动。
6. **修复定位面窄于 verify 的对账面（R1-D1）**：`verify_index()` 用 `notes_dir.rglob("*.md")`
   全递归（`indexer.py:306`），而 `NoteManager.find_note_file()` 只遍历 6 个 NoteType 一级目录、
   glob 非递归（`note.py:1193-1218`）。位于自建子目录 / 嵌套目录的 `.md` 会被 verify 计入 missing，
   repair 时落 `failed(stage="index", error="file not found")` 而非 repaired。
   本次不改 `find_note_file`、也不让 verify 透传路径（避免扩范围）；实测真实 KB 无嵌套目录，今日零影响。
7. **duplicate id 不被排除出差集（D5）**：verify 的 `duplicate_ids` 只是单列提示；重复 id 若未入索引
   仍会出现在 `missing_from_index`，repair 按 `find_note_file` 返回的第一个文件索引
   （与 rebuild 的 last-wins 同属任意选择，二者可能选中不同文件）；用户仍需按 `duplicate_ids` 自行解决重复文件。
