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


def _register_readonly_mount_kb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str = "ext_ro",
    include: list[str] | None = None,
    exclude: list[str] | None = None,
) -> tuple[Path, Path]:
    """在隔离配置中注册一个扁平目录布局的只读挂载知识库，返回 (source_dir, kb_root)。"""
    from jfox.global_config import GlobalConfigManager, KnowledgeBaseEntry
    from jfox.kb_manager import KnowledgeBaseManager

    cfg_file = tmp_path / "zk_config.json"
    kb_root = tmp_path / "kbs"
    source_dir = tmp_path / "ext_source"
    source_dir.mkdir(parents=True)

    mgr = GlobalConfigManager(config_path=cfg_file)
    mgr.add_mounted_kb(
        KnowledgeBaseEntry(
            name=name,
            path=str(source_dir),
            created="2026-12-29",
            readonly=True,
            mount_type="dir",
            mount_include=include or [],
            mount_exclude=exclude or [],
        )
    )
    kb_mgr = KnowledgeBaseManager()
    kb_mgr.config_manager = mgr

    monkeypatch.setattr("jfox.global_config.DEFAULT_KB_PATH", kb_root)
    monkeypatch.setattr("jfox.global_config.get_global_config_manager", lambda: mgr)
    monkeypatch.setattr("jfox.kb_manager.get_kb_manager", lambda: kb_mgr)
    return source_dir, kb_root


def test_assign_readonly_mount_preserves_cache_config_and_filter_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只读挂载库调用 moc assign 时须保留 .mounts 缓存路径、过滤规则与独立只读快照（#757）。"""
    import jfox.config as jfox_config

    source_dir, kb_root = _register_readonly_mount_kb(
        tmp_path,
        monkeypatch,
        name="ext_ro",
        include=["docs/**"],
        exclude=["private/**"],
    )
    captured_cfg = {}

    def _fake_assign(cfg, **kwargs):
        captured_cfg["cfg"] = cfg
        captured_cfg["kb_name"] = kwargs["kb_name"]
        return _sample_payload("auto_mount")

    with patch("jfox.moc.cli.assign_moc_for_note", side_effect=_fake_assign):
        res = runner.invoke(moc_app, ["assign", "--note-id", "p0", "--kb", "ext_ro", "--json"])

    assert res.exit_code == 0, res.output
    cfg = captured_cfg["cfg"]
    expected_zk = kb_root / ".mounts" / "ext_ro" / ".zk"
    assert captured_cfg["kb_name"] == "ext_ro"
    assert cfg is not jfox_config.config
    assert cfg.readonly is True
    assert cfg.base_dir == source_dir
    assert cfg.notes_dir == source_dir
    assert cfg.zk_dir == expected_zk
    assert cfg.chroma_dir == expected_zk / "chroma_db"
    assert cfg.include_patterns == ("docs/**",)
    assert cfg.exclude_patterns == ("private/**",)
    # 退出 use_kb 后全局 config 已恢复可写，但快照本身不受污染
    assert jfox_config.config.readonly is False
    assert cfg.readonly is True


def test_assign_readonly_mount_reaches_fingerprint_mismatch_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只读挂载库经 CLI 调 assign_moc_for_note 命中模型指纹失配时输出 mount sync 指引（#757）。"""
    import numpy as np

    from jfox.config import ZKConfig
    from jfox.index_state import RuntimeModelIdentity, save_index_state

    source_dir, kb_root = _register_readonly_mount_kb(tmp_path, monkeypatch, name="ext_ro")

    # 源仓写入 1 篇 permanent + 1 篇 L1 structure（无 notes/ 子目录，测试扁平布局）
    (source_dir / "p1.md").write_text(
        "---\nid: p1\ntitle: Alpha 1\ntype: permanent\ncreated: '2026-12-29T00:00:00'\n"
        "updated: '2026-12-29T00:00:00'\n---\n\n# Alpha 1\n\nbody\n",
        encoding="utf-8",
    )
    (source_dir / "m_a.md").write_text(
        "---\nid: m_a\ntitle: MOC Alpha\ntype: structure\nlinks: [p1]\n"
        "created: '2026-12-29T00:00:00'\nupdated: '2026-12-29T00:00:00'\n---\n\n"
        "# MOC Alpha\n\n- [[p1|Alpha 1]]\n",
        encoding="utf-8",
    )

    # 在 .mounts/ext_ro/.zk/ 写入与运行时不同的模型指纹，源仓不建 .zk
    cache_zk = kb_root / ".mounts" / "ext_ro" / ".zk"
    cache_zk.mkdir(parents=True)
    mount_cfg = ZKConfig(
        base_dir=source_dir,
        notes_dir_override=source_dir,
        zk_dir_override=cache_zk,
        readonly=True,
    )
    assert save_index_state(
        {
            "embedding_model": "BAAI/bge-small-zh-v1.5",
            "embedding_dimension": 4,
            "adapter_fingerprint": "bge_zh:v1",
        },
        cfg=mount_cfg,
    )

    observed_persist_dirs: list[Path] = []

    class _StubStore:
        def __init__(self, persist_directory: Path) -> None:
            observed_persist_dirs.append(Path(persist_directory))

        def get_all_embeddings(self, _note_type: str):
            return (
                ["p1"],
                [{"title": "Alpha 1"}],
                np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32),
            )

    runtime_id = RuntimeModelIdentity(
        model="BAAI/bge-m3",
        dimension=4,
        adapter_fingerprint="bge_m3:v1",
        source="daemon",
    )

    with (
        patch("jfox.moc.assign.VectorStore", _StubStore),
        patch("jfox.embedding_backend.get_backend", return_value=object()),
        patch(
            "jfox.embedding_backend.encode_document_with_backend",
            return_value=np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32),
        ),
        patch(
            "jfox.embedding_backend.resolve_runtime_identity_from_backend",
            return_value=runtime_id,
        ),
    ):
        res = runner.invoke(
            moc_app,
            [
                "assign",
                "--title",
                "Draft",
                "--content",
                "hello",
                "--kb",
                "ext_ro",
                "--json",
            ],
        )

    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["success"] is True
    assert data["decision"] == "unavailable"
    assert "jfox mount sync --full ext_ro" in data["unavailable_reason"]
    assert observed_persist_dirs == [cache_zk / "chroma_db"]
    assert not (source_dir / ".zk").exists()
