"""Final-review fix: /search must 409 when the live config KB differs from the pinned one (#609)."""

import pytest
from fastapi import HTTPException

from jfox.daemon import search_holder, server


class _StubEngine:
    last_embed_warning = None
    last_dimension_warning = None

    def __init__(self):
        self.bm25_index = type("B", (), {"check_stale_and_reload": lambda self: None})()

    def search(self, *a, **kw):
        return [{"id": "x", "score": 1.0}]


@pytest.fixture
def _pinned(monkeypatch):
    search_holder.reset_for_tests()
    search_holder.init_daemon_search(kb="default", engine_factory=_StubEngine)
    yield
    search_holder.reset_for_tests()


def test_live_kb_mismatch_returns_409(_pinned, monkeypatch):
    from jfox.config import config

    monkeypatch.setattr(config, "base_dir", __import__("pathlib").Path("/tmp/other"))
    req = server.SearchRequest(query="q", kb="default")
    with pytest.raises(HTTPException) as exc_info:
        server.search(req)
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "kb_mismatch"
    assert exc_info.value.detail["live_kb"] == "other"


def test_requested_kb_mismatch_still_409(_pinned, monkeypatch):
    from jfox.config import config

    monkeypatch.setattr(config, "base_dir", __import__("pathlib").Path("/tmp/default"))
    req = server.SearchRequest(query="q", kb="work")
    with pytest.raises(HTTPException) as exc_info:
        server.search(req)
    assert exc_info.value.status_code == 409


def test_all_three_agree_passes_through(_pinned, monkeypatch):
    from jfox.config import config

    monkeypatch.setattr(config, "base_dir", __import__("pathlib").Path("/tmp/default"))
    req = server.SearchRequest(query="q", kb="default")
    body = server.search(req)
    assert body["engine"] == "daemon"
    assert body["results"] == [{"id": "x", "score": 1.0}]
