"""只读挂载知识库护栏（#536）。

在存储层与 CLI 入口统一拦截指向 readonly 挂载库的写操作，
确保外部源目录与只读语义绝对不被破坏。
"""

from __future__ import annotations

from typing import Optional

from ..config import ZKConfig, config


class ReadOnlyKnowledgeBaseError(PermissionError):
    """尝试写入或修改只读挂载知识库时抛出。"""

    def __init__(self, kb_name: str, operation: str = "write"):
        self.kb_name = kb_name
        self.operation = operation
        super().__init__(
            f"Knowledge base '{kb_name}' is mounted read-only; "
            f"'{operation}' operation is not allowed"
        )


def assert_kb_writable(
    kb_name: Optional[str] = None,
    *,
    cfg: Optional[ZKConfig] = None,
    operation: str = "write",
) -> None:
    """校验目标知识库是否可写；若为只读挂载库则立即抛 ReadOnlyKnowledgeBaseError。

    检查顺序：
    1. 显式传入 cfg 且 cfg.readonly 为真 → 拒绝；
    2. 显式传入 kb_name 时查全局注册表 entry.readonly → 拒绝；
    3. 均未显式传入时检查当前活跃全局 config.readonly → 拒绝。
    """
    if cfg is not None:
        if getattr(cfg, "readonly", False) is True:
            name = kb_name or cfg.base_dir.name
            raise ReadOnlyKnowledgeBaseError(name, operation)
        return

    if kb_name:
        from ..global_config import KnowledgeBaseEntry, get_global_config_manager

        entry = get_global_config_manager().get_kb_entry(kb_name)
        if isinstance(entry, KnowledgeBaseEntry) and entry.readonly is True:
            raise ReadOnlyKnowledgeBaseError(kb_name, operation)
        return

    if getattr(config, "readonly", False) is True:
        from ..config import current_kb_name

        raise ReadOnlyKnowledgeBaseError(current_kb_name(), operation)
