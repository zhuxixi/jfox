"""持久化评测历史账本（`model_radar_ledger.json`）与跨月防重测引擎（#720 / Epic #723）。

特点：
- 默认存储路径为 `~/.jfox-eval/model_radar_ledger.json`（支持 `JFOX_MODEL_RADAR_LEDGER` 与 `--ledger` 覆盖），
  全程绝不写入 `~/.zettelkasten` 生产知识库；
- 读写通过 `filelock.FileLock`（Windows 保留锁文件不删）+ `jfox.utils.atomic_write_json` 实现并发安全与原子替换；
- 五维评测主键 `(model_id, revision_sha, snapshot_hash, hardware_profile, eval_schema_version)` 防重复实测，
  独立人工处置表 `(model_id, revision_sha, hardware_profile_or_*)` 保障同 revision 否决不重测且新 revision 自动重触发。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from filelock import FileLock

from ..utils import atomic_write_json
from .bench_models import (
    EVAL_BENCH_SCHEMA_VERSION,
    HardwareProfileName,
    normalize_hardware_profile,
)
from .radar_models import (
    LEDGER_SCHEMA_VERSION,
    VALID_HUMAN_DECISIONS,
    AdmissionResult,
    HumanDecision,
    LedgerEntry,
    LedgerKey,
    compute_snapshot_hash,
    normalize_revision_sha,
)

DEFAULT_LEDGER_DIRNAME = ".jfox-eval"
DEFAULT_LEDGER_FILENAME = "model_radar_ledger.json"
_LEDGER_LOCK_TIMEOUT = 30.0

# 仅属于临时环境/网络抖动的状态，不应永久阻断下轮巡检重测
_NON_TERMINAL_BENCH_STATUSES = frozenset({"skipped_resource"})


def default_ledger_path() -> Path:
    """解析默认评测历史账本路径（支持环境变量 JFOX_MODEL_RADAR_LEDGER 覆盖）。"""
    env = os.environ.get("JFOX_MODEL_RADAR_LEDGER", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / DEFAULT_LEDGER_DIRNAME / DEFAULT_LEDGER_FILENAME


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ledger_key_string(
    *,
    model_id: str,
    revision_sha: str,
    snapshot_hash: str,
    hardware_profile: HardwareProfileName,
    eval_schema_version: str = EVAL_BENCH_SCHEMA_VERSION,
) -> str:
    """构造规范化五维主键字符串（纯函数）。"""
    return LedgerKey(
        model_id=model_id.strip(),
        revision_sha=normalize_revision_sha(revision_sha),
        snapshot_hash=snapshot_hash.strip() or "default",
        hardware_profile=normalize_hardware_profile(hardware_profile),
        eval_schema_version=eval_schema_version.strip() or EVAL_BENCH_SCHEMA_VERSION,
    ).to_key_string()


def human_decision_key_string(
    *,
    model_id: str,
    revision_sha: str,
    hardware_profile: str = "*",
) -> str:
    """构造人工处置主键字符串（hardware_profile 允许 '*' 或具体档位，纯函数）。"""
    hp = hardware_profile.strip().lower() if isinstance(hardware_profile, str) else "*"
    if hp != "*":
        hp = normalize_hardware_profile(hp)
    return f"{model_id.strip()}||{normalize_revision_sha(revision_sha)}||{hp}"


@dataclass
class ModelRadarLedger:
    """内存中的模型雷达评测历史账本模型。"""

    schema_version: int = LEDGER_SCHEMA_VERSION
    updated_at: Optional[str] = None
    entries: Dict[str, LedgerEntry] = field(default_factory=dict)
    human_decisions: Dict[str, HumanDecision] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "updated_at": self.updated_at or _utc_now_iso(),
            "entries": {k: self.entries[k].to_dict() for k in sorted(self.entries)},
            "human_decisions": {
                k: self.human_decisions[k].to_dict() for k in sorted(self.human_decisions)
            },
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ModelRadarLedger":
        if not isinstance(data, Mapping):
            raise ValueError("评测历史账本顶层必须为 JSON 对象")
        ver = data.get("schema_version")
        if ver != LEDGER_SCHEMA_VERSION:
            raise ValueError(
                f"不支持的评测历史账本 schema_version={ver!r}（仅支持 {LEDGER_SCHEMA_VERSION}）"
            )

        raw_entries = data.get("entries", {})
        if not isinstance(raw_entries, Mapping):
            raise ValueError("评测历史账本 entries 字段必须为对象")
        entries: Dict[str, LedgerEntry] = {}
        for k, v in raw_entries.items():
            if not isinstance(k, str) or not isinstance(v, Mapping):
                raise ValueError(f"评测历史账本条目 {k!r} 格式损坏")
            hw = normalize_hardware_profile(str(v.get("hardware_profile", "")))
            mid = str(v.get("model_id") or "").strip()
            if not mid:
                raise ValueError(f"评测历史账本条目 {k!r} 缺少 model_id")
            entry = LedgerEntry(
                model_id=mid,
                revision_sha=normalize_revision_sha(
                    v.get("revision_sha") if isinstance(v.get("revision_sha"), str) else None
                ),
                snapshot_hash=str(v.get("snapshot_hash") or "default").strip(),
                hardware_profile=hw,
                eval_schema_version=str(
                    v.get("eval_schema_version") or EVAL_BENCH_SCHEMA_VERSION
                ).strip(),
                discovered_at=(
                    str(v["discovered_at"]) if isinstance(v.get("discovered_at"), str) else None
                ),
                updated_at=str(v["updated_at"]) if isinstance(v.get("updated_at"), str) else None,
                sources=tuple(
                    str(s) for s in (v.get("sources") or []) if isinstance(s, str) and s.strip()
                ),
                admission_status=(
                    v["admission_status"]
                    if v.get("admission_status") in ("admitted", "filtered")
                    else None
                ),
                filter_reason=(
                    str(v["filter_reason"]) if isinstance(v.get("filter_reason"), str) else None
                ),
                filter_detail=(
                    str(v["filter_detail"]) if isinstance(v.get("filter_detail"), str) else None
                ),
                retryable=bool(v.get("retryable", False)),
                license=str(v["license"]) if isinstance(v.get("license"), str) else None,
                gated=v["gated"] if isinstance(v.get("gated"), bool) else None,
                params_b=(
                    float(v["params_b"])
                    if not isinstance(v.get("params_b"), bool)
                    and isinstance(v.get("params_b"), (int, float))
                    else None
                ),
                weight_gb=(
                    float(v["weight_gb"])
                    if not isinstance(v.get("weight_gb"), bool)
                    and isinstance(v.get("weight_gb"), (int, float))
                    else None
                ),
                model_type=str(v["model_type"]) if isinstance(v.get("model_type"), str) else None,
                max_seq_length=(
                    int(v["max_seq_length"])
                    if isinstance(v.get("max_seq_length"), int)
                    and not isinstance(v.get("max_seq_length"), bool)
                    else None
                ),
                evaluated_at=(
                    str(v["evaluated_at"]) if isinstance(v.get("evaluated_at"), str) else None
                ),
                bench_status=(
                    str(v["bench_status"]) if isinstance(v.get("bench_status"), str) else None
                ),
                verdict=str(v["verdict"]) if isinstance(v.get("verdict"), str) else None,
                metrics_summary=(
                    dict(v["metrics_summary"])
                    if isinstance(v.get("metrics_summary"), Mapping)
                    else {}
                ),
                issue_number=(
                    int(v["issue_number"])
                    if isinstance(v.get("issue_number"), int)
                    and not isinstance(v.get("issue_number"), bool)
                    else None
                ),
                issue_url=str(v["issue_url"]) if isinstance(v.get("issue_url"), str) else None,
                report_path=(
                    str(v["report_path"]) if isinstance(v.get("report_path"), str) else None
                ),
            )
            entries[entry.key.to_key_string()] = entry

        raw_decisions = data.get("human_decisions", {})
        if not isinstance(raw_decisions, Mapping):
            raise ValueError("评测历史账本 human_decisions 字段必须为对象")
        decisions: Dict[str, HumanDecision] = {}
        for k, v in raw_decisions.items():
            if not isinstance(k, str) or not isinstance(v, Mapping):
                raise ValueError(f"人工处置条目 {k!r} 格式损坏")
            mid = str(v.get("model_id") or "").strip()
            dec = v.get("decision")
            if not mid or dec not in VALID_HUMAN_DECISIONS:
                raise ValueError(f"人工处置条目 {k!r} 缺少合法 model_id 或 decision")
            hp_raw = str(v.get("hardware_profile") or "*").strip().lower()
            if hp_raw != "*":
                hp_raw = normalize_hardware_profile(hp_raw)
            hd = HumanDecision(
                model_id=mid,
                revision_sha=normalize_revision_sha(
                    v.get("revision_sha") if isinstance(v.get("revision_sha"), str) else None
                ),
                decision=dec,
                hardware_profile=hp_raw,
                reason=str(v["reason"]) if isinstance(v.get("reason"), str) else None,
                issue_number=(
                    int(v["issue_number"])
                    if isinstance(v.get("issue_number"), int)
                    and not isinstance(v.get("issue_number"), bool)
                    else None
                ),
                decided_at=str(v["decided_at"]) if isinstance(v.get("decided_at"), str) else None,
                decided_by=str(v["decided_by"]) if isinstance(v.get("decided_by"), str) else None,
            )
            decisions[hd.to_key_string()] = hd

        updated_at = str(data["updated_at"]) if isinstance(data.get("updated_at"), str) else None
        return cls(
            schema_version=LEDGER_SCHEMA_VERSION,
            updated_at=updated_at,
            entries=entries,
            human_decisions=decisions,
        )


def find_matching_human_decision(
    ledger: ModelRadarLedger,
    *,
    model_id: str,
    revision_sha: str,
    hardware_profile: HardwareProfileName,
) -> Optional[HumanDecision]:
    """按具体硬件档位优先、通配 '*' 兜底查找同一 revision 的人工处置记录（纯函数）。"""
    exact_key = human_decision_key_string(
        model_id=model_id, revision_sha=revision_sha, hardware_profile=hardware_profile
    )
    if exact_key in ledger.human_decisions:
        return ledger.human_decisions[exact_key]
    wild_key = human_decision_key_string(
        model_id=model_id, revision_sha=revision_sha, hardware_profile="*"
    )
    return ledger.human_decisions.get(wild_key)


def check_ledger_skip(
    ledger: ModelRadarLedger,
    *,
    model_id: str,
    revision_sha: str,
    snapshot_hash: str,
    hardware_profile: HardwareProfileName,
    eval_schema_version: str = EVAL_BENCH_SCHEMA_VERSION,
) -> Optional[Dict[str, Any]]:
    """判定候选模型是否应根据历史账本跳过本轮实测（纯函数）。

    返回 None 表示应进入待测队列；返回字典含 skip_reason / skip_detail / 历史信息表示跳过。
    """
    rev = normalize_revision_sha(revision_sha)

    # 1. 人工否决优先（同 revision 拦住，新 revision 自动重新触发）
    hd = find_matching_human_decision(
        ledger,
        model_id=model_id,
        revision_sha=rev,
        hardware_profile=hardware_profile,
    )
    if hd is not None and hd.decision in ("rejected_by_human", "wontfix"):
        detail = f"模型在 revision={rev} 已被人工标记为 {hd.decision}"
        if hd.reason:
            detail = f"{detail}（{hd.reason}）"
        return {
            "skip_reason": "human_rejected",
            "skip_detail": detail,
            "human_decision": hd.decision,
            "issue_number": hd.issue_number,
            "previous_verdict": None,
        }

    # 2. 五维主键终态评测去重
    key_str = ledger_key_string(
        model_id=model_id,
        revision_sha=rev,
        snapshot_hash=snapshot_hash,
        hardware_profile=hardware_profile,
        eval_schema_version=eval_schema_version,
    )
    entry = ledger.entries.get(key_str)
    if entry is None:
        return None

    if entry.verdict and entry.bench_status not in _NON_TERMINAL_BENCH_STATUSES:
        detail = (
            f"同主键 (rev={rev[:12]}, snap={snapshot_hash[:12]}, hw={hardware_profile}, "
            f"schema={eval_schema_version}) 已实测完成，历史判定 verdict={entry.verdict}"
        )
        return {
            "skip_reason": "already_evaluated",
            "skip_detail": detail,
            "human_decision": hd.decision if hd is not None else None,
            "issue_number": entry.issue_number,
            "previous_verdict": entry.verdict,
        }

    return None


def upsert_discovered_entries(
    ledger: ModelRadarLedger,
    results: Sequence[AdmissionResult],
    *,
    snapshot_hash: str,
    hardware_profile: HardwareProfileName,
    eval_schema_version: str = EVAL_BENCH_SCHEMA_VERSION,
    now_iso: Optional[str] = None,
) -> int:
    """将发现/准入结果合并写入账本，保留既有评测终态字段不覆盖（纯状态变更）。"""
    ts = now_iso or _utc_now_iso()
    written = 0
    for res in results:
        key_str = ledger_key_string(
            model_id=res.model_id,
            revision_sha=res.revision_sha,
            snapshot_hash=snapshot_hash,
            hardware_profile=hardware_profile,
            eval_schema_version=eval_schema_version,
        )
        prev = ledger.entries.get(key_str)
        combined_sources = (
            tuple(dict.fromkeys((*prev.sources, *res.sources))) if prev is not None else res.sources
        )
        ledger.entries[key_str] = LedgerEntry(
            model_id=res.model_id,
            revision_sha=res.revision_sha,
            snapshot_hash=snapshot_hash,
            hardware_profile=hardware_profile,
            eval_schema_version=eval_schema_version,
            discovered_at=prev.discovered_at if (prev and prev.discovered_at) else ts,
            updated_at=ts,
            sources=combined_sources,
            admission_status=res.status,
            filter_reason=res.filter_reason,
            filter_detail=res.filter_detail,
            retryable=res.retryable,
            license=res.license or (prev.license if prev else None),
            gated=res.gated if res.gated else (prev.gated if prev else False),
            params_b=(
                res.params_b if res.params_b is not None else (prev.params_b if prev else None)
            ),
            weight_gb=(
                res.weight_gb if res.weight_gb is not None else (prev.weight_gb if prev else None)
            ),
            model_type=res.model_type or (prev.model_type if prev else None),
            max_seq_length=(
                res.max_seq_length
                if res.max_seq_length is not None
                else (prev.max_seq_length if prev else None)
            ),
            evaluated_at=prev.evaluated_at if prev else None,
            bench_status=prev.bench_status if prev else None,
            verdict=prev.verdict if prev else None,
            metrics_summary=prev.metrics_summary if prev else {},
            issue_number=prev.issue_number if prev else None,
            issue_url=prev.issue_url if prev else None,
            report_path=prev.report_path if prev else None,
        )
        written += 1

    ledger.updated_at = ts
    return written


def _extract_candidate_metrics_summary(cand: Mapping[str, Any]) -> Dict[str, Any]:
    quality = cand.get("quality") if isinstance(cand.get("quality"), Mapping) else {}
    hyb = quality.get("hybrid") if isinstance(quality.get("hybrid"), Mapping) else {}
    sem = quality.get("semantic") if isinstance(quality.get("semantic"), Mapping) else {}
    hyb_ov = hyb.get("overall") if isinstance(hyb.get("overall"), Mapping) else {}
    sem_ov = sem.get("overall") if isinstance(sem.get("overall"), Mapping) else {}
    blindspot = (
        cand.get("bm25_blindspot") if isinstance(cand.get("bm25_blindspot"), Mapping) else {}
    )
    perf = cand.get("performance") if isinstance(cand.get("performance"), Mapping) else {}
    return {
        "hybrid_ndcg_at_10": hyb_ov.get("ndcg_at_10"),
        "hybrid_recall_at_10": hyb_ov.get("recall_at_10"),
        "semantic_ndcg_at_10": sem_ov.get("ndcg_at_10"),
        "blindspot_hybrid_ndcg_at_10": blindspot.get("hybrid_ndcg_at_10"),
        "blindspot_rescue_ndcg_gain": blindspot.get("rescue_ndcg_gain"),
        "query_latency_p95_ms": perf.get("query_latency_p95_ms"),
        "est_rebuild_4000_seconds": perf.get("est_rebuild_4000_seconds"),
        "peak_rss_mb": perf.get("peak_rss_mb"),
        "peak_vram_mb": perf.get("peak_vram_mb"),
    }


def record_bench_report_into_ledger(
    ledger: ModelRadarLedger,
    bench_payload: Mapping[str, Any],
    *,
    issue_number: Optional[int] = None,
    issue_url: Optional[str] = None,
    report_path: Optional[str] = None,
    include_baseline: bool = False,
    now_iso: Optional[str] = None,
) -> List[LedgerEntry]:
    """将 `#719` `jfox eval bench --json` 报告回写到评测历史账本（纯内存转换）。"""
    if not isinstance(bench_payload, Mapping):
        raise ValueError("bench 报告必须为 JSON 对象")

    hw_raw = bench_payload.get("hardware_profile")
    if not isinstance(hw_raw, str):
        raise ValueError("bench 报告缺少 hardware_profile 字段")
    hw_prof = normalize_hardware_profile(hw_raw)

    corpus = bench_payload.get("corpus")
    golden = bench_payload.get("golden")
    if not isinstance(corpus, Mapping) or not isinstance(golden, Mapping):
        raise ValueError("bench 报告缺少 corpus 或 golden 哈希字段")
    corpus_sha = str(corpus.get("sha256") or "").strip()
    golden_sha = str(golden.get("sha256") or "").strip()
    if not corpus_sha or not golden_sha:
        raise ValueError("bench 报告缺少有效的 corpus.sha256 或 golden.sha256")
    snap_hash = compute_snapshot_hash(corpus_sha, golden_sha)

    schema_ver = str(bench_payload.get("eval_schema_version") or EVAL_BENCH_SCHEMA_VERSION).strip()

    candidates = bench_payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("bench 报告缺少非空 candidates 列表")

    ts = now_iso or str(bench_payload.get("generated_at") or _utc_now_iso())
    recorded: List[LedgerEntry] = []

    for item in candidates:
        if not isinstance(item, Mapping):
            continue
        is_baseline = bool(item.get("is_baseline", False))
        # 多候选模式下默认仅记非基线候选（单模型采集模式 len==1 时始终记账）
        if is_baseline and not include_baseline and len(candidates) > 1:
            continue

        model_id = str(item.get("model_id") or "").strip()
        if not model_id:
            continue
        comp = item.get("compliance") if isinstance(item.get("compliance"), Mapping) else {}
        rev = normalize_revision_sha(
            comp.get("revision_sha") if isinstance(comp.get("revision_sha"), str) else None
        )
        decision = item.get("decision") if isinstance(item.get("decision"), Mapping) else {}
        verdict = str(decision.get("verdict")) if isinstance(decision.get("verdict"), str) else None
        bench_status = str(item.get("status")) if isinstance(item.get("status"), str) else None

        key_str = ledger_key_string(
            model_id=model_id,
            revision_sha=rev,
            snapshot_hash=snap_hash,
            hardware_profile=hw_prof,
            eval_schema_version=schema_ver,
        )
        prev = ledger.entries.get(key_str)
        entry = LedgerEntry(
            model_id=model_id,
            revision_sha=rev,
            snapshot_hash=snap_hash,
            hardware_profile=hw_prof,
            eval_schema_version=schema_ver,
            discovered_at=prev.discovered_at if (prev and prev.discovered_at) else ts,
            updated_at=ts,
            sources=prev.sources if prev else (),
            admission_status="admitted",
            filter_reason=None,
            filter_detail=None,
            retryable=(bench_status in _NON_TERMINAL_BENCH_STATUSES),
            license=(
                str(comp["license"])
                if isinstance(comp.get("license"), str)
                else (prev.license if prev else None)
            ),
            gated=(
                bool(comp["gated"])
                if isinstance(comp.get("gated"), bool)
                else (prev.gated if prev else False)
            ),
            params_b=prev.params_b if prev else None,
            weight_gb=prev.weight_gb if prev else None,
            model_type=prev.model_type if prev else None,
            max_seq_length=(
                int(comp["max_seq_length"])
                if isinstance(comp.get("max_seq_length"), int)
                and not isinstance(comp.get("max_seq_length"), bool)
                else (prev.max_seq_length if prev else None)
            ),
            evaluated_at=ts,
            bench_status=bench_status,
            verdict=verdict,
            metrics_summary=_extract_candidate_metrics_summary(item),
            issue_number=(
                issue_number if issue_number is not None else (prev.issue_number if prev else None)
            ),
            issue_url=issue_url if issue_url is not None else (prev.issue_url if prev else None),
            report_path=(
                report_path if report_path is not None else (prev.report_path if prev else None)
            ),
        )
        ledger.entries[key_str] = entry
        recorded.append(entry)

    ledger.updated_at = ts
    return recorded


def record_human_decision(
    ledger: ModelRadarLedger,
    *,
    model_id: str,
    revision_sha: str,
    decision: str,
    hardware_profile: str = "*",
    reason: Optional[str] = None,
    issue_number: Optional[int] = None,
    decided_by: Optional[str] = None,
    now_iso: Optional[str] = None,
) -> Optional[HumanDecision]:
    """写入或清除人工处置状态（decision='clear' 时删除对应记录）。"""
    mid = model_id.strip()
    if not mid:
        raise ValueError("model_id 不能为空")
    rev = normalize_revision_sha(revision_sha)
    dec = decision.strip().lower()
    hp = hardware_profile.strip().lower()
    if hp != "*":
        hp = normalize_hardware_profile(hp)
    key = human_decision_key_string(model_id=mid, revision_sha=rev, hardware_profile=hp)
    ts = now_iso or _utc_now_iso()

    if dec == "clear":
        ledger.human_decisions.pop(key, None)
        ledger.updated_at = ts
        return None

    if dec not in VALID_HUMAN_DECISIONS:
        raise ValueError(
            f"不支持的 decision={decision!r}，仅允许: {', '.join(VALID_HUMAN_DECISIONS)}, clear"
        )

    hd = HumanDecision(
        model_id=mid,
        revision_sha=rev,
        decision=dec,  # type: ignore[arg-type]
        hardware_profile=hp,
        reason=reason.strip() if isinstance(reason, str) and reason.strip() else None,
        issue_number=issue_number,
        decided_at=ts,
        decided_by=(
            decided_by.strip() if isinstance(decided_by, str) and decided_by.strip() else None
        ),
    )
    ledger.human_decisions[key] = hd
    ledger.updated_at = ts
    return hd


def _lock_path_for(ledger_path: Path) -> Path:
    return ledger_path.parent / f"{ledger_path.name}.lock"


def load_ledger(path: Optional[Path] = None) -> ModelRadarLedger:
    """只读加载评测历史账本；文件不存在时返回空账本，文件损坏时明确报错。"""
    target = Path(path).expanduser() if path is not None else default_ledger_path()
    if not target.exists():
        return ModelRadarLedger()
    try:
        raw_text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"无法读取评测历史账本 {target}: {exc}") from exc
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"评测历史账本 JSON 损坏 ({target}): {exc}") from exc
    return ModelRadarLedger.from_dict(data)


def save_ledger(path: Path, ledger: ModelRadarLedger) -> None:
    """带文件锁与原子替换持久化评测历史账本（不删除锁文件以兼容 Windows）。"""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(_lock_path_for(target)), timeout=_LEDGER_LOCK_TIMEOUT)
    with lock:
        atomic_write_json(target, ledger.to_dict(), indent=2)


def update_ledger(
    path: Path,
    mutator: Callable[[ModelRadarLedger], Any],
) -> Tuple[ModelRadarLedger, Any]:
    """在独占文件锁内执行「读 → 修改 → 原子落盘」事务，防并发覆盖丢数据。"""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(_lock_path_for(target)), timeout=_LEDGER_LOCK_TIMEOUT)
    with lock:
        ledger = load_ledger(target)
        result = mutator(ledger)
        atomic_write_json(target, ledger.to_dict(), indent=2)
        return ledger, result


__all__ = [
    "DEFAULT_LEDGER_DIRNAME",
    "DEFAULT_LEDGER_FILENAME",
    "ModelRadarLedger",
    "check_ledger_skip",
    "default_ledger_path",
    "find_matching_human_decision",
    "human_decision_key_string",
    "ledger_key_string",
    "load_ledger",
    "record_bench_report_into_ledger",
    "record_human_decision",
    "save_ledger",
    "update_ledger",
    "upsert_discovered_entries",
]
