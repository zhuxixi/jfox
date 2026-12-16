"""bookshelf 元数据：jfox 自有 meta.json，wrap scan2book bundle manifest。

与 scan2book 的 bundle/manifest.json 解耦：scan2book Phase 2 改 manifest 字段
通过 book.meta 透传，jfox schema 不用改。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

SCHEMA_VERSION = 1
_PAGE_FILE_RE = re.compile(r"^p(\d+)\.md$")
_UNSET = object()


def manifest_has_recorded_pages(
    manifest: Dict[str, Any],
    *,
    meta_page_count: Any = _UNSET,
) -> bool:
    """判断 manifest 或 meta 是否已记录正页数，用于防止空 pages/ 误清空既有页清单。"""
    raw_count = manifest.get("page_count")
    if isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count > 0:
        return True
    raw_pages = manifest.get("pages")
    if isinstance(raw_pages, list) and len(raw_pages) > 0:
        return True
    if (
        meta_page_count is not _UNSET
        and isinstance(meta_page_count, int)
        and not isinstance(meta_page_count, bool)
        and meta_page_count > 0
    ):
        return True
    return False


def save_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    """将 dict 原子写入 JSON 文件（tmp + os.replace，中断不留半截文件）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def scan_bundle_pages(bundle_dir: Path) -> List[Dict[str, Any]]:
    """扫描 bundle/pages/pNNN.md 与 bundle/images/，按 scan2book 口径重建 pages 列表。

    规则：
    - 仅匹配 ``^p(\\d+)\\.md$`` 且为普通非软链文件，按整数页号升序排列；
    - 相对路径统一使用正斜杠（``pages/...``、``images/...``）；
    - ``chars = len(md 原文)``，与 scan2book 保持一致；
    - 无对应图片时 ``image=None, has_image=False``。
    """
    pages_dir = bundle_dir / "pages"
    if not pages_dir.is_dir():
        return []

    images_by_stem: Dict[str, str] = {}
    images_dir = bundle_dir / "images"
    if images_dir.is_dir():
        for img in sorted(images_dir.iterdir(), key=lambda p: p.name.lower()):
            if img.is_file() and not img.is_symlink():
                images_by_stem.setdefault(img.stem, img.name)

    matched: List[tuple[int, Path]] = []
    for entry in pages_dir.iterdir():
        if not entry.is_file() or entry.is_symlink():
            continue
        m = _PAGE_FILE_RE.match(entry.name)
        if m:
            matched.append((int(m.group(1)), entry))

    matched.sort(key=lambda item: (item[0], item[1].name))

    result: List[Dict[str, Any]] = []
    for page_num, md_file in matched:
        text = md_file.read_text(encoding="utf-8")
        img_name = images_by_stem.get(md_file.stem) or images_by_stem.get(f"p{page_num:03d}")
        result.append(
            {
                "page": page_num,
                "md": f"pages/{md_file.name}",
                "image": f"images/{img_name}" if img_name else None,
                "chars": len(text),
                "has_image": img_name is not None,
            }
        )
    return result


def detect_manifest_drift(
    manifest: Dict[str, Any],
    actual_pages: List[Dict[str, Any]],
    *,
    meta_page_count: Any = _UNSET,
) -> Optional[Dict[str, Any]]:
    """检测 manifest.page_count / len(manifest.pages)（及可选 meta.book.page_count）是否与实际页数漂移。

    一致时返回 ``None``；任一不一致时返回结构化漂移摘要。
    传入 ``meta_page_count=None``（如用户 meta.json 缺少 book.page_count）也会对称判为漂移；
    仅当未传该参数（默认哨兵 ``_UNSET``）时跳过 meta 校验。
    """
    actual_count = len(actual_pages)
    raw_count = manifest.get("page_count")
    count_ok = (
        isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count == actual_count
    )

    raw_pages = manifest.get("pages")
    pages_len: Optional[int] = len(raw_pages) if isinstance(raw_pages, list) else None
    pages_ok = pages_len == actual_count

    meta_ok = True
    if meta_page_count is not _UNSET:
        meta_ok = (
            isinstance(meta_page_count, int)
            and not isinstance(meta_page_count, bool)
            and meta_page_count == actual_count
        )

    if count_ok and pages_ok and meta_ok:
        return None

    drift: Dict[str, Any] = {
        "manifest_page_count": raw_count,
        "manifest_pages_len": pages_len,
        "actual_page_count": actual_count,
    }
    if meta_page_count is not _UNSET:
        drift["meta_page_count"] = meta_page_count
    return drift


def reconcile_manifest_dict(
    manifest: Dict[str, Any],
    actual_pages: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """保留原 manifest 其他字段，返回更新了 page_count 与 pages 的新 dict。"""
    updated = dict(manifest)
    updated["page_count"] = len(actual_pages)
    updated["pages"] = list(actual_pages)
    return updated


@dataclass
class BookMeta:
    """一本书在 jfox 书架上的元数据。"""

    slug: str
    title: str
    added_at: str  # ISO8601 带时区
    source: Dict[str, Any]
    book: Dict[str, Any]
    tags: List[str] = field(default_factory=list)
    distill: Dict[str, Any] = field(
        default_factory=lambda: {"status": "none", "reference_notes": []}
    )
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "slug": self.slug,
            "title": self.title,
            "added_at": self.added_at,
            "source": self.source,
            "book": self.book,
            "tags": self.tags,
            "distill": self.distill,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    def save(self, path: Path) -> None:
        save_json_atomic(path, self.to_dict())

    @classmethod
    def load(cls, path: Path) -> "BookMeta":
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "BookMeta":
        # cc-22：JSON 解出 list/null/str 等（非 dict）在此显式报错，被 list_books 捕获跳过
        if not isinstance(d, dict):
            raise ValueError(f"meta 不是 dict: {type(d).__name__}")
        # source/book/distill 防 non-dict：旧/手改 meta.json 可能含非 dict 字段，
        # 下游 .get() 会崩（kimi bookshelf-r13）。所有加载路径（list/show/get）经此兜底。
        src = d.get("source", {})
        bk = d.get("book", {})
        dl = d.get("distill")
        if not isinstance(dl, dict):
            # 新建独立实例，不复用模块级共享常量（cc r15：避免多 BookMeta 共享可变默认）
            dl = {"status": "none", "reference_notes": []}
        _tags = d.get("tags")
        return cls(
            slug=d.get("slug", ""),
            title=d.get("title", d.get("slug", "")),
            added_at=d.get("added_at", ""),
            source=src if isinstance(src, dict) else {},
            book=bk if isinstance(bk, dict) else {},
            # cc-5：非 list 不拆字符/不崩
            tags=list(_tags) if isinstance(_tags, list) else [],
            distill=dl,
            schema_version=d.get("schema_version", SCHEMA_VERSION),
        )


def build_meta_from_bundle(
    *,
    slug: str,
    bundle_manifest: Dict[str, Any],
    original_file: Optional[str],
    original_sha256: Optional[str],
    extractor: str = "scan2book",
    extractor_version: str = "",
    added_at: str,
) -> BookMeta:
    """从 scan2book bundle/manifest.json + 原件信息构造 BookMeta。"""
    meta_block = bundle_manifest.get("meta", {})
    # kimi r15 issue-35：manifest.meta 非 dict 时 .get("title") 会崩，兜底为 {}
    if not isinstance(meta_block, dict):
        meta_block = {}
    title = meta_block.get("title") or slug
    page_count = int(bundle_manifest.get("page_count", 0))
    return BookMeta(
        slug=slug,
        title=title,
        added_at=added_at,
        source={
            "original_file": original_file or "",
            "original_sha256": original_sha256 or "",
            "extractor": extractor,
            "extractor_version": extractor_version,
            "bundle_dir": "bundle",
            "bundle_manifest": "bundle/manifest.json",
        },
        book={
            "page_count": page_count,
            "pages_dir": "bundle/pages",
            "images_dir": "bundle/images",
            "meta": meta_block,
        },
    )


def normalize_user_meta(d: Dict[str, Any], *, slug: str, added_at: str) -> BookMeta:
    """校验/归一化用户提供的 meta dict。

    强制 schema_version=SCHEMA_VERSION、added_at 与 slug 为传入值；
    distill.status 只允许 none/partial/done，否则回退 none。
    """
    meta = BookMeta.from_dict(d)
    meta.slug = slug
    meta.added_at = added_at
    meta.schema_version = SCHEMA_VERSION
    status = (meta.distill or {}).get("status", "none")
    if status not in ("none", "partial", "done"):
        status = "none"
    notes = (meta.distill or {}).get("reference_notes", [])
    meta.distill = {
        "status": status,
        "reference_notes": list(notes) if isinstance(notes, list) else [],  # cc-5
    }
    return meta


__all__ = [
    "SCHEMA_VERSION",
    "BookMeta",
    "build_meta_from_bundle",
    "detect_manifest_drift",
    "manifest_has_recorded_pages",
    "normalize_user_meta",
    "reconcile_manifest_dict",
    "save_json_atomic",
    "scan_bundle_pages",
]
