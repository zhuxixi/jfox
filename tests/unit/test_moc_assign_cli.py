"""jfox moc assign CLI 契约与参数校验测试（#751）。

Naming discipline: keep filenames and test function names free of conftest
auto-mark keywords so Fast CI selects 100% of tests here.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from jfox.cli import app
from jfox.moc import MocDiagnoseError
from jfox.moc.cli import moc_app

pytestmark = [pytest.mark.unit, pytest.mark.fast]

runner = CliRunner()
root_runner = CliRunner()
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _sample_payload(decision: str = "auto_mount", reason: str | None = None) -> dict:
    rec = (
        {
            "moc_id": "m_a",
            "title": "MOC Alpha",
            "score": 0.82,
            "covered_share": 0.91,
            "semantic_vote": 2.4,
            "link_vote": 0.25,
            "support_count": 4,
            "member_count": 20,
            "evidence_neighbors": [
                {
                    "id": "p1",
                    "title": "Alpha 1",
                    "similarity": 0.88,
                    "sources": ["mknn", "link"],
                    "weight": 0.95,
                }
            ],
        }
        if decision in {"auto_mount", "suggest"}
        else None
    )
    return {
        "success": True,
        "kb": "jfox",
        "mode": "note_id",
        "target": {"note_id": "p0", "title": "Alpha 0"},
        "decision": decision,
        "unavailable_reason": reason,
        "recommended_moc": rec,
        "margin": 0.62 if rec else 0.0,
        "candidates": [rec] if rec else [],
        "params": {
            "k": 15,
            "link_weight": 0.5,
            "top": 5,
            "include_overview": False,
            "auto_min_score": 0.6,
            "auto_min_margin": 0.25,
            "auto_min_support": 3,
            "suggest_min_score": 0.25,
            "suggest_min_support": 2,
        },
        "stats": {
            "live_permanent_count": 100,
            "candidate_moc_count": 6,
            "excluded_overview_mocs": [],
            "already_in_mocs": [],
            "mutual_neighbor_count": 6,
            "explicit_link_count": 1,
            "total_weight": 3.2,
            "covered_weight": 2.9,
        },
        "warnings": [],
    }


def test_moc_help_registers_assign_command() -> None:
    result = root_runner.invoke(app, ["moc", "--help"])
    assert result.exit_code == 0
    plain = _strip_ansi(result.output)
    assert "assign" in plain


def test_moc_assign_help_exposes_expected_options() -> None:
    result = root_runner.invoke(app, ["moc", "assign", "--help"])
    assert result.exit_code == 0
    plain = _strip_ansi(result.output)
    for opt in (
        "--note-id",
        "--content-file",
        "--content",
        "--title",
        "--link-id",
        "--exclude-id",
        "--k",
        "--link-weight",
        "--top",
        "--include-overview",
        "--kb",
        "--json",
    ):
        assert opt in plain


def test_assign_rejects_missing_or_conflicting_inputs() -> None:
    res_none = runner.invoke(moc_app, ["assign", "--json"])
    assert res_none.exit_code == 1
    assert json.loads(res_none.output)["success"] is False

    res_both = runner.invoke(moc_app, ["assign", "--note-id", "p0", "--content", "abc", "--json"])
    assert res_both.exit_code == 1
    assert "exactly one" in json.loads(res_both.output)["error"]

    res_title = runner.invoke(moc_app, ["assign", "--note-id", "p0", "--title", "T", "--json"])
    assert res_title.exit_code == 1
    assert "cannot be combined" in json.loads(res_title.output)["error"]


def test_assign_rejects_invalid_numeric_options_and_format() -> None:
    for args in (
        ["assign", "--note-id", "p0", "--k", "0", "--json"],
        ["assign", "--note-id", "p0", "--link-weight", "-0.1", "--json"],
        ["assign", "--note-id", "p0", "--link-weight", "nan", "--json"],
        ["assign", "--note-id", "p0", "--top", "0", "--json"],
        ["assign", "--note-id", "p0", "--format", "csv"],
    ):
        res = runner.invoke(moc_app, args)
        assert res.exit_code == 1


def test_assign_unreadable_content_file_exits_1(tmp_path: Path) -> None:
    missing = tmp_path / "missing.md"
    res = runner.invoke(moc_app, ["assign", "--content-file", str(missing), "--json"])
    assert res.exit_code == 1
    payload = json.loads(res.output)
    assert payload["success"] is False
    assert "cannot read content file" in payload["error"]


def test_assign_note_id_json_and_table_output_passthrough() -> None:
    captured: dict = {}

    def _fake_assign(cfg, **kwargs):
        captured.update(kwargs)
        return _sample_payload("auto_mount")

    with patch("jfox.moc.cli.assign_moc_for_note", side_effect=_fake_assign):
        res_json = runner.invoke(
            moc_app,
            [
                "assign",
                "--note-id",
                "p0",
                "--k",
                "12",
                "--link-weight",
                "0.3",
                "--top",
                "3",
                "--include-overview",
                "--json",
            ],
        )
        assert res_json.exit_code == 0
        parsed = json.loads(res_json.output)
        assert parsed["success"] is True
        assert parsed["decision"] == "auto_mount"
        assert parsed["recommended_moc"]["moc_id"] == "m_a"
        assert captured["note_id"] == "p0"
        assert captured["k"] == 12
        assert captured["link_weight"] == 0.3
        assert captured["top"] == 3
        assert captured["include_overview"] is True

        res_table = runner.invoke(moc_app, ["assign", "--note-id", "p0"])
        assert res_table.exit_code == 0
        assert "Decision: auto_mount" in res_table.output
        assert "MOC Alpha" in res_table.output


def test_assign_draft_content_file_passes_links_and_exclude_id(tmp_path: Path) -> None:
    draft_file = tmp_path / "draft.md"
    draft_file.write_text("草稿正文 [[Alpha 1]]", encoding="utf-8")
    captured: dict = {}

    def _fake_assign(cfg, **kwargs):
        captured.update(kwargs)
        return _sample_payload("none")

    with patch("jfox.moc.cli.assign_moc_for_note", side_effect=_fake_assign):
        res = runner.invoke(
            moc_app,
            [
                "assign",
                "--title",
                "草稿标题",
                "--content-file",
                str(draft_file),
                "--link-id",
                "p1",
                "--link-id",
                "p2",
                "--exclude-id",
                "p9",
                "--json",
            ],
        )

    assert res.exit_code == 0
    assert json.loads(res.output)["decision"] == "none"
    assert captured["title"] == "草稿标题"
    assert captured["content"] == "草稿正文 [[Alpha 1]]"
    assert list(captured["link_ids"]) == ["p1", "p2"]
    assert captured["exclude_id"] == "p9"


def test_assign_unavailable_exits_0_while_service_error_exits_1() -> None:
    with patch(
        "jfox.moc.cli.assign_moc_for_note",
        return_value=_sample_payload("unavailable", reason="daemon offline"),
    ):
        res_unavail = runner.invoke(moc_app, ["assign", "--content", "abc", "--json"])
    assert res_unavail.exit_code == 0
    data = json.loads(res_unavail.output)
    assert data["success"] is True
    assert data["decision"] == "unavailable"
    assert data["unavailable_reason"] == "daemon offline"

    with patch(
        "jfox.moc.cli.assign_moc_for_note",
        side_effect=MocDiagnoseError("corrupt index"),
    ):
        res_err = runner.invoke(moc_app, ["assign", "--note-id", "p0", "--json"])
    assert res_err.exit_code == 1
    err = json.loads(res_err.output)
    assert err["success"] is False
    assert "corrupt index" in err["error"]
