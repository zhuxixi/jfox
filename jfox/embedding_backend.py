"""Embedding Backend - 支持多模型适配层、daemon 加速 + GPU (CUDA)"""

from __future__ import annotations

import importlib.util
import logging
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple
from unittest.mock import NonCallableMock

from .index_state import RuntimeModelIdentity
from .model_adapter import (
    EncodeMode,
    IncompatibleModelError,  # noqa: F401 - re-exported for callers
    ModelProfile,
    build_st_init_spec,
    compute_adapter_fingerprint,
    detect_daemon_drift,
    get_builtin_profile,
    get_installed_model_types,
    normalize_embedding_dtype,
    prepare_encode_call,
    resolve_embedding_dtype_preference,
    resolve_model_profile,
    validate_encode_inputs,
)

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


class ModelNotCachedError(RuntimeError):
    """离线模式下未命中本地或 HF Hub 完整模型缓存（#719）。"""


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
_TRUST_REMOTE_CODE_ENV = "JFOX_EMBED_TRUST_REMOTE_CODE"
_EMBED_DTYPE_ENV = "JFOX_EMBED_DTYPE"


def resolve_allow_remote_code(config_flag: Any, env_value: Optional[str]) -> bool:
    """解析是否允许 trust_remote_code（纯函数，fail-closed，#718 / PR #729 A1）。

    优先级：显式环境变量 JFOX_EMBED_TRUST_REMOTE_CODE > ZKConfig.embedding_allow_remote_code > False。
    非法布尔字符串一律 fail-closed 返回 False 并记 WARNING。
    """
    if env_value is not None and isinstance(env_value, str) and env_value.strip():
        norm = env_value.strip().lower()
        if norm in ("1", "true", "yes", "on"):
            return True
        if norm in ("0", "false", "no", "off"):
            return False
        logger.warning(
            "Invalid %s=%r; failing closed to allow_remote_code=False",
            _TRUST_REMOTE_CODE_ENV,
            env_value,
        )
        return False

    if isinstance(config_flag, bool):
        return config_flag
    if isinstance(config_flag, str):
        norm = config_flag.strip().lower()
        if norm in ("1", "true", "yes", "on"):
            return True
        if norm in ("0", "false", "no", "off"):
            return False
    return False


def resolve_runtime_identity_from_backend(backend: Any) -> RuntimeModelIdentity:
    """从后端对象安全提取当前运行模型身份（纯只读、绝不触发模型加载或 HTTP 请求）。

    针对 #718 B4 陷阱：当处于 daemon 代理态（backend.model is None 且 _use_daemon=True）时，
    仅从 daemon_client 读取 /health 缓存字段（旧版 daemon 缺 adapter_fingerprint 时保留 None，
    绝不回落 backend.adapter_fingerprint 对 'auto' 计算伪指纹）；同时防御 NonCallableMock。
    """
    if backend is None or isinstance(backend, NonCallableMock):
        return RuntimeModelIdentity(source="unknown")

    def _clean_model(val: Any) -> Optional[str]:
        if not isinstance(val, str):
            return None
        s = val.strip()
        if not s or s.lower() in ("auto", "unknown", "unavailable"):
            return None
        return s

    def _clean_fp(val: Any) -> Optional[str]:
        if not isinstance(val, str):
            return None
        s = val.strip()
        return s if s else None

    def _clean_dim(val: Any) -> Optional[int]:
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            return None
        return val

    model_obj = getattr(backend, "model", None)
    use_daemon = getattr(backend, "_use_daemon", None) is True
    daemon_client = getattr(backend, "_daemon_client", None)

    if model_obj is None and use_daemon and daemon_client is not None:
        if isinstance(daemon_client, NonCallableMock):
            return RuntimeModelIdentity(source="unknown")
        rem_model = _clean_model(getattr(daemon_client, "health_model", None))
        rem_fp = _clean_fp(getattr(daemon_client, "adapter_fingerprint", None))
        dim_from_health = getattr(daemon_client, "_dimension_from_health", True) is True
        rem_dim = _clean_dim(getattr(daemon_client, "dimension", None)) if dim_from_health else None
        return RuntimeModelIdentity(
            model=rem_model,
            adapter_fingerprint=rem_fp,
            dimension=rem_dim,
            source="daemon",
        )

    local_model = _clean_model(getattr(backend, "model_name", None))
    resolved_dim = _clean_dim(getattr(backend, "_resolved_dim", None))
    model_loaded = model_obj is not None
    local_fp: Optional[str] = None

    if model_loaded:
        if resolved_dim is None:
            resolved_dim = _clean_dim(getattr(backend, "dimension", None))
        local_fp = _clean_fp(getattr(backend, "adapter_fingerprint", None))
        source: str = "local"
    elif isinstance(backend, EmbeddingBackend):
        # 未加载的真实 EmbeddingBackend：严禁落回 backend.dimension 的默认 512，
        # 也严禁对未探测本地目录的自定义模型（source=="fallback"）猜测适配指纹（#718）。
        prof = backend.profile
        profile_reliable = (
            backend._resolved_profile is not None
            or backend._explicit_profile is not None
            or prof.source != "fallback"
        )
        if profile_reliable:
            if resolved_dim is None:
                cand_dim = (
                    prof.truncate_dim if prof.truncate_dim is not None else prof.default_dimension
                )
                resolved_dim = _clean_dim(cand_dim)
            local_fp = _clean_fp(compute_adapter_fingerprint(prof))
        source = "config" if (local_model is not None or local_fp is not None) else "unknown"
    else:
        if resolved_dim is None and local_model is not None:
            resolved_dim = _clean_dim(getattr(backend, "dimension", None))
        if local_model is not None:
            local_fp = _clean_fp(getattr(backend, "adapter_fingerprint", None))
        source = "config" if (local_model is not None or local_fp is not None) else "unknown"

    return RuntimeModelIdentity(
        model=local_model,
        adapter_fingerprint=local_fp,
        dimension=resolved_dim,
        source=source,  # type: ignore[arg-type]
    )


class EmbeddingBackend:
    """嵌入模型后端（支持多模型适配层、daemon 代理 + GPU 加速）"""

    def __init__(
        self,
        model_name: Optional[str] = None,
        device: str = "auto",
        *,
        profile: Optional[ModelProfile] = None,
        allow_remote_code: bool = False,
        embedding_dtype: str = "auto",
        use_daemon: bool = True,
        offline: bool = False,
    ):
        self.model_name = model_name  # None/"auto" 表示由 device 自动决定
        # 固化初始配置模型名（不被 load() 的 device 自动推断原地覆盖，供漂移检测使用 #718 B4）
        self._configured_model_name: Optional[str] = model_name
        self.device = device
        self._explicit_profile = profile
        self._allow_remote_code = allow_remote_code
        self._embedding_dtype = normalize_embedding_dtype(
            embedding_dtype, default="auto", strict=False
        )
        self._allow_daemon = bool(use_daemon)
        self._offline = bool(offline)
        self._resolved_profile: Optional[ModelProfile] = None
        self.model = None
        self._daemon_client = None  # 延迟初始化
        self._use_daemon: Optional[bool] = None  # None=未检测
        self._resolved_device: Optional[str] = None  # 实际解析后的设备
        self._resolved_dim: Optional[int] = None  # 实际嵌入维度
        self._loaded_dtype: Optional[str] = None  # 实际加载权重精度（#719）
        self._loaded_max_seq_length: Optional[int] = None  # 实际模型上下文长度（#719）
        self._loaded_probe_dir: Optional[Path] = None  # 实际命中模型目录（#719）
        self.last_daemon_drift_warning: Optional[str] = None
        self._drift_warned_message: Optional[str] = None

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

    @staticmethod
    def _get_cuda_capability(device: str) -> Optional[Tuple[int, int]]:
        """查询目标 CUDA 设备的 Compute Capability（支持 cuda 与 cuda:N；无 torch 或非 CUDA 返回 None）。"""
        if not device.startswith("cuda"):
            return None
        try:
            index = 0
            if ":" in device:
                index = int(device.split(":", 1)[1])
            import torch

            if not torch.cuda.is_available():
                return None
            cap = torch.cuda.get_device_capability(index)
            return (int(cap[0]), int(cap[1]))
        except Exception:
            return None

    @staticmethod
    def _parse_major_minor(version_str: str) -> Optional[Tuple[int, int]]:
        """从版本号字符串解析 (major, minor) 元组（不依赖第三方 packaging）。"""
        match = re.match(r"^\s*(\d+)\.(\d+)", version_str)
        if not match:
            return None
        return (int(match.group(1)), int(match.group(2)))

    @classmethod
    def _detect_transformers_dtype_kwarg(cls) -> str:
        """根据已安装 transformers 版本选择 dtype（>=4.56）还是 torch_dtype（旧版）。

        transformers 5.x 的 PreTrainedModel.from_pretrained 通过 **kwargs 动态 pop('dtype')，
        inspect.signature 无法直接看到该键，因此按版本号解析更可靠。
        """
        try:
            import transformers

            ver = cls._parse_major_minor(getattr(transformers, "__version__", ""))
            if ver is not None and ver >= (4, 56):
                return "dtype"
        except Exception:
            pass
        return "torch_dtype"

    @classmethod
    def _materialize_st_kwargs(
        cls, st_kwargs: Dict[str, Any], dtype_name: Optional[str]
    ) -> Dict[str, Any]:
        """将声明式初始化规格物化为 SentenceTransformer 构造参数。

        默认模型（st_kwargs={} 且 dtype_name=None）返回空字典，确保不传多余参数。
        """
        kwargs: Dict[str, Any] = dict(st_kwargs)
        if dtype_name is None:
            return kwargs

        dtype_value: Any = dtype_name
        try:
            import torch

            dtype_value = getattr(torch, dtype_name, dtype_name)
        except Exception:
            pass

        dtype_key = cls._detect_transformers_dtype_kwarg()
        model_kwargs = dict(kwargs.get("model_kwargs") or {})
        model_kwargs[dtype_key] = dtype_value
        kwargs["model_kwargs"] = model_kwargs
        return kwargs

    def _check_daemon_drift(
        self,
        *,
        encode_mode: EncodeMode = "document",
        has_title_or_content: bool = False,
    ) -> Optional[str]:
        """检测运行中 daemon 是否与显式配置或非对称编码协议漂移（去重记 WARNING）。"""
        client = self._daemon_client
        if client is None or isinstance(client, NonCallableMock):
            return None
        raw_model = getattr(client, "health_model", None)
        remote_model = raw_model if isinstance(raw_model, str) else None
        raw_fp = getattr(client, "adapter_fingerprint", None)
        remote_fp = raw_fp if isinstance(raw_fp, str) else None

        expected_profile: Optional[ModelProfile] = self._explicit_profile
        if (
            expected_profile is None
            and isinstance(self._configured_model_name, str)
            and self._configured_model_name.strip()
            and self._configured_model_name.strip().lower() != "auto"
        ):
            candidate_profile = resolve_model_profile(
                self._configured_model_name.strip(),
                allow_remote_code=self._allow_remote_code,
            )
            if candidate_profile.source != "fallback":
                expected_profile = candidate_profile

        warning = detect_daemon_drift(
            self._configured_model_name,
            expected_profile,
            remote_model,
            remote_fp,
            encode_mode=encode_mode,
            has_title_or_content=has_title_or_content,
        )
        self.last_daemon_drift_warning = warning
        if warning and warning != self._drift_warned_message:
            logger.warning("%s", warning)
            self._drift_warned_message = warning
        return warning

    def _check_daemon(self) -> bool:
        """检测是否使用 daemon（仅检测一次，缓存结果）"""
        if self._use_daemon is not None:
            return self._use_daemon

        # 显式禁连 daemon（如 #719 隔离评测 worker）或 daemon 进程内不应连接自己
        if not self._allow_daemon or os.environ.get("JFOX_DAEMON_PROCESS"):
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
                    self._check_daemon_drift()
                    logger.info("使用远程 embedding daemon")
                    return True
        except Exception:
            pass

        self._use_daemon = False
        return False

    def _get_local_model_path(self) -> Optional[Path]:
        """获取本地模型目录路径（验证目录内包含有效单文件或分片权重与 config.json）"""
        if not self.model_name or self.model_name == "auto":
            return None
        from .model_downloader import _get_local_model_path_for_name, has_valid_model_weights

        local = _get_local_model_path_for_name(self.model_name)
        if not local.exists():
            return None

        has_config = (local / "config.json").is_file()
        has_weight = has_valid_model_weights(local)
        return local if (has_config and has_weight) else None

    def _guard_incomplete_local_model_dir(
        self, local_path: Optional[Path], *, attempt_repair: bool = True
    ) -> Optional[Path]:
        """防护缺少完整 SBERT modules.json 的遗留本地目录静默退化为 Mean Pooling（#731）。

        策略：
        1. 本地目录具备完整 SBERT 模块清单时直接沿用；
        2. 否则若 HF Hub 已有完整缓存（权重 + SBERT 模块清单齐全），打告警并回退至 HF Hub；
        3. 否则在允许时尝试原子补齐一次，补齐失败仍允许降级加载并输出明确 WARNING。
        """
        if local_path is None or not self.model_name:
            return local_path

        from .model_downloader import (
            ModelDownloader,
            find_hf_hub_snapshot_dir,
            has_complete_sbert_modules,
            has_valid_model_weights,
        )

        if has_complete_sbert_modules(local_path):
            return local_path

        hf_snap = find_hf_hub_snapshot_dir(self.model_name)
        if (
            hf_snap is not None
            and has_valid_model_weights(hf_snap)
            and has_complete_sbert_modules(hf_snap)
        ):
            logger.warning(
                "本地模型目录 %s 缺少完整的 SBERT modules.json/子模块配置，"
                "改用完整的 HuggingFace Hub 缓存: %s",
                local_path,
                hf_snap,
            )
            return hf_snap

        if attempt_repair:
            try:
                if ModelDownloader(self.model_name).repair_local_sbert_modules():
                    logger.info("已为遗留本地模型目录补齐 SBERT modules.json: %s", local_path)
                    return local_path
            except Exception as exc:
                logger.debug("补齐遗留本地模型目录 SBERT modules.json 失败: %s", exc)

        logger.warning(
            "本地模型目录 %s 缺少完整的 SBERT modules.json/子模块配置且未能自动补齐；"
            "SentenceTransformer 将回退默认 Mean Pooling，可能与标准池化/归一化向量空间不一致，"
            "建议补齐缓存后执行 `jfox index rebuild`",
            local_path,
        )
        return local_path

    def load(self):
        """加载模型（支持多模型画像、安全自动探测、device 自动检测与 GPU 加速）"""
        if self.model is not None:
            return

        # 解析 device 和 model（即使 daemon 模式也需要，用于 status 显示）
        if self._resolved_device is None:
            self._resolved_device = self._resolve_device()
        if self.model_name is None or self.model_name == "auto":
            self.model_name = self._resolve_model_name(self._resolved_device)

        if self._check_daemon():
            if self._resolved_profile is None:
                self._resolved_profile = resolve_model_profile(
                    self.model_name,
                    explicit_profile=self._explicit_profile,
                    allow_remote_code=self._allow_remote_code,
                )
            return  # daemon 已持有模型，无需本地加载

        try:
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:  # #519 轻量化安装：本地语义组件缺失
                raise EmbedDependencyMissingError(format_embed_hint("加载本地嵌入模型")) from exc

            from .model_downloader import (
                ModelDownloader,
                find_hf_hub_snapshot_dir,
                has_valid_model_weights,
            )

            # Prefer local model dir; on miss, run ModelDownloader fallback chain
            # (HF -> ModelScope -> curl) unless offline=True (#374 / #719).
            local_path = self._get_local_model_path()
            downloaded_now = False
            hf_snap_offline: Optional[Path] = None
            if self._offline:
                if local_path is None:
                    cand_snap = find_hf_hub_snapshot_dir(self.model_name)
                    if (
                        cand_snap is not None
                        and (cand_snap / "config.json").is_file()
                        and has_valid_model_weights(cand_snap)
                    ):
                        hf_snap_offline = cand_snap
                    else:
                        raise ModelNotCachedError(
                            f"离线模式下未找到模型 '{self.model_name}' 的完整本地缓存"
                            "（需同时具备 config.json 与有效权重）"
                        )
            elif local_path is None:
                if ModelDownloader(self.model_name).ensure_cached():
                    # Download may land in ~/.zettelkasten/.models/ — re-probe;
                    # if it landed in HF hub cache, fall through to name-based load.
                    local_path = self._get_local_model_path()
                    downloaded_now = True

            local_path = self._guard_incomplete_local_model_dir(
                local_path, attempt_repair=(not downloaded_now and not self._offline)
            )

            probe_dir = (
                local_path
                if local_path is not None
                else (
                    hf_snap_offline
                    if hf_snap_offline is not None
                    else find_hf_hub_snapshot_dir(self.model_name)
                )
            )
            self._loaded_probe_dir = probe_dir
            self._resolved_profile = resolve_model_profile(
                self.model_name,
                probe_dir=probe_dir,
                explicit_profile=self._explicit_profile,
                installed_model_types=get_installed_model_types(),
                allow_remote_code=self._allow_remote_code,
            )

            cuda_cap = self._get_cuda_capability(self._resolved_device)
            st_kwargs, dtype_name = build_st_init_spec(
                self._resolved_profile,
                device=self._resolved_device,
                cuda_capability=cuda_cap,
                allow_remote_code=self._allow_remote_code,
                preferred_dtype=self._embedding_dtype,
            )
            init_kwargs = self._materialize_st_kwargs(st_kwargs, dtype_name)

            if local_path is not None:
                source = str(local_path)
            elif hf_snap_offline is not None:
                source = str(hf_snap_offline)
            else:
                source = self.model_name
            if init_kwargs:
                self.model = SentenceTransformer(
                    source, device=self._resolved_device, **init_kwargs
                )
            else:
                self.model = SentenceTransformer(source, device=self._resolved_device)

            if self._loaded_probe_dir is None:
                self._loaded_probe_dir = find_hf_hub_snapshot_dir(self.model_name)

            self._loaded_dtype = self._inspect_model_dtype(self.model, fallback=dtype_name)
            raw_max_seq = getattr(self.model, "max_seq_length", None)
            if (
                isinstance(raw_max_seq, int)
                and not isinstance(raw_max_seq, bool)
                and raw_max_seq > 0
            ):
                self._loaded_max_seq_length = raw_max_seq
            else:
                self._loaded_max_seq_length = self._resolved_profile.max_seq_length

            model_dim = self.model.get_sentence_embedding_dimension()
            self._resolved_dim = (
                self._resolved_profile.truncate_dim
                if self._resolved_profile.truncate_dim is not None
                else model_dim
            )
            logger.info(
                f"模型已加载: {self.model_name} "
                f"(device={self._resolved_device}, dtype={self._loaded_dtype}, "
                f"dimension={self._resolved_dim}, "
                f"profile_source={self._resolved_profile.source})"
            )
        except Exception as e:
            logger.error(f"加载模型失败: {e}")
            raise

    def encode(
        self,
        texts: List[str],
        batch_size: int = 32,
        *,
        daemon_only: bool = False,
        mode: EncodeMode = "document",
        titles: Optional[Sequence[Optional[str]]] = None,
        contents: Optional[Sequence[str]] = None,
    ) -> np.ndarray:
        """文本编码（优先使用 daemon，支持 query/document 语义分离）。

        daemon_only=True（#383 add 防重路径）：daemon 不可用或编码失败时直接抛异常，
        绝不回退本地模型加载（秒级延迟红线），由调用方闸门层降级。
        默认 False：既有行为不变（daemon 失败回退本地）。"""
        # 入口前置校验，避免非法长度穿透到 daemon 造成 500 或毒化 _use_daemon 缓存
        validate_encode_inputs(texts, mode=mode, titles=titles, contents=contents)

        # 优先使用 daemon
        if self._check_daemon() and self._daemon_client is not None:
            self._check_daemon_drift(
                encode_mode=mode,
                has_title_or_content=(titles is not None or contents is not None),
            )
            from .daemon.client import DaemonEncodeError
            from .encode_scheduler import CudaOomSingleItemError, encode_with_oom_backoff

            def _call_daemon_chunk(
                sub_texts: List[str],
                cur_bs: int,
                sub_titles: Optional[List[Optional[str]]],
                sub_contents: Optional[List[str]],
            ) -> np.ndarray:
                if mode == "document" and sub_titles is None and sub_contents is None:
                    return self._daemon_client.encode(sub_texts, batch_size=cur_bs)
                return self._daemon_client.encode(
                    sub_texts,
                    batch_size=cur_bs,
                    mode=mode,
                    titles=sub_titles,
                    contents=sub_contents,
                )

            try:
                return _call_daemon_chunk(
                    texts,
                    batch_size,
                    list(titles) if titles is not None else None,
                    list(contents) if contents is not None else None,
                )
            except DaemonEncodeError as e:
                if daemon_only:
                    raise
                if e.retryable_split and len(texts) > 1:
                    logger.warning(
                        "Daemon 批次编码返回 HTTP %d（%s），保持 daemon 连接并尝试客户端拆半重试: %s",
                        e.status_code,
                        e.error_code or "error",
                        e,
                    )
                    try:
                        # 首次整批已失败，直接从拆半后的左右两半继续，避免重复同一失败请求
                        mid = len(texts) // 2
                        t_list = list(titles) if titles is not None else None
                        c_list = list(contents) if contents is not None else None

                        def _is_retryable_daemon(exc: BaseException) -> bool:
                            return isinstance(exc, DaemonEncodeError) and exc.retryable_split

                        left_arr, _ = encode_with_oom_backoff(
                            texts[:mid],
                            batch_size=max(1, min(batch_size, mid)),
                            encode_fn=_call_daemon_chunk,
                            titles=t_list[:mid] if t_list is not None else None,
                            contents=c_list[:mid] if c_list is not None else None,
                            is_retryable_fn=_is_retryable_daemon,
                        )
                        right_arr, _ = encode_with_oom_backoff(
                            texts[mid:],
                            batch_size=max(1, min(batch_size, len(texts) - mid)),
                            encode_fn=_call_daemon_chunk,
                            titles=t_list[mid:] if t_list is not None else None,
                            contents=c_list[mid:] if c_list is not None else None,
                            is_retryable_fn=_is_retryable_daemon,
                        )
                        import numpy as np

                        return np.concatenate([left_arr, right_arr], axis=0)
                    except CudaOomSingleItemError as single_err:
                        # 保持 _use_daemon = True，绝不退回本地另起第二份模型（#776）
                        cause = single_err.__cause__
                        logger.error(
                            "Daemon 拆半至单篇仍编码失败，保持 daemon 连接不回退本地加载: %s",
                            cause or single_err,
                        )
                        if isinstance(cause, DaemonEncodeError):
                            raise cause from single_err
                        raise
                    except DaemonEncodeError as inner_err:
                        logger.error(
                            "Daemon 拆半重试仍返回服务端错误，保持 daemon 连接不回退本地加载: %s",
                            inner_err,
                        )
                        raise
                    except Exception as transport_err:
                        logger.warning("Daemon 拆半重试期间连接中断，回退到本地: %s", transport_err)
                        self._use_daemon = False
                else:
                    # 单篇 OOM / 服务端错误或 4xx 请求错误：daemon 仍在线，绝不毒化 _use_daemon
                    logger.error(
                        "Daemon 编码返回 HTTP %d（%s），保持 daemon 连接不回退本地加载: %s",
                        e.status_code,
                        e.error_code or "error",
                        e,
                    )
                    raise
            except Exception as e:
                if daemon_only:
                    raise
                logger.warning(f"Daemon 编码失败，回退到本地: {e}")
                self._use_daemon = False
        elif daemon_only:
            raise RuntimeError("embedding daemon 不可用（daemon_only 模式不回退本地模型）")

        if self.model is None:
            self.load()

        from .encode_scheduler import (
            clear_cuda_cache,
            encode_with_oom_backoff,
            maybe_release_cuda_cache,
        )

        device = self._resolved_device
        had_oom = False
        try:
            raw_prompts = getattr(self.model, "prompts", None)
            available_prompts = raw_prompts if isinstance(raw_prompts, dict) else None
            prepared_texts, extra_kwargs = prepare_encode_call(
                self.profile,
                texts,
                mode=mode,
                titles=titles,
                contents=contents,
                available_prompts=available_prompts,
            )

            def _local_encode_chunk(
                sub_texts: List[str],
                cur_bs: int,
                _sub_titles: Optional[List[Optional[str]]],
                _sub_contents: Optional[List[str]],
            ) -> np.ndarray:
                return self.model.encode(
                    sub_texts,
                    batch_size=cur_bs,
                    show_progress_bar=False,
                    convert_to_numpy=True,
                    **extra_kwargs,
                )

            def _log_local_split(
                seg_len: int, left_len: int, right_len: int, exc: BaseException
            ) -> None:
                logger.warning(
                    "本地编码命中 CUDA OOM（batch=%d），清理显存缓存并拆半为 %d + %d 重试: %s",
                    seg_len,
                    left_len,
                    right_len,
                    exc,
                )

            result, had_oom = encode_with_oom_backoff(
                prepared_texts,
                batch_size=batch_size,
                encode_fn=_local_encode_chunk,
                clear_cache_fn=lambda: clear_cuda_cache(device),
                on_oom_split=_log_local_split,
            )
            return result
        except Exception as e:
            logger.error(f"编码失败: {e}")
            raise
        finally:
            maybe_release_cuda_cache(device, had_oom=had_oom)

    def encode_single(
        self,
        text: str,
        *,
        daemon_only: bool = False,
        mode: EncodeMode = "document",
        title: Optional[str] = None,
        content: Optional[str] = None,
    ) -> np.ndarray:
        """单文本编码（继续委托 self.encode 走 /encode，保持既有 daemon 代理契约）"""
        return self.encode(
            [text],
            daemon_only=daemon_only,
            mode=mode,
            titles=[title] if title is not None else None,
            contents=[content] if content is not None else None,
        )[0]

    def encode_query(self, query: str, *, daemon_only: bool = False) -> np.ndarray:
        """单条检索查询编码（非对称 query 语义）"""
        return self.encode_single(query, daemon_only=daemon_only, mode="query")

    def encode_queries(
        self, queries: List[str], batch_size: int = 32, *, daemon_only: bool = False
    ) -> np.ndarray:
        """批量检索查询编码（非对称 query 语义）"""
        return self.encode(queries, batch_size=batch_size, daemon_only=daemon_only, mode="query")

    def encode_document(
        self,
        text: str,
        *,
        title: Optional[str] = None,
        content: Optional[str] = None,
        daemon_only: bool = False,
    ) -> np.ndarray:
        """单篇文档编码（用于入库索引及文档对文档防重/查重）"""
        return self.encode_single(
            text, daemon_only=daemon_only, mode="document", title=title, content=content
        )

    def encode_documents(
        self,
        texts: List[str],
        batch_size: int = 32,
        *,
        titles: Optional[Sequence[Optional[str]]] = None,
        contents: Optional[Sequence[str]] = None,
        daemon_only: bool = False,
    ) -> np.ndarray:
        """批量文档编码（用于批量导入与重建索引）"""
        return self.encode(
            texts,
            batch_size=batch_size,
            daemon_only=daemon_only,
            mode="document",
            titles=titles,
            contents=contents,
        )

    @property
    def profile(self) -> ModelProfile:
        """返回当前生效或预估的模型画像（未加载时不触发磁盘探测或下载）"""
        if self._resolved_profile is not None:
            return self._resolved_profile
        if self._explicit_profile is not None:
            return self._explicit_profile
        if self.model_name and self.model_name != "auto":
            builtin = get_builtin_profile(self.model_name)
            if builtin is not None:
                return builtin
            return ModelProfile(model_id=self.model_name, source="fallback")
        return ModelProfile(model_id="auto", source="fallback")

    @property
    def adapter_fingerprint(self) -> str:
        """返回适配层确定性指纹（仅当 daemon 仍为当前生效后端时复用服务端 /health 声明）"""
        if self.model is None and self._use_daemon and self._daemon_client is not None:
            remote_fp = getattr(self._daemon_client, "adapter_fingerprint", None)
            if isinstance(remote_fp, str) and remote_fp:
                return remote_fp
        return compute_adapter_fingerprint(self.profile)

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
        # 未加载时优先尊重显式/内置画像的 truncate_dim 或 default_dimension
        if self._explicit_profile is not None:
            if self._explicit_profile.truncate_dim is not None:
                return self._explicit_profile.truncate_dim
            if self._explicit_profile.default_dimension is not None:
                return self._explicit_profile.default_dimension
        if self.model_name and self.model_name != "auto":
            builtin = get_builtin_profile(self.model_name)
            if builtin is not None:
                if builtin.truncate_dim is not None:
                    return builtin.truncate_dim
                if builtin.default_dimension is not None:
                    return builtin.default_dimension
            if "bge-m3" in self.model_name or "bge-large" in self.model_name:
                return 1024
            if "bge-small-zh" in self.model_name:
                return 512
        return 512  # default bge-small-zh-v1.5 dimension

    @staticmethod
    def _inspect_model_dtype(model: Any, *, fallback: Optional[str] = None) -> Optional[str]:
        """从已加载模型首个参数实测读取权重 dtype，缺失时回落声明值（#719）。"""
        params_fn = getattr(model, "parameters", None)
        if callable(params_fn):
            try:
                first_param = next(iter(params_fn()), None)
                if first_param is not None:
                    raw_dtype = getattr(first_param, "dtype", None)
                    if raw_dtype is not None:
                        text = str(raw_dtype).strip()
                        if text.startswith("torch."):
                            text = text[len("torch.") :]
                        if text and not text.startswith("<"):
                            return text
            except Exception:
                pass
        return fallback

    @property
    def resolved_device(self) -> str:
        """实际使用的设备（auto 解析后）"""
        return self._resolved_device or "unknown"

    @property
    def loaded_dtype(self) -> Optional[str]:
        """模型实际加载权重精度（daemon 代理态透传服务端声明；未加载时返回 None）。"""
        if self.model is None and self._use_daemon and self._daemon_client is not None:
            remote_dtype = getattr(self._daemon_client, "loaded_dtype", None)
            if isinstance(remote_dtype, str) and remote_dtype.strip():
                return remote_dtype.strip()
        return self._loaded_dtype

    @property
    def loaded_max_seq_length(self) -> Optional[int]:
        """模型实际生效的最大序列长度（未加载时回落 profile 声明值或 None）。"""
        if self._loaded_max_seq_length is not None:
            return self._loaded_max_seq_length
        return self.profile.max_seq_length

    @property
    def loaded_probe_dir(self) -> Optional[Path]:
        """本地加载时实际命中的模型缓存目录（供元信息只读提取，#719）。"""
        return self._loaded_probe_dir


def _supports_semantic_method(backend: Any, method_name: str) -> bool:
    """判断 backend 是否真实实现了目标语义编码方法（防无 spec 的 MagicMock 误命中）。"""
    if isinstance(backend, EmbeddingBackend):
        return True
    if isinstance(backend, NonCallableMock):
        return False
    return callable(getattr(backend, method_name, None))


def encode_query_with_backend(backend: Any, query: str, *, daemon_only: bool = False) -> np.ndarray:
    """向后兼容的查询编码分发函数：支持新后端与既有 1-arg / MagicMock 测试桩。"""
    if _supports_semantic_method(backend, "encode_query"):
        return backend.encode_query(query, daemon_only=daemon_only)
    if daemon_only:
        return backend.encode_single(query, daemon_only=True)
    return backend.encode_single(query)


def encode_document_with_backend(
    backend: Any,
    text: str,
    *,
    title: Optional[str] = None,
    content: Optional[str] = None,
    daemon_only: bool = False,
) -> np.ndarray:
    """向后兼容的单文档编码分发函数：支持新后端与既有 1-arg / MagicMock 测试桩。"""
    if _supports_semantic_method(backend, "encode_document"):
        return backend.encode_document(text, title=title, content=content, daemon_only=daemon_only)
    if daemon_only:
        return backend.encode_single(text, daemon_only=True)
    return backend.encode_single(text)


def encode_documents_with_backend(
    backend: Any,
    texts: List[str],
    *,
    batch_size: int = 32,
    titles: Optional[Sequence[Optional[str]]] = None,
    contents: Optional[Sequence[str]] = None,
    daemon_only: bool = False,
) -> np.ndarray:
    """向后兼容的批量文档编码分发函数：支持新后端与既有 Mock / 测试桩。"""
    if _supports_semantic_method(backend, "encode_documents"):
        return backend.encode_documents(
            texts,
            batch_size=batch_size,
            titles=titles,
            contents=contents,
            daemon_only=daemon_only,
        )
    if daemon_only:
        return backend.encode(texts, daemon_only=True)
    return backend.encode(texts)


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
        allow_remote_code = resolve_allow_remote_code(
            getattr(config, "embedding_allow_remote_code", False),
            os.environ.get(_TRUST_REMOTE_CODE_ENV),
        )
        embedding_dtype = resolve_embedding_dtype_preference(
            getattr(config, "embedding_dtype", "auto"),
            os.environ.get(_EMBED_DTYPE_ENV),
        )
        _backend = EmbeddingBackend(
            model_name=model_name,
            device=config.device,
            allow_remote_code=allow_remote_code,
            embedding_dtype=embedding_dtype,
        )
    return _backend


def has_loaded_backend() -> bool:
    """判断进程内全局 EmbeddingBackend 单例是否已完成本地模型加载（只读、零副作用，#755）。"""
    return _backend is not None and getattr(_backend, "model", None) is not None


def reset_backend():
    """重置全局 embedding 后端（用于测试或特殊场景）"""
    global _backend
    _backend = None
