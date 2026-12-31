"""`jfox eval bench` 单模型隔离评测子进程 Worker（#719 / Epic #723）。

运行方式：
    python -m jfox.eval._bench_worker --request <req.json> --response <resp.json>

隔离保证：
- 强制设置 JFOX_DAEMON_PROCESS=1 与 EmbeddingBackend(use_daemon=False)，绝不访问线上 daemon；
- 独立进程空间确保峰值 RSS、峰值 CUDA VRAM 与 CPU 线程设置严格归属于当前候选模型；
- 在加载权重前于子进程内完成 CUDA 可用性探测与 RAM/VRAM 预检，主进程零 GPU 上下文开销；
- 所有可预期失败（不兼容、门控、离线未缓存、缺 [embed]、OOM、资源不足）均映射为结构化错误 JSON。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .bench_gate import resolve_model_license
from .bench_models import (
    ComplianceMeta,
    PerformanceMetrics,
    SimilaritySnapshot,
)
from .bench_resources import (
    compute_throughput_metrics,
    get_available_ram_mb,
    get_gpu_memory_info,
    get_gpu_peak_vram_mb,
    get_process_peak_rss_mb,
    reset_gpu_peak_memory_stats,
)
from .golden import load_golden_set
from .metrics import _percentile, aggregate_eval_results, evaluate_query
from .snapshot import compute_corpus_manifest


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp-{os.getpid()}"
    try:
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        tmp.replace(path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _resolve_worker_device(device_requested: str, hardware_profile: str) -> Tuple[str, List[str]]:
    """在子进程内解析有效设备（避免在主进程初始化 torch.cuda）。"""
    warnings: List[str] = []
    req = (device_requested or "auto").strip().lower()
    if req != "auto":
        return req, warnings
    if hardware_profile in ("cpu_8c", "cpu_4c"):
        return "cpu", warnings
    try:
        import torch

        if torch.cuda.is_available():
            return "cuda", warnings
    except Exception:  # noqa: BLE001
        pass
    warnings.append("hardware_profile=gpu 但当前环境无可用 CUDA，已自动降级为 cpu 运行")
    return "cpu", warnings


def _classify_exception(exc: BaseException) -> Tuple[str, str, bool, bool]:
    """将异常分类为 (status, error_code, gated, requires_trust_remote_code)。"""
    from ..embedding_backend import EmbedDependencyMissingError, ModelNotCachedError
    from ..model_adapter import IncompatibleModelError

    if isinstance(exc, IncompatibleModelError):
        return (
            "incompatible",
            exc.reason,
            False,
            exc.reason == "requires_trust_remote_code",
        )
    if isinstance(exc, EmbedDependencyMissingError):
        return "incompatible", "embed_dependency_missing", False, False
    if isinstance(exc, ModelNotCachedError):
        return "incompatible", "model_not_cached", False, False

    cls_name = type(exc).__name__.lower()
    msg_lower = str(exc).lower()
    if (
        "gatedrepo" in cls_name
        or re.search(r"\bgated\b", msg_lower) is not None
        or "401 client error" in msg_lower
        or "403 client error" in msg_lower
        or "cannot access gated repo" in msg_lower
    ):
        return "incompatible", "gated", True, False

    if (
        isinstance(exc, MemoryError)
        or "outofmemory" in cls_name
        or "out of memory" in msg_lower
        or "cuda oom" in msg_lower
    ):
        return "failed", "oom", False, False

    return "failed", "runtime_error", False, False


def _read_local_readme_and_revision(
    probe_dir: Optional[Path],
) -> Tuple[Optional[str], Optional[str]]:
    if probe_dir is None or not probe_dir.is_dir():
        return None, None
    readme_text: Optional[str] = None
    readme_path = probe_dir / "README.md"
    if readme_path.is_file():
        try:
            with readme_path.open("r", encoding="utf-8", errors="ignore") as f:
                readme_text = f.read(65536)
        except OSError:
            readme_text = None

    revision: Optional[str] = None
    if probe_dir.parent.name == "snapshots" and probe_dir.name:
        revision = probe_dir.name
    return readme_text, revision


def _compute_similarity_snapshot_from_store(
    vs: Any,
    *,
    dimension: Optional[int],
) -> SimilaritySnapshot:
    """从隔离 VectorStore 计算确定性最近邻余弦相似度分位分布（对齐 #714）。"""
    import numpy as np

    from ..similarity import (
        QUANTILE_POINTS,
        baseline_query_indices,
        nearest_neighbor_scores,
        nearest_neighbor_scores_for,
        quantiles,
    )

    scope = "permanent"
    ids, _metas, matrix = vs.get_all_embeddings("permanent")
    if len(ids) == 0:
        ids, _metas, matrix = vs.get_all_embeddings(None)
        scope = "all"

    n = len(ids)
    if n < 2 or matrix.size == 0 or matrix.ndim != 2:
        return SimilaritySnapshot(
            note_count=n,
            sampled=False,
            note_type_scope=scope,
            dimension=dimension,
        )

    # 按 note_id 字典序排序，确保 N > 5000 等距采样跨平台完全确定（对齐 similarity.py:71-73）
    order = sorted(range(n), key=lambda idx: ids[idx])
    sorted_matrix = np.asarray(matrix[order], dtype=np.float32)
    eff_dim = int(sorted_matrix.shape[1]) if sorted_matrix.shape[1] > 0 else dimension

    sample_indices = baseline_query_indices(n)
    if sample_indices is None:
        nn_vals = nearest_neighbor_scores(sorted_matrix)
        sampled = False
    else:
        nn_vals = nearest_neighbor_scores_for(
            sorted_matrix[sample_indices],
            sorted_matrix,
            query_indices=sample_indices,
        )
        sampled = True

    q_map = quantiles(nn_vals, QUANTILE_POINTS)
    return SimilaritySnapshot(
        p50=round(q_map["p50"], 6),
        p75=round(q_map["p75"], 6),
        p90=round(q_map["p90"], 6),
        p95=round(q_map["p95"], 6),
        p99=round(q_map["p99"], 6),
        note_count=n,
        sampled=sampled,
        note_type_scope=scope,
        dimension=eff_dim,
    )


def execute_worker_request(req: Mapping[str, Any]) -> Dict[str, Any]:
    """在当前进程内执行单个候选模型的完整隔离实测并返回可序列化字典。"""
    os.environ["JFOX_DAEMON_PROCESS"] = "1"

    model_id = str(req["model_id"])
    hardware_profile = str(req.get("hardware_profile") or "gpu")
    device_requested = str(req.get("device") or "auto")
    cpu_threads = req.get("cpu_threads")
    allow_remote_code = bool(req.get("allow_remote_code", False))
    offline = bool(req.get("offline", False))
    top_k = int(req.get("top_k", 10))
    rrf_k = int(req.get("rrf_k", 60))
    distance_threshold = float(req.get("distance_threshold", 0.45))
    include_archived = bool(req.get("include_archived", False))
    min_free_ram_mb = req.get("min_free_ram_mb")
    min_free_vram_mb = req.get("min_free_vram_mb")
    meta_override_license = req.get("meta_override_license")
    meta_override_revision = req.get("meta_override_revision")

    corpus_dir = Path(str(req["corpus_dir"]))
    golden_path = Path(str(req["golden_path"]))
    shared_zk_dir = Path(str(req["shared_zk_dir"]))
    model_zk_dir = Path(str(req["model_zk_dir"]))

    if isinstance(cpu_threads, int) and cpu_threads > 0:
        try:
            import torch

            torch.set_num_threads(cpu_threads)
        except Exception:  # noqa: BLE001
            pass

    effective_device, warnings = _resolve_worker_device(device_requested, hardware_profile)
    lic_name, lic_source = resolve_model_license(
        model_id, meta_override_license=meta_override_license
    )
    base_compliance = ComplianceMeta(
        license=lic_name,
        license_source=lic_source,
        device=effective_device,
        revision_sha=meta_override_revision,
    )

    # 加载权重前在子进程内执行 RAM / VRAM 可用空间预检
    if isinstance(min_free_ram_mb, (int, float)) and min_free_ram_mb > 0:
        avail_ram = get_available_ram_mb()
        if avail_ram is not None and avail_ram < float(min_free_ram_mb):
            return {
                "model_id": model_id,
                "status": "skipped_resource",
                "error_code": "insufficient_ram",
                "error": (
                    f"宿主可用内存不足：{avail_ram:.1f}MB < 预检下限 {float(min_free_ram_mb):.1f}MB"
                ),
                "quality": {},
                "performance": PerformanceMetrics(peak_rss_mb=get_process_peak_rss_mb()).to_dict(),
                "similarity": None,
                "compliance": base_compliance.to_dict(),
                "warnings": warnings,
            }

    if isinstance(min_free_vram_mb, (int, float)) and min_free_vram_mb > 0:
        if effective_device.startswith("cuda"):
            gpu_mem = get_gpu_memory_info(effective_device)
            if gpu_mem is not None and gpu_mem[0] < float(min_free_vram_mb):
                return {
                    "model_id": model_id,
                    "status": "skipped_resource",
                    "error_code": "insufficient_vram",
                    "error": (
                        f"设备 {effective_device} 可用显存不足：{gpu_mem[0]:.1f}MB < "
                        f"预检下限 {float(min_free_vram_mb):.1f}MB"
                    ),
                    "quality": {},
                    "performance": PerformanceMetrics(
                        peak_rss_mb=get_process_peak_rss_mb()
                    ).to_dict(),
                    "similarity": None,
                    "compliance": base_compliance.to_dict(),
                    "warnings": warnings,
                }
        else:
            warnings.append(
                f"当前运行设备为 {effective_device}，已跳过 --min-free-vram-mb 显存预检"
            )

    vs: Any = None
    try:
        from ..bm25_index import BM25Index
        from ..config import ZKConfig
        from ..embedding_backend import EmbeddingBackend, encode_query_with_backend
        from ..model_adapter import resolve_embedding_dtype_preference
        from ..mount.filters import load_mounted_note
        from ..note_index import NoteIndex
        from ..search_engine import SearchMode, create_search_engine_for_kb
        from ..vector_store import VectorStore

        golden = load_golden_set(golden_path)
        manifest = compute_corpus_manifest(corpus_dir, include_archived=include_archived)
        notes = []
        for entry in manifest.files:
            loaded = load_mounted_note(corpus_dir / entry.rel_path)
            if loaded is not None:
                notes.append(loaded)
        notes.sort(key=lambda n: n.id)

        reset_gpu_peak_memory_stats(effective_device)

        embedding_dtype = resolve_embedding_dtype_preference(
            req.get("embedding_dtype", "auto"),
            os.environ.get("JFOX_EMBED_DTYPE"),
        )
        backend = EmbeddingBackend(
            model_name=model_id,
            device=effective_device,
            allow_remote_code=allow_remote_code,
            embedding_dtype=embedding_dtype,
            use_daemon=False,
            offline=offline,
        )
        t_load0 = time.perf_counter()
        backend.load()
        cold_start_seconds = round(time.perf_counter() - t_load0, 4)

        readme_text, local_rev = _read_local_readme_and_revision(backend.loaded_probe_dir)
        lic_name, lic_source = resolve_model_license(
            model_id,
            meta_override_license=meta_override_license,
            readme_text=readme_text,
        )
        profile = backend.profile
        compliance = ComplianceMeta(
            license=lic_name,
            license_source=lic_source,
            gated=False,
            requires_trust_remote_code=False,
            dtype=backend.loaded_dtype,
            max_seq_length=backend.loaded_max_seq_length,
            profile_source=profile.source,
            used_auto_probe=(profile.source == "auto_probe"),
            adapter_fingerprint=backend.adapter_fingerprint,
            dimension=backend.dimension,
            device=backend.resolved_device,
            revision_sha=meta_override_revision or local_rev,
        )

        # 构建模型专属隔离临时配置（共享只读 BM25 + 独立 ChromaDB + 进程内轻量 NoteIndex）
        cfg = ZKConfig(
            base_dir=corpus_dir,
            notes_dir_override=corpus_dir,
            zk_dir_override=model_zk_dir,
            readonly=True,
        )
        cfg.ensure_dirs()

        note_index = NoteIndex(cfg)
        note_index.rebuild()

        bm25 = BM25Index(index_dir=shared_zk_dir)
        if bm25.bm25 is None:
            if not bm25.rebuild_from_notes(notes):
                raise RuntimeError("隔离 worker 加载共享 BM25 索引失败")

        vs = VectorStore(persist_directory=cfg.chroma_dir, backend=backend)
        vs.init()

        t_idx0 = time.perf_counter()
        add_batch_fn = getattr(vs, "add_notes_batch", None)
        if callable(add_batch_fn):
            batch_res = add_batch_fn(notes)
            if (
                not isinstance(batch_res, bool)
                and isinstance(batch_res, int)
                and batch_res != len(notes)
            ):
                raise RuntimeError(f"隔离向量索引批量构建不完整：{batch_res}/{len(notes)} 篇成功")
            if batch_res is False:
                raise RuntimeError("隔离向量索引批量构建失败")
        else:
            indexed_ok = 0
            for note in notes:
                if not vs.add_note(note):
                    detail = f"（{vs.last_dimension_warning}）" if vs.last_dimension_warning else ""
                    raise RuntimeError(
                        f"隔离向量索引构建失败（已完成 {indexed_ok}/{len(notes)} 篇，失败笔记 {note.id}）{detail}"
                    )
                indexed_ok += 1
        index_build_seconds = round(time.perf_counter() - t_idx0, 4)
        notes_per_sec, est_4k_sec = compute_throughput_metrics(len(notes), index_build_seconds)

        # 短查询延迟采样（预热 1 次后逐条计时 encode_query）
        query_latencies_ms: List[float] = []
        if golden.queries:
            _ = encode_query_with_backend(backend, golden.queries[0].query)
            for q in golden.queries:
                t_q0 = time.perf_counter()
                _ = encode_query_with_backend(backend, q.query)
                query_latencies_ms.append((time.perf_counter() - t_q0) * 1000.0)
        sorted_lats = sorted(query_latencies_ms)
        p50_ms = _percentile(sorted_lats, 50.0)
        p95_ms = _percentile(sorted_lats, 95.0)

        # 通过共享工厂装配混合检索（严守 #609 A10 不直接构造 HybridSearchEngine）
        isolated_engine = create_search_engine_for_kb(
            corpus_dir,
            rrf_k=rrf_k,
            kb_cfg=cfg,
            vector_store=vs,
            bm25_index=bm25,
            note_index=note_index,
        )

        quality_out: Dict[str, Any] = {}
        for mode_name in ("semantic", "hybrid"):
            per_query = [
                evaluate_query(
                    q,
                    isolated_engine.search(
                        q.query,
                        top_k=top_k,
                        mode=SearchMode(mode_name),
                        include_archived=include_archived,
                    ),
                    k=top_k,
                    distance_threshold=distance_threshold,
                )
                for q in golden.queries
            ]
            summary = aggregate_eval_results(per_query, distance_threshold=distance_threshold)
            quality_out[mode_name] = summary.to_dict()

        sim_snapshot = _compute_similarity_snapshot_from_store(vs, dimension=backend.dimension)
        perf = PerformanceMetrics(
            cold_start_seconds=cold_start_seconds,
            query_latency_p50_ms=round(p50_ms, 3) if p50_ms is not None else None,
            query_latency_p95_ms=round(p95_ms, 3) if p95_ms is not None else None,
            index_build_seconds=index_build_seconds,
            index_notes_per_second=notes_per_sec,
            est_rebuild_current_seconds=index_build_seconds,
            est_rebuild_4000_seconds=est_4k_sec,
            peak_rss_mb=get_process_peak_rss_mb(),
            peak_vram_mb=get_gpu_peak_vram_mb(effective_device),
        )

        return {
            "model_id": model_id,
            "status": "ok",
            "error_code": None,
            "error": None,
            "quality": quality_out,
            "performance": perf.to_dict(),
            "similarity": sim_snapshot.to_dict(),
            "compliance": compliance.to_dict(),
            "warnings": warnings,
        }
    except Exception as exc:  # noqa: BLE001
        status, error_code, gated, req_trc = _classify_exception(exc)
        fail_compliance = ComplianceMeta(
            license=lic_name,
            license_source=lic_source,
            gated=gated,
            requires_trust_remote_code=req_trc,
            device=effective_device,
            revision_sha=meta_override_revision,
        )
        return {
            "model_id": model_id,
            "status": status,
            "error_code": error_code,
            "error": str(exc),
            "quality": {},
            "performance": PerformanceMetrics(
                peak_rss_mb=get_process_peak_rss_mb(),
                peak_vram_mb=get_gpu_peak_vram_mb(effective_device),
            ).to_dict(),
            "similarity": None,
            "compliance": fail_compliance.to_dict(),
            "warnings": warnings,
        }
    finally:
        if vs is not None:
            try:
                vs.close()
            except Exception:  # noqa: BLE001
                pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="JFox eval bench isolated worker")
    parser.add_argument("--request", required=True, type=Path)
    parser.add_argument("--response", required=True, type=Path)
    args = parser.parse_args(argv)

    req = json.loads(args.request.read_text(encoding="utf-8"))
    result = execute_worker_request(req)
    _atomic_write_json(args.response, result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
