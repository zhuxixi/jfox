"""模型雷达升级提案渲染、隐藏 metadata 解析与 GitHub Issue 幂等去重（#721 / Epic #723）。

顶层严格零重依赖（仅标准库）：
- 纯函数解析/渲染隐藏 HTML metadata 标记 `<!-- jfox-model-radar-meta: {...} -->`；
- 纯函数实现高潜提案资格筛选与四路 GitHub Issue 幂等去重（Open / wontfix / 同 rev 已关 / 新 rev 重触发）；
- 纯函数渲染包含完整四维指标、5 分层对比、BM25 盲区挽回、资源耗时、`#714` 阈值迁移提示
  与默认模型代码修改清单的决策证据包正文；
- 受控 `GhCliIssueClient` 通过 `subprocess.run(argv, shell=False)` 交互 `gh`，正文走 stdin，
  支持注入内存桩实现秒级全离线单元测试；严守人机红线（不改默认模型代码、不发 PR）。
"""

from __future__ import annotations

import json
import platform
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Mapping, Optional, Protocol, Sequence, Tuple

from .bench_gate import CORE_ANSWERABLE_STRATA
from .bench_models import EVAL_BENCH_SCHEMA_VERSION, HardwareProfileName
from .radar_models import normalize_revision_sha

RADAR_META_PREFIX = "jfox-model-radar-meta"
RADAR_META_SCHEMA_VERSION = 1

_RADAR_META_RE = re.compile(
    r"<!--\s*jfox-model-radar-meta:\s*(\{.*?\})\s*-->",
    flags=re.DOTALL,
)

ProposalTriggerKind = Literal["recommend_switch", "high_potential_manual_review"]
DedupAction = Literal[
    "create",
    "skip_open_issue",
    "skip_wontfix",
    "skip_closed_same_revision",
]

# 人工采纳后需检查/更新默认值的精确代码文件清单（机器绝不自动修改）
DEFAULT_MODEL_CODE_FILES: Mapping[HardwareProfileName, Tuple[Tuple[str, str], ...]] = {
    "gpu": (
        ("jfox/embedding_backend.py", "更新 `_GPU_DEFAULT_MODEL` 默认模型常量"),
        ("jfox/model_adapter.py", "确认或补充 `BUILTIN_MODEL_PROFILES` 模型适配画像"),
        ("jfox/eval/bench_gate.py", "确认或补充 `BUILTIN_MODEL_LICENSES` 开源许可映射"),
        ("jfox/eval/bench_resources.py", "同步 `_DEFAULT_PROTECTED_MODELS` 防止缓存清理误删"),
        ("jfox/similarity.py", "如维度或余弦分位发生漂移，按 `#714` 校准默认相似度分位阈值"),
    ),
    "cpu_8c": (
        ("jfox/embedding_backend.py", "更新 `_CPU_DEFAULT_MODEL` 默认模型常量"),
        ("jfox/model_adapter.py", "确认或补充 `BUILTIN_MODEL_PROFILES` 模型适配画像"),
        ("jfox/eval/bench_gate.py", "确认或补充 `BUILTIN_MODEL_LICENSES` 开源许可映射"),
        ("jfox/eval/bench_resources.py", "同步 `_DEFAULT_PROTECTED_MODELS` 防止缓存清理误删"),
        ("jfox/similarity.py", "如维度或余弦分位发生漂移，按 `#714` 校准默认相似度分位阈值"),
    ),
    "cpu_4c": (
        ("jfox/embedding_backend.py", "更新 `_CPU_DEFAULT_MODEL` 默认模型常量"),
        ("jfox/model_adapter.py", "确认或补充 `BUILTIN_MODEL_PROFILES` 模型适配画像"),
        ("jfox/eval/bench_gate.py", "确认或补充 `BUILTIN_MODEL_LICENSES` 开源许可映射"),
        ("jfox/eval/bench_resources.py", "同步 `_DEFAULT_PROTECTED_MODELS` 防止缓存清理误删"),
        ("jfox/similarity.py", "如维度或余弦分位发生漂移，按 `#714` 校准默认相似度分位阈值"),
    ),
}


@dataclass(frozen=True)
class ExistingProposalIssue:
    """仓库中已存在的模型雷达提案 Issue 摘要。"""

    number: int
    title: str
    state: str
    url: Optional[str] = None
    labels: Tuple[str, ...] = ()
    body: str = ""
    meta: Optional[Mapping[str, Any]] = None


@dataclass(frozen=True)
class CreatedIssueRef:
    """成功创建的 GitHub Issue 引用。"""

    number: Optional[int]
    url: str
    warnings: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ProposalDedupResult:
    """GitHub 仓库幂等去重判定结果。"""

    action: DedupAction
    reason: str
    existing_issue_number: Optional[int] = None
    existing_issue_url: Optional[str] = None
    sync_wontfix_to_ledger: bool = False
    previous_wontfix_issue: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action": self.action,
            "reason": self.reason,
            "existing_issue_number": self.existing_issue_number,
            "existing_issue_url": self.existing_issue_url,
            "sync_wontfix_to_ledger": self.sync_wontfix_to_ledger,
            "previous_wontfix_issue": self.previous_wontfix_issue,
        }


class GitHubIssueClient(Protocol):
    """GitHub Issue 查询与创建接口（供离线单元测试注入内存桩）。"""

    def list_radar_issues(self, repo: str) -> Sequence[ExistingProposalIssue]:
        """列出仓库中携带 jfox-model-radar-meta 标记的 Open/Closed Issue。"""

    def create_issue(
        self,
        repo: str,
        *,
        title: str,
        body: str,
        labels: Sequence[str] = (),
    ) -> CreatedIssueRef:
        """在目标仓库创建新提案 Issue。"""


class GhCliIssueClient:
    """基于 `gh` CLI 的受控 GitHub Issue 客户端（严禁 shell=True）。"""

    def __init__(self, *, timeout_seconds: float = 60.0) -> None:
        self.timeout_seconds = timeout_seconds
        self._repo_labels_cache: Dict[str, Optional[set[str]]] = {}

    def _list_repo_labels(self, repo: str) -> Optional[set[str]]:
        if repo in self._repo_labels_cache:
            return self._repo_labels_cache[repo]
        cmd = [
            "gh",
            "label",
            "list",
            "--repo",
            repo,
            "--limit",
            "200",
            "--json",
            "name",
        ]
        try:
            proc = subprocess.run(
                cmd,
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=self.timeout_seconds,
                check=False,
            )
        except Exception:  # noqa: BLE001
            self._repo_labels_cache[repo] = None
            return None
        if proc.returncode != 0:
            self._repo_labels_cache[repo] = None
            return None
        try:
            raw = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError:
            self._repo_labels_cache[repo] = None
            return None
        if not isinstance(raw, list):
            self._repo_labels_cache[repo] = None
            return None
        names = {
            item["name"].strip().lower()
            for item in raw
            if isinstance(item, Mapping)
            and isinstance(item.get("name"), str)
            and item["name"].strip()
        }
        self._repo_labels_cache[repo] = names
        return names

    def list_radar_issues(self, repo: str) -> List[ExistingProposalIssue]:
        cmd = [
            "gh",
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            "all",
            "--search",
            f"{RADAR_META_PREFIX} in:body",
            "--limit",
            "200",
            "--json",
            "number,title,state,labels,body,url",
        ]
        proc = subprocess.run(
            cmd,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=self.timeout_seconds,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"gh issue list 失败 (rc={proc.returncode}): {err}")
        try:
            items = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"gh issue list 返回非合法 JSON: {exc}") from exc
        if not isinstance(items, list):
            raise RuntimeError("gh issue list 返回顶层非列表")

        out: List[ExistingProposalIssue] = []
        for raw in items:
            if not isinstance(raw, Mapping):
                continue
            num = raw.get("number")
            if not isinstance(num, int) or isinstance(num, bool):
                continue
            raw_labels = raw.get("labels") or []
            labels: List[str] = []
            if isinstance(raw_labels, list):
                for lb in raw_labels:
                    if isinstance(lb, Mapping) and isinstance(lb.get("name"), str):
                        labels.append(lb["name"].strip())
                    elif isinstance(lb, str) and lb.strip():
                        labels.append(lb.strip())
            body = str(raw.get("body") or "")
            out.append(
                ExistingProposalIssue(
                    number=num,
                    title=str(raw.get("title") or ""),
                    state=str(raw.get("state") or "").upper(),
                    url=str(raw["url"]) if isinstance(raw.get("url"), str) else None,
                    labels=tuple(labels),
                    body=body,
                    meta=parse_radar_meta_comment(body),
                )
            )
        return out

    def create_issue(
        self,
        repo: str,
        *,
        title: str,
        body: str,
        labels: Sequence[str] = (),
    ) -> CreatedIssueRef:
        requested_labels = [lb.strip() for lb in labels if isinstance(lb, str) and lb.strip()]
        effective_labels = list(requested_labels)
        warnings: List[str] = []

        if requested_labels:
            existing_labels = self._list_repo_labels(repo)
            if existing_labels is not None:
                missing = [lb for lb in requested_labels if lb.lower() not in existing_labels]
                if missing:
                    effective_labels = [
                        lb for lb in requested_labels if lb.lower() in existing_labels
                    ]
                    warnings.append(
                        f"仓库 {repo} 缺少标签 {', '.join(missing)}，已自动跳过缺失标签创建提案 Issue"
                    )

        def _invoke(use_labels: Sequence[str]) -> subprocess.CompletedProcess[str]:
            cmd = [
                "gh",
                "issue",
                "create",
                "--repo",
                repo,
                "--title",
                title,
                "--body-file",
                "-",
            ]
            for lb in use_labels:
                cmd.extend(["--label", lb])
            return subprocess.run(
                cmd,
                input=body,
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=self.timeout_seconds,
                check=False,
            )

        proc = _invoke(effective_labels)
        if proc.returncode != 0 and effective_labels:
            err_low = (proc.stderr or proc.stdout or "").lower()
            if "label" in err_low and "not found" in err_low:
                warnings.append(
                    f"仓库 {repo} 无法附加标签 {', '.join(effective_labels)}，已自动回退无标签创建提案 Issue"
                )
                proc = _invoke(())

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"gh issue create 失败 (rc={proc.returncode}): {err}")
        url = (proc.stdout or "").strip().splitlines()[-1].strip() if proc.stdout else ""
        num_match = re.search(r"/issues/(\d+)\b", url)
        number = int(num_match.group(1)) if num_match else None
        return CreatedIssueRef(number=number, url=url, warnings=tuple(warnings))


def render_radar_meta_comment(
    *,
    model_id: str,
    revision_sha: str,
    hardware_profile: HardwareProfileName,
    snapshot_hash: str,
    verdict: str,
    eval_schema_version: str = EVAL_BENCH_SCHEMA_VERSION,
) -> str:
    """渲染嵌入提案 Issue 正文末尾的隐藏 HTML metadata 注释（纯函数）。"""
    payload = {
        "schema_version": RADAR_META_SCHEMA_VERSION,
        "model_id": model_id.strip(),
        "revision": normalize_revision_sha(revision_sha),
        "hardware_profile": hardware_profile,
        "snapshot_hash": snapshot_hash.strip() or "default",
        "verdict": verdict,
        "eval_schema_version": eval_schema_version,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(", ", ": "))
    return f"<!-- {RADAR_META_PREFIX}: {encoded} -->"


def parse_radar_meta_comment(body: str) -> Optional[Dict[str, Any]]:
    """从 Issue 正文中提取 `jfox-model-radar-meta` JSON 字典（纯函数）。"""
    if not isinstance(body, str) or RADAR_META_PREFIX not in body:
        return None
    matches = list(_RADAR_META_RE.finditer(body))
    if not matches:
        return None
    # 优先读取末尾标记（与 *-cr-meta 约定一致）
    raw_json = matches[-1].group(1)
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    if not isinstance(parsed.get("model_id"), str) or not parsed["model_id"].strip():
        return None
    return parsed


def should_propose_candidate(
    candidate_dict: Mapping[str, Any],
    *,
    propose_manual_review: bool = True,
) -> Tuple[bool, Optional[ProposalTriggerKind]]:
    """判定单候选实测结果是否应触发 GitHub 升级/复核提案（纯函数）。

    - `recommend_switch`：必然触发升级提案；
    - `needs_manual_review`：仅在 `propose_manual_review=True` 且命中高潜条件
      （高未标注率待补标，或质量已过切换线但因延迟/Auto-Probe/非标准许可转复核；
      排除外部基线漂移或基线缺失引发的环境类告警）时触发人工复核提案；
    - `keep_current` / `incompatible`：绝不触发提案。
    """
    decision = candidate_dict.get("decision")
    if not isinstance(decision, Mapping):
        return False, None
    verdict = str(decision.get("verdict") or "").strip()
    if verdict == "recommend_switch":
        return True, "recommend_switch"
    if verdict != "needs_manual_review" or not propose_manual_review:
        return False, None

    checks = decision.get("checks") if isinstance(decision.get("checks"), Mapping) else {}
    reasons = decision.get("reasons") if isinstance(decision.get("reasons"), list) else []
    reason_blob = " ".join(str(r) for r in reasons).lower()

    # 1. 高未标注率（bench_gate.py Step 3: checks["unjudged_rate_at_10"] / "high_unjudged_rate"）
    unjudged_chk = checks.get("unjudged_rate_at_10")
    if (
        isinstance(unjudged_chk, Mapping) and unjudged_chk.get("passed") is False
    ) or "high_unjudged_rate" in reason_blob:
        return True, "high_potential_manual_review"

    # 2. 排除基线缺失（Step 4: baseline_reference）或外部基线快照漂移（Step 5: baseline_snapshot_drift）
    base_ref_chk = checks.get("baseline_reference")
    if isinstance(base_ref_chk, Mapping) and base_ref_chk.get("passed") is False:
        return False, None
    if (
        "baseline_unavailable_no_comparison" in reason_blob
        or "baseline_snapshot_drift" in reason_blob
    ):
        return False, None

    # 3. 质量闸门已过线（Step 4: checks["quality_gain"]），仅因 Step 5 软复核项降级
    quality_chk = checks.get("quality_gain")
    if isinstance(quality_chk, Mapping) and quality_chk.get("passed") is True:
        return True, "high_potential_manual_review"

    # 4. 兜底匹配 Step 5 明确软复核信号（延迟倍率 > 2.5x / Auto-Probe / 非标准许可）
    lat_chk = checks.get("latency_cost_benefit")
    if isinstance(lat_chk, Mapping) and lat_chk.get("passed") is False:
        return True, "high_potential_manual_review"
    if any(
        marker in reason_blob
        for marker in (
            "latency_ratio_high",
            "auto_probe_requires_review",
            "license_requires_review",
        )
    ):
        return True, "high_potential_manual_review"

    return False, None


def _has_wontfix_label(labels: Sequence[str]) -> bool:
    for lb in labels:
        norm = lb.strip().lower().replace(" ", "").replace("_", "-")
        if norm in ("wontfix", "won'tfix", "wont-fix", "rejected-by-human", "rejected"):
            return True
    return False


def check_github_proposal_dedup(
    existing_issues: Sequence[ExistingProposalIssue],
    *,
    model_id: str,
    revision_sha: str,
    hardware_profile: HardwareProfileName,
) -> ProposalDedupResult:
    """基于仓库 Open/Closed Issue 的隐藏 metadata 执行四路幂等去重（纯函数）。

    规则优先级：
    1. 同 `(model_id, hardware_profile)` 存在 OPEN 提案 → `skip_open_issue`；
    2. 同 `(model_id, hardware_profile, revision_sha)` 曾被贴 `wontfix` 关闭 → `skip_wontfix`
       （同时标记 `sync_wontfix_to_ledger=True` 供回写本地账本）；
    3. 同 `(model_id, hardware_profile, revision_sha)` 已关闭（非 wontfix）→ `skip_closed_same_revision`；
    4. 仅旧 revision 曾被 `wontfix` 关闭且当前为新 revision → `create`（附 `previous_wontfix_issue`）。
    """
    target_model = model_id.strip()
    target_rev = normalize_revision_sha(revision_sha)

    matched_open: Optional[ExistingProposalIssue] = None
    matched_same_rev_wontfix: Optional[ExistingProposalIssue] = None
    matched_same_rev_closed: Optional[ExistingProposalIssue] = None
    matched_prev_rev_wontfix: Optional[ExistingProposalIssue] = None

    for issue in existing_issues:
        meta = (
            issue.meta if isinstance(issue.meta, Mapping) else parse_radar_meta_comment(issue.body)
        )
        if not isinstance(meta, Mapping):
            continue
        meta_model = str(meta.get("model_id") or "").strip()
        meta_hw = str(meta.get("hardware_profile") or "").strip().lower()
        if meta_model != target_model or meta_hw != hardware_profile:
            continue

        meta_rev = normalize_revision_sha(
            meta.get("revision")
            if isinstance(meta.get("revision"), str)
            else (meta.get("revision_sha") if isinstance(meta.get("revision_sha"), str) else None)
        )
        state = issue.state.strip().upper()
        is_wontfix = _has_wontfix_label(issue.labels)

        if state == "OPEN":
            if matched_open is None or issue.number > matched_open.number:
                matched_open = issue
            continue

        if meta_rev == target_rev:
            if is_wontfix:
                if (
                    matched_same_rev_wontfix is None
                    or issue.number > matched_same_rev_wontfix.number
                ):
                    matched_same_rev_wontfix = issue
            else:
                if matched_same_rev_closed is None or issue.number > matched_same_rev_closed.number:
                    matched_same_rev_closed = issue
        elif is_wontfix:
            if matched_prev_rev_wontfix is None or issue.number > matched_prev_rev_wontfix.number:
                matched_prev_rev_wontfix = issue

    if matched_open is not None:
        return ProposalDedupResult(
            action="skip_open_issue",
            reason=(
                f"仓库已存在未关闭提案 #{matched_open.number}"
                f"（model={target_model}, hw={hardware_profile}），跳过重复创建"
            ),
            existing_issue_number=matched_open.number,
            existing_issue_url=matched_open.url,
        )

    if matched_same_rev_wontfix is not None:
        return ProposalDedupResult(
            action="skip_wontfix",
            reason=(
                f"同 revision={target_rev[:12]} 提案 #{matched_same_rev_wontfix.number} "
                "已被人工贴 wontfix 关闭，跳过创建并同步回写本地账本"
            ),
            existing_issue_number=matched_same_rev_wontfix.number,
            existing_issue_url=matched_same_rev_wontfix.url,
            sync_wontfix_to_ledger=True,
        )

    if matched_same_rev_closed is not None:
        return ProposalDedupResult(
            action="skip_closed_same_revision",
            reason=(
                f"同 revision={target_rev[:12]} 提案 #{matched_same_rev_closed.number} "
                "已关闭，避免对同一版本重复提交"
            ),
            existing_issue_number=matched_same_rev_closed.number,
            existing_issue_url=matched_same_rev_closed.url,
        )

    if matched_prev_rev_wontfix is not None:
        return ProposalDedupResult(
            action="create",
            reason=(
                f"检测到新 revision={target_rev[:12]}（此前旧版本提案 "
                f"#{matched_prev_rev_wontfix.number} 为 wontfix），允许重新触发提案"
            ),
            previous_wontfix_issue=matched_prev_rev_wontfix.number,
        )

    return ProposalDedupResult(
        action="create",
        reason="仓库无同模型重复提案，允许创建",
    )


def _fmt_float(val: Any, digits: int = 4, *, pct: bool = False, suffix: str = "") -> str:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return "-"
    if pct:
        return f"{float(val) * 100:.1f}%"
    return f"{float(val):.{digits}f}{suffix}"


def _fmt_delta(cand: Any, base: Any, digits: int = 4) -> str:
    if (
        isinstance(cand, bool)
        or isinstance(base, bool)
        or not isinstance(cand, (int, float))
        or not isinstance(base, (int, float))
    ):
        return "-"
    return f"{float(cand) - float(base):+.{digits}f}"


def _fmt_duration(sec: Any) -> str:
    if isinstance(sec, bool) or not isinstance(sec, (int, float)):
        return "-"
    val = float(sec)
    if val < 60.0:
        return f"{val:.1f}s"
    return f"{val / 60.0:.1f}m"


def render_proposal_issue_title(
    *,
    hardware_profile: HardwareProfileName,
    baseline_model: Optional[str],
    candidate_model: str,
    trigger_kind: ProposalTriggerKind,
) -> str:
    """生成规范化的提案 Issue 标题（纯函数）。"""
    hw_label = "GPU" if hardware_profile == "gpu" else hardware_profile.upper()
    if trigger_kind == "recommend_switch":
        old = baseline_model or "当前默认模型"
        return (
            f"chore(embedding): [Model Radar] 建议将 {hw_label} 默认模型从 "
            f"{old} 升级为 {candidate_model}"
        )
    return (
        f"chore(embedding): [Model Radar] 高潜候选待人工复核/补标："
        f"{candidate_model} ({hw_label})"
    )


def render_proposal_issue_body(
    *,
    bench_payload: Mapping[str, Any],
    candidate_dict: Mapping[str, Any],
    baseline_dict: Optional[Mapping[str, Any]],
    snapshot_hash: str,
    trigger_kind: ProposalTriggerKind,
    previous_wontfix_issue: Optional[int] = None,
    archive_report_path: Optional[str] = None,
    host_info: Optional[str] = None,
) -> str:
    """渲染包含完整四维证据包与隐藏 metadata 标记的 GitHub Issue 正文（纯函数）。"""
    model_id = str(candidate_dict.get("model_id") or "")
    hw_prof: HardwareProfileName = bench_payload.get("hardware_profile", "gpu")
    eval_schema = str(bench_payload.get("eval_schema_version") or EVAL_BENCH_SCHEMA_VERSION)
    generated_at = str(bench_payload.get("generated_at") or "-")
    baseline_model = (
        str(baseline_dict.get("model_id"))
        if isinstance(baseline_dict, Mapping) and baseline_dict.get("model_id")
        else str(bench_payload.get("baseline_model") or "-")
    )

    comp = (
        candidate_dict.get("compliance")
        if isinstance(candidate_dict.get("compliance"), Mapping)
        else {}
    )
    rev = normalize_revision_sha(
        comp.get("revision_sha") if isinstance(comp.get("revision_sha"), str) else None
    )
    decision = (
        candidate_dict.get("decision")
        if isinstance(candidate_dict.get("decision"), Mapping)
        else {}
    )
    verdict = str(decision.get("verdict") or "needs_manual_review")
    reasons = decision.get("reasons") if isinstance(decision.get("reasons"), list) else []

    corpus = bench_payload.get("corpus") if isinstance(bench_payload.get("corpus"), Mapping) else {}
    golden = bench_payload.get("golden") if isinstance(bench_payload.get("golden"), Mapping) else {}

    cand_q = (
        candidate_dict.get("quality") if isinstance(candidate_dict.get("quality"), Mapping) else {}
    )
    base_q = (
        baseline_dict.get("quality")
        if isinstance(baseline_dict, Mapping) and isinstance(baseline_dict.get("quality"), Mapping)
        else {}
    )
    cand_hyb = cand_q.get("hybrid") if isinstance(cand_q.get("hybrid"), Mapping) else {}
    cand_sem = cand_q.get("semantic") if isinstance(cand_q.get("semantic"), Mapping) else {}
    base_hyb = base_q.get("hybrid") if isinstance(base_q.get("hybrid"), Mapping) else {}
    base_sem = base_q.get("semantic") if isinstance(base_q.get("semantic"), Mapping) else {}

    cand_hyb_ov = cand_hyb.get("overall") if isinstance(cand_hyb.get("overall"), Mapping) else {}
    cand_sem_ov = cand_sem.get("overall") if isinstance(cand_sem.get("overall"), Mapping) else {}
    base_hyb_ov = base_hyb.get("overall") if isinstance(base_hyb.get("overall"), Mapping) else {}
    base_sem_ov = base_sem.get("overall") if isinstance(base_sem.get("overall"), Mapping) else {}

    cand_perf = (
        candidate_dict.get("performance")
        if isinstance(candidate_dict.get("performance"), Mapping)
        else {}
    )
    base_perf = (
        baseline_dict.get("performance")
        if isinstance(baseline_dict, Mapping)
        and isinstance(baseline_dict.get("performance"), Mapping)
        else {}
    )
    cand_sim = (
        candidate_dict.get("similarity")
        if isinstance(candidate_dict.get("similarity"), Mapping)
        else {}
    )
    base_sim = (
        baseline_dict.get("similarity")
        if isinstance(baseline_dict, Mapping)
        and isinstance(baseline_dict.get("similarity"), Mapping)
        else {}
    )
    cand_bs = (
        candidate_dict.get("bm25_blindspot")
        if isinstance(candidate_dict.get("bm25_blindspot"), Mapping)
        else {}
    )
    base_bs = (
        baseline_dict.get("bm25_blindspot")
        if isinstance(baseline_dict, Mapping)
        and isinstance(baseline_dict.get("bm25_blindspot"), Mapping)
        else {}
    )

    host_str = host_info or f"{platform.system()} {platform.machine()}"
    summary_action = (
        "候选模型通过全部硬/软切换闸门，建议人工复核后考虑升级默认模型。"
        if trigger_kind == "recommend_switch"
        else "候选模型具有升级潜力，但触发了人工复核/增量补标守卫，请核对未标注率或性价比后再做决策。"
    )

    lines: List[str] = [
        f"## 结论摘要（`{verdict}`）",
        "",
        f"{summary_action}",
        "",
        f"- **候选模型**：`{model_id}`（revision: `{rev}`，协议: `{comp.get('license') or 'unknown'}`）",
        f"- **对照基线**：`{baseline_model}`",
        f"- **硬件档位**：`{hw_prof}`（device=`{comp.get('device') or bench_payload.get('device_requested') or '-'}`）",
    ]
    if previous_wontfix_issue is not None:
        lines.append(
            f"- **新版本重触发**：此前旧 revision 提案 #{previous_wontfix_issue} 曾被标记 `wontfix`，本次因上游发布新 revision 重新评测并触发提案。"
        )
    if reasons:
        lines.append("- **闸门判定理由**：")
        for r in reasons:
            lines.append(f"  - {r}")

    # 1. 测试环境信息
    lines.extend(
        [
            "",
            "## 1. 测试环境与快照信息",
            "",
            "| 项目 | 值 |",
            "| :--- | :--- |",
            f"| 评测时间 (UTC) | `{generated_at}` |",
            f"| 硬件档位 / 请求设备 | `{hw_prof}` / `{bench_payload.get('device_requested') or '-'}` |",
            f"| 实际推理设备 / 精度 | `{comp.get('device') or '-'}` / `{comp.get('dtype') or '-'}` |",
            f"| 宿主环境 / CPU 线程 | `{host_str}` / `{bench_payload.get('cpu_threads') or 'auto'}` |",
            f"| 语料快照 | `{corpus.get('id') or 'custom'}`（`{corpus.get('note_count', '-')}` 篇，sha256=`{str(corpus.get('sha256') or '')[:12]}`） |",
            f"| Golden Set | `{golden.get('query_count', '-')}` 条查询（sha256=`{str(golden.get('sha256') or '')[:12]}`） |",
            f"| 快照哈希 / 评测协议 | `{snapshot_hash}` / `{eval_schema}` |",
            f"| 适配画像 / 指纹 | `{comp.get('profile_source') or '-'}` / `{comp.get('adapter_fingerprint') or '-'}`（max_seq_length=`{comp.get('max_seq_length') or '-'}`） |",
        ]
    )
    if archive_report_path:
        lines.append(f"| 本地归档报告 | `{archive_report_path}` |")

    # 2. 检索质量对比（整体 + 5 分层 + BM25 盲区）
    lines.extend(
        [
            "",
            "## 2. 检索质量对比（纯向量 Semantic + 混合 Hybrid）",
            "",
            "### 2.1 整体指标与未标注率",
            "",
            "| 模式与指标 | 基线 (`" + baseline_model + "`) | 候选 (`" + model_id + "`) | Delta |",
            "| :--- | ---: | ---: | ---: |",
            f"| Hybrid NDCG@10 | {_fmt_float(base_hyb_ov.get('ndcg_at_10'))} | {_fmt_float(cand_hyb_ov.get('ndcg_at_10'))} | {_fmt_delta(cand_hyb_ov.get('ndcg_at_10'), base_hyb_ov.get('ndcg_at_10'))} |",
            f"| Hybrid Recall@5 | {_fmt_float(base_hyb_ov.get('recall_at_5'))} | {_fmt_float(cand_hyb_ov.get('recall_at_5'))} | {_fmt_delta(cand_hyb_ov.get('recall_at_5'), base_hyb_ov.get('recall_at_5'))} |",
            f"| Hybrid Recall@10 | {_fmt_float(base_hyb_ov.get('recall_at_10'))} | {_fmt_float(cand_hyb_ov.get('recall_at_10'))} | {_fmt_delta(cand_hyb_ov.get('recall_at_10'), base_hyb_ov.get('recall_at_10'))} |",
            f"| Hybrid MRR | {_fmt_float(base_hyb_ov.get('mrr'))} | {_fmt_float(cand_hyb_ov.get('mrr'))} | {_fmt_delta(cand_hyb_ov.get('mrr'), base_hyb_ov.get('mrr'))} |",
            f"| Semantic NDCG@10 | {_fmt_float(base_sem_ov.get('ndcg_at_10'))} | {_fmt_float(cand_sem_ov.get('ndcg_at_10'))} | {_fmt_delta(cand_sem_ov.get('ndcg_at_10'), base_sem_ov.get('ndcg_at_10'))} |",
            f"| Semantic Recall@10 | {_fmt_float(base_sem_ov.get('recall_at_10'))} | {_fmt_float(cand_sem_ov.get('recall_at_10'))} | {_fmt_delta(cand_sem_ov.get('recall_at_10'), base_sem_ov.get('recall_at_10'))} |",
            f"| 未标注率@10 (Hybrid) | {_fmt_float(base_hyb_ov.get('unjudged_rate_at_10'), pct=True)} | {_fmt_float(cand_hyb_ov.get('unjudged_rate_at_10'), pct=True)} | - |",
            f"| 未标注率@10 (Semantic) | {_fmt_float(base_sem_ov.get('unjudged_rate_at_10'), pct=True)} | {_fmt_float(cand_sem_ov.get('unjudged_rate_at_10'), pct=True)} | - |",
            f"| BM25 盲区 Hybrid NDCG@10 (`n={cand_bs.get('query_count', 0)}`) | {_fmt_float(base_bs.get('hybrid_ndcg_at_10'))} | {_fmt_float(cand_bs.get('hybrid_ndcg_at_10'))} | {_fmt_delta(cand_bs.get('hybrid_ndcg_at_10'), base_bs.get('hybrid_ndcg_at_10'))} |",
        ]
    )

    # 2.2 五类查询分层对比
    cand_hyb_bt = cand_hyb.get("by_type") if isinstance(cand_hyb.get("by_type"), Mapping) else {}
    base_hyb_bt = base_hyb.get("by_type") if isinstance(base_hyb.get("by_type"), Mapping) else {}
    cand_sem_bt = cand_sem.get("by_type") if isinstance(cand_sem.get("by_type"), Mapping) else {}
    base_sem_bt = base_sem.get("by_type") if isinstance(base_sem.get("by_type"), Mapping) else {}
    cand_na = (
        cand_sem.get("no_answer_stats")
        if isinstance(cand_sem.get("no_answer_stats"), Mapping)
        else {}
    )
    base_na = (
        base_sem.get("no_answer_stats")
        if isinstance(base_sem.get("no_answer_stats"), Mapping)
        else {}
    )

    lines.extend(
        [
            "",
            "### 2.2 五类查询分层指标对比",
            "",
            "| 查询分层 | 基线 Hybrid | 候选 Hybrid | Hybrid Delta | 基线 Semantic | 候选 Semantic |",
            "| :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for stratum in CORE_ANSWERABLE_STRATA:
        bh = base_hyb_bt.get(stratum) if isinstance(base_hyb_bt.get(stratum), Mapping) else {}
        ch = cand_hyb_bt.get(stratum) if isinstance(cand_hyb_bt.get(stratum), Mapping) else {}
        bs = base_sem_bt.get(stratum) if isinstance(base_sem_bt.get(stratum), Mapping) else {}
        cs = cand_sem_bt.get(stratum) if isinstance(cand_sem_bt.get(stratum), Mapping) else {}
        lines.append(
            f"| `{stratum}` | {_fmt_float(bh.get('ndcg_at_10'))} | {_fmt_float(ch.get('ndcg_at_10'))} "
            f"| {_fmt_delta(ch.get('ndcg_at_10'), bh.get('ndcg_at_10'))} "
            f"| {_fmt_float(bs.get('ndcg_at_10'))} | {_fmt_float(cs.get('ndcg_at_10'))} |"
        )
    lines.append(
        f"| `no_answer` (误报率) | - | - | - "
        f"| {_fmt_float(base_na.get('false_positive_rate'), pct=True)} "
        f"| {_fmt_float(cand_na.get('false_positive_rate'), pct=True)} |"
    )

    # 3. 硬件与资源耗时
    lines.extend(
        [
            "",
            "## 3. 硬件与资源耗时数据",
            "",
            "| 指标 | 基线 | 候选 |",
            "| :--- | ---: | ---: |",
            f"| 冷启动耗时 | {_fmt_duration(base_perf.get('cold_start_seconds'))} | {_fmt_duration(cand_perf.get('cold_start_seconds'))} |",
            f"| 短查询延迟 P50 | {_fmt_float(base_perf.get('query_latency_p50_ms'), 1, suffix='ms')} | {_fmt_float(cand_perf.get('query_latency_p50_ms'), 1, suffix='ms')} |",
            f"| 短查询延迟 P95 | {_fmt_float(base_perf.get('query_latency_p95_ms'), 1, suffix='ms')} | {_fmt_float(cand_perf.get('query_latency_p95_ms'), 1, suffix='ms')} |",
            f"| 4,000 篇预计重建耗时 | {_fmt_duration(base_perf.get('est_rebuild_4000_seconds'))} | {_fmt_duration(cand_perf.get('est_rebuild_4000_seconds'))} |",
            f"| 峰值 RSS 内存 | {_fmt_float(base_perf.get('peak_rss_mb'), 0, suffix='MB')} | {_fmt_float(cand_perf.get('peak_rss_mb'), 0, suffix='MB')} |",
            f"| 峰值 GPU VRAM | {_fmt_float(base_perf.get('peak_vram_mb'), 0, suffix='MB')} | {_fmt_float(cand_perf.get('peak_vram_mb'), 0, suffix='MB')} |",
        ]
    )

    # 4. 相似度分位分布与 #714 阈值迁移提示
    cal_note = (
        cand_sim.get("calibration_note")
        or "未检测到显著分位偏移；切换前仍建议实测 `jfox similarity stats` 复核。"
    )
    lines.extend(
        [
            "",
            "## 4. 余弦相似度分位变化与 `#714` 阈值迁移提示",
            "",
            "| 模型 | 维度 | p50 | p75 | p90 | p95 | p99 | 默认 pass_below |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            f"| 基线 (`{baseline_model}`) | {base_sim.get('dimension') or '-'} | {_fmt_float(base_sim.get('p50'), 3)} | {_fmt_float(base_sim.get('p75'), 3)} | {_fmt_float(base_sim.get('p90'), 3)} | {_fmt_float(base_sim.get('p95'), 3)} | {_fmt_float(base_sim.get('p99'), 3)} | {base_sim.get('default_pass_below') if base_sim.get('default_pass_below') is not None else '-'} |",
            f"| 候选 (`{model_id}`) | {cand_sim.get('dimension') or '-'} | {_fmt_float(cand_sim.get('p50'), 3)} | {_fmt_float(cand_sim.get('p75'), 3)} | {_fmt_float(cand_sim.get('p90'), 3)} | {_fmt_float(cand_sim.get('p95'), 3)} | {_fmt_float(cand_sim.get('p99'), 3)} | {cand_sim.get('default_pass_below') if cand_sim.get('default_pass_below') is not None else '-'} |",
            "",
            f"- **迁移提示（关联 `#714`）**：{cal_note}",
        ]
    )

    # 5. 人工采纳后需修改默认值的代码清单 + 人机边界红线
    code_files = DEFAULT_MODEL_CODE_FILES.get(hw_prof, DEFAULT_MODEL_CODE_FILES["gpu"])
    lines.extend(
        [
            "",
            "## 5. 若人工拍板采纳：默认值修改代码清单",
            "",
        ]
    )
    for rel_path, desc in code_files:
        lines.append(f"- `{rel_path}`：{desc}")
    lines.extend(
        [
            "",
            "> **人机边界声明**：本 Issue 仅由模型雷达自动巡检提交决策证据包，**未修改任何默认模型代码、未创建 PR、未改动线上知识库索引**。如确认不采纳当前版本，请贴 `wontfix` 标签并关闭本 Issue，下月巡检将自动跳过同 revision（待上游发布新 revision 后再重新评估）。",
            "",
            render_radar_meta_comment(
                model_id=model_id,
                revision_sha=rev,
                hardware_profile=hw_prof,
                snapshot_hash=snapshot_hash,
                verdict=verdict,
                eval_schema_version=eval_schema,
            ),
        ]
    )

    return "\n".join(lines).rstrip() + "\n"


__all__ = [
    "CreatedIssueRef",
    "DEFAULT_MODEL_CODE_FILES",
    "DedupAction",
    "ExistingProposalIssue",
    "GhCliIssueClient",
    "GitHubIssueClient",
    "ProposalDedupResult",
    "ProposalTriggerKind",
    "RADAR_META_PREFIX",
    "RADAR_META_SCHEMA_VERSION",
    "check_github_proposal_dedup",
    "parse_radar_meta_comment",
    "render_proposal_issue_body",
    "render_proposal_issue_title",
    "render_radar_meta_comment",
    "should_propose_candidate",
]
