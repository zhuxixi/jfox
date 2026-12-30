"""
Linux user-level systemd 服务自动感知与委托辅助模块（#744）。

将环境变量解析、systemctl show 输出解析与委托/托管方式决策拆分为纯函数，
仅保留 query_systemd_unit / run_systemctl_action 两个薄 subprocess 边界，
确保在非 Linux 或未配置 systemd 的机器上零误伤且可完整单元测试。
"""

import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Mapping, Optional, Tuple

from . import DEFAULT_HOST, DEFAULT_PORT

logger = logging.getLogger(__name__)

DEFAULT_SYSTEMD_UNIT = "jfox-daemon.service"
ENV_NO_SYSTEMD = "JFOX_DAEMON_NO_SYSTEMD"
ENV_SYSTEMD_SERVICE = "JFOX_SYSTEMD_SERVICE"

_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
_ENABLED_UNIT_FILE_STATES = frozenset({"enabled", "enabled-runtime"})
ACTIVE_SYSTEMD_STATES = frozenset({"active", "activating", "reloading"})
_ALLOWED_ACTIONS = frozenset({"start", "stop", "restart"})
_SHOW_PROPERTIES = "LoadState,UnitFileState,ActiveState,MainPID,ExecStart"

_ARGV_RE = re.compile(r"argv\[\]=(.*?)(?:\s+;\s+[a-zA-Z_]+(?:\[\])?=|\s*\}\s*$|$)")
_INVALID_UNIT_CHARS_RE = re.compile(r"[\s/\\\x00]")


@dataclass(frozen=True)
class SystemdUnitInfo:
    """从 `systemctl --user show` 解析得到的 unit 只读快照。"""

    unit: str
    load_state: str
    unit_file_state: str
    active_state: str
    main_pid: int
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT


def is_systemd_disabled_by_env(env: Optional[Mapping[str, str]] = None) -> bool:
    """是否通过 JFOX_DAEMON_NO_SYSTEMD 显式禁用了 systemd 委托。"""
    source = os.environ if env is None else env
    raw = source.get(ENV_NO_SYSTEMD, "")
    return raw.strip().lower() in _TRUTHY_VALUES


def resolve_systemd_unit_name(env: Optional[Mapping[str, str]] = None) -> str:
    """解析目标 systemd unit 名称（支持 JFOX_SYSTEMD_SERVICE 覆盖）。"""
    source = os.environ if env is None else env
    raw = source.get(ENV_SYSTEMD_SERVICE, "").strip()
    if not raw or raw.startswith("-") or _INVALID_UNIT_CHARS_RE.search(raw):
        return DEFAULT_SYSTEMD_UNIT
    if "." not in raw:
        return f"{raw}.service"
    return raw


def _parse_port_value(raw: str) -> Optional[int]:
    """将端口字符串解析为合法端口号（1-65535），非法时返回 None。"""
    try:
        port = int(raw.strip())
    except (ValueError, AttributeError):
        return None
    if 1 <= port <= 65535:
        return port
    return None


def parse_exec_start_host_port(
    exec_start: str,
    default_host: str = DEFAULT_HOST,
    default_port: int = DEFAULT_PORT,
) -> Tuple[str, int]:
    """从 systemctl show 的 ExecStart 字段中提取 --host 与 --port/-p。

    兼容 systemd 标准结构体格式 `{ path=... ; argv[]=... ; ignore_errors=... }`
    及纯命令行字符串；缺失或非法值时安全回落默认地址。
    """
    if not exec_start or not exec_start.strip():
        return default_host, default_port

    match = _ARGV_RE.search(exec_start)
    if match:
        argv_str = match.group(1).strip()
    else:
        argv_str = exec_start.strip().strip("{}").strip()

    if not argv_str:
        return default_host, default_port

    try:
        tokens = shlex.split(argv_str)
    except ValueError:
        tokens = argv_str.split()

    host = default_host
    port = default_port
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if token == "--host" and idx + 1 < len(tokens):
            candidate = tokens[idx + 1].strip()
            if candidate:
                host = candidate
            idx += 2
            continue
        if token.startswith("--host="):
            candidate = token.split("=", 1)[1].strip()
            if candidate:
                host = candidate
            idx += 1
            continue
        if token in ("--port", "-p") and idx + 1 < len(tokens):
            parsed_port = _parse_port_value(tokens[idx + 1])
            if parsed_port is not None:
                port = parsed_port
            idx += 2
            continue
        if token.startswith("--port="):
            parsed_port = _parse_port_value(token.split("=", 1)[1])
            if parsed_port is not None:
                port = parsed_port
            idx += 1
            continue
        if token.startswith("-p="):
            parsed_port = _parse_port_value(token.split("=", 1)[1])
            if parsed_port is not None:
                port = parsed_port
            idx += 1
            continue
        idx += 1

    return host, port


def parse_systemctl_show(unit: str, stdout: str) -> SystemdUnitInfo:
    """解析 `systemctl --user show` 的 Key=Value 输出（免疫属性排序变化）。"""
    props: dict[str, str] = {}
    exec_start = ""
    for line in stdout.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        k = key.strip()
        v = value.strip()
        if k == "ExecStart":
            # 多行 ExecStart 时优先保留包含 jfox.daemon.server 的条目，否则取最后一条非空项
            if v and ("jfox.daemon.server" in v or not exec_start):
                exec_start = v
        else:
            props[k] = v

    raw_pid = props.get("MainPID", "0")
    try:
        main_pid = int(raw_pid)
        if main_pid < 0:
            main_pid = 0
    except ValueError:
        main_pid = 0

    host, port = parse_exec_start_host_port(exec_start)
    return SystemdUnitInfo(
        unit=unit,
        load_state=props.get("LoadState", ""),
        unit_file_state=props.get("UnitFileState", ""),
        active_state=props.get("ActiveState", ""),
        main_pid=main_pid,
        host=host,
        port=port,
    )


def is_systemd_unit_configured(info: Optional[SystemdUnitInfo]) -> bool:
    """判定 unit 是否已加载且处于 enabled 或活动运行态。

    disabled 且 inactive 的 unit 返回 False，确保用户停用服务后 100% 保持原直启行为。
    """
    if info is None or info.load_state != "loaded":
        return False
    return (
        info.unit_file_state in _ENABLED_UNIT_FILE_STATES
        or info.active_state in ACTIVE_SYSTEMD_STATES
    )


def should_delegate_to_systemd(
    info: Optional[SystemdUnitInfo],
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """判定当前操作是否应委托给 Linux systemd 用户服务。"""
    plat = sys.platform if platform is None else platform
    if not plat.startswith("linux"):
        return False
    if is_systemd_disabled_by_env(env):
        return False
    if not is_systemd_unit_configured(info):
        return False
    assert info is not None
    return host == info.host and port == info.port


def resolve_managed_by(
    running_pid: int,
    info: Optional[SystemdUnitInfo],
    *,
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """计算 daemon status 只读托管标识：`"systemd:<unit>"` 或 `"process"`。"""
    plat = sys.platform if platform is None else platform
    if not plat.startswith("linux") or is_systemd_disabled_by_env(env):
        return "process"
    if info is None or info.load_state != "loaded":
        return "process"
    if info.active_state not in ACTIVE_SYSTEMD_STATES:
        return "process"
    if isinstance(running_pid, bool) or not isinstance(running_pid, int) or running_pid <= 0:
        return "process"
    if info.main_pid > 0 and running_pid == info.main_pid:
        return f"systemd:{info.unit}"
    return "process"


def query_systemd_unit(
    unit: Optional[str] = None,
    *,
    timeout: float = 5.0,
) -> Optional[SystemdUnitInfo]:
    """只读探测 Linux systemd 用户服务状态；非 Linux、禁用或不可用时返回 None。"""
    if not sys.platform.startswith("linux"):
        return None
    if is_systemd_disabled_by_env():
        return None

    systemctl = shutil.which("systemctl")
    if not systemctl:
        return None

    target_unit = unit or resolve_systemd_unit_name()
    cmd = [
        systemctl,
        "--user",
        "show",
        target_unit,
        "-p",
        _SHOW_PROPERTIES,
        "--no-pager",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug(f"探测 systemd 服务 {target_unit} 失败，回退进程模式: {e}")
        return None

    if proc.returncode != 0:
        logger.debug(
            f"systemctl --user show {target_unit} 返回非零 ({proc.returncode})，回退进程模式"
        )
        return None

    return parse_systemctl_show(target_unit, proc.stdout)


def run_systemctl_action(
    action: str,
    unit: str,
    *,
    timeout: float = 30.0,
) -> Tuple[bool, str]:
    """执行 `systemctl --user <start|stop|restart> <unit>`，返回 `(ok, error_detail)`。"""
    if action not in _ALLOWED_ACTIONS:
        raise ValueError(f"Unsupported systemctl action: {action!r}")

    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False, "未找到 systemctl 命令"

    cmd = [systemctl, "--user", action, unit]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"systemctl --user {action} {unit} 执行超时（{timeout}s）"
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        return False, detail

    return True, ""
