"""Daemon 后台定时自动升级循环（#747）。

对齐 `git_sync/loop.py` 范式：
- `async def auto_upgrade_loop(stop_event)`：按 `tick_seconds` 唤醒，经 `run_in_executor`
  运行同步 `run_auto_upgrade_tick`，每轮间隙用 `stop_event.wait` 可中断睡眠；
- 每轮 reload 全局配置，遵守 `BackupCoordinator.is_running()` 静默守卫；
- 重启前先持久化 `pending_verify_version`，重启后自动核验新版本落地，失败版本拉入冷却防环。
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from .. import __version__ as _JFOX_VERSION
from ..backup.manager import BackupCoordinator
from ..daemon.systemd import query_systemd_unit, resolve_managed_by
from ..global_config import GlobalConfigManager, get_global_config_manager
from .state import (
    AutoUpgradeState,
    acquire_upgrade_lock,
    default_auto_upgrade_dir,
    load_auto_upgrade_state,
    update_auto_upgrade_state,
)
from .upgrader import UpgradeExecutionResult, execute_package_upgrade, trigger_detached_restart
from .version import (
    fetch_pypi_metadata,
    is_check_due,
    is_in_cooldown,
    is_newer_version,
    is_version_at_least,
    is_version_blocked,
    prune_expired_blocks,
    select_latest_pypi_version,
)

logger = logging.getLogger(__name__)


def reconcile_post_restart_verification(
    state: AutoUpgradeState,
    current_version: str,
    now_iso: str,
) -> Optional[str]:
    """核验上一次自动重启或用户手动重启后的版本是否成功落地。

    Returns:
        无待核验/待清理版本时返回 None；否则返回本次核验结果动作（`"upgraded"` 或 `"restart_verify_failed"`）。
    """
    pending = state.pending_verify_version
    if pending:
        state.pending_verify_version = None
        if is_version_at_least(current_version, pending):
            state.last_action = "upgraded"
            state.last_ok = True
            state.last_error = None
            state.pending_restart_version = None
            state.consecutive_failures = 0
            state.blocked_versions.pop(pending, None)
            return "upgraded"

        state.last_action = "restart_verify_failed"
        state.last_ok = False
        state.last_error = (
            f"自动重启后当前运行版本 ({current_version}) 仍低于目标版本 ({pending})，"
            "已加入冷却防止循环重启"
        )
        state.consecutive_failures += 1
        state.blocked_versions[pending] = now_iso
        return "restart_verify_failed"

    # 非 systemd 或重启失败路径下，用户手动重启至目标版本后清除 pending_restart_version
    pending_manual = state.pending_restart_version
    if pending_manual and is_version_at_least(current_version, pending_manual):
        state.pending_restart_version = None
        if state.last_action in ("upgraded_pending_restart", "restart_failed"):
            state.last_action = "upgraded"
            state.last_ok = True
            state.last_error = None
            state.consecutive_failures = 0
            state.blocked_versions.pop(pending_manual, None)
        return "upgraded"

    return None


def build_auto_upgrade_status_payload(
    *,
    gm: Optional[GlobalConfigManager] = None,
    state_dir: Optional[Path] = None,
    task_running: Optional[bool] = None,
    current_version: Optional[str] = None,
) -> Dict[str, Any]:
    """组装 `GET /auto_upgrade/status` 与 `jfox daemon status` 共用的只读状态视图。"""
    mgr = gm if gm is not None else get_global_config_manager()
    mgr.reload()
    cfg = mgr.get_auto_upgrade_config()
    resolved_dir = Path(state_dir) if state_dir is not None else default_auto_upgrade_dir()
    state = load_auto_upgrade_state(resolved_dir)
    ver = current_version if current_version is not None else _JFOX_VERSION
    # 只读展示兜底：用户已手动重启到目标版本且尚未跑下一轮 tick 时，不继续展示过时的 pending_restart_version
    effective_pending_restart = state.pending_restart_version
    if effective_pending_restart and is_version_at_least(ver, effective_pending_restart):
        effective_pending_restart = None

    return {
        "enabled": cfg.enabled,
        "interval_hours": cfg.interval_hours,
        "tick_seconds": cfg.tick_seconds,
        "auto_restart": cfg.auto_restart,
        "allow_prerelease": cfg.allow_prerelease,
        "failure_cooldown_hours": cfg.failure_cooldown_hours,
        "max_consecutive_failures": cfg.max_consecutive_failures,
        "task_running": task_running,
        "current_version": ver,
        "last_check_at": state.last_check_at,
        "last_remote_version": state.last_remote_version,
        "last_action": state.last_action,
        "last_ok": state.last_ok,
        "last_error": state.last_error,
        "last_upgraded_from": state.last_upgraded_from,
        "last_upgraded_to": state.last_upgraded_to,
        "last_upgraded_at": state.last_upgraded_at,
        "pending_restart_version": effective_pending_restart,
        "pending_verify_version": state.pending_verify_version,
        "consecutive_failures": state.consecutive_failures,
        "blocked_versions": dict(state.blocked_versions),
    }


def _default_detect_install_method() -> str:
    from ..cli import _detect_install_method

    return _detect_install_method()


def _default_resolve_managed_by() -> str:
    try:
        unit_info = query_systemd_unit()
        return resolve_managed_by(os.getpid(), unit_info)
    except Exception:  # noqa: BLE001
        return "process"


def run_auto_upgrade_tick(
    stop_event: Optional[threading.Event] = None,
    *,
    gm: Optional[GlobalConfigManager] = None,
    state_dir: Optional[Path] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
    current_version: Optional[str] = None,
    detect_install_method_fn: Optional[Callable[[], str]] = None,
    fetch_pypi_fn: Optional[Callable[..., Mapping[str, Any]]] = None,
    execute_upgrade_fn: Optional[Callable[..., UpgradeExecutionResult]] = None,
    resolve_managed_by_fn: Optional[Callable[[], str]] = None,
    trigger_restart_fn: Optional[Callable[[str], Tuple[bool, str]]] = None,
    backup_running_fn: Optional[Callable[[], bool]] = None,
) -> str:
    """在 executor 线程中同步执行一轮自动升级检测与安全升级/重启。"""
    mgr = gm if gm is not None else get_global_config_manager()
    mgr.reload()
    cfg = mgr.get_auto_upgrade_config()

    resolved_dir = Path(state_dir) if state_dir is not None else default_auto_upgrade_dir()
    now_dt = now_fn() if now_fn is not None else datetime.now()
    now_iso = now_dt.isoformat()
    running_ver = current_version if current_version is not None else _JFOX_VERSION

    # 0. 先完成上一次自动重启或手动重启后的落地核验（不依赖 enabled 或检查周期）
    pre_state = load_auto_upgrade_state(resolved_dir)
    needs_reconcile = bool(pre_state.pending_verify_version) or bool(
        pre_state.pending_restart_version
        and is_version_at_least(running_ver, pre_state.pending_restart_version)
    )
    if needs_reconcile:
        verify_outcome: Dict[str, Optional[str]] = {"action": None}

        def _do_verify(st: AutoUpgradeState) -> None:
            verify_outcome["action"] = reconcile_post_restart_verification(st, running_ver, now_iso)

        pre_state = update_auto_upgrade_state(_do_verify, state_dir=resolved_dir)
        if verify_outcome["action"] == "upgraded":
            logger.info("auto-upgrade: 重启后版本核验成功，当前运行版本 %s", running_ver)
        elif verify_outcome["action"] == "restart_verify_failed":
            logger.warning("auto-upgrade: %s", pre_state.last_error)

    if not cfg.enabled:
        return "auto-upgrade 已禁用，跳过"

    is_backup_running = (
        backup_running_fn if backup_running_fn is not None else BackupCoordinator.is_running
    )
    if is_backup_running():
        return "backup 进行中，跳过本轮 auto-upgrade"

    if stop_event is not None and stop_event.is_set():
        return "收到停止信号，跳过"

    if not is_check_due(pre_state.last_check_at, cfg.interval_hours, now_dt):
        return "未到检查周期，跳过"

    with acquire_upgrade_lock(resolved_dir) as acquired:
        if not acquired:
            return "已有升级任务在运行，跳过"

        state = load_auto_upgrade_state(resolved_dir)
        active_blocks = prune_expired_blocks(
            state.blocked_versions, cfg.failure_cooldown_hours, now_dt
        )
        # 连续失败达到熔断上限且上次检查仍在冷却窗口内，跳过升级防风暴
        if state.consecutive_failures >= cfg.max_consecutive_failures and is_in_cooldown(
            state.last_check_at, cfg.failure_cooldown_hours, now_dt
        ):
            return f"连续失败 {state.consecutive_failures} 次，冷却中（{cfg.failure_cooldown_hours}h），跳过"

        detect_method = (
            detect_install_method_fn
            if detect_install_method_fn is not None
            else _default_detect_install_method
        )
        method = detect_method()
        if method == "dev":

            def _mark_dev(st: AutoUpgradeState) -> None:
                st.last_check_at = now_iso
                st.last_action = "skipped_dev"
                st.last_ok = True
                st.last_error = None
                st.blocked_versions = active_blocks

            update_auto_upgrade_state(_mark_dev, state_dir=resolved_dir)
            return "检测到 dev 开发模式，跳过自动升级"

        fetcher = fetch_pypi_fn if fetch_pypi_fn is not None else fetch_pypi_metadata
        try:
            payload = fetcher(index_base_url=cfg.pypi_index_url)
            remote_ver = select_latest_pypi_version(payload, allow_prerelease=cfg.allow_prerelease)
        except Exception as exc:  # noqa: BLE001 — 网络/解析异常绝不拖垮 daemon
            err_msg = f"PyPI 版本探测失败: {exc}"
            logger.warning("auto-upgrade: %s", err_msg)

            def _mark_check_err(st: AutoUpgradeState) -> None:
                st.last_check_at = now_iso
                st.last_action = "check_failed"
                st.last_ok = False
                st.last_error = err_msg
                st.consecutive_failures += 1
                st.blocked_versions = active_blocks

            update_auto_upgrade_state(_mark_check_err, state_dir=resolved_dir)
            return err_msg

        if not remote_ver or not is_newer_version(running_ver, remote_ver):

            def _mark_up_to_date(st: AutoUpgradeState) -> None:
                st.last_check_at = now_iso
                st.last_remote_version = remote_ver
                st.last_action = "up_to_date"
                st.last_ok = True
                st.last_error = None
                st.consecutive_failures = 0
                st.blocked_versions = active_blocks
                if st.pending_restart_version and is_version_at_least(
                    running_ver, st.pending_restart_version
                ):
                    st.pending_restart_version = None

            update_auto_upgrade_state(_mark_up_to_date, state_dir=resolved_dir)
            return f"当前已是最新版本 ({running_ver} / remote={remote_ver})，跳过"

        # 非 systemd 场景下此前已成功升级到该版本，正等用户重启，无需重复重装
        if state.pending_restart_version and is_version_at_least(
            state.pending_restart_version, remote_ver
        ):

            def _keep_pending(st: AutoUpgradeState) -> None:
                st.last_check_at = now_iso
                st.last_remote_version = remote_ver
                st.blocked_versions = active_blocks

            update_auto_upgrade_state(_keep_pending, state_dir=resolved_dir)
            return f"已升级至 {state.pending_restart_version}，等待手动重启，跳过"

        if is_version_blocked(remote_ver, active_blocks, cfg.failure_cooldown_hours, now_dt):

            def _mark_blocked(st: AutoUpgradeState) -> None:
                st.last_check_at = now_iso
                st.last_remote_version = remote_ver
                st.last_action = "skipped_blocked_version"
                st.blocked_versions = active_blocks

            update_auto_upgrade_state(_mark_blocked, state_dir=resolved_dir)
            return f"版本 {remote_ver} 处于失败冷却期，跳过"

        if is_backup_running() or (stop_event is not None and stop_event.is_set()):
            return "备份开始或收到停止信号，延后升级"

        upgrader = execute_upgrade_fn if execute_upgrade_fn is not None else execute_package_upgrade
        logger.info(
            "auto-upgrade: 发现新版本 %s -> %s (method=%s)，开始后台升级",
            running_ver,
            remote_ver,
            method,
        )
        res = upgrader(
            method,
            previous_version=running_ver,
            target_version=remote_ver,
            pypi_index_url=cfg.pypi_index_url,
            timeout=float(cfg.upgrade_timeout_seconds),
        )
        if not res.ok:
            logger.warning("auto-upgrade: 升级至 %s 失败: %s", remote_ver, res.error)

            def _mark_upg_fail(st: AutoUpgradeState) -> None:
                st.last_check_at = now_iso
                st.last_remote_version = remote_ver
                st.last_action = "upgrade_failed"
                st.last_ok = False
                st.last_error = res.error
                st.consecutive_failures += 1
                blocks = dict(active_blocks)
                blocks[remote_ver] = now_iso
                st.blocked_versions = blocks

            update_auto_upgrade_state(_mark_upg_fail, state_dir=resolved_dir)
            return f"升级失败 ({remote_ver}): {res.error}"

        # 升级核验通过：若升级期间收到 daemon 关停信号，不再额外触发重启，直接记录待重启后优雅退出
        stopping_now = stop_event is not None and stop_event.is_set()
        managed_resolver = (
            resolve_managed_by_fn
            if resolve_managed_by_fn is not None
            else _default_resolve_managed_by
        )
        managed_by = managed_resolver()
        if not stopping_now and cfg.auto_restart and managed_by.startswith("systemd:"):
            unit_name = managed_by.split(":", 1)[1]

            def _mark_restarting(st: AutoUpgradeState) -> None:
                st.last_check_at = now_iso
                st.last_remote_version = remote_ver
                st.last_action = "restarting"
                st.last_ok = True
                st.last_error = None
                st.last_upgraded_from = running_ver
                st.last_upgraded_to = res.installed_version
                st.last_upgraded_at = now_iso
                st.pending_restart_version = None
                st.pending_verify_version = res.installed_version
                st.blocked_versions = active_blocks

            update_auto_upgrade_state(_mark_restarting, state_dir=resolved_dir)

            restarter = (
                trigger_restart_fn if trigger_restart_fn is not None else trigger_detached_restart
            )
            ok, err = restarter(unit_name)
            if ok:
                logger.info(
                    "auto-upgrade: 已升级至 %s，已触发脱钩重启 systemd 服务 %s",
                    res.installed_version,
                    unit_name,
                )
                return f"upgraded {running_ver} -> {res.installed_version}, restarting {unit_name}"

            logger.error("auto-upgrade: 触发 systemd 服务 %s 脱钩重启失败: %s", unit_name, err)

            def _mark_restart_fail(st: AutoUpgradeState) -> None:
                st.last_action = "restart_failed"
                st.last_ok = False
                st.last_error = f"升级已落盘至 {res.installed_version}，但触发重启失败: {err}"
                st.pending_verify_version = None
                st.pending_restart_version = res.installed_version
                st.consecutive_failures += 1

            update_auto_upgrade_state(_mark_restart_fail, state_dir=resolved_dir)
            return f"restart_failed ({unit_name}): {err}"

        def _mark_pending_restart(st: AutoUpgradeState) -> None:
            st.last_check_at = now_iso
            st.last_remote_version = remote_ver
            st.last_action = "upgraded_pending_restart"
            st.last_ok = True
            st.last_error = None
            st.last_upgraded_from = running_ver
            st.last_upgraded_to = res.installed_version
            st.last_upgraded_at = now_iso
            st.pending_restart_version = res.installed_version
            st.pending_verify_version = None
            st.consecutive_failures = 0
            st.blocked_versions = active_blocks

        update_auto_upgrade_state(_mark_pending_restart, state_dir=resolved_dir)
        logger.info(
            "auto-upgrade: 已升级至 %s（当前托管方式=%s, auto_restart=%s），请执行 `jfox daemon restart` 生效",
            res.installed_version,
            managed_by,
            cfg.auto_restart,
        )
        return f"已升级至 {res.installed_version}，待重启生效"


async def auto_upgrade_loop(stop_event: threading.Event) -> None:
    """Daemon 后台定时自动升级循环主体；`stop_event.set()` 后快速协作退出。"""
    logger.info("auto-upgrade 后台循环已启动")
    loop = asyncio.get_running_loop()

    # 启动后短暂延迟，让 daemon 完成模型加载与检索池初始化
    try:
        await loop.run_in_executor(None, lambda: stop_event.wait(timeout=15))
    except RuntimeError as exc:
        logger.warning("auto-upgrade 启动延迟等待异常: %s", exc)
    if stop_event.is_set():
        logger.info("auto-upgrade 后台循环：启动延迟期间收到停止信号，退出")
        return

    while not stop_event.is_set():
        gm = get_global_config_manager()
        try:
            gm.reload()
            tick_sec = gm.get_auto_upgrade_config().tick_seconds
        except Exception as exc:  # noqa: BLE001
            logger.warning("auto-upgrade 读取配置异常，使用默认 tick=300s: %s", exc)
            tick_sec = 300

        try:
            msg = await loop.run_in_executor(None, run_auto_upgrade_tick, stop_event)
            if "跳过" in msg:
                logger.debug("auto-upgrade tick: %s", msg)
            else:
                logger.info("auto-upgrade tick: %s", msg)
        except Exception as exc:  # noqa: BLE001
            logger.exception("auto-upgrade tick 异常: %s", exc)

        try:
            was_set = await loop.run_in_executor(None, lambda: stop_event.wait(timeout=tick_sec))
            if was_set:
                break
        except RuntimeError:
            break

    logger.info("auto-upgrade 后台循环已退出")
