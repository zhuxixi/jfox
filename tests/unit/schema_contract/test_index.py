"""#539 schema 文档与 index status 实现的静态防漂移测试（#601 自 test_json_schema_contract_doc.py 拆分）。"""

from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
DOC = REPO_ROOT / "docs" / "json-schemas.md"


def test_index_status_fields_documented():
    text = DOC.read_text(encoding="utf-8")
    assert (
        "`status`：`success, vector_store, bm25_indexed, last_rebuild, last_repair, "
        "last_repair_repaired, last_repair_removed, model_fingerprint{"
        "indexed_model,indexed_fingerprint,indexed_dimension,"
        "current_model,current_fingerprint,current_dimension,"
        "current_source,status,consistent,mismatch_reasons[]}`" in text
    )


def test_index_repair_fields_documented():
    text = DOC.read_text(encoding="utf-8")
    assert "vector_dimension_warning, semantic_index_warning" in text
    assert "实际变更数" in text


def test_index_status_dead_fields_removed_from_doc():
    text = DOC.read_text(encoding="utf-8")
    assert "success, total_indexed, last_indexed, pending_changes, vector_store" not in text


def test_index_verify_norm_fields_documented():
    text = DOC.read_text(encoding="utf-8")
    assert (
        "vector_norms{checked, healthy, abnormal_count, nonfinite_or_zero_count, "
        "abnormal_ids[], reasons[], min_norm, median_norm, max_norm}" in text
    )


def test_index_rebuild_incremental_fields_documented():
    text = DOC.read_text(encoding="utf-8")
    assert (
        "`rebuild`：`success, mode, fallback_reasons[], indexed, reused, removed, "
        "semantic_skipped, bm25_rebuilt, bm25_indexed" in text
    )
