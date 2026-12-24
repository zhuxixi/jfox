"""Daemon 定时 Git 同步与只读挂载自动拉取子系统（#702）。

注意：顶层不导入重依赖（chromadb / networkx / watchdog），保持 CLI 惰性导入契约。
"""

from .state import (
    GitSyncState,
    MountAutoSyncState,
    RepoSyncState,
    default_git_sync_dir,
    load_git_sync_state,
)

__all__ = [
    "GitSyncState",
    "MountAutoSyncState",
    "RepoSyncState",
    "default_git_sync_dir",
    "load_git_sync_state",
]
