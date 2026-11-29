"""Unit tests for the pure layer of the remote search client (#609 A1/A2/A3)."""

import pytest

from jfox.search_engine import SearchMode
from jfox.search_remote import (
    SearchProtocolError,
    build_search_payload,
    parse_search_response,
    should_use_daemon_search,
)


class TestShouldUseDaemonSearch:
    """A1: pure fallback decision, 2**3 truth table."""

    @pytest.mark.parametrize(
        "in_daemon,forced_local,daemon_alive,expected",
        [
            (False, False, True, True),  # happy path
            (False, False, False, False),  # daemon down
            (False, True, True, False),  # escape hatch wins
            (False, True, False, False),
            (True, False, True, False),  # inside daemon: never self-call
            (True, False, False, False),
            (True, True, True, False),
            (True, True, False, False),
        ],
    )
    def test_truth_table(self, in_daemon, forced_local, daemon_alive, expected):
        assert (
            should_use_daemon_search(
                in_daemon=in_daemon,
                forced_local=forced_local,
                daemon_alive=daemon_alive,
            )
            is expected
        )


class TestBuildSearchPayload:
    """A2: request shape."""

    def test_full_payload(self):
        payload = build_search_payload(
            query="RRF 融合",
            top_k=7,
            mode=SearchMode.SEMANTIC,
            note_type="permanent",
            tags=["jfox", "search"],
            include_archived=True,
            kb="default",
        )
        assert payload == {
            "query": "RRF 融合",
            "top_k": 7,
            "mode": "semantic",
            "note_type": "permanent",
            "tags": ["jfox", "search"],
            "include_archived": True,
            "kb": "default",
        }

    def test_none_tags_stay_none(self):
        payload = build_search_payload(
            query="q",
            top_k=5,
            mode=SearchMode.HYBRID,
            note_type=None,
            tags=None,
            include_archived=False,
            kb="default",
        )
        assert payload["tags"] is None
        assert payload["note_type"] is None
        assert payload["mode"] == "hybrid"


class TestParseSearchResponse:
    """A3: response parsing and protocol errors."""

    def test_happy_path(self):
        results, embed_warning, dim_warning = parse_search_response(
            {
                "results": [{"id": "20260101000000", "score": 0.9}],
                "embed_warning": "语义组件缺失",
                "dimension_warning": None,
                "kb": "default",
                "engine": "daemon",
            }
        )
        assert results == [{"id": "20260101000000", "score": 0.9}]
        assert embed_warning == "语义组件缺失"
        assert dim_warning is None

    def test_empty_results_is_valid(self):
        results, embed_warning, dim_warning = parse_search_response({"results": []})
        assert results == []
        assert embed_warning is None
        assert dim_warning is None

    @pytest.mark.parametrize("body", ["not-a-dict", None, [], 42])
    def test_non_object_body(self, body):
        with pytest.raises(SearchProtocolError):
            parse_search_response(body)

    @pytest.mark.parametrize("results", [None, "x", {"a": 1}, 3])
    def test_results_not_a_list(self, results):
        with pytest.raises(SearchProtocolError):
            parse_search_response({"results": results})

    def test_result_item_missing_id(self):
        with pytest.raises(SearchProtocolError):
            parse_search_response({"results": [{"score": 0.5}]})

    def test_result_item_not_dict(self):
        with pytest.raises(SearchProtocolError):
            parse_search_response({"results": ["20260101000000"]})

    def test_warning_wrong_type(self):
        with pytest.raises(SearchProtocolError):
            parse_search_response({"results": [], "embed_warning": 123})


import urllib.error

from jfox.search_remote import (
    DEFAULT_SEARCH_TIMEOUT,
    RemoteSearchEngine,
    SearchTransportError,
    _post_search,
)


class TestPostSearch:
    """A4: transport exception classification."""

    def test_success_returns_parsed_json(self, monkeypatch):
        captured = {}

        class _Resp:
            def read(self):
                return b'{"results": []}'

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None):
            captured["timeout"] = timeout
            captured["url"] = req.full_url
            return _Resp()

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        body = _post_search({"query": "q"}, timeout=3.5, url="http://127.0.0.1:9")

        assert body == {"results": []}
        assert captured["url"] == "http://127.0.0.1:9/search"
        assert captured["timeout"] == 3.5

    def test_http_error_becomes_transport_error(self, monkeypatch):
        def fake_urlopen(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 409, "conflict", None, None)

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        with pytest.raises(SearchTransportError):
            _post_search({"query": "q"}, url="http://127.0.0.1:9")

    def test_connection_error_becomes_transport_error(self, monkeypatch):
        def fake_urlopen(req, timeout=None):
            raise urllib.error.URLError("refused")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        with pytest.raises(SearchTransportError):
            _post_search({"query": "q"}, url="http://127.0.0.1:9")

    def test_invalid_json_becomes_transport_error(self, monkeypatch):
        class _Resp:
            def read(self):
                return b"<html>nope</html>"

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: _Resp())

        with pytest.raises(SearchTransportError):
            _post_search({"query": "q"}, url="http://127.0.0.1:9")

    def test_incomplete_read_becomes_transport_error(self, monkeypatch):
        """Daemon dying mid-body raises http.client.IncompleteRead (an HTTPException,
        not an OSError). It must become SearchTransportError so the client falls back."""
        import http.client

        class _Resp:
            def read(self):
                raise http.client.IncompleteRead(b"partial")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: _Resp())

        with pytest.raises(SearchTransportError):
            _post_search({"query": "q"}, url="http://127.0.0.1:9")

    def test_non_serializable_payload_becomes_transport_error(self, monkeypatch):
        called = {"n": 0}

        def fake_urlopen(req, timeout=None):
            called["n"] += 1
            raise AssertionError("must not reach the network")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        with pytest.raises(SearchTransportError):
            _post_search({"query": object()}, url="http://127.0.0.1:9")
        assert called["n"] == 0


class TestRemoteSearchEngine:
    """A4 fallback + A6 warning round-trip + A12 env extraction."""

    def _engine(self, **kwargs):
        return RemoteSearchEngine(kb="default", **kwargs)

    def test_remote_success_sets_warnings(self, monkeypatch):
        def fake_post(payload, *, timeout=DEFAULT_SEARCH_TIMEOUT, url=None):
            assert payload["kb"] == "default"
            return {
                "results": [{"id": "a", "score": 1.0}],
                "embed_warning": "degraded",
                "dimension_warning": "dim mismatch",
            }

        monkeypatch.setattr("jfox.search_remote._post_search", fake_post)

        engine = self._engine()
        results = engine.search("q")

        assert results == [{"id": "a", "score": 1.0}]
        assert engine.last_embed_warning == "degraded"
        assert engine.last_dimension_warning == "dim mismatch"

    def test_transport_failure_falls_back_to_local(self, monkeypatch):
        def fake_post(payload, *, timeout=DEFAULT_SEARCH_TIMEOUT, url=None):
            raise SearchTransportError("down")

        class _FakeLocal:
            last_embed_warning = "local embed hint"
            last_dimension_warning = None

            def search(self, *a, **kw):
                return [{"id": "local", "score": 0.5}]

        monkeypatch.setattr("jfox.search_remote._post_search", fake_post)
        monkeypatch.setattr(
            "jfox.search_remote.RemoteSearchEngine._build_local_engine",
            staticmethod(lambda: _FakeLocal()),
        )

        engine = self._engine()
        results = engine.search("q")

        assert results == [{"id": "local", "score": 0.5}]
        # Warnings come from the local engine, never stale remote values.
        assert engine.last_embed_warning == "local embed hint"
        assert engine.last_dimension_warning is None

    def test_protocol_error_falls_back_to_local(self, monkeypatch):
        monkeypatch.setattr(
            "jfox.search_remote._post_search",
            lambda payload, *, timeout=DEFAULT_SEARCH_TIMEOUT, url=None: {"results": "bad"},
        )

        class _FakeLocal:
            last_embed_warning = None
            last_dimension_warning = None

            def search(self, *a, **kw):
                return []

        monkeypatch.setattr(
            "jfox.search_remote.RemoteSearchEngine._build_local_engine",
            staticmethod(lambda: _FakeLocal()),
        )

        engine = self._engine()
        assert engine.search("q") == []

    def test_local_engine_is_cached(self, monkeypatch):
        calls = {"n": 0}

        def fake_post(payload, *, timeout=DEFAULT_SEARCH_TIMEOUT, url=None):
            raise SearchTransportError("down")

        class _FakeLocal:
            last_embed_warning = None
            last_dimension_warning = None

            def search(self, *a, **kw):
                return []

        def fake_build():
            calls["n"] += 1
            return _FakeLocal()

        monkeypatch.setattr("jfox.search_remote._post_search", fake_post)
        monkeypatch.setattr(
            "jfox.search_remote.RemoteSearchEngine._build_local_engine",
            staticmethod(fake_build),
        )

        engine = self._engine()
        engine.search("q")
        engine.search("q")

        assert calls["n"] == 1, "fallback engine must be constructed once and cached"


class TestEnvExtraction:
    """A12: all four JFOX_SEARCH_* / JFOX_DAEMON_PROCESS knobs."""

    def test_timeout_env_forwarded_to_transport(self, monkeypatch):
        captured = {}

        def fake_post(payload, *, timeout=DEFAULT_SEARCH_TIMEOUT, url=None):
            captured["timeout"] = timeout
            return {"results": [], "embed_warning": None, "dimension_warning": None}

        monkeypatch.setenv("JFOX_SEARCH_TIMEOUT", "1.5")
        monkeypatch.setattr("jfox.search_remote._post_search", fake_post)

        RemoteSearchEngine(kb="default").search("q")
        assert captured["timeout"] == 1.5

    def test_invalid_timeout_env_falls_back_to_default(self, monkeypatch, caplog):
        captured = {}

        def fake_post(payload, *, timeout=DEFAULT_SEARCH_TIMEOUT, url=None):
            captured["timeout"] = timeout
            return {"results": [], "embed_warning": None, "dimension_warning": None}

        monkeypatch.setenv("JFOX_SEARCH_TIMEOUT", "not-a-number")
        monkeypatch.setattr("jfox.search_remote._post_search", fake_post)

        RemoteSearchEngine(kb="default").search("q")
        assert captured["timeout"] == DEFAULT_SEARCH_TIMEOUT

    def test_infinite_timeout_env_falls_back_to_default(self, monkeypatch):
        captured = {}

        def fake_post(payload, *, timeout=DEFAULT_SEARCH_TIMEOUT, url=None):
            captured["timeout"] = timeout
            return {"results": [], "embed_warning": None, "dimension_warning": None}

        monkeypatch.setenv("JFOX_SEARCH_TIMEOUT", "inf")
        monkeypatch.setattr("jfox.search_remote._post_search", fake_post)

        RemoteSearchEngine(kb="default").search("q")
        assert captured["timeout"] == DEFAULT_SEARCH_TIMEOUT

    def test_debug_env_escalates_fallback_log(self, monkeypatch, caplog):
        import logging

        monkeypatch.setattr(
            "jfox.search_remote._post_search",
            lambda payload, *, timeout=DEFAULT_SEARCH_TIMEOUT, url=None: (_ for _ in ()).throw(
                SearchTransportError("down")
            ),
        )

        class _FakeLocal:
            last_embed_warning = None
            last_dimension_warning = None

            def search(self, *a, **kw):
                return []

        monkeypatch.setattr(
            "jfox.search_remote.RemoteSearchEngine._build_local_engine",
            staticmethod(lambda: _FakeLocal()),
        )

        monkeypatch.delenv("JFOX_SEARCH_DEBUG", raising=False)
        with caplog.at_level(logging.DEBUG, logger="jfox.search_remote"):
            RemoteSearchEngine(kb="default").search("q")
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

        caplog.clear()
        monkeypatch.setenv("JFOX_SEARCH_DEBUG", "1")
        with caplog.at_level(logging.DEBUG, logger="jfox.search_remote"):
            RemoteSearchEngine(kb="default").search("q")
        assert [r for r in caplog.records if r.levelno >= logging.WARNING]


class TestKbResolution:
    """§4.4: kb is config.base_dir.name at call time."""

    def test_kb_defaults_to_config_base_dir_name(self, monkeypatch):
        captured = {}

        def fake_post(payload, *, timeout=DEFAULT_SEARCH_TIMEOUT, url=None):
            captured["kb"] = payload["kb"]
            return {"results": [], "embed_warning": None, "dimension_warning": None}

        monkeypatch.setattr("jfox.search_remote._post_search", fake_post)

        RemoteSearchEngine().search("q")

        from jfox.config import config

        assert captured["kb"] == config.base_dir.name

    def test_explicit_kb_overrides(self, monkeypatch):
        captured = {}

        def fake_post(payload, *, timeout=DEFAULT_SEARCH_TIMEOUT, url=None):
            captured["kb"] = payload["kb"]
            return {"results": [], "embed_warning": None, "dimension_warning": None}

        monkeypatch.setattr("jfox.search_remote._post_search", fake_post)

        RemoteSearchEngine(kb="other").search("q")
        assert captured["kb"] == "other"
