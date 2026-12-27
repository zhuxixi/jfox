"""#539 _index_status_payload 组装纯函数单测。"""

from jfox.cli import _index_status_payload


def test_payload_fields_and_none_state():
    vs = {"total_notes": 5, "persist_directory": "/tmp/x"}
    bm25 = {"indexed": 4, "version": 2, "index_path": "p", "index_exists": True}
    payload = _index_status_payload(vs, bm25, None)
    assert set(payload) == {
        "vector_store",
        "bm25_indexed",
        "last_rebuild",
        "last_repair",
        "last_repair_repaired",
        "last_repair_removed",
        "model_fingerprint",
    }
    assert payload["vector_store"] is vs
    assert payload["bm25_indexed"] == 4
    assert payload["last_rebuild"] is None
    assert payload["model_fingerprint"]["indexed_model"] == "unknown"
    assert payload["model_fingerprint"]["status"] == "runtime_unknown"


def test_payload_with_state():
    state = {"last_rebuild": "2026-10-09T21:00:00", "semantic": False, "notes": 7}
    payload = _index_status_payload({}, {"indexed": 7}, state)
    assert payload["bm25_indexed"] == 7
    assert payload["last_rebuild"] == "2026-10-09T21:00:00"


def test_payload_missing_indexed_key_defaults_zero():
    payload = _index_status_payload({}, {}, None)
    assert payload["bm25_indexed"] == 0


def test_status_payload_last_repair_defaults_none():
    payload = _index_status_payload({"total_notes": 0}, {"indexed": 0}, None)
    assert payload["last_repair"] is None


def test_status_payload_last_repair_from_state():
    payload = _index_status_payload({}, {}, {"last_repair": "2026-12-02T12:00:00"})
    assert payload["last_repair"] == "2026-12-02T12:00:00"


def test_payload_repair_counts_default_none():
    payload = _index_status_payload({}, {}, None)
    assert payload["last_repair_repaired"] is None
    assert payload["last_repair_removed"] is None


def test_payload_repair_counts_from_state():
    payload = _index_status_payload(
        {}, {}, {"last_repair": "2026-12-02T12:00:00", "repaired": 3, "removed": 1}
    )
    assert payload["last_repair_repaired"] == 3
    assert payload["last_repair_removed"] == 1
