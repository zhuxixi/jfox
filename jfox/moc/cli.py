"""永久笔记 MOC 密度诊断命令。"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, Optional

import typer
from rich.console import Console
from rich.table import Table

from ..config import ZKConfig, config, current_kb_name, use_kb
from ..models import Note, NoteType
from ..note_index import NoteIndex, get_note_index
from . import (
    DEFAULT_ASSIGN_TOP,
    DEFAULT_K,
    DEFAULT_LINK_WEIGHT,
    DEFAULT_MAX_SIZE,
    DEFAULT_RESOLUTION,
    DEFAULT_RESOLUTIONS,
    MocDiagnoseError,
)

if TYPE_CHECKING:
    from .cluster import MocDiagnoseReport

# 统一格式化默认扫描档位（保留小数位如 1.0,1.5,2.0,3.0 便于 --help 与测试阅读）
_DEFAULT_RESOLUTIONS_TEXT = ",".join(f"{value:.1f}" for value in DEFAULT_RESOLUTIONS)


def diagnose_moc_density(*args: Any, **kwargs: Any) -> Any:
    """按需加载聚类服务，避免根命令启动时引入重依赖。"""
    from .cluster import diagnose_moc_density as diagnose

    return diagnose(*args, **kwargs)


def assign_moc_for_note(*args: Any, **kwargs: Any) -> Any:
    """按需加载单条 MOC 归属推荐服务，避免根命令启动时引入重依赖。"""
    from .assign import assign_moc_for_note as _assign

    return _assign(*args, **kwargs)


def write_moc(*args: Any, **kwargs: Any) -> Any:
    """按需加载写盘逻辑，避免根命令启动时引入重依赖。"""
    from .generate import write_moc as _write_moc

    return _write_moc(*args, **kwargs)


def list_notes(*args: Any, **kwargs: Any) -> Any:
    """按需加载 note.list_notes，避免根命令启动时引入重依赖。"""
    from ..note import list_notes as _list_notes

    return _list_notes(*args, **kwargs)


def load_note_by_id(*args: Any, **kwargs: Any) -> Any:
    """按需加载 note.load_note_by_id。"""
    from ..note import load_note_by_id as _load

    return _load(*args, **kwargs)


def load_note(*args: Any, **kwargs: Any) -> Any:
    """按需加载 note.load_note（精确路径加载）。"""
    from ..note import load_note as _load_note

    return _load_note(*args, **kwargs)


def upsert_member_line(*args: Any, **kwargs: Any) -> Any:
    """按需加载 draft.upsert_member_line（纯函数）。"""
    from .draft import upsert_member_line as _upsert

    return _upsert(*args, **kwargs)


def remove_member_lines(*args: Any, **kwargs: Any) -> Any:
    """按需加载 draft.remove_member_lines（纯函数）。"""
    from .draft import remove_member_lines as _remove

    return _remove(*args, **kwargs)


def update_note(*args: Any, **kwargs: Any) -> Any:
    """按需加载 note.update_note。"""
    from ..note import update_note as _update_note

    return _update_note(*args, **kwargs)


def backfill_moc_backlinks(*args: Any, **kwargs: Any) -> Any:
    """按需加载 generate.backfill_moc_backlinks。"""
    from .generate import backfill_moc_backlinks as _backfill

    return _backfill(*args, **kwargs)


def remove_moc_backlinks(*args: Any, **kwargs: Any) -> Any:
    """按需加载 generate.remove_moc_backlinks。"""
    from .generate import remove_moc_backlinks as _remove

    return _remove(*args, **kwargs)


def verify_members_on_disk(*args: Any, **kwargs: Any) -> Any:
    """按需加载 generate.verify_members_on_disk。"""
    from .generate import verify_members_on_disk as _verify

    return _verify(*args, **kwargs)


moc_app = typer.Typer(name="moc", help="诊断和维护 MOC 结构层", no_args_is_help=True)


@moc_app.callback()
def _moc_callback() -> None:
    """MOC 命令组回调。"""


_json_console = Console(
    legacy_windows=False,
    highlight=False,
    markup=False,
    no_color=True,
)
_console = Console(legacy_windows=False, no_color=True, highlight=False)


def _member_to_dict(member: Any) -> dict[str, Any]:
    """将聚类成员转换为稳定的 JSON 字段。"""
    result = {
        "id": member.id,
        "title": member.title,
        "link_degree": member.link_degree,
        "mean_similarity": member.mean_similarity,
    }
    for flag in ("link_orphan", "semantic_orphan"):
        if hasattr(member, flag):
            result[flag] = bool(getattr(member, flag))
    return result


def report_to_dict(report: "MocDiagnoseReport", kb: Optional[str] = None) -> dict[str, Any]:
    """将诊断报告转换为稳定的 JSON 响应契约。"""
    coverage = report.coverage
    suggested = report.suggest
    suggest_data = None
    if suggested is not None:
        suggest_data = {
            "resolution": suggested.resolution,
            "k": suggested.k,
            "min_sim_percentile": suggested.min_sim_percentile,
            "link_weight": suggested.link_weight,
            "clusters": [
                {
                    "size": cluster.size,
                    "hub": _member_to_dict(cluster.hub) if cluster.hub else None,
                    "members": [_member_to_dict(member) for member in cluster.members],
                }
                for cluster in suggested.clusters
            ],
        }

    return {
        "success": True,
        "kb": kb if kb is not None else config.base_dir.name,
        "coverage": {
            "filesystem": coverage.filesystem,
            "vector": coverage.vector,
            "vector_orphans": coverage.vector_orphans,
            "archived_in_index": coverage.archived_in_index,
            "bm25": coverage.bm25,
            "bm25_coverage_ratio": coverage.bm25_coverage_ratio,
            "warnings": list(coverage.warnings),
        },
        "resolution_sweep": [
            {
                "resolution": summary.resolution,
                "cluster_count": summary.cluster_count,
                "max_cluster_size": summary.max_cluster_size,
                "orphan_count": summary.orphan_count,
                "stability_ari": summary.stability_ari,
            }
            for summary in report.resolution_sweep
        ],
        "suggest": suggest_data,
        "orphans": {
            "count": report.orphans.count,
            "notes": [_member_to_dict(note) for note in report.orphans.notes],
        },
        "warnings": list(report.warnings),
    }


def _parse_resolutions(raw: str) -> list[float]:
    """解析并校验逗号分隔的 Louvain 分辨率列表。"""
    values = raw.split(",")
    resolutions: list[float] = []
    for value in values:
        stripped = value.strip()
        if not stripped:
            raise ValueError("resolution values must not be empty")
        try:
            resolution = float(stripped)
        except ValueError as exc:
            raise ValueError(f"invalid resolution: {stripped}") from exc
        if not math.isfinite(resolution) or resolution <= 0:
            raise ValueError("resolutions must be positive")
        if any(
            math.isclose(resolution, existing, abs_tol=1e-9, rel_tol=0) for existing in resolutions
        ):
            raise ValueError(f"duplicate resolution: {stripped}")
        resolutions.append(resolution)
    return resolutions


def _fail(message: str, output_format: str) -> NoReturn:
    """按请求格式输出错误并以状态码 1 退出。"""
    if output_format == "json":
        _json_console.print(
            json.dumps({"success": False, "error": message}, ensure_ascii=False),
            soft_wrap=True,
        )
    else:
        _console.print(message)
    raise typer.Exit(code=1)


def _render_table(report: MocDiagnoseReport, top: int) -> None:
    """将报告渲染为四个易读区段。"""
    _console.print("Permanent coverage")
    coverage_table = Table(show_header=True, box=None)
    coverage_table.add_column("filesystem")
    coverage_table.add_column("vector")
    coverage_table.add_column("bm25")
    coverage_table.add_row(
        str(report.coverage.filesystem) if report.coverage.filesystem is not None else "N/A",
        str(report.coverage.vector) if report.coverage.vector is not None else "N/A",
        str(report.coverage.bm25) if report.coverage.bm25 is not None else "N/A",
    )
    _console.print(coverage_table)
    # archived 笔记是正常状态而非索引异常，仅在非零时显示一行提示，避免噪音（#499）
    if report.coverage.archived_in_index:
        _console.print(
            f"Note: vector index includes {report.coverage.archived_in_index} "
            "archived permanent note(s) (normal; excluded from filesystem count)"
        )
    for warning in report.coverage.warnings:
        _console.print(f"Warning: {warning}")

    _console.print("Resolution sensitivity")
    resolution_table = Table(show_header=True, box=None)
    for column in (
        "resolution",
        "cluster_count",
        "max_cluster_size",
        "orphan_count",
        "stability_ari",
    ):
        resolution_table.add_column(column)
    for summary in report.resolution_sweep:
        stability_text = (
            f"{summary.stability_ari:.3f}" if summary.stability_ari is not None else "N/A"
        )
        resolution_table.add_row(
            str(summary.resolution),
            str(summary.cluster_count),
            str(summary.max_cluster_size),
            str(summary.orphan_count),
            stability_text,
        )
    _console.print(resolution_table)

    if report.suggest is not None:
        header = (
            f"resolution={report.suggest.resolution}, k={report.suggest.k}, "
            f"link_weight={report.suggest.link_weight:g}"
        )
        if report.suggest.min_sim_percentile is not None:
            header += f", min_sim_percentile={report.suggest.min_sim_percentile:g}"
    else:
        header = "resolution=N/A"
    _console.print(f"Suggested MOC clusters ({header}, top={top})")
    if report.suggest is None or not report.suggest.clusters:
        _console.print("(none)")
    else:
        for index, cluster in enumerate(report.suggest.clusters, start=1):
            hub = cluster.hub
            hub_text = f"{hub.title} ({hub.link_degree})" if hub else "(none)"
            members = ", ".join(member.title for member in cluster.members[:5])
            _console.print(f"{index}. {cluster.size} members; hub: {hub_text}; members: {members}")

    _console.print("Permanent orphans")
    _console.print(f"{report.orphans.count} note(s)")
    for note in report.orphans.notes[:10]:
        _console.print(f"- {note.title} ({note.id})")
    for warning in report.warnings:
        if warning not in report.coverage.warnings:
            _console.print(f"Warning: {warning}")


def _validate_knn_options(
    resolution: float,
    k: int,
    min_sim_percentile: Optional[float],
    link_weight: float = DEFAULT_LINK_WEIGHT,
) -> None:
    """校验互为近邻图、显式链接融合权重与 Louvain 分辨率参数边界（diagnose / create / update 共用）。"""
    if k < 1:
        raise ValueError("k must be at least 1")
    if not math.isfinite(resolution) or resolution <= 0:
        raise ValueError("resolution must be positive")
    if min_sim_percentile is not None and (
        not math.isfinite(min_sim_percentile) or not 0 <= min_sim_percentile <= 100
    ):
        raise ValueError("min_sim_percentile must be between 0 and 100")
    if not math.isfinite(link_weight) or link_weight < 0:
        raise ValueError("link_weight must be non-negative")


def draft_to_dict(
    resolution: float,
    cluster: Any,
    draft: Any,
    created: Optional[dict] = None,
    warnings: Optional[list[str]] = None,
    *,
    k: int = DEFAULT_K,
    min_sim_percentile: Optional[float] = None,
    link_weight: float = DEFAULT_LINK_WEIGHT,
) -> dict[str, Any]:
    """把创建结果转成稳定的 JSON 契约。"""
    return {
        "success": True,
        "resolution": resolution,
        "k": k,
        "min_sim_percentile": min_sim_percentile,
        "link_weight": link_weight,
        "cluster": {
            "size": cluster.size,
            "hub": _member_to_dict(cluster.hub) if cluster.hub else None,
        },
        "draft": {
            "title": draft.title,
            "groups": [
                {"name": group.name, "members": [_member_to_dict(m) for m in group.members]}
                for group in draft.groups
            ],
            "orphan_bucket": [_member_to_dict(o) for o in draft.orphan_bucket],
            "total_members": draft.total_members,
        },
        "created": created,
        "warnings": list(warnings or []),
    }


def _render_draft(draft: Any, cluster: Any) -> None:
    """table 格式的草稿预览（与 render_moc_content 同一 ID canonical 规则）。"""
    from .draft import _member_link

    hub_title = cluster.hub.title if cluster and cluster.hub else "N/A"
    _console.print(f"Cluster size {cluster.size}; hub: {hub_title}")
    _console.print(f"MOC title: {draft.title}")
    for group in draft.groups:
        _console.print(f"## {group.name} ({len(group.members)})")
        for member in group.members:
            _console.print(
                f"- {_member_link(member.id, member.title)} — {member.link_degree} links"
            )
    if draft.orphan_bucket:
        _console.print(f"## 待归类 ({len(draft.orphan_bucket)})")
        for orphan in draft.orphan_bucket:
            _console.print(
                f"- {_member_link(orphan.id, orphan.title)} — {orphan.link_degree} links"
            )


def _create_impl(
    active_config: ZKConfig,
    resolution: float,
    cluster_index: int,
    max_size: int,
    title: Optional[str],
    include_orphans: bool,
    write: bool,
    *,
    k: int = DEFAULT_K,
    min_sim_percentile: Optional[float] = None,
    link_weight: float = DEFAULT_LINK_WEIGHT,
) -> tuple[dict[str, Any], Optional[Note], Any, Any]:
    """create 核心逻辑：诊断 → 选簇 → 草稿 → 可选落盘。

    返回 (payload, moc, draft, cluster) 四元组，供 create_cmd 渲染 table 或 JSON。
    """
    # 延迟导入：draft.py → cluster.py → networkx/numpy，不能在模块顶层加载
    from .draft import build_moc_draft, filter_live_members

    report = diagnose_moc_density(
        active_config,
        resolutions=[resolution],
        min_size=2,
        suggest_resolution=resolution,
        top=cluster_index + 1,
        k=k,
        min_sim_percentile=min_sim_percentile,
        link_weight=link_weight,
        compute_stability=False,
    )
    suggest = report.suggest
    if suggest is None or cluster_index >= len(suggest.clusters):
        raise MocDiagnoseError(
            f"No cluster at index {cluster_index}; run `jfox moc diagnose` to see clusters"
        )
    cluster = suggest.clusters[cluster_index]
    note_index = get_note_index(active_config)
    all_meta = note_index.get_all_meta()
    tags_by_id = {meta.id: list(meta.tags) for meta in all_meta}
    # live permanent ids：粗滤——index 口径（spec D6）
    live_ids = {
        meta.id for meta in all_meta if meta.type == NoteType.PERMANENT and not meta.archived
    }
    orphans = report.orphans.notes if include_orphans else None
    draft = build_moc_draft(cluster, tags_by_id, max_size, orphans=orphans, title=title)
    # 粗滤：index 口径过滤 ghost 成员
    draft, ghost_warnings = filter_live_members(draft, live_ids)
    # 精滤：磁盘存在性校验——#391 已知 index 会 stale，以磁盘文件为准
    candidate_ids = [m.id for g in draft.groups for m in g.members] + [
        o.id for o in draft.orphan_bucket
    ]
    existing_ids, disk_warnings = verify_members_on_disk(candidate_ids)
    if disk_warnings:
        draft, _index_warnings = filter_live_members(draft, existing_ids)
        ghost_warnings = ghost_warnings + disk_warnings
    created: Optional[dict[str, str]] = None
    moc: Optional[Note] = None
    if write:
        moc = write_moc(draft)
        created = {"id": moc.id, "filepath": str(moc.filepath)}
    payload = draft_to_dict(
        resolution,
        cluster,
        draft,
        created,
        warnings=ghost_warnings,
        k=k,
        min_sim_percentile=min_sim_percentile,
        link_weight=link_weight,
    )
    return payload, moc, draft, cluster


@moc_app.command(
    "create",
    help="从诊断主题簇生成 MOC 笔记草稿（dry-run 默认，--yes 落盘）。",
)
def create_cmd(
    resolution: float = typer.Option(DEFAULT_RESOLUTION, "--resolution"),
    k: int = typer.Option(DEFAULT_K, "--k"),
    min_sim_percentile: Optional[float] = typer.Option(None, "--min-sim-percentile"),
    link_weight: float = typer.Option(
        DEFAULT_LINK_WEIGHT,
        "--link-weight",
        help="活跃 permanent 显式链接融合权重（0 表示仅用纯语义 mKNN）",
    ),
    cluster_index: int = typer.Option(0, "--cluster"),
    max_size: int = typer.Option(DEFAULT_MAX_SIZE, "--max-size"),
    title: Optional[str] = typer.Option(None, "--title"),
    include_orphans: bool = typer.Option(False, "--include-orphans"),
    yes: bool = typer.Option(False, "--yes"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k"),
    output_format: str = typer.Option("table", "--format", "-f"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
    legacy_threshold: Optional[str] = typer.Option(None, "--threshold", hidden=True),
) -> None:
    """从诊断主题簇生成 MOC 笔记草稿。"""
    if json_output:
        output_format = "json"
    if output_format not in {"table", "json"}:
        _fail("format must be table or json", output_format)
    if legacy_threshold is not None:
        _fail("--threshold was removed in #710; use --resolution instead", output_format)
    try:
        _validate_knn_options(resolution, k, min_sim_percentile, link_weight)
    except ValueError as exc:
        _fail(str(exc), output_format)
    if cluster_index < 0:
        _fail("cluster index must be >= 0", output_format)
    if max_size < 1:
        _fail("max_size must be at least 1", output_format)

    try:
        with use_kb(kb):
            from ..mount.guard import assert_kb_writable

            assert_kb_writable(operation="moc create")
            active_config = ZKConfig.for_kb(config.base_dir)
            payload, moc, draft, cluster = _create_impl(
                active_config,
                resolution,
                cluster_index,
                max_size,
                title,
                include_orphans,
                yes,
                k=k,
                min_sim_percentile=min_sim_percentile,
                link_weight=link_weight,
            )
    except (MocDiagnoseError, ValueError, OSError) as exc:
        _fail(str(exc), output_format)

    if output_format == "json":
        _json_console.print(json.dumps(payload, ensure_ascii=False, indent=2), soft_wrap=True)
    else:
        _render_draft(draft, cluster)
        if moc is not None:
            _console.print(f"Created MOC {moc.id} at {moc.filepath}")
        for warning in payload.get("warnings", []):
            _console.print(f"Warning: {warning}")


def _update_impl(
    active_config: ZKConfig,
    moc_id: Optional[str],
    resolution: float,
    apply: bool,
    *,
    k: int = DEFAULT_K,
    min_sim_percentile: Optional[float] = None,
    link_weight: float = DEFAULT_LINK_WEIGHT,
) -> tuple[list[dict[str, Any]], list[Note]]:
    """update 核心逻辑：诊断一次 → 每个 structure 笔记匹配簇 → diff → 可选应用。

    返回 (payloads, changed)：payloads 是每个 MOC 的 diff；changed 是实际更新的 Note 列表。
    """
    # 延迟导入：draft.py → cluster.py → networkx/numpy，不能在模块顶层加载
    from .draft import build_update_diff

    if moc_id is not None:
        moc = load_note_by_id(moc_id)
        if moc is None:
            raise MocDiagnoseError(f"MOC note not found: {moc_id}")
        if moc.type != NoteType.STRUCTURE:
            raise MocDiagnoseError(f"Note {moc_id} is not a structure note (type={moc.type.value})")
        moc_notes = [moc]
    else:
        moc_notes = list_notes(note_type=NoteType.STRUCTURE, cfg=active_config)
    if not moc_notes:
        raise MocDiagnoseError("No structure notes found; run `jfox moc create` first")

    report = diagnose_moc_density(
        active_config,
        resolutions=[resolution],
        min_size=2,
        suggest_resolution=resolution,
        top=100,
        k=k,
        min_sim_percentile=min_sim_percentile,
        link_weight=link_weight,
        compute_stability=False,
    )
    clusters = report.suggest.clusters if report.suggest is not None else []

    note_index = get_note_index(active_config)
    # live_note_ids 覆盖任意笔记类型（不限 permanent）的粗滤（index 口径）
    _live_note_ids = {meta.id for meta in note_index.get_all_meta() if not meta.archived}

    payloads: list[dict[str, Any]] = []
    changed: list[Note] = []
    for moc in moc_notes:
        current = set(moc.links)
        # 匹配：与 links 交集最大的簇
        best: Optional[Any] = None
        best_overlap = -1
        for cluster in clusters:
            overlap = len(current & {m.id for m in cluster.members})
            if overlap > best_overlap:
                best_overlap = overlap
                best = cluster
        if best is None or best_overlap == 0:
            payloads.append(
                {
                    "moc_id": moc.id,
                    "moc_title": moc.title,
                    "add": [],
                    "remove": [],
                    "kept": 0,
                    "warning": "no matching cluster; skipped",
                }
            )
            continue

        # 精滤：磁盘存在性校验——candidate_ids 只含当前 MOC 的候选集（小集合）
        candidate_ids = set(moc.links) | {m.id for m in best.members}
        existing_ids, disk_warnings = verify_members_on_disk(candidate_ids)
        diff = build_update_diff(moc.links, best.members, existing_ids)
        payload: dict[str, Any] = {
            "moc_id": moc.id,
            "moc_title": moc.title,
            "add": [_member_to_dict(m) for m in diff.add],
            "remove": list(diff.remove),
            "kept": diff.kept,
        }
        if disk_warnings:
            payload["warnings"] = disk_warnings

        if apply and (diff.add or diff.remove):
            add_ids = [m.id for m in diff.add]
            moc.links = sorted(set(moc.links + add_ids) - set(diff.remove))
            # 检查 update_note 返回值：写盘失败时不回填/摘除 backlinks（与 write_moc 对齐，#413 CR issue-1）
            if not update_note(moc):
                payload["warning"] = "update failed; backlinks untouched"
                payloads.append(payload)
                continue
            backfill_moc_backlinks(moc, add_ids)
            remove_moc_backlinks(moc.id, diff.remove)
            changed.append(moc)
        payloads.append(payload)

    return payloads, changed


@moc_app.command(
    "update",
    help="重扫主题簇，diff 现有 MOC 成员（增补新笔记、摘除死链）。",
)
def update_cmd(
    moc_id: Optional[str] = typer.Option(None, "--id", help="MOC 笔记 id（缺省=全部 structure）"),
    resolution: float = typer.Option(DEFAULT_RESOLUTION, "--resolution"),
    k: int = typer.Option(DEFAULT_K, "--k"),
    min_sim_percentile: Optional[float] = typer.Option(None, "--min-sim-percentile"),
    link_weight: float = typer.Option(
        DEFAULT_LINK_WEIGHT,
        "--link-weight",
        help="活跃 permanent 显式链接融合权重（0 表示仅用纯语义 mKNN）",
    ),
    yes: bool = typer.Option(False, "--yes"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k"),
    output_format: str = typer.Option("table", "--format", "-f"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
    legacy_threshold: Optional[str] = typer.Option(None, "--threshold", hidden=True),
) -> None:
    """重扫主题簇，diff 现有 MOC 成员。"""
    if json_output:
        output_format = "json"
    if output_format not in {"table", "json"}:
        _fail("format must be table or json", output_format)
    if legacy_threshold is not None:
        _fail("--threshold was removed in #710; use --resolution instead", output_format)
    try:
        _validate_knn_options(resolution, k, min_sim_percentile, link_weight)
    except ValueError as exc:
        _fail(str(exc), output_format)

    try:
        with use_kb(kb):
            from ..mount.guard import assert_kb_writable

            assert_kb_writable(operation="moc update")
            active_config = ZKConfig.for_kb(config.base_dir)
            payloads, changed = _update_impl(
                active_config,
                moc_id,
                resolution,
                yes,
                k=k,
                min_sim_percentile=min_sim_percentile,
                link_weight=link_weight,
            )
    except (MocDiagnoseError, ValueError, OSError) as exc:
        _fail(str(exc), output_format)

    wrapper = {"success": True, "updates": payloads, "applied": len(changed) > 0}
    if output_format == "json":
        _json_console.print(json.dumps(wrapper, ensure_ascii=False, indent=2), soft_wrap=True)
    else:
        for payload in payloads:
            _console.print(f"[{payload['moc_id']}] {payload['moc_title']}")
            for member in payload["add"]:
                _console.print(f"  + [[{member['title']}]] ({member['id']})")
            for rid in payload["remove"]:
                _console.print(f"  - {rid} (dead link)")
            if not payload["add"] and not payload["remove"]:
                _console.print("  (no changes)")
            if payload.get("warning"):
                _console.print(f"  Warning: {payload['warning']}")
            for warning in payload.get("warnings", []):
                _console.print(f"  Warning: {warning}")


# 单成员命令（spec §3.1-§3.4）：精确加载 + 三处一致性维护
_MEMBER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def _validate_member_ids(moc_id: str, note_id: str) -> None:
    """两个 ID 必须满足 ^[A-Za-z0-9][A-Za-z0-9_-]*$，拒绝 glob 元字符与路径分隔符。"""
    for value, label in ((moc_id, "MOC"), (note_id, "note")):
        if not _MEMBER_ID_RE.match(value):
            raise ValueError(
                f"Invalid {label} id: {value!r} " "(must match ^[A-Za-z0-9][A-Za-z0-9_-]*$)"
            )


def _exact_load(idx: "NoteIndex", note_id: str) -> Optional[Note]:
    """从 idx 精确加载：find_by_id → filepath → load_note → ID 核对（spec §3.1）。

    文件不存在（ghost）或加载后 ID 不精确相等都返回 None，不 fallback 到 glob。
    """
    meta = idx.find_by_id(note_id)
    if meta is None:
        return None
    note = load_note(Path(meta.filepath))
    if note is None or note.id != note_id:
        return None
    # #549 起 from_markdown 已钉住加载路径，此 set_filepath 冗余但保留：
    # 它同时是「索引命中的路径必须真实存在」的防御（防 #407/#408 幽灵误判回归，
    # 见 tests/integration/test_moc_member_commands.py 的 legacy 用例）。
    note.set_filepath(Path(meta.filepath))
    if not note.filepath.exists():
        return None
    return note


def _title_unique(idx: "NoteIndex", title: Optional[str]) -> bool:
    """标题在 idx 快照内大小写不敏感地唯一（含已归档；不使用 find_by_title）。"""
    if title is None:
        return False
    target = title.lower()
    count = sum(1 for meta in idx.get_all_meta() if meta.title.lower() == target)
    return count == 1


def _save_moc_or_fail(moc: Note) -> None:
    """持久化 MOC 主文件；失败抛 OSError，不碰 backlinks（spec §3.2 步骤 8）。"""
    if not update_note(moc):
        raise OSError(f"Failed to save MOC note {moc.id}")


def _add_member_impl(
    active_config: ZKConfig, moc_id: str, note_id: str, group: Optional[str]
) -> dict[str, Any]:
    """add-member 核心逻辑：精确校验 → 纯函数改正文 → links 规范化 → 落盘 → 回填。"""
    _validate_member_ids(moc_id, note_id)
    if moc_id == note_id:
        raise ValueError(f"self-link is not allowed: {moc_id}")

    idx = get_note_index(active_config)
    idx.rebuild()

    moc = _exact_load(idx, moc_id)
    if moc is None:
        raise ValueError(f"MOC note not found: {moc_id}")
    if moc.type != NoteType.STRUCTURE:
        raise ValueError(f"Note {moc_id} is not a structure note (type={moc.type.value})")
    if moc.archived:
        raise ValueError(f"MOC note is archived: {moc_id}")

    member = _exact_load(idx, note_id)
    if member is None:
        raise ValueError(f"Member note not found: {note_id}")
    if member.archived:
        raise ValueError(f"Member note is archived: {note_id}")

    warnings: list[str] = []
    if member.type != NoteType.PERMANENT:
        warnings.append(f"member note {note_id} is not permanent (type={member.type.value})")
        if member.type == NoteType.STRUCTURE:
            warnings.append(f"nested structure member: {note_id}")
    if "\n" in member.title or "\r" in member.title or "]" in member.title:
        warnings.append(
            f"unsafe member title: canonical row uses [[{note_id}]] "
            "(title contains newline or ])"
        )

    legacy_title_unique = _title_unique(idx, member.title)
    upsert_result = upsert_member_line(
        moc.content,
        note_id,
        member.title,
        list(member.tags),
        group,
        legacy_title_unique=legacy_title_unique,
    )
    if upsert_result.ambiguous_legacy:
        warnings.append(f"legacy title rows preserved (title not unique): {member.title}")

    links_has_member = note_id in moc.links
    backlink_has_member = moc_id in member.backlinks
    already_member = links_has_member or backlink_has_member or upsert_result.had_existing_row

    new_links = sorted(set(moc.links + [note_id]))
    links_changed = new_links != moc.links
    body_changed = upsert_result.changed

    applied = False
    if body_changed or links_changed:
        if body_changed:
            moc.content = upsert_result.content
        moc.links = new_links
        _save_moc_or_fail(moc)
        applied = True

    partial = False
    if not backlink_has_member:
        backfill = backfill_moc_backlinks(moc, [note_id], cfg=active_config)
        if backfill.changed_ids:
            applied = True
        if backfill.failed_ids:
            partial = True
            warnings.append(
                f"backlink backfill failed for member {note_id} (moc {moc_id}); "
                f"retry: jfox moc add-member {moc_id} {note_id}"
            )
    if upsert_result.ambiguous_legacy:
        partial = True

    return {
        "success": True,
        "moc_id": moc_id,
        "note_id": note_id,
        "title": member.title,
        "group": (
            upsert_result.resolved_group
            if (upsert_result.had_existing_row or upsert_result.rows_added)
            else None
        ),
        "already_member": already_member,
        "applied": applied,
        "partial": partial,
        "rows_added": upsert_result.rows_added,
        "rows_canonicalized": upsert_result.rows_canonicalized,
        "warnings": warnings,
    }


def _remove_member_impl(active_config: ZKConfig, moc_id: str, note_id: str) -> dict[str, Any]:
    """remove-member 核心逻辑：纯函数删行 → links 摘除 → 落盘 → 摘 backlink。"""
    _validate_member_ids(moc_id, note_id)

    idx = get_note_index(active_config)
    idx.rebuild()

    moc = _exact_load(idx, moc_id)
    if moc is None:
        raise ValueError(f"MOC note not found: {moc_id}")
    if moc.type != NoteType.STRUCTURE:
        raise ValueError(f"Note {moc_id} is not a structure note (type={moc.type.value})")

    member = _exact_load(idx, note_id)  # 不存在/已归档都允许 remove
    member_title = member.title if member is not None else None
    legacy_title_unique = _title_unique(idx, member_title)

    removal = remove_member_lines(
        moc.content,
        note_id,
        member_title,
        legacy_title_unique=legacy_title_unique,
    )

    had_links = note_id in moc.links
    had_backlink = member is not None and moc_id in member.backlinks

    warnings: list[str] = []
    if removal.ambiguous_legacy and member_title is not None:
        warnings.append(f"legacy title rows preserved (title not unique): {member_title}")

    # 仅歧义旧行、无任何可确认成员状态：不动文件、不摘 backlink（spec §3.3）
    only_ambiguous = (
        removal.ambiguous_legacy and not removal.changed and not had_links and not had_backlink
    )
    if only_ambiguous:
        return {
            "success": True,
            "moc_id": moc_id,
            "note_id": note_id,
            "title": member_title,
            "removed": False,
            "not_member": True,
            "applied": False,
            "partial": False,
            "removed_rows": 0,
            "removed_groups": [],
            "warnings": warnings,
        }

    new_links = [link for link in moc.links if link != note_id]
    links_changed = new_links != moc.links

    applied = False
    if removal.changed or links_changed:
        if removal.changed:
            moc.content = removal.content
        moc.links = new_links
        _save_moc_or_fail(moc)
        applied = True

    partial = False
    backlink_changed = False
    if member is not None:
        backrem = remove_moc_backlinks(moc_id, [note_id], cfg=active_config)
        if backrem.changed_ids:
            applied = True
            backlink_changed = True
        if backrem.failed_ids:
            partial = True
            warnings.append(
                f"backlink removal failed for member {note_id} (moc {moc_id}); "
                f"retry: jfox moc remove-member {moc_id} {note_id}"
            )
    if removal.ambiguous_legacy:
        partial = True

    removed = bool(removal.removed_rows or links_changed or backlink_changed)
    return {
        "success": True,
        "moc_id": moc_id,
        "note_id": note_id,
        "title": member_title,
        "removed": removed,
        "not_member": not removed,
        "applied": applied,
        "partial": partial,
        "removed_rows": removal.removed_rows,
        "removed_groups": list(removal.removed_groups),
        "warnings": warnings,
    }


@moc_app.command(
    "add-member",
    help="向 MOC 添加单个成员，维护正文/links/backlinks 一致。",
)
def add_member_cmd(
    moc_id: str = typer.Argument(..., help="MOC 笔记 id（structure）"),
    note_id: str = typer.Argument(..., help="成员笔记 id"),
    group: Optional[str] = typer.Option(
        None, "--group", help="显式指定目标分组（缺省按 tags 匹配）"
    ),
    kb: Optional[str] = typer.Option(None, "--kb", "-k"),
    output_format: str = typer.Option("table", "--format", "-f"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
) -> None:
    """向 MOC 精确添加单个成员（spec §3.2）。"""
    if json_output:
        output_format = "json"
    if output_format not in {"table", "json"}:
        _fail("format must be table or json", output_format)

    try:
        with use_kb(kb):
            from ..mount.guard import assert_kb_writable

            assert_kb_writable(operation="moc add-member")
            active_config = ZKConfig.for_kb(config.base_dir)
            payload = _add_member_impl(active_config, moc_id, note_id, group)
    except (MocDiagnoseError, ValueError, OSError) as exc:
        _fail(str(exc), output_format)

    if output_format == "json":
        _json_console.print(json.dumps(payload, ensure_ascii=False, indent=2), soft_wrap=True)
    else:
        action = "noop" if not payload["applied"] else "added"
        _console.print(
            f"[{payload['moc_id']}] {action}: {payload['title']} ({payload['note_id']}) "
            f"-> {payload['group'] or '-'}"
        )
        for warning in payload["warnings"]:
            _console.print(f"  Warning: {warning}")


@moc_app.command(
    "remove-member",
    help="从 MOC 移除单个成员，对称清理正文/links/backlinks。",
)
def remove_member_cmd(
    moc_id: str = typer.Argument(..., help="MOC 笔记 id（structure）"),
    note_id: str = typer.Argument(..., help="成员笔记 id"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k"),
    output_format: str = typer.Option("table", "--format", "-f"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
) -> None:
    """从 MOC 移除单个成员（spec §3.3）。"""
    if json_output:
        output_format = "json"
    if output_format not in {"table", "json"}:
        _fail("format must be table or json", output_format)

    try:
        with use_kb(kb):
            from ..mount.guard import assert_kb_writable

            assert_kb_writable(operation="moc remove-member")
            active_config = ZKConfig.for_kb(config.base_dir)
            payload = _remove_member_impl(active_config, moc_id, note_id)
    except (MocDiagnoseError, ValueError, OSError) as exc:
        _fail(str(exc), output_format)

    if output_format == "json":
        _json_console.print(json.dumps(payload, ensure_ascii=False, indent=2), soft_wrap=True)
    else:
        action = "noop" if not payload["applied"] else "removed"
        _console.print(
            f"[{payload['moc_id']}] {action}: {payload['title'] or payload['note_id']} "
            f"(rows={payload['removed_rows']}, groups={','.join(payload['removed_groups']) or '-'})"
        )
        for warning in payload["warnings"]:
            _console.print(f"  Warning: {warning}")


@moc_app.command(
    "diagnose",
    help="诊断永久笔记的语义密度和 MOC 聚类建议。",
)
def diagnose_cmd(
    resolutions: str = typer.Option(_DEFAULT_RESOLUTIONS_TEXT, "--resolutions"),
    min_size: int = typer.Option(3, "--min-size"),
    resolution: float = typer.Option(DEFAULT_RESOLUTION, "--resolution"),
    k: int = typer.Option(DEFAULT_K, "--k"),
    min_sim_percentile: Optional[float] = typer.Option(None, "--min-sim-percentile"),
    link_weight: float = typer.Option(
        DEFAULT_LINK_WEIGHT,
        "--link-weight",
        help="活跃 permanent 显式链接融合权重（0 表示仅用纯语义 mKNN）",
    ),
    top: int = typer.Option(10, "--top"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k"),
    output_format: str = typer.Option("table", "--format", "-f"),
    json_output: bool = typer.Option(False, "--json"),
    legacy_thresholds: Optional[str] = typer.Option(None, "--thresholds", hidden=True),
    legacy_suggest_threshold: Optional[str] = typer.Option(
        None, "--suggest-threshold", hidden=True
    ),
) -> None:
    """诊断永久笔记的语义密度和 MOC 聚类建议。"""
    if json_output:
        output_format = "json"
    if output_format not in {"table", "json"}:
        _fail("format must be table or json", output_format)
    if legacy_thresholds is not None:
        _fail(
            "--thresholds was removed in #710; use --resolutions / --resolution instead",
            output_format,
        )
    if legacy_suggest_threshold is not None:
        _fail("--suggest-threshold was removed in #710; use --resolution instead", output_format)
    try:
        parsed_resolutions = _parse_resolutions(resolutions)
        if min_size < 2:
            raise ValueError("min_size must be at least 2")
        _validate_knn_options(resolution, k, min_sim_percentile, link_weight)
        if top < 1:
            raise ValueError("top must be at least 1")
        if not any(
            math.isclose(resolution, value, abs_tol=1e-9, rel_tol=0) for value in parsed_resolutions
        ):
            raise ValueError("resolution must be one of the supplied resolutions")
    except ValueError as exc:
        _fail(str(exc), output_format)

    try:
        with use_kb(kb):
            active_config = ZKConfig.for_kb(config.base_dir)
            report = diagnose_moc_density(
                active_config,
                resolutions=parsed_resolutions,
                min_size=min_size,
                suggest_resolution=resolution,
                top=top,
                k=k,
                min_sim_percentile=min_sim_percentile,
                link_weight=link_weight,
            )
            payload = report_to_dict(report, kb=kb)
    except (MocDiagnoseError, ValueError, OSError) as exc:
        _fail(str(exc), output_format)

    if output_format == "json":
        _json_console.print(json.dumps(payload, ensure_ascii=False, indent=2), soft_wrap=True)
    else:
        _render_table(report, top)


def _render_assign_table(payload: dict[str, Any]) -> None:
    """以简洁可读的表格展示单条笔记 MOC 归属推荐结果。"""
    target = payload["target"]
    target_label = target.get("title") or target.get("note_id") or "(untitled)"
    _console.print(f"KB: {payload['kb']}  mode: {payload['mode']}  target: {target_label}")
    _console.print(f"Decision: {payload['decision']}  margin: {payload['margin']:.4f}")
    if payload.get("unavailable_reason"):
        _console.print(f"Reason: {payload['unavailable_reason']}")
    recommended = payload.get("recommended_moc")
    if recommended is not None:
        _console.print(
            f"Recommended: {recommended['title']} ({recommended['moc_id']}) "
            f"score={recommended['score']:.3f} support={recommended['support_count']}"
        )

    candidates = payload.get("candidates", [])
    if candidates:
        table = Table(show_header=True, box=None)
        for col in ("moc_id", "title", "score", "covered", "sem", "link", "support", "members"):
            table.add_column(col)
        for item in candidates:
            table.add_row(
                str(item["moc_id"]),
                str(item["title"]),
                f"{item['score']:.3f}",
                f"{item['covered_share']:.3f}",
                f"{item['semantic_vote']:.3f}",
                f"{item['link_vote']:.3f}",
                str(item["support_count"]),
                str(item["member_count"]),
            )
        _console.print(table)
    else:
        _console.print("Candidates: (none)")

    stats = payload.get("stats", {})
    if stats.get("already_in_mocs"):
        _console.print(f"Already in MOC(s): {', '.join(stats['already_in_mocs'])}")
    if stats.get("excluded_overview_mocs"):
        names = ", ".join(item["title"] for item in stats["excluded_overview_mocs"])
        _console.print(f"Excluded L0 overview MOC(s): {names}")
    for warning in payload.get("warnings", []):
        _console.print(f"Warning: {warning}")


def _snapshot_active_config() -> ZKConfig:
    """捕获当前 use_kb() 上下文内的配置快照。

    普通库保持 ZKConfig.for_kb(config.base_dir) 语义；只读挂载库保留分离的
    notes_dir / zk_dir（.mounts/<name>/.zk）、readonly=True 及过滤规则，同时
    避免把可变全局 config 引用泄漏给 NoteIndex 缓存（#757）。
    """
    if config.readonly:
        return ZKConfig(
            base_dir=config.base_dir,
            notes_dir_override=config.notes_dir,
            zk_dir_override=config.zk_dir,
            readonly=True,
            include_patterns=config.include_patterns,
            exclude_patterns=config.exclude_patterns,
        )
    return ZKConfig.for_kb(config.base_dir)


@moc_app.command(
    "assign",
    help="基于局部互为近邻与显式双链投票，为单条笔记推荐所属 MOC（只读）。",
)
def assign_cmd(
    note_id: Optional[str] = typer.Option(
        None, "--note-id", help="已有活跃永久笔记 ID（复用已存向量与显式 links）"
    ),
    content_file: Optional[Path] = typer.Option(
        None, "--content-file", help="草稿正文文件路径（与 --note-id / --content 互斥）"
    ),
    content: Optional[str] = typer.Option(
        None, "--content", help="草稿正文文本（与 --note-id / --content-file 互斥）"
    ),
    title: Optional[str] = typer.Option(None, "--title", help="草稿标题（草稿模式建议提供）"),
    link_id: Optional[list[str]] = typer.Option(
        None, "--link-id", help="草稿模式追加显式永久笔记 ID（可重复）"
    ),
    exclude_id: Optional[str] = typer.Option(
        None, "--exclude-id", help="草稿模式需从语料与 MOC 中排除的笔记 ID"
    ),
    k: int = typer.Option(DEFAULT_K, "--k", help="局部互为近邻数"),
    link_weight: float = typer.Option(
        DEFAULT_LINK_WEIGHT,
        "--link-weight",
        help="活跃 permanent 显式链接融合权重（0 表示仅用纯语义 mKNN）",
    ),
    top: int = typer.Option(DEFAULT_ASSIGN_TOP, "--top", help="最多返回候选 MOC 条数"),
    include_overview: bool = typer.Option(
        False, "--include-overview", help="是否将 L0 总览 MOC 纳入候选（默认排除）"
    ),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: table, json"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
) -> None:
    """为单条永久笔记（已有 ID 或草稿正文）推荐所属 MOC。"""
    if json_output:
        output_format = "json"
    if output_format not in {"table", "json"}:
        _fail("format must be table or json", output_format)

    provided_inputs = sum(value is not None for value in (note_id, content_file, content))
    if provided_inputs != 1:
        _fail("exactly one of --note-id / --content-file / --content is required", output_format)
    if note_id is not None and (title is not None or link_id or exclude_id is not None):
        _fail(
            "--title, --link-id, and --exclude-id cannot be combined with --note-id",
            output_format,
        )
    if k < 1:
        _fail("k must be at least 1", output_format)
    if not math.isfinite(link_weight) or link_weight < 0:
        _fail("link_weight must be non-negative", output_format)
    if top < 1:
        _fail("top must be at least 1", output_format)

    draft_text = ""
    if content_file is not None:
        try:
            draft_text = content_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            _fail(f"cannot read content file: {exc}", output_format)
    elif content is not None:
        draft_text = content

    try:
        with use_kb(kb):
            active_config = _snapshot_active_config()
            resolved_kb = kb.strip() if kb and kb.strip() else current_kb_name()
            payload = assign_moc_for_note(
                active_config,
                note_id=note_id,
                title=title or "",
                content=draft_text,
                link_ids=link_id or (),
                exclude_id=exclude_id,
                k=k,
                link_weight=link_weight,
                top=top,
                include_overview=include_overview,
                kb_name=resolved_kb,
            )
    except (MocDiagnoseError, ValueError, OSError) as exc:
        _fail(str(exc), output_format)

    if output_format == "json":
        _json_console.print(json.dumps(payload, ensure_ascii=False, indent=2), soft_wrap=True)
    else:
        _render_assign_table(payload)
