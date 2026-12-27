"""Unit tests for #731 row-level L2 norm audit, chunked norm reading, and CLI verify output.

Naming intentionally avoids conftest.py slow/model auto-marker substrings so every
test runs in CI Fast.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from jfox.bm25_index import BM25Index
from jfox.cli import app
from jfox.config import ZKConfig
from jfox.indexer import Indexer, audit_vector_norms
from jfox.vector_store import VectorStore, VectorStoreReadError

pytestmark = [pytest.mark.unit, pytest.mark.fast]

runner = CliRunner()


def _write_note(notes_dir: Path, note_id: str, title: str = "Sample") -> Path:
    path = notes_dir / "permanent" / f"{note_id}-sample.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nid: '{note_id}'\ntitle: {title}\ntype: permanent\n"
        "created: '2026-12-27T00:00:00'\n---\n\n"
        f"# {title}\n\nbody text\n",
        encoding="utf-8",
    )
    return path


class _FakeCollection:
    """Minimal Chroma collection stub supporting batched ids/embeddings lookups."""

    def __init__(self, rows: dict[str, list[float]], *, fail_on_get: Exception | None = None):
        self._rows = rows
        self._fail_on_get = fail_on_get
        self.batch_calls: list[list[str]] = []

    def get(self, ids=None, include=None):
        if self._fail_on_get is not None:
            raise self._fail_on_get
        if ids is None:
            return {"ids": list(self._rows.keys())}
        self.batch_calls.append(list(ids))
        found_ids = [nid for nid in ids if nid in self._rows]
        if include and "embeddings" in include:
            return {
                "ids": found_ids,
                "embeddings": [self._rows[nid] for nid in found_ids],
            }
        return {"ids": found_ids}


class _StubStore:
    """Lightweight store stub with configurable IDs and norm rows."""

    def __init__(self, ids, norms=None, *, norm_error: Exception | None = None):
        self._ids = list(ids)
        self._norms = norms
        self._norm_error = norm_error

    def get_all_ids(self, strict: bool = False):
        return list(self._ids)

    def get_vector_norms(self, batch_size: int = 512, *, strict: bool = True):
        if self._norm_error is not None:
            if strict:
                raise self._norm_error
            return [], []
        if self._norms is None:
            return list(self._ids), [1.0] * len(self._ids)
        return list(self._ids), list(self._norms)


class TestAuditNormsPure:
    """A1: pure audit_vector_norms coverage for all healthy and anomalous cases."""

    def test_audit_norms_empty_collection(self):
        report = audit_vector_norms([], [])
        assert report == {
            "checked": 0,
            "healthy": True,
            "abnormal_count": 0,
            "nonfinite_or_zero_count": 0,
            "abnormal_ids": [],
            "reasons": [],
            "min_norm": None,
            "median_norm": None,
            "max_norm": None,
        }

    def test_audit_norms_length_mismatch_raises(self):
        with pytest.raises(ValueError, match="mismatch"):
            audit_vector_norms(["a", "b"], [1.0])

    def test_audit_norms_healthy_unit_rows(self):
        report = audit_vector_norms(["n1", "n2", "n3"], [1.0, 0.9998, 1.0002])
        assert report["healthy"] is True
        assert report["abnormal_count"] == 0
        assert report["abnormal_ids"] == []
        assert report["reasons"] == []
        assert report["min_norm"] == 0.9998
        assert report["median_norm"] == 1.0
        assert report["max_norm"] == 1.0002

    def test_audit_norms_uniform_small_mock_rows_not_flagged(self):
        # Synthetic test fixtures often emit fixed small vectors like [0.1, 0.2, 0.3] -> norm 0.374.
        report = audit_vector_norms(["m1", "m2", "m3"], [0.374166, 0.374166, 0.374166])
        assert report["healthy"] is True
        assert report["abnormal_count"] == 0
        assert report["reasons"] == []

    def test_audit_norms_detects_mixed_unit_and_high_norm_incident(self):
        # Mirrors the real default KB incident: unit bge-m3 (1.0) mixed with unnormalized (~23.5).
        report = audit_vector_norms(
            ["ok1", "ok2", "bad2", "bad1"],
            [1.0, 1.0001, 24.12, 23.51],
        )
        assert report["healthy"] is False
        assert report["abnormal_count"] == 2
        assert report["abnormal_ids"] == ["bad1", "bad2"]
        assert report["reasons"] == ["mixed_norm_scales", "non_unit_high_norm"]
        assert report["min_norm"] == 1.0
        assert report["max_norm"] == 24.12

    def test_audit_norms_detects_all_unnormalized_high_norm(self):
        report = audit_vector_norms(["b1", "b2", "b3"], [23.1, 24.0, 25.2])
        assert report["healthy"] is False
        assert report["abnormal_count"] == 3
        assert report["abnormal_ids"] == ["b1", "b2", "b3"]
        assert report["reasons"] == ["non_unit_high_norm"]

    def test_audit_norms_detects_zero_nan_inf_without_poisoning_stats(self):
        report = audit_vector_norms(
            ["ok", "zero", "nan_row", "inf_row"],
            [1.0, 0.0, math.nan, math.inf],
        )
        assert report["healthy"] is False
        assert report["nonfinite_or_zero_count"] == 3
        assert report["abnormal_count"] == 3
        assert report["abnormal_ids"] == ["inf_row", "nan_row", "zero"]
        assert report["reasons"] == ["nonfinite_or_zero"]
        assert report["min_norm"] == 1.0
        assert report["median_norm"] == 1.0
        assert report["max_norm"] == 1.0

    def test_audit_norms_all_nonfinite_keeps_stats_none(self):
        report = audit_vector_norms(["a", "b"], [math.nan, 0.0])
        assert report["healthy"] is False
        assert report["nonfinite_or_zero_count"] == 2
        assert report["min_norm"] is None
        assert report["median_norm"] is None
        assert report["max_norm"] is None

    def test_audit_norms_detects_heterogeneous_non_unit_spread(self):
        report = audit_vector_norms(
            ["s1", "s2", "s3", "s4", "hi"],
            [0.4, 0.41, 0.4, 0.39, 1.4],
        )
        assert report["healthy"] is False
        assert report["reasons"] == ["heterogeneous_norm_spread"]
        assert report["abnormal_ids"] == ["hi"]


class TestChunkedNormReadAndVerify:
    """A2: chunked VectorStore.get_vector_norms and Indexer.verify_index integration."""

    def test_verify_chunked_norm_reader_chunks_and_preserves_nan(self, tmp_path: Path):
        rows = {
            "id1": [1.0, 0.0],
            "id2": [0.0, 2.0],
            "id3": [3.0, 4.0],
            "id4": [math.nan, 1.0],
            "id5": [0.0, 0.0],
        }
        fake_col = _FakeCollection(rows)
        store = VectorStore(persist_directory=tmp_path / "chroma")
        store.collection = fake_col

        ids, norms = store.get_vector_norms(batch_size=2, strict=True)
        assert len(fake_col.batch_calls) == 3
        assert [len(b) for b in fake_col.batch_calls] == [2, 2, 1]
        assert ids == ["id1", "id2", "id3", "id4", "id5"]
        assert norms[0] == pytest.approx(1.0)
        assert norms[1] == pytest.approx(2.0)
        assert norms[2] == pytest.approx(5.0)
        assert math.isnan(norms[3])
        assert norms[4] == pytest.approx(0.0)

    def test_verify_chunked_norm_reader_empty_and_validation(self, tmp_path: Path):
        store = VectorStore(persist_directory=tmp_path / "chroma")
        store.collection = _FakeCollection({})
        assert store.get_vector_norms(batch_size=4, strict=True) == ([], [])

        with pytest.raises(ValueError, match="batch_size"):
            store.get_vector_norms(batch_size=0)

    def test_verify_chunked_norm_reader_corrupt_chunk_fails_closed(self, tmp_path: Path):
        store = VectorStore(persist_directory=tmp_path / "chroma")

        class _CorruptCollection:
            def get(self, ids=None, include=None):
                if ids is None:
                    return {"ids": ["id1"]}
                return {"ids": ["id1"], "embeddings": None}

        store.collection = _CorruptCollection()
        with pytest.raises(VectorStoreReadError, match="Corrupt"):
            store.get_vector_norms(strict=True)
        assert store.get_vector_norms(strict=False) == ([], [])

    def test_verify_marks_unhealthy_when_check_norms_enabled(self, tmp_path: Path):
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        _write_note(cfg.notes_dir, "202612270001", "Good")
        _write_note(cfg.notes_dir, "202612270002", "Corrupt")

        bm25 = BM25Index(index_dir=cfg.zk_dir)
        bm25.doc_ids = ["202612270001", "202612270002"]
        bm25.load_status = "loaded"

        store = _StubStore(["202612270001", "202612270002"], [1.0, 23.7])
        indexer = Indexer(cfg, store, bm25_index=bm25)

        # Default check_norms=False stays ID-only and healthy (backward compatible).
        id_only = indexer.verify_index()
        assert id_only["healthy"] is True
        assert "vector_norms" not in id_only

        # With check_norms=True, norm anomaly flips vector_healthy and healthy to False.
        with_norms = indexer.verify_index(check_norms=True)
        assert with_norms["missing_from_index"] == []
        assert with_norms["orphaned_in_index"] == []
        assert with_norms["bm25_healthy"] is True
        assert with_norms["vector_healthy"] is False
        assert with_norms["healthy"] is False
        assert with_norms["vector_norms"]["abnormal_ids"] == ["202612270002"]
        assert "mixed_norm_scales" in with_norms["vector_norms"]["reasons"]

    def test_verify_check_norms_fail_closed_on_read_error_or_missing_method(self, tmp_path: Path):
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        _write_note(cfg.notes_dir, "202612270001", "N1")

        # Missing get_vector_norms on minimal stub fails closed when check_norms=True.
        class _IdOnlyStore:
            def get_all_ids(self, strict: bool = False):
                return ["202612270001"]

        res_missing = Indexer(cfg, _IdOnlyStore()).verify_index(check_norms=True)
        assert "error" in res_missing
        assert "get_vector_norms" in res_missing["error"]

        # Runtime read error fails closed.
        res_err = Indexer(
            cfg, _StubStore(["202612270001"], norm_error=RuntimeError("boom"))
        ).verify_index(check_norms=True)
        assert "error" in res_err
        assert "boom" in res_err["error"]


class TestCliVerifyNormOutput:
    """A3: CLI `jfox index verify` text and JSON contract for norm anomalies."""

    def test_cli_verify_json_and_text_report_anomalies(self, tmp_path: Path):
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        _write_note(cfg.notes_dir, "202612270001", "Healthy")
        _write_note(cfg.notes_dir, "202612270002", "Drifted")

        fake_bm25 = BM25Index(index_dir=cfg.zk_dir)
        fake_bm25.doc_ids = ["202612270001", "202612270002"]
        fake_bm25.load_status = "loaded"
        fake_store = _StubStore(["202612270001", "202612270002"], [1.0, 24.5])

        with (
            patch("jfox.cli.config", cfg),
            patch("jfox.vector_store.get_vector_store", return_value=fake_store),
            patch("jfox.bm25_index.get_bm25_index", return_value=fake_bm25),
        ):
            json_res = runner.invoke(app, ["index", "verify", "--json"])
            assert json_res.exit_code == 0, json_res.output
            payload = json.loads(json_res.output)
            assert payload["success"] is True
            assert payload["healthy"] is False
            assert payload["vector_healthy"] is False
            assert payload["bm25_healthy"] is True
            assert payload["vector_norms"]["abnormal_count"] == 1
            assert payload["vector_norms"]["abnormal_ids"] == ["202612270002"]

            text_res = runner.invoke(app, ["index", "verify"])
            assert text_res.exit_code == 0, text_res.output
            assert "Index has issues" in text_res.output
            assert "anomalous" in text_res.output
            assert "202612270002" in text_res.output
            assert "jfox index rebuild" in text_res.output
