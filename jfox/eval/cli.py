"""`jfox eval` CLI 子命令组（#719 / Epic #723）。

所有执行期模块均在命令函数体内惰性导入，确保 `import jfox.cli` 与 `import jfox.eval`
严格保持零重依赖（不加载 chromadb / torch / sentence_transformers / numpy）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import List, NoReturn, Optional

import typer
from rich.console import Console

eval_app = typer.Typer(
    name="eval",
    help="检索质量评测与多模型隔离实测",
    no_args_is_help=True,
)

_json_console = Console(legacy_windows=False, highlight=False, markup=False, no_color=True)
_console = Console(legacy_windows=False, no_color=True, highlight=False, markup=False)


@eval_app.callback()
def _eval_callback() -> None:
    """检索质量评测与多模型隔离实测命令组。"""


def _fail(message: str, output_format: str) -> NoReturn:
    if output_format == "json":
        _json_console.print(
            json.dumps({"success": False, "error": message}, ensure_ascii=False),
            soft_wrap=True,
        )
    else:
        _console.print(f"Error: {message}")
    raise typer.Exit(1)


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


@eval_app.command("bench", help="在冻结语料与共享 BM25 上隔离实测多个候选 embedding 模型。")
def bench_cmd(
    golden: Path = typer.Option(
        ...,
        "--golden",
        "-g",
        help="冻结黄金标注集 YAML 路径（golden_set.yaml）",
    ),
    models: List[str] = typer.Option(
        ...,
        "--models",
        "-m",
        help="候选模型 ID 列表（支持逗号分隔或重复传入 --models）",
    ),
    corpus: Optional[Path] = typer.Option(
        None,
        "--corpus",
        help="冻结语料目录（默认取 golden_set.yaml 的 corpus.path）",
    ),
    baseline: Optional[Path] = typer.Option(
        None,
        "--baseline",
        help="既有基线报告 JSON 路径（兼容 #452 与 #719 输出格式）",
    ),
    baseline_model: Optional[str] = typer.Option(
        None,
        "--baseline-model",
        help="指定对照基线模型 ID（无 --baseline 时从 --models 选取，默认首项）",
    ),
    hardware_profile: str = typer.Option(
        "gpu",
        "--hardware-profile",
        help="硬件档位与预算门槛预设：gpu / cpu_8c / cpu_4c",
    ),
    device: str = typer.Option(
        "auto",
        "--device",
        help="推理设备：auto / cuda / cuda:N / cpu",
    ),
    cpu_threads: Optional[int] = typer.Option(
        None,
        "--cpu-threads",
        help="覆盖子进程 CPU 线程数（未传时 cpu_8c=8、cpu_4c=4）",
    ),
    cuda_visible_devices: Optional[str] = typer.Option(
        None,
        "--cuda-visible-devices",
        help="覆盖传给隔离 worker 子进程的 CUDA_VISIBLE_DEVICES",
    ),
    gate_config: Optional[Path] = typer.Option(
        None,
        "--gate-config",
        help="自定义决策闸门阈值 JSON/YAML 文件路径",
    ),
    model_meta: Optional[Path] = typer.Option(
        None,
        "--model-meta",
        help="外部模型元数据 JSON/YAML（供 #720 透传 license / gated / revision_sha）",
    ),
    top_k: int = typer.Option(10, "--top-k", help="检索评估截断深度"),
    rrf_k: int = typer.Option(60, "--rrf-k", help="混合检索 RRF 融合常数 k"),
    distance_threshold: float = typer.Option(
        0.45,
        "--distance-threshold",
        help="no_answer 查询误报判定的向量距离上限阈值",
    ),
    strict_corpus: bool = typer.Option(
        False,
        "--strict-corpus",
        help="语料或外部基线哈希漂移时直接报错退出",
    ),
    include_archived: bool = typer.Option(
        False,
        "--include-archived",
        help="是否在快照与检索中包含已归档笔记",
    ),
    timeout_seconds: int = typer.Option(
        600,
        "--timeout-seconds",
        help="单个候选模型加载与评测硬超时秒数",
    ),
    max_ram_mb: Optional[float] = typer.Option(
        None,
        "--max-ram-mb",
        help="覆盖当前硬件档位的进程峰值 RSS 上限（MB）",
    ),
    max_vram_mb: Optional[float] = typer.Option(
        None,
        "--max-vram-mb",
        help="覆盖当前硬件档位的 GPU 峰值显存上限（MB）",
    ),
    min_free_ram_mb: Optional[float] = typer.Option(
        None,
        "--min-free-ram-mb",
        help="启动每个模型前要求宿主至少剩余可用内存（MB）",
    ),
    min_free_vram_mb: Optional[float] = typer.Option(
        None,
        "--min-free-vram-mb",
        help="启动 GPU 模型前要求目标显卡至少剩余可用显存（MB）",
    ),
    offline: bool = typer.Option(
        False,
        "--offline",
        help="严格离线模式：禁止一切网络下载与修复，仅允许已缓存模型",
    ),
    allow_remote_code: bool = typer.Option(
        False,
        "--allow-remote-code",
        help="允许信任远程模型代码（默认关闭，需远程代码的模型判 incompatible）",
    ),
    cleanup_unselected_cache: bool = typer.Option(
        False,
        "--cleanup-unselected-cache",
        help="评测结束后安全清理本轮新下载且未入选模型的权重缓存",
    ),
    output_format: str = typer.Option(
        "markdown",
        "--format",
        "-f",
        help="输出格式：markdown / json",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="JSON 输出快捷方式（等价于 --format json）",
    ),
    output: Optional[Path] = typer.Option(
        None,
        "--output",
        "-o",
        help="将评测报告原子写入指定文件路径",
    ),
) -> None:
    """在隔离临时目录与独立子进程中横向实测多个候选 embedding 模型。"""
    fmt = "json" if json_output else output_format.strip().lower()
    if fmt not in ("markdown", "json"):
        _fail(f"不支持的输出格式 {output_format!r}，仅允许: markdown, json", fmt)

    try:
        from .bench import bench_report_to_dict, format_bench_markdown, run_eval_bench

        report = run_eval_bench(
            golden_path=golden,
            models=models,
            corpus_dir=corpus,
            baseline_path=baseline,
            baseline_model=baseline_model,
            hardware_profile=hardware_profile,
            device=device,
            cpu_threads=cpu_threads,
            cuda_visible_devices=cuda_visible_devices,
            gate_config_path=gate_config,
            model_meta_path=model_meta,
            top_k=top_k,
            rrf_k=rrf_k,
            distance_threshold=distance_threshold,
            strict_corpus=strict_corpus,
            include_archived=include_archived,
            timeout_seconds=timeout_seconds,
            max_ram_mb=max_ram_mb,
            max_vram_mb=max_vram_mb,
            min_free_ram_mb=min_free_ram_mb,
            min_free_vram_mb=min_free_vram_mb,
            offline=offline,
            allow_remote_code=allow_remote_code,
            cleanup_unselected_cache=cleanup_unselected_cache,
        )
        if fmt == "json":
            rendered = json.dumps(
                bench_report_to_dict(report), ensure_ascii=False, indent=2, allow_nan=False
            )
        else:
            rendered = format_bench_markdown(report)

        if output is not None:
            _atomic_write_text(output, rendered.rstrip("\n") + "\n")
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), fmt)

    if fmt == "json":
        _json_console.print(rendered, soft_wrap=True)
    else:
        print(rendered, end="")

    if report.exit_code != 0:
        raise typer.Exit(report.exit_code)


@eval_app.command(
    "radar-discover",
    help="从多源发现候选 embedding 模型，执行零权重准入过滤并与历史账本去重。",
)
def radar_discover_cmd(
    config: Optional[Path] = typer.Option(
        None,
        "--config",
        "-c",
        help="模型雷达 YAML/JSON 配置文件路径（未传则使用内置默认配置）",
    ),
    manual: Optional[List[str]] = typer.Option(
        None,
        "--manual",
        "-m",
        help="手工追加候选模型 ID（支持逗号分隔或重复传入）",
    ),
    manual_file: Optional[Path] = typer.Option(
        None,
        "--manual-file",
        help="本地手工候选清单文件路径（支持 .txt / .yaml / .json）",
    ),
    hardware_profile: str = typer.Option(
        "gpu",
        "--hardware-profile",
        help="目标硬件档位准入上限：gpu / cpu_8c / cpu_4c",
    ),
    golden: Optional[Path] = typer.Option(
        None,
        "--golden",
        "-g",
        help="冻结黄金标注集 YAML 路径（用于自动计算 snapshot_hash）",
    ),
    corpus: Optional[Path] = typer.Option(
        None,
        "--corpus",
        help="冻结语料目录（覆盖 golden_set.yaml 的 corpus.path）",
    ),
    snapshot_hash: Optional[str] = typer.Option(
        None,
        "--snapshot-hash",
        help="显式指定快照哈希（优先于 --golden 自动计算）",
    ),
    ledger: Optional[Path] = typer.Option(
        None,
        "--ledger",
        help="评测历史账本路径（默认 ~/.jfox-eval/model_radar_ledger.json）",
    ),
    offline: bool = typer.Option(
        False,
        "--offline",
        help="严格离线模式：跳过外部网络源，仅处理本地源与手工清单",
    ),
    allow_remote_code: Optional[bool] = typer.Option(
        None,
        "--allow-remote-code/--no-allow-remote-code",
        help="覆盖配置中的远程代码安全开关（默认禁止 trust_remote_code）",
    ),
    allow_unlisted_license: Optional[bool] = typer.Option(
        None,
        "--allow-unlisted-license/--no-allow-unlisted-license",
        help="覆盖配置中的非白名单协议放行开关（默认过滤无协议与非标准许可）",
    ),
    timeout_seconds: Optional[float] = typer.Option(
        None,
        "--timeout-seconds",
        help="覆盖外部元数据单次 HTTP 请求超时秒数",
    ),
    export_model_meta: Optional[Path] = typer.Option(
        None,
        "--export-model-meta",
        help="将待测候选元数据导出为兼容 `eval bench --model-meta` 的 JSON 文件",
    ),
    save_ledger: bool = typer.Option(
        False,
        "--save-ledger",
        help="将本轮发现与准入过滤记录原子写入历史账本（默认只读账本）",
    ),
    output_format: str = typer.Option(
        "markdown",
        "--format",
        "-f",
        help="输出格式：markdown / json",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="JSON 输出快捷方式（等价于 --format json）",
    ),
    output: Optional[Path] = typer.Option(
        None,
        "--output",
        "-o",
        help="将发现报告原子写入指定文件路径",
    ),
) -> None:
    """运行模型雷达发现、轻量元数据准入过滤与历史账本防重测。"""
    fmt = "json" if json_output else output_format.strip().lower()
    if fmt not in ("markdown", "json"):
        _fail(f"不支持的输出格式 {output_format!r}，仅允许: markdown, json", fmt)

    try:
        from .radar import (
            build_bench_model_meta,
            format_radar_markdown,
            radar_report_to_dict,
            run_radar_discover,
        )

        report = run_radar_discover(
            config_path=config,
            manual_models=tuple(manual or ()),
            manual_file=manual_file,
            hardware_profile=hardware_profile,
            golden_path=golden,
            corpus_dir=corpus,
            snapshot_hash=snapshot_hash,
            ledger_path=ledger,
            offline=offline,
            allow_remote_code=allow_remote_code,
            allow_unlisted_license=allow_unlisted_license,
            timeout_seconds=timeout_seconds,
            save_ledger=save_ledger,
        )

        if export_model_meta is not None:
            meta_json = json.dumps(
                build_bench_model_meta(report.candidates),
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            )
            _atomic_write_text(export_model_meta, meta_json + "\n")

        if fmt == "json":
            rendered = json.dumps(
                radar_report_to_dict(report),
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            )
        else:
            rendered = format_radar_markdown(report)

        if output is not None:
            _atomic_write_text(output, rendered.rstrip("\n") + "\n")
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), fmt)

    if fmt == "json":
        _json_console.print(rendered, soft_wrap=True)
    else:
        print(rendered, end="")


radar_ledger_app = typer.Typer(
    name="radar-ledger",
    help="查看、回写与维护模型雷达评测历史账本",
    no_args_is_help=True,
)


@radar_ledger_app.callback()
def _radar_ledger_callback() -> None:
    """模型雷达评测历史账本管理子命令组。"""


@radar_ledger_app.command("list", help="列出评测历史账本中的评测记录与人工处置状态。")
def radar_ledger_list_cmd(
    ledger: Optional[Path] = typer.Option(
        None,
        "--ledger",
        help="评测历史账本路径（默认 ~/.jfox-eval/model_radar_ledger.json）",
    ),
    hardware_profile: Optional[str] = typer.Option(
        None,
        "--hardware-profile",
        help="按硬件档位过滤：gpu / cpu_8c / cpu_4c",
    ),
    verdict: Optional[str] = typer.Option(
        None,
        "--verdict",
        help="按评测 verdict 过滤（如 recommend_switch / keep_current）",
    ),
    model: Optional[str] = typer.Option(
        None,
        "--model",
        help="按精确 model_id 过滤",
    ),
    include_decisions: bool = typer.Option(
        True,
        "--include-decisions/--no-include-decisions",
        help="是否在输出中包含人工处置记录",
    ),
    output_format: str = typer.Option(
        "markdown",
        "--format",
        "-f",
        help="输出格式：markdown / json",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="JSON 输出快捷方式（等价于 --format json）",
    ),
) -> None:
    """只读查看评测历史账本。"""
    fmt = "json" if json_output else output_format.strip().lower()
    if fmt not in ("markdown", "json"):
        _fail(f"不支持的输出格式 {output_format!r}，仅允许: markdown, json", fmt)

    try:
        from .bench_models import normalize_hardware_profile
        from .radar_ledger import default_ledger_path, load_ledger

        hw_filter = (
            normalize_hardware_profile(hardware_profile) if hardware_profile is not None else None
        )
        verdict_filter = (
            verdict.strip().lower() if isinstance(verdict, str) and verdict.strip() else None
        )
        model_filter = model.strip() if isinstance(model, str) and model.strip() else None

        target = Path(ledger).expanduser() if ledger is not None else default_ledger_path()
        data = load_ledger(target)

        entries = [
            e
            for e in data.entries.values()
            if (hw_filter is None or e.hardware_profile == hw_filter)
            and (verdict_filter is None or (e.verdict or "").lower() == verdict_filter)
            and (model_filter is None or e.model_id == model_filter)
        ]
        entries.sort(key=lambda e: (e.updated_at or "", e.model_id), reverse=True)

        decisions = []
        if include_decisions:
            decisions = [
                d
                for d in data.human_decisions.values()
                if (hw_filter is None or d.hardware_profile in ("*", hw_filter))
                and (model_filter is None or d.model_id == model_filter)
            ]
            decisions.sort(key=lambda d: (d.decided_at or "", d.model_id), reverse=True)

        if fmt == "json":
            payload = {
                "success": True,
                "schema_version": data.schema_version,
                "ledger_path": str(target),
                "updated_at": data.updated_at,
                "entries_count": len(entries),
                "human_decisions_count": len(decisions),
                "entries": [e.to_dict() for e in entries],
                "human_decisions": [d.to_dict() for d in decisions],
            }
            _json_console.print(
                json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False),
                soft_wrap=True,
            )
            return

        lines = [
            "# JFox 模型雷达评测历史账本",
            "",
            f"- **账本路径**：`{target}`",
            f"- **记录数**：评测记录 `{len(entries)}` 条，人工处置 `{len(decisions)}` 条",
            "",
        ]
        if entries:
            lines.extend(
                [
                    "## 评测与发现记录",
                    "",
                    "| 模型 | Revision | 硬件 | 快照 | 准入 | Verdict | Issue |",
                    "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
                ]
            )
            for e in entries:
                issue_str = f"#{e.issue_number}" if e.issue_number else "-"
                lines.append(
                    f"| `{e.model_id}` | `{e.revision_sha[:12]}` | `{e.hardware_profile}` "
                    f"| `{e.snapshot_hash[:12]}` | `{e.admission_status or '-'}` "
                    f"| `{e.verdict or '-'}` | {issue_str} |"
                )
            lines.append("")
        if decisions:
            lines.extend(
                [
                    "## 人工处置记录",
                    "",
                    "| 模型 | Revision | 硬件范围 | 处置 | 原因 | Issue |",
                    "| :--- | :--- | :--- | :--- | :--- | :--- |",
                ]
            )
            for d in decisions:
                issue_str = f"#{d.issue_number}" if d.issue_number else "-"
                lines.append(
                    f"| `{d.model_id}` | `{d.revision_sha[:12]}` | `{d.hardware_profile}` "
                    f"| `{d.decision}` | {d.reason or '-'} | {issue_str} |"
                )
            lines.append("")
        print("\n".join(lines).rstrip() + "\n", end="")
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), fmt)


@radar_ledger_app.command(
    "record",
    help="将 `jfox eval bench --json` 报告原子回写到评测历史账本。",
)
def radar_ledger_record_cmd(
    bench_report: Path = typer.Option(
        ...,
        "--bench-report",
        "-b",
        help="`jfox eval bench --json` 产出的报告 JSON 文件路径",
    ),
    ledger: Optional[Path] = typer.Option(
        None,
        "--ledger",
        help="评测历史账本路径（默认 ~/.jfox-eval/model_radar_ledger.json）",
    ),
    issue_number: Optional[int] = typer.Option(
        None,
        "--issue-number",
        help="关联的 GitHub 提案 Issue 编号（可选）",
    ),
    issue_url: Optional[str] = typer.Option(
        None,
        "--issue-url",
        help="关联的 GitHub 提案 Issue 链接（可选）",
    ),
    report_path: Optional[str] = typer.Option(
        None,
        "--report-path",
        help="归档完整评测报告路径（可选，默认取 --bench-report 路径）",
    ),
    include_baseline: bool = typer.Option(
        False,
        "--include-baseline",
        help="多模型报告中同时回写基线模型记录（默认仅回写非基线候选）",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="以 JSON 格式输出回写结果",
    ),
) -> None:
    """将一次 `eval bench` 结果原子写入历史账本。"""
    fmt = "json" if json_output else "text"
    try:
        from .radar_ledger import (
            default_ledger_path,
            record_bench_report_into_ledger,
            update_ledger,
        )

        if not bench_report.is_file():
            raise ValueError(f"bench 报告文件不存在: {bench_report}")
        try:
            payload = json.loads(bench_report.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"无法读取或解析 bench 报告 {bench_report}: {exc}") from exc

        target = Path(ledger).expanduser() if ledger is not None else default_ledger_path()
        eff_report_path = report_path if report_path is not None else str(bench_report)
        _, recorded = update_ledger(
            target,
            lambda cur: record_bench_report_into_ledger(
                cur,
                payload,
                issue_number=issue_number,
                issue_url=issue_url,
                report_path=eff_report_path,
                include_baseline=include_baseline,
            ),
        )
        if fmt == "json":
            _json_console.print(
                json.dumps(
                    {
                        "success": True,
                        "ledger_path": str(target),
                        "recorded_count": len(recorded),
                        "recorded": [e.to_dict() for e in recorded],
                    },
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False,
                ),
                soft_wrap=True,
            )
        else:
            _console.print(f"已向账本 {target} 原子写入 {len(recorded)} 条评测记录。")
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), "json" if json_output else "text")


@radar_ledger_app.command(
    "decide",
    help="记录或清除模型的人工处置状态（rejected_by_human / wontfix / approved / clear）。",
)
def radar_ledger_decide_cmd(
    model: str = typer.Option(..., "--model", "-m", help="目标模型 ID"),
    revision: str = typer.Option(..., "--revision", "-r", help="目标模型 revision SHA"),
    decision: str = typer.Option(
        ...,
        "--decision",
        "-d",
        help="处置状态：rejected_by_human / wontfix / approved / clear",
    ),
    hardware_profile: str = typer.Option(
        "*",
        "--hardware-profile",
        help="生效硬件档位范围：*（全部）/ gpu / cpu_8c / cpu_4c",
    ),
    reason: Optional[str] = typer.Option(
        None,
        "--reason",
        help="人工处置理由说明（可选）",
    ),
    issue_number: Optional[int] = typer.Option(
        None,
        "--issue-number",
        help="关联 GitHub Issue 编号（可选）",
    ),
    decided_by: Optional[str] = typer.Option(
        None,
        "--decided-by",
        help="决策人标识（可选）",
    ),
    ledger: Optional[Path] = typer.Option(
        None,
        "--ledger",
        help="评测历史账本路径（默认 ~/.jfox-eval/model_radar_ledger.json）",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="以 JSON 格式输出结果",
    ),
) -> None:
    """持久化或清除某模型在特定 revision 下的人工处置状态。"""
    fmt = "json" if json_output else "text"
    try:
        from .radar_ledger import default_ledger_path, record_human_decision, update_ledger

        target = Path(ledger).expanduser() if ledger is not None else default_ledger_path()
        _, saved = update_ledger(
            target,
            lambda cur: record_human_decision(
                cur,
                model_id=model,
                revision_sha=revision,
                decision=decision,
                hardware_profile=hardware_profile,
                reason=reason,
                issue_number=issue_number,
                decided_by=decided_by,
            ),
        )
        if fmt == "json":
            _json_console.print(
                json.dumps(
                    {
                        "success": True,
                        "ledger_path": str(target),
                        "action": "cleared" if saved is None else "recorded",
                        "decision": saved.to_dict() if saved is not None else None,
                    },
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False,
                ),
                soft_wrap=True,
            )
        else:
            if saved is None:
                _console.print(
                    f"已清除 {model} (rev={revision}, hw={hardware_profile}) 的人工处置记录。"
                )
            else:
                _console.print(
                    f"已记录 {saved.model_id} (rev={saved.revision_sha}, hw={saved.hardware_profile}) "
                    f"人工处置为 {saved.decision}。"
                )
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), "json" if json_output else "text")


eval_app.add_typer(radar_ledger_app, name="radar-ledger")


@eval_app.command(
    "radar-run",
    help="执行月度模型巡检全链路编排：发现 → 逐候选隔离实测 → 归档与记账 → 幂等提案（对接 Zima PJob）。",
)
def radar_run_cmd(
    golden: Path = typer.Option(
        ...,
        "--golden",
        "-g",
        help="冻结黄金标注集 YAML 路径（golden_set.yaml）",
    ),
    corpus: Optional[Path] = typer.Option(
        None,
        "--corpus",
        help="冻结语料目录（默认取 golden_set.yaml 的 corpus.path）",
    ),
    baseline: Optional[Path] = typer.Option(
        None,
        "--baseline",
        help="既有基线报告 JSON 路径（未传则同跑对照默认基线模型）",
    ),
    baseline_model: Optional[str] = typer.Option(
        None,
        "--baseline-model",
        help="显式指定对照基线模型 ID（默认 gpu=BAAI/bge-m3，cpu=BAAI/bge-small-zh-v1.5）",
    ),
    config: Optional[Path] = typer.Option(
        None,
        "--config",
        "-c",
        help="模型雷达 YAML/JSON 配置文件路径",
    ),
    manual: Optional[List[str]] = typer.Option(
        None,
        "--manual",
        "-m",
        help="手工追加候选模型 ID（支持逗号分隔或重复传入）",
    ),
    manual_file: Optional[Path] = typer.Option(
        None,
        "--manual-file",
        help="本地手工候选清单文件路径（支持 .txt / .yaml / .json）",
    ),
    hardware_profile: str = typer.Option(
        "gpu",
        "--hardware-profile",
        help="硬件档位预设：gpu / cpu_8c / cpu_4c",
    ),
    device: str = typer.Option(
        "auto",
        "--device",
        help="推理设备：auto / cuda / cuda:N / cpu",
    ),
    cpu_threads: Optional[int] = typer.Option(
        None,
        "--cpu-threads",
        help="覆盖子进程 CPU 线程数",
    ),
    cuda_visible_devices: Optional[str] = typer.Option(
        None,
        "--cuda-visible-devices",
        help="覆盖传给隔离 worker 子进程的 CUDA_VISIBLE_DEVICES",
    ),
    gate_config: Optional[Path] = typer.Option(
        None,
        "--gate-config",
        help="自定义决策闸门阈值 JSON/YAML 文件路径",
    ),
    ledger: Optional[Path] = typer.Option(
        None,
        "--ledger",
        help="评测历史账本路径（默认 ~/.jfox-eval/model_radar_ledger.json）",
    ),
    archive_dir: Optional[Path] = typer.Option(
        None,
        "--archive-dir",
        help="本次巡检对比报告与提案预览归档目录（默认 ~/.jfox-eval/reports/<YYYY-MM-DD>）",
    ),
    repo: str = typer.Option(
        "zhuxixi/jfox",
        "--repo",
        help="接收模型升级提案的目标 GitHub 仓库（owner/repo）",
    ),
    label: Optional[List[str]] = typer.Option(
        None,
        "--label",
        help="提案 Issue 附加标签（可重复传入，默认 model-radar）",
    ),
    max_candidates: Optional[int] = typer.Option(
        None,
        "--max-candidates",
        help="单轮最多实测的候选模型数量上限（可选，防止单月突发过多候选超时）",
    ),
    timeout_seconds: int = typer.Option(
        600,
        "--timeout-seconds",
        help="单个候选模型隔离实测硬超时秒数",
    ),
    radar_timeout_seconds: Optional[float] = typer.Option(
        None,
        "--radar-timeout-seconds",
        help="覆盖模型雷达外部元数据单次 HTTP 请求超时秒数",
    ),
    offline: bool = typer.Option(
        False,
        "--offline",
        help="严格离线模式：禁止一切网络发现与权重下载，仅使用本地缓存",
    ),
    allow_remote_code: bool = typer.Option(
        False,
        "--allow-remote-code",
        help="允许信任远程模型代码（默认关闭）",
    ),
    allow_unlisted_license: Optional[bool] = typer.Option(
        None,
        "--allow-unlisted-license/--no-allow-unlisted-license",
        help="覆盖配置中的非白名单协议放行开关",
    ),
    cleanup_unselected_cache: bool = typer.Option(
        True,
        "--cleanup-unselected-cache/--no-cleanup-unselected-cache",
        help="单模型评测后是否安全清理本轮新下载且未入选的权重缓存（默认开启）",
    ),
    propose_manual_review: bool = typer.Option(
        True,
        "--propose-manual-review/--no-propose-manual-review",
        help="对高潜 needs_manual_review（如高未标注率待补标）是否也触发人工复核提案",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="干跑预览模式：完整走完发现、评测与生成提案正文，不向 GitHub 创建 Issue 且默认不改写账本",
    ),
    record_in_dry_run: bool = typer.Option(
        False,
        "--record-in-dry-run",
        help="在 --dry-run 模式下仍允许回写评测历史账本（默认关闭）",
    ),
    check_github_in_dry_run: bool = typer.Option(
        False,
        "--check-github-in-dry-run",
        help="在 --dry-run 模式下仍执行只读 GitHub 历史提案去重查询（绝不创建 Issue）",
    ),
    fail_on_partial_error: bool = typer.Option(
        False,
        "--fail-on-partial-error",
        help="存在单模型失败或单条提案错误时以退出码 1 退出（供运维告警）",
    ),
    output_format: str = typer.Option(
        "markdown",
        "--format",
        "-f",
        help="输出格式：markdown / json",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="JSON 输出快捷方式（等价于 --format json）",
    ),
    output: Optional[Path] = typer.Option(
        None,
        "--output",
        "-o",
        help="将本次巡检汇总报告原子写入指定文件路径",
    ),
) -> None:
    """运行无头月度模型巡检编排（无新候选静默退出 0，单模型故障不中断）。"""
    fmt = "json" if json_output else output_format.strip().lower()
    if fmt not in ("markdown", "json"):
        _fail(f"不支持的输出格式 {output_format!r}，仅允许: markdown, json", fmt)

    try:
        from .radar_run import (
            DEFAULT_PROPOSAL_LABELS,
            format_radar_run_markdown,
            radar_run_report_to_dict,
            run_radar_monthly,
        )

        eff_labels = tuple(label) if label else DEFAULT_PROPOSAL_LABELS
        report = run_radar_monthly(
            golden_path=golden,
            corpus_dir=corpus,
            baseline_path=baseline,
            baseline_model=baseline_model,
            config_path=config,
            manual_models=tuple(manual or ()),
            manual_file=manual_file,
            hardware_profile=hardware_profile,
            device=device,
            cpu_threads=cpu_threads,
            cuda_visible_devices=cuda_visible_devices,
            gate_config_path=gate_config,
            ledger_path=ledger,
            archive_dir=archive_dir,
            repo=repo,
            labels=eff_labels,
            max_candidates=max_candidates,
            timeout_seconds=timeout_seconds,
            radar_timeout_seconds=radar_timeout_seconds,
            offline=offline,
            allow_remote_code=allow_remote_code,
            allow_unlisted_license=allow_unlisted_license,
            cleanup_unselected_cache=cleanup_unselected_cache,
            propose_manual_review=propose_manual_review,
            dry_run=dry_run,
            record_in_dry_run=record_in_dry_run,
            check_github_in_dry_run=check_github_in_dry_run,
            fail_on_partial_error=fail_on_partial_error,
        )

        if fmt == "json":
            rendered = json.dumps(
                radar_run_report_to_dict(report),
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            )
        else:
            rendered = format_radar_run_markdown(report)

        if output is not None:
            _atomic_write_text(output, rendered.rstrip("\n") + "\n")
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), fmt)

    if fmt == "json":
        _json_console.print(rendered, soft_wrap=True)
    else:
        print(rendered, end="")

    if report.exit_code != 0:
        raise typer.Exit(report.exit_code)
