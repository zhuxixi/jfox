"""
知识库管理器 - 高级知识库操作

提供知识库的创建、删除、统计等功能
"""

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from .config import ZKConfig
from .global_config import (
    DEFAULT_KB_NAME,
    DEFAULT_KB_PATH,
    GlobalConfigManager,
    KnowledgeBaseEntry,
    get_global_config_manager,
)

logger = logging.getLogger(__name__)


def should_switch_default(name: str, explicit_default: Optional[bool]) -> bool:
    """决定 `jfox init` 创建知识库后是否切换全局 current 指针（#584）。

    规则：显式 --default / --no-default 优先；未显式指定时，仅规范库
    ``default`` 切换指针。防止临时库（测试/复现脚本）创建即劫持路由。
    """
    if explicit_default is not None:
        return explicit_default
    return name == DEFAULT_KB_NAME


@dataclass
class KBStats:
    """知识库统计信息"""

    name: str
    path: Path
    total_notes: int
    by_type: Dict[str, int]
    created: Optional[str] = None
    last_used: Optional[str] = None
    description: Optional[str] = None
    is_current: bool = False
    searchable: bool = True
    readonly: bool = False
    mount_type: Optional[str] = None
    mount_source: Optional[str] = None
    last_synced: Optional[str] = None
    owner: Optional[str] = None


class KnowledgeBaseManager:
    """
    知识库管理器

    提供知识库的完整生命周期管理：
    - 创建、删除、重命名
    - 统计信息
    - 切换默认知识库
    """

    def __init__(self, config_manager: Optional[GlobalConfigManager] = None):
        self.config_manager = config_manager or get_global_config_manager()

    def create(
        self,
        name: str,
        path: Optional[Path] = None,
        description: Optional[str] = None,
        set_as_default: bool = False,
    ) -> tuple[bool, str]:
        """
        创建新知识库

        Args:
            name: 知识库名称
            path: 存储路径（默认 ~/.zettelkasten/<name>/）
            description: 描述
            set_as_default: 是否设为默认

        Returns:
            (success, message)
        """
        # 检查名称是否已存在
        if self.config_manager.kb_exists(name):
            return False, f"Knowledge base '{name}' already exists"

        # 检查名称不与保留目录冲突（default KB 与挂载缓存的内部目录）
        reserved_names = {"notes", ".zk", ".mounts", ".zk_config.json"}
        if name.lower() in reserved_names:
            return False, f"Name '{name}' is reserved and cannot be used as a KB name"

        # 确定路径（统一管理到 ~/.zettelkasten/ 下）
        if path is None:
            if name == "default":
                path = DEFAULT_KB_PATH / "default"
            else:
                path = DEFAULT_KB_PATH / name

        path = path.expanduser().resolve()

        # 校验路径必须在统一管理目录下
        kb_root = DEFAULT_KB_PATH.resolve()
        try:
            path.relative_to(kb_root)
        except ValueError:
            return (
                False,
                f"Path '{path}' is outside managed directory '{kb_root}'. "
                f"All knowledge bases must be under {kb_root}/",
            )

        # 检查路径是否已被其他知识库使用
        for kb in self.config_manager.list_knowledge_bases():
            if Path(kb.path).resolve() == path:
                return False, f"Path '{path}' is already used by another knowledge base"

        # 创建目录结构
        try:
            config = ZKConfig(base_dir=path)
            config.ensure_dirs()

            # 添加到配置
            if not self.config_manager.add_knowledge_base(name, path, description):
                return False, "Failed to register knowledge base"

            # 设为默认（如果需要）
            if set_as_default:
                self.config_manager.set_default(name)

            return True, f"Created knowledge base '{name}' at {path}"

        except Exception as e:
            logger.error(f"Failed to create knowledge base: {e}")
            return False, str(e)

    def remove(self, name: str, delete_data: bool = False) -> tuple[bool, str]:
        """
        移除知识库

        Args:
            name: 知识库名称
            delete_data: 是否删除实际数据

        Returns:
            (success, message)
        """
        if not self.config_manager.kb_exists(name):
            return False, f"Knowledge base '{name}' not found"

        # 获取路径与条目（用于区分只读挂载库 #536）
        entry = self.config_manager.get_kb_entry(name)
        path = self.config_manager.get_kb_path(name)
        is_readonly = isinstance(entry, KnowledgeBaseEntry) and entry.readonly is True

        # 从配置中移除
        if not self.config_manager.remove_knowledge_base(name):
            return False, "Failed to unregister knowledge base"

        # #536 只读挂载库：只清理本机 .mounts/<name>/ 缓存，绝不删除外部源目录
        if is_readonly:
            cache_dir = DEFAULT_KB_PATH.expanduser() / ".mounts" / name
            if cache_dir.exists():
                shutil.rmtree(cache_dir, ignore_errors=True)
            return (
                True,
                f"Unmounted read-only KB '{name}' "
                f"(local cache cleaned; external source preserved at {path})",
            )

        # 删除数据（如果需要）
        if delete_data and path and path.exists():
            # 禁止删除 default KB 的数据目录，因为其他命名 KB 也在其中
            if name == DEFAULT_KB_NAME:
                return (
                    True,
                    f"Removed knowledge base '{name}' from config, "
                    f"but cannot delete data: default KB directory contains other KBs",
                )
            try:
                shutil.rmtree(path)
                return True, f"Removed knowledge base '{name}' and deleted all data"
            except Exception as e:
                return True, f"Removed knowledge base '{name}' but failed to delete data: {e}"

        return True, f"Removed knowledge base '{name}' (data preserved at {path})"

    def rename(self, old_name: str, new_name: str) -> tuple[bool, str]:
        """
        重命名知识库

        Args:
            old_name: 原名称
            new_name: 新名称

        Returns:
            (success, message)
        """
        if not self.config_manager.kb_exists(old_name):
            return False, f"Knowledge base '{old_name}' not found"

        if self.config_manager.kb_exists(new_name):
            return False, f"Knowledge base '{new_name}' already exists"

        if self.config_manager.rename_knowledge_base(old_name, new_name):
            return True, f"Renamed '{old_name}' to '{new_name}'"

        return False, "Failed to rename knowledge base"

    def switch(self, name: str) -> tuple[bool, str]:
        """
        切换默认知识库

        Args:
            name: 知识库名称

        Returns:
            (success, message)
        """
        if not self.config_manager.kb_exists(name):
            return False, f"Knowledge base '{name}' not found"

        entry = self.config_manager.get_kb_entry(name)
        if isinstance(entry, KnowledgeBaseEntry) and entry.readonly is True:
            return (
                False,
                f"Knowledge base '{name}' is mounted read-only and cannot be set as default",
            )

        # 更新最后使用时间
        self.config_manager.update_last_used(name)

        if self.config_manager.set_default(name):
            path = self.config_manager.get_kb_path(name)
            return True, f"Switched to '{name}' ({path})"

        return False, "Failed to switch knowledge base"

    def list_all(self) -> List[KBStats]:
        """
        列出所有知识库及其统计信息

        Returns:
            知识库统计信息列表
        """
        entries = self.config_manager.list_knowledge_bases()
        current = self.config_manager.get_default_kb_name()

        stats_list = []
        for entry in entries:
            stats = self._get_kb_stats(entry)
            stats.is_current = entry.name == current
            stats_list.append(stats)

        return stats_list

    def get_info(self, name: str) -> Optional[KBStats]:
        """
        获取知识库详细信息

        Args:
            name: 知识库名称

        Returns:
            知识库统计信息，不存在则返回 None
        """
        if not self.config_manager.kb_exists(name):
            return None

        entries = self.config_manager.list_knowledge_bases()
        for entry in entries:
            if entry.name == name:
                stats = self._get_kb_stats(entry)
                stats.is_current = name == self.config_manager.get_default_kb_name()
                return stats

        return None

    def _get_kb_stats(self, entry: KnowledgeBaseEntry) -> KBStats:
        """获取知识库统计信息（兼容只读挂载库自定义目录布局，#536）"""
        path = Path(entry.path)

        # 统计笔记数量
        total = 0
        by_type = {"fleeting": 0, "literature": 0, "permanent": 0, "session": 0}

        resolved_last_synced = entry.last_synced

        if entry.readonly:
            from .mount.state import load_mount_state

            cfg = ZKConfig.for_entry(entry)
            state = load_mount_state(cfg.zk_dir)
            if state is not None:
                if state.last_synced:
                    resolved_last_synced = state.last_synced
                for tf in state.files.values():
                    if tf.note_type:
                        by_type[tf.note_type] = by_type.get(tf.note_type, 0) + 1
                    total += 1
            elif path.exists():
                from .note_index import NoteIndex

                idx = NoteIndex(cfg)
                idx.rebuild()
                for meta in idx.get_all():
                    t_val = meta.type.value
                    by_type[t_val] = by_type.get(t_val, 0) + 1
                    total += 1
        elif path.exists():
            notes_dir = path / "notes"
            if notes_dir.exists():
                for note_type in ["fleeting", "literature", "permanent", "session"]:
                    type_dir = notes_dir / note_type
                    if type_dir.exists():
                        count = len(list(type_dir.glob("*.md")))
                        by_type[note_type] = count
                        total += count

        return KBStats(
            name=entry.name,
            path=path,
            total_notes=total,
            by_type=by_type,
            created=entry.created,
            last_used=entry.last_used,
            description=entry.description,
            is_current=False,
            searchable=entry.searchable,
            readonly=entry.readonly,
            mount_type=entry.mount_type,
            mount_source=entry.mount_source,
            last_synced=resolved_last_synced,
            owner=entry.owner,
        )

    def get_current_kb_info(self) -> Optional[KBStats]:
        """获取当前默认知识库信息"""
        current_name = self.config_manager.get_default_kb_name()
        return self.get_info(current_name)

    def ensure_default_exists(self) -> bool:
        """
        确保默认知识库存在，如果不存在则创建

        Returns:
            是否成功
        """
        default_name = self.config_manager.get_default_kb_name()

        if not self.config_manager.kb_exists(default_name):
            # 创建默认知识库
            path = self.config_manager.get_default_kb_path()
            success, _ = self.create(
                name=default_name,
                path=path,
                description="Default knowledge base",
                set_as_default=True,
            )
            return success

        return True


# 全局知识库管理器实例
_kb_manager: Optional[KnowledgeBaseManager] = None


def get_kb_manager() -> KnowledgeBaseManager:
    """获取知识库管理器实例"""
    global _kb_manager
    if _kb_manager is None:
        _kb_manager = KnowledgeBaseManager()
    return _kb_manager
