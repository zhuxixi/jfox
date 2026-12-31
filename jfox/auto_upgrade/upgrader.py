"""包升级命令构造、中立目录执行核验与 systemd 脱钩重启辅助模块（#747）。"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from .version import (
    DEFAULT_PACKAGE_NAME,
    DEFAULT_PYPI_INDEX_URL,
    is_newer_version,
    is_version_at_least,
    sanitize_pypi_index_url,
)

logger = logging.getLogger(__name__)

# 模块级在途升级守卫：daemon 关停时据此延长等待，避免在包管理器写入 tool venv 中途被打断（#747）。
# Linux systemd 启用 auto_upgrade 时建议在 unit 文件中按需调大 TimeoutStopSec（如 180s）。
_upgrade_in_progress_event = threading.Event()


def is_upgrade_in_progress() -> bool:
    """返回当前是否存在正在执行的后台包升级子进程。"""
    return _upgrade_in_progress_event.is_set()


@dataclass(frozen=True)
class UpgradeExecutionResult:
    """单次后台包升级与版本落地核验结果。"""

    ok: bool
    method: str
    previous_version: str
    installed_version: str
    command: Optional[List[str]]
    error: str = ""


def build_auto_upgrade_command(
    method: str,
    *,
    pypi_index_url: str = DEFAULT_PYPI_INDEX_URL,
    base_command: Optional[List[str]] = None,
) -> Optional[List[str]]:
    """根据安装方式构造后台升级命令。

    - dev 模式返回 None（绝不自动升级开发环境）；
    - uv tool 模式追加 `--default-index <pypi>/simple --reinstall-package jfox-cli`，
      绕过国内镜像滞后并仅重装主包 wheel，完整保留 `[embed]` 的大型 torch/CUDA 依赖
      （避免使用 `uv tool upgrade` 不支持的 `--refresh-package`）；
    - pipx / pip 复用 `jfox.cli._build_upgrade_command(method)`。
    """
    if method == "dev":
        return None
    if method == "uv":
        simple_index = f"{sanitize_pypi_index_url(pypi_index_url)}/simple"
        return [
            "uv",
            "tool",
            "upgrade",
            DEFAULT_PACKAGE_NAME,
            "--default-index",
            simple_index,
            "--reinstall-package",
            DEFAULT_PACKAGE_NAME,
        ]
    if base_command is not None:
        return list(base_command)
    from ..cli import _build_upgrade_command

    return _build_upgrade_command(method)


def build_detached_restart_command(
    unit: str,
    *,
    systemd_run_path: Optional[str],
    systemctl_path: Optional[str],
    timestamp_tag: str,
) -> Optional[Tuple[List[str], bool]]:
    """构造 Linux systemd 脱钩重启命令。

    Returns:
        `(cmd, via_systemd_run)`；缺少 systemctl 或 unit 非法时返回 None。
    """
    cleaned_unit = unit.strip()
    if not cleaned_unit or cleaned_unit.startswith("-") or not systemctl_path:
        return None

    if systemd_run_path:
        unit_name = f"jfox-auto-restart-{timestamp_tag}"
        return (
            [
                systemd_run_path,
                "--user",
                "--no-block",
                "--collect",
                f"--unit={unit_name}",
                "--",
                systemctl_path,
                "--user",
                "restart",
                cleaned_unit,
            ],
            True,
        )

    return ([systemctl_path, "--user", "restart", cleaned_unit], False)


def _decode_output_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _tail_error_line(text: str, fallback: str) -> str:
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped
    return fallback


def execute_package_upgrade(
    method: str,
    *,
    previous_version: str,
    target_version: str,
    pypi_index_url: str = DEFAULT_PYPI_INDEX_URL,
    timeout: float = 600.0,
    run_fn: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    get_installed_version_fn: Optional[Callable[[], str]] = None,
) -> UpgradeExecutionResult:
    """在中立临时目录执行包管理器升级并核验新版本已实际落盘。"""
    command = build_auto_upgrade_command(method, pypi_index_url=pypi_index_url)
    if command is None:
        return UpgradeExecutionResult(
            ok=False,
            method=method,
            previous_version=previous_version,
            installed_version=previous_version,
            command=None,
            error=f"不支持的安装方式或开发模式: {method}",
        )

    runner = run_fn if run_fn is not None else subprocess.run
    version_probe = get_installed_version_fn
    if version_probe is None:
        from ..cli import _get_installed_version

        version_probe = _get_installed_version

    temp_dir: Optional[tempfile.TemporaryDirectory] = None
    try:
        temp_dir = tempfile.TemporaryDirectory(prefix="jfox-auto-upgrade-")
        neutral_cwd = temp_dir.name
    except OSError:
        neutral_cwd = str(Path(sys.executable).resolve().parent)

    _upgrade_in_progress_event.set()
    try:
        try:
            proc = runner(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                cwd=neutral_cwd,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            stderr_txt = _decode_output_text(getattr(exc, "stderr", None))
            return UpgradeExecutionResult(
                ok=False,
                method=method,
                previous_version=previous_version,
                installed_version=previous_version,
                command=command,
                error=_tail_error_line(stderr_txt, f"升级命令执行超时（{int(timeout)}s）"),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return UpgradeExecutionResult(
                ok=False,
                method=method,
                previous_version=previous_version,
                installed_version=previous_version,
                command=command,
                error=str(exc),
            )
    finally:
        _upgrade_in_progress_event.clear()
        if temp_dir is not None:
            temp_dir.cleanup()

    if proc.returncode != 0:
        stderr_txt = _decode_output_text(proc.stderr)
        stdout_txt = _decode_output_text(proc.stdout)
        err = _tail_error_line(stderr_txt or stdout_txt, f"升级命令退出码 {proc.returncode}")
        return UpgradeExecutionResult(
            ok=False,
            method=method,
            previous_version=previous_version,
            installed_version=previous_version,
            command=command,
            error=err,
        )

    installed_version = version_probe()
    if (
        not installed_version
        or installed_version == "unknown"
        or not is_newer_version(previous_version, installed_version)
        or not is_version_at_least(installed_version, target_version)
    ):
        return UpgradeExecutionResult(
            ok=False,
            method=method,
            previous_version=previous_version,
            installed_version=installed_version or "unknown",
            command=command,
            error=(
                f"升级命令已返回 0，但落盘版本未达目标 "
                f"(previous={previous_version}, target={target_version}, installed={installed_version})"
            ),
        )

    return UpgradeExecutionResult(
        ok=True,
        method=method,
        previous_version=previous_version,
        installed_version=installed_version,
        command=command,
        error="",
    )


def trigger_detached_restart(
    unit: str,
    *,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
    run_fn: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    popen_fn: Optional[Callable[..., object]] = None,
    timestamp_tag: Optional[str] = None,
) -> Tuple[bool, str]:
    """以脱钩方式触发 `systemctl --user restart <unit>`，避免被自身 cgroup SIGTERM 截断。"""
    resolver = which_fn if which_fn is not None else shutil.which
    systemctl_path = resolver("systemctl")
    systemd_run_path = resolver("systemd-run")
    tag = timestamp_tag if timestamp_tag is not None else str(int(time.time()))

    built = build_detached_restart_command(
        unit,
        systemd_run_path=systemd_run_path,
        systemctl_path=systemctl_path,
        timestamp_tag=tag,
    )
    if built is None:
        return False, f"无法构造重启命令（unit={unit!r}, systemctl={systemctl_path!r}）"

    cmd, via_systemd_run = built
    if via_systemd_run:
        runner = run_fn if run_fn is not None else subprocess.run
        try:
            proc = runner(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=15.0,
            )
            if proc.returncode == 0:
                return True, ""
            detail = _tail_error_line(
                _decode_output_text(proc.stderr) or _decode_output_text(proc.stdout),
                f"systemd-run 退出码 {proc.returncode}",
            )
            logger.warning("systemd-run 触发脱钩重启失败，尝试 Popen 降级: %s", detail)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("systemd-run 执行异常，尝试 Popen 降级: %s", exc)
        # 降级为脱钩 Popen 执行 systemctl --user restart <unit>
        fallback_cmd = [systemctl_path, "--user", "restart", unit.strip()]  # type: ignore[list-item]
    else:
        fallback_cmd = cmd

    spawner = popen_fn if popen_fn is not None else subprocess.Popen
    try:
        spawner(
            fallback_cmd,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True, ""
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
