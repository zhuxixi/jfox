"""检索评测报告 JSON 序列化与 Markdown 分层渲染（纯函数，#452 / #719）。"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from .metrics import EvalSummary
from .runner import EvalReport


def _fmt_float(val: Optional[float], *, pct: bool = False) -> str:
    if val is None:
        return "-"
    if pct:
        return f"{val * 100:.1f}%"
    return f"{val:.4f}"


def _fmt_delta(entry: Optional[Mapping[str, Any]], *, pct: bool = False) -> str:
    if not isinstance(entry, Mapping):
        return "-"
    delta = entry.get("delta")
    if delta is None:
        return "-"
    if pct:
        return f"{delta * 100:+.1f}pp"
    rel = entry.get("rel_pct")
    if isinstance(rel, (int, float)):
        return f"{delta:+.4f} ({rel:+.1f}%)"
    return f"{delta:+.4f}"


def report_to_dict(
    report: EvalReport,
    *,
    comparison: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """将 EvalReport 序列化为稳定 JSON 契约字典（兼容单模式与 all 多模式）。"""
    primary = report.primary_summary
    payload: Dict[str, Any] = {
        "schema_version": 1,
        "mode": report.mode,
        "top_k": report.top_k,
        "rrf_k": report.rrf_k,
        "distance_threshold": report.distance_threshold,
        "generated_at": report.generated_at,
        "corpus": {
            "id": report.corpus_id,
            "sha256": report.corpus_sha256,
            "note_count": report.corpus_note_count,
        },
        "golden": {
            "sha256": report.golden_sha256,
            "query_count": report.golden_query_count,
        },
        "runtime": {
            "model": report.runtime_model,
            "adapter_fingerprint": report.runtime_fingerprint,
            "dimension": report.runtime_dimension,
            "source": report.runtime_source,
        },
        "warnings": list(report.warnings),
        "overall": primary.overall.to_dict(),
        "by_type": {k: v.to_dict() for k, v in primary.by_type.items()},
        "no_answer_stats": primary.no_answer_stats.to_dict(),
        "modes": {m: s.to_dict() for m, s in report.modes.items()},
    }
    if report.extra_meta:
        payload["extra_meta"] = dict(report.extra_meta)
    if comparison is not None:
        payload["baseline_comparison"] = dict(comparison)
    return payload


def _render_mode_section(
    mode_name: str,
    summary: EvalSummary,
    *,
    mode_diff: Optional[Mapping[str, Any]] = None,
) -> List[str]:
    lines: List[str] = [f"## 模式：`{mode_name}`", ""]
    ov = summary.overall
    ov_diff = mode_diff.get("overall") if isinstance(mode_diff, Mapping) else None

    if ov_diff:
        lines.append(
            "| 切片 | 查询数 | NDCG@10 (Δ) | Recall@5 (Δ) | Recall@10 (Δ) | MRR (Δ) | 唯一笔记@10 | 未标注率@10 |"
        )
        lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        lines.append(
            f"| **overall** | {ov.query_count} ({ov.answerable_count} 可答) "
            f"| {_fmt_float(ov.ndcg_at_10)} ({_fmt_delta(ov_diff.get('ndcg_at_10'))}) "
            f"| {_fmt_float(ov.recall_at_5)} ({_fmt_delta(ov_diff.get('recall_at_5'))}) "
            f"| {_fmt_float(ov.recall_at_10)} ({_fmt_delta(ov_diff.get('recall_at_10'))}) "
            f"| {_fmt_float(ov.mrr)} ({_fmt_delta(ov_diff.get('mrr'))}) "
            f"| {ov.unique_notes_at_10:.2f} "
            f"| {_fmt_float(ov.unjudged_rate_at_10, pct=True)} |"
        )
    else:
        lines.append(
            "| 切片 | 查询数 | NDCG@10 | Recall@5 | Recall@10 | MRR | 唯一笔记@10 | 未标注率@10 |"
        )
        lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        lines.append(
            f"| **overall** | {ov.query_count} ({ov.answerable_count} 可答) "
            f"| {_fmt_float(ov.ndcg_at_10)} "
            f"| {_fmt_float(ov.recall_at_5)} "
            f"| {_fmt_float(ov.recall_at_10)} "
            f"| {_fmt_float(ov.mrr)} "
            f"| {ov.unique_notes_at_10:.2f} "
            f"| {_fmt_float(ov.unjudged_rate_at_10, pct=True)} |"
        )

    by_type_diff = mode_diff.get("by_type") if isinstance(mode_diff, Mapping) else None
    for q_type, st in summary.by_type.items():
        st_diff = by_type_diff.get(q_type) if isinstance(by_type_diff, Mapping) else None
        if ov_diff and isinstance(st_diff, Mapping):
            lines.append(
                f"| `{q_type}` | {st.query_count} "
                f"| {_fmt_float(st.ndcg_at_10)} ({_fmt_delta(st_diff.get('ndcg_at_10'))}) "
                f"| {_fmt_float(st.recall_at_5)} ({_fmt_delta(st_diff.get('recall_at_5'))}) "
                f"| {_fmt_float(st.recall_at_10)} ({_fmt_delta(st_diff.get('recall_at_10'))}) "
                f"| {_fmt_float(st.mrr)} ({_fmt_delta(st_diff.get('mrr'))}) "
                f"| {st.unique_notes_at_10:.2f} "
                f"| {_fmt_float(st.unjudged_rate_at_10, pct=True)} |"
            )
        else:
            lines.append(
                f"| `{q_type}` | {st.query_count} "
                f"| {_fmt_float(st.ndcg_at_10)} "
                f"| {_fmt_float(st.recall_at_5)} "
                f"| {_fmt_float(st.recall_at_10)} "
                f"| {_fmt_float(st.mrr)} "
                f"| {st.unique_notes_at_10:.2f} "
                f"| {_fmt_float(st.unjudged_rate_at_10, pct=True)} |"
            )

    na = summary.no_answer_stats
    na_diff = mode_diff.get("no_answer_stats") if isinstance(mode_diff, Mapping) else None
    if na.query_count > 0:
        lines.append("")
        if na.distance_count > 0:
            min_d_delta = ""
            if isinstance(na_diff, Mapping):
                min_entry = na_diff.get("min_distance")
                if isinstance(min_entry, Mapping) and min_entry.get("delta") is not None:
                    min_d_delta = f" ({min_entry['delta']:+.4f})"
            lines.append(
                f"- **无答案距离分布**（{na.distance_count}/{na.query_count} 条含向量距离，"
                f"误报阈值 `< {na.distance_threshold:.2f}`）："
                f"min={_fmt_float(na.min_distance)}{min_d_delta} / "
                f"median={_fmt_float(na.median_distance)} / "
                f"p90={_fmt_float(na.p90_distance)} / "
                f"max={_fmt_float(na.max_distance)}，"
                f"误报={na.false_positive_count}/{na.distance_count}"
                f"（{_fmt_float(na.false_positive_rate, pct=True)}）"
            )
        else:
            lines.append(
                f"- **无答案距离分布**：共 {na.query_count} 条 `no_answer` 查询（当前模式不含向量距离字段）"
            )

    if summary.unjudged_by_query:
        total_unjudged = sum(len(v) for v in summary.unjudged_by_query.values())
        sample_pairs = list(summary.unjudged_by_query.items())[:5]
        sample_str = "；".join(
            f"{qid}: {', '.join(ids[:3])}" + ("..." if len(ids) > 3 else "")
            for qid, ids in sample_pairs
        )
        lines.append(
            f"- **未标注候选**：{len(summary.unjudged_by_query)} 条查询共命中 {total_unjudged} 个池外笔记"
            f"（可用 `eval_retrieval.py pool --merge-into` 增量补标）。示例：{sample_str}"
        )

    lines.append("")
    return lines


def format_report_markdown(
    report: EvalReport,
    *,
    comparison: Optional[Mapping[str, Any]] = None,
) -> str:
    """将 EvalReport 渲染为人类可读的 Markdown 分层对照报告（纯函数）。"""
    lines: List[str] = [
        "# JFox 检索质量评测报告",
        "",
        f"- **模式**：`{report.mode}`（`top_k={report.top_k}`, `rrf_k={report.rrf_k}`）",
        f"- **语料**：`{report.corpus_id or 'custom'}`"
        + (f"（{report.corpus_note_count} 篇，" if report.corpus_note_count is not None else "（")
        + f"sha256=`{(report.corpus_sha256 or 'n/a')[:12]}`）",
        f"- **Golden Set**：{report.golden_query_count} 条查询（sha256=`{report.golden_sha256[:12]}`）",
    ]
    if report.runtime_model:
        rt_parts = []
        if report.runtime_dimension:
            rt_parts.append(f"{report.runtime_dimension}d")
        if report.runtime_source:
            rt_parts.append(f"source={report.runtime_source}")
        suffix = f"（{', '.join(rt_parts)}）" if rt_parts else ""
        lines.append(f"- **嵌入模型**：`{report.runtime_model}`{suffix}")

    all_warnings: List[str] = list(report.warnings)
    if isinstance(comparison, Mapping):
        comp_warnings = comparison.get("warnings")
        if isinstance(comp_warnings, list):
            all_warnings.extend(str(w) for w in comp_warnings)
    if all_warnings:
        lines.append("")
        for warn in all_warnings:
            lines.append(f"> ⚠ {warn}")

    lines.append("")
    modes_diff = (
        comparison.get("modes")
        if isinstance(comparison, Mapping) and isinstance(comparison.get("modes"), Mapping)
        else {}
    )
    for mode_name, summary in report.modes.items():
        m_diff = modes_diff.get(mode_name) if isinstance(modes_diff, Mapping) else None
        lines.extend(_render_mode_section(mode_name, summary, mode_diff=m_diff))

    return "\n".join(lines).rstrip() + "\n"
