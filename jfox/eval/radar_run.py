"""月度模型巡检无头编排器（对接 Zima PJob，#721 / Epic #723）。

按序串联：
1. `#720` `run_radar_discover` 获取待测新候选（无新候选时静默返回退出码 0）；
2. `#719` `run_eval_bench` 逐候选隔离实测（单模型失败不中断，默认清理未入选新下载缓存）；
3. 归档完整对比报告（Markdown + JSON）并原子回写 `model_radar_ledger.json`；
4. 对达标或高潜待复核候选执行 GitHub Issue 幂等去重（含 `wontfix` 回写账本）并提交提案
   （`--dry-run` 仅本地预览，绝不向 GitHub 创建 Issue）。

严守人机红线：绝不修改默认模型代码、不发 PR、不触碰线上 `~/.zettelkasten`。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .bench import bench_report_to_dict, format_bench_markdown, run_eval_bench
from .bench_models import (
    BenchReport,
    HardwareProfileName,
    normalize_hardware_profile,
)
from .radar import (
    build_bench_model_meta,
    radar_report_to_dict,
    run_radar_discover,
)
from .radar_ledger import (
    default_ledger_path,
    record_bench_report_into_ledger,
    record_human_decision,
    update_ledger,
)
from .radar_models import (
    RadarDiscoverReport,
    compute_snapshot_hash,
    normalize_revision_sha,
)
from .radar_proposals import (
    GhCliIssueClient,
    GitHubIssueClient,
    ProposalTriggerKind,
    check_github_proposal_dedup,
    render_proposal_issue_body,
    render_proposal_issue_title,
    should_propose_candidate,
)

DEFAULT_ARCHIVE_ROOT = Path.home() / ".jfox-eval" / "reports"
DEFAULT_PROPOSAL_REPO = "zhuxixi/jfox"
DEFAULT_PROPOSAL_LABELS: Tuple[str, ...] = ("model-radar",)

DiscoverFn = Callable[..., RadarDiscoverReport]
BenchFn = Callable[..., BenchReport]


def default_baseline_model_for_profile(hardware_profile: HardwareProfileName) -> str:
    """按硬件档位返回当前 jfox 默认生产模型 ID（纯函数）。"""
    prof = normalize_hardware_profile(hardware_profile)
    if prof == "gpu":
        return "BAAI/bge-m3"
    return "BAAI/bge-small-zh-v1.5"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_filename_slug(model_id: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "--", model_id.strip())
    return slug.strip("-") or "model"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp-{os.getpid()}"
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        tmp.replace(path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


@dataclass(frozen=True)
class CandidateRunRecord:
    """单候选模型在本次月度巡检中的实测与归档记录。"""

    model_id: str
    revision_sha: str
    status: str
    verdict: Optional[str] = None
    bench_exit_code: Optional[int] = None
    error: Optional[str] = None
    bench_json_path: Optional[str] = None
    bench_md_path: Optional[str] = None
    ledger_recorded: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "revision_sha": self.revision_sha,
            "status": self.status,
            "verdict": self.verdict,
            "bench_exit_code": self.bench_exit_code,
            "error": self.error,
            "bench_json_path": self.bench_json_path,
            "bench_md_path": self.bench_md_path,
            "ledger_recorded": self.ledger_recorded,
        }


@dataclass(frozen=True)
class ProposalOutcome:
    """单条升级/复核提案的处理结果（创建 / 幂等跳过 / dry-run 预览 / 错误）。"""

    model_id: str
    revision_sha: str
    hardware_profile: HardwareProfileName
    verdict: str
    trigger_kind: ProposalTriggerKind
    action: str
    reason: str
    title: str
    body: str
    preview_path: Optional[str] = None
    issue_number: Optional[int] = None
    issue_url: Optional[str] = None
    wontfix_synced: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "revision_sha": self.revision_sha,
            "hardware_profile": self.hardware_profile,
            "verdict": self.verdict,
            "trigger_kind": self.trigger_kind,
            "action": self.action,
            "reason": self.reason,
            "title": self.title,
            "body": self.body,
            "preview_path": self.preview_path,
            "issue_number": self.issue_number,
            "issue_url": self.issue_url,
            "wontfix_synced": self.wontfix_synced,
        }


@dataclass(frozen=True)
class RadarRunReport:
    """一次月度模型巡检编排（`jfox eval radar-run`）的不可变汇总报告。"""

    generated_at: str
    status: str
    hardware_profile: HardwareProfileName
    baseline_model: Optional[str]
    snapshot_hash: str
    eval_schema_version: str
    repo: str
    dry_run: bool
    ledger_path: str
    archive_dir: str
    discover_summary: Mapping[str, Any]
    evaluated: Tuple[CandidateRunRecord, ...] = ()
    proposals: Tuple[ProposalOutcome, ...] = ()
    errors: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()
    partial_failure: bool = False
    exit_code: int = 0
    schema_version: int = 1


# 隔离 worker 运行期失败状态（区别于正常评测完成的 ok 或纯策略拦截的 incompatible）
_EXECUTION_FAILURE_STATUSES = frozenset({"error", "failed", "timeout", "skipped_resource"})


def _find_candidate_in_bench(
    bench_payload: Mapping[str, Any], model_id: str
) -> Tuple[Optional[Mapping[str, Any]], Optional[Mapping[str, Any]]]:
    cands = bench_payload.get("candidates")
    if not isinstance(cands, list):
        return None, None
    target: Optional[Mapping[str, Any]] = None
    baseline: Optional[Mapping[str, Any]] = None
    for item in cands:
        if not isinstance(item, Mapping):
            continue
        if item.get("is_baseline"):
            baseline = item
        if str(item.get("model_id") or "").strip() == model_id:
            target = item
    return target, baseline


def run_radar_monthly(
    *,
    golden_path: Path,
    corpus_dir: Optional[Path] = None,
    baseline_path: Optional[Path] = None,
    baseline_model: Optional[str] = None,
    config_path: Optional[Path] = None,
    manual_models: Sequence[str] = (),
    manual_file: Optional[Path] = None,
    hardware_profile: str = "gpu",
    device: str = "auto",
    cpu_threads: Optional[int] = None,
    cuda_visible_devices: Optional[str] = None,
    gate_config_path: Optional[Path] = None,
    ledger_path: Optional[Path] = None,
    archive_dir: Optional[Path] = None,
    repo: str = DEFAULT_PROPOSAL_REPO,
    labels: Sequence[str] = DEFAULT_PROPOSAL_LABELS,
    max_candidates: Optional[int] = None,
    timeout_seconds: int = 600,
    radar_timeout_seconds: Optional[float] = None,
    offline: bool = False,
    allow_remote_code: bool = False,
    allow_unlisted_license: Optional[bool] = None,
    cleanup_unselected_cache: bool = True,
    propose_manual_review: bool = True,
    dry_run: bool = False,
    record_in_dry_run: bool = False,
    check_github_in_dry_run: bool = False,
    fail_on_partial_error: bool = False,
    discover_fn: DiscoverFn = run_radar_discover,
    bench_fn: BenchFn = run_eval_bench,
    github_client: Optional[GitHubIssueClient] = None,
    now_utc: Optional[datetime] = None,
) -> RadarRunReport:
    """执行月度模型巡检全链路编排：发现 → 逐候选隔离实测 → 归档与记账 → 幂等提案。"""
    hw_prof = normalize_hardware_profile(hardware_profile)
    if max_candidates is not None and max_candidates < 1:
        raise ValueError(f"max_candidates 必须为正整数，收到 {max_candidates!r}")

    ref_now = now_utc or datetime.now(timezone.utc)
    generated_at = ref_now.astimezone(timezone.utc).isoformat(timespec="seconds")
    date_tag = ref_now.astimezone(timezone.utc).strftime("%Y-%m-%d")

    resolved_ledger_path = (
        Path(ledger_path).expanduser() if ledger_path is not None else default_ledger_path()
    )
    resolved_archive_dir = (
        Path(archive_dir).expanduser()
        if archive_dir is not None
        else (DEFAULT_ARCHIVE_ROOT / date_tag)
    )
    eff_baseline_model = (
        baseline_model.strip()
        if isinstance(baseline_model, str) and baseline_model.strip()
        else (None if baseline_path is not None else default_baseline_model_for_profile(hw_prof))
    )
    should_write_ledger = (not dry_run) or record_in_dry_run

    warnings: List[str] = []
    errors: List[str] = []

    # 1. 模型雷达发现（零权重准入 + 历史账本防重测）
    discover_report = discover_fn(
        config_path=config_path,
        manual_models=tuple(manual_models),
        manual_file=manual_file,
        hardware_profile=hw_prof,
        golden_path=golden_path,
        corpus_dir=corpus_dir,
        ledger_path=resolved_ledger_path,
        offline=offline,
        allow_remote_code=allow_remote_code,
        allow_unlisted_license=allow_unlisted_license,
        timeout_seconds=radar_timeout_seconds,
        save_ledger=should_write_ledger,
    )
    discover_dict = radar_report_to_dict(discover_report)
    warnings.extend(discover_report.warnings)

    candidates = list(discover_report.candidates)
    if max_candidates is not None and len(candidates) > max_candidates:
        warnings.append(
            f"本次发现 {len(candidates)} 个待测候选，按 --max-candidates={max_candidates} 截断执行"
        )
        candidates = candidates[:max_candidates]

    if not candidates:
        report = RadarRunReport(
            generated_at=generated_at,
            status="no_new_candidates",
            hardware_profile=hw_prof,
            baseline_model=eff_baseline_model,
            snapshot_hash=discover_report.snapshot_hash,
            eval_schema_version=discover_report.eval_schema_version,
            repo=repo,
            dry_run=dry_run,
            ledger_path=str(resolved_ledger_path),
            archive_dir=str(resolved_archive_dir),
            discover_summary=discover_dict["summary"],
            evaluated=(),
            proposals=(),
            errors=(),
            warnings=tuple(dict.fromkeys(warnings)),
            partial_failure=False,
            exit_code=0,
        )
        _atomic_write_text(
            resolved_archive_dir / "radar_run_summary.json",
            json.dumps(radar_run_report_to_dict(report), ensure_ascii=False, indent=2) + "\n",
        )
        _atomic_write_text(
            resolved_archive_dir / "radar_run_summary.md",
            format_radar_run_markdown(report),
        )
        return report

    # 2. 逐候选隔离实测、立即归档报告并回写账本（单模型失败绝不中断）
    evaluated_records: List[CandidateRunRecord] = []
    proposal_candidates: List[
        Tuple[
            str,
            str,
            ProposalTriggerKind,
            Mapping[str, Any],
            Mapping[str, Any],
            Optional[Mapping[str, Any]],
            str,
            Optional[str],
        ]
    ] = []

    for cand in candidates:
        slug = _safe_filename_slug(cand.model_id)
        meta_payload = build_bench_model_meta([cand])
        models_arg: List[str] = [cand.model_id]
        run_baseline_model: Optional[str] = None
        if baseline_path is None and eff_baseline_model:
            if eff_baseline_model != cand.model_id:
                models_arg = [eff_baseline_model, cand.model_id]
                run_baseline_model = eff_baseline_model

        tmp_meta_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                suffix=".json",
                prefix=f"radar_meta_{slug}_",
                delete=False,
            ) as tmp_f:
                json.dump(meta_payload, tmp_f, ensure_ascii=False, indent=2)
                tmp_meta_path = Path(tmp_f.name)

            bench_report = bench_fn(
                golden_path=golden_path,
                models=models_arg,
                corpus_dir=corpus_dir,
                baseline_path=baseline_path,
                baseline_model=run_baseline_model,
                hardware_profile=hw_prof,
                device=device,
                cpu_threads=cpu_threads,
                cuda_visible_devices=cuda_visible_devices,
                gate_config_path=gate_config_path,
                model_meta_path=tmp_meta_path,
                timeout_seconds=timeout_seconds,
                offline=offline,
                allow_remote_code=allow_remote_code,
                cleanup_unselected_cache=cleanup_unselected_cache,
            )
            bench_dict = bench_report_to_dict(bench_report)
            bench_md = format_bench_markdown(bench_report)

            bench_json_path = resolved_archive_dir / f"bench_{slug}.json"
            bench_md_path = resolved_archive_dir / f"bench_{slug}.md"
            _atomic_write_text(
                bench_json_path,
                json.dumps(bench_dict, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            )
            _atomic_write_text(bench_md_path, bench_md)

            cand_dict, base_dict = _find_candidate_in_bench(bench_dict, cand.model_id)
            cand_rev = cand.revision_sha
            cand_verdict: Optional[str] = bench_report.overall_verdict
            cand_status = "ok"
            cand_error: Optional[str] = None
            cand_error_code: Optional[str] = None
            if cand_dict is not None:
                comp = cand_dict.get("compliance")
                if isinstance(comp, Mapping) and isinstance(comp.get("revision_sha"), str):
                    cand_rev = normalize_revision_sha(comp["revision_sha"])
                dec = cand_dict.get("decision")
                if isinstance(dec, Mapping) and isinstance(dec.get("verdict"), str):
                    cand_verdict = dec["verdict"]
                cand_status = str(cand_dict.get("status") or "ok")
                if isinstance(cand_dict.get("error"), str) and cand_dict["error"].strip():
                    cand_error = cand_dict["error"].strip()
                if isinstance(cand_dict.get("error_code"), str) and cand_dict["error_code"].strip():
                    cand_error_code = cand_dict["error_code"].strip()

            if cand_status in _EXECUTION_FAILURE_STATUSES:
                code_part = f"/{cand_error_code}" if cand_error_code else ""
                err_detail = cand_error or f"candidate status={cand_status}"
                errors.append(
                    f"候选 {cand.model_id} 隔离实测失败 ({cand_status}{code_part}): {err_detail}"
                )

            recorded_in_ledger = False
            if should_write_ledger:
                update_ledger(
                    resolved_ledger_path,
                    lambda cur, bp=bench_dict, rp=str(
                        bench_json_path
                    ): record_bench_report_into_ledger(
                        cur,
                        bp,
                        report_path=rp,
                        include_baseline=False,
                    ),
                )
                recorded_in_ledger = True

            evaluated_records.append(
                CandidateRunRecord(
                    model_id=cand.model_id,
                    revision_sha=cand_rev,
                    status=cand_status,
                    verdict=cand_verdict,
                    bench_exit_code=bench_report.exit_code,
                    error=cand_error,
                    bench_json_path=str(bench_json_path),
                    bench_md_path=str(bench_md_path),
                    ledger_recorded=recorded_in_ledger,
                )
            )

            if cand_dict is not None:
                should_prop, trig = should_propose_candidate(
                    cand_dict, propose_manual_review=propose_manual_review
                )
                if should_prop and trig is not None:
                    corpus_obj = bench_dict.get("corpus") or {}
                    golden_obj = bench_dict.get("golden") or {}
                    eff_snap = (
                        compute_snapshot_hash(
                            str(corpus_obj.get("sha256") or ""),
                            str(golden_obj.get("sha256") or ""),
                        )
                        if corpus_obj.get("sha256") and golden_obj.get("sha256")
                        else discover_report.snapshot_hash
                    )
                    proposal_candidates.append(
                        (
                            cand.model_id,
                            cand_rev,
                            trig,
                            bench_dict,
                            cand_dict,
                            base_dict,
                            eff_snap,
                            str(bench_md_path),
                        )
                    )
        except Exception as exc:  # noqa: BLE001
            err_msg = f"候选 {cand.model_id} 实测异常（已跳过并继续其余候选）: {exc}"
            errors.append(err_msg)
            evaluated_records.append(
                CandidateRunRecord(
                    model_id=cand.model_id,
                    revision_sha=cand.revision_sha,
                    status="error",
                    error=str(exc),
                )
            )
        finally:
            if tmp_meta_path is not None and tmp_meta_path.exists():
                try:
                    tmp_meta_path.unlink()
                except OSError:
                    pass

    # 3. GitHub 幂等去重与提案提交（或 --dry-run 本地预览）
    proposals: List[ProposalOutcome] = []
    if proposal_candidates:
        gh_client = github_client if github_client is not None else GhCliIssueClient()
        existing_issues = None
        github_query_error: Optional[str] = None
        should_query_github = (not dry_run) or check_github_in_dry_run
        if should_query_github:
            try:
                existing_issues = list(gh_client.list_radar_issues(repo))
            except Exception as exc:  # noqa: BLE001
                github_query_error = str(exc)
                errors.append(f"查询仓库 {repo} 历史雷达提案失败: {exc}")

        for (
            mid,
            rev,
            trig,
            bench_dict,
            cand_dict,
            base_dict,
            eff_snap,
            archive_md,
        ) in proposal_candidates:
            dec = (
                cand_dict.get("decision") if isinstance(cand_dict.get("decision"), Mapping) else {}
            )
            verdict = str(dec.get("verdict") or "needs_manual_review")
            base_name = (
                str(base_dict.get("model_id"))
                if isinstance(base_dict, Mapping) and base_dict.get("model_id")
                else eff_baseline_model
            )

            prev_wontfix: Optional[int] = None
            dedup = None
            if existing_issues is not None:
                dedup = check_github_proposal_dedup(
                    existing_issues,
                    model_id=mid,
                    revision_sha=rev,
                    hardware_profile=hw_prof,
                )
                prev_wontfix = dedup.previous_wontfix_issue

            title = render_proposal_issue_title(
                hardware_profile=hw_prof,
                baseline_model=base_name,
                candidate_model=mid,
                trigger_kind=trig,
            )
            body = render_proposal_issue_body(
                bench_payload=bench_dict,
                candidate_dict=cand_dict,
                baseline_dict=base_dict,
                snapshot_hash=eff_snap,
                trigger_kind=trig,
                previous_wontfix_issue=prev_wontfix,
                archive_report_path=archive_md,
            )

            preview_path = resolved_archive_dir / f"proposal_{_safe_filename_slug(mid)}.md"
            _atomic_write_text(preview_path, f"# {title}\n\n{body}")

            if github_query_error is not None:
                proposals.append(
                    ProposalOutcome(
                        model_id=mid,
                        revision_sha=rev,
                        hardware_profile=hw_prof,
                        verdict=verdict,
                        trigger_kind=trig,
                        action="error",
                        reason=f"无法完成幂等去重查询，已取消创建防刷屏: {github_query_error}",
                        title=title,
                        body=body,
                        preview_path=str(preview_path),
                    )
                )
                continue

            if dedup is not None and dedup.action != "create":
                wontfix_synced = False
                if dedup.sync_wontfix_to_ledger and should_write_ledger:
                    update_ledger(
                        resolved_ledger_path,
                        lambda cur, m=mid, r=rev, n=dedup.existing_issue_number: record_human_decision(
                            cur,
                            model_id=m,
                            revision_sha=r,
                            decision="wontfix",
                            hardware_profile=hw_prof,
                            reason=f"同步自已关闭的 wontfix 提案 #{n}",
                            issue_number=n,
                            decided_by="github-sync",
                        ),
                    )
                    wontfix_synced = True
                if (
                    dedup.existing_issue_number is not None
                    and should_write_ledger
                    and not dedup.sync_wontfix_to_ledger
                ):
                    update_ledger(
                        resolved_ledger_path,
                        lambda cur, bp=bench_dict, n=dedup.existing_issue_number, u=dedup.existing_issue_url, rp=archive_md: record_bench_report_into_ledger(
                            cur,
                            bp,
                            issue_number=n,
                            issue_url=u,
                            report_path=rp,
                            include_baseline=False,
                        ),
                    )
                proposals.append(
                    ProposalOutcome(
                        model_id=mid,
                        revision_sha=rev,
                        hardware_profile=hw_prof,
                        verdict=verdict,
                        trigger_kind=trig,
                        action=dedup.action,
                        reason=dedup.reason,
                        title=title,
                        body=body,
                        preview_path=str(preview_path),
                        issue_number=dedup.existing_issue_number,
                        issue_url=dedup.existing_issue_url,
                        wontfix_synced=wontfix_synced,
                    )
                )
                continue

            if dry_run:
                proposals.append(
                    ProposalOutcome(
                        model_id=mid,
                        revision_sha=rev,
                        hardware_profile=hw_prof,
                        verdict=verdict,
                        trigger_kind=trig,
                        action="dry_run_preview",
                        reason="dry-run 模式：已在本地生成完整提案预览，未向 GitHub 创建 Issue",
                        title=title,
                        body=body,
                        preview_path=str(preview_path),
                    )
                )
                continue

            # 正式提交 GitHub Issue 并回写账本
            try:
                created = gh_client.create_issue(
                    repo,
                    title=title,
                    body=body,
                    labels=tuple(labels),
                )
                if created.warnings:
                    warnings.extend(created.warnings)
                if should_write_ledger:
                    update_ledger(
                        resolved_ledger_path,
                        lambda cur, bp=bench_dict, n=created.number, u=created.url, rp=archive_md: record_bench_report_into_ledger(
                            cur,
                            bp,
                            issue_number=n,
                            issue_url=u,
                            report_path=rp,
                            include_baseline=False,
                        ),
                    )
                proposals.append(
                    ProposalOutcome(
                        model_id=mid,
                        revision_sha=rev,
                        hardware_profile=hw_prof,
                        verdict=verdict,
                        trigger_kind=trig,
                        action="created",
                        reason=f"已创建 GitHub 提案 Issue: {created.url}",
                        title=title,
                        body=body,
                        preview_path=str(preview_path),
                        issue_number=created.number,
                        issue_url=created.url,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                err_msg = f"为 {mid} 创建 GitHub 提案 Issue 失败: {exc}"
                errors.append(err_msg)
                proposals.append(
                    ProposalOutcome(
                        model_id=mid,
                        revision_sha=rev,
                        hardware_profile=hw_prof,
                        verdict=verdict,
                        trigger_kind=trig,
                        action="error",
                        reason=err_msg,
                        title=title,
                        body=body,
                        preview_path=str(preview_path),
                    )
                )

    partial_failure = len(errors) > 0
    all_eval_failed = bool(evaluated_records) and all(
        r.status in _EXECUTION_FAILURE_STATUSES for r in evaluated_records
    )
    if all_eval_failed:
        status = "failed"
        exit_code = 1
    elif partial_failure:
        status = "completed_with_errors"
        exit_code = 1 if fail_on_partial_error else 0
    else:
        status = "completed"
        exit_code = 0

    report = RadarRunReport(
        generated_at=generated_at,
        status=status,
        hardware_profile=hw_prof,
        baseline_model=eff_baseline_model,
        snapshot_hash=discover_report.snapshot_hash,
        eval_schema_version=discover_report.eval_schema_version,
        repo=repo,
        dry_run=dry_run,
        ledger_path=str(resolved_ledger_path),
        archive_dir=str(resolved_archive_dir),
        discover_summary=discover_dict["summary"],
        evaluated=tuple(evaluated_records),
        proposals=tuple(proposals),
        errors=tuple(errors),
        warnings=tuple(dict.fromkeys(warnings)),
        partial_failure=partial_failure,
        exit_code=exit_code,
    )
    _atomic_write_text(
        resolved_archive_dir / "radar_run_summary.json",
        json.dumps(radar_run_report_to_dict(report), ensure_ascii=False, indent=2) + "\n",
    )
    _atomic_write_text(
        resolved_archive_dir / "radar_run_summary.md",
        format_radar_run_markdown(report),
    )
    return report


def radar_run_report_to_dict(report: RadarRunReport) -> Dict[str, Any]:
    """将 RadarRunReport 序列化为符合 #502 契约的 JSON 字典（纯函数）。"""
    payload: Dict[str, Any] = {
        "success": report.exit_code == 0,
        "schema_version": report.schema_version,
        "eval_schema_version": report.eval_schema_version,
        "generated_at": report.generated_at,
        "status": report.status,
        "exit_code": report.exit_code,
        "partial_failure": report.partial_failure,
        "hardware_profile": report.hardware_profile,
        "baseline_model": report.baseline_model,
        "snapshot_hash": report.snapshot_hash,
        "repo": report.repo,
        "dry_run": report.dry_run,
        "ledger_path": report.ledger_path,
        "archive_dir": report.archive_dir,
        "discover_summary": dict(report.discover_summary),
        "evaluated": [r.to_dict() for r in report.evaluated],
        "proposals": [p.to_dict() for p in report.proposals],
        "errors": list(report.errors),
        "warnings": list(report.warnings),
    }
    if report.exit_code != 0:
        payload["error"] = (
            "; ".join(report.errors)
            if report.errors
            else f"radar-run 失败 (status={report.status}, exit_code={report.exit_code})"
        )
    return payload


def format_radar_run_markdown(report: RadarRunReport) -> str:
    """将月度巡检编排结果渲染为人类可读的 Markdown 汇总报告（纯函数）。"""
    lines: List[str] = [
        "# JFox 月度模型巡检报告（`jfox eval radar-run`）",
        "",
        f"- **运行状态**：`{report.status}`（exit_code=`{report.exit_code}`，dry_run=`{report.dry_run}`）",
        f"- **硬件档位 / 基线模型**：`{report.hardware_profile}` / `{report.baseline_model or 'external'}`",
        f"- **快照哈希 / 目标仓库**：`{report.snapshot_hash}` / `{report.repo}`",
        f"- **历史账本 / 报告归档**：`{report.ledger_path}` / `{report.archive_dir}`",
        f"- **发现统计**：共 `{report.discover_summary.get('discovered_total', 0)}` 个 → "
        f"待测 `{report.discover_summary.get('candidates_count', 0)}`、"
        f"跳过 `{report.discover_summary.get('skipped_count', 0)}`、"
        f"过滤 `{report.discover_summary.get('filtered_count', 0)}`",
    ]

    if report.warnings:
        lines.append("")
        for warn in report.warnings:
            lines.append(f"> ⚠ {warn}")

    lines.extend(["", "## 1. 候选实测结果", ""])
    if not report.evaluated:
        lines.append("_本轮无新增待测候选，已静默完成巡检。_")
    else:
        lines.extend(
            [
                "| 模型 | Revision | 状态 | Verdict | 账本已写 | 报告 |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for rec in report.evaluated:
            lines.append(
                f"| `{rec.model_id}` | `{rec.revision_sha[:12]}` | `{rec.status}` "
                f"| `{rec.verdict or '-'}` | {'是' if rec.ledger_recorded else '否'} "
                f"| `{rec.bench_md_path or rec.error or '-'}` |"
            )

    lines.extend(["", "## 2. 升级/复核提案处置", ""])
    if not report.proposals:
        lines.append("_本轮无满足提案门槛的候选模型。_")
    else:
        lines.extend(
            [
                "| 模型 | Revision | 触发类型 | 动作 | Issue | 说明 |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for prop in report.proposals:
            issue_cell = (
                f"#{prop.issue_number}"
                if prop.issue_number is not None
                else (prop.issue_url or "-")
            )
            lines.append(
                f"| `{prop.model_id}` | `{prop.revision_sha[:12]}` | `{prop.trigger_kind}` "
                f"| `{prop.action}` | {issue_cell} | {prop.reason} |"
            )

    if report.errors:
        lines.extend(["", "## 3. 错误明细", ""])
        for err in report.errors:
            lines.append(f"- {err}")

    return "\n".join(lines).rstrip() + "\n"


__all__ = [
    "BenchFn",
    "CandidateRunRecord",
    "DEFAULT_ARCHIVE_ROOT",
    "DEFAULT_PROPOSAL_LABELS",
    "DEFAULT_PROPOSAL_REPO",
    "DiscoverFn",
    "ProposalOutcome",
    "RadarRunReport",
    "default_baseline_model_for_profile",
    "format_radar_run_markdown",
    "radar_run_report_to_dict",
    "run_radar_monthly",
]
