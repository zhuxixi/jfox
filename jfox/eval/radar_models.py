"""模型雷达发现与评测历史账本纯数据契约与配置解析（#720 / Epic #723）。

顶层严格零重依赖（不导入 torch / transformers / sentence_transformers / chromadb / numpy），
供模型雷达发现源、准入过滤器、持久化账本、CLI 与下游 #721 月度自动巡检共同引用。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence, Tuple

import yaml

from .bench_models import (
    DEFAULT_ALLOWED_LICENSES,
    DEFAULT_DISALLOWED_LICENSE_PREFIXES,
    EVAL_BENCH_SCHEMA_VERSION,
    VALID_HARDWARE_PROFILES,
    HardwareProfileName,
    normalize_hardware_profile,
)

# 与 HuggingFace Hub 规范对齐的安全模型 ID 正则（禁止路径遍历、查询串与空白）
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")

AdmissionStatus = Literal["admitted", "filtered"]
HumanDecisionType = Literal["rejected_by_human", "wontfix", "approved"]
VALID_HUMAN_DECISIONS: Tuple[HumanDecisionType, ...] = (
    "rejected_by_human",
    "wontfix",
    "approved",
)

DEFAULT_HF_ORGANIZATIONS: Tuple[str, ...] = (
    "BAAI",
    "Qwen",
    "microsoft",
    "Alibaba-NLP",
    "google",
    "intfloat",
    "jinaai",
)

DEFAULT_HF_TASK_TAGS: Tuple[str, ...] = (
    "sentence-transformers",
    "feature-extraction",
)

# 评测历史账本 schema 版本
LEDGER_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class HardwareAdmissionLimits:
    """单个硬件档位下的轻量准入上限（在下载权重前过滤）。"""

    hardware_profile: HardwareProfileName
    max_params_b: float
    max_weight_gb: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "hardware_profile": self.hardware_profile,
            "max_params_b": self.max_params_b,
            "max_weight_gb": self.max_weight_gb,
        }


DEFAULT_HARDWARE_ADMISSION_LIMITS: Mapping[HardwareProfileName, HardwareAdmissionLimits] = {
    "gpu": HardwareAdmissionLimits(
        hardware_profile="gpu",
        max_params_b=1.5,
        max_weight_gb=6.0,
    ),
    "cpu_8c": HardwareAdmissionLimits(
        hardware_profile="cpu_8c",
        max_params_b=0.6,
        max_weight_gb=2.5,
    ),
    "cpu_4c": HardwareAdmissionLimits(
        hardware_profile="cpu_4c",
        max_params_b=0.4,
        max_weight_gb=1.6,
    ),
}


@dataclass(frozen=True)
class HFHubSourceConfig:
    """HuggingFace Hub 机构关注源配置。"""

    enabled: bool = True
    organizations: Tuple[str, ...] = DEFAULT_HF_ORGANIZATIONS
    task_tags: Tuple[str, ...] = DEFAULT_HF_TASK_TAGS
    lookback_days: Optional[int] = 90
    limit_per_org: int = 20
    endpoint: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "organizations": list(self.organizations),
            "task_tags": list(self.task_tags),
            "lookback_days": self.lookback_days,
            "limit_per_org": self.limit_per_org,
            "endpoint": self.endpoint,
        }


@dataclass(frozen=True)
class LeaderboardSourceConfig:
    """公开榜单/社区源配置（支持远程 JSON URL 或本地 JSON/YAML 快照文件）。"""

    name: str
    url: Optional[str] = None
    path: Optional[str] = None
    enabled: bool = True
    top_n: Optional[int] = None
    min_score: Optional[float] = None
    languages: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "url": self.url,
            "path": self.path,
            "enabled": self.enabled,
            "top_n": self.top_n,
            "min_score": self.min_score,
            "languages": list(self.languages),
        }


@dataclass(frozen=True)
class ManualCandidateSpec:
    """本地手工候选条目（允许附带可选元数据覆写，供离线或快速测试使用）。"""

    model_id: str
    license: Optional[str] = None
    revision_sha: Optional[str] = None
    gated: Optional[bool] = None
    params_b: Optional[float] = None
    weight_gb: Optional[float] = None
    note: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "license": self.license,
            "revision_sha": self.revision_sha,
            "gated": self.gated,
            "params_b": self.params_b,
            "weight_gb": self.weight_gb,
            "note": self.note,
        }


@dataclass(frozen=True)
class RadarConfig:
    """模型雷达完整可插拔配置。"""

    hf_hub: HFHubSourceConfig = field(default_factory=HFHubSourceConfig)
    leaderboards: Tuple[LeaderboardSourceConfig, ...] = ()
    manual_models: Tuple[ManualCandidateSpec, ...] = ()
    hardware_limits: Mapping[HardwareProfileName, HardwareAdmissionLimits] = field(
        default_factory=lambda: dict(DEFAULT_HARDWARE_ADMISSION_LIMITS)
    )
    allowed_licenses: Tuple[str, ...] = DEFAULT_ALLOWED_LICENSES
    disallowed_license_prefixes: Tuple[str, ...] = DEFAULT_DISALLOWED_LICENSE_PREFIXES
    allow_unlisted_license: bool = False
    allow_remote_code: bool = False
    require_size_metadata: bool = False
    min_max_seq_length: Optional[int] = None
    exclude_models: Tuple[str, ...] = ()
    timeout_seconds: float = 15.0

    def limits_for(self, hardware_profile: HardwareProfileName) -> HardwareAdmissionLimits:
        prof = normalize_hardware_profile(hardware_profile)
        return self.hardware_limits.get(prof, DEFAULT_HARDWARE_ADMISSION_LIMITS[prof])


DEFAULT_RADAR_CONFIG = RadarConfig()


@dataclass(frozen=True)
class SourceError:
    """单个外部发现源故障或超时降级记录。"""

    source: str
    error: str
    status_code: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "error": self.error,
            "status_code": self.status_code,
        }


@dataclass(frozen=True)
class DiscoveredCandidate:
    """多源发现与轻量元数据补全后的候选模型记录。"""

    model_id: str
    sources: Tuple[str, ...] = ()
    revision_sha: str = "unknown"
    license: Optional[str] = None
    license_source: str = "unknown"
    gated: Optional[bool] = None
    params_b: Optional[float] = None
    params_source: str = "unknown"
    weight_gb: Optional[float] = None
    pipeline_tag: Optional[str] = None
    tags: Tuple[str, ...] = ()
    last_modified: Optional[str] = None
    leaderboard_score: Optional[float] = None
    leaderboard_rank: Optional[int] = None
    config_data: Optional[Mapping[str, Any]] = None
    config_source: str = "none"
    config_error: Optional[str] = None
    config_error_detail: Optional[str] = None
    warnings: Tuple[str, ...] = ()

    def to_summary_dict(self) -> Dict[str, Any]:
        model_type = None
        max_seq_length = None
        hidden_size = None
        if isinstance(self.config_data, Mapping):
            mt = self.config_data.get("model_type")
            if isinstance(mt, str) and mt.strip():
                model_type = mt.strip()
            mp = self.config_data.get("max_position_embeddings")
            if isinstance(mp, int) and not isinstance(mp, bool) and mp > 0:
                max_seq_length = mp
            hs = self.config_data.get("hidden_size")
            if isinstance(hs, int) and not isinstance(hs, bool) and hs > 0:
                hidden_size = hs
        return {
            "model_id": self.model_id,
            "sources": list(self.sources),
            "revision_sha": self.revision_sha,
            "license": self.license,
            "license_source": self.license_source,
            "gated": self.gated,
            "params_b": self.params_b,
            "params_source": self.params_source,
            "weight_gb": self.weight_gb,
            "pipeline_tag": self.pipeline_tag,
            "last_modified": self.last_modified,
            "leaderboard_score": self.leaderboard_score,
            "leaderboard_rank": self.leaderboard_rank,
            "model_type": model_type,
            "max_seq_length": max_seq_length,
            "hidden_size": hidden_size,
            "config_source": self.config_source,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class AdmissionResult:
    """单候选模型的轻量准入过滤判定结果。"""

    model_id: str
    revision_sha: str
    status: AdmissionStatus
    filter_reason: Optional[str] = None
    filter_detail: Optional[str] = None
    retryable: bool = False
    license: Optional[str] = None
    license_source: str = "unknown"
    gated: bool = False
    params_b: Optional[float] = None
    weight_gb: Optional[float] = None
    model_type: Optional[str] = None
    max_seq_length: Optional[int] = None
    hidden_size: Optional[int] = None
    requires_trust_remote_code: bool = False
    sources: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "revision_sha": self.revision_sha,
            "status": self.status,
            "filter_reason": self.filter_reason,
            "filter_detail": self.filter_detail,
            "retryable": self.retryable,
            "license": self.license,
            "license_source": self.license_source,
            "gated": self.gated,
            "params_b": self.params_b,
            "weight_gb": self.weight_gb,
            "model_type": self.model_type,
            "max_seq_length": self.max_seq_length,
            "hidden_size": self.hidden_size,
            "requires_trust_remote_code": self.requires_trust_remote_code,
            "sources": list(self.sources),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class SkippedCandidate:
    """因评测历史账本命中（已测或人工否决）而跳过的候选模型记录。"""

    model_id: str
    revision_sha: str
    skip_reason: Literal["already_evaluated", "human_rejected"]
    skip_detail: str
    sources: Tuple[str, ...] = ()
    previous_verdict: Optional[str] = None
    human_decision: Optional[str] = None
    issue_number: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "revision_sha": self.revision_sha,
            "skip_reason": self.skip_reason,
            "skip_detail": self.skip_detail,
            "sources": list(self.sources),
            "previous_verdict": self.previous_verdict,
            "human_decision": self.human_decision,
            "issue_number": self.issue_number,
        }


@dataclass(frozen=True)
class LedgerKey:
    """评测历史账本五维主键。"""

    model_id: str
    revision_sha: str
    snapshot_hash: str
    hardware_profile: HardwareProfileName
    eval_schema_version: str = EVAL_BENCH_SCHEMA_VERSION

    def to_key_string(self) -> str:
        return (
            f"{self.model_id}||{self.revision_sha}||{self.snapshot_hash}"
            f"||{self.hardware_profile}||{self.eval_schema_version}"
        )


@dataclass(frozen=True)
class LedgerEntry:
    """持久化评测历史账本单条记录。"""

    model_id: str
    revision_sha: str
    snapshot_hash: str
    hardware_profile: HardwareProfileName
    eval_schema_version: str = EVAL_BENCH_SCHEMA_VERSION
    discovered_at: Optional[str] = None
    updated_at: Optional[str] = None
    sources: Tuple[str, ...] = ()
    admission_status: Optional[AdmissionStatus] = None
    filter_reason: Optional[str] = None
    filter_detail: Optional[str] = None
    retryable: bool = False
    license: Optional[str] = None
    gated: Optional[bool] = None
    params_b: Optional[float] = None
    weight_gb: Optional[float] = None
    model_type: Optional[str] = None
    max_seq_length: Optional[int] = None
    evaluated_at: Optional[str] = None
    bench_status: Optional[str] = None
    verdict: Optional[str] = None
    metrics_summary: Mapping[str, Any] = field(default_factory=dict)
    issue_number: Optional[int] = None
    issue_url: Optional[str] = None
    report_path: Optional[str] = None

    @property
    def key(self) -> LedgerKey:
        return LedgerKey(
            model_id=self.model_id,
            revision_sha=self.revision_sha,
            snapshot_hash=self.snapshot_hash,
            hardware_profile=self.hardware_profile,
            eval_schema_version=self.eval_schema_version,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "revision_sha": self.revision_sha,
            "snapshot_hash": self.snapshot_hash,
            "hardware_profile": self.hardware_profile,
            "eval_schema_version": self.eval_schema_version,
            "discovered_at": self.discovered_at,
            "updated_at": self.updated_at,
            "sources": list(self.sources),
            "admission_status": self.admission_status,
            "filter_reason": self.filter_reason,
            "filter_detail": self.filter_detail,
            "retryable": self.retryable,
            "license": self.license,
            "gated": self.gated,
            "params_b": self.params_b,
            "weight_gb": self.weight_gb,
            "model_type": self.model_type,
            "max_seq_length": self.max_seq_length,
            "evaluated_at": self.evaluated_at,
            "bench_status": self.bench_status,
            "verdict": self.verdict,
            "metrics_summary": dict(self.metrics_summary),
            "issue_number": self.issue_number,
            "issue_url": self.issue_url,
            "report_path": self.report_path,
        }


@dataclass(frozen=True)
class HumanDecision:
    """按 (model_id, revision_sha, hardware_profile_or_*) 持久化的人工处置记录。"""

    model_id: str
    revision_sha: str
    decision: HumanDecisionType
    hardware_profile: str = "*"
    reason: Optional[str] = None
    issue_number: Optional[int] = None
    decided_at: Optional[str] = None
    decided_by: Optional[str] = None

    def to_key_string(self) -> str:
        return f"{self.model_id}||{self.revision_sha}||{self.hardware_profile}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "revision_sha": self.revision_sha,
            "decision": self.decision,
            "hardware_profile": self.hardware_profile,
            "reason": self.reason,
            "issue_number": self.issue_number,
            "decided_at": self.decided_at,
            "decided_by": self.decided_by,
        }


@dataclass(frozen=True)
class RadarDiscoverReport:
    """一次 `jfox eval radar-discover` 运行的不可变汇总报告。"""

    generated_at: str
    hardware_profile: HardwareProfileName
    limits: HardwareAdmissionLimits
    snapshot_hash: str
    eval_schema_version: str
    ledger_path: str
    offline: bool
    discovered_total: int
    candidates: Tuple[AdmissionResult, ...]
    skipped: Tuple[SkippedCandidate, ...]
    filtered: Tuple[AdmissionResult, ...]
    source_errors: Tuple[SourceError, ...] = ()
    warnings: Tuple[str, ...] = ()
    ledger_saved: bool = False
    schema_version: int = 1


def is_valid_model_id(model_id: str) -> bool:
    """校验模型 ID 合法性，阻断路径遍历、URL 注入与非法字符（纯函数）。"""
    if not isinstance(model_id, str):
        return False
    cleaned = model_id.strip()
    if not cleaned or ".." in cleaned or "\\" in cleaned:
        return False
    return bool(_MODEL_ID_RE.match(cleaned))


def normalize_revision_sha(revision: Optional[str]) -> str:
    """将 revision SHA 归一化为非空字符串，缺失时返回 'unknown'（纯函数）。"""
    if isinstance(revision, str) and revision.strip():
        return revision.strip()
    return "unknown"


def compute_snapshot_hash(corpus_sha256: str, golden_sha256: str) -> str:
    """由冻结语料哈希与黄金集哈希合成确定性 16 位快照哈希（纯函数）。"""
    c = (corpus_sha256 or "").strip()
    g = (golden_sha256 or "").strip()
    if not c or not g:
        raise ValueError("corpus_sha256 与 golden_sha256 均必须为非空字符串")
    return hashlib.sha256(f"{c}:{g}".encode("utf-8")).hexdigest()[:16]


def _opt_positive_float(name: str, val: Any, *, allow_none: bool = True) -> Optional[float]:
    if val is None:
        if allow_none:
            return None
        raise ValueError(f"雷达配置字段 {name!r} 不能为 null")
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"雷达配置字段 {name!r} 必须为数字，收到 {val!r}")
    f = float(val)
    if not math.isfinite(f) or f <= 0.0:
        raise ValueError(f"雷达配置字段 {name!r} 必须为正有限数，收到 {val!r}")
    return f


def _opt_positive_int(name: str, val: Any, *, allow_none: bool = True) -> Optional[int]:
    if val is None:
        if allow_none:
            return None
        raise ValueError(f"雷达配置字段 {name!r} 不能为 null")
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise ValueError(f"雷达配置字段 {name!r} 必须为正整数，收到 {val!r}")
    return val


def _validate_str_list(name: str, val: Any, *, lower: bool = False) -> Tuple[str, ...]:
    if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
        raise ValueError(f"雷达配置字段 {name!r} 必须为非空字符串列表")
    if lower:
        return tuple(x.strip().lower() for x in val)
    return tuple(x.strip() for x in val)


def _parse_manual_spec(raw: Any, *, idx: int) -> ManualCandidateSpec:
    if isinstance(raw, str):
        mid = raw.strip()
        if not is_valid_model_id(mid):
            raise ValueError(f"manual_models[{idx}] 模型 ID 非法: {raw!r}")
        return ManualCandidateSpec(model_id=mid)
    if not isinstance(raw, Mapping):
        raise ValueError(f"manual_models[{idx}] 必须为字符串或映射")
    mid_raw = raw.get("model_id") or raw.get("id")
    if not isinstance(mid_raw, str) or not is_valid_model_id(mid_raw.strip()):
        raise ValueError(f"manual_models[{idx}] 缺少合法 model_id: {mid_raw!r}")
    lic_raw = raw.get("license")
    lic = lic_raw.strip().lower() if isinstance(lic_raw, str) and lic_raw.strip() else None
    rev_raw = raw.get("revision_sha") or raw.get("revision")
    rev = rev_raw.strip() if isinstance(rev_raw, str) and rev_raw.strip() else None
    gated_raw = raw.get("gated")
    if gated_raw is not None and not isinstance(gated_raw, bool):
        raise ValueError(f"manual_models[{idx}].gated 必须为布尔值")
    params_b = _opt_positive_float(f"manual_models[{idx}].params_b", raw.get("params_b"))
    weight_gb = _opt_positive_float(f"manual_models[{idx}].weight_gb", raw.get("weight_gb"))
    note_raw = raw.get("note")
    note = note_raw.strip() if isinstance(note_raw, str) and note_raw.strip() else None
    return ManualCandidateSpec(
        model_id=mid_raw.strip(),
        license=lic,
        revision_sha=rev,
        gated=gated_raw,
        params_b=params_b,
        weight_gb=weight_gb,
        note=note,
    )


def _load_structured_file(path: Path, *, label: str) -> Any:
    if not path.is_file():
        raise ValueError(f"{label}文件不存在: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"无法读取{label}文件 {path}: {exc}") from exc
    try:
        if path.suffix.lower() == ".json":
            return json.loads(text)
        return yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        raise ValueError(f"解析{label}文件 {path} 失败: {exc}") from exc


def load_radar_config(path: Optional[Path] = None) -> RadarConfig:
    """加载模型雷达 YAML/JSON 配置；未传路径时返回内置默认配置（纯函数）。"""
    if path is None:
        return DEFAULT_RADAR_CONFIG

    raw = _load_structured_file(path, label="模型雷达配置")
    if not isinstance(raw, Mapping):
        raise ValueError(f"模型雷达配置顶层必须为映射对象: {path}")

    valid_top_keys = {
        "hf_hub",
        "leaderboards",
        "manual_models",
        "hardware_limits",
        "allowed_licenses",
        "disallowed_license_prefixes",
        "allow_unlisted_license",
        "allow_remote_code",
        "require_size_metadata",
        "min_max_seq_length",
        "exclude_models",
        "timeout_seconds",
    }
    unknown_top = sorted(set(raw) - valid_top_keys)
    if unknown_top:
        raise ValueError(f"模型雷达配置包含未识别字段: {', '.join(unknown_top)}")

    hf_cfg = DEFAULT_RADAR_CONFIG.hf_hub
    if "hf_hub" in raw:
        hf_raw = raw["hf_hub"]
        if not isinstance(hf_raw, Mapping):
            raise ValueError("雷达配置 hf_hub 必须为映射对象")
        valid_hf = {
            "enabled",
            "organizations",
            "task_tags",
            "lookback_days",
            "limit_per_org",
            "endpoint",
        }
        unknown_hf = sorted(set(hf_raw) - valid_hf)
        if unknown_hf:
            raise ValueError(f"雷达配置 hf_hub 包含未识别字段: {', '.join(unknown_hf)}")
        enabled = hf_raw.get("enabled", hf_cfg.enabled)
        if not isinstance(enabled, bool):
            raise ValueError("雷达配置 hf_hub.enabled 必须为布尔值")
        orgs = (
            _validate_str_list("hf_hub.organizations", hf_raw["organizations"])
            if "organizations" in hf_raw
            else hf_cfg.organizations
        )
        task_tags = (
            _validate_str_list("hf_hub.task_tags", hf_raw["task_tags"], lower=True)
            if "task_tags" in hf_raw
            else hf_cfg.task_tags
        )
        lookback = (
            _opt_positive_int("hf_hub.lookback_days", hf_raw["lookback_days"], allow_none=True)
            if "lookback_days" in hf_raw
            else hf_cfg.lookback_days
        )
        limit_per_org = (
            _opt_positive_int("hf_hub.limit_per_org", hf_raw["limit_per_org"], allow_none=False)
            if "limit_per_org" in hf_raw
            else hf_cfg.limit_per_org
        )
        assert limit_per_org is not None
        endpoint_raw = hf_raw.get("endpoint", hf_cfg.endpoint)
        if endpoint_raw is not None and (
            not isinstance(endpoint_raw, str) or not endpoint_raw.strip()
        ):
            raise ValueError("雷达配置 hf_hub.endpoint 必须为非空字符串或 null")
        hf_cfg = HFHubSourceConfig(
            enabled=enabled,
            organizations=orgs,
            task_tags=task_tags,
            lookback_days=lookback,
            limit_per_org=limit_per_org,
            endpoint=endpoint_raw.strip() if isinstance(endpoint_raw, str) else None,
        )

    leaderboards: List[LeaderboardSourceConfig] = []
    if "leaderboards" in raw:
        lb_list = raw["leaderboards"]
        if not isinstance(lb_list, list):
            raise ValueError("雷达配置 leaderboards 必须为列表")
        for idx, item in enumerate(lb_list):
            if not isinstance(item, Mapping):
                raise ValueError(f"leaderboards[{idx}] 必须为映射对象")
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"leaderboards[{idx}].name 必须为非空字符串")
            url_raw = item.get("url")
            path_raw = item.get("path")
            if bool(url_raw) == bool(path_raw):
                raise ValueError(f"leaderboards[{idx}] 必须且仅能指定 url 或 path 之一")
            if url_raw is not None and (not isinstance(url_raw, str) or not url_raw.strip()):
                raise ValueError(f"leaderboards[{idx}].url 必须为非空字符串")
            if path_raw is not None and (not isinstance(path_raw, str) or not path_raw.strip()):
                raise ValueError(f"leaderboards[{idx}].path 必须为非空字符串")
            lb_enabled = item.get("enabled", True)
            if not isinstance(lb_enabled, bool):
                raise ValueError(f"leaderboards[{idx}].enabled 必须为布尔值")
            top_n = _opt_positive_int(f"leaderboards[{idx}].top_n", item.get("top_n"))
            min_score_raw = item.get("min_score")
            min_score: Optional[float] = None
            if min_score_raw is not None:
                if isinstance(min_score_raw, bool) or not isinstance(min_score_raw, (int, float)):
                    raise ValueError(f"leaderboards[{idx}].min_score 必须为数字")
                if not math.isfinite(float(min_score_raw)):
                    raise ValueError(f"leaderboards[{idx}].min_score 必须为有限数")
                min_score = float(min_score_raw)
            langs = (
                _validate_str_list(f"leaderboards[{idx}].languages", item["languages"], lower=True)
                if "languages" in item
                else ()
            )
            leaderboards.append(
                LeaderboardSourceConfig(
                    name=name.strip(),
                    url=url_raw.strip() if isinstance(url_raw, str) else None,
                    path=path_raw.strip() if isinstance(path_raw, str) else None,
                    enabled=lb_enabled,
                    top_n=top_n,
                    min_score=min_score,
                    languages=langs,
                )
            )

    manual_models: List[ManualCandidateSpec] = []
    if "manual_models" in raw:
        mm_list = raw["manual_models"]
        if not isinstance(mm_list, list):
            raise ValueError("雷达配置 manual_models 必须为列表")
        for idx, item in enumerate(mm_list):
            manual_models.append(_parse_manual_spec(item, idx=idx))

    hw_limits: Dict[HardwareProfileName, HardwareAdmissionLimits] = dict(
        DEFAULT_HARDWARE_ADMISSION_LIMITS
    )
    if "hardware_limits" in raw:
        hl_raw = raw["hardware_limits"]
        if not isinstance(hl_raw, Mapping):
            raise ValueError("雷达配置 hardware_limits 必须为映射对象")
        for prof_key, prof_val in hl_raw.items():
            prof = normalize_hardware_profile(str(prof_key))
            if not isinstance(prof_val, Mapping):
                raise ValueError(f"hardware_limits.{prof} 必须为映射对象")
            base = hw_limits[prof]
            mp = (
                _opt_positive_float(
                    f"hardware_limits.{prof}.max_params_b",
                    prof_val["max_params_b"],
                    allow_none=False,
                )
                if "max_params_b" in prof_val
                else base.max_params_b
            )
            mw = (
                _opt_positive_float(
                    f"hardware_limits.{prof}.max_weight_gb",
                    prof_val["max_weight_gb"],
                    allow_none=False,
                )
                if "max_weight_gb" in prof_val
                else base.max_weight_gb
            )
            assert mp is not None and mw is not None
            hw_limits[prof] = HardwareAdmissionLimits(
                hardware_profile=prof,
                max_params_b=mp,
                max_weight_gb=mw,
            )

    allowed_licenses = (
        _validate_str_list("allowed_licenses", raw["allowed_licenses"], lower=True)
        if "allowed_licenses" in raw
        else DEFAULT_ALLOWED_LICENSES
    )
    disallowed_prefixes = (
        _validate_str_list(
            "disallowed_license_prefixes", raw["disallowed_license_prefixes"], lower=True
        )
        if "disallowed_license_prefixes" in raw
        else DEFAULT_DISALLOWED_LICENSE_PREFIXES
    )

    def _bool_opt(key: str, default: bool) -> bool:
        val = raw.get(key, default)
        if not isinstance(val, bool):
            raise ValueError(f"雷达配置字段 {key!r} 必须为布尔值")
        return val

    allow_unlisted = _bool_opt("allow_unlisted_license", False)
    allow_remote = _bool_opt("allow_remote_code", False)
    require_size = _bool_opt("require_size_metadata", False)
    min_seq = (
        _opt_positive_int("min_max_seq_length", raw["min_max_seq_length"], allow_none=True)
        if "min_max_seq_length" in raw
        else None
    )
    exclude_models = (
        _validate_str_list("exclude_models", raw["exclude_models"])
        if "exclude_models" in raw
        else ()
    )
    timeout_s = (
        _opt_positive_float("timeout_seconds", raw["timeout_seconds"], allow_none=False)
        if "timeout_seconds" in raw
        else DEFAULT_RADAR_CONFIG.timeout_seconds
    )
    assert timeout_s is not None

    return RadarConfig(
        hf_hub=hf_cfg,
        leaderboards=tuple(leaderboards),
        manual_models=tuple(manual_models),
        hardware_limits=hw_limits,
        allowed_licenses=allowed_licenses,
        disallowed_license_prefixes=disallowed_prefixes,
        allow_unlisted_license=allow_unlisted,
        allow_remote_code=allow_remote,
        require_size_metadata=require_size,
        min_max_seq_length=min_seq,
        exclude_models=exclude_models,
        timeout_seconds=timeout_s,
    )


def parse_manual_cli_models(raw_items: Sequence[str]) -> Tuple[ManualCandidateSpec, ...]:
    """解析 CLI --manual 参数（支持逗号分隔与重复传入，保序去重）。"""
    seen: set[str] = set()
    specs: List[ManualCandidateSpec] = []
    for raw in raw_items:
        for part in raw.split(","):
            mid = part.strip()
            if not mid:
                continue
            if not is_valid_model_id(mid):
                raise ValueError(f"非法手工候选模型 ID: {mid!r}（期望 'org/model' 格式）")
            if mid not in seen:
                seen.add(mid)
                specs.append(ManualCandidateSpec(model_id=mid))
    return tuple(specs)


def load_manual_candidates_file(path: Path) -> Tuple[ManualCandidateSpec, ...]:
    """从 .txt / .yaml / .json 文件加载本地手工候选清单（纯函数）。"""
    if not path.is_file():
        raise ValueError(f"手工候选清单文件不存在: {path}")

    suffix = path.suffix.lower()
    if suffix in (".txt", ".list"):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise ValueError(f"无法读取手工候选清单 {path}: {exc}") from exc
        specs: List[ManualCandidateSpec] = []
        seen: set[str] = set()
        for lineno, line in enumerate(lines, start=1):
            stripped = line.split("#", 1)[0].strip()
            if not stripped:
                continue
            if not is_valid_model_id(stripped):
                raise ValueError(f"手工候选清单 {path}:{lineno} 模型 ID 非法: {stripped!r}")
            if stripped not in seen:
                seen.add(stripped)
                specs.append(ManualCandidateSpec(model_id=stripped))
        return tuple(specs)

    data = _load_structured_file(path, label="手工候选清单")
    items: Any
    if isinstance(data, list):
        items = data
    elif isinstance(data, Mapping) and isinstance(data.get("models"), list):
        items = data["models"]
    elif isinstance(data, Mapping) and isinstance(data.get("manual_models"), list):
        items = data["manual_models"]
    else:
        raise ValueError(
            f"手工候选清单 {path} 格式错误（期望字符串/对象列表或含 models/manual_models 键）"
        )

    parsed = [_parse_manual_spec(item, idx=idx) for idx, item in enumerate(items)]
    deduped: List[ManualCandidateSpec] = []
    seen_ids: set[str] = set()
    for spec in parsed:
        if spec.model_id not in seen_ids:
            seen_ids.add(spec.model_id)
            deduped.append(spec)
    return tuple(deduped)


__all__ = [
    "AdmissionResult",
    "AdmissionStatus",
    "DEFAULT_HARDWARE_ADMISSION_LIMITS",
    "DEFAULT_HF_ORGANIZATIONS",
    "DEFAULT_HF_TASK_TAGS",
    "DEFAULT_RADAR_CONFIG",
    "DiscoveredCandidate",
    "HFHubSourceConfig",
    "HardwareAdmissionLimits",
    "HumanDecision",
    "HumanDecisionType",
    "LEDGER_SCHEMA_VERSION",
    "LeaderboardSourceConfig",
    "LedgerEntry",
    "LedgerKey",
    "ManualCandidateSpec",
    "RadarConfig",
    "RadarDiscoverReport",
    "SkippedCandidate",
    "SourceError",
    "VALID_HARDWARE_PROFILES",
    "VALID_HUMAN_DECISIONS",
    "compute_snapshot_hash",
    "is_valid_model_id",
    "load_manual_candidates_file",
    "load_radar_config",
    "normalize_revision_sha",
    "parse_manual_cli_models",
]
