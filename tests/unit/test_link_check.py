"""Unit tests for read-only dangling wiki-link check and classification (#573).

Naming avoids tests/conftest.py auto-mark substrings so CI Fast runs every test.
"""

import json
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jfox.cli import app
from jfox.config import config
from jfox.link_check import (
    CATEGORY_ELLIPSIS_TRUNCATION,
    CATEGORY_HASH_TRUNCATION,
    CATEGORY_MISSING,
    CATEGORY_SLUG_DRIFT,
    CATEGORY_TYPO_OR_PUNCTUATION,
    scan_dangling_links,
)
from jfox.models import Note, NoteType
from jfox.note import save_note
from jfox.note_index import reset_note_index

pytestmark = [pytest.mark.unit, pytest.mark.fast]

runner = CliRunner()


def _setup_temp_kb(tmp_path: Path, monkeypatch) -> Path:
    kb_dir = tmp_path / "kb"
    kb_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "base_dir", kb_dir)
    config.__post_init__()
    config.ensure_dirs()
    reset_note_index()
    return kb_dir


def _add_note(
    note_id: str, title: str, content: str, note_type: NoteType = NoteType.PERMANENT
) -> Path:
    now = datetime(2026, 1, 1, 0, 0, 0)
    n = Note(id=note_id, title=title, content=content, type=note_type, created=now, updated=now)
    assert save_note(n) is True
    assert n.filepath is not None
    reset_note_index()
    return Path(n.filepath)


class TestLinkCheckExclusionsAndScope:
    """Exclusions, folded long titles, self-links, and scope self-description."""

    def test_ignores_code_blocks_inline_code_comments_and_self_links(self, tmp_path, monkeypatch):
        _setup_temp_kb(tmp_path, monkeypatch)
        long_title = (
            "这是一个非常非常长以至于 yaml dump 会按八十列自动折行的中文笔记标题"
            "用来验证不会像手写脚本那样误判为悬空链接"
        )
        _add_note("20260101000001", long_title, "目标正文")
        _add_note(
            "20260101000002",
            "引用方笔记",
            "\n".join(
                [
                    f"正常链接：[[{long_title}]]",
                    "自链：[[引用方笔记]] 和 [[20260101000002]]",
                    "行内代码：`[[inline_fake_target]]`",
                    "<!-- HTML 注释里的 [[comment_fake_target]] -->",
                    "```markdown",
                    "[[fenced_fake_target]]",
                    "```",
                ]
            ),
        )

        report = scan_dangling_links()
        assert report.dangling_targets_count == 0
        assert report.dangling_references_count == 0
        assert report.total_references == 1
        assert report.resolved_references == 1
        assert report.scope["note_source"] == "note_index"
        assert report.scope["notes_scanned"] == 2
        assert report.scope["disk_notes_total"] == 2
        assert report.scope["self_links_filtered"] is True
        assert set(report.scope["exclusions"]) == {
            "fenced_code_block",
            "html_comment",
            "inline_code",
        }


class TestLinkCheckCategories:
    """All five dangling categories and ambiguity guards."""

    def test_classifies_all_five_categories_and_builds_fix_hints(self, tmp_path, monkeypatch):
        _setup_temp_kb(tmp_path, monkeypatch)
        _add_note("20260101000010", "Zettelkasten Method Guide", "body")
        _add_note("20260101000011", "关于知识库架构设计的完整复盘记录", "body")
        _add_note("20260101000012", "Python 异步编程实践笔记", "body")
        _add_note("20260101000013", "Daemon 常驻检索", "body")

        src_path = _add_note(
            "20260101000099",
            "汇总页",
            "\n".join(
                [
                    "slug 漂移：[[zettelkasten-method-guide]]",
                    "省略号截断：[[关于知识库架构设计的完整…]]",
                    "错别字：[[Python 异步编程实饯笔记]]",
                    "含井号截断：[[daemon-常驻检索#小节]]",
                    "彻底缺失：[[从未创建过的主题意图]]",
                    "重复出现一次缺失：[[从未创建过的主题意图]]",
                ]
            ),
        )
        before_text = src_path.read_text(encoding="utf-8")

        report = scan_dangling_links()
        assert report.dangling_targets_count == 5
        assert report.dangling_references_count == 6
        # Verify strictly read-only
        assert src_path.read_text(encoding="utf-8") == before_text

        by_target = {item.target: item for item in report.dangling_targets}

        slug = by_target["zettelkasten-method-guide"]
        assert slug.category == CATEGORY_SLUG_DRIFT
        assert slug.suggested_target == "Zettelkasten Method Guide"
        assert slug.suggested_target_id == "20260101000010"

        ellipsis = by_target["关于知识库架构设计的完整…"]
        assert ellipsis.category == CATEGORY_ELLIPSIS_TRUNCATION
        assert ellipsis.suggested_target == "关于知识库架构设计的完整复盘记录"
        assert ellipsis.suggested_target_id == "20260101000011"

        typo = by_target["Python 异步编程实饯笔记"]
        assert typo.category == CATEGORY_TYPO_OR_PUNCTUATION
        assert typo.suggested_target == "Python 异步编程实践笔记"
        assert typo.suggested_target_id == "20260101000012"

        hash_item = by_target["daemon-常驻检索#小节"]
        assert hash_item.category == CATEGORY_HASH_TRUNCATION
        assert hash_item.suggested_target == "Daemon 常驻检索"
        assert hash_item.suggested_target_id == "20260101000013"

        missing = by_target["从未创建过的主题意图"]
        assert missing.category == CATEGORY_MISSING
        assert missing.count == 2
        assert missing.referencing_ids == ["20260101000099"]
        assert missing.suggested_target is None

        # Fix hints only include high-confidence fixable targets (4 of 5)
        assert len(report.suggestions) == 4
        assert {s.category for s in report.suggestions} == {
            CATEGORY_SLUG_DRIFT,
            CATEGORY_ELLIPSIS_TRUNCATION,
            CATEGORY_TYPO_OR_PUNCTUATION,
            CATEGORY_HASH_TRUNCATION,
        }

    def test_ambiguous_ellipsis_prefix_does_not_guess_target(self, tmp_path, monkeypatch):
        _setup_temp_kb(tmp_path, monkeypatch)
        _add_note("20260101000020", "共享前缀标题第一篇", "body")
        _add_note("20260101000021", "共享前缀标题第二篇", "body")
        _add_note("20260101000022", "引用者", "见 [[共享前缀标题…]]")

        report = scan_dangling_links()
        assert report.dangling_targets_count == 1
        item = report.dangling_targets[0]
        assert item.category == CATEGORY_ELLIPSIS_TRUNCATION
        assert item.suggested_target is None
        assert report.suggestions == []


class TestCheckLinksCli:
    """CLI wiring for `jfox check --links` and `--suggest-fix`."""

    def test_cli_json_and_table_with_dangling_links(self, tmp_path, monkeypatch):
        _setup_temp_kb(tmp_path, monkeypatch)
        _add_note("20260101000030", "Clean Architecture Guide", "body")
        src = _add_note(
            "20260101000031",
            "Source Note",
            "See [[clean-architecture-guide]] and [[Totally Missing [Tag]]].",
        )
        original = src.read_text(encoding="utf-8")

        res_json = runner.invoke(app, ["check", "--links", "--suggest-fix", "--json"])
        # Report command contract: success=True with exit code 1 when dangling links exist
        assert res_json.exit_code == 1
        data = json.loads(res_json.output)
        assert data["success"] is True
        assert data["dangling_targets_count"] == 2
        assert data["scope"]["note_source"] == "note_index"
        assert len(data["suggestions"]) == 1
        assert data["suggestions"][0]["current_link"] == "[[clean-architecture-guide]]"
        assert data["suggestions"][0]["suggested_target"] == "Clean Architecture Guide"

        # Table mode must also handle brackets in link text safely without Rich markup crashes
        res_table = runner.invoke(app, ["check", "--links", "--suggest-fix"])
        assert res_table.exit_code == 1
        assert "Dangling Wiki-Links" in res_table.output
        assert "Suggested Fixes" in res_table.output
        assert src.read_text(encoding="utf-8") == original

    def test_cli_clean_kb_exits_zero(self, tmp_path, monkeypatch):
        _setup_temp_kb(tmp_path, monkeypatch)
        _add_note("20260101000040", "Target Note", "body")
        _add_note("20260101000041", "Good Note", "Links to [[Target Note]]")

        res = runner.invoke(app, ["check", "--links", "--json"])
        assert res.exit_code == 0
        data = json.loads(res.output)
        assert data["success"] is True
        assert data["dangling_targets_count"] == 0
        assert "suggestions" not in data

    def test_cli_rejects_clean_combined_with_links(self, tmp_path, monkeypatch):
        _setup_temp_kb(tmp_path, monkeypatch)

        res_json = runner.invoke(app, ["check", "--links", "--clean", "--json"])
        assert res_json.exit_code == 1
        data = json.loads(res_json.output)
        assert data["success"] is False
        assert "--clean" in data["error"]

        res_table = runner.invoke(app, ["check", "--links", "--clean"])
        assert res_table.exit_code == 2

    def test_cli_fix_flag_implies_links_and_default_check_unchanged(self, tmp_path, monkeypatch):
        _setup_temp_kb(tmp_path, monkeypatch)
        _add_note("20260101000050", "Alpha Topic", "Links to [[Nonexistent Target]]")

        # Default `jfox check --json` still checks empty/corrupt files only (0 file issues)
        default_res = runner.invoke(app, ["check", "--json"])
        assert default_res.exit_code == 0
        default_data = json.loads(default_res.output)
        assert default_data["success"] is True
        assert default_data["total"] == 0
        assert "dangling_targets" not in default_data

        # `--suggest-fix` alone implicitly enables `--links`
        fix_res = runner.invoke(app, ["check", "--suggest-fix", "--json"])
        assert fix_res.exit_code == 1
        fix_data = json.loads(fix_res.output)
        assert fix_data["success"] is True
        assert fix_data["dangling_targets_count"] == 1
        assert "suggestions" in fix_data
