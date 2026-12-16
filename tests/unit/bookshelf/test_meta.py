"""bookshelf meta.py 单元测试。"""

from jfox.bookshelf.meta import (
    SCHEMA_VERSION,
    BookMeta,
    build_meta_from_bundle,
    normalize_user_meta,
)


def _sample_manifest(title="Sapiens", page_count=3):
    return {
        "slug": "sapiens",
        "meta": {"title": title},
        "page_count": page_count,
        "pages": [
            {
                "page": 1,
                "md": "pages/p001.md",
                "image": "images/p001.jpg",
                "chars": 10,
                "has_image": True,
            }
        ],
    }


def test_build_meta_basic():
    meta = build_meta_from_bundle(
        slug="sapiens",
        bundle_manifest=_sample_manifest(),
        original_file="original.pdf",
        original_sha256="abc123",
        added_at="2026-07-25T20:42:00+08:00",
    )
    assert meta.slug == "sapiens"
    assert meta.title == "Sapiens"
    assert meta.book["page_count"] == 3
    assert meta.book["meta"] == {"title": "Sapiens"}
    assert meta.source["original_file"] == "original.pdf"
    assert meta.source["original_sha256"] == "abc123"
    assert meta.source["extractor"] == "scan2book"
    assert meta.distill == {"status": "none", "reference_notes": []}
    assert meta.schema_version == SCHEMA_VERSION


def test_build_meta_title_falls_back_to_slug():
    meta = build_meta_from_bundle(
        slug="fallback-slug",
        bundle_manifest={"slug": "x", "meta": {}, "page_count": 0, "pages": []},
        original_file=None,
        original_sha256=None,
        added_at="2026-07-25T20:42:00+08:00",
    )
    assert meta.title == "fallback-slug"
    assert meta.source["original_file"] == ""


def test_build_meta_non_dict_meta_field():
    """kimi r15 issue-35：manifest.meta 非 dict（list/str/null/数字）不崩，title 回退 slug。"""
    for bad_meta in ([1, 2], "a string", None, 42):
        meta = build_meta_from_bundle(
            slug="fb",
            bundle_manifest={"slug": "fb", "meta": bad_meta, "page_count": 0, "pages": []},
            original_file=None,
            original_sha256=None,
            added_at="t",
        )
        assert meta.title == "fb"  # meta_block 被兜底为 {}，title 回退 slug
        assert meta.book["meta"] == {}


def test_meta_roundtrip(tmp_path):
    meta = build_meta_from_bundle(
        slug="sapiens",
        bundle_manifest=_sample_manifest(),
        original_file="original.pdf",
        original_sha256="abc123",
        added_at="2026-07-25T20:42:00+08:00",
    )
    path = tmp_path / "meta.json"
    meta.save(path)
    loaded = BookMeta.load(path)
    assert loaded.slug == meta.slug
    assert loaded.title == meta.title
    assert loaded.book == meta.book
    assert loaded.source == meta.source


def test_normalize_user_meta_forces_fields():
    user = {
        "slug": "ignored",
        "title": "Keep Me",
        "added_at": "old",
        "source": {"original_file": "x.pdf"},
        "book": {"page_count": 10},
        "tags": ["history"],
        "schema_version": 999,
        "distill": {"status": "weird", "reference_notes": ["n1"]},
    }
    meta = normalize_user_meta(user, slug="real-slug", added_at="2026-07-25T20:42:00+08:00")
    assert meta.slug == "real-slug"
    assert meta.added_at == "2026-07-25T20:42:00+08:00"
    assert meta.schema_version == SCHEMA_VERSION
    assert meta.title == "Keep Me"
    assert meta.tags == ["history"]
    assert meta.distill == {"status": "none", "reference_notes": ["n1"]}


def test_to_dict_canonical_order():
    meta = build_meta_from_bundle(
        slug="sapiens",
        bundle_manifest=_sample_manifest(),
        original_file="original.pdf",
        original_sha256="abc123",
        added_at="2026-07-25T20:42:00+08:00",
    )
    assert list(meta.to_dict().keys()) == [
        "schema_version",
        "slug",
        "title",
        "added_at",
        "source",
        "book",
        "tags",
        "distill",
    ]


def test_from_dict_rejects_non_dict():
    # r3 cc-#22：JSON 解出 list/null/str 等（非 dict）→ ValueError，被 list_books 捕获跳过
    import pytest

    for bad in ([], None, "scalar", 42):
        with pytest.raises(ValueError):
            BookMeta.from_dict(bad)


def test_from_dict_coerces_non_dict_source_book_distill():
    """旧/手改 meta 的 source/book/distill 非 dict 时 from_dict 规整为 dict，不崩（kimi bookshelf-r13）"""
    from jfox.bookshelf.meta import BookMeta

    m = BookMeta.from_dict(
        {"slug": "s", "title": "T", "added_at": "t", "source": "x", "book": 5, "distill": [1, 2]}
    )
    assert m.source == {}
    assert m.book == {}
    assert m.distill == {"status": "none", "reference_notes": []}


def test_scan_bundle_pages_sorts_numerically_and_matches_images(tmp_path):
    """#360：scan_bundle_pages 按整数页号排序、计算 chars=len(md)、匹配图片、忽略杂文件与软链。"""
    import os

    from jfox.bookshelf.meta import scan_bundle_pages

    bundle = tmp_path / "bundle"
    (bundle / "pages").mkdir(parents=True)
    (bundle / "images").mkdir(parents=True)

    (bundle / "pages" / "p002.md").write_text("第二页", encoding="utf-8")
    (bundle / "pages" / "p001.md").write_text("# 第一页\nabc", encoding="utf-8")
    (bundle / "pages" / "p1000.md").write_text("千页", encoding="utf-8")
    (bundle / "pages" / "README.md").write_text("ignore me", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    os.symlink(outside, bundle / "pages" / "p003.md")

    (bundle / "images" / "p001.jpg").write_bytes(b"\xff\xd8")
    (bundle / "images" / "p1000.png").write_bytes(b"\x89PNG")

    pages = scan_bundle_pages(bundle)
    assert [p["page"] for p in pages] == [1, 2, 1000]
    assert pages[0] == {
        "page": 1,
        "md": "pages/p001.md",
        "image": "images/p001.jpg",
        "chars": len("# 第一页\nabc"),
        "has_image": True,
    }
    assert pages[1] == {
        "page": 2,
        "md": "pages/p002.md",
        "image": None,
        "chars": len("第二页"),
        "has_image": False,
    }
    assert pages[2]["image"] == "images/p1000.png"
    assert pages[2]["has_image"] is True


def test_detect_manifest_drift_and_reconcile():
    """#360：识别 page_count/pages 长度/bool/meta_page_count 漂移，reconcile 保留原扩展字段。"""
    from jfox.bookshelf.meta import detect_manifest_drift, reconcile_manifest_dict

    actual = [{"page": 1, "md": "pages/p001.md", "image": None, "chars": 5, "has_image": False}]
    ok_manifest = {"slug": "s", "meta": {"title": "T"}, "page_count": 1, "pages": actual}
    assert detect_manifest_drift(ok_manifest, actual, meta_page_count=1) is None

    # page_count 漂移
    bad_count = {**ok_manifest, "page_count": 0}
    drift = detect_manifest_drift(bad_count, actual)
    assert drift is not None
    assert drift["manifest_page_count"] == 0
    assert drift["actual_page_count"] == 1

    # bool 不能当 int 1 蒙混过关
    bool_count = {**ok_manifest, "page_count": True}
    assert detect_manifest_drift(bool_count, actual) is not None

    # meta.book.page_count 漂移（含缺失 None 的对称检测）
    assert detect_manifest_drift(ok_manifest, actual, meta_page_count=99) is not None
    missing_meta_drift = detect_manifest_drift(ok_manifest, actual, meta_page_count=None)
    assert missing_meta_drift is not None
    assert missing_meta_drift["meta_page_count"] is None

    reconciled = reconcile_manifest_dict(bad_count, actual)
    assert reconciled["slug"] == "s"
    assert reconciled["meta"] == {"title": "T"}
    assert reconciled["page_count"] == 1
    assert reconciled["pages"] == actual
