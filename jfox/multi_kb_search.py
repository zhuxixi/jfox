"""跨知识库检索编排与纯函数融合模块（#534）。

核心职责：
1. 纯函数 parse_kb_spec()：解析 --kb / --all-kb / JFOX_KB / search.default_scope，
   执行互斥与存在性 fail-fast 校验，产出有序、去重的目标知识库列表。
2. 纯函数 fuse_multi_kb_results()：按各库内部排名做 RRF 融合，
   使用 (kb, id) 复合键防止跨库时间戳 ID 碰撞，输出稳定排序结果。
3. 编排函数 execute_multi_kb_search()：按依赖注入的 kb_searcher 逐库检索，
   聚合单库告警与失败信息，实现部分失败容错与全失败报错。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from .search_engine import SearchMode

logger = logging.getLogger(__name__)

# (results, embed_warning, dimension_warning)
KBSearchResult = Tuple[List[Dict[str, Any]], Optional[str], Optional[str]]
KBSearcherFn = Callable[[str, int], KBSearchResult]


def _split_and_dedupe_kb_tokens(raw_values: Sequence[str]) -> List[str]:
    """拆分逗号分隔的库名列表，去空白并保序去重。"""
    result: List[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        if not isinstance(raw, str):
            continue
        for token in raw.split(","):
            name = token.strip()
            if name and name not in seen:
                seen.add(name)
                result.append(name)
    return result


def parse_kb_spec(
    *,
    kb_options: Optional[Sequence[str]],
    all_kb: bool,
    env_kb: Optional[str],
    default_scope: Union[str, Sequence[str]],
    default_kb: str,
    entries: Mapping[str, Any],
) -> List[str]:
    """解析最终目标知识库列表（纯函数，无 IO）。

    优先级：--kb / --all-kb > JFOX_KB > search.default_scope > default_kb。
    """
    has_kb_opt = bool(kb_options)
    if has_kb_opt and all_kb:
        raise ValueError("--kb and --all-kb cannot be used together")

    def _validate_exists(names: List[str], *, context: str = "") -> List[str]:
        missing = [name for name in names if name not in entries]
        if missing:
            prefix = f"{context}: " if context else ""
            raise ValueError(f"{prefix}Knowledge base(s) not found: {', '.join(missing)}")
        return names

    def _searchable_kbs() -> List[str]:
        return [name for name, entry in entries.items() if getattr(entry, "searchable", True)]

    # 1. 显式 --kb
    if has_kb_opt:
        assert kb_options is not None
        names = _split_and_dedupe_kb_tokens(kb_options)
        if not names:
            raise ValueError("No valid knowledge base specified")
        return _validate_exists(names)

    # 2. 显式 --all-kb
    if all_kb:
        names = _searchable_kbs()
        if not names:
            raise ValueError("No searchable knowledge bases configured")
        return names

    # 3. 环境变量 JFOX_KB（支持逗号分隔多库）
    if env_kb is not None and env_kb.strip():
        names = _split_and_dedupe_kb_tokens([env_kb])
        if not names:
            raise ValueError("No valid knowledge base specified in JFOX_KB")
        return _validate_exists(names, context="JFOX_KB")

    # 4. 全局配置 search.default_scope
    if isinstance(default_scope, str):
        scope_norm = default_scope.strip().lower()
        if scope_norm == "all":
            names = _searchable_kbs()
            if names:
                return names
            return [default_kb]
        return [default_kb]

    if isinstance(default_scope, (list, tuple)):
        names = _split_and_dedupe_kb_tokens([str(x) for x in default_scope])
        if names:
            return _validate_exists(names, context="search.default_scope")

    return [default_kb]


def fuse_multi_kb_results(
    per_kb_results: Sequence[Tuple[str, Sequence[Dict[str, Any]]]],
    *,
    top_k: int,
    rrf_k: int = 60,
) -> List[Dict[str, Any]]:
    """按库内排名执行跨库 RRF 融合，使用 (kb, id) 复合键避免 ID 碰撞（纯函数）。

    排序规则：(-fused_score, kb_order, best_rank, note_id)，确定性无抖动。
    """
    if top_k <= 0:
        return []

    fused_scores: Dict[Tuple[str, str], float] = {}
    records: Dict[Tuple[str, str], Tuple[int, int, Dict[str, Any]]] = {}

    for kb_order, (kb_name, items) in enumerate(per_kb_results):
        for rank, raw_item in enumerate(items, start=1):
            note_id = raw_item.get("id") or raw_item.get("note_id")
            if not note_id:
                continue
            note_id_str = str(note_id)
            key = (kb_name, note_id_str)
            fused_scores[key] = fused_scores.get(key, 0.0) + 1.0 / (rrf_k + rank)

            if key not in records:
                copied = dict(raw_item)
                if "metadata" in copied and isinstance(copied["metadata"], dict):
                    copied["metadata"] = dict(copied["metadata"])
                copied["id"] = note_id_str
                copied["kb"] = kb_name
                if "score" in raw_item:
                    copied["kb_score"] = raw_item["score"]
                copied["kb_rank"] = rank
                records[key] = (kb_order, rank, copied)

    ordered_keys = sorted(
        fused_scores.keys(),
        key=lambda k: (-fused_scores[k], records[k][0], records[k][1], k[1]),
    )

    merged: List[Dict[str, Any]] = []
    for key in ordered_keys[:top_k]:
        item = records[key][2]
        item["score"] = fused_scores[key]
        merged.append(item)
    return merged


@dataclass
class MultiKBSearchOutcome:
    """跨库检索聚合结果（供 CLI 渲染与结构化输出）。"""

    results: List[Dict[str, Any]]
    kbs: List[str]
    embed_warnings: Dict[str, str] = field(default_factory=dict)
    dimension_warnings: Dict[str, str] = field(default_factory=dict)
    kb_errors: Dict[str, str] = field(default_factory=dict)
    per_kb_counts: Dict[str, int] = field(default_factory=dict)


def execute_multi_kb_search(
    kbs: Sequence[str],
    *,
    top_k: int,
    kb_searcher: KBSearcherFn,
    rrf_k: int = 60,
) -> MultiKBSearchOutcome:
    """编排多库检索、收集告警与容错降级，并执行 RRF 融合。

    - 每库过采样 max(top_k * 2, 10) 条，防止某库被归档/过滤后融合池过浅。
    - 单库异常计入 kb_errors 不中断其余健康库；全部目标库均失败时抛出 RuntimeError。
    """
    kb_list = list(kbs)
    if not kb_list:
        raise ValueError("No target knowledge bases provided")

    per_kb_top_k = max(top_k * 2, 10)
    per_kb_results: List[Tuple[str, List[Dict[str, Any]]]] = []
    embed_warnings: Dict[str, str] = {}
    dimension_warnings: Dict[str, str] = {}
    kb_errors: Dict[str, str] = {}
    per_kb_counts: Dict[str, int] = {}

    for kb_name in kb_list:
        try:
            items, embed_warn, dim_warn = kb_searcher(kb_name, per_kb_top_k)
        except Exception as exc:  # noqa: BLE001 - 单库失败不应打断其余健康库
            logger.warning("Multi-KB search failed for '%s': %s", kb_name, exc)
            kb_errors[kb_name] = str(exc)
            continue

        per_kb_results.append((kb_name, items))
        per_kb_counts[kb_name] = len(items)
        if embed_warn:
            embed_warnings[kb_name] = embed_warn
        if dim_warn:
            dimension_warnings[kb_name] = dim_warn

    if len(kb_errors) == len(kb_list):
        details = "; ".join(f"{name}: {err}" for name, err in kb_errors.items())
        raise RuntimeError(f"All target knowledge bases failed to search: {details}")

    fused = fuse_multi_kb_results(per_kb_results, top_k=top_k, rrf_k=rrf_k)
    return MultiKBSearchOutcome(
        results=fused,
        kbs=kb_list,
        embed_warnings=embed_warnings,
        dimension_warnings=dimension_warnings,
        kb_errors=kb_errors,
        per_kb_counts=per_kb_counts,
    )


def make_kb_searcher(
    *,
    kb_paths: Mapping[str, Path],
    query: str,
    mode: SearchMode,
    note_type: Optional[str],
    tags: Optional[List[str]],
    include_archived: bool,
    kb_configs: Optional[Mapping[str, Any]] = None,
    include_deprecated: bool = False,
    subtype: Optional[str] = None,
    status: Optional[str] = None,
) -> KBSearcherFn:
    """构造生产环境的单库检索回调：daemon 存活时优先走远程多库常驻引擎，失败回退按库本地引擎。"""
    from .search_engine import _probe_daemon_alive, create_search_engine_for_kb
    from .search_remote import RemoteSearchEngine, should_use_daemon_search

    in_daemon = bool(os.environ.get("JFOX_DAEMON_PROCESS"))
    forced_local = bool(os.environ.get("JFOX_SEARCH_LOCAL"))
    # 一次跨库请求只做一次 200ms 健康探测，避免 N 库重复探测
    use_daemon = should_use_daemon_search(
        in_daemon=in_daemon,
        forced_local=forced_local,
        daemon_alive=False if (in_daemon or forced_local) else _probe_daemon_alive(),
    )

    def _search_one(kb_name: str, per_kb_top_k: int) -> KBSearchResult:
        kb_path = kb_paths.get(kb_name)
        kb_cfg = kb_configs.get(kb_name) if kb_configs is not None else None
        if kb_path is None and kb_cfg is None:
            raise ValueError(f"Knowledge base path not found for '{kb_name}'")
        effective_path = kb_cfg.base_dir if kb_cfg is not None else kb_path

        if use_daemon:
            engine: Any = RemoteSearchEngine(kb=kb_name, kb_path=effective_path, kb_cfg=kb_cfg)
        else:
            engine = create_search_engine_for_kb(effective_path, kb_cfg=kb_cfg)

        search_kwargs: Dict[str, Any] = {
            "top_k": per_kb_top_k,
            "mode": mode,
            "note_type": note_type,
            "tags": tags,
            "include_archived": include_archived,
        }
        if include_deprecated or subtype is not None or status is not None:
            search_kwargs["include_deprecated"] = include_deprecated
            search_kwargs["subtype"] = subtype
            search_kwargs["status"] = status
        items = engine.search(query, **search_kwargs)
        return (
            items,
            getattr(engine, "last_embed_warning", None),
            getattr(engine, "last_dimension_warning", None),
        )

    return _search_one
