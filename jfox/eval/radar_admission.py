"""模型雷达轻量元数据解析与零权重准入过滤器（100% 纯逻辑，#720）。

顶层严格零重依赖与零网络 I/O：
- 直接复用 #719 `bench_gate.classify_license()` 与 `BUILTIN_MODEL_LICENSES`；
- 直接复用 #717 `model_adapter.validate_config_compatibility()`；
- 在下载任何数 GB 权重前完成协议、门控、参数量/体积上限与架构兼容性硬过滤。
"""

from __future__ import annotations

import math
import re
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..model_adapter import (
    IncompatibleModelError,
    get_builtin_profile,
    validate_config_compatibility,
)
from .bench_gate import BUILTIN_MODEL_LICENSES, classify_license
from .bench_models import (
    DEFAULT_ALLOWED_LICENSES,
    DEFAULT_DISALLOWED_LICENSE_PREFIXES,
    HardwareProfileName,
)
from .radar_models import (
    AdmissionResult,
    DiscoveredCandidate,
    HardwareAdmissionLimits,
    normalize_revision_sha,
)

# 仅匹配模型名中清晰分隔的参数规模标记（如 -0.6b / _1.5B / -270m / -568M），避免误匹配 v1.5 / m3
_NAME_PARAM_RE = re.compile(
    r"(?:^|[-_/])(\d+(?:\.\d+)?)\s*([bm])(?:$|[-_/])",
    flags=re.IGNORECASE,
)

_AUXILIARY_WEIGHT_PREFIXES: Tuple[str, ...] = (
    "onnx/",
    "openvino/",
    "gguf/",
    "mlx/",
    "flax/",
    "tf/",
)


def estimate_params_b_from_name(model_id: str) -> Optional[float]:
    """从模型名结构化后缀保守估算参数量（单位十亿 B）；无法确认时返回 None。"""
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    repo_name = model_id.strip().rsplit("/", 1)[-1]
    matches = list(_NAME_PARAM_RE.finditer(repo_name))
    if not matches:
        return None
    # 取最后一段规模标记（如 harrier-oss-v1-270m -> 270m）
    match = matches[-1]
    value = float(match.group(1))
    unit = match.group(2).lower()
    if not math.isfinite(value) or value <= 0.0:
        return None
    if unit == "m":
        return round(value / 1000.0, 4)
    return round(value, 4)


def _extract_license_from_hf_item(raw_item: Mapping[str, Any]) -> Tuple[Optional[str], str]:
    card_data = raw_item.get("cardData")
    if isinstance(card_data, Mapping):
        raw_lic = card_data.get("license")
        if isinstance(raw_lic, str) and raw_lic.strip():
            return raw_lic.strip().lower(), "hf_card_data"
        if isinstance(raw_lic, list):
            for entry in raw_lic:
                if isinstance(entry, str) and entry.strip():
                    return entry.strip().lower(), "hf_card_data"

    tags = raw_item.get("tags")
    if isinstance(tags, list):
        for tag in tags:
            if isinstance(tag, str) and tag.lower().startswith("license:"):
                lic = tag.split(":", 1)[1].strip().lower()
                if lic:
                    return lic, "hf_tags"
    return None, "unknown"


def _extract_gated_from_hf_item(raw_item: Mapping[str, Any]) -> Optional[bool]:
    gated = raw_item.get("gated")
    if isinstance(gated, bool):
        return gated
    if isinstance(gated, str):
        norm = gated.strip().lower()
        if norm in ("auto", "manual", "true", "yes"):
            return True
        if norm in ("false", "no", "none", ""):
            return False
    return None


def _extract_params_from_hf_item(
    model_id: str, raw_item: Mapping[str, Any]
) -> Tuple[Optional[float], str]:
    st = raw_item.get("safetensors")
    if isinstance(st, Mapping):
        total = st.get("total")
        if (
            not isinstance(total, bool)
            and isinstance(total, (int, float))
            and math.isfinite(float(total))
            and float(total) > 0
        ):
            return round(float(total) / 1e9, 4), "hf_safetensors"
        params_map = st.get("parameters")
        if isinstance(params_map, Mapping):
            vals = [
                float(v)
                for v in params_map.values()
                if not isinstance(v, bool)
                and isinstance(v, (int, float))
                and math.isfinite(float(v))
                and float(v) > 0
            ]
            if vals:
                return round(sum(vals) / 1e9, 4), "hf_safetensors"

    heuristic = estimate_params_b_from_name(model_id)
    if heuristic is not None:
        return heuristic, "name_heuristic"
    return None, "unknown"


def _sibling_size_bytes(sibling: Mapping[str, Any]) -> Optional[int]:
    direct = sibling.get("size")
    if isinstance(direct, int) and not isinstance(direct, bool) and direct > 0:
        return direct
    lfs = sibling.get("lfs")
    if isinstance(lfs, Mapping):
        lfs_size = lfs.get("size")
        if isinstance(lfs_size, int) and not isinstance(lfs_size, bool) and lfs_size > 0:
            return lfs_size
    return None


def _extract_primary_weight_gb(raw_item: Mapping[str, Any]) -> Optional[float]:
    """从 HF siblings 估算主权重体积（GB），优先仅计 safetensors 防止多格式并存重复累加。"""
    siblings = raw_item.get("siblings")
    if not isinstance(siblings, list):
        return None

    root_safetensors: List[int] = []
    other_safetensors: List[int] = []
    root_pytorch_bins: List[int] = []

    for item in siblings:
        if not isinstance(item, Mapping):
            continue
        rfilename = item.get("rfilename")
        if not isinstance(rfilename, str) or not rfilename.strip():
            continue
        rel = rfilename.strip().replace("\\", "/")
        low = rel.lower()
        if any(low.startswith(prefix) for prefix in _AUXILIARY_WEIGHT_PREFIXES):
            continue
        size_bytes = _sibling_size_bytes(item)
        if size_bytes is None:
            continue
        is_root = "/" not in rel
        if low.endswith(".safetensors"):
            if is_root:
                root_safetensors.append(size_bytes)
            else:
                other_safetensors.append(size_bytes)
        elif is_root and low.endswith(".bin") and ("pytorch_model" in low or low == "model.bin"):
            root_pytorch_bins.append(size_bytes)

    chosen = root_safetensors or other_safetensors or root_pytorch_bins
    if not chosen:
        return None
    return round(sum(chosen) / (1024.0**3), 4)


def extract_hf_model_metadata(raw_item: Mapping[str, Any]) -> Dict[str, Any]:
    """从 HF Hub REST API 单模型对象提取轻量准入元数据（纯函数）。"""
    model_id = str(raw_item.get("id") or raw_item.get("modelId") or "").strip()
    revision_sha = normalize_revision_sha(
        raw_item.get("sha") if isinstance(raw_item.get("sha"), str) else None
    )
    lic, lic_src = _extract_license_from_hf_item(raw_item)
    gated = _extract_gated_from_hf_item(raw_item)
    params_b, params_src = _extract_params_from_hf_item(model_id, raw_item)
    weight_gb = _extract_primary_weight_gb(raw_item)

    pipeline_tag_raw = raw_item.get("pipeline_tag")
    pipeline_tag = (
        pipeline_tag_raw.strip().lower()
        if isinstance(pipeline_tag_raw, str) and pipeline_tag_raw.strip()
        else None
    )
    raw_tags = raw_item.get("tags")
    tags = (
        tuple(t.strip().lower() for t in raw_tags if isinstance(t, str) and t.strip())
        if isinstance(raw_tags, list)
        else ()
    )

    last_mod_raw = raw_item.get("lastModified") or raw_item.get("createdAt")
    last_modified = (
        last_mod_raw.strip() if isinstance(last_mod_raw, str) and last_mod_raw.strip() else None
    )

    return {
        "model_id": model_id,
        "revision_sha": revision_sha,
        "license": lic,
        "license_source": lic_src,
        "gated": gated,
        "params_b": params_b,
        "params_source": params_src,
        "weight_gb": weight_gb,
        "pipeline_tag": pipeline_tag,
        "tags": tags,
        "last_modified": last_modified,
    }


def _extract_config_stats(
    model_id: str, config_data: Optional[Mapping[str, Any]]
) -> Tuple[Optional[str], Optional[int], Optional[int]]:
    model_type: Optional[str] = None
    max_seq_len: Optional[int] = None
    hidden_size: Optional[int] = None
    if isinstance(config_data, Mapping):
        mt = config_data.get("model_type")
        if isinstance(mt, str) and mt.strip():
            model_type = mt.strip()
        mp = config_data.get("max_position_embeddings")
        if isinstance(mp, int) and not isinstance(mp, bool) and mp > 0:
            max_seq_len = mp
        hs = config_data.get("hidden_size")
        if isinstance(hs, int) and not isinstance(hs, bool) and hs > 0:
            hidden_size = hs

    if max_seq_len is None or hidden_size is None:
        builtin = get_builtin_profile(model_id)
        if builtin is not None:
            if max_seq_len is None:
                max_seq_len = builtin.max_seq_length
            if hidden_size is None:
                hidden_size = builtin.default_dimension

    return model_type, max_seq_len, hidden_size


def evaluate_candidate_admission(
    candidate: DiscoveredCandidate,
    *,
    hardware_profile: HardwareProfileName,
    limits: HardwareAdmissionLimits,
    allowed_licenses: Sequence[str] = DEFAULT_ALLOWED_LICENSES,
    disallowed_prefixes: Sequence[str] = DEFAULT_DISALLOWED_LICENSE_PREFIXES,
    allow_unlisted_license: bool = False,
    allow_remote_code: bool = False,
    installed_model_types: Optional[Set[str]] = None,
    min_max_seq_length: Optional[int] = None,
    exclude_models: Collection[str] = (),
    require_size_metadata: bool = False,
    offline: bool = False,
) -> AdmissionResult:
    """按硬规则对单个候选模型执行零权重下载准入过滤（纯函数）。

    检查顺序（短路优先返回最明确的阻塞原因）：
    1. 显式排除清单（exclude_models）
    2. 门控限制（gated=True 或远端 401/403）
    3. 协议白名单（复用 #719 classify_license）
    4. 参数量与主权重体积上限（按硬件档位）
    5. 声明式上下文长度下限（若配置 min_max_seq_length）
    6. `config.json` 架构与远程代码安全兼容性（复用 #717 validate_config_compatibility）
    """
    model_id = candidate.model_id
    rev = normalize_revision_sha(candidate.revision_sha)
    warnings: List[str] = list(candidate.warnings)

    # 协议回退：候选元数据 > 内置注册表 > unknown
    lic = (
        candidate.license.strip().lower()
        if isinstance(candidate.license, str) and candidate.license.strip()
        else None
    )
    lic_src = candidate.license_source if lic else "unknown"
    if lic is None:
        builtin_lic = BUILTIN_MODEL_LICENSES.get(model_id)
        if builtin_lic:
            lic = builtin_lic
            lic_src = "builtin"

    model_type, max_seq_len, hidden_size = _extract_config_stats(model_id, candidate.config_data)
    gated_flag = bool(candidate.gated) or candidate.config_error == "gated_model"

    def _filtered(
        reason: str,
        detail: str,
        *,
        retryable: bool = False,
        requires_remote: bool = False,
    ) -> AdmissionResult:
        return AdmissionResult(
            model_id=model_id,
            revision_sha=rev,
            status="filtered",
            filter_reason=reason,
            filter_detail=detail,
            retryable=retryable,
            license=lic,
            license_source=lic_src,
            gated=gated_flag,
            params_b=candidate.params_b,
            weight_gb=candidate.weight_gb,
            model_type=model_type,
            max_seq_length=max_seq_len,
            hidden_size=hidden_size,
            requires_trust_remote_code=requires_remote,
            sources=candidate.sources,
            warnings=tuple(warnings),
        )

    # 1. 排除列表
    if model_id in exclude_models:
        return _filtered("excluded_by_config", f"模型 {model_id!r} 位于配置 exclude_models 清单中")

    # 2. 门控与鉴权失败检查（优先于协议校验，避免无效 HF_TOKEN 导致的 401 误报 missing_license）
    if candidate.config_error == "auth_failed":
        detail = candidate.config_error_detail or (
            f"访问 {model_id!r} 返回 HTTP 401，请检查 HF_TOKEN 是否失效或过期"
        )
        return _filtered("auth_failed", detail, retryable=True)

    if gated_flag:
        detail = (
            candidate.config_error_detail
            or f"模型 {model_id!r} 为门控仓库（gated/401/403），需授权访问"
        )
        return _filtered("gated_model", detail)

    # 3. 协议白名单检查
    lic_class = classify_license(
        lic,
        allowed_licenses=allowed_licenses,
        disallowed_prefixes=disallowed_prefixes,
    )
    if lic_class == "disallowed":
        return _filtered(
            "disallowed_license",
            f"模型协议 {lic!r} 属于受限/非商用许可，不允许进入自动实测",
        )
    if lic_class == "manual_review":
        if not allow_unlisted_license:
            if not lic or lic in ("unknown", "other"):
                return _filtered(
                    "missing_license",
                    f"模型 {model_id!r} 缺少明确开源协议声明（license={lic or 'unknown'!r}）",
                )
            return _filtered(
                "unapproved_license",
                f"模型协议 {lic!r} 不在允许的商用开源白名单内（可配置 allow_unlisted_license=true 转人工复核）",
            )
        warnings.append(f"unlisted_license_requires_review: license={lic or 'unknown'!r}")

    # 4. 硬件档位参数量与主权重体积上限
    if candidate.params_b is not None and candidate.params_b > limits.max_params_b:
        return _filtered(
            "exceeds_param_limit",
            f"模型参数量 {candidate.params_b:.3f}B 超过 {hardware_profile} 档位上限 {limits.max_params_b:.3f}B",
        )
    if candidate.weight_gb is not None and candidate.weight_gb > limits.max_weight_gb:
        return _filtered(
            "exceeds_weight_limit",
            f"模型主权重体积 {candidate.weight_gb:.2f}GB 超过 {hardware_profile} 档位上限 {limits.max_weight_gb:.2f}GB",
        )
    if candidate.params_b is None and candidate.weight_gb is None:
        if require_size_metadata:
            return _filtered(
                "missing_size_metadata",
                f"模型 {model_id!r} 缺少参数量与权重体积元数据（require_size_metadata=true）",
            )
        warnings.append("size_metadata_missing")

    # 5. 声明式上下文长度下限（可选，不覆写运行时截断）
    if (
        min_max_seq_length is not None
        and max_seq_len is not None
        and max_seq_len < min_max_seq_length
    ):
        return _filtered(
            "below_min_seq_length",
            f"模型声明最大上下文长度 {max_seq_len} 低于要求下限 {min_max_seq_length}",
        )

    # 6. config.json 架构兼容性与远程代码安全校验
    if candidate.config_error:
        err = candidate.config_error
        detail = candidate.config_error_detail or f"config.json 预检失败 ({err})"
        if err == "auth_failed":
            return _filtered("auth_failed", detail, retryable=True)
        if err == "config_fetch_failed":
            return _filtered("config_fetch_failed", detail, retryable=True)
        if err == "metadata_unavailable_offline":
            return _filtered("metadata_unavailable_offline", detail, retryable=True)
        if err == "missing_config_json":
            return _filtered("missing_config_json", detail, retryable=False)
        return _filtered("invalid_config", detail, retryable=False)

    if candidate.config_data is None:
        if offline:
            return _filtered(
                "metadata_unavailable_offline",
                f"离线模式下未在本地缓存找到 {model_id!r} 的 config.json，无法完成架构预检",
                retryable=True,
            )
        return _filtered(
            "missing_config_json",
            f"模型 {model_id!r} 缺少 config.json，无法确认架构兼容性",
            retryable=False,
        )

    try:
        validate_config_compatibility(
            model_id,
            candidate.config_data,
            installed_model_types=installed_model_types,
            allow_remote_code=allow_remote_code,
        )
    except IncompatibleModelError as exc:
        return _filtered(
            exc.reason,
            exc.detail or str(exc),
            retryable=False,
            requires_remote=(exc.reason == "requires_trust_remote_code"),
        )

    if installed_model_types is None:
        warnings.append("transformers_not_installed_model_type_unchecked")

    return AdmissionResult(
        model_id=model_id,
        revision_sha=rev,
        status="admitted",
        filter_reason=None,
        filter_detail=None,
        retryable=False,
        license=lic,
        license_source=lic_src,
        gated=False,
        params_b=candidate.params_b,
        weight_gb=candidate.weight_gb,
        model_type=model_type,
        max_seq_length=max_seq_len,
        hidden_size=hidden_size,
        requires_trust_remote_code=False,
        sources=candidate.sources,
        warnings=tuple(warnings),
    )


__all__ = [
    "estimate_params_b_from_name",
    "evaluate_candidate_admission",
    "extract_hf_model_metadata",
]
