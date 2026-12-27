#!/usr/bin/env python3
"""JFox 检索质量评测与快照/候选池工具（#452 / Epic #723）。

常用示例：
  # 1. 运行评测（兼容 #452 直接传参形态，默认执行 run）
  uv run python scripts/eval_retrieval.py --golden tests/data/golden_set.yaml
  uv run python scripts/eval_retrieval.py --golden tests/data/golden_set.yaml --mode all --output baseline.json

  # 2. 与基线 JSON 对比，输出整体与 5 分层 delta
  uv run python scripts/eval_retrieval.py --golden tests/data/golden_set.yaml --baseline baseline.json

  # 3. 校验 golden set 与语料快照一致性
  uv run python scripts/eval_retrieval.py validate --golden tests/data/golden_set.yaml

  # 4. 冻结用户知识库快照（对源库只读，绝不改动生产库）
  uv run python scripts/eval_retrieval.py freeze --kb default --output ~/jfox-eval/snapshot-v1

  # 5. 基于冻结快照生成/增量合并候选池（pooling），供人工标 0/1/2
  uv run python scripts/eval_retrieval.py pool --corpus ~/jfox-eval/snapshot-v1 \
      --queries my_queries.yaml --output ~/jfox-eval/golden_draft.yaml
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

# 直接 python 运行时补充仓库根路径（uv run 环境下为幂等）
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from jfox.eval import (  # noqa: E402
    VALID_EVAL_MODES,
    build_pooling_candidates,
    compare_eval_reports,
    compute_corpus_manifest,
    format_report_markdown,
    freeze_kb_snapshot,
    load_golden_set,
    merge_pooling_into_golden,
    parse_query_list_yaml,
    render_pooling_draft_yaml,
    report_to_dict,
    run_retrieval_eval,
    validate_golden_set,
)

DEFAULT_GOLDEN_PATH = _REPO_ROOT / "tests" / "data" / "golden_set.yaml"
_SUBCOMMANDS = frozenset({"run", "validate", "freeze", "pool"})


def _add_run_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--golden",
        type=Path,
        default=DEFAULT_GOLDEN_PATH,
        help=f"golden_set.yaml 路径（默认：{DEFAULT_GOLDEN_PATH}）",
    )
    parser.add_argument(
        "--corpus",
        type=Path,
        default=None,
        help="冻结语料目录（省略时读取 golden set 中的 corpus.path）",
    )
    parser.add_argument(
        "--mode",
        choices=list(VALID_EVAL_MODES),
        default="hybrid",
        help="评测检索模式：hybrid / semantic / keyword / all（默认：hybrid）",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=10,
        help="每条查询截取的 top-K 深度（默认：10）",
    )
    parser.add_argument(
        "--rrf-k",
        type=int,
        default=60,
        help="Hybrid 模式 RRF 融合常数（默认：60）",
    )
    parser.add_argument(
        "--distance-threshold",
        type=float,
        default=0.45,
        help="no_answer 查询计算误报率的向量距离阈值（默认：0.45）",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="可选基线结果 JSON 路径，传入后输出整体及各分层 delta",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="将结构化评测结果写入指定 JSON 文件",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=["markdown", "json"],
        default="markdown",
        help="标准输出格式：markdown 或 json（默认：markdown）",
    )
    parser.add_argument(
        "--include-archived",
        action="store_true",
        help="包含已归档笔记（默认排除）",
    )
    parser.add_argument(
        "--strict-corpus",
        action="store_true",
        help="语料 SHA-256 与 golden set 声明不一致时直接报错退出",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eval_retrieval.py",
        description="JFox 检索质量评测、冻结语料快照与候选池（pooling）工具（#452）",
    )
    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="运行检索质量评测并输出整体/分层指标（默认子命令）")
    _add_run_arguments(run_p)

    val_p = sub.add_parser("validate", help="校验 golden_set.yaml 与语料快照一致性")
    val_p.add_argument(
        "--golden",
        type=Path,
        default=DEFAULT_GOLDEN_PATH,
        help="golden_set.yaml 路径",
    )
    val_p.add_argument(
        "--corpus",
        type=Path,
        default=None,
        help="可选语料目录（省略时优先取 golden set 的 corpus.path）",
    )
    val_p.add_argument(
        "--strict-types",
        action="store_true",
        help="严格要求全部查询 type 属于 5 个规范分层",
    )
    val_p.add_argument(
        "--include-archived",
        action="store_true",
        help="扫描语料时包含已归档笔记",
    )
    val_p.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 输出校验结果")

    freeze_p = sub.add_parser("freeze", help="将知识库冻结导出到独立快照目录（对源库只读）")
    src_group = freeze_p.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--kb", type=str, help="已注册的 JFox 知识库名称（如 default / jfox）")
    src_group.add_argument("--source-dir", type=Path, help="源知识库或笔记目录路径")
    freeze_p.add_argument("--output", type=Path, required=True, help="目标冻结快照目录")
    freeze_p.add_argument("--include-archived", action="store_true", help="包含已归档笔记")
    freeze_p.add_argument("--overwrite", action="store_true", help="允许覆盖非空目标目录")
    freeze_p.add_argument(
        "--json", dest="as_json", action="store_true", help="以 JSON 输出清单摘要"
    )

    pool_p = sub.add_parser("pool", help="基于冻结语料生成或增量合并候选池（pooling）标注草稿")
    pool_p.add_argument("--corpus", type=Path, required=True, help="冻结语料快照目录")
    pool_p.add_argument(
        "--queries",
        type=Path,
        default=None,
        help="待生成候选池的查询列表（YAML 或 TXT；与 --merge-into 同用时可省略以复用既有查询）",
    )
    pool_p.add_argument(
        "--merge-into",
        type=Path,
        default=None,
        help="可选既有 golden_set.yaml，增量补入未标注候选且保留全部已有 0/1/2 标注",
    )
    pool_p.add_argument("--output", type=Path, required=True, help="输出标注草稿 YAML 路径")
    pool_p.add_argument("--top-k", type=int, default=10, help="每路取前 K 篇进候选池（默认：10）")
    pool_p.add_argument(
        "--mode",
        choices=["hybrid", "keyword"],
        default="hybrid",
        help="候选池召回通道：hybrid（向量+BM25并集）或 keyword（仅 BM25，默认：hybrid）",
    )
    pool_p.add_argument("--corpus-id", type=str, default=None, help="写入草稿的 corpus.id 标识")
    pool_p.add_argument("--include-archived", action="store_true", help="包含已归档笔记")
    pool_p.add_argument(
        "--json", dest="as_json", action="store_true", help="以 JSON 输出候选池统计"
    )

    return parser


def _normalize_argv(argv: Optional[Sequence[str]]) -> List[str]:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if not args_list:
        return ["run"]
    first = args_list[0]
    if first in ("-h", "--help"):
        return args_list
    if first not in _SUBCOMMANDS:
        return ["run", *args_list]
    return args_list


def _atomic_write_text(path: Path, text: str) -> None:
    """通过同目录临时文件 + os.replace 原子写入文本，避免中断损坏已有标注或基线文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}"
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _cmd_run(args: argparse.Namespace) -> int:
    golden = load_golden_set(args.golden)
    report = run_retrieval_eval(
        golden,
        corpus_dir=args.corpus,
        mode=args.mode,
        top_k=args.top_k,
        rrf_k=args.rrf_k,
        include_archived=args.include_archived,
        distance_threshold=args.distance_threshold,
        strict_corpus=args.strict_corpus,
    )

    raw_payload = report_to_dict(report)
    comparison: Optional[Dict[str, Any]] = None
    if args.baseline is not None:
        base_path = Path(args.baseline).expanduser().resolve()
        if not base_path.is_file():
            raise FileNotFoundError(f"未找到基线 JSON 文件: {base_path}")
        baseline_data = json.loads(base_path.read_text(encoding="utf-8"))
        comparison = compare_eval_reports(raw_payload, baseline_data)
        raw_payload = report_to_dict(report, comparison=comparison)

    if args.output is not None:
        out_path = Path(args.output).expanduser().resolve()
        _atomic_write_text(out_path, json.dumps(raw_payload, ensure_ascii=False, indent=2) + "\n")

    if args.output_format == "json":
        print(json.dumps(raw_payload, ensure_ascii=False, indent=2))
    else:
        print(format_report_markdown(report, comparison=comparison), end="")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    golden = load_golden_set(args.golden)
    corpus_dir = golden.resolve_corpus_dir(args.corpus)
    corpus_note_ids = None
    corpus_sha = None
    extra_errors: List[str] = []

    if corpus_dir is not None:
        manifest = compute_corpus_manifest(corpus_dir, include_archived=args.include_archived)
        corpus_note_ids = set(manifest.note_ids)
        corpus_sha = manifest.corpus_sha256
        if golden.corpus_sha256 and golden.corpus_sha256 != corpus_sha:
            extra_errors.append(
                f"语料 SHA-256 漂移：golden 声明 {golden.corpus_sha256[:12]}，实际 {corpus_sha[:12]}"
            )

    res = validate_golden_set(
        golden,
        corpus_note_ids=corpus_note_ids,
        strict_types=args.strict_types,
    )
    all_errors = [*res.errors, *extra_errors]
    ok = len(all_errors) == 0

    payload = {
        "ok": ok,
        "golden": str(Path(args.golden).expanduser().resolve()),
        "query_count": len(golden.queries),
        "corpus": str(corpus_dir) if corpus_dir else None,
        "corpus_sha256": corpus_sha,
        "errors": all_errors,
        "warnings": list(res.warnings),
    }
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] Golden Set 校验：{len(golden.queries)} 条查询")
        if corpus_dir:
            print(f"  语料目录: {corpus_dir} (sha256={corpus_sha[:12] if corpus_sha else 'n/a'})")
        for err in all_errors:
            print(f"  ✗ {err}")
        for warn in res.warnings:
            print(f"  ⚠ {warn}")
    return 0 if ok else 1


def _cmd_freeze(args: argparse.Namespace) -> int:
    source_kb: Optional[str] = None
    if args.kb:
        from jfox.global_config import get_global_config_manager

        entry = get_global_config_manager().get_kb_entry(args.kb)
        if entry is None:
            raise ValueError(f"未找到名为 {args.kb!r} 的知识库")
        source_dir = Path(entry.path).expanduser().resolve()
        source_kb = entry.name
    else:
        source_dir = Path(args.source_dir).expanduser().resolve()

    manifest = freeze_kb_snapshot(
        source_dir,
        args.output,
        include_archived=args.include_archived,
        source_kb=source_kb,
        overwrite=args.overwrite,
    )
    payload = {
        "ok": True,
        "output": str(manifest.corpus_dir),
        "source_kb": manifest.source_kb,
        "note_count": manifest.note_count,
        "corpus_sha256": manifest.corpus_sha256,
    }
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"✓ 已冻结快照至 {manifest.corpus_dir}")
        print(f"  笔记数: {manifest.note_count}")
        print(f"  corpus_sha256: {manifest.corpus_sha256}")
    return 0


def _cmd_pool(args: argparse.Namespace) -> int:
    if args.top_k <= 0:
        raise ValueError(f"top_k 必须为正整数，收到 {args.top_k}")
    corpus_dir = Path(args.corpus).expanduser().resolve()
    manifest = compute_corpus_manifest(corpus_dir, include_archived=args.include_archived)
    if manifest.note_count == 0:
        raise ValueError(f"语料目录中未发现任何有效笔记: {corpus_dir}")

    existing_golden = (
        load_golden_set(args.merge_into, allow_unjudged_null=True)
        if args.merge_into is not None
        else None
    )

    if args.queries is not None:
        query_specs = parse_query_list_yaml(args.queries)
    elif existing_golden is not None:
        query_specs = [
            {"id": q.query_id, "query": q.query, "type": q.query_type}
            for q in existing_golden.queries
        ]
    else:
        raise ValueError("pool 命令必须提供 --queries 或 --merge-into 参数")

    needs_semantic = args.mode == "hybrid"
    if needs_semantic:
        from jfox.embedding_backend import format_embed_hint, is_embedding_service_available

        if not is_embedding_service_available():
            raise RuntimeError(
                f"{format_embed_hint('生成双路候选池')}（如仅需关键词候选池，请加 --mode keyword）"
            )

    from jfox.bm25_index import BM25Index
    from jfox.config import ZKConfig
    from jfox.eval.runner import _DisabledVectorStore
    from jfox.mount.filters import load_mounted_note
    from jfox.note_index import NoteIndex
    from jfox.search_engine import SearchMode, create_search_engine_for_kb

    notes = []
    for entry in manifest.files:
        loaded = load_mounted_note(corpus_dir / entry.rel_path)
        if loaded is not None:
            notes.append(loaded)
    notes.sort(key=lambda n: n.id)

    with tempfile.TemporaryDirectory(prefix="jfox_pool_", ignore_cleanup_errors=True) as tmp_dir:
        tmp_root = Path(tmp_dir)
        cfg = ZKConfig(
            base_dir=corpus_dir,
            notes_dir_override=corpus_dir,
            zk_dir_override=tmp_root / ".zk",
            readonly=True,
        )
        cfg.ensure_dirs()
        note_index = NoteIndex(cfg)
        note_index.rebuild()

        bm25 = BM25Index(index_dir=cfg.zk_dir)
        if not bm25.rebuild_from_notes(notes):
            raise RuntimeError("隔离 BM25 索引构建失败")

        vs: Any = None
        try:
            if needs_semantic:
                from jfox.vector_store import VectorStore

                vs = VectorStore(persist_directory=cfg.chroma_dir)
                vs.init()
                indexed_ok = 0
                for note in notes:
                    if vs.add_note(note):
                        indexed_ok += 1
                if indexed_ok != len(notes):
                    raise RuntimeError(
                        f"候选池隔离向量索引构建不完整：{indexed_ok}/{len(notes)} 篇成功"
                        + (f"（{vs.last_dimension_warning}）" if vs.last_dimension_warning else "")
                    )

            engine = create_search_engine_for_kb(
                corpus_dir,
                kb_cfg=cfg,
                vector_store=vs if needs_semantic else _DisabledVectorStore(),
                bm25_index=bm25,
                note_index=note_index,
            )

            sem_fn = (
                (
                    lambda q, k: engine.search(
                        q, top_k=k, mode=SearchMode.SEMANTIC, include_archived=args.include_archived
                    )
                )
                if needs_semantic
                else None
            )
            kw_fn = lambda q, k: engine.search(  # noqa: E731
                q, top_k=k, mode=SearchMode.KEYWORD, include_archived=args.include_archived
            )
            hyb_fn = (
                (
                    lambda q, k: engine.search(
                        q, top_k=k, mode=SearchMode.HYBRID, include_archived=args.include_archived
                    )
                )
                if needs_semantic
                else None
            )

            pools = build_pooling_candidates(
                query_specs,
                semantic_search_fn=sem_fn,
                keyword_search_fn=kw_fn,
                hybrid_search_fn=hyb_fn,
                top_k=args.top_k,
            )
        finally:
            if vs is not None:
                vs.close()

    merged_entries = merge_pooling_into_golden(existing_golden, pools)
    out_path = Path(args.output).expanduser().resolve()
    try:
        rel_corpus_path = corpus_dir.relative_to(out_path.parent).as_posix()
    except ValueError:
        rel_corpus_path = corpus_dir.as_posix()

    draft_yaml = render_pooling_draft_yaml(
        merged_entries,
        corpus_id=args.corpus_id
        or (existing_golden.corpus_id if existing_golden else corpus_dir.name),
        corpus_path=rel_corpus_path,
        corpus_sha256=manifest.corpus_sha256,
    )
    _atomic_write_text(out_path, draft_yaml)

    new_total = sum(len(e["new_candidates"]) for e in merged_entries)
    existing_total = sum(len(e["existing_judgments"]) for e in merged_entries)
    payload = {
        "ok": True,
        "output": str(out_path),
        "queries": len(merged_entries),
        "existing_judgments": existing_total,
        "new_candidates": new_total,
        "corpus_sha256": manifest.corpus_sha256,
    }
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"✓ 已输出候选池标注草稿至 {out_path}")
        print(
            f"  查询数: {len(merged_entries)} | 保留旧标注: {existing_total} | 新增待标候选: {new_total}"
        )
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    norm_argv = _normalize_argv(argv)
    args = parser.parse_args(norm_argv)

    try:
        if args.command == "run":
            return _cmd_run(args)
        if args.command == "validate":
            return _cmd_validate(args)
        if args.command == "freeze":
            return _cmd_freeze(args)
        if args.command == "pool":
            return _cmd_pool(args)
        parser.print_help()
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
