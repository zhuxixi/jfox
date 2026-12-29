"""Daemon 后台定时同步循环：统筹 Phase 1 发布侧与 Phase 2 消费侧挂载同步（#702）。

镜像 `backup/loop.py` 与 `auto_summary/loop.py` 的结构：
- `async def git_sync_loop(stop_event)`：按 `tick_seconds` 唤醒，使用 `run_in_executor`
  运行同步 `_tick_once`，每轮间隙用 `stop_event.wait` 可中断睡眠；
- 每轮 reload 全局配置，遵守 `BackupCoordinator.is_running()` 备份静默约定；
- 单库 / 单挂载独立 `try/except` 故障隔离，绝不拖垮 daemon 主服务。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..backup.manager import BackupCoordinator
from ..global_config import DEFAULT_KB_PATH, GlobalConfigManager, get_global_config_manager
from .consumer import run_mount_auto_sync, select_auto_sync_mounts
from .publisher import is_interval_due, run_publish_sync
from .state import (
    MountAutoSyncState,
    RepoSyncState,
    default_git_sync_dir,
    load_git_sync_state,
    update_git_sync_state,
)

logger = logging.getLogger(__name__)


def resolve_daemon_embedding_available(
    *,
    has_loaded_fn: Optional[Callable[[], bool]] = None,
    server_mod: Any = None,
) -> bool:
    """判断当前 daemon 进程是否已有可用的已加载 embedding 后端（#755）。

    优先查询规范单例模块 `jfox.embedding_backend.has_loaded_backend()`（不依赖
    `jfox.daemon.server` 与 `__main__` 的模块身份），避免 `python -m jfox.daemon.server`
    产生双模块实例时恒读到 None；若未命中再回退检查 `jfox.daemon.server._backend is not None`
    以兼容直接注入 `server._backend` 的测试或调用方。两路探测各自异常隔离，全失败时
    fail-closed 返回 False。
    """
    try:
        if has_loaded_fn is not None:
            if bool(has_loaded_fn()):
                return True
        else:
            from ..embedding_backend import has_loaded_backend

            if bool(has_loaded_backend()):
                return True
    except Exception:  # noqa: BLE001
        pass

    try:
        srv = server_mod
        if srv is None:
            from ..daemon import server as srv
        return getattr(srv, "_backend", None) is not None
    except Exception:  # noqa: BLE001
        return False


def build_git_sync_status_payload(
    *,
    gm: Optional[GlobalConfigManager] = None,
    state_dir: Optional[Path] = None,
    kb_root: Optional[Path] = None,
    task_running: Optional[bool] = None,
) -> Dict[str, Any]:
    """组装 `GET /git_sync/status` 与 `jfox git-sync status` 共用的结构化状态视图。"""
    mgr = gm if gm is not None else get_global_config_manager()
    mgr.reload()
    cfg = mgr.get_git_sync_config()
    resolved_state_dir = Path(state_dir) if state_dir is not None else default_git_sync_dir()
    resolved_kb_root = kb_root if kb_root is not None else DEFAULT_KB_PATH
    state = load_git_sync_state(resolved_state_dir)

    repos_out: Dict[str, Dict[str, Any]] = {}
    for kb_name, repo_cfg in sorted(cfg.repos.items()):
        st = state.repos.get(kb_name, RepoSyncState())
        repos_out[kb_name] = {
            "enabled": repo_cfg.enabled,
            "interval_minutes": repo_cfg.interval_minutes,
            "debounce_seconds": repo_cfg.debounce_seconds,
            "remote": repo_cfg.remote,
            "branch": repo_cfg.branch,
            "allowed_paths": list(repo_cfg.allowed_paths),
            "max_file_size_mb": repo_cfg.max_file_size_mb,
            "last_sync_at": st.last_sync_at,
            "last_attempt_at": st.last_attempt_at,
            "last_ok": st.last_ok,
            "last_error": st.last_error,
            "error_code": st.error_code,
            "last_commit": st.last_commit,
            "last_action": st.last_action,
            "consecutive_failures": st.consecutive_failures,
        }

    selected_map = {
        entry.name: pull_ov
        for entry, pull_ov in select_auto_sync_mounts(
            mgr.list_knowledge_bases(),
            cfg.mount_sync,
            kb_root=resolved_kb_root,
        )
    }
    mounts_out: Dict[str, Dict[str, Any]] = {}
    readonly_entries = sorted(
        (e for e in mgr.list_knowledge_bases() if e.readonly),
        key=lambda e: e.name,
    )
    for entry in readonly_entries:
        mst = state.mounts.get(entry.name, MountAutoSyncState())
        ov = cfg.mount_sync.overrides.get(entry.name)
        is_selected = cfg.mount_sync.enabled and (entry.name in selected_map)
        mounts_out[entry.name] = {
            "enabled": is_selected,
            "override": ov.to_dict() if ov is not None else None,
            "interval_minutes": cfg.mount_sync.interval_minutes,
            "pull": selected_map.get(entry.name) if is_selected else None,
            "last_sync_at": mst.last_sync_at,
            "last_attempt_at": mst.last_attempt_at,
            "last_ok": mst.last_ok,
            "last_error": mst.last_error,
            "last_commit": mst.last_commit,
            "last_action": mst.last_action,
            "strategy": mst.strategy,
            "added": mst.added,
            "updated": mst.updated,
            "removed": mst.removed,
            "semantic_skipped": mst.semantic_skipped,
            "semantic_pending_count": mst.semantic_pending_count,
            "warnings": list(mst.warnings),
            "consecutive_failures": mst.consecutive_failures,
        }

    return {
        "enabled": cfg.enabled,
        "mount_sync_enabled": cfg.mount_sync.enabled,
        "include_local_mounts": cfg.mount_sync.include_local_mounts,
        "mount_interval_minutes": cfg.mount_sync.interval_minutes,
        "tick_seconds": cfg.tick_seconds,
        "task_running": task_running,
        "repos": repos_out,
        "mounts": mounts_out,
    }


def _record_config_error(
    state_dir: Path, kb_name: str, code: str, message: str, now_iso: str
) -> None:
    def _mutate(st) -> None:
        prev = st.repos.get(kb_name, RepoSyncState())
        prev.last_attempt_at = now_iso
        prev.last_action = "error"
        prev.last_ok = False
        prev.last_error = message
        prev.error_code = code
        prev.consecutive_failures += 1
        st.repos[kb_name] = prev

    try:
        update_git_sync_state(_mutate, state_dir=state_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入配置错误状态失败 (kb=%s): %s", kb_name, exc)


def _tick_once(
    stop_event: Optional[threading.Event] = None,
    *,
    gm: Optional[GlobalConfigManager] = None,
    state_dir: Optional[Path] = None,
    kb_root: Optional[Path] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
    search_holder_mod: Any = None,
    embedding_available: Optional[bool] = None,
) -> str:
    """在 executor 线程中同步执行一轮发布侧 + 消费侧检查与同步，返回简短摘要。"""
    mgr = gm if gm is not None else get_global_config_manager()
    mgr.reload()
    cfg = mgr.get_git_sync_config()

    if not cfg.enabled and not cfg.mount_sync.enabled:
        return "git-sync 已禁用，跳过"

    if BackupCoordinator.is_running():
        return "backup 进行中，跳过本轮 git-sync"

    resolved_state_dir = Path(state_dir) if state_dir is not None else default_git_sync_dir()
    resolved_kb_root = kb_root if kb_root is not None else DEFAULT_KB_PATH
    now_dt = now_fn() if now_fn is not None else datetime.now()
    now_iso = now_dt.isoformat()

    summaries: List[str] = []

    # ------------------------------------------------------------------
    # Phase 1：发布侧本地 Git 托管库自动 commit & push
    # ------------------------------------------------------------------
    if cfg.enabled and cfg.repos:
        state = load_git_sync_state(resolved_state_dir)
        for kb_name, repo_cfg in sorted(cfg.repos.items()):
            if stop_event is not None and stop_event.is_set():
                break
            if BackupCoordinator.is_running():
                summaries.append("backup 开始，中止剩余发布同步")
                break
            if not repo_cfg.enabled:
                continue

            prev = state.repos.get(kb_name)
            # 若上一轮处于 debouncing，每轮 tick 复检以便静默期一到即推送；
            # 其余情况按 interval_minutes 与失败退避门控。
            is_debouncing = prev is not None and prev.last_action == "debouncing"
            if prev is not None and not is_debouncing:
                if not is_interval_due(
                    prev.last_attempt_at,
                    prev.last_ok,
                    repo_cfg.interval_minutes,
                    now_dt,
                ):
                    continue

            entry = mgr.get_kb_entry(kb_name)
            if entry is None:
                _record_config_error(
                    resolved_state_dir,
                    kb_name,
                    "kb_not_found",
                    f"Configured KB '{kb_name}' is not registered",
                    now_iso,
                )
                summaries.append(f"publish[{kb_name}]=error(kb_not_found)")
                continue
            if entry.readonly:
                _record_config_error(
                    resolved_state_dir,
                    kb_name,
                    "kb_readonly",
                    f"Configured KB '{kb_name}' is mounted read-only and cannot be published",
                    now_iso,
                )
                summaries.append(f"publish[{kb_name}]=error(kb_readonly)")
                continue

            try:
                res = run_publish_sync(
                    kb_name,
                    Path(entry.path),
                    repo_cfg,
                    state_dir=resolved_state_dir,
                    ignore_debounce=False,
                    now_fn=now_fn,
                )
                if res.action != "noop":
                    summaries.append(
                        f"publish[{kb_name}]={res.action}"
                        + (f"({res.error_code})" if res.error_code else "")
                    )
            except Exception as exc:  # noqa: BLE001 — 单库故障绝不影响其他库或 daemon
                logger.exception("git_sync publish 异常 (kb=%s): %s", kb_name, exc)
                summaries.append(f"publish[{kb_name}]=exception")

    # ------------------------------------------------------------------
    # Phase 2：消费侧只读挂载库定时增量 mount sync
    # ------------------------------------------------------------------
    if cfg.mount_sync.enabled:
        if search_holder_mod is None:
            from ..daemon import search_holder as search_holder_mod

        if embedding_available is None:
            embedding_available = resolve_daemon_embedding_available()

        state = load_git_sync_state(resolved_state_dir)
        targets = select_auto_sync_mounts(
            mgr.list_knowledge_bases(),
            cfg.mount_sync,
            kb_root=resolved_kb_root,
        )
        for entry, pull_ov in targets:
            if stop_event is not None and stop_event.is_set():
                break
            if BackupCoordinator.is_running():
                summaries.append("backup 开始，中止剩余挂载同步")
                break

            prev_m = state.mounts.get(entry.name)
            if prev_m is not None:
                if not is_interval_due(
                    prev_m.last_attempt_at,
                    prev_m.last_ok,
                    cfg.mount_sync.interval_minutes,
                    now_dt,
                ):
                    continue

            cached_engine = search_holder_mod.get_daemon_search_for_kb(entry.name)
            try:
                mres = run_mount_auto_sync(
                    entry,
                    pull=pull_ov,
                    kb_root=resolved_kb_root,
                    state_dir=resolved_state_dir,
                    cached_engine=cached_engine,
                    embedding_available=embedding_available,
                    on_invalidate=search_holder_mod.invalidate_daemon_search_kb,
                    notify_daemon=False,
                    now_fn=now_fn,
                )
                if (
                    not mres.ok
                    or mres.action == "degraded"
                    or (mres.added + mres.updated + mres.removed + mres.relocated) > 0
                ):
                    detail = ""
                    if mres.ok:
                        detail = f"(+{mres.added}/~{mres.updated}/-{mres.removed}"
                        if mres.semantic_pending_count > 0:
                            detail += f", pending={mres.semantic_pending_count}"
                        detail += ")"
                    summaries.append(f"mount[{entry.name}]={mres.action}{detail}")
            except Exception as exc:  # noqa: BLE001 — 单挂载故障绝不影响其他库或 daemon
                logger.exception("git_sync mount 异常 (mount=%s): %s", entry.name, exc)
                summaries.append(f"mount[{entry.name}]=exception")

    if not summaries:
        return "无到期或无变动任务，跳过"
    return "; ".join(summaries)


async def git_sync_loop(stop_event: threading.Event) -> None:
    """Daemon 后台定时同步循环主体；`stop_event.set()` 后快速协作退出。"""
    logger.info("git-sync 后台循环已启动")
    loop = asyncio.get_running_loop()

    # 启动后短暂延迟，让 daemon 完成模型加载与检索池初始化
    try:
        await loop.run_in_executor(None, lambda: stop_event.wait(timeout=10))
    except RuntimeError as exc:
        logger.warning("git-sync 启动延迟等待异常: %s", exc)
    if stop_event.is_set():
        logger.info("git-sync 后台循环：启动延迟期间收到停止信号，退出")
        return

    while not stop_event.is_set():
        gm = get_global_config_manager()
        try:
            gm.reload()
            tick_sec = gm.get_git_sync_config().tick_seconds
        except Exception as exc:  # noqa: BLE001
            logger.warning("git-sync 读取配置异常，使用默认 tick=60s: %s", exc)
            tick_sec = 60

        try:
            msg = await loop.run_in_executor(None, _tick_once, stop_event)
            if "跳过" in msg:
                logger.debug("git-sync tick: %s", msg)
            else:
                logger.info("git-sync tick: %s", msg)
        except Exception as exc:  # noqa: BLE001
            logger.exception("git-sync tick 异常: %s", exc)

        try:
            was_set = await loop.run_in_executor(None, lambda: stop_event.wait(timeout=tick_sec))
            if was_set:
                break
        except RuntimeError:
            break

    logger.info("git-sync 后台循环已退出")
