"""bookshelf CLI 集成测试（subprocess via cli_fast）。"""

import subprocess
import sys


def test_add_json(cli_fast, make_book_folder):
    folder = make_book_folder(slug="sapiens", title="Sapiens", pages=3)
    result = cli_fast.run("bookshelf", "add", str(folder))
    assert result.success, result.stderr
    data = result.json()
    assert data["success"] is True
    assert data["slug"] == "sapiens"
    assert data["title"] == "Sapiens"
    assert data["page_count"] == 3


def test_add_collision_rejected(cli_fast, make_book_folder):
    r1 = cli_fast.run("bookshelf", "add", str(make_book_folder(slug="dup", pages=1)))
    assert r1.success, r1.stderr
    result = cli_fast.run("bookshelf", "add", str(make_book_folder(slug="dup", pages=1)))
    assert not result.success
    err = (result.json() or {}).get("error", "")
    assert "已存在" in err


def test_add_force(cli_fast, make_book_folder):
    r1 = cli_fast.run("bookshelf", "add", str(make_book_folder(slug="dup", title="Old", pages=1)))
    assert r1.success, r1.stderr
    r2 = cli_fast.run(
        "bookshelf", "add", str(make_book_folder(slug="dup", title="New", pages=2)), "--force"
    )
    assert r2.success, r2.stderr
    listing = cli_fast.run("bookshelf", "list").json()
    book = [b for b in listing["books"] if b["slug"] == "dup"][0]
    assert book["title"] == "New"


def test_list_empty(cli_fast):
    data = cli_fast.run("bookshelf", "list").json()
    assert data["total"] == 0
    assert data["books"] == []


def test_list_after_add(cli_fast, make_book_folder):
    cli_fast.run("bookshelf", "add", str(make_book_folder(slug="a", title="Aaa", pages=2)))
    cli_fast.run("bookshelf", "add", str(make_book_folder(slug="b", title="Bbb", pages=4)))
    data = cli_fast.run("bookshelf", "list").json()
    assert {b["slug"] for b in data["books"]} == {"a", "b"}


def test_show_meta_json(cli_fast, make_book_folder):
    cli_fast.run(
        "bookshelf", "add", str(make_book_folder(slug="sapiens", title="Sapiens", pages=3))
    )
    data = cli_fast.run("bookshelf", "show", "sapiens").json()
    assert data["slug"] == "sapiens"
    assert data["title"] == "Sapiens"
    assert data["book"]["page_count"] == 3
    assert isinstance(data["pages"], list)
    assert len(data["pages"]) == 3
    assert data["pages"][0]["page"] == 1


def test_show_page_json(cli_fast, make_book_folder):
    cli_fast.run("bookshelf", "add", str(make_book_folder(slug="sapiens", pages=3)))
    data = cli_fast.run("bookshelf", "show", "sapiens", "--page", "1").json()
    assert data["page"] == 1
    assert "第 1 页内容" in data["content"]


def test_show_missing(cli_fast):
    result = cli_fast.run("bookshelf", "show", "nope")
    assert not result.success


def test_remove_yes(cli_fast, make_book_folder):
    cli_fast.run("bookshelf", "add", str(make_book_folder(slug="rm", pages=2)))
    result = cli_fast.run("bookshelf", "remove", "rm", "--yes")
    assert result.success
    assert result.json()["removed"] is True
    data = cli_fast.run("bookshelf", "list").json()
    assert all(b["slug"] != "rm" for b in data["books"])


def test_remove_missing(cli_fast):
    result = cli_fast.run("bookshelf", "remove", "nope", "--yes")
    assert not result.success


def test_bookshelf_help_registered(cli_fast):
    """bookshelf 子命令已注册且 --help 列出 add/list/show/remove。

    --help 是 eager，会短路 ZKCLI 自动追加的 --json，直接打印 help 文本。
    使用 raw subprocess 避免 cli_fast 自动添加 --kb 导致解析错误。
    """
    result = subprocess.run(
        [sys.executable, "-m", "jfox", "bookshelf", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0
    stdout = result.stdout
    for cmd in ("add", "list", "show", "fix", "remove"):
        assert cmd in stdout


def test_add_original_flag_cli(cli_fast, make_book_folder, tmp_path):
    folder = make_book_folder(
        slug="sapiens",
        pages=1,
        layout="flat",
        with_original=False,
        with_process_files=True,
    )
    external = tmp_path / "sibling.pdf"
    external.write_bytes(b"%PDF-1.4 cli original")
    r = cli_fast.run("bookshelf", "add", str(folder), "--original", str(external))
    assert r.success, r.stderr
    data = r.json()
    assert data["success"] is True
    assert data["slug"] == "sapiens"


def test_add_flat_layout_cli(cli_fast, make_book_folder):
    # 扁平 bundle（无原件）CLI 跑通，stderr 给出 ⚠️ 未找到原件提示
    folder = make_book_folder(
        slug="noflat",
        pages=2,
        layout="flat",
        with_original=False,
        with_process_files=True,
    )
    r = cli_fast.run("bookshelf", "add", str(folder))
    assert r.success, r.stderr
    assert r.json()["slug"] == "noflat"
    assert "未找到原件" in r.stderr


def test_emit_json_long_path_not_wrapped(capsys):
    """regression #336: rich 默认按 80 列折行，曾在 windows CI 把长 path 折进 JSON
    字符串内部（插入换行），破坏 json.loads。soft_wrap=True 后须保持可解析。"""
    import json as _stdjson

    from jfox.bookshelf.cli import _emit_json

    long_path = "/" + "x" * 100 + "/bookshelf/sapiens"
    _emit_json({"success": True, "slug": "sapiens", "path": long_path})
    out = capsys.readouterr().out
    data = _stdjson.loads(out)  # 不应抛 JSONDecodeError
    assert data["path"] == long_path


def test_add_warns_on_drift_and_fix_cli_repairs(cli_fast, make_book_folder):
    """#360：CLI add 检测到 manifest 漂移时输出 warning + drift；fix 修复后 show/list 恢复准确。"""
    import json as _stdjson

    folder = make_book_folder(slug="drifted", title="Drifted Book", pages=4)
    manifest_path = folder / "bundle" / "manifest.json"
    manifest = _stdjson.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["page_count"] = 1
    manifest["pages"] = manifest["pages"][:1]
    manifest_path.write_text(_stdjson.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    add_res = cli_fast.run("bookshelf", "add", str(folder))
    assert add_res.success, add_res.stderr
    # JSON 模式漂移告警进 JSON warning/drift 字段，不污染 stderr（满足 2>&1 | jq）
    assert "manifest 页数" not in add_res.stderr
    add_data = add_res.json()
    assert add_data["success"] is True
    assert add_data["page_count"] == 1
    assert add_data["drift"]["actual_page_count"] == 4
    assert "jfox bookshelf fix drifted" in add_data["warning"]

    fix_res = cli_fast.run("bookshelf", "fix", "drifted")
    assert fix_res.success, fix_res.stderr
    fix_data = fix_res.json()
    assert fix_data["success"] is True
    assert fix_data["old_page_count"] == 1
    assert fix_data["new_page_count"] == 4
    assert fix_data["changed"] is True

    show_data = cli_fast.run("bookshelf", "show", "drifted").json()
    assert show_data["book"]["page_count"] == 4
    assert len(show_data["pages"]) == 4


def test_add_non_utf8_page_does_not_fail_already_ingested_book(cli_fast, make_book_folder):
    """#360 CR：只读漂移校验遇非 UTF-8 页面只记录 warning，不让已入库的 add 报失败。"""
    folder = make_book_folder(slug="latin1-book", title="Latin1", pages=2)
    (folder / "bundle" / "pages" / "p001.md").write_bytes(b"\xff\xfe bad utf8")

    add_res = cli_fast.run("bookshelf", "add", str(folder))
    assert add_res.success, add_res.stderr
    data = add_res.json()
    assert data["success"] is True
    assert data["slug"] == "latin1-book"
    assert "漂移校验失败" in data["warning"]
    assert "漂移校验失败" not in add_res.stderr


def test_add_empty_pages_warning_does_not_suggest_fix(cli_fast, make_book_folder):
    """#360 CR：bundle/pages 缺失致实际页数=0 时，告警不引导用户跑 fix。"""
    import shutil

    folder = make_book_folder(slug="no-pages", title="No Pages", pages=3)
    shutil.rmtree(folder / "bundle" / "pages")

    add_res = cli_fast.run("bookshelf", "add", str(folder))
    assert add_res.success, add_res.stderr
    data = add_res.json()
    assert data["drift"]["actual_page_count"] == 0
    assert "不可用 fix" in data["warning"]
    assert "jfox bookshelf fix" not in data["warning"]


def test_add_reconcile_flag_cli_and_fix_missing(cli_fast, make_book_folder):
    """#360：add --reconcile 入库即修平不报漂移；fix 不存在 slug 返回结构化失败。"""
    import json as _stdjson

    folder = make_book_folder(slug="reconciled-book", title="Reconciled", pages=3)
    manifest_path = folder / "bundle" / "manifest.json"
    manifest = _stdjson.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["page_count"] = 1
    manifest["pages"] = manifest["pages"][:1]
    manifest_path.write_text(_stdjson.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    add_res = cli_fast.run("bookshelf", "add", str(folder), "--reconcile")
    assert add_res.success, add_res.stderr
    data = add_res.json()
    assert data["success"] is True
    assert data["page_count"] == 3
    assert data["reconciled"] is True
    assert "drift" not in data

    missing_res = cli_fast.run("bookshelf", "fix", "nope-missing")
    assert not missing_res.success
    err = missing_res.json()
    assert err is not None and err["success"] is False
