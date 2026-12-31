"""CLI 主程序"""

import codecs
import json
import logging
import math
import os
import queue
import re
import shlex
import shutil
import site
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple, Union

import yaml

# Windows 下强制 UTF-8 输出，避免中文乱码
if sys.platform == "win32":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

# 过滤 networkx 的 backend 警告
warnings.filterwarnings(
    "ignore", category=RuntimeWarning, message="networkx backend defined more than once"
)

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.tree import Tree

from . import __version__, note
from .add_dedup import DuplicateNoteError
from .config import config, current_kb_name
from .global_config import TEST_KB_PREFIXES
from .kb_manager import get_kb_manager
from .models import (
    VALID_PERMANENT_STATUSES,
    VALID_PERMANENT_SUBTYPES,
    NoteType,
    PermanentStatus,
    normalize_permanent_status,
    normalize_permanent_subtype,
    validate_as_of,
)
from .template import TemplateManager, TemplateNotFoundError, TemplateRenderError
from .template_cli import template_app

# 笔记类型动态文案（枚举驱动，新增类型自动覆盖错误消息与 help 文本）
_NOTE_TYPE_VALUES = ", ".join(t.value for t in NoteType)
_NOTE_TYPE_SLASH = "/".join(t.value for t in NoteType)
_PERMANENT_SUBTYPE_SLASH = "/".join(VALID_PERMANENT_SUBTYPES)
_PERMANENT_STATUS_SLASH = "/".join(VALID_PERMANENT_STATUSES)

# 配置日志
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)

# 抑制第三方库的 INFO/DEBUG 日志，避免污染 CLI 输出
for _lib in (
    "sentence_transformers",
    "torch",
    "chromadb",
    "tqdm",
    "urllib3",
    "watchdog",
    "PIL",
):
    logging.getLogger(_lib).setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

# config set 支持的配置项
_VALID_CONFIG_KEYS = {
    "device",
    "embedding_model",
    "batch_size",
    "embedding_allow_remote_code",
    "embedding_dtype",
}

# 创建应用
app = typer.Typer(
    name="jfox",
    help="JFox - Zettelkasten 知识管理 CLI",
    add_completion=False,
)


def _version_callback(value: bool):
    if value:
        print(f"jfox {__version__}")
        raise typer.Exit()


@app.callback()
def _main(
    version: bool = typer.Option(
        None,
        "--version",
        "-V",
        help="显示版本号",
        callback=_version_callback,
        is_eager=True,
    ),
):
    pass


# 添加子命令
app.add_typer(template_app, name="template", help="Manage note templates")

# Model 下载子命令
model_app = typer.Typer(name="model", help="模型管理")
app.add_typer(model_app, name="model", help="模型管理")

# Auto-summary 子命令组（Claude Code 会话定时自动总结）
from .auto_summary.cli import auto_summary_app  # noqa: E402

app.add_typer(auto_summary_app, name="auto-summary")

# Backup 子命令组（KB 滚动备份/恢复：daemon 定时 + 手动 run/restore）
from .backup.cli import backup_app  # noqa: E402

app.add_typer(backup_app, name="backup", help="KB 滚动备份/恢复")

# Fragments 子命令组（查看 Hook 采集的 session 碎片）
from .fragment.cli import fragments_app  # noqa: E402

app.add_typer(fragments_app, name="fragments", help="查看 Hook 采集的 session 碎片")

# Prompts 子命令组（记录与判断用户 prompt，#399）
from .prompts.cli import prompts_app  # noqa: E402

app.add_typer(prompts_app, name="prompts", help="记录与判断用户 prompt（gem-synth 重构）")

# Candidates 子命令组（候选知识宝石，#399 已从 gem_synth 解耦）
from .candidates.cli import candidates_app  # noqa: E402

app.add_typer(candidates_app, name="candidates", help="查看候选知识宝石（待 L5 审阅）")

# gem-synth 合成进度子命令已随自动合成退役（#399）
# bookshelf 子命令组（好书资产管理）
from .bookshelf.cli import bookshelf_app  # noqa: E402

app.add_typer(bookshelf_app, name="bookshelf", help="管理好书书架：PDF + 抽取 bundle + 元数据")

# MOC 子命令组（只在命令注册区加载，避免引入向量和图谱重依赖）
from .moc.cli import moc_app  # noqa: E402

app.add_typer(moc_app, name="moc", help="诊断和维护 MOC 结构层")

# Similarity 子命令组（S2 判重基线，延迟加载重依赖）
from .similarity_cli import similarity_app  # noqa: E402

app.add_typer(similarity_app, name="similarity", help="查看相似度基线并判定候选笔记")

# Mount 子命令组（#536 只读挂载外部 / Git 知识库）
from .mount.cli import mount_app  # noqa: E402

app.add_typer(mount_app, name="mount", help="只读挂载外部 / Git 知识库管理")

# Git-Sync 子命令组（#702 定时 Git 自动 commit/push 与挂载自动拉取）
from .git_sync.cli import git_sync_app  # noqa: E402

app.add_typer(git_sync_app, name="git-sync", help="Git 托管知识库定时自动同步与只读挂载自动拉取")

# Eval 子命令组（#719 多模型隔离实测、BM25 盲区归因与切换决策闸门）
from .eval.cli import eval_app  # noqa: E402

app.add_typer(eval_app, name="eval", help="检索质量评测与多模型隔离实测")

console = Console(legacy_windows=False)


def _guard_writable_cli(
    kb: Optional[str],
    *,
    output_format: str,
    operation: str,
) -> None:
    """CLI 写命令只读护栏（#536）：拒绝写入只读挂载库，--json 输出 code='kb_readonly'。"""
    from .mount.guard import ReadOnlyKnowledgeBaseError, assert_kb_writable

    try:
        assert_kb_writable(kb, operation=operation)
    except ReadOnlyKnowledgeBaseError as exc:
        if output_format == "json":
            print(output_json({"success": False, "code": "kb_readonly", "error": str(exc)}))
        else:
            console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(1)


def output_json(data: dict) -> str:
    """输出 JSON 格式"""
    return json.dumps(data, ensure_ascii=False, indent=2)


def _print_embed_refusal(output_format: str, context: str):
    """#519 显式语义入口拒绝：JSON 结构化错误（stdout）/ 人类模式 stderr。"""
    from .embedding_backend import format_embed_hint

    hint = format_embed_hint(context)
    if output_format == "json":
        print(output_json({"success": False, "code": "embed_dependency_missing", "error": hint}))
    else:
        import sys

        print(f"✗ {hint}", file=sys.stderr)


def _clean_optional_dtype(value: Any) -> Optional[str]:
    """规整可选 loaded_dtype 字符串（非字符串或空串返回 None）。"""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _status_backend_payload(local: dict, daemon_info: Optional[dict]) -> dict:
    """#363 / #777 组装 status 的 backend 块（纯函数，json/yaml/table 三态共用）。

    daemon 在跑时它就是 embedding 的真实服务方，用其自报值覆盖本地快照；
    否则退回进程内 backend 快照，并用 source 标明可信度。
    """
    if daemon_info is not None:
        return {
            "type": daemon_info.get("device") or "unknown",
            "model": daemon_info.get("model") or "unknown",
            "dimension": daemon_info.get("dimension"),
            "source": "daemon",
            "loaded_dtype": _clean_optional_dtype(daemon_info.get("loaded_dtype")),
        }

    device = local.get("type") or "unknown"
    if local.get("loaded"):
        return {
            "type": device,
            "model": local.get("model"),
            "dimension": local.get("dimension"),
            "source": "local",
            "loaded_dtype": _clean_optional_dtype(local.get("loaded_dtype")),
        }
    return {
        "type": device,
        "model": local.get("model") or "auto (未加载)",
        "dimension": None,
        "source": "unloaded",
        "loaded_dtype": None,
    }


def _display_dimension(value: Optional[int]) -> str:
    """维度显示：None→unknown；0 与正整数照常显示（degraded daemon 上报 0）。"""
    return "unknown" if value is None else str(value)


def _build_index_model_fingerprint_payload(
    state: Optional[dict],
    *,
    current: Optional[Any] = None,
    observed_dimension: Optional[int] = None,
    index_count: Optional[int] = None,
) -> dict:
    """#718 组装索引模型指纹与一致性状态载荷（纯函数，JSON/table 两态共用）。"""
    from .index_state import (
        UNKNOWN_MODEL_LABEL,
        RuntimeModelIdentity,
        evaluate_index_compatibility,
        extract_index_fingerprint,
    )

    stored = extract_index_fingerprint(state)
    runtime = (
        current
        if isinstance(current, RuntimeModelIdentity)
        else RuntimeModelIdentity(source="unknown")
    )
    check = evaluate_index_compatibility(
        stored,
        runtime,
        observed_dimension=observed_dimension,
        index_count=index_count,
    )
    return {
        "indexed_model": stored.embedding_model or UNKNOWN_MODEL_LABEL,
        "indexed_fingerprint": stored.adapter_fingerprint,
        "indexed_dimension": check.indexed_dimension,
        "current_model": runtime.model,
        "current_fingerprint": runtime.adapter_fingerprint,
        "current_dimension": runtime.dimension,
        "current_source": runtime.source,
        "status": check.status,
        "consistent": check.consistent,
        "mismatch_reasons": list(check.reasons),
    }


def _resolve_readonly_runtime_identity() -> Any:
    """纯只读解析当前运行期模型身份（绝不加载本地模型或下载权重，#718）。"""
    from .daemon.process import get_daemon_status
    from .index_state import RuntimeModelIdentity

    try:
        daemon_info = get_daemon_status()
    except Exception:
        daemon_info = None

    if isinstance(daemon_info, dict):
        raw_model = daemon_info.get("model")
        model_val = (
            raw_model.strip()
            if isinstance(raw_model, str)
            and raw_model.strip()
            and raw_model.strip().lower() not in ("auto", "unknown", "unavailable")
            else None
        )
        raw_fp = daemon_info.get("adapter_fingerprint")
        fp_val = raw_fp.strip() if isinstance(raw_fp, str) and raw_fp.strip() else None
        raw_dim = daemon_info.get("dimension")
        dim_val = (
            raw_dim
            if isinstance(raw_dim, int) and not isinstance(raw_dim, bool) and raw_dim > 0
            else None
        )
        return RuntimeModelIdentity(
            model=model_val,
            adapter_fingerprint=fp_val,
            dimension=dim_val,
            source="daemon",
        )

    try:
        from .embedding_backend import (
            _backend as cached_backend,
        )
        from .embedding_backend import (
            resolve_runtime_identity_from_backend,
        )

        if cached_backend is not None and getattr(cached_backend, "model", None) is not None:
            return resolve_runtime_identity_from_backend(cached_backend)
    except Exception:
        pass

    cfg_model = str(getattr(config, "embedding_model", "") or "").strip()
    if cfg_model and cfg_model.lower() != "auto":
        from .model_adapter import compute_adapter_fingerprint, resolve_model_profile

        profile = resolve_model_profile(cfg_model)
        dim_val = (
            profile.truncate_dim if profile.truncate_dim is not None else profile.default_dimension
        )
        # 未加载且未探测本地目录的未知自定义模型（source=="fallback"）不猜测适配指纹，
        # 避免与运行端 auto_probe 出的真实指纹误报漂移（#718）。
        fp_val = compute_adapter_fingerprint(profile) if profile.source != "fallback" else None
        return RuntimeModelIdentity(
            model=cfg_model,
            adapter_fingerprint=fp_val,
            dimension=dim_val,
            source="config",
        )

    return RuntimeModelIdentity(source="unknown")


def _peek_vector_store_dimension(vector_store: Any) -> Optional[int]:
    """从已打开的 VectorStore 做一次最佳努力的只读 peek(limit=1) 获取存量维度（#718）。"""
    try:
        coll = getattr(vector_store, "collection", None)
        if coll is None:
            return None
        peek = coll.peek(limit=1)
        embeddings = peek.get("embeddings") if isinstance(peek, dict) else None
        if embeddings is not None and len(embeddings) > 0:
            dim = len(embeddings[0])
            if isinstance(dim, int) and not isinstance(dim, bool) and dim > 0:
                return dim
    except Exception:
        pass
    return None


def _build_daemon_index_consistency(info: Optional[dict]) -> Optional[dict]:
    """纯只读比对运行中 daemon 与当前默认库 .zk/index_state.json 的指纹一致性（#718）。"""
    if not isinstance(info, dict):
        return None
    from .config import ZKConfig
    from .index_state import (
        UNKNOWN_MODEL_LABEL,
        RuntimeModelIdentity,
        evaluate_index_compatibility,
        extract_index_fingerprint,
        load_index_state,
    )
    from .model_adapter import detect_daemon_drift, resolve_model_profile

    raw_model = info.get("model")
    model_val = (
        raw_model.strip()
        if isinstance(raw_model, str)
        and raw_model.strip()
        and raw_model.strip().lower() not in ("auto", "unknown", "unavailable")
        else None
    )
    raw_fp = info.get("adapter_fingerprint")
    fp_val = raw_fp.strip() if isinstance(raw_fp, str) and raw_fp.strip() else None
    raw_dim = info.get("dimension")
    dim_val = (
        raw_dim
        if isinstance(raw_dim, int) and not isinstance(raw_dim, bool) and raw_dim > 0
        else None
    )
    runtime = RuntimeModelIdentity(
        model=model_val,
        adapter_fingerprint=fp_val,
        dimension=dim_val,
        source="daemon",
    )

    search_engine = info.get("search_engine")
    target_kb = (
        search_engine.get("kb")
        if isinstance(search_engine, dict) and isinstance(search_engine.get("kb"), str)
        else None
    )
    target_cfg = config
    if target_kb:
        try:
            from .global_config import get_global_config_manager

            entry = get_global_config_manager().get_kb_entry(target_kb)
            if entry is not None:
                target_cfg = ZKConfig.for_entry(entry)
        except Exception:
            pass
    else:
        try:
            target_kb = current_kb_name()
        except Exception:
            target_kb = config.base_dir.name

    state = load_index_state(target_cfg)
    stored = extract_index_fingerprint(state)
    chroma_count = (
        search_engine.get("chroma_count")
        if isinstance(search_engine, dict)
        and isinstance(search_engine.get("chroma_count"), int)
        and not isinstance(search_engine.get("chroma_count"), bool)
        else None
    )
    check = evaluate_index_compatibility(stored, runtime, index_count=chroma_count)

    cfg_model = str(getattr(config, "embedding_model", "") or "").strip()
    candidate_profile = (
        resolve_model_profile(cfg_model) if cfg_model and cfg_model.lower() != "auto" else None
    )
    expected_profile = (
        candidate_profile
        if candidate_profile is not None and candidate_profile.source != "fallback"
        else None
    )
    config_drift = detect_daemon_drift(
        cfg_model or None,
        expected_profile,
        model_val,
        fp_val,
    )

    payload: Dict[str, Any] = {
        "kb": target_kb,
        "indexed_model": stored.embedding_model or UNKNOWN_MODEL_LABEL,
        "indexed_fingerprint": stored.adapter_fingerprint,
        "indexed_dimension": check.indexed_dimension,
        "status": check.status,
        "consistent": check.consistent,
        "mismatch_reasons": list(check.reasons),
    }
    if config_drift:
        payload["config_drift"] = config_drift
    return payload


def _index_status_payload(
    vs_stats: dict,
    bm25_stats: dict,
    state: Optional[dict],
    *,
    model_fingerprint: Optional[dict] = None,
) -> dict:
    """#539 / #718 组装 index status 输出（纯函数，JSON/table 两态共用取数源）。"""
    state = state or {}
    raw_total = vs_stats.get("total_notes") if isinstance(vs_stats, dict) else None
    index_count = (
        raw_total if isinstance(raw_total, int) and not isinstance(raw_total, bool) else None
    )
    fp_block = (
        model_fingerprint
        if isinstance(model_fingerprint, dict)
        else _build_index_model_fingerprint_payload(state, index_count=index_count)
    )
    return {
        "vector_store": vs_stats,
        "bm25_indexed": bm25_stats.get("indexed", 0),
        "last_rebuild": state.get("last_rebuild"),
        "last_repair": state.get("last_repair"),
        "last_repair_repaired": state.get("repaired"),
        "last_repair_removed": state.get("removed"),
        "model_fingerprint": fp_block,
    }


def _write_path_warnings(vs) -> dict:
    """#620 / #718 写路径告警字段（add / edit / repair JSON 共用；条件写入，空值不出现）。

    入参 duck-typed：缺属性、值为 None 或非字符串（如未显式置空的 MagicMock）均视为无告警。
    """
    warnings = {}
    dim_warning = getattr(vs, "last_dimension_warning", None)
    if isinstance(dim_warning, str) and dim_warning:
        warnings["vector_dimension_warning"] = dim_warning
    embed_warning = getattr(vs, "last_embed_warning", None)
    if isinstance(embed_warning, str) and embed_warning:
        warnings["semantic_index_warning"] = embed_warning
    return warnings


def _print_repair_id_list(label: str, ids: List[str]) -> None:
    """repair table 输出的 id 列表（最多 5 条，与 verify 一致）。"""
    if not ids:
        return
    console.print(f"\n[green]{label} ({len(ids)}):[/green]")
    for nid in ids[:5]:
        console.print(f"  - {nid}")
    if len(ids) > 5:
        console.print(f"  ... and {len(ids) - 5} more")


def _embed_warning_payload(engine) -> dict:
    """#519 降级 warnings 数组元素（fallback=keyword：搜索类降级）。"""
    return {
        "code": "embedding_unavailable",
        "message": engine.last_embed_warning,
        "fallback": "keyword",
    }


@app.command()
def init(
    name: Optional[str] = typer.Option(None, "--name", "-n", help="知识库名称（默认: default）"),
    path: Optional[str] = typer.Option(
        None, "--path", "-p", help="知识库路径（默认: ~/.zettelkasten/<name>/）"
    ),
    description: Optional[str] = typer.Option(None, "--desc", "-d", help="知识库描述"),
    set_default: Optional[bool] = typer.Option(
        None,
        "--default/--no-default",
        help="设为默认知识库（默认：仅 default 库切换当前指针）",
    ),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """
    初始化知识库

    创建一个新的知识库并注册到全局配置。

    示例:
        jfox init                          # 初始化默认知识库（~/.zettelkasten/default/）
        jfox init --name work              # 创建名为 work 的知识库（~/.zettelkasten/work/）
        jfox init --name personal --desc "个人笔记"
    """
    try:
        # 向后兼容：--json 快捷方式
        if json_output:
            output_format = "json"

        kb_name = name or "default"
        manager = get_kb_manager()

        # 如果知识库已存在，提示错误
        if manager.config_manager.kb_exists(kb_name):
            result = {
                "success": False,
                "error": f"Knowledge base '{kb_name}' already exists. Use 'jfox kb list' to see all knowledge bases.",
            }
            if output_format == "json":
                print(output_json(result))
            else:
                console.print(f"[red]✗[/red] Knowledge base '{kb_name}' already exists")
                console.print("[dim]Use 'jfox kb list' to see all knowledge bases[/dim]")
            raise typer.Exit(1)

        # 确定路径
        path_obj = Path(path) if path else None

        # 用户显式指定路径时，验证必须在管理目录下
        if path_obj is not None:
            from jfox.global_config import DEFAULT_KB_PATH

            resolved = path_obj.expanduser().resolve()
            kb_root = DEFAULT_KB_PATH.resolve()
            try:
                resolved.relative_to(kb_root)
            except ValueError:
                result = {
                    "success": False,
                    "error": (
                        f"Path '{resolved}' is outside managed directory "
                        f"'{kb_root}'. All knowledge bases must be under {kb_root}/"
                    ),
                }
                if output_format == "json":
                    print(output_json(result))
                else:
                    console.print(f"[red]✗[/red] {result['error']}")
                raise typer.Exit(1)

        # 决定是否切换全局 current 指针（#584：显式 flag 优先，未指定时仅 default 库切换）
        from .kb_manager import should_switch_default

        switch_default = should_switch_default(kb_name, set_default)

        # 创建知识库
        success, message = manager.create(
            name=kb_name, path=path_obj, description=description, set_as_default=switch_default
        )

        if success:
            result = {
                "success": True,
                "message": message,
                "name": kb_name,
            }

            if output_format == "json":
                print(output_json(result))
            else:
                _print_action_table(
                    "init",
                    {
                        "KB": kb_name,
                    },
                )
                if switch_default:
                    console.print("[dim]  This is now your default knowledge base[/dim]")
        else:
            result = {
                "success": False,
                "error": message,
            }
            if output_format == "json":
                print(output_json(result))
            else:
                console.print(f"[red]✗[/red] {message}")
            raise typer.Exit(1)

    except typer.Exit:
        raise
    except Exception as e:
        result = {
            "success": False,
            "error": str(e),
        }
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _print_action_table(action: str, fields: dict):
    """打印紧凑的操作结果表格（单行）"""
    table = Table(show_header=True, box=None, padding=(0, 2))
    table.add_column("Action", style="green")
    for key in fields:
        table.add_column(key)
    table.add_row(action, *[str(v) for v in fields.values()])
    console.print(table)


def find_note_id_by_title_or_id(
    title_or_id: str, all_notes: Optional[list] = None
) -> Optional[str]:
    """通过标题或ID查找笔记

    匹配优先级：精确ID → 精确标题 → 标题包含

    当 all_notes 未提供时，使用 NoteIndex 直接查找，避免全量加载。
    all_notes 参数保留用于向后兼容。
    """
    if all_notes is not None:
        # 向后兼容：调用者已提供全量列表（同名精确标题按确定性优先级选优，#470）
        from .note_index import title_priority_key

        title_lower = title_or_id.lower()
        exact_title_matches = []
        contains_match = None
        for n in all_notes:
            if n.id == title_or_id:
                return n.id
            if n.title.lower() == title_lower:
                exact_title_matches.append(n)
            elif contains_match is None and title_lower in n.title.lower():
                contains_match = n.id
        if exact_title_matches:
            return max(exact_title_matches, key=title_priority_key).id
        return contains_match

    # 通过 NoteIndex 直接查找
    from .note_index import get_note_index

    idx = get_note_index()

    # 精确 ID
    meta = idx.find_by_id(title_or_id)
    if meta:
        return meta.id

    # 精确标题
    meta = idx.find_by_title(title_or_id)
    if meta:
        return meta.id

    # 标题包含
    title_lower = title_or_id.lower()
    for meta in idx.get_all_meta():
        if title_lower in meta.title.lower():
            return meta.id

    return None


def _format_link_warnings(unresolved: List[str], ambiguous: List[str]) -> Optional[str]:
    """合并未解析链接与同名歧义链接的告警文案；均为空时返回 None（#470）。"""
    parts: List[str] = []
    if unresolved:
        parts.append(f"Unresolved links: {', '.join(unresolved)}")
    if ambiguous:
        parts.append(f"Ambiguous links (use [[ID|Title]] to pin): {'; '.join(ambiguous)}")
    return "; ".join(parts) if parts else None


def resolve_link_target(
    candidates: List[str],
    *,
    ambiguities: Optional[List[str]] = None,
) -> Optional[str]:
    """按候选顺序解析 wiki-link 目标。

    对每个候选依次试「精确 ID → 精确标题（大小写不敏感）」；命中即返回。
    全部候选都不中时，**只对 candidates[0]（完整原文）做带守卫的唯一子串兜底**——
    不对 `#` 前缀做子串匹配（#458），且长度 < 3 字符或命中 ≥ 2 条笔记时一律拒配
    进入 unresolved，防止随索引顺序静默指向无关笔记（#576）。

    副作用（#470）：当精确标题命中多条未归档笔记（或全部归档时的多条同名笔记）时，
    若调用方传入 `ambiguities` 列表则把去重后的歧义摘要追加进该列表（供 `--json`
    与汇总输出消费，不再刷屏 logger）；未传 `ambiguities` 时直接打一条 `logger.warning`。

    Args:
        candidates: split_wiki_target 产出的候选列表（顺序即优先级）
        ambiguities: 可选输出列表，用于收集同名标题歧义摘要（保序去重）

    Returns:
        命中的 note id，或 None（悬空）
    """
    from .note_index import get_note_index, match_unique_substring_target

    if not candidates:
        return None

    idx = get_note_index()
    for candidate in candidates:
        if not candidate:
            continue
        meta = idx.find_by_id(candidate)
        if meta:
            return meta.id
        meta = idx.find_by_title(candidate)
        if meta:
            find_all = getattr(idx, "find_all_by_title", None)
            if callable(find_all):
                matches = find_all(candidate)
                if isinstance(matches, list) and len(matches) > 1:
                    active_matches = [m for m in matches if not getattr(m, "archived", False)]
                    ambiguous_pool = active_matches if active_matches else matches
                    if len(ambiguous_pool) > 1:
                        candidates_desc = ", ".join(
                            f"{m.id}:{getattr(getattr(m, 'type', None), 'value', '?')}"
                            for m in ambiguous_pool
                        )
                        summary = (
                            f"'{candidate}' → {meta.id} "
                            f"({getattr(getattr(meta, 'type', None), 'value', '?')}) "
                            f"among {len(ambiguous_pool)} notes ({candidates_desc})"
                        )
                        if ambiguities is not None:
                            if summary not in ambiguities:
                                ambiguities.append(summary)
                        else:
                            logger.warning(
                                "Ambiguous wiki-link title %s; use [[%s|%s]] to pin explicitly",
                                summary,
                                meta.id,
                                candidate,
                            )
            return meta.id

    # 子串兜底：只对完整原文，且要求长度 >= 3 并全局唯一命中（#458/#576）
    return match_unique_substring_target(
        candidates[0],
        ((meta.id, meta.title) for meta in idx.get_all_meta()),
    )


def resolve_wiki_links(
    content: str,
    self_id: Optional[str] = None,
    *,
    ambiguities: Optional[List[str]] = None,
) -> Tuple[List[str], List[str]]:
    """统一解析正文 wiki links：先剥离代码块/注释，再解析，过滤自链并去重。

    规则（edit/add/rebuild 三路径共用，杜绝规则漂移）：
    1. _strip_wiki_link_exclusions 剥离 fenced code block / HTML 注释 / inline code
    2. resolve_link_target 候选序匹配（完整原文 → # 前缀逐候选精确 ID/标题，
       子串兜底只对完整原文）
    3. target_id == self_id 跳过（自链过滤）
    4. resolved 去重（保序）
    5. 找不到目标的进 unresolved（记录完整原文，保持用户可读）

    Args:
        content: 笔记正文（原文，不会被修改）
        self_id: 当前笔记 ID，用于自链过滤；add 场景传 None（新笔记尚未入索引，
                 resolve_link_target 不可能命中自身）
        ambiguities: 可选输出列表，透传给 resolve_link_target 收集同名歧义摘要（即使命中自身被自链过滤仍保留歧义提示）

    Returns:
        (resolved_links, unresolved_titles)
    """
    from .note_index import _strip_wiki_link_exclusions, extract_wiki_link_targets

    stripped = _strip_wiki_link_exclusions(content)
    resolved_links: List[str] = []
    unresolved: List[str] = []
    for candidates in extract_wiki_link_targets(stripped):
        local_ambig: Optional[List[str]] = [] if ambiguities is not None else None
        target_id = resolve_link_target(candidates, ambiguities=local_ambig)
        if target_id:
            # 即使命中的首选条目恰为自身（自链过滤），仍保留同名歧义提示以便用户改用 [[ID|Title]] 指向另一条同名笔记（#470）
            if ambiguities is not None and local_ambig:
                for item in local_ambig:
                    if item not in ambiguities:
                        ambiguities.append(item)
            if target_id == self_id:
                continue
            if target_id not in resolved_links:
                resolved_links.append(target_id)
        else:
            # 报告完整原文（candidates[0]），保持用户可读
            unresolved.append(candidates[0])
    return resolved_links, unresolved


def merge_edit_links(
    existing_links: Iterable[str],
    old_body_links: Iterable[str],
    new_body_links: Iterable[str],
) -> List[str]:
    """三方合并 edit 后的正向链接：保留 frontmatter 独有链接，移除正文主动删链，去重保序（#470）。

    - 在 old_body_links 中但不在 new_body_links 中的链接：视为正文主动删除 → 移除；
    - 在 existing_links 中且不在上述删链集合中的链接（含仅存在于 frontmatter 的手工链接）：保留；
    - new_body_links 中新增的链接：按正文出现顺序追加。
    """
    new_body_dedup = list(dict.fromkeys(new_body_links))
    new_body_set = set(new_body_dedup)
    removed_from_body = set(old_body_links) - new_body_set

    merged: List[str] = []
    seen = set()
    for link_id in existing_links:
        if link_id in removed_from_body or link_id in seen:
            continue
        seen.add(link_id)
        merged.append(link_id)
    for link_id in new_body_dedup:
        if link_id not in seen:
            seen.add(link_id)
            merged.append(link_id)
    return merged


def diff_links(old_links: Iterable[str], new_links: Iterable[str]) -> Tuple[List[str], List[str]]:
    """Return (added, removed) link deltas, order-preserving and dedup-safe (#577).

    `added` follows `new_links` order, `removed` follows `old_links` order.
    Duplicate inputs collapse to their first occurrence, so callers may pass
    raw lists without pre-normalising them.
    """
    old_order = list(old_links)
    new_order = list(new_links)
    old_set = set(old_order)
    new_set = set(new_order)
    added = [link for link in dict.fromkeys(new_order) if link not in old_set]
    removed = [link for link in dict.fromkeys(old_order) if link not in new_set]
    return added, removed


def _attach_permanent_meta(payload: Dict[str, Any], n: note.Note) -> Dict[str, Any]:
    """将永久笔记的非空/非默认原型与生命周期字段附加到 JSON 响应载荷（#736）。"""
    if n.type != NoteType.PERMANENT:
        return payload
    if n.subtype:
        payload["subtype"] = n.subtype
    if n.status and n.status != PermanentStatus.ACTIVE.value:
        payload["status"] = n.status
    if n.superseded_by:
        payload["superseded_by"] = n.superseded_by
    if n.deprecated_reason:
        payload["deprecated_reason"] = n.deprecated_reason
    if n.as_of:
        payload["as_of"] = n.as_of
    return payload


def _validate_filter_status(status: Optional[str], note_type: Optional[str]) -> Optional[str]:
    """校验 list/search 的 --status 筛选参数（#736，兼容 --type candidate 的 pending/rejected）。"""
    if status is None:
        return None
    norm = status.strip().lower()
    if not norm:
        return None
    if note_type and note_type.strip().lower() == NoteType.CANDIDATE.value:
        if norm in ("pending", "rejected"):
            return norm
    return normalize_permanent_status(norm)


def _format_search_meta_badges(r: Dict[str, Any]) -> str:
    """构造 search table 输出的永久笔记原型与状态徽标（Rich markup 已安全转义，#736）。"""
    from rich.markup import escape as rich_escape

    meta = r.get("metadata") if isinstance(r.get("metadata"), dict) else {}
    subtype = r.get("subtype") or meta.get("subtype")
    status = r.get("status") or meta.get("status")
    superseded_by = r.get("superseded_by") or meta.get("superseded_by")

    parts: List[str] = []
    if subtype:
        parts.append(f"[blue]\\[{rich_escape(str(subtype))}][/blue]")
    if status == PermanentStatus.HYPOTHESIS.value:
        parts.append("[bold yellow]\\[hypothesis][/bold yellow]")
    elif status == PermanentStatus.DEPRECATED.value:
        if superseded_by:
            parts.append(f"[dim]\\[deprecated → {rich_escape(str(superseded_by))}][/dim]")
        else:
            parts.append("[dim]\\[deprecated][/dim]")
    return (" " + " ".join(parts)) if parts else ""


def _edit_result_note(n: note.Note) -> Dict[str, Any]:
    """Assemble the `note` payload of edit's --json response (#577).

    Mirrors add's `note` shape and adds backlinks so callers can verify links
    in a single call. Lists are copied: the caller must not be able to mutate
    the Note through the response payload.
    """
    payload: Dict[str, Any] = {
        "id": n.id,
        "title": n.title,
        "type": n.type.value,
        "filepath": str(n.filepath),
        "links": list(n.links or []),
        "backlinks": list(n.backlinks or []),
    }
    return _attach_permanent_meta(payload, n)


def _rebuild_backlinks_impl(output_format: str = "table") -> Dict[str, Any]:
    """重新计算所有笔记的 links 和 backlinks。

    全量加载笔记，解析正文中的 [[...]] 链接，按标题/ID 解析目标笔记，
    更新每篇笔记 frontmatter 中的 links 和 backlinks 字段。forward links 采用
    合并策略：保留现有 frontmatter 链接，同时把正文新解析出的合法链接加入进去，
    避免静默删除用户手写链接；backlinks 根据合并后的 forward links 重新计算。
    只有发生变化的笔记才会被重新写入文件，避免无意义的 I/O。

    Args:
        output_format: 输出格式，用于控制是否在控制台打印进度信息

    Returns:
        统计信息字典，包含 backlinks_rebuilt, backlinks_updated, backlinks_total,
        backlinks_failed, backlinks_skipped, unresolved_links 等字段
    """
    if output_format != "json":
        console.print("[yellow]Rebuilding backlinks...[/yellow]")

    # 加载所有笔记（不设硬上限，#563）
    notes = note.list_notes(limit=None, include_deprecated=True)
    total = len(notes)

    if total == 0:
        return {
            "backlinks_rebuilt": True,
            "backlinks_updated": 0,
            "backlinks_total": 0,
            "backlinks_failed": 0,
            "backlinks_skipped": 0,
            "unresolved_links": [],
            "ambiguous_links": [],
        }

    # 构建 id -> note 映射，用于后续 backlinks 计算
    note_by_id = {n.id: n for n in notes}

    # 第一阶段：解析每篇笔记的 wiki links，过滤自链接；按标题去重收集同名歧义（#470）
    parsed_links: Dict[str, List[str]] = {n.id: [] for n in notes}
    unresolved: List[str] = []
    ambiguous_links: List[str] = []

    for n in notes:
        # 统一解析规则（剥离→自链过滤→去重，见 #511）
        parsed, unres = resolve_wiki_links(n.content, self_id=n.id, ambiguities=ambiguous_links)
        for target_id in parsed:
            # 存在性对账兜底：索引命中但文件系统无此笔记时视为悬空
            if target_id in note_by_id:
                parsed_links[n.id].append(target_id)
            else:
                unresolved.append(target_id)
        unresolved.extend(unres)

    # 第二阶段：合并现有 forward links 与解析出的 links，然后重新计算 backlinks
    merged_links: Dict[str, List[str]] = {}
    new_backlinks: Dict[str, List[str]] = {n.id: [] for n in notes}
    for n in notes:
        # 保留用户手写的 forward links，同时加入正文解析出的合法链接
        merged = sorted(set(n.links + parsed_links[n.id]))
        merged_links[n.id] = merged
        # 只有目标笔记真实存在时才生成反向链接
        for target_id in merged:
            if target_id in note_by_id and n.id not in new_backlinks[target_id]:
                new_backlinks[target_id].append(n.id)

    # 第三阶段：比较并写回变化的笔记
    # #561：写回走 apply_backlinks（重读→分歧检测→原子写），并发改动不再被快照覆盖。
    # 注意：不得原地修改 n.links / n.backlinks——分歧检测以快照为比对基准（D8）。
    updated_count = 0
    failed_count = 0
    skipped_count = 0

    for n in notes:
        new_links_sorted = merged_links[n.id]
        new_backlinks_sorted = sorted(new_backlinks[n.id])

        if sorted(n.links) != new_links_sorted or sorted(n.backlinks) != new_backlinks_sorted:
            try:
                status = note.apply_backlinks(n, new_links_sorted, new_backlinks_sorted)
            except Exception as e:
                failed_count += 1
                logger.warning(
                    f"Failed to write backlinks for note {n.id} during backlinks rebuild: {e}"
                )
                continue
            if status == "updated":
                updated_count += 1
            elif status == "skipped":
                # 并发修改/文件缺失：正常竞态非故障，下轮 rebuild 自愈（D7）
                skipped_count += 1
            elif status == "error":
                failed_count += 1
                logger.warning(
                    f"Failed to write backlinks for note {n.id} during backlinks rebuild"
                )
            # "unchanged"：并发方已写入目标值，不计数

    # 去重未解析链接并保持顺序
    seen_unresolved = set()
    unresolved_unique = []
    for link_text in unresolved:
        if link_text not in seen_unresolved:
            seen_unresolved.add(link_text)
            unresolved_unique.append(link_text)

    if output_format != "json":
        console.print(
            f"[green]✓[/green] Backlinks rebuilt: {updated_count} note(s) updated / {total} scanned"
        )
        if failed_count > 0:
            console.print(
                f"[yellow]⚠[/yellow] {failed_count} note(s) failed to save during backlinks rebuild"
            )
        if skipped_count > 0:
            console.print(
                f"[dim]Skipped {skipped_count} note(s) "
                f"(concurrent change or missing file; will heal on next rebuild)[/dim]"
            )
        if unresolved_unique:
            console.print(
                f"[yellow]⚠[/yellow] Unresolved links: {', '.join(unresolved_unique[:5])}"
            )
            if len(unresolved_unique) > 5:
                console.print(f"[yellow]  ... and {len(unresolved_unique) - 5} more[/yellow]")
        if ambiguous_links:
            console.print(
                f"[yellow]⚠[/yellow] Ambiguous links (use [[ID|Title]] to pin): "
                f"{'; '.join(ambiguous_links[:5])}"
            )
            if len(ambiguous_links) > 5:
                console.print(f"[yellow]  ... and {len(ambiguous_links) - 5} more[/yellow]")

    return {
        "backlinks_rebuilt": True,
        "backlinks_updated": updated_count,
        "backlinks_total": total,
        "backlinks_failed": failed_count,
        "backlinks_skipped": skipped_count,
        "unresolved_links": unresolved_unique,
        "ambiguous_links": ambiguous_links,
    }


def _test_kb_warning(kb_explicit: bool) -> Optional[str]:
    """#584：未显式指定目标库却落在测试库时的告警文案；不命中返回 None。

    显式指定指 --kb 或 JFOX_KB 环境变量任一存在（CR-A4：JFOX_KB 显式设置
    同样视为用户明确选库，豁免告警）。文案去向由调用方决定：table 模式走
    logger.warning（--json 下被入口 logging.disable 静默），JSON 模式并入
    结果字段 ``kb_warning``（CR-B1：agent/自动化恰恰只能读 JSON）。
    """
    if kb_explicit or os.environ.get("JFOX_KB", "").strip():
        return None
    kb_name = current_kb_name()
    if kb_name.startswith(TEST_KB_PREFIXES):
        return f"写入测试知识库 {kb_name} 且未显式指定 --kb；如非测试请检查 current KB"
    return None


def _add_note_impl(
    content: str,
    title: Optional[str],
    note_type: str,
    tags: Optional[List[str]],
    source: Optional[str],
    output_format: str,
    template: Optional[str] = None,
    topic: Optional[str] = None,
    force: bool = False,
    agent: Optional[str] = None,
    session_path: Optional[str] = None,
    agent_model: Optional[str] = None,
    kb_explicit: bool = False,  # #584：调用方是否显式指定 --kb（末位带默认值，兼容既有位置调用）
    subtype: Optional[str] = None,
    status: Optional[str] = None,
    as_of: Optional[str] = None,
):
    """添加笔记的内部实现"""
    template_subtype: Optional[str] = None
    # 如果指定了模板，使用模板渲染
    if template:
        templates_dir = config.base_dir / ".zk" / "templates"
        template_manager = TemplateManager(templates_dir)

        try:
            # 准备模板变量
            template_vars = {
                "title": title or "",
                "content": content,
                "source": source or "",
                "topic": topic or "",
            }

            # 渲染模板
            rendered = template_manager.render(template, template_vars)

            # 使用渲染结果
            content = rendered["content"]
            if rendered["title"]:
                title = rendered["title"]
            note_type = rendered["note_type"]
            template_subtype = rendered.get("subtype")
            # 合并模板的 tags 和用户提供的 tags
            template_tags = rendered["tags"]
            if tags:
                tags = list(set(template_tags + tags))
            else:
                tags = template_tags

        except TemplateNotFoundError as e:
            raise ValueError(str(e))
        except TemplateRenderError as e:
            raise ValueError(str(e))

    # 解析类型
    try:
        nt = NoteType(note_type.lower())
    except ValueError:
        raise ValueError(f"Invalid note type: {note_type}. Use: {_NOTE_TYPE_VALUES}")

    # session 类型必须提供 --topic
    if nt == NoteType.SESSION and not topic:
        raise ValueError("--type session 需要 --topic 参数")

    # 永久笔记原型与状态轴校验（#736）
    effective_subtype_raw = subtype if subtype is not None else template_subtype
    norm_subtype = normalize_permanent_subtype(effective_subtype_raw)
    norm_status = normalize_permanent_status(status)
    norm_as_of = validate_as_of(as_of)

    if nt != NoteType.PERMANENT and any(
        v is not None for v in (norm_subtype, norm_status, norm_as_of)
    ):
        raise ValueError("--subtype / --status / --as-of 仅支持 --type permanent 笔记")

    # snapshot / eval 原型模板创建时若未显式指定 --as-of，默认填当天日期
    if (
        nt == NoteType.PERMANENT
        and template
        and norm_subtype in ("snapshot", "eval")
        and norm_as_of is None
    ):
        norm_as_of = datetime.now().strftime("%Y-%m-%d")

    persisted_status = (
        norm_status
        if (norm_status is not None and norm_status != PermanentStatus.ACTIVE.value)
        else None
    )

    # #383 permanent 落库前防重（--force 跳过；内部故障一律放行）。
    # 无标题时用与 create_note 相同的规则先派生，防无标题短文绕过标题通道
    if nt == NoteType.PERMANENT and not force:
        from .add_dedup import check_add_duplicate

        check_add_duplicate(note.derive_note_title(title, content), content)

    # 从内容中提取维基链接（统一规则：剥离→去重，见 #511；同步收集同名歧义，#470；
    # 新笔记尚未入索引不会命中自身，self_id 传 None）
    ambiguous_links: List[str] = []
    resolved_links, unresolved = resolve_wiki_links(
        content, self_id=None, ambiguities=ambiguous_links
    )

    # agent 元数据（--agent / --session-path / --agent-model）
    from .utils import normalize_agent, resolve_session_path

    if agent is not None:
        agent = normalize_agent(agent)
    session_file = resolve_session_path(session_path) if session_path is not None else None
    if agent_model is not None:
        agent_model = agent_model.strip() or None

    # #584：未显式 --kb/JFOX_KB 却落在测试库时告警；--json 下并入 kb_warning 字段
    kb_warning = _test_kb_warning(kb_explicit)
    if kb_warning:
        logger.warning(kb_warning)

    # 创建笔记
    new_note = note.create_note(
        content=content,
        title=title,
        note_type=nt,
        tags=tags or [],
        links=resolved_links,
        source=source,
        topic=topic,
        agent=agent,
        session_file=session_file,
        agent_model=agent_model,
        subtype=norm_subtype,
        status=persisted_status,
        as_of=norm_as_of,
    )

    # 保存笔记
    if note.save_note(new_note):
        # 更新被链接笔记的反向链接
        backlink_updated = 0
        for target_id in resolved_links:
            target_note = note.load_note_by_id(target_id)
            if target_note:
                # 避免重复添加
                if new_note.id not in target_note.backlinks:
                    target_note.backlinks.append(new_note.id)
                    # 重新保存目标笔记
                    note.save_note(target_note, add_to_index=False)
                    backlink_updated += 1

        # Backward 回填：正文中引用了新笔记标题但 links 未包含新笔记 ID 的笔记
        # 把新笔记 ID 回填进它们的 links，并同步更新新笔记的 backlinks
        from .note_index import get_note_index

        idx = get_note_index()
        idx.update_note_meta(new_note)

        original_backlinks_count = len(new_note.backlinks)
        forward_backfilled = 0
        failed_refs: List[str] = []
        rollback_failures: List[str] = []
        backfilled_ref_ids: List[str] = []
        for ref_meta in idx.find_notes_referencing_title(new_note.title):
            if ref_meta.id == new_note.id:
                continue
            ref_note = note.load_note_by_id(ref_meta.id)
            if not ref_note:
                continue

            ref_changed = new_note.id not in ref_note.links
            backlink_changed = ref_note.id not in new_note.backlinks

            if ref_changed:
                ref_note.links.append(new_note.id)
            if backlink_changed:
                new_note.backlinks.append(ref_note.id)

            if not ref_changed:
                # ref_note.links 已包含新笔记，只需补齐 new_note.backlinks
                continue

            if note.save_note(ref_note, add_to_index=False):
                forward_backfilled += 1
                idx.update_note_meta(ref_note)
                backfilled_ref_ids.append(ref_note.id)
            else:
                # save_note 内部已吞掉所有异常并返回 False；回滚内存修改保持双向一致
                if new_note.id in ref_note.links:
                    ref_note.links.remove(new_note.id)
                if backlink_changed and ref_note.id in new_note.backlinks:
                    new_note.backlinks.remove(ref_note.id)
                failed_refs.append(ref_note.id)
                logger.warning(f"回填正向链接时保存笔记 {ref_note.id} 失败")

        new_note_backfill_save_failed = False
        if len(new_note.backlinks) != original_backlinks_count:
            if note.save_note(new_note, add_to_index=False):
                idx.update_note_meta(new_note)
            else:
                new_note_backfill_save_failed = True
                logger.warning("回填后保存新笔记 backlinks 失败")
                # 回滚已持久化的 ref_note 正向链接，避免 links/backlinks 不一致
                for ref_id in backfilled_ref_ids:
                    rb_note = note.load_note_by_id(ref_id)
                    if not rb_note:
                        rollback_failures.append(ref_id)
                        logger.warning(f"回滚时无法加载 ref_note {ref_id}")
                        continue
                    if new_note.id in rb_note.links:
                        rb_note.links.remove(new_note.id)
                        if note.save_note(rb_note, add_to_index=False):
                            idx.update_note_meta(rb_note)
                        else:
                            rollback_failures.append(ref_id)
                            logger.warning(f"回滚 ref_note {ref_id} 正向链接失败")
                # 回滚内存中的 new_note.backlinks
                new_note.backlinks = new_note.backlinks[:original_backlinks_count]

        # #383 落库成功后灌 dedup 表（daemon 可用时），后续 add 与 gem_synth 都能查到
        if nt == NoteType.PERMANENT:
            from .add_dedup import record_added_permanent

            record_added_permanent(new_note.id, content)

        result = {
            "success": True,
            "id": new_note.id,  # 顶层快捷字段（#502 C3），与 note.id 同值
            "title": new_note.title,  # 顶层快捷字段（#502 C3），与 note.title 同值
            "kb": current_kb_name(),  # #584：实际写入库名
            "note": {
                "id": new_note.id,
                "title": new_note.title,
                "type": new_note.type.value,
                "filepath": str(new_note.filepath),
                "links": resolved_links,
            },
        }
        if agent:
            result["note"]["agent"] = agent
        if session_file:
            result["note"]["session_file"] = session_file
        if agent_model:
            result["note"]["agent_model"] = agent_model
        _attach_permanent_meta(result["note"], new_note)

        link_warnings = _format_link_warnings(unresolved, ambiguous_links)
        if link_warnings:
            result["warnings"] = link_warnings
        if ambiguous_links:
            result["ambiguous_links"] = ambiguous_links
        if kb_warning:
            # CR-B1：与 vector_dimension_warning 同型的条件字段，仅在命中时写入
            result["kb_warning"] = kb_warning
        if failed_refs:
            result["backfill_failures"] = failed_refs
        if rollback_failures:
            result["rollback_failures"] = rollback_failures
        if new_note_backfill_save_failed:
            result["backfill_note_save_failed"] = True

        from .vector_store import get_vector_store

        if output_format == "json":
            # 合并而非 stderr print：stderr 在 2>&1 管道里同样污染解析流
            result.update(_write_path_warnings(get_vector_store()))
            print(output_json(result))
        else:
            action_rows = {
                "ID": new_note.id,
                "Title": new_note.title,
                "Type": new_note.type.value,
                "Links": str(len(resolved_links)),
            }
            if new_note.subtype:
                action_rows["Subtype"] = new_note.subtype
            if new_note.status and new_note.status != PermanentStatus.ACTIVE.value:
                action_rows["Status"] = new_note.status
            if new_note.as_of:
                action_rows["As Of"] = new_note.as_of
            _print_action_table("created", action_rows)
            if backlink_updated > 0:
                console.print(f"[dim]  Backlinks updated: {backlink_updated} note(s)[/dim]")
            if forward_backfilled > 0:
                console.print(
                    f"[dim]  Forward links backfilled: {forward_backfilled} note(s)[/dim]"
                )
            if new_note_backfill_save_failed:
                console.print(
                    "  [yellow]Warning: Failed to save new note backlinks; "
                    "forward backfill has been rolled back[/yellow]"
                )
            if failed_refs:
                console.print(
                    f"  [yellow]Warning: Forward link backfill failed for "
                    f"{len(failed_refs)} note(s): {', '.join(failed_refs)}[/yellow]"
                )
            if rollback_failures:
                console.print(
                    f"  [red]Warning: Forward link rollback failed for "
                    f"{len(rollback_failures)} note(s): {', '.join(rollback_failures)}. "
                    f"Run 'jfox index rebuild --backlinks' to repair.[/red]"
                )
            if unresolved:
                console.print(
                    f"  [yellow]Warning: Unresolved links - {', '.join(unresolved)}[/yellow]"
                )
            if ambiguous_links:
                console.print(
                    f"  [yellow]Warning: Ambiguous links (use [[ID|Title]] to pin) - "
                    f"{'; '.join(ambiguous_links)}[/yellow]"
                )

            # Dimension-mismatch safety net (#442): the note file itself is saved;
            # only the vector index write was skipped.
            dim_warning = get_vector_store().last_dimension_warning
            if dim_warning:
                console.print(f"  [yellow]⚠ {dim_warning}[/yellow]")
                console.print("  [yellow]笔记已保存，但未进入向量索引。[/yellow]")

            # #519 语义组件缺失提示（对齐 dim warning 的展示模式）
            embed_warning = get_vector_store().last_embed_warning
            if embed_warning:
                console.print(f"  [yellow]⚠ {embed_warning}[/yellow]")
                console.print("  [yellow]笔记已保存，但未进入语义索引。[/yellow]")
    else:
        raise Exception("Failed to save note")


@app.command()
def add(
    content: Optional[str] = typer.Argument(None, help="笔记内容（支持 [[笔记标题]] 格式链接）"),
    title: Optional[str] = typer.Option(None, "--title", "-t", help="笔记标题"),
    note_type: str = typer.Option("fleeting", "--type", help=f"笔记类型 ({_NOTE_TYPE_SLASH})"),
    tags: Optional[List[str]] = typer.Option(None, "--tag", help="标签（可多次使用）"),
    source: Optional[str] = typer.Option(None, "--source", "-s", help="来源（文献笔记）"),
    template: Optional[str] = typer.Option(
        None,
        "--template",
        "-T",
        help=f"使用模板创建笔记 (quick/meeting/literature/session/{_PERMANENT_SUBTYPE_SLASH})",
    ),
    subtype: Optional[str] = typer.Option(
        None, "--subtype", help=f"永久笔记原型 ({_PERMANENT_SUBTYPE_SLASH})"
    ),
    status: Optional[str] = typer.Option(
        None, "--status", help=f"永久笔记生命周期状态 ({_PERMANENT_STATUS_SLASH})"
    ),
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="快照/调研截至日期 (YYYY-MM-DD，permanent 类型)"
    ),
    content_file: Optional[str] = typer.Option(
        None, "--content-file", help="从文件读取内容（用 - 表示 stdin）"
    ),
    topic: Optional[str] = typer.Option(None, "--topic", help="会话主题（session 类型必填）"),
    agent: Optional[str] = typer.Option(
        None,
        "--agent",
        help="产生该会话的 coding agent（claude-code / kimi-code / pi-coding-agent / antigravity）",
    ),
    session_path: Optional[str] = typer.Option(
        None, "--session-path", help="agent 原始 session 文件绝对路径"
    ),
    agent_model: Optional[str] = typer.Option(
        None, "--agent-model", help="该会话使用的模型（provider/modelId）"
    ),
    force: bool = typer.Option(
        False, "--force", help="跳过防重检查，强制创建（迁移/回填/明确要重复时用）"
    ),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """添加新笔记（内容中可用 [[笔记标题]] 引用其他笔记）"""
    try:
        # 向后兼容：--json 快捷方式
        if json_output:
            output_format = "json"

        # content 和 --content-file 互斥
        if content is not None and content_file is not None:
            raise ValueError("不能同时指定内容参数和 --content-file，请选择其一")

        # 从文件读取内容
        if content_file is not None:
            content = _read_content_file(content_file)

        # 至少提供一种内容来源
        if not content:
            raise ValueError("请提供笔记内容（位置参数或 --content-file）")

        from .config import use_kb

        # #584：在 use_kb 上下文内捕获实际库名（with 退出即恢复 base_dir，
        # except 分支里再调 current_kb_name() 会解析回原库）
        active_kb: Optional[str] = None
        with use_kb(kb):
            _guard_writable_cli(None, output_format=output_format, operation="add")
            active_kb = current_kb_name()
            _add_note_impl(
                content,
                title,
                note_type,
                tags,
                source,
                output_format,
                template,
                topic,
                force,
                agent,
                session_path,
                agent_model,
                kb_explicit=bool(kb),
                subtype=subtype,
                status=status,
                as_of=as_of,
            )

    except typer.Exit:
        raise
    except DuplicateNoteError as e:
        dup_info = {
            "matched_id": e.matched_id,
            "matched_title": e.matched_title,
            "matched_by": e.matched_by,
            "score": e.score,
        }
        if output_format == "json":
            print(
                output_json(
                    {
                        "success": False,
                        "skipped": "duplicate",
                        "duplicate": dup_info,
                        "kb": active_kb or current_kb_name(),  # #584：实际目标库名
                    }
                )
            )
        else:
            console.print(
                f"[yellow]⚠[/yellow] 已存在重复笔记（{e.matched_by}）："
                f"[bold]{e.matched_title}[/bold]（id: {e.matched_id}），已跳过创建。"
                "使用 --force 可强制创建。"
            )
        raise typer.Exit(1)
    except Exception as e:
        result = {
            "success": False,
            "error": str(e),
        }
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _format_search_json_item(
    item: Dict[str, Any], *, kb_name: Optional[str] = None, readonly: bool = False
) -> Dict[str, Any]:
    """构造 search --json 的单条结果项：保留 metadata，提升 title/type/原型/状态并附来源 kb/readonly（#560/#534/#536/#736）。"""
    formatted = dict(item)
    metadata = item.get("metadata")
    if isinstance(metadata, dict):
        for key in (
            "title",
            "type",
            "subtype",
            "status",
            "superseded_by",
            "deprecated_reason",
            "as_of",
        ):
            if key not in formatted and key in metadata:
                formatted[key] = metadata[key]
    if "kb" not in formatted and kb_name:
        formatted["kb"] = kb_name
    if readonly:
        formatted["readonly"] = True
    return formatted


def _search_impl(
    query: str,
    top: int,
    note_type: Optional[str],
    tags: Optional[List[str]],
    search_mode: str,
    output_format: str,
    include_archived: bool = False,
    kb_name: Optional[str] = None,
    include_deprecated: bool = False,
    subtype: Optional[str] = None,
    status: Optional[str] = None,
):
    """搜索笔记的内部实现（单库快路径）"""
    from .formatters import OutputFormatter

    norm_subtype = normalize_permanent_subtype(subtype)
    norm_status = _validate_filter_status(status, note_type)

    # #519 显式语义入口：服务不可用 → 拒绝，不静默换 BM25
    if search_mode == "semantic":
        from .embedding_backend import is_embedding_service_available

        if not is_embedding_service_available():
            _print_embed_refusal(output_format, "语义检索")
            raise typer.Exit(1)

    from .search_engine import get_search_engine

    engine = get_search_engine()

    search_kwargs: Dict[str, Any] = {
        "top_k": top,
        "note_type": note_type,
        "tags": tags,
        "mode": search_mode,
        "include_archived": include_archived,
    }
    if include_deprecated or norm_subtype is not None or norm_status is not None:
        search_kwargs["include_deprecated"] = include_deprecated
        search_kwargs["subtype"] = norm_subtype
        search_kwargs["status"] = norm_status
    results = note.search_notes(query, **search_kwargs)

    resolved_kb = kb_name or config.base_dir.name
    is_ro = getattr(config, "readonly", False) is True
    formatted_results = [
        _format_search_json_item(r, kb_name=resolved_kb, readonly=is_ro) for r in results
    ]
    result = {
        "query": query,
        "mode": search_mode,
        "include_archived": include_archived,
        "include_deprecated": include_deprecated,
        "kbs": [resolved_kb],
        "total": len(formatted_results),
        "results": formatted_results,
    }

    if output_format == "json":
        # #519 降级警告进结构化字段（stdout 不混文本）
        if engine.last_embed_warning:
            result["warnings"] = [_embed_warning_payload(engine)]
        # #502 统一 schema：成功路径携带 success 标志
        print(OutputFormatter.to_json({"success": True, **result}))
    elif output_format == "table":
        from rich.markup import escape as rich_escape

        mode_display = {
            "hybrid": "Hybrid (BM25 + Semantic)",
            "semantic": "Semantic",
            "keyword": "Keyword (BM25)",
        }.get(search_mode, search_mode)

        console.print(f"[bold]Query:[/bold] {rich_escape(query)}")
        console.print(f"[bold]Mode:[/bold] {mode_display}")
        console.print(f"[bold]Results:[/bold] {len(results)}\n")

        for i, r in enumerate(results, 1):
            score = r.get("score", 0)
            mode_badge = r.get("search_mode", "")
            badge = ""
            if mode_badge == "semantic":
                badge = " [cyan]S[/cyan]"
            elif mode_badge == "keyword":
                badge = " [yellow]K[/yellow]"
            meta_badges = _format_search_meta_badges(r)
            title = rich_escape(str((r.get("metadata") or {}).get("title", "Untitled")))
            snippet = rich_escape(str((r.get("document") or "")[:100]))

            console.print(f"{i}. [{score:.2f}]{badge}{meta_badges} {title}")
            console.print(f"   {snippet}...")
            console.print()

        # #519 降级提示（人类模式 stdout）
        if engine.last_embed_warning:
            console.print(f"[yellow]⚠ {engine.last_embed_warning}[/yellow]")
    elif output_format == "csv":
        # 扁平化结果数据
        flat_results = []
        for r in results:
            flat_r = {
                "id": r.get("id", ""),
                "title": r.get("metadata", {}).get("title", ""),
                "type": r.get("metadata", {}).get("type", ""),
                "score": r.get("score", 0),
                "search_mode": r.get("search_mode", ""),
            }
            flat_results.append(flat_r)
        console.print(
            OutputFormatter.to_csv(
                flat_results, headers=["id", "title", "type", "score", "search_mode"]
            )
        )
    elif output_format == "yaml":
        print(OutputFormatter.to_yaml(result))
    elif output_format == "paths":
        # 从结果中提取文件路径
        from . import note as note_module

        paths = []
        for r in results:
            note_id = r.get("id")
            if note_id:
                n = note_module.load_note_by_id(note_id)
                if n and n.filepath:
                    paths.append({"filepath": n.filepath})
        print(OutputFormatter.to_paths(paths, key="filepath"))
    else:
        raise ValueError(f"Unsupported format: {output_format}")

    # 维度不匹配安全网（#442）。从 engine 上读：在这里触碰 get_vector_store()
    # 会在远端路径上冷启动一个本地 Chroma 实例，把常驻引擎的收益整个吃掉（#609）。
    dim_warning = engine.last_dimension_warning
    if dim_warning:
        if output_format == "table":
            console.print(f"[yellow]⚠ {dim_warning}[/yellow]")
        else:
            # Keep stdout purely structured in json/csv/yaml/paths modes
            import sys

            print(f"⚠ {dim_warning}", file=sys.stderr)

    # #519 csv/yaml/paths 模式：降级提示走 stderr，不污染结构化 stdout
    if engine.last_embed_warning and output_format not in ("json", "table"):
        import sys

        print(f"⚠ {engine.last_embed_warning}", file=sys.stderr)


def _multi_kb_search_impl(
    kbs: List[str],
    kb_paths: Dict[str, Path],
    query: str,
    top: int,
    note_type: Optional[str],
    tags: Optional[List[str]],
    search_mode: str,
    output_format: str,
    include_archived: bool = False,
    kb_configs: Optional[Dict[str, Any]] = None,
    include_deprecated: bool = False,
    subtype: Optional[str] = None,
    status: Optional[str] = None,
):
    """跨知识库搜索实现（#534 / #536 / #736）：逐库检索 + RRF 融合 + 来源库/只读/状态渲染。"""
    import sys

    from .config import ZKConfig
    from .formatters import OutputFormatter
    from .multi_kb_search import execute_multi_kb_search, make_kb_searcher
    from .search_engine import SearchMode

    norm_subtype = normalize_permanent_subtype(subtype)
    norm_status = _validate_filter_status(status, note_type)

    if search_mode == "semantic":
        from .embedding_backend import is_embedding_service_available

        if not is_embedding_service_available():
            _print_embed_refusal(output_format, "语义检索")
            raise typer.Exit(1)

    mode_map = {
        "hybrid": SearchMode.HYBRID,
        "semantic": SearchMode.SEMANTIC,
        "keyword": SearchMode.KEYWORD,
    }
    mode_enum = mode_map.get(search_mode.lower(), SearchMode.HYBRID)

    kb_searcher = make_kb_searcher(
        kb_paths=kb_paths,
        query=query,
        mode=mode_enum,
        note_type=note_type,
        tags=tags,
        include_archived=include_archived,
        kb_configs=kb_configs,
        include_deprecated=include_deprecated,
        subtype=norm_subtype,
        status=norm_status,
    )
    outcome = execute_multi_kb_search(kbs, top_k=top, kb_searcher=kb_searcher)

    def _is_kb_readonly(name: Optional[str]) -> bool:
        if not name or not kb_configs or name not in kb_configs:
            return False
        return getattr(kb_configs[name], "readonly", False) is True

    formatted_results = [
        _format_search_json_item(r, kb_name=r.get("kb"), readonly=_is_kb_readonly(r.get("kb")))
        for r in outcome.results
    ]
    result: Dict[str, Any] = {
        "query": query,
        "mode": search_mode,
        "include_archived": include_archived,
        "include_deprecated": include_deprecated,
        "kbs": outcome.kbs,
        "total": len(formatted_results),
        "results": formatted_results,
    }
    if outcome.kb_errors:
        result["kb_errors"] = outcome.kb_errors

    if output_format == "json":
        warnings: List[Dict[str, Any]] = []
        for kb_name, msg in outcome.embed_warnings.items():
            warnings.append({"code": "embed_unavailable", "kb": kb_name, "message": msg})
        for kb_name, msg in outcome.dimension_warnings.items():
            warnings.append({"code": "dimension_mismatch", "kb": kb_name, "message": msg})
        for kb_name, err in outcome.kb_errors.items():
            warnings.append({"code": "kb_search_error", "kb": kb_name, "message": err})
        if warnings:
            result["warnings"] = warnings
        print(OutputFormatter.to_json({"success": True, **result}))
    elif output_format == "table":
        from rich.markup import escape as rich_escape

        mode_display = {
            "hybrid": "Hybrid (BM25 + Semantic)",
            "semantic": "Semantic",
            "keyword": "Keyword (BM25)",
        }.get(search_mode, search_mode)

        console.print(f"[bold]Query:[/bold] {rich_escape(query)}")
        console.print(f"[bold]Mode:[/bold] {mode_display}")
        console.print(f"[bold]KBs:[/bold] {rich_escape(', '.join(outcome.kbs))}")
        console.print(f"[bold]Results:[/bold] {len(outcome.results)}\n")

        for i, r in enumerate(outcome.results, 1):
            score = r.get("score", 0)
            mode_badge = r.get("search_mode", "")
            badge = ""
            if mode_badge == "semantic":
                badge = " [cyan]S[/cyan]"
            elif mode_badge == "keyword":
                badge = " [yellow]K[/yellow]"
            kb_val = r.get("kb", "")
            ro_suffix = ":ro" if _is_kb_readonly(kb_val) else ""
            kb_badge = f" [magenta]\\[{rich_escape(kb_val)}{ro_suffix}][/magenta]" if kb_val else ""
            meta_badges = _format_search_meta_badges(r)
            title = rich_escape(str((r.get("metadata") or {}).get("title", "Untitled")))
            snippet = rich_escape(str((r.get("document") or "")[:100]))

            console.print(f"{i}. [{score:.3f}]{badge}{kb_badge}{meta_badges} {title}")
            console.print(f"   {snippet}...")
            console.print()

        seen_embed: set[str] = set()
        for kb_name, msg in outcome.embed_warnings.items():
            if msg not in seen_embed:
                seen_embed.add(msg)
                console.print(f"[yellow]⚠ {rich_escape(msg)}[/yellow]")
        for kb_name, msg in outcome.dimension_warnings.items():
            console.print(f"[yellow]⚠ \\[{rich_escape(kb_name)}] {rich_escape(msg)}[/yellow]")
        for kb_name, err in outcome.kb_errors.items():
            console.print(
                f"[yellow]⚠ KB '{rich_escape(kb_name)}' 检索失败（已跳过）: {rich_escape(err)}[/yellow]"
            )
    elif output_format == "csv":
        flat_results = []
        for r in outcome.results:
            meta = r.get("metadata") or {}
            flat_results.append(
                {
                    "kb": r.get("kb", ""),
                    "id": r.get("id", ""),
                    "title": meta.get("title", ""),
                    "type": meta.get("type", ""),
                    "score": r.get("score", 0),
                    "search_mode": r.get("search_mode", ""),
                }
            )
        print(
            OutputFormatter.to_csv(
                flat_results, headers=["kb", "id", "title", "type", "score", "search_mode"]
            )
        )
    elif output_format == "yaml":
        print(OutputFormatter.to_yaml(result))
    elif output_format == "paths":
        from . import note as note_module

        paths = []
        for r in outcome.results:
            note_id = r.get("id")
            res_kb = r.get("kb")
            res_cfg = kb_configs.get(res_kb) if (kb_configs and res_kb) else None
            kb_path = kb_paths.get(res_kb) if res_kb else None
            if note_id and (res_cfg is not None or kb_path is not None):
                effective_cfg = res_cfg if res_cfg is not None else ZKConfig.for_kb(kb_path)
                n = note_module.load_note_by_id(note_id, cfg=effective_cfg)
                if n and n.filepath:
                    paths.append({"filepath": n.filepath})
        print(OutputFormatter.to_paths(paths, key="filepath"))
    else:
        raise ValueError(f"Unsupported format: {output_format}")

    if output_format not in ("json", "table"):
        for kb_name, msg in outcome.dimension_warnings.items():
            print(f"⚠ [{kb_name}] {msg}", file=sys.stderr)
        for kb_name, msg in outcome.embed_warnings.items():
            print(f"⚠ [{kb_name}] {msg}", file=sys.stderr)
        for kb_name, err in outcome.kb_errors.items():
            print(f"⚠ [{kb_name}] {err}", file=sys.stderr)


@app.command()
def search(
    query: str = typer.Argument(..., help="搜索查询"),
    top: int = typer.Option(5, "--top", "-n", help="返回结果数量"),
    note_type: Optional[str] = typer.Option(None, "--type", "-t", help="筛选笔记类型"),
    tags: Optional[List[str]] = typer.Option(
        None, "--tag", help="按标签筛选（可多次使用，AND 逻辑）"
    ),
    search_mode: str = typer.Option(
        "hybrid", "--mode", "-m", help="搜索模式: hybrid, semantic, keyword"
    ),
    output_format: str = typer.Option(
        "table", "--format", "-f", help="输出格式: json, table, csv, yaml, paths"
    ),
    json_output: bool = typer.Option(False, "--json/--no-json", help="JSON 输出（向后兼容）"),
    include_archived: bool = typer.Option(False, "--include-archived", help="搜索时包含已归档笔记"),
    include_deprecated: bool = typer.Option(
        False, "--include-deprecated", help="搜索时包含已过时永久笔记（默认排除）"
    ),
    subtype: Optional[str] = typer.Option(
        None, "--subtype", help=f"按永久笔记原型筛选 ({_PERMANENT_SUBTYPE_SLASH})"
    ),
    status: Optional[str] = typer.Option(
        None, "--status", help=f"按永久笔记生命周期状态筛选 ({_PERMANENT_STATUS_SLASH})"
    ),
    kb: Optional[List[str]] = typer.Option(
        None, "--kb", "-k", help="目标知识库名称（支持逗号分隔或多次传入以跨库检索）"
    ),
    all_kb: bool = typer.Option(False, "--all-kb", help="检索所有已启用知识库（与 --kb 互斥）"),
):
    """
    搜索笔记

    支持三种搜索模式：
    - hybrid: 混合搜索（BM25 + 语义），默认
    - semantic: 纯语义搜索
    - keyword: 纯关键词搜索 (BM25)

    支持跨知识库检索（#534）：
    - --kb a,b 或 --kb a --kb b: 同时检索多个知识库并按 RRF 融合
    - --all-kb: 检索所有 searchable=true 的已注册知识库

    已归档笔记默认不会出现在搜索结果中，可使用 --include-archived 包含。

    示例:
        jfox search "Python" --mode hybrid
        jfox search "async await" --kb default,private --top 10
        jfox search "架构决策" --all-kb --json
    """
    try:
        # 向后兼容：如果指定了 --json，使用 json 格式
        if json_output:
            output_format = "json"

        from .config import use_kb
        from .kb_manager import get_kb_manager
        from .multi_kb_search import parse_kb_spec

        env_kb = os.environ.get("JFOX_KB", "").strip()
        kb_mgr = get_kb_manager()
        cfg_mgr = kb_mgr.config_manager
        global_cfg = cfg_mgr.get_config()

        # 默认无显式多库参数且默认范围仍为单库时，直通原有 use_kb(None) 路径以保证零回归
        if not kb and not all_kb and not env_kb and global_cfg.search.default_scope == "default":
            with use_kb(None):
                _search_impl(
                    query,
                    top,
                    note_type,
                    tags,
                    search_mode,
                    output_format,
                    include_archived,
                    kb_name=global_cfg.default,
                    include_deprecated=include_deprecated,
                    subtype=subtype,
                    status=status,
                )
            return

        target_kbs = parse_kb_spec(
            kb_options=kb,
            all_kb=all_kb,
            env_kb=env_kb or None,
            default_scope=global_cfg.search.default_scope,
            default_kb=global_cfg.default,
            entries=global_cfg.knowledge_bases,
        )

        if len(target_kbs) == 1:
            single_kb = target_kbs[0]
            # 若仅来自 JFOX_KB 单库，传 None 交给 use_kb 保留既有环境提示语义
            use_arg = (
                None if (not kb and not all_kb and env_kb and "," not in env_kb) else single_kb
            )
            with use_kb(use_arg):
                _search_impl(
                    query,
                    top,
                    note_type,
                    tags,
                    search_mode,
                    output_format,
                    include_archived,
                    kb_name=single_kb,
                    include_deprecated=include_deprecated,
                    subtype=subtype,
                    status=status,
                )
            return

        from .config import ZKConfig

        kb_paths: Dict[str, Path] = {}
        kb_configs: Dict[str, ZKConfig] = {}
        for name in target_kbs:
            entry = cfg_mgr.get_kb_entry(name)
            path = cfg_mgr.get_kb_path(name)
            if path is None:
                raise ValueError(f"Knowledge base '{name}' not found")
            kb_paths[name] = path
            kb_configs[name] = (
                ZKConfig.for_entry(entry) if entry is not None else ZKConfig.for_kb(path)
            )

        for name in target_kbs:
            cfg_mgr.update_last_used(name)

        _multi_kb_search_impl(
            target_kbs,
            kb_paths,
            query,
            top,
            note_type,
            tags,
            search_mode,
            output_format,
            include_archived,
            kb_configs=kb_configs,
            include_deprecated=include_deprecated,
            subtype=subtype,
            status=status,
        )

    except typer.Exit:
        # #519 拒绝路径的退出码需透传，否则会被下方 except Exception 二次包装
        raise
    except Exception as e:
        result = {
            "success": False,
            "error": str(e),
        }
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _warn_dimension_change(new_model: str):
    """切换 embedding 模型时警告用户重建索引"""
    if new_model == "auto":
        return  # auto 模式不需要警告
    client = None
    try:
        import chromadb  # type: ignore[import-not-found]
        from chromadb.config import Settings  # type: ignore[import-not-found]

        chroma_path = config.chroma_dir
        if not chroma_path.exists():
            return
        # Settings 与 VectorStore.init 保持一致，避免同路径重复打开报 settings 冲突（#442/#683）
        client = chromadb.PersistentClient(
            path=str(chroma_path),
            settings=Settings(anonymized_telemetry=False, allow_reset=True),
        )
        collection = client.get_collection("notes")
        if collection.count() == 0:
            return  # 空索引，无需警告
    except Exception:
        return
    finally:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass

    # 有已有索引 + 换了模型 = 需要重建（含同维度换模型与阈值重校准提醒，#718）
    console.print(
        f"\n[yellow]⚠ 模型已更改为 {new_model}[/yellow]\n"
        "[yellow]  即使新旧模型维度相同，向量空间也不可混用；请依次重启 daemon 并重建索引：[/yellow]\n"
        "  jfox daemon restart\n"
        "  jfox index rebuild\n"
        "[yellow]  切换模型后建议运行 `jfox similarity stats` 并检查 ~/.zk_config.json 中的 "
        "similarity / note_add.dedup_threshold 阈值校准。[/yellow]\n"
    )


def _parse_cli_bool_config(key: str, raw_value: str) -> bool:
    """严格解析 CLI `config set` 布尔字符串；非法输入抛 ValueError。"""
    norm = raw_value.strip().lower()
    if norm in ("true", "1", "yes", "on"):
        return True
    if norm in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"{key} 仅支持布尔值（true/false），收到: {raw_value!r}")


def _config_set_impl(key: str, value: str):
    """设置知识库配置项"""
    if key not in _VALID_CONFIG_KEYS:
        raise ValueError(f"不支持的配置项: {key}，可选值: {', '.join(sorted(_VALID_CONFIG_KEYS))}")

    config_path = config.zk_dir / "config.yaml"

    # 读取现有配置
    if config_path.exists():
        with open(config_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    else:
        data = {}

    # 类型转换
    parsed_value: Any = value
    if key == "batch_size":
        parsed_value = int(value)
    elif key == "embedding_allow_remote_code":
        parsed_value = _parse_cli_bool_config(key, value)
    elif key == "embedding_dtype":
        from .model_adapter import normalize_embedding_dtype

        parsed_value = normalize_embedding_dtype(value, strict=True)

    # 写入配置
    data[key] = parsed_value
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with open(config_path, "w", encoding="utf-8") as f:
        yaml.dump(data, f, allow_unicode=True, sort_keys=False)

    # 同步更新内存中的 config 对象
    setattr(config, key, parsed_value)

    # 重置 backend 单例，让新配置在下次使用时生效
    from .embedding_backend import reset_backend

    reset_backend()

    console.print(f"[green]✓ {key} = {parsed_value}[/green]")

    # 切换模型时检查维度与重建提醒
    if key == "embedding_model":
        _warn_dimension_change(str(parsed_value))


@app.command(name="config")
def config_cmd(
    action: str = typer.Argument(..., help="操作: set"),
    key: str = typer.Argument(None, help="配置项名称"),
    value: str = typer.Argument(None, help="配置值"),
):
    """
    查看/修改知识库配置

    示例:

        jfox config set device cuda
        jfox config set device auto
        jfox config set embedding_model BAAI/bge-m3
        jfox config set embedding_model auto
        jfox config set embedding_allow_remote_code true
        jfox config set embedding_dtype auto
    """
    try:
        if action == "set":
            if key is None:
                console.print("[red]✗ 缺少配置项名称[/red]")
                raise typer.Exit(1)
            if value is None:
                console.print("[red]✗ 缺少配置值[/red]")
                raise typer.Exit(1)
            _config_set_impl(key, value)
        else:
            console.print(f"[red]✗ 未知操作: {action}[/red]")
            console.print("  可用操作: set")
            raise typer.Exit(1)
    except ValueError as e:
        console.print(f"[red]✗ {e}[/red]")
        raise typer.Exit(1)


def _collect_status_index_health(cfg) -> Dict[str, Any]:
    """为 `jfox status` 收集纯只读双索引健康摘要（绝不加载模型，无 chroma.sqlite3 时不建库，#625）。"""
    unavailable = {
        "checked": "unavailable",
        "healthy": None,
        "vector_missing": 0,
        "vector_orphaned": 0,
        "bm25_missing": 0,
        "bm25_orphaned": 0,
    }
    try:
        if not cfg.notes_dir.is_dir():
            return {**unavailable, "error": "Notes directory not found"}

        from .bm25_index import get_bm25_index
        from .indexer import Indexer, _reconcile_bm25_ids, _scan_note_file_ids
        from .vector_store import get_vector_store

        bm25_index = get_bm25_index()
        chroma_db_file = cfg.chroma_dir / "chroma.sqlite3"
        if chroma_db_file.is_file():
            verification = Indexer(cfg, get_vector_store(), bm25_index=bm25_index).verify_index()
            if verification.get("error"):
                return {**unavailable, "error": str(verification["error"])}
            return {
                "checked": verification.get("checked", "vector_store+bm25"),
                "healthy": bool(verification.get("healthy")),
                "vector_missing": len(verification.get("missing_from_index") or []),
                "vector_orphaned": len(verification.get("orphaned_in_index") or []),
                "bm25_missing": len(verification.get("bm25_missing_from_index") or []),
                "bm25_orphaned": len(verification.get("bm25_orphaned_in_index") or []),
            }

        # 向量库尚未初始化：不触发 VectorStore.init() 副作用创建目录，按空向量集合计算差集
        scanned = _scan_note_file_ids(Path(cfg.notes_dir))
        if scanned.get("error"):
            return {**unavailable, "error": str(scanned["error"])}
        file_ids = scanned["file_ids"]
        bm25_diff = _reconcile_bm25_ids(file_ids, bm25_index)
        if bm25_diff.get("error"):
            return {**unavailable, "error": str(bm25_diff["error"])}
        vec_missing = len(file_ids)
        bm25_missing = len(bm25_diff["bm25_missing_from_index"])
        bm25_orphaned = len(bm25_diff["bm25_orphaned_in_index"])
        return {
            "checked": "vector_store+bm25",
            "healthy": vec_missing == 0 and bm25_missing == 0 and bm25_orphaned == 0,
            "vector_missing": vec_missing,
            "vector_orphaned": 0,
            "bm25_missing": bm25_missing,
            "bm25_orphaned": bm25_orphaned,
        }
    except Exception as exc:  # noqa: BLE001 — 状态摘要降级不可弄崩 status 主命令
        return {**unavailable, "error": str(exc)}


def _status_impl(output_format: str, json_output: bool):
    """查看知识库状态的内部实现"""
    from .formatters import OutputFormatter

    stats = note.get_stats()

    # #363/#600 daemon 是 embedding 的真实服务方：一次探测同时服务 backend 与 embedding.daemon_running
    from .daemon.process import get_daemon_status
    from .embedding_backend import get_backend

    backend = get_backend()
    local = {
        "type": backend.resolved_device,
        "model": backend.model_name,
        "loaded": backend.model is not None,
        "dimension": backend.dimension,
        "loaded_dtype": backend.loaded_dtype,
    }
    daemon_info = get_daemon_status()

    result = {
        "knowledge_base": {
            "path": str(config.base_dir),
            "exists": config.base_dir.exists(),
        },
        "stats": stats,
        "backend": _status_backend_payload(local, daemon_info),
    }

    # #519 语义组件可用性（不触发模型加载）
    from .embedding_backend import (
        is_embedding_service_available,
        is_local_embed_available,
    )

    result["embedding"] = {
        "local_package": is_local_embed_available(),
        "daemon_running": daemon_info is not None,
        "service_available": is_embedding_service_available(),
    }

    # #625 聚合双索引健康摘要（纯只读，不触发模型加载）
    result["index_health"] = _collect_status_index_health(config)

    # 处理 --json 快捷方式
    if json_output:
        output_format = "json"

    # 根据格式输出
    if output_format == "json":
        print(OutputFormatter.to_json({"success": True, **result}))
    elif output_format == "yaml":
        print(OutputFormatter.to_yaml(result))
    elif output_format == "table":
        # 打印表格
        table = Table(title="Knowledge Base Status")
        table.add_column("Property", style="cyan")
        table.add_column("Value", style="green")

        table.add_row("Base Path", str(config.base_dir))
        table.add_row("Total Notes", str(stats["total"]))
        table.add_row("Fleeting", str(stats["by_type"].get("fleeting", 0)))
        table.add_row("Literature", str(stats["by_type"].get("literature", 0)))
        table.add_row("Permanent", str(stats["by_type"].get("permanent", 0)))
        table.add_row("Backend", result["backend"]["type"])
        table.add_row("Model", result["backend"]["model"])
        table.add_row("Dimension", _display_dimension(result["backend"]["dimension"]))
        table.add_row("Loaded Dtype", result["backend"].get("loaded_dtype") or "unknown")
        table.add_row("Backend Source", result["backend"]["source"])
        table.add_row(
            "Embed Component",
            (
                "[green]installed[/green]"
                if result["embedding"]["local_package"]
                else "[yellow]not installed[/yellow]"
            ),
        )
        table.add_row(
            "Embed Service",
            (
                "[green]available[/green]"
                if result["embedding"]["service_available"]
                else "[yellow]unavailable[/yellow]"
            ),
        )

        ih = result["index_health"]
        if ih["healthy"] is True:
            ih_display = "[green]healthy[/green]"
        elif ih["healthy"] is False:
            ih_display = (
                f"[yellow]unhealthy "
                f"(vector -{ih['vector_missing']}/+{ih['vector_orphaned']}, "
                f"bm25 -{ih['bm25_missing']}/+{ih['bm25_orphaned']})[/yellow]"
            )
        else:
            ih_display = "[dim]unavailable[/dim]"
        table.add_row("Index Health", ih_display)

        console.print(table)
        if ih["healthy"] is False:
            console.print("[yellow]检测到索引缺口，请运行 jfox index repair 修复[/yellow]")
    else:
        console.print(f"[red]Error:[/red] Unsupported format: {output_format}")
        raise typer.Exit(1)


@app.command()
def status(
    output_format: str = typer.Option(
        "table", "--format", "-f", help="输出格式: json, table, yaml"
    ),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
):
    """查看知识库状态"""
    try:
        from .config import use_kb

        with use_kb(kb):
            _status_impl(output_format, json_output)

    except typer.Exit:
        raise
    except Exception as e:
        if output_format == "json" or json_output:
            print(output_json({"success": False, "error": str(e)}))
        else:
            console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1)


def _list_impl(
    note_type: Optional[str],
    tags: Optional[List[str]],
    limit: int,
    output_format: str,
    archived_only: bool = False,
    include_archived: bool = False,
    subtype: Optional[str] = None,
    status: Optional[str] = None,
    include_deprecated: bool = False,
):
    """列出笔记的内部实现"""
    from .formatters import OutputFormatter

    # 解析类型
    nt = None
    if note_type:
        try:
            nt = NoteType(note_type.lower())
        except ValueError:
            raise ValueError(f"Invalid note type: {note_type}. Use: {_NOTE_TYPE_VALUES}")

    norm_subtype = normalize_permanent_subtype(subtype)
    norm_status = _validate_filter_status(status, note_type)

    notes = note.list_notes(
        note_type=nt,
        tags=tags,
        limit=limit,
        archived_only=archived_only,
        include_archived=include_archived,
        subtype=norm_subtype,
        status=norm_status,
        include_deprecated=include_deprecated,
    )
    data = []
    for n in notes:
        d = n.to_dict()
        d["outgoing"] = len(n.links or [])
        d["incoming"] = len(n.backlinks or [])
        data.append(d)

    result = {
        "total": len(notes),
        "notes": data,
    }

    if output_format == "json":
        print(OutputFormatter.to_json({"success": True, **result}))
    elif output_format == "table":
        from rich.markup import escape as rich_escape

        title = f"Notes ({len(notes)} total)"
        if archived_only:
            title = f"Archived Notes ({len(notes)} total)"
        elif include_archived:
            title = f"All Notes ({len(notes)} total, including archived)"
        elif norm_status == PermanentStatus.DEPRECATED.value:
            title = f"Deprecated Notes ({len(notes)} total)"
        elif include_deprecated:
            title = f"Notes ({len(notes)} total, including deprecated)"
        table = Table(title=title)
        table.add_column("ID", style="dim")
        table.add_column("Title", style="cyan")
        table.add_column("Type", style="green")
        table.add_column("Out", justify="right")
        table.add_column("In", justify="right")
        table.add_column("Tags", style="yellow")
        table.add_column("Created", style="dim")

        for n in notes:
            created_str = n.created.strftime("%Y-%m-%d") if n.created else ""
            type_display = (
                f"{n.type.value}/{n.subtype}"
                if (n.type == NoteType.PERMANENT and n.subtype)
                else n.type.value
            )
            title_display = rich_escape(n.title[:40])
            if n.type == NoteType.PERMANENT and n.status == PermanentStatus.HYPOTHESIS.value:
                title_display = f"[bold yellow]\\[hypothesis][/bold yellow] {title_display}"
            elif n.type == NoteType.PERMANENT and n.status == PermanentStatus.DEPRECATED.value:
                title_display = f"[dim]\\[deprecated][/dim] {title_display}"
            table.add_row(
                n.id,
                title_display,
                type_display,
                str(len(n.links or [])),
                str(len(n.backlinks or [])),
                ", ".join(n.tags) if n.tags else "",
                created_str,
            )

        console.print(table)
    elif output_format == "tree":
        console.print(OutputFormatter.to_tree(data, group_by="type"))
    elif output_format in ["csv", "yaml", "paths"]:
        # 对于 csv, yaml, paths，只输出 notes 列表
        if output_format == "csv":
            console.print(
                OutputFormatter.to_csv(
                    data, headers=["id", "title", "type", "tags", "created", "outgoing", "incoming"]
                )
            )
        elif output_format == "yaml":
            print(OutputFormatter.to_yaml(result))
        elif output_format == "paths":
            console.print(OutputFormatter.to_paths(data, key="filepath"))
    else:
        raise ValueError(f"Unsupported format: {output_format}")


@app.command(name="list")
def list_notes(
    note_type: Optional[str] = typer.Option(None, "--type", "-t", help="筛选笔记类型"),
    tags: Optional[List[str]] = typer.Option(
        None, "--tag", help="按标签筛选（可多次使用，AND 逻辑）"
    ),
    limit: int = typer.Option(10, "--limit", "-n", help="显示数量"),
    output_format: str = typer.Option(
        "table", "--format", "-f", help="输出格式: json, table, csv, yaml, paths, tree"
    ),
    json_output: bool = typer.Option(False, "--json/--no-json", help="JSON 输出（向后兼容）"),
    archived_only: bool = typer.Option(False, "--archived", help="仅显示已归档笔记"),
    include_archived: bool = typer.Option(False, "--include-archived", help="显示时包含已归档笔记"),
    include_deprecated: bool = typer.Option(
        False, "--include-deprecated", help="显示时包含已过时永久笔记（默认隐藏）"
    ),
    subtype: Optional[str] = typer.Option(
        None, "--subtype", help=f"按永久笔记原型筛选 ({_PERMANENT_SUBTYPE_SLASH})"
    ),
    status: Optional[str] = typer.Option(
        None, "--status", help=f"按永久笔记生命周期状态筛选 ({_PERMANENT_STATUS_SLASH})"
    ),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
):
    """
    列出笔记

    支持多种输出格式：
    - json: JSON 格式
    - table: 表格格式（默认）
    - csv: CSV 格式，可用于 Excel
    - yaml: YAML 格式
    - paths: 仅输出文件路径
    - tree: 树形结构

    归档笔记默认隐藏，可使用 --archived 或 --include-archived 查看。
    """
    try:
        # 向后兼容：如果指定了 --json，使用 json 格式
        if json_output:
            output_format = "json"

        if archived_only and include_archived:
            raise ValueError("--archived 和 --include-archived 不能同时使用")

        from .config import use_kb

        with use_kb(kb):
            _list_impl(
                note_type,
                tags,
                limit,
                output_format,
                archived_only,
                include_archived,
                subtype=subtype,
                status=status,
                include_deprecated=include_deprecated,
            )

    except Exception as e:
        result = {
            "success": False,
            "error": str(e),
        }
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _show_impl(note_ref: str, output_format: str = "markdown"):
    """查看笔记完整内容的内部实现"""
    # 通过 ID 或标题定位笔记
    note_id = find_note_id_by_title_or_id(note_ref)
    if not note_id:
        raise ValueError(f"笔记不存在: {note_ref}")

    # 加载笔记
    n = note.load_note_by_id(note_id)
    if not n:
        raise ValueError(f"笔记不存在: {note_id}")

    # 读取原始 Markdown 内容
    raw = n.filepath.read_text(encoding="utf-8")

    if output_format == "json":
        # 输出结构化 JSON，便于脚本和 LLM 消费（#502: 顶层 success 分流字段）
        print(output_json({"success": True, **n.to_show_dict(raw_markdown=raw)}))
    else:
        # 默认输出原始 Markdown 内容（含 YAML frontmatter）
        print(raw)


@app.command()
def show(
    note_ref: str = typer.Argument(..., help="笔记 ID 或标题"),
    output_format: str = typer.Option(
        "markdown", "--format", "-f", help="输出格式: markdown, json"
    ),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
):
    """
    查看笔记完整内容

    默认输出原始 Markdown（含 YAML frontmatter），只读不修改。
    使用 --json 或 --format json 可输出结构化 JSON，便于脚本和 LLM 消费。
    支持通过笔记 ID 或标题定位。
    """
    try:
        # 归一化大小写：--format JSON 等价于 --format json
        output_format = output_format.lower()
        # 向后兼容：如果指定了 --json，使用 json 格式
        if json_output:
            output_format = "json"

        from .config import use_kb

        with use_kb(kb):
            _show_impl(note_ref, output_format)

    except Exception as e:
        result = {
            "success": False,
            "error": str(e),
        }
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _refs_impl(
    note_id: Optional[str],
    search: Optional[str],
    output_format: str,
    json_output: bool,
):
    """查看笔记引用关系的内部实现"""
    if search:
        # 搜索笔记
        from .note_index import get_note_index

        idx = get_note_index()
        all_meta = idx.get_all_meta()
        matches = [m for m in all_meta if search.lower() in m.title.lower()]

        result = {
            "query": search,
            "matches": [{"id": m.id, "title": m.title, "type": m.type.value} for m in matches],
        }

        if output_format == "json":
            print(output_json({"success": True, **result}))
        else:
            console.print(f"[bold]Search:[/bold] '{search}'\n")
            if matches:
                for m in matches:
                    console.print(f"- [{m.type.value}] {m.title}")
                    console.print(f"  ID: {m.id}")
                    console.print(f"  引用此笔记: {len(m.backlinks)} 处")
                    console.print()
            else:
                console.print("[dim]No matches found[/dim]")

    elif note_id:
        # 查看特定笔记的引用关系
        n = note.load_note_by_id(note_id)
        if not n:
            if output_format == "json":
                print(output_json({"success": False, "error": f"Note not found: {note_id}"}))
            else:
                console.print(f"[red]Note not found: {note_id}[/red]")
            raise typer.Exit(1)

        # 获取链接到的笔记（悬空 id 不再静默过滤，标记 dangling 可见化，#392 B2）
        forward_links = []
        for link_id in n.links:
            link_note = note.load_note_by_id(link_id)
            if link_note:
                forward_links.append(
                    {"id": link_id, "title": link_note.title, "type": link_note.type.value}
                )
            else:
                forward_links.append(
                    {
                        "id": link_id,
                        "title": "（已删除/悬空）",
                        "type": "dangling",
                        "dangling": True,
                    }
                )

        # 获取反向链接（同上，悬空可见化）
        backward_links = []
        for back_id in n.backlinks:
            back_note = note.load_note_by_id(back_id)
            if back_note:
                backward_links.append(
                    {"id": back_id, "title": back_note.title, "type": back_note.type.value}
                )
            else:
                backward_links.append(
                    {
                        "id": back_id,
                        "title": "（已删除/悬空）",
                        "type": "dangling",
                        "dangling": True,
                    }
                )

        result = {
            "note": {
                "id": n.id,
                "title": n.title,
                "type": n.type.value,
            },
            "forward_links": forward_links,
            "backward_links": backward_links,
        }

        if output_format == "json":
            print(output_json({"success": True, **result}))
        else:
            console.print(f"[bold]{n.title}[/bold]\n")

            if forward_links:
                console.print("[cyan]→ Links to:[/cyan]")
                for link in forward_links:
                    if link.get("dangling"):
                        console.print(f"  - [dim red]（已删除/悬空）[/dim red] {link['id']}")
                    else:
                        console.print(f"  - [{link['type']}] {link['title']}")
                console.print()

            if backward_links:
                console.print("[green]← Linked by:[/green]")
                for link in backward_links:
                    if link.get("dangling"):
                        console.print(f"  - [dim red]（已删除/悬空）[/dim red] {link['id']}")
                    else:
                        console.print(f"  - [{link['type']}] {link['title']}")
                console.print()

            if not forward_links and not backward_links:
                console.print("[dim]No connections yet[/dim]")

    else:
        # 显示所有笔记及其链接统计
        from .note_index import get_note_index

        idx = get_note_index()
        all_meta = idx.get_all_meta()
        notes_with_links = []
        for m in all_meta:
            notes_with_links.append(
                {
                    "id": m.id,
                    "title": m.title,
                    "type": m.type.value,
                    "outgoing": len(m.links),
                    "incoming": len(m.backlinks),
                }
            )

        result = {"notes": notes_with_links}

        if output_format == "json":
            print(output_json({"success": True, **result}))
        else:
            table = Table(title="Note References")
            table.add_column("ID", style="dim")
            table.add_column("Title", style="cyan")
            table.add_column("Type", style="green")
            table.add_column("Out", justify="right")
            table.add_column("In", justify="right")

            for n in notes_with_links:
                table.add_row(
                    n["id"][:14], n["title"][:40], n["type"], str(n["outgoing"]), str(n["incoming"])
                )

            console.print(table)


@app.command()
def refs(
    note_id: Optional[str] = typer.Option(None, "--note", "-n", help="查看特定笔记的引用关系"),
    search: Optional[str] = typer.Option(None, "--search", "-s", help="搜索笔记标题"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """查看笔记引用关系（反向链接）"""
    try:
        # 处理 --json 快捷方式
        if json_output:
            output_format = "json"

        from .config import use_kb

        with use_kb(kb):
            _refs_impl(note_id, search, output_format, json_output)

    except typer.Exit:
        raise
    except Exception as e:
        result = {"success": False, "error": str(e)}
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _delete_impl(
    note_id: str,
    force: bool,
    output_format: str,
    allow_dangling: bool = False,
):
    """删除笔记的内部实现"""
    # 先查找笔记
    n = note.load_note_by_id(note_id)
    if not n:
        raise ValueError(f"Note not found: {note_id}")

    # 入链检查（delete guard）
    if not allow_dangling:
        from .redirect import scan_references

        ref_report = scan_references(note_id, n.title)
        if ref_report.has_references():
            total_refs = len(ref_report.referencing_ids())
            error_msg = (
                f"{total_refs} note(s) reference this note. "
                f"Use 'jfox redirect {note_id} <KEEP_ID>' to migrate references, "
                f"or use --allow-dangling to delete anyway."
            )
            if output_format == "json":
                result = {
                    "success": False,
                    "error": error_msg,
                    "references": {
                        "frontmatter": [
                            {"id": src_id, "title": src_title, "path": str(p)}
                            for src_id, src_title, p in ref_report.frontmatter_refs[:10]
                        ],
                        "body": [
                            {"id": src_id, "title": src_title, "path": str(p)}
                            for src_id, src_title, p in ref_report.body_refs[:10]
                        ],
                        "total": total_refs,
                    },
                }
                print(output_json(result))
                raise typer.Exit(1)
            else:
                console.print(
                    f"[red]✗[/red] Cannot delete: {total_refs} note(s) reference this note."
                )
                console.print("\n[yellow]References:[/yellow]")
                for src_id, src_title, _ in (ref_report.frontmatter_refs + ref_report.body_refs)[
                    :10
                ]:
                    console.print(f"  - [{src_id}] {src_title}")
                if total_refs > 10:
                    console.print(f"  ... and {total_refs - 10} more")
                console.print(f"\n[dim]Fix with: jfox redirect {note_id} <KEEP_ID>[/dim]")
                console.print(f"[dim]Or force delete: jfox delete {note_id} --allow-dangling[/dim]")
                raise typer.Exit(1)

    # 确认删除
    if not force:
        if output_format == "json":
            print(output_json({"success": False, "error": f"Use --force to delete: {n.title}"}))
            raise typer.Exit(1)
        else:
            console.print(f"Note: {n.title}")
            confirm = input("Delete? (y/N): ")
            if confirm.lower() != "y":
                console.print("Cancelled")
                raise typer.Exit(0)

    # 执行删除
    if note.delete_note(note_id):
        result = {
            "success": True,
            "deleted": note_id,
            "title": n.title,
        }

        if output_format == "json":
            print(output_json(result))
        else:
            _print_action_table(
                "deleted",
                {
                    "ID": note_id,
                    "Title": n.title,
                },
            )
    else:
        raise Exception("Failed to delete note")


@app.command()
def delete(
    note_id: str = typer.Argument(..., help="笔记 ID"),
    force: bool = typer.Option(False, "--force", "-f", help="强制删除不确认"),
    allow_dangling: bool = typer.Option(
        False, "--allow-dangling", help="允许删除被引用的笔记（产生悬空链接）"
    ),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """删除笔记（删除前检查入链，有引用时报错）"""
    try:
        # 向后兼容：--json 快捷方式
        if json_output:
            output_format = "json"

        from .config import use_kb

        with use_kb(kb):
            _guard_writable_cli(None, output_format=output_format, operation="delete")
            _delete_impl(note_id, force, output_format, allow_dangling=allow_dangling)

    except typer.Exit:
        raise
    except Exception as e:
        result = {
            "success": False,
            "error": str(e),
        }
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _archive_impl(note_id: str, output_format: str):
    """归档笔记的内部实现"""
    n = note.load_note_by_id(note_id)
    if not n:
        raise ValueError(f"Note not found: {note_id}")

    if note.archive_note(note_id):
        result = {
            "success": True,
            "archived": note_id,
            "title": n.title,
        }

        if output_format == "json":
            print(output_json(result))
        else:
            _print_action_table(
                "archived",
                {
                    "ID": note_id,
                    "Title": n.title,
                },
            )
    else:
        raise Exception("Failed to archive note")


def _unarchive_impl(note_id: str, output_format: str):
    """恢复归档笔记的内部实现"""
    n = note.load_note_by_id(note_id)
    if not n:
        raise ValueError(f"Note not found: {note_id}")

    if note.unarchive_note(note_id):
        result = {
            "success": True,
            "unarchived": note_id,
            "title": n.title,
        }

        if output_format == "json":
            print(output_json(result))
        else:
            _print_action_table(
                "unarchived",
                {
                    "ID": note_id,
                    "Title": n.title,
                },
            )
    else:
        raise Exception("Failed to unarchive note")


@app.command()
def archive(
    note_id: str = typer.Argument(..., help="笔记 ID"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """归档笔记（软删除）：文件保留，默认列表和搜索中隐藏"""
    try:
        if json_output:
            output_format = "json"

        from .config import use_kb

        with use_kb(kb):
            _guard_writable_cli(None, output_format=output_format, operation="archive")
            _archive_impl(note_id, output_format)

    except typer.Exit:
        raise
    except Exception as e:
        result = {
            "success": False,
            "error": str(e),
        }
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _deprecate_impl(
    note_ref: str,
    superseded_by: Optional[str],
    reason: Optional[str],
    output_format: str,
):
    """标记永久笔记为已过时（status=deprecated）的内部实现（#736）。"""
    n = note.load_note_by_id(note_ref)
    resolved_id = n.id if n else find_note_id_by_title_or_id(note_ref)
    if not resolved_id:
        raise ValueError(f"Note not found: {note_ref}")
    if n is None:
        n = note.load_note_by_id(resolved_id)
    if not n:
        raise ValueError(f"Note not found: {note_ref}")

    if n.type != NoteType.PERMANENT:
        raise ValueError(
            f"Only permanent notes can be deprecated (note {n.id} has type '{n.type.value}')"
        )

    resolved_by: Optional[str] = None
    if superseded_by is not None and superseded_by.strip():
        by_note = note.load_note_by_id(superseded_by.strip())
        resolved_by = by_note.id if by_note else find_note_id_by_title_or_id(superseded_by.strip())
        if not resolved_by:
            raise ValueError(f"Replacement note not found for --by: {superseded_by}")
        if resolved_by == n.id:
            raise ValueError("--by cannot reference the note itself")

    norm_reason = reason.strip() if (reason is not None and reason.strip()) else None

    if note.deprecate_note(n.id, superseded_by=resolved_by, reason=norm_reason):
        updated_note = note.load_note_by_id(n.id) or n
        result = {
            "success": True,
            "deprecated": updated_note.id,
            "title": updated_note.title,
            "status": PermanentStatus.DEPRECATED.value,
            "superseded_by": updated_note.superseded_by,
            "deprecated_reason": updated_note.deprecated_reason,
        }
        if output_format == "json":
            print(output_json(result))
        else:
            rows = {
                "ID": updated_note.id,
                "Title": updated_note.title,
                "Status": PermanentStatus.DEPRECATED.value,
            }
            if updated_note.superseded_by:
                rows["Superseded By"] = updated_note.superseded_by
            if updated_note.deprecated_reason:
                rows["Reason"] = updated_note.deprecated_reason
            _print_action_table("deprecated", rows)
    else:
        raise Exception("Failed to deprecate note")


@app.command()
def deprecate(
    note_ref: str = typer.Argument(..., help="永久笔记 ID 或标题"),
    by: Optional[str] = typer.Option(None, "--by", help="替代它的新笔记 ID 或标题"),
    reason: Optional[str] = typer.Option(None, "--reason", "-r", help="标记过时的原因说明"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """将永久笔记标记为已过时（status=deprecated）：默认列表和搜索中隐藏，保留历史可追溯"""
    try:
        if json_output:
            output_format = "json"

        from .config import use_kb

        with use_kb(kb):
            _guard_writable_cli(None, output_format=output_format, operation="deprecate")
            _deprecate_impl(note_ref, by, reason, output_format)

    except typer.Exit:
        raise
    except Exception as e:
        result = {
            "success": False,
            "error": str(e),
        }
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


@app.command()
def unarchive(
    note_id: str = typer.Argument(..., help="笔记 ID"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """恢复归档笔记，重新出现在默认列表和搜索结果中"""
    try:
        if json_output:
            output_format = "json"

        from .config import use_kb

        with use_kb(kb):
            _guard_writable_cli(None, output_format=output_format, operation="unarchive")
            _unarchive_impl(note_id, output_format)

    except typer.Exit:
        raise
    except Exception as e:
        result = {
            "success": False,
            "error": str(e),
        }
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _strip_leading_h1(body: str) -> str:
    """吃掉开头空行后，至多剥掉一行 H1 标题行（# 后跟空白和非空内容）。

    与 models.from_markdown 读盘侧「无条件剥首个 H1」的口径对齐：
    标题行之前的空行、标题行之后的换行一并吃掉。不匹配（纯正文、## 二级
    标题、#标签 行）时逐字节原样返回。
    """
    m = re.match(r"^(?:[ \t]*\n)*#[ \t]+\S[^\n]*\n*", body)
    return body[m.end() :] if m else body


def _strip_frontmatter(raw: str) -> str:
    """标准化 --content-file 输入为 Note.content 等价物（#541）。

    ① 剥 UTF-8 BOM；② 存在 frontmatter 则剥除；③ 无条件剥至多一行开头 H1
    ——读盘侧 from_markdown 无条件剥首个 H1，此处补齐写盘输入侧的对称转换；
    ④ 剥后开头仍是 H1（连续双 H1，疑似结构损坏文件）时报错；
    ⑤ 剥后为空且原始输入非空时报错（防误传单行标题清空正文）。
    """
    # 去除 UTF-8 BOM
    if raw.startswith("﻿"):
        raw = raw[1:]
    match = re.match(r"^---\n.*?\n---\n+(.*)", raw, re.DOTALL)
    if match:
        body = _strip_leading_h1(match.group(1).strip()).strip()
    else:
        body = _strip_leading_h1(raw)
    # ④ 双 H1 校验：与 _strip_leading_h1 同口径（容忍开头的空白空行，#542 CR）
    if re.match(r"^(?:[ \t]*\n)*#[ \t]+\S", body):
        raise ValueError(
            "输入内容开头存在多个 H1 标题行，疑似结构损坏的笔记（双 H1/嵌套笔记）。"
            "请手动删除多余的 H1 行，或用 --content 直传修复后的内容"
        )
    if not body and raw.strip():
        raise ValueError("剥除标题行后正文为空，请确认输入内容是否正确")
    return body


def _read_content_file(content_file: str) -> str:
    """从文件或 stdin 读取内容（--content-file 共用逻辑）。

    文件与 stdin 同一语义：统一经 _strip_frontmatter 标准化——剥 frontmatter
    （如有）、无条件剥至多一行开头 H1（#541）；连续双 H1 或剥后为空会报错。
    想让正文以井号标题行开头，用 --content 直传（不做任何剥离）。
    """
    if content_file == "-":
        import sys

        return _strip_frontmatter(sys.stdin.read())

    p = Path(content_file)
    if not p.exists():
        raise ValueError(f"文件不存在: {content_file}")
    if not p.is_file():
        raise ValueError(f"路径不是文件: {content_file}")
    try:
        raw = p.read_text(encoding="utf-8")
    except PermissionError:
        raise ValueError(f"无权限读取文件: {content_file}")
    except UnicodeDecodeError:
        raise ValueError(f"文件编码错误（需要 UTF-8）: {content_file}")

    return _strip_frontmatter(raw)


def _edit_impl(
    note_id: str,
    content: Optional[str],
    content_file: Optional[str],
    title: Optional[str],
    tags: Optional[List[str]],
    note_type: Optional[str],
    source: Optional[str],
    output_format: str,
    topic: Optional[str] = None,
    kb_explicit: bool = False,  # #584：调用方是否显式指定 --kb（末位带默认值，兼容既有调用）
    subtype: Optional[str] = None,
    status: Optional[str] = None,
    superseded_by: Optional[str] = None,
    reason: Optional[str] = None,
    as_of: Optional[str] = None,
):
    """编辑笔记的内部实现"""
    # 验证：--content 和 --content-file 互斥
    if content is not None and content_file is not None:
        raise ValueError("--content 和 --content-file 不能同时指定")

    # 从文件读取内容
    if content_file is not None:
        content = _read_content_file(content_file)

    # 验证：至少指定一个编辑字段
    if all(
        v is None
        for v in [
            content,
            title,
            tags,
            note_type,
            source,
            topic,
            subtype,
            status,
            superseded_by,
            reason,
            as_of,
        ]
    ):
        raise ValueError(
            "至少指定一个要编辑的字段 "
            "(--content, --content-file, --title, --tags, --type, --source, --topic, "
            "--subtype, --status, --superseded-by, --reason, --as-of)"
        )

    # 加载笔记
    n = note.load_note_by_id(note_id)
    if not n:
        raise ValueError(f"笔记不存在: {note_id}")

    old_title = n.title
    old_content = n.content
    old_links_order = list(n.links)
    old_links = set(old_links_order)

    # 更新字段
    if content is not None:
        n.content = content
    if title is not None:
        n.title = title
    if tags is not None:
        n.tags = tags
    if source is not None:
        n.source = source if source else None  # 空字符串清除 source
    if note_type is not None:
        try:
            new_type = NoteType(note_type.lower())
        except ValueError:
            raise ValueError(f"Invalid note type: {note_type}. Use: {_NOTE_TYPE_VALUES}")
        n.type = new_type
        # 改为 session 类型时，笔记必须已有 topic 或通过 --topic 设置
        if new_type == NoteType.SESSION and not n.topic and not topic:
            raise ValueError("改为 session 类型时需要 --topic 参数")

    if topic is not None:
        n.topic = topic

    # 永久笔记原型与状态轴编辑（#736）
    has_perm_meta_edits = any(
        v is not None for v in (subtype, status, superseded_by, reason, as_of)
    )
    if has_perm_meta_edits and n.type != NoteType.PERMANENT:
        raise ValueError(
            "--subtype / --status / --superseded-by / --reason / --as-of 仅支持 permanent 笔记"
        )

    if subtype is not None:
        n.subtype = normalize_permanent_subtype(subtype)

    if status is not None:
        norm_status = normalize_permanent_status(status)
        if norm_status is None:
            raise ValueError(f"--status 不能为空，合法值: {', '.join(VALID_PERMANENT_STATUSES)}")
        if norm_status == PermanentStatus.ACTIVE.value:
            if (superseded_by is not None and superseded_by.strip()) or (
                reason is not None and reason.strip()
            ):
                raise ValueError(
                    "恢复为 --status active 时不能同时设置 --superseded-by 或 --reason"
                )
            n.status = None
            n.superseded_by = None
            n.deprecated_reason = None
        elif norm_status == PermanentStatus.HYPOTHESIS.value:
            if (superseded_by is not None and superseded_by.strip()) or (
                reason is not None and reason.strip()
            ):
                raise ValueError(
                    "设置为 --status hypothesis 时不能同时设置 --superseded-by 或 --reason"
                )
            n.status = PermanentStatus.HYPOTHESIS.value
            n.superseded_by = None
            n.deprecated_reason = None
        else:
            n.status = PermanentStatus.DEPRECATED.value

    if superseded_by is not None:
        stripped_by = superseded_by.strip()
        if not stripped_by:
            n.superseded_by = None
        else:
            by_note = note.load_note_by_id(stripped_by)
            resolved_by = by_note.id if by_note else find_note_id_by_title_or_id(stripped_by)
            if not resolved_by:
                raise ValueError(f"替代笔记不存在 (--superseded-by): {superseded_by}")
            if resolved_by == n.id:
                raise ValueError("--superseded-by 不能指向笔记自身")
            n.superseded_by = resolved_by

    if reason is not None:
        n.deprecated_reason = reason.strip() or None

    if as_of is not None:
        n.as_of = validate_as_of(as_of)

    # 如果内容被更新，解析 wiki links 并三方合并（剥离→自链过滤→去重→保留 frontmatter 独有链接，#511/#470）
    ambiguous_links: List[str] = []
    if content is not None:
        # 旧正文只用于计算正文删链差集，不重复产出歧义告警
        old_body_links, _ = resolve_wiki_links(old_content, self_id=n.id, ambiguities=[])
        resolved_links, unresolved = resolve_wiki_links(
            content, self_id=n.id, ambiguities=ambiguous_links
        )
        n.links = merge_edit_links(old_links_order, old_body_links, resolved_links)
    else:
        unresolved = []

    # #584：未显式 --kb/JFOX_KB 却落在测试库时告警；--json 下并入 kb_warning 字段
    kb_warning = _test_kb_warning(kb_explicit)
    if kb_warning:
        logger.warning(kb_warning)

    # 保存更新
    if note.update_note(n):
        # 更新反向链接
        new_links = set(n.links)

        # 新增的链接 → 添加反向链接
        added_links = new_links - old_links
        for target_id in added_links:
            target_note = note.load_note_by_id(target_id)
            if target_note and n.id not in target_note.backlinks:
                target_note.backlinks.append(n.id)
                note.save_note(target_note, add_to_index=False)

        # 移除的链接 → 删除反向链接
        removed_links = old_links - new_links
        for target_id in removed_links:
            target_note = note.load_note_by_id(target_id)
            if target_note and n.id in target_note.backlinks:
                target_note.backlinks.remove(n.id)
                note.save_note(target_note, add_to_index=False)

        links_added, links_removed = diff_links(old_links_order, n.links)
        result = {
            "success": True,
            "kb": current_kb_name(),  # #584：实际写入库名
            "note": _edit_result_note(n),
            "links_added": links_added,
            "links_removed": links_removed,
        }
        if old_title != n.title:
            result["title_changed"] = {"old": old_title, "new": n.title}
        link_warnings = _format_link_warnings(unresolved, ambiguous_links)
        if link_warnings:
            result["warnings"] = link_warnings
        if ambiguous_links:
            result["ambiguous_links"] = ambiguous_links
        if kb_warning:
            # CR-B1：与 add 成功 result 同型的条件字段，仅在命中时写入
            result["kb_warning"] = kb_warning

        # #519 / #718 写路径向量告警（语义组件缺失 + 模型维度/指纹失配，对齐 add / repair）
        from .vector_store import get_vector_store

        vs = get_vector_store()
        result.update(_write_path_warnings(vs))

        if output_format == "json":
            print(output_json(result))
        else:
            # 收集修改的字段名
            changed = []
            if content is not None:
                changed.append("content")
            if title is not None:
                changed.append("title")
            if tags is not None:
                changed.append("tags")
            if note_type is not None:
                changed.append("type")
            if source is not None:
                changed.append("source")
            if topic is not None:
                changed.append("topic")
            if subtype is not None:
                changed.append("subtype")
            if status is not None:
                changed.append("status")
            if superseded_by is not None:
                changed.append("superseded_by")
            if reason is not None:
                changed.append("deprecated_reason")
            if as_of is not None:
                changed.append("as_of")
            _print_action_table(
                "updated",
                {
                    "ID": n.id,
                    "Title": n.title,
                    "Fields": ", ".join(changed),
                },
            )
            if old_title != n.title:
                console.print(f"  [dim]Title: {old_title} → {n.title}[/dim]")
            if unresolved:
                console.print(
                    f"  [yellow]Warning: Unresolved links - {', '.join(unresolved)}[/yellow]"
                )
            if ambiguous_links:
                console.print(
                    f"  [yellow]Warning: Ambiguous links (use [[ID|Title]] to pin) - "
                    f"{'; '.join(ambiguous_links)}[/yellow]"
                )

            dim_warning = getattr(vs, "last_dimension_warning", None)
            if isinstance(dim_warning, str) and dim_warning:
                console.print(f"  [yellow]⚠ {dim_warning}[/yellow]")
                console.print("  [yellow]笔记已更新，但向量索引未刷新（旧向量已保留）。[/yellow]")

            # #519 语义组件缺失提示（对齐 dim warning 的展示模式）
            embed_warning = getattr(vs, "last_embed_warning", None)
            if isinstance(embed_warning, str) and embed_warning:
                console.print(f"  [yellow]⚠ {embed_warning}[/yellow]")
                console.print("  [yellow]笔记已更新，但语义索引未刷新。[/yellow]")
    else:
        raise Exception("Failed to update note")


@app.command()
def edit(
    note_id: str = typer.Argument(..., help="笔记 ID"),
    content: Optional[str] = typer.Option(None, "--content", "-c", help="新内容"),
    content_file: Optional[str] = typer.Option(
        None, "--content-file", help="从文件读取内容（支持长文本和特殊字符）"
    ),
    title: Optional[str] = typer.Option(None, "--title", "-t", help="新标题"),
    tags: Optional[List[str]] = typer.Option(None, "--tag", help="新标签（替换全部）"),
    note_type: Optional[str] = typer.Option(None, "--type", help=f"新类型 ({_NOTE_TYPE_SLASH})"),
    source: Optional[str] = typer.Option(None, "--source", "-s", help="新来源"),
    topic: Optional[str] = typer.Option(None, "--topic", help="会话主题（session 类型）"),
    subtype: Optional[str] = typer.Option(
        None, "--subtype", help=f"永久笔记原型 ({_PERMANENT_SUBTYPE_SLASH}，传空串清空)"
    ),
    status: Optional[str] = typer.Option(
        None,
        "--status",
        help=f"永久笔记生命周期状态 ({_PERMANENT_STATUS_SLASH}；切回 active 自动清空过时元信息)",
    ),
    superseded_by: Optional[str] = typer.Option(
        None, "--superseded-by", help="替代笔记 ID 或标题（deprecated 时使用，传空串清空）"
    ),
    reason: Optional[str] = typer.Option(
        None, "--reason", help="过时原因说明（deprecated 时使用，传空串清空）"
    ),
    as_of: Optional[str] = typer.Option(
        None, "--as-of", help="快照/调研截至日期 YYYY-MM-DD（传空串清空）"
    ),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """编辑已有笔记（保留 ID 和创建时间）"""
    try:
        # 向后兼容：--json 快捷方式
        if json_output:
            output_format = "json"

        from .config import use_kb

        with use_kb(kb):
            _guard_writable_cli(None, output_format=output_format, operation="edit")
            _edit_impl(
                note_id,
                content,
                content_file,
                title,
                tags,
                note_type,
                source,
                output_format,
                topic,
                kb_explicit=bool(kb),
                subtype=subtype,
                status=status,
                superseded_by=superseded_by,
                reason=reason,
                as_of=as_of,
            )
    except typer.Exit:
        raise
    except Exception as e:
        result = {
            "success": False,
            "error": str(e),
        }
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _query_impl(
    query_str: str,
    top: int,
    graph_depth: int,
    json_output: bool,
):
    """语义搜索 + 知识图谱联合查询的内部实现"""
    from .search_engine import get_search_engine

    engine = get_search_engine()
    # 1. 语义搜索
    vector_results = note.search_notes(query_str, top_k=top)

    # 2. 构建知识图谱并查找相关笔记
    from .graph import KnowledgeGraph

    graph = KnowledgeGraph(config).build()

    # 3. 为每个搜索结果查找图谱关联
    enriched_results = []
    for r in vector_results:
        note_id = r["id"]
        related = graph.get_related(note_id, depth=graph_depth)

        # 获取相关笔记详情
        related_notes = []
        for depth_key, note_ids in related.items():
            depth = int(depth_key.split("_")[1])
            for nid in note_ids[:3]:  # 限制每层的数量
                n = note.load_note_by_id(nid)
                if n:
                    related_notes.append(
                        {
                            "id": nid,
                            "title": n.title,
                            "type": n.type.value,
                            "depth": depth,
                        }
                    )

        enriched_results.append(
            {
                **r,
                "related_notes": related_notes,
                "graph_stats": {
                    "neighbors": len(graph.get_neighbors(note_id)),
                },
            }
        )

    degraded = engine.last_embed_warning is not None
    result = {
        "query": query_str,
        "semantic_results": len(vector_results),  # 兼容保留（降级时实为 BM25 计数）
        "effective_mode": "keyword" if degraded else "hybrid",
        "results": enriched_results,
    }
    if degraded:
        result["warnings"] = [_embed_warning_payload(engine)]

    if json_output:
        print(output_json({"success": True, **result}))
    else:
        if degraded:
            console.print(f"[yellow]⚠ {engine.last_embed_warning}[/yellow]")
        console.print(f"[bold]Query:[/bold] {query_str}")
        console.print(f"[bold]Results:[/bold] {len(enriched_results)}\n")

        for i, r in enumerate(enriched_results, 1):
            score = r.get("score", 0)
            panel_content = f"[cyan]{r['document'][:150]}...[/cyan]"

            if r["related_notes"]:
                panel_content += "\n\n[dim]Related:[/dim]"
                for rel in r["related_notes"][:3]:
                    panel_content += f"\n  - [{rel['type']}] {rel['title']}"

            console.print(
                Panel(
                    panel_content,
                    title=f"{i}. [{score:.2f}] {r['metadata'].get('title', 'Untitled')}",
                    border_style="blue",
                )
            )


@app.command()
def query(
    query_str: str = typer.Argument(..., help="搜索查询"),
    top: int = typer.Option(5, "--top", "-n", help="返回结果数量"),
    graph_depth: int = typer.Option(2, "--depth", "-d", help="图谱遍历深度"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    json_output: bool = typer.Option(True, "--json/--no-json", help="JSON 输出"),
):
    """语义搜索 + 知识图谱联合查询"""
    try:
        from .config import use_kb

        with use_kb(kb):
            _query_impl(query_str, top, graph_depth, json_output)

    except typer.Exit:
        # #519 透传拒绝路径退出码
        raise
    except Exception as e:
        result = {"success": False, "error": str(e)}
        if json_output:
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _graph_impl(
    note_id: Optional[str],
    depth: int,
    stats: bool,
    orphans: bool,
    output_format: str,
    json_output: bool,
):
    """知识图谱可视化和分析的内部实现"""
    from .graph import KnowledgeGraph

    kg = KnowledgeGraph(config).build()

    if stats:
        # 显示统计信息
        graph_stats = kg.get_stats()
        result = {
            "total_nodes": graph_stats.total_nodes,
            "total_edges": graph_stats.total_edges,
            "avg_degree": round(graph_stats.avg_degree, 2),
            "isolated_nodes": graph_stats.isolated_nodes,
            "clusters": graph_stats.clusters,
            "top_hubs": [
                {"id": nid, "title": kg.graph.nodes[nid].get("title", ""), "degree": deg}
                for nid, deg in graph_stats.hubs[:10]
            ],
        }

        if output_format == "json":
            print(output_json({"success": True, **result}))
        else:
            table = Table(title="Knowledge Graph Statistics")
            table.add_column("Metric", style="cyan")
            table.add_column("Value", style="green")
            table.add_row("Total Notes", str(graph_stats.total_nodes))
            table.add_row("Total Links", str(graph_stats.total_edges))
            table.add_row("Average Degree", f"{graph_stats.avg_degree:.2f}")
            table.add_row("Isolated Notes", str(graph_stats.isolated_nodes))
            table.add_row("Clusters", str(graph_stats.clusters))
            console.print(table)

            console.print("\n[bold]Top Connected Notes:[/bold]")
            for nid, deg in graph_stats.hubs[:10]:
                title = kg.graph.nodes[nid].get("title", "Untitled")
                console.print(f"  - {nid}: {title} ({deg} connections)")

    elif orphans:
        # 显示孤立笔记
        orphan_ids = kg.get_orphan_notes()
        orphans_list = []
        for oid in orphan_ids:
            n = note.load_note_by_id(oid)
            if n:
                orphans_list.append({"id": oid, "title": n.title, "type": n.type.value})

        result = {"orphans": orphans_list}

        if output_format == "json":
            print(output_json({"success": True, **result}))
        else:
            console.print(f"[bold]Orphan Notes ({len(orphans_list)}):[/bold]\n")
            for o in orphans_list:
                console.print(f"  - [{o['type']}] {o['title']} ({o['id']})")

    elif note_id:
        # 显示特定笔记的图谱
        if note_id not in kg.graph:
            if output_format == "json":
                print(output_json({"success": False, "error": f"Note not found: {note_id}"}))
            else:
                console.print(f"[red]Note not found: {note_id}[/red]")
            raise typer.Exit(1)

        related = kg.get_related(note_id, depth=depth)
        n = note.load_note_by_id(note_id)

        result = {
            "note_id": note_id,
            "title": n.title if n else "",
            "related": related,
        }

        if output_format == "json":
            print(output_json({"success": True, **result}))
        else:
            tree = Tree(f"[bold]{n.title}[/bold] ({note_id})")  # type: ignore[union-attr]

            for depth_key, note_ids in related.items():
                depth_num = depth_key.split("_")[1]
                level = tree.add(f"[dim]Depth {depth_num}[/dim]")
                for nid in note_ids[:10]:  # 限制显示数量
                    rel_note = note.load_note_by_id(nid)
                    if rel_note:
                        level.add(f"[{rel_note.type.value}] {rel_note.title}")

            console.print(tree)

    else:
        # 显示整体图谱文本可视化
        viz = kg.visualize_text()
        console.print(viz)


@app.command()
def graph(
    note_id: Optional[str] = typer.Option(None, "--note", "-n", help="查看特定笔记的图谱"),
    depth: int = typer.Option(2, "--depth", "-d", help="遍历深度"),
    stats: bool = typer.Option(False, "--stats", "-s", help="显示统计信息"),
    orphans: bool = typer.Option(False, "--orphans", "-o", help="显示孤立笔记"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """知识图谱可视化和分析"""
    try:
        # 处理 --json 快捷方式
        if json_output:
            output_format = "json"

        from .config import use_kb

        with use_kb(kb):
            _graph_impl(note_id, depth, stats, orphans, output_format, json_output)

    except typer.Exit:
        raise
    except Exception as e:
        result = {"success": False, "error": str(e)}
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _daily_impl(
    date: Optional[str],
    output_format: str,
    json_output: bool,
):
    """查看某天笔记的内部实现"""
    if date:
        target_date = datetime.strptime(date, "%Y-%m-%d")
    else:
        target_date = datetime.now()

    date_str = target_date.strftime("%Y%m%d")

    # 查找当天的笔记
    from .note_index import get_note_index

    idx = get_note_index()
    all_meta = idx.get_all_meta()
    daily_notes = [m for m in all_meta if m.id.startswith(date_str)]

    result = {
        "date": target_date.strftime("%Y-%m-%d"),
        "total": len(daily_notes),
        "notes": [
            {
                "id": m.id,
                "title": m.title,
                "type": m.type.value,
                "created": m.created,
            }
            for m in daily_notes
        ],
    }

    if output_format == "json":
        print(output_json({"success": True, **result}))
    else:
        console.print(f"[bold]Notes for {target_date.strftime('%Y-%m-%d')}:[/bold]\n")
        if daily_notes:
            for m in daily_notes:
                console.print(f"- [{m.type.value}] {m.title}")
        else:
            console.print("[dim]No notes found for this date.[/dim]")


@app.command()
def daily(
    date: Optional[str] = typer.Option(None, "--date", "-d", help="日期 (YYYY-MM-DD, 默认今天)"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """查看某天的笔记（默认今天）"""
    try:
        # 处理 --json 快捷方式
        if json_output:
            output_format = "json"

        from .config import use_kb

        with use_kb(kb):
            _daily_impl(date, output_format, json_output)

    except Exception as e:
        result = {"success": False, "error": str(e)}
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _inbox_impl(
    limit: int,
    output_format: str,
    json_output: bool,
):
    """查看临时笔记的内部实现"""
    from .note_index import get_note_index

    idx = get_note_index()
    # 查询 fleeting 和 session 类型笔记（不传 limit，合并后再截断）
    fleeting_notes = idx.list_meta(note_type=NoteType.FLEETING)
    session_notes = idx.list_meta(note_type=NoteType.SESSION)
    all_notes = fleeting_notes + session_notes
    # Sort by created descending
    all_notes.sort(key=lambda m: m.created or "", reverse=True)
    all_notes = all_notes[:limit]

    result = {
        "total": len(all_notes),
        "notes": [
            {
                "id": m.id,
                "title": m.title,
                "type": m.type.value,
                "created": m.created,
                "filepath": m.filepath if m.filepath else None,
            }
            for m in all_notes
        ],
    }

    if output_format == "json":
        print(output_json({"success": True, **result}))
    else:
        console.print(f"[bold]Inbox ({len(all_notes)}):[/bold]\n")
        for m in all_notes:
            time_str = m.created[11:16] if m.created and len(m.created) >= 16 else ""
            type_badge = {"fleeting": "fl", "session": "se"}.get(m.type.value, "??")
            console.print(f"- [{time_str}] [{type_badge}] {m.title}")


def _build_suggest_links_payload(
    content: str,
    suggestions: List[Dict[str, Any]],
    threshold: float,
    warning: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构造 suggest-links --json 输出（#502/#560）。

    保留既有 suggestions / total_suggestions 字段，同时提供与 search --json 同构的
    results / total 快捷别名，使 `.results[].title` 等 jq 表达式在两命令间通用。
    """
    items = list(suggestions)
    payload: Dict[str, Any] = {
        "success": True,
        "content": content[:200] + "..." if len(content) > 200 else content,
        "total": len(items),
        "total_suggestions": len(items),
        "threshold": threshold,
        "results": items,
        "suggestions": items,
    }
    if warning is not None:
        payload["warnings"] = [warning]
    return payload


def _suggest_links_impl(
    content: str,
    top_k: int,
    threshold: float,
    output_format: str,
    json_output: bool,
):
    """推荐链接笔记的内部实现"""
    suggestions = note.suggest_links(content, top_k=top_k, threshold=threshold)

    # #519 降级检测：语义路缺失时引擎会写入告警（关键词匹配照常返回）
    from .search_engine import get_search_engine

    engine = get_search_engine()
    degraded = engine.last_embed_warning is not None

    if output_format == "json":
        warning = _embed_warning_payload(engine) if degraded else None
        # #502/#560 统一 schema：成功路径携带 success 标志及 results/total 同构别名
        print(
            output_json(
                _build_suggest_links_payload(content, suggestions, threshold, warning=warning)
            )
        )
    else:
        if degraded:
            console.print("[yellow]⚠ 语义组件不可用，当前仅使用关键词匹配[/yellow]")
        if suggestions:
            console.print(f"[bold]Suggested links (threshold: {threshold}):[/bold]\n")
            for i, s in enumerate(suggestions, 1):
                match_badge = (
                    "[cyan]semantic[/cyan]"
                    if s["match_type"] == "semantic"
                    else "[yellow]keyword[/yellow]"
                )
                console.print(f"{i}. [{s['score']:.2f}] {s['title']} ({s['id']})")
                console.print(f"   Match type: {match_badge}")
                if s.get("matched_keywords"):
                    console.print(f"   Keywords: {', '.join(s['matched_keywords'])}")
                console.print()

            console.print('[dim]Use with: jfox add "... [[note title]] ..."[/dim]')
        else:
            console.print(f"[dim]No suggestions found (threshold: {threshold})[/dim]")


@app.command()
def suggest_links(
    content: str = typer.Argument(..., help="内容文本（用于推荐相关笔记）"),
    top_k: int = typer.Option(5, "--top", "-n", help="返回建议数量"),
    threshold: float = typer.Option(0.6, "--threshold", "-t", help="相似度阈值 (0-1)"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """
    根据内容推荐可以链接的已有笔记

    使用 cosine 语义相似度 + 关键词匹配的混合策略，帮助发现知识间的联系。

    返回项的 match_type 区分两类分数：semantic 是 cosine 语义相似度（threshold 生效）；
    keyword 是关键词重合率合成分（0.3–0.6，准入线为 threshold×0.5）。两量纲不可直接比较；
    cosine 在本库普遍偏高，0.6 为噪声地板非强相关，应按排序取 top-N 并看 match_type。

    示例:
        jfox suggest-links "今天学习了 Python 的 async/await 机制"
        jfox suggest-links "笔记内容" --top 10 --threshold 0.5
    """
    # 处理 --json 快捷方式
    if json_output:
        output_format = "json"

    try:
        from .config import use_kb

        with use_kb(kb):
            _suggest_links_impl(content, top_k, threshold, output_format, json_output)

    except Exception as e:
        result = {"success": False, "error": str(e)}
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


@app.command()
def inbox(
    limit: int = typer.Option(20, "--limit", "-n", help="显示数量"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """查看临时笔记和会话记录 (Fleeting + Session Notes)"""
    try:
        # 处理 --json 快捷方式
        if json_output:
            output_format = "json"

        from .config import use_kb

        with use_kb(kb):
            _inbox_impl(limit, output_format, json_output)

    except Exception as e:
        result = {"success": False, "error": str(e)}
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _supports_incremental_rebuild(indexer: Any) -> bool:
    """判断 indexer 实例是否提供真实的 rebuild_index()（兼容旧测试桩与 MagicMock，#693）。"""
    from unittest.mock import NonCallableMock

    return not isinstance(indexer, NonCallableMock) and callable(
        getattr(indexer, "rebuild_index", None)
    )


def _index_impl(action: str, output_format: str, backlinks: bool = False, force: bool = False):
    """索引管理实现：查看状态、重建索引、验证完整性"""
    if action in ("rebuild", "rebuild-bm25", "repair"):
        _guard_writable_cli(None, output_format=output_format, operation=f"index {action}")
    if action == "rebuild-bm25":
        # 重建 BM25 索引
        from . import note as note_module
        from .bm25_index import get_bm25_index

        if output_format != "json":
            console.print("[yellow]Rebuilding BM25 index...[/yellow]")
        bm25_index = get_bm25_index()
        notes = note_module.list_notes(limit=None, include_archived=True, include_deprecated=True)
        success = bm25_index.rebuild_from_notes(notes)

        # #539 / #718：成功路径落盘索引状态（失败不写；rebuild-bm25 保留既有向量模型指纹）
        if success:
            from .index_state import build_rebuild_state, load_index_state, save_index_state

            save_index_state(
                build_rebuild_state(
                    semantic=False,
                    notes=len(notes),
                    existing_state=load_index_state(config),
                ),
                config,
            )

        result = {
            "success": success,
            "indexed": len(notes),
        }

        if output_format == "json":
            print(output_json(result))
        else:
            if success:
                console.print(f"[green]✓[/green] BM25 index rebuilt: {len(notes)} notes")
            else:
                console.print("[red]✗[/red] Failed to rebuild BM25 index")

    elif action == "bm25-status":
        # 查看 BM25 索引状态
        from .bm25_index import get_bm25_index

        bm25_index = get_bm25_index()
        stats = bm25_index.get_stats()

        result = {
            "bm25_index": stats,
        }

        if output_format == "json":
            print(output_json({"success": True, **result}))
        else:
            table = Table(title="BM25 Index Status")
            table.add_column("Property", style="cyan")
            table.add_column("Value", style="green")
            table.add_row("Indexed Documents", str(stats["indexed"]))
            table.add_row("Index Version", str(stats["version"]))
            table.add_row("Index File", str(stats["index_path"]))
            table.add_row("Index Exists", "Yes" if stats["index_exists"] else "No")
            console.print(table)

    else:
        from .indexer import Indexer
        from .vector_store import get_vector_store

        vector_store = get_vector_store()
        indexer = Indexer(config, vector_store)

        if action == "status":
            # #539 / #718：只显示真实持久化状态与索引模型指纹一致性（绝不加载模型）
            from .bm25_index import get_bm25_index
            from .index_state import extract_index_fingerprint, load_index_state

            vs_stats = vector_store.get_stats()
            bm25_stats = get_bm25_index().get_stats()
            state = load_index_state(config)
            stored_fp = extract_index_fingerprint(state)
            vs_total = vs_stats.get("total_notes", 0)
            observed_dim = (
                _peek_vector_store_dimension(vector_store)
                if stored_fp.embedding_dimension is None
                and isinstance(vs_total, int)
                and vs_total > 0
                else None
            )
            runtime_id = _resolve_readonly_runtime_identity()
            fp_payload = _build_index_model_fingerprint_payload(
                state,
                current=runtime_id,
                observed_dimension=observed_dim,
                index_count=vs_total if isinstance(vs_total, int) else None,
            )
            payload = _index_status_payload(
                vs_stats, bm25_stats, state, model_fingerprint=fp_payload
            )

            if output_format == "json":
                print(output_json({"success": True, **payload}))
            else:
                table = Table(title="Index Status")
                table.add_column("Property", style="cyan")
                table.add_column("Value", style="green")
                table.add_row(
                    "Vector Store Notes", str(payload["vector_store"].get("total_notes", 0))
                )
                table.add_row("BM25 Indexed", str(payload["bm25_indexed"]))
                table.add_row("Last Rebuild", str(payload["last_rebuild"] or "Never"))
                repaired = payload.get("last_repair_repaired")
                removed = payload.get("last_repair_removed")
                last_repair = payload.get("last_repair")
                if last_repair and repaired is not None and removed is not None:
                    last_repair_display = f"{last_repair} ({repaired} repaired, {removed} removed)"
                else:
                    last_repair_display = str(last_repair or "Never")
                table.add_row("Last Repair", last_repair_display)

                mf = payload["model_fingerprint"]
                idx_parts = [str(mf["indexed_model"])]
                if mf.get("indexed_dimension") is not None:
                    idx_parts.append(f"dim={mf['indexed_dimension']}")
                if mf.get("indexed_fingerprint"):
                    idx_parts.append(f"fp={mf['indexed_fingerprint']}")
                table.add_row("Index Model", " ".join(idx_parts))

                if mf.get("current_model") or mf.get("current_dimension") is not None:
                    cur_parts = [str(mf.get("current_model") or "unknown")]
                    if mf.get("current_dimension") is not None:
                        cur_parts.append(f"dim={mf['current_dimension']}")
                    if mf.get("current_fingerprint"):
                        cur_parts.append(f"fp={mf['current_fingerprint']}")
                    cur_parts.append(f"[{mf.get('current_source', 'unknown')}]")
                    cur_display = " ".join(cur_parts)
                else:
                    cur_display = "Unloaded (auto)"
                table.add_row("Current Model", cur_display)

                fp_status = mf.get("status")
                if fp_status == "consistent":
                    consistency_display = "[green]Consistent[/green]"
                elif fp_status == "mismatch":
                    reasons = ", ".join(mf.get("mismatch_reasons") or [])
                    consistency_display = f"[red]Mismatch ({reasons})[/red]"
                elif fp_status == "legacy_unknown":
                    consistency_display = (
                        "[yellow]Unknown (legacy index — run jfox index rebuild to record)[/yellow]"
                    )
                elif fp_status == "empty":
                    consistency_display = "[dim]Empty[/dim]"
                else:
                    consistency_display = "[dim]Unknown (runtime unloaded)[/dim]"
                table.add_row("Model Consistency", consistency_display)
                console.print(table)
                if fp_status == "mismatch":
                    console.print(
                        "[yellow]⚠ 索引与当前模型不一致，请执行 `jfox index rebuild` 重建索引，"
                        "并检查 `jfox similarity stats` 与 ~/.zk_config.json 中的 "
                        "similarity / note_add.dedup_threshold 阈值校准。[/yellow]"
                    )

        elif action == "rebuild":
            from .embedding_backend import (
                EmbeddingBackend,
                format_embed_hint,
                get_backend,
                is_embedding_service_available,
                resolve_runtime_identity_from_backend,
            )
            from .index_state import (
                build_rebuild_state,
                extract_index_fingerprint,
                load_index_state,
                merge_fingerprint_state,
                save_index_state,
            )
            from .indexer import RebuildReport

            existing_state = load_index_state(config)
            semantic_available = is_embedding_service_available()
            rebuild_mode: str = "skipped"
            fallback_reasons: List[str] = []
            report = RebuildReport(mode="full", indexed=0, reused=0, removed=0)

            if semantic_available:
                if output_format != "json":
                    console.print("[yellow]Rebuilding index...[/yellow]")
                if _supports_incremental_rebuild(indexer):
                    report = indexer.rebuild_index(force=force, quiet=(output_format == "json"))
                else:
                    legacy_count = indexer.index_all()
                    report = RebuildReport(
                        mode="full",
                        fallback_reasons=["force"] if force else [],
                        indexed=legacy_count,
                        reused=0,
                        removed=0,
                        reset_performed=True,
                    )
                rebuild_mode = report.mode
                fallback_reasons = list(report.fallback_reasons)
            else:
                # #519：无编码能力时不触碰向量库（绝不 reset collection 或删孤儿），
                # 只重建 BM25，既有向量行原样保留
                logger.info("语义组件不可用，跳过语义索引重建（#519）")
                if output_format != "json":
                    console.print("[yellow]语义组件不可用，跳过语义索引重建（#519）[/yellow]")

            count = report.indexed

            # 同时重建 BM25 索引
            from . import note as note_module
            from .bm25_index import get_bm25_index

            bm25_index = get_bm25_index()
            notes = note_module.list_notes(
                limit=None, include_archived=True, include_deprecated=True
            )
            bm25_success = bm25_index.rebuild_from_notes(notes)

            # #539 / #718 / #693：按增量/全量/跳过分别持久化模型指纹与重建状态
            rebuilt_runtime = None
            verified_fp = False
            if semantic_available and count > 0 and report.aborted_reason is None:
                backend_obj = get_backend()
                rebuilt_runtime = resolve_runtime_identity_from_backend(backend_obj)
                runtime_verified = (
                    rebuilt_runtime.source in ("daemon", "local")
                    if isinstance(backend_obj, EmbeddingBackend)
                    else True
                )
                verified_fp = (
                    runtime_verified and rebuilt_runtime.to_index_fingerprint().has_model_identity()
                )

            if semantic_available and report.mode == "incremental":
                preserved_fp = extract_index_fingerprint(existing_state)
                incremental_ok = (
                    report.aborted_reason is None
                    and report.failed == 0
                    and (report.reused > 0 or count > 0 or len(notes) == 0)
                )
                if bm25_success:
                    if incremental_ok and count > 0 and verified_fp and rebuilt_runtime is not None:
                        save_index_state(
                            build_rebuild_state(
                                semantic=True,
                                notes=len(notes),
                                embedding_model=rebuilt_runtime.model,
                                adapter_fingerprint=rebuilt_runtime.adapter_fingerprint,
                                embedding_dimension=rebuilt_runtime.dimension,
                            ),
                            config,
                        )
                    elif incremental_ok:
                        # 零重算复用或删空库：显式透传已验证的既有指纹，避免被误清空
                        save_index_state(
                            build_rebuild_state(
                                semantic=True,
                                notes=len(notes),
                                embedding_model=preserved_fp.embedding_model,
                                adapter_fingerprint=preserved_fp.adapter_fingerprint,
                                embedding_dimension=preserved_fp.embedding_dimension,
                            ),
                            config,
                        )
                    else:
                        # 增量写/删失败或中止：集合未被 reset，保留既有指纹但不得虚报 semantic=True
                        save_index_state(
                            build_rebuild_state(
                                semantic=False,
                                notes=len(notes),
                                existing_state=existing_state,
                            ),
                            config,
                        )
                elif incremental_ok and count > 0 and verified_fp and rebuilt_runtime is not None:
                    fp = rebuilt_runtime.to_index_fingerprint()
                    save_index_state(merge_fingerprint_state(existing_state, fp), config)
            else:
                semantic_rebuilt = (
                    semantic_available
                    and report.aborted_reason is None
                    and (count > 0 or len(notes) == 0)
                )
                if bm25_success:
                    if semantic_rebuilt and verified_fp and rebuilt_runtime is not None:
                        save_index_state(
                            build_rebuild_state(
                                semantic=True,
                                notes=len(notes),
                                embedding_model=rebuilt_runtime.model,
                                adapter_fingerprint=rebuilt_runtime.adapter_fingerprint,
                                embedding_dimension=rebuilt_runtime.dimension,
                            ),
                            config,
                        )
                    elif semantic_available and report.reset_performed:
                        # 向量集合已由 reset_collection() 清空：不沿用已失效的旧指纹，也不落盘未验证的伪指纹
                        save_index_state(
                            build_rebuild_state(
                                semantic=semantic_rebuilt,
                                notes=len(notes),
                            ),
                            config,
                        )
                    else:
                        save_index_state(
                            build_rebuild_state(
                                semantic=False,
                                notes=len(notes),
                                existing_state=existing_state,
                            ),
                            config,
                        )
                elif semantic_rebuilt and verified_fp and rebuilt_runtime is not None:
                    # BM25 失败但向量库已重建：仍刷新向量指纹防止残留旧模型指纹导致后续误判（#718 B1）
                    fp = rebuilt_runtime.to_index_fingerprint()
                    save_index_state(merge_fingerprint_state(existing_state, fp), config)

            result = {
                "success": True,
                "mode": rebuild_mode,
                "fallback_reasons": fallback_reasons,
                "indexed": count,
                "reused": report.reused,
                "removed": report.removed,
                "semantic_skipped": not semantic_available,
                "bm25_rebuilt": bm25_success,
                "bm25_indexed": len(notes),
            }
            if not semantic_available:
                result["warnings"] = [
                    {
                        "code": "embedding_unavailable",
                        "message": format_embed_hint("重建语义索引"),
                        "fallback": "bm25_only",
                    }
                ]

            # 如果指定 --backlinks，重新计算 backlinks
            if backlinks:
                bl_result = _rebuild_backlinks_impl(output_format=output_format)
                result.update(bl_result)

            if output_format == "json":
                print(output_json(result))
            else:
                if semantic_available:
                    if rebuild_mode == "incremental":
                        console.print(
                            f"[green]✓[/green] Vector index rebuilt (incremental): "
                            f"{count} indexed, {report.reused} reused, {report.removed} removed"
                        )
                    else:
                        reason_suffix = (
                            f", reason: {', '.join(fallback_reasons)}" if fallback_reasons else ""
                        )
                        console.print(
                            f"[green]✓[/green] Vector index rebuilt (full{reason_suffix}): "
                            f"{count} indexed, {report.reused} reused, {report.removed} removed"
                        )
                else:
                    console.print(f"[green]✓[/green] Indexed {count} notes")
                    console.print(f"[yellow]⚠ {format_embed_hint('重建语义索引')}[/yellow]")
                if bm25_success:
                    console.print(f"[green]✓[/green] BM25 index rebuilt: {len(notes)} notes")
                else:
                    console.print("[yellow]⚠[/yellow] ChromaDB rebuilt, but BM25 rebuild failed")
                if backlinks and result.get("backlinks_rebuilt"):
                    console.print(
                        f"[green]✓[/green] Backlinks rebuilt: "
                        f"{result.get('backlinks_updated', 0)} note(s) updated / "
                        f"{result.get('backlinks_total', 0)} scanned"
                    )
                    failed = result.get("backlinks_failed", 0)
                    if failed > 0:
                        console.print(
                            f"[yellow]⚠[/yellow] {failed} note(s) failed to save during backlinks rebuild"
                        )
                    unresolved = result.get("unresolved_links", [])
                    if unresolved:
                        console.print(
                            f"[yellow]⚠[/yellow] Unresolved links: {', '.join(unresolved[:5])}"
                        )
                        if len(unresolved) > 5:
                            console.print(f"[yellow]  ... and {len(unresolved) - 5} more[/yellow]")

        elif action == "verify":
            from .bm25_index import get_bm25_index

            indexer.bm25_index = get_bm25_index()
            verification = indexer.verify_index(check_norms=True)

            result = verification

            if output_format == "json":
                # verify 报告本身执行成功即 success:true；执行错误经 verification["error"] 传导
                print(output_json({"success": not result.get("error"), **result}))
                if result.get("error"):
                    raise typer.Exit(1)
            else:
                if verification.get("error"):
                    console.print(f"[red]✗[/red] {verification['error']}")
                    raise typer.Exit(1)

                checked = verification.get("checked", "vector_store")
                if checked == "vector_store+bm25":
                    console.print("[bold]Index Verification (Vector Store + BM25)[/bold]")
                else:
                    console.print(
                        "[bold]Vector Store Verification[/bold] "
                        "[dim](BM25 not covered — see `jfox index bm25-status`)[/dim]"
                    )
                if verification["healthy"]:
                    console.print("[green]✓[/green] Index is healthy")
                else:
                    console.print("[yellow]⚠[/yellow] Index has issues")

                console.print(f"  Checked: {checked}")
                console.print(f"  Files: {verification['total_files']}")
                console.print(f"  Valid IDs: {verification['unique_ids']}")
                console.print(f"  Vector Indexed: {verification['total_indexed']}")
                if "bm25_total_indexed" in verification:
                    console.print(f"  BM25 Indexed: {verification['bm25_total_indexed']}")
                vector_norms = verification.get("vector_norms")
                if isinstance(vector_norms, dict):
                    if vector_norms.get("checked", 0) == 0:
                        console.print("  Vector Norms: n/a (0 vectors)")
                    elif vector_norms.get("healthy"):
                        console.print(
                            "  Vector Norms: ok "
                            f"(min={vector_norms['min_norm']}, "
                            f"median={vector_norms['median_norm']}, "
                            f"max={vector_norms['max_norm']})"
                        )
                    else:
                        reasons = ", ".join(vector_norms.get("reasons") or [])
                        console.print(
                            f"  Vector Norms: [yellow]anomalous "
                            f"({vector_norms['abnormal_count']}/{vector_norms['checked']}; "
                            f"{reasons})[/yellow]"
                        )

                if verification["unreadable_files"]:
                    console.print(
                        f"\n[yellow]Unreadable files "
                        f"({len(verification['unreadable_files'])}):[/yellow]"
                    )
                    for p in verification["unreadable_files"][:5]:
                        console.print(f"  - {p}")

                if verification["duplicate_ids"]:
                    console.print(
                        f"\n[yellow]Duplicate IDs ({len(verification['duplicate_ids'])}):[/yellow]"
                    )
                    for d in verification["duplicate_ids"][:5]:
                        console.print(f"  - {d['id']}")

                if verification["missing_from_index"]:
                    console.print(
                        f"\n[yellow]Missing from vector index "
                        f"({len(verification['missing_from_index'])}):[/yellow]"
                    )
                    for nid in verification["missing_from_index"][:5]:
                        console.print(f"  - {nid}")

                if verification["orphaned_in_index"]:
                    console.print(
                        f"\n[yellow]Orphaned in vector index "
                        f"({len(verification['orphaned_in_index'])}):[/yellow]"
                    )
                    for nid in verification["orphaned_in_index"][:5]:
                        console.print(f"  - {nid}")

                if verification.get("bm25_missing_from_index"):
                    console.print(
                        f"\n[yellow]Missing from BM25 index "
                        f"({len(verification['bm25_missing_from_index'])}):[/yellow]"
                    )
                    for nid in verification["bm25_missing_from_index"][:5]:
                        console.print(f"  - {nid}")

                if verification.get("bm25_orphaned_in_index"):
                    console.print(
                        f"\n[yellow]Orphaned in BM25 index "
                        f"({len(verification['bm25_orphaned_in_index'])}):[/yellow]"
                    )
                    for nid in verification["bm25_orphaned_in_index"][:5]:
                        console.print(f"  - {nid}")

                vector_norms = verification.get("vector_norms")
                if isinstance(vector_norms, dict) and not vector_norms.get("healthy", True):
                    reasons = ", ".join(vector_norms.get("reasons") or [])
                    console.print(
                        f"\n[yellow]Vector norm anomalies "
                        f"({vector_norms['abnormal_count']}/{vector_norms['checked']}; "
                        f"reasons={reasons}; "
                        f"min={vector_norms['min_norm']}, "
                        f"median={vector_norms['median_norm']}, "
                        f"max={vector_norms['max_norm']}):[/yellow]"
                    )
                    abnormal_ids = vector_norms.get("abnormal_ids") or []
                    for nid in abnormal_ids[:5]:
                        console.print(f"  - {nid}")
                    if len(abnormal_ids) > 5:
                        console.print(f"  ... and {len(abnormal_ids) - 5} more")
                    console.print(
                        "  [dim]Hint: Run `jfox index rebuild --force` to re-encode all vectors "
                        "with the active model (`jfox index repair` only fixes ID diffs).[/dim]"
                    )

        elif action == "repair":
            from .bm25_index import get_bm25_index
            from .embedding_backend import is_embedding_service_available
            from .index_state import (
                build_repair_state,
                load_index_state,
                merge_repair_state,
                save_index_state,
            )
            from .indexer import execute_repair, plan_repair

            bm25_index = get_bm25_index()
            indexer.bm25_index = bm25_index
            verification = indexer.verify_index()
            try:
                plan = plan_repair(verification, is_embedding_service_available())
            except ValueError as e:
                # 本分支内按 output_format 发射 JSON：通用处理器只认 --json 不认 --format json
                if output_format == "json":
                    print(output_json({"success": False, "error": str(e)}))
                else:
                    console.print(f"[red]✗[/red] {e}")
                raise typer.Exit(1)

            try:
                report = execute_repair(plan, indexer.vector_store, bm25_index, config)
            except Exception as e:
                # execute_repair 不捕获批量 API 抛出的异常；CLI 是契约边界，
                # success:false 不得以 traceback 形式逃逸
                if output_format == "json":
                    print(output_json({"success": False, "error": f"repair aborted: {e}"}))
                else:
                    console.print(f"[red]✗[/red] repair aborted: {e}")
                raise typer.Exit(1)
            result = report.to_dict()
            result.update(_write_path_warnings(vector_store))

            if result["success"]:
                # 成功路径才落盘；merge 保证不丢 last_rebuild（#539 的 rebuild 留下的键）
                save_index_state(
                    merge_repair_state(
                        load_index_state(config),
                        build_repair_state(
                            repaired=len(report.repaired), removed=len(report.removed)
                        ),
                    ),
                    config,
                )

            if output_format == "json":
                print(output_json(result))
            else:
                if result["success"]:
                    console.print("[green]✓[/green] Index repair finished")
                else:
                    console.print(f"[red]✗[/red] {result['error']}")

                console.print(f"  Checked:      {report.checked}")
                console.print(f"  Repaired:     {len(report.repaired)}")
                console.print(f"  Removed:      {len(report.removed)}")
                console.print(f"  BM25 Added:   {report.bm25_added}")
                console.print(f"  BM25 Removed: {report.bm25_removed}")
                console.print(f"  Failed:       {len(report.failed)}")
                console.print(f"  Skipped (no embedding): {len(report.skipped_no_embedding)}")

                for warning in result.get("vector_dimension_warning"), result.get(
                    "semantic_index_warning"
                ):
                    if warning:
                        console.print(f"  [yellow]⚠ {warning}[/yellow]")
                if result.get("vector_dimension_warning"):
                    console.print(
                        "  [yellow]向量索引写入被拒绝，需 `jfox index rebuild`（先确认 embedding 模型一致）[/yellow]"
                    )

                _print_repair_id_list("Repaired", report.repaired)
                _print_repair_id_list("Removed", report.removed)
                _print_repair_id_list("Skipped", report.skipped_no_embedding)
                if report.failed:
                    console.print("\n[yellow]Failed entries:[/yellow]")
                    for f in report.failed[:5]:
                        console.print(
                            f"  - {f['stage']}: {f.get('id') or '(batch)'} — {f['error']}"
                        )
                    if len(report.failed) > 5:
                        console.print(f"  ... and {len(report.failed) - 5} more")
                if report.duplicate_ids:
                    console.print(
                        f"\n[yellow]Duplicate IDs ({len(report.duplicate_ids)}):[/yellow]"
                    )
                    for d in report.duplicate_ids[:5]:
                        console.print(f"  - {d['id']}")
                if report.unreadable_files:
                    console.print(
                        f"\n[yellow]Unreadable files ({len(report.unreadable_files)}):[/yellow]"
                    )
                    for p in report.unreadable_files[:5]:
                        console.print(f"  - {p}")

                # noop 文案分两种情形（R2-G1 / #616 双索引口径）
                if report.noop:
                    if not report.skipped_no_embedding:
                        if report.checked == "vector_store+bm25":
                            console.print("[green]向量与 BM25 差集均已一致，无需修复[/green]")
                        else:
                            console.print("[green]向量差集已一致，无需修复[/green]")
                        if report.duplicate_ids or report.unreadable_files:
                            console.print(
                                f"[yellow]另有 {len(report.duplicate_ids)} 条重复 id / "
                                f"{len(report.unreadable_files)} 个不可读文件，见 `index verify`[/yellow]"
                            )
                elif (
                    not report.repaired
                    and not report.removed
                    and not report.bm25_added
                    and not report.bm25_removed
                    and report.skipped_no_embedding
                ):
                    console.print(
                        f"[yellow]无可执行的修复：{len(report.skipped_no_embedding)} 条 missing "
                        f"因语义组件不可用被跳过（见 skipped_no_embedding）[/yellow]"
                    )

                if report.checked == "vector_store+bm25":
                    console.print(
                        "[dim]覆盖范围: 向量索引 + BM25 索引（id 级差集修复；内部损坏请用 `jfox index rebuild`）[/dim]"
                    )
                else:
                    console.print(
                        "[dim]BM25 自身漂移不在本次覆盖范围，见 `jfox index bm25-status`[/dim]"
                    )

            # D12：success:false → exit 1，与输出格式无关（JSON 先打印再退出）
            if not result["success"]:
                raise typer.Exit(1)

        else:
            console.print(
                f"[red]Unknown action: {action}. "
                "Use: status, rebuild, verify, repair, rebuild-bm25, bm25-status[/red]"
            )
            raise typer.Exit(1)


@app.command()
def index(
    action: str = typer.Argument(
        "status", help="操作: status, rebuild, verify, repair, rebuild-bm25, bm25-status"
    ),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
    backlinks: bool = typer.Option(False, "--backlinks", "-b", help="rebuild 时重新计算反向链接"),
    force: bool = typer.Option(
        False,
        "--force",
        help="rebuild 时强制清空向量集合并全量重新编码（跳过 content_sha256 增量复用）",
    ),
):
    """索引管理：查看状态、重建索引、验证完整性、增量修复"""
    try:
        # 处理 --json 快捷方式
        if json_output:
            output_format = "json"

        from .config import use_kb

        with use_kb(kb):
            _index_impl(action, output_format, backlinks=backlinks, force=force)

    except typer.Exit:
        raise
    except Exception as e:
        result = {"success": False, "error": str(e)}
        if json_output:
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


# =============================================================================
# 知识库管理命令
# =============================================================================


@app.command()
def kb(
    action: str = typer.Argument(
        "list", help="操作: list, create, switch/use, remove, info, current, rename"
    ),
    name: Optional[str] = typer.Argument(None, help="知识库名称"),
    new_name: Optional[str] = typer.Argument(None, help="新名称（仅 rename 使用）"),
    path: Optional[str] = typer.Option(None, "--path", "-p", help="知识库路径（仅 create 使用）"),
    description: Optional[str] = typer.Option(None, "--desc", "-d", help="知识库描述"),
    force: bool = typer.Option(False, "--force", "-f", help="强制操作（删除时跳过确认）"),
    set_default: bool = typer.Option(False, "--default", help="创建后设为默认"),
    output_format: str = typer.Option(
        "table", "--format", help="输出格式: json, table, csv, yaml（仅 list/info/current 有效）"
    ),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """
    知识库管理：列出、创建、切换、删除知识库

    示例:
        jfox kb list                    # 列出所有知识库
        jfox kb create work             # 创建名为 work 的知识库（~/.zettelkasten/work/）
        jfox kb create work --desc "工作笔记"
        jfox kb use work                # 切换到 work 知识库（或 jfox kb switch work）
        jfox kb current                 # 显示当前知识库
        jfox kb info work               # 查看 work 知识库详情
        jfox kb remove temp --force     # 强制删除 temp 知识库
        jfox kb rename old new          # 重命名知识库
    """
    try:
        manager = get_kb_manager()

        if action == "list":
            # 列出所有知识库
            from .formatters import OutputFormatter

            stats_list = manager.list_all()

            result = {
                "current": manager.config_manager.get_default_kb_name(),
                "knowledge_bases": [
                    {
                        "name": s.name,
                        "path": str(s.path),
                        "total_notes": s.total_notes,
                        "by_type": s.by_type,
                        "created": s.created,
                        "last_used": s.last_used,
                        "description": s.description,
                        "is_current": s.is_current,
                        **(
                            {
                                "readonly": True,
                                "mount_type": s.mount_type,
                                "mount_source": s.mount_source,
                                "last_synced": s.last_synced,
                                "owner": s.owner,
                            }
                            if s.readonly
                            else {}
                        ),
                    }
                    for s in stats_list
                ],
            }

            # 处理 --json 快捷方式
            if json_output:
                output_format = "json"

            # 根据格式输出
            if output_format == "json":
                print(OutputFormatter.to_json({"success": True, **result}))
            elif output_format == "yaml":
                print(OutputFormatter.to_yaml(result))
            elif output_format == "csv":
                # CSV 格式
                flat_data = []
                for s in stats_list:
                    flat_data.append(
                        {
                            "name": s.name,
                            "path": str(s.path),
                            "total_notes": s.total_notes,
                            "fleeting": s.by_type.get("fleeting", 0),
                            "literature": s.by_type.get("literature", 0),
                            "permanent": s.by_type.get("permanent", 0),
                            "created": s.created,
                            "last_used": s.last_used or "",
                            "description": s.description or "",
                            "is_current": "*" if s.is_current else "",
                        }
                    )
                console.print(
                    OutputFormatter.to_csv(
                        flat_data,
                        headers=[
                            "name",
                            "path",
                            "total_notes",
                            "fleeting",
                            "literature",
                            "permanent",
                            "created",
                            "last_used",
                            "description",
                            "is_current",
                        ],
                    )
                )
            elif output_format == "table":
                table = Table(title="Knowledge Bases")
                table.add_column("Status", style="dim", justify="center")
                table.add_column("Name", style="cyan")
                table.add_column("Path", style="green")
                table.add_column("Notes", justify="right")
                table.add_column("F/L/P", justify="center")
                table.add_column("Last Used", style="dim")

                for s in stats_list:
                    status = "RO" if s.readonly else ("*" if s.is_current else "")
                    types_str = f"{s.by_type.get('fleeting', 0)}/{s.by_type.get('literature', 0)}/{s.by_type.get('permanent', 0)}"
                    last_used = s.last_used[:10] if s.last_used else "Never"
                    table.add_row(
                        status,
                        s.name,
                        str(s.path)[:40],
                        str(s.total_notes),
                        types_str,
                        last_used,
                    )

                console.print(table)
                console.print("\n[dim]* = current default[/dim]")
            else:
                console.print(f"[red]Error:[/red] Unsupported format: {output_format}")
                raise typer.Exit(1)

        elif action == "create":
            if not name:
                if json_output:
                    print(output_json({"success": False, "error": "name is required for create"}))
                else:
                    console.print("[red]Error: name is required for create[/red]")
                raise typer.Exit(1)

            path_obj = Path(path) if path else None

            # 用户显式指定路径时，验证必须在管理目录下
            if path_obj is not None:
                from jfox.global_config import DEFAULT_KB_PATH

                resolved = path_obj.expanduser().resolve()
                kb_root = DEFAULT_KB_PATH.resolve()
                try:
                    resolved.relative_to(kb_root)
                except ValueError:
                    path_error = (
                        f"Path '{resolved}' is outside managed directory "
                        f"'{kb_root}'. All knowledge bases must be under {kb_root}/"
                    )
                    if json_output:
                        print(output_json({"success": False, "error": path_error}))
                    else:
                        console.print(f"[red]✗[/red] {path_error}")
                    raise typer.Exit(1)

            success, message = manager.create(
                name=name, path=path_obj, description=description, set_as_default=set_default
            )

            result = {"success": success, "message": message}
            if not success:
                result["error"] = message

            if json_output:
                print(output_json(result))
                if not success:
                    raise typer.Exit(1)
            else:
                if success:
                    console.print(f"[green]✓[/green] {message}")
                else:
                    console.print(f"[red]✗[/red] {message}")
                    raise typer.Exit(1)

        elif action in ("switch", "use"):
            if not name:
                if json_output:
                    print(
                        output_json({"success": False, "error": "name is required for switch/use"})
                    )
                else:
                    console.print("[red]Error: name is required for switch/use[/red]")
                raise typer.Exit(1)

            success, message = manager.switch(name)
            result = {"success": success, "message": message}
            if not success:
                result["error"] = message

            if json_output:
                print(output_json(result))
                if not success:
                    raise typer.Exit(1)
            else:
                if success:
                    console.print(f"[green]✓[/green] {message}")
                else:
                    console.print(f"[red]✗[/red] {message}")
                    raise typer.Exit(1)

        elif action == "remove" or action == "delete":
            if not name:
                if json_output:
                    print(output_json({"success": False, "error": "name is required for remove"}))
                else:
                    console.print("[red]Error: name is required for remove[/red]")
                raise typer.Exit(1)

            # 确认删除
            if not force and not json_output:
                kb_info = manager.get_info(name)
                if kb_info:
                    console.print(f"Knowledge base: {kb_info.name}")
                    console.print(f"Path: {kb_info.path}")
                    console.print(f"Notes: {kb_info.total_notes}")
                    confirm = input("\nDelete this knowledge base? [y/N]: ")
                    if confirm.lower() != "y":
                        console.print("Cancelled")
                        raise typer.Exit(0)

            success, message = manager.remove(name, delete_data=force)
            result = {"success": success, "message": message}
            if not success:
                result["error"] = message

            if json_output:
                print(output_json(result))
                if not success:
                    raise typer.Exit(1)
            else:
                if success:
                    console.print(f"[green]✓[/green] {message}")
                else:
                    console.print(f"[red]✗[/red] {message}")
                    raise typer.Exit(1)

        elif action == "current":
            # 显示当前知识库
            from .formatters import OutputFormatter

            current_name = manager.config_manager.get_default_kb_name()

            if not current_name:
                if json_output:
                    print(
                        output_json(
                            {"success": False, "error": "No default knowledge base configured"}
                        )
                    )
                else:
                    console.print("[red]No default knowledge base configured[/red]")
                raise typer.Exit(1)

            stats = manager.get_info(current_name)
            if not stats:
                nf_error = f"Knowledge base '{current_name}' not found"
                if json_output:
                    print(output_json({"success": False, "error": nf_error}))
                else:
                    console.print(f"[red]{nf_error}[/red]")
                raise typer.Exit(1)

            result = {
                "name": stats.name,
                "path": str(stats.path),
                "total_notes": stats.total_notes,
                "by_type": stats.by_type,
                "created": stats.created,
                "last_used": stats.last_used,
                "description": stats.description,
                "is_current": True,
            }

            # 处理 --json 快捷方式
            if json_output:
                output_format = "json"

            # 根据格式输出
            if output_format == "json":
                print(OutputFormatter.to_json({"success": True, **result}))
            elif output_format == "yaml":
                print(OutputFormatter.to_yaml(result))
            elif output_format == "table":
                # 表格格式输出
                table = Table(title=f"Current Knowledge Base: {stats.name}")
                table.add_column("Property", style="cyan")
                table.add_column("Value", style="green")

                table.add_row("Name", stats.name)
                table.add_row("Path", str(stats.path))
                table.add_row("Description", stats.description or "N/A")
                table.add_row("Created", stats.created or "Unknown")
                table.add_row("Last Used", stats.last_used or "Never")
                table.add_row("Total Notes", str(stats.total_notes))
                table.add_row("Fleeting", str(stats.by_type.get("fleeting", 0)))
                table.add_row("Literature", str(stats.by_type.get("literature", 0)))
                table.add_row("Permanent", str(stats.by_type.get("permanent", 0)))

                console.print(table)
            else:
                console.print(f"[red]Error:[/red] Unsupported format: {output_format}")
                raise typer.Exit(1)

        elif action == "info":
            # 如果没有指定名称，显示当前知识库
            from .formatters import OutputFormatter

            target_name = name or manager.config_manager.get_default_kb_name()

            stats = manager.get_info(target_name)
            if not stats:
                nf_error = f"Knowledge base '{target_name}' not found"
                if json_output:
                    print(output_json({"success": False, "error": nf_error}))
                else:
                    console.print(f"[red]{nf_error}[/red]")
                raise typer.Exit(1)

            result = {
                "name": stats.name,
                "path": str(stats.path),
                "total_notes": stats.total_notes,
                "by_type": stats.by_type,
                "created": stats.created,
                "last_used": stats.last_used,
                "description": stats.description,
                "is_current": stats.is_current,
            }

            # 处理 --json 快捷方式
            if json_output:
                output_format = "json"

            # 根据格式输出
            if output_format == "json":
                print(OutputFormatter.to_json({"success": True, **result}))
            elif output_format == "yaml":
                print(OutputFormatter.to_yaml(result))
            elif output_format == "table":
                # 表格格式输出
                title = f"Knowledge Base: {stats.name}"
                if stats.is_current:
                    title += " [current]"
                table = Table(title=title)
                table.add_column("Property", style="cyan")
                table.add_column("Value", style="green")

                table.add_row("Name", stats.name)
                table.add_row("Path", str(stats.path))
                table.add_row("Description", stats.description or "N/A")
                table.add_row("Created", stats.created or "Unknown")
                table.add_row("Last Used", stats.last_used or "Never")
                table.add_row("Total Notes", str(stats.total_notes))
                table.add_row("Fleeting", str(stats.by_type.get("fleeting", 0)))
                table.add_row("Literature", str(stats.by_type.get("literature", 0)))
                table.add_row("Permanent", str(stats.by_type.get("permanent", 0)))

                console.print(table)
            else:
                console.print(f"[red]Error:[/red] Unsupported format: {output_format}")
                raise typer.Exit(1)

        elif action == "rename":
            if not name or not new_name:
                rename_error = "both old and new name are required for rename"
                if json_output:
                    print(output_json({"success": False, "error": rename_error}))
                else:
                    console.print(f"[red]Error: {rename_error}[/red]")
                raise typer.Exit(1)

            success, message = manager.rename(name, new_name)
            result = {"success": success, "message": message}
            if not success:
                result["error"] = message

            if json_output:
                print(output_json(result))
                if not success:
                    raise typer.Exit(1)
            else:
                if success:
                    console.print(f"[green]✓[/green] {message}")
                else:
                    console.print(f"[red]✗[/red] {message}")
                    raise typer.Exit(1)

        else:
            unknown_error = (
                f"Unknown action: {action}. "
                "Available actions: list, create, switch/use, remove, info, current, rename"
            )
            if json_output:
                print(output_json({"success": False, "error": unknown_error}))
            else:
                console.print(f"[red]Unknown action: {action}[/red]")
                console.print(
                    "Available actions: list, create, switch/use, remove, info, current, rename"
                )
            raise typer.Exit(1)

    except typer.Exit:
        raise
    except Exception as e:
        result = {"success": False, "error": str(e)}
        if json_output:
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


# =============================================================================
# 性能优化命令
# =============================================================================


def _ingest_log_impl(
    repo_path: str,
    limit: int,
    note_type: str,
    batch_size: int,
    output_format: str,
    json_output: bool,
):
    """从 Git 仓库提取 commit 历史并导入为笔记"""
    # #519 批量导入走本地模型路径：组件缺失直接拒绝
    from .embedding_backend import is_local_embed_available

    if not is_local_embed_available():
        _print_embed_refusal(output_format, "批量导入（ingest-log）")
        raise typer.Exit(1)

    from .git_extractor import commits_to_notes, extract_commits
    from .performance import bulk_import_notes

    # 提取 commits
    commits = extract_commits(repo_path, limit=limit)

    if not commits:
        result = {
            "success": True,
            "imported": 0,
            "total": 0,
            "message": "没有找到 commit 记录",
        }
        if output_format == "json":
            print(output_json(result))
        else:
            console.print("[yellow]![/yellow] 没有找到 commit 记录")
        return

    # 转换为笔记格式
    notes_data = commits_to_notes(commits, repo_path=repo_path)

    if output_format != "json":
        console.print(f"[yellow]提取了 {len(notes_data)} 条 commit，正在导入...[/yellow]")

    import_result = bulk_import_notes(
        notes_data=notes_data,
        note_type=note_type,
        batch_size=batch_size,
        show_progress=output_format != "json",
    )

    result = {
        "success": True,
        "repo_path": str(Path(repo_path).resolve()),
        "commits_extracted": len(commits),
        **import_result,
    }

    if output_format == "json":
        print(output_json(result))
    else:
        console.print(f"[green]✓[/green] 导入: {import_result['imported']}")
        console.print(f"[red]✗[/red] 失败: {import_result['failed']}")
        console.print(f"总计: {import_result['total']}")


@app.command()
def ingest_log(
    repo_path: str = typer.Argument(..., help="本地 Git 仓库路径"),
    limit: int = typer.Option(50, "--limit", "-n", help="提取 commit 数量"),
    note_type: str = typer.Option("fleeting", "--type", "-t", help="笔记类型"),
    batch_size: int = typer.Option(32, "--batch-size", "-b", help="批处理大小"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """
    从 Git 仓库提取 commit 历史并导入为笔记

    使用 block 分隔符格式提取 git log，自动处理 UTF-8 编码和路径规范化。

    示例:
        jfox ingest-log ./my-project --limit 50
        jfox ingest-log ./my-project --kb work --type permanent
    """
    try:
        # 处理 --json 快捷方式
        if json_output:
            output_format = "json"

        from .config import use_kb

        with use_kb(kb):
            _guard_writable_cli(None, output_format=output_format, operation="ingest-log")
            _ingest_log_impl(repo_path, limit, note_type, batch_size, output_format, json_output)

    except typer.Exit:
        raise
    except ValueError as e:
        result = {"success": False, "error": str(e)}
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] {e}")
        raise typer.Exit(1)
    except Exception as e:
        result = {"success": False, "error": str(e)}
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


@app.command()
def bulk_import(
    file_path: str = typer.Argument(..., help="JSON 文件路径，包含笔记数据"),
    note_type: str = typer.Option("permanent", "--type", "-t", help="笔记类型"),
    batch_size: int = typer.Option(32, "--batch-size", "-b", help="批处理大小"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    json_output: bool = typer.Option(True, "--json/--no-json", help="JSON 输出"),
):
    """
    批量导入笔记（性能优化版）

    从 JSON 文件批量导入笔记，使用批量嵌入和批量数据库操作。

    JSON 文件格式:
        [
            {"title": "笔记1", "content": "内容1", "tags": ["tag1"]},
            {"title": "笔记2", "content": "内容2"}
        ]

    示例:
        jfox bulk-import notes.json --type permanent --batch-size 32
        jfox bulk-import notes.json --kb work --type permanent
    """
    try:
        # #519 批量导入走本地模型路径：组件缺失直接拒绝（在读文件之前）
        from .embedding_backend import format_embed_hint, is_local_embed_available

        if not is_local_embed_available():
            hint = format_embed_hint("批量导入（bulk-import）")
            if json_output:
                print(
                    output_json(
                        {
                            "success": False,
                            "code": "embed_dependency_missing",
                            "error": hint,
                        }
                    )
                )
            else:
                import sys

                print(f"✗ {hint}", file=sys.stderr)
            raise typer.Exit(1)

        import json

        # 读取文件
        with open(file_path, "r", encoding="utf-8") as f:
            notes_data = json.load(f)

        if not json_output:
            console.print(f"[yellow]Importing {len(notes_data)} notes...[/yellow]")

        from .config import use_kb
        from .performance import bulk_import_notes

        with use_kb(kb):
            _guard_writable_cli(
                None,
                output_format="json" if json_output else "table",
                operation="bulk-import",
            )
            result = bulk_import_notes(
                notes_data=notes_data,
                note_type=note_type,
                batch_size=batch_size,
                show_progress=not json_output,
            )

        if json_output:
            print(output_json({"success": True, **result}))
        else:
            console.print(f"[green]✓[/green] Imported: {result['imported']}")
            console.print(f"[red]✗[/red] Failed: {result['failed']}")
            console.print(f"Total: {result['total']}")

    except typer.Exit:
        raise
    except Exception as e:
        result = {"success": False, "error": str(e)}
        if json_output:
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


@app.command()
def perf(
    action: str = typer.Argument("report", help="操作: report, clear-cache"),
):
    """
    性能工具和报告

    示例:
        jfox perf report         # 显示性能报告
        jfox perf clear-cache    # 清除模型缓存
    """
    try:
        if action == "report":
            from .performance import get_perf_monitor

            monitor = get_perf_monitor()
            report = monitor.report()

            if not report:
                console.print("[dim]No performance data yet[/dim]")
                return

            table = Table(title="Performance Report")
            table.add_column("Operation", style="cyan")
            table.add_column("Count", justify="right")
            table.add_column("Avg (s)", justify="right")
            table.add_column("Total (s)", justify="right")

            for op, stats in sorted(report.items(), key=lambda x: x[1]["total"], reverse=True):
                table.add_row(
                    op,
                    str(stats["count"]),
                    f"{stats['avg']:.3f}",
                    f"{stats['total']:.3f}",
                )

            console.print(table)

        elif action == "clear-cache":
            from .performance import ModelCache

            ModelCache.clear()
            console.print("[green]✓[/green] Model cache cleared")

        else:
            console.print(f"[red]Unknown action: {action}[/red]")
            console.print("Available: report, clear-cache")
            raise typer.Exit(1)

    except Exception as e:
        console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


@app.command()
def daemon(
    action: str = typer.Argument("status", help="操作: start, stop, restart, status"),
    port: int = typer.Option(18700, "--port", "-p", help="Daemon 监听端口"),
    enable_auto_summary: bool = typer.Option(
        False, "--enable-auto-summary", help="启动时直接启用 auto-summary（跳过询问）"
    ),
    no_auto_summary: bool = typer.Option(
        False, "--no-auto-summary", help="启动时不启用 auto-summary（跳过询问）"
    ),
    enable_auto_upgrade: bool = typer.Option(
        False, "--enable-auto-upgrade", help="启用 daemon 后台定时自动升级（#747）"
    ),
    no_auto_upgrade: bool = typer.Option(
        False, "--no-auto-upgrade", help="禁用 daemon 后台定时自动升级（#747）"
    ),
    output_format: str = typer.Option(
        "table", "--format", "-f", help="输出格式: table, json（仅影响 status）"
    ),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同 --format json）"
    ),
):
    """
    管理嵌入模型守护进程

    启动后台 daemon 可避免每次 CLI 调用重复加载模型（节省 ~5-15 秒）。
    daemon 同时常驻持有检索栈（Chroma + BM25），但只服务启动时绑定的那个知识库；
    其他库的检索会静默回退到进程内执行。

    示例:

        jfox daemon start       # 启动 daemon
        jfox daemon stop        # 停止 daemon
        jfox daemon restart     # 重启 daemon
        jfox daemon status      # 查看状态
    """
    from .daemon.process import (
        DAEMON_LOG_FILE,
        get_daemon_status,
        has_active_systemd_unit,
        is_daemon_running,
        restart_daemon,
        start_daemon,
        stop_daemon,
    )
    from .embedding_backend import format_embed_hint, is_local_embed_available

    def _emit_daemon_notice(msg: str) -> None:
        console.print(f"[cyan]{msg}[/cyan]")

    def _print_daemon_status():
        """打印 daemon 状态表格"""
        info = get_daemon_status()
        if info:
            table = Table(title="Embedding Daemon")
            table.add_column("属性", style="cyan")
            table.add_column("值", style="green")
            table.add_row("状态", "[green]运行中[/green]")
            table.add_row("PID", str(info["pid"]))
            table.add_row("端口", str(info["port"]))
            table.add_row("托管方式", info.get("managed_by") or "process")
            table.add_row("模型", info["model"])
            table.add_row("维度", _display_dimension(info.get("dimension")))
            table.add_row("设备", info.get("device", "unknown"))
            table.add_row("加载精度", info.get("loaded_dtype") or "未上报（旧版 daemon）")
            table.add_row("适配指纹", info.get("adapter_fingerprint") or "未上报（旧版 daemon）")
            console.print(table)
        else:
            console.print("[green]✓ Daemon 运行中但状态查询失败[/green]")

    from .global_config import get_global_config_manager

    # 记录待写入的 auto-summary / auto-upgrade 配置变更
    _pending_auto_summary: Optional[bool] = None
    _pending_auto_upgrade: Optional[bool] = None

    def _apply_auto_upgrade_flag(
        desired: Optional[bool],
    ) -> Tuple[Optional[bool], bool]:
        """启动/重启前预写 auto_upgrade.enabled（使新拉起的 daemon 立即生效），返回 (原值, 写入成功)。"""
        if desired is None:
            return None, True
        gm = get_global_config_manager()
        prev = gm.get_auto_upgrade_config().enabled
        ok_write = gm.update_auto_upgrade_config(enabled=desired)
        return prev, ok_write

    def _rollback_auto_upgrade_flag(prev: Optional[bool]) -> None:
        if prev is not None:
            get_global_config_manager().update_auto_upgrade_config(enabled=prev)

    try:
        if enable_auto_summary and no_auto_summary:
            console.print("[red]✗[/red] --enable-auto-summary 和 --no-auto-summary 不能同时使用")
            raise typer.Exit(1)
        if enable_auto_upgrade and no_auto_upgrade:
            console.print("[red]✗[/red] --enable-auto-upgrade 和 --no-auto-upgrade 不能同时使用")
            raise typer.Exit(1)

        if enable_auto_upgrade:
            _pending_auto_upgrade = True
        elif no_auto_upgrade:
            _pending_auto_upgrade = False

        if action == "start":
            # #519 daemon 必须本地加载模型：组件缺失直接拒绝
            if not is_local_embed_available():
                import sys

                print(format_embed_hint("启动 embedding daemon"), file=sys.stderr)
                raise typer.Exit(1)

            # auto-summary 启用检查
            if enable_auto_summary:
                _pending_auto_summary = True
            elif not no_auto_summary:
                auto_cfg = get_global_config_manager().get_auto_summary_config()
                if not auto_cfg.enabled and os.isatty(0):
                    if typer.confirm("是否启用 auto-summary 自动总结功能？", default=False):
                        _pending_auto_summary = True

            prev_au, au_write_ok = _apply_auto_upgrade_flag(_pending_auto_upgrade)
            console.print("[yellow]正在启动 embedding daemon...[/yellow]")
            console.print(f"[dim]日志文件: {DAEMON_LOG_FILE}[/dim]")
            ok = start_daemon(port=port, notice=_emit_daemon_notice)
            if ok:
                # daemon 成功后再写入配置
                if _pending_auto_summary is not None:
                    if get_global_config_manager().update_auto_summary_config(
                        enabled=_pending_auto_summary
                    ):
                        console.print("[green]✓[/green] auto-summary 已启用")
                    else:
                        console.print("[red]✗ auto-summary 配置写入失败[/red]")
                if _pending_auto_upgrade is not None:
                    if au_write_ok:
                        if _pending_auto_upgrade:
                            console.print("[green]✓[/green] auto-upgrade 已启用")
                        else:
                            console.print("[yellow]auto-upgrade 已禁用[/yellow]")
                    else:
                        console.print("[red]✗ auto-upgrade 配置写入失败[/red]")
                _print_daemon_status()

                # Dimension-mismatch check after daemon model load (#442)
                from .embedding_migration import check_dimension_mismatch, prompt_migration

                report = check_dimension_mismatch()
                if report:
                    prompt_migration(report)
            else:
                if au_write_ok:
                    _rollback_auto_upgrade_flag(prev_au)
                console.print("[red]✗ Daemon 启动失败[/red]")
                console.print(f"[dim]查看日志: {DAEMON_LOG_FILE}[/dim]")
                raise typer.Exit(1)

        elif action == "stop":
            if not is_daemon_running() and not has_active_systemd_unit():
                console.print("[dim]Daemon 未运行[/dim]")
                return
            console.print("[yellow]正在停止 daemon...[/yellow]")
            if stop_daemon(notice=_emit_daemon_notice):
                console.print("[green]✓ Daemon 已停止[/green]")
            else:
                console.print("[red]✗ Daemon 停止失败，请手动终止进程[/red]")
                raise typer.Exit(1)

        elif action == "restart":
            # #519 daemon 必须本地加载模型：组件缺失直接拒绝
            if not is_local_embed_available():
                import sys

                print(format_embed_hint("重启 embedding daemon"), file=sys.stderr)
                raise typer.Exit(1)

            if enable_auto_summary:
                _pending_auto_summary = True
            elif no_auto_summary:
                _pending_auto_summary = False

            prev_au, au_write_ok = _apply_auto_upgrade_flag(_pending_auto_upgrade)
            console.print("[yellow]正在重启 daemon...[/yellow]")
            if restart_daemon(port=port, notice=_emit_daemon_notice):
                # daemon 成功后再写入配置
                if _pending_auto_summary is not None:
                    if get_global_config_manager().update_auto_summary_config(
                        enabled=_pending_auto_summary
                    ):
                        if _pending_auto_summary:
                            console.print("[green]✓[/green] auto-summary 已启用")
                        else:
                            console.print("[yellow]auto-summary 已禁用[/yellow]")
                    else:
                        console.print("[red]✗ auto-summary 配置写入失败[/red]")
                if _pending_auto_upgrade is not None:
                    if au_write_ok:
                        if _pending_auto_upgrade:
                            console.print("[green]✓[/green] auto-upgrade 已启用")
                        else:
                            console.print("[yellow]auto-upgrade 已禁用[/yellow]")
                    else:
                        console.print("[red]✗ auto-upgrade 配置写入失败[/red]")
                _print_daemon_status()

                # Dimension-mismatch check after daemon model load (#442)
                from .embedding_migration import check_dimension_mismatch, prompt_migration

                report = check_dimension_mismatch()
                if report:
                    prompt_migration(report)
            else:
                if au_write_ok:
                    _rollback_auto_upgrade_flag(prev_au)
                console.print("[red]✗ Daemon 重启失败[/red]")
                console.print(f"[dim]查看日志: {DAEMON_LOG_FILE}[/dim]")
                raise typer.Exit(1)

        elif action == "status":
            info = get_daemon_status()
            index_consistency = _build_daemon_index_consistency(info)
            fmt = "json" if json_output else output_format
            if fmt == "json":
                from .formatters import OutputFormatter

                daemon_block = (
                    {**info, "index_consistency": index_consistency}
                    if isinstance(info, dict)
                    else None
                )
                payload = {
                    "success": True,
                    "running": info is not None,
                    "daemon": daemon_block,
                    "search_engine": (info or {}).get("search_engine"),
                    "git_sync": (info or {}).get("git_sync"),
                    "auto_upgrade": (info or {}).get("auto_upgrade"),
                    "index_consistency": index_consistency,
                }
                print(OutputFormatter.to_json(payload))
            else:
                if info:
                    table = Table(title="Embedding Daemon")
                    table.add_column("属性", style="cyan")
                    table.add_column("值", style="green")
                    table.add_row("状态", "[green]运行中[/green]")
                    table.add_row("PID", str(info["pid"]))
                    table.add_row("端口", str(info["port"]))
                    table.add_row("托管方式", info.get("managed_by") or "process")
                    table.add_row("模型", info.get("model", "unknown"))
                    table.add_row("维度", _display_dimension(info.get("dimension")))
                    table.add_row("设备", info.get("device", "unknown"))
                    table.add_row(
                        "加载精度",
                        info.get("loaded_dtype") or "[dim]未上报（旧版 daemon）[/dim]",
                    )
                    table.add_row(
                        "适配指纹",
                        info.get("adapter_fingerprint") or "[dim]未上报（旧版 daemon）[/dim]",
                    )
                    if isinstance(index_consistency, dict):
                        ic_kb = index_consistency.get("kb") or "default"
                        ic_status = index_consistency.get("status")
                        if ic_status == "consistent":
                            ic_text = f"[green]一致[/green] (kb={ic_kb})"
                        elif ic_status == "mismatch":
                            ic_reasons = ", ".join(index_consistency.get("mismatch_reasons") or [])
                            ic_text = f"[red]失配[/red] (kb={ic_kb}: {ic_reasons})"
                        elif ic_status == "legacy_unknown":
                            ic_text = (
                                f"[yellow]未记录[/yellow] (kb={ic_kb}，存量旧索引，rebuild 后记录)"
                            )
                        elif ic_status == "empty":
                            ic_text = f"[dim]空索引[/dim] (kb={ic_kb})"
                        else:
                            ic_text = f"[dim]未就绪[/dim] (kb={ic_kb})"
                        table.add_row("索引一致性", ic_text)
                        if index_consistency.get("config_drift"):
                            table.add_row(
                                "配置漂移", f"[yellow]{index_consistency['config_drift']}[/yellow]"
                            )
                    search_engine = info.get("search_engine")
                    if search_engine and search_engine.get("ready"):
                        table.add_row(
                            "检索栈",
                            f"[green]就绪[/green] (kb={search_engine.get('kb')}, "
                            f"bm25={search_engine.get('bm25_docs')}, "
                            f"chroma={search_engine.get('chroma_count')})",
                        )
                    else:
                        table.add_row("检索栈", "[dim]未就绪[/dim]")
                    git_sync_info = info.get("git_sync")
                    if isinstance(git_sync_info, dict):
                        gs_running = git_sync_info.get("task_running")
                        gs_repos = len(git_sync_info.get("repos") or {})
                        gs_mounts = sum(
                            1
                            for m in (git_sync_info.get("mounts") or {}).values()
                            if isinstance(m, dict) and m.get("enabled")
                        )
                        if gs_running:
                            table.add_row(
                                "Git 同步",
                                f"[green]运行中[/green] (repos={gs_repos}, mounts={gs_mounts})",
                            )
                        elif git_sync_info.get("enabled") or git_sync_info.get(
                            "mount_sync_enabled"
                        ):
                            table.add_row(
                                "Git 同步",
                                f"[yellow]已配置未运行[/yellow] (repos={gs_repos}, mounts={gs_mounts})",
                            )
                        else:
                            table.add_row("Git 同步", "[dim]未启用[/dim]")
                    au_info = info.get("auto_upgrade")
                    if isinstance(au_info, dict):
                        au_running = au_info.get("task_running")
                        au_pending = au_info.get("pending_restart_version")
                        au_err = au_info.get("last_error")
                        au_remote = au_info.get("last_remote_version")
                        if au_pending:
                            table.add_row(
                                "自动升级",
                                f"[yellow]已升级至 {au_pending}，待手动重启生效[/yellow]",
                            )
                        elif au_running:
                            detail = f"interval={au_info.get('interval_hours')}h"
                            if au_remote:
                                detail += f", remote={au_remote}"
                            if au_err:
                                detail += f", error={au_err}"
                            table.add_row("自动升级", f"[green]运行中[/green] ({detail})")
                        elif au_info.get("enabled"):
                            table.add_row(
                                "自动升级",
                                f"[yellow]已启用未运行[/yellow] (interval={au_info.get('interval_hours')}h)",
                            )
                        else:
                            table.add_row("自动升级", "[dim]未启用[/dim]")
                    console.print(table)
                else:
                    console.print("[dim]Daemon 未运行[/dim]")
                    console.print("提示: 运行 [cyan]jfox daemon start[/cyan] 启动")

        else:
            console.print(f"[red]未知操作: {action}[/red]")
            console.print("可用操作: start, stop, restart, status")
            raise typer.Exit(1)

    except (typer.Exit, typer.Abort):
        raise
    except Exception as e:
        console.print(f"[red]✗[/red] 错误: {e}")
        raise typer.Exit(1)


def _download_impl(
    model: Optional[str],
    force: bool = False,
) -> dict:
    """下载模型实现（可复用）"""
    from .embedding_backend import EmbeddingBackend
    from .model_downloader import ModelDownloader

    # 解析模型名
    if model is None or model == "auto":
        backend = EmbeddingBackend()
        device = backend._resolve_device()
        model = backend._resolve_model_name(device)

    downloader = ModelDownloader(model)

    if force and downloader._check_cached():
        import shutil

        shutil.rmtree(downloader._model_cache, ignore_errors=True)

    ok = downloader.ensure_cached()
    result = {
        "model": model,
        "success": ok,
        "cache_dir": str(downloader._model_cache),
        "instructions": downloader.get_manual_instructions() if not ok else "",
    }
    if not ok:
        # #502 统一契约：失败输出必带非空 error
        result["error"] = f"模型 {model} 下载失败，请按 instructions 手动下载"
    return result


@model_app.command("download")
def download(
    model: Optional[str] = typer.Option(
        None, "--model", "-m", help="模型名（默认从配置读取，auto 则按设备自动选择）"
    ),
    force: bool = typer.Option(False, "--force", "-f", help="强制重新下载（覆盖已有缓存）"),
    kb: Optional[str] = typer.Option(
        None, "--kb", "-k", help="目标知识库名称（模型下载不依赖知识库）"
    ),
    output_format: str = typer.Option("table", "--format", help="输出格式: json, table"),
    json_output: bool = typer.Option(False, "--json", help="JSON 输出快捷方式"),
):
    """
    手动下载 embedding 模型

    自动尝试 3 种下载方式（huggingface_hub → 镜像站 → curl）。
    通常不需要手动调用，daemon start 会自动执行。

    示例:

        jfox model download                    # 下载默认模型
        jfox model download --model bge-m3     # 下载指定模型
        jfox model download --force            # 强制重新下载
        jfox model download --json             # JSON 输出
    """
    # kb 参数保持 CLI 一致性（模型下载不依赖知识库）
    _ = kb

    if json_output:
        output_format = "json"

    if output_format != "json":
        console.print(f"[yellow]准备下载模型: {model or 'auto'}[/yellow]")

    try:
        result = _download_impl(model=model, force=force)
    except typer.Exit:
        raise
    except Exception as e:  # 意外异常也必须产出 JSON（#502 C2a）
        if output_format == "json":
            print(output_json({"success": False, "error": str(e)}))
            raise typer.Exit(1)
        console.print(f"[red]✗ 模型下载失败：{e}[/red]")
        raise typer.Exit(1)

    if output_format == "json":
        print(output_json(result))
    else:
        if result["success"]:
            console.print(f"[green]✓ 模型下载完成: {result['model']}[/green]")
        else:
            console.print("[red]✗ 模型下载失败[/red]")
            console.print(Panel(result["instructions"], title="手动下载"))

    if not result["success"]:
        raise typer.Exit(1)


# =============================================================================
# 知识库健康检查
# =============================================================================


def _check_impl(clean: bool = False, output_format: str = "table"):
    """check 命令的内部实现"""
    from .config import config
    from .models import NoteType
    from .note import load_note

    issues = []

    for note_type in NoteType:
        dir_path = config.notes_dir / note_type.value
        if not dir_path.exists():
            continue

        for filepath in sorted(dir_path.glob("*.md")):
            try:
                file_size = filepath.stat().st_size
                if file_size == 0:
                    issues.append(
                        {
                            "file": str(filepath.relative_to(config.base_dir)),
                            "issue": "empty",
                            "size": 0,
                        }
                    )
                elif load_note(filepath) is None:
                    issues.append(
                        {
                            "file": str(filepath.relative_to(config.base_dir)),
                            "issue": "corrupt",
                            "size": file_size,
                        }
                    )
            except OSError:
                # 单文件 IO 错误不中断整个扫描，归类为 corrupt
                try:
                    file_size = filepath.stat().st_size
                except OSError:
                    file_size = 0
                issues.append(
                    {
                        "file": str(filepath.relative_to(config.base_dir)),
                        "issue": "corrupt",
                        "size": file_size,
                    }
                )

    # --clean: 删除空文件
    if clean:
        empty_files = [i for i in issues if i["issue"] == "empty"]
        if empty_files:
            count = len(empty_files)
            if output_format == "json":
                # JSON 模式下自动确认，避免交互式提示破坏输出
                confirm = True
            else:
                confirm = typer.confirm(f"Delete {count} empty file(s)?")
            if confirm:
                deleted = []
                for issue in empty_files:
                    full_path = config.base_dir / issue["file"]
                    try:
                        full_path.unlink()
                        deleted.append(issue)
                    except OSError:
                        pass
                if output_format != "json":
                    console.print(f"Deleted {len(deleted)} empty file(s).")
                # 只从 issues 中移除成功删除的文件
                for d in deleted:
                    issues.remove(d)

    # 输出结果
    if output_format == "json":
        print(output_json({"success": True, "total": len(issues), "issues": issues}))
    else:
        if not issues:
            console.print("No issues found. Knowledge base is clean.")
        else:
            console.print(f"\n Found {len(issues)} issue(s) in knowledge base\n")
            table = Table()
            table.add_column("File", style="cyan")
            table.add_column("Issue", style="yellow")
            table.add_column("Size", style="dim")

            for issue in issues:
                size_str = "0 B" if issue["size"] == 0 else f"{issue['size']} B"
                table.add_row(str(issue["file"]), issue["issue"], size_str)

            console.print(table)

    if issues:
        raise typer.Exit(1)


def _check_links_impl(suggest_fix: bool = False, output_format: str = "table"):
    """check --links 的内部实现：只读扫描并分型正文中的悬空 wiki-link（#573）"""
    from rich.markup import escape

    from .link_check import scan_dangling_links

    report = scan_dangling_links()

    if output_format == "json":
        print(output_json({"success": True, **report.to_dict(include_suggestions=suggest_fix)}))
    else:
        scope = report.scope
        console.print(
            f"扫描口径: {scope['note_source']}（索引 {scope['notes_scanned']} 篇 / "
            f"磁盘 {scope['disk_notes_total']} 篇；已跳过 {', '.join(scope['exclusions'])}；"
            f"解析规则 {scope['resolution_rules']}）"
        )
        console.print(
            f"引用统计: 总计 {report.total_references} 处，"
            f"可解析 {report.resolved_references} 处，"
            f"悬空目标 {report.dangling_targets_count} 个"
            f"（共 {report.dangling_references_count} 处引用）"
        )

        if not report.dangling_targets:
            console.print("[green]No dangling wiki-links found.[/green]")
        else:
            if report.by_category:
                cat_summary = ", ".join(f"{k}={v}" for k, v in sorted(report.by_category.items()))
                console.print(f"分型汇总: {cat_summary}")

            table = Table(title="Dangling Wiki-Links")
            table.add_column("Target", style="yellow")
            table.add_column("Count", justify="right")
            table.add_column("Category", style="cyan")
            table.add_column("Referencing IDs", style="dim")
            table.add_column("Suggested Target", style="green")

            for item in report.dangling_targets:
                refs_preview = ", ".join(item.referencing_ids[:5])
                if len(item.referencing_ids) > 5:
                    refs_preview += f" (+{len(item.referencing_ids) - 5})"
                suggested_str = escape(item.suggested_target) if item.suggested_target else "-"
                table.add_row(
                    escape(item.target),
                    str(item.count),
                    item.category,
                    refs_preview,
                    suggested_str,
                )
            console.print(table)

            if suggest_fix:
                if report.suggestions:
                    fix_table = Table(title="Suggested Fixes (Read-Only)")
                    fix_table.add_column("Source ID", style="dim")
                    fix_table.add_column("Current Link", style="yellow")
                    fix_table.add_column("Suggested Target", style="green")
                    fix_table.add_column("Category", style="cyan")
                    for s in report.suggestions:
                        fix_table.add_row(
                            s.source_id,
                            escape(s.current_link),
                            escape(s.suggested_target),
                            s.category,
                        )
                    console.print(fix_table)
                else:
                    console.print(
                        "[dim]No high-confidence mechanical fix suggestions available.[/dim]"
                    )

    if report.dangling_targets_count > 0:
        raise typer.Exit(1)


@app.command()
def check(
    clean: bool = typer.Option(False, "--clean", help="删除空文件（需确认）"),
    links: bool = typer.Option(
        False, "--links", help="检查正文中的悬空 wiki-link 并输出分型报告（只读）"
    ),
    suggest_fix: bool = typer.Option(
        False,
        "--suggest-fix",
        help="配合 --links 输出可机械修复的链接建议（只读，不修改文件）",
    ),
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
):
    """检查知识库中的空文件、损坏文件或悬空 wiki-link"""
    try:
        if json_output:
            output_format = "json"

        if suggest_fix:
            links = True

        if links and clean:
            err_msg = "--links 为只读模式，不能与 --clean 同时使用"
            if output_format == "json":
                print(output_json({"success": False, "error": err_msg}))
                raise typer.Exit(1)
            console.print(f"[red]X[/red] Error: {err_msg}")
            raise typer.Exit(2)

        from .config import use_kb

        with use_kb(kb):
            if links:
                _check_links_impl(suggest_fix=suggest_fix, output_format=output_format)
            else:
                _check_impl(clean=clean, output_format=output_format)

    except typer.Exit:
        raise
    except Exception as e:
        if output_format == "json":
            print(output_json({"success": False, "error": str(e)}))
        else:
            console.print(f"[red]X[/red] Error: {e}")
        raise typer.Exit(1)


# =============================================================================
# 自升级
# =============================================================================


def _read_pyproject_name(pyproject_path: Path) -> Optional[str]:
    """从 pyproject.toml 中读取 project.name（简单文本匹配，兼容 Python 3.10）"""
    try:
        text = pyproject_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None

    # 匹配 [project] 区块内的 name = "..." 或 name = '...'
    match = re.search(
        r"^\[project\].*?^name\s*=\s*['\"]([^'\"]+)['\"]",
        text,
        re.MULTILINE | re.DOTALL,
    )
    if match:
        return match.group(1)

    # 退回到全局查找
    match = re.search(r"^name\s*=\s*['\"]([^'\"]+)['\"]", text, re.MULTILINE)
    return match.group(1) if match else None


def _is_dev_installation(package_file: Path) -> bool:
    """判断当前是否为开发模式（源码目录 + git + pyproject.toml）"""
    # 向上查找 pyproject.toml 和 .git，但遇到 site-packages 即停止，
    # 避免把位于项目目录下的 venv 安装误判为 dev 模式。
    for parent in package_file.parents[:6]:
        if parent.name.lower() == "site-packages":
            break
        pyproject = parent / "pyproject.toml"
        git_marker = parent / ".git"
        if pyproject.exists() and git_marker.exists():
            name = _read_pyproject_name(pyproject)
            if name == "jfox-cli":
                return True

    # editable install 标记
    try:
        for parent in package_file.parents:
            if parent.name.lower() == "site-packages":
                egg_link = parent / "jfox_cli.egg-link"
                if egg_link.exists():
                    return True
                break
    except (OSError, ValueError):
        pass

    # uv sync 场景：解释器位于源码目录下的 .venv/bin/python，
    # 且源码目录包含 pyproject.toml + .git + project.name == jfox-cli。
    try:
        exe = Path(sys.executable).resolve()
        if exe.name.lower().startswith("python") and exe.parent.name == "bin":
            venv_dir = exe.parent.parent
            if venv_dir.name == ".venv":
                project_root = venv_dir.parent
                pyproject = project_root / "pyproject.toml"
                git_marker = project_root / ".git"
                if (
                    pyproject.exists()
                    and git_marker.exists()
                    and package_file.is_relative_to(project_root)
                ):
                    name = _read_pyproject_name(pyproject)
                    if name == "jfox-cli":
                        return True
    except (OSError, ValueError):
        pass

    return False


def _get_uv_tool_dir() -> Optional[Path]:
    """获取 uv tool 安装根目录"""
    try:
        result = subprocess.run(
            ["uv", "tool", "dir"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
        )
        path = Path(result.stdout.strip())
        if path.exists():
            return path.resolve()
    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        FileNotFoundError,
        OSError,
    ):
        pass
    return None


def _path_has_contiguous_parts(path: Path, parts: tuple[str, ...]) -> bool:
    """判断规范化路径是否包含连续的目录切片序列（大小写不敏感）。

    用于在主检测路径失败时做受约束的降级匹配，避免非连续片段组合造成的误命中，
    同时兼容 Windows 或大写目录等大小写不一致的场景。
    """
    try:
        path_parts = path.resolve().parts
    except (OSError, ValueError):
        return False
    if len(parts) > len(path_parts):
        return False
    parts_lower = tuple(p.lower() for p in parts)
    path_parts_lower = tuple(p.lower() for p in path_parts)
    for i in range(len(path_parts_lower) - len(parts_lower) + 1):
        if path_parts_lower[i : i + len(parts_lower)] == parts_lower:
            return True
    return False


def _is_uv_tool_installation(package_file: Path) -> bool:
    """判断当前是否为 uv tool 安装"""
    uv_dir = _get_uv_tool_dir()
    if uv_dir:
        try:
            return package_file.is_relative_to(uv_dir / "jfox-cli")
        except ValueError:
            pass

    # 降级匹配：受约束的连续路径切片，避免非连续片段误命中
    # （如 ~/uv/backup/tools/old/jfox-cli/ 不会被命中）。
    return _path_has_contiguous_parts(package_file, ("uv", "tools", "jfox-cli"))


def _get_pipx_home() -> Optional[Path]:
    """获取 pipx 主目录"""
    try:
        result = subprocess.run(
            ["pipx", "environment", "--value", "PIPX_HOME"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        path = Path(result.stdout.strip())
        if path.exists():
            return path.resolve()
    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        FileNotFoundError,
        OSError,
        UnicodeDecodeError,
    ):
        pass
    return None


def _is_pipx_installation(package_file: Path) -> bool:
    """判断当前是否为 pipx 安装"""
    pipx_home = _get_pipx_home()
    if pipx_home:
        try:
            return package_file.is_relative_to(pipx_home / "venvs" / "jfox-cli")
        except ValueError:
            pass

    # 降级匹配：受约束的连续路径切片
    return _path_has_contiguous_parts(package_file, ("pipx", "venvs", "jfox-cli"))


def _detect_install_method() -> str:
    """检测当前安装方式：dev / uv / pipx / pip"""
    package_file = Path(__file__).resolve()

    if _is_dev_installation(package_file):
        return "dev"
    if _is_uv_tool_installation(package_file):
        return "uv"
    if _is_pipx_installation(package_file):
        return "pipx"
    return "pip"


def _build_upgrade_command(method: str) -> Optional[List[str]]:
    """根据安装方式构造升级命令"""
    if method == "uv":
        return ["uv", "tool", "upgrade", "jfox-cli"]
    if method == "pipx":
        return ["pipx", "upgrade", "jfox-cli"]
    if method == "pip":
        command = [sys.executable, "-m", "pip", "install", "--upgrade", "jfox-cli"]
        # 如果当前包安装在用户 site-packages 中，追加 --user 避免权限/位置问题
        try:
            user_site = Path(site.getusersitepackages()).resolve()
            if Path(__file__).resolve().is_relative_to(user_site):
                command.append("--user")
        except (AttributeError, ValueError, OSError):
            pass
        return command
    return None


# update 流式输出的常量（设计见 docs/superpowers/specs/2026-12-08-self-update-stream-output-design.md）
_UPGRADE_STREAM_PREFIX = "│ "  # 子进程每行的展示前缀
_UPGRADE_IDLE_INTERVAL = 10.0  # 空闲多久打一次心跳（秒）
_UPGRADE_IDLE_TIMEOUT = 300.0  # 流式模式默认空闲超时（秒）：静默超过此值才止损（#663）
_UPGRADE_TOTAL_TIMEOUT = 1800.0  # 缓冲模式默认总超时 & 流式模式兜底硬总上限（秒，#663）
_UPGRADE_POLL_INTERVAL = 0.5  # 主循环从队列取数据的单次等待上限（秒）
_UPGRADE_READ_CHUNK = 4096  # reader 线程每次读取的字节数
_UPGRADE_SENTINEL = None  # reader 线程结束标记（队列里出现 None 即结束）


def _split_output_lines(buffer: str) -> Tuple[List[str], str]:
    """把一段子进程输出按 \\n / \\r 切成完整行，返回 (lines, remainder)。

    末尾未结束的残片留给下一次拼接；空行丢弃（\\r\\n 不会产生空行）。
    """
    parts: List[str] = []
    start = 0
    for i, ch in enumerate(buffer):
        if ch in "\r\n":
            part = buffer[start:i]
            if part.strip():
                parts.append(part)
            start = i + 1
    return parts, buffer[start:]


def _format_heartbeat(elapsed_seconds: float) -> str:
    """心跳行：空闲超过阈值时打印，带自升级开始起的总耗时（秒，向下取整）"""
    return f"{_UPGRADE_STREAM_PREFIX} …仍在进行（已 {int(elapsed_seconds)}s）"


def _coerce_process_text(value: Any) -> str:
    """将子进程异常上的 stdout/stderr 归一化为 str（CPython 在 TimeoutExpired 下仍返回 bytes）。"""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _error_summary_from_output(text: Union[str, bytes, bytearray, None], fallback: str) -> str:
    """取输出最后一个非空行作为失败摘要；没有则用 fallback（自动解码 bytes，#663）"""
    normalized = _coerce_process_text(text)
    for line in reversed(normalized.splitlines()):
        if line.strip():
            return line.strip()
    return fallback


def _format_upgrade_command(command: List[str]) -> str:
    """按平台生成可展示 / 可手动执行的命令字符串"""
    if sys.platform == "win32":
        return subprocess.list2cmdline(command)
    return shlex.join(command)


def _kill_upgrade_process(proc: subprocess.Popen) -> None:
    """超时 / 异常路径清理子进程。kill 对已退出进程是静默 no-op，可无条件调用。"""
    proc.kill()
    proc.wait()


def _pump_upgrade_output(
    source: "queue.Queue[Optional[str]]",
    proc: subprocess.Popen,
    *,
    command: List[str],
    emit: Callable[[str], None],
    heartbeat: Optional[Callable[[float], None]],
    idle_interval: float,
    poll_interval: float,
    timeout: float,
    start: float,
    clock: Callable[[], float] = time.monotonic,
    max_timeout: Optional[float] = None,
) -> str:
    """消费 reader 线程放入队列的文本块：切行转发、空闲心跳、空闲超时止损（#663）。

    source 只需 queue.Queue 的 get(timeout=...) 协议，proc 只需 kill() / wait(timeout=...)，
    两者都可注入替身，单测不启动真实子进程。返回累积的子进程全文。

    - 超时语义（#663）：`timeout` 为空闲超时（持续有真实输出即顺延，心跳不重置空闲计时）；
      `max_timeout` 为可选硬总上限，防止异常输出无限续命。
    - reader 结束（哨兵）后用剩余有效 deadline 等子进程退出：reader 若异常提前退出，
      子进程仍在跑，没有这层兜底就会无限阻塞。
    - 超时 / 非零退出各自抛 TimeoutExpired / CalledProcessError（已 kill 的不重复 kill）；
      其余异常（KeyboardInterrupt、emit / heartbeat 抛错）先 kill 再重抛。
    """
    hard_deadline = start + max_timeout if max_timeout is not None else None
    carry = ""
    chunks: List[str] = []
    last_real_output = start
    last_heartbeat = start

    def _effective_deadline() -> float:
        idle_deadline = last_real_output + timeout
        if hard_deadline is not None:
            return min(idle_deadline, hard_deadline)
        return idle_deadline

    def _timeout_duration(now_val: float) -> float:
        if (
            max_timeout is not None
            and hard_deadline is not None
            and now_val >= hard_deadline
            and now_val < last_real_output + timeout
        ):
            return max_timeout
        return timeout

    try:
        while True:
            now = clock()
            deadline = _effective_deadline()
            if now >= deadline:
                _kill_upgrade_process(proc)
                raise subprocess.TimeoutExpired(
                    command, _timeout_duration(now), output="".join(chunks)
                )
            try:
                item = source.get(timeout=min(poll_interval, deadline - now))
            except queue.Empty:
                if heartbeat is not None and now - last_heartbeat >= idle_interval:
                    heartbeat(now - start)
                    last_heartbeat = now
                continue
            if item is _UPGRADE_SENTINEL:
                break
            if item:
                chunks.append(item)
                last_real_output = now
                last_heartbeat = now
                lines, carry = _split_output_lines(carry + item)
                for line in lines:
                    emit(line)
        if carry.strip():
            emit(carry)
        now_after = clock()
        remaining = max(0.0, _effective_deadline() - now_after)
        try:
            returncode = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            _kill_upgrade_process(proc)
            raise subprocess.TimeoutExpired(
                command, _timeout_duration(now_after), output="".join(chunks)
            )
        if returncode != 0:
            raise subprocess.CalledProcessError(
                returncode, command, output="".join(chunks), stderr="".join(chunks)
            )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        raise
    except BaseException:
        _kill_upgrade_process(proc)
        raise
    return "".join(chunks)


def _run_upgrade(
    command: List[str],
    *,
    stream: bool = False,
    emit: Optional[Callable[[str], None]] = None,
    heartbeat: Optional[Callable[[float], None]] = None,
    idle_interval: float = _UPGRADE_IDLE_INTERVAL,
    timeout: Optional[float] = None,
    max_timeout: Optional[float] = None,
) -> dict:
    """执行升级命令并分别返回标准输出与错误输出。

    stream=False：缓冲模式（json 路径），默认总超时 1800s 以覆盖 embed 大依赖重下载。
    stream=True：二进制管道合并 stdout/stderr（uv 的进度全在 stderr），reader 线程
    read1 + 增量 UTF-8 解码后逐块入队，主线程边收边转发（emit），空闲超阈值打心跳，
    默认空闲超时 300s（持续输出自动续命，兜底总上限 1800s）。返回 stdout=合并全文、stderr=""。
    """
    if not stream:
        effective_timeout = _UPGRADE_TOTAL_TIMEOUT if timeout is None else timeout
        result = subprocess.run(
            command,
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,  # 避免子进程等待交互输入而挂住
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=effective_timeout,
        )
        return {
            "stdout": (result.stdout or "").strip(),
            "stderr": (result.stderr or "").strip(),
        }

    effective_idle_timeout = _UPGRADE_IDLE_TIMEOUT if timeout is None else timeout
    effective_max_timeout = (
        max(_UPGRADE_TOTAL_TIMEOUT, effective_idle_timeout) if max_timeout is None else max_timeout
    )

    sink: Callable[[str], None] = emit if emit is not None else (lambda _line: None)
    proc = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    chunks: "queue.Queue[Optional[str]]" = queue.Queue()
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def _reader() -> None:
        """读子进程字节流并增量解码入队；任何异常都经 finally 放哨兵，主线程靠 wait deadline 兜底"""
        try:
            assert proc.stdout is not None
            while True:
                raw = proc.stdout.read1(_UPGRADE_READ_CHUNK)
                if not raw:
                    break
                text = decoder.decode(raw)
                if text:
                    chunks.put(text)
            tail = decoder.decode(b"", final=True)
            if tail:
                chunks.put(tail)
        except Exception as e:  # noqa: BLE001 — reader 不能把异常泄到线程 excepthook 污染 stderr
            logger.warning("jfox update 升级输出的 reader 线程提前结束: %s", e)
        finally:
            # 关闭管道读端：不关会泄漏 fd 到 GC 并触发 ResourceWarning；close 失败也不能跳过哨兵
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            chunks.put(_UPGRADE_SENTINEL)

    reader = threading.Thread(target=_reader, name="jfox-update-reader", daemon=True)
    reader.start()
    try:
        output = _pump_upgrade_output(
            chunks,
            proc,
            command=command,
            emit=sink,
            heartbeat=heartbeat,
            idle_interval=idle_interval,
            poll_interval=_UPGRADE_POLL_INTERVAL,
            timeout=effective_idle_timeout,
            start=time.monotonic(),
            max_timeout=effective_max_timeout,
        )
    finally:
        # 成功 / CalledProcessError / TimeoutExpired / KeyboardInterrupt 都 join，不留游离线程
        reader.join(timeout=1.0)
    return {"stdout": output, "stderr": ""}


_VERSION_LINE_RE = re.compile(r"^jfox\s+(\S+)$")


def _build_version_probe_env(base_env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """构造版本探测子进程环境：剔除 PYTHONPATH 并启用 PYTHONSAFEPATH，防本地源码包遮蔽。"""
    source = os.environ if base_env is None else base_env
    probe_env = {k: v for k, v in source.items() if k.upper() != "PYTHONPATH"}
    probe_env["PYTHONSAFEPATH"] = "1"
    return probe_env


def _parse_installed_version_output(stdout: str) -> Optional[str]:
    """从 `jfox --version` 输出中提取版本号；空输出或无匹配版本行返回 None。"""
    if not stdout:
        return None
    for line in reversed(stdout.splitlines()):
        match = _VERSION_LINE_RE.match(line.strip())
        if match:
            return match.group(1)
    return None


def _get_installed_version() -> str:
    """调用 jfox --version 获取升级后版本（隔离 cwd 与 PYTHONPATH，避免被本地源码遮蔽）"""
    # 优先使用同一个 Python 解释器，避免 PATH 中其他 jfox 造成误判
    candidates = [
        [sys.executable, "-m", "jfox", "--version"],
    ]
    jfox_exe = shutil.which("jfox")
    if jfox_exe:
        candidates.append([jfox_exe, "--version"])

    probe_env = _build_version_probe_env()
    temp_dir: Optional[tempfile.TemporaryDirectory] = None
    try:
        temp_dir = tempfile.TemporaryDirectory(prefix="jfox-version-probe-")
        neutral_cwd = temp_dir.name
    except OSError:
        neutral_cwd = str(Path(sys.executable).resolve().parent)

    try:
        for cmd in candidates:
            try:
                result = subprocess.run(
                    cmd,
                    check=True,
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    cwd=neutral_cwd,
                    env=probe_env,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                version = _parse_installed_version_output(result.stdout)
                if version:
                    return version
            except (
                subprocess.CalledProcessError,
                subprocess.TimeoutExpired,
                FileNotFoundError,
                OSError,
                UnicodeDecodeError,
            ):
                continue
        return "unknown"
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


def _update_impl(
    *,
    stream: bool = False,
    emit: Optional[Callable[[str], None]] = None,
    heartbeat: Optional[Callable[[float], None]] = None,
    timeout: Optional[float] = None,
) -> dict:
    """update 命令的内部实现"""
    from . import __version__

    method = _detect_install_method()
    previous_version = __version__

    if method == "dev":
        return {
            "success": True,
            "method": "dev",
            "previous_version": previous_version,
            "current_version": previous_version,
            "already_latest": True,
            "command": None,
            "output": "",
            "stderr": "",
            "error": "",
            "message": "开发模式请使用：git pull && uv sync --extra dev",
        }

    command = _build_upgrade_command(method)
    # 按平台生成可展示/可手动执行的命令字符串
    command_str = _format_upgrade_command(command) if command else None

    try:
        upgrade_kwargs: Dict[str, Any] = {
            "stream": stream,
            "emit": emit,
            "heartbeat": heartbeat,
        }
        if timeout is not None:
            upgrade_kwargs["timeout"] = timeout
        upgrade_result = _run_upgrade(command, **upgrade_kwargs)  # type: ignore[arg-type]
    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        FileNotFoundError,
        OSError,
        UnicodeDecodeError,
    ) as e:
        stderr = _coerce_process_text(getattr(e, "stderr", None))
        stdout = _coerce_process_text(getattr(e, "stdout", None))
        return {
            "success": False,
            "method": method,
            "previous_version": previous_version,
            "current_version": previous_version,
            "already_latest": False,
            "command": command_str,
            "output": stdout,
            "stderr": stderr,
            "error": _error_summary_from_output(stderr, str(e)),
            "message": f"升级失败，请手动执行：{command_str}",
        }

    current_version = _get_installed_version()

    # 通过版本比较判断是否已经是最新版本，不依赖各工具的具体输出文案。
    # 这样可以统一覆盖 uv / pipx / pip 等所有安装方式。
    already_latest = previous_version == current_version
    return {
        "success": True,
        "method": method,
        "previous_version": previous_version,
        "current_version": current_version,
        "already_latest": already_latest,
        "command": command_str,
        "output": upgrade_result["stdout"],
        "stderr": upgrade_result["stderr"],
        "error": "",
    }


@app.command()
def update(
    output_format: str = typer.Option("table", "--format", "-f", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
    timeout: Optional[float] = typer.Option(
        None,
        "--timeout",
        help="升级超时秒数（table 流式模式为空闲超时，默认 300s；--json 模式为总超时，默认 1800s）",
    ),
):
    """升级 jfox 到最新版本"""
    try:
        if json_output:
            output_format = "json"

        if output_format not in {"table", "json"}:
            console.print("[red]X[/red] Error: --format 必须是 table 或 json")
            raise typer.Exit(2)

        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            err_msg = "--timeout 必须是大于 0 的有限数值"
            if output_format == "json":
                print(output_json({"success": False, "error": err_msg}))
                raise typer.Exit(1)
            console.print(f"[red]X[/red] Error: {err_msg}")
            raise typer.Exit(2)

        # table 模式：升级前打印进度提示，并流式透传子进程输出（设计见
        # docs/superpowers/specs/2026-12-08-self-update-stream-output-design.md）。
        # json 模式保持缓冲路径，stdout 只能有单一合法 JSON。
        method = _detect_install_method()
        stream = output_format == "table" and method != "dev"
        emit: Optional[Callable[[str], None]] = None
        heartbeat: Optional[Callable[[float], None]] = None
        if stream:
            console.print(
                "[bold green]正在升级 jfox...[/bold green] "
                "可能需要数分钟（视下载量与网络速度而定，含 embed 依赖时耗时更长），请耐心等待"
            )
            command = _build_upgrade_command(method)
            if command:
                console.print(f"执行: {_format_upgrade_command(command)}", markup=False)

            def _emit(line: str, _prefix: str = _UPGRADE_STREAM_PREFIX) -> None:
                # markup=False / highlight=False：uv / pip 输出里的 [notice] 等不能被 Rich 当标签；
                # soft_wrap=True：长行不按 80 列折行，日志重定向时可读
                console.print(f"{_prefix}{line}", markup=False, highlight=False, soft_wrap=True)

            def _heartbeat(elapsed: float) -> None:
                console.print(_format_heartbeat(elapsed), markup=False, highlight=False)

            emit = _emit
            # 心跳只在 TTY 打：重定向 / CI 的日志里不要噪声
            heartbeat = _heartbeat if console.is_terminal else None

        result = _update_impl(stream=stream, emit=emit, heartbeat=heartbeat, timeout=timeout)

        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"当前版本: {result['previous_version']}")
            console.print(f"安装方式: {result['method']}")
            if result["method"] == "dev":
                console.print(f"[yellow]{result['message']}[/yellow]")
            else:
                if not stream:
                    # 缓冲路径（仅 --format table 且 mock 场景）才回放；流式模式已逐行打印过
                    console.print(f"执行: {result['command']}")
                    if result.get("output"):
                        console.print(result["output"].rstrip(), markup=False)
                    if result.get("stderr"):
                        console.print(result["stderr"].rstrip(), markup=False)
                if result["success"]:
                    if result.get("already_latest"):
                        console.print(
                            f"[green]当前已是最新版本: {result['current_version']}[/green]"
                        )
                    elif result.get("current_version") == "unknown":
                        console.print(
                            f"[yellow]升级命令已执行，但无法确认升级后版本"
                            f"（原版本: {result['previous_version']}），"
                            f"请运行 jfox --version 确认[/yellow]"
                        )
                    else:
                        console.print(
                            f"[green]升级完成: {result['previous_version']} → "
                            f"{result['current_version']}[/green]"
                        )
                else:
                    console.print(f"[red]升级失败: {result.get('error', 'unknown error')}[/red]")
                    console.print(f"[yellow]请手动执行: {result['command']}[/yellow]")

        if not result["success"]:
            raise typer.Exit(1)

    except typer.Exit:
        raise
    except Exception as e:
        logger.error("jfox update failed: %s", e, exc_info=True)
        if output_format == "json":
            print(output_json({"success": False, "error": str(e)}))
        else:
            console.print(f"[red]X[/red] Error: {e}")
        raise typer.Exit(1)


def _redirect_impl(old_id: str, keep_id: str, dry_run: bool, output_format: str):
    """redirect 命令的内部实现：编排迁移并输出结果"""
    from .redirect import redirect_references

    result = redirect_references(old_id, keep_id, dry_run=dry_run)

    # 任何失败面（errors / conflicts / unreadable / 验证未过）都以非零退出码结束，
    # 避免 conflicts-only 场景误报成功（CR issue-4）
    if not result.success:
        # #502: 失败输出必有非空 error 摘要（全局契约）；详情仍在各列表字段
        if result.errors:
            error_summary = result.errors[0]
        elif result.conflicts:
            error_summary = f"{len(result.conflicts)} 个引用冲突需要人工处理"
        elif result.unreadable_files:
            error_summary = f"{len(result.unreadable_files)} 个文件不可读"
        else:
            error_summary = "部分引用验证未通过"
        if output_format == "json":
            print(
                output_json(
                    {
                        "success": False,
                        "error": error_summary,
                        "errors": result.errors,
                        "conflicts": result.conflicts,
                        "unreadable_files": result.unreadable_files,
                        "verification_passed": result.verification_passed,
                    }
                )
            )
        else:
            console.print("[red]✗ Redirect failed:[/red]")
            for err in result.errors:
                console.print(f"  - {err}")
            if result.conflicts:
                console.print(f"[yellow]⚠ Conflicts ({len(result.conflicts)}):[/yellow]")
                for path in result.conflicts[:5]:
                    console.print(f"  - {path}")
            if result.unreadable_files:
                console.print(
                    f"[yellow]⚠ Unreadable files ({len(result.unreadable_files)}):[/yellow]"
                )
                for path in result.unreadable_files[:5]:
                    console.print(f"  - {path}")
            if not dry_run and not result.verification_passed:
                console.print("[yellow]⚠ Verification: Some references may remain[/yellow]")
        raise typer.Exit(1)

    if output_format == "json":
        print(
            output_json(
                {
                    "success": result.success,
                    "old_id": result.old_id,
                    "keep_id": result.keep_id,
                    "files_changed": result.files_changed,
                    "frontmatter_links_updated": result.frontmatter_links_updated,
                    "body_links_updated": result.body_links_updated,
                    "backlinks_updated": result.backlinks_updated,
                    "conflicts": result.conflicts,
                    "unreadable_files": result.unreadable_files,
                    "errors": result.errors,
                    "verification_passed": result.verification_passed,
                    "dry_run": dry_run,
                }
            )
        )
    else:
        if dry_run:
            console.print("[yellow]Dry run - no files modified[/yellow]")
        console.print(f"[green]✓[/green] Redirect: {old_id} → {keep_id}")
        console.print(f"  Files changed: {result.files_changed}")
        console.print(f"  Frontmatter links updated: {result.frontmatter_links_updated}")
        console.print(f"  Body links updated: {result.body_links_updated}")
        console.print(f"  Backlinks updated: {result.backlinks_updated}")

        if result.conflicts:
            console.print(f"\n[yellow]⚠ Conflicts ({len(result.conflicts)}):[/yellow]")
            for path in result.conflicts[:5]:
                console.print(f"  - {path}")
            if len(result.conflicts) > 5:
                console.print(f"  ... and {len(result.conflicts) - 5} more")

        if result.unreadable_files:
            console.print(
                f"\n[yellow]⚠ Unreadable files ({len(result.unreadable_files)}):[/yellow]"
            )
            for path in result.unreadable_files[:5]:
                console.print(f"  - {path}")

        if not dry_run:
            if result.verification_passed:
                console.print("\n[green]✓ Verification: No remaining references to OLD_ID[/green]")
            else:
                console.print("\n[yellow]⚠ Verification: Some references may remain[/yellow]")


@app.command()
def redirect(
    old_id: str = typer.Argument(..., help="旧笔记 ID（要被替换的引用目标）"),
    keep_id: str = typer.Argument(..., help="新笔记 ID（替换后的引用目标）"),
    dry_run: bool = typer.Option(False, "--dry-run", help="仅报告、不实际修改文件"),
    kb: Optional[str] = typer.Option(None, "--kb", "-k", help="目标知识库名称"),
    output_format: str = typer.Option("table", "--format", help="输出格式: json, table"),
    json_output: bool = typer.Option(
        False, "--json", help="JSON 输出（快捷方式，等同于 --format json）"
    ),
):
    """批量重定向：将所有引用 OLD_ID 的笔记改为引用 KEEP_ID

    示例:
        jfox redirect old-note-id keep-note-id
        jfox redirect old-note-id keep-note-id --dry-run  # 预览
    """
    if json_output:
        output_format = "json"

    try:
        if kb:
            from .config import use_kb

            with use_kb(kb):
                _guard_writable_cli(None, output_format=output_format, operation="redirect")
                _redirect_impl(old_id, keep_id, dry_run, output_format)
        else:
            _guard_writable_cli(None, output_format=output_format, operation="redirect")
            _redirect_impl(old_id, keep_id, dry_run, output_format)

    except typer.Exit:
        raise
    except Exception as e:
        result = {"success": False, "error": str(e)}
        if output_format == "json":
            print(output_json(result))
        else:
            console.print(f"[red]✗[/red] Error: {e}")
        raise typer.Exit(1)


def _json_mode_requested(argv: List[str]) -> bool:
    """检测 argv 是否请求 JSON 输出。

    识别形式：--json / -f json / -fjson / --format json / --format=json。
    Click 语义：同一 flag 重复出现时后者生效，故取最后一次 format 值；
    --json 是独立的快捷开关，出现即强制 JSON（优先于 --format）。

    日志 handler 本就走 stderr，但管道 `jfox ... --json 2>&1 | jq` 会把 stderr
    合进被解析流——INFO 噪声（Saved note / 索引写入等）让对端 JSON 解析失败，
    agent 误判失败后 fallback 重跑产生重复笔记（#383 根因 A）。JSON 模式下
    用 logging.disable 全静默（含 WARNING/ERROR），保证任何环境（含无 daemon
    的本地模型加载链日志）合流后仍是纯 JSON；错误经退出码与 JSON 字段传达。
    """
    last_format: Optional[str] = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--json":
            return True
        if arg.startswith("--format="):
            last_format = arg.split("=", 1)[1]
        elif arg in ("-f", "--format"):
            # 空格分隔形式：取下一个 token（存在时）
            if i + 1 < len(argv):
                last_format = argv[i + 1]
                i += 1
        elif arg.startswith("-f") and len(arg) > 2 and not arg.startswith("--"):
            # Click 短选项附着形式：-fjson
            last_format = arg[2:]
        i += 1
    return last_format == "json"


# 入口点
def main():
    """CLI 入口点"""
    import os

    # JSON 模式抑制 INFO 日志（#383 根因 A）
    if _json_mode_requested(sys.argv):
        # 全静默而非 setLevel(WARNING)：无 daemon 机器上 add 的向量路径会走本地
        # 模型加载链（model_downloader 的 WARNING/ERROR），穿透 WARNING 线污染
        # `--json 2>&1` 合并流（CI Fast 实测，PR #483）；错误经退出码与 JSON
        # 字段传达，不依赖日志行。
        logging.disable(logging.CRITICAL)
        # tqdm 进度条（模型下载/权重加载 "Loading weights"）不走 logging，直写
        # stderr，必须用环境变量关掉；tqdm 的 envwrap 在实例化时读 env，需在
        # 其惰性 import 前设置（CI Fast 实测，PR #483 第二轮）。
        os.environ["TQDM_DISABLE"] = "1"
        os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

    # 离线模式：跳过 HuggingFace 网络请求，节省 0.5-2s
    # 仅在 CLI 入口设置，不影响测试环境
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

    app()


if __name__ == "__main__":
    main()
