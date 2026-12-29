"""Phase 2 消费侧同步引擎：只读挂载库定时增量 mount sync 与检索缓存刷新（#702）。

设计约束：
- 复用 `jfox/mount/sync.py` 的 `execute_mount_sync()` 与 `_is_managed_clone()`；
- 定时同步绝不写 `~/.zk_config.json`（只落盘 `mount_state.json` 与 `~/.jfox-git-sync/state.json`）；
- 在 daemon 内同步已缓存挂载库时，embedding 可用则复用常驻 `vector_store` / `bm25_index`
  避免同进程双 ChromaDB `PersistentClient` 冲突；未复用或向量异常时精准失效单库缓存。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..global_config import DEFAULT_KB_PATH, KnowledgeBaseEntry, MountAutoSyncConfig
from ..mount.sync import _is_managed_clone, execute_mount_sync
from .state import (
    MountAutoSyncState,
    acquire_sync_lock,
    default_git_sync_dir,
    update_git_sync_state,
)

logger = logging.getLogger(__name__)


@dataclass
class MountAutoSyncResult:
    """单次只读挂载自动同步结果。"""

    name: str
    ok: bool
    action: str  # "synced" | "degraded" | "skipped_locked" | "error"
    strategy: Optional[str] = None
    pulled: bool = False
    commit: Optional[str] = None
    added: int = 0
    updated: int = 0
    removed: int = 0
    relocated: int = 0
    unchanged: int = 0
    semantic_skipped: bool = False
    semantic_pending_count: int = 0
    warnings: List[str] = field(default_factory=list)
    error: Optional[str] = None
    synced_at: Optional[str] = None
    cache_refreshed: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "action": self.action,
            "strategy": self.strategy,
            "pulled": self.pulled,
            "commit": self.commit,
            "added": self.added,
            "updated": self.updated,
            "removed": self.removed,
            "relocated": self.relocated,
            "unchanged": self.unchanged,
            "semantic_skipped": self.semantic_skipped,
            "semantic_pending_count": self.semantic_pending_count,
            "warnings": list(self.warnings),
            "error": self.error,
            "synced_at": self.synced_at,
            "cache_refreshed": self.cache_refreshed,
        }


def resolve_mount_sync_action(
    *,
    ok: bool,
    semantic_skipped: bool,
    semantic_pending_count: int,
) -> str:
    """根据同步错误、语义跳过标记与待补向量积压数计算动作状态（纯函数，#755）。"""
    if not ok:
        return "error"
    if semantic_skipped and semantic_pending_count > 0:
        return "degraded"
    return "synced"


def select_auto_sync_mounts(
    entries: Sequence[KnowledgeBaseEntry],
    mount_sync_cfg: MountAutoSyncConfig,
    *,
    kb_root: Optional[Path] = None,
) -> List[Tuple[KnowledgeBaseEntry, Optional[bool]]]:
    """筛选参与自动同步的只读挂载库及其 pull 策略（纯函数）。

    返回 `[(entry, pull_override)]`：
    - `pull_override=None`：沿用 #536 默认（受管克隆 pull，本地外部不 pull）；
    - `pull_override=True`：显式允许 `git pull --ff-only`；
    - `pull_override=False`：强制 `--no-pull`（本地外部零写入）。
    """
    selected: List[Tuple[KnowledgeBaseEntry, Optional[bool]]] = []
    readonly_entries = sorted(
        (e for e in entries if e.readonly),
        key=lambda e: e.name,
    )
    for entry in readonly_entries:
        override = mount_sync_cfg.overrides.get(entry.name)
        if override is not None:
            if not override.enabled:
                continue
            selected.append((entry, override.pull))
            continue

        try:
            source_dir = Path(entry.path).expanduser().resolve()
            managed = _is_managed_clone(entry, source_dir, kb_root=kb_root)
        except OSError:
            managed = False

        if managed:
            selected.append((entry, None))
        elif mount_sync_cfg.include_local_mounts:
            selected.append((entry, False))

    return selected


def notify_daemon_invalidate_kb(kb_name: str, *, timeout: float = 0.5) -> bool:
    """跨进程 CLI 同步后 best-effort 通知运行中的 daemon 失效该库常驻检索缓存。

    无有效 PID 文件时直接返回 False，避免无 daemon 运行时的环回连接延迟或测试串连。
    """
    try:
        import urllib.request

        from ..daemon import DEFAULT_HOST, DEFAULT_PORT
        from ..daemon.process import _read_pid_file

        pid_data = _read_pid_file()
        if not isinstance(pid_data, dict):
            return False
        host = pid_data.get("host", DEFAULT_HOST)
        port = pid_data.get("port", DEFAULT_PORT)
        payload = json.dumps({"kb": kb_name}).encode("utf-8")
        req = urllib.request.Request(
            f"http://{host}:{port}/search/invalidate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return getattr(resp, "status", 200) == 200
    except Exception:  # noqa: BLE001
        return False


def _record_mount_result(
    state_dir: Path,
    result: MountAutoSyncResult,
    *,
    now_iso: str,
) -> None:
    def _mutate(st) -> None:
        prev = st.mounts.get(result.name, MountAutoSyncState())
        prev.last_attempt_at = now_iso
        prev.last_action = result.action
        prev.strategy = result.strategy
        prev.added = result.added
        prev.updated = result.updated
        prev.removed = result.removed
        if result.strategy is not None:
            # 仅在 execute_mount_sync 实际返回报告时刷新语义降级态，
            # 避免前置异常分支把既有 semantic_pending_count 静默清零（#755）。
            prev.semantic_skipped = result.semantic_skipped
            prev.semantic_pending_count = result.semantic_pending_count
        prev.warnings = list(result.warnings)
        if result.commit:
            prev.last_commit = result.commit
        if result.ok:
            prev.last_ok = True
            prev.last_error = None
            prev.consecutive_failures = 0
            if result.synced_at:
                prev.last_sync_at = result.synced_at
        else:
            prev.last_ok = False
            prev.last_error = result.error
            prev.consecutive_failures += 1
        st.mounts[result.name] = prev

    try:
        update_git_sync_state(_mutate, state_dir=state_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入 git_sync 挂载状态失败 (mount=%s): %s", result.name, exc)


def run_mount_auto_sync(
    entry: KnowledgeBaseEntry,
    *,
    pull: Optional[bool] = None,
    kb_root: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    cached_engine: Any = None,
    embedding_available: Optional[bool] = None,
    on_invalidate: Optional[Callable[[str], Any]] = None,
    notify_daemon: bool = False,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> MountAutoSyncResult:
    """对单个只读挂载库执行一次安全增量同步并刷新常驻检索缓存。"""
    now_dt = now_fn() if now_fn is not None else datetime.now()
    now_iso = now_dt.isoformat()
    resolved_state_dir = Path(state_dir) if state_dir is not None else default_git_sync_dir()
    resolved_kb_root = kb_root if kb_root is not None else DEFAULT_KB_PATH

    with acquire_sync_lock(resolved_state_dir, "mount", entry.name) as locked:
        if not locked:
            return MountAutoSyncResult(
                name=entry.name,
                ok=True,
                action="skipped_locked",
            )

        reused_vs = None
        reused_bm25 = None
        embed_fn: Optional[Callable[[], bool]] = None

        if embedding_available is not None:
            embed_fn = lambda: bool(embedding_available)  # noqa: E731

        if cached_engine is not None:
            reused_bm25 = getattr(cached_engine, "bm25_index", None)
            if embedding_available is None:
                from ..embedding_backend import is_embedding_service_available

                embed_ok = bool(is_embedding_service_available())
            else:
                embed_ok = bool(embedding_available)
            # 仅当 embedding 实际可用时才传入常驻 vector_store；
            # 降级态不传入，避免 execute_mount_sync 误判 semantic_enabled=True。
            if embed_ok:
                reused_vs = getattr(cached_engine, "vector_store", None)

        pull_arg: Optional[bool] = True if pull is True else None
        no_pull_arg: bool = pull is False

        try:
            rep = execute_mount_sync(
                entry,
                pull=pull_arg,
                no_pull=no_pull_arg,
                kb_root=resolved_kb_root,
                vector_store=reused_vs,
                bm25_index=reused_bm25,
                embed_available_fn=embed_fn,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("run_mount_auto_sync 异常 (mount=%s): %s", entry.name, exc)
            res = MountAutoSyncResult(
                name=entry.name,
                ok=False,
                action="error",
                error=str(exc),
            )
            _record_mount_result(resolved_state_dir, res, now_iso=now_iso)
            return res

        # 刷新进程内 NoteIndex 缓存：只读挂载库 load_note_by_id 完全依赖 NoteIndex 内存映射，
        # 即使复用了常驻 vector_store / bm25_index，也必须失效 NoteIndex 才能让新/重命名笔记立即可见。
        try:
            from ..note_index import invalidate_note_index

            invalidate_note_index(Path(entry.path))
        except Exception as exc:  # noqa: BLE001
            logger.warning("失效挂载库 NoteIndex 缓存失败 (mount=%s): %s", entry.name, exc)

        # 刷新常驻检索缓存：
        # - daemon 内未复用句柄或出现向量错误时精准失效单库句柄；
        # - 跨进程 CLI 调用时 best-effort POST /search/invalidate。
        cache_refreshed = reused_vs is not None or reused_bm25 is not None
        has_vector_error = any("vector" in e.lower() for e in rep.errors)
        if on_invalidate is not None and (cached_engine is None or has_vector_error):
            try:
                on_invalidate(entry.name)
                cache_refreshed = True
            except Exception as exc:  # noqa: BLE001
                logger.warning("失效常驻检索缓存失败 (mount=%s): %s", entry.name, exc)
        elif notify_daemon:
            if notify_daemon_invalidate_kb(entry.name):
                cache_refreshed = True

        fetch_warnings = [w for w in rep.warnings if "git fetch failed" in w.lower()]
        errors: List[str] = list(rep.errors)
        if fetch_warnings:
            errors.extend(fetch_warnings)

        ok = len(errors) == 0
        semantic_pending_count = getattr(rep, "semantic_pending_count", 0)
        action = resolve_mount_sync_action(
            ok=ok,
            semantic_skipped=rep.semantic_skipped,
            semantic_pending_count=semantic_pending_count,
        )
        res = MountAutoSyncResult(
            name=entry.name,
            ok=ok,
            action=action,
            strategy=rep.strategy,
            pulled=rep.pulled,
            commit=rep.commit,
            added=rep.added,
            updated=rep.updated,
            removed=rep.removed,
            relocated=rep.relocated,
            unchanged=rep.unchanged,
            semantic_skipped=rep.semantic_skipped,
            semantic_pending_count=semantic_pending_count,
            warnings=list(rep.warnings),
            error="; ".join(errors) if errors else None,
            synced_at=rep.synced_at,
            cache_refreshed=cache_refreshed,
        )
        _record_mount_result(resolved_state_dir, res, now_iso=now_iso)
        return res
