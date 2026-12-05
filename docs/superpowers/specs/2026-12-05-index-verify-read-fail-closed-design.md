# Spec / 根因报告：#622 —— `verify_index()` 读失败必须 fail-closed，防止 `index repair` 全量误判

Drafted: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-12-05T21:30:00+08:00
Revised: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-12-05T21:52:00+08:00
Revised: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-12-05T22:05:00+08:00
Revised: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-12-05T22:18:00+08:00
> 最终评审修正（非设计变更）：验收测试改名以避开 conftest 的自动 `embedding` 标记（nodeid 含 `vector` / `semantic` 会被 Fast CI 的 `not embedding` 选择器排除）——`test_vector_store_get_all_ids.py` → `test_get_all_ids_strict.py`，`test_vector_read_failure` → `test_store_read_failure`，`test_dir_failure_wins_over_vector_failure` → `test_dir_failure_wins_over_store_failure`，`test_windows_semantics_via_normcase` → `test_uppercase_extension_under_windows_normcase`。

Issue: <https://github.com/zhuxixi/jfox/issues/622>
Related: #387 / PR #618（repair 本体）、#407（verify 对账口径）、#616（BM25 对账，非本次）

> 修订说明（第 2 轮）：采纳 R1-G1，补入第三条静默失败路径（文件级读失败）与其验收项 A11/A13；
> 采纳 R1-D1（A9 改 integration 接线测试）、R1-D2（A12 双失败短路顺序）、R1-D3（§8 文件计数）、
> R1-D4（fnmatch 跨平台等价）、R1-D5（A10 补 black 与生成文档门禁）、R1-D6（行号更正）。
>
> 修订说明（第 3 轮）：采纳 R2-G1，新增 A14（`_parse_frontmatter_only(strict)` 直测）并把 §8 改为
> 1 新 4 改；采纳 R2-D1（A11 patch 目标改为 `jfox.note_index._parse_frontmatter_only`，并明示
> indexer 模块顶层需 `import os`）、R2-D2（A10 生成文档门禁与 CI 逐项对齐，含 untracked 检查）、
> R2-D3（原 A13 改号 A15，A13 保留给 #387 矩阵，避免跨 spec 撞名）。
>
> 修订说明（第 4 轮）：采纳 R3-D1（新增 A3c：`monkeypatch.setattr(os.path, "normcase", str.lower)`
> 模拟 Windows 语义，断言 `NOTE.MD` 入列表，使 `fnmatch` 与 `endswith` 两种实现在任一平台可区分）、
> R3-D2（A10 的 pytest 命令补入新增文件 `test_vector_store_get_all_ids.py`）。

## 1. 结论与根因

`verify_index()` 把三类**读取失败**当成**数据为空/不存在**，`index repair` 随后按差集执行写入：
向量库读失败 → 全库重嵌；目录枚举失败或单文件读失败 → 全库（或对应条目）删向量与 BM25。
这是 `repair` 从只读 `verify` 继承来的语义缺口，不是 repair 自身的实现错误。

| 路径 | 代码 | 失败表现 | 后果 |
|---|---|---|---|
| A 向量库 id 清单 | `VectorStore.get_all_ids()` `vector_store.py:315-327`：`except Exception` → `logger.error` + `return []` | 索引被当成空 | `missing_from_index` = 全部笔记 → repair 逐条重嵌（20 分钟量级） |
| B 目录枚举 | `Indexer.verify_index()` `indexer.py:359`：`notes_dir.rglob("*.md")` | 子目录不可读时**静默部分截断**（不是空迭代），根目录不可读时静默 `[]`；`exists()` 两种场景都返回 True | 被截断子树的 id 全部判成 orphan → repair 删掉对应向量 + BM25 文档 |
| C 单文件读取 | `_parse_frontmatter_only()` `note_index.py:91-127`：`except (yaml.YAMLError, UnicodeDecodeError, OSError, AttributeError)` → `None` | 读不到的文件进 `unreadable_files`，其 id 从 `file_ids` 消失 | 该 id 若在索引里 → 落 `orphaned_in_index` → repair 删掉它的向量 + BM25。**单文件影响面为一条；但批量读失败（挂载抖动下 readdir 成功、open 全失败）等价于路径 B 的灾难形态** |

路径 B 的实测输出：

```
# 子目录 sub 变为 000，同级 ok 可读
list(Path('rgt').rglob('*.md')) == [PosixPath('rgt/ok/a.md')]   # sub/b.md 静默消失
# 根目录变为 000
list(Path('rgt2').rglob('*.md')) == []
```

路径 C 实测：`chmod 000` 一个含合法 frontmatter 的笔记后，`_parse_frontmatter_only()` 返回
`None`（`exists()` 仍 True），该文件只能进 `unreadable_files`。

两种目录场景换成 `os.walk(..., onerror=errs.append)` 都能拿到 `PermissionError`，这是本 spec
采用 fail-closed 枚举的依据。

**为什么现在修**：`verify` 只读时这三条路径只是报告不准；`repair`（PR #618，2026-12-04 合入）
把差集变成可执行写入，且它对外宣称「安全增量修复」。下游契约已足够，不需要改 CLI。

## 2. 目标

`verify_index()` 在四类不确定状态下返回 `{"error": "<message>"}`，不返回可能误判的差集：

1. `notes_dir` 不存在或不是目录（沿用既有文案）。
2. 目录枚举失败（任一子目录不可读）。
3. 任一笔记文件读取失败（`OSError`）。
4. 向量库 id 清单读取失败。

该 `error` 经既有链路自动传导：`plan_repair()` 抛 `ValueError` → CLI `repair` 输出
`{success: false, error}` + exit 1，**不执行任何写入**；`index verify` 同路径 exit 1。
不改变 `get_all_ids()` / `_parse_frontmatter_only()` 的默认调用语义，不改变任何 JSON 字段、
docs 契约、CLI 参数与退出码。

## 3. 非目标

- **repair 侧熔断（比例阈值 / `--force`）**：issue 标为「可选加固」。它覆盖的是「查得到但可信度低」
  （如文件系统成功返回空目录、索引侧被清理），与本 bug 的「读失败必须 fail-closed」不同层次。
  单独开 follow-up issue（§10.2）。
- **把 `unreadable_files` 内容失败（frontmatter 缺失 / YAML 损坏 / 非 UTF-8）也判为 error**：
  这类文件**能读、但内容不可用于对账**，其 id 无从得知，落 orphan 与 `rebuild` 的行为一致
  （`rebuild` 同样不会索引它们）。现状语义由 A15 钉住，不在此 PR 改动。
- BM25 自身 id 级对账（#616）。
- repair 报告字段补全（#620 / #623 / #624）。
- 用户实测场景自动化（#625）。
- 修改 `verify_index()` 的对账口径（frontmatter id 对账，见 #407）。

## 4. 决策表

| 编号 | 决策点 | 选择 | 理由 |
|---|---|---|---|
| D1 | 目录枚举方式 | `os.walk(notes_dir, onerror=errors.append)` 替换 `rglob` | `rglob` 在子目录不可读时静默截断且不抛错；`os.walk` 的 `onerror` 是标准库内唯一能拿到该错误的枚举 API。实测两场景均命中（R1） |
| D2 | 枚举失败的判定 | 收集到任一 `OSError` 即抛（首个错误），不返回部分列表 | 「部分结果」正是当前误判来源；部分成功不可用于对账 |
| D3 | 向量库严格读取的形态 | `get_all_ids(strict: bool = False)`；`strict=True` 时异常上抛 | 保持默认吞错语义（兼容既有测试与外部调用方），又不必让 `indexer` 直接摸 `collection`（封装边界）。全仓生产调用方只有 verify 一处（R1 核实） |
| D4 | frontmatter 严格读取的形态 | `_parse_frontmatter_only(filepath, strict: bool = False)`；`strict=True` 时 `OSError` 上抛，YAML / 编码 / 无 id 仍返回 `None` | 与 D3 同一形态；只有「读不到」不可容忍，「读到但不可用」与 `rebuild` 语义一致（§3 第 2 条）。`note_index.py:179` 与既有测试用默认值，行为不变 |
| D5 | verify 的错误文案 | `"Notes directory read failed: <e>"` / `"Note file read failed: <e>"` / `"Vector store read failed: <e>"`；`notes_dir` 非目录沿用 `"Notes directory not found"` | 与既有 `"Notes directory not found"` 同构（大写开头、英文、冒号给原因）；不新增字段 |
| D6 | 错误是否携带类型 | 只给字符串，不带 `error_kind` | 现有 `error` 契约是字符串；`plan_repair`/CLI 只透传。增加结构会变成 JSON 契约变更（范围外） |
| D7 | `notes_dir` 不是目录 | `not notes_dir.is_dir()` 时沿用 `"Notes directory not found"` | 现只判 `exists()`；文件冒充目录会得到「0 文件 → 全 orphan」。同一条消息避免新增契约 |
| D8 | 后缀匹配语义 | `fnmatch.fnmatch(name, "*.md")` | `rglob` 在 Windows 按大小写不敏感匹配（`NOTE.MD` 命中），Linux 敏感；`fnmatch` 同样走 `os.path.normcase`，与现状逐平台等价（R1-D4）。字面 `endswith(".md")` 会在 Windows 漏掉 `.MD` 并把这些 id 判 orphan |
| D9 | 文件顺序 | 枚举后 `sort()` | 让 `unreadable_files` 等输出稳定，便于断言；语义无影响 |
| D10 | 检查短路顺序 | 目录存在/类型 → 目录枚举 → 文件解析 → 向量库 | 越靠前的失败信息越根本；A12 钉住双失败时只报目录错误 |
| D11 | 熔断 | 不做（非目标） | 见 §3 / §10.2 |
| D12 | 兼容窗口 | 无 migration、无 deprecation | 纯内部实现替换；两个 `strict` 默认值保持旧语义 |

## 5. 组件契约

### 5.1 `VectorStore.get_all_ids(strict: bool = False) -> List[str]`

位置：`jfox/vector_store.py:315`。

- `strict=False`（默认）：行为与现状**逐字节等价**——异常 → `logger.error` + `return []`。
- `strict=True`：`collection.get(include=[])` 抛出的异常原样上抛（不包装、不日志重复）。
- `self.collection is None` 时仍先 `init()`；`init()` 的异常两条路径都上抛（现状即如此）。
- 返回 `result.get("ids") or []`（防 Chroma 返回 `None`，与 `strict` 无关）。

### 5.2 `jfox.indexer._list_note_files(notes_dir: Path) -> List[Path]`（新增模块级函数）

```
输入：存在的 notes 目录
输出：排序后的 *.md 路径列表
异常：任一目录枚举失败 → 抛该 OSError（首个子错误）
```

实现约束：

- 用 `os.walk(notes_dir, onerror=errors.append)`，不跟随符号链接（默认 `followlinks=False`，
  与 `rglob` 一致）。
- `jfox/indexer.py` 模块顶层新增 `import os`（现状只 import 了 `threading` / `time`）；A5 的
  monkeypatch 目标 `jfox.indexer.os.walk` 依赖这一点，实现时不得把它写成函数内 import。
- 文件名用 `fnmatch.fnmatch(name, "*.md")` 判定（D8），含隐藏目录（与现状一致）。
- `errors` 非空 → `raise errors[0]`，绝不返回已收集的部分列表。
- 排序后返回。

### 5.3 `jfox.note_index._parse_frontmatter_only(filepath, strict: bool = False)`

位置：`jfox/note_index.py:91`。

- `strict=False`（默认）：现状不变，四类异常全部 → `None`。
- `strict=True`：`OSError` 原样上抛；`yaml.YAMLError` / `UnicodeDecodeError` / `AttributeError`
  仍 → `None`（D4）。
- 调用方：`indexer.py` 的 verify 传 `strict=True`；`note_index.py:179` 的扫描与
  `tests/unit/test_note_index.py` 保持默认。

### 5.4 `Indexer.verify_index()`

改动点（`jfox/indexer.py:342-395`）：

1. 目录前置检查：`not notes_dir.exists()` → `not notes_dir.is_dir()`（D7）。
2. `note_files = list(notes_dir.rglob("*.md"))` → `note_files = _list_note_files(notes_dir)`，
   包 `try/except OSError` → `{"error": f"Notes directory read failed: {e}"}`。
3. 逐文件 `_parse_frontmatter_only(f)` → `_parse_frontmatter_only(f, strict=True)`，
   包 `try/except OSError` → `{"error": f"Note file read failed: {e}"}`（D4）。
4. `indexed_ids = set(self.vector_store.get_all_ids())` →
   `get_all_ids(strict=True)`，包 `try/except Exception` → `{"error": f"Vector store read failed: {e}"}`。
5. 其余字段与 `healthy` 计算不变；成功路径返回结构与现状完全一致。

### 5.5 传导链路（不改代码，仅确认）

```
verify_index() -> {"error": ...}
  -> plan_repair() raises ValueError(str(error))          # indexer.py:408-409
  -> cli repair 捕获 -> {success: false, error} + exit 1   # cli.py:3113-3119
  -> cli verify 捕获 -> success:false + exit 1             # cli.py:3041-3054
```

`execute_repair()` 不会被调用，`delete_notes_batch` / `add_or_update_note` 调用次数为 0。

## 6. 验收矩阵

| ID | 功能点 | 验收方式 | 具体验证 | 通过标准 |
|---|---|---|---|---|
| A1 | `get_all_ids(strict=True)` 读取失败上抛 | 自动化（unit） | `tests/unit/test_get_all_ids_strict.py`（新增文件）`::test_strict_raises_on_collection_error` | 断言抛出原异常 |
| A2 | `get_all_ids()` 默认语义不变 | 自动化（unit） | 同文件 `test_default_swallows_and_returns_empty` | 返回 `[]`，不抛 |
| A3 | `_list_note_files` 枚举嵌套 `.md` 且排序 | 自动化（unit） | `tests/unit/test_indexer_verify.py::TestNoteFileEnumeration::test_nested_sorted` | 路径集合与顺序符合预期 |
| A3b | 后缀匹配：POSIX 大小写敏感 | 自动化（unit） | 同文件 `test_uppercase_extension_posix_only`（`skipif os.name == "nt"`） | POSIX：`NOTE.MD` 不入列表 |
| A3c | 后缀匹配：Windows 大小写不敏感语义（D8 的可区分断言） | 自动化（unit） | 同文件 `test_uppercase_extension_under_windows_normcase`：`monkeypatch.setattr(os.path, "normcase", str.lower)` 包住 `_list_note_files(tmp_path)` | 模拟语义下 `NOTE.MD` **入**列表；`fnmatch` 实现两分支全绿，字面 `endswith(".md")` 实现必然在 A3b/A3c 中至少一红 |
| A4 | 任一子目录枚举失败 → 抛错 | 自动化（unit） | 同文件 `test_walk_error_raises`（monkeypatch `os.walk` 触发 `onerror`） | 抛 `PermissionError`，不返回部分列表 |
| A5 | 目录读失败 → verify 返回 error | 自动化（unit） | `test_verify_returns_error_on_dir_read_failure`（monkeypatch `jfox.indexer.os.walk`） | `error` 前缀 `Notes directory read failed:` |
| A6 | 向量库读失败 → verify 返回 error | 自动化（unit） | `TestReadFailureFailsClosed::test_vector_read_failure`，fake `get_all_ids(strict=True)` 抛 `RuntimeError` | `error` 前缀 `Vector store read failed:`，且无 `missing_from_index` 键 |
| A7 | `notes_dir` 非目录 → 既有错误不变 | 自动化（unit） | `test_notes_dir_is_file` | `{"error": "Notes directory not found"}` |
| A11 | 单文件读失败 → verify 返回 error | 自动化（unit） | `test_verify_returns_error_on_file_read_failure`：monkeypatch **`jfox.note_index._parse_frontmatter_only`** 抛 `PermissionError`（`indexer.py:351` 是函数级 import，patch 源模块属性才生效） | `error` 前缀 `Note file read failed:`，且无 `orphaned_in_index` 键 |
| A12 | 双失败短路顺序（D10） | 自动化（unit） | `test_dir_failure_wins_over_vector_failure`（同时让 `os.walk` 报错与 `get_all_ids(strict=True)` 抛错） | `error` 前缀为 `Notes directory read failed:` |
| A14 | `_parse_frontmatter_only(strict=True)` 语义直测 | 自动化（unit） | `tests/unit/test_note_index.py` 追加 `test_strict_raises_on_oserror` / `test_default_swallows_oserror` | strict：`OSError` 上抛；默认：`OSError` → `None` 不抛；`YAMLError` / `UnicodeDecodeError` 两分支两种模式都 → `None` |
| A15 | 内容不可用（无 id）仍按 orphan 参与差集（§3 第 2 条，钉住现状） | 自动化（unit） | `tests/unit/test_indexer_verify.py::test_parse_failure_orphans_indexed_id`：已索引 id 对应文件改写为无 `id` frontmatter → verify | 该 id 出现在 `orphaned_in_index`，文件在 `unreadable_files`；注释说明与 `rebuild` 一致 |
| A8 | 错误传导到 `plan_repair` | 自动化（unit） | `tests/unit/test_index_repair_plan.py` 追加参数化用例（三条新文案） | 抛 `ValueError`，消息等于 error 原文 |
| A9 | `repair` 在 verify error 下零写入 | 自动化（integration） | `tests/integration/test_index_repair_cli.py` 追加 `test_verify_error_never_calls_execute_repair`：patch `Indexer.verify_index` 返回 error + patch `jfox.indexer.execute_repair`（模块属性），`CliRunner` 跑 `index repair --json` | exit 1；`{success:false,error}`；`execute_repair` mock `call_count == 0` |
| A10 | 既有行为无回归 | 自动化（unit + static） | `uv run pytest tests/unit/test_indexer_verify.py tests/unit/test_get_all_ids_strict.py tests/unit/test_note_index.py tests/unit/test_index_repair_plan.py tests/unit/test_index_repair_execute.py tests/integration/test_index_repair_cli.py -q`；`uv run ruff check jfox/ tests/`；`uv run black --check jfox/ tests/`；`npx --yes markdownlint-cli2@0.23.2 "**/*.md" "#node_modules" "#.venv"`；`uv run python scripts/generate_docs.py && git diff --exit-code && test -z "$(git ls-files --others --exclude-standard -- docs/cli-reference.md docs/plugin-inventory.md)"` | 全部通过（与 CI lint job 逐项一致：ruff / black / markdownlint / **全仓** diff + 两文件 untracked 检查） |

编号说明：**A13 保留给 #387 / #618 既有矩阵**（`tests/integration/test_index_repair_cli.py:123` 等 docstring 已用「A13：」指代另一条验收），本 spec 不复用该编号，避免跨 spec 同 ID 指两条测试。

无「用户实测」项：两个失败场景都能用 monkeypatch 在 unit 层稳定复现（chmod 方案在 Windows CI
与 root 环境下不成立，故不采用）。

## 7. 可测性拆分设计（实现硬约束）

| 单元 | 形态 | 依赖 | 测试方式 |
|---|---|---|---|
| `_list_note_files(notes_dir)` | 模块级函数，唯一副作用是读目录 | `os.walk` + `fnmatch` | 真实 `tmp_path` 树 + monkeypatch `os.walk` 触发 `onerror` |
| `VectorStore.get_all_ids(strict)` | 既有方法加关键字参数 | `collection` | 伪造 `collection.get` 抛 `RuntimeError`；断言两分支 |
| `_parse_frontmatter_only(path, strict)` | 既有私有函数加关键字参数 | 文件系统 + yaml | `tests/unit/test_note_index.py` 直测（A14）：真实 `tmp_path` 文件 + monkeypatch `open` 抛 `OSError`；断言 strict 上抛、默认 `None` |
| `Indexer.verify_index()` | 对账编排 | 上述三者 | 既有 `FakeVectorStore` 扩展 `strict` 支持；目录/文件失败用 monkeypatch |
| `plan_repair()` | 纯函数（现状） | 无 | 直接调用，参数化 error 文案 |
| `execute_repair()` | 编排（现状） | 注入 fake | 计数断言 |

测试边界：纯逻辑与对账全部落在 `tests/unit/`（parser 直测 A14 落在 `tests/unit/test_note_index.py`）；**唯一例外**是 A9——「verify error 时 repair 零写入」
的判定住在 `cli.py:3110-3123` 的接线里，`execute_repair` 单测内写这条断言是恒真空转，故放
`tests/integration/test_index_repair_cli.py`（与该文件既有 verify-error 用例同模式，Fast CI 的
`not embedding and not slow` 选择器会收它）。不允许把 `_list_note_files` 的内联逻辑写回
`verify_index`；不允许让 `verify_index` 直接调用 `collection.get` 或直接 `open()` 文件。

## 8. 执行路径与部署

- 无新增依赖、无配置项、无数据迁移。
- 影响面：`jfox/indexer.py`（模块级 `import os` + 枚举函数 + verify 的三处 try/except）、
  `jfox/vector_store.py`（一个关键字参数）、`jfox/note_index.py`（一个关键字参数）、
  **五个测试文件（1 新 4 改）**：`tests/unit/test_get_all_ids_strict.py`（新增）、
  `tests/unit/test_indexer_verify.py`、`tests/unit/test_note_index.py`、
  `tests/unit/test_index_repair_plan.py`、`tests/integration/test_index_repair_cli.py`。
- `docs/json-schemas.md` 无需改动：`verify` / `repair` 的 `error` 字段与退出码契约已存在
  （`json-schemas.md:57`、`:161`），本次只是让 `error` 在更多输入下出现。
- `docs/troubleshooting.md` 不新增条目：用户看到的仍是「repair 报 error，先修目录/文件/向量库状态」。

## 9. 风险与已知限制

1. **单文件不可读会让 `verify` / `repair` 整体失败**：这是有意的 fail-closed 取舍——替代方案是
   静默删掉该笔记的索引条目。错误文案带路径（`OSError.filename`），用户可直接修权限或移除文件。
   批注：`rebuild` 也会跳过不可读文件，但那是显式的全量重建，不是增量删除。
2. **文件系统「成功返回空目录」仍不在保护范围**：若挂载抖动时 readdir 成功但内容为空，
   `os.walk` 不报错，仍可能全量判 orphan。这是 §10.2 熔断要覆盖的场景。
3. **内容不可用（YAML 损坏 / 非 UTF-8 / 无 id）仍按 orphan 处理**：与 `rebuild` 语义一致，
   A15 钉住；若将来要改为 fail-closed，需单独评估（会把一个损坏文件变成全库 repair 阻塞）。
4. **枚举顺序变化**：`rglob` 的顺序未定义，改为排序后 `unreadable_files` 顺序可能变化；
   对账集合本就 `sorted()`，无语义影响。
5. **符号链接**：`os.walk` 默认不跟随目录符号链接，与 `rglob` 一致。
6. **Windows**：`os.walk(onerror=...)` 同样报告访问被拒；后缀匹配走 `fnmatch` 保持与
   `rglob` 同平台等价（D8）；测试用 monkeypatch，不依赖真实权限语义。
7. **`strict` 参数对第三方调用方的可见性**：`get_all_ids` / `_parse_frontmatter_only` 是公开/半公开
   API，新增默认参数属向后兼容；不写 deprecation。

## 10. 后续（不在本 PR）

1. **repair 侧熔断**：`to_remove` 超过已索引 id 的阈值比例（如 >50%）时拒绝或要求 `--force`。
   单独 issue，理由是涉及新 CLI 参数与新 JSON 契约。
2. **#625（nightly 静默缺口）**：需要方案选择与调度编排，独立处理。
3. **#620 / #623 / #624（repair 报告口径）**：可合成一个 PR；与本改动在 `indexer.py` 的
   `execute_repair` 区域不重叠（本改动只碰 verify 与枚举），但建议本改动先合以避免冲突。

## 11. 与 plan 的对应关系

| 验收 ID | plan task |
|---|---|
| A1, A2 | T1 `get_all_ids(strict)` + 新增测试文件 |
| A3, A3b, A3c, A4 | T2 `_list_note_files` + 测试 |
| A14 | T3a `_parse_frontmatter_only(strict)` 直测（`test_note_index.py`） |
| A11, A15 | T3b `verify_index` 接入 strict 解析 + 两条断言 |
| A5, A6, A7, A12 | T4 `verify_index` 接线 + 测试 |
| A8 | T5 `plan_repair` 参数化用例 |
| A9 | T6 CLI 接线 integration 用例 |
| A10 | T7 全量相关测试 + ruff + black + markdownlint + 生成文档门禁 |
