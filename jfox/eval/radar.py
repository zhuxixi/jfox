"""模型雷达发现编排器、报告渲染与 `--model-meta` 导出（#720 / Epic #723）。

顶层严格零重依赖（不导入 torch / transformers / sentence_transformers / chromadb / numpy）：
- 串联可插拔发现源（HF Hub + 公开榜单 + 本地手工清单）、轻量元数据与 `config.json` 补全、
  纯函数准入过滤与评测历史账本防重测；
- 单源超时或异常仅记录 `source_errors` 并降级继续，绝不中断本地手工候选处理；
- 支持注入 `http_get` 与 `installed_model_types`，供离线单元测试毫秒级全路径验证。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

from ..model_adapter import get_installed_model_types
from .bench_gate import BUILTIN_MODEL_LICENSES, classify_license
from .bench_models import (
    EVAL_BENCH_SCHEMA_VERSION,
    HardwareProfileName,
    normalize_hardware_profile,
)
from .golden import compute_golden_sha256, load_golden_set
from .radar_admission import evaluate_candidate_admission
from .radar_ledger import (
    check_ledger_skip,
    default_ledger_path,
    load_ledger,
    update_ledger,
    upsert_discovered_entries,
)
from .radar_models import (
    AdmissionResult,
    DiscoveredCandidate,
    ManualCandidateSpec,
    RadarConfig,
    RadarDiscoverReport,
    SkippedCandidate,
    SourceError,
    compute_snapshot_hash,
    load_manual_candidates_file,
    load_radar_config,
    normalize_revision_sha,
    parse_manual_cli_models,
)
from .radar_sources import (
    HttpGetFn,
    candidates_from_manual_specs,
    default_http_get,
    discover_from_hf_hub,
    discover_from_leaderboard,
    fetch_hf_config_json,
    fetch_hf_model_detail,
    merge_discovered_candidates,
    read_local_cached_config_json,
    resolve_hf_endpoint,
)
from .snapshot import compute_corpus_manifest


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def resolve_snapshot_hash(
    *,
    snapshot_hash: Optional[str] = None,
    golden_path: Optional[Path] = None,
    corpus_dir: Optional[Path] = None,
    include_archived: bool = False,
) -> str:
    """按优先级（显式 --snapshot-hash > --golden 自动计算 > 'default'）解析快照哈希。"""
    if isinstance(snapshot_hash, str) and snapshot_hash.strip():
        return snapshot_hash.strip()
    if golden_path is not None:
        golden = load_golden_set(golden_path)
        resolved_corpus = corpus_dir
        if resolved_corpus is None:
            if not golden.corpus_path:
                raise ValueError(f"golden 文件 {golden_path} 缺少 corpus.path，请显式传入 --corpus")
            raw_p = Path(golden.corpus_path).expanduser()
            resolved_corpus = raw_p if raw_p.is_absolute() else (golden_path.parent / raw_p)
            if not resolved_corpus.exists() and not raw_p.is_absolute():
                # 兼容仓库根相对路径（如 tests/data/eval_corpus）
                cwd_candidate = Path.cwd() / raw_p
                if cwd_candidate.exists():
                    resolved_corpus = cwd_candidate
        manifest = compute_corpus_manifest(resolved_corpus, include_archived=include_archived)
        golden_sha = compute_golden_sha256(golden)
        return compute_snapshot_hash(manifest.corpus_sha256, golden_sha)
    return "default"


def _can_short_circuit_remote_fetch(
    cand: DiscoveredCandidate,
    *,
    cfg: RadarConfig,
    hardware_profile: HardwareProfileName,
    allow_unlisted_license: bool,
) -> bool:
    """在拉取远程 detail/config.json 前，用已有元数据提前短路明显不合规候选（省流量）。"""
    if cand.model_id in cfg.exclude_models:
        return True
    if cand.gated is True:
        return True
    limits = cfg.limits_for(hardware_profile)
    if cand.params_b is not None and cand.params_b > limits.max_params_b:
        return True
    if cand.weight_gb is not None and cand.weight_gb > limits.max_weight_gb:
        return True
    lic = cand.license or BUILTIN_MODEL_LICENSES.get(cand.model_id)
    if lic:
        lic_cls = classify_license(
            lic,
            allowed_licenses=cfg.allowed_licenses,
            disallowed_prefixes=cfg.disallowed_license_prefixes,
        )
        if lic_cls == "disallowed":
            return True
        if lic_cls == "manual_review" and not allow_unlisted_license:
            return True
    return False


def _enrich_candidate_lightweight(
    cand: DiscoveredCandidate,
    *,
    cfg: RadarConfig,
    hardware_profile: HardwareProfileName,
    allow_unlisted_license: bool,
    offline: bool,
    endpoint: Optional[str],
    timeout_seconds: float,
    http_get: HttpGetFn,
    local_models_root: Optional[Path] = None,
    hf_hub_cache_root: Optional[Path] = None,
) -> DiscoveredCandidate:
    """仅用 KB 级元数据与 `config.json` 补全候选信息（绝不下载权重）。"""
    if _can_short_circuit_remote_fetch(
        cand,
        cfg=cfg,
        hardware_profile=hardware_profile,
        allow_unlisted_license=allow_unlisted_license,
    ):
        return cand

    if offline:
        if cand.config_data is not None:
            return cand
        cfg_data, cached_rev, err_code = read_local_cached_config_json(
            cand.model_id,
            local_models_root=local_models_root,
            hf_hub_cache_root=hf_hub_cache_root,
        )
        rev = cand.revision_sha
        if rev == "unknown" and cached_rev:
            rev = cached_rev
        if cfg_data is not None:
            return replace(
                cand,
                revision_sha=rev,
                config_data=cfg_data,
                config_source="local_cache",
            )
        if err_code == "invalid_config":
            return replace(
                cand,
                revision_sha=rev,
                config_error="invalid_config",
                config_error_detail=f"本地缓存中 {cand.model_id!r} 的 config.json 损坏",
            )
        return replace(
            cand,
            revision_sha=rev,
            config_error="metadata_unavailable_offline",
            config_error_detail=f"离线模式下未在本机缓存找到 {cand.model_id!r} 的 config.json",
        )

    if not endpoint:
        return replace(
            cand,
            config_error="config_fetch_failed",
            config_error_detail="未解析到有效的 HF endpoint，无法拉取轻量元数据",
        )

    enriched = cand
    # 需要补全 HF 详情（revision / license / gated / params_b / weight_gb 任意缺失）
    needs_detail = (
        enriched.revision_sha == "unknown"
        or enriched.license is None
        or enriched.gated is None
        or enriched.weight_gb is None
        or enriched.params_b is None
    )
    if needs_detail:
        detail_meta, err_code, err_detail = fetch_hf_model_detail(
            enriched.model_id,
            endpoint=endpoint,
            timeout_seconds=timeout_seconds,
            http_get=http_get,
        )
        if err_code == "auth_failed":
            return replace(
                enriched,
                config_error="auth_failed",
                config_error_detail=err_detail,
            )
        if err_code == "gated_model":
            return replace(
                enriched,
                gated=True,
                config_error="gated_model",
                config_error_detail=err_detail,
            )
        if detail_meta is not None:
            # 手工显式覆写字段优先保留，其余用 HF 实时元数据补全
            rev = (
                enriched.revision_sha
                if enriched.revision_sha != "unknown"
                else detail_meta["revision_sha"]
            )
            lic = (
                enriched.license
                if enriched.license_source == "manual_override"
                else (detail_meta["license"] or enriched.license)
            )
            lic_src = (
                enriched.license_source
                if enriched.license_source == "manual_override"
                else (
                    detail_meta["license_source"]
                    if detail_meta["license"]
                    else enriched.license_source
                )
            )
            gated = enriched.gated if enriched.gated is not None else detail_meta["gated"]
            if detail_meta["gated"] is True:
                gated = True
            params_b = (
                enriched.params_b
                if enriched.params_source == "manual_override" and enriched.params_b is not None
                else (
                    detail_meta["params_b"]
                    if detail_meta["params_b"] is not None
                    else enriched.params_b
                )
            )
            params_src = (
                enriched.params_source
                if enriched.params_source == "manual_override" and enriched.params_b is not None
                else (
                    detail_meta["params_source"]
                    if detail_meta["params_b"] is not None
                    else enriched.params_source
                )
            )
            weight_gb = (
                enriched.weight_gb if enriched.weight_gb is not None else detail_meta["weight_gb"]
            )
            enriched = replace(
                enriched,
                revision_sha=normalize_revision_sha(rev),
                license=lic,
                license_source=lic_src,
                gated=gated,
                params_b=params_b,
                params_source=params_src,
                weight_gb=weight_gb,
                pipeline_tag=enriched.pipeline_tag or detail_meta["pipeline_tag"],
                tags=tuple(dict.fromkeys((*enriched.tags, *detail_meta["tags"]))),
                last_modified=enriched.last_modified or detail_meta["last_modified"],
            )
        elif err_code == "model_not_found":
            return replace(
                enriched,
                config_error="missing_config_json",
                config_error_detail=err_detail,
            )
        elif err_code:
            enriched = replace(
                enriched,
                warnings=tuple(
                    dict.fromkeys((*enriched.warnings, f"detail_fetch_failed: {err_detail}"))
                ),
            )

    # 详情补全后再次短路判断，避免对已明显超限/受限协议的模型再拉 config.json
    if _can_short_circuit_remote_fetch(
        enriched,
        cfg=cfg,
        hardware_profile=hardware_profile,
        allow_unlisted_license=allow_unlisted_license,
    ):
        return enriched

    if enriched.config_data is None:
        cfg_data, err_code, err_detail = fetch_hf_config_json(
            enriched.model_id,
            revision_sha=enriched.revision_sha,
            endpoint=endpoint,
            timeout_seconds=timeout_seconds,
            http_get=http_get,
        )
        if cfg_data is not None:
            enriched = replace(
                enriched,
                config_data=cfg_data,
                config_source="hf_remote",
            )
        else:
            enriched = replace(
                enriched,
                gated=True if err_code == "gated_model" else enriched.gated,
                config_error=err_code,
                config_error_detail=err_detail,
            )

    return enriched


def run_radar_discover(
    *,
    config_path: Optional[Path] = None,
    config: Optional[RadarConfig] = None,
    manual_models: Sequence[str] = (),
    manual_file: Optional[Path] = None,
    hardware_profile: str = "gpu",
    golden_path: Optional[Path] = None,
    corpus_dir: Optional[Path] = None,
    snapshot_hash: Optional[str] = None,
    ledger_path: Optional[Path] = None,
    offline: bool = False,
    allow_remote_code: Optional[bool] = None,
    allow_unlisted_license: Optional[bool] = None,
    timeout_seconds: Optional[float] = None,
    save_ledger: bool = False,
    http_get: HttpGetFn = default_http_get,
    installed_model_types: Optional[Set[str]] = None,
    use_detected_model_types: bool = True,
    local_models_root: Optional[Path] = None,
    hf_hub_cache_root: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
) -> RadarDiscoverReport:
    """执行模型雷达发现、零权重准入过滤与历史账本防重测，返回结构化报告。"""
    hw_prof = normalize_hardware_profile(hardware_profile)
    cfg = config if config is not None else load_radar_config(config_path)
    limits = cfg.limits_for(hw_prof)

    eff_allow_remote = cfg.allow_remote_code if allow_remote_code is None else allow_remote_code
    eff_allow_unlisted = (
        cfg.allow_unlisted_license if allow_unlisted_license is None else allow_unlisted_license
    )
    eff_timeout = cfg.timeout_seconds if timeout_seconds is None else float(timeout_seconds)
    if eff_timeout <= 0:
        raise ValueError(f"timeout_seconds 必须为正数，收到 {eff_timeout!r}")

    resolved_snapshot_hash = resolve_snapshot_hash(
        snapshot_hash=snapshot_hash,
        golden_path=golden_path,
        corpus_dir=corpus_dir,
    )
    resolved_ledger_path = (
        Path(ledger_path).expanduser() if ledger_path is not None else default_ledger_path()
    )
    ledger = load_ledger(resolved_ledger_path)

    warnings: List[str] = []
    source_errors: List[SourceError] = []
    raw_discovered: List[DiscoveredCandidate] = []

    # 1. HuggingFace Hub 发现源
    if cfg.hf_hub.enabled:
        if offline:
            warnings.append("离线模式已跳过 HuggingFace Hub 外部发现源，仅处理本地源与手工清单")
        else:
            hf_cands, hf_errs = discover_from_hf_hub(
                cfg.hf_hub,
                timeout_seconds=eff_timeout,
                http_get=http_get,
                now_utc=now_utc,
            )
            raw_discovered.extend(hf_cands)
            source_errors.extend(hf_errs)

    # 2. 公开榜单/社区发现源
    for lb_cfg in cfg.leaderboards:
        lb_cands, lb_err = discover_from_leaderboard(
            lb_cfg,
            offline=offline,
            timeout_seconds=eff_timeout,
            http_get=http_get,
        )
        raw_discovered.extend(lb_cands)
        if lb_err is not None:
            source_errors.append(lb_err)

    # 3. 本地手工候选清单（配置文件 + --manual-file + --manual）
    manual_specs: List[ManualCandidateSpec] = list(cfg.manual_models)
    if manual_file is not None:
        manual_specs.extend(load_manual_candidates_file(manual_file))
    if manual_models:
        manual_specs.extend(parse_manual_cli_models(manual_models))
    if manual_specs:
        raw_discovered.extend(candidates_from_manual_specs(manual_specs, source_label="manual"))

    merged = merge_discovered_candidates(raw_discovered)

    # 4. 解析原生 transformers 支持架构集（仅探测一次，零重依赖安全降级）
    eff_model_types = installed_model_types
    if eff_model_types is None and use_detected_model_types:
        eff_model_types = get_installed_model_types()
    if eff_model_types is None:
        warnings.append(
            "当前环境未安装 transformers，架构预检仅校验 auto_map 安全限制，未校验原生 model_type"
        )

    endpoint: Optional[str] = None
    if not offline:
        try:
            endpoint = resolve_hf_endpoint(cfg.hf_hub.endpoint)
        except ValueError as exc:
            source_errors.append(SourceError(source="hf_hub", error=str(exc)))

    admitted_candidates: List[AdmissionResult] = []
    skipped_candidates: List[SkippedCandidate] = []
    filtered_candidates: List[AdmissionResult] = []
    all_admission_results: List[AdmissionResult] = []

    # 5. 逐候选轻量元数据补全 → 准入过滤 → 账本防重测
    for cand in merged:
        enriched = _enrich_candidate_lightweight(
            cand,
            cfg=cfg,
            hardware_profile=hw_prof,
            allow_unlisted_license=eff_allow_unlisted,
            offline=offline,
            endpoint=endpoint,
            timeout_seconds=eff_timeout,
            http_get=http_get,
            local_models_root=local_models_root,
            hf_hub_cache_root=hf_hub_cache_root,
        )
        admission = evaluate_candidate_admission(
            enriched,
            hardware_profile=hw_prof,
            limits=limits,
            allowed_licenses=cfg.allowed_licenses,
            disallowed_prefixes=cfg.disallowed_license_prefixes,
            allow_unlisted_license=eff_allow_unlisted,
            allow_remote_code=eff_allow_remote,
            installed_model_types=eff_model_types,
            min_max_seq_length=cfg.min_max_seq_length,
            exclude_models=cfg.exclude_models,
            require_size_metadata=cfg.require_size_metadata,
            offline=offline,
        )
        all_admission_results.append(admission)

        if admission.status == "filtered":
            filtered_candidates.append(admission)
            continue

        skip_info = check_ledger_skip(
            ledger,
            model_id=admission.model_id,
            revision_sha=admission.revision_sha,
            snapshot_hash=resolved_snapshot_hash,
            hardware_profile=hw_prof,
            eval_schema_version=EVAL_BENCH_SCHEMA_VERSION,
        )
        if skip_info is not None:
            skipped_candidates.append(
                SkippedCandidate(
                    model_id=admission.model_id,
                    revision_sha=admission.revision_sha,
                    skip_reason=skip_info["skip_reason"],
                    skip_detail=skip_info["skip_detail"],
                    sources=admission.sources,
                    previous_verdict=skip_info.get("previous_verdict"),
                    human_decision=skip_info.get("human_decision"),
                    issue_number=skip_info.get("issue_number"),
                )
            )
        else:
            admitted_candidates.append(admission)

    generated_at = (
        now_utc.astimezone(timezone.utc).isoformat(timespec="seconds")
        if now_utc is not None
        else _utc_now_iso()
    )

    ledger_saved = False
    if save_ledger and all_admission_results:
        update_ledger(
            resolved_ledger_path,
            lambda cur: upsert_discovered_entries(
                cur,
                all_admission_results,
                snapshot_hash=resolved_snapshot_hash,
                hardware_profile=hw_prof,
                eval_schema_version=EVAL_BENCH_SCHEMA_VERSION,
                now_iso=generated_at,
            ),
        )
        ledger_saved = True

    if any(f.filter_reason == "auth_failed" for f in filtered_candidates):
        warnings.append(
            "检测到携 token 请求 HuggingFace 返回 HTTP 401（auth_failed），请检查环境变量 HF_TOKEN / HUGGING_FACE_HUB_TOKEN 是否失效或过期"
        )

    if source_errors:
        warnings.append(
            f"共 {len(source_errors)} 个外部发现源发生故障，已自动降级并继续处理其余源与手工清单"
        )

    return RadarDiscoverReport(
        generated_at=generated_at,
        hardware_profile=hw_prof,
        limits=limits,
        snapshot_hash=resolved_snapshot_hash,
        eval_schema_version=EVAL_BENCH_SCHEMA_VERSION,
        ledger_path=str(resolved_ledger_path),
        offline=offline,
        discovered_total=len(merged),
        candidates=tuple(admitted_candidates),
        skipped=tuple(skipped_candidates),
        filtered=tuple(filtered_candidates),
        source_errors=tuple(source_errors),
        warnings=tuple(dict.fromkeys(warnings)),
        ledger_saved=ledger_saved,
    )


def build_bench_model_meta(candidates: Sequence[AdmissionResult]) -> Dict[str, Any]:
    """导出 100% 兼容 `jfox eval bench --model-meta` 的轻量元数据字典（纯函数）。"""
    models_map: Dict[str, Dict[str, Any]] = {}
    for cand in candidates:
        item: Dict[str, Any] = {
            "gated": cand.gated,
        }
        if cand.license:
            item["license"] = cand.license
        if cand.revision_sha and cand.revision_sha != "unknown":
            item["revision_sha"] = cand.revision_sha
        if cand.params_b is not None:
            item["params_b"] = cand.params_b
        models_map[cand.model_id] = item
    return {"models": models_map}


def radar_report_to_dict(report: RadarDiscoverReport) -> Dict[str, Any]:
    """将 RadarDiscoverReport 序列化为符合 #502 契约的 JSON 字典（纯函数）。"""
    return {
        "success": True,
        "schema_version": report.schema_version,
        "eval_schema_version": report.eval_schema_version,
        "generated_at": report.generated_at,
        "hardware_profile": report.hardware_profile,
        "limits": report.limits.to_dict(),
        "snapshot_hash": report.snapshot_hash,
        "ledger_path": report.ledger_path,
        "ledger_saved": report.ledger_saved,
        "offline": report.offline,
        "summary": {
            "discovered_total": report.discovered_total,
            "candidates_count": len(report.candidates),
            "skipped_count": len(report.skipped),
            "filtered_count": len(report.filtered),
            "source_errors_count": len(report.source_errors),
        },
        "candidates": [c.to_dict() for c in report.candidates],
        "skipped": [s.to_dict() for s in report.skipped],
        "filtered": [f.to_dict() for f in report.filtered],
        "model_meta": build_bench_model_meta(report.candidates),
        "source_errors": [e.to_dict() for e in report.source_errors],
        "warnings": list(report.warnings),
    }


def _fmt_opt_num(val: Optional[float], suffix: str = "") -> str:
    if val is None:
        return "-"
    return f"{val:.2f}{suffix}"


def format_radar_markdown(report: RadarDiscoverReport) -> str:
    """将 RadarDiscoverReport 渲染为人类可读的 Markdown 汇总报告（纯函数）。"""
    lines: List[str] = [
        "# JFox 模型雷达发现与准入过滤报告（`jfox eval radar-discover`）",
        "",
        f"- **发现总计**：`{report.discovered_total}` 个候选 → 新增待测 **`{len(report.candidates)}`** 个，"
        f"账本跳过 **`{len(report.skipped)}`** 个，准入过滤 **`{len(report.filtered)}`** 个",
        f"- **硬件档位**：`{report.hardware_profile}`"
        f"（参数上限 ≤ `{report.limits.max_params_b:.2f}B`，权重上限 ≤ `{report.limits.max_weight_gb:.2f}GB`）",
        f"- **快照与协议**：`snapshot_hash={report.snapshot_hash}`，`eval_schema_version={report.eval_schema_version}`",
        f"- **历史账本**：`{report.ledger_path}`（本次{'已保存' if report.ledger_saved else '只读未写'}）",
    ]

    if report.warnings:
        lines.append("")
        for warn in report.warnings:
            lines.append(f"> ⚠ {warn}")

    lines.extend(["", "## 1. 新增待测候选列表", ""])
    if not report.candidates:
        lines.append("_本轮无新增待测候选模型。_")
    else:
        lines.extend(
            [
                "| 模型 | Revision | 协议 | 参数量 | 主权重 | 架构 | 上下文 | 来源 |",
                "| :--- | :--- | :--- | ---: | ---: | :--- | ---: | :--- |",
            ]
        )
        for c in report.candidates:
            lines.append(
                f"| `{c.model_id}` | `{c.revision_sha[:12]}` | `{c.license or 'unknown'}` "
                f"| {_fmt_opt_num(c.params_b, 'B')} | {_fmt_opt_num(c.weight_gb, 'GB')} "
                f"| `{c.model_type or '-'}` | {c.max_seq_length or '-'} "
                f"| {', '.join(c.sources) or '-'} |"
            )

    lines.extend(["", "## 2. 已跳过清单（历史账本命中）", ""])
    if not report.skipped:
        lines.append("_无历史账本跳过项。_")
    else:
        lines.extend(
            [
                "| 模型 | Revision | 跳过原因 | 详情 |",
                "| :--- | :--- | :--- | :--- |",
            ]
        )
        for s in report.skipped:
            lines.append(
                f"| `{s.model_id}` | `{s.revision_sha[:12]}` | `{s.skip_reason}` | {s.skip_detail} |"
            )

    lines.extend(["", "## 3. 已过滤清单（未通过准入预检）", ""])
    if not report.filtered:
        lines.append("_无准入过滤项。_")
    else:
        lines.extend(
            [
                "| 模型 | Revision | 过滤原因 | 可重试 | 详情 |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for f in report.filtered:
            lines.append(
                f"| `{f.model_id}` | `{f.revision_sha[:12]}` | `{f.filter_reason or '-'}` "
                f"| {'是' if f.retryable else '否'} | {f.filter_detail or '-'} |"
            )

    if report.source_errors:
        lines.extend(["", "## 4. 外部源降级错误", ""])
        for err in report.source_errors:
            code_part = f" (HTTP {err.status_code})" if err.status_code is not None else ""
            lines.append(f"- `{err.source}`{code_part}: {err.error}")

    return "\n".join(lines).rstrip() + "\n"


__all__ = [
    "build_bench_model_meta",
    "format_radar_markdown",
    "radar_report_to_dict",
    "resolve_snapshot_hash",
    "run_radar_discover",
]
