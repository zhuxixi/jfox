"""冻结语料快照清单、用户库导出与候选池（Pooling）生成工具（#452 / Epic #723）。

核心边界：
- 对源知识库绝对只读，绝不写入源目录或触碰源库 .zk/ 索引；
- 扫描与清单哈希严格按 POSIX 相对路径字典序排序，确保 Linux / Windows 跨平台确定性；
- 候选池支持首次生成与增量合并（merge_pooling_into_golden），绝不覆盖已有人工 0/1/2 标注。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .golden import GoldenSet

MANIFEST_FILENAME = "snapshot_manifest.json"


@dataclass(frozen=True)
class CorpusFileEntry:
    """语料清单中的单篇笔记记录。"""

    rel_path: str
    note_id: str
    title: str
    note_type: str
    sha256: str
    archived: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rel_path": self.rel_path,
            "note_id": self.note_id,
            "title": self.title,
            "note_type": self.note_type,
            "sha256": self.sha256,
            "archived": self.archived,
        }


@dataclass(frozen=True)
class CorpusManifest:
    """冻结语料快照的确定性清单与内容哈希。"""

    corpus_dir: Path
    note_count: int
    corpus_sha256: str
    files: Tuple[CorpusFileEntry, ...]
    note_ids: Tuple[str, ...]
    source_kb: Optional[str] = None
    created_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "version": 1,
            "note_count": self.note_count,
            "corpus_sha256": self.corpus_sha256,
            "files": [f.to_dict() for f in self.files],
        }
        if self.source_kb:
            payload["source_kb"] = self.source_kb
        if self.created_at:
            payload["created_at"] = self.created_at
        return payload


@dataclass(frozen=True)
class PoolingCandidate:
    """单条查询候选池中的去重候选笔记。"""

    note_id: str
    title: str
    snippet: str
    sources: Tuple[str, ...]
    semantic_rank: Optional[int] = None
    keyword_rank: Optional[int] = None
    hybrid_rank: Optional[int] = None
    distance: Optional[float] = None


@dataclass(frozen=True)
class QueryPool:
    """单条查询的候选池集合。"""

    query_id: str
    query: str
    query_type: str
    candidates: Tuple[PoolingCandidate, ...]


def _sha256_file(path: Path) -> str:
    """计算文件内容的跨平台 SHA-256（规范化 CRLF -> LF，避免 Windows 检出换行符导致哈希漂移）。"""
    normalized = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(normalized).hexdigest()


def _compute_manifest_digest(entries: Sequence[CorpusFileEntry]) -> str:
    h = hashlib.sha256()
    for entry in entries:
        line = f"{entry.rel_path}\t{entry.note_id}\t{entry.sha256}\n"
        h.update(line.encode("utf-8"))
    return h.hexdigest()


def compute_corpus_manifest(
    corpus_dir: Path,
    *,
    include_archived: bool = False,
) -> CorpusManifest:
    """只读扫描冻结语料目录并计算确定性清单与 corpus_sha256。

    复用 mount.filters 扫描规则（自动忽略 .git / .zk / bookshelf 与无 frontmatter 杂项），
    按规范化 POSIX 相对路径排序，确保跨操作系统完全一致。
    """
    from ..mount.filters import iter_mounted_markdown_files, load_mounted_note

    resolved = Path(corpus_dir).expanduser().resolve()
    if not resolved.is_dir():
        raise FileNotFoundError(f"语料目录不存在: {resolved}")

    scanned = iter_mounted_markdown_files(resolved)
    entries: List[CorpusFileEntry] = []
    seen_ids: Dict[str, str] = {}

    for rel_path, abs_path in sorted(scanned, key=lambda pair: pair[0]):
        note = load_mounted_note(abs_path)
        if note is None:
            continue
        if not include_archived and note.archived:
            continue
        if note.id in seen_ids:
            raise ValueError(
                f"语料目录包含重复 note_id {note.id!r}：{seen_ids[note.id]} 与 {rel_path}"
            )
        seen_ids[note.id] = rel_path
        entries.append(
            CorpusFileEntry(
                rel_path=rel_path,
                note_id=note.id,
                title=note.title,
                note_type=note.type.value,
                sha256=_sha256_file(abs_path),
                archived=bool(note.archived),
            )
        )

    digest = _compute_manifest_digest(entries)
    return CorpusManifest(
        corpus_dir=resolved,
        note_count=len(entries),
        corpus_sha256=digest,
        files=tuple(entries),
        note_ids=tuple(sorted(seen_ids.keys())),
    )


def freeze_kb_snapshot(
    source_dir: Path,
    output_dir: Path,
    *,
    include_archived: bool = False,
    source_kb: Optional[str] = None,
    overwrite: bool = False,
) -> CorpusManifest:
    """将源知识库（或笔记目录）冻结导出到独立快照目录并原子落盘 snapshot_manifest.json。

    对 source_dir 严格只读，绝不修改源文件或 .zk/ 目录。
    """
    src = Path(source_dir).expanduser().resolve()
    dst = Path(output_dir).expanduser().resolve()

    if not src.is_dir():
        raise FileNotFoundError(f"源目录不存在: {src}")
    if dst == src or src in dst.parents or dst in src.parents:
        raise ValueError(f"目标快照目录不得与源目录相同或存在父子包含关系: {dst}")
    if dst.exists() and not dst.is_dir():
        raise NotADirectoryError(f"目标快照路径已存在且不是目录: {dst}")

    non_empty_dst = dst.exists() and any(dst.iterdir())
    if non_empty_dst and not overwrite:
        raise FileExistsError(
            f"目标快照目录非空: {dst}（如需覆盖请显式传入 overwrite=True / --overwrite）"
        )

    # 先完成源目录扫描与合法性校验，通过后再触碰目标目录，避免扫描失败破坏旧快照
    src_manifest = compute_corpus_manifest(src, include_archived=include_archived)

    if non_empty_dst:
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)

    for entry in src_manifest.files:
        src_file = src / entry.rel_path
        dst_file = dst / entry.rel_path
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        # 仅复制文件内容而不复制 Windows 只读文件属性，便于后续 overwrite 清理
        dst_file.write_bytes(src_file.read_bytes())

    created_at = datetime.now(timezone.utc).isoformat()
    frozen_manifest = CorpusManifest(
        corpus_dir=dst,
        note_count=src_manifest.note_count,
        corpus_sha256=src_manifest.corpus_sha256,
        files=src_manifest.files,
        note_ids=src_manifest.note_ids,
        source_kb=source_kb,
        created_at=created_at,
    )

    manifest_path = dst / MANIFEST_FILENAME
    tmp_path = dst / f".{MANIFEST_FILENAME}.tmp.{os.getpid()}"
    try:
        tmp_path.write_text(
            json.dumps(frozen_manifest.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, manifest_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return frozen_manifest


def _extract_title_and_snippet(item: Mapping[str, Any]) -> Tuple[str, str]:
    meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
    title = str(item.get("title") or meta.get("title") or "").strip()
    doc = str(item.get("document") or "").strip()
    first_line = " ".join(doc.split())
    snippet = first_line[:120] + ("..." if len(first_line) > 120 else "")
    return title, snippet


def build_pooling_candidates(
    queries: Sequence[Mapping[str, str]],
    *,
    semantic_search_fn: Optional[Callable[[str, int], Sequence[Mapping[str, Any]]]] = None,
    keyword_search_fn: Optional[Callable[[str, int], Sequence[Mapping[str, Any]]]] = None,
    hybrid_search_fn: Optional[Callable[[str, int], Sequence[Mapping[str, Any]]]] = None,
    top_k: int = 10,
) -> List[QueryPool]:
    """对每条查询合并向量路、关键词路（及可选混合路）top-K，生成去重候选池（纯编排，无磁盘 IO）。"""
    if top_k <= 0:
        raise ValueError(f"top_k 必须为正整数，收到 {top_k}")
    pools: List[QueryPool] = []

    for idx, q_spec in enumerate(queries, start=1):
        q_id = str(q_spec.get("id") or f"q{idx:02d}").strip() or f"q{idx:02d}"
        q_text = str(q_spec.get("query") or "").strip()
        q_type = str(q_spec.get("type") or "rare_term").strip() or "rare_term"
        if not q_text:
            continue

        sem_results = list(semantic_search_fn(q_text, top_k)) if semantic_search_fn else []
        kw_results = list(keyword_search_fn(q_text, top_k)) if keyword_search_fn else []
        hyb_results = list(hybrid_search_fn(q_text, top_k)) if hybrid_search_fn else []

        merged: Dict[str, Dict[str, Any]] = {}

        def _ingest(channel: str, items: Sequence[Mapping[str, Any]], rank_key: str) -> None:
            for rank, item in enumerate(items[:top_k], start=1):
                nid = str(item.get("id") or item.get("note_id") or "").strip()
                if not nid:
                    continue
                title, snippet = _extract_title_and_snippet(item)
                raw_dist = item.get("distance")
                dist = (
                    float(raw_dist)
                    if isinstance(raw_dist, (int, float)) and not isinstance(raw_dist, bool)
                    else None
                )
                slot = merged.setdefault(
                    nid,
                    {
                        "title": title,
                        "snippet": snippet,
                        "sources": [],
                        "semantic_rank": None,
                        "keyword_rank": None,
                        "hybrid_rank": None,
                        "distance": None,
                    },
                )
                if channel not in slot["sources"]:
                    slot["sources"].append(channel)
                if slot[rank_key] is None:
                    slot[rank_key] = rank
                if slot["distance"] is None and dist is not None:
                    slot["distance"] = dist
                if not slot["title"] and title:
                    slot["title"] = title
                if not slot["snippet"] and snippet:
                    slot["snippet"] = snippet

        _ingest("semantic", sem_results, "semantic_rank")
        _ingest("keyword", kw_results, "keyword_rank")
        _ingest("hybrid", hyb_results, "hybrid_rank")

        # 确定性排序：多路共识命中优先，再按最佳排名、语义/关键词/混合排名与 note_id 排序
        def _sort_key(pair: Tuple[str, Dict[str, Any]]) -> Tuple[int, int, int, int, int, str]:
            nid, info = pair
            src_priority = -len(info["sources"])
            s_rank = info["semantic_rank"] if info["semantic_rank"] is not None else 10**6
            k_rank = info["keyword_rank"] if info["keyword_rank"] is not None else 10**6
            h_rank = info["hybrid_rank"] if info["hybrid_rank"] is not None else 10**6
            return (src_priority, min(s_rank, k_rank, h_rank), s_rank, k_rank, h_rank, nid)

        ordered = [
            PoolingCandidate(
                note_id=nid,
                title=info["title"],
                snippet=info["snippet"],
                sources=tuple(info["sources"]),
                semantic_rank=info["semantic_rank"],
                keyword_rank=info["keyword_rank"],
                hybrid_rank=info["hybrid_rank"],
                distance=info["distance"],
            )
            for nid, info in sorted(merged.items(), key=_sort_key)
        ]

        pools.append(
            QueryPool(
                query_id=q_id,
                query=q_text,
                query_type=q_type,
                candidates=tuple(ordered),
            )
        )

    return pools


def _allocate_query_id(used_ids: set[str], preferred: str) -> str:
    """为新增查询分配不与既有条目冲突的唯一 query_id。"""
    if preferred and preferred not in used_ids:
        used_ids.add(preferred)
        return preferred
    n = 1
    while True:
        cand = f"q{n:02d}"
        if cand not in used_ids:
            used_ids.add(cand)
            return cand
        n += 1


def merge_pooling_into_golden(
    existing: Optional[GoldenSet],
    pools: Sequence[QueryPool],
) -> List[Dict[str, Any]]:
    """将新候选池增量合入既有 golden set，严格保留全部已有 0/1/2 标注，仅追加未标注候选（纯函数）。

    匹配策略：优先按规范化查询文本（casefold）对齐既有查询，避免新查询文件自动生成的
    q01/q02 编号覆盖或错绑无关旧查询的标注；新增查询遇 ID 冲突时自动分配唯一新 ID。
    """
    existing_by_text = (
        {q.query.casefold(): q for q in existing.queries} if existing is not None else {}
    )
    used_ids: set[str] = {q.query_id for q in existing.queries} if existing is not None else set()

    merged_entries: List[Dict[str, Any]] = []
    handled_existing_ids: set[str] = set()

    for pool in pools:
        matched = existing_by_text.get(pool.query.casefold())
        existing_judgments: Dict[str, int] = {}
        if matched is not None:
            handled_existing_ids.add(matched.query_id)
            effective_id = matched.query_id
            effective_type = matched.query_type
            existing_judgments = dict(matched.judgments)
        else:
            effective_id = _allocate_query_id(used_ids, pool.query_id)
            effective_type = pool.query_type

        new_candidates = [
            cand for cand in pool.candidates if cand.note_id not in existing_judgments
        ]
        merged_entries.append(
            {
                "id": effective_id,
                "query": pool.query,
                "type": effective_type,
                "existing_judgments": existing_judgments,
                "new_candidates": new_candidates,
            }
        )

    if existing is not None:
        for q in existing.queries:
            if q.query_id not in handled_existing_ids:
                merged_entries.append(
                    {
                        "id": q.query_id,
                        "query": q.query,
                        "type": q.query_type,
                        "existing_judgments": dict(q.judgments),
                        "new_candidates": [],
                    }
                )

    return merged_entries


def _yaml_quote(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def render_pooling_draft_yaml(
    merged_entries: Sequence[Mapping[str, Any]],
    *,
    corpus_id: Optional[str] = None,
    corpus_path: Optional[str] = None,
    corpus_sha256: Optional[str] = None,
) -> str:
    """渲染带标题与来源注释的人工标注 YAML 草稿（纯函数）。

    - 已有标注原样输出整数 0/1/2；
    - 新增候选输出 `null` 占位并在行尾附带 `[来源] 标题` 注释，人工改为 0/1/2 后即可运行评测。
    """
    lines: List[str] = [
        "# JFox 检索评测 Golden Set 标注草稿（#452）",
        "# 请将 null 替换为相关性等级：2=高度相关，1=部分相关，0=不相关（no_answer 查询仅允许 0）",
        "version: 1",
    ]
    if corpus_id or corpus_path or corpus_sha256:
        lines.append("corpus:")
        if corpus_id:
            lines.append(f"  id: {_yaml_quote(corpus_id)}")
        if corpus_path:
            lines.append(f"  path: {_yaml_quote(corpus_path)}")
        if corpus_sha256:
            lines.append(f"  sha256: {_yaml_quote(corpus_sha256)}")

    lines.append("queries:")
    for entry in merged_entries:
        q_id = str(entry["id"])
        q_text = str(entry["query"])
        q_type = str(entry["type"])
        existing_judgments: Mapping[str, int] = entry.get("existing_judgments") or {}
        new_candidates: Sequence[PoolingCandidate] = entry.get("new_candidates") or ()

        lines.append(f"  - id: {_yaml_quote(q_id)}")
        lines.append(f"    query: {_yaml_quote(q_text)}")
        lines.append(f"    type: {_yaml_quote(q_type)}")
        if not existing_judgments and not new_candidates:
            lines.append("    judgments: {}")
            continue
        lines.append("    judgments:")
        for nid, grade in existing_judgments.items():
            lines.append(f"      {_yaml_quote(str(nid))}: {int(grade)}")
        for cand in new_candidates:
            src_tag = "+".join(cand.sources) if cand.sources else "pool"
            title_clean = " ".join(cand.title.split()) or "(untitled)"
            dist_part = f" dist={cand.distance:.3f}" if cand.distance is not None else ""
            lines.append(
                f"      {_yaml_quote(cand.note_id)}: null  # [{src_tag}{dist_part}] {title_clean}"
            )

    return "\n".join(lines) + "\n"
