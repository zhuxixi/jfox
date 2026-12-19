"""只读悬空 wiki-link 检测与分型报告（#573）。

完全复用 jfox 既有的排除区域、目标拆分与链接解析原语，保证报告口径与
add / edit / rebuild --backlinks 100% 一致，绝不修改任何笔记文件。
"""

import difflib
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .config import config
from .models import NoteType
from .note_index import (
    _WIKI_LINK_RE,
    NoteMeta,
    _read_body_after_frontmatter,
    _strip_wiki_link_exclusions,
    get_note_index,
    split_wiki_target,
)

# 悬空目标分型常量
CATEGORY_HASH_TRUNCATION = "hash_truncation"
CATEGORY_ELLIPSIS_TRUNCATION = "ellipsis_truncation"
CATEGORY_SLUG_DRIFT = "slug_drift"
CATEGORY_TYPO_OR_PUNCTUATION = "typo_or_punctuation"
CATEGORY_MISSING = "missing"

# 报告中明确自述的跳过区域与解析规则（与 note_index / cli 保持同步）
EXCLUDED_REGIONS: Tuple[str, ...] = (
    "fenced_code_block",
    "html_comment",
    "inline_code",
)
RESOLUTION_RULES_DESC = "exact_id -> exact_title -> unique_substring(len>=3)"

# 分型阈值：保守控制以防短词误报修复建议
_MIN_ELLIPSIS_PREFIX_LEN = 3
_MIN_COMPACT_KEY_LEN = 3
_MIN_FUZZY_KEY_LEN = 4
_FUZZY_MIN_RATIO = 0.84
_FUZZY_MIN_MARGIN = 0.05

_SLUG_SEP_RE = re.compile(r"[-_\s]+")
# 去除空白及中英文常见标点符号（保留字母、数字、汉字等文字字符）
_PUNCT_OR_SPACE_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def normalize_slug_key(text: str) -> str:
    """将 - / _ 统一为空格并做 NFKC + casefold 归一化，用于检测 slug 漂移。"""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return _SLUG_SEP_RE.sub(" ", normalized).strip()


def normalize_compact_key(text: str) -> str:
    """移除全部空白与标点并做 NFKC + casefold 归一化，用于标点差异与近似比对。"""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return _PUNCT_OR_SPACE_RE.sub("", normalized)


def _pick_unique_meta(metas: Iterable[NoteMeta]) -> Optional[NoteMeta]:
    """从候选笔记中选出唯一无歧义目标（优先未归档；仍有多个则返回 None 防误修）。"""
    by_id: Dict[str, NoteMeta] = {}
    for m in metas:
        by_id.setdefault(m.id, m)
    unique = list(by_id.values())
    if not unique:
        return None
    if len(unique) == 1:
        return unique[0]
    active = [m for m in unique if not getattr(m, "archived", False)]
    if len(active) == 1:
        return active[0]
    return None


@dataclass
class DanglingTarget:
    """聚合后的单个悬空链接目标及其分型结果。"""

    target: str
    count: int
    referencing_ids: List[str]
    category: str
    suggested_target: Optional[str] = None
    suggested_target_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "target": self.target,
            "count": self.count,
            "referencing_ids": list(self.referencing_ids),
            "category": self.category,
            "suggested_target": self.suggested_target,
            "suggested_target_id": self.suggested_target_id,
        }


@dataclass
class FixSuggestion:
    """单篇笔记内可机械修复的悬空链接建议（只读，不修改文件）。"""

    source_id: str
    source_title: str
    current_link: str
    suggested_target: str
    suggested_target_id: str
    category: str
    occurrences: int = 1

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_id": self.source_id,
            "source_title": self.source_title,
            "current_link": self.current_link,
            "suggested_target": self.suggested_target,
            "suggested_target_id": self.suggested_target_id,
            "category": self.category,
            "occurrences": self.occurrences,
        }


@dataclass
class LinkCheckReport:
    """悬空 wiki-link 检查报告。"""

    scope: Dict[str, Any]
    total_references: int
    resolved_references: int
    dangling_targets_count: int
    dangling_references_count: int
    by_category: Dict[str, int]
    dangling_targets: List[DanglingTarget] = field(default_factory=list)
    suggestions: List[FixSuggestion] = field(default_factory=list)

    def to_dict(self, *, include_suggestions: bool = False) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "scope": dict(self.scope),
            "total_references": self.total_references,
            "resolved_references": self.resolved_references,
            "dangling_targets_count": self.dangling_targets_count,
            "dangling_references_count": self.dangling_references_count,
            "by_category": dict(self.by_category),
            "dangling_targets": [item.to_dict() for item in self.dangling_targets],
        }
        if include_suggestions:
            payload["suggestions"] = [item.to_dict() for item in self.suggestions]
        return payload


class _TargetClassifier:
    """基于归一化标题索引的悬空目标分型器（纯内存只读）。"""

    def __init__(self, metas: List[NoteMeta]) -> None:
        self._metas = metas
        self._slug_index: Dict[str, List[NoteMeta]] = {}
        self._compact_index: Dict[str, List[NoteMeta]] = {}
        self._title_lower_pairs: List[Tuple[str, NoteMeta]] = []
        self._compact_pairs: List[Tuple[str, NoteMeta]] = []

        for meta in metas:
            title = meta.title or ""
            if not title:
                continue
            self._title_lower_pairs.append((unicodedata.normalize("NFKC", title).casefold(), meta))

            s_key = normalize_slug_key(title)
            if s_key:
                self._slug_index.setdefault(s_key, []).append(meta)

            c_key = normalize_compact_key(title)
            if c_key:
                self._compact_index.setdefault(c_key, []).append(meta)
                self._compact_pairs.append((c_key, meta))

    def _unique_prefix_match(self, prefix: str) -> Tuple[int, Optional[NoteMeta]]:
        """按大小写不敏感前缀匹配现有标题，返回 (命中条数, 唯一目标或 None)。"""
        needle = unicodedata.normalize("NFKC", prefix).casefold()
        hits = [
            meta for title_lower, meta in self._title_lower_pairs if title_lower.startswith(needle)
        ]
        return len(hits), _pick_unique_meta(hits)

    def _match_slug(self, text: str) -> Optional[NoteMeta]:
        key = normalize_slug_key(text)
        if not key:
            return None
        return _pick_unique_meta(self._slug_index.get(key, ()))

    def _match_compact(self, text: str) -> Optional[NoteMeta]:
        key = normalize_compact_key(text)
        if len(key) < _MIN_COMPACT_KEY_LEN:
            return None
        return _pick_unique_meta(self._compact_index.get(key, ()))

    def _match_fuzzy(self, text: str) -> Optional[NoteMeta]:
        key = normalize_compact_key(text)
        key_len = len(key)
        if key_len < _MIN_FUZZY_KEY_LEN:
            return None

        best_score = 0.0
        second_score = 0.0
        best_meta: Optional[NoteMeta] = None

        for cand_key, meta in self._compact_pairs:
            cand_len = len(cand_key)
            if cand_len < _MIN_FUZZY_KEY_LEN:
                continue
            # 长度比上界剪枝：SequenceMatcher.ratio() <= 2*min/(a+b)
            max_possible = (2.0 * min(key_len, cand_len)) / (key_len + cand_len)
            if max_possible < _FUZZY_MIN_RATIO:
                continue

            score = difflib.SequenceMatcher(None, key, cand_key).ratio()
            if score > best_score:
                if best_meta is None or meta.id != best_meta.id:
                    second_score = best_score
                best_score = score
                best_meta = meta
            elif score > second_score and (best_meta is None or meta.id != best_meta.id):
                second_score = score

        if best_meta is None or best_score < _FUZZY_MIN_RATIO:
            return None
        if second_score > 0.0 and (best_score - second_score) < _FUZZY_MIN_MARGIN:
            return None
        return best_meta

    def classify(self, target: str) -> Tuple[str, Optional[NoteMeta]]:
        """返回 (category, suggested_meta_or_none)。"""
        # 1. # 截断 / 含 # 锚点型（#458 关联）
        if "#" in target:
            prefix = target.split("#", 1)[0].strip()
            candidate: Optional[NoteMeta] = None
            if prefix:
                candidate = self._match_slug(prefix) or self._match_compact(prefix)
            if candidate is None:
                candidate = self._match_compact(target)
            if candidate is None and len(target.strip()) >= _MIN_ELLIPSIS_PREFIX_LEN:
                _n, candidate = self._unique_prefix_match(target.strip())
            return CATEGORY_HASH_TRUNCATION, candidate

        # 2. 省略号截断型（末尾为 … 或 ...）
        ellipsis_prefix: Optional[str] = None
        stripped = target.strip()
        if stripped.endswith("…"):
            ellipsis_prefix = stripped[:-1].strip()
        elif stripped.endswith("..."):
            ellipsis_prefix = stripped[:-3].strip()
        if ellipsis_prefix and len(ellipsis_prefix) >= _MIN_ELLIPSIS_PREFIX_LEN:
            hit_count, unique_hit = self._unique_prefix_match(ellipsis_prefix)
            if hit_count > 0:
                return CATEGORY_ELLIPSIS_TRUNCATION, unique_hit

        # 3. slug 漂移型（- / _ 归一化为空格后唯一精确命中）
        if "-" in target or "_" in target:
            slug_hit = self._match_slug(target)
            if slug_hit is not None:
                return CATEGORY_SLUG_DRIFT, slug_hit

        # 4. 错别字 / 标点差异型（先去标点空白精确唯一命中，再做高阈值近似比对）
        compact_hit = self._match_compact(target)
        if compact_hit is not None:
            return CATEGORY_TYPO_OR_PUNCTUATION, compact_hit

        fuzzy_hit = self._match_fuzzy(target)
        if fuzzy_hit is not None:
            return CATEGORY_TYPO_OR_PUNCTUATION, fuzzy_hit

        # 5. 缺失 / 未创建意图 / 历史残留
        return CATEGORY_MISSING, None


def _count_disk_notes() -> int:
    """统计当前 KB 磁盘 notes/<type>/*.md 文件总数（不含 bookshelf 等非索引目录）。"""
    total = 0
    for note_type in NoteType:
        dir_path = config.notes_dir / note_type.value
        if dir_path.exists():
            try:
                total += sum(1 for p in dir_path.glob("*.md") if p.is_file())
            except OSError:
                continue
    return total


def scan_dangling_links(
    *,
    resolver: Optional[Callable[..., Optional[str]]] = None,
) -> LinkCheckReport:
    """按 jfox 权威口径扫描当前 KB 所有索引笔记的悬空 wiki-link（纯只读）。

    Args:
        resolver: 可选目标解析函数（默认复用 jfox.cli.resolve_link_target），便于单元测试注入。

    Returns:
        LinkCheckReport
    """
    if resolver is None:
        from .cli import resolve_link_target

        resolver = resolve_link_target

    idx = get_note_index()
    metas = idx.get_all_meta()
    meta_by_id: Dict[str, NoteMeta] = {m.id: m for m in metas}
    disk_notes_total = _count_disk_notes()

    total_refs = 0
    resolved_refs = 0
    dangling_refs_count = 0

    # target_text -> {"count": int, "referencing_ids": List[str], "seen_sources": set}
    grouped: Dict[str, Dict[str, Any]] = {}
    # (source_id, raw_inner, target_text) -> {"source_title": str, "occurrences": int}
    raw_occurrences: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    ambiguities_sink: List[str] = []

    for meta in sorted(metas, key=lambda m: m.id):
        body = _read_body_after_frontmatter(Path(meta.filepath))
        if not body:
            continue
        cleaned = _strip_wiki_link_exclusions(body)
        for match in _WIKI_LINK_RE.finditer(cleaned):
            raw_inner = match.group(1).strip()
            if not raw_inner:
                continue
            candidates = split_wiki_target(raw_inner)
            if not candidates or not candidates[0]:
                continue

            target_id = resolver(candidates, ambiguities=ambiguities_sink)
            # 自链过滤（与 resolve_wiki_links / #511 口径一致）
            if target_id == meta.id:
                continue

            total_refs += 1
            if target_id is not None and target_id in meta_by_id:
                resolved_refs += 1
                continue

            target_text = candidates[0]
            dangling_refs_count += 1
            entry = grouped.setdefault(
                target_text,
                {"count": 0, "referencing_ids": [], "seen_sources": set()},
            )
            entry["count"] += 1
            if meta.id not in entry["seen_sources"]:
                entry["seen_sources"].add(meta.id)
                entry["referencing_ids"].append(meta.id)

            occ_key = (meta.id, raw_inner, target_text)
            occ = raw_occurrences.get(occ_key)
            if occ is None:
                raw_occurrences[occ_key] = {"source_title": meta.title, "occurrences": 1}
            else:
                occ["occurrences"] += 1

    classifier = _TargetClassifier(metas)
    dangling_targets: List[DanglingTarget] = []
    by_category: Dict[str, int] = {}
    classified_map: Dict[str, Tuple[str, Optional[NoteMeta]]] = {}

    for target_text, info in grouped.items():
        category, suggested_meta = classifier.classify(target_text)
        classified_map[target_text] = (category, suggested_meta)
        by_category[category] = by_category.get(category, 0) + 1
        dangling_targets.append(
            DanglingTarget(
                target=target_text,
                count=info["count"],
                referencing_ids=info["referencing_ids"],
                category=category,
                suggested_target=suggested_meta.title if suggested_meta else None,
                suggested_target_id=suggested_meta.id if suggested_meta else None,
            )
        )

    # 按引用处数降序、目标原文升序稳定排序
    dangling_targets.sort(key=lambda item: (-item.count, item.target.casefold(), item.target))

    # 汇总可机械修复建议（只覆盖有唯一建议目标的引用处）
    suggestions: List[FixSuggestion] = []
    for (source_id, raw_inner, target_text), occ in sorted(raw_occurrences.items()):
        category, suggested_meta = classified_map[target_text]
        if suggested_meta is None:
            continue
        suggestions.append(
            FixSuggestion(
                source_id=source_id,
                source_title=occ["source_title"],
                current_link=f"[[{raw_inner}]]",
                suggested_target=suggested_meta.title,
                suggested_target_id=suggested_meta.id,
                category=category,
                occurrences=occ["occurrences"],
            )
        )

    scope = {
        "note_source": "note_index",
        "notes_scanned": len(metas),
        "disk_notes_total": disk_notes_total,
        "exclusions": list(EXCLUDED_REGIONS),
        "resolution_rules": RESOLUTION_RULES_DESC,
        "self_links_filtered": True,
    }

    return LinkCheckReport(
        scope=scope,
        total_references=total_refs,
        resolved_references=resolved_refs,
        dangling_targets_count=len(dangling_targets),
        dangling_references_count=dangling_refs_count,
        by_category=by_category,
        dangling_targets=dangling_targets,
        suggestions=suggestions,
    )
