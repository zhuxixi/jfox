"""Daemon 自动升级运行状态持久化与跨进程单实例锁（#747）。

所有运行态持久化至 `~/.jfox-auto-upgrade/`（可通过环境变量 `JFOX_AUTO_UPGRADE_DIR` 覆盖）：
- `state.json`：最近检查、升级结果、待验证版本与按版本冷却表，经 `state.lock` + `atomic_write_json` 保护；
- `upgrade.lock`：非阻塞独占锁（`filelock.FileLock(timeout=0)`），防止并发重入升级。
"""

from __future__ import annotations

import json
import logging
import os
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional

from filelock import FileLock, Timeout

from ..utils import atomic_write_json

logger = logging.getLogger(__name__)

STATE_FILENAME = "state.json"
STATE_LOCK_FILENAME = "state.lock"
UPGRADE_LOCK_FILENAME = "upgrade.lock"
STATE_SCHEMA_VERSION = 1
_STATE_LOCK_TIMEOUT = 30.0


def default_auto_upgrade_dir() -> Path:
    """默认自动升级运行态目录，可由 JFOX_AUTO_UPGRADE_DIR 覆盖（测试隔离）。"""
    env = os.environ.get("JFOX_AUTO_UPGRADE_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".jfox-auto-upgrade"


@contextmanager
def acquire_upgrade_lock(state_dir: Path) -> Iterator[bool]:
    """尝试获取非阻塞升级独占锁；已被占用时返回 False 而非阻塞等待。"""
    base = Path(state_dir)
    base.mkdir(parents=True, exist_ok=True)
    lock_path = base / UPGRADE_LOCK_FILENAME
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
                logger.warning("释放 auto-upgrade 锁失败 (%s): %s", lock_path, exc)


@dataclass
class AutoUpgradeState:
    """后台自动升级持久化状态快照。"""

    schema_version: int = STATE_SCHEMA_VERSION
    last_check_at: Optional[str] = None
    last_remote_version: Optional[str] = None
    last_action: Optional[str] = None
    last_ok: Optional[bool] = None
    last_error: Optional[str] = None
    last_upgraded_from: Optional[str] = None
    last_upgraded_to: Optional[str] = None
    last_upgraded_at: Optional[str] = None
    pending_restart_version: Optional[str] = None
    pending_verify_version: Optional[str] = None
    consecutive_failures: int = 0
    blocked_versions: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> "AutoUpgradeState":
        if not isinstance(data, dict):
            return cls()
        raw_cf = data.get("consecutive_failures", 0)
        if isinstance(raw_cf, bool):
            cf = 0
        else:
            try:
                cf = max(0, int(raw_cf))
            except (TypeError, ValueError):
                cf = 0
        raw_blocked = data.get("blocked_versions")
        blocked: Dict[str, str] = {}
        if isinstance(raw_blocked, dict):
            for ver, ts in raw_blocked.items():
                if isinstance(ver, str) and ver.strip() and isinstance(ts, str) and ts.strip():
                    blocked[ver.strip()] = ts.strip()
        raw_ok = data.get("last_ok")
        last_ok = raw_ok if isinstance(raw_ok, bool) else None

        def _opt_str(key: str) -> Optional[str]:
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            return None

        return cls(
            schema_version=STATE_SCHEMA_VERSION,
            last_check_at=_opt_str("last_check_at"),
            last_remote_version=_opt_str("last_remote_version"),
            last_action=_opt_str("last_action"),
            last_ok=last_ok,
            last_error=_opt_str("last_error"),
            last_upgraded_from=_opt_str("last_upgraded_from"),
            last_upgraded_to=_opt_str("last_upgraded_to"),
            last_upgraded_at=_opt_str("last_upgraded_at"),
            pending_restart_version=_opt_str("pending_restart_version"),
            pending_verify_version=_opt_str("pending_verify_version"),
            consecutive_failures=cf,
            blocked_versions=blocked,
        )


def load_auto_upgrade_state(state_dir: Optional[Path] = None) -> AutoUpgradeState:
    """读取自动升级状态文件；文件缺失或损坏时安全回默认状态。"""
    base = Path(state_dir) if state_dir is not None else default_auto_upgrade_dir()
    state_path = base / STATE_FILENAME
    if not state_path.exists():
        return AutoUpgradeState()
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        return AutoUpgradeState.from_dict(raw)
    except (OSError, ValueError) as exc:
        logger.warning("读取 auto-upgrade 状态文件失败 (%s)，使用默认空态: %s", state_path, exc)
        return AutoUpgradeState()


def update_auto_upgrade_state(
    mutator: Callable[[AutoUpgradeState], None],
    *,
    state_dir: Optional[Path] = None,
) -> AutoUpgradeState:
    """在文件锁保护下读-改-原子写状态文件，返回更新后的状态对象。"""
    base = Path(state_dir) if state_dir is not None else default_auto_upgrade_dir()
    base.mkdir(parents=True, exist_ok=True)
    lock_path = base / STATE_LOCK_FILENAME
    state_path = base / STATE_FILENAME
    with FileLock(str(lock_path), timeout=_STATE_LOCK_TIMEOUT):
        state = load_auto_upgrade_state(base)
        mutator(state)
        atomic_write_json(state_path, state.to_dict())
        return state
