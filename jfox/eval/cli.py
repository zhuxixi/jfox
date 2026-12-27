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
