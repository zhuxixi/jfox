# jfox update 流式输出 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 `jfox update` 在 table 模式下实时逐行透传升级工具（uv / pipx / pip）的输出，空闲 ≥10s 打心跳，json 路径行为不变。

**Architecture:** `_run_upgrade` 加 `stream` 开关：`stream=False` 保持 `subprocess.run(capture_output=True)` 原路径；`stream=True` 用二进制管道合并 stdout/stderr，reader 线程 `read1` + 增量 UTF-8 解码后入队，主线程 `_pump_upgrade_output` 消费队列：切行转发、空闲心跳、每轮检查 deadline、哨兵后带 deadline 等子进程退出。纯函数四件（切行 / 心跳文案 / 失败摘要 / 命令展示串）与 pump 的依赖全部可注入（source / proc / clock），单测不起真实子进程。

**Tech Stack:** Python ≥3.10，标准库 `subprocess` / `threading` / `queue` / `codecs`，Rich `Console`（仅 `update()` 内接触），pytest + `typer.testing.CliRunner`。

**Spec:** `docs/superpowers/specs/2026-12-08-self-update-stream-output-design.md`

**Work from:** `/home/elling/work/git-repo/jfox/.pi/worktrees/issue-637-update-stream-output`（所有路径以此开头；git 用 `git -C <该路径>`；禁止碰主 checkout）

## Global Constraints

- 行长度 100（`pyproject.toml`），`black` 格式化，`ruff check` 零错误；注释用中文，commit message 用英文、Conventional Commits。
- 测试命令统一为 `uv run --extra dev pytest tests/unit/test_update.py -k "<expr>"`（`pytest.ini` 已含 `-v`、`timeout=120`，不要再加 `-v`）。worktree 内 `.venv` 已 `uv sync --extra dev`，`uv run` 会从 worktree 导入 `jfox`（已验证 `jfox.__file__` 指向 worktree）。
- `_run_upgrade(command)` 单 positional 调用形态必须继续可用（现有 `TestRunUpgrade` 两用例 patch `jfox.cli.subprocess.run`）；新增参数全部 keyword-only 且有默认值。
- `_update_impl()` 无参调用必须继续可用（现有测试 `result = _update_impl()`），返回 dict 的键集合与含义不变。
- 不用 Rich Live / spinner；不解析 uv 文案；不修 #555。
- 验收 ID 与 spec §5 一致：A1–A16（自动化）、U1–U4（用户实测，本计划不含）。每个 task 必须标注覆盖的验收 ID。

## Review Focus

以下是 spec 未明说、但没有 task 的测试覆盖就最可能坑到真人的情形，每条都挂到拥有该代码的 task：

1. 子进程持续输出、从不空闲（pip 进度每 0.1s 一行）——deadline 必须仍然生效，不能因为没触发过空闲分支就永不超时 → Task 2 `test_pump_deadline_checked_even_when_output_never_idles`（A11 扩展）。
2. 子进程最后一行没有换行就退出——残片必须在哨兵后 flush 一次，不能丢 → Task 2 `test_pump_flushes_carry_after_sentinel`。
3. Windows 风格 `\r\n` 行尾——不能产生空行或重复行 → Task 1 `test_split_output_lines_crlf`（A1 扩展）。
4. 子进程输出非 UTF-8 字节（`LC_ALL=C` 下的本地编码文案）——不能抛异常，按 U+FFFD 替换 → Task 3 `test_stream_replaces_invalid_bytes`。
5. 心跳回调自身抛异常（Ctrl+C 落在心跳打印上）——子进程必须被 kill，异常向外传播 → Task 2 `test_pump_kills_proc_when_heartbeat_raises`（A12 扩展）。

---

### Task 1: 纯函数四件 + 命令展示串抽取（A1–A4）

**Files:**

- Modify: `jfox/cli.py`（import 块 L3-15；`_build_upgrade_command` 之后、`_run_upgrade` 之前新增函数；`_update_impl` 内 `command_str` 构造改为调用新函数）
- Test: `tests/unit/test_update.py`（新增 class `TestStreamingUpgrade`）

**Interfaces:**

- Consumes: 无（首个 task）。
- Produces（后续 task 依赖，名称与签名固定）：
  - `_split_output_lines(buffer: str) -> Tuple[List[str], str]`
  - `_format_heartbeat(elapsed_seconds: float) -> str`
  - `_error_summary_from_output(text: str, fallback: str) -> str`
  - `_format_upgrade_command(command: List[str]) -> str`
  - 常量 `_UPGRADE_STREAM_PREFIX = "│ "`、`_UPGRADE_IDLE_INTERVAL = 10.0`、`_UPGRADE_POLL_INTERVAL = 0.5`、`_UPGRADE_READ_CHUNK = 4096`、`_UPGRADE_SENTINEL = None`

- [ ] **Step 1: 写失败测试**

在 `tests/unit/test_update.py` 顶部 import 块追加（保持按字母序插入既有列表）：

```python
from jfox.cli import (
    _detect_install_method,
    _error_summary_from_output,
    _format_heartbeat,
    _format_upgrade_command,
    _get_installed_version,
    _is_pipx_installation,
    _is_uv_tool_installation,
    _path_has_contiguous_parts,
    _run_upgrade,
    _split_output_lines,
    _update_impl,
    app,
)
```

在文件末尾（`TestGetInstalledVersion` 之后）新增：

```python
class TestStreamingUpgrade:
    """update 流式输出的纯函数与 pump 测试（不启动真实子进程）"""

    # --- A1: \n / \r 切行与残片携带 ---

    def test_split_output_lines_mixed_cr_and_lf(self):
        assert _split_output_lines("a\rb\n") == (["a", "b"], "")
        assert _split_output_lines("a\nb") == (["a"], "b")
        assert _split_output_lines("ab") == ([], "ab")
        assert _split_output_lines("") == ([], "")

    def test_split_output_lines_crlf(self):
        """Windows 风格 \\r\\n 行尾只产生一行，不产生空行"""
        assert _split_output_lines("a\r\nb\r\n") == (["a", "b"], "")
        assert _split_output_lines("a\r") == (["a"], "")

    def test_split_output_lines_drops_blank_lines_keeps_leading_space(self):
        """空行丢弃；uv 的『 + pkg==ver』前导空格有语义，保留"""
        assert _split_output_lines("\n\n + six==1.0\n\n") == ([" + six==1.0"], "")

    # --- A2: 心跳文案 ---

    def test_format_heartbeat_rounds_down(self):
        assert _format_heartbeat(45.4) == "│  …仍在进行（已 45s）"
        assert _format_heartbeat(0) == "│  …仍在进行（已 0s）"

    # --- A3: 失败摘要取最后一个非空行 ---

    def test_error_summary_from_output(self):
        assert _error_summary_from_output("Resolved 1\nerror: x\n", "boom") == "error: x"
        assert _error_summary_from_output("a\nb", "boom") == "b"
        assert _error_summary_from_output("\n  \n", "boom") == "boom"
        assert _error_summary_from_output("", "") == ""

    # --- A4: 命令展示串 ---

    def test_format_upgrade_command_posix(self):
        with patch("jfox.cli.sys.platform", "linux"):
            assert _format_upgrade_command(["uv", "tool", "upgrade", "jfox-cli"]) == (
                "uv tool upgrade jfox-cli"
            )
            assert _format_upgrade_command(["a b"]) == "'a b'"

    def test_format_upgrade_command_windows(self):
        with patch("jfox.cli.sys.platform", "win32"):
            assert _format_upgrade_command(["a b", "c"]) == '"a b" c'
```

- [ ] **Step 2: 运行测试确认失败**

Run: `uv run --extra dev pytest tests/unit/test_update.py -k "TestStreamingUpgrade" -q`
Expected: ImportError（`cannot import name '_error_summary_from_output'`）

- [ ] **Step 3: 最小实现**

`jfox/cli.py` import 块（L3-15）改为下面这样（新增 `codecs` / `queue` / `threading` / `time` 四个标准库 import，`typing` 增加 `Callable`）：

```python
import codecs
import json
import logging
import os
import queue
import re
import shlex
import shutil
import site
import subprocess
import sys
import threading
import time
import warnings
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
```

在 `_build_upgrade_command` 函数之后、`_run_upgrade` 之前新增：

```python
# update 流式输出的常量（设计见 docs/superpowers/specs/2026-12-08-self-update-stream-output-design.md）
_UPGRADE_STREAM_PREFIX = "│ "  # 子进程每行的展示前缀
_UPGRADE_IDLE_INTERVAL = 10.0  # 空闲多久打一次心跳（秒）
_UPGRADE_POLL_INTERVAL = 0.5  # 主循环从队列取数据的单次等待上限（秒）
_UPGRADE_READ_CHUNK = 4096  # reader 线程每次读取的字节数
_UPGRADE_SENTINEL = None  # reader 线程结束标记（队列里出现 None 即结束）


def _split_output_lines(buffer: str) -> Tuple[List[str], str]:
    """把一段子进程输出按 \\n / \\r 切成完整行，返回 (lines, remainder)。

    末尾未结束的残片留给下一次拼接；空行丢弃（\\r\\n 不会产生空行）。
    """
    parts: List[str] = []
    start = 0
    for i, ch in enumerate(buffer):
        if ch in "\r\n":
            part = buffer[start:i]
            if part.strip():
                parts.append(part)
            start = i + 1
    return parts, buffer[start:]


def _format_heartbeat(elapsed_seconds: float) -> str:
    """心跳行：空闲超过阈值时打印，带自升级开始起的总耗时（秒，向下取整）"""
    return f"{_UPGRADE_STREAM_PREFIX} …仍在进行（已 {int(elapsed_seconds)}s）"


def _error_summary_from_output(text: str, fallback: str) -> str:
    """取输出最后一个非空行作为失败摘要；没有则用 fallback"""
    for line in reversed(text.splitlines()):
        if line.strip():
            return line.strip()
    return fallback


def _format_upgrade_command(command: List[str]) -> str:
    """按平台生成可展示 / 可手动执行的命令字符串"""
    if sys.platform == "win32":
        return subprocess.list2cmdline(command)
    return shlex.join(command)
```

`_update_impl` 内把：

```python
    command = _build_upgrade_command(method)
    if command:
        # 按平台生成可展示/可手动执行的命令字符串
        if sys.platform == "win32":
            command_str = subprocess.list2cmdline(command)
        else:
            command_str = shlex.join(command)
    else:
        command_str = None
```

替换为：

```python
    command = _build_upgrade_command(method)
    # 按平台生成可展示/可手动执行的命令字符串
    command_str = _format_upgrade_command(command) if command else None
```

- [ ] **Step 4: 运行测试确认通过**

Run: `uv run --extra dev pytest tests/unit/test_update.py -k "TestStreamingUpgrade" -q`
Expected: 8 passed

Run: `uv run --extra dev pytest tests/unit/test_update.py -q`
Expected: 全部通过（回归：`_update_impl` 行为不变）

- [ ] **Step 5: Commit**

```bash
git -C /home/elling/work/git-repo/jfox/.pi/worktrees/issue-637-update-stream-output add jfox/cli.py tests/unit/test_update.py
git -C /home/elling/work/git-repo/jfox/.pi/worktrees/issue-637-update-stream-output commit -m "refactor(update): extract streaming helpers for upgrade output (#637)"
```

---

### Task 2: `_pump_upgrade_output` 主循环（A7 / A11 / A12 / A16 + Review Focus 1/2/5）

**Files:**

- Modify: `jfox/cli.py`（Task 1 新增函数之后、`_run_upgrade` 之前）
- Test: `tests/unit/test_update.py`（`TestStreamingUpgrade` 内追加；文件顶部追加 import 与 helper）

**Interfaces:**

- Consumes: `_UPGRADE_SENTINEL`、`_UPGRADE_POLL_INTERVAL`、`_split_output_lines`（Task 1）
- Produces:
  - `_kill_upgrade_process(proc: subprocess.Popen) -> None`
  - `_pump_upgrade_output(source, proc, *, command: List[str], emit: Callable[[str], None], heartbeat: Optional[Callable[[float], None]], idle_interval: float, poll_interval: float, timeout: float, start: float, clock: Callable[[], float] = time.monotonic) -> str` —— 返回累积全文；超时抛 `subprocess.TimeoutExpired(command, timeout, output=全文)`；非零退出抛 `subprocess.CalledProcessError(returncode, command, output=全文, stderr=全文)`；其他异常路径先 kill 再重抛。`source` 只需 `get(timeout=float)`（`queue.Queue` 协议），`proc` 只需 `kill()` / `wait(timeout=None)`

- [ ] **Step 1: 写失败测试**

`tests/unit/test_update.py` 顶部 import 追加 `import io`、`import queue`（放在 `import json` 之后、`import re` 之前，按字母序）与 `import pytest`（放在 `import subprocess` 之后）；`from unittest.mock import patch` 改为 `from unittest.mock import PropertyMock, patch`；`from jfox.cli import (...)` 列表追加 `_UPGRADE_SENTINEL`（放在最前）与 `_pump_upgrade_output`（按字母序插在 `_path_has_contiguous_parts` 之后、`_run_upgrade` 之前）。

在 `runner = CliRunner()` 之前新增 helper：

```python
_EMPTY = object()  # _ScriptedSource 的事件：抛 queue.Empty


class _ScriptedSource:
    """queue.Queue 协议的最小替身：按脚本依次抛 Empty 或返回数据，记录每次 get 的 timeout"""

    def __init__(self, events):
        self._events = list(events)
        self.timeouts = []

    def get(self, timeout=None):
        self.timeouts.append(timeout)
        event = self._events.pop(0)
        if event is _EMPTY:
            raise queue.Empty
        return event


class _FakeProc:
    """subprocess.Popen 的最小替身：只实现 kill / wait，可脚本化 wait 超时"""

    def __init__(self, wait_times_out_before_kill: bool = False):
        self.killed = 0
        self.wait_timeouts = []
        self._wait_times_out_before_kill = wait_times_out_before_kill

    def kill(self):
        self.killed += 1

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if self._wait_times_out_before_kill and self.killed == 0 and timeout is not None:
            raise subprocess.TimeoutExpired(["fake"], timeout)
        return 0


def _clock(*values):
    """按序返回预设时刻的 clock；超出范围重复最后一个值"""
    it = iter(values)
    last = values[-1]
    return lambda: next(it, last)
```

`TestStreamingUpgrade` 内追加：

```python
    # --- A7: 心跳触发条件 ---

    def test_pump_heartbeat_only_after_idle_interval(self):
        """空闲 ≥ idle_interval 才打心跳，且打印后重新计时"""
        source = _ScriptedSource([_EMPTY] * 5 + [_UPGRADE_SENTINEL])
        proc = _FakeProc()
        beats = []
        emitted = []
        out = _pump_upgrade_output(
            source,
            proc,
            command=["uv"],
            emit=emitted.append,
            heartbeat=lambda elapsed: beats.append(elapsed),
            idle_interval=10.0,
            poll_interval=0.5,
            timeout=300.0,
            start=0.0,
            clock=_clock(0, 9, 10, 15, 20, 20, 20),
        )
        assert out == ""
        assert beats == [10.0, 20.0]
        assert emitted == []
        assert proc.killed == 0
        assert proc.wait_timeouts == [280.0]

    def test_pump_no_heartbeat_without_callback(self):
        source = _ScriptedSource([_EMPTY] * 3 + [_UPGRADE_SENTINEL])
        proc = _FakeProc()
        out = _pump_upgrade_output(
            source,
            proc,
            command=["uv"],
            emit=lambda _l: None,
            heartbeat=None,
            idle_interval=10.0,
            poll_interval=0.5,
            timeout=300.0,
            start=0.0,
            clock=_clock(0, 11, 22, 33, 33),
        )
        assert out == ""
        assert proc.killed == 0

    def test_pump_heartbeat_reset_after_output(self):
        """有新输出时重新计时：0s 一行输出后，10s 处才第一次心跳"""
        source = _ScriptedSource(["hello\n", _EMPTY, _EMPTY, _UPGRADE_SENTINEL])
        beats = []
        _pump_upgrade_output(
            source,
            _FakeProc(),
            command=["uv"],
            emit=lambda _l: None,
            heartbeat=beats.append,
            idle_interval=10.0,
            poll_interval=0.5,
            timeout=300.0,
            start=0.0,
            clock=_clock(5, 14, 15, 15, 15),
        )
        assert beats == [15.0]

    # --- A11: 超时止损 ---

    def test_pump_timeout_kills_proc(self):
        """timeout=0：第一轮即超时，kill 一次并抛 TimeoutExpired"""
        source = _ScriptedSource([_EMPTY])
        proc = _FakeProc()
        with pytest.raises(subprocess.TimeoutExpired) as excinfo:
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=lambda _l: None,
                heartbeat=None,
                idle_interval=10.0,
                poll_interval=0.0,
                timeout=0.0,
                start=0.0,
                clock=_clock(0),
            )
        assert excinfo.value.timeout == 0.0
        assert excinfo.value.output == ""
        assert proc.killed == 1

    def test_pump_timeout_keeps_partial_output(self):
        source = _ScriptedSource(["partial out\n"])
        proc = _FakeProc()
        emitted = []
        with pytest.raises(subprocess.TimeoutExpired) as excinfo:
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=emitted.append,
                heartbeat=None,
                idle_interval=10.0,
                poll_interval=0.5,
                timeout=5.0,
                start=0.0,
                clock=_clock(0, 6),
            )
        assert emitted == ["partial out"]
        assert excinfo.value.output == "partial out\n"
        assert proc.killed == 1

    def test_pump_deadline_checked_even_when_output_never_idles(self):
        """子进程持续输出、从不空闲：deadline 仍须生效（Review Focus 1）"""
        source = _ScriptedSource(["a\n", "b\n", "c\n"])
        proc = _FakeProc()
        with pytest.raises(subprocess.TimeoutExpired):
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=lambda _l: None,
                heartbeat=None,
                idle_interval=10.0,
                poll_interval=0.5,
                timeout=5.0,
                start=0.0,
                clock=_clock(0, 3, 5, 6),
            )
        assert proc.killed == 1

    # --- A16: reader 提前哨兵、子进程仍存活 ---

    def test_pump_early_sentinel_waits_with_deadline_then_kills(self):
        """哨兵先到、子进程还活着：用剩余 deadline 等它，等不到就 kill（A16）"""
        source = _ScriptedSource([_UPGRADE_SENTINEL])
        proc = _FakeProc(wait_times_out_before_kill=True)
        with pytest.raises(subprocess.TimeoutExpired) as excinfo:
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=lambda _l: None,
                heartbeat=None,
                idle_interval=10.0,
                poll_interval=0.5,
                timeout=10.0,
                start=0.0,
                clock=_clock(0, 0),
            )
        assert excinfo.value.output == ""
        assert proc.killed == 1
        assert proc.wait_timeouts == [10.0, None]

    # --- A12: 异常路径不留孤儿 ---

    def test_pump_kills_proc_when_emit_raises(self):
        source = _ScriptedSource(["boom\n"])
        proc = _FakeProc()

        def _explode(_line):
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=_explode,
                heartbeat=None,
                idle_interval=10.0,
                poll_interval=0.5,
                timeout=300.0,
                start=0.0,
                clock=_clock(0),
            )
        assert proc.killed == 1

    def test_pump_kills_proc_when_heartbeat_raises(self):
        """心跳回调抛异常（Ctrl+C 落在心跳打印上）：子进程被 kill（Review Focus 5）"""
        source = _ScriptedSource([_EMPTY])
        proc = _FakeProc()

        def _explode(_elapsed):
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=lambda _l: None,
                heartbeat=_explode,
                idle_interval=0.0,
                poll_interval=0.5,
                timeout=300.0,
                start=0.0,
                clock=_clock(0),
            )
        assert proc.killed == 1

    # --- 非零退出码（A6 的 pump 层）与残片 flush（Review Focus 2）---

    def test_pump_raises_called_process_error_on_nonzero(self):
        source = _ScriptedSource(["Resolved 1\nerror: boom\n", _UPGRADE_SENTINEL])
        proc = _FakeProc()
        proc.wait = lambda timeout=None: 2  # noqa: E731 — 非零退出码
        emitted = []
        with pytest.raises(subprocess.CalledProcessError) as excinfo:
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=emitted.append,
                heartbeat=None,
                idle_interval=10.0,
                poll_interval=0.5,
                timeout=300.0,
                start=0.0,
                clock=_clock(0, 0, 0),
            )
        assert excinfo.value.returncode == 2
        assert excinfo.value.output == "Resolved 1\nerror: boom\n"
        assert excinfo.value.stderr == "Resolved 1\nerror: boom\n"
        assert emitted == ["Resolved 1", "error: boom"]
        assert proc.killed == 0

    def test_pump_flushes_carry_after_sentinel(self):
        """最后一行没有换行就结束：残片在哨兵后 flush 一次，不丢也不重复"""
        source = _ScriptedSource(["par", "tial", _UPGRADE_SENTINEL])
        emitted = []
        out = _pump_upgrade_output(
            source,
            _FakeProc(),
            command=["uv"],
            emit=emitted.append,
            heartbeat=None,
            idle_interval=10.0,
            poll_interval=0.5,
            timeout=300.0,
            start=0.0,
            clock=_clock(0, 0, 0, 0),
        )
        assert emitted == ["partial"]
        assert out == "partial"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `uv run --extra dev pytest tests/unit/test_update.py -k "pump" -q`
Expected: ImportError（`cannot import name '_pump_upgrade_output'`）

- [ ] **Step 3: 最小实现**

`jfox/cli.py` 在 `_format_upgrade_command` 之后、`_run_upgrade` 之前新增：

```python
def _kill_upgrade_process(proc: subprocess.Popen) -> None:
    """超时 / 异常路径清理子进程。kill 对已退出进程是静默 no-op，可无条件调用。"""
    proc.kill()
    proc.wait()


def _pump_upgrade_output(
    source: "queue.Queue[Optional[str]]",
    proc: subprocess.Popen,
    *,
    command: List[str],
    emit: Callable[[str], None],
    heartbeat: Optional[Callable[[float], None]],
    idle_interval: float,
    poll_interval: float,
    timeout: float,
    start: float,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """消费 reader 线程放入队列的文本块：切行转发、空闲心跳、超时止损。

    source 只需 queue.Queue 的 get(timeout=...) 协议，proc 只需 kill() / wait(timeout=...)，
    两者都可注入替身，单测不启动真实子进程。返回累积的子进程全文。

    - 每轮循环先查 deadline：子进程持续输出、从不空闲时超时也必须生效。
    - reader 结束（哨兵）后用剩余 deadline 等子进程退出：reader 若异常提前退出，
      子进程仍在跑，没有这层兜底就会无限阻塞。
    - 超时 / 非零退出各自抛 TimeoutExpired / CalledProcessError（已 kill 的不重复 kill）；
      其余异常（KeyboardInterrupt、emit / heartbeat 抛错）先 kill 再重抛。
    """
    deadline = start + timeout
    carry = ""
    chunks: List[str] = []
    last_output = start
    try:
        while True:
            now = clock()
            if now >= deadline:
                _kill_upgrade_process(proc)
                raise subprocess.TimeoutExpired(command, timeout, output="".join(chunks))
            try:
                item = source.get(timeout=min(poll_interval, deadline - now))
            except queue.Empty:
                if heartbeat is not None and now - last_output >= idle_interval:
                    heartbeat(now - start)
                    last_output = now
                continue
            if item is _UPGRADE_SENTINEL:
                break
            if item:
                chunks.append(item)
                last_output = now
                lines, carry = _split_output_lines(carry + item)
                for line in lines:
                    emit(line)
        if carry.strip():
            emit(carry)
        remaining = max(0.0, deadline - clock())
        try:
            returncode = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            _kill_upgrade_process(proc)
            raise subprocess.TimeoutExpired(command, timeout, output="".join(chunks))
        if returncode != 0:
            raise subprocess.CalledProcessError(
                returncode, command, output="".join(chunks), stderr="".join(chunks)
            )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        raise
    except BaseException:
        _kill_upgrade_process(proc)
        raise
    return "".join(chunks)
```

- [ ] **Step 4: 运行测试确认通过**

Run: `uv run --extra dev pytest tests/unit/test_update.py -k "pump" -q`
Expected: 10 passed

Run: `uv run --extra dev pytest tests/unit/test_update.py -q`
Expected: 全部通过

- [ ] **Step 5: Commit**

```bash
git -C /home/elling/work/git-repo/jfox/.pi/worktrees/issue-637-update-stream-output add jfox/cli.py tests/unit/test_update.py
git -C /home/elling/work/git-repo/jfox/.pi/worktrees/issue-637-update-stream-output commit -m "feat(update): add pump loop for streaming upgrade output (#637)"
```

---

### Task 3: `_run_upgrade` 流式模式（A5 / A6 / A15 + Review Focus 4）

**Files:**

- Modify: `jfox/cli.py`（`_run_upgrade` 扩签名）
- Test: `tests/unit/test_update.py`（`TestStreamingUpgrade` 追加；顶部追加 `_FakePopen`、`_ChunkedRawIO`）

**Interfaces:**

- Consumes: `_pump_upgrade_output`、`_UPGRADE_*` 常量（Task 1/2）
- Produces: `_run_upgrade(command: List[str], *, stream: bool = False, emit: Optional[Callable[[str], None]] = None, heartbeat: Optional[Callable[[float], None]] = None, idle_interval: float = _UPGRADE_IDLE_INTERVAL, timeout: float = 300.0) -> dict`，返回 `{"stdout": str, "stderr": str}`；流式模式 `stderr=""`、`stdout` 为合并流全文

- [ ] **Step 1: 写失败测试**

`tests/unit/test_update.py` 顶部 helper 区（`_clock` 之后）追加：

```python
class _ChunkedRawIO(io.RawIOBase):
    """每次 readinto 最多给 chunk_size 字节，用来模拟 read1 跨 chunk 的多字节字符边界"""

    def __init__(self, data: bytes, chunk_size: int):
        self._data = data
        self._pos = 0
        self._chunk = chunk_size

    def readable(self):
        return True

    def readinto(self, b):
        if self._pos >= len(self._data):
            return 0
        n = min(self._chunk, len(b), len(self._data) - self._pos)
        b[:n] = self._data[self._pos : self._pos + n]
        self._pos += n
        return n


class _FakePopen:
    """subprocess.Popen 的替身：stdout 是真实 BufferedReader，read1 / EOF 行为与真管道一致"""

    def __init__(self, data: bytes, returncode: int = 0, raw=None):
        self.stdout = io.BufferedReader(raw) if raw is not None else io.BufferedReader(io.BytesIO(data))
        self.stdin = None
        self.killed = 0
        self._returncode = returncode

    def kill(self):
        self.killed += 1

    def wait(self, timeout=None):
        return self._returncode
```

`from jfox.cli import (...)` 列表无需再动（`_UPGRADE_SENTINEL` 已在 Task 2 加入）。

`TestStreamingUpgrade` 追加：

```python
    # --- A5: 流式路径按序即时 emit ---

    def test_stream_emits_lines_in_order_before_return(self):
        order = []
        fake = _FakePopen(b"Resolved 1\nInstalled 1\n")
        with patch("jfox.cli.subprocess.Popen", return_value=fake) as mock_popen:
            result = _run_upgrade(
                ["uv", "tool", "upgrade", "jfox-cli"],
                stream=True,
                emit=lambda line: order.append(("emit", line)),
            )
        order.append(("return", None))
        kwargs = mock_popen.call_args.kwargs
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stdout"] == subprocess.PIPE
        assert kwargs["stderr"] == subprocess.STDOUT
        assert "text" not in kwargs  # 二进制管道，解码由 reader 线程的增量解码器负责
        assert order == [("emit", "Resolved 1"), ("emit", "Installed 1"), ("return", None)]
        assert result == {"stdout": "Resolved 1\nInstalled 1\n", "stderr": ""}
        assert fake.killed == 0

    def test_stream_without_emit_silently_accumulates(self):
        """emit=None 时静默累积，不丢内容"""
        fake = _FakePopen(b"quiet\n")
        with patch("jfox.cli.subprocess.Popen", return_value=fake):
            result = _run_upgrade(["uv"], stream=True)
        assert result == {"stdout": "quiet\n", "stderr": ""}

    # --- A6: 非零退出码 ---

    def test_stream_nonzero_exit_raises_with_output(self):
        fake = _FakePopen(b"Resolved 1\nerror: boom\n", returncode=2)
        emitted = []
        with patch("jfox.cli.subprocess.Popen", return_value=fake):
            with pytest.raises(subprocess.CalledProcessError) as excinfo:
                _run_upgrade(["uv"], stream=True, emit=emitted.append)
        assert excinfo.value.returncode == 2
        assert excinfo.value.output == "Resolved 1\nerror: boom\n"
        assert excinfo.value.stderr == "Resolved 1\nerror: boom\n"
        assert excinfo.value.cmd == ["uv"]
        assert emitted == ["Resolved 1", "error: boom"]
        assert fake.killed == 0  # 正常退出路径不 kill

    # --- A15: 跨 chunk 边界的多字节字符不被切碎 ---

    def test_stream_multibyte_across_chunks_stays_intact(self):
        """每个 UTF-8 字符 3 字节、read1 每次只给 2 字节：增量解码器保证不切碎"""
        raw = _ChunkedRawIO("中文输出\n".encode("utf-8"), chunk_size=2)
        fake = _FakePopen(b"", raw=raw)
        emitted = []
        with patch("jfox.cli.subprocess.Popen", return_value=fake):
            result = _run_upgrade(["uv"], stream=True, emit=emitted.append)
        assert emitted == ["中文输出"]
        assert result["stdout"] == "中文输出\n"
        assert "\ufffd" not in result["stdout"]

    # --- Review Focus 4: 非 UTF-8 字节不抛异常 ---

    def test_stream_replaces_invalid_bytes(self):
        fake = _FakePopen(b"\xff\xfebad bytes\nok\n")
        emitted = []
        with patch("jfox.cli.subprocess.Popen", return_value=fake):
            result = _run_upgrade(["uv"], stream=True, emit=emitted.append)
        assert emitted[0] == "\ufffd\ufffdbad bytes"
        assert emitted[1] == "ok"
        assert result["stdout"] == "\ufffd\ufffdbad bytes\nok\n"

    # --- 回归：非流式路径不受影响 ---

    def test_non_stream_path_unchanged(self):
        """stream=False 仍走 subprocess.run(capture_output=True)，stdout / stderr 分离"""
        mock_result = type(
            "obj", (object,), {"stdout": "out\n", "stderr": "err\n"}
        )()
        with patch("jfox.cli.subprocess.run", return_value=mock_result) as mock_run:
            with patch("jfox.cli.subprocess.Popen") as mock_popen:
                result = _run_upgrade(["uv"])
        assert result == {"stdout": "out", "stderr": "err"}
        assert mock_run.call_args.kwargs["capture_output"] is True
        mock_popen.assert_not_called()
```

- [ ] **Step 2: 运行测试确认失败**

Run: `uv run --extra dev pytest tests/unit/test_update.py -k "stream and not pump" -q`
Expected: `test_stream_emits_lines_in_order_before_return` 等 4 个失败（`TypeError: unexpected keyword argument 'stream'`）；`test_non_stream_path_unchanged` 通过。

- [ ] **Step 3: 最小实现**

`jfox/cli.py` 把 `_run_upgrade` 整体替换为：

```python
def _run_upgrade(
    command: List[str],
    *,
    stream: bool = False,
    emit: Optional[Callable[[str], None]] = None,
    heartbeat: Optional[Callable[[float], None]] = None,
    idle_interval: float = _UPGRADE_IDLE_INTERVAL,
    timeout: float = 300.0,
) -> dict:
    """执行升级命令并分别返回标准输出与错误输出。

    stream=False：缓冲模式（json 路径），行为与历史一致。
    stream=True：二进制管道合并 stdout/stderr（uv 的进度全在 stderr），reader 线程
    read1 + 增量 UTF-8 解码后逐块入队，主线程边收边转发（emit），空闲超阈值打心跳，
    超时 kill。返回 stdout=合并全文、stderr=""。
    """
    if not stream:
        result = subprocess.run(
            command,
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,  # 避免子进程等待交互输入而挂住
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return {
            "stdout": (result.stdout or "").strip(),
            "stderr": (result.stderr or "").strip(),
        }

    sink: Callable[[str], None] = emit if emit is not None else (lambda _line: None)
    proc = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    chunks: "queue.Queue[Optional[str]]" = queue.Queue()
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def _reader() -> None:
        """读子进程字节流并增量解码入队；任何异常都经 finally 放哨兵，主线程靠 wait deadline 兜底"""
        try:
            assert proc.stdout is not None
            while True:
                raw = proc.stdout.read1(_UPGRADE_READ_CHUNK)
                if not raw:
                    break
                text = decoder.decode(raw)
                if text:
                    chunks.put(text)
            tail = decoder.decode(b"", final=True)
            if tail:
                chunks.put(tail)
        except Exception as e:  # noqa: BLE001 — reader 不能把异常泄到线程 excepthook 污染 stderr
            logger.warning("jfox update 升级输出的 reader 线程提前结束: %s", e)
        finally:
            chunks.put(_UPGRADE_SENTINEL)

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    output = _pump_upgrade_output(
        chunks,
        proc,
        command=command,
        emit=sink,
        heartbeat=heartbeat,
        idle_interval=idle_interval,
        poll_interval=_UPGRADE_POLL_INTERVAL,
        timeout=timeout,
        start=time.monotonic(),
    )
    reader.join(timeout=1.0)
    return {"stdout": output, "stderr": ""}
```

- [ ] **Step 4: 运行测试确认通过**

Run: `uv run --extra dev pytest tests/unit/test_update.py -k "TestStreamingUpgrade" -q`
Expected: 全部通过（Task 1/2 的 18 个 + 本 task 的 6 个）

Run: `uv run --extra dev pytest tests/unit/test_update.py -q`
Expected: 全部通过

- [ ] **Step 5: 真实子进程手动冒烟（不入测试）**

Run:

```bash
uv run --extra dev python -c "
from jfox.cli import _run_upgrade
print(_run_upgrade(['bash', '-c', 'echo step-1; sleep 0.3; printf \\'step-2\\\\rstep-3\\\\n\\'; sleep 0.3; echo done'], stream=True, emit=print))
"
```

Expected: 终端依次出现 `step-1`、`step-2`、`step-3`、`done`（各在前一行之后约 0.3s），最后一行是 `{'stdout': 'step-1\\nstep-2\\rstep-3\\ndone\\n', 'stderr': ''}`。

- [ ] **Step 6: Commit**

```bash
git -C /home/elling/work/git-repo/jfox/.pi/worktrees/issue-637-update-stream-output add jfox/cli.py tests/unit/test_update.py
git -C /home/elling/work/git-repo/jfox/.pi/worktrees/issue-637-update-stream-output commit -m "feat(update): stream upgrade output via reader thread with incremental decoding (#637)"
```

---

### Task 4: `_update_impl` / `update()` 接线（A8 / A9 / A10）

**Files:**

- Modify: `jfox/cli.py`（`_update_impl` 扩签名 + 失败摘要；`update()` 选择流式、构造 emit/heartbeat、table 分支不回放）
- Test: `tests/unit/test_update.py`（改写 `test_table_output_shows_stderr_separely`；新增 class `TestStreamingUpgradeIntegration`；顶部追加 `from rich.console import Console`）

**Interfaces:**

- Consumes: `_run_upgrade(..., stream=, emit=, heartbeat=)`（Task 3）、`_format_upgrade_command`、`_error_summary_from_output`、`_format_heartbeat`、`_UPGRADE_STREAM_PREFIX`（Task 1）
- Produces: `_update_impl(*, stream: bool = False, emit: Optional[Callable[[str], None]] = None, heartbeat: Optional[Callable[[float], None]] = None) -> dict`（键集合不变）

- [ ] **Step 1: 写失败测试**

`tests/unit/test_update.py`：`from typer.testing import CliRunner` 之后追加 `from rich.console import Console`。

把 `TestUpdateCommand.test_table_output_shows_stderr_separately` 整个方法替换为：

```python
    def test_table_output_streams_lines_with_prefix_and_no_replay(self):
        """table 模式走流式：『执行:』在流式行之前且只出现一次；行带前缀；不回放；markup 不解析（A8）"""
        def fake_run_upgrade(command, *, stream=None, emit=None, heartbeat=None, **kwargs):
            emit("Upgraded")
            emit("warning: old metadata")
            emit("[red]not-a-tag[/red]")
            return {"stdout": "Upgraded", "stderr": ""}

        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch("jfox.cli._run_upgrade", side_effect=fake_run_upgrade):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = runner.invoke(app, ["update"])
                        assert result.exit_code == 0
                        out = _strip_ansi(result.output)
                        exec_line = "执行: uv tool upgrade jfox-cli"
                        assert out.count(exec_line) == 1
                        assert out.index(exec_line) < out.index(f"{_UPGRADE_STREAM_PREFIX}Upgraded")
                        assert out.count("Upgraded") == 1
                        assert f"{_UPGRADE_STREAM_PREFIX}warning: old metadata" in out
                        assert "1.0.0 → 1.1.0" in out
                        # markup=False：方括号标签原样出现在原始输出里，没被 Rich 吃掉
                        assert "[red]not-a-tag[/red]" in result.output
```

文件末尾新增：

```python
class TestStreamingUpgradeIntegration:
    """update 命令接线：流式 / 非流式路径选择与心跳开关（A9 / A10）"""

    def test_json_output_uses_buffered_path(self):
        """--json 走缓冲路径：stream=False，不传 emit / heartbeat（A9）"""
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch(
                    "jfox.cli._run_upgrade", return_value={"stdout": "Upgraded", "stderr": ""}
                ) as mock_run:
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = runner.invoke(app, ["update", "--json"])
                        assert result.exit_code == 0
                        assert json.loads(result.output)["success"] is True
                        kwargs = mock_run.call_args.kwargs
                        assert kwargs["stream"] is False
                        assert kwargs["emit"] is None
                        assert kwargs["heartbeat"] is None

    def test_table_output_passes_emit_and_heartbeat_to_run_upgrade(self):
        seen = {}

        def fake_run_upgrade(command, *, stream=None, emit=None, heartbeat=None, **kwargs):
            seen["stream"] = stream
            seen["emit"] = emit
            seen["heartbeat"] = heartbeat
            return {"stdout": "Upgraded", "stderr": ""}

        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch("jfox.cli._run_upgrade", side_effect=fake_run_upgrade):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        runner.invoke(app, ["update"])
                        assert seen["stream"] is True
                        assert callable(seen["emit"])

    def test_heartbeat_only_when_terminal(self):
        """非 TTY（CliRunner / 重定向 / CI）heartbeat=None；TTY 时为可调用（A10）"""
        seen = []

        def fake_run_upgrade(command, *, stream=None, emit=None, heartbeat=None, **kwargs):
            seen.append(heartbeat)
            return {"stdout": "Upgraded", "stderr": ""}

        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch("jfox.cli._run_upgrade", side_effect=fake_run_upgrade):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        runner.invoke(app, ["update"])
                        with patch.object(
                            Console, "is_terminal", new_callable=PropertyMock, return_value=True
                        ):
                            runner.invoke(app, ["update"])
        assert seen[0] is None
        assert callable(seen[1])

    def test_table_failure_in_stream_mode_prints_summary_once(self):
        """流式失败：error 取合并流最后一行，『执行:』与『请手动执行』各一次，不重复回放"""
        error = subprocess.CalledProcessError(
            1, ["uv", "tool", "upgrade", "jfox-cli"], output="Resolved 1\nerror: network\n",
            stderr="Resolved 1\nerror: network\n",
        )
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch("jfox.cli._run_upgrade", side_effect=error):
                    result = runner.invoke(app, ["update"])
                    assert result.exit_code == 1
                    out = _strip_ansi(result.output)
                    assert "升级失败: error: network" in out
                    assert out.count("执行: uv tool upgrade jfox-cli") == 2  # 流式前 + 请手动执行
                    assert "Resolved 1" not in out  # 合并流不在收尾回放

    def test_dev_mode_not_streamed(self):
        with patch("jfox.cli._detect_install_method", return_value="dev"):
            with patch("jfox.__version__", "1.0.0"):
                result = runner.invoke(app, ["update"])
                assert result.exit_code == 0
                assert "正在升级" not in result.output
                assert "开发模式" in result.output
```

- [ ] **Step 2: 运行测试确认失败**

Run: `uv run --extra dev pytest tests/unit/test_update.py -k "TestStreamingUpgradeIntegration or streams_lines" -q`
Expected: 失败——`test_json_output_uses_buffered_path` 的 `kwargs["stream"]` KeyError；`streams_lines` 断言 `Upgraded` 出现 0 次（还在回放路径）。

- [ ] **Step 3: 最小实现**

`jfox/cli.py` `_update_impl` 签名与透传：

```python
def _update_impl(
    *,
    stream: bool = False,
    emit: Optional[Callable[[str], None]] = None,
    heartbeat: Optional[Callable[[float], None]] = None,
) -> dict:
    """update 命令的内部实现"""
```

其 `try` 块改为：

```python
    try:
        upgrade_result = _run_upgrade(  # type: ignore[arg-type]
            command, stream=stream, emit=emit, heartbeat=heartbeat
        )
```

其 `except` 块里的 `"error": stderr or str(e),` 改为：

```python
            "error": _error_summary_from_output(stderr, str(e)),
```

`update()` 命令体（从 `# table 模式：升级前打印进度提示` 到 `result = _update_impl()`）替换为：

```python
        # table 模式：升级前打印进度提示，并流式透传子进程输出（设计见
        # docs/superpowers/specs/2026-12-08-self-update-stream-output-design.md）。
        # json 模式保持缓冲路径，stdout 只能有单一合法 JSON。
        method = _detect_install_method()
        stream = output_format == "table" and method != "dev"
        emit: Optional[Callable[[str], None]] = None
        heartbeat: Optional[Callable[[float], None]] = None
        if stream:
            console.print(
                "[bold green]正在升级 jfox...[/bold green] "
                "可能需要 1-3 分钟（取决于网络速度），请耐心等待"
            )
            command = _build_upgrade_command(method)
            if command:
                console.print(f"执行: {_format_upgrade_command(command)}", markup=False)

            def _emit(line: str, _prefix: str = _UPGRADE_STREAM_PREFIX) -> None:
                # markup=False / highlight=False：uv / pip 输出里的 [notice] 等不能被 Rich 当标签；
                # soft_wrap=True：长行不按 80 列折行，日志重定向时可读
                console.print(f"{_prefix}{line}", markup=False, highlight=False, soft_wrap=True)

            def _heartbeat(elapsed: float) -> None:
                console.print(_format_heartbeat(elapsed), markup=False, highlight=False)

            emit = _emit
            # 心跳只在 TTY 打：重定向 / CI 的日志里不要噪声
            heartbeat = _heartbeat if console.is_terminal else None

        result = _update_impl(stream=stream, emit=emit, heartbeat=heartbeat)
```

`tests/unit/test_update.py` 的 `from jfox.cli import (...)` 列表追加 `_UPGRADE_STREAM_PREFIX`（放在 `_UPGRADE_SENTINEL` 之后）。

table 分支（`else:` 内，从 `console.print(f"执行: {result['command']}")` 到 stderr 回放）替换为：

```python
            else:
                if not stream:
                    # 缓冲路径（仅 --format table 且 mock 场景）才回放；流式模式已逐行打印过
                    console.print(f"执行: {result['command']}")
                    if result.get("output"):
                        console.print(result["output"].rstrip(), markup=False)
                    if result.get("stderr"):
                        console.print(result["stderr"].rstrip(), markup=False)
                if result["success"]:
```

- [ ] **Step 4: 运行测试确认通过**

Run: `uv run --extra dev pytest tests/unit/test_update.py -k "TestStreamingUpgradeIntegration or streams_lines or TestUpdateCommand" -q`
Expected: 全部通过

Run: `uv run --extra dev pytest tests/unit/test_update.py -q`
Expected: 全部通过

- [ ] **Step 5: Commit**

```bash
git -C /home/elling/work/git-repo/jfox/.pi/worktrees/issue-637-update-stream-output add jfox/cli.py tests/unit/test_update.py
git -C /home/elling/work/git-repo/jfox/.pi/worktrees/issue-637-update-stream-output commit -m "feat(update): stream upgrade output in table mode with idle heartbeat (#637)"
```

---

### Task 5: 回归、lint、实现备注（A13 / A14）

**Files:**

- Modify: `docs/superpowers/specs/2026-12-08-self-update-stream-output-design.md`（末尾追加「## 实现备注」）

**Interfaces:**

- Consumes: Task 1–4 全部。
- Produces: 可合并的分支。

- [ ] **Step 1: 全文件回归（A13）**

Run: `uv run --extra dev pytest tests/unit/test_update.py -q`
Expected: 全部通过，无 skip 新增。

- [ ] **Step 2: lint（A14）**

Run: `uv run --extra dev ruff check jfox/cli.py tests/unit/test_update.py && uv run --extra dev black --check jfox/cli.py tests/unit/test_update.py`
Expected: `All checks passed!` / `2 files would be left unchanged.`（black 若报 would reformat，先 `black jfox/cli.py tests/unit/test_update.py` 再重跑 Step 1）

- [ ] **Step 3: 相邻模块快速回归**

Run: `uv run --extra dev pytest tests/unit -m "not embedding and not slow" -q -x`
Expected: 通过（不涉及 embedding 的单元测试全绿；确认 `cli.py` 改动没有波及其他命令）。

- [ ] **Step 4: 实现备注写进 spec**

`docs/superpowers/specs/2026-12-08-self-update-stream-output-design.md` 末尾追加：

```markdown

## 实现备注

- **CHANGELOG 不在本 PR 手改**：仓内 CHANGELOG 由发版 bump（jfox-release 技能）从 `last_tag..HEAD` 的 commit 历史生成，功能 PR 在两次 bump 之间不改 CHANGELOG（证据：`git log a4bcee2..d2575ed -- CHANGELOG.md` 只有 bump 自身）。因此 §7 第一条落地为：PR 标题 / squash commit 用 `fix(update): …` 前缀，让生成器正确归入 Fixes。
- **deadline 每轮检查**：实现把「now ≥ deadline → kill → TimeoutExpired」放在 pump 每轮循环顶部，而不只在空闲分支——子进程持续输出、从不空闲时超时同样生效（计划 Review Focus 1，测试 `test_pump_deadline_checked_even_when_output_never_idles`）。
- **A16 的构造**：因 deadline 在循环顶部检查，`timeout=0` 会在读到哨兵前就超时；测试改用 `timeout=10` + 假 `wait(timeout)` 抛 `TimeoutExpired`，真正走到「哨兵后带 deadline 等 → 超时 kill」分支，语义与 §5 A16 一致。
- **README / cli-reference 不动**：`README.md:256` 只在命令表里列出 `jfox update`；`docs/cli-reference.md:1433` 段只列参数，均无「升级结束后显示输出」类描述，§7 第二条条件不命中。
```

Run: `npx --yes markdownlint-cli2 "docs/superpowers/specs/2026-12-08-self-update-stream-output-design.md" "docs/superpowers/plans/2026-12-08-jfox-update-stream-output.md"`
Expected: 0 issues

- [ ] **Step 5: Commit**

```bash
git -C /home/elling/work/git-repo/jfox/.pi/worktrees/issue-637-update-stream-output add docs/superpowers/specs/2026-12-08-self-update-stream-output-design.md
git -C /home/elling/work/git-repo/jfox/.pi/worktrees/issue-637-update-stream-output commit -m "docs(spec): record changelog practice and deadline placement for #637"
```

---

## 验收对账表（plan task ↔ spec 验收 ID）

| 验收 ID | 归属 task | 测试 / 命令 |
|---|---|---|
| A1 | Task 1 | `test_split_output_lines_*`（3 个） |
| A2 | Task 1 | `test_format_heartbeat_rounds_down` |
| A3 | Task 1 | `test_error_summary_from_output` |
| A4 | Task 1 | `test_format_upgrade_command_posix` / `_windows` |
| A5 | Task 3 | `test_stream_emits_lines_in_order_before_return`、`test_stream_without_emit_silently_accumulates` |
| A6 | Task 3（pump 层 Task 2） | `test_stream_nonzero_exit_raises_with_output`、`test_pump_raises_called_process_error_on_nonzero` |
| A7 | Task 2 | `test_pump_heartbeat_only_after_idle_interval`、`test_pump_no_heartbeat_without_callback`、`test_pump_heartbeat_reset_after_output` |
| A8 | Task 4 | `test_table_output_streams_lines_with_prefix_and_no_replay` |
| A9 | Task 4 | `test_json_output_uses_buffered_path` + 既有 3 个 json 用例 |
| A10 | Task 4 | `test_heartbeat_only_when_terminal` |
| A11 | Task 2 | `test_pump_timeout_kills_proc`、`test_pump_timeout_keeps_partial_output`、`test_pump_deadline_checked_even_when_output_never_idles` |
| A12 | Task 2 | `test_pump_kills_proc_when_emit_raises`、`test_pump_kills_proc_when_heartbeat_raises` |
| A13 | Task 5 | `uv run --extra dev pytest tests/unit/test_update.py -q` |
| A14 | Task 5 | ruff + black --check |
| A15 | Task 3 | `test_stream_multibyte_across_chunks_stays_intact` |
| A16 | Task 2 | `test_pump_early_sentinel_waits_with_deadline_then_kills` |
| U1–U4 | 无 task（用户实测） | 合并发版后由用户执行；开 PR 前标 `pending` |
