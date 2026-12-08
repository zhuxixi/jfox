# Spec：#637 — `jfox update` 升级过程实时透传 + 空闲心跳

Drafted: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-08T23:30:00+08:00
Revised: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-08T23:52:00+08:00（R1-G1 / R1-D1~D4）
Revised: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-09T00:12:00+08:00（R2-D1~D3，第 2 轮收敛后细化）

> Issue: #637 · Repo: zhuxixi/jfox @ 025f1ac (main) · 类型：bug（可观测性）
> 调研：`research/01-history-and-channels.md`

## 1. 根因报告

### 1.1 现象

`jfox update` 打印「正在升级 jfox... 可能需要 1-3 分钟」后，整个升级窗口内终端没有任何新字符；uv 的全部输出在子进程退出后一次性回放。

### 1.2 根因（已定位到行）

`jfox/cli.py::_run_upgrade`（L4584-4600）用 `subprocess.run(..., capture_output=True)`：子进程 stdout/stderr 都进管道、由父进程在 `run()` 返回后统一读取。`update()`（L4709 起；回放 output/stderr 的打印在 L4745/L4747）只在 `_update_impl()` 返回之后才把 `result["output"]` / `result["stderr"]` 打出来。父进程既不转发也不轮询，升级期间终端必然静默。

**实测补充（决定方案形态）**：uv 0.13.10 把全部进度写到 **stderr**，stdout 为空（`uv pip install --dry-run six 1>out 2>err` → `out` 空文件，`err` 含 `Resolved / Would install`）。只读 stdout 的流式方案会一行都看不到。

### 1.3 确定性复现（Phase 3 最小实验，已执行）

同一条「每秒打印一行、共 3 秒」的子命令：

```
[capture_output] 进程返回时 t=3.0s，期间终端无任何子进程输出
[popen] t=1.0s step 1
[popen] t=2.0s step 2
[popen] t=3.0s step 3
```

缓冲行为与进程是否输出无关，只与父进程何时读管道有关——改读法即可修，不需要动升级命令本身。

### 1.4 与历史缺陷的关系

- #394/#395：加了升级前的静态提示行 + `stdin=DEVNULL`；PR 正文记录 Rich `console.status` spinner 在非 TTY / CliRunner 下文本不渲染、异常被吞，因此被放弃。**本设计沿用「纯逐行输出」路线，不引入 Rich Live。**
- #555（open）：`_get_installed_version()` 被 cwd 本地包遮蔽导致虚报「升级完成」。根因不同，**本设计不修**；但透传后用户能看到 uv 原始输出，对 #555 的误判有辅助暴露作用。

## 2. 目标与非目标

### 目标

1. table 模式下，升级工具（uv / pipx / pip）的输出逐行实时出现在终端，证明进程活着、能看到卡在哪一步。
2. 空闲（无新输出）≥ 10s 且 stdout 是 TTY 时，打印一行心跳（含已耗时秒数）。
3. `--format json` / `--json` 的 stdout 仍是单一合法 JSON，行为与现在完全一致。
4. 失败 / 超时 / Ctrl+C 路径不悬挂、不留孤儿进程、`error` 字段非空（#502 契约）。

### 非目标

- 不修 #555（版本探测）。
- 不解析 uv / pipx / pip 的文案来判断阶段（心跳只由「空闲」触发）。
- 不用 Rich Live / spinner（#395 实测约束）。
- 不改 `_update_impl()` 返回 dict 的键集合与含义。
- 不做输出累积上限（升级输出量极小；`prompts/runner.py` 的有界收集模式不引入）。

## 3. 决策记录

| 决策 | 选择 | 理由 |
|---|---|---|
| 流式 vs 缓冲 | `_run_upgrade` 加 `stream` 开关：table 走流式，json 保持 `subprocess.run(capture_output=True)` 原路径 | JSON 契约零风险；现有 `TestRunUpgrade` 两用例继续覆盖非流式路径 |
| stderr 通道 | `stdout=PIPE, stderr=STDOUT` 单管道合并，**二进制模式**（不传 `text` / `encoding` / `errors`） | uv 进度全在 stderr，必须纳入；单管道无「两管道先后写满」死锁风险；流归属对本 issue 无价值。二进制模式让 reader 直接 `proc.stdout.read1`（`BufferedReader` 即可，不依赖 TextIOWrapper 的 `.buffer`），测试 fake 用 `io.BufferedReader(io.BytesIO(...))` 原样成立 |
| 读法 | reader 线程 `proc.stdout.read1(4096)` → `codecs.getincrementaldecoder("utf-8")(errors="replace").decode(chunk)` → `queue.Queue`；EOF 时 `decoder.decode(b"", final=True)` flush 残余字节；reader 任何异常都经 `finally` 放 SENTINEL。主线程 `queue.get(timeout=poll)` | `read1` 有数据即返回，能及时处理 `\r` 原地刷新；**增量解码器**保证跨 chunk 边界的 UTF-8 多字节字符不被切碎（逐 chunk 独立 decode 会产生乱码或 strict 异常）；`select` 不可移植到 Windows 管道，queue 中转是跨平台做法；主线程阻塞在 `get(timeout)` 才能做心跳与 deadline |
| SENTINEL 后的 wait | 收到 SENTINEL 后 `proc.wait(timeout=max(0, deadline - now))`；wait 超时 → `proc.kill(); proc.wait()` → 抛 `TimeoutExpired` | 闭合「reader 线程异常提前死亡、子进程仍在跑」的路径：没有这层兜底，主循环已退出、deadline 不再被检查，300s 止损被静默击穿（R1-G1） |
| 心跳触发 | 仅由「距上次输出 ≥ idle_interval」触发，TTY 才打 | 不绑定外部工具文案；CliRunner / 重定向 / CI 下 `console.is_terminal` 为 False，行为可测且无噪声 |
| 心跳周期 | 打印后把 `last_output` 重置为 now | 空闲期间每 10s 一行，而不是每 poll 一行 |
| 展示形态 | 每行前缀「│ 」（竖线加一个空格），`console.print(..., markup=False, highlight=False, soft_wrap=True)` | 不被 Rich 当 markup 解析、不被 80 列折行；与用户确认的预览一致（每行前缀为「│ 」：竖线加一个空格） |
| 「执行： 命令」行位置 | 流式前打印（`update()` 用纯函数 `_format_upgrade_command` 生成） | 预览里「执行」在流式行之前；避免流式行出现后才看到命令 |
| 失败摘要 | 流式非零退出 → `CalledProcessError(rc, cmd, output=全文, stderr=全文)`；`_update_impl` 失败分支用纯函数 `_error_summary_from_output(stderr, str(e))` 取**最后一个非空行**作 `error` | 合并流的全文做多行 `error` 既丑又违背「摘要」语义；uv 的 `error: ...` 行在末尾 |
| 超时 | 保留 300s；主循环每次 poll 检查 deadline，超限 `proc.kill(); proc.wait()` 后抛 `TimeoutExpired(cmd, timeout, output=部分输出)` | JFox 笔记 `202610142250161598`：kill 对已退出进程是 no-op，可无条件执行 |
| Ctrl+C / emit 抛异常 | 主循环包 `try/except BaseException: proc.kill(); raise`。**包裹范围**：轮询本体 + SENTINEL 收尾；SENTINEL 分支自抛的 `TimeoutExpired` 已在该分支内 kill 过，所以 `except subprocess.TimeoutExpired: raise` 置于 `except BaseException` 之前，不二次 kill（A16 断言 kill 恰好 1 次成立） | 不留孤儿 uv 进程 |
| `\r` 处理 | 纯函数 `_split_output_lines` 同时按 `\n` 与 `\r` 切分并携带残片 | 被管道接管后 uv 退化为逐行、pip 自动关闭 progress bar，所以这是防御路径；但 `read1` 已能及时拿到 `\r`，顺手切掉成本为零 |
| 已知局限 | 只含 `\r` 不含 `\n` 的长刷新流仍能被 `read1` 及时读到并逐次切分，无局限 | — |

## 4. 设计

### 4.1 数据流（table 模式）

```
update()
  ├─ console.print("正在升级 jfox... 可能需要 1-3 分钟（取决于网络速度），请耐心等待")
  ├─ console.print(f"执行: {_format_upgrade_command(cmd)}")
  └─ _update_impl(stream=True, emit=..., heartbeat=... )
       └─ _run_upgrade(cmd, stream=True, emit, heartbeat, idle_interval=10.0, timeout=300.0)
            ├─ Popen(cmd, stdin=DEVNULL, stdout=PIPE, stderr=STDOUT)          ← 二进制管道
            ├─ reader 线程: decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            │     try:  while chunk := proc.stdout.read1(4096): q.put(decoder.decode(chunk))
            │            q.put(decoder.decode(b"", final=True))               ← flush 残余字节
            │     finally: q.put(SENTINEL)                                      ← 任何异常都走这里
            └─ _pump_upgrade_output(q, proc, emit, heartbeat, idle_interval, poll_interval, timeout)
                 ├─ q.get(timeout=poll) → chunk → _split_output_lines(carry+chunk) → emit(each) → chunks.append
                 ├─ queue.Empty → now ≥ deadline ? kill+raise TimeoutExpired
                 │                → heartbeat 且 now-last_output ≥ idle_interval ? heartbeat(now-start); last_output=now
                 └─ SENTINEL → flush carry → rc = proc.wait(timeout=max(0, deadline-now))
                              （wait 超时 → kill → raise TimeoutExpired）；rc≠0 → raise CalledProcessError
       → `_run_upgrade` 返回 dict（stdout = 累积全文；stderr = ""；`_update_impl` 侧映射为 `output` 字段）
  └─ table 分支：stream=True 时**不再回放** output/stderr，且**跳过** L4743 的「执行:」print（流式前已打印，json / dev 路径不受影响）；成功/失败/已是最新 的收尾行照旧
```

json 模式：`stream=False`，`_run_upgrade` 走原 `subprocess.run(capture_output=True)`，一行不改。

### 4.2 函数契约与可测性拆分（实现阶段硬约束）

所有新函数都在 `jfox/cli.py`，紧邻现有 `_run_upgrade`。**标「待新增」的不存在于 025f1ac。**

| 函数 | 状态 | 职责 | 副作用 | 测试边界 |
|---|---|---|---|---|
| `_split_output_lines(buffer: str) -> Tuple[List[str], str]` | 待新增 | 按 `\n` / `\r` 切出完整行（去空），返回 `(lines, remainder)`；残片留到下次 | 无 | 纯函数，直接断言 |
| `_format_heartbeat(elapsed_seconds: float) -> str` | 待新增 | 返回 `│  …仍在进行（已 45s）`（秒取整） | 无 | 纯函数 |
| `_error_summary_from_output(text: str, fallback: str) -> str` | 待新增 | 最后一个非空 strip 后的行；无则 `fallback` | 无 | 纯函数 |
| `_format_upgrade_command(command: List[str]) -> str` | 待新增 | 从 `_update_impl` 抽出：win32 → `list2cmdline`，否则 `shlex.join` | 无 | 纯函数（patch `jfox.cli.sys.platform`） |
| `_pump_upgrade_output(source, proc, *, emit, heartbeat, idle_interval, poll_interval, timeout, start, clock=time.monotonic, command) -> str` | 待新增 | 消费 `source.get(timeout=...)`，切行、emit、心跳、deadline、kill、返回累积全文。`source` 只要求有 `get(timeout=float)`（`queue.Queue` 协议），`proc` 只要求 `kill()` / `wait(timeout=float)`。SENTINEL 分支：`proc.wait(timeout=max(0, deadline-now))`，wait 抛 `TimeoutExpired` → `kill()` → `wait()` → 重抛 `TimeoutExpired(command, timeout, output=全文)` | 调用 emit/heartbeat/proc.kill | 用 fake source（可编排 Empty/数据/哨兵序列）+ fake proc（`wait` 可按需抛 `TimeoutExpired`）+ 可注入 `clock`，**不起真实子进程、不 sleep** |
| `_run_upgrade(command, *, stream=False, emit=None, heartbeat=None, idle_interval=10.0, timeout=300.0) -> dict` | 已存在（扩签名） | `stream=False` 原样；`stream=True` 起 Popen（二进制管道）+ reader 线程（增量解码）+ 调 `_pump_upgrade_output`；`emit=None` 时静默累积 | 起子进程 | patch `jfox.cli.subprocess.Popen` 返回 fake，其 `stdout = io.BufferedReader(io.BytesIO(data))`（二进制模式下生产代码直接 `read1`，fake 无需 `.buffer`），断言 emit 调用发生在返回**之前**且顺序正确；跨 chunk 边界用测试内 helper `_ChunkedRawIO(data, chunk_size)`（`io.RawIOBase` 子类，`readinto` 每次最多给 `chunk_size` 字节）包成 `io.BufferedReader` 构造 |
| `_update_impl(*, stream=False, emit=None, heartbeat=None) -> dict` | 已存在（扩签名） | 透传三参数；失败分支 `error` 改为 `_error_summary_from_output(stderr, str(e))` | 无 | 现有无参调用与 mock `_run_upgrade` 的用例保持通过 |
| `update()` | 已存在（改） | `stream = output_format == "table" and method != "dev"`；构造 `emit` / `heartbeat`（**唯一**接触 `console` 的地方）；`heartbeat` 仅当 `console.is_terminal` 时非 None；table 分支 `stream` 为真时跳过回放 | 打印 | CliRunner |

现有 `TestUpdateCommand` 全部通过 `patch("jfox.cli._run_upgrade", return_value={...})` 打桩——`MagicMock` 接受任意 kwargs，签名扩展对它们透明；只有 `test_table_output_shows_stderr_separately` 依赖「结束后回放」语义，需改为 `side_effect` 调用 `emit`（见 A8）。

`update()` 的结果分支（L4743-4747）在 `stream=True` 时只保留收尾行：「执行:」与 output/stderr 三处 print 均跳过（前两者已在流式前打印，后者已逐行 emit）。

### 4.3 常量

- `idle_interval = 10.0`（s），`timeout = 300.0`（s，沿用现值），`poll_interval = 0.5`（s，`_pump_upgrade_output` 的 `get` 超时上限；实际取 `min(poll_interval, max(0, deadline-now))`）。
- `SENTINEL = None`（reader 线程结束标记；`get` 返回 `None` 即结束）。
- `_READ_CHUNK = 4096`（字节），解码器 `codecs.getincrementaldecoder("utf-8")`，`errors="replace"`（只对真非法序列生效；合法多字节字符跨边界由增量解码器保证完整）。

### 4.4 TTY 判定

`console.is_terminal`（Rich `Console` 属性，基于 `file.isatty()`）。CliRunner 下为 False → `heartbeat=None` → 无心跳；重定向 / CI 同理。

## 5. 验收矩阵

| ID | 功能点 | 验收方式 | 具体验证 | 通过标准 |
|----|--------|----------|----------|----------|
| A1 | `\n` / `\r` 切行与残片携带 | 自动化验证（unit） | `uv run pytest tests/unit/test_update.py -k "split_output_lines"` | `"a\rb\n"` → `(["a","b"], "")`；`"ab"` → `([], "ab")`；`"a\nb"` → `(["a"], "b")`；空串 → `([], "")` |
| A2 | 心跳文案 | 自动化验证（unit） | `... -k "heartbeat"` | `_format_heartbeat(45.4) == "│  …仍在进行（已 45s）"` |
| A3 | 失败摘要取最后一非空行 | 自动化验证（unit） | `... -k "error_summary"` | `"a\nerror: x\n"` → `"error: x"`；`"\n"` → fallback |
| A4 | 命令展示串 | 自动化验证（unit） | `... -k "format_upgrade_command"` | posix 下 `shlex.join`；`sys.platform="win32"` 下 `list2cmdline` |
| A5 | 流式路径按序即时 emit | 自动化验证（unit） | `... -k "run_upgrade and stream"` | fake Popen（`stdout = io.BufferedReader(io.BytesIO(b"Resolved 1\nInstalled 1\n"))`）：`emit` 调用列表 == `["Resolved 1","Installed 1"]`，且全部发生在 `_run_upgrade` 返回前（共享 list 记录顺序）；返回 `{"stdout": 全文, "stderr": ""}` |
| A6 | 非零退出码 | 自动化验证（unit） | `... -k "stream and nonzero"` | 抛 `CalledProcessError`，`returncode==2`，`output` 含已 emit 的全文 |
| A7 | 心跳触发条件 | 自动化验证（unit） | `... -k "pump and heartbeat"` | fake source 先抛 Empty 再给数据：注入 `clock` 让「上次输出」落后 `idle_interval` → `heartbeat` 恰好 1 次且参数为总耗时；`heartbeat=None` → 0 次；未达 `idle_interval` → 0 次；打印后 `last_output` 重置（连续两次 Empty 只触发一次） |
| A8 | table 模式流式输出顺序、前缀、不回放、markup 安全 | 自动化验证（integration，CliRunner） | `... -k "table_output and stream"` | patch `_run_upgrade` 为 `side_effect=lambda c, emit=None, **kw: (emit("Upgraded"), emit("warning: old metadata"), emit("[red]not-a-tag[/red]"), {"stdout":"Upgraded","stderr":""})[-1]`：输出中 `执行: uv tool upgrade jfox-cli` 位于 `Upgraded` 之前且**恰好出现 1 次**；`Upgraded` 只出现 **1** 次；`warning: old metadata` 出现 1 次；流式行均以「│ 」前缀出现（如「│ Upgraded」）；`[red]not-a-tag[/red]` 原样出现且输出中无 ANSI 转义（证明 `markup=False` / `highlight=False` 生效） |
| A9 | json 路径不受影响 | 自动化验证（integration，CliRunner） | `... -k "json_output"` | 现有 3 个 json 用例全过；新增断言：`_run_upgrade` 的 mock 调用 kwargs 中 `stream is False` |
| A10 | 心跳仅 TTY 启用 | 自动化验证（integration，CliRunner） | `... -k "heartbeat and tty"` | CliRunner 下 mock `_run_upgrade` 收到 `heartbeat is None`；`patch.object(Console, "is_terminal", PropertyMock(return_value=True))` 时 `heartbeat` 为可调用 |
| A11 | 超时止损 | 自动化验证（unit） | `... -k "stream and timeout"` | fake source 恒 Empty、`timeout=0`、`poll_interval=0`：`proc.kill` 被调、抛 `TimeoutExpired`、`e.output` 含超时前累积 |
| A12 | emit 抛异常 / Ctrl+C 不留孤儿 | 自动化验证（unit） | `... -k "pump and raises"` | fake `emit` 抛 `KeyboardInterrupt` → `proc.kill` 被调且异常向外传播 |
| A13 | 非流式路径回归 | 自动化验证（unit） | `uv run pytest tests/unit/test_update.py` | 文件内全部用例通过（含 `TestRunUpgrade` 两用例、`TestGetInstalledVersion` 三用例） |
| A14 | lint | 自动化验证（static） | `uv run ruff check jfox/cli.py tests/unit/test_update.py && uv run black --check jfox/cli.py tests/unit/test_update.py` | 0 error |
| A15 | 跨 chunk 边界的多字节字符不被切碎 | 自动化验证（unit） | `... -k "multibyte"` | 用 `_ChunkedRawIO("中文输出".encode(), chunk_size=2)`（每字节 3 字节，强制每个字符跨 2 次 read）包成 `io.BufferedReader` 作 fake stdout：emit 列表 == `["中文输出"]`，返回 `stdout == "中文输出"`，无 U+FFFD |
| A16 | reader 提前 SENTINEL、子进程仍存活时的 wait 兜底 | 自动化验证（unit） | `... -k "early_sentinel"` | fake source 立即返回 SENTINEL；fake proc 的 `wait(timeout)` 第一次抛 `subprocess.TimeoutExpired`，`kill()` 后第二次返回 0；`timeout=0`：断言 `kill` 被调 1 次、向外抛 `TimeoutExpired`、`e.output == ""`（无输出） |
| U1 | 真实 TTY 下逐行可见 | 用户实测 | **时机：本 PR 合并发版后**，用含本 PR 的 PyPI 版（OmniBook 为 uv tool 安装）：发布新版后终端执行 `jfox update`，观察提示行之后是否逐行出现 `│ Resolved… / │ Installed…` | 子进程行逐行出现而非结束后一次性出现；收尾行「升级完成」出现且只出现 1 次 |
| U2 | 非 TTY 无心跳噪声 | 用户实测 | 时机同 U1：`jfox update 2>&1 \| tee /tmp/jfox-update.log` | 日志含逐行 `│ …`，不含任何「仍在进行」行；stdout 无重复回放 |
| U3 | 失败路径可读 | 用户实测 | 临时把升级命令改坏（如断网后执行 `jfox update`） | 实时看到 uv 的 `error:` 行；收尾「升级失败: <最后一行>」非空；退出码 1；有「请手动执行」提示 |
| U4 | Ctrl+C 清理 | 用户实测 | 升级进行中按 Ctrl+C | 退出码 130；`pgrep -f "uv tool upgrade"` 无残留 |

**部署前置与时机**：

- 在 worktree 内 `uv run jfox update` **不可用**——会命中 dev 模式分支（`_is_dev_installation` 识别源码目录），这是 `jfox/cli.py` 现有行为。
- **U1 / U2 的权威时机是合并发版后**（含本 PR 的 PyPI 版），因为「PyPI 有新版本」只在发版后才成立；开 PR 前这两个用例标 `pending`。
- 开 PR 前**可选预检**（不替代 U1/U2）：`uv tool install --from <worktree 绝对路径> jfox-cli --force` 后用 `~/.local/bin/jfox update`。语义：uv 按**本地路径源**重新解析/重建 worktree 源码（build 有数秒窗口），与 PyPI 是否有新版本无关；若 uv 对路径源直接报已是最新、无长窗口，则以 U3 / U4 的实时观察作为流式证据，不强求本预检。
- **U3 / U4 可在开 PR 前执行**（同样需上述本地安装，或在发版后）：断网场景 uv 很快打出 `error:` 行，Ctrl+C 在 build 窗口内按下即可。

## 6. 保证边界

1. 本设计保证「父进程每收到一段字节就增量解码、切行转发」，**不保证**行到达的实时性优于子进程自身的 flush 时机（uv 自身 `flush` 什么就看到什么）。
2. 增量解码器保证合法 UTF-8 多字节字符跨 chunk 边界不切碎；非 UTF-8 字节序列（uv / pip 在 `LC_ALL=C` 下可能输出的本地编码文案）会按 `errors="replace"` 变成 U+FFFD，**不保证**原样呈现。
3. `read1` 在 Linux/macOS/Windows 的管道上都是「有数据即返回」，但这是 CPython `BufferedReader` 行为，不是语言规范。
4. 心跳只证明「父进程还在等」，不证明「子进程在干活」——后者需解析文案，列为非目标。
5. Windows 下 `proc.kill()` 只杀直接子进程（uv.exe），不杀其孙进程；与现状一致，不扩大范围。
6. `error` 字段在流式失败时是「合并流的最后一行」，与 uv 实际错误行一致依赖 uv 把 error 放末尾的现有习惯；若 uv 改变输出习惯，`error` 可能不是最关键的行，但保证非空。
7. reader 线程异常提前死亡时，pump 靠 SENTINEL 后的 `wait(timeout=剩余)` 兜底；此时子进程剩余输出**丢失**（无人读管道），但保证不会无限阻塞。

## 7. 文档与记录

- `CHANGELOG.md`：合并时按仓惯例追加到**下一版本段（若无则新建）**，条目格式与既有一致：`- **update**: 升级期间实时透传子进程输出，空闲 ≥10s 打心跳 (#637) (#PR号)`（仓内无「未发布 / Unreleased」段，文件直接从版本段开始）。
- `README.md` / `docs/cli-reference.md`：若现有 `update` 说明写了「升级结束后显示输出」，改为「实时显示」；没写则不动。
- 测试文件：沿用 `tests/unit/test_update.py`，不新建文件；新增 class `TestStreamingUpgrade`（纯函数 + pump）与 `TestStreamingUpgradeIntegration`（CliRunner）；测试内 helper `_ChunkedRawIO` 放同文件顶部。

## 实现备注

- **CHANGELOG 不在本 PR 手改**：仓内 CHANGELOG 由发版 bump（jfox-release 技能）从 `last_tag..HEAD` 的 commit 历史生成，功能 PR 在两次 bump 之间不改 CHANGELOG（证据：`git log a4bcee2..d2575ed -- CHANGELOG.md` 只有 bump 自身）。因此 §7 第一条落地为：PR 标题 / squash commit 用 `fix(update): …` 前缀，让生成器正确归入 Fixes。
- **deadline 每轮检查**：实现把「now ≥ deadline → kill → TimeoutExpired」放在 pump 每轮循环顶部，而不只在空闲分支——子进程持续输出、从不空闲时超时同样生效（计划 Review Focus 1，测试 `test_pump_deadline_checked_even_when_output_never_idles`）。
- **A16 的构造**：因 deadline 在循环顶部检查，`timeout=0` 会在读到哨兵前就超时；测试改用 `timeout=10` + 假 `wait(timeout)` 抛 `TimeoutExpired`，真正走到「哨兵后带 deadline 等 → 超时 kill」分支，语义与 §5 A16 一致。
- **README / cli-reference 不动**：`README.md:256` 只在命令表里列出 `jfox update`；`docs/cli-reference.md:1433` 段只列参数，均无「升级结束后显示输出」类描述，§7 第二条条件不命中。
