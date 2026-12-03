"""RepairReport.to_dict() 契约单测（#387 A16：success:false 必带非空 error）。"""

from jfox.indexer import RepairReport


def test_success_true_has_no_error_key():
    r = RepairReport()
    d = r.to_dict()
    assert d["success"] is True
    assert "error" not in d
    assert d["checked"] == "vector_store"
    assert d["noop"] is True


def test_failed_entries_produce_error():
    r = RepairReport(failed=[{"id": "a", "stage": "index", "error": "boom"}], bm25_saved=True)
    d = r.to_dict()
    assert d["success"] is False
    assert d["error"] == "repair finished with 1 failed entry(ies)"


def test_multiple_failed_entries_counted():
    r = RepairReport(
        failed=[
            {"id": "a", "stage": "index", "error": "x"},
            {"id": None, "stage": "bm25_add", "error": "y"},
        ]
    )
    assert r.to_dict()["error"] == "repair finished with 2 failed entry(ies)"


def test_bm25_not_saved_without_failed_is_defensive_error():
    r = RepairReport(failed=[], bm25_saved=False)
    d = r.to_dict()
    assert d["success"] is False
    assert d["error"] == "BM25 sync failed, vector fixes kept"


def test_failed_takes_precedence_over_bm25_message():
    r = RepairReport(failed=[{"id": "a", "stage": "index", "error": "boom"}], bm25_saved=False)
    assert r.to_dict()["error"].startswith("repair finished with")
