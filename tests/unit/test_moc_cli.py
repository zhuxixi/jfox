"""MOC 密度诊断命令的快速测试。"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from jfox import __version__
from jfox.cli import app
from jfox.moc.cli import moc_app, report_to_dict
from jfox.moc.cluster import (
    ClusterMember,
    ClusterSummary,
    CoverageReport,
    MocDiagnoseError,
    MocDiagnoseReport,
    OrphanNote,
    OrphanSummary,
    ResolutionSummary,
    SuggestedReport,
)

runner = CliRunner()
root_runner = CliRunner()


def _report() -> MocDiagnoseReport:
    member = ClusterMember(id="1", title="Alpha", link_degree=2, mean_similarity=0.9)
    return MocDiagnoseReport(
        coverage=CoverageReport(
            filesystem=5,
            vector=7,
            vector_orphans=2,
            archived_in_index=2,
            bm25=4,
            bm25_coverage_ratio=0.8,
            warnings=["Vector index contains 2 permanent orphan(s)"],
        ),
        resolution_sweep=[
            ResolutionSummary(1.0, 1, 3, 2, stability_ari=0.82),
            ResolutionSummary(1.5, 1, 3, 2, stability_ari=0.78),
            ResolutionSummary(2.0, 1, 3, 2, stability_ari=0.73),
            ResolutionSummary(3.0, 0, 0, 5, stability_ari=1.0),
        ],
        suggest=SuggestedReport(
            resolution=1.0,
            k=15,
            min_sim_percentile=None,
            clusters=[ClusterSummary(size=1, members=[member], hub=member)],
        ),
        orphans=OrphanSummary(count=2, notes=[OrphanNote("1", "Alpha", True, True)]),
        warnings=["diagnostic warning"],
    )


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    """移除 rich/typer 在彩色终端下输出的 ANSI 转义码（如 CI 的 PY_COLORS=1）。"""
    return _ANSI_RE.sub("", text)


def _help_lines(output: str) -> list[str]:
    return [" ".join(_strip_ansi(line).split()) for line in output.splitlines() if line.strip()]


def test_root_help_registers_exact_moc_contract():
    result = root_runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "│ moc 诊断和维护 MOC 结构层 │" in _help_lines(result.output)


def test_moc_help_registers_exact_diagnose_contract():
    result = root_runner.invoke(app, ["moc", "--help"])

    assert result.exit_code == 0
    lines = _help_lines(result.output)
    assert "Usage: jfox moc [OPTIONS] COMMAND [ARGS]..." in lines
    assert "│ diagnose 诊断永久笔记的语义密度和 MOC 聚类建议。 │" in lines
    assert "│ add-member 向 MOC 添加单个成员，维护正文/links/backlinks 一致。 │" in lines
    assert "│ remove-member 从 MOC 移除单个成员，对称清理正文/links/backlinks。 │" in lines


def test_moc_diagnose_help_preserves_exact_baseline_contract():
    result = root_runner.invoke(app, ["moc", "diagnose", "--help"])

    assert result.exit_code == 0
    lines = _help_lines(result.output)
    assert "Usage: jfox moc diagnose [OPTIONS]" in lines
    assert lines.count("诊断永久笔记的语义密度和 MOC 聚类建议。") == 1


def test_moc_create_help_uses_knn_resolution_and_relaxed_max_size_defaults():
    result = root_runner.invoke(app, ["moc", "create", "--help"])

    assert result.exit_code == 0
    output = _strip_ansi(result.output)
    assert "--resolution" in output
    assert "[default: 1.0]" in output
    assert "--k" in output
    assert "[default: 15]" in output
    assert "--min-sim-percentile" in output
    assert "[default: 150]" in output
    assert "--threshold" not in output


def test_moc_update_help_uses_knn_resolution_default():
    result = root_runner.invoke(app, ["moc", "update", "--help"])

    assert result.exit_code == 0
    output = _strip_ansi(result.output)
    assert "--resolution" in output
    assert "[default: 1.0]" in output
    assert "--k" in output
    assert "[default: 15]" in output
    assert "--min-sim-percentile" in output
    assert "--threshold" not in output


def test_moc_diagnose_help_uses_knn_defaults_and_hides_legacy_options():
    result = root_runner.invoke(app, ["moc", "diagnose", "--help"])

    assert result.exit_code == 0
    output = _strip_ansi(result.output)
    assert "[default: 1.0,1.5,2.0,3.0]" in output
    assert "[default: 1.0]" in output
    assert "[default: 15]" in output
    assert "--min-sim-percentile" in output
    assert "--thresholds" not in output
    assert "--suggest-threshold" not in output


def test_import_root_cli_keeps_moc_registered_without_heavy_dependencies():
    script = """
import json
import sys
import jfox.cli as cli
print(json.dumps({
    "groups": [group.name for group in cli.app.registered_groups],
    "chromadb_loaded": "chromadb" in sys.modules,
    "networkx_loaded": "networkx" in sys.modules,
    "numpy_loaded": "numpy" in sys.modules,
}))
"""

    result = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(result.stdout)

    assert payload["groups"].count("moc") == 1
    assert payload["chromadb_loaded"] is False
    assert payload["networkx_loaded"] is False
    assert payload["numpy_loaded"] is False


def test_root_version_still_works_with_moc_registered():
    result = root_runner.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.output == f"jfox {__version__}\n"


def test_diagnose_json_contract():
    with patch("jfox.moc.cli.diagnose_moc_density", return_value=_report()):
        result = runner.invoke(moc_app, ["diagnose", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["success"] is True
    assert payload["coverage"]["vector_orphans"] == 2
    assert payload["coverage"]["archived_in_index"] == 2
    assert payload["suggest"]["resolution"] == 1.0
    assert payload["suggest"]["k"] == 15
    assert payload["suggest"]["min_sim_percentile"] is None
    assert payload["suggest"]["link_weight"] == 0.5
    assert payload["resolution_sweep"][0]["stability_ari"] == 0.82
    assert set(payload) == {
        "success",
        "kb",
        "coverage",
        "resolution_sweep",
        "suggest",
        "orphans",
        "warnings",
    }


def test_suggest_resolution_must_be_in_sweep():
    result = runner.invoke(
        moc_app,
        ["diagnose", "--resolutions", "1.0,2.0", "--resolution", "1.5"],
    )
    assert result.exit_code == 1
    assert "must be one of" in _strip_ansi(result.output)


def test_diagnose_json_preserves_long_multi_word_error_without_ansi():
    message = (
        "The permanent note vector index is unavailable; rebuild the index before running "
        "MOC density diagnosis for this knowledge base"
    )
    with patch(
        "jfox.moc.cli.diagnose_moc_density",
        side_effect=MocDiagnoseError(message),
    ):
        result = runner.invoke(moc_app, ["diagnose", "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["error"] == message
    assert "\x1b" not in result.output


def test_report_json_includes_orphan_source_flags_and_null_coverage():
    report = _report()
    report.coverage.filesystem = None
    report.coverage.bm25 = None
    report.orphans = OrphanSummary(
        count=3,
        notes=[
            OrphanNote("both", "Both", True, True),
            OrphanNote("link", "Link", True, False),
            OrphanNote("semantic", "Semantic", False, True),
        ],
    )

    payload = report_to_dict(report)

    assert payload["coverage"]["filesystem"] is None
    assert payload["coverage"]["bm25"] is None
    assert payload["orphans"]["notes"] == [
        {
            "id": "both",
            "title": "Both",
            "link_degree": 0,
            "mean_similarity": 0.0,
            "link_orphan": True,
            "semantic_orphan": True,
        },
        {
            "id": "link",
            "title": "Link",
            "link_degree": 0,
            "mean_similarity": 0.0,
            "link_orphan": True,
            "semantic_orphan": False,
        },
        {
            "id": "semantic",
            "title": "Semantic",
            "link_degree": 0,
            "mean_similarity": 0.0,
            "link_orphan": False,
            "semantic_orphan": True,
        },
    ]


def test_diagnose_table_has_four_sections_and_permanent_only_coverage():
    with patch("jfox.moc.cli.diagnose_moc_density", return_value=_report()):
        result = runner.invoke(moc_app, ["diagnose"])

    assert result.exit_code == 0, result.output
    for heading in (
        "Permanent coverage",
        "Resolution sensitivity",
        "Suggested MOC clusters",
        "Permanent orphans",
    ):
        assert result.output.count(heading) == 1
    assert "stability_ari" in result.output
    assert "0.820" in result.output
    coverage_output = result.output.split("Permanent coverage", 1)[1].split(
        "Resolution sensitivity", 1
    )[0]
    for note_type in ("candidate", "session", "fleeting"):
        assert note_type not in coverage_output.lower()


def test_diagnose_table_shows_archived_info_line_when_nonzero():
    with patch("jfox.moc.cli.diagnose_moc_density", return_value=_report()):
        result = runner.invoke(moc_app, ["diagnose"])

    assert result.exit_code == 0, result.output
    assert "archived permanent note(s)" in result.output


def test_diagnose_table_hides_archived_info_line_when_zero():
    report = _report()
    report.coverage.archived_in_index = 0
    with patch("jfox.moc.cli.diagnose_moc_density", return_value=report):
        result = runner.invoke(moc_app, ["diagnose"])

    assert result.exit_code == 0, result.output
    assert "archived permanent note(s)" not in result.output


@pytest.mark.parametrize(
    "resolutions, message",
    [
        ("1.0,nope", "invalid resolution"),
        ("1.0,,2.0", "must not be empty"),
        ("1.0,1.0", "duplicate"),
        ("0,1.0", "must be positive"),
        ("-0.5,1.0", "must be positive"),
    ],
)
def test_resolution_validation(resolutions, message):
    result = runner.invoke(moc_app, ["diagnose", "--resolutions", resolutions])
    assert result.exit_code == 1
    assert message in _strip_ansi(result.output)


@pytest.mark.parametrize(
    "args, message",
    [
        (["--min-size", "1"], "min_size must be at least 2"),
        (["--k", "0"], "k must be at least 1"),
        (["--resolution", "0"], "resolution must be positive"),
        (["--min-sim-percentile", "-1"], "min_sim_percentile must be between 0 and 100"),
        (["--min-sim-percentile", "101"], "min_sim_percentile must be between 0 and 100"),
        (["--link-weight", "-0.1"], "link_weight must be non-negative"),
        (["--link-weight", "nan"], "link_weight must be non-negative"),
        (["--top", "0"], "top must be at least 1"),
        (["--format", "yaml"], "format must be table or json"),
    ],
)
def test_option_validation(args, message):
    result = runner.invoke(moc_app, ["diagnose", *args])
    assert result.exit_code == 1
    assert message in _strip_ansi(result.output)


@pytest.mark.parametrize(
    "cli_args",
    [
        ["diagnose", "--thresholds", "0.7,0.75"],
        ["diagnose", "--suggest-threshold", "0.75"],
        ["create", "--threshold", "0.75"],
        ["update", "--threshold", "0.75"],
    ],
)
@pytest.mark.parametrize("as_json", [False, True])
def test_legacy_threshold_options_fail_with_migration_hint(cli_args, as_json):
    args = [*cli_args, "--json"] if as_json else list(cli_args)
    result = runner.invoke(moc_app, args)
    assert result.exit_code == 1
    if as_json:
        payload = json.loads(result.output)
        assert payload["success"] is False
        assert "--resolution" in payload["error"]
        assert "#710" in payload["error"]
    else:
        output = _strip_ansi(result.output)
        assert "--resolution" in output
        assert "#710" in output


def test_diagnose_k_and_short_kb_flags_do_not_collide():
    context = MagicMock()
    context.__enter__.return_value = None
    context.__exit__.return_value = False
    with (
        patch("jfox.moc.cli.use_kb", return_value=context) as use_kb,
        patch("jfox.moc.cli.config.base_dir", MagicMock(name="work")),
        patch("jfox.moc.cli.diagnose_moc_density", return_value=_report()) as diagnose,
    ):
        result = runner.invoke(
            moc_app,
            [
                "diagnose",
                "--k",
                "10",
                "-k",
                "work",
                "--min-sim-percentile",
                "90",
                "--link-weight",
                "0.75",
                "--json",
            ],
        )
    assert result.exit_code == 0, result.output
    use_kb.assert_called_once_with("work")
    assert diagnose.call_args.kwargs["k"] == 10
    assert diagnose.call_args.kwargs["min_sim_percentile"] == 90.0
    assert diagnose.call_args.kwargs["link_weight"] == 0.75


def test_kb_is_propagated_and_active_config_is_used():
    context = MagicMock()
    context.__enter__.return_value = None
    context.__exit__.return_value = False
    with (
        patch("jfox.moc.cli.use_kb", return_value=context) as use_kb,
        patch("jfox.moc.cli.config.base_dir", MagicMock(name="work")),
        patch("jfox.moc.cli.diagnose_moc_density", return_value=_report()) as diagnose,
    ):
        result = runner.invoke(moc_app, ["diagnose", "--kb", "work", "--json"])
    assert result.exit_code == 0, result.output
    use_kb.assert_called_once_with("work")
    diagnose.assert_called_once()
    assert json.loads(result.output)["kb"] == "work"


@pytest.mark.parametrize("output_args", [[], ["--json"]])
def test_moc_diagnose_error_is_reported(output_args):
    with patch(
        "jfox.moc.cli.diagnose_moc_density",
        side_effect=MocDiagnoseError("run index rebuild first"),
    ):
        result = runner.invoke(moc_app, ["diagnose", *output_args])
    assert result.exit_code == 1
    if "--json" in output_args:
        assert json.loads(result.output) == {
            "success": False,
            "error": "run index rebuild first",
        }
    else:
        assert "run index rebuild first" in _strip_ansi(result.output)
