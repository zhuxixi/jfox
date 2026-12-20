"""Isolated unit tests for #625 (startup index repair patrol + status index_health).

Naming avoids tests/conftest.py auto-mark substrings so CI Fast runs every test.
"""

import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from jfox.backup.manager import BackupCoordinator
from jfox.bm25_index import BM25Index
from jfox.cli import _collect_status_index_health, app
from jfox.config import ZKConfig, config
from jfox.daemon import search_holder, server
from jfox.index_state import load_index_state
from jfox.indexer import RepairPlan, execute_repair

pytestmark = [pytest.mark.unit, pytest.mark.fast]

runner = CliRunner()


class _FakeStore:
    def __init__(self, ids=()):
        self._ids = list(ids)
        self.upserted = []
        self.deleted = []
        self.last_dimension_warning = None
        self.last_embed_warning = None

    def get_all_ids(self, strict=False):
        return list(self._ids)

    def add_or_update_note(self, note):
        self.upserted.append(note.id)
        if note.id not in self._ids:
            self._ids.append(note.id)
        return True

    def delete_notes_batch(self, ids):
        self.deleted.append(list(ids))
        for nid in ids:
            if nid in self._ids:
                self._ids.remove(nid)
        return True


def _write_note(notes_dir: Path, note_id: str, title: str = "Session Note", body: str = "body"):
    p = notes_dir / "session" / f"{note_id}-session.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f"---\nid: '{note_id}'\ntitle: {title}\ntype: session\n"
        "created: '2026-12-01T00:00:00'\nupdated: '2026-12-01T00:00:00'\n---\n\n"
        f"# {title}\n\n{body}\n",
        encoding="utf-8",
    )
    return p


class TestStartupIndexRepairPatrol:
    """Proposal 1: daemon startup recovery shares scheduling with #594 and auto-repairs drift."""

    def test_execute_repair_respects_stop_event_and_pause(self, tmp_path):
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        _write_note(cfg.notes_dir, "20261201000001", "S1", "content one")
        store = _FakeStore()
        bm25 = BM25Index(index_dir=cfg.zk_dir)
        plan = RepairPlan(
            to_index=["20261201000001"],
            bm25_to_add=["20261201000001"],
            checked="vector_store+bm25",
            noop=False,
        )

        stop = threading.Event()
        stop.set()
        r_stop = execute_repair(plan, store, bm25, cfg, stop_event=stop)
        assert r_stop.aborted is True
        assert r_stop.repaired == []
        assert r_stop.bm25_added == 0
        assert store.upserted == []

        r_pause = execute_repair(plan, store, bm25, cfg, should_pause=lambda: True)
        assert r_pause.aborted is True
        assert r_pause.repaired == []
        assert r_pause.bm25_added == 0
        assert store.upserted == []

    def test_startup_repair_fixes_missing_session_note_and_updates_state(
        self, tmp_path, monkeypatch
    ):
        kb_dir = tmp_path / "kb"
        kb_dir.mkdir()
        monkeypatch.setattr(config, "base_dir", kb_dir)
        config.__post_init__()
        config.ensure_dirs()

        _write_note(config.notes_dir, "20261201000010", "Nightly A", "hello nightly")
        store = _FakeStore(ids=[])  # missing from store (written while daemon was down)
        bm25 = BM25Index(index_dir=config.zk_dir)
        bm25.add_documents_batch([("20261201000010", "Nightly A hello nightly", "session")])

        search_holder.reset_for_tests()
        monkeypatch.setattr(server, "_backend", object())
        with (
            patch("jfox.vector_store.VectorStore", return_value=store),
            patch("jfox.bm25_index.BM25Index", return_value=bm25),
        ):
            res = server._run_startup_index_repair()

        assert res is not None
        assert res["noop"] is False
        assert res["aborted"] is False
        assert res["success"] is True
        assert res["repaired"] == 1
        assert store.upserted == ["20261201000010"]
        state = load_index_state(config)
        assert state is not None
        assert state["repaired"] == 1

    def test_startup_repair_noop_does_not_write_index_state(self, tmp_path, monkeypatch):
        kb_dir = tmp_path / "kb"
        kb_dir.mkdir()
        monkeypatch.setattr(config, "base_dir", kb_dir)
        config.__post_init__()
        config.ensure_dirs()

        _write_note(config.notes_dir, "20261201000020", "Healthy", "content")
        store = _FakeStore(ids=["20261201000020"])
        bm25 = BM25Index(index_dir=config.zk_dir)
        bm25.add_documents_batch([("20261201000020", "Healthy content", "session")])

        search_holder.reset_for_tests()
        monkeypatch.setattr(server, "_backend", object())
        with (
            patch("jfox.vector_store.VectorStore", return_value=store),
            patch("jfox.bm25_index.BM25Index", return_value=bm25),
        ):
            res = server._run_startup_index_repair()

        assert res is not None
        assert res["noop"] is True
        assert res["aborted"] is False
        assert load_index_state(config) is None

    def test_startup_repair_yields_during_backup_quiesce(self, tmp_path, monkeypatch):
        kb_dir = tmp_path / "kb"
        kb_dir.mkdir()
        monkeypatch.setattr(config, "base_dir", kb_dir)
        config.__post_init__()
        config.ensure_dirs()
        _write_note(config.notes_dir, "20261201000030", "During Backup", "content")

        store = _FakeStore(ids=[])
        with (
            BackupCoordinator.quiesce(),
            patch("jfox.vector_store.VectorStore", return_value=store),
        ):
            assert server._run_startup_index_repair() is None
        assert store.upserted == []

    def test_startup_repair_snapshot_isolated_from_concurrent_use_kb_flip(
        self, tmp_path, monkeypatch
    ):
        """CR #669 issue-1: flipping global config (simulating auto-summary use_kb) must not corrupt daemon KB."""
        kb_a = tmp_path / "kb_a"
        kb_b = tmp_path / "kb_b"
        kb_a.mkdir()
        kb_b.mkdir()
        cfg_a = ZKConfig(base_dir=kb_a)
        cfg_a.ensure_dirs()
        cfg_b = ZKConfig(base_dir=kb_b)
        cfg_b.ensure_dirs()

        _write_note(cfg_a.notes_dir, "20261201000101", "A1", "alpha")
        _write_note(cfg_a.notes_dir, "20261201000102", "A2", "beta")
        _write_note(cfg_b.notes_dir, "20261201000201", "B1", "gamma")
        _write_note(cfg_b.notes_dir, "20261201000202", "B2", "delta")

        store_a = _FakeStore(ids=["20261201000101", "20261201000102"])
        store_a.persist_directory = cfg_a.chroma_dir
        bm25_a = BM25Index(index_dir=cfg_a.zk_dir)
        bm25_a.add_documents_batch(
            [
                ("20261201000101", "A1 alpha", "session"),
                ("20261201000102", "A2 beta", "session"),
            ]
        )

        # Capture snapshot while global config points to kb_a (same timing as lifespan before yield)
        monkeypatch.setattr(config, "base_dir", kb_a)
        config.__post_init__()
        snapshot_a = server._snapshot_kb_config()
        search_holder.reset_for_tests()
        search_holder.init_daemon_search(
            kb=kb_a.name,
            engine_factory=lambda: SimpleNamespace(vector_store=store_a, bm25_index=bm25_a),
        )
        try:
            # Now flip global config to kb_b (simulating concurrent auto-summary use_kb("kb_b"))
            monkeypatch.setattr(config, "base_dir", kb_b)
            config.__post_init__()
            monkeypatch.setattr(server, "_backend", object())

            res = server._run_startup_index_repair(kb_config=snapshot_a)
        finally:
            search_holder.reset_for_tests()

        assert res is not None
        assert res["noop"] is True
        assert store_a._ids == ["20261201000101", "20261201000102"]
        assert store_a.deleted == []
        assert store_a.upserted == []
        assert load_index_state(cfg_b) is None

    def test_startup_repair_skips_when_daemon_kb_mismatches_target_config(
        self, tmp_path, monkeypatch
    ):
        """Even without an explicit snapshot, a mismatch against resident engine KB aborts with zero writes."""
        kb_a = tmp_path / "kb_a"
        kb_b = tmp_path / "kb_b"
        kb_a.mkdir()
        kb_b.mkdir()
        cfg_a = ZKConfig(base_dir=kb_a)
        cfg_a.ensure_dirs()
        cfg_b = ZKConfig(base_dir=kb_b)
        cfg_b.ensure_dirs()
        _write_note(cfg_b.notes_dir, "20261201000201", "B1", "gamma")

        store_a = _FakeStore(ids=["20261201000101"])
        bm25_a = BM25Index(index_dir=cfg_a.zk_dir)
        search_holder.reset_for_tests()
        search_holder.init_daemon_search(
            kb=kb_a.name,
            engine_factory=lambda: SimpleNamespace(vector_store=store_a, bm25_index=bm25_a),
        )
        try:
            monkeypatch.setattr(config, "base_dir", kb_b)
            config.__post_init__()
            monkeypatch.setattr(server, "_backend", object())
            res = server._run_startup_index_repair()
        finally:
            search_holder.reset_for_tests()

        assert res is None
        assert store_a._ids == ["20261201000101"]
        assert store_a.deleted == []
        assert store_a.upserted == []

    def test_startup_repair_reports_aborted_when_paused_mid_run(
        self, tmp_path, monkeypatch, caplog
    ):
        """CR #669 issue-2(1): abort at execute_repair entry must report aborted=True, not completed."""
        kb_dir = tmp_path / "kb_abort"
        kb_dir.mkdir()
        cfg = ZKConfig(base_dir=kb_dir)
        cfg.ensure_dirs()
        _write_note(cfg.notes_dir, "20261201000301", "NeedFix", "text")

        store = _FakeStore(ids=[])
        bm25 = BM25Index(index_dir=cfg.zk_dir)
        search_holder.reset_for_tests()
        monkeypatch.setattr(server, "_backend", object())

        calls = {"n": 0}

        def _pause_on_second_call():
            calls["n"] += 1
            return calls["n"] >= 2  # False at entry check, True inside execute_repair

        with (
            caplog.at_level(logging.INFO, logger=server.logger.name),
            patch("jfox.vector_store.VectorStore", return_value=store),
            patch("jfox.bm25_index.BM25Index", return_value=bm25),
            patch.object(BackupCoordinator, "is_running", side_effect=_pause_on_second_call),
        ):
            res = server._run_startup_index_repair(kb_config=cfg)

        assert res is not None
        assert res["noop"] is False
        assert res["aborted"] is True
        assert res["success"] is False
        assert store.upserted == []
        assert load_index_state(cfg) is None
        assert any("已中止" in rec.message for rec in caplog.records)

    def test_startup_repair_logs_warning_details_on_entry_failures(
        self, tmp_path, monkeypatch, caplog
    ):
        """CR #669 issue-2(2): per-entry repair failures must emit WARNING with id/stage/error details."""
        kb_dir = tmp_path / "kb_fail"
        kb_dir.mkdir()
        cfg = ZKConfig(base_dir=kb_dir)
        cfg.ensure_dirs()
        _write_note(cfg.notes_dir, "20261201000401", "Broken", "body")

        class _RejectingStore(_FakeStore):
            def add_or_update_note(self, note):
                return False

        store = _RejectingStore(ids=[])
        bm25 = BM25Index(index_dir=cfg.zk_dir)
        search_holder.reset_for_tests()
        monkeypatch.setattr(server, "_backend", object())

        with (
            caplog.at_level(logging.WARNING, logger=server.logger.name),
            patch("jfox.vector_store.VectorStore", return_value=store),
            patch("jfox.bm25_index.BM25Index", return_value=bm25),
        ):
            res = server._run_startup_index_repair(kb_config=cfg)

        assert res is not None
        assert res["success"] is False
        assert res["aborted"] is False
        assert res["failed"] == 1
        warnings = [rec.message for rec in caplog.records if rec.levelno == logging.WARNING]
        assert any("20261201000401" in msg and "index" in msg for msg in warnings)

    def test_startup_recovery_chains_spool_then_index_and_stops_on_event(self, monkeypatch):
        order = []
        stop = threading.Event()

        def fake_spool(ev=None):
            order.append("spool")
            return {"imported": 1}

        def fake_repair(ev=None, kb_config=None):
            order.append("repair")
            return {"noop": True}

        monkeypatch.setattr(server, "_run_startup_spool_drain", fake_spool)
        monkeypatch.setattr(server, "_run_startup_index_repair", fake_repair)

        res = server._run_startup_recovery(stop)
        assert order == ["spool", "repair"]
        assert res == {"spool": {"imported": 1}, "index_repair": {"noop": True}}

        # If stop_event is set during spool drain, index repair stage is skipped
        order.clear()

        def stopping_spool(ev=None):
            order.append("spool")
            ev.set()
            return {"imported": 0}

        monkeypatch.setattr(server, "_run_startup_spool_drain", stopping_spool)
        res2 = server._run_startup_recovery(stop)
        assert order == ["spool"]
        assert res2["index_repair"] is None


class TestStatusIndexHealthSummary:
    """Proposal 3: `jfox status` exposes read-only dual-index health summary without side effects."""

    def test_status_without_chroma_file_does_not_create_chroma_dir(self, tmp_path):
        cfg = ZKConfig(base_dir=tmp_path / "fresh_kb")
        cfg.ensure_dirs()
        _write_note(cfg.notes_dir, "20261201000040", "Offline Note", "alpha")

        bm25 = BM25Index(index_dir=cfg.zk_dir)
        bm25.add_documents_batch([("20261201000040", "Offline Note alpha", "session")])
        assert not (cfg.chroma_dir / "chroma.sqlite3").exists()

        with patch("jfox.bm25_index.get_bm25_index", return_value=bm25):
            ih = _collect_status_index_health(cfg)

        # Must remain strictly read-only (no sqlite file created) while reporting missing entry
        assert not (cfg.chroma_dir / "chroma.sqlite3").exists()
        assert ih["checked"] == "vector_store+bm25"
        assert ih["healthy"] is False
        assert ih["vector_missing"] == 1
        assert ih["vector_orphaned"] == 0
        assert ih["bm25_missing"] == 0
        assert ih["bm25_orphaned"] == 0

    def test_status_cli_surfaces_drift_and_repair_hint_then_clears(self, tmp_path, monkeypatch):
        kb_dir = tmp_path / "kb"
        kb_dir.mkdir()
        monkeypatch.setattr(config, "base_dir", kb_dir)
        config.__post_init__()
        config.ensure_dirs()

        _write_note(config.notes_dir, "20261201000050", "Nightly Gap", "missing text")
        # Create marker sqlite file so status takes the store-read path
        config.chroma_dir.mkdir(parents=True, exist_ok=True)
        (config.chroma_dir / "chroma.sqlite3").write_bytes(b"")

        store = _FakeStore(ids=[])
        bm25 = BM25Index(index_dir=config.zk_dir)
        bm25.add_documents_batch([("20261201000050", "Nightly Gap missing text", "session")])

        with (
            patch("jfox.vector_store.get_vector_store", return_value=store),
            patch("jfox.bm25_index.get_bm25_index", return_value=bm25),
            patch("jfox.daemon.process.get_daemon_status", return_value=None),
            patch("jfox.embedding_backend.is_embedding_service_available", return_value=False),
            patch("jfox.embedding_backend.is_local_embed_available", return_value=False),
        ):
            res_json = runner.invoke(app, ["status", "--json"])
            assert res_json.exit_code == 0, res_json.output
            data = json.loads(res_json.output)
            assert data["success"] is True
            assert data["index_health"]["healthy"] is False
            assert data["index_health"]["vector_missing"] == 1
            assert data["index_health"]["bm25_missing"] == 0

            res_table = runner.invoke(app, ["status"])
            assert res_table.exit_code == 0, res_table.output
            assert "Index Health" in res_table.output
            assert "jfox index repair" in res_table.output

            # After vector entry is restored, status reports healthy without repair hint
            store._ids.append("20261201000050")
            res_clean = runner.invoke(app, ["status", "--json"])
            assert res_clean.exit_code == 0, res_clean.output
            clean_data = json.loads(res_clean.output)
            assert clean_data["index_health"]["healthy"] is True
            assert clean_data["index_health"]["vector_missing"] == 0

            res_clean_table = runner.invoke(app, ["status"])
            assert res_clean_table.exit_code == 0
            assert "jfox index repair" not in res_clean_table.output
