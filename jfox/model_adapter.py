"""Embedding 多模型适配层（纯逻辑与数据契约，#717）。

本模块集中管理：
1. 内置模型画像（ModelProfile）与注册表；
2. 未知模型目录的只读 JSON 自动探测（Auto-Probe）与安全护栏（默认禁 trust_remote_code）；
3. 硬件算力感知的精度解析与 SentenceTransformer 构造规格；
4. 查询（query）/ 文档（document）编码输入整形与确定性适配指纹。

注意：模块顶层严禁导入 torch / transformers / sentence_transformers，
以守住 CLI 延迟导入（#678）与精简安装软依赖降级（#519）。
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence, Set, Tuple

logger = logging.getLogger(__name__)

EncodeMode = Literal["document", "query"]
DtypePolicy = Literal["default", "prefer_gpu_half", "prefer_bf16", "no_fp16", "fp32"]
UserDtypePreference = Literal["auto", "fp16", "bf16", "fp32"]
VALID_EMBEDDING_DTYPES: Tuple[UserDtypePreference, ...] = ("auto", "fp16", "bf16", "fp32")
ProfileSource = Literal["builtin", "auto_probe", "fallback"]
IncompatibleReason = Literal[
    "requires_trust_remote_code",
    "unsupported_model_type",
    "invalid_config",
]

# Auto-Probe 自动匹配 config_sentence_transformers.json 中 prompts 的键优先级
_QUERY_PROMPT_CANDIDATES: Tuple[str, ...] = (
    "query",
    "SearchQuery",
    "web_search_query",
    "retrieval_query",
    "s2p_query",
)
_DOCUMENT_PROMPT_CANDIDATES: Tuple[str, ...] = (
    "document",
    "Retrieval-document",
    "passage",
)


class IncompatibleModelError(RuntimeError):
    """模型与当前运行环境或安全策略不兼容时抛出的结构化错误。"""

    def __init__(self, model_name: str, reason: IncompatibleReason, detail: str = "") -> None:
        self.model_name = model_name
        self.reason: IncompatibleReason = reason
        self.detail = detail
        msg = f"模型 '{model_name}' 不兼容 ({reason})"
        if detail:
            msg = f"{msg}: {detail}"
        super().__init__(msg)


@dataclass(frozen=True)
class ModelProfile:
    """Embedding 模型适配画像（不可变数据契约）。

    字段语义说明：
    - ``max_seq_length`` 为声明式能力元数据（模型宣称的最大上下文窗口，供诊断与 #720 模型雷达参考）；
      运行时不在 ``EmbeddingBackend.load()`` 中强制覆写 ``SentenceTransformer.max_seq_length``，
      以尊重模型包自身 ``sentence_bert_config.json`` 的安全截断上限，防止 32K+ 长上下文模型在
      低显存显卡上遇到长笔记时触发 O(L^2) 显存溢出（PR #729 Advisory #2）。
    """

    model_id: str
    query_prompt_name: Optional[str] = None
    query_prefix: Optional[str] = None
    document_prompt_name: Optional[str] = None
    document_template: Optional[str] = None
    normalize_embeddings: Optional[bool] = None
    default_dimension: Optional[int] = None
    truncate_dim: Optional[int] = None
    # 声明式能力元数据（非运行时强制截断覆写，详见类 docstring）
    max_seq_length: Optional[int] = None
    dtype_policy: DtypePolicy = "default"
    config_kwargs: Mapping[str, Any] = field(default_factory=dict)
    tokenizer_kwargs: Mapping[str, Any] = field(default_factory=dict)
    source: ProfileSource = "builtin"


# 内置主流开源模型画像（按精确模型 ID 匹配）
# 注意：
# - BAAI/bge-m3 经 RTX 2080 Ti (SM 7.5) 黄金集与真实语料实测零掉点且余弦相似度 0.999998，
#   默认启用 prefer_gpu_half（SM 7.x 用 fp16、SM >= 8.0 用 bf16、CPU/SM < 7.0 保持 fp32），
#   且不改变 adapter_fingerprint 以保持存量 FP32 索引 100% 向后兼容（#777）。
# - BAAI/bge-small-zh-v1.5 保持无指令、default 精度，确保 CPU 默认构造签名不变。
BUILTIN_MODEL_PROFILES: Dict[str, ModelProfile] = {
    "BAAI/bge-m3": ModelProfile(
        model_id="BAAI/bge-m3",
        default_dimension=1024,
        max_seq_length=8192,
        dtype_policy="prefer_gpu_half",
        source="builtin",
    ),
    "BAAI/bge-small-zh-v1.5": ModelProfile(
        model_id="BAAI/bge-small-zh-v1.5",
        default_dimension=512,
        max_seq_length=512,
        dtype_policy="default",
        source="builtin",
    ),
    "Qwen/Qwen3-Embedding-0.6B": ModelProfile(
        model_id="Qwen/Qwen3-Embedding-0.6B",
        query_prompt_name="query",
        query_prefix="Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:",
        normalize_embeddings=True,
        default_dimension=1024,
        max_seq_length=32768,
        dtype_policy="prefer_bf16",
        tokenizer_kwargs={"padding_side": "left"},
        source="builtin",
    ),
    "Qwen/Qwen3-Embedding-4B": ModelProfile(
        model_id="Qwen/Qwen3-Embedding-4B",
        query_prompt_name="query",
        query_prefix="Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:",
        normalize_embeddings=True,
        default_dimension=2560,
        max_seq_length=32768,
        dtype_policy="prefer_bf16",
        tokenizer_kwargs={"padding_side": "left"},
        source="builtin",
    ),
    "Qwen/Qwen3-Embedding-8B": ModelProfile(
        model_id="Qwen/Qwen3-Embedding-8B",
        query_prompt_name="query",
        query_prefix="Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:",
        normalize_embeddings=True,
        default_dimension=4096,
        max_seq_length=32768,
        dtype_policy="prefer_bf16",
        tokenizer_kwargs={"padding_side": "left"},
        source="builtin",
    ),
    "microsoft/harrier-oss-v1-0.6b": ModelProfile(
        model_id="microsoft/harrier-oss-v1-0.6b",
        query_prompt_name="web_search_query",
        query_prefix="Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery: ",
        normalize_embeddings=True,
        default_dimension=1024,
        max_seq_length=32768,
        dtype_policy="prefer_bf16",
        source="builtin",
    ),
    "microsoft/harrier-oss-v1-270m": ModelProfile(
        model_id="microsoft/harrier-oss-v1-270m",
        query_prompt_name="web_search_query",
        query_prefix="Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery: ",
        normalize_embeddings=True,
        default_dimension=640,
        max_seq_length=32768,
        dtype_policy="prefer_bf16",
        source="builtin",
    ),
    # 注：该模型上游 config.json 含 auto_map 且 model_type="new"，在未原生内建该类型的
    # transformers 版本上需显式开启 embedding_allow_remote_code=true 或 JFOX_EMBED_TRUST_REMOTE_CODE=1
    "Alibaba-NLP/gte-multilingual-base": ModelProfile(
        model_id="Alibaba-NLP/gte-multilingual-base",
        default_dimension=768,
        max_seq_length=8192,
        dtype_policy="default",
        source="builtin",
    ),
    "google/embeddinggemma-2": ModelProfile(
        model_id="google/embeddinggemma-2",
        query_prompt_name="SearchQuery",
        query_prefix="task: search result | query: ",
        document_template="title: {title} | text: {content}",
        normalize_embeddings=True,
        default_dimension=768,
        max_seq_length=8192,
        dtype_policy="no_fp16",
        config_kwargs={"vision_config": None, "audio_config": None},
        source="builtin",
    ),
}


def get_builtin_profile(model_name: str) -> Optional[ModelProfile]:
    """按精确模型 ID 查询内置画像；未命中返回 None。"""
    return BUILTIN_MODEL_PROFILES.get(model_name)


def get_installed_model_types() -> Optional[Set[str]]:
    """惰性查询当前已安装 transformers 原生支持的 model_type 集合。

    未安装 transformers 时返回 None。
    """
    try:
        from transformers.models.auto.configuration_auto import CONFIG_MAPPING

        return set(CONFIG_MAPPING.keys())
    except Exception:
        return None


def _read_json_dict(path: Path, *, model_name: str, required: bool) -> Optional[Dict[str, Any]]:
    """安全读取 JSON 字典，绝不执行目标目录内任何代码。"""
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        if required:
            raise IncompatibleModelError(
                model_name, "invalid_config", f"无法解析 {path.name}: {exc}"
            ) from exc
        logger.warning("忽略损坏的可选适配文件 %s: %s", path, exc)
        return None

    if not isinstance(data, dict):
        if required:
            raise IncompatibleModelError(
                model_name, "invalid_config", f"{path.name} 顶层必须为 JSON 对象"
            )
        logger.warning("忽略非对象格式的可选适配文件 %s", path)
        return None

    return data


def validate_config_compatibility(
    model_name: str,
    config_data: Mapping[str, Any],
    *,
    installed_model_types: Optional[Set[str]],
    allow_remote_code: bool,
) -> None:
    """基于 config.json 校验模型架构兼容性与远程代码安全边界（#717 / #720 复用）。"""
    model_type = config_data.get("model_type")
    auto_map = config_data.get("auto_map")
    has_auto_map = isinstance(auto_map, dict) and len(auto_map) > 0

    if installed_model_types is not None:
        native_supported = isinstance(model_type, str) and model_type in installed_model_types
        if has_auto_map and not native_supported:
            if not allow_remote_code:
                raise IncompatibleModelError(
                    model_name,
                    "requires_trust_remote_code",
                    f"config.json 含 auto_map 且 model_type={model_type!r} 未内建在当前 transformers，"
                    "默认禁止 trust_remote_code（确认可信后可执行 "
                    "`jfox config set embedding_allow_remote_code true` 或设置 "
                    "JFOX_EMBED_TRUST_REMOTE_CODE=1 启用）",
                )
            return
        if isinstance(model_type, str) and model_type and not native_supported:
            raise IncompatibleModelError(
                model_name,
                "unsupported_model_type",
                f"当前已安装 transformers 不支持 model_type={model_type!r}",
            )
    elif has_auto_map and not allow_remote_code:
        raise IncompatibleModelError(
            model_name,
            "requires_trust_remote_code",
            "config.json 含 auto_map 且无法确认原生架构支持，默认禁止 trust_remote_code"
            "（确认可信后可执行 `jfox config set embedding_allow_remote_code true` 或设置 "
            "JFOX_EMBED_TRUST_REMOTE_CODE=1 启用）",
        )


# 向后兼容私有别名
_validate_config_compatibility = validate_config_compatibility


def _has_non_empty_prompt(prompts: Mapping[str, Any], key: str) -> bool:
    """判定 prompts 映射中 key 是否存在且为非空字符串（兼容 ST 5.x 默认空串 {"query": ""}）。"""
    val = prompts.get(key)
    return isinstance(val, str) and bool(val)


def probe_model_dir(
    model_dir: Path,
    *,
    model_name: Optional[str] = None,
    installed_model_types: Optional[Set[str]] = None,
    allow_remote_code: bool = False,
) -> ModelProfile:
    """只读探测本地模型目录，自动生成 ModelProfile 并执行安全校验。

    仅读取 config.json（必需）与 config_sentence_transformers.json（可选）。
    """
    resolved_name = model_name or model_dir.name
    config_path = model_dir / "config.json"
    if not config_path.is_file():
        raise IncompatibleModelError(
            resolved_name, "invalid_config", f"目录 {model_dir} 缺少 config.json"
        )

    config_data = _read_json_dict(config_path, model_name=resolved_name, required=True)
    assert config_data is not None

    _validate_config_compatibility(
        resolved_name,
        config_data,
        installed_model_types=installed_model_types,
        allow_remote_code=allow_remote_code,
    )

    hidden_size = config_data.get("hidden_size")
    default_dim = hidden_size if isinstance(hidden_size, int) and hidden_size > 0 else None

    max_pos = config_data.get("max_position_embeddings")
    max_seq_len = max_pos if isinstance(max_pos, int) and max_pos > 0 else None

    raw_dtype = config_data.get("dtype") or config_data.get("torch_dtype")
    dtype_policy: DtypePolicy = (
        "prefer_bf16"
        if isinstance(raw_dtype, str) and raw_dtype.strip().lower() == "bfloat16"
        else "default"
    )

    query_prompt_name: Optional[str] = None
    document_prompt_name: Optional[str] = None
    st_config_path = model_dir / "config_sentence_transformers.json"
    if st_config_path.is_file():
        st_cfg = _read_json_dict(st_config_path, model_name=resolved_name, required=False)
        prompts = st_cfg.get("prompts") if isinstance(st_cfg, dict) else None
        if isinstance(prompts, dict):
            for key in _QUERY_PROMPT_CANDIDATES:
                if _has_non_empty_prompt(prompts, key):
                    query_prompt_name = key
                    break
            for key in _DOCUMENT_PROMPT_CANDIDATES:
                if _has_non_empty_prompt(prompts, key):
                    document_prompt_name = key
                    break

    return ModelProfile(
        model_id=resolved_name,
        query_prompt_name=query_prompt_name,
        document_prompt_name=document_prompt_name,
        default_dimension=default_dim,
        max_seq_length=max_seq_len,
        dtype_policy=dtype_policy,
        source="auto_probe",
    )


def resolve_model_profile(
    model_name: str,
    *,
    probe_dir: Optional[Path] = None,
    explicit_profile: Optional[ModelProfile] = None,
    installed_model_types: Optional[Set[str]] = None,
    allow_remote_code: bool = False,
) -> ModelProfile:
    """按优先级解析模型画像：显式传入 > 内置注册表 > 本地目录 Auto-Probe > 默认回退。

    当 probe_dir 存在且包含 config.json 时，即使命中内置画像或显式画像，也会执行
    config.json 架构兼容性与安全护栏校验；若 probe_dir 不存在或缺少 config.json，
    则平滑跳过磁盘探测不报错。
    """
    has_config = probe_dir is not None and (probe_dir / "config.json").is_file()
    if has_config:
        assert probe_dir is not None
        config_data = _read_json_dict(
            probe_dir / "config.json", model_name=model_name, required=True
        )
        assert config_data is not None
        _validate_config_compatibility(
            model_name,
            config_data,
            installed_model_types=installed_model_types,
            allow_remote_code=allow_remote_code,
        )

    if explicit_profile is not None:
        return explicit_profile

    builtin = get_builtin_profile(model_name)
    if builtin is not None:
        return builtin

    if has_config:
        assert probe_dir is not None
        return probe_model_dir(
            probe_dir,
            model_name=model_name,
            installed_model_types=installed_model_types,
            allow_remote_code=allow_remote_code,
        )

    return ModelProfile(model_id=model_name, source="fallback")


def normalize_embedding_dtype(
    value: Any,
    *,
    default: UserDtypePreference = "auto",
    strict: bool = False,
) -> UserDtypePreference:
    """规整用户配置的 embedding_dtype（纯函数，#777）。

    仅接受 auto / fp16 / bf16 / fp32（大小写与首尾空白不敏感）。
    - strict=True（用于 `jfox config set`）：非法值抛 ValueError；
    - strict=False（用于 YAML 加载与环境变量解析）：记 WARNING 并 fail-closed 回落 default。
    """
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in VALID_EMBEDDING_DTYPES:
            return norm  # type: ignore[return-value]
    allowed = ", ".join(VALID_EMBEDDING_DTYPES)
    if strict:
        raise ValueError(f"embedding_dtype 仅支持 {allowed}，收到: {value!r}")
    logger.warning(
        "Invalid embedding_dtype %r (allowed: %s); falling back to %r",
        value,
        allowed,
        default,
    )
    return default


def resolve_embedding_dtype_preference(
    config_value: Any,
    env_value: Optional[str],
) -> UserDtypePreference:
    """解析生效的 embedding_dtype 偏好（纯函数，fail-closed，#777）。

    优先级：非空环境变量 JFOX_EMBED_DTYPE > ZKConfig.embedding_dtype > "auto"。
    非法非空环境变量按 fail-closed 直接回落 "auto" 并记 WARNING。
    """
    if env_value is not None and isinstance(env_value, str) and env_value.strip():
        return normalize_embedding_dtype(env_value, default="auto", strict=False)
    if config_value is None:
        return "auto"
    return normalize_embedding_dtype(config_value, default="auto", strict=False)


def resolve_torch_dtype_name(
    dtype_policy: DtypePolicy,
    device: str,
    cuda_capability: Optional[Tuple[int, int]] = None,
    *,
    preferred_dtype: UserDtypePreference = "auto",
) -> Optional[str]:
    """根据模型精度策略、目标设备、CUDA 算力与用户偏好解析目标精度名（纯函数，#717/#777）。

    返回值：
    - None：保持 SentenceTransformer 默认行为，不传额外 dtype 参数（仅 default 策略 + auto 偏好）；
    - "bfloat16"：CUDA Ampere 及以上（SM >= 8.0）；
    - "float16"：CUDA Volta/Turing 及以上（SM >= 7.0）且策略允许半精度（prefer_gpu_half 或用户显式 fp16）；
    - "float32"：CPU、MPS、老旧显卡（SM < 7.0）、未知算力、显式 fp32 或触发安全降级保护时。
    """
    valid_policies = ("default", "prefer_gpu_half", "prefer_bf16", "no_fp16", "fp32")
    if dtype_policy not in valid_policies:
        raise ValueError(f"Unsupported dtype_policy: {dtype_policy!r}")
    if preferred_dtype not in VALID_EMBEDDING_DTYPES:
        raise ValueError(f"Unsupported preferred_dtype: {preferred_dtype!r}")

    is_cuda = isinstance(device, str) and device.strip().lower().startswith("cuda")

    if preferred_dtype == "fp32":
        return "float32"

    if preferred_dtype == "fp16":
        if not is_cuda:
            logger.warning(
                "embedding_dtype='fp16' 仅支持 CUDA GPU，当前设备 %r 将强制保持 float32",
                device,
            )
            return "float32"
        if cuda_capability is None or cuda_capability < (7, 0):
            logger.warning(
                "embedding_dtype='fp16' 需要 CUDA SM >= 7.0（当前算力 %r），已安全回落 float32",
                cuda_capability,
            )
            return "float32"
        if dtype_policy == "no_fp16":
            fallback = "bfloat16" if cuda_capability >= (8, 0) else "float32"
            logger.warning(
                "当前模型画像标注 no_fp16（防止 FP16 数值溢出），忽略 fp16 覆写并安全回落 %s",
                fallback,
            )
            return fallback
        return "float16"

    if preferred_dtype == "bf16":
        if is_cuda and cuda_capability is not None and cuda_capability >= (8, 0):
            return "bfloat16"
        logger.warning(
            "embedding_dtype='bf16' 需要 CUDA SM >= 8.0（当前设备 %r / 算力 %r），已安全回落 float32",
            device,
            cuda_capability,
        )
        return "float32"

    # preferred_dtype == "auto"
    if dtype_policy == "default":
        return None
    if dtype_policy == "fp32":
        return "float32"
    if dtype_policy == "prefer_gpu_half":
        if is_cuda and cuda_capability is not None:
            if cuda_capability >= (8, 0):
                return "bfloat16"
            if cuda_capability >= (7, 0):
                return "float16"
        return "float32"
    if dtype_policy in ("prefer_bf16", "no_fp16"):
        if is_cuda and cuda_capability is not None and cuda_capability >= (8, 0):
            return "bfloat16"
        return "float32"
    raise ValueError(f"Unsupported dtype_policy: {dtype_policy!r}")


def build_st_init_spec(
    profile: ModelProfile,
    *,
    device: str,
    cuda_capability: Optional[Tuple[int, int]] = None,
    allow_remote_code: bool = False,
    preferred_dtype: UserDtypePreference = "auto",
) -> Tuple[Dict[str, Any], Optional[str]]:
    """构造 SentenceTransformer 声明式初始化规格：(st_kwargs, dtype_name)。

    仅在存在非默认覆写时写入 st_kwargs，确保 default 策略模型（如 bge-small-zh）
    返回 ({}, None)，不向 SentenceTransformer 传递多余关键字参数。
    """
    dtype_name = resolve_torch_dtype_name(
        profile.dtype_policy,
        device,
        cuda_capability,
        preferred_dtype=preferred_dtype,
    )
    st_kwargs: Dict[str, Any] = {}
    if profile.config_kwargs:
        st_kwargs["config_kwargs"] = dict(profile.config_kwargs)
    if profile.tokenizer_kwargs:
        st_kwargs["tokenizer_kwargs"] = dict(profile.tokenizer_kwargs)
    if profile.truncate_dim is not None:
        st_kwargs["truncate_dim"] = profile.truncate_dim
    if allow_remote_code:
        st_kwargs["trust_remote_code"] = True
    return st_kwargs, dtype_name


def validate_encode_inputs(
    texts: Sequence[str],
    *,
    mode: EncodeMode = "document",
    titles: Optional[Sequence[Optional[str]]] = None,
    contents: Optional[Sequence[str]] = None,
) -> None:
    """前置校验 encode 参数合法性（在调用 daemon 或本地模型前执行）。"""
    if mode not in ("document", "query"):
        raise ValueError(f"Unsupported encode mode: {mode!r} (expected 'document' or 'query')")
    if titles is not None and len(titles) != len(texts):
        raise ValueError(f"titles length ({len(titles)}) must match texts length ({len(texts)})")
    if contents is not None and len(contents) != len(texts):
        raise ValueError(
            f"contents length ({len(contents)}) must match texts length ({len(texts)})"
        )


def prepare_encode_call(
    profile: ModelProfile,
    texts: Sequence[str],
    *,
    mode: EncodeMode = "document",
    titles: Optional[Sequence[Optional[str]]] = None,
    contents: Optional[Sequence[str]] = None,
    available_prompts: Optional[Mapping[str, Any]] = None,
) -> Tuple[List[str], Dict[str, Any]]:
    """按模型画像与编码模式整形输入文本，并生成 SentenceTransformer.encode 附加参数。"""
    validate_encode_inputs(texts, mode=mode, titles=titles, contents=contents)

    prepared_texts: List[str] = list(texts)
    encode_kwargs: Dict[str, Any] = {}

    if mode == "query":
        if profile.query_prompt_name:
            if available_prompts is not None and not _has_non_empty_prompt(
                available_prompts, profile.query_prompt_name
            ):
                logger.warning(
                    "模型 '%s' 缺少有效预配置提示词 '%s'，已回退处理",
                    profile.model_id,
                    profile.query_prompt_name,
                )
                if profile.query_prefix:
                    prepared_texts = [f"{profile.query_prefix}{t}" for t in prepared_texts]
            else:
                encode_kwargs["prompt_name"] = profile.query_prompt_name
        elif profile.query_prefix:
            prepared_texts = [f"{profile.query_prefix}{t}" for t in prepared_texts]
    else:
        if profile.document_template:
            rendered: List[str] = []
            for idx, text in enumerate(prepared_texts):
                raw_title = titles[idx] if titles is not None else None
                norm_title = (
                    raw_title.strip()
                    if isinstance(raw_title, str) and raw_title.strip()
                    else "none"
                )
                body = contents[idx] if contents is not None else text
                rendered.append(profile.document_template.format(title=norm_title, content=body))
            prepared_texts = rendered
        elif profile.document_prompt_name:
            if available_prompts is not None and not _has_non_empty_prompt(
                available_prompts, profile.document_prompt_name
            ):
                logger.warning(
                    "模型 '%s' 缺少有效预配置文档提示词 '%s'，已跳过 prompt_name",
                    profile.model_id,
                    profile.document_prompt_name,
                )
            else:
                encode_kwargs["prompt_name"] = profile.document_prompt_name

    if profile.truncate_dim is not None:
        encode_kwargs["truncate_dim"] = profile.truncate_dim
        # MRL 截断后必须重新做 L2 归一化，防止余弦相似度排序静默退化
        encode_kwargs["normalize_embeddings"] = True
    elif profile.normalize_embeddings is not None:
        encode_kwargs["normalize_embeddings"] = profile.normalize_embeddings

    return prepared_texts, encode_kwargs


def compute_adapter_fingerprint(profile: ModelProfile) -> str:
    """计算模型适配层的确定性 16 位指纹摘要（预留给 #718 索引模型指纹持久化）。"""
    payload = {
        "model_id": profile.model_id,
        "query_prompt_name": profile.query_prompt_name,
        "query_prefix": profile.query_prefix,
        "document_prompt_name": profile.document_prompt_name,
        "document_template": profile.document_template,
        "truncate_dim": profile.truncate_dim,
        "normalize_embeddings": profile.normalize_embeddings,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()[:16]


def profile_requires_encode_mode(profile: ModelProfile) -> bool:
    """判定模型画像是否依赖非对称 query/document 编码协议或 MRL 截断（#718 / PR #729 A3）。"""
    return any(
        (
            bool(profile.query_prompt_name),
            bool(profile.query_prefix),
            bool(profile.document_prompt_name),
            bool(profile.document_template),
            profile.truncate_dim is not None,
        )
    )


def detect_daemon_drift(
    configured_model: Optional[str],
    expected_profile: Optional[ModelProfile],
    remote_model: Optional[str],
    remote_fingerprint: Optional[str],
    *,
    encode_mode: EncodeMode = "document",
    has_title_or_content: bool = False,
) -> Optional[str]:
    """检测运行中 daemon 与客户端配置/编码协议是否漂移（纯函数，零误报兼容旧 daemon 与 auto）。

    检测两类风险：
    1. 显式配置了模型（非 None / 非 "auto"）或显式画像，但运行中的 daemon 模型或适配指纹不一致；
    2. 运行中 daemon 为旧版（/health 未上报 adapter_fingerprint），且目标模型依赖非对称编码协议
       （旧服务端会静默丢弃 mode / titles / contents）。

    对于 configured_model 为 None/"auto" 且服务对称模型（如 BAAI/bge-m3）的场景，绝不误报，
    以保护无 [embed] 精简 CLI 与尚未重启的存量 daemon。
    """
    cfg_model = (
        configured_model.strip()
        if isinstance(configured_model, str)
        and configured_model.strip()
        and configured_model.strip().lower() != "auto"
        else None
    )
    rem_model = (
        remote_model.strip()
        if isinstance(remote_model, str)
        and remote_model.strip()
        and remote_model.strip().lower() not in ("unknown", "unavailable")
        else None
    )
    rem_fp = (
        remote_fingerprint.strip()
        if isinstance(remote_fingerprint, str) and remote_fingerprint.strip()
        else None
    )

    can_compare_fp = expected_profile is not None and expected_profile.source != "fallback"

    if cfg_model is not None and rem_model is not None:
        if rem_model != cfg_model:
            return (
                f"运行中的 embedding daemon 模型 ({rem_model}) 与当前配置 ({cfg_model}) 不一致，"
                "请执行 `jfox daemon restart` 使新配置生效。"
            )
        if can_compare_fp and rem_fp is not None:
            assert expected_profile is not None
            exp_fp = compute_adapter_fingerprint(expected_profile)
            if rem_fp != exp_fp:
                return (
                    f"运行中的 embedding daemon 适配指纹 ({rem_fp}) 与当前画像 ({exp_fp}) 不一致，"
                    "请执行 `jfox daemon restart` 同步最新适配配置。"
                )
    elif (
        can_compare_fp
        and expected_profile is not None
        and expected_profile.model_id
        and expected_profile.model_id.lower() != "auto"
        and rem_fp is not None
    ):
        exp_fp = compute_adapter_fingerprint(expected_profile)
        if rem_fp != exp_fp:
            return (
                f"运行中的 embedding daemon 适配指纹 ({rem_fp}) 与当前画像 ({exp_fp}) 不一致，"
                "请执行 `jfox daemon restart` 同步最新适配配置。"
            )

    if rem_fp is None:
        eff_profile: Optional[ModelProfile] = None
        if (
            expected_profile is not None
            and expected_profile.model_id
            and expected_profile.model_id.lower() != "auto"
        ):
            eff_profile = expected_profile
        elif cfg_model is not None:
            eff_profile = get_builtin_profile(cfg_model)
        elif rem_model is not None:
            eff_profile = get_builtin_profile(rem_model)

        if eff_profile is not None and profile_requires_encode_mode(eff_profile):
            extra = (
                "（本次请求包含 query/title/content 非对称编码参数）"
                if (encode_mode != "document" or has_title_or_content)
                else ""
            )
            return (
                f"运行中的 embedding daemon 版本过旧（/health 未上报 adapter_fingerprint），"
                f"模型 '{eff_profile.model_id}' 的非对称编码参数可能被旧服务端静默忽略{extra}，"
                "请执行 `jfox daemon restart` 重启更新。"
            )

    return None
