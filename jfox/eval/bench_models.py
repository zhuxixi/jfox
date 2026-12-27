"""`jfox eval bench` 多模型隔离评测纯数据契约与阈值解析（#719 / Epic #723）。

顶层严格零重依赖（不导入 torch / transformers / sentence_transformers / chromadb / numpy），
供决策闸门、隔离编排器、CLI 与下游 #720 模型雷达账本共同引用。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Literal, Mapping, Optional, Tuple

import yaml

from .metrics import EvalSummary

HardwareProfileName = Literal["gpu", "cpu_8c", "cpu_4c"]
VALID_HARDWARE_PROFILES: Tuple[HardwareProfileName, ...] = ("gpu", "cpu_8c", "cpu_4c")

GateVerdict = Literal[
    "keep_current",
    "recommend_switch",
    "needs_manual_review",
    "incompatible",
]

# 方案 A（巡检常态流派）：常态维持现状退出 0，发现切换提案/待复核/不兼容分流为 10/20/30；
# 1 保留给命令级致命错误，2 保留给 CLI 参数语法错误。
VERDICT_EXIT_CODES: Mapping[GateVerdict, int] = {
    "keep_current": 0,
    "recommend_switch": 10,
    "needs_manual_review": 20,
    "incompatible": 30,
}

# 与 #720 模型雷达历史账本主键对齐的 schema 版本标识
EVAL_BENCH_SCHEMA_VERSION = "eval-bench-v1"

CandidateStatus = Literal[
    "ok",
    "failed",
    "timeout",
    "incompatible",
    "skipped_resource",
]

DEFAULT_ALLOWED_LICENSES: Tuple[str, ...] = (
    "mit",
    "apache-2.0",
    "bsd-2-clause",
    "bsd-3-clause",
    "isc",
    "mpl-2.0",
    "unlicense",
)

DEFAULT_DISALLOWED_LICENSE_PREFIXES: Tuple[str, ...] = (
    "cc-by-nc",
    "cc-nc",
    "agpl",
    "gpl",
    "lgpl",
    "proprietary",
    "commercial-restricted",
)


@dataclass(frozen=True)
class GateThresholds:
    """单个硬件档位下的切换决策闸门阈值契约。"""

    hardware_profile: HardwareProfileName
    min_hybrid_ndcg_gain_pct: float = 5.0
    min_hybrid_ndcg_abs_gain: float = 0.02
    min_headroom_capture_pct: float = 20.0
    bm25_blindspot_ndcg_threshold: float = 0.75
    bm25_blindspot_recall5_threshold: float = 0.60
    min_blindspot_ndcg_gain: float = 0.05
    min_blindspot_queries: int = 1
    max_semantic_ndcg_drop: float = 0.0
    max_stratum_ndcg_drop: float = 0.03
    max_no_answer_fp_rate: float = 0.15
    max_no_answer_fp_increase: float = 0.10
    max_unjudged_rate: float = 0.20
    max_query_p95_ms: float = 100.0
    max_rss_mb: float = 8192.0
    max_vram_mb: Optional[float] = 8192.0
    max_est_rebuild_4k_seconds: float = 300.0
    max_latency_ratio_for_auto_switch: float = 2.5
    allowed_licenses: Tuple[str, ...] = DEFAULT_ALLOWED_LICENSES
    disallowed_license_prefixes: Tuple[str, ...] = DEFAULT_DISALLOWED_LICENSE_PREFIXES
    require_manual_review_for_auto_probe: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "hardware_profile": self.hardware_profile,
            "min_hybrid_ndcg_gain_pct": self.min_hybrid_ndcg_gain_pct,
            "min_hybrid_ndcg_abs_gain": self.min_hybrid_ndcg_abs_gain,
            "min_headroom_capture_pct": self.min_headroom_capture_pct,
            "bm25_blindspot_ndcg_threshold": self.bm25_blindspot_ndcg_threshold,
            "bm25_blindspot_recall5_threshold": self.bm25_blindspot_recall5_threshold,
            "min_blindspot_ndcg_gain": self.min_blindspot_ndcg_gain,
            "min_blindspot_queries": self.min_blindspot_queries,
            "max_semantic_ndcg_drop": self.max_semantic_ndcg_drop,
            "max_stratum_ndcg_drop": self.max_stratum_ndcg_drop,
            "max_no_answer_fp_rate": self.max_no_answer_fp_rate,
            "max_no_answer_fp_increase": self.max_no_answer_fp_increase,
            "max_unjudged_rate": self.max_unjudged_rate,
            "max_query_p95_ms": self.max_query_p95_ms,
            "max_rss_mb": self.max_rss_mb,
            "max_vram_mb": self.max_vram_mb,
            "max_est_rebuild_4k_seconds": self.max_est_rebuild_4k_seconds,
            "max_latency_ratio_for_auto_switch": self.max_latency_ratio_for_auto_switch,
            "allowed_licenses": list(self.allowed_licenses),
            "disallowed_license_prefixes": list(self.disallowed_license_prefixes),
            "require_manual_review_for_auto_probe": self.require_manual_review_for_auto_probe,
        }


DEFAULT_GATE_THRESHOLDS: Mapping[HardwareProfileName, GateThresholds] = {
    "gpu": GateThresholds(
        hardware_profile="gpu",
        max_query_p95_ms=100.0,
        max_rss_mb=8192.0,
        max_vram_mb=8192.0,
        max_est_rebuild_4k_seconds=300.0,
    ),
    "cpu_8c": GateThresholds(
        hardware_profile="cpu_8c",
        max_query_p95_ms=250.0,
        max_rss_mb=4096.0,
        max_vram_mb=None,
        max_est_rebuild_4k_seconds=1800.0,
    ),
    "cpu_4c": GateThresholds(
        hardware_profile="cpu_4c",
        max_query_p95_ms=500.0,
        max_rss_mb=2048.0,
        max_vram_mb=None,
        max_est_rebuild_4k_seconds=3600.0,
    ),
}

DEFAULT_CPU_THREADS_BY_PROFILE: Mapping[HardwareProfileName, Optional[int]] = {
    "gpu": None,
    "cpu_8c": 8,
    "cpu_4c": 4,
}


@dataclass(frozen=True)
class ModelMetaOverride:
    """外部透传的候选模型元数据（供 #720 模型雷达经 --model-meta 注入）。"""

    model_id: str
    license: Optional[str] = None
    revision_sha: Optional[str] = None
    gated: Optional[bool] = None
    params_b: Optional[float] = None


@dataclass(frozen=True)
class PerformanceMetrics:
    """单模型硬件与耗时三维度实测指标。"""

    cold_start_seconds: Optional[float] = None
    query_latency_p50_ms: Optional[float] = None
    query_latency_p95_ms: Optional[float] = None
    index_build_seconds: Optional[float] = None
    index_notes_per_second: Optional[float] = None
    est_rebuild_current_seconds: Optional[float] = None
    est_rebuild_4000_seconds: Optional[float] = None
    peak_rss_mb: Optional[float] = None
    peak_vram_mb: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cold_start_seconds": self.cold_start_seconds,
            "query_latency_p50_ms": self.query_latency_p50_ms,
            "query_latency_p95_ms": self.query_latency_p95_ms,
            "index_build_seconds": self.index_build_seconds,
            "index_notes_per_second": self.index_notes_per_second,
            "est_rebuild_current_seconds": self.est_rebuild_current_seconds,
            "est_rebuild_4000_seconds": self.est_rebuild_4000_seconds,
            "peak_rss_mb": self.peak_rss_mb,
            "peak_vram_mb": self.peak_vram_mb,
        }


@dataclass(frozen=True)
class SimilaritySnapshot:
    """真实笔记最近邻余弦相似度分位分布快照（对齐 #714）。"""

    p50: Optional[float] = None
    p75: Optional[float] = None
    p90: Optional[float] = None
    p95: Optional[float] = None
    p99: Optional[float] = None
    note_count: int = 0
    sampled: bool = False
    note_type_scope: str = "permanent"
    dimension: Optional[int] = None
    default_pass_below: Optional[int] = None
    calibration_note: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "p50": self.p50,
            "p75": self.p75,
            "p90": self.p90,
            "p95": self.p95,
            "p99": self.p99,
            "note_count": self.note_count,
            "sampled": self.sampled,
            "note_type_scope": self.note_type_scope,
            "dimension": self.dimension,
            "default_pass_below": self.default_pass_below,
            "calibration_note": self.calibration_note,
        }


@dataclass(frozen=True)
class ComplianceMeta:
    """模型协议、加载精度、上下文长度与架构兼容元信息。"""

    license: Optional[str] = None
    license_source: str = "unknown"
    gated: bool = False
    requires_trust_remote_code: bool = False
    dtype: Optional[str] = None
    max_seq_length: Optional[int] = None
    profile_source: Optional[str] = None
    used_auto_probe: bool = False
    adapter_fingerprint: Optional[str] = None
    dimension: Optional[int] = None
    device: Optional[str] = None
    revision_sha: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "license": self.license,
            "license_source": self.license_source,
            "gated": self.gated,
            "requires_trust_remote_code": self.requires_trust_remote_code,
            "dtype": self.dtype,
            "max_seq_length": self.max_seq_length,
            "profile_source": self.profile_source,
            "used_auto_probe": self.used_auto_probe,
            "adapter_fingerprint": self.adapter_fingerprint,
            "dimension": self.dimension,
            "device": self.device,
            "revision_sha": self.revision_sha,
        }


@dataclass(frozen=True)
class Bm25Attribution:
    """BM25 托底占比与 Embedding 端到端边际收益归因（基于 NDCG@10）。"""

    bm25_ndcg_at_10: Optional[float] = None
    hybrid_ndcg_at_10: Optional[float] = None
    semantic_ndcg_at_10: Optional[float] = None
    bm25_share_of_hybrid: Optional[float] = None
    embedding_net_gain: Optional[float] = None
    bm25_gap_fill_rate: Optional[float] = None
    remaining_headroom: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bm25_ndcg_at_10": self.bm25_ndcg_at_10,
            "hybrid_ndcg_at_10": self.hybrid_ndcg_at_10,
            "semantic_ndcg_at_10": self.semantic_ndcg_at_10,
            "bm25_share_of_hybrid": self.bm25_share_of_hybrid,
            "embedding_net_gain": self.embedding_net_gain,
            "bm25_gap_fill_rate": self.bm25_gap_fill_rate,
            "remaining_headroom": self.remaining_headroom,
        }


@dataclass(frozen=True)
class Bm25BlindspotMetrics:
    """BM25 盲区切片（BM25 表现不佳的查询子集）上的模型挽回指标。"""

    query_count: int = 0
    query_ids: Tuple[str, ...] = ()
    bm25_ndcg_at_10: Optional[float] = None
    hybrid_ndcg_at_10: Optional[float] = None
    semantic_ndcg_at_10: Optional[float] = None
    bm25_recall_at_10: Optional[float] = None
    hybrid_recall_at_10: Optional[float] = None
    rescue_ndcg_gain: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "query_count": self.query_count,
            "query_ids": list(self.query_ids),
            "bm25_ndcg_at_10": self.bm25_ndcg_at_10,
            "hybrid_ndcg_at_10": self.hybrid_ndcg_at_10,
            "semantic_ndcg_at_10": self.semantic_ndcg_at_10,
            "bm25_recall_at_10": self.bm25_recall_at_10,
            "hybrid_recall_at_10": self.hybrid_recall_at_10,
            "rescue_ndcg_gain": self.rescue_ndcg_gain,
        }


@dataclass(frozen=True)
class GateDecision:
    """单候选模型的切换决策闸门判定结果。"""

    verdict: GateVerdict
    exit_code: int
    reasons: Tuple[str, ...] = ()
    checks: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    deltas: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "verdict": self.verdict,
            "exit_code": self.exit_code,
            "reasons": list(self.reasons),
            "checks": {k: dict(v) for k, v in self.checks.items()},
            "deltas": dict(self.deltas),
        }


@dataclass(frozen=True)
class CandidateBenchResult:
    """单个候选模型的完整四维实测与闸门判定结果。"""

    model_id: str
    is_baseline: bool
    status: CandidateStatus
    error: Optional[str] = None
    error_code: Optional[str] = None
    quality: Mapping[str, EvalSummary] = field(default_factory=dict)
    performance: PerformanceMetrics = field(default_factory=PerformanceMetrics)
    similarity: Optional[SimilaritySnapshot] = None
    compliance: ComplianceMeta = field(default_factory=ComplianceMeta)
    bm25_attribution: Optional[Bm25Attribution] = None
    bm25_blindspot: Optional[Bm25BlindspotMetrics] = None
    decision: Optional[GateDecision] = None
    warnings: Tuple[str, ...] = ()
    cache_cleanup: Optional[Mapping[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model_id": self.model_id,
            "is_baseline": self.is_baseline,
            "status": self.status,
            "error": self.error,
            "error_code": self.error_code,
            "quality": {m: s.to_dict() for m, s in self.quality.items()},
            "performance": self.performance.to_dict(),
            "similarity": self.similarity.to_dict() if self.similarity is not None else None,
            "compliance": self.compliance.to_dict(),
            "bm25_attribution": (
                self.bm25_attribution.to_dict() if self.bm25_attribution is not None else None
            ),
            "bm25_blindspot": (
                self.bm25_blindspot.to_dict() if self.bm25_blindspot is not None else None
            ),
            "decision": self.decision.to_dict() if self.decision is not None else None,
            "warnings": list(self.warnings),
        }
        if self.cache_cleanup is not None:
            payload["cache_cleanup"] = dict(self.cache_cleanup)
        return payload


@dataclass(frozen=True)
class BenchReport:
    """一次完整 `jfox eval bench` 运行的不可变汇总报告。"""

    generated_at: str
    hardware_profile: HardwareProfileName
    device_requested: str
    cpu_threads: Optional[int]
    top_k: int
    rrf_k: int
    distance_threshold: float
    corpus_id: Optional[str]
    corpus_sha256: str
    corpus_note_count: int
    golden_sha256: str
    golden_query_count: int
    baseline_source: Literal["external_file", "in_run_model", "none"]
    baseline_model: Optional[str]
    shared_bm25_seconds: float
    shared_bm25_summary: Optional[EvalSummary]
    bm25_blindspot_query_ids: Tuple[str, ...]
    thresholds: GateThresholds
    overall_verdict: GateVerdict
    exit_code: int
    recommended_model: Optional[str]
    candidates: Tuple[CandidateBenchResult, ...]
    warnings: Tuple[str, ...] = ()
    cleanup_summary: Mapping[str, Any] = field(default_factory=dict)
    schema_version: int = 1
    eval_schema_version: str = EVAL_BENCH_SCHEMA_VERSION


def normalize_hardware_profile(value: str) -> HardwareProfileName:
    """校验并归一化硬件档位名（纯函数）。"""
    norm = value.strip().lower()
    if norm not in VALID_HARDWARE_PROFILES:
        raise ValueError(
            f"不支持的 hardware_profile={value!r}，仅允许: {', '.join(VALID_HARDWARE_PROFILES)}"
        )
    return norm  # type: ignore[return-value]


def _validate_finite_float(
    name: str, val: Any, *, allow_none: bool = False, min_value: Optional[float] = None
) -> Optional[float]:
    if val is None:
        if allow_none:
            return None
        raise ValueError(f"闸门配置字段 {name!r} 不能为 null")
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"闸门配置字段 {name!r} 必须为数字，收到 {val!r}")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"闸门配置字段 {name!r} 必须为有限数值，收到 {val!r}")
    if min_value is not None and f < min_value:
        raise ValueError(f"闸门配置字段 {name!r} 必须 >= {min_value}，收到 {f}")
    return f


def _validate_str_tuple(name: str, val: Any) -> Tuple[str, ...]:
    if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
        raise ValueError(f"闸门配置字段 {name!r} 必须为非空字符串列表")
    return tuple(x.strip().lower() for x in val)


def _load_json_or_yaml_mapping(path: Path, *, label: str) -> Dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"{label}文件不存在: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"无法读取{label}文件 {path}: {exc}") from exc
    try:
        if path.suffix.lower() == ".json":
            data = json.loads(text)
        else:
            data = yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        raise ValueError(f"解析{label}文件 {path} 失败: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{label}文件顶层必须为对象/映射: {path}")
    return data


_FLOAT_THRESHOLD_RULES: Mapping[str, Tuple[bool, Optional[float]]] = {
    "min_hybrid_ndcg_gain_pct": (False, 0.0),
    "min_hybrid_ndcg_abs_gain": (False, 0.0),
    "min_headroom_capture_pct": (False, 0.0),
    "bm25_blindspot_ndcg_threshold": (False, 0.0),
    "bm25_blindspot_recall5_threshold": (False, 0.0),
    "min_blindspot_ndcg_gain": (False, 0.0),
    "max_semantic_ndcg_drop": (False, 0.0),
    "max_stratum_ndcg_drop": (False, 0.0),
    "max_no_answer_fp_rate": (False, 0.0),
    "max_no_answer_fp_increase": (False, 0.0),
    "max_unjudged_rate": (False, 0.0),
    "max_query_p95_ms": (False, 1.0),
    "max_rss_mb": (False, 64.0),
    "max_vram_mb": (True, 64.0),
    "max_est_rebuild_4k_seconds": (False, 1.0),
    "max_latency_ratio_for_auto_switch": (False, 1.0),
}


def load_gate_thresholds(
    hardware_profile: HardwareProfileName,
    *,
    gate_config_path: Optional[Path] = None,
    cli_max_ram_mb: Optional[float] = None,
    cli_max_vram_mb: Optional[float] = None,
) -> GateThresholds:
    """按优先级（CLI 参数 > --gate-config > 硬件档位默认）解析决策闸门阈值。"""
    prof = normalize_hardware_profile(hardware_profile)
    base = DEFAULT_GATE_THRESHOLDS[prof]
    overrides: Dict[str, Any] = {}

    if gate_config_path is not None:
        raw = _load_json_or_yaml_mapping(gate_config_path, label="闸门配置")
        # 支持平铺键、{default: {...}, profiles: {gpu: {...}}} 及 {default: {...}, gpu: {...}} 任意组合：
        # 始终先收集顶层非结构键（防止静默丢弃顶层键或漏报拼写错误），再逐层覆写 default -> profile 块。
        merged_raw: Dict[str, Any] = {}
        structural_keys = ("default", "profiles", *VALID_HARDWARE_PROFILES)
        for k, v in raw.items():
            if k not in structural_keys:
                merged_raw[k] = v

        if "default" in raw:
            if not isinstance(raw["default"], Mapping):
                raise ValueError("闸门配置字段 'default' 必须为对象/映射")
            merged_raw.update(raw["default"])

        if "profiles" in raw:
            if not isinstance(raw["profiles"], Mapping):
                raise ValueError("闸门配置字段 'profiles' 必须为对象/映射")
            unknown_profs = sorted(set(raw["profiles"]) - set(VALID_HARDWARE_PROFILES))
            if unknown_profs:
                raise ValueError(f"闸门配置 profiles 包含未识别档位: {', '.join(unknown_profs)}")
            if prof in raw["profiles"]:
                prof_block = raw["profiles"][prof]
                if not isinstance(prof_block, Mapping):
                    raise ValueError(f"闸门配置 profiles.{prof} 必须为对象/映射")
                merged_raw.update(prof_block)

        if prof in raw:
            if not isinstance(raw[prof], Mapping):
                raise ValueError(f"闸门配置字段 {prof!r} 必须为对象/映射")
            merged_raw.update(raw[prof])

        valid_keys = set(_FLOAT_THRESHOLD_RULES) | {
            "min_blindspot_queries",
            "allowed_licenses",
            "disallowed_license_prefixes",
            "require_manual_review_for_auto_probe",
        }
        unknown = sorted(set(merged_raw) - valid_keys)
        if unknown:
            raise ValueError(f"闸门配置包含未识别字段: {', '.join(unknown)}")

        for key, value in merged_raw.items():
            if key in _FLOAT_THRESHOLD_RULES:
                allow_none, min_val = _FLOAT_THRESHOLD_RULES[key]
                overrides[key] = _validate_finite_float(
                    key, value, allow_none=allow_none, min_value=min_val
                )
            elif key == "min_blindspot_queries":
                if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                    raise ValueError(
                        f"闸门配置字段 'min_blindspot_queries' 必须为正整数，收到 {value!r}"
                    )
                overrides[key] = value
            elif key in ("allowed_licenses", "disallowed_license_prefixes"):
                overrides[key] = _validate_str_tuple(key, value)
            elif key == "require_manual_review_for_auto_probe":
                if not isinstance(value, bool):
                    raise ValueError(f"闸门配置字段 {key!r} 必须为布尔值，收到 {value!r}")
                overrides[key] = value

    if cli_max_ram_mb is not None:
        overrides["max_rss_mb"] = _validate_finite_float(
            "max_ram_mb", cli_max_ram_mb, allow_none=False, min_value=64.0
        )
    if cli_max_vram_mb is not None:
        overrides["max_vram_mb"] = _validate_finite_float(
            "max_vram_mb", cli_max_vram_mb, allow_none=False, min_value=64.0
        )

    return replace(base, **overrides) if overrides else base


def load_model_meta_overrides(path: Path) -> Dict[str, ModelMetaOverride]:
    """解析外部 --model-meta JSON/YAML 文件（供 #720 模型雷达透传元数据）。"""
    raw = _load_json_or_yaml_mapping(path, label="模型元数据")
    entries = raw.get("models") if isinstance(raw.get("models"), Mapping) else raw
    if not isinstance(entries, Mapping):
        raise ValueError(f"模型元数据文件格式错误（期望 model_id -> dict 映射）: {path}")

    result: Dict[str, ModelMetaOverride] = {}
    for model_id, item in entries.items():
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError(f"模型元数据键必须为非空字符串: {model_id!r}")
        if not isinstance(item, Mapping):
            raise ValueError(f"模型 {model_id!r} 的元数据条目必须为映射")
        lic_raw = item.get("license")
        lic = lic_raw.strip().lower() if isinstance(lic_raw, str) and lic_raw.strip() else None
        rev_raw = item.get("revision_sha") or item.get("revision")
        rev = rev_raw.strip() if isinstance(rev_raw, str) and rev_raw.strip() else None
        gated_raw = item.get("gated")
        gated = gated_raw if isinstance(gated_raw, bool) else None
        params_raw = item.get("params_b")
        params_b: Optional[float] = None
        if (
            params_raw is not None
            and not isinstance(params_raw, bool)
            and isinstance(params_raw, (int, float))
            and math.isfinite(float(params_raw))
        ):
            params_b = float(params_raw)
        result[model_id.strip()] = ModelMetaOverride(
            model_id=model_id.strip(),
            license=lic,
            revision_sha=rev,
            gated=gated,
            params_b=params_b,
        )
    return result
