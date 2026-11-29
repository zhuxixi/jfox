# Spec · jfox 检索引擎常驻化（issue #609）

Drafted: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-11-24T08:40:00+08:00
Revised: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-11-24T08:52:00+08:00 — 处置第 1 轮复核（2 真缺口 + 8 细化，全部接受）
Revised: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-11-24T09:05:00+08:00 — 处置第 2 轮复核（2 真缺口 + 6 细化，全部接受；含一处 spec 事实错误修正）
Revised: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-11-24T09:18:00+08:00 — 处置第 3 轮复核（1 真缺口 + 3 细化，全部接受；含「现有 daemon fixture 不存在」事实纠正与测试台架设计）
Revised: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-11-24T09:32:00+08:00 — 处置第 4 轮复核（1 真缺口 + 2 细化，全部接受；台架隔离机制修正为 monkeypatch 常量替换 + KB 指向二选一）
Revised: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-11-26T08:35:00+08:00 — 处置第 5 轮定向复核（2 真缺口 + 2 细化，全部接受；客户端进程内化 + 双远端空转防护 + 注册表回退路径措辞）
Revised: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-11-26T08:50:00+08:00 — 处置第 6 轮定向复核（1 真缺口 + 4 细化；修正第 5 轮自己引入的失效前置校验）
Revised: deepseek/deepseek-flash (selected) · deepseek/deepseek-flash (physical) @ 2026-11-27T08:30:00+08:00 — 处置第 7 轮定向复核（1 真缺口 + 2 细化；钉死 fixture 作用域与 A8/A9 构造，纠正第 6 轮照抄的错误论据）

## 1. 摘要

把 `HybridSearchEngine`（Chroma 向量库 + BM25 索引 + 过滤/融合逻辑）搬进已有的 FastAPI daemon 常驻，CLI 通过 `POST /search` 消费。目标是消除单次检索中约 94% 的进程级重复初始化开销（实测 2.7 s / 4.22 s），而不改变任何检索算法、过滤语义或输出结构。

设计上采用**多态替换**：`get_search_engine()` 在 daemon 可用时返回远端代理对象，不可用时返回本地实现。业务侧（`note.search_notes()` 与全部调用方）零改动。

## 2. 目标 / 非目标

**目标**

- daemon 常驻持有检索引擎，暴露 `POST /search`
- `jfox search` / `jfox query` / `jfox suggest-links` 三条路径的语义部分走 daemon
- 单次检索本机 CPU 从 4.22 s 降到约 0.6 s
- 结果与本地路径**逐条一致**（id 序列相同、score 差 < 1e-6）
- daemon 不可用、库不匹配、协议异常时**静默回退本地**，功能不降级

**非目标（明确排除，防止范围蔓延）**

- 不做远程 daemon（不改 `DEFAULT_HOST`，不加 `daemon.url` 配置，不加认证）
- 不做 `use_kb` 多库并发缓存（多库请求返回 409 回退本地，留给 #534）
- 不改笔记存储位置，不涉及 git 同步
- 不动 `jfox backup`、`jfox similarity`、MOC 路径的 `_get_existing_collection()`
- 不改检索算法、RRF 权重、阈值、排序
- 不改 `add` 等写路径的索引更新逻辑

## 3. 硬约束（来自调研，实现必须满足）

| # | 约束 | 依据 | 要求 |
|---|------|------|------|
| C1 | daemon 内已有 `use_kb()` 调用 | `auto_summary/runner.py:647` 在 daemon 进程内切库，触发 `_reset_singletons()` 销毁 5 个全局单例 | 常驻检索引擎**不得**依赖 `get_search_engine()` 全局单例；必须由 daemon 模块级变量独立持有 |
| C2 | 引擎的路径必须构造时快照 | `BM25Index.__init__` 与 `VectorStore.__init__` 都在构造时把 `index_dir` / `persist_directory` 存成成员变量 | 引擎一旦构造完成即与全局 `config` 解耦，后续 `use_kb` 不影响它。**这是常驻可行的前提，实现不得改成每次读全局 config** |
| C3 | BM25 新鲜度机制已就位 | `check_stale_and_reload()` docstring 明确写着「用于长驻进程（daemon）的查询路径」 | 直接复用，不新建同步协议 |
| C4 | ChromaDB 句柄跨进程失效是未立项的已知缺陷 | KB 台账：「daemon 持旧句柄，CLI rebuild 删 collection 后写向量报 `Collection does not exist`」 | 读路径必须捕获该异常并**返回错误让客户端回退**，不得返回空结果冒充「无匹配」 |
| C5 | `last_embed_warning` 在检索路径有 **6 个消费点（8 次读取）** | `cli.py` 检索命令读 `engine.last_embed_warning`：`1103`（1 次）、`1132-1133`（1 个站点 2 次）、`1183-1186`（1 个站点 2 次）、`2417`、`2431`、`2746`（各 1 次）＝6 个站点 / 8 次读取；另有 `217` 是 `_embed_warning_payload()` 里的 payload 构造函数（不是消费点）。**`add`/`edit` 的 4 处（`889`/`938`/`2271`/`2306`）读的是 `get_vector_store()` 实例属性，属写路径、不经过检索引擎** | daemon 响应必须携带 warning，客户端回填到引擎实例，6 个检索消费点读法不变；写路径 4 处行为天然不变 |
| C7 | **BM25 新鲜度不会自动生效** | `check_stale_and_reload()` 全仓**只有一个调用点**：`search_engine.py:57`，在 `__init__` 里且仅当 `bm25_index is None`（自取单例）时执行。`search()` 方法体内**没有任何调用** | 常驻引擎构造一次后永不 reload → daemon 存活期间 CLI 写入的新笔记在 BM25 侧永久搜不到。**`/search` handler 必须显式调用** `engine.bm25_index.check_stale_and_reload()`（待新增调用点），并由 A14 验收 |
| C6 | `is_embedding_service_available()` 在 daemon 内自短路 | `embedding_backend.py:44-49` 用 `JFOX_DAEMON_PROCESS` 判断 | 保留；否则 daemon 会调自己的 `/encode` 形成自环 |

## 4. 设计

### 4.1 切点选择（三方案对比）

| 方案 | 做法 | 覆盖 | 评价 |
|---|---|---|---|
| A · 在 `note.search_notes()` 内分流 | 该函数是最上层汇聚点 | 3 条 CLI 路径，但 `grounding.py:53` 绕过 | 分流逻辑与检索语义耦合在同一函数 |
| **B · `get_search_engine()` 多态返回（选定）** | daemon 可用 → `RemoteSearchEngine`；否则 `HybridSearchEngine` | 全部调用方（含 `cli.py:1082` `engine = get_search_engine()`），业务侧零改动 | 接口一致，调用方无感知；需保证两个类接口对齐 |
| C · CLI 层分流 | 每个命令各写一份 | 需改 3 处，易漏 | 重复逻辑，否决 |

**选定 B。** 同时把 `prompts/grounding.py:53` 的 `HybridSearchEngine()` 直接构造改为 `get_search_engine()`，消除唯一的绕过点（否则它是第二个不一致来源）。

### 4.2 组件与职责

**新增 `jfox/search_remote.py`**

- `should_use_daemon_search(*, in_daemon: bool, forced_local: bool, daemon_alive: bool) -> bool` —— 纯函数，无 IO
- `RemoteSearchEngine` —— 与 `HybridSearchEngine` 接口对齐的代理：
  - `search(query, top_k, mode, note_type, tags, include_archived) -> List[Dict]`
  - `last_embed_warning: Optional[str]`
  - `last_dimension_warning: Optional[str]`
  - 不做任何索引初始化（这是全部收益来源）
- `_post_search(payload, timeout: float = 10.0) -> dict` —— 单次 HTTP 调用。**超时值由 `RemoteSearchEngine` 从 `JFOX_SEARCH_TIMEOUT` 读取后作为实参传入**，`_post_search` 自身不读环境变量（与 S1「env 读取留在调用方」一致）。**传输层独立实现在本模块**，原因不是「方向不同」而是**用途与超时语义不同**：`daemon/client.py` 是 embedding 专用客户端（自带 30 s TTL 健康缓存、120 s 超时，`client.py:14/34-53`），检索需要短超时与不同的失败语义。URL 解析**必须复用** `daemon/process.py:_get_daemon_url()`，不得重造第二条地址解析路径（避免复现 #600 的地址探测语义分叉）

**`jfox/daemon/search_holder.py`（独立文件，不并入 server.py）**

- `init_daemon_search(cfg) -> None` —— lifespan 注入；失败时置 `None` + 记 error，不抛
- `get_daemon_search() -> Optional[HybridSearchEngine]`
- `clear_daemon_search() -> None` —— shutdown 对称清理

**`jfox/daemon/server.py`**

- lifespan 增加 `_maybe_init_search()` / 关闭时 `clear_daemon_search()`
- 新增 `POST /search`、`GET /search/status`

**`jfox/search_engine.py`**

- `get_search_engine()` 改为按 `should_use_daemon_search()` 返回远端或本地。**远端代理复用现有 `_search_engine` 槽位**（`reset_search_engine()` 的 `use_kb` 语义不变，重取时重新评估 `daemon_alive`）——保证 CLI 侧 `engine = get_search_engine()` 与 `search_notes()` 内部取到的是同一对象，否则 `cli.py:2417` / `2746` 读到的 `last_embed_warning` 会与实际执行检索的实例脱钩
- `RemoteSearchEngine` 内部回退用的本地引擎**惰性构造一次并缓存在代理实例上**，不随每次 `search()` 重建（否则 daemon 掉线后同进程每次查询都要重付 2.7 s 初始化，常驻收益归零）
- `HybridSearchEngine` 增加 `last_dimension_warning` property（代理 `self.vector_store.last_dimension_warning`），使两实现接口对齐
- `should_use_daemon_search()` 的参数由调用方从环境变量与探测结果提取；纯函数本身不读 env

**`jfox/cli.py`**

- `cli.py:1172` `get_vector_store().last_dimension_warning` → `engine.last_dimension_warning`（1 行，使远端路径也能展示维度告警）
- **`jfox daemon` 新增 `--format {table,json}` 选项（待新增）** —— 现状该命令只有 `action` / `--port` / `--enable-auto-summary` / `--no-auto-summary`（`cli.py:3802-3809`），`status` 分支只打印 Rich 表（`cli.py:3954-3968`），没有任何结构化输出。加 `--format` 后 `status` 分支按格式输出，`get_daemon_status()` 扩展 `search_engine` 子字段（数据来源 `/search/status`）。**这是 A11 的前置，不是可选项**

### 4.3 daemon 侧引擎生命周期

```
lifespan 启动
  ├─ 记录 daemon_kb = config.base_dir.name        # 启动时 pin
  └─ _maybe_init_search()
       ├─ 成功 → 持有引擎；log 检索栈就绪（含库名、BM25 文档数、Chroma 集合数）
       └─ 失败 → 持有 None；log error；/search 返回 503

请求 POST /search
  ├─ 引擎为 None                → 503 {"detail": "search_unavailable"}
  ├─ body.kb != daemon_kb       → 409 {"detail": "kb_mismatch", "daemon_kb": ..., "requested_kb": ...}
  └─ 正常 → 先调 engine.bm25_index.check_stale_and_reload()（待新增调用点，C7）
       再调 engine.search(...)
       ├─ 成功 → 200 {results, embed_warning, dimension_warning}
       └─ Chroma 句柄失效（C4）→ 500 {"detail": "chroma_handle_stale"} → 客户端回退本地
lifespan 关闭 → clear_daemon_search()
```

**为什么 pin kb 而不是支持多库**：`use_kb()` 是原地改写全局 config + 销毁全部单例，在 daemon 内为每个库维持独立引擎需要绕过这套机制、直接构造带显式路径的引擎。这是 #534 的完整课题。本期只服务 daemon 启动时的那个库；其他库的请求优雅回退到本地（本地路径不受影响）。协议里保留 `kb` 字段，使 #534 将来改成按库字典缓存时**协议不变**。

### 4.4 协议契约

```jsonc
// POST /search
{
  "query": "字符串",
  "top_k": 5,
  "mode": "hybrid",              // hybrid | semantic | keyword
  "note_type": null,             // 可选
  "tags": null,                  // 可选，AND 语义
  "include_archived": false,
  "kb": "default"                // 取值必须是 config.base_dir.name（调用时刻）
                                // 与 §4.3 的 daemon_kb 同一表达式，禁用 --kb 原文或自行拼名
}

// 200
{
  "results": [ /* 与 HybridSearchEngine.search() 返回逐字段一致 */ ],
  "embed_warning": null,         // #519 语义组件缺失提示
  "dimension_warning": null,     // #442 维度不匹配提示
  "kb": "default",
  "engine": "daemon"
}

// 409 kb_mismatch / 503 search_unavailable / 500 chroma_handle_stale
```

**`results` 必须是 `HybridSearchEngine.search()` 的原样序列化结果**，不得重新组装字段、不得改 key 名。`search_mode` 字段（`semantic`/`keyword`）保持原值。

### 4.5 客户端分流与降级

`should_use_daemon_search()` 判定顺序（任一命中即走本地）：

1. `in_daemon`（`JFOX_DAEMON_PROCESS` 存在）→ 本地。防止自环（C6）
2. `forced_local`（`JFOX_SEARCH_LOCAL=1`）→ 本地。**逃生舱**，出问题时用户可立刻绕过
3. daemon 健康检查失败（**200 ms 超时**）→ 本地

**`daemon_alive` 的探测来源已钉死，不新增第三条路径**：复用 `daemon/process.py` 的 `_get_daemon_url()`（读 PID 文件，感知 `--port`）+ `_http_health_check(host, port, timeout=0.2)`。**注意 `_http_health_check` 当前签名是 `(host=DEFAULT_HOST, port=DEFAULT_PORT)`，没有 `timeout` 形参、内部硬编码 `urlopen(..., timeout=2)`（`process.py:80-87`）——本设计需为它增加 `timeout` 形参（待新增），默认值 2.0 保持 `is_daemon_running()` 等既有调用方行为不变，检索路径传 0.2**。仓里已有的另外两条探测（`_http_health_check` 默认 2 s、`DaemonClient.available` 的 30 s TTL 缓存）都不适合检索热路径：前者拖慢 CLI，后者会缓存掉 daemon 刚启动的状态。检索路径用 200 ms 是因为健康检查本身是纯本地网络往返，超过 200 ms 说明 daemon 已在异常状态，不如直接回退。非目标里「不改 `DEFAULT_HOST`」指的是不改常量值，**不是**要求客户端硬编码 `127.0.0.1:18700`——必须走 `_get_daemon_url()`。
4. 其余 → 远端

**回退触发条件（全部静默转本地，不抛错、不阻塞命令）**

| 触发 | 客户端行为 |
|---|---|
| 连接失败 / 超时（默认 10 s，`JFOX_SEARCH_TIMEOUT` 可调） | 回退本地 |
| 409 kb_mismatch | 回退本地 |
| 503 search_unavailable | 回退本地 |
| 500 chroma_handle_stale | 回退本地 |
| 响应 JSON 结构不符（缺 `results`） | 回退本地 |
| `results` 中任一元素缺 `id` | 回退本地 |

回退时 `logger.debug` 记一次原因（不 warn，避免刷屏）；`JFOX_SEARCH_DEBUG=1` 时提到 `logger.warning` 便于排查。

### 4.6 warning 保真（C5）

`RemoteSearchEngine.search()` 收到 200 后：

```python
self.last_embed_warning = resp.get("embed_warning")
self.last_dimension_warning = resp.get("dimension_warning")
```

失败回退本地时，把两个字段置 `None`（本地引擎会自己重算）。

`HybridSearchEngine` 增加 `last_dimension_warning` property。`cli.py:1172` 改读 `engine.last_dimension_warning`。

**验收要求**：检索路径的 6 个 `engine.last_embed_warning` 消费点（`cli.py:1103` `1132-1133` `1183-1186` `2417` `2431` `2746`）在远端路径下的行为与本地路径一致，尤其包括 **`query` 的 `effective_mode`**（`cli.py:2421` 随 `degraded` 从 `hybrid` 变 `keyword`）。该要求由矩阵 **A13** 覆盖，采用三条命令的 parity 断言而非单一命令。

### 4.7 并发与锁

- FastAPI 的同步 `def` endpoint 跑在线程池，多个 CLI 并发请求会真并发进入 `engine.search()`。
- BM25 读路径已由 `BM25Index._mem_lock`（RLock）保护。
- `check_stale_and_reload()` 由 **`/search` handler 在每次请求前显式调用**（C7：`HybridSearchEngine.search()` 内部没有该调用，只有 `__init__` 构造时一次）。最坏情况它持锁做一次全量 reload，会短暂阻塞并发查询 —— 这是既有已知取舍（#396 遗留 issue-6），本期不改。
- Chroma 查询并发不额外加锁（只读路径）。

### 4.8 `/search/status`

```jsonc
{ "ready": true, "kb": "default", "bm25_docs": 3932, "chroma_count": 3932, "model": "BAAI/bge-m3", "dimension": 1024, "requests_served": 12 }
```

**字段来源钉死**：`bm25_docs` = `len(engine.bm25_index.doc_ids)`（`bm25_index.py:52` 属性真实存在）；`chroma_count` = `engine.vector_store.collection.count()`（`vector_store.py:39`）；`model` / `dimension` = daemon 侧 `_backend.model_name` / `_backend.dimension`——**`_backend is None`（degraded）时这两个字段置 `null`，不得抛错**（排障入口在模型不可用时恰恰最需要可用）。`HybridSearchEngine` 本身不持有模型名，不得从引擎推导。

**`requests_served`**：`/search` handler 每成功处理一次请求自增 1（进程内计数器，不落盘）。**这个字段不是排障用的，是测试台架判断「本次查询确实走了远端」的唯一可靠依据**（见 §5 台架小节）。

**`jfox daemon status` 本期必须接入该 endpoint**（不是可选项）——常驻检索引擎出问题时的第一诊断入口，缺失会让排障退回读日志。**字段必须有真实数据来源**（吸取 [[jfox index status 的 Total Indexed / Last Indexed 是死字段]] 的教训：`bm25_docs` 取自 `len(engine.bm25_index.doc_ids)`，`chroma_count` 取自 `engine.vector_store.collection.count()`，都不得是常量或推算值）。

### 4.9 #519 语义拒绝门的交互（必须保持原位）

`_search_impl` 在 `mode == "semantic"` 时先调 `is_embedding_service_available()`，不可用则**拒绝执行并退出**，不静默降级为 BM25（`cli.py:1070-1076`）。本设计下：

- 该门**保持在原位且先于引擎获取**（`get_search_engine()` 在它之后），远端路径同样先过此门。
- daemon 处于 degraded（`/health` 返回 `status=degraded`、`_backend is None`）时，`is_embedding_service_available()` 的判定**与现状一致**：它探测的是 daemon HTTP 可用性（200 即算可用，`client.py:34-53` + `server.py:253-266`），不解析 `status` 字段。因此 degraded daemon 下 `--mode semantic` 仍会放行，随后远端 `/encode` 返回 503 → 检索回退本地 → 本地 encode 同样失败 → 返回空结果 + `last_embed_warning`。**这与今天本地路径的行为完全相同**，不构成退化。
- **禁止**在本次改动中给该门增加「解析 daemon status 字段」的新逻辑——那会改变 #519 已定的语义，属于另一次决策。

## 5. 可测性拆分设计（自动化验证类功能点）

**S1 · 回退判定拆为纯函数**

`should_use_daemon_search(in_daemon, forced_local, daemon_alive) -> bool` 不读环境、不做 IO，四个输入组合逐一断言。环境变量读取留在调用方（`get_search_engine()`），便于测试注入。

**S2 · 协议编解码拆为纯函数**

- `build_search_payload(query, top_k, mode, note_type, tags, include_archived, kb) -> dict`
- `parse_search_response(body: dict) -> (results, embed_warning, dimension_warning)`，结构不合法时抛 `SearchProtocolError`
- 两者都不碰网络，直测边界（缺字段、`results` 非 list、元素缺 `id`、`results` 为 null）

**S3 · HTTP 调用与解析分离**

`_post_search(payload, timeout: float = 10.0) -> dict` 只负责运输（签名与 §4.2 一致），抛 `SearchTransportError`（超时/连接失败/非 2xx）。`RemoteSearchEngine.search()` 组合 S2 + S3，测试时替换 `_post_search` 即可覆盖全部分支，无需起真 daemon。**注**：A12 的超时值断言需 patch **传输层**（`urlopen` 等）而非 `_post_search` 本身，两者测试目的不同。

**S4 · daemon 侧引擎持有者副作用隔离**

`init_daemon_search()` / `get_daemon_search()` / `clear_daemon_search()` 只操作模块级变量，不做构造决策。引擎构造通过可注入的工厂参数 `engine_factory`，测试可传假引擎验证「注入→可读→清理」的生命周期，不需要加载真模型。

### 5.1 daemon 集成测试台架（**仓内没有现成的 daemon fixture，必须新建**）

先纠正一个前提：**全 `tests/` 目录没有任何测试真正拉起 daemon**。唯一依赖真 daemon 的集成测试是 skip 制（`tests/integration/test_fragment_capture_flow.py:3` 注释「依赖真实运行的 daemon」、`:78` `pytest.skip`），daemon CLI 测试全部 mock（`tests/unit/test_daemon_cli.py:43-47`），全仓无 `uvicorn` / `TestClient` 用法。所以 A7–A9、A11、A13、A14 需要一个**新建的台架**，不能写「复用现有 fixture」。

台架设计（三道障碍必须绕过）：

1. **绕开 CLI 守卫**：`jfox daemon start` 在无本地 embed 组件时直接拒绝（`cli.py:3864-3867` 调 `is_local_embed_available()`），而 Fast CI 装的是 `uv sync --extra dev`（无 `[embed]`）。台架**直接起 `python -m jfox.daemon.server --port <空闲端口>`**，不经 CLI 入口。
2. **隔离 PID 与寻址（**不能靠 `setenv("HOME")`**）**：`PID_FILE`（`process.py:41` `PID_FILE = Path.home() / ".jfox_daemon.pid"`）和 `config` 单例（`config.py:128` `config = get_config()`）都是 **import 时绑定**的，测试进程内 `setenv("HOME")` 对它们**无效**。仓内测试的真实隔离机制是专用环境变量（`tests/conftest.py:22-26` 设 `ZK_KB_ROOT` / `ZK_CONFIG_PATH`），不是 HOME。台架改为用 **`monkeypatch.setattr(jfox.daemon.process, "PID_FILE", tmp_path / ".jfox_daemon.pid")`** 直接替换常量，并写入含实际端口的 PID 内容使 `_get_daemon_url()` 能发现它。
3. **就绪探针**：轮询 `GET /search/status` 直到 `ready` 字段为真（不是 `/health`——后者在 embedding degraded 时仍返回 200，会过早放行）。
4. **daemon 的 KB 指向必须与客户端一致**（**漏了这道障碍，整个台架必红**）：daemon 启动时 `config.base_dir` 来自 `get_default_kb_path()`（`config.py:17`），其内部先查全局注册表（`global_config.py:792-801`）。**实际行为比「悬空回退」更简单**：`ZK_CONFIG_PATH` 是全新 mkdtemp，session 首次 `_load()` 时 `_create_default_config()`（`global_config.py:765-781`）就会**自动注册 canonical `default` 条目指向 `<ZK_KB_ROOT>/default` 并落盘**——它恰好与回退路径重合，两种解析殊途同归。台架只需把 KB 建在该路径。二选一写死：

   - **(a) 同库路线（选定，改动最小）**：把测试 KB 直接建在 **`<ZK_KB_ROOT>/default`**，daemon 与 CLI 都解析到它，`kb` 字段两侧同为 `"default"`。
   - (b) 注入路线（不选）：让 `init_daemon_search()` 的 `engine_factory` 显式接收 `base_dir`，但 `§4.4` 的 `kb` 比较发生在 handler 层、拿的是 `config.base_dir.name`，走这条线要额外改协议比较语义，增加设计面。

   **前置校验必须读磁盘态，否则恒真形同虚设**：直接调 `get_default_kb_path()` 读到的是 `GlobalConfigManager` 单例的进程内缓存（`global_config.py:1008-1015` 模块级单例 → `:630-631` 命中缓存直接 return），而它要防的场景恰恰是**子进程改盘**（`jfox_cli.py:157-163` 的 `init --default`、`tests/unit/test_init_default_switch.py:34`——子进程只写磁盘、不更新测试进程缓存）。所以 setup 必须 **先调 `get_global_config_manager().reload()`（`global_config.py:620-625`，docstring 明写用于「daemon 后台循环或跨进程协作中，CLI 可能已修改磁盘上的配置」）再断言解析结果等于 `<ZK_KB_ROOT>/default`**；不满足时修正动作为 `set_default("default")`。

5. **客户端必须进程内调用，禁用 `cli` / `cli_fast` fixture（子进程）**：`monkeypatch` 只在测试进程内生效，而仓内 `cli` fixture 是 ZKCLI 子进程（`tests/utils/jfox_cli.py`），走子进程会双重死：
   - **自动加 `--kb`**：`_run` 对非 `init`/`kb` 命令自动追加 `--kb <name>`（`jfox_cli.py:93-97`），其注册路径形态是 `zk_test_xxx/kb` → 客户端发 `kb="kb"`，daemon_kb=`"default"` → **必 409**
   - **寻址跨进程失效**：子进程内 `PID_FILE` 是它自己 import 时绑定的真实 `Path.home()/.jfox_daemon.pid`，monkeypatch 不跨进程 → `_get_daemon_url()` 读不到测试 daemon 的随机端口 → 回退 `127.0.0.1:18700` → 找不到 → 全部静默回退本地

   因此 A7–A9 / A11 / A13 / A14 的客户端一律**进程内调用**：`typer.testing.CliRunner`（仓内广泛先例，如 `tests/integration/test_similarity_cli.py:8`、`tests/integration/test_candidate_promote_flow.py:15`）或直调 `jfox.cli._search_impl`。**不要用 `cli` / `cli_fast` fixture。**

**Windows 注记**：Fast CI matrix 含 `windows-latest`（`integration-test.yml:110`），但台架用 `monkeypatch.setattr` 替换 `PID_FILE` 常量、KB 走 `ZK_KB_ROOT`（`conftest.py` 已无条件设置），**不依赖 `Path.home()`，Windows 无需额外处理**。反过来说，这正是不能用 `setenv("HOME")` 的第二个理由——Windows 上 `Path.home()` 走 `USERPROFILE`，HOME 根本不生效。

**无 embed 组件下 daemon 会降级运行**（`_backend = None`），但 `keyword` 模式的 `/search` 不依赖 embedding，因此**集成测试用 `mode=keyword` 即可完全不加载模型**，Fast CI 也能跑。

**fixture 作用域与 teardown（必须写，不是可选）**：

- **台架 fixture 一律 function 级**（每个测试独立起停）。若是 module 级，A8 里显式停掉 daemon 之后，同文件后续的 A9 / A11 / A13 / A14 会全部因为「daemon 已停」而必红。
- **teardown**：向测试 daemon `POST /shutdown`（`process.py:91-101` 的 `_http_shutdown` 已有现成实现），或 `subprocess.terminate()` + `wait()`；同时清理台架写到 **monkeypatch 路径**下的 PID 内容（不是真实 home）。
- **不 teardown 的两重后患**（原第三重「daemon 子进程会写真实 `~/.jfox_daemon.pid`」经核实**不成立并已删除**：`server.py:393-419` 的 `main()` 只有 logging / argparse / uvicorn.run，不写任何 PID；`_write_pid_file` 的唯一调用方是 `start_daemon()` 父进程侧（`process.py:204`/`:280`），而台架直接 spawn `python -m jfox.daemon.server` 正好绕过了它）：① 泄漏常驻进程到开发机/CI；② 泄漏的 daemon 存活在随机端口上，若后续测试的 PID 内容复用了该地址，健康探活会命中它。

**防「双本地空转」**：A7 / A13 / A14 都必须先记下 `/search/status` 的 `requests_served`，执行查询后断言它**严格递增**——否则客户端静默回退本地时，两条路径都走本地，测试会永远绿而功能从未被验证。这是本台架最重要的断言。

**防「双远端空转」（与上面对称）**：`get_search_engine()` 是**槽位缓存**，非空直接返回（`search_engine.py:408-421`），`daemon_alive` / `forced_local` 只在槽位为空、需要新建时评估。两个方向的坑：

- **远端腿前可能拿到缓存的本地引擎**：同 session 早先的测试、或 A14 里「构造两侧引擎」的本地侧构造，都会把本地引擎填进槽位 → 远端腿静默走本地 → `requests_served` 不增 → 前置断言红。**`use_kb(None)` 不会帮你清**：`config.py:177-186` 的 `None` 分支只 `yield` 就 `return`，**不走 `_reset_singletons()`**（只有显式 `--kb` 的路径才在 `config.py:213` / `:230` 各重置一次）。
- **本地腿可能拿到缓存的代理**：跑完远端腿后只设 `JFOX_SEARCH_LOCAL=1` 而不复位，本地腿会拿到缓存的 `RemoteSearchEngine`（代理按设计不检查 `forced_local`）→ 「本地腿」实际也走远端 → A7 / A13 的 parity 变成 **remote vs remote 恒等** → **必假通过**。

因此 A7 / A13 的每条腿执行前必须调 `reset_search_engine()`；本地腿还要加守卫：**该腿执行期间 `requests_served` 必须不变**（或断言 `get_search_engine()` 返回的不是 `RemoteSearchEngine`）。

**测试边界**：单元测试覆盖 S1–S4，全部不加载 embedding 模型、不开端口、秒级完成；集成测试用上述台架。`tests/integration/test_daemon_resident_retrieval.py` 必顶加模块级 `pytestmark = [pytest.mark.integration]`——CI 的 Fast job 跑 `pytest tests/ -m 'not embedding and not slow'`，对整个 `tests/` 目录收集、仅靠 marker 排除，未打 marker 的测试会被 Fast 选中并超时。**因为台架用 keyword 模式不加载模型，不需要再加 `embedding` marker。**

## 6. 验收矩阵

| ID | 功能点 | 验收方式 | 具体验证 | 通过标准 |
|----|--------|----------|----------|----------|
| A1 | 回退判定纯函数 | 自动化验证（unit） | `uv run pytest tests/unit/test_remote_engine_client.py -k truth_table` | 3 个布尔参数共 2³=8 组真值表全部符合预期；`in_daemon` 与 `forced_local` 的优先级都高于 `daemon_alive` |
| A2 | 请求构造 | 自动化验证（unit） | 同上 `-k payload` | 字段齐全、`mode` 枚举正确、`tags=None` 不落成 `[]` |
| A3 | 响应解析与协议异常 | 自动化验证（unit） | 同上 `-k parse` | 合法响应解析正确；缺 `results` / 非 list / 元素缺 `id` 均抛 `SearchProtocolError` |
| A4 | 传输层异常分类 | 自动化验证（unit） | 同上 `-k transport` | 超时、连不上、409、503、500 分别映射到回退决策，不冒泡到调用方 |
| A5 | daemon 侧持有者生命周期 | 自动化验证（unit） | `uv run pytest tests/unit/test_daemon_engine_holder.py` | 注入后可读；清理后为 `None`；构造失败不抛且返回 `None` |
| A6 | warning 回填 | 自动化验证（unit + static） | `tests/unit/test_remote_engine_client.py -k warning` + `rg -n 'get_vector_store\(\)\.last_dimension_warning' jfox/cli.py` | **两个属性各一组断言**：`last_embed_warning` 与 `last_dimension_warning` 分别在「响应含值 → 属性被设置」与「回退本地 → 属性为 None」两种情形下验证。**另加一条 `_search_impl` 级替身断言**：注入带 `last_dimension_warning` 的 fake engine，捕获 JSON/stderr 输出确认改后确实读 `engine.last_dimension_warning` 而非 `get_vector_store()`。**static 判据**：`rg` 结果在 `_search_impl`（`cli.py:1060`）范围内**零命中**——该行必须被改掉，否则远端路径下它会冷启动一个本地 Chroma 实例，直接吃掉常驻化收益 |
| A7 | 结果集一致性 | 自动化验证（integration） | `uv run pytest tests/integration/test_daemon_resident_retrieval.py -k consistency` | **每腿执行前 `reset_search_engine()`**（否则槽位缓存会让这一腿静默走错路径）；**前置断言 `requests_served` 递增（确实走远端）**；**本地腿 `requests_served` 不变（确实走本地）**；**确定性断言用 `mode=keyword`**（纯 BM25，两侧同代码同数据）；`hybrid`/`semantic` 只在本地 `embed` 组件可用且两侧同 device 时比 id 集合（不比 score），否则只断言非空与均为合法 id |
| A8 | daemon 停止后回退 | 自动化验证（integration） | 同上 `-k fallback` | **构造钉死**（`-k fallback` 单独执行时文件内没有前序 fixture，所以不能依赖 teardown）：① 台架启动 daemon → ② 测试体内**显式** `POST /shutdown`（或 `terminate()+wait()`）并轮询端口不可达 → ③ `reset_search_engine()` → ④ 进程内 `search` → ⑤ 断言正确结果 + 退出码 0 + **防恒绿守卫**（`_http_health_check()` 返回 `None`，或 `get_search_engine()` 返回的不是 `RemoteSearchEngine`）。**禁用两种写法**：(a) 复用起 daemon 的 fixture 却不停它（daemon 活着 → 走远端照样绿）；(b) 不隔离 `PID_FILE` 直接不请求 fixture（开发机上有真实 daemon 时 `daemon_alive=True` → 恒绿） |
| A9 | 库不匹配返回 409 并回退 | 自动化验证（integration） | 同上 `-k kb_mismatch` | **前置**：先注册第二个 KB（`init --name other --path <ZK_KB_ROOT>/other` 或进程内 `kb_manager`），并在该库放一篇 default 库没有的笔记；客户端以 `--kb other` 发起（`use_kb` 显式路径顺带 `_reset_singletons()` 清槽，正合需要）。**断言**：`requests_served` 不变（证明走了本地而非远端）+ 结果包含那篇独有笔记（既证明 409 触发、又证明结果来自请求的库）。**禁用**：直接 `--kb <不存在的库>`（会 `ValueError` 必红）或不传 kb（测的是正常 200 路径 → 恒绿） |
| A10 | `grounding.py` 不再绕过单例 | 自动化验证（static） | `rg -n 'HybridSearchEngine\(' jfox/` 后人工排除 | `jfox/` 包内只允许三处：`search_engine.py` 的类定义、`get_search_engine()` 内部的本地分支（`:417`）、**`search_remote.py` 的回退惰性构造（属多态入口的内部机制，不是绕过）**。除这三处外无其他直接构造点。**`tests/` 的注入式构造属测试替身，不在此列**（实测约 20+ 处） |
| A11 | `daemon status` 接入检索栈状态 | 自动化验证（integration） | `uv run pytest tests/integration/test_daemon_resident_retrieval.py -k status` | `jfox daemon status --format json` 含 `search_engine.ready/kb/bm25_docs/chroma_count` 四个字段且非空 |
| A12 | 环境变量逃生舱提取 | 自动化验证（unit） | `tests/unit/test_remote_engine_client.py -k env` | **四个 env 各一条调用方提取断言**：`JFOX_DAEMON_PROCESS` → 传入 `in_daemon=True`；`JFOX_SEARCH_LOCAL=1` → 传入 `forced_local=True`（且 `get_search_engine()` 返回本地实现）；`JFOX_SEARCH_TIMEOUT` → **patch 传输层（`urlopen` 等）捕获 timeout 实参**，断言等于设置值（**不要 patch `_post_search` 本身**，那样测不到超时值）；`JFOX_SEARCH_DEBUG=1` → 回退日志级别从 debug 提到 warning。同时断言 `should_use_daemon_search(in_daemon=True, forced_local=False, daemon_alive=True) is False`（**直接传参，不通过设置环境变量断言纯函数**） |
| A13 | 降级告警在远端路径保真 | 自动化验证（integration） | `uv run pytest tests/integration/test_daemon_resident_retrieval.py -k warning_parity` | **每腿执行前 `reset_search_engine()`**；**前置断言 `requests_served` 递增**，**本地腿 `requests_served` 不变**；**三条命令各一条断言**：`search` / `query` / `suggest-links` 在 daemon 与本地两条路径下的 JSON `warnings` 数组逐字段一致（结构是 `{code:"embedding_unavailable", message, fallback:"keyword"}`，非 `semantic_index_warning`）、`query` 的 `effective_mode` 一致、非 JSON 模式的 stderr 文本一致。**`add`/`edit` 的 `semantic_index_warning`/`vector_dimension_warning` 不在本次范围**（写路径不经过引擎）。**客户端必须进程内调用（`CliRunner`），禁用 `cli` fixture** |
| A14 | daemon 常驻期间 BM25 新鲜度 | 自动化验证（integration） | `uv run pytest tests/integration/test_daemon_resident_retrieval.py -k freshness` | **`search` 前先 `reset_search_engine()`**（或本地侧直接构造 `HybridSearchEngine` 而不走 `get_search_engine()`，不填槽位）；**前置断言 `requests_served` 递增**；构造两侧引擎 → 写一篇新笔记 → 不经重启 daemon 直接 `search` → **能命中新笔记**（keyword 模式，不需要 embedding）。未调用 `check_stale_and_reload` 时此测试必红 |
| A15 | 健康检查超时可注入 | 自动化验证（unit） | `uv run pytest tests/unit/test_daemon_health_timeout.py` | `_http_health_check(host, port, timeout=0.2)` 可用；不传 timeout 时仍为 2.0（旧调用方行为不变） |
| U1 | 真实检索流畅度 | 用户实测 | **前置：① 拉取并安装新构建；② `jfox daemon restart`（旧 daemon 没有 `/search`，不重启会全部静默回退本地、测出错误基线）；③ `jfox daemon status --format json` 确认 `search_engine.ready=true` 且 `kb` 等于目标库（否则 §4.3 的 409 会让所有请求回退本地）；④ 先跑 1 次预热查询（首查含引擎构造）；⑤ 再执行 10 次 `jfox search` + 5 次 `jfox suggest-links`，用 `top` 观察 `python` 进程 CPU** | 单次查询 CPU 从 ~4 s 降到 ~0.6 s；连续执行时不再出现整机卡顿。**未满足前置 ②③ 时测得的数字无效** |

**验收层级说明**：A1–A6、A12、A15 为 `unit`（纯函数 / 注入替身），不加载模型、不开端口、秒级完成；A7–A9、A11、A13、A14 为 `integration`（**使用 §5.1 新建的 daemon 台架，keyword 模式不加载模型**），均须模块级 `pytest.mark.integration`；A10 为 `static` 检查。U1 依赖真实体感与真实 KB 规模（3932 篇、410 MB 索引），CI 上无法稳定复现该量级，故归用户实测。

## 7. 风险与遗留

| 风险 | 处置 |
|---|---|
| Chroma 句柄失效（C4）—— 已知未立项缺陷，常驻化后暴露面扩大 | 本期只做「捕获 → 500 → 客户端回退」，不做自动重建。**建议单开 issue** 跟踪「daemon 侧 Chroma 句柄自愈」，修法参照 BM25 reload 机制 |
| 写锁阻塞查询（#396 遗留 issue-6） | 已 ack 的既有取舍，本期不改，spec 记录 |
| daemon 内存从「模型」涨到「模型 + 410 MB Chroma + 23 MB BM25」 | 文档说明；`/search/status` 暴露真实占用便于观察 |
| 多库用户（`--kb work`）拿不到收益 | 明确回退本地，功能正确但无加速；#534 解决 |
| 引擎构造失败（如 BM25 pickle 损坏）导致 daemon 检索不可用 | 降级为 `None` + 503，客户端回退本地；daemon 其余 endpoint 照常 |

## 8. 实施顺序（供 plan 参考）

1. `search_remote.py`：S1/S2/S3 纯函数与代理（可完全单测）
2. `daemon/search_holder.py` + lifespan 接入（S4）
3. `server.py`：`POST /search`（**含显式 `check_stale_and_reload()` 调用**，C7）、`GET /search/status`；`process.py` 的 `_http_health_check` 增 `timeout` 形参（待新增，A15）
4. `search_engine.py`：`get_search_engine()` 分流 + `last_dimension_warning` property
5. `grounding.py` 消除绕过点（A10）
6. `cli.py:1172` 一行调整
7. 单元测试 A1–A6、A12、A15 → 集成测试 A7–A9、A11、A13、A14（**先建 §5.1 台架**）
8. `jfox daemon status` 接入 `/search/status` 并新增 `--format {table,json}`（A11，必须在 3 之后）
9. **文档收尾**：跑 `python scripts/generate_docs.py` 再生成 `docs/cli-reference.md` 与 `cli-descriptions.yaml`（`tests/integration/test_cli_reference_generation.py` 会校验一致性）；README 的 daemon 小节补 `--format` 说明；补 `JFOX_SEARCH_LOCAL` / `JFOX_SEARCH_TIMEOUT` / `JFOX_SEARCH_DEBUG` 三个环境变量表（含语义与默认值）；最后跑 `npx --yes markdownlint-cli2`

**每一步都可独立验证，前 1–2 步不依赖 daemon 是否跑起来。**
