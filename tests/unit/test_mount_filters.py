"""Issue #536 单元测试：目录过滤规则、远程 URL 识别与标准 frontmatter 解析 (A1)。"""

from __future__ import annotations

from jfox.mount.filters import (
    compute_filter_signature,
    is_remote_git_url,
    iter_mounted_markdown_files,
    load_mounted_note,
    match_mount_path,
)


def test_match_mount_path_excludes_internal_dirs_and_non_md():
    assert match_mount_path("notes/permanent/20260101-a.md") is True
    assert match_mount_path("shared/design.md") is True
    assert match_mount_path("shared/image.png") is False
    assert match_mount_path(".git/HEAD.md") is False
    assert match_mount_path(".zk/notes/a.md") is False
    assert match_mount_path("bookshelf/book/page.md") is False


def test_match_mount_path_exclude_overrides_include():
    inc = ["shared/**", "hosts/**"]
    exc = ["hosts/desktop/**", "**/secret-*.md"]

    assert match_mount_path("shared/arch.md", inc, exc) is True
    assert match_mount_path("hosts/laptop/status.md", inc, exc) is True
    assert match_mount_path("hosts/desktop/status.md", inc, exc) is False
    assert match_mount_path("shared/secret-note.md", inc, exc) is False
    assert match_mount_path("other/random.md", inc, exc) is False


def test_filter_signature_is_order_independent_and_sensitive_to_changes():
    sig1 = compute_filter_signature(["b/**", "a/**"], ["x/**"])
    sig2 = compute_filter_signature(["a/**", "b/**"], ["x/**"])
    sig3 = compute_filter_signature(["a/**", "b/**"], ["y/**"])
    assert sig1 == sig2
    assert sig1 != sig3


def test_is_remote_git_url_handles_ssh_https_and_windows_paths():
    assert is_remote_git_url("https://github.com/user/kb.git") is True
    assert is_remote_git_url("git@github.com:user/kb.git") is True
    assert is_remote_git_url("ssh://git@host/repo.git") is True
    assert is_remote_git_url("/home/user/kb-repo") is False
    assert is_remote_git_url("C:\\Users\\demo\\kb") is False
    assert is_remote_git_url("D:/work/kb") is False


def test_load_mounted_note_accepts_frontmatter_and_skips_plain_md(tmp_path):
    valid = tmp_path / "shared" / "20261222000001-design.md"
    valid.parent.mkdir(parents=True)
    valid.write_text(
        "---\nid: '20261222000001'\ntitle: Arch Note\ntype: permanent\ntags: [arch]\n---\n\n# Arch Note\n\nBody\n",
        encoding="utf-8",
    )
    readme = tmp_path / "README.md"
    readme.write_text("# My Repo\n\nJust a readme without frontmatter.\n", encoding="utf-8")
    no_id = tmp_path / "shared" / "draft.md"
    no_id.write_text("---\ntitle: No ID\n---\n\nMissing id\n", encoding="utf-8")

    note = load_mounted_note(valid)
    assert note is not None
    assert note.id == "20261222000001"
    assert note.title == "Arch Note"
    assert load_mounted_note(readme) is None
    assert load_mounted_note(no_id) is None

    found = iter_mounted_markdown_files(tmp_path, exclude_patterns=["README.md"])
    assert [rel for rel, _ in found] == ["shared/20261222000001-design.md", "shared/draft.md"]
