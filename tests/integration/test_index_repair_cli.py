"""#387 index repair CLI 集成测试（in-process runner，模式同 test_index_status_persist）。"""

import json
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from jfox.cli import app

runner = CliRunner()


def _reset_global_config_cache():
    from jfox import global_config as gc
    from jfox import kb_manager as km

    km._kb_manager = None
    if gc._global_config_manager is not None:
        gc._global_config_manager._config = None
    gc._global_config_manager = None


def _load_state(kb_name):
    from jfox.config import config, use_kb

    with use_kb(kb_name):
        from jfox.index_state import load_index_state

        return load_index_state(config)


def _add_note(cli, title, content):
    r = runner.invoke(app, ["add", content, "--title", title, "--kb", cli.kb_name, "--json"])
    assert r.exit_code == 0, r.output
    return json.loads(r.output)["id"]


class TestRepairCli:
    def test_noop_on_healthy_index(self, cli):
        """差集为空 → noop:true、各计数 0、exit 0。"""
        _reset_global_config_cache()
        r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        assert r.exit_code == 0, r.output
        data = json.loads(r.output)
        assert data["success"] is True
        assert data["noop"] is True
        assert data["checked"] == "vector_store+bm25"
        for k in ("repaired", "removed", "failed", "skipped_no_embedding"):
            assert data[k] == []
        assert "error" not in data
        # noop 也写 state（success 路径）
        assert _load_state(cli.kb_name) is not None
        assert "last_repair" in _load_state(cli.kb_name)

    @pytest.mark.embedding
    def test_missing_note_is_repaired(self, cli):
        """删掉一条向量行后 repair 补回；repaired 列出该 id。"""
        _reset_global_config_cache()
        nid = _add_note(cli, "repair-me", "some body text")
        from jfox.config import use_kb

        with use_kb(cli.kb_name):
            from jfox.vector_store import VectorStore

            VectorStore().delete_note(nid)

        r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        assert r.exit_code == 0, r.output
        data = json.loads(r.output)
        assert data["success"] is True
        assert data["noop"] is False
        assert data["repaired"] == [nid]
        assert data["bm25_added"] == 1

        v = runner.invoke(app, ["index", "verify", "--kb", cli.kb_name, "--json"])
        assert json.loads(v.output)["healthy"] is True

    def test_no_encode_skips_missing_but_still_writes_state(self, cli):
        """无编码能力：missing 全进 skipped、noop:false、success:true。"""
        _reset_global_config_cache()
        nid = _add_note(cli, "skip-me", "body")
        from jfox.config import use_kb

        with use_kb(cli.kb_name):
            from jfox.vector_store import VectorStore

            VectorStore().delete_note(nid)

        with patch("jfox.embedding_backend.is_embedding_service_available", return_value=False):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        assert r.exit_code == 0, r.output
        data = json.loads(r.output)
        assert data["success"] is True
        assert data["noop"] is False
        assert data["skipped_no_embedding"] == [nid]
        assert data["repaired"] == []
        assert _load_state(cli.kb_name)["repaired"] == 0

    def test_state_merge_keeps_last_rebuild(self, cli):
        """A12/A13：先 rebuild-bm25 再 repair，两键并存。"""
        _reset_global_config_cache()
        runner.invoke(app, ["index", "rebuild-bm25", "--kb", cli.kb_name, "--json"])
        runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])

        state = _load_state(cli.kb_name)
        assert state is not None
        assert isinstance(state["last_rebuild"], str)
        assert isinstance(state["last_repair"], str)

        s = runner.invoke(app, ["index", "status", "--kb", cli.kb_name, "--json"])
        data = json.loads(s.output)
        assert data["last_rebuild"] == state["last_rebuild"]
        assert data["last_repair"] == state["last_repair"]

    def test_status_table_shows_last_repair(self, cli):
        _reset_global_config_cache()
        runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        s = runner.invoke(app, ["index", "status", "--kb", cli.kb_name])
        assert "Last Repair" in s.output

    def test_format_json_without_json_flag_on_verify_error(self, cli, monkeypatch):
        """A13：verify-error 在 --format json（不带 --json）下仍输出 JSON 且 exit 1。"""
        _reset_global_config_cache()
        with patch.object(
            __import__("jfox.indexer", fromlist=["Indexer"]).Indexer,
            "verify_index",
            return_value={"error": "Notes directory not found"},
        ):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--format", "json"])
        assert r.exit_code == 1
        data = json.loads(r.output)
        assert data == {"success": False, "error": "Notes directory not found"}

    def test_failed_repair_exit_1_and_state_unchanged(self, cli):
        """A13：BM25 批量写失败 → success:false + error 非空 + exit 1；state 不被覆盖。

        encode-free：mock 成功路径直到 BM25 批量写，不加载模型，Fast CI 可选中。
        """
        _reset_global_config_cache()
        nid = _add_note(cli, "fail-me", "body")
        from jfox.config import use_kb

        with use_kb(cli.kb_name):
            from jfox.vector_store import VectorStore

            VectorStore().delete_note(nid)

        state_before = _load_state(cli.kb_name)

        from jfox.vector_store import BatchWriteResult

        with (
            patch("jfox.embedding_backend.is_embedding_service_available", return_value=True),
            patch(
                "jfox.vector_store.VectorStore.upsert_notes_batch",
                side_effect=lambda notes, **_kw: BatchWriteResult(
                    succeeded_ids=[n.id for n in notes]
                ),
            ),
            patch("jfox.bm25_index.BM25Index.add_documents_batch", return_value=None),
        ):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        assert r.exit_code == 1
        data = json.loads(r.output)
        assert data["success"] is False
        assert data["error"] == "repair finished with 1 failed entry(ies)"
        assert data["repaired"] == [nid]
        assert data["bm25_saved"] is False
        # 失败路径不得改写 state（#718 首次 add 可能已写入初始模型指纹，但 repair 失败不得写入 last_repair）
        state_after = _load_state(cli.kb_name)
        assert state_after == state_before
        assert not (state_after and "last_repair" in state_after)

    def test_table_mode_partial_failure_exits_1(self, cli):
        """D12：table 模式部分失败同样 exit 1（与 --format json 一致）；encode-free。"""
        _reset_global_config_cache()
        nid = _add_note(cli, "fail-table", "body")
        from jfox.config import use_kb

        with use_kb(cli.kb_name):
            from jfox.vector_store import VectorStore

            VectorStore().delete_note(nid)

        from jfox.vector_store import BatchWriteResult

        with (
            patch("jfox.embedding_backend.is_embedding_service_available", return_value=True),
            patch(
                "jfox.vector_store.VectorStore.upsert_notes_batch",
                side_effect=lambda notes, **_kw: BatchWriteResult(
                    succeeded_ids=[n.id for n in notes]
                ),
            ),
            patch("jfox.bm25_index.BM25Index.add_documents_batch", return_value=None),
        ):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name])
        assert r.exit_code == 1
        assert "repair finished with 1 failed entry(ies)" in r.output

    def test_execute_abort_emits_json_error(self, cli):
        """execute_repair 抛异常 → JSON 错误契约 repair aborted，exit 1（不逃逸 traceback）。"""
        _reset_global_config_cache()
        with patch("jfox.indexer.execute_repair", side_effect=RuntimeError("boom")):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--format", "json"])
        assert r.exit_code == 1
        assert json.loads(r.output) == {"success": False, "error": "repair aborted: boom"}

    def test_table_mode_shows_two_noop_wordings(self, cli):
        _reset_global_config_cache()
        r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name])
        assert "向量与 BM25 差集均已一致" in r.output
        assert "BM25" in r.output  # 固定覆盖范围提示

    def test_table_mode_no_encode_wording(self, cli):
        _reset_global_config_cache()
        nid = _add_note(cli, "skip-table", "body")
        from jfox.config import use_kb

        with use_kb(cli.kb_name):
            from jfox.vector_store import VectorStore

            VectorStore().delete_note(nid)

        with patch("jfox.embedding_backend.is_embedding_service_available", return_value=False):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name])
        assert "语义组件不可用" in r.output
        assert "差集均已一致" not in r.output

    def test_verify_error_never_calls_execute_repair(self, cli, monkeypatch):
        """A9：verify 返回 error 时 repair 必须零写入（不进入 execute_repair）。"""
        _reset_global_config_cache()
        import jfox.indexer as ix

        calls = MagicMock()
        monkeypatch.setattr(ix, "execute_repair", calls)
        monkeypatch.setattr(
            ix.Indexer,
            "verify_index",
            lambda self: {"error": "Vector store read failed: boom"},
        )

        r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])

        assert r.exit_code == 1
        assert json.loads(r.output) == {
            "success": False,
            "error": "Vector store read failed: boom",
        }
        assert calls.call_count == 0

    def test_help_lists_repair(self):
        r = runner.invoke(app, ["index", "--help"])
        assert "repair" in r.output


def _fake_execute_with_warnings(dim=None, embed=None):
    from jfox.indexer import RepairReport

    def fake(plan, vs, bm, cfg):
        vs.last_dimension_warning = dim
        vs.last_embed_warning = embed
        return RepairReport(noop=True)

    return fake


class TestRepairWarnings:
    def test_dim_warning_in_json(self, cli):
        _reset_global_config_cache()
        with patch(
            "jfox.indexer.execute_repair", side_effect=_fake_execute_with_warnings(dim="维度不匹配")
        ):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        assert r.exit_code == 0, r.output
        assert json.loads(r.output)["vector_dimension_warning"] == "维度不匹配"

    def test_embed_warning_in_json(self, cli):
        _reset_global_config_cache()
        with patch(
            "jfox.indexer.execute_repair", side_effect=_fake_execute_with_warnings(embed="无 torch")
        ):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        assert json.loads(r.output)["semantic_index_warning"] == "无 torch"

    def test_no_warning_keys_when_clean(self, cli):
        _reset_global_config_cache()
        r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        data = json.loads(r.output)
        assert "vector_dimension_warning" not in data
        assert "semantic_index_warning" not in data

    def test_table_shows_dim_warning(self, cli):
        _reset_global_config_cache()
        with patch(
            "jfox.indexer.execute_repair", side_effect=_fake_execute_with_warnings(dim="维度不匹配")
        ):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name])
        assert "维度不匹配" in r.output
        assert "⚠" in r.output

    def test_actual_count_in_json(self, cli):
        """ghost orphan + BM25 实际删除 0 → bm25_removed 0，不虚报。"""
        _reset_global_config_cache()

        def fake_verify(self):
            return {
                "total_files": 0,
                "valid_files": 0,
                "unique_ids": 0,
                "total_indexed": 1,
                "unreadable_files": [],
                "duplicate_ids": [],
                "missing_from_index": [],
                "orphaned_in_index": ["ghost"],
                "healthy": False,
                "checked": "vector_store",
            }

        with (
            patch("jfox.indexer.Indexer.verify_index", fake_verify),
            patch("jfox.vector_store.VectorStore.get_all_ids", return_value=["ghost"]),
            patch("jfox.vector_store.VectorStore.delete_notes_batch", return_value=True),
            patch("jfox.bm25_index.BM25Index.remove_documents_batch", return_value=0),
            patch("jfox.embedding_backend.is_embedding_service_available", return_value=True),
        ):
            r = runner.invoke(app, ["index", "repair", "--kb", cli.kb_name, "--json"])
        assert r.exit_code == 0, r.output
        data = json.loads(r.output)
        assert data["bm25_removed"] == 0
        assert data["success"] is True
