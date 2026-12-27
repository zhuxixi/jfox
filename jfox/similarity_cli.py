"""CLI for the similarity baseline and S2 dedup judgment."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, NoReturn, Optional

import typer
from rich.console import Console
from rich.table import Table

from .config import ZKConfig, config, use_kb

similarity_app = typer.Typer(
    name="similarity",
    help="查看相似度基线并判定候选笔记",
    no_args_is_help=True,
)

_json_console = Console(legacy_windows=False, highlight=False, markup=False, no_color=True)
_console = Console(legacy_windows=False, no_color=True, highlight=False)


def _current_config() -> ZKConfig:
    return ZKConfig.for_kb(config.base_dir)


def _current_similarity_config() -> Optional[Any]:
    """读取全局配置中的 similarity 策略节（容错回 None，避免影响主命令）。"""
    try:
        from .global_config import get_global_config_manager

        mgr = get_global_config_manager()
        if mgr.config_path.exists():
            mgr.reload()
        return mgr.get_similarity_config()
    except Exception:
        return None


def _resolve_active_kb_name(explicit_kb: Optional[str], cfg: ZKConfig) -> str:
    """按 --kb > JFOX_KB > 注册表路径反查 > base_dir.name 顺序解析逻辑 KB 名。"""
    if explicit_kb and explicit_kb.strip():
        return explicit_kb.strip()
    env_kb = os.environ.get("JFOX_KB", "").strip()
    if env_kb:
        return env_kb
    try:
        from .global_config import get_global_config_manager

        target = cfg.base_dir.expanduser().resolve()
        for entry in get_global_config_manager().list_knowledge_bases():
            try:
                if Path(entry.path).expanduser().resolve() == target:
                    return entry.name
            except OSError:
                continue
    except Exception:
        pass
    return cfg.base_dir.name


def _fail(message: str, output_format: str) -> NoReturn:
    if output_format == "json":
        _json_console.print(
            json.dumps({"success": False, "error": message}, ensure_ascii=False),
            soft_wrap=True,
        )
    else:
        _console.print(f"Error: {message}")
    raise typer.Exit(1)


@similarity_app.command("stats", help="显示永久笔记的最近邻相似度分布。")
def stats_cmd(
    kb: Optional[str] = typer.Option(None, "--kb", "-k"),
    refresh: bool = typer.Option(False, "--refresh"),
    output_format: str = typer.Option("table", "--format", "-f"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """显示当前知识库的相似度基线。"""
    if json_output:
        output_format = "json"
    if output_format not in {"table", "json"}:
        _fail("format must be table or json", output_format)

    try:
        with use_kb(kb):
            cfg = _current_config()
            kb_name = _resolve_active_kb_name(kb, cfg)
            policy_config = _current_similarity_config()
            from .similarity import (
                MIN_BASELINE_NOTES,
                baseline_public_dict,
                compute_baseline,
                current_model_name,
                load_live_records,
                resolve_policy,
            )

            records = load_live_records(cfg)
            baseline = compute_baseline(cfg, refresh=refresh, records=records)
            dimension = (
                int(records.matrix.shape[1])
                if records.matrix.size
                else (baseline.dimension if baseline is not None else 0)
            )
            policy = resolve_policy(
                dimension=dimension,
                kb_name=kb_name,
                config_policy=policy_config,
            )
            payload = {
                "success": True,
                "kb": kb_name,
                "model": current_model_name(cfg),
                "dimension": dimension,
                "note_count": len(records.ids),
                "sampled": baseline.sampled if baseline is not None else False,
                "baseline": baseline_public_dict(baseline) if baseline is not None else None,
                "policy": policy.to_dict(),
                "policy_source": policy.source,
                "cached": baseline.from_cache if baseline is not None else False,
                "computed_at": baseline.computed_at if baseline is not None else None,
                "unavailable_reason": (
                    None
                    if baseline is not None
                    else f"baseline needs at least {MIN_BASELINE_NOTES} permanent notes"
                ),
            }
    except Exception as exc:
        _fail(str(exc), output_format)

    if output_format == "json":
        _json_console.print(json.dumps(payload, ensure_ascii=False, indent=2), soft_wrap=True)
        return

    _console.print(
        f"KB: {payload['kb']}  model: {payload['model']}  "
        f"dim: {payload['dimension']}  notes: {payload['note_count']}"
    )
    _console.print(
        f"Policy: {payload['policy']['pass_below']}/{payload['policy']['gray_below']} "
        f"({payload['policy_source']})"
    )
    if payload["baseline"] is None:
        _console.print(f"Unavailable: {payload['unavailable_reason']}")
        return
    table = Table(show_header=True, box=None)
    table.add_column("quantile")
    table.add_column("score")
    for key in ("p50", "p75", "p90", "p95", "p99"):
        table.add_row(key, f"{payload['baseline'][key]:.3f}")
    _console.print(table)


@similarity_app.command("check", help="把候选笔记与库比较并给出分位判定。")
def check_cmd(
    content_file: Optional[Path] = typer.Option(None, "--content-file"),
    content: Optional[str] = typer.Option(None, "--content"),
    title: Optional[str] = typer.Option(None, "--title"),
    exclude_id: Optional[str] = typer.Option(None, "--exclude-id"),
    top: int = typer.Option(3, "--top"),
    # Optional defaults stay None so CLI startup stays lazy (never importing
    # jfox.similarity/numpy at module import time) and runtime policy resolution
    # can distinguish omitted flags from explicit overrides (CLI > config > dimension default).
    # tests/integration/test_similarity_cli.py pins both None defaults and core constants.
    pass_below: Optional[int] = typer.Option(
        None,
        "--pass-below",
        help="自动放行分位上限（默认按配置或维度校准：512维=20，1024维=45）",
    ),
    gray_below: Optional[int] = typer.Option(
        None,
        "--gray-below",
        help="灰区与已覆盖分位分界线（默认按配置或内置 90）",
    ),
    kb: Optional[str] = typer.Option(None, "--kb", "-k"),
    refresh: bool = typer.Option(False, "--refresh"),
    output_format: str = typer.Option("table", "--format", "-f"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """比较候选笔记与库内永久笔记。"""
    if json_output:
        output_format = "json"
    if output_format not in {"table", "json"}:
        _fail("format must be table or json", output_format)
    if (content_file is None) == (content is None):
        _fail("exactly one of --content-file / --content is required", output_format)
    if pass_below is not None and not 0 <= pass_below < 100:
        _fail("require 0 <= pass-below < gray-below <= 100", output_format)
    if gray_below is not None and not 0 < gray_below <= 100:
        _fail("require 0 <= pass-below < gray-below <= 100", output_format)
    if pass_below is not None and gray_below is not None and not pass_below < gray_below:
        _fail("require 0 <= pass-below < gray-below <= 100", output_format)

    if content_file is not None:
        try:
            text = content_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            _fail(f"cannot read content file: {exc}", output_format)
    else:
        text = content or ""

    try:
        with use_kb(kb):
            cfg = _current_config()
            kb_name = _resolve_active_kb_name(kb, cfg)
            policy_config = _current_similarity_config()
            from .similarity import check_candidate

            payload = check_candidate(
                cfg,
                title or "",
                text,
                exclude_id=exclude_id,
                top=top,
                pass_below=pass_below,
                gray_below=gray_below,
                kb_name=kb_name,
                policy_config=policy_config,
                refresh=refresh,
            )
    except Exception as exc:
        _fail(str(exc), output_format)

    if output_format == "json":
        _json_console.print(json.dumps(payload, ensure_ascii=False, indent=2), soft_wrap=True)
        return

    _console.print(f"Verdict: {payload['verdict']}")
    if payload.get("unavailable_reason"):
        _console.print(f"Reason: {payload['unavailable_reason']}")
    for match in payload["matches"]:
        _console.print(
            f"- {match['score']:.3f} ({match['percentile']:.1f}%) "
            f"{match['title']} ({match['id']})"
        )
    for warning in payload.get("warnings", []):
        _console.print(f"Warning: {warning}")
