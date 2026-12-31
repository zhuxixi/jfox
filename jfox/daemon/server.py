"""
嵌入模型 HTTP 守护进程 - 服务端

常驻后台，加载 sentence-transformers 模型，通过 HTTP API 提供 embedding 编码服务。
入口：python -m jfox.daemon.server --port 18700
"""

import argparse
import asyncio
import logging
import os
import sys
import threading
from contextlib import asynccontextmanager
from typing import List, Literal, Optional

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, model_validator

logger = logging.getLogger(__name__)

# 全局 embedding 后端（模型加载后常驻内存）
_backend = None

# uvicorn Server 实例（用于 graceful shutdown）
_server = None

# auto-summary 后台 task 与停止信号
_auto_summary_task: Optional[asyncio.Task] = None
_auto_summary_stop_event: Optional[threading.Event] = None

# gem-synthesis 后台 task 与停止信号

# backup 后台 task 与停止信号
_backup_task: Optional[asyncio.Task] = None
_backup_stop_event: Optional[threading.Event] = None

# git-sync 后台 task 与停止信号（#702）
_git_sync_task: Optional[asyncio.Task] = None
_git_sync_stop_event: Optional[threading.Event] = None

# auto-upgrade 后台 task 与停止信号（#747）
_auto_upgrade_task: Optional[asyncio.Task] = None
_auto_upgrade_stop_event: Optional[threading.Event] = None

# 启动期一次性恢复任务（共用调度：#594 prompt spool drain + #625 索引巡检修复）
_startup_recovery_task: Optional[asyncio.Task] = None
_startup_recovery_stop_event: Optional[threading.Event] = None


def _load_model() -> None:
    """加载 embedding 模型（#609：与检索栈共享同一个 backend 单例）。

    embedding 加载失败时降级为 None（prompt API / drain 仍可用），
    embedding 相关 endpoint 单独返回 degraded/503——不再 os._exit。
    """
    global _backend
    os.environ["JFOX_DAEMON_PROCESS"] = "1"
    # Linux 上在首次初始化 CUDA 分配器前默认启用可扩展显存段，降低长短批交替引发的碎片（#776）
    if sys.platform.startswith("linux"):
        os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
    from ..embedding_backend import get_backend, reset_backend

    try:
        # 共用 get_backend() 单例：vector_store 检索也走它，否则 daemon 会加载
        # 两份模型——首查多付一次加载（超客户端超时后静默回退），内存翻倍。
        backend = get_backend()
        backend.load()
        _backend = backend
        logger.info(
            f"Daemon: 模型已加载 {_backend.model_name} "
            f"(device={_backend._resolved_device}, dtype={_backend.loaded_dtype}, "
            f"dimension={_backend._resolved_dim})"
        )
    except Exception as e:
        # 不留半初始化的单例，否则常驻检索栈会复用它
        reset_backend()
        _backend = None
        logger.error(f"Daemon: embedding 模型加载失败（降级运行，prompt API 可用）: {e}")


def _maybe_init_search() -> None:
    """安装主默认库的常驻检索引擎（#609 / #534）。

    - 使用 current_kb_name() 统一解析主库注册名，与客户端 RemoteSearchEngine._resolve_kb()
      共享同一键空间，避免注册名与目录名不一致时未命中或双载；
    - 通过 create_search_engine_for_kb(..., shared_singletons=True) 经工厂构造，
      复用全局 VectorStore/BM25Index 单例避免双 PersistentClient，同时显式绑定 cfg；
    - 失败不致命：/search 应答 503，客户端回退本地。
    """
    from ..config import config, current_kb_name
    from ..search_engine import create_search_engine_for_kb
    from . import search_holder

    kb_path = config.base_dir
    kb_name = current_kb_name()

    search_holder.init_daemon_search(
        kb=kb_name,
        engine_factory=lambda: create_search_engine_for_kb(kb_path, shared_singletons=True),
    )


def _maybe_init_fragment_store() -> None:
    """daemon 启动时按配置打开常驻 FragmentStore（热连接，单一写者）；禁用则跳过。"""
    from ..fragment import set_default_store
    from ..fragment.store import FragmentStore
    from ..global_config import get_global_config_manager

    try:
        cfg = get_global_config_manager().get_fragment_capture_config()
        if not cfg.enabled:
            logger.info("Daemon: fragment_capture 未启用，跳过 FragmentStore 初始化")
            set_default_store(None)
            return
        set_default_store(FragmentStore())
        logger.info("Daemon: FragmentStore 已初始化")
    except Exception as e:
        logger.exception("Daemon: 初始化 FragmentStore 失败（碎片采集不可用）: %s", e)
        set_default_store(None)


def _maybe_close_fragment_store() -> None:
    """daemon 关闭时释放 store 连接，确保全局引用被清空"""
    from ..fragment import set_default_store
    from ..fragment.service import get_default_store

    try:
        try:
            store = get_default_store()
            if store is not None:
                store.close()
        finally:
            set_default_store(None)
    except Exception as e:
        logger.warning("Daemon: 关闭 FragmentStore 时异常: %s", e)


def _maybe_start_auto_summary() -> None:
    """如果用户启用了 auto-summary，启动后台循环 task"""
    global _auto_summary_task, _auto_summary_stop_event
    try:
        from ..auto_summary.loop import auto_summary_loop
        from ..global_config import get_global_config_manager

        cfg = get_global_config_manager().get_auto_summary_config()
        if not cfg.enabled:
            logger.info("Daemon: auto-summary 未启用（config.auto_summary.enabled=false）")
            return

        _auto_summary_stop_event = threading.Event()
        _auto_summary_task = asyncio.create_task(auto_summary_loop(_auto_summary_stop_event))
        logger.info(
            "Daemon: auto-summary 后台循环已启动 (interval=%dm, idle_threshold=%dm)",
            cfg.interval_minutes,
            cfg.idle_threshold_minutes,
        )
    except Exception as e:
        logger.exception("Daemon: 启动 auto-summary 后台循环失败: %s", e)


async def _maybe_stop_auto_summary() -> None:
    """关闭 auto-summary 后台循环（lifespan shutdown 阶段调用）"""
    global _auto_summary_task, _auto_summary_stop_event
    if _auto_summary_stop_event is not None:
        _auto_summary_stop_event.set()
    if _auto_summary_task is not None:
        try:
            # stop_event 已 set，_run_claude 会在 ~1s 内终止子进程
            await asyncio.wait_for(_auto_summary_task, timeout=10)
        except asyncio.TimeoutError:
            logger.warning("Daemon: auto-summary task 10s 内未退出，取消之")
            _auto_summary_task.cancel()
            try:
                await asyncio.gather(_auto_summary_task, return_exceptions=True)
            except Exception as inner:
                logger.warning("Daemon: 等待 auto-summary 取消时异常: %s", inner)
        except Exception as e:
            logger.warning("Daemon: 等待 auto-summary 退出时异常: %s", e)
            _auto_summary_task.cancel()
            try:
                await asyncio.gather(_auto_summary_task, return_exceptions=True)
            except Exception:
                pass
    _auto_summary_task = None
    _auto_summary_stop_event = None


def _maybe_start_backup() -> None:
    """如果用户启用了 backup，启动后台循环 task"""
    global _backup_task, _backup_stop_event
    try:
        from ..backup.loop import backup_loop
        from ..global_config import get_global_config_manager

        cfg = get_global_config_manager().get_backup_config()
        if not cfg.enabled:
            logger.info("Daemon: backup 未启用（config.backup.enabled=false）")
            return
        _backup_stop_event = threading.Event()
        _backup_task = asyncio.create_task(backup_loop(_backup_stop_event))
        logger.info(
            "Daemon: backup 后台循环已启动 (schedule=%s, retain=%d)",
            cfg.schedule_time,
            cfg.retain,
        )
    except Exception as e:
        logger.exception("Daemon: 启动 backup 后台循环失败: %s", e)


async def _maybe_stop_backup() -> None:
    """关闭 backup 后台循环（lifespan shutdown 阶段调用）"""
    global _backup_task, _backup_stop_event
    if _backup_stop_event is not None:
        _backup_stop_event.set()
    if _backup_task is not None:
        try:
            await asyncio.wait_for(_backup_task, timeout=15)
        except asyncio.TimeoutError:
            logger.warning("Daemon: backup task 15s 内未退出，取消之")
            _backup_task.cancel()
            await asyncio.gather(_backup_task, return_exceptions=True)
        except Exception as e:
            logger.warning("Daemon: 等待 backup 退出时异常: %s", e)
            _backup_task.cancel()
            try:
                await asyncio.gather(_backup_task, return_exceptions=True)
            except Exception:
                pass
    _backup_task = None
    _backup_stop_event = None


def _maybe_start_git_sync() -> None:
    """如果用户启用了发布侧或挂载侧定时同步，启动 git-sync 后台循环 task（#702）。"""
    global _git_sync_task, _git_sync_stop_event
    try:
        from ..git_sync.loop import git_sync_loop
        from ..global_config import get_global_config_manager

        cfg = get_global_config_manager().get_git_sync_config()
        if not cfg.enabled and not cfg.mount_sync.enabled:
            logger.info("Daemon: git-sync 未启用（publish 与 mount_sync 均关闭）")
            return
        _git_sync_stop_event = threading.Event()
        _git_sync_task = asyncio.create_task(git_sync_loop(_git_sync_stop_event))
        logger.info(
            "Daemon: git-sync 后台循环已启动 (publish=%s, repos=%d, mount_sync=%s, tick=%ds)",
            cfg.enabled,
            len(cfg.repos),
            cfg.mount_sync.enabled,
            cfg.tick_seconds,
        )
    except Exception as e:
        logger.exception("Daemon: 启动 git-sync 后台循环失败: %s", e)


async def _maybe_stop_git_sync() -> None:
    """关闭 git-sync 后台循环（lifespan shutdown 阶段调用，#702）。"""
    global _git_sync_task, _git_sync_stop_event
    if _git_sync_stop_event is not None:
        _git_sync_stop_event.set()
    if _git_sync_task is not None:
        try:
            await asyncio.wait_for(_git_sync_task, timeout=15)
        except asyncio.TimeoutError:
            logger.warning("Daemon: git-sync task 15s 内未退出，取消之")
            _git_sync_task.cancel()
            await asyncio.gather(_git_sync_task, return_exceptions=True)
        except Exception as e:
            logger.warning("Daemon: 等待 git-sync 退出时异常: %s", e)
            _git_sync_task.cancel()
            try:
                await asyncio.gather(_git_sync_task, return_exceptions=True)
            except Exception:
                pass
    _git_sync_task = None
    _git_sync_stop_event = None


def _maybe_start_auto_upgrade() -> None:
    """如果用户显式启用了后台自动升级（默认关闭），启动 auto-upgrade 后台循环 task（#747）。"""
    global _auto_upgrade_task, _auto_upgrade_stop_event
    try:
        from ..auto_upgrade.loop import auto_upgrade_loop
        from ..global_config import get_global_config_manager

        cfg = get_global_config_manager().get_auto_upgrade_config()
        if not cfg.enabled:
            logger.info("Daemon: auto-upgrade 未启用（config.auto_upgrade.enabled=false）")
            return
        _auto_upgrade_stop_event = threading.Event()
        _auto_upgrade_task = asyncio.create_task(auto_upgrade_loop(_auto_upgrade_stop_event))
        logger.info(
            "Daemon: auto-upgrade 后台循环已启动 (interval=%dh, auto_restart=%s, tick=%ds)",
            cfg.interval_hours,
            cfg.auto_restart,
            cfg.tick_seconds,
        )
    except Exception as e:
        logger.exception("Daemon: 启动 auto-upgrade 后台循环失败: %s", e)


async def _maybe_stop_auto_upgrade() -> None:
    """关闭 auto-upgrade 后台循环（lifespan shutdown 阶段调用，#747）。

    若关停时检测到包升级子进程仍在途（`is_upgrade_in_progress()`），延长等待上限至
    `upgrade_timeout_seconds + 10`（封顶 610s）而不提前 15s cancel，避免在包管理器改写
    tool venv 中途被打断或留滞留线程。Linux systemd 启用自动升级时建议在 unit 中按需
    调大 `TimeoutStopSec`（如 180s）。
    """
    global _auto_upgrade_task, _auto_upgrade_stop_event
    if _auto_upgrade_stop_event is not None:
        _auto_upgrade_stop_event.set()
    if _auto_upgrade_task is not None:
        wait_timeout = 15.0
        try:
            from ..auto_upgrade.upgrader import is_upgrade_in_progress
            from ..global_config import get_global_config_manager

            if is_upgrade_in_progress():
                cfg_timeout = (
                    get_global_config_manager().get_auto_upgrade_config().upgrade_timeout_seconds
                )
                wait_timeout = float(min(max(cfg_timeout + 10, 60), 610))
                logger.warning(
                    "Daemon: 检测到在途 auto-upgrade 包升级，延长关停等待至 %.0fs 以保护 tool venv 完整",
                    wait_timeout,
                )
        except Exception:  # noqa: BLE001
            wait_timeout = 15.0

        try:
            await asyncio.wait_for(_auto_upgrade_task, timeout=wait_timeout)
        except asyncio.TimeoutError:
            logger.warning("Daemon: auto-upgrade task %.0fs 内未退出，取消之", wait_timeout)
            _auto_upgrade_task.cancel()
            await asyncio.gather(_auto_upgrade_task, return_exceptions=True)
        except Exception as e:
            logger.warning("Daemon: 等待 auto-upgrade 退出时异常: %s", e)
            _auto_upgrade_task.cancel()
            try:
                await asyncio.gather(_auto_upgrade_task, return_exceptions=True)
            except Exception:
                pass
    _auto_upgrade_task = None
    _auto_upgrade_stop_event = None


def _run_startup_spool_drain(
    stop_event: Optional[threading.Event] = None,
) -> Optional[dict]:
    """执行一次启动期 prompt spool 补送（幂等、遵守备份静默与停止信号、异常自吸收，#594）。"""
    try:
        from ..backup.manager import BackupCoordinator
        from ..global_config import get_global_config_manager
        from ..prompts.service import drain_spool

        cfg = get_global_config_manager().get_prompt_capture_config()
        if not cfg.enabled:
            logger.info("Daemon: prompt_capture 未启用，跳过启动期 spool drain")
            return None

        if BackupCoordinator.is_running():
            logger.info("Daemon: 备份运行中，跳过启动期 spool drain（遵守静默约定）")
            return None

        result = drain_spool(
            stop_event=stop_event,
            should_pause=BackupCoordinator.is_running,
        )
        if "error" in result:
            logger.warning(
                "Daemon: 启动期 spool drain 未完成（remaining=%d）: %s",
                result.get("remaining", 0),
                result["error"],
            )
        elif any(result.get(k, 0) for k in ("imported", "duplicates", "failed", "remaining")):
            logger.info(
                "Daemon: 启动期 spool drain 完成 "
                "(imported=%d, duplicates=%d, failed=%d, remaining=%d)",
                result.get("imported", 0),
                result.get("duplicates", 0),
                result.get("failed", 0),
                result.get("remaining", 0),
            )
        else:
            logger.debug("Daemon: 启动期 spool 目录为空，无需补送")
        return result
    except Exception as e:  # noqa: BLE001 — 启动补送失败绝不能影响 daemon 服务
        logger.warning("Daemon: 启动期 spool drain 异常（已忽略）: %s", e)
        return None


def _snapshot_kb_config():
    """固化当前全局 ZKConfig 的独立快照，避免后台线程与 use_kb() 并发竞态（#625）。"""
    from pathlib import Path

    from ..config import ZKConfig, config

    return ZKConfig(
        base_dir=Path(config.base_dir),
        embedding_model=config.embedding_model,
        embedding_dimension=config.embedding_dimension,
        embedding_allow_remote_code=config.embedding_allow_remote_code,
        embedding_dtype=config.embedding_dtype,
        device=config.device,
        batch_size=config.batch_size,
        default_semantic_top=config.default_semantic_top,
        default_graph_hops=config.default_graph_hops,
        similarity_threshold=config.similarity_threshold,
        auto_sync=config.auto_sync,
        sync_interval=config.sync_interval,
    )


def _run_startup_index_repair(
    stop_event: Optional[threading.Event] = None,
    kb_config=None,
) -> Optional[dict]:
    """执行一次启动期双索引巡检与增量修复（与 #594 共用调度，#625 方案 1）。

    全程使用不可变 ``kb_config`` 快照（不读取可被 auto-summary ``use_kb()`` 原地改写的
    全局 ``config``）；复用与该 KB 匹配的常驻检索引擎句柄（否则按快照路径独立打开
    VectorStore / BM25Index），遵守备份静默与 stop_event；无缺口时零写盘，任何异常均自吸收。
    """
    vs = None
    owns_vs = False
    try:
        from pathlib import Path

        from ..backup.manager import BackupCoordinator
        from ..bm25_index import BM25Index
        from ..embedding_backend import is_embedding_service_available
        from ..index_state import (
            build_repair_state,
            load_index_state,
            merge_repair_state,
            save_index_state,
        )
        from ..indexer import Indexer, execute_repair, plan_repair
        from ..vector_store import VectorStore
        from . import search_holder

        if stop_event is not None and stop_event.is_set():
            return None
        if BackupCoordinator.is_running():
            logger.info("Daemon: 备份运行中，跳过启动期索引巡检修复（遵守静默约定）")
            return None

        target_cfg = kb_config if kb_config is not None else _snapshot_kb_config()
        if not target_cfg.notes_dir.is_dir():
            return None

        engine = search_holder.get_daemon_search()
        daemon_kb = search_holder.get_daemon_search_kb()
        vs = None
        bm25 = None
        if engine is not None:
            if daemon_kb is not None and daemon_kb != target_cfg.base_dir.name:
                logger.warning(
                    "Daemon: 启动期索引巡检跳过（目标 KB=%s 与常驻检索引擎 KB=%s 不一致）",
                    target_cfg.base_dir.name,
                    daemon_kb,
                )
                return None
            cand_vs = getattr(engine, "vector_store", None)
            cand_bm25 = getattr(engine, "bm25_index", None)
            vs_dir = getattr(cand_vs, "persist_directory", None)
            if vs_dir is not None and Path(vs_dir).resolve() != target_cfg.chroma_dir.resolve():
                logger.warning(
                    "Daemon: 启动期索引巡检跳过（常驻向量目录 %s 与目标快照 %s 不一致）",
                    vs_dir,
                    target_cfg.chroma_dir,
                )
                return None
            vs = cand_vs
            bm25 = cand_bm25

        if vs is None:
            vs = VectorStore(persist_directory=target_cfg.chroma_dir)
            owns_vs = True
        if bm25 is None:
            bm25 = BM25Index(index_dir=target_cfg.zk_dir)

        indexer = Indexer(target_cfg, vs, bm25_index=bm25)
        verification = indexer.verify_index()
        if verification.get("error"):
            logger.warning("Daemon: 启动期索引巡检失败（已忽略）: %s", verification["error"])
            return None

        embedding_available = _backend is not None or is_embedding_service_available()
        plan = plan_repair(verification, embedding_available=embedding_available)
        if plan.noop:
            logger.debug("Daemon: 启动期索引巡检健康（vector + BM25 零漂移）")
            return {
                "noop": True,
                "aborted": False,
                "repaired": 0,
                "removed": 0,
                "bm25_added": 0,
                "bm25_removed": 0,
                "skipped_no_embedding": 0,
                "failed": 0,
            }

        report = execute_repair(
            plan,
            vs,
            bm25,
            target_cfg,
            stop_event=stop_event,
            should_pause=BackupCoordinator.is_running,
        )
        summary = report.to_dict()
        changed = bool(
            report.repaired or report.removed or report.bm25_added or report.bm25_removed
        )
        if (
            summary["success"]
            and not report.aborted
            and changed
            and not BackupCoordinator.is_running()
            and not (stop_event is not None and stop_event.is_set())
        ):
            save_index_state(
                merge_repair_state(
                    load_index_state(target_cfg),
                    build_repair_state(repaired=len(report.repaired), removed=len(report.removed)),
                ),
                target_cfg,
            )

        if report.failed:
            preview = "; ".join(
                f"{item.get('stage')}({item.get('id')}): {item.get('error')}"
                for item in report.failed[:5]
            )
            extra = f" (+{len(report.failed) - 5} more)" if len(report.failed) > 5 else ""
            logger.warning(
                "Daemon: 启动期索引巡检修复存在 %d 条失败: %s%s",
                len(report.failed),
                preview,
                extra,
            )

        if report.aborted:
            logger.info(
                "Daemon: 启动期索引巡检修复已中止（shutdown 或备份静默，余量留待下次启动） "
                "(repaired=%d, removed=%d, bm25_added=%d, bm25_removed=%d, "
                "skipped_no_embedding=%d, failed=%d)",
                len(report.repaired),
                len(report.removed),
                report.bm25_added,
                report.bm25_removed,
                len(report.skipped_no_embedding),
                len(report.failed),
            )
        else:
            logger.info(
                "Daemon: 启动期索引巡检修复完成 "
                "(repaired=%d, removed=%d, bm25_added=%d, bm25_removed=%d, "
                "skipped_no_embedding=%d, failed=%d)",
                len(report.repaired),
                len(report.removed),
                report.bm25_added,
                report.bm25_removed,
                len(report.skipped_no_embedding),
                len(report.failed),
            )
        return {
            "noop": False,
            "aborted": report.aborted,
            "success": summary["success"] and not report.aborted,
            "repaired": len(report.repaired),
            "removed": len(report.removed),
            "bm25_added": report.bm25_added,
            "bm25_removed": report.bm25_removed,
            "skipped_no_embedding": len(report.skipped_no_embedding),
            "failed": len(report.failed),
        }
    except Exception as e:  # noqa: BLE001 — 启动巡检失败绝不能影响 daemon 服务
        logger.warning("Daemon: 启动期索引巡检修复异常（已忽略）: %s", e)
        return None
    finally:
        if owns_vs and vs is not None:
            close_fn = getattr(vs, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as close_exc:  # noqa: BLE001 - best-effort cleanup
                    logger.debug("Daemon: 关闭巡检自建 VectorStore 异常（忽略）: %s", close_exc)


def _run_startup_recovery(
    stop_event: Optional[threading.Event] = None,
    kb_config=None,
) -> dict[str, Optional[dict]]:
    """统一启动期后台恢复：依次执行 prompt spool 补送（#594）与索引巡检修复（#625）。"""
    spool_result = _run_startup_spool_drain(stop_event)
    if stop_event is not None and stop_event.is_set():
        return {"spool": spool_result, "index_repair": None}
    index_result = _run_startup_index_repair(stop_event, kb_config=kb_config)
    return {"spool": spool_result, "index_repair": index_result}


def _maybe_start_startup_recovery() -> None:
    """在后台异步调度一次性启动期恢复（#594 spool drain + #625 索引巡检），不阻塞 HTTP 就绪。"""
    global _startup_recovery_task, _startup_recovery_stop_event
    try:
        stop_event = threading.Event()
        _startup_recovery_stop_event = stop_event
        # 在 lifespan 同步段（尚未 yield，不可能处于 auto-summary 的 use_kb 窗口）固化 KB 快照
        kb_config = _snapshot_kb_config()

        async def _runner() -> None:
            try:
                await asyncio.to_thread(_run_startup_recovery, stop_event, kb_config)
            except asyncio.CancelledError:
                return

        _startup_recovery_task = asyncio.create_task(_runner())
    except Exception as e:  # noqa: BLE001
        logger.warning("Daemon: 调度启动期恢复任务失败（已忽略）: %s", e)


async def _maybe_stop_startup_recovery() -> None:
    """shutdown 时发停止信号并有界等待启动期恢复任务退出。"""
    global _startup_recovery_task, _startup_recovery_stop_event
    if _startup_recovery_stop_event is not None:
        _startup_recovery_stop_event.set()
    if _startup_recovery_task is not None:
        if not _startup_recovery_task.done():
            try:
                await asyncio.wait_for(_startup_recovery_task, timeout=10)
            except asyncio.TimeoutError:
                logger.warning("Daemon: 启动期恢复任务 10s 内未退出，取消任务")
                _startup_recovery_task.cancel()
                await asyncio.gather(_startup_recovery_task, return_exceptions=True)
            except Exception as e:  # noqa: BLE001
                logger.warning("Daemon: 等待启动期恢复任务退出异常: %s", e)
                _startup_recovery_task.cancel()
                await asyncio.gather(_startup_recovery_task, return_exceptions=True)
    _startup_recovery_task = None
    _startup_recovery_stop_event = None


@asynccontextmanager
async def lifespan(app):
    # prompt/fragment store 先于 embedding 模型初始化：
    # embedding 加载失败时 prompt API 和 CLI drain 仍可用（记录层不依赖模型）
    _maybe_init_fragment_store()
    _load_model()
    _maybe_init_search()
    _maybe_start_auto_summary()
    _maybe_start_backup()
    _maybe_start_git_sync()
    _maybe_start_auto_upgrade()
    _maybe_start_startup_recovery()
    try:
        yield
    finally:
        await _maybe_stop_startup_recovery()
        await _maybe_stop_auto_upgrade()
        await _maybe_stop_git_sync()
        await _maybe_stop_backup()
        await _maybe_stop_auto_summary()
        from . import search_holder

        search_holder.clear_daemon_search()
        _maybe_close_fragment_store()


app = FastAPI(title="JFox Embedding Daemon", lifespan=lifespan)


# =============================================================================
# 请求/响应模型
# =============================================================================


class HealthResponse(BaseModel):
    status: str
    model: str
    dimension: int
    device: str  # 实际使用的设备
    pid: int
    loaded_dtype: Optional[str] = None
    adapter_fingerprint: Optional[str] = None
    vram_free_mb: Optional[int] = None
    vram_total_mb: Optional[int] = None


class EncodeRequest(BaseModel):
    texts: List[str]
    batch_size: int = 32
    mode: Literal["document", "query"] = "document"
    titles: Optional[List[Optional[str]]] = None
    contents: Optional[List[str]] = None

    @model_validator(mode="after")
    def _validate_parallel_lengths(self) -> "EncodeRequest":
        if self.titles is not None and len(self.titles) != len(self.texts):
            raise ValueError(
                f"titles length ({len(self.titles)}) must match texts length ({len(self.texts)})"
            )
        if self.contents is not None and len(self.contents) != len(self.texts):
            raise ValueError(
                f"contents length ({len(self.contents)}) must match texts length ({len(self.texts)})"
            )
        return self


class SearchRequest(BaseModel):
    """POST /search 请求体（#609/#736）。"""

    query: str
    top_k: int = 5
    mode: str = "hybrid"
    note_type: Optional[str] = None
    tags: Optional[List[str]] = None
    include_archived: bool = False
    include_deprecated: bool = False
    subtype: Optional[str] = None
    status: Optional[str] = None
    kb: str


class SearchInvalidateRequest(BaseModel):
    """POST /search/invalidate 请求体（#702）。"""

    kb: str


class EncodeResponse(BaseModel):
    embeddings: List[List[float]]
    dimension: int


class EncodeSingleRequest(BaseModel):
    text: str
    mode: Literal["document", "query"] = "document"
    title: Optional[str] = None
    content: Optional[str] = None


class ShutdownResponse(BaseModel):
    status: str


class EncodeSingleResponse(BaseModel):
    embedding: List[float]
    dimension: int


# =============================================================================
# API 端点
# =============================================================================


@app.get("/health")
def health():
    """健康检查（embedding 降级时返回 degraded，不抛 AttributeError）"""
    if _backend is None:
        return {
            "status": "degraded",
            "model": "unavailable",
            "dimension": 0,
            "device": "none",
            "pid": os.getpid(),
            "loaded_dtype": None,
            "adapter_fingerprint": None,
            "vram_free_mb": None,
            "vram_total_mb": None,
        }
    from ..encode_scheduler import query_cuda_memory_mb

    raw_fp = getattr(_backend, "adapter_fingerprint", None)
    adapter_fp = raw_fp if isinstance(raw_fp, str) else None
    raw_dtype = getattr(_backend, "loaded_dtype", None)
    loaded_dtype = raw_dtype.strip() if isinstance(raw_dtype, str) and raw_dtype.strip() else None
    raw_device = getattr(_backend, "resolved_device", "unknown")
    device_str = raw_device if isinstance(raw_device, str) else "unknown"
    vram_free_mb, vram_total_mb = query_cuda_memory_mb(device_str)
    return HealthResponse(
        status="ok",
        model=_backend.model_name,
        dimension=_backend.dimension,
        device=device_str,
        pid=os.getpid(),
        loaded_dtype=loaded_dtype,
        adapter_fingerprint=adapter_fp,
        vram_free_mb=vram_free_mb,
        vram_total_mb=vram_total_mb,
    )


@app.post("/shutdown", response_model=ShutdownResponse)
def shutdown():
    """请求 daemon 自行停止"""
    if _server:
        _server.should_exit = True
    return ShutdownResponse(status="shutting_down")


@app.post("/encode")
def encode(req: EncodeRequest):
    """批量文本编码（模型不可用返回 503；遇 CUDA OOM 自动清缓存拆半重试，单篇仍 OOM 返回 507）"""
    if _backend is None:
        raise HTTPException(status_code=503, detail="embedding model unavailable")

    from ..encode_scheduler import (
        CudaOomSingleItemError,
        clear_cuda_cache,
        encode_with_oom_backoff,
        maybe_release_cuda_cache,
    )

    device = getattr(_backend, "resolved_device", None)
    had_oom = False

    def _run_chunk(sub_texts, cur_bs, sub_titles, sub_contents):
        if req.mode == "document" and sub_titles is None and sub_contents is None:
            return _backend.encode(sub_texts, batch_size=cur_bs)
        return _backend.encode(
            sub_texts,
            batch_size=cur_bs,
            mode=req.mode,
            titles=sub_titles,
            contents=sub_contents,
        )

    def _log_split(seg_len: int, left_len: int, right_len: int, exc: BaseException) -> None:
        logger.warning(
            "Daemon /encode 命中 CUDA OOM（batch=%d），清理显存缓存并拆半为 %d + %d 重试: %s",
            seg_len,
            left_len,
            right_len,
            exc,
        )

    try:
        embeddings, had_oom = encode_with_oom_backoff(
            req.texts,
            batch_size=req.batch_size,
            encode_fn=_run_chunk,
            clear_cache_fn=lambda: clear_cuda_cache(device),
            titles=req.titles,
            contents=req.contents,
            on_oom_split=_log_split,
        )
    except CudaOomSingleItemError as exc:
        had_oom = True
        clear_cuda_cache(device)
        logger.error("Daemon /encode 单篇文本仍触发 CUDA OOM，返回 HTTP 507: %s", exc)
        raise HTTPException(
            status_code=507,
            detail={"code": "cuda_oom", "message": str(exc)},
        ) from exc
    finally:
        maybe_release_cuda_cache(device, had_oom=had_oom)

    return EncodeResponse(
        embeddings=embeddings.tolist(),
        dimension=_backend.dimension,
    )


@app.post("/encode_single")
def encode_single(req: EncodeSingleRequest):
    """单文本编码（模型不可用返回 503；遇 CUDA OOM 清缓存返回 507，编码后按需回收缓存）"""
    if _backend is None:
        raise HTTPException(status_code=503, detail="embedding model unavailable")

    from ..encode_scheduler import (
        CudaOomSingleItemError,
        clear_cuda_cache,
        is_cuda_oom_error,
        maybe_release_cuda_cache,
    )

    device = getattr(_backend, "resolved_device", None)
    had_oom = False
    try:
        if req.mode == "document" and req.title is None and req.content is None:
            embedding = _backend.encode_single(req.text)
        else:
            embedding = _backend.encode_single(
                req.text,
                mode=req.mode,
                title=req.title,
                content=req.content,
            )
    except Exception as exc:
        if isinstance(exc, CudaOomSingleItemError) or is_cuda_oom_error(exc):
            had_oom = True
            clear_cuda_cache(device)
            logger.error("Daemon /encode_single 触发 CUDA OOM，返回 HTTP 507: %s", exc)
            raise HTTPException(
                status_code=507,
                detail={"code": "cuda_oom", "message": str(exc)},
            ) from exc
        raise
    finally:
        maybe_release_cuda_cache(device, had_oom=had_oom)

    return EncodeSingleResponse(
        embedding=embedding.tolist(),
        dimension=_backend.dimension,
    )


def _is_chroma_handle_error(exc: BaseException) -> bool:
    """识别已知的句柄失效失败模式（#318、#391 ledger、#609 C4、#724）。"""
    from ..vector_store import VectorStoreUnavailableError, _is_stale_handle_error

    if isinstance(exc, VectorStoreUnavailableError):
        return True
    return _is_stale_handle_error(exc)


def _resolve_registered_kb_path(kb_name: str):
    """查询全局注册表解析目标知识库磁盘路径（未注册或路径不存在返回 None）。"""
    from pathlib import Path

    from ..global_config import get_global_config_manager

    try:
        mgr = get_global_config_manager()
        mgr.reload()
        kb_path = mgr.get_kb_path(kb_name)
        if kb_path is None:
            return None
        resolved = Path(kb_path).expanduser()
        return resolved if resolved.exists() else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Daemon: 查询知识库 '%s' 注册路径失败: %s", kb_name, exc)
        return None


def _resolve_registered_kb_config(kb_name: str):
    """查询全局注册表构造 ZKConfig（只读挂载库自动分离源仓与 .mounts 缓存目录 #536）。"""
    from pathlib import Path

    from ..config import ZKConfig
    from ..global_config import get_global_config_manager

    kb_path = _resolve_registered_kb_path(kb_name)
    if kb_path is None:
        return None
    try:
        mgr = get_global_config_manager()
        entry = mgr.get_kb_entry(kb_name)
        if entry is not None and entry.readonly:
            return ZKConfig.for_entry(entry)
    except Exception:  # noqa: BLE001
        pass
    return ZKConfig.for_kb(Path(kb_path))


@app.post("/search")
def search(req: SearchRequest):
    """常驻检索端点（#609 / #534）。

    支持多库按需懒加载常驻池：
    - 命中已缓存库直接使用；未命中时查全局注册表并按需构造独立绑定 cfg 的引擎；
    - 未注册库返回 409 kb_mismatch；
    - 若命中的是未显式绑定 _cfg 的旧式单例引擎且全局 live_kb 漂移，返回 409 防串库。
    """
    from ..config import config
    from ..search_engine import SearchMode, create_search_engine_for_kb
    from . import search_holder

    primary_engine = search_holder.get_daemon_search()
    if primary_engine is None:
        raise HTTPException(status_code=503, detail="search_unavailable")

    daemon_kb = search_holder.get_daemon_search_kb()
    live_kb = config.base_dir.name

    engine = search_holder.get_daemon_search_for_kb(req.kb)
    if engine is None:
        kb_cfg = _resolve_registered_kb_config(req.kb)
        if kb_cfg is None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "kb_mismatch",
                    "daemon_kb": daemon_kb,
                    "requested_kb": req.kb,
                    "live_kb": live_kb,
                },
            )
        engine = search_holder.get_or_init_daemon_search(
            kb=req.kb,
            engine_factory=(
                (lambda: create_search_engine_for_kb(kb_cfg.base_dir, kb_cfg=kb_cfg))
                if kb_cfg.readonly
                else (lambda: create_search_engine_for_kb(kb_cfg.base_dir))
            ),
        )
        if engine is None:
            raise HTTPException(status_code=503, detail="search_unavailable")

    # 未显式绑定 _cfg 的引擎仍依赖进程级全局 config：若 use_kb() 临时翻转了 live_kb，
    # 必须拒答 409 防串库（#609 C4）；显式绑定 _cfg 的独立引擎不受全局翻转影响。
    if getattr(engine, "_cfg", None) is None and live_kb != req.kb:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "kb_mismatch",
                "daemon_kb": daemon_kb,
                "requested_kb": req.kb,
                "live_kb": live_kb,
            },
        )

    # C7：常驻引擎绝不自行重载。HybridSearchEngine.search() 不会调它——
    # 仓库里唯一调用点是 __init__:57。
    try:
        engine.bm25_index.check_stale_and_reload()
    except Exception as exc:  # noqa: BLE001 - stale-check must never break search
        logger.warning("Daemon: BM25 stale check 失败（用内存快照兜底）: %s", exc)

    try:
        search_mode = SearchMode(req.mode)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"invalid mode: {exc}") from exc

    def _run_search():
        search_kwargs = {
            "top_k": req.top_k,
            "mode": search_mode,
            "note_type": req.note_type,
            "tags": req.tags,
            "include_archived": req.include_archived,
        }
        if req.include_deprecated or req.subtype is not None or req.status is not None:
            search_kwargs["include_deprecated"] = req.include_deprecated
            search_kwargs["subtype"] = req.subtype
            search_kwargs["status"] = req.status
        return engine.search(req.query, **search_kwargs)

    vector_store = getattr(engine, "vector_store", None)
    reopen_fn = getattr(vector_store, "reopen", None)
    gen_before = getattr(vector_store, "handle_generation", None)

    try:
        results = _run_search()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"invalid mode: {exc}") from exc
    except Exception as exc:  # noqa: BLE001
        if not _is_chroma_handle_error(exc):
            raise
        if not callable(reopen_fn):
            raise HTTPException(status_code=500, detail="chroma_handle_stale") from exc

        logger.warning("Daemon: Chroma 句柄失效，尝试重建后重试一次: %s", exc)
        try:
            if isinstance(gen_before, int) and not isinstance(gen_before, bool):
                reopen_fn(expected_generation=gen_before)
            else:
                reopen_fn()
        except Exception as reopen_exc:  # noqa: BLE001
            logger.warning("Daemon: Chroma 句柄重建失败，回退 500: %s", reopen_exc)
            raise HTTPException(status_code=500, detail="chroma_handle_stale") from reopen_exc

        try:
            results = _run_search()
        except ValueError as retry_val_exc:
            raise HTTPException(
                status_code=422, detail=f"invalid mode: {retry_val_exc}"
            ) from retry_val_exc
        except Exception as retry_exc:  # noqa: BLE001
            if _is_chroma_handle_error(retry_exc):
                logger.warning(
                    "Daemon: Chroma 句柄重建后重试仍失败（可能为磁盘索引损坏，"
                    "请执行 jfox index repair 或 jfox index rebuild），回退 500: %s",
                    retry_exc,
                )
                raise HTTPException(status_code=500, detail="chroma_handle_stale") from retry_exc
            raise

    search_holder.note_request_served()
    return {
        "results": results,
        "embed_warning": engine.last_embed_warning,
        "dimension_warning": getattr(engine, "last_dimension_warning", None),
        "kb": req.kb,
        "engine": "daemon",
        "supports_status_filters": True,
    }


@app.get("/search/status")
def search_status():
    """常驻检索引擎的诊断信息（#609）。

    每个字段都有真实来源——没有常量、没有推导值。
    """
    from . import search_holder

    engine = search_holder.get_daemon_search()
    served = search_holder.get_requests_served()

    if engine is None:
        return {
            "ready": False,
            "kb": None,
            "cached_kbs": [],
            "bm25_docs": 0,
            "chroma_count": 0,
            "model": None,
            "dimension": None,
            "requests_served": served,
        }

    try:
        bm25_docs = len(getattr(engine.bm25_index, "doc_ids", []) or [])
    except Exception:  # noqa: BLE001
        bm25_docs = 0

    try:
        chroma_count = engine.vector_store.collection.count()
    except Exception:  # noqa: BLE001
        chroma_count = 0

    return {
        "ready": True,
        "kb": search_holder.get_daemon_search_kb(),
        "cached_kbs": search_holder.list_cached_kbs(),
        "bm25_docs": bm25_docs,
        "chroma_count": chroma_count,
        "model": _backend.model_name if _backend is not None else None,
        "dimension": _backend.dimension if _backend is not None else None,
        "requests_served": served,
    }


@app.post("/search/invalidate")
def search_invalidate(req: SearchInvalidateRequest):
    """精准失效指定非主库的常驻检索引擎与 NoteIndex 缓存（#702：挂载库同步后即时可见）。"""
    from ..note_index import invalidate_note_index
    from . import search_holder

    kb_name = (req.kb or "").strip()
    if not kb_name:
        raise HTTPException(status_code=422, detail="kb must be non-empty")
    invalidated = search_holder.invalidate_daemon_search_kb(kb_name)
    kb_path = _resolve_registered_kb_path(kb_name)
    if kb_path is not None and kb_name != search_holder.get_daemon_search_kb():
        if invalidate_note_index(kb_path):
            invalidated = True
    return {"status": "ok", "kb": kb_name, "invalidated": invalidated}


@app.get("/git_sync/status")
def git_sync_status():
    """返回 git-sync 后台循环的配置、运行态与每库/每挂载健康状态（#702）。"""
    from ..git_sync.loop import build_git_sync_status_payload

    running = _git_sync_task is not None and not _git_sync_task.done()
    return build_git_sync_status_payload(task_running=running)


@app.get("/auto_upgrade/status")
def auto_upgrade_status():
    """返回 auto-upgrade 后台循环的配置、运行态与升级/冷却状态（#747）。"""
    from ..auto_upgrade.loop import build_auto_upgrade_status_payload

    running = _auto_upgrade_task is not None and not _auto_upgrade_task.done()
    return build_auto_upgrade_status_payload(task_running=running)


@app.get("/auto_summary/status")
def auto_summary_status():
    """auto-summary 后台循环状态（仅供调试观察）"""
    from ..auto_summary.ledger import Ledger
    from ..global_config import get_global_config_manager

    cfg = get_global_config_manager().get_auto_summary_config()
    running = _auto_summary_task is not None and not _auto_summary_task.done()
    try:
        ledger_stats = Ledger().stats()
    except Exception as e:
        ledger_stats = {"error": str(e)}

    return {
        "config": {
            "enabled": cfg.enabled,
            "interval_minutes": cfg.interval_minutes,
            "idle_threshold_minutes": cfg.idle_threshold_minutes,
            "max_per_tick": cfg.max_per_tick,
            "target_kb": cfg.target_kb,
        },
        "task_running": running,
        "ledger": ledger_stats,
    }


# =============================================================================
# 碎片采集（Phase 1：Hook → Daemon REST API）
# =============================================================================


@app.post("/api/fragment")
def capture_fragment(event: dict):
    """接收 CC hook POST 的原始事件 JSON，分类后写入 SQLite。

    请求体即 CC 事件的 stdin JSON（UserPromptSubmit / PostToolUse / Stop）。
    兼容窗口：UserPromptSubmit 转发到新 /api/prompt 路径；PostToolUse/Stop 返回 retired。
    """
    hook_event = event.get("hook_event_name") if isinstance(event, dict) else None
    if hook_event == "UserPromptSubmit":
        # 旧插件发的 UserPromptSubmit → 转发到新 prompt 记录路径
        return capture_prompt(event)
    if hook_event in ("PostToolUse", "Stop"):
        # 旧采集事件已退役，不再写新 session_fragments
        return {"status": "retired", "reason": f"{hook_event} capture is retired"}
    # 其他未知事件：分类采集已退役，一律 retired（fragment.ingest_event 不再导出）
    return {"status": "retired", "reason": f"{hook_event or 'unknown'} capture is retired"}


@app.post("/api/prompt")
def capture_prompt(event: dict):
    """接收 CC hook POST 的 UserPromptSubmit，全量写入 user_prompts。

    请求体为 CC 原始 event + jfox_capture_id（hook 生成）。
    """
    from ..prompts.service import ingest_prompt

    return ingest_prompt(event)


@app.get("/api/fragments")
def list_fragments(
    session: Optional[str] = None,
    type: Optional[str] = None,
    limit: int = Query(default=20, ge=1, le=1000),
):
    """按 session / type 查询碎片（最新在前）。复用 daemon 常驻 store；未启用则返回空。"""
    from ..fragment.service import get_default_store

    store = get_default_store()
    if store is None:
        # 未启用（enabled=false）或 daemon 未初始化：不创建 store，返回空（尊重禁用决策，
        # 避免 enabled=false 时兜底创建 fragments.db）
        return {"fragments": [], "total": 0}
    try:
        rows = store.query(session_id=session, fragment_type=type, limit=limit)
    except Exception as e:
        # 含 shutdown 竞态：请求持有 store 引用后 lifespan 关闭了连接 → ProgrammingError
        logger.exception("list_fragments: 查询失败: %s", e)
        return {"fragments": [], "total": 0, "error": str(e)}
    return {"fragments": rows, "total": len(rows)}


# =============================================================================
# 入口
# =============================================================================


def main():
    from . import DEFAULT_HOST, DEFAULT_PORT

    # 配置 jfox 日志：daemon 由 `python -m jfox.daemon.server` 启动，不走 cli.py 的
    # basicConfig；不配则用默认 lastResort handler（WARNING 级），各子模块的
    # INFO 日志（tick / 后台循环已启动）全被吞 → 循环活动看不见（#290 日志盲点）。
    # process.py 已把本进程 stderr 重定向到 ~/.jfox_daemon.log，故 StreamHandler 即落盘。
    _jfox = logging.getLogger("jfox")
    if not _jfox.handlers:  # 幂等：同进程多次调 main()（测试/手动）不重复挂 handler（#291 CR）
        _h = logging.StreamHandler()
        _h.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
        _jfox.addHandler(_h)
    if _jfox.level == logging.NOTSET:  # 不覆盖调用方/测试自定义级别（kimi#6）
        _jfox.setLevel(logging.INFO)

    parser = argparse.ArgumentParser(description="JFox Embedding Daemon")
    parser.add_argument("--host", default=DEFAULT_HOST, help="监听地址")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="监听端口")
    args = parser.parse_args()

    import uvicorn

    global _server
    config = uvicorn.Config(app, host=args.host, port=args.port, log_level="warning")
    _server = uvicorn.Server(config)
    _server.run()


if __name__ == "__main__":
    # 防止 `python -m jfox.daemon.server` 产生 `__main__` 与 `jfox.daemon.server` 双模块实例（#755）：
    # 统一委托给规范包路径模块 `jfox.daemon.server.main()`，确保所有模块级全局态与日志器
    # (`logging.getLogger("jfox.daemon.server")`) 落在同一规范模块对象上。
    from jfox.daemon.server import main as _canonical_main

    _canonical_main()
