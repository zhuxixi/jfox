"""Embedding Backend - 支持 daemon 加速 + GPU (CUDA)"""

from __future__ import annotations

import importlib.util
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional

if TYPE_CHECKING:
    import numpy as np

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 语义组件可用性探测（#519 轻量化安装：sentence-transformers 拆入 [embed] extra）
# ---------------------------------------------------------------------------

_local_embed_available: Optional[bool] = None


def is_local_embed_available() -> bool:
    """本地 sentence-transformers 是否已安装。

    importlib.util.find_spec 探测（不执行 import，毫秒级），
    结果模块级缓存——包的安装状态在进程生命周期内不变。
    """
    global _local_embed_available
    if _local_embed_available is None:
        try:
            _local_embed_available = importlib.util.find_spec("sentence_transformers") is not None
        except Exception:
            _local_embed_available = False
    return _local_embed_available


def reset_embed_availability_cache() -> None:
    """清空本地探测缓存（测试后门）。"""
    global _local_embed_available
    _local_embed_available = None


def is_embedding_service_available() -> bool:
    """是否存在可用的 embedding 服务：本地组件或外部 daemon 任一可用。

    本地探测走缓存；daemon 状态每次实时检查（可起可停）。
    daemon 进程内部（JFOX_DAEMON_PROCESS）只看本地组件，不代理自己。
    """
    if is_local_embed_available():
        return True
    if os.environ.get("JFOX_DAEMON_PROCESS"):
        return False
    try:
        from .daemon.process import _get_daemon_url, is_daemon_running

        if not is_daemon_running():
            return False
        from .daemon.client import DaemonClient

        return DaemonClient(_get_daemon_url()).available
    except Exception:
        return False


class EmbedDependencyMissingError(RuntimeError):
    """本地语义组件缺失且无可用 daemon（#519）。message 含安装提示。"""


def format_embed_hint(context: str = "") -> str:
    """拼装统一安装提示文案（纯函数）。context 为场景前缀，如 '语义检索'。"""
    prefix = context if context else "该操作"
    return (
        f"[提示] {prefix}需要语义检索组件（jfox 核心为精简安装，未包含）。\n"
        '  GPU 机器:  uv tool install "jfox-cli[embed]"\n'
        '  CPU 机器:  UV_TORCH_BACKEND=cpu uv tool install "jfox-cli[embed]"\n'
        '  pip 用户:  pip install "jfox-cli[embed]"\n'
        "             （CPU 机器先执行: pip install torch --index-url "
        "https://download.pytorch.org/whl/cpu）\n"
        "补装后运行 `jfox index repair` 可补建语义索引（无需全量 rebuild）。"
    )


# 默认模型
_GPU_DEFAULT_MODEL = "BAAI/bge-m3"
_CPU_DEFAULT_MODEL = "BAAI/bge-small-zh-v1.5"


class EmbeddingBackend:
    """嵌入模型后端（支持 daemon 代理 + GPU 加速）"""

    def __init__(self, model_name: Optional[str] = None, device: str = "auto"):
        self.model_name = model_name  # None/"auto" 表示由 device 自动决定
        self.device = device
        self.model = None
        self._daemon_client = None  # 延迟初始化
        self._use_daemon: Optional[bool] = None  # None=未检测
        self._resolved_device: Optional[str] = None  # 实际解析后的设备
        self._resolved_dim: Optional[int] = None  # 实际嵌入维度

    def _resolve_device(self) -> str:
        """解析 device 字符串为实际设备名"""
        if self.device != "auto":
            return self.device
        try:
            import torch

            if torch.cuda.is_available():
                device_name = torch.cuda.get_device_name(0)
                logger.info(f"检测到 CUDA 可用 ({device_name}), 使用 GPU")
                return "cuda"
        except Exception:
            # ImportError: torch 未安装; 其他: CUDA 驱动异常等
            pass
        logger.info("CUDA 不可用, 使用 CPU")
        return "cpu"

    def _resolve_model_name(self, resolved_device: str) -> str:
        """根据 device 和用户配置决定使用哪个模型"""
        if self.model_name is not None and self.model_name != "auto":
            return self.model_name
        return _GPU_DEFAULT_MODEL if resolved_device == "cuda" else _CPU_DEFAULT_MODEL

    def _check_daemon(self) -> bool:
        """检测是否使用 daemon（仅检测一次，缓存结果）"""
        if self._use_daemon is not None:
            return self._use_daemon

        # daemon 进程内不应连接自己
        if os.environ.get("JFOX_DAEMON_PROCESS"):
            self._use_daemon = False
            return False

        try:
            from .daemon.process import _get_daemon_url, is_daemon_running

            if is_daemon_running():
                from .daemon.client import DaemonClient

                url = _get_daemon_url()
                client = DaemonClient(url)
                if client.available:
                    self._daemon_client = client
                    self._use_daemon = True
                    logger.info("使用远程 embedding daemon")
                    return True
        except Exception:
            pass

        self._use_daemon = False
        return False

    def _get_local_model_path(self) -> Optional[Path]:
        """获取本地模型目录路径（验证目录内包含有效模型文件）"""
        if not self.model_name or self.model_name == "auto":
            return None
        from .model_downloader import _WEIGHT_FILE_CANDIDATES, _get_local_model_path_for_name

        local = _get_local_model_path_for_name(self.model_name)
        if not local.exists():
            return None

        # 验证目录包含有效模型文件（config.json + 至少一个权重文件）
        has_config = (local / "config.json").exists()
        has_weight = any((local / candidate).exists() for candidate in _WEIGHT_FILE_CANDIDATES)
        return local if (has_config and has_weight) else None

    def load(self):
        """加载模型（支持 device 自动检测和 GPU 加速）"""
        if self.model is not None:
            return

        # 解析 device 和 model（即使 daemon 模式也需要，用于 status 显示）
        if self._resolved_device is None:
            self._resolved_device = self._resolve_device()
        if self.model_name is None or self.model_name == "auto":
            self.model_name = self._resolve_model_name(self._resolved_device)

        if self._check_daemon():
            return  # daemon 已持有模型，无需本地加载

        try:
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:  # #519 轻量化安装：本地语义组件缺失
                raise EmbedDependencyMissingError(format_embed_hint("加载本地嵌入模型")) from exc

            # Prefer local model dir; on miss, run ModelDownloader fallback chain
            # (HF -> ModelScope -> curl) before hard-loading via network (#374).
            local_path = self._get_local_model_path()
            if local_path is None:
                from .model_downloader import ModelDownloader

                if ModelDownloader(self.model_name).ensure_cached():
                    # Download may land in ~/.zettelkasten/.models/ — re-probe;
                    # if it landed in HF hub cache, fall through to name-based load.
                    local_path = self._get_local_model_path()
            if local_path is not None:
                self.model = SentenceTransformer(str(local_path), device=self._resolved_device)
            else:
                self.model = SentenceTransformer(self.model_name, device=self._resolved_device)
            self._resolved_dim = self.model.get_sentence_embedding_dimension()
            logger.info(
                f"模型已加载: {self.model_name} "
                f"(device={self._resolved_device}, dimension={self._resolved_dim})"
            )
        except Exception as e:
            logger.error(f"加载模型失败: {e}")
            raise

    def encode(
        self, texts: List[str], batch_size: int = 32, *, daemon_only: bool = False
    ) -> np.ndarray:
        """文本编码（优先使用 daemon）。

        daemon_only=True（#383 add 防重路径）：daemon 不可用或编码失败时直接抛异常，
        绝不回退本地模型加载（秒级延迟红线），由调用方闸门层降级。
        默认 False：既有行为不变（daemon 失败回退本地）。"""
        # 优先使用 daemon
        if self._check_daemon() and self._daemon_client is not None:
            try:
                return self._daemon_client.encode(texts, batch_size=batch_size)
            except Exception as e:
                if daemon_only:
                    raise
                logger.warning(f"Daemon 编码失败，回退到本地: {e}")
                self._use_daemon = False
        elif daemon_only:
            raise RuntimeError("embedding daemon 不可用（daemon_only 模式不回退本地模型）")

        if self.model is None:
            self.load()

        try:
            return self.model.encode(
                texts, batch_size=batch_size, show_progress_bar=False, convert_to_numpy=True
            )
        except Exception as e:
            logger.error(f"编码失败: {e}")
            raise

    def encode_single(self, text: str, *, daemon_only: bool = False) -> np.ndarray:
        """单文本编码"""
        return self.encode([text], daemon_only=daemon_only)[0]

    @property
    def dimension(self) -> int:
        """返回嵌入维度（动态读取）"""
        if self._resolved_dim is not None:
            return self._resolved_dim
        if self.model is not None:
            return self.model.get_sentence_embedding_dimension()
        # daemon 模式下从 daemon client 获取维度
        if self._daemon_client is not None:
            return self._daemon_client.dimension
        # 未加载时：如果 model_name 已确定，估算维度
        if self.model_name and self.model_name != "auto":
            if "bge-m3" in self.model_name or "bge-large" in self.model_name:
                return 1024
            if "bge-small-zh" in self.model_name:
                return 512
        return 512  # default bge-small-zh-v1.5 dimension

    @property
    def resolved_device(self) -> str:
        """实际使用的设备（auto 解析后）"""
        return self._resolved_device or "unknown"


# Global backend instance
_backend: Optional[EmbeddingBackend] = None


def get_backend() -> EmbeddingBackend:
    """获取全局 embedding 后端实例（从 config 读取配置）"""
    global _backend
    if _backend is None:
        from .config import config

        model_name = config.embedding_model
        if model_name == "auto":
            model_name = None  # 交给 EmbeddingBackend 根据 device 自动决定
        _backend = EmbeddingBackend(model_name=model_name, device=config.device)
    return _backend


def reset_backend():
    """重置全局 embedding 后端（用于测试或特殊场景）"""
    global _backend
    _backend = None
