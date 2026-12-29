"""Git 自动同步运行状态持久化与跨进程文件锁（#702）。

所有运行态持久化至 `~/.jfox-git-sync/`（可通过环境变量 `JFOX_GIT_SYNC_DIR` 覆盖）：
- `state.json`：每库发布态与每挂载消费态，经 `state.lock` + `atomic_write_json` 保护；
- `locks/<kind>-<hash>.lock`：每目标非阻塞文件锁（`filelock.FileLock(timeout=0)`），
  不删除锁文件以兼容 Windows 句柄释放语义。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

from filelock import FileLock, Timeout

from ..utils import atomic_write_json

logger = logging.getLogger(__name__)

STATE_FILENAME = "state.json"
STATE_LOCK_FILENAME = "state.lock"
STATE_SCHEMA_VERSION = 1
_STATE_LOCK_TIMEOUT = 30.0


def default_git_sync_dir() -> Path:
    """默认运行状态目录，可由 JFOX_GIT_SYNC_DIR 覆盖（测试隔离）。"""
    env = os.environ.get("JFOX_GIT_SYNC_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".jfox-git-sync"


def _safe_lock_stem(kind: str, name: str) -> str:
    """将目标类型与库名映射为无路径穿越风险的稳定锁文件名。"""
    clean_kind = re.sub(r"[^a-zA-Z0-9_-]", "_", kind)[:24] or "sync"
    clean_name = re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:32] or "kb"
    digest = hashlib.sha256(f"{kind}:{name}".encode("utf-8")).hexdigest()[:12]
    return f"{clean_kind}-{clean_name}-{digest}.lock"


@contextmanager
def acquire_sync_lock(state_dir: Path, kind: str, name: str) -> Iterator[bool]:
    """尝试获取单目标非阻塞独占锁；已被占用时返回 False 而非阻塞等待。"""
    locks_dir = Path(state_dir) / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_path = locks_dir / _safe_lock_stem(kind, name)
    lock = FileLock(str(lock_path), timeout=0)
    acquired = False
    try:
        lock.acquire(timeout=0)
        acquired = True
    except Timeout:
        acquired = False
    try:
        yield acquired
    finally:
        if acquired:
            try:
                lock.release()
            except Exception as exc:  # noqa: BLE001
                logger.warning("释放同步锁失败 (%s): %s", lock_path, exc)


@dataclass
class RepoSyncState:
    """发布侧单个本地 Git 托管库的运行健康状态。"""

    last_sync_at: Optional[str] = None
    last_attempt_at: Optional[str] = None
    last_ok: Optional[bool] = None
    last_error: Optional[str] = None
    error_code: Optional[str] = None
    last_commit: Optional[str] = None
    last_action: Optional[str] = None
    first_change_seen_at: Optional[float] = None
    consecutive_failures: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> "RepoSyncState":
        if not isinstance(data, dict):
            return cls()
        raw_ok = data.get("last_ok")
        last_ok = raw_ok if isinstance(raw_ok, bool) else None
        raw_seen = data.get("first_change_seen_at")
        first_seen: Optional[float] = None
        if isinstance(raw_seen, (int, float)) and not isinstance(raw_seen, bool):
            first_seen = float(raw_seen)
        try:
            failures = max(0, int(data.get("consecutive_failures", 0)))
        except (TypeError, ValueError):
            failures = 0

        def _opt_str(key: str) -> Optional[str]:
            val = data.get(key)
            return val if isinstance(val, str) and val else None

        return cls(
            last_sync_at=_opt_str("last_sync_at"),
            last_attempt_at=_opt_str("last_attempt_at"),
            last_ok=last_ok,
            last_error=_opt_str("last_error"),
            error_code=_opt_str("error_code"),
            last_commit=_opt_str("last_commit"),
            last_action=_opt_str("last_action"),
            first_change_seen_at=first_seen,
            consecutive_failures=failures,
        )


@dataclass
class MountAutoSyncState:
    """消费侧单个只读挂载库的定时同步运行状态。"""

    last_sync_at: Optional[str] = None
    last_attempt_at: Optional[str] = None
    last_ok: Optional[bool] = None
    last_error: Optional[str] = None
    last_commit: Optional[str] = None
    last_action: Optional[str] = None
    strategy: Optional[str] = None
    added: int = 0
    updated: int = 0
    removed: int = 0
    semantic_skipped: bool = False
    semantic_pending_count: int = 0
    warnings: List[str] = field(default_factory=list)
    consecutive_failures: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> "MountAutoSyncState":
        if not isinstance(data, dict):
            return cls()
        raw_ok = data.get("last_ok")
        last_ok = raw_ok if isinstance(raw_ok, bool) else None
        raw_skip = data.get("semantic_skipped")
        semantic_skipped = raw_skip if isinstance(raw_skip, bool) else False

        def _opt_str(key: str) -> Optional[str]:
            val = data.get(key)
            return val if isinstance(val, str) and val else None

        def _safe_int(key: str) -> int:
            try:
                return max(0, int(data.get(key, 0)))
            except (TypeError, ValueError):
                return 0

        raw_warnings = data.get("warnings")
        warnings = (
            [w for w in raw_warnings if isinstance(w, str)]
            if isinstance(raw_warnings, list)
            else []
        )
        return cls(
            last_sync_at=_opt_str("last_sync_at"),
            last_attempt_at=_opt_str("last_attempt_at"),
            last_ok=last_ok,
            last_error=_opt_str("last_error"),
            last_commit=_opt_str("last_commit"),
            last_action=_opt_str("last_action"),
            strategy=_opt_str("strategy"),
            added=_safe_int("added"),
            updated=_safe_int("updated"),
            removed=_safe_int("removed"),
            semantic_skipped=semantic_skipped,
            semantic_pending_count=_safe_int("semantic_pending_count"),
            warnings=warnings,
            consecutive_failures=_safe_int("consecutive_failures"),
        )


@dataclass
class GitSyncState:
    """聚合同步状态快照。"""

    schema_version: int = STATE_SCHEMA_VERSION
    repos: Dict[str, RepoSyncState] = field(default_factory=dict)
    mounts: Dict[str, MountAutoSyncState] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repos": {k: v.to_dict() for k, v in sorted(self.repos.items())},
            "mounts": {k: v.to_dict() for k, v in sorted(self.mounts.items())},
        }

    @classmethod
    def from_dict(cls, data: Any) -> "GitSyncState":
        if not isinstance(data, dict):
            return cls()
        repos: Dict[str, RepoSyncState] = {}
        raw_repos = data.get("repos")
        if isinstance(raw_repos, dict):
            for k, v in raw_repos.items():
                if isinstance(k, str) and k:
                    repos[k] = RepoSyncState.from_dict(v)
        mounts: Dict[str, MountAutoSyncState] = {}
        raw_mounts = data.get("mounts")
        if isinstance(raw_mounts, dict):
            for k, v in raw_mounts.items():
                if isinstance(k, str) and k:
                    mounts[k] = MountAutoSyncState.from_dict(v)
        return cls(schema_version=STATE_SCHEMA_VERSION, repos=repos, mounts=mounts)


def _state_file(state_dir: Path) -> Path:
    return Path(state_dir) / STATE_FILENAME


def load_git_sync_state(state_dir: Optional[Path] = None) -> GitSyncState:
    """读取 state.json；缺失或损坏时返回空状态对象，绝不抛异常。"""
    root = Path(state_dir) if state_dir is not None else default_git_sync_dir()
    path = _state_file(root)
    if not path.exists():
        return GitSyncState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return GitSyncState.from_dict(raw)
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 git_sync state 失败，回退空状态 (%s): %s", path, exc)
        return GitSyncState()


def update_git_sync_state(
    mutator: Callable[[GitSyncState], None],
    state_dir: Optional[Path] = None,
) -> GitSyncState:
    """在 state.lock 互斥锁保护下执行读-改-写并原子落盘，防跨进程丢失更新。"""
    root = Path(state_dir) if state_dir is not None else default_git_sync_dir()
    root.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(root / STATE_LOCK_FILENAME), timeout=_STATE_LOCK_TIMEOUT)
    with lock:
        state = load_git_sync_state(root)
        mutator(state)
        atomic_write_json(_state_file(root), state.to_dict())
        return state
