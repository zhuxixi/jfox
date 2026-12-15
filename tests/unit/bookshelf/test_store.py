"""bookshelf store.py 单元测试。"""

import shutil

import pytest

from jfox.bookshelf.meta import build_meta_from_bundle
from jfox.bookshelf.store import BookNotFoundError, BookShelf


@pytest.fixture
def shelf_with_book(tmp_path, make_book_folder):
    """装好一本书的 shelf（手动落盘，不依赖 add）。"""
    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="sapiens", title="Sapiens", pages=3, with_original=False)
    dest = shelf.book_dir("sapiens")
    shutil.copytree(folder / "bundle", dest / "bundle")
    meta = build_meta_from_bundle(
        slug="sapiens",
        bundle_manifest={"meta": {"title": "Sapiens"}, "page_count": 3, "pages": []},
        original_file=None,
        original_sha256=None,
        added_at="2026-07-25T20:42:00+08:00",
    )
    meta.save(shelf.meta_path("sapiens"))
    return shelf


def test_list_books_empty(tmp_path):
    assert BookShelf(tmp_path).list_books() == []


def test_list_books_returns_meta(shelf_with_book):
    books = shelf_with_book.list_books()
    assert len(books) == 1
    assert books[0].slug == "sapiens"
    assert books[0].title == "Sapiens"


def test_get_existing(shelf_with_book):
    assert shelf_with_book.get("sapiens").slug == "sapiens"


def test_get_missing_raises(tmp_path):
    with pytest.raises(BookNotFoundError):
        BookShelf(tmp_path).get("nope")


def test_exists(shelf_with_book):
    assert shelf_with_book.exists("sapiens")
    assert not shelf_with_book.exists("nope")


def test_read_page(shelf_with_book):
    assert "第 1 页内容" in shelf_with_book.read_page("sapiens", 1)


def test_read_page_missing_raises(shelf_with_book):
    with pytest.raises(BookNotFoundError):
        shelf_with_book.read_page("sapiens", 99)


def test_page_path_zero_padded(shelf_with_book):
    assert shelf_with_book.page_path("sapiens", 1).name == "p001.md"


def test_add_copy_default(tmp_path, make_book_folder):
    from jfox.bookshelf.store import InvalidBundleError  # noqa: F401  (保证可导入)

    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="sapiens", pages=3)
    meta = shelf.add(folder, added_at="2026-07-25T20:42:00+08:00")
    assert meta.slug == "sapiens"
    assert meta.title == "Sapiens"
    assert meta.book["page_count"] == 3
    assert meta.source["original_file"] == "original.pdf"
    assert meta.source["original_sha256"]
    assert (folder / "original.pdf").exists()  # 复制，原件还在
    assert shelf.exists("sapiens")
    assert (shelf.book_dir("sapiens") / "bundle" / "pages" / "p001.md").exists()
    assert (shelf.book_dir("sapiens") / "original.pdf").exists()


def test_add_move_removes_source(tmp_path, make_book_folder):
    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="mv", pages=1)
    shelf.add(folder, move=True, added_at="t")
    assert not (folder / "bundle").exists()
    assert not (folder / "original.pdf").exists()
    assert shelf.exists("mv")


def test_add_collision_rejected(tmp_path, make_book_folder):
    from jfox.bookshelf.store import BookAlreadyExistsError

    shelf = BookShelf(tmp_path)
    shelf.add(make_book_folder(slug="dup", pages=1), added_at="t")
    with pytest.raises(BookAlreadyExistsError):
        shelf.add(make_book_folder(slug="dup", pages=1), added_at="t")


def test_add_force_overwrites(tmp_path, make_book_folder):
    shelf = BookShelf(tmp_path)
    shelf.add(make_book_folder(slug="dup", title="Old", pages=1), added_at="t")
    shelf.add(make_book_folder(slug="dup", title="New", pages=2), force=True, added_at="t2")
    meta = shelf.get("dup")
    assert meta.title == "New"
    assert meta.book["page_count"] == 2
    assert meta.added_at == "t2"


def test_add_without_manifest_raises(tmp_path):
    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    bad = tmp_path / "src" / "bad"
    (bad / "bundle").mkdir(parents=True)
    with pytest.raises(InvalidBundleError):
        shelf.add(bad, added_at="t")


def test_add_non_dict_manifest_raises(tmp_path):
    """kimi r14 issue-33：manifest.json 是合法 JSON 但非 dict（list/str）时须报错，不能 .get() 崩。"""
    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    for bad_content in ("[1, 2, 3]", '"a string"', "null", "42"):
        bad = tmp_path / "src" / f"bad_{hash(bad_content) % 10000}"
        (bad / "bundle").mkdir(parents=True)
        (bad / "bundle" / "manifest.json").write_text(bad_content, encoding="utf-8")
        with pytest.raises(InvalidBundleError):
            shelf.add(bad, added_at="t")


def test_add_user_meta_normalized(tmp_path, make_book_folder):
    from jfox.bookshelf.meta import SCHEMA_VERSION

    shelf = BookShelf(tmp_path)
    user_meta = {
        "slug": "ignored",
        "title": "My Title",
        "added_at": "old",
        "source": {"original_file": "x.pdf"},
        "book": {"page_count": 5},
        "tags": ["t1"],
        "schema_version": 999,
    }
    folder = make_book_folder(slug="um", pages=2, with_meta=user_meta)
    meta = shelf.add(folder, added_at="2026-07-25T20:42:00+08:00")
    assert meta.slug == "um"
    assert meta.title == "My Title"
    assert meta.schema_version == SCHEMA_VERSION
    assert meta.tags == ["t1"]
    assert meta.source["original_file"] == "original.pdf"  # 以实际复制的文件为准，非用户值 x.pdf
    assert meta.source["original_sha256"]  # 非空（用户 meta 没给也要补上）


def test_add_slug_from_manifest_when_none(tmp_path, make_book_folder):
    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="manifest-slug", pages=1)
    assert shelf.add(folder, added_at="t").slug == "manifest-slug"


def test_add_invalid_slug_rejected(tmp_path, make_book_folder):
    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="ok", pages=1)
    with pytest.raises(InvalidBundleError):
        shelf.add(folder, slug="bad/slug", added_at="t")


def test_add_invalid_slug_windows_chars_rejected(tmp_path, make_book_folder):
    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="ok", pages=1)
    with pytest.raises(InvalidBundleError):
        shelf.add(folder, slug="bad:slug", added_at="t")
    with pytest.raises(InvalidBundleError):
        shelf.add(folder, slug="bad?name", added_at="t")


def test_remove(tmp_path, make_book_folder):
    shelf = BookShelf(tmp_path)
    shelf.add(make_book_folder(slug="rm", pages=1), added_at="t")
    assert shelf.exists("rm")
    shelf.remove("rm")
    assert not shelf.exists("rm")


def test_remove_missing_raises(tmp_path):
    with pytest.raises(BookNotFoundError):
        BookShelf(tmp_path).remove("nope")


def test_book_dir_rejects_traversal(tmp_path):
    # issue-3：read/delete 路径也要挡路径遍历
    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    with pytest.raises(InvalidBundleError):
        shelf.book_dir("../evil")
    with pytest.raises(InvalidBundleError):
        shelf.book_dir("..")


def test_book_dir_rejects_empty_and_root(tmp_path):
    # r3 cc-#18（CRITICAL 数据丢失）：book_dir("") 会 resolve 成 root，
    # 不挡则 remove("") rmtree 整个书架；"." 同理
    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    with pytest.raises(InvalidBundleError):
        shelf.book_dir("")
    with pytest.raises(InvalidBundleError):
        shelf.book_dir(".")


def test_add_rejects_traversal_slug(tmp_path, make_book_folder):
    # issue-3：add 时 slug="../evil" 必须被拒（_validate_slug 先挡 / ，book_dir 兜底）
    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="ok", pages=1)
    with pytest.raises(InvalidBundleError):
        shelf.add(folder, slug="../evil", added_at="t")


def test_validate_slug_rejects_windows_reserved(tmp_path):
    # issue-10：Windows 保留名 + 尾点/尾空格 + 超长
    from jfox.bookshelf.store import InvalidBundleError

    for bad in ("CON", "PRN", "AUX", "NUL", "COM1", "LPT9", "file.", "name ", "CON.txt"):
        with pytest.raises(InvalidBundleError):
            BookShelf._validate_slug(bad)
    # 合法的还在
    BookShelf._validate_slug("good-slug")
    BookShelf._validate_slug("book.pdf")


def test_validate_slug_rejects_too_long(tmp_path):
    from jfox.bookshelf.store import InvalidBundleError

    with pytest.raises(InvalidBundleError):
        BookShelf._validate_slug("x" * 256)


def test_find_original_prefers_known_ext(tmp_path):
    # issue-5：cover.jpg（更大）+ book.pdf（更小）→ 选 book.pdf（已知原件扩展名优先）
    folder = tmp_path / "src" / "mix"
    folder.mkdir(parents=True)
    (folder / "bundle").mkdir()
    (folder / "bundle" / "manifest.json").write_text("{}", encoding="utf-8")
    (folder / "cover.jpg").write_bytes(b"X" * 1000)  # 更大但不是已知原件扩展名
    (folder / "book.pdf").write_bytes(b"%PDF-1.4 small")  # 更小但是 .pdf
    name, sha = BookShelf._find_original(folder)
    assert name == "book.pdf"
    assert sha


def test_find_original_returns_none_when_no_known_ext(tmp_path):
    # #349 收紧：无已知原件扩展名 → (None, None)，不再退回最大文件（避免误选 qa_review.html）
    folder = tmp_path / "src" / "fallback"
    folder.mkdir(parents=True)
    (folder / "bundle").mkdir()
    (folder / "bundle" / "manifest.json").write_text("{}", encoding="utf-8")
    (folder / "qa_review.html").write_bytes(b"X" * 200)  # 更大但非已知原件扩展名
    (folder / "checkpoint.json").write_bytes(b"XX")
    name, sha = BookShelf._find_original(folder)
    assert name is None
    assert sha is None


def test_add_corrupt_manifest_raises_invalid(tmp_path):
    # issue-4：bundle/manifest.json 是坏 JSON → InvalidBundleError（不 traceback）
    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    bad = tmp_path / "src" / "corrupt"
    (bad / "bundle").mkdir(parents=True)
    (bad / "bundle" / "manifest.json").write_text("{ not valid json", encoding="utf-8")
    with pytest.raises(InvalidBundleError):
        shelf.add(bad, added_at="t")


def test_list_books_skips_stage_dir(tmp_path):
    # r3 cc-#16/19：stage/retire 已挪到 base_dir（bookshelf 外），不再出现 ghost；
    # 因此 dot-prefix 过滤已撤销——合法的 dot-slug 书（如 ".hidden"）现在会被列出。
    # 此测试验证新语义：base_dir 里的 stray stage 目录不进 list，dot-slug 书可见。
    import json as _json

    shelf = BookShelf(tmp_path)
    # 合法的 dot-slug 书：现在应该被列出（cc-19 撤销 dot 过滤）
    dot_dir = shelf.root / ".hidden"
    dot_dir.mkdir(parents=True)
    (dot_dir / "meta.json").write_text(
        _json.dumps({"slug": ".hidden", "title": "Hidden", "added_at": "t"}),
        encoding="utf-8",
    )
    real_dir = shelf.root / "real"
    real_dir.mkdir(parents=True)
    (real_dir / "meta.json").write_text(
        _json.dumps({"slug": "real", "title": "Real", "added_at": "t"}),
        encoding="utf-8",
    )
    # stray stage 在 base_dir（不在 bookshelf/ 下），list_books 根本扫不到
    stage_in_base = shelf.base_dir / ".bookshelf.x.stage.123"
    stage_in_base.mkdir(parents=True)
    (stage_in_base / "meta.json").write_text(
        _json.dumps({"slug": "ghost", "title": "Ghost", "added_at": "t"}),
        encoding="utf-8",
    )
    books = shelf.list_books()
    assert sorted(b.slug for b in books) == [".hidden", "real"]


def test_list_books_skips_empty_slug(tmp_path):
    # r3 cc-#22/k-#11：meta 缺 slug（或 slug=null）→ list_books 跳过，不当作空 slug 书
    import json as _json

    shelf = BookShelf(tmp_path)
    bad_dir = shelf.root / "no-slug"
    bad_dir.mkdir(parents=True)
    (bad_dir / "meta.json").write_text(
        _json.dumps({"title": "x", "added_at": "t"}),  # 没 slug 字段
        encoding="utf-8",
    )
    good_dir = shelf.root / "good"
    good_dir.mkdir(parents=True)
    (good_dir / "meta.json").write_text(
        _json.dumps({"slug": "good", "title": "Good", "added_at": "t"}),
        encoding="utf-8",
    )
    books = shelf.list_books()
    assert [b.slug for b in books] == ["good"]


def test_read_bundle_manifest_corrupt_raises_invalid(shelf_with_book):
    # r2 cc-#15：bundle/manifest.json 损坏 → InvalidBundleError（与 add() 一致），
    # 非 BookNotFoundError
    from jfox.bookshelf.store import InvalidBundleError

    manifest_path = shelf_with_book.book_dir("sapiens") / "bundle" / "manifest.json"
    manifest_path.write_text("{ not valid json", encoding="utf-8")
    with pytest.raises(InvalidBundleError):
        shelf_with_book.read_bundle_manifest("sapiens")


def test_list_books_corrupt_tags_coerced(tmp_path):
    # cc-5：meta.json tags=null/非 list 不再崩、不再丢书，规整为 [] 照常列出
    import json as _json

    shelf = BookShelf(tmp_path)
    bad_dir = shelf.root / "bad"
    bad_dir.mkdir(parents=True)
    (bad_dir / "meta.json").write_text(
        _json.dumps({"slug": "bad", "title": "Bad", "added_at": "t", "tags": None}),
        encoding="utf-8",
    )
    good_dir = shelf.root / "good"
    good_dir.mkdir(parents=True)
    (good_dir / "meta.json").write_text(
        _json.dumps({"slug": "good", "title": "Good", "added_at": "t"}),
        encoding="utf-8",
    )
    books = {b.slug: b for b in shelf.list_books()}
    assert set(books) == {"bad", "good"}  # bad 不再被跳过
    assert books["bad"].tags == []  # null tags 规整为 []


def test_validate_slug_length_cap(tmp_path):
    # r3 cc-#20：slug 长度按字节算（CJK/emoji 每字 3-4 字节），上限 80 字节
    from jfox.bookshelf.store import InvalidBundleError

    BookShelf._validate_slug("a" * 80)  # 80 ASCII 字节，边界值合法
    with pytest.raises(InvalidBundleError):
        BookShelf._validate_slug("a" * 81)  # 81 ASCII 字节，超 1 字节
    # CJK：每个汉字 UTF-8 3 字节，28 个 = 84 字节，超 80
    with pytest.raises(InvalidBundleError):
        BookShelf._validate_slug("书" * 28)
    # 26 个汉字 = 78 字节，合法
    BookShelf._validate_slug("书" * 26)


def test_add_rejects_non_dict_meta_json(tmp_path, make_book_folder):
    """meta.json 非 dict（JSON list）→ InvalidBundleError，不抛 AttributeError（kimi#21）"""
    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="badmeta", with_meta=[1, 2, 3])  # JSON list，非 dict
    with pytest.raises(InvalidBundleError):
        shelf.add(folder, added_at="t")


def test_add_coerces_non_dict_source_in_meta(tmp_path, make_book_folder):
    """meta.json 的 source 非 dict → 覆为空 dict 再注入 original_*，不崩（kimi#21）"""
    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="badsrc", with_meta={"title": "X", "source": "notadict"})
    meta = shelf.add(folder, added_at="t")  # 不抛 AttributeError
    assert meta.source["original_file"]  # source 被规整、original_file 注入


def test_add_coerces_non_dict_distill_in_meta(tmp_path, make_book_folder):
    """meta.json 的 distill 非 dict（truthy list）→ 覆为空 dict，不抛 AttributeError（cc#1/kimi#22）"""
    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="baddistill", with_meta={"title": "X", "distill": [1, 2, 3]})
    meta = shelf.add(folder, added_at="t")  # 不抛 AttributeError
    assert meta.distill["status"] == "none"  # distill 被规整、normalize 给默认


def test_make_book_folder_flat_layout(make_book_folder):
    """fixture 的 flat 布局：manifest/pages/images 在 folder 顶层，无 bundle/ 包装。"""
    folder = make_book_folder(
        slug="flatbook",
        pages=2,
        layout="flat",
        with_process_files=True,
    )
    assert (folder / "manifest.json").exists()
    assert not (folder / "bundle").exists()
    assert (folder / "pages" / "p001.md").exists()
    assert (folder / "images" / "p001.jpg").exists()
    # 过程文件在顶层（sibling of manifest）
    assert (folder / "checkpoint.json").exists()
    assert (folder / "qa_report.json").exists()
    assert (folder / "qa_review.html").exists()


def test_detect_bundle_wrapped(tmp_path):
    from jfox.bookshelf.store import BookShelf

    folder = tmp_path / "src" / "w"
    (folder / "bundle").mkdir(parents=True)
    (folder / "bundle" / "manifest.json").write_text("{}", encoding="utf-8")
    assert BookShelf._detect_bundle(folder) == (folder / "bundle", "wrapped")


def test_detect_bundle_flat(tmp_path):
    from jfox.bookshelf.store import BookShelf

    folder = tmp_path / "src" / "f"
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text("{}", encoding="utf-8")
    assert BookShelf._detect_bundle(folder) == (folder, "flat")


def test_detect_bundle_wrapped_preferred_over_flat(tmp_path):
    # 两种都在时优先 wrapped（向后兼容）
    from jfox.bookshelf.store import BookShelf

    folder = tmp_path / "src" / "both"
    (folder / "bundle").mkdir(parents=True)
    (folder / "bundle" / "manifest.json").write_text("{}", encoding="utf-8")
    (folder / "manifest.json").write_text("{}", encoding="utf-8")
    assert BookShelf._detect_bundle(folder) == (folder / "bundle", "wrapped")


def test_detect_bundle_neither_raises(tmp_path):
    from jfox.bookshelf.store import BookShelf, InvalidBundleError

    folder = tmp_path / "src" / "empty"
    folder.mkdir(parents=True)
    with pytest.raises(InvalidBundleError):
        BookShelf._detect_bundle(folder)


def test_add_flat_layout_excludes_process_files(tmp_path, make_book_folder):
    # #349：扁平 bundle（含 checkpoint/qa_*）入库后，dest bundle/ 不含过程文件
    shelf = BookShelf(tmp_path)
    folder = make_book_folder(
        slug="sapiens",
        pages=2,
        layout="flat",
        with_process_files=True,
        with_original=False,
    )
    meta = shelf.add(folder, added_at="t")
    assert meta.slug == "sapiens"
    dest = shelf.book_dir("sapiens")
    # 白名单内容齐全
    assert (dest / "bundle" / "manifest.json").exists()
    assert (dest / "bundle" / "pages" / "p001.md").exists()
    assert (dest / "bundle" / "images" / "p001.jpg").exists()
    # 过程文件被排除
    assert not (dest / "bundle" / "checkpoint.json").exists()
    assert not (dest / "bundle" / "qa_report.json").exists()
    assert not (dest / "bundle" / "qa_review.html").exists()
    # 无原件（with_original=False 且无已知扩展名）
    assert meta.source["original_file"] == ""


def test_add_flat_layout_without_manifest_raises(tmp_path):
    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    bad = tmp_path / "src" / "noflat"
    bad.mkdir(parents=True)
    # 既无 bundle/manifest.json 也无 manifest.json
    with pytest.raises(InvalidBundleError):
        shelf.add(bad, added_at="t")


def test_add_wrapped_layout_still_works(tmp_path, make_book_folder):
    # 回归：包装布局照旧（向后兼容）
    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="wrap", pages=1, layout="wrapped")
    meta = shelf.add(folder, added_at="t")
    assert meta.slug == "wrap"
    assert (shelf.book_dir("wrap") / "bundle" / "pages" / "p001.md").exists()
    assert (shelf.book_dir("wrap") / "original.pdf").exists()


def test_add_original_flag_copies_external_pdf(tmp_path, make_book_folder):
    # #349：--original 指外部 sibling PDF（scan2book 未把原件纳入 bundle）
    shelf = BookShelf(tmp_path)
    folder = make_book_folder(
        slug="sapiens",
        pages=1,
        layout="flat",
        with_original=False,
        with_process_files=True,
    )
    external = tmp_path / "sibling.pdf"
    external.write_bytes(b"%PDF-1.4 external original")
    meta = shelf.add(folder, original=str(external), added_at="t")
    assert meta.source["original_file"] == "sibling.pdf"
    assert meta.source["original_sha256"]
    assert (shelf.book_dir("sapiens") / "sibling.pdf").exists()
    assert external.exists()  # 默认 copy 不删源


def test_add_original_flag_missing_raises(tmp_path, make_book_folder):
    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    folder = make_book_folder(
        slug="sapiens",
        pages=1,
        layout="flat",
        with_original=False,
    )
    with pytest.raises(InvalidBundleError):
        shelf.add(folder, original=str(tmp_path / "nope.pdf"), added_at="t")


def test_add_original_flag_overrides_auto_detect(tmp_path, make_book_folder):
    # --original 优先于自动探测（folder 里有 original.pdf 但 flag 指另一个）
    shelf = BookShelf(tmp_path)
    folder = make_book_folder(
        slug="sapiens",
        pages=1,
        layout="flat",
        with_original=True,
    )
    external = tmp_path / "override.epub"
    external.write_bytes(b"EPUB override")
    meta = shelf.add(folder, original=str(external), added_at="t")
    assert meta.source["original_file"] == "override.epub"  # flag 胜出，非 original.pdf


def test_add_move_flat_removes_consumed_keeps_process(tmp_path, make_book_folder):
    # #349：扁平 --move 只删消费项（manifest/pages/images + 原件），不动 sibling 过程文件
    shelf = BookShelf(tmp_path)
    folder = make_book_folder(
        slug="mv", pages=1, layout="flat", with_original=True, with_process_files=True
    )
    shelf.add(folder, move=True, added_at="t")
    # 消费项已删
    assert not (folder / "manifest.json").exists()
    assert not (folder / "pages").exists()
    assert not (folder / "images").exists()
    assert not (folder / "original.pdf").exists()
    # 过程文件保留（scan2book 产物，不该 bookshelf 清理）
    assert (folder / "checkpoint.json").exists()
    assert (folder / "qa_report.json").exists()
    assert (folder / "qa_review.html").exists()
    # 书已入库
    assert shelf.exists("mv")


def test_add_move_wrapped_still_removes_bundle_dir(tmp_path, make_book_folder):
    # 回归：包装 --move 仍整目录删 bundle/
    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="mvw", pages=1, layout="wrapped")
    shelf.add(folder, move=True, added_at="t")
    assert not (folder / "bundle").exists()
    assert not (folder / "original.pdf").exists()


def test_add_move_flat_when_folder_named_bundle_keeps_process_files(
    tmp_path,
    make_book_folder,
):
    # #349 C1 回归：flat 源文件夹恰叫 "bundle" 时，--move 不能 rmtree 整目录
    shelf = BookShelf(tmp_path)
    folder = make_book_folder(
        slug="bundle",
        pages=1,
        layout="flat",
        with_original=True,
        with_process_files=True,
    )
    assert folder.name == "bundle"
    shelf.add(folder, move=True, added_at="t")
    assert folder.exists()  # 文件夹还在（只删了消费项）
    assert not (folder / "manifest.json").exists()
    assert not (folder / "pages").exists()
    assert (folder / "checkpoint.json").exists()  # 过程文件保留
    assert (folder / "qa_review.html").exists()
    assert shelf.exists("bundle")


def test_add_move_original_inside_shelf_skips_unlink(tmp_path, make_book_folder):
    # #349 I1 回归：--original 指向书架内既有书的原件时，--move 不能删它
    shelf = BookShelf(tmp_path)
    folder_a = make_book_folder(slug="a", pages=1, layout="wrapped", with_original=True)
    shelf.add(folder_a, added_at="t")
    original_in_shelf = shelf.book_dir("a") / "original.pdf"
    assert original_in_shelf.exists()
    folder_b = make_book_folder(slug="b", pages=1, layout="flat", with_original=False)
    shelf.add(folder_b, original=str(original_in_shelf), move=True, added_at="t2")
    assert original_in_shelf.exists()  # 书 a 的原件未被 --move 删
    assert shelf.exists("b")


def test_add_original_rejects_symlink(tmp_path, make_book_folder):
    # cc r1 issue-2：--original 软链拒绝（cc-7 一致；resolve 会跟随软链，--move 会删目标真实文件）
    import os

    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="s", pages=1, layout="flat", with_original=False)
    real = tmp_path / "real.pdf"
    real.write_bytes(b"%PDF-1.4 real")
    link = tmp_path / "link.pdf"
    os.symlink(real, link)
    with pytest.raises(InvalidBundleError):
        shelf.add(folder, original=str(link), added_at="t")


def test_add_original_rejects_unknown_ext(tmp_path, make_book_folder):
    # cc r1 issue-3：--original 非已知原件扩展名拒绝（与 _find_original 白名单一致）
    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="s", pages=1, layout="flat", with_original=False)
    weird = tmp_path / "notes.txt"
    weird.write_text("not a book original")
    with pytest.raises(InvalidBundleError):
        shelf.add(folder, original=str(weird), added_at="t")


def test_add_original_rejects_reserved_basename(tmp_path, make_book_folder):
    # cc r1 issue-3：--original basename 冲撞 meta.json 拒绝（防 meta.save 覆盖致原件静默丢失）
    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="s", pages=1, layout="flat", with_original=False)
    fake = tmp_path / "x" / "meta.json"
    fake.parent.mkdir()
    fake.write_text("{}", encoding="utf-8")
    with pytest.raises(InvalidBundleError):
        shelf.add(folder, original=str(fake), added_at="t")


def _corrupt_manifest_page_count(folder, *, page_count: int = 1, keep_pages: int = 1) -> None:
    """将源 bundle 的 manifest.json 改坏为只记录部分页（模拟 scan2book 词典模式漂移）。"""
    import json

    manifest_path = folder / "bundle" / "manifest.json"
    if not manifest_path.exists():
        manifest_path = folder / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["page_count"] = page_count
    manifest["pages"] = manifest.get("pages", [])[:keep_pages]
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")


def test_add_detects_drift_and_reconcile_repairs_on_ingest(tmp_path, make_book_folder):
    """#360：默认 add 保留源 manifest 并可检出漂移；add(reconcile=True) 入库即修平。"""
    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="dict-ak", title="Dictionary A-K", pages=4)
    _corrupt_manifest_page_count(folder, page_count=1, keep_pages=1)

    meta = shelf.add(folder, added_at="t1")
    assert meta.book["page_count"] == 1
    drift = shelf.check_manifest_drift("dict-ak")
    assert drift is not None
    assert drift["manifest_page_count"] == 1
    assert drift["manifest_pages_len"] == 1
    assert drift["actual_page_count"] == 4

    meta_reconciled = shelf.add(folder, force=True, reconcile=True, added_at="t2")
    assert meta_reconciled.book["page_count"] == 4
    assert shelf.check_manifest_drift("dict-ak") is None
    repaired_manifest = shelf.read_bundle_manifest("dict-ak")
    assert repaired_manifest["page_count"] == 4
    assert len(repaired_manifest["pages"]) == 4


def test_fix_repairs_drifted_book_and_is_idempotent(tmp_path, make_book_folder):
    """#360：BookShelf.fix 重建 manifest.pages 与 page_count，同步 meta.json，二次调用幂等。"""
    from jfox.bookshelf.store import BookNotFoundError

    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="dict-lz", title="Dictionary L-Z", pages=5)
    _corrupt_manifest_page_count(folder, page_count=2, keep_pages=2)
    shelf.add(folder, added_at="t1")

    # 模拟用户已为 meta 标过 tags/distill，fix 必须完整保留
    meta = shelf.get("dict-lz")
    meta.tags = ["english", "dictionary"]
    meta.distill = {"status": "partial", "reference_notes": ["n1"]}
    meta.save(shelf.meta_path("dict-lz"))

    summary = shelf.fix("dict-lz")
    assert summary["slug"] == "dict-lz"
    assert summary["old_page_count"] == 2
    assert summary["new_page_count"] == 5
    assert summary["changed"] is True

    updated_meta = shelf.get("dict-lz")
    assert updated_meta.book["page_count"] == 5
    assert updated_meta.tags == ["english", "dictionary"]
    assert updated_meta.distill == {"status": "partial", "reference_notes": ["n1"]}

    updated_manifest = shelf.read_bundle_manifest("dict-lz")
    assert updated_manifest["page_count"] == 5
    assert [p["page"] for p in updated_manifest["pages"]] == [1, 2, 3, 4, 5]
    assert updated_manifest["pages"][0]["chars"] == len("# page 1\n第 1 页内容")
    assert updated_manifest["pages"][0]["has_image"] is True
    assert shelf.check_manifest_drift("dict-lz") is None

    # 二次修复幂等
    second = shelf.fix("dict-lz")
    assert second["changed"] is False
    assert second["new_page_count"] == 5

    with pytest.raises(BookNotFoundError):
        shelf.fix("nonexistent-book")


def test_fix_and_reconcile_refuse_wiping_manifest_when_pages_dir_missing(
    tmp_path, make_book_folder
):
    """#360 CR：bundle/pages 缺失或空而 manifest 记录 >0 页时，fix 与 add --reconcile 拒绝清零。"""
    import shutil

    from jfox.bookshelf.store import InvalidBundleError

    shelf = BookShelf(tmp_path)
    folder = make_book_folder(slug="empty-pages", title="Empty Pages", pages=3)
    shelf.add(folder, added_at="t1")

    # 删除已入库书的 bundle/pages → fix 必须拒绝覆盖，保留原 manifest
    shutil.rmtree(shelf.book_dir("empty-pages") / "bundle" / "pages")
    with pytest.raises(InvalidBundleError, match="拒绝清空"):
        shelf.fix("empty-pages")
    assert shelf.read_bundle_manifest("empty-pages")["page_count"] == 3
    assert shelf.get("empty-pages").book["page_count"] == 3

    # 源文件夹缺 pages/ 时 add --reconcile 也拒绝入库清零
    bad_src = make_book_folder(slug="bad-reconcile", title="Bad Reconcile", pages=3)
    shutil.rmtree(bad_src / "bundle" / "pages")
    with pytest.raises(InvalidBundleError, match="拒绝 --reconcile"):
        shelf.add(bad_src, reconcile=True, added_at="t2")
    assert not shelf.exists("bad-reconcile")


def test_fix_fills_missing_meta_page_count_from_user_meta(tmp_path, make_book_folder):
    """#360 CR：用户自带 meta.json 缺 book.page_count 时，check 识别漂移且 fix 补写。"""
    shelf = BookShelf(tmp_path)
    folder = make_book_folder(
        slug="user-meta-no-count",
        title="Custom Meta",
        pages=3,
        with_meta={"title": "Custom Meta", "book": {}},
    )
    shelf.add(folder, added_at="t1")
    drift = shelf.check_manifest_drift("user-meta-no-count")
    assert drift is not None
    assert drift["meta_page_count"] is None

    summary = shelf.fix("user-meta-no-count")
    assert summary["changed"] is True
    assert summary["old_page_count"] is None
    assert summary["new_page_count"] == 3
    assert shelf.get("user-meta-no-count").book["page_count"] == 3
    assert shelf.check_manifest_drift("user-meta-no-count") is None
