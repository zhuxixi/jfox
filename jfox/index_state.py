"""索引状态持久层（#539 / #718）：.zk/index_state.json 的读、原子写与模型指纹校验。

`index status` 的 last_rebuild 与模型指纹事实来源；`index rebuild` / `rebuild-bm25` /
`index repair` / 空库首次向量写入等成功路径写入。纯文件 IO 与纯逻辑比对，无索引/模型依赖。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Literal, Mapping, Optional, Tuple

from .config import ZKConfig, config

STATE_FILENAME = "index_state.json"
UNKNOWN_MODEL_LABEL = "unknown"
FINGERPRINT_KEYS: Tuple[str, ...] = (
    "embedding_model",
    "adapter_fingerprint",
    "embedding_dimension",
)

MismatchReason = Literal[
    "dimension_mismatch",
    "model_mismatch",
    "adapter_fingerprint_mismatch",
]
CompatibilityStatus = Literal[
    "consistent",
    "mismatch",
    "legacy_unknown",
    "runtime_unknown",
    "empty",
]
RuntimeSource = Literal["daemon", "local", "config", "unknown"]


def _clean_model_str(value: Any) -> Optional[str]:
    """清洗模型名字符串：拒绝空串、auto/unknown/unavailable 占位符及非 str 类型。"""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or stripped.lower() in ("auto", "unknown", "unavailable"):
        return None
    return stripped


def _clean_fingerprint_str(value: Any) -> Optional[str]:
    """清洗适配层指纹字符串：仅接受非空 str。"""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _clean_positive_int(value: Any) -> Optional[int]:
    """清洗向量维度：仅接受正整数（显式拒绝 bool）。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


@dataclass(frozen=True)
class IndexFingerprint:
    """持久化在 .zk/index_state.json 中的索引模型指纹（纯数据契约，#718）。"""

    embedding_model: Optional[str] = None
    adapter_fingerprint: Optional[str] = None
    embedding_dimension: Optional[int] = None

    def is_empty(self) -> bool:
        return (
            _clean_model_str(self.embedding_model) is None
            and _clean_fingerprint_str(self.adapter_fingerprint) is None
            and _clean_positive_int(self.embedding_dimension) is None
        )

    def has_model_identity(self) -> bool:
        return (
            _clean_model_str(self.embedding_model) is not None
            or _clean_fingerprint_str(self.adapter_fingerprint) is not None
        )

    def to_state_fields(self) -> Dict[str, Any]:
        fields: Dict[str, Any] = {}
        model = _clean_model_str(self.embedding_model)
        fp = _clean_fingerprint_str(self.adapter_fingerprint)
        dim = _clean_positive_int(self.embedding_dimension)
        if model is not None:
            fields["embedding_model"] = model
        if fp is not None:
            fields["adapter_fingerprint"] = fp
        if dim is not None:
            fields["embedding_dimension"] = dim
        return fields


@dataclass(frozen=True)
class RuntimeModelIdentity:
    """当前运行期（daemon / 本地已加载 / 显式配置）解析到的模型身份（纯数据契约）。"""

    model: Optional[str] = None
    adapter_fingerprint: Optional[str] = None
    dimension: Optional[int] = None
    source: RuntimeSource = "unknown"

    def is_known(self) -> bool:
        return (
            _clean_model_str(self.model) is not None
            or _clean_fingerprint_str(self.adapter_fingerprint) is not None
            or _clean_positive_int(self.dimension) is not None
        )

    def to_index_fingerprint(self) -> IndexFingerprint:
        return IndexFingerprint(
            embedding_model=_clean_model_str(self.model),
            adapter_fingerprint=_clean_fingerprint_str(self.adapter_fingerprint),
            embedding_dimension=_clean_positive_int(self.dimension),
        )


@dataclass(frozen=True)
class FingerprintCheckResult:
    """索引落盘指纹与当前运行模型的联合校验结果（#718）。"""

    status: CompatibilityStatus
    reasons: Tuple[MismatchReason, ...] = ()
    needs_full_rebuild: bool = False
    threshold_recalibration_needed: bool = False
    indexed_dimension: Optional[int] = None
    summary: str = ""

    @property
    def consistent(self) -> Optional[bool]:
        if self.status == "consistent":
            return True
        if self.status == "mismatch":
            return False
        return None


def extract_index_fingerprint(state: Optional[Mapping[str, Any]]) -> IndexFingerprint:
    """从 index_state 字典中容错提取模型指纹（纯函数，缺失或畸形字段归 None）。"""
    if not isinstance(state, Mapping):
        return IndexFingerprint()
    return IndexFingerprint(
        embedding_model=_clean_model_str(state.get("embedding_model")),
        adapter_fingerprint=_clean_fingerprint_str(state.get("adapter_fingerprint")),
        embedding_dimension=_clean_positive_int(state.get("embedding_dimension")),
    )


def evaluate_index_compatibility(
    stored: IndexFingerprint,
    current: RuntimeModelIdentity,
    *,
    observed_dimension: Optional[int] = None,
    index_count: Optional[int] = None,
) -> FingerprintCheckResult:
    """联合比对索引指纹（及可选实测 Chroma 维度）与当前运行模型（纯函数，无 IO）。

    判定原则：
    - 空集合（index_count == 0 且无实测向量维度）返回 status="empty"，无需告警；
    - 运行期未提供任何模型/指纹/维度时返回 status="runtime_unknown"；
    - 维度、模型 ID、适配指纹三者中任一双方均有值且不等，即判 status="mismatch"；
    - 无失配但存量索引缺少模型与适配指纹时返回 status="legacy_unknown"（平滑兼容，不阻断）；
    - 双方在模型或适配指纹上至少完成一项比对且全部一致时返回 status="consistent"。
    """
    obs_dim = _clean_positive_int(observed_dimension)
    stored_dim = _clean_positive_int(stored.embedding_dimension)
    indexed_dim = obs_dim if obs_dim is not None else stored_dim

    if index_count == 0 and obs_dim is None:
        return FingerprintCheckResult(
            status="empty",
            indexed_dimension=None,
            summary="向量索引为空",
        )

    cur_model = _clean_model_str(current.model)
    cur_fp = _clean_fingerprint_str(current.adapter_fingerprint)
    cur_dim = _clean_positive_int(current.dimension)

    if cur_model is None and cur_fp is None and cur_dim is None:
        return FingerprintCheckResult(
            status="runtime_unknown",
            indexed_dimension=indexed_dim,
            summary="当前运行模型未加载或未解析",
        )

    reasons: List[MismatchReason] = []
    if cur_dim is not None and indexed_dim is not None and indexed_dim != cur_dim:
        reasons.append("dimension_mismatch")

    stored_model = _clean_model_str(stored.embedding_model)
    if stored_model is not None and cur_model is not None and stored_model != cur_model:
        reasons.append("model_mismatch")

    stored_fp = _clean_fingerprint_str(stored.adapter_fingerprint)
    if stored_fp is not None and cur_fp is not None and stored_fp != cur_fp:
        reasons.append("adapter_fingerprint_mismatch")

    if reasons:
        return FingerprintCheckResult(
            status="mismatch",
            reasons=tuple(reasons),
            needs_full_rebuild=True,
            threshold_recalibration_needed=True,
            indexed_dimension=indexed_dim,
            summary=f"索引与当前模型不匹配 ({', '.join(reasons)})",
        )

    if not stored.has_model_identity():
        return FingerprintCheckResult(
            status="legacy_unknown",
            indexed_dimension=indexed_dim,
            summary="存量旧索引未记录模型指纹，下次全量 rebuild 后将自动补录",
        )

    compared_identity = (stored_model is not None and cur_model is not None) or (
        stored_fp is not None and cur_fp is not None
    )
    if not compared_identity:
        return FingerprintCheckResult(
            status="runtime_unknown",
            indexed_dimension=indexed_dim,
            summary="当前运行端未提供模型身份，无法校验指纹一致性",
        )

    return FingerprintCheckResult(
        status="consistent",
        indexed_dimension=indexed_dim,
        summary="索引模型指纹与当前生效模型一致",
    )


def requires_full_rebuild(
    stored_state: Optional[Mapping[str, Any]],
    current: RuntimeModelIdentity,
    *,
    observed_dimension: Optional[int] = None,
    force: bool = False,
) -> Tuple[bool, List[str]]:
    """供 #693 增量重建协同调用的纯判定接口：判断本次是否必须清库全量重算。"""
    check = evaluate_index_compatibility(
        extract_index_fingerprint(stored_state),
        current,
        observed_dimension=observed_dimension,
    )
    if force:
        return True, ["force", *check.reasons]
    return check.needs_full_rebuild, list(check.reasons)


def format_fingerprint_mismatch_warning(
    stored: IndexFingerprint,
    current: RuntimeModelIdentity,
    check: FingerprintCheckResult,
    *,
    for_readonly_mount: bool = False,
    kb_name: Optional[str] = None,
) -> str:
    """拼装面向用户与 CLI 告警通道的统一模型指纹失配文案（纯函数）。"""
    idx_model = stored.embedding_model or UNKNOWN_MODEL_LABEL
    cur_model = current.model or UNKNOWN_MODEL_LABEL
    idx_dim = check.indexed_dimension
    cur_dim = current.dimension

    idx_parts = [idx_model]
    if idx_dim is not None:
        idx_parts.append(f"{idx_dim}维")
    if stored.adapter_fingerprint:
        idx_parts.append(f"fp={stored.adapter_fingerprint}")

    cur_parts = [cur_model]
    if cur_dim is not None:
        cur_parts.append(f"{cur_dim}维")
    if current.adapter_fingerprint:
        cur_parts.append(f"fp={current.adapter_fingerprint}")

    if "dimension_mismatch" in check.reasons:
        headline = (
            f"索引维度或模型与当前 embedding 模型不匹配"
            f"（索引: {', '.join(idx_parts)}；当前: {', '.join(cur_parts)}）。"
        )
    else:
        headline = (
            f"索引模型指纹与当前模型不匹配"
            f"（索引: {', '.join(idx_parts)}；当前: {', '.join(cur_parts)}），"
            "同维度不同模型或适配配置的向量空间不可混用。"
        )

    if for_readonly_mount:
        target = f" {kb_name}" if kb_name else " <name>"
        action_hint = f"请执行 jfox mount sync --full{target} 全量重建挂载缓存索引"
    else:
        action_hint = "请执行 jfox daemon restart 获取迁移引导，或 jfox index rebuild 重建索引"

    return f"{headline}{action_hint}，并检查 similarity 与 note_add.dedup_threshold 阈值校准。"


def _state_path(cfg: Optional[ZKConfig] = None) -> Path:
    use_cfg = cfg or config
    return use_cfg.zk_dir / STATE_FILENAME


def load_index_state(cfg: Optional[ZKConfig] = None) -> Optional[dict]:
    """读取索引状态；无文件、损坏 JSON 或非 dict 一律返回 None（容错不抛）。"""
    path = _state_path(cfg)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save_index_state(state: dict, cfg: Optional[ZKConfig] = None) -> bool:
    """原子写入索引状态（temp + os.replace）；返回是否成功。"""
    path = _state_path(cfg)
    tmp: Optional[str] = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True
    except OSError:
        return False
    finally:
        if tmp is not None and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def build_rebuild_state(
    semantic: bool,
    notes: int,
    now: Optional[datetime] = None,
    *,
    embedding_model: Optional[str] = None,
    adapter_fingerprint: Optional[str] = None,
    embedding_dimension: Optional[int] = None,
    existing_state: Optional[Mapping[str, Any]] = None,
) -> dict:
    """构造一次成功 rebuild 的状态记录（纯函数，now 可注入便于测试）。

    - 未传指纹参数且未传 existing_state 时保持原有 3 键形状（向后兼容 #539）；
    - semantic=True 时写入本次重建使用的真实模型指纹（不继承旧指纹，防止新旧混拼）；
    - semantic=False（rebuild-bm25 / semantic_skipped）且传入 existing_state 时，保留既有向量指纹。
    """
    ts = now or datetime.now()
    state: Dict[str, Any] = {
        "last_rebuild": ts.isoformat(),
        "semantic": semantic,
        "notes": notes,
    }
    if semantic:
        fp = IndexFingerprint(
            embedding_model=_clean_model_str(embedding_model),
            adapter_fingerprint=_clean_fingerprint_str(adapter_fingerprint),
            embedding_dimension=_clean_positive_int(embedding_dimension),
        )
        state.update(fp.to_state_fields())
    elif existing_state is not None:
        preserved = extract_index_fingerprint(existing_state)
        state.update(preserved.to_state_fields())
    return state


def merge_fingerprint_state(
    existing: Optional[Mapping[str, Any]],
    fp: IndexFingerprint,
) -> dict:
    """把新模型指纹覆写合并进既有 index_state（纯函数，不修改入参）。

    先移除旧指纹键再写入新指纹非空字段，避免新模型与旧 adapter_fingerprint 拼装；
    保留 last_rebuild / last_repair 等其他状态键。
    """
    base: Dict[str, Any] = dict(existing) if isinstance(existing, Mapping) else {}
    for key in FINGERPRINT_KEYS:
        base.pop(key, None)
    base.update(fp.to_state_fields())
    return base


def build_repair_state(repaired: int, removed: int, now: Optional[datetime] = None) -> dict:
    """构造一次成功 repair 的状态片段（#387，纯函数，now 可注入便于测试）。

    只含 repair 自己的键；与既有 state 的合并见 merge_repair_state。
    """
    ts = now or datetime.now()
    return {"last_repair": ts.isoformat(), "repaired": repaired, "removed": removed}


def merge_repair_state(existing: Optional[dict], fragment: dict) -> dict:
    """把 repair 状态片段合并进既有 index_state（#387，纯函数）。

    返回新 dict，不修改入参；existing 为 None / 非 dict 时按 {} 处理。
    保证 repair 写入不会丢掉 rebuild 留下的 last_rebuild / semantic / notes 及模型指纹。
    """
    base = dict(existing) if isinstance(existing, dict) else {}
    base.update(fragment)
    return base
