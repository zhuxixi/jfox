"""Daemon 后台定时自动升级与安全重启模块（#747）。"""

from .loop import auto_upgrade_loop, build_auto_upgrade_status_payload, run_auto_upgrade_tick
from .state import (
    AutoUpgradeState,
    default_auto_upgrade_dir,
    load_auto_upgrade_state,
    update_auto_upgrade_state,
)

__all__ = [
    "AutoUpgradeState",
    "auto_upgrade_loop",
    "build_auto_upgrade_status_payload",
    "default_auto_upgrade_dir",
    "load_auto_upgrade_state",
    "run_auto_upgrade_tick",
    "update_auto_upgrade_state",
]
