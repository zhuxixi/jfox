"""配置管理"""

import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Tuple

import yaml
from rich.console import Console

logger = logging.getLogger(__name__)
_console = Console(stderr=True)


def get_default_kb_path() -> Path:
    """获取默认知识库路径（从全局配置）"""
    try:
        from .global_config import get_global_config_manager

        return get_global_config_manager().get_default_kb_path()
    except Exception:
        return Path.home() / ".zettelkasten" / "default"


def _parse_config_bool(value: Any, *, default: bool = False) -> bool:
    """容错解析布尔配置项（防止 YAML 手写 'false' 被 Python bool('false') 误判为 True）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value in (0, 1):
            return bool(value)
        return default
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("true", "1", "yes", "on"):
            return True
        if norm in ("false", "0", "no", "off"):
            return False
    logger.warning("Invalid boolean config value %r; falling back to %s", value, default)
    return default


@dataclass
class ZKConfig:
    """Zettelkasten 配置"""

    # 路径
    base_dir: Path = field(default_factory=get_default_kb_path)
    notes_dir: Path = field(init=False)
    zk_dir: Path = field(init=False)
    chroma_dir: Path = field(init=False)
    # #536 只读挂载分离路径与过滤规则（普通库保持 None/False/空元组）
    notes_dir_override: Optional[Path] = None
    zk_dir_override: Optional[Path] = None
    readonly: bool = False
    include_patterns: Tuple[str, ...] = ()
    exclude_patterns: Tuple[str, ...] = ()

    # Embedding 配置
    embedding_model: str = "auto"  # auto = 根据 device 自动选择模型
    embedding_dimension: int = 0  # 0 = 动态，由模型决定
    embedding_allow_remote_code: bool = False  # 默认禁 trust_remote_code（#718 / PR #729 A1）
    embedding_dtype: str = "auto"  # auto / fp16 / bf16 / fp32（#777）
    device: str = "auto"  # auto / cuda / cpu
    batch_size: int = 32

    # 检索配置
    default_semantic_top: int = 5
    default_graph_hops: int = 2
    similarity_threshold: float = 0.7

    # 同步配置
    auto_sync: bool = True
    sync_interval: int = 30  # 秒

    def __post_init__(self):
        self.notes_dir = (
            self.notes_dir_override
            if self.notes_dir_override is not None
            else self.base_dir / "notes"
        )
        self.zk_dir = (
            self.zk_dir_override if self.zk_dir_override is not None else self.base_dir / ".zk"
        )
        self.chroma_dir = self.zk_dir / "chroma_db"
        self.embedding_allow_remote_code = _parse_config_bool(
            self.embedding_allow_remote_code, default=False
        )
        from .model_adapter import normalize_embedding_dtype

        self.embedding_dtype = normalize_embedding_dtype(
            self.embedding_dtype, default="auto", strict=False
        )

    def ensure_dirs(self):
        """确保目录存在（只读挂载库绝不触碰源 notes_dir，仅建本机缓存目录 #536）"""
        if self.readonly:
            dirs = [
                self.zk_dir,
                self.chroma_dir,
                self.zk_dir / "cache",
            ]
        else:
            dirs = [
                self.notes_dir / "fleeting",
                self.notes_dir / "literature",
                self.notes_dir / "permanent",
                self.notes_dir / "session",
                self.zk_dir,
                self.chroma_dir,
                self.zk_dir / "cache",
            ]
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)

    def save(self, path: Optional[Path] = None):
        """保存配置到文件"""
        if path is None:
            path = self.zk_dir / "config.yaml"

        config_dict = {
            "base_dir": str(self.base_dir),
            "embedding_model": self.embedding_model,
            "embedding_dimension": self.embedding_dimension,
            "embedding_allow_remote_code": self.embedding_allow_remote_code,
            "embedding_dtype": self.embedding_dtype,
            "device": self.device,
            "batch_size": self.batch_size,
            "default_semantic_top": self.default_semantic_top,
            "default_graph_hops": self.default_graph_hops,
            "similarity_threshold": self.similarity_threshold,
            "auto_sync": self.auto_sync,
            "sync_interval": self.sync_interval,
        }

        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(config_dict, f, allow_unicode=True, sort_keys=False)

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "ZKConfig":
        """从文件加载配置"""
        # 首先获取默认知识库路径
        default_path = get_default_kb_path()

        if path is None:
            path = default_path / ".zk" / "config.yaml"

        if not path.exists():
            return cls(base_dir=default_path)

        with open(path, "r", encoding="utf-8") as f:
            config_dict = yaml.safe_load(f)

        # 转换路径
        if "base_dir" in config_dict:
            config_dict["base_dir"] = Path(config_dict["base_dir"])
        else:
            config_dict["base_dir"] = default_path

        return cls(**config_dict)

    @classmethod
    def for_kb(cls, kb_path: Path) -> "ZKConfig":
        """为指定知识库创建配置"""
        return cls(base_dir=kb_path)

    @classmethod
    def for_entry(cls, entry: Any, *, kb_root: Optional[Path] = None) -> "ZKConfig":
        """由全局注册表 KnowledgeBaseEntry 统一构建配置（#536）。

        - 普通本地库：notes_dir=<path>/notes, zk_dir=<path>/.zk, readonly=False；
        - 只读挂载库：notes_dir 优先 <path>/notes 否则 <path> 根，zk_dir 落在
          <kb_root>/.mounts/<name>/.zk（绝不写入源仓），readonly=True 并附过滤规则。
        """
        source_dir = Path(entry.path).expanduser()
        if getattr(entry, "readonly", False) is not True:
            return cls(base_dir=source_dir)

        from .global_config import DEFAULT_KB_PATH

        root = (kb_root if kb_root is not None else DEFAULT_KB_PATH).expanduser()
        cache_zk_dir = root / ".mounts" / entry.name / ".zk"
        notes_candidate = source_dir / "notes"
        notes_root = notes_candidate if notes_candidate.is_dir() else source_dir
        return cls(
            base_dir=source_dir,
            notes_dir_override=notes_root,
            zk_dir_override=cache_zk_dir,
            readonly=True,
            include_patterns=tuple(getattr(entry, "mount_include", ()) or ()),
            exclude_patterns=tuple(getattr(entry, "mount_exclude", ()) or ()),
        )


# 全局配置实例（动态获取当前默认知识库）
def get_config() -> ZKConfig:
    """获取当前默认知识库的配置"""
    return ZKConfig.load()


# 为了向后兼容，保留 config 变量，但使用动态获取
config = get_config()


def _reset_singletons():
    """重置所有缓存的单例（搜索引擎、向量存储、BM25 索引、embedding 后端、元数据索引）"""
    import importlib

    # daemon 进程内 embedding backend 由 /encode 与常驻检索共享，跨库共用同一模型；
    # use_kb() 切库时跳过 reset_backend，避免下一次检索重新加载模型（#611 项 1）。
    in_daemon = bool(os.environ.get("JFOX_DAEMON_PROCESS"))
    targets = [
        (".bm25_index", "reset_bm25_index"),
        (".search_engine", "reset_search_engine"),
        (".vector_store", "reset_vector_store"),
        (".note_index", "reset_note_index"),
    ]
    if not in_daemon:
        targets.insert(3, (".embedding_backend", "reset_backend"))

    for module_name, fn_name in targets:
        try:
            module = importlib.import_module(module_name, package="jfox")
            getattr(module, fn_name)()
        except Exception:
            pass


@contextmanager
def use_kb(kb_name: Optional[str] = None):
    """
    临时使用指定知识库的上下文管理器

    用法:
        with use_kb("work"):
            # 在这个上下文中，操作都在 work 知识库上
            note = create_note(...)

    优先级: --kb > JFOX_KB > 全局配置 default
    当 kb_name 为 None 时，会先检查 JFOX_KB 环境变量，
    若未设置则使用全局配置中的默认知识库。

    Args:
        kb_name: 知识库名称，None 表示使用当前默认知识库

    Raises:
        ValueError: 知识库不存在
    """
    resolved_from_env = False

    if not kb_name:
        env_kb = os.environ.get("JFOX_KB", "").strip()
        if env_kb:
            kb_name = env_kb
            resolved_from_env = True
        else:
            from .kb_manager import get_kb_manager

            manager = get_kb_manager()
            default_name = manager.config_manager.get_default_kb_name()
            if not manager.config_manager.update_last_used(default_name):
                logger.warning(f"Failed to update last_used for default KB '{default_name}'")

            yield
            return

    from .kb_manager import get_kb_manager

    manager = get_kb_manager()

    if not manager.config_manager.kb_exists(kb_name):
        raise ValueError(f"Knowledge base '{kb_name}' not found")

    # 保存原始配置
    original_base_dir = config.base_dir
    original_notes_dir = config.notes_dir
    original_zk_dir = config.zk_dir
    original_chroma_dir = config.chroma_dir
    original_readonly = config.readonly
    original_include = config.include_patterns
    original_exclude = config.exclude_patterns

    try:
        # 切换到目标知识库（统一走 ZKConfig.for_entry 兼容只读挂载库 #536）
        from .global_config import KnowledgeBaseEntry

        entry = manager.config_manager.get_kb_entry(kb_name)
        if isinstance(entry, KnowledgeBaseEntry):
            target_cfg = ZKConfig.for_entry(entry)
            config.base_dir = target_cfg.base_dir
            config.notes_dir = target_cfg.notes_dir
            config.zk_dir = target_cfg.zk_dir
            config.chroma_dir = target_cfg.chroma_dir
            config.readonly = target_cfg.readonly
            config.include_patterns = target_cfg.include_patterns
            config.exclude_patterns = target_cfg.exclude_patterns
        else:
            kb_path = manager.config_manager.get_kb_path(kb_name)
            config.base_dir = kb_path
            config.notes_dir = kb_path / "notes"
            config.zk_dir = kb_path / ".zk"
            config.chroma_dir = config.zk_dir / "chroma_db"
            config.readonly = False
            config.include_patterns = ()
            config.exclude_patterns = ()

        # 更新最后使用时间
        if not manager.config_manager.update_last_used(kb_name):
            logger.warning(f"Failed to update last_used for KB '{kb_name}'")

        # 重置索引和搜索引擎（使用新的知识库路径）
        _reset_singletons()

        if resolved_from_env:
            _console.print(
                f"Using knowledge base '{kb_name}' (from JFOX_KB environment variable)",
                style="dim",
            )

        yield
    finally:
        # 恢复原始配置
        config.base_dir = original_base_dir
        config.notes_dir = original_notes_dir
        config.zk_dir = original_zk_dir
        config.chroma_dir = original_chroma_dir
        config.readonly = original_readonly
        config.include_patterns = original_include
        config.exclude_patterns = original_exclude

        # 重置单例，下次访问会用恢复后的配置重建
        _reset_singletons()


def current_kb_name() -> str:
    """返回当前生效知识库的注册名（#584）。

    优先级：按 active base_dir 在注册表中反查 > JFOX_KB > 目录名。
    反查可正确处理目录名为 ``kb`` 的自定义路径（测试库形态
    ``zk_test_xxx/kb``）。
    """
    base = Path(config.base_dir).resolve()
    env_kb = os.environ.get("JFOX_KB", "").strip()
    try:
        from .kb_manager import get_kb_manager

        for entry in get_kb_manager().config_manager.list_knowledge_bases():
            if Path(entry.path).resolve() == base:
                return entry.name
    except Exception:
        logger.warning("current_kb_name: KB registry lookup failed", exc_info=True)
    return env_kb or base.name
