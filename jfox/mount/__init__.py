"""外部 / Git 只读知识库挂载子系统（#536）。

提供只读挂载注册、目录过滤、Git/Content-Hash 双层增量索引同步及只读护栏。
"""

from .guard import ReadOnlyKnowledgeBaseError, assert_kb_writable

__all__ = ["ReadOnlyKnowledgeBaseError", "assert_kb_writable"]
