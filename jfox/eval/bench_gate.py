"""`jfox eval bench` 切换决策闸门、BM25 盲区归因与协议/基线解析（100% 纯逻辑，#719）。

注意：模块顶层严禁导入 jfox.similarity / numpy / torch / chromadb，
以守住 `tests/unit/test_eval_runner_and_script.py` 的零重依赖延迟导入门禁。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Literal, Mapping, Optional, Sequence, Tuple

import yaml

from .bench_models import (
    VERDICT_EXIT_CODES,
    Bm25Attribution,
    Bm25BlindspotMetrics,
    CandidateBenchResult,
    ComplianceMeta,
    GateDecision,
    GateThresholds,
    GateVerdict,
    PerformanceMetrics,
    SimilaritySnapshot,
)
from .metrics import EvalSummary

LicenseClass = Literal["permissive", "disallowed", "manual_review"]

# 核心 4 个可答查询分层（用于核心分层防倒退判定）
CORE_ANSWERABLE_STRATA: Tuple[str, ...] = (
    "rare_term",
    "common_query",
    "long_chinese",
    "mixed_lang",
)

# 与 jfox/model_adapter.py BUILTIN_MODEL_PROFILES 对齐的已知开源协议注册表
BUILTIN_MODEL_LICENSES: Mapping[str, str] = {
    "BAAI/bge-m3": "mit",
    "BAAI/bge-small-zh-v1.5": "mit",
    "Qwen/Qwen3-Embedding-0.6B": "apache-2.0",
    "Qwen/Qwen3-Embedding-4B": "apache-2.0",
    "Qwen/Qwen3-Embedding-8B": "apache-2.0",
    "microsoft/harrier-oss-v1-0.6b": "mit",
    "microsoft/harrier-oss-v1-270m": "mit",
    "Alibaba-NLP/gte-multilingual-base": "apache-2.0",
    # Gemma Terms of Use 为自定义非标准许可，默认进入人工复核而非自动放行
    "google/embeddinggemma-2": "gemma",
}


def parse_license_from_readme_text(readme_text: str) -> Optional[str]:
    """从 HuggingFace 模型目录 README.md 的 YAML frontmatter 只读提取 license 字段。"""
    if not isinstance(readme_text, str) or not readme_text.startswith("---"):
        return None
    lines = readme_text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    end_idx: Optional[int] = None
    for idx in range(1, min(len(lines), 120)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return None
    frontmatter = "\n".join(lines[1:end_idx])
    try:
        parsed = yaml.safe_load(frontmatter)
    except yaml.YAMLError:
        return None
    if not isinstance(parsed, Mapping):
        return None
    raw = parsed.get("license")
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item.strip():
                return item.strip().lower()
    return None


def resolve_model_license(
    model_id: str,
    *,
    meta_override_license: Optional[str] = None,
    readme_text: Optional[str] = None,
) -> Tuple[Optional[str], str]:
    """按优先级（外部 --model-meta > 本地 README > 内置注册表 > unknown）解析模型协议。"""
    if isinstance(meta_override_license, str) and meta_override_license.strip():
        return meta_override_license.strip().lower(), "meta_override"
    if readme_text:
        from_readme = parse_license_from_readme_text(readme_text)
        if from_readme:
            return from_readme, "local_readme"
    builtin = BUILTIN_MODEL_LICENSES.get(model_id)
    if builtin:
        return builtin, "builtin"
    return None, "unknown"


def classify_license(
    license_name: Optional[str],
    *,
    allowed_licenses: Sequence[str],
    disallowed_prefixes: Sequence[str],
) -> LicenseClass:
    """将模型协议归类为 permissive（放行）/ disallowed（不兼容）/ manual_review（需复核）。"""
    if not isinstance(license_name, str) or not license_name.strip():
        return "manual_review"
    norm = license_name.strip().lower()
    if norm in ("unknown", "other"):
        return "manual_review"
    allowed_set = {x.strip().lower() for x in allowed_licenses if x.strip()}
    if norm in allowed_set:
        return "permissive"
    for prefix in disallowed_prefixes:
        p = prefix.strip().lower()
        if p and norm.startswith(p):
            return "disallowed"
    if "-nc" in norm or "non-commercial" in norm or "noncommercial" in norm:
        return "disallowed"
    return "manual_review"


def _mean_floats(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    return sum(values) / len(values)


def identify_bm25_blindspot_query_ids(
    bm25_summary: Optional[EvalSummary],
    *,
    ndcg_threshold: float = 0.75,
    recall5_threshold: float = 0.60,
) -> Tuple[str, ...]:
    """从共享 BM25（keyword）基准结果中识别 BM25 表现不佳的盲区查询 ID 列表（纯函数）。"""
    if bm25_summary is None:
        return ()
    blindspot: list[str] = []
    for q in bm25_summary.per_query:
        if q.query_type == "no_answer" or q.ndcg_at_10 is None:
            continue
        ndcg_low = q.ndcg_at_10 < ndcg_threshold
        recall5_low = q.recall_at_5 is not None and q.recall_at_5 < recall5_threshold
        if ndcg_low or recall5_low:
            blindspot.append(q.query_id)
    return tuple(blindspot)


def compute_bm25_attribution_and_blindspot(
    bm25_summary: Optional[EvalSummary],
    hybrid_summary: Optional[EvalSummary],
    semantic_summary: Optional[EvalSummary],
    blindspot_query_ids: Sequence[str],
) -> Tuple[Optional[Bm25Attribution], Optional[Bm25BlindspotMetrics]]:
    """计算 BM25 托底占比、Embedding 净增益、缺口弥补率与 BM25 盲区挽回指标（纯函数）。"""
    if bm25_summary is None and hybrid_summary is None:
        return None, None

    kw_ndcg = bm25_summary.overall.ndcg_at_10 if bm25_summary is not None else None
    hyb_ndcg = hybrid_summary.overall.ndcg_at_10 if hybrid_summary is not None else None
    sem_ndcg = semantic_summary.overall.ndcg_at_10 if semantic_summary is not None else None

    bm25_share: Optional[float] = None
    embed_net: Optional[float] = None
    gap_fill: Optional[float] = None
    headroom: Optional[float] = None

    if hyb_ndcg is not None:
        headroom = max(0.0, 1.0 - hyb_ndcg)
    if kw_ndcg is not None and hyb_ndcg is not None:
        embed_net = hyb_ndcg - kw_ndcg
        if hyb_ndcg > 0.0:
            bm25_share = min(kw_ndcg, hyb_ndcg) / hyb_ndcg
        kw_gap = 1.0 - kw_ndcg
        if kw_gap > 1e-9:
            gap_fill = embed_net / kw_gap

    attribution = Bm25Attribution(
        bm25_ndcg_at_10=kw_ndcg,
        hybrid_ndcg_at_10=hyb_ndcg,
        semantic_ndcg_at_10=sem_ndcg,
        bm25_share_of_hybrid=bm25_share,
        embedding_net_gain=embed_net,
        bm25_gap_fill_rate=gap_fill,
        remaining_headroom=headroom,
    )

    if not blindspot_query_ids:
        return attribution, Bm25BlindspotMetrics(query_count=0, query_ids=())

    target_set = set(blindspot_query_ids)

    def _slice_means(summary: Optional[EvalSummary]) -> Tuple[Optional[float], Optional[float]]:
        if summary is None:
            return None, None
        ndcgs = [
            q.ndcg_at_10
            for q in summary.per_query
            if q.query_id in target_set and q.ndcg_at_10 is not None
        ]
        r10s = [
            q.recall_at_10
            for q in summary.per_query
            if q.query_id in target_set and q.recall_at_10 is not None
        ]
        return _mean_floats(ndcgs), _mean_floats(r10s)

    b_kw_ndcg, b_kw_r10 = _slice_means(bm25_summary)
    b_hyb_ndcg, b_hyb_r10 = _slice_means(hybrid_summary)
    b_sem_ndcg, _ = _slice_means(semantic_summary)
    rescue = (
        (b_hyb_ndcg - b_kw_ndcg) if (b_hyb_ndcg is not None and b_kw_ndcg is not None) else None
    )

    blindspot = Bm25BlindspotMetrics(
        query_count=len(blindspot_query_ids),
        query_ids=tuple(blindspot_query_ids),
        bm25_ndcg_at_10=b_kw_ndcg,
        hybrid_ndcg_at_10=b_hyb_ndcg,
        semantic_ndcg_at_10=b_sem_ndcg,
        bm25_recall_at_10=b_kw_r10,
        hybrid_recall_at_10=b_hyb_r10,
        rescue_ndcg_gain=rescue,
    )
    return attribution, blindspot


@dataclass(frozen=True)
class BaselineReference:
    """统一基线参考对象（兼容 #452 单模型报告、#719 多模型报告与同跑内建基线）。"""

    source: Literal["external_file", "in_run_model"]
    model_id: Optional[str]
    corpus_sha256: Optional[str]
    golden_sha256: Optional[str]
    hybrid_overall_ndcg: Optional[float]
    semantic_overall_ndcg: Optional[float]
    hybrid_by_type_ndcg: Mapping[str, float]
    hybrid_per_query_ndcg: Mapping[str, float]
    no_answer_fp_rate: Optional[float]
    query_latency_p95_ms: Optional[float] = None
    est_rebuild_4000_seconds: Optional[float] = None
    similarity: Optional[SimilaritySnapshot] = None


def _opt_finite_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _extract_mode_metrics_dict(
    mode_dict: Optional[Mapping[str, Any]],
) -> Tuple[Optional[float], Dict[str, float], Dict[str, float], Optional[float]]:
    if not isinstance(mode_dict, Mapping):
        return None, {}, {}, None
    ov = mode_dict.get("overall")
    overall_ndcg = _opt_finite_float(ov.get("ndcg_at_10")) if isinstance(ov, Mapping) else None

    by_type: Dict[str, float] = {}
    raw_bt = mode_dict.get("by_type")
    if isinstance(raw_bt, Mapping):
        for k, v in raw_bt.items():
            if isinstance(k, str) and isinstance(v, Mapping):
                score = _opt_finite_float(v.get("ndcg_at_10"))
                if score is not None:
                    by_type[k] = score

    per_query: Dict[str, float] = {}
    raw_pq = mode_dict.get("per_query")
    if isinstance(raw_pq, list):
        for item in raw_pq:
            if isinstance(item, Mapping):
                qid = item.get("id")
                score = _opt_finite_float(item.get("ndcg_at_10"))
                if isinstance(qid, str) and qid and score is not None:
                    per_query[qid] = score

    fp_rate: Optional[float] = None
    na = mode_dict.get("no_answer_stats")
    if isinstance(na, Mapping):
        dist_cnt = na.get("distance_count")
        if isinstance(dist_cnt, int) and dist_cnt > 0:
            fp_rate = _opt_finite_float(na.get("false_positive_rate"))

    return overall_ndcg, by_type, per_query, fp_rate


def _parse_similarity_dict(raw: Any) -> Optional[SimilaritySnapshot]:
    if not isinstance(raw, Mapping):
        return None
    return SimilaritySnapshot(
        p50=_opt_finite_float(raw.get("p50")),
        p75=_opt_finite_float(raw.get("p75")),
        p90=_opt_finite_float(raw.get("p90")),
        p95=_opt_finite_float(raw.get("p95")),
        p99=_opt_finite_float(raw.get("p99")),
        note_count=int(raw["note_count"]) if isinstance(raw.get("note_count"), int) else 0,
        sampled=bool(raw.get("sampled", False)),
        note_type_scope=str(raw.get("note_type_scope") or "permanent"),
        dimension=int(raw["dimension"]) if isinstance(raw.get("dimension"), int) else None,
        default_pass_below=(
            int(raw["default_pass_below"])
            if isinstance(raw.get("default_pass_below"), int)
            else None
        ),
        calibration_note=(
            str(raw["calibration_note"]) if isinstance(raw.get("calibration_note"), str) else None
        ),
    )


def extract_baseline_reference(
    payload: Mapping[str, Any],
    *,
    baseline_model: Optional[str] = None,
) -> BaselineReference:
    """从外部基线 JSON（兼容 #452 与 #719 两种格式）提取统一 BaselineReference。"""
    if not isinstance(payload, Mapping):
        raise ValueError("基线 JSON 顶层必须为对象")

    corpus_meta = payload.get("corpus") if isinstance(payload.get("corpus"), Mapping) else {}
    golden_meta = payload.get("golden") if isinstance(payload.get("golden"), Mapping) else {}
    corpus_sha = (
        str(corpus_meta["sha256"]).strip()
        if isinstance(corpus_meta.get("sha256"), str) and corpus_meta["sha256"].strip()
        else None
    )
    golden_sha = (
        str(golden_meta["sha256"]).strip()
        if isinstance(golden_meta.get("sha256"), str) and golden_meta["sha256"].strip()
        else None
    )

    # 格式 1：#719 bench 多模型报告（含 candidates[]）
    if isinstance(payload.get("candidates"), list):
        cands = [c for c in payload["candidates"] if isinstance(c, Mapping)]
        if not cands:
            raise ValueError("外部 #719 基线报告中不包含任何候选条目")

        selected: Optional[Mapping[str, Any]] = None
        if baseline_model:
            for c in cands:
                if c.get("model_id") == baseline_model:
                    selected = c
                    break
            if selected is None:
                raise ValueError(f"外部基线报告中未找到指定的 --baseline-model={baseline_model!r}")
            if selected.get("status") != "ok":
                raise ValueError(
                    f"外部基线报告中目标模型 {baseline_model!r} 状态为 {selected.get('status')!r}，无法作为基线"
                )
        else:
            ok_by_id = {
                str(c.get("model_id")): c
                for c in cands
                if c.get("status") == "ok" and isinstance(c.get("model_id"), str)
            }
            for preferred_key in ("baseline_model", "recommended_model"):
                pref = payload.get(preferred_key)
                if isinstance(pref, str) and pref in ok_by_id:
                    selected = ok_by_id[pref]
                    break
            if selected is None:
                for c in cands:
                    if c.get("status") == "ok":
                        selected = c
                        break
            if selected is None:
                raise ValueError("外部 #719 基线报告中没有状态为 'ok' 的可用基线候选")

        quality = selected.get("quality") if isinstance(selected.get("quality"), Mapping) else {}
        hyb_dict = quality.get("hybrid") if isinstance(quality.get("hybrid"), Mapping) else None
        sem_dict = quality.get("semantic") if isinstance(quality.get("semantic"), Mapping) else None
        if hyb_dict is None:
            raise ValueError(
                f"外部基线模型 {selected.get('model_id')!r} 缺少 hybrid 模式指标，无法用于对比"
            )

        hyb_ndcg, hyb_bt, hyb_pq, hyb_fp = _extract_mode_metrics_dict(hyb_dict)
        sem_ndcg, _, _, sem_fp = _extract_mode_metrics_dict(sem_dict)
        if hyb_ndcg is None:
            raise ValueError(
                f"外部基线模型 {selected.get('model_id')!r} 缺少有效的 hybrid NDCG@10 数值"
            )

        perf = (
            selected.get("performance") if isinstance(selected.get("performance"), Mapping) else {}
        )
        return BaselineReference(
            source="external_file",
            model_id=str(selected.get("model_id")) if selected.get("model_id") else None,
            corpus_sha256=corpus_sha,
            golden_sha256=golden_sha,
            hybrid_overall_ndcg=hyb_ndcg,
            semantic_overall_ndcg=sem_ndcg,
            hybrid_by_type_ndcg=hyb_bt,
            hybrid_per_query_ndcg=hyb_pq,
            no_answer_fp_rate=sem_fp if sem_fp is not None else hyb_fp,
            query_latency_p95_ms=_opt_finite_float(perf.get("query_latency_p95_ms")),
            est_rebuild_4000_seconds=_opt_finite_float(perf.get("est_rebuild_4000_seconds")),
            similarity=_parse_similarity_dict(selected.get("similarity")),
        )

    # 格式 2：#452 单模型报告（含 modes{}）
    if isinstance(payload.get("modes"), Mapping):
        modes = payload["modes"]
        runtime = payload.get("runtime") if isinstance(payload.get("runtime"), Mapping) else {}
        rt_model = (
            str(runtime["model"]).strip()
            if isinstance(runtime.get("model"), str) and runtime["model"].strip()
            else None
        )
        if baseline_model and rt_model and baseline_model != rt_model:
            raise ValueError(
                f"--baseline-model={baseline_model!r} 与外部 #452 基线报告中的模型 {rt_model!r} 冲突"
            )
        hyb_dict = modes.get("hybrid") if isinstance(modes.get("hybrid"), Mapping) else None
        if hyb_dict is None:
            raise ValueError(
                "外部 #452 基线报告缺少 'hybrid' 模式数据（仅含 keyword/semantic 报告无法作为混合检索基线）"
            )
        sem_dict = modes.get("semantic") if isinstance(modes.get("semantic"), Mapping) else None
        hyb_ndcg, hyb_bt, hyb_pq, hyb_fp = _extract_mode_metrics_dict(hyb_dict)
        sem_ndcg, _, _, sem_fp = _extract_mode_metrics_dict(sem_dict)
        if hyb_ndcg is None:
            raise ValueError("外部 #452 基线报告缺少有效的 hybrid NDCG@10 数值")
        return BaselineReference(
            source="external_file",
            model_id=rt_model or baseline_model,
            corpus_sha256=corpus_sha,
            golden_sha256=golden_sha,
            hybrid_overall_ndcg=hyb_ndcg,
            semantic_overall_ndcg=sem_ndcg,
            hybrid_by_type_ndcg=hyb_bt,
            hybrid_per_query_ndcg=hyb_pq,
            no_answer_fp_rate=sem_fp if sem_fp is not None else hyb_fp,
        )

    raise ValueError("无法识别基线 JSON 格式（需包含 #719 'candidates' 或 #452 'modes' 字段）")


def baseline_reference_from_candidate(
    cand: CandidateBenchResult,
    *,
    corpus_sha256: str,
    golden_sha256: str,
) -> Optional[BaselineReference]:
    """从同跑内建基线候选构造 BaselineReference；若基线失败则返回 None。"""
    if cand.status != "ok":
        return None
    hyb = cand.quality.get("hybrid")
    if hyb is None or hyb.overall.ndcg_at_10 is None:
        return None
    sem = cand.quality.get("semantic")
    hyb_bt = {k: v.ndcg_at_10 for k, v in hyb.by_type.items() if v.ndcg_at_10 is not None}
    hyb_pq = {q.query_id: q.ndcg_at_10 for q in hyb.per_query if q.ndcg_at_10 is not None}

    fp_rate: Optional[float] = None
    if sem is not None and sem.no_answer_stats.distance_count > 0:
        fp_rate = sem.no_answer_stats.false_positive_rate
    elif hyb.no_answer_stats.distance_count > 0:
        fp_rate = hyb.no_answer_stats.false_positive_rate

    return BaselineReference(
        source="in_run_model",
        model_id=cand.model_id,
        corpus_sha256=corpus_sha256,
        golden_sha256=golden_sha256,
        hybrid_overall_ndcg=hyb.overall.ndcg_at_10,
        semantic_overall_ndcg=sem.overall.ndcg_at_10 if sem is not None else None,
        hybrid_by_type_ndcg=hyb_bt,
        hybrid_per_query_ndcg=hyb_pq,
        no_answer_fp_rate=fp_rate,
        query_latency_p95_ms=cand.performance.query_latency_p95_ms,
        est_rebuild_4000_seconds=cand.performance.est_rebuild_4000_seconds,
        similarity=cand.similarity,
    )


def compute_similarity_calibration_note(
    sim: Optional[SimilaritySnapshot],
    baseline_sim: Optional[SimilaritySnapshot] = None,
) -> Tuple[Optional[int], Optional[str]]:
    """联动 #714 计算该维度的默认 S2 pass_below 与阈值重校提示。

    注意：在函数体内惰性导入 jfox.similarity，避免把 numpy 带入 jfox.eval 顶层导入路径。
    """
    if sim is None:
        return None, None
    default_pass: Optional[int] = sim.default_pass_below
    has_calibrated_dim = False
    if sim.dimension is not None and sim.dimension > 0:
        from ..similarity import DIMENSION_DEFAULT_PASS_BELOW, default_policy_for_dimension

        default_pass, _gray = default_policy_for_dimension(sim.dimension)
        has_calibrated_dim = sim.dimension in DIMENSION_DEFAULT_PASS_BELOW or sim.dimension == 512

    notes: list[str] = []
    if sim.note_count < 2 or sim.p50 is None:
        notes.append("有效笔记数不足 2 篇，无法计算最近邻余弦相似度分位分布")
        return default_pass, "；".join(notes)

    if sim.dimension is not None and not has_calibrated_dim:
        notes.append(
            f"维度 {sim.dimension} 尚无内置校准分位（当前回落 pass_below={default_pass}），"
            "切换后请运行 `jfox similarity stats` 并校准 similarity / dedup_threshold"
        )

    if baseline_sim is not None and baseline_sim.p50 is not None and sim.p50 is not None:
        p50_shift = abs(sim.p50 - baseline_sim.p50)
        p90_shift = (
            abs(sim.p90 - baseline_sim.p90)
            if (sim.p90 is not None and baseline_sim.p90 is not None)
            else 0.0
        )
        if p50_shift >= 0.05 - 1e-12 or p90_shift >= 0.05 - 1e-12:
            notes.append(
                f"余弦相似度分位相对基线偏移明显（Δp50={sim.p50 - baseline_sim.p50:+.3f}"
                + (
                    f", Δp90={sim.p90 - baseline_sim.p90:+.3f}"
                    if (sim.p90 is not None and baseline_sim.p90 is not None)
                    else ""
                )
                + "），切换后需重校 `jfox similarity stats` 与 `dedup_threshold`"
            )

    return default_pass, ("；".join(notes) if notes else None)


def _extract_candidate_no_answer_fp(
    hybrid: Optional[EvalSummary], semantic: Optional[EvalSummary]
) -> Optional[float]:
    if semantic is not None and semantic.no_answer_stats.distance_count > 0:
        return semantic.no_answer_stats.false_positive_rate
    if hybrid is not None and hybrid.no_answer_stats.distance_count > 0:
        return hybrid.no_answer_stats.false_positive_rate
    return None


def evaluate_gate_decision(
    *,
    model_id: str,
    status: str,
    error: Optional[str],
    error_code: Optional[str],
    is_baseline: bool,
    quality: Mapping[str, EvalSummary],
    performance: PerformanceMetrics,
    compliance: ComplianceMeta,
    bm25_blindspot: Optional[Bm25BlindspotMetrics],
    baseline: Optional[BaselineReference],
    thresholds: GateThresholds,
    baseline_drifted: bool = False,
) -> GateDecision:
    """对单个候选模型执行 6 步确定性切换决策闸门判定（100% 纯函数）。"""
    checks: Dict[str, Dict[str, Any]] = {}
    deltas: Dict[str, Any] = {}

    lic_class = classify_license(
        compliance.license,
        allowed_licenses=thresholds.allowed_licenses,
        disallowed_prefixes=thresholds.disallowed_license_prefixes,
    )
    checks["license"] = {
        "passed": lic_class == "permissive",
        "actual": compliance.license or "unknown",
        "classification": lic_class,
        "source": compliance.license_source,
    }

    # Step 1: 硬不兼容拦截（运行失败/超时/OOM/受限协议/门控/trust_remote_code/缺核心质量结果）
    incompat_reasons: list[str] = []
    if status != "ok":
        code_tag = error_code or status
        incompat_reasons.append(f"execution_{code_tag}: {error or status}")
    if compliance.gated:
        incompat_reasons.append("gated_repo: 模型仓库受门控限制（需授权访问）")
    if compliance.requires_trust_remote_code:
        incompat_reasons.append("requires_trust_remote_code: 模型需要开启 trust_remote_code")
    if lic_class == "disallowed":
        incompat_reasons.append(
            f"disallowed_license: 协议 {compliance.license!r} 不符合商用开源许可要求"
        )

    hybrid = quality.get("hybrid")
    semantic = quality.get("semantic")
    if status == "ok" and (hybrid is None or semantic is None or hybrid.overall.ndcg_at_10 is None):
        incompat_reasons.append("missing_quality_metrics: 缺少完整的 hybrid/semantic 评测指标")

    if incompat_reasons:
        checks["execution_and_compatibility"] = {"passed": False, "reasons": incompat_reasons}
        return GateDecision(
            verdict="incompatible",
            exit_code=VERDICT_EXIT_CODES["incompatible"],
            reasons=tuple(incompat_reasons),
            checks=checks,
            deltas=deltas,
        )
    checks["execution_and_compatibility"] = {"passed": True}
    assert hybrid is not None and semantic is not None
    cand_hyb_ndcg = hybrid.overall.ndcg_at_10
    assert cand_hyb_ndcg is not None
    cand_sem_ndcg = semantic.overall.ndcg_at_10

    # Step 2: 硬件与耗时硬红线（超线直接 keep_current，不浪费人工复核）
    resource_failures: list[str] = []
    p95 = performance.query_latency_p95_ms
    if p95 is not None and p95 > thresholds.max_query_p95_ms:
        resource_failures.append(
            f"query_p95_exceeded: 查询 P95 延迟 {p95:.1f}ms 超过 {thresholds.hardware_profile} 上限 {thresholds.max_query_p95_ms:.1f}ms"
        )
    checks["query_latency_p95_ms"] = {
        "passed": not (p95 is not None and p95 > thresholds.max_query_p95_ms),
        "actual": p95,
        "threshold": thresholds.max_query_p95_ms,
    }

    rss = performance.peak_rss_mb
    if rss is not None and rss > thresholds.max_rss_mb:
        resource_failures.append(
            f"rss_exceeded: 峰值内存 {rss:.1f}MB 超过上限 {thresholds.max_rss_mb:.1f}MB"
        )
    checks["peak_rss_mb"] = {
        "passed": not (rss is not None and rss > thresholds.max_rss_mb),
        "actual": rss,
        "threshold": thresholds.max_rss_mb,
    }

    vram = performance.peak_vram_mb
    vram_exceeded = (
        thresholds.max_vram_mb is not None and vram is not None and vram > thresholds.max_vram_mb
    )
    if vram_exceeded:
        resource_failures.append(
            f"vram_exceeded: 峰值显存 {vram:.1f}MB 超过上限 {thresholds.max_vram_mb:.1f}MB"
        )
    checks["peak_vram_mb"] = {
        "passed": not vram_exceeded,
        "actual": vram,
        "threshold": thresholds.max_vram_mb,
    }

    est_4k = performance.est_rebuild_4000_seconds
    if est_4k is not None and est_4k > thresholds.max_est_rebuild_4k_seconds:
        resource_failures.append(
            f"rebuild_4k_exceeded: 预计 4,000 篇重建耗时 {est_4k:.1f}s 超过上限 {thresholds.max_est_rebuild_4k_seconds:.1f}s"
        )
    checks["est_rebuild_4000_seconds"] = {
        "passed": not (est_4k is not None and est_4k > thresholds.max_est_rebuild_4k_seconds),
        "actual": est_4k,
        "threshold": thresholds.max_est_rebuild_4k_seconds,
    }

    # 基线自身条目（多模型同跑内建基线，或单模型基线采集模式）直接返回 keep_current 并保留全量诊断明细
    if is_baseline:
        base_reason = (
            "baseline_reference: 本轮对照基线模型"
            if baseline is not None and baseline.source == "in_run_model"
            else "baseline_only_no_comparison: 单模型基线采集模式，未提供对比基线"
        )
        reasons_list = [base_reason, *resource_failures]
        return GateDecision(
            verdict="keep_current",
            exit_code=VERDICT_EXIT_CODES["keep_current"],
            reasons=tuple(reasons_list),
            checks=checks,
            deltas=deltas,
        )

    if resource_failures:
        return GateDecision(
            verdict="keep_current",
            exit_code=VERDICT_EXIT_CODES["keep_current"],
            reasons=tuple(resource_failures),
            checks=checks,
            deltas=deltas,
        )

    # Step 3: 标注有效性守卫（优先于质量增益判定，防 pooling 偏置冤枉更强新模型）
    max_unj = max(
        hybrid.overall.unjudged_rate_at_10,
        semantic.overall.unjudged_rate_at_10,
    )
    unj_ok = max_unj <= thresholds.max_unjudged_rate + 1e-12
    checks["unjudged_rate_at_10"] = {
        "passed": unj_ok,
        "actual": round(max_unj, 4),
        "hybrid_actual": round(hybrid.overall.unjudged_rate_at_10, 4),
        "semantic_actual": round(semantic.overall.unjudged_rate_at_10, 4),
        "threshold": thresholds.max_unjudged_rate,
    }
    if not unj_ok:
        return GateDecision(
            verdict="needs_manual_review",
            exit_code=VERDICT_EXIT_CODES["needs_manual_review"],
            reasons=(
                f"high_unjudged_rate: 未标注率@10 达 {max_unj * 100:.1f}%（上限 {thresholds.max_unjudged_rate * 100:.1f}%），"
                "可能存在 pooling 偏置，请先使用 `eval_retrieval.py pool --merge-into` 补标后再判定",
            ),
            checks=checks,
            deltas=deltas,
        )

    # Step 4: 基线缺失兜底（如同跑内建基线自身失败）+ 抗天花板三选一增益 + 不倒退底线
    if baseline is None or baseline.hybrid_overall_ndcg is None:
        checks["baseline_reference"] = {"passed": False, "actual": None}
        return GateDecision(
            verdict="needs_manual_review",
            exit_code=VERDICT_EXIT_CODES["needs_manual_review"],
            reasons=(
                "baseline_unavailable_no_comparison: 对照基线运行失败或缺失，无法自动计算相对质量增益，需人工复核",
            ),
            checks=checks,
            deltas=deltas,
        )

    base_hyb = baseline.hybrid_overall_ndcg
    abs_gain = cand_hyb_ndcg - base_hyb
    rel_pct: Optional[float] = ((abs_gain / base_hyb) * 100.0) if base_hyb > 0.0 else None
    headroom = 1.0 - base_hyb
    headroom_capture_pct: Optional[float] = (
        ((abs_gain / headroom) * 100.0) if headroom > 1e-6 else None
    )

    deltas["hybrid_ndcg_at_10"] = {
        "baseline": base_hyb,
        "candidate": cand_hyb_ndcg,
        "delta": round(abs_gain, 6),
        "rel_pct": round(rel_pct, 2) if rel_pct is not None else None,
        "headroom_capture_pct": (
            round(headroom_capture_pct, 2) if headroom_capture_pct is not None else None
        ),
    }

    # 触发项 1：混合相对提升 ≥ +5%（base==0 时要求绝对 ≥ 0.05；均带 1e-12 浮点容差）
    trigger_rel = (
        (rel_pct is not None and rel_pct >= thresholds.min_hybrid_ndcg_gain_pct - 1e-12)
        if base_hyb > 0.0
        else (cand_hyb_ndcg >= 0.05 - 1e-12)
    )
    # 触发项 2：混合绝对提升 ≥ +0.02 且 残差缺口压缩 ≥ 20%
    trigger_headroom = (
        abs_gain >= thresholds.min_hybrid_ndcg_abs_gain - 1e-12
        and headroom_capture_pct is not None
        and headroom_capture_pct >= thresholds.min_headroom_capture_pct - 1e-12
    )

    # 触发项 3：BM25 盲区切片 hybrid NDCG@10 提升 ≥ +0.05 且整体 hybrid 不下降
    # 与外部基线对比时按双方共有的盲区查询子集配对求均值，避免部分覆盖导致口径偏差。
    base_blindspot_ndcg: Optional[float] = None
    cand_blindspot_ndcg: Optional[float] = None
    blindspot_gain: Optional[float] = None
    trigger_blindspot = False
    if (
        bm25_blindspot is not None
        and bm25_blindspot.query_count >= thresholds.min_blindspot_queries
        and bm25_blindspot.hybrid_ndcg_at_10 is not None
    ):
        cand_pq_map = {
            q.query_id: q.ndcg_at_10 for q in hybrid.per_query if q.ndcg_at_10 is not None
        }
        matched_ids = [
            qid for qid in bm25_blindspot.query_ids if qid in baseline.hybrid_per_query_ndcg
        ]
        if cand_pq_map:
            paired_ids = [qid for qid in matched_ids if qid in cand_pq_map]
            if len(paired_ids) >= thresholds.min_blindspot_queries:
                base_blindspot_ndcg = sum(
                    baseline.hybrid_per_query_ndcg[qid] for qid in paired_ids
                ) / len(paired_ids)
                cand_blindspot_ndcg = sum(cand_pq_map[qid] for qid in paired_ids) / len(paired_ids)
        elif len(matched_ids) == len(bm25_blindspot.query_ids) and (
            len(matched_ids) >= thresholds.min_blindspot_queries
        ):
            base_blindspot_ndcg = sum(
                baseline.hybrid_per_query_ndcg[qid] for qid in matched_ids
            ) / len(matched_ids)
            cand_blindspot_ndcg = bm25_blindspot.hybrid_ndcg_at_10

        if base_blindspot_ndcg is not None and cand_blindspot_ndcg is not None:
            blindspot_gain = cand_blindspot_ndcg - base_blindspot_ndcg
            deltas["bm25_blindspot_hybrid_ndcg"] = {
                "baseline": round(base_blindspot_ndcg, 6),
                "candidate": round(cand_blindspot_ndcg, 6),
                "delta": round(blindspot_gain, 6),
                "query_count": len(matched_ids),
            }
            trigger_blindspot = (
                blindspot_gain >= thresholds.min_blindspot_ndcg_gain - 1e-12 and abs_gain >= -1e-12
            )

    gain_passed = trigger_rel or trigger_headroom or trigger_blindspot
    checks["quality_gain"] = {
        "passed": gain_passed,
        "trigger_rel_gain": trigger_rel,
        "trigger_headroom_capture": trigger_headroom,
        "trigger_bm25_blindspot": trigger_blindspot,
        "abs_gain": round(abs_gain, 4),
        "rel_pct": round(rel_pct, 2) if rel_pct is not None else None,
        "headroom_capture_pct": (
            round(headroom_capture_pct, 2) if headroom_capture_pct is not None else None
        ),
        "blindspot_gain": round(blindspot_gain, 4) if blindspot_gain is not None else None,
    }

    quality_failures: list[str] = []
    if not gain_passed:
        quality_failures.append(
            f"insufficient_quality_gain: 混合 NDCG@10 变化 {abs_gain:+.4f}"
            + (f"（相对 {rel_pct:+.1f}%）" if rel_pct is not None else "")
            + (
                f"、残差压缩 {headroom_capture_pct:.1f}%"
                if headroom_capture_pct is not None
                else ""
            )
            + (f"、BM25 盲区变化 {blindspot_gain:+.4f}" if blindspot_gain is not None else "")
            + "，未达到任一有效增益门槛"
        )

    # 不倒退底线 1：纯向量 semantic 整体不倒退
    sem_ok = True
    if cand_sem_ndcg is not None and baseline.semantic_overall_ndcg is not None:
        sem_delta = cand_sem_ndcg - baseline.semantic_overall_ndcg
        deltas["semantic_ndcg_at_10"] = {
            "baseline": baseline.semantic_overall_ndcg,
            "candidate": cand_sem_ndcg,
            "delta": round(sem_delta, 6),
        }
        if sem_delta < -thresholds.max_semantic_ndcg_drop - 1e-12:
            sem_ok = False
            quality_failures.append(
                f"semantic_regression: 纯向量 NDCG@10 倒退 {sem_delta:+.4f}（允许最大跌幅 {thresholds.max_semantic_ndcg_drop:.4f}）"
            )
    checks["semantic_non_regression"] = {"passed": sem_ok}

    # 不倒退底线 2：核心 4 个可答分层单层跌幅 ≤ max_stratum_ndcg_drop
    stratum_drops: Dict[str, float] = {}
    stratum_ok = True
    for st_name in CORE_ANSWERABLE_STRATA:
        cand_st = hybrid.by_type.get(st_name)
        base_st_ndcg = baseline.hybrid_by_type_ndcg.get(st_name)
        if cand_st is not None and cand_st.ndcg_at_10 is not None and base_st_ndcg is not None:
            st_delta = cand_st.ndcg_at_10 - base_st_ndcg
            stratum_drops[st_name] = round(st_delta, 6)
            if st_delta < -thresholds.max_stratum_ndcg_drop - 1e-12:
                stratum_ok = False
                quality_failures.append(
                    f"stratum_regression:{st_name}: 核心分层 '{st_name}' NDCG@10 下降 {st_delta:+.4f}（容忍上限 -{thresholds.max_stratum_ndcg_drop:.3f}）"
                )
    deltas["core_strata_ndcg_delta"] = stratum_drops
    checks["core_strata_non_regression"] = {
        "passed": stratum_ok,
        "max_allowed_drop": thresholds.max_stratum_ndcg_drop,
        "deltas": stratum_drops,
    }

    # 不倒退底线 3：no_answer 误报率（优先 semantic 距离口径）
    cand_fp = _extract_candidate_no_answer_fp(hybrid, semantic)
    fp_ok = True
    if cand_fp is not None:
        if cand_fp > thresholds.max_no_answer_fp_rate + 1e-12:
            fp_ok = False
            quality_failures.append(
                f"no_answer_fp_exceeded: 无答案误报率 {cand_fp * 100:.1f}% 超过上限 {thresholds.max_no_answer_fp_rate * 100:.1f}%"
            )
        if baseline.no_answer_fp_rate is not None:
            fp_delta = cand_fp - baseline.no_answer_fp_rate
            deltas["no_answer_fp_rate"] = {
                "baseline": baseline.no_answer_fp_rate,
                "candidate": cand_fp,
                "delta": round(fp_delta, 6),
            }
            if fp_delta > thresholds.max_no_answer_fp_increase + 1e-12:
                fp_ok = False
                quality_failures.append(
                    f"no_answer_fp_regression: 无答案误报率恶化 +{fp_delta * 100:.1f}pp（上限 +{thresholds.max_no_answer_fp_increase * 100:.1f}pp）"
                )
    checks["no_answer_false_positive"] = {
        "passed": fp_ok,
        "actual": cand_fp,
        "max_rate": thresholds.max_no_answer_fp_rate,
    }

    if quality_failures:
        return GateDecision(
            verdict="keep_current",
            exit_code=VERDICT_EXIT_CODES["keep_current"],
            reasons=tuple(quality_failures),
            checks=checks,
            deltas=deltas,
        )

    # Step 5: 软复核守卫（相对基线延迟倍率 > 2.5x、非标准/未知协议、Auto-Probe、外部基线漂移）
    review_reasons: list[str] = []

    lat_ratio: Optional[float] = None
    if (
        p95 is not None
        and baseline.query_latency_p95_ms is not None
        and baseline.query_latency_p95_ms > 0.0
    ):
        lat_ratio = p95 / baseline.query_latency_p95_ms
        deltas["query_latency_p95_ratio"] = round(lat_ratio, 3)
        if lat_ratio > thresholds.max_latency_ratio_for_auto_switch:
            review_reasons.append(
                f"latency_ratio_high: 查询 P95 延迟为基线的 {lat_ratio:.2f}×（上限 {thresholds.max_latency_ratio_for_auto_switch:.1f}×），需人工权衡速度与质量性价比"
            )
    checks["latency_cost_benefit"] = {
        "passed": not (
            lat_ratio is not None and lat_ratio > thresholds.max_latency_ratio_for_auto_switch
        ),
        "actual_ratio": round(lat_ratio, 3) if lat_ratio is not None else None,
        "threshold": thresholds.max_latency_ratio_for_auto_switch,
    }

    if lic_class == "manual_review":
        review_reasons.append(
            f"license_requires_review: 模型协议 {compliance.license or 'unknown'!r} 未在标准商用开源白名单内，需人工确认合规性"
        )

    if thresholds.require_manual_review_for_auto_probe and (
        compliance.used_auto_probe or compliance.profile_source in ("auto_probe", "fallback")
    ):
        review_reasons.append(
            f"auto_probe_requires_review: 模型画像来源为 {compliance.profile_source or 'auto_probe'!r}（非内置校验画像），需人工确认 prompt 模板与依赖"
        )

    if baseline_drifted:
        review_reasons.append(
            "baseline_snapshot_drift: 外部基线的语料或 Golden Set 哈希与当前运行不一致，阻断自动推荐切换"
        )

    if review_reasons:
        return GateDecision(
            verdict="needs_manual_review",
            exit_code=VERDICT_EXIT_CODES["needs_manual_review"],
            reasons=tuple(review_reasons),
            checks=checks,
            deltas=deltas,
        )

    # Step 6: 全部硬/软门槛通过 → recommend_switch (退出码 10)
    passed_triggers = [
        name
        for name, ok in (
            ("混合相对增益", trigger_rel),
            ("混合绝对+残差压缩", trigger_headroom),
            ("BM25盲区挽回", trigger_blindspot),
        )
        if ok
    ]
    return GateDecision(
        verdict="recommend_switch",
        exit_code=VERDICT_EXIT_CODES["recommend_switch"],
        reasons=(
            f"recommend_switch: 满足全部质量、资源、合规与性价比门槛（命中增益项：{'+'.join(passed_triggers)}；"
            f"混合 NDCG@10 {base_hyb:.4f} -> {cand_hyb_ndcg:.4f}, {abs_gain:+.4f}）",
        ),
        checks=checks,
        deltas=deltas,
    )


def aggregate_bench_verdict(
    candidates: Sequence[CandidateBenchResult],
) -> Tuple[GateVerdict, int, Optional[str]]:
    """跨候选聚合最终 verdict、退出码与最优推荐模型（纯函数）。

    - 多模型内建基线模式下，仅聚合非基线候选（防止唯一候选失败被基线 keep_current 掩盖）；
    - 单模型采集模式下，聚合该唯一模型；
    - 优先级：recommend_switch(10) > needs_manual_review(20) > keep_current(0) > incompatible(30)；
    - 多个 recommend_switch 裁决顺序：hybrid NDCG@10 降序 → query P95 延迟升序 → model_id 字典序。
    """
    if not candidates:
        return "incompatible", VERDICT_EXIT_CODES["incompatible"], None

    non_baseline = [c for c in candidates if not c.is_baseline]
    pool = non_baseline if non_baseline else list(candidates)

    recommended = [
        c for c in pool if c.decision is not None and c.decision.verdict == "recommend_switch"
    ]
    if recommended:

        def _rank_key(c: CandidateBenchResult) -> Tuple[float, float, str]:
            hyb = c.quality.get("hybrid")
            ndcg = (
                hyb.overall.ndcg_at_10
                if (hyb is not None and hyb.overall.ndcg_at_10 is not None)
                else -1.0
            )
            p95 = (
                c.performance.query_latency_p95_ms
                if c.performance.query_latency_p95_ms is not None
                else float("inf")
            )
            return (-ndcg, p95, c.model_id)

        best = sorted(recommended, key=_rank_key)[0]
        return "recommend_switch", VERDICT_EXIT_CODES["recommend_switch"], best.model_id

    if any(c.decision is not None and c.decision.verdict == "needs_manual_review" for c in pool):
        return "needs_manual_review", VERDICT_EXIT_CODES["needs_manual_review"], None

    if any(c.decision is not None and c.decision.verdict == "keep_current" for c in pool):
        return "keep_current", VERDICT_EXIT_CODES["keep_current"], None

    return "incompatible", VERDICT_EXIT_CODES["incompatible"], None
