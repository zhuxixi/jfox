"""`jfox eval bench` 多模型隔离实测主控编排与报告渲染（#719 / Epic #723）。

顶层严格零重依赖（不导入 torch / transformers / sentence_transformers / chromadb / numpy）：
- 主进程仅构建并落盘一次共享 BM25Index（顺手跑出纯 CPU keyword 基准并识别 BM25 盲区切片）；
- 默认每个候选模型拉起独立 worker 子进程（支持超时进程组/进程树强杀与崩溃隔离），
  同时支持注入 `model_runner` 回调实现秒级离线单元测试；
- 报告序列化满足 #502 JSON 契约（顶层 `success: true`）并与 #720 模型雷达账本字段对齐。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .bench_gate import (
    BaselineReference,
    aggregate_bench_verdict,
    baseline_reference_from_candidate,
    classify_license,
    compute_bm25_attribution_and_blindspot,
    compute_similarity_calibration_note,
    evaluate_gate_decision,
    extract_baseline_reference,
    identify_bm25_blindspot_query_ids,
    resolve_model_license,
)
from .bench_models import (
    DEFAULT_CPU_THREADS_BY_PROFILE,
    BenchReport,
    CandidateBenchResult,
    ComplianceMeta,
    HardwareProfileName,
    ModelMetaOverride,
    PerformanceMetrics,
    SimilaritySnapshot,
    load_gate_thresholds,
    load_model_meta_overrides,
    normalize_hardware_profile,
)
from .bench_resources import (
    cleanup_unselected_caches,
    resolve_protected_models,
    snapshot_model_cache_state,
)
from .golden import GoldenSet, compute_golden_sha256, load_golden_set, validate_golden_set
from .metrics import (
    EvalSummary,
    NoAnswerStats,
    QueryEvalResult,
    StratumMetrics,
    aggregate_eval_results,
    evaluate_query,
)
from .runner import _DisabledVectorStore
from .snapshot import compute_corpus_manifest

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelBenchTask:
    """传递给隔离 worker（或测试桩 model_runner）的单模型评测任务描述。"""

    model_id: str
    hardware_profile: HardwareProfileName
    device: str
    cpu_threads: Optional[int]
    cuda_visible_devices: Optional[str]
    corpus_dir: Path
    golden_path: Path
    shared_zk_dir: Path
    model_zk_dir: Path
    top_k: int
    rrf_k: int
    distance_threshold: float
    include_archived: bool
    allow_remote_code: bool
    offline: bool
    timeout_seconds: int
    min_free_ram_mb: Optional[float]
    min_free_vram_mb: Optional[float]
    meta_override: Optional[ModelMetaOverride] = None


@dataclass(frozen=True)
class RawModelBenchOutcome:
    """单模型执行器返回的原始四维结果（尚未经过主控决策闸门）。"""

    model_id: str
    status: str
    error: Optional[str] = None
    error_code: Optional[str] = None
    quality: Mapping[str, EvalSummary] = None  # type: ignore[assignment]
    performance: PerformanceMetrics = None  # type: ignore[assignment]
    similarity: Optional[SimilaritySnapshot] = None
    compliance: ComplianceMeta = None  # type: ignore[assignment]
    warnings: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.quality is None:
            object.__setattr__(self, "quality", {})
        if self.performance is None:
            object.__setattr__(self, "performance", PerformanceMetrics())
        if self.compliance is None:
            object.__setattr__(self, "compliance", ComplianceMeta())


ModelRunnerFn = Callable[[ModelBenchTask], RawModelBenchOutcome]


def _opt_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _opt_int(val: Any) -> Optional[int]:
    if isinstance(val, bool) or not isinstance(val, int):
        return None
    return val


def eval_summary_from_dict(data: Mapping[str, Any]) -> EvalSummary:
    """从 worker 返回的 JSON 字典反序列化回 EvalSummary（纯函数）。"""

    def _parse_stratum(raw: Mapping[str, Any]) -> StratumMetrics:
        return StratumMetrics(
            query_count=int(raw.get("query_count", 0)),
            answerable_count=int(raw.get("answerable_count", 0)),
            ndcg_at_10=_opt_float(raw.get("ndcg_at_10")),
            recall_at_5=_opt_float(raw.get("recall_at_5")),
            recall_at_10=_opt_float(raw.get("recall_at_10")),
            mrr=_opt_float(raw.get("mrr")),
            unique_notes_at_10=float(raw.get("unique_notes_at_10", 0.0)),
            unjudged_rate_at_10=float(raw.get("unjudged_rate_at_10", 0.0)),
        )

    ov_raw = data.get("overall") if isinstance(data.get("overall"), Mapping) else {}
    bt_raw = data.get("by_type") if isinstance(data.get("by_type"), Mapping) else {}
    na_raw = data.get("no_answer_stats") if isinstance(data.get("no_answer_stats"), Mapping) else {}
    pq_raw = data.get("per_query") if isinstance(data.get("per_query"), list) else []
    unj_raw = (
        data.get("unjudged_by_query") if isinstance(data.get("unjudged_by_query"), Mapping) else {}
    )

    by_type = {str(k): _parse_stratum(v) for k, v in bt_raw.items() if isinstance(v, Mapping)}
    no_answer = NoAnswerStats(
        query_count=int(na_raw.get("query_count", 0)),
        distance_count=int(na_raw.get("distance_count", 0)),
        distance_threshold=float(na_raw.get("distance_threshold", 0.45)),
        min_distance=_opt_float(na_raw.get("min_distance")),
        median_distance=_opt_float(na_raw.get("median_distance")),
        p90_distance=_opt_float(na_raw.get("p90_distance")),
        max_distance=_opt_float(na_raw.get("max_distance")),
        false_positive_count=int(na_raw.get("false_positive_count", 0)),
        false_positive_rate=_opt_float(na_raw.get("false_positive_rate")),
    )
    per_query = tuple(
        QueryEvalResult(
            query_id=str(item.get("id", "")),
            query=str(item.get("query", "")),
            query_type=str(item.get("type", "")),
            retrieved_ids=tuple(str(x) for x in (item.get("retrieved_ids") or [])),
            ndcg_at_10=_opt_float(item.get("ndcg_at_10")),
            recall_at_5=_opt_float(item.get("recall_at_5")),
            recall_at_10=_opt_float(item.get("recall_at_10")),
            mrr=_opt_float(item.get("mrr")),
            unique_notes_at_10=int(item.get("unique_notes_at_10", 0)),
            unjudged_rate_at_10=float(item.get("unjudged_rate_at_10", 0.0)),
            unjudged_ids=tuple(str(x) for x in (item.get("unjudged_ids") or [])),
            min_distance=_opt_float(item.get("min_distance")),
            no_answer_false_positive=(
                item.get("no_answer_false_positive")
                if isinstance(item.get("no_answer_false_positive"), bool)
                else None
            ),
        )
        for item in pq_raw
        if isinstance(item, Mapping)
    )
    unjudged_by_query = {
        str(k): tuple(str(x) for x in v) for k, v in unj_raw.items() if isinstance(v, list)
    }
    return EvalSummary(
        overall=_parse_stratum(ov_raw),
        by_type=by_type,
        no_answer_stats=no_answer,
        per_query=per_query,
        unjudged_by_query=unjudged_by_query,
    )


def _outcome_from_worker_dict(model_id: str, data: Mapping[str, Any]) -> RawModelBenchOutcome:
    raw_q = data.get("quality") if isinstance(data.get("quality"), Mapping) else {}
    quality: Dict[str, EvalSummary] = {}
    for m_name, m_val in raw_q.items():
        if isinstance(m_name, str) and isinstance(m_val, Mapping):
            quality[m_name] = eval_summary_from_dict(m_val)

    raw_p = data.get("performance") if isinstance(data.get("performance"), Mapping) else {}
    perf = PerformanceMetrics(
        cold_start_seconds=_opt_float(raw_p.get("cold_start_seconds")),
        query_latency_p50_ms=_opt_float(raw_p.get("query_latency_p50_ms")),
        query_latency_p95_ms=_opt_float(raw_p.get("query_latency_p95_ms")),
        index_build_seconds=_opt_float(raw_p.get("index_build_seconds")),
        index_notes_per_second=_opt_float(raw_p.get("index_notes_per_second")),
        est_rebuild_current_seconds=_opt_float(raw_p.get("est_rebuild_current_seconds")),
        est_rebuild_4000_seconds=_opt_float(raw_p.get("est_rebuild_4000_seconds")),
        peak_rss_mb=_opt_float(raw_p.get("peak_rss_mb")),
        peak_vram_mb=_opt_float(raw_p.get("peak_vram_mb")),
    )

    sim: Optional[SimilaritySnapshot] = None
    raw_s = data.get("similarity")
    if isinstance(raw_s, Mapping):
        sim = SimilaritySnapshot(
            p50=_opt_float(raw_s.get("p50")),
            p75=_opt_float(raw_s.get("p75")),
            p90=_opt_float(raw_s.get("p90")),
            p95=_opt_float(raw_s.get("p95")),
            p99=_opt_float(raw_s.get("p99")),
            note_count=int(raw_s.get("note_count", 0)),
            sampled=bool(raw_s.get("sampled", False)),
            note_type_scope=str(raw_s.get("note_type_scope") or "permanent"),
            dimension=_opt_int(raw_s.get("dimension")),
            default_pass_below=_opt_int(raw_s.get("default_pass_below")),
            calibration_note=(
                str(raw_s["calibration_note"])
                if isinstance(raw_s.get("calibration_note"), str)
                else None
            ),
        )

    raw_c = data.get("compliance") if isinstance(data.get("compliance"), Mapping) else {}
    comp = ComplianceMeta(
        license=str(raw_c["license"]) if isinstance(raw_c.get("license"), str) else None,
        license_source=str(raw_c.get("license_source") or "unknown"),
        gated=bool(raw_c.get("gated", False)),
        requires_trust_remote_code=bool(raw_c.get("requires_trust_remote_code", False)),
        dtype=str(raw_c["dtype"]) if isinstance(raw_c.get("dtype"), str) else None,
        max_seq_length=_opt_int(raw_c.get("max_seq_length")),
        profile_source=(
            str(raw_c["profile_source"]) if isinstance(raw_c.get("profile_source"), str) else None
        ),
        used_auto_probe=bool(raw_c.get("used_auto_probe", False)),
        adapter_fingerprint=(
            str(raw_c["adapter_fingerprint"])
            if isinstance(raw_c.get("adapter_fingerprint"), str)
            else None
        ),
        dimension=_opt_int(raw_c.get("dimension")),
        device=str(raw_c["device"]) if isinstance(raw_c.get("device"), str) else None,
        revision_sha=(
            str(raw_c["revision_sha"]) if isinstance(raw_c.get("revision_sha"), str) else None
        ),
    )

    raw_w = data.get("warnings")
    warnings = tuple(str(x) for x in raw_w) if isinstance(raw_w, list) else ()
    return RawModelBenchOutcome(
        model_id=model_id,
        status=str(data.get("status") or "failed"),
        error=str(data["error"]) if isinstance(data.get("error"), str) else None,
        error_code=str(data["error_code"]) if isinstance(data.get("error_code"), str) else None,
        quality=quality,
        performance=perf,
        similarity=sim,
        compliance=comp,
        warnings=warnings,
    )


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """跨平台终止超时子进程及其派生子进程（含 ModelDownloader curl）。"""
    try:
        if os.name != "nt":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
        else:
            try:
                tk = subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                )
                if tk.returncode != 0:
                    proc.kill()
            except Exception:  # noqa: BLE001
                proc.kill()
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.communicate(timeout=10)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass


def run_model_in_subprocess(
    task: ModelBenchTask,
    *,
    worker_module: str = "jfox.eval._bench_worker",
) -> RawModelBenchOutcome:
    """默认隔离执行器：为单个候选模型拉起独立子进程，强制超时与崩溃隔离。"""
    ipc_dir = task.model_zk_dir.parent
    ipc_dir.mkdir(parents=True, exist_ok=True)
    req_path = ipc_dir / "worker_request.json"
    resp_path = ipc_dir / "worker_response.json"
    resp_path.unlink(missing_ok=True)

    req_payload: Dict[str, Any] = {
        "model_id": task.model_id,
        "hardware_profile": task.hardware_profile,
        "device": task.device,
        "cpu_threads": task.cpu_threads,
        "corpus_dir": str(task.corpus_dir),
        "golden_path": str(task.golden_path),
        "shared_zk_dir": str(task.shared_zk_dir),
        "model_zk_dir": str(task.model_zk_dir),
        "top_k": task.top_k,
        "rrf_k": task.rrf_k,
        "distance_threshold": task.distance_threshold,
        "include_archived": task.include_archived,
        "allow_remote_code": task.allow_remote_code,
        "offline": task.offline,
        "min_free_ram_mb": task.min_free_ram_mb,
        "min_free_vram_mb": task.min_free_vram_mb,
        "meta_override_license": task.meta_override.license if task.meta_override else None,
        "meta_override_revision": task.meta_override.revision_sha if task.meta_override else None,
    }
    req_path.write_text(
        json.dumps(req_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    child_env = os.environ.copy()
    child_env["JFOX_DAEMON_PROCESS"] = "1"
    child_env["TQDM_DISABLE"] = "1"
    child_env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    child_env["HF_HUB_DISABLE_TELEMETRY"] = "1"
    child_env["PYTHONUTF8"] = "1"

    if task.offline:
        child_env["HF_HUB_OFFLINE"] = "1"
        child_env["TRANSFORMERS_OFFLINE"] = "1"
    else:
        # 抵消 jfox/cli.py:main() 默认注入的离线变量，允许 ModelDownloader 拉取未缓存候选
        child_env.pop("HF_HUB_OFFLINE", None)
        child_env.pop("TRANSFORMERS_OFFLINE", None)

    if task.cpu_threads is not None and task.cpu_threads > 0:
        t_str = str(task.cpu_threads)
        child_env["OMP_NUM_THREADS"] = t_str
        child_env["MKL_NUM_THREADS"] = t_str
        child_env["OPENBLAS_NUM_THREADS"] = t_str
        child_env["NUMEXPR_NUM_THREADS"] = t_str

    if task.cuda_visible_devices is not None:
        child_env["CUDA_VISIBLE_DEVICES"] = task.cuda_visible_devices

    cmd = [
        sys.executable,
        "-m",
        worker_module,
        "--request",
        str(req_path),
        "--response",
        str(resp_path),
    ]
    popen_kwargs: Dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": child_env,
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        _stdout, stderr = proc.communicate(timeout=task.timeout_seconds)
    except subprocess.TimeoutExpired:
        _terminate_process_tree(proc)
        lic, lic_src = resolve_model_license(
            task.model_id,
            meta_override_license=task.meta_override.license if task.meta_override else None,
        )
        return RawModelBenchOutcome(
            model_id=task.model_id,
            status="timeout",
            error_code="timeout",
            error=f"单模型评测超过 {task.timeout_seconds}s 硬超时限制，已强制终止子进程",
            compliance=ComplianceMeta(
                license=lic,
                license_source=lic_src,
                revision_sha=task.meta_override.revision_sha if task.meta_override else None,
            ),
        )

    if resp_path.is_file():
        try:
            parsed = json.loads(resp_path.read_text(encoding="utf-8"))
            if isinstance(parsed, Mapping):
                return _outcome_from_worker_dict(task.model_id, parsed)
        except (OSError, json.JSONDecodeError) as exc:
            stderr = f"{stderr}\n(响应 JSON 解析失败: {exc})".strip()

    stderr_tail = (stderr or "").strip()[-500:]
    lic, lic_src = resolve_model_license(
        task.model_id,
        meta_override_license=task.meta_override.license if task.meta_override else None,
    )
    return RawModelBenchOutcome(
        model_id=task.model_id,
        status="failed",
        error_code="worker_crash",
        error=f"隔离评测子进程异常退出 (exit={proc.returncode})"
        + (f": {stderr_tail}" if stderr_tail else ""),
        compliance=ComplianceMeta(
            license=lic,
            license_source=lic_src,
            revision_sha=task.meta_override.revision_sha if task.meta_override else None,
        ),
    )


def parse_model_list(raw_models: Sequence[str]) -> Tuple[Tuple[str, ...], List[str]]:
    """展开逗号分隔或多次传入的模型列表并保序去重（纯函数）。"""
    seen: set[str] = set()
    ordered: List[str] = []
    warnings: List[str] = []
    for raw in raw_models:
        for part in raw.split(","):
            mid = part.strip()
            if not mid:
                continue
            if mid in seen:
                warnings.append(f"候选模型列表包含重复项 '{mid}'，已自动去重")
                continue
            seen.add(mid)
            ordered.append(mid)
    if not ordered:
        raise ValueError("必须至少通过 --models 指定一个非空候选模型 ID")
    return tuple(ordered), warnings


def _build_shared_bm25_and_eval(
    corpus_dir: Path,
    shared_zk_dir: Path,
    golden: GoldenSet,
    *,
    top_k: int,
    rrf_k: int,
    distance_threshold: float,
    include_archived: bool,
) -> Tuple[float, EvalSummary]:
    """在主进程临时目录构建并落盘共享 BM25Index，同时跑出纯 CPU keyword 基准（零 chromadb 导入）。"""
    from ..bm25_index import BM25Index
    from ..config import ZKConfig
    from ..mount.filters import load_mounted_note
    from ..note_index import NoteIndex
    from ..search_engine import SearchMode, create_search_engine_for_kb

    manifest = compute_corpus_manifest(corpus_dir, include_archived=include_archived)
    notes = []
    for entry in manifest.files:
        loaded = load_mounted_note(corpus_dir / entry.rel_path)
        if loaded is not None:
            notes.append(loaded)
    notes.sort(key=lambda n: n.id)

    cfg = ZKConfig(
        base_dir=corpus_dir,
        notes_dir_override=corpus_dir,
        zk_dir_override=shared_zk_dir,
        readonly=True,
    )
    cfg.ensure_dirs()

    t0 = time.perf_counter()
    note_index = NoteIndex(cfg)
    note_index.rebuild()

    bm25 = BM25Index(index_dir=shared_zk_dir)
    if not bm25.rebuild_from_notes(notes):
        raise RuntimeError("共享 BM25 索引构建失败")
    build_sec = round(time.perf_counter() - t0, 4)

    kw_engine = create_search_engine_for_kb(
        corpus_dir,
        rrf_k=rrf_k,
        kb_cfg=cfg,
        vector_store=_DisabledVectorStore(),
        bm25_index=bm25,
        note_index=note_index,
    )
    per_query = [
        evaluate_query(
            q,
            kw_engine.search(
                q.query,
                top_k=top_k,
                mode=SearchMode.KEYWORD,
                include_archived=include_archived,
            ),
            k=top_k,
            distance_threshold=distance_threshold,
        )
        for q in golden.queries
    ]
    summary = aggregate_eval_results(per_query, distance_threshold=distance_threshold)
    return build_sec, summary


def run_eval_bench(
    *,
    golden_path: Path,
    models: Sequence[str],
    corpus_dir: Optional[Path] = None,
    baseline_path: Optional[Path] = None,
    baseline_model: Optional[str] = None,
    hardware_profile: str = "gpu",
    device: str = "auto",
    cpu_threads: Optional[int] = None,
    cuda_visible_devices: Optional[str] = None,
    gate_config_path: Optional[Path] = None,
    model_meta_path: Optional[Path] = None,
    top_k: int = 10,
    rrf_k: int = 60,
    distance_threshold: float = 0.45,
    strict_corpus: bool = False,
    include_archived: bool = False,
    timeout_seconds: int = 600,
    max_ram_mb: Optional[float] = None,
    max_vram_mb: Optional[float] = None,
    min_free_ram_mb: Optional[float] = None,
    min_free_vram_mb: Optional[float] = None,
    offline: bool = False,
    allow_remote_code: bool = False,
    cleanup_unselected_cache: bool = False,
    model_runner: Optional[ModelRunnerFn] = None,
    hf_hub_cache: Optional[Path] = None,
    local_model_root: Optional[Path] = None,
    protected_models_override: Optional[Sequence[str]] = None,
) -> BenchReport:
    """执行多模型隔离评测、BM25 盲区归因、切换决策闸门与可选安全清缓存。"""
    if top_k <= 0:
        raise ValueError(f"top_k 必须为正整数，收到 {top_k}")
    if rrf_k <= 0:
        raise ValueError(f"rrf_k 必须为正整数，收到 {rrf_k}")
    if not math.isfinite(distance_threshold) or distance_threshold < 0.0:
        raise ValueError(f"distance_threshold 必须为非负有限数值，收到 {distance_threshold}")
    if timeout_seconds <= 0:
        raise ValueError(f"timeout_seconds 必须为正整数，收到 {timeout_seconds}")
    if cpu_threads is not None and cpu_threads <= 0:
        raise ValueError(f"cpu_threads 必须为正整数，收到 {cpu_threads}")
    if min_free_ram_mb is not None and (
        not math.isfinite(min_free_ram_mb) or min_free_ram_mb <= 0.0
    ):
        raise ValueError(f"min_free_ram_mb 必须为正有限数值，收到 {min_free_ram_mb}")
    if min_free_vram_mb is not None and (
        not math.isfinite(min_free_vram_mb) or min_free_vram_mb <= 0.0
    ):
        raise ValueError(f"min_free_vram_mb 必须为正有限数值，收到 {min_free_vram_mb}")

    hw_prof = normalize_hardware_profile(hardware_profile)
    eff_threads = (
        cpu_threads if cpu_threads is not None else DEFAULT_CPU_THREADS_BY_PROFILE[hw_prof]
    )
    thresholds = load_gate_thresholds(
        hw_prof,
        gate_config_path=gate_config_path,
        cli_max_ram_mb=max_ram_mb,
        cli_max_vram_mb=max_vram_mb,
    )
    model_ids, warnings = parse_model_list(models)
    meta_overrides: Dict[str, ModelMetaOverride] = (
        load_model_meta_overrides(model_meta_path) if model_meta_path is not None else {}
    )

    golden = load_golden_set(golden_path)
    val_res = validate_golden_set(golden)
    if not val_res.ok:
        raise ValueError("golden set 校验失败: " + "; ".join(val_res.errors))
    warnings.extend(val_res.warnings)

    resolved_corpus = golden.resolve_corpus_dir(corpus_dir)
    if resolved_corpus is None:
        raise ValueError(
            "必须通过 --corpus 参数或在 golden_set.yaml 的 corpus.path 中指定冻结语料目录"
        )
    manifest = compute_corpus_manifest(resolved_corpus, include_archived=include_archived)
    if manifest.note_count == 0:
        raise ValueError(f"语料目录中未发现任何有效笔记: {resolved_corpus}")

    if golden.corpus_sha256 and golden.corpus_sha256 != manifest.corpus_sha256:
        drift_msg = (
            "语料快照内容已发生漂移："
            f"golden 声明 sha256={golden.corpus_sha256[:12]}，"
            f"实际扫描 sha256={manifest.corpus_sha256[:12]}"
        )
        if strict_corpus:
            raise ValueError(drift_msg)
        warnings.append(drift_msg)

    corpus_val = validate_golden_set(golden, corpus_note_ids=set(manifest.note_ids))
    if not corpus_val.ok:
        raise ValueError("golden set 与语料库不一致: " + "; ".join(corpus_val.errors))
    golden_sha = compute_golden_sha256(golden)

    # 解析基线模式（外部文件 vs 多模型同跑内建基线 vs 单模型采集模式）
    external_baseline: Optional[BaselineReference] = None
    in_run_baseline_id: Optional[str] = None
    baseline_source: str = "none"
    baseline_drifted = False

    if baseline_path is not None:
        if not baseline_path.is_file():
            raise ValueError(f"外部基线文件不存在: {baseline_path}")
        try:
            raw_base = json.loads(baseline_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"解析外部基线文件 {baseline_path} 失败: {exc}") from exc
        external_baseline = extract_baseline_reference(raw_base, baseline_model=baseline_model)
        baseline_source = "external_file"

        drift_parts: List[str] = []
        if (
            external_baseline.corpus_sha256
            and external_baseline.corpus_sha256 != manifest.corpus_sha256
        ):
            drift_parts.append(
                f"corpus sha256 不一致（baseline={external_baseline.corpus_sha256[:12]}, "
                f"current={manifest.corpus_sha256[:12]}）"
            )
        if external_baseline.golden_sha256 and external_baseline.golden_sha256 != golden_sha:
            drift_parts.append(
                f"golden sha256 不一致（baseline={external_baseline.golden_sha256[:12]}, "
                f"current={golden_sha[:12]}）"
            )
        if drift_parts:
            baseline_drifted = True
            drift_text = "外部基线快照漂移：" + "；".join(drift_parts)
            if strict_corpus:
                raise ValueError(drift_text)
            warnings.append(drift_text)
    else:
        if baseline_model is not None:
            if baseline_model not in model_ids:
                raise ValueError(
                    f"--baseline-model={baseline_model!r} 未出现在 --models 列表 ({', '.join(model_ids)}) 中"
                )
            in_run_baseline_id = baseline_model
        else:
            in_run_baseline_id = model_ids[0]
        baseline_source = "in_run_model" if len(model_ids) >= 2 else "none"

    # 若指定了内建基线且不在首位，先跑基线再按原顺序汇总，保证后续候选可即刻引用基线
    exec_order = list(model_ids)
    if in_run_baseline_id is not None and in_run_baseline_id in exec_order:
        exec_order.remove(in_run_baseline_id)
        exec_order.insert(0, in_run_baseline_id)

    # 跑前快照每个候选模型的既有缓存态，供 --cleanup-unselected-cache 防误删使用
    cache_snapshots = snapshot_model_cache_state(
        model_ids,
        hf_hub_cache=hf_hub_cache,
        local_model_root=local_model_root,
    )
    runner = model_runner if model_runner is not None else run_model_in_subprocess

    raw_outcomes: Dict[str, RawModelBenchOutcome] = {}
    with tempfile.TemporaryDirectory(
        prefix="jfox_eval_bench_", ignore_cleanup_errors=True
    ) as tmp_dir:
        tmp_root = Path(tmp_dir)
        shared_zk_dir = tmp_root / "shared_zk"
        shared_bm25_seconds, shared_bm25_summary = _build_shared_bm25_and_eval(
            resolved_corpus,
            shared_zk_dir,
            golden,
            top_k=top_k,
            rrf_k=rrf_k,
            distance_threshold=distance_threshold,
            include_archived=include_archived,
        )
        blindspot_ids = identify_bm25_blindspot_query_ids(
            shared_bm25_summary,
            ndcg_threshold=thresholds.bm25_blindspot_ndcg_threshold,
            recall5_threshold=thresholds.bm25_blindspot_recall5_threshold,
        )

        for idx, mid in enumerate(exec_order):
            meta = meta_overrides.get(mid)
            # 零下载预检：若外部 --model-meta 已明确标注 gated 或受限非商用协议，直接拦截不拉取权重
            if meta is not None:
                lic_name, lic_src = resolve_model_license(mid, meta_override_license=meta.license)
                lic_cls = classify_license(
                    lic_name,
                    allowed_licenses=thresholds.allowed_licenses,
                    disallowed_prefixes=thresholds.disallowed_license_prefixes,
                )
                if meta.gated is True:
                    raw_outcomes[mid] = RawModelBenchOutcome(
                        model_id=mid,
                        status="incompatible",
                        error_code="gated",
                        error="预检拦截：模型元数据声明该仓库受门控限制（gated=true），已跳过权重下载",
                        compliance=ComplianceMeta(
                            license=lic_name,
                            license_source=lic_src,
                            gated=True,
                            revision_sha=meta.revision_sha,
                        ),
                    )
                    continue
                if lic_cls == "disallowed":
                    raw_outcomes[mid] = RawModelBenchOutcome(
                        model_id=mid,
                        status="incompatible",
                        error_code="disallowed_license",
                        error=(
                            f"预检拦截：模型协议 {lic_name!r} 不符合商用开源许可要求，已跳过权重下载"
                        ),
                        compliance=ComplianceMeta(
                            license=lic_name,
                            license_source=lic_src,
                            revision_sha=meta.revision_sha,
                        ),
                    )
                    continue

            safe_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", mid.replace("/", "--")).strip("._")
            safe_slug = safe_slug.replace("..", "_") or "model"
            model_zk_dir = tmp_root / "models" / f"{idx:02d}_{safe_slug}" / ".zk"
            task = ModelBenchTask(
                model_id=mid,
                hardware_profile=hw_prof,
                device=device,
                cpu_threads=eff_threads,
                cuda_visible_devices=cuda_visible_devices,
                corpus_dir=resolved_corpus,
                golden_path=golden_path,
                shared_zk_dir=shared_zk_dir,
                model_zk_dir=model_zk_dir,
                top_k=top_k,
                rrf_k=rrf_k,
                distance_threshold=distance_threshold,
                include_archived=include_archived,
                allow_remote_code=allow_remote_code,
                offline=offline,
                timeout_seconds=timeout_seconds,
                min_free_ram_mb=min_free_ram_mb,
                min_free_vram_mb=min_free_vram_mb,
                meta_override=meta,
            )
            raw_outcomes[mid] = runner(task)

    # 先构建内建基线参考（若适用），再逐候选执行 BM25 归因、相似度重校提示与 6 步闸门判定
    active_baseline: Optional[BaselineReference] = external_baseline
    if active_baseline is None and in_run_baseline_id is not None and len(model_ids) >= 2:
        base_raw = raw_outcomes[in_run_baseline_id]
        base_attr, base_bs = compute_bm25_attribution_and_blindspot(
            shared_bm25_summary,
            base_raw.quality.get("hybrid"),
            base_raw.quality.get("semantic"),
            blindspot_ids,
        )
        base_temp_cand = CandidateBenchResult(
            model_id=in_run_baseline_id,
            is_baseline=True,
            status=base_raw.status,  # type: ignore[arg-type]
            error=base_raw.error,
            error_code=base_raw.error_code,
            quality=base_raw.quality,
            performance=base_raw.performance,
            similarity=base_raw.similarity,
            compliance=base_raw.compliance,
            bm25_attribution=base_attr,
            bm25_blindspot=base_bs,
        )
        active_baseline = baseline_reference_from_candidate(
            base_temp_cand,
            corpus_sha256=manifest.corpus_sha256,
            golden_sha256=golden_sha,
        )
        if active_baseline is None:
            warnings.append(
                f"内建基线模型 '{in_run_baseline_id}' 执行失败（{base_raw.error_code or base_raw.status}），"
                "其余候选将转入人工复核而无法自动推荐切换"
            )

    prelim_candidates: List[CandidateBenchResult] = []
    for mid in model_ids:
        raw = raw_outcomes[mid]
        is_base = (external_baseline is None) and (mid == in_run_baseline_id)
        attr, blindspot = compute_bm25_attribution_and_blindspot(
            shared_bm25_summary,
            raw.quality.get("hybrid"),
            raw.quality.get("semantic"),
            blindspot_ids,
        )

        enriched_sim = raw.similarity
        if enriched_sim is not None:
            base_sim = (
                active_baseline.similarity
                if (active_baseline is not None and not is_base)
                else None
            )
            default_pass, cal_note = compute_similarity_calibration_note(enriched_sim, base_sim)
            enriched_sim = replace(
                enriched_sim,
                default_pass_below=default_pass,
                calibration_note=cal_note,
            )

        decision = evaluate_gate_decision(
            model_id=mid,
            status=raw.status,
            error=raw.error,
            error_code=raw.error_code,
            is_baseline=is_base,
            quality=raw.quality,
            performance=raw.performance,
            compliance=raw.compliance,
            bm25_blindspot=blindspot,
            baseline=active_baseline,
            thresholds=thresholds,
            baseline_drifted=baseline_drifted if external_baseline is not None else False,
        )
        prelim_candidates.append(
            CandidateBenchResult(
                model_id=mid,
                is_baseline=is_base,
                status=raw.status,  # type: ignore[arg-type]
                error=raw.error,
                error_code=raw.error_code,
                quality=raw.quality,
                performance=raw.performance,
                similarity=enriched_sim,
                compliance=raw.compliance,
                bm25_attribution=attr,
                bm25_blindspot=blindspot,
                decision=decision,
                warnings=raw.warnings,
            )
        )

    overall_verdict, exit_code, recommended_model = aggregate_bench_verdict(prelim_candidates)

    cleanup_summary: Dict[str, Any] = {
        "enabled": False,
        "removed_dir_count": 0,
        "reclaimed_bytes": 0,
        "reclaimed_mb": 0.0,
        "protected_models": [],
        "errors": [],
    }
    final_candidates = prelim_candidates
    if cleanup_unselected_cache:
        base_models_to_protect = [
            m
            for m in (
                in_run_baseline_id,
                active_baseline.model_id if active_baseline is not None else None,
            )
            if m
        ]
        if protected_models_override is not None:
            protected_set = set(protected_models_override) | set(base_models_to_protect)
        else:
            protected_set = resolve_protected_models(baseline_models=base_models_to_protect)
        verdicts_map = {
            c.model_id: (c.decision.verdict if c.decision is not None else "incompatible")
            for c in prelim_candidates
        }
        per_model_cleanup, cleanup_summary = cleanup_unselected_caches(
            cache_snapshots,
            verdicts_map,
            protected_models=protected_set,
            hf_hub_cache=hf_hub_cache,
            local_model_root=local_model_root,
        )
        if cleanup_summary.get("errors"):
            warnings.extend(str(err) for err in cleanup_summary["errors"])
        final_candidates = [
            replace(c, cache_cleanup=per_model_cleanup.get(c.model_id)) for c in prelim_candidates
        ]

    resolved_baseline_model = (
        active_baseline.model_id if active_baseline is not None else in_run_baseline_id
    )

    return BenchReport(
        generated_at=datetime.now(timezone.utc).isoformat(),
        hardware_profile=hw_prof,
        device_requested=device,
        cpu_threads=eff_threads,
        top_k=top_k,
        rrf_k=rrf_k,
        distance_threshold=distance_threshold,
        corpus_id=golden.corpus_id,
        corpus_sha256=manifest.corpus_sha256,
        corpus_note_count=manifest.note_count,
        golden_sha256=golden_sha,
        golden_query_count=len(golden.queries),
        baseline_source=baseline_source,  # type: ignore[arg-type]
        baseline_model=resolved_baseline_model,
        shared_bm25_seconds=shared_bm25_seconds,
        shared_bm25_summary=shared_bm25_summary,
        bm25_blindspot_query_ids=blindspot_ids,
        thresholds=thresholds,
        overall_verdict=overall_verdict,
        exit_code=exit_code,
        recommended_model=recommended_model,
        candidates=tuple(final_candidates),
        warnings=tuple(warnings),
        cleanup_summary=cleanup_summary,
    )


def bench_report_to_dict(report: BenchReport) -> Dict[str, Any]:
    """将 BenchReport 序列化为 #502 与 #720 兼容的结构化 JSON 字典（纯函数）。"""
    return {
        "success": True,
        "schema_version": report.schema_version,
        "eval_schema_version": report.eval_schema_version,
        "generated_at": report.generated_at,
        "hardware_profile": report.hardware_profile,
        "device_requested": report.device_requested,
        "cpu_threads": report.cpu_threads,
        "top_k": report.top_k,
        "rrf_k": report.rrf_k,
        "distance_threshold": report.distance_threshold,
        "corpus": {
            "id": report.corpus_id,
            "sha256": report.corpus_sha256,
            "note_count": report.corpus_note_count,
        },
        "golden": {
            "sha256": report.golden_sha256,
            "query_count": report.golden_query_count,
        },
        "baseline_source": report.baseline_source,
        "baseline_model": report.baseline_model,
        "shared_bm25_seconds": report.shared_bm25_seconds,
        "shared_bm25": (
            report.shared_bm25_summary.to_dict() if report.shared_bm25_summary is not None else None
        ),
        "bm25_blindspot_query_ids": list(report.bm25_blindspot_query_ids),
        "thresholds": report.thresholds.to_dict(),
        "overall_verdict": report.overall_verdict,
        "exit_code": report.exit_code,
        "recommended_model": report.recommended_model,
        "candidates": [c.to_dict() for c in report.candidates],
        "warnings": list(report.warnings),
        "cleanup_summary": dict(report.cleanup_summary),
    }


def _fmt_opt(val: Optional[float], digits: int = 4, *, pct: bool = False, suffix: str = "") -> str:
    if val is None:
        return "-"
    if pct:
        return f"{val * 100:.1f}%"
    return f"{val:.{digits}f}{suffix}"


def _fmt_duration(sec: Optional[float]) -> str:
    if sec is None:
        return "-"
    if sec < 60.0:
        return f"{sec:.1f}s"
    return f"{sec / 60.0:.1f}m"


def format_bench_markdown(report: BenchReport) -> str:
    """将 BenchReport 渲染为人类可读的四维对照 Markdown 报告（纯函数）。"""
    lines: List[str] = [
        "# JFox 多模型隔离评测报告（`jfox eval bench`）",
        "",
        f"- **最终判定（Verdict）**：`{report.overall_verdict}`（exit_code=`{report.exit_code}`）"
        + (f"，推荐模型：`{report.recommended_model}`" if report.recommended_model else ""),
        f"- **硬件档位**：`{report.hardware_profile}`（device=`{report.device_requested}`"
        + (f", cpu_threads={report.cpu_threads}" if report.cpu_threads else "")
        + "）",
        f"- **语料快照**：`{report.corpus_id or 'custom'}`"
        f"（{report.corpus_note_count} 篇，sha256=`{report.corpus_sha256[:12]}`）",
        f"- **Golden Set**：{report.golden_query_count} 条查询（sha256=`{report.golden_sha256[:12]}`）",
        f"- **对照基线**：`{report.baseline_model or 'none'}`（source=`{report.baseline_source}`）",
    ]
    if report.shared_bm25_summary is not None:
        kw_ov = report.shared_bm25_summary.overall
        lines.append(
            f"- **共享 BM25 基准**：构建耗时 `{report.shared_bm25_seconds:.3f}s`，"
            f"NDCG@10=`{_fmt_opt(kw_ov.ndcg_at_10)}`，Recall@10=`{_fmt_opt(kw_ov.recall_at_10)}`，"
            f"识别 BM25 盲区查询 `{len(report.bm25_blindspot_query_ids)}` 条"
        )

    if report.warnings:
        lines.append("")
        for warn in report.warnings:
            lines.append(f"> ⚠ {warn}")

    # 1. 四维总览表
    lines.extend(
        [
            "",
            "## 1. 候选模型总览与决策闸门",
            "",
            "| 模型 | 状态 | Verdict | Hybrid NDCG@10 | Semantic NDCG@10 | Recall@10 (Hyb) | 未标注率@10 | P95 延迟 | 4K 预计重建 | 峰值 RSS / VRAM | 协议 / 画像 |",
            "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
        ]
    )
    for c in report.candidates:
        hyb = c.quality.get("hybrid")
        sem = c.quality.get("semantic")
        hyb_ndcg = hyb.overall.ndcg_at_10 if hyb is not None else None
        sem_ndcg = sem.overall.ndcg_at_10 if sem is not None else None
        hyb_r10 = hyb.overall.recall_at_10 if hyb is not None else None
        max_unj = (
            max(hyb.overall.unjudged_rate_at_10, sem.overall.unjudged_rate_at_10)
            if (hyb is not None and sem is not None)
            else None
        )
        verdict = c.decision.verdict if c.decision is not None else "-"
        tag = f"`{c.model_id}`" + (" *(基线)*" if c.is_baseline else "")
        mem_str = (
            f"{_fmt_opt(c.performance.peak_rss_mb, 0, suffix='MB')} / "
            f"{_fmt_opt(c.performance.peak_vram_mb, 0, suffix='MB')}"
        )
        comp_str = (
            f"{c.compliance.license or 'unknown'} / "
            f"{c.compliance.profile_source or '-'}"
            + (f" ({c.compliance.dtype})" if c.compliance.dtype else "")
        )
        lines.append(
            f"| {tag} | `{c.status}` | `{verdict}` "
            f"| {_fmt_opt(hyb_ndcg)} | {_fmt_opt(sem_ndcg)} | {_fmt_opt(hyb_r10)} "
            f"| {_fmt_opt(max_unj, pct=True)} "
            f"| {_fmt_opt(c.performance.query_latency_p95_ms, 1, suffix='ms')} "
            f"| {_fmt_duration(c.performance.est_rebuild_4000_seconds)} "
            f"| {mem_str} | {comp_str} |"
        )

    # 2. BM25 收益归因与盲区挽回表
    lines.extend(
        [
            "",
            "## 2. BM25 托底归因与盲区挽回（`bm25_blindspot`）",
            "",
            "| 模型 | BM25 托底占比 | Embedding 净增 | BM25 缺口弥补率 | 剩余天花板 | 盲区 BM25 | 盲区 Hybrid | 盲区挽回增益 |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for c in report.candidates:
        a = c.bm25_attribution
        b = c.bm25_blindspot
        lines.append(
            f"| `{c.model_id}` "
            f"| {_fmt_opt(a.bm25_share_of_hybrid if a else None, pct=True)} "
            f"| {f'{a.embedding_net_gain:+.4f}' if (a and a.embedding_net_gain is not None) else '-'} "
            f"| {_fmt_opt(a.bm25_gap_fill_rate if a else None, pct=True)} "
            f"| {_fmt_opt(a.remaining_headroom if a else None)} "
            f"| {_fmt_opt(b.bm25_ndcg_at_10 if b else None)} "
            f"| {_fmt_opt(b.hybrid_ndcg_at_10 if b else None)} "
            f"| {f'{b.rescue_ndcg_gain:+.4f}' if (b and b.rescue_ndcg_gain is not None) else '-'} |"
        )

    # 3. 余弦相似度分位快照（联动 #714）
    lines.extend(
        [
            "",
            "## 3. 真实笔记余弦相似度分位快照（联动 `#714`）",
            "",
            "| 模型 | 维度 | 样本数 | p50 | p75 | p90 | p95 | p99 | 默认 pass_below | 迁移提示 |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
        ]
    )
    for c in report.candidates:
        s = c.similarity
        if s is None:
            lines.append(f"| `{c.model_id}` | - | - | - | - | - | - | - | - | - |")
        else:
            lines.append(
                f"| `{c.model_id}` | {s.dimension or '-'} | {s.note_count}{' (采样)' if s.sampled else ''} "
                f"| {_fmt_opt(s.p50, 3)} | {_fmt_opt(s.p75, 3)} | {_fmt_opt(s.p90, 3)} "
                f"| {_fmt_opt(s.p95, 3)} | {_fmt_opt(s.p99, 3)} "
                f"| {s.default_pass_below if s.default_pass_below is not None else '-'} "
                f"| {s.calibration_note or '无显著漂移'} |"
            )

    # 4. 逐模型判定明细与原因
    lines.extend(["", "## 4. 判定理由与合规/资源明细", ""])
    for c in report.candidates:
        verdict = c.decision.verdict if c.decision is not None else "-"
        lines.append(f"### `{c.model_id}` (`{verdict}`)")
        if c.error:
            lines.append(f"- **错误**（`{c.error_code or c.status}`）：{c.error}")
        if c.warnings:
            for cw in c.warnings:
                lines.append(f"- **告警**：{cw}")
        if c.decision and c.decision.reasons:
            for r in c.decision.reasons:
                lines.append(f"- {r}")
        if c.compliance.max_seq_length or c.compliance.adapter_fingerprint:
            lines.append(
                f"- **合规/运行元数据**：dtype=`{c.compliance.dtype or '-'}`，"
                f"max_seq_length=`{c.compliance.max_seq_length or '-'}`，"
                f"auto_probe=`{c.compliance.used_auto_probe}`，"
                f"fingerprint=`{c.compliance.adapter_fingerprint or '-'}`"
                + (f"，revision=`{c.compliance.revision_sha}`" if c.compliance.revision_sha else "")
            )
        if c.performance.cold_start_seconds is not None:
            lines.append(
                f"- **耗时三维度**：冷启动=`{c.performance.cold_start_seconds:.2f}s`，"
                f"查询 P50/P95=`{_fmt_opt(c.performance.query_latency_p50_ms, 1, suffix='ms')}` / "
                f"`{_fmt_opt(c.performance.query_latency_p95_ms, 1, suffix='ms')}`，"
                f"建索引=`{_fmt_opt(c.performance.index_build_seconds, 2, suffix='s')}`"
                f"（`{_fmt_opt(c.performance.index_notes_per_second, 1, suffix=' 篇/s')}`，"
                f"4K 预计=`{_fmt_duration(c.performance.est_rebuild_4000_seconds)}`）"
            )
        lines.append("")

    if report.cleanup_summary.get("enabled"):
        lines.append(
            f"- **未入选缓存清理**：已清理 `{report.cleanup_summary.get('removed_dir_count', 0)}` 个目录，"
            f"释放 `{report.cleanup_summary.get('reclaimed_mb', 0.0):.2f} MB`"
        )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"
