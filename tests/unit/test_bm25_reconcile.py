"""Isolated unit tests for #616: BM25 id-level reconciliation and incremental repair.

Naming avoids tests/conftest.py auto-mark substrings so CI Fast runs every test.
"""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from jfox.bm25_index import BM25Index
from jfox.cli import app
from jfox.config import ZKConfig, config
from jfox.indexer import (
    Indexer,
    execute_repair,
    plan_repair,
    verify_bm25_index,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

runner = CliRunner()


class _StubStore:
    """Minimal store stub avoiding ChromaDB / model loading."""

    def __init__(self, ids=()):
        self._ids = list(ids)
        self.deleted = []
        self.upserted = []
        self.last_dimension_warning = None
        self.last_embed_warning = None

    def get_all_ids(self, strict=False):
        return list(self._ids)

    def get_vector_norms(self, batch_size=512, *, strict=True):
        return list(self._ids), [1.0] * len(self._ids)

    def delete_notes_batch(self, ids):
        self.deleted.append(list(ids))
        for nid in ids:
            if nid in self._ids:
                self._ids.remove(nid)
        return True

    def add_or_update_note(self, note):
        self.upserted.append(note.id)
        if note.id not in self._ids:
            self._ids.append(note.id)
        return True


def _write_note(
    notes_dir: Path,
    relpath: str,
    note_id: str,
    title: str = "Note",
    body: str = "knowledge content body",
    *,
    archived: bool = False,
) -> Path:
    path = notes_dir / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    archived_line = "archived: true\n" if archived else ""
    path.write_text(
        f"---\nid: '{note_id}'\ntitle: {title}\ntype: permanent\n"
        f"{archived_line}created: '2026-01-01T00:00:00'\n"
        f"updated: '2026-01-01T00:00:00'\n---\n\n# {title}\n\n{body}\n",
        encoding="utf-8",
    )
    return path


class TestBm25ReconcileVerify:
    """Read-only BM25 and dual-index id-level verification (#616)."""

    def test_verify_bm25_detects_missing_orphaned_and_includes_archived(self, tmp_path):
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        _write_note(cfg.notes_dir, "permanent/n1.md", "id-1", "Active Note", "alpha content")
        _write_note(
            cfg.notes_dir,
            "permanent/n2.md",
            "id-2",
            "Archived Note",
            "beta content",
            archived=True,
        )

        bm25 = BM25Index(index_dir=cfg.zk_dir)
        bm25.add_documents_batch([("id-1", "Active Note alpha content", "permanent")])
        bm25.add_documents_batch([("ghost-9", "Ghost Note", "permanent")])

        res = verify_bm25_index(cfg, bm25)
        assert res["checked"] == "bm25"
        assert res["bm25_missing_from_index"] == ["id-2"]
        assert res["bm25_orphaned_in_index"] == ["ghost-9"]
        assert res["bm25_total_indexed"] == 2
        assert res["bm25_healthy"] is False
        assert res["healthy"] is False

    def test_dual_verify_marks_unhealthy_on_bm25_only_drift(self, tmp_path):
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        _write_note(cfg.notes_dir, "permanent/n1.md", "id-1", "First", "hello world")
        _write_note(cfg.notes_dir, "permanent/n2.md", "id-2", "Second", "second doc")

        store = _StubStore(ids=["id-1", "id-2"])
        bm25 = BM25Index(index_dir=cfg.zk_dir)
        bm25.add_documents_batch([("id-1", "First hello world", "permanent")])

        indexer = Indexer(cfg, store, bm25_index=bm25)
        res = indexer.verify_index()

        assert res["checked"] == "vector_store+bm25"
        assert res["vector_healthy"] is True
        assert res["bm25_healthy"] is False
        assert res["healthy"] is False
        assert res["missing_from_index"] == []
        assert res["orphaned_in_index"] == []
        assert res["bm25_missing_from_index"] == ["id-2"]
        assert res["bm25_orphaned_in_index"] == []

    def test_dual_verify_fails_closed_on_corrupt_bm25(self, tmp_path):
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        _write_note(cfg.notes_dir, "permanent/n1.md", "id-1", "First", "body")

        class _CorruptBM25:
            load_status = "invalid"
            doc_ids = []

            def check_stale_and_reload(self):
                return False

        indexer = Indexer(cfg, _StubStore(ids=["id-1"]), bm25_index=_CorruptBM25())
        res = indexer.verify_index()
        assert "error" in res
        assert "BM25" in res["error"]


class TestBm25IncrementalRepair:
    """Repair planning and single-rebuild / single-save execution for pure BM25 drift."""

    def test_plan_repair_marks_pure_bm25_drift_non_noop_even_without_encode(self):
        verification = {
            "missing_from_index": [],
            "orphaned_in_index": [],
            "bm25_missing_from_index": ["id-2", "id-3"],
            "bm25_orphaned_in_index": ["ghost-1"],
            "checked": "vector_store+bm25",
        }
        plan = plan_repair(verification, embedding_available=False)
        assert plan.noop is False
        assert plan.checked == "vector_store+bm25"
        assert plan.to_index == []
        assert plan.to_remove == []
        assert plan.bm25_to_add == ["id-2", "id-3"]
        assert plan.bm25_to_remove == ["ghost-1"]

    def test_execute_repair_fixes_n_bm25_missing_with_single_rebuild_and_save(self, tmp_path):
        """Fixing N BM25-missing notes calls _rebuild_index and _save exactly once each."""
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        for i in range(1, 5):
            _write_note(
                cfg.notes_dir,
                f"permanent/id-{i}-note.md",
                f"id-{i}",
                f"Title {i}",
                f"distinctive text body number {i}",
            )

        store = _StubStore(ids=["id-1", "id-2", "id-3", "id-4"])
        bm25 = BM25Index(index_dir=cfg.zk_dir)
        bm25.add_documents_batch([("id-1", "Title 1 distinctive text body number 1", "permanent")])

        indexer = Indexer(cfg, store, bm25_index=bm25)
        verification = indexer.verify_index()
        plan = plan_repair(verification, embedding_available=False)
        assert plan.bm25_to_add == ["id-2", "id-3", "id-4"]

        rebuild_calls = 0
        save_calls = 0
        orig_rebuild = bm25._rebuild_index
        orig_save = bm25._save

        def counted_rebuild():
            nonlocal rebuild_calls
            rebuild_calls += 1
            return orig_rebuild()

        def counted_save():
            nonlocal save_calls
            save_calls += 1
            return orig_save()

        bm25._rebuild_index = counted_rebuild
        bm25._save = counted_save

        report = execute_repair(plan, store, bm25, cfg)

        assert report.to_dict()["success"] is True
        assert report.checked == "vector_store+bm25"
        assert report.bm25_added == 3
        assert report.bm25_removed == 0
        assert report.repaired == []
        assert store.upserted == []  # zero vector store writes
        assert rebuild_calls == 1
        assert save_calls == 1
        assert set(bm25.doc_ids) == {"id-1", "id-2", "id-3", "id-4"}

        # Fresh reload from disk confirms persisted state + optimistic concurrency intact
        reloaded = BM25Index(index_dir=cfg.zk_dir)
        assert set(reloaded.doc_ids) == {"id-1", "id-2", "id-3", "id-4"}

    def test_execute_repair_removes_bm25_only_orphans_in_single_pass(self, tmp_path):
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        _write_note(cfg.notes_dir, "permanent/n1.md", "id-1", "Keep", "hello")

        store = _StubStore(ids=["id-1"])
        bm25 = BM25Index(index_dir=cfg.zk_dir)
        bm25.add_documents_batch(
            [
                ("id-1", "Keep hello", "permanent"),
                ("ghost-a", "old a", "permanent"),
                ("ghost-b", "old b", "permanent"),
            ]
        )

        indexer = Indexer(cfg, store, bm25_index=bm25)
        plan = plan_repair(indexer.verify_index(), embedding_available=False)
        assert plan.bm25_to_remove == ["ghost-a", "ghost-b"]

        rebuild_calls = 0
        save_calls = 0
        orig_rebuild = bm25._rebuild_index
        orig_save = bm25._save

        def counted_rebuild():
            nonlocal rebuild_calls
            rebuild_calls += 1
            return orig_rebuild()

        def counted_save():
            nonlocal save_calls
            save_calls += 1
            return orig_save()

        bm25._rebuild_index = counted_rebuild
        bm25._save = counted_save

        report = execute_repair(plan, store, bm25, cfg)

        assert report.to_dict()["success"] is True
        assert report.bm25_removed == 2
        assert store.deleted == []  # vector store untouched
        assert rebuild_calls == 1
        assert save_calls == 1
        assert set(bm25.doc_ids) == {"id-1"}


class TestBm25CliDualVerifyRepair:
    """CLI `jfox index verify` and `jfox index repair` with --format json on pure BM25 drift."""

    def test_cli_verify_and_repair_heal_bm25_only_drift(self, tmp_path, monkeypatch):
        kb_dir = tmp_path / "kb"
        kb_dir.mkdir()
        monkeypatch.setattr(config, "base_dir", kb_dir)
        config.__post_init__()
        config.ensure_dirs()

        _write_note(config.notes_dir, "permanent/id-1-one.md", "id-1", "One", "alpha")
        _write_note(config.notes_dir, "permanent/id-2-two.md", "id-2", "Two", "beta")

        store = _StubStore(ids=["id-1", "id-2"])
        bm25 = BM25Index(index_dir=config.zk_dir)
        bm25.add_documents_batch(
            [
                ("id-1", "One alpha", "permanent"),
                ("ghost-1", "Ghost old", "permanent"),
            ]
        )

        with (
            patch("jfox.vector_store.get_vector_store", return_value=store),
            patch("jfox.bm25_index.get_bm25_index", return_value=bm25),
            patch("jfox.embedding_backend.is_embedding_service_available", return_value=False),
        ):
            v1 = runner.invoke(app, ["index", "verify", "--format", "json"])
            assert v1.exit_code == 0, v1.output
            d1 = json.loads(v1.output)
            assert d1["success"] is True
            assert d1["checked"] == "vector_store+bm25"
            assert d1["healthy"] is False
            assert d1["vector_healthy"] is True
            assert d1["bm25_healthy"] is False
            assert d1["bm25_missing_from_index"] == ["id-2"]
            assert d1["bm25_orphaned_in_index"] == ["ghost-1"]

            rep = runner.invoke(app, ["index", "repair", "--format", "json"])
            assert rep.exit_code == 0, rep.output
            dr = json.loads(rep.output)
            assert dr["success"] is True
            assert dr["checked"] == "vector_store+bm25"
            assert dr["noop"] is False
            assert dr["bm25_added"] == 1
            assert dr["bm25_removed"] == 1

            v2 = runner.invoke(app, ["index", "verify", "--format", "json"])
            assert v2.exit_code == 0, v2.output
            d2 = json.loads(v2.output)
            assert d2["healthy"] is True
            assert d2["bm25_healthy"] is True
            assert d2["bm25_missing_from_index"] == []
            assert d2["bm25_orphaned_in_index"] == []
