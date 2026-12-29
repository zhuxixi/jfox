#!/usr/bin/env python3
"""只读留一法（Leave-One-Out）离线评测脚本：对比旧 suggest-links 基线与新版 jfox moc assign（#751）。

严格只读：不修改任何笔记、MOC 或索引，不启动/重启 daemon。
直接复用生产纯函数 ``classify_overview_mocs``、``compute_corpus_link_degrees``、
``find_local_mutual_knn`` 与 ``score_moc_candidates``。

示例：
    uv run python scripts/moc_assign_verify.py --kb jfox
    uv run python scripts/moc_assign_verify.py --kb default --k 15 --link-weights 0,0.5
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

# 允许直接以 `python scripts/moc_assign_verify.py` 运行
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from jfox.config import ZKConfig, config, current_kb_name, use_kb
from jfox.moc import (
    DEFAULT_ASSIGN_AUTO_MARGIN,
    DEFAULT_ASSIGN_AUTO_SCORE,
    DEFAULT_ASSIGN_AUTO_SUPPORT,
    DEFAULT_K,
    DEFAULT_LINK_WEIGHT,
)
from jfox.moc.assign import (
    MocCandidateInfo,
    classify_overview_mocs,
    compute_corpus_link_degrees,
    find_local_mutual_knn,
    score_moc_candidates,
)
from jfox.models import NoteType
from jfox.note_index import NoteMeta, get_note_index
from jfox.similarity import classify_vector_id
from jfox.vector_store import VectorStore

LEGACY_AUTO_THRESHOLD = 0.75
LEGACY_AUTO_MARGIN = 0.08


def _parse_link_weights(raw: str) -> List[float]:
    values: List[float] = []
    for item in raw.split(","):
        text = item.strip()
        if not text:
            raise ValueError("link-weights must not contain empty values")
        weight = float(text)
        if not math.isfinite(weight) or weight < 0:
            raise ValueError(f"link-weight must be non-negative: {text}")
        values.append(weight)
    if not values:
        raise ValueError("link-weights must not be empty")
    return values


def _normalize_rows(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    return np.divide(matrix, norms, out=np.zeros_like(matrix), where=norms > 0)


def _evaluate_kb(
    kb_name: Optional[str],
    *,
    k: int,
    link_weights: Sequence[float],
    include_overview: bool,
    show_samples: int,
) -> int:
    with use_kb(kb_name):
        cfg = ZKConfig.for_kb(config.base_dir)
        resolved_kb = kb_name.strip() if kb_name and kb_name.strip() else current_kb_name()
        note_index = get_note_index(cfg)
        all_meta = note_index.get_all_meta()
        permanent_meta: Dict[str, NoteMeta] = {
            meta.id: meta for meta in all_meta if meta.type == NoteType.PERMANENT
        }
        live_meta: Dict[str, NoteMeta] = {
            nid: meta for nid, meta in permanent_meta.items() if not meta.archived
        }
        structure_meta: Dict[str, NoteMeta] = {
            meta.id: meta
            for meta in all_meta
            if meta.type == NoteType.STRUCTURE and not meta.archived
        }

        vs = VectorStore(persist_directory=cfg.chroma_dir)
        p_ids, _, p_emb = vs.get_all_embeddings("permanent")
        s_ids, _, s_emb = vs.get_all_embeddings("structure")

        p_records: List[Tuple[str, str, np.ndarray]] = []
        seen: Set[str] = set()
        for idx, nid in enumerate(p_ids):
            if nid in seen or classify_vector_id(nid, permanent_meta) != "live":
                continue
            seen.add(nid)
            p_records.append((nid, live_meta[nid].title, p_emb[idx]))
        p_records.sort(key=lambda item: item[0])

        live_ids = [item[0] for item in p_records]
        live_titles = [item[1] for item in p_records]
        id_to_idx = {nid: idx for idx, nid in enumerate(live_ids)}
        if not live_ids:
            print(f"[{resolved_kb}] No live permanent embeddings found.")
            return 1

        corpus = np.asarray([item[2] for item in p_records], dtype=np.float32)
        corpus_norm = _normalize_rows(corpus)
        struct_vecs: Dict[str, np.ndarray] = {}
        for idx, sid in enumerate(s_ids):
            vec = np.asarray(s_emb[idx], dtype=np.float32)
            norm = float(np.linalg.norm(vec))
            struct_vecs[sid] = vec / norm if norm > 0 else np.zeros_like(vec)

        overview_ids = classify_overview_mocs(structure_meta)
        mocs: List[MocCandidateInfo] = []
        for moc_id in sorted(structure_meta.keys()):
            if not include_overview and moc_id in overview_ids:
                continue
            members = frozenset(
                lid for lid in (structure_meta[moc_id].links or ()) if lid in id_to_idx
            )
            if members:
                mocs.append(
                    MocCandidateInfo(
                        id=moc_id, title=structure_meta[moc_id].title, member_ids=members
                    )
                )

        if not mocs:
            print(f"[{resolved_kb}] No candidate MOCs with active permanent members found.")
            return 1

        gt: List[Set[int]] = [set() for _ in range(len(live_ids))]
        for moc_idx, moc_info in enumerate(mocs):
            for member_id in moc_info.member_ids:
                gt[id_to_idx[member_id]].add(moc_idx)

        pos_indices = [idx for idx in range(len(live_ids)) if gt[idx]]
        neg_indices = [idx for idx in range(len(live_ids)) if not gt[idx]]

        print(
            f"KB={resolved_kb} | permanent={len(live_ids)} | candidate_mocs={len(mocs)} "
            f"(excluded_overview={len(overview_ids) if not include_overview else 0}) | "
            f"pos={len(pos_indices)} | neg={len(neg_indices)}"
        )
        header = (
            f"{'method':22s} {'top1_pos':>9s} {'auto_TP':>8s} {'FP_wrong':>9s} "
            f"{'FP_neg':>7s} {'Prec_pos':>9s} {'Rec_auto':>9s} {'NegFPR':>8s}"
        )
        print(header)
        print("-" * len(header))

        # 1. 基线：MOC 正文 cosine >= 0.75 且 margin >= 0.08
        dim = corpus_norm.shape[1]
        moc_matrix = np.asarray(
            [struct_vecs.get(m.id, np.zeros(dim, dtype=np.float32)) for m in mocs],
            dtype=np.float32,
        )
        base_sims = corpus_norm @ moc_matrix.T
        base_top1 = base_tp = base_fp_w = base_fp_n = 0
        for q in range(len(live_ids)):
            scores = base_sims[q]
            order = np.argsort(-scores)
            top1_idx = int(order[0])
            s1 = float(scores[top1_idx])
            s2 = float(scores[order[1]]) if len(order) > 1 else 0.0
            is_pos = bool(gt[q])
            if is_pos and top1_idx in gt[q]:
                base_top1 += 1
            if s1 >= LEGACY_AUTO_THRESHOLD and (len(order) == 1 or (s1 - s2) >= LEGACY_AUTO_MARGIN):
                if is_pos:
                    if top1_idx in gt[q]:
                        base_tp += 1
                    else:
                        base_fp_w += 1
                else:
                    base_fp_n += 1
        _print_row(
            "legacy_doc_0.75",
            base_top1,
            base_tp,
            base_fp_w,
            base_fp_n,
            len(pos_indices),
            len(neg_indices),
        )

        # 2. 新算法：局部 mKNN + sem_degsqrt 显式链投票（扫描 --link-weights）
        full_memberships: List[List[int]] = [sorted(gt[idx]) for idx in range(len(live_ids))]
        mknn_cache = [
            find_local_mutual_knn(corpus_norm[q], corpus_norm, k=k, exclude_index=q)
            for q in range(len(live_ids))
        ]
        # 每个节点出向活跃 permanent 显式链接（模拟新笔记只有出链）
        outgoing_links: List[List[Tuple[int, float]]] = []
        for q, nid in enumerate(live_ids):
            targets: List[Tuple[int, float]] = []
            for tid in sorted(set(live_meta[nid].links or ())):
                t_idx = id_to_idx.get(tid)
                if t_idx is None or t_idx == q:
                    continue
                sim_val = float(corpus_norm[t_idx] @ corpus_norm[q])
                if sim_val > 0.0:
                    targets.append((t_idx, sim_val))
            outgoing_links.append(targets)

        full_degrees = compute_corpus_link_degrees(live_ids, live_meta)
        adj_sets: List[Set[int]] = [set() for _ in range(len(live_ids))]
        for u, nid in enumerate(live_ids):
            for tid in live_meta[nid].links or ():
                v = id_to_idx.get(tid)
                if v is not None and v != u:
                    adj_sets[u].add(v)
                    adj_sets[v].add(u)

        for lw in link_weights:
            top1_hits = tp = fp_w = fp_n = 0
            sample_errors: List[str] = []
            for q in range(len(live_ids)):
                # 留一法精确度数组：扣除节点 q 对其邻居贡献的度数
                loo_degrees = full_degrees.copy()
                loo_degrees[q] = 0
                for nb in adj_sets[q]:
                    loo_degrees[nb] = max(0, int(loo_degrees[nb]) - 1)

                res = score_moc_candidates(
                    mknn_neighbors=mknn_cache[q],
                    explicit_link_targets=outgoing_links[q],
                    corpus_link_degrees=loo_degrees,
                    moc_memberships=full_memberships,
                    mocs=mocs,
                    node_ids=live_ids,
                    node_titles=live_titles,
                    link_weight=lw,
                    auto_min_score=DEFAULT_ASSIGN_AUTO_SCORE,
                    auto_min_margin=DEFAULT_ASSIGN_AUTO_MARGIN,
                    auto_min_support=DEFAULT_ASSIGN_AUTO_SUPPORT,
                )
                is_pos = bool(gt[q])
                pred_idx: Optional[int] = None
                if res.candidates:
                    pred_moc_id = res.candidates[0].moc_id
                    pred_idx = next(i for i, m in enumerate(mocs) if m.id == pred_moc_id)
                if is_pos and pred_idx is not None and pred_idx in gt[q]:
                    top1_hits += 1
                if res.decision == "auto_mount" and pred_idx is not None:
                    if is_pos:
                        if pred_idx in gt[q]:
                            tp += 1
                        else:
                            fp_w += 1
                            if len(sample_errors) < show_samples:
                                true_names = [mocs[i].title for i in sorted(gt[q])]
                                sample_errors.append(
                                    f"  [FP_wrong] {live_ids[q]} {live_titles[q]} -> "
                                    f"{mocs[pred_idx].title} (score={res.candidates[0].score:.2f}) "
                                    f"| true={true_names}"
                                )
                    else:
                        fp_n += 1
                        if len(sample_errors) < show_samples:
                            sample_errors.append(
                                f"  [FP_neg  ] {live_ids[q]} {live_titles[q]} -> "
                                f"{mocs[pred_idx].title} (score={res.candidates[0].score:.2f}, "
                                f"sup={res.candidates[0].support_count})"
                            )
            _print_row(
                f"assign_k{k}_lw{lw:g}",
                top1_hits,
                tp,
                fp_w,
                fp_n,
                len(pos_indices),
                len(neg_indices),
            )
            for line in sample_errors:
                print(line)

    return 0


def _print_row(
    label: str,
    top1_hits: int,
    tp: int,
    fp_w: int,
    fp_n: int,
    pos_total: int,
    neg_total: int,
) -> None:
    top1_rate = top1_hits / pos_total if pos_total else 0.0
    prec_pos = tp / (tp + fp_w) if (tp + fp_w) else 0.0
    rec_auto = tp / pos_total if pos_total else 0.0
    neg_fpr = fp_n / neg_total if neg_total else 0.0
    print(
        f"{label:22s} {top1_rate:8.1%} {tp:8d} {fp_w:9d} {fp_n:7d} "
        f"{prec_pos:8.1%} {rec_auto:8.1%} {neg_fpr:7.1%}"
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="只读留一法对比旧基线与新版 jfox moc assign 准确率（#751）"
    )
    parser.add_argument("--kb", default=None, help="知识库名称（默认当前库）")
    parser.add_argument(
        "--k", type=int, default=DEFAULT_K, help=f"局部互近邻数（默认 {DEFAULT_K}）"
    )
    parser.add_argument(
        "--link-weights",
        default=f"0,{DEFAULT_LINK_WEIGHT:g}",
        help="显式链接权重列表（逗号分隔，默认 0,0.5）",
    )
    parser.add_argument(
        "--include-overview",
        action="store_true",
        help="纳入 L0 总览 MOC（默认排除）",
    )
    parser.add_argument(
        "--show-samples",
        type=int,
        default=0,
        help="打印前 N 条误判/未覆盖自动挂载样例（默认 0）",
    )
    args = parser.parse_args(argv)
    if args.k < 1:
        parser.error("--k must be at least 1")
    try:
        link_weights = _parse_link_weights(args.link_weights)
    except ValueError as exc:
        parser.error(str(exc))

    return _evaluate_kb(
        args.kb,
        k=args.k,
        link_weights=link_weights,
        include_overview=args.include_overview,
        show_samples=max(0, args.show_samples),
    )


if __name__ == "__main__":
    raise SystemExit(main())
