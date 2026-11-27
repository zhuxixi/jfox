"""A11 data source: get_daemon_status() must surface /search/status."""

import json

from jfox.daemon import process


def test_status_includes_search_engine(monkeypatch, tmp_path):
    monkeypatch.setattr(
        process, "_read_pid_file", lambda: {"pid": 1, "host": "127.0.0.1", "port": 18700}
    )
    monkeypatch.setattr(
        process, "_http_health_check", lambda *a, **kw: {"pid": 1, "model": "m", "dimension": 8}
    )

    class _Resp:
        def read(self):
            return json.dumps(
                {
                    "ready": True,
                    "kb": "default",
                    "bm25_docs": 3,
                    "chroma_count": 3,
                    "model": "m",
                    "dimension": 8,
                    "requests_served": 5,
                }
            ).encode()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: _Resp())

    status = process.get_daemon_status()

    assert status is not None
    assert status["search_engine"]["ready"] is True
    assert status["search_engine"]["bm25_docs"] == 3


def test_status_survives_missing_search_endpoint(monkeypatch):
    """An old daemon without /search must not break `jfox daemon status`."""
    monkeypatch.setattr(
        process, "_read_pid_file", lambda: {"pid": 1, "host": "127.0.0.1", "port": 18700}
    )
    monkeypatch.setattr(
        process, "_http_health_check", lambda *a, **kw: {"pid": 1, "model": "m", "dimension": 8}
    )

    def boom(*a, **kw):
        raise OSError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", boom)

    status = process.get_daemon_status()
    assert status is not None
    assert status["search_engine"] is None
