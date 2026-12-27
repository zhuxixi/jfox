"""Embedding model migration detection (#442 / #718).

Compares each KB's persisted index fingerprint (.zk/index_state.json) and
ChromaDB collection dimension against the active model served by the running
embedding daemon. Returns a report when at least one KB was indexed with a
different dimension, different model, or incompatible adapter fingerprint.
"""

import logging
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import chromadb
from chromadb.config import Settings

logger = logging.getLogger(__name__)

# Re-exported seams for tests (monkeypatch these instead of real modules)
from .config import ZKConfig
from .config import use_kb as _use_kb
from .daemon.client import DaemonClient as _DaemonClient
from .daemon.process import _get_daemon_url
from .daemon.process import is_daemon_running as _is_daemon_running
from .global_config import GlobalConfigManager as _GlobalConfigManager
from .index_state import (
    UNKNOWN_MODEL_LABEL,
    RuntimeModelIdentity,
    build_rebuild_state,
    evaluate_index_compatibility,
    extract_index_fingerprint,
    load_index_state,
)
from .index_state import save_index_state as _save_index_state
from .indexer import Indexer as _Indexer
from .vector_store import get_vector_store as _get_vector_store


@dataclass
class DimensionMismatchReport:
    model_dimension: int
    affected_kbs: List[str] = field(default_factory=list)
    kb_dimensions: Dict[str, int] = field(default_factory=dict)
    model_name: Optional[str] = None
    adapter_fingerprint: Optional[str] = None
    kb_models: Dict[str, Optional[str]] = field(default_factory=dict)
    kb_fingerprints: Dict[str, Optional[str]] = field(default_factory=dict)
    kb_reasons: Dict[str, List[str]] = field(default_factory=dict)
    readonly_kbs: List[str] = field(default_factory=list)


def check_dimension_mismatch() -> Optional[DimensionMismatchReport]:
    """Scan all KBs (including mounted KBs) for dimension/model/fingerprint mismatch. Never raises."""
    try:
        if not _is_daemon_running():
            return None
        client = _DaemonClient(_get_daemon_url())
        if not client.available:
            return None
        # Stale/old daemons may omit "dimension" from /health; DaemonClient then
        # falls back to a default 512 we cannot trust for migration checks (#442).
        if getattr(client, "_dimension_from_health", True) is not True:
            return None
        model_dim = client.dimension
        if isinstance(model_dim, bool) or not isinstance(model_dim, int) or model_dim <= 0:
            return None
        raw_model = getattr(client, "health_model", None)
        daemon_model = (
            raw_model.strip()
            if isinstance(raw_model, str)
            and raw_model.strip()
            and raw_model.strip().lower() not in ("auto", "unknown", "unavailable")
            else None
        )
        raw_fp = getattr(client, "adapter_fingerprint", None)
        daemon_fp = raw_fp.strip() if isinstance(raw_fp, str) and raw_fp.strip() else None
    except Exception as e:
        logger.debug(f"migration check skipped, daemon unavailable: {e}")
        return None

    runtime = RuntimeModelIdentity(
        model=daemon_model,
        adapter_fingerprint=daemon_fp,
        dimension=model_dim,
        source="daemon",
    )
    report = DimensionMismatchReport(
        model_dimension=model_dim,
        model_name=daemon_model,
        adapter_fingerprint=daemon_fp,
    )
    try:
        kbs = _GlobalConfigManager().list_knowledge_bases()
    except Exception as e:
        logger.debug(f"migration check skipped, cannot list KBs: {e}")
        return None

    for kb in kbs:
        c = None
        try:
            kb_cfg = ZKConfig.for_entry(kb)
            chroma_path = kb_cfg.chroma_dir
            if not chroma_path.exists():
                continue
            # Settings MUST stay aligned with VectorStore.init: ChromaDB caches
            # clients per path at process level and rejects a second client on
            # the same path with different settings (#442).
            c = chromadb.PersistentClient(
                path=str(chroma_path),
                settings=Settings(anonymized_telemetry=False, allow_reset=True),
            )
            collection = c.get_collection("notes")
            coll_count = collection.count()
            if coll_count == 0:
                continue
            peek = collection.peek(limit=1)
            embeddings = peek.get("embeddings")
            # ndarray (chromadb >=1.5) raises ValueError under truthiness
            # testing; len() is safe for both list and ndarray (#475)
            kb_dim: Optional[int] = None
            if embeddings is not None and len(embeddings) > 0:
                kb_dim = len(embeddings[0])
            stored_fp = extract_index_fingerprint(load_index_state(kb_cfg))
            if kb_dim is None and stored_fp.is_empty():
                continue
        except Exception as e:
            # Single-KB failure must not block the rest
            logger.debug(f"migration check skipped KB {kb.name}: {e}")
            continue
        finally:
            close_fn = getattr(c, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as close_exc:  # noqa: BLE001 - best-effort cleanup
                    logger.debug(f"migration check close failed for KB {kb.name}: {close_exc}")

        check = evaluate_index_compatibility(
            stored_fp,
            runtime,
            observed_dimension=kb_dim,
            index_count=coll_count,
        )
        if check.status == "mismatch":
            report.affected_kbs.append(kb.name)
            if check.indexed_dimension is not None:
                report.kb_dimensions[kb.name] = check.indexed_dimension
            report.kb_models[kb.name] = stored_fp.embedding_model
            report.kb_fingerprints[kb.name] = stored_fp.adapter_fingerprint
            report.kb_reasons[kb.name] = list(check.reasons)
            if getattr(kb, "readonly", False) is True:
                report.readonly_kbs.append(kb.name)

    return report if report.affected_kbs else None


def _persist_rebuilt_state(kb_cfg: ZKConfig, count: int, report: DimensionMismatchReport) -> None:
    """迁移重建成功后回写最新模型指纹至 .zk/index_state.json（best-effort）。"""
    if report.model_name is None and report.adapter_fingerprint is None:
        return
    if not kb_cfg.zk_dir.exists():
        return
    state = build_rebuild_state(
        semantic=True,
        notes=count,
        embedding_model=report.model_name,
        adapter_fingerprint=report.adapter_fingerprint,
        embedding_dimension=report.model_dimension,
    )
    _save_index_state(state, kb_cfg)


def prompt_migration(report: DimensionMismatchReport) -> None:
    """Warn about dimension/model/fingerprint mismatch and offer interactive per-KB rebuild."""
    from rich.console import Console

    console = Console()
    dims = [report.kb_dimensions.get(kb) for kb in report.affected_kbs]
    has_non_dim_reason = any(
        any(r != "dimension_mismatch" for r in (report.kb_reasons.get(kb) or []))
        for kb in report.affected_kbs
    )
    all_pure_dim = not has_non_dim_reason and all(
        report.kb_models.get(kb) is None and report.kb_fingerprints.get(kb) is None
        for kb in report.affected_kbs
    )

    if all_pure_dim and len(set(dims)) == 1 and isinstance(dims[0], int):
        # Canonical copy from spec §4.5 for the common single-dimension case (#442)
        console.print(
            f"[yellow]⚠ 检测到 embedding 模型已更换"
            f"（索引维度 {dims[0]} ≠ 当前模型 {report.model_dimension}）[/yellow]"
        )
        console.print(f"  受影响知识库: {', '.join(report.affected_kbs)}")
        console.print("  影响语义搜索（返回空结果）与新笔记向量索引。")
    else:
        cur_label = report.model_name or f"{report.model_dimension} 维模型"
        fp_suffix = f", fp={report.adapter_fingerprint}" if report.adapter_fingerprint else ""
        console.print(
            f"[yellow]⚠ 检测到 embedding 模型或适配配置已更换"
            f"（当前模型 {cur_label}, {report.model_dimension} 维{fp_suffix}）[/yellow]"
        )
        for kb in report.affected_kbs:
            kb_model = report.kb_models.get(kb) or UNKNOWN_MODEL_LABEL
            kb_dim = report.kb_dimensions.get(kb, "?")
            kb_fp = report.kb_fingerprints.get(kb)
            reasons = report.kb_reasons.get(kb) or []
            fp_part = f", fp={kb_fp}" if kb_fp else ""
            reason_part = f" [{', '.join(reasons)}]" if reasons else ""
            ro_part = " (只读挂载)" if kb in report.readonly_kbs else ""
            console.print(
                f"  - 知识库 [cyan]{kb}[/cyan]{ro_part}: 索引 {kb_model} ({kb_dim} 维{fp_part}){reason_part}"
            )
        console.print("  不同模型或适配配置的向量空间不可混用，影响语义搜索排序与新笔记向量索引。")

    console.print(
        "  提示：切换模型可能改变相似度分布，重建后请检查 "
        "[cyan]jfox similarity stats[/cyan] 与 ~/.zk_config.json 中的 "
        "similarity / note_add.dedup_threshold 阈值配置。"
    )

    readonly_set = set(report.readonly_kbs)
    writable_kbs = [kb for kb in report.affected_kbs if kb not in readonly_set]
    for ro_kb in report.readonly_kbs:
        console.print(
            f"  只读挂载库 [cyan]{ro_kb}[/cyan] 请执行 "
            f"[cyan]jfox mount sync --full {ro_kb}[/cyan] 重建本地缓存索引。"
        )
    if not writable_kbs:
        return

    if not sys.stdin.isatty():
        console.print(
            "  非交互环境，请手动执行 [cyan]jfox index rebuild --kb <name>[/cyan] 重建索引。"
        )
        return

    import typer

    if not typer.confirm("是否现在重建索引？将逐库重新嵌入全部笔记", default=False):
        console.print("  已跳过。可稍后执行 [cyan]jfox index rebuild[/cyan] 重建。")
        return

    from .config import config

    # Per-KB isolation: one broken KB must not abort the remaining rebuilds
    # nor turn a successful daemon start into exit code 1 (#442).
    failed: list = []
    for kb in writable_kbs:
        try:
            with _use_kb(kb):
                indexer = _Indexer(config, _get_vector_store())
                count = indexer.index_all()
                _persist_rebuilt_state(config, count, report)
                console.print(f"[green]✓[/green] {kb}: 已重建 {count} 条笔记索引")
        except Exception as e:
            logger.error(f"rebuild failed for KB {kb}: {e}")
            console.print(f"[red]✗ {kb}: 重建失败，已跳过[/red]")
            failed.append(kb)
    if failed:
        console.print(
            f"[yellow]以下知识库重建失败: {', '.join(failed)}，"
            f"请稍后手动执行 [cyan]jfox index rebuild --kb <name>[/cyan][/yellow]"
        )
    else:
        console.print("[green]索引迁移完成，语义搜索已恢复。[/green]")
