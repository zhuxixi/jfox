"""轻量级元数据索引，只解析 frontmatter 不读正文"""

import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

import yaml

from .config import ZKConfig
from .models import (
    Note,
    NoteType,
    PermanentStatus,
    _to_bool,
    _to_date_str,
    _to_opt_str,
)

logger = logging.getLogger(__name__)

# 维基链接正则：匹配 [[标题]] 语法（非贪婪，不支持跨行）
_WIKI_LINK_RE = re.compile(r"\[\[(.*?)\]\]")

# 单次遍历剔除：alternation 顺序即优先级（fenced > HTML 注释 > inline code），
# 保证 `<!-- -->` 这类「反引号包注释」在首个反引号处被 inline 分支原子吃掉，
# 不产生相邻空反引号对。禁止拆回多次顺序 re.sub——顺序剔除会让已删除区域
# 造出新结构（#548：注释删除→空反引号对→inline 跨界吞链接）。
# 注意：当前三分支在同一扫描位置互斥（fenced 的 ``` 处 inline 必不匹配、HTML 以 `<` 起始），
# 故今日顺序不改变输出；声明的顺序是防御性文档，约束未来可能在同一位置竞争的分支（如四反引号 fence 变体）。
_EXCLUSION_RE = re.compile(
    r"```[\s\S]*?```"  # fenced code block
    r"|<!--[\s\S]*?-->"  # HTML 注释
    r"|`[^`]+`",  # inline code（反引号 span）
)


# wiki-link 模糊子串兜底的最小有效长度（去首尾空白后按字符计，#576）
MIN_FUZZY_SUBSTRING_LENGTH = 3

# 同名标题解析优先级（数值越小优先级越高，#470）：
# permanent > structure > literature > fleeting > session > candidate
_TITLE_TYPE_PRIORITY: Dict[NoteType, int] = {
    NoteType.PERMANENT: 0,
    NoteType.STRUCTURE: 1,
    NoteType.LITERATURE: 2,
    NoteType.FLEETING: 3,
    NoteType.SESSION: 4,
    NoteType.CANDIDATE: 5,
}


def title_priority_key(note_or_meta: object) -> Tuple[int, int, str]:
    """同名标题选优比较键（越大越优先）：活跃 > 过时 > 归档 > 类型优先级 > 较新 ID（#470/#736）。

    同时兼容 Note 与 NoteMeta（两者均含 archived / type / status / id 属性）。
    """
    archived = bool(getattr(note_or_meta, "archived", False))
    note_type = getattr(note_or_meta, "type", None)
    note_status = getattr(note_or_meta, "status", None)
    note_id = str(getattr(note_or_meta, "id", ""))
    is_deprecated = (
        note_type == NoteType.PERMANENT and note_status == PermanentStatus.DEPRECATED.value
    )
    active_score = 0 if archived else (1 if is_deprecated else 2)
    type_score = -_TITLE_TYPE_PRIORITY.get(note_type, 99)
    return (active_score, type_score, note_id)


def select_preferred_title_meta(metas: Iterable["NoteMeta"]) -> Optional["NoteMeta"]:
    """从同名候选中按确定性优先级选出首选条目；空集合返回 None（#470）。"""
    return max(metas, key=title_priority_key, default=None)


def match_unique_substring_target(
    query: str,
    items: Iterable[Tuple[str, str]],
    *,
    min_length: int = MIN_FUZZY_SUBSTRING_LENGTH,
) -> Optional[str]:
    """在候选 (note_id, title) 集合中执行带守卫的唯一子串匹配（#576）。

    规则：
    1. 去除首尾空白并 casefold 后，长度小于 ``min_length`` 的过短子串直接拒配；
    2. 命中 2 个及以上不同 ``note_id`` 时视为歧义，拒配返回 ``None``；
    3. 仅当恰好命中 1 个 ``note_id`` 时返回它，避免随索引遍历顺序静默指向无关笔记。
    """
    needle = query.strip().casefold()
    if len(needle) < min_length:
        return None

    matched_id: Optional[str] = None
    for note_id, title in items:
        if needle in title.casefold():
            if matched_id is None:
                matched_id = note_id
            elif matched_id != note_id:
                return None
    return matched_id


def split_wiki_target(link_text: str) -> List[str]:
    """把一个 wiki-link 的目标拆成按优先级排列的候选。

    含 `#` 时返回 [完整原文, 前缀]；无 `#` 时返回 [原文]。
    alias（`|` 左侧）在此剥离。空前缀不产生空候选。

    候选顺序即解析优先级：完整原文优先（覆盖「标题本身含 #」），
    `#` 前缀次之（保留既有锚点语义）。见 issue #458 设计文档
    「核心契约变更」——注意本函数**不做截断**，截断语义由调用方按候选顺序实现。
    """
    raw = link_text.split("|", 1)[0].strip()
    if "#" in raw:
        prefix = raw.split("#", 1)[0].strip()
        if prefix and prefix != raw:
            return [raw, prefix]
    return [raw]


def extract_wiki_link_targets(text: str) -> List[List[str]]:
    """提取每个 wiki-link 的候选目标列表（顺序即优先级，候选语义见 split_wiki_target）。

    不做剔除（fenced code block / HTML 注释 / inline code），调用方自行预处理。
    """
    return [split_wiki_target(m.group(1).strip()) for m in _WIKI_LINK_RE.finditer(text)]


def _strip_wiki_link_exclusions(text: str) -> str:
    """移除不应参与 wiki-link 匹配的 Markdown 区域（fenced code block、HTML 注释、inline code）。

    单次遍历（见 _EXCLUSION_RE 注释）；轻量级处理，不保证解析所有 Markdown 边界情况。
    """
    return _EXCLUSION_RE.sub("", text)


def _strip_matching_h1(body: str, title: str) -> str:
    """剥离 Note.to_markdown() 生成的首行 `# <title>`，保证磁盘读取与 note.content 口径一致（#287）。"""
    stripped = body.lstrip("\r\n")
    expected_h1 = f"# {title}"
    first_nl = stripped.find("\n")
    first_line = stripped if first_nl == -1 else stripped[:first_nl]
    if first_line.rstrip("\r") == expected_h1:
        return "" if first_nl == -1 else stripped[first_nl + 1 :]
    return body


def _extract_body_ref_targets(body: str) -> Set[str]:
    """从笔记正文提取去重、casefold 后的全部 wiki-link 候选目标集合（#287）。

    口径与原 find_notes_referencing_title 一致：先剔除 fenced code block / HTML 注释 /
    inline code，再展开别名（|）与锚点（#）候选，含 # 的标题同时保留完整原文与 # 前缀。
    """
    if not body:
        return set()
    cleaned = _strip_wiki_link_exclusions(body)
    targets: Set[str] = set()
    for candidates in extract_wiki_link_targets(cleaned):
        for c in candidates:
            if c:
                targets.add(c.casefold())
    return targets


@dataclass
class NoteMeta:
    """笔记元数据（不含正文）"""

    id: str
    title: str
    type: NoteType
    tags: List[str] = field(default_factory=list)
    created: str = ""
    updated: str = ""
    filepath: str = ""
    links: List[str] = field(default_factory=list)
    backlinks: List[str] = field(default_factory=list)
    archived: bool = False
    mtime_ns: Optional[int] = None
    subtype: Optional[str] = None
    status: Optional[str] = None
    superseded_by: Optional[str] = None
    deprecated_reason: Optional[str] = None
    as_of: Optional[str] = None

    @property
    def is_deprecated(self) -> bool:
        """是否为已过时的永久笔记（#736）。"""
        return self.type == NoteType.PERMANENT and self.status == PermanentStatus.DEPRECATED.value

    @property
    def effective_status(self) -> Optional[str]:
        """永久笔记缺省视为 active；其余类型返回原 status。"""
        if self.type == NoteType.PERMANENT:
            return self.status or PermanentStatus.ACTIVE.value
        return self.status


# 防御性 guard：frontmatter 无闭合 ``---`` 时避免把整文件读进内存。
# backlinks 由系统自动回填、随知识库规模无界增长，上限须远超现实笔记规模
# （#380：旧值 200 令热门笔记被静默丢弃）。正常 frontmatter 读到闭合 ``---`` 即
# break，不会触达此上限，故抬高对性能/内存无影响。
_MAX_FRONTMATTER_LINES = 50000


def _parse_frontmatter_only(filepath: Path, strict: bool = False) -> Optional[dict]:
    """只读取 frontmatter 部分，不解析正文内容。

    Args:
        filepath: 笔记文件路径
        strict: True 时读取失败（OSError）原样上抛（verify 对账用 fail-closed，
            #622）；False（默认）任何异常都返回 None。

    Returns:
        解析后的 frontmatter dict，解析失败返回 None
    """
    try:
        with open(filepath, "r", encoding="utf-8-sig") as f:
            first_line = f.readline()
            if first_line.strip() != "---":
                return None

            lines = []
            for line in f:
                stripped = line.strip()
                if stripped == "---":
                    break
                lines.append(line)
                if len(lines) > _MAX_FRONTMATTER_LINES:
                    logger.warning(
                        "frontmatter 超过 %d 行上限，已跳过：%s",
                        _MAX_FRONTMATTER_LINES,
                        filepath,
                    )
                    return None

            if not lines:
                return None

            fm_text = "".join(lines)
            result = yaml.safe_load(fm_text)
            if not isinstance(result, dict):
                return None
            return result

    except (yaml.YAMLError, UnicodeDecodeError, OSError, AttributeError) as e:
        if strict and isinstance(e, OSError):
            raise
        return None


def _read_body_after_frontmatter(filepath: Path) -> str:
    """读取文件正文部分（跳过 frontmatter）。

    若文件没有 frontmatter，则返回全文。
    读取失败时返回空字符串。
    """
    try:
        with open(filepath, "r", encoding="utf-8-sig") as f:
            first_line = f.readline()
            if first_line.strip() != "---":
                # 没有 frontmatter，返回剩余全部内容
                return first_line + f.read()

            for line in f:
                if line.strip() == "---":
                    return f.read()

            # 有开始标记但没有结束标记，视为无效 frontmatter
            return ""
    except (OSError, UnicodeDecodeError):
        return ""


class NoteIndex:
    """轻量级元数据索引，CLI 模式每次启动时重建"""

    def __init__(self, cfg: ZKConfig):
        self._cfg = cfg
        self._by_id: Dict[str, NoteMeta] = {}
        self._by_title: Dict[str, NoteMeta] = {}  # title.lower() -> preferred meta
        self._by_title_all: Dict[str, List[NoteMeta]] = {}  # title.lower() -> all metas
        self._by_type: Dict[NoteType, List[NoteMeta]] = {t: [] for t in NoteType}
        self._invalid_files: List[str] = []
        # 反向 wiki-link 缓存（#287）：
        # _title_to_referrers: target_title_casefold -> Set[note_id]（None 表示未建，首次查询惰性构建）
        # _note_ref_targets:   note_id -> Set[target_title_casefold]（用于 O(K) 增量更新与删除）
        # _pending_ref_overrides: 缓存尚未构建前通过 update_note_meta 传入的正文目标集合
        self._title_to_referrers: Optional[Dict[str, Set[str]]] = None
        self._note_ref_targets: Dict[str, Set[str]] = {}
        self._pending_ref_overrides: Dict[str, Set[str]] = {}

    def rebuild(self) -> None:
        """重建索引：遍历所有笔记目录，只解析 frontmatter；同时重置反向引用缓存"""
        self._by_id.clear()
        self._by_title.clear()
        self._by_title_all.clear()
        for t in NoteType:
            self._by_type[t] = []
        self._invalid_files.clear()
        self._title_to_referrers = None
        self._note_ref_targets.clear()
        self._pending_ref_overrides.clear()

        start = time.monotonic()

        is_mounted_readonly = getattr(self._cfg, "readonly", False) is True
        if is_mounted_readonly:
            from .mount.filters import iter_mounted_markdown_files

            candidate_files = [
                abs_p
                for _, abs_p in iter_mounted_markdown_files(
                    self._cfg.base_dir,
                    include_patterns=getattr(self._cfg, "include_patterns", ()),
                    exclude_patterns=getattr(self._cfg, "exclude_patterns", ()),
                )
            ]
        else:
            candidate_files = []
            for note_type in NoteType:
                dir_path = self._cfg.notes_dir / note_type.value
                if not dir_path.exists():
                    continue
                candidate_files.extend(sorted(dir_path.glob("*.md"), reverse=True))

        for filepath in candidate_files:
            fm = _parse_frontmatter_only(filepath)
            if fm is None:
                if not is_mounted_readonly:
                    self._invalid_files.append(str(filepath))
                continue

            try:
                note_id = fm.get("id", "")
                if not note_id:
                    if not is_mounted_readonly:
                        self._invalid_files.append(str(filepath))
                    continue
                note_id = str(note_id)

                def _to_str(val):
                    if val is None:
                        return ""
                    if isinstance(val, datetime):
                        return val.isoformat()
                    return str(val)

                def _to_list(val):
                    if val is None:
                        return []
                    return list(val) if isinstance(val, list) else []

                try:
                    stat_mtime_ns: Optional[int] = filepath.stat().st_mtime_ns
                except OSError:
                    stat_mtime_ns = None

                meta = NoteMeta(
                    id=note_id,
                    title=fm.get("title", "Untitled"),
                    type=NoteType(fm.get("type", "fleeting")),
                    tags=_to_list(fm.get("tags")),
                    created=_to_str(fm.get("created")),
                    updated=_to_str(fm.get("updated")),
                    filepath=str(filepath),
                    links=_to_list(fm.get("links")),
                    backlinks=_to_list(fm.get("backlinks")),
                    archived=_to_bool(fm.get("archived", False)),
                    mtime_ns=stat_mtime_ns,
                    subtype=_to_opt_str(fm.get("subtype")),
                    status=_to_opt_str(fm.get("status")),
                    superseded_by=_to_opt_str(fm.get("superseded_by")),
                    deprecated_reason=_to_opt_str(fm.get("deprecated_reason")),
                    as_of=_to_date_str(fm.get("as_of")),
                )

                self._by_id[meta.id] = meta
                lower_title = meta.title.lower()
                bucket = self._by_title_all.setdefault(lower_title, [])
                bucket.append(meta)
                prev = self._by_title.get(lower_title)
                if prev is None:
                    self._by_title[lower_title] = meta
                else:
                    winner = select_preferred_title_meta((prev, meta))
                    assert winner is not None
                    loser = meta if winner is prev else prev
                    self._by_title[lower_title] = winner
                    logger.debug(
                        "Duplicate title '%s': keeping %s (%s, archived=%s) "
                        "over %s (%s, archived=%s)",
                        meta.title,
                        winner.id,
                        winner.type.value,
                        winner.archived,
                        loser.id,
                        loser.type.value,
                        loser.archived,
                    )
                self._by_type[meta.type].append(meta)

            except (ValueError, KeyError):
                if not is_mounted_readonly:
                    self._invalid_files.append(str(filepath))
                continue

        elapsed = time.monotonic() - start
        logger.debug(
            f"NoteIndex rebuilt: {len(self._by_id)} notes, "
            f"{len(self._invalid_files)} invalid, "
            f"{elapsed:.3f}s"
        )

    def find_by_id(self, note_id: str) -> Optional[NoteMeta]:
        """按 ID 精确查找"""
        return self._by_id.get(note_id)

    def refresh_note_if_stale(self, note_id: str) -> Optional[NoteMeta]:
        """O(1) 校验已缓存笔记的磁盘 mtime，跨进程改盘时经 update_note_meta 完整同步单条（#534 CR）。

        - 索引未命中（如索引孤儿条目）直接 O(1) 返回 None（与既有保守保留契约一致，避免反复扫盘）；
        - mtime 未变直接 O(1) 返回缓存；
        - mtime 变化仅重读该单文件并走 update_note_meta，同步维护 _by_id/_by_title/_by_type。
        """
        meta = self._by_id.get(note_id)
        if meta is None or not meta.filepath:
            return meta

        path = Path(meta.filepath)
        try:
            current_mtime_ns = path.stat().st_mtime_ns
        except OSError:
            self.remove_note(note_id)
            return None

        if meta.mtime_ns is not None and current_mtime_ns == meta.mtime_ns:
            return meta

        from .note import NoteManager

        loaded = NoteManager.load_note(path)
        if loaded is None or loaded.id != note_id:
            return meta
        self.update_note_meta(loaded)
        return self._by_id.get(note_id)

    def find_by_title(self, title: str) -> Optional[NoteMeta]:
        """按标题查找（大小写不敏感；同名时返回确定性优先级最高的条目，#470）"""
        return self._by_title.get(title.lower())

    def find_all_by_title(self, title: str) -> List[NoteMeta]:
        """按标题返回所有同名条目（大小写不敏感），按解析优先级降序排列（#470）"""
        return sorted(
            self._by_title_all.get(title.lower(), ()),
            key=title_priority_key,
            reverse=True,
        )

    def find_by_title_prefix(self, prefix: str) -> List[NoteMeta]:
        """按标题前缀模糊匹配"""
        prefix_lower = prefix.lower()
        return [m for m in self._by_id.values() if m.title.lower().startswith(prefix_lower)]

    def _ensure_referrer_index(self) -> Dict[str, Set[str]]:
        """惰性构建反向 wiki-link 缓存（首次查询 O(N)，后续查询 O(1)，#287）。"""
        if self._title_to_referrers is not None:
            return self._title_to_referrers

        referrers: Dict[str, Set[str]] = {}
        self._note_ref_targets.clear()

        for note_id, meta in self._by_id.items():
            if note_id in self._pending_ref_overrides:
                targets = set(self._pending_ref_overrides[note_id])
            else:
                filepath = Path(meta.filepath)
                if not filepath.exists():
                    continue
                body = _read_body_after_frontmatter(filepath)
                body = _strip_matching_h1(body, meta.title)
                targets = _extract_body_ref_targets(body)

            if targets:
                self._note_ref_targets[note_id] = targets
                for target in targets:
                    referrers.setdefault(target, set()).add(note_id)

        self._pending_ref_overrides.clear()
        self._title_to_referrers = referrers
        return referrers

    def _update_referrer_index_for_note(self, note_id: str, content: str) -> None:
        """按单篇笔记正文增量维护反向 wiki-link 缓存（O(K)，K 为该笔记内链接数，#287）。"""
        new_targets = _extract_body_ref_targets(content)
        if self._title_to_referrers is None:
            self._pending_ref_overrides[note_id] = new_targets
            return

        old_targets = self._note_ref_targets.get(note_id, set())
        for removed in old_targets - new_targets:
            bucket = self._title_to_referrers.get(removed)
            if bucket is not None:
                bucket.discard(note_id)
                if not bucket:
                    self._title_to_referrers.pop(removed, None)

        for added in new_targets - old_targets:
            self._title_to_referrers.setdefault(added, set()).add(note_id)

        if new_targets:
            self._note_ref_targets[note_id] = new_targets
        else:
            self._note_ref_targets.pop(note_id, None)

    def find_notes_referencing_title(self, title: str) -> List[NoteMeta]:
        """查找正文中引用了指定标题的笔记（[[标题]] 语法，O(1) 走反向缓存，#287）。

        首次调用时惰性扫描构建 ``_title_to_referrers``，后续查询直接 O(1) 查表，
        不再遍历磁盘文件。匹配规则为大小写不敏感的精确标题匹配；frontmatter、
        fenced code block、HTML 注释、inline code 中的 [[...]] 不参与匹配。
        支持 [[标题|别名]] / [[标题#锚点]] 与含 ``#`` 完整标题（#458）变体。

        注意：与正向解析 find_note_id_by_title_or_id 的“标题包含”子串 fallback 不同，
        反向回填只回填精确标题引用，避免把 [[Foo]] 错误回填到标题为 "Foo Bar" 的笔记。

        Args:
            title: 被引用的笔记标题

        Returns:
            引用了该标题的 NoteMeta 列表（按 note_id 排序保证确定性）
        """
        referrers = self._ensure_referrer_index()
        ref_ids = referrers.get(title.casefold())
        if not ref_ids:
            return []

        results: List[NoteMeta] = []
        for nid in sorted(ref_ids):
            meta = self._by_id.get(nid)
            if meta is None:
                continue
            if not Path(meta.filepath).exists():
                continue
            results.append(meta)
        return results

    def list_meta(
        self,
        note_type: Optional[NoteType] = None,
        tags: Optional[List[str]] = None,
        limit: Optional[int] = None,
        archived_only: bool = False,
        include_archived: bool = False,
        subtype: Optional[str] = None,
        status: Optional[str] = None,
        include_deprecated: bool = False,
    ) -> List[NoteMeta]:
        """列出元数据，支持类型/标签/归档/原型/状态过滤和 limit 截断"""
        if note_type:
            result = list(self._by_type.get(note_type, []))
        else:
            result = list(self._by_id.values())

        # 归档状态过滤
        if archived_only:
            result = [m for m in result if m.archived]
        elif not include_archived:
            result = [m for m in result if not m.archived]

        # 永久笔记过时状态默认排除（#736）：仅在非 archived_only 且未显式放行时生效
        status_norm = status.strip().lower() if isinstance(status, str) and status.strip() else None
        effective_include_deprecated = (
            include_deprecated or archived_only or status_norm == PermanentStatus.DEPRECATED.value
        )
        if not effective_include_deprecated:
            result = [m for m in result if not m.is_deprecated]

        if subtype:
            subtype_norm = subtype.strip().lower()
            result = [m for m in result if (m.subtype or "").lower() == subtype_norm]

        if status_norm:
            if status_norm == PermanentStatus.ACTIVE.value:
                result = [
                    m
                    for m in result
                    if m.type == NoteType.PERMANENT
                    and (m.status is None or m.status == PermanentStatus.ACTIVE.value)
                ]
            elif status_norm in (
                PermanentStatus.HYPOTHESIS.value,
                PermanentStatus.DEPRECATED.value,
            ):
                result = [
                    m for m in result if m.type == NoteType.PERMANENT and m.status == status_norm
                ]
            else:
                result = [m for m in result if m.status == status_norm]

        if tags:
            result = [m for m in result if all(t in m.tags for t in tags)]

        if limit:
            result = result[:limit]

        return result

    def get_all_meta(self) -> List[NoteMeta]:
        """返回全部元数据"""
        return list(self._by_id.values())

    def get_invalid_files(self) -> List[str]:
        """返回无效文件路径列表"""
        return list(self._invalid_files)

    def update_note_meta(self, note: Note) -> None:
        """增量更新或插入单个笔记的元数据与反向 wiki-link 缓存（O(1)/O(K)，#287/#470）。

        当笔记尚未在索引中时直接增量插入，不再回退全量 ``rebuild()``；
        当标题、类型、归档状态或正文引用变化时，同步维护 title/type 与反向引用缓存。
        """
        try:
            stat_mtime_ns: Optional[int] = Path(note.filepath).stat().st_mtime_ns
        except (OSError, TypeError):
            stat_mtime_ns = None

        meta = self._by_id.get(note.id)
        if meta is None:
            meta = NoteMeta(
                id=note.id,
                title=note.title,
                type=note.type,
                tags=list(note.tags) if note.tags else [],
                created=note.created.isoformat() if note.created else "",
                updated=note.updated.isoformat() if note.updated else "",
                filepath=str(note.filepath),
                links=list(note.links) if note.links else [],
                backlinks=list(note.backlinks) if note.backlinks else [],
                archived=bool(note.archived),
                mtime_ns=stat_mtime_ns,
                subtype=note.subtype,
                status=note.status,
                superseded_by=note.superseded_by,
                deprecated_reason=note.deprecated_reason,
                as_of=note.as_of,
            )
            self._by_id[meta.id] = meta
            self._by_type.setdefault(meta.type, []).insert(0, meta)
            new_lower_title = meta.title.lower()
            new_bucket = self._by_title_all.setdefault(new_lower_title, [])
            new_bucket.append(meta)
            winner = select_preferred_title_meta(new_bucket)
            assert winner is not None
            self._by_title[new_lower_title] = winner
            self._update_referrer_index_for_note(note.id, note.content or "")
            return

        old_lower_title = meta.title.lower()

        # 类型变化时，先从旧类型列表移除
        old_type = meta.type
        new_type = note.type
        if old_type != new_type:
            self._by_type[old_type] = [m for m in self._by_type[old_type] if m.id != note.id]
            self._by_type.setdefault(new_type, []).append(meta)
            meta.type = new_type

        # 更新字段（先更新 title/type/archived/status，确保优先级重算使用最新状态）
        meta.title = note.title
        meta.tags = list(note.tags) if note.tags else []
        meta.updated = note.updated.isoformat() if note.updated else ""
        meta.filepath = str(note.filepath)
        meta.links = list(note.links) if note.links else []
        meta.backlinks = list(note.backlinks) if note.backlinks else []
        meta.archived = note.archived
        meta.mtime_ns = stat_mtime_ns
        meta.subtype = note.subtype
        meta.status = note.status
        meta.superseded_by = note.superseded_by
        meta.deprecated_reason = note.deprecated_reason
        meta.as_of = note.as_of

        # 同步 title 桶与赢家：改标题、改类型或改归档状态都可能影响同名选优（#470）
        new_lower_title = meta.title.lower()
        if old_lower_title != new_lower_title:
            old_bucket = [m for m in self._by_title_all.get(old_lower_title, []) if m is not meta]
            if old_bucket:
                self._by_title_all[old_lower_title] = old_bucket
                winner = select_preferred_title_meta(old_bucket)
                assert winner is not None
                self._by_title[old_lower_title] = winner
            else:
                self._by_title_all.pop(old_lower_title, None)
                self._by_title.pop(old_lower_title, None)

        new_bucket = self._by_title_all.setdefault(new_lower_title, [])
        if meta not in new_bucket:
            new_bucket.append(meta)
        winner = select_preferred_title_meta(new_bucket)
        assert winner is not None
        self._by_title[new_lower_title] = winner
        self._update_referrer_index_for_note(note.id, note.content or "")

    def remove_note(self, note_id: str) -> bool:
        """从元数据索引与反向 wiki-link 缓存中增量移除已删除的笔记（#287）。"""
        meta = self._by_id.pop(note_id, None)
        self._pending_ref_overrides.pop(note_id, None)

        if self._title_to_referrers is not None:
            for target in self._note_ref_targets.pop(note_id, ()):
                bucket = self._title_to_referrers.get(target)
                if bucket is not None:
                    bucket.discard(note_id)
                    if not bucket:
                        self._title_to_referrers.pop(target, None)
        else:
            self._note_ref_targets.pop(note_id, None)

        if meta is None:
            return False

        self._by_type[meta.type] = [m for m in self._by_type.get(meta.type, []) if m.id != note_id]

        lower_title = meta.title.lower()
        remaining = [m for m in self._by_title_all.get(lower_title, []) if m.id != note_id]
        if remaining:
            self._by_title_all[lower_title] = remaining
            winner = select_preferred_title_meta(remaining)
            assert winner is not None
            self._by_title[lower_title] = winner
        else:
            self._by_title_all.pop(lower_title, None)
            self._by_title.pop(lower_title, None)
        return True


# 模块级缓存：按规范化 base_dir 支持多库热缓存（#534），同时保留单槽兼容指针
_cache_lock = threading.RLock()
_index_caches: Dict[str, NoteIndex] = {}
_index_cache: Optional[NoteIndex] = None
_index_cfg_path: Optional[str] = None


def _normalize_kb_key(base_dir: Path) -> str:
    try:
        return str(base_dir.expanduser().resolve())
    except OSError:
        return str(base_dir)


def get_note_index(cfg: Optional[ZKConfig] = None) -> NoteIndex:
    """获取 NoteIndex（按 cfg.base_dir 隔离缓存，支持多库并存 #534）。"""
    from .config import config

    use_cfg = cfg or config
    global _index_cache, _index_cfg_path

    raw_path = str(use_cfg.base_dir)
    norm_key = _normalize_kb_key(use_cfg.base_dir)
    with _cache_lock:
        if _index_cache is not None and _index_cfg_path == raw_path:
            return _index_cache
        cached = _index_caches.get(norm_key)
        if cached is not None:
            _index_cache = cached
            _index_cfg_path = raw_path
            return cached

    idx = NoteIndex(use_cfg)
    idx.rebuild()
    with _cache_lock:
        existing = _index_caches.get(norm_key)
        if existing is not None:
            _index_cache = existing
            _index_cfg_path = raw_path
            return existing
        _index_caches[norm_key] = idx
        _index_cache = idx
        _index_cfg_path = raw_path
        return idx


def sync_cached_note_meta(note: Note) -> None:
    """若对应 KB 的 NoteIndex 已热加载，则 O(1) 增量同步该笔记（不触发冷构建，#287/#534）。"""
    try:
        note_path = Path(note.filepath).resolve()
    except (OSError, RuntimeError, TypeError):
        return

    with _cache_lock:
        candidates: List[NoteIndex] = list(_index_caches.values())
        if _index_cache is not None and _index_cache not in candidates:
            candidates.append(_index_cache)

    for idx in candidates:
        try:
            notes_root = Path(idx._cfg.notes_dir).resolve()
            if notes_root in note_path.parents:
                idx.update_note_meta(note)
        except (OSError, RuntimeError):
            continue


def remove_cached_note_meta(note_id: str, cfg: Optional[ZKConfig] = None) -> None:
    """若对应 KB 的 NoteIndex 已热加载，则增量移除已删笔记（不触发冷构建，#287/#534）。"""
    with _cache_lock:
        if cfg is not None:
            norm_key = _normalize_kb_key(cfg.base_dir)
            idx = _index_caches.get(norm_key)
            if idx is not None:
                idx.remove_note(note_id)
            elif _index_cache is not None and _index_cfg_path == str(cfg.base_dir):
                _index_cache.remove_note(note_id)
            return
        if _index_cache is not None:
            _index_cache.remove_note(note_id)


def reset_note_index():
    """重置索引缓存（供 use_kb 切换知识库时调用）。

    daemon 进程内多库缓存按规范化目录键天然隔离，仅清空单槽兼容指针，
    避免 auto-summary 等后台 use_kb() 触发其他库全量重建（#534 CR）。
    """
    global _index_cache, _index_cfg_path
    in_daemon = bool(os.environ.get("JFOX_DAEMON_PROCESS"))
    with _cache_lock:
        _index_cache = None
        _index_cfg_path = None
        if not in_daemon:
            _index_caches.clear()


def invalidate_note_index(base_dir: Path) -> bool:
    """精准失效指定知识库目录对应的 NoteIndex 内存缓存（#702：挂载库同步后立即可见）。"""
    global _index_cache, _index_cfg_path
    norm_key = _normalize_kb_key(Path(base_dir))
    removed = False
    with _cache_lock:
        if norm_key in _index_caches:
            _index_caches.pop(norm_key, None)
            removed = True
        if _index_cfg_path is not None:
            try:
                if _normalize_kb_key(Path(_index_cfg_path)) == norm_key:
                    _index_cache = None
                    _index_cfg_path = None
                    removed = True
            except OSError:
                pass
    return removed
