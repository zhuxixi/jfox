"""A15: _http_health_check must accept an injectable timeout (#609)."""

import inspect

from jfox.daemon import process


def test_timeout_parameter_exists_with_default_2s():
    sig = inspect.signature(process._http_health_check)
    assert "timeout" in sig.parameters
    assert sig.parameters["timeout"].default == 2.0


def test_timeout_forwarded_to_urlopen(monkeypatch):
    """The retrieval hot path passes 0.2 s; verify it actually reaches urlopen."""
    captured = {}

    class _FakeResponse:
        def read(self):
            return b'{"status": "ok"}'

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(url, timeout=None):
        captured["timeout"] = timeout
        captured["url"] = url
        return _FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    result = process._http_health_check("127.0.0.1", 18700, timeout=0.2)

    assert result == {"status": "ok"}
    assert captured["timeout"] == 0.2


def test_default_timeout_preserved(monkeypatch):
    """Existing callers (is_daemon_running etc.) must still get 2.0 s."""
    captured = {}

    class _FakeResponse:
        def read(self):
            return b'{"status": "ok"}'

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(url, timeout=None):
        captured["timeout"] = timeout
        return _FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    process._http_health_check("127.0.0.1", 18700)

    assert captured["timeout"] == 2.0
