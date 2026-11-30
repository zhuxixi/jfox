# Resident Search Engine Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move `HybridSearchEngine` into the existing FastAPI daemon so `jfox search` / `query` / `suggest-links` stop paying ~2.7 s of per-process re-initialization, dropping single-query CPU from 4.22 s to ~0.6 s.

**Architecture:** Polymorphic swap at `get_search_engine()`. When the daemon is reachable it returns a thin `RemoteSearchEngine` that POSTs to `/search`; otherwise it returns the existing `HybridSearchEngine`. All business code (`note.search_notes()` and its four call sites) stays untouched because both classes expose the same `search()` signature plus `last_embed_warning` / `last_dimension_warning`. Any transport, protocol, or KB-mismatch failure falls back silently to a locally-constructed engine.

**Tech Stack:** Python 3.10+, FastAPI (already a daemon dependency), `urllib.request` (no new deps), pytest, Typer.

**Spec:** `docs/superpowers/specs/2026-11-27-resident-search-engine-design.md` (issue #609)

## Global Constraints

- **Do not change `DEFAULT_HOST = "127.0.0.1"`** (`jfox/daemon/__init__.py:3`) and do not add remote-URL configuration. Remote daemon is out of scope.
- **`results` in the `/search` response must be the verbatim serialization of `HybridSearchEngine.search()`** — no re-assembly, no key renaming, `search_mode` preserved.
- **`kb` is always `config.base_dir.name` at call time** — never the raw `--kb` argument, never a hand-built name.
- **Every fallback is silent** (debug log by default; warning only when `JFOX_SEARCH_DEBUG` is set). A daemon problem must never break `jfox search`.
- **The daemon engine must NOT use the `get_search_engine()` global slot** — `auto_summary/runner.py:647` calls `use_kb()` inside the daemon process, which runs `_reset_singletons()` and would destroy it.
- **`check_stale_and_reload()` must be called explicitly by the `/search` handler** — `HybridSearchEngine.search()` does NOT call it (verified: the only call site in the whole repo is `search_engine.py:57`, inside `__init__`).
- **Never use the `cli` / `cli_fast` fixtures** in `tests/integration/test_daemon_resident_retrieval.py` — they spawn subprocesses that auto-append `--kb` and cannot see `monkeypatch`ed `PID_FILE`.
- **Do not touch the #519 semantic refusal gate** (`cli.py:1070-1076`). It must stay in place and stay *before* `get_search_engine()`; do not add status-field parsing to it. Sending a degraded daemon 200 is the existing semantics and stays that way.
- Run `uv run pytest` for all test commands. Formatting: `uv run black jfox/ tests/`, lint: `uv run ruff check jfox/ tests/`.

---

### Task 1: Pure functions — fallback decision and protocol codec

**Spec IDs:** A1, A2, A3
**Files:**

- Create: `jfox/search_remote.py`
- Test: `tests/unit/test_remote_engine_client.py`

**Interfaces:**

- Consumes: `SearchMode` from `jfox.search_engine` (imported at module top; no cycle because `search_engine.get_search_engine()` imports this module lazily inside the function body)
- Produces:
  - `SearchProtocolError(RuntimeError)`, `SearchTransportError(RuntimeError)`
  - `should_use_daemon_search(*, in_daemon: bool, forced_local: bool, daemon_alive: bool) -> bool`
  - `build_search_payload(*, query: str, top_k: int, mode: SearchMode, note_type: str | None, tags: list[str] | None, include_archived: bool, kb: str) -> dict`
  - `parse_search_response(body: Any) -> tuple[list[dict], str | None, str | None]`
  - Constants: `DEFAULT_SEARCH_TIMEOUT = 10.0`, `ENV_FORCE_LOCAL = "JFOX_SEARCH_LOCAL"`, `ENV_TIMEOUT = "JFOX_SEARCH_TIMEOUT"`, `ENV_DEBUG = "JFOX_SEARCH_DEBUG"`

- [ ] **Step 1: Write the failing tests**

Create `tests/unit/test_remote_engine_client.py`:

```python
"""Unit tests for the pure layer of the remote search client (#609 A1/A2/A3)."""

import pytest

from jfox.search_engine import SearchMode
from jfox.search_remote import (
    SearchProtocolError,
    build_search_payload,
    parse_search_response,
    should_use_daemon_search,
)


class TestDaemonDecision:
    """A1: pure fallback decision, 2**3 truth table."""

    @pytest.mark.parametrize(
        "in_daemon,forced_local,daemon_alive,expected",
        [
            (False, False, True, True),   # happy path
            (False, False, False, False),  # daemon down
            (False, True, True, False),    # escape hatch wins
            (False, True, False, False),
            (True, False, True, False),    # inside daemon: never self-call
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


class TestBuildRequestPayload:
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


class TestParseResponse:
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
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/unit/test_remote_engine_client.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'jfox.search_remote'`

- [ ] **Step 3: Write the pure layer**

Create `jfox/search_remote.py` (this task only creates the pure part; Task 3 appends the transport and the engine class):

```python
"""Remote search client: proxy queries to the always-on daemon when it is reachable.

Issue #609. The daemon holds a live HybridSearchEngine so the CLI stops paying
~2.7 s of Chroma/BM25/backend re-initialization on every single query.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from .search_engine import SearchMode

logger = logging.getLogger(__name__)

DEFAULT_SEARCH_TIMEOUT = 10.0
ENV_FORCE_LOCAL = "JFOX_SEARCH_LOCAL"
ENV_TIMEOUT = "JFOX_SEARCH_TIMEOUT"
ENV_DEBUG = "JFOX_SEARCH_DEBUG"


class SearchProtocolError(RuntimeError):
    """The daemon answered with a body that does not match the /search contract."""


class SearchTransportError(RuntimeError):
    """Transport-level failure: timeout, connection refused, non-2xx, bad JSON."""


def should_use_daemon_search(
    *, in_daemon: bool, forced_local: bool, daemon_alive: bool
) -> bool:
    """Pure decision function (A1). No env reads, no IO.

    `in_daemon` prevents the daemon from proxying to itself; `forced_local`
    is the user escape hatch; otherwise the daemon must actually be alive.
    """
    if in_daemon or forced_local:
        return False
    return daemon_alive


def build_search_payload(
    *,
    query: str,
    top_k: int,
    mode: SearchMode,
    note_type: Optional[str],
    tags: Optional[List[str]],
    include_archived: bool,
    kb: str,
) -> Dict[str, Any]:
    """Build the POST /search body (A2)."""
    return {
        "query": query,
        "top_k": top_k,
        "mode": mode.value,
        "note_type": note_type,
        "tags": tags,
        "include_archived": include_archived,
        "kb": kb,
    }


def parse_search_response(
    body: Any,
) -> Tuple[List[Dict[str, Any]], Optional[str], Optional[str]]:
    """Validate and unpack the /search response (A3).

    Returns (results, embed_warning, dimension_warning).
    Raises SearchProtocolError on any shape violation — the caller falls back locally.
    """
    if not isinstance(body, dict):
        raise SearchProtocolError(f"response is not an object: {type(body).__name__}")

    results = body.get("results")
    if not isinstance(results, list):
        raise SearchProtocolError(f"'results' is not a list: {type(results).__name__}")

    for index, item in enumerate(results):
        if not isinstance(item, dict):
            raise SearchProtocolError(f"results[{index}] is not an object")
        if not item.get("id"):
            raise SearchProtocolError(f"results[{index}] missing 'id'")

    embed_warning = body.get("embed_warning")
    dimension_warning = body.get("dimension_warning")
    for name, value in (
        ("embed_warning", embed_warning),
        ("dimension_warning", dimension_warning),
    ):
        if value is not None and not isinstance(value, str):
            raise SearchProtocolError(f"'{name}' is not a string or null")

    return results, embed_warning, dimension_warning
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/unit/test_remote_engine_client.py -v`
Expected: PASS (8 + 2 + 9 = 19 test cases)

- [ ] **Step 5: Commit**

```bash
git add jfox/search_remote.py tests/unit/test_remote_engine_client.py
git commit -m "feat(search): add pure fallback decision and /search protocol codec (#609)

Refs #609 A1 A2 A3"
```

---

### Task 2: `_http_health_check` gains a `timeout` parameter

**Spec IDs:** A15
**Files:**

- Modify: `jfox/daemon/process.py:80-88`
- Test: `tests/unit/test_daemon_health_timeout.py`

**Interfaces:**

- Consumes: nothing
- Produces: `_http_health_check(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, timeout: float = 2.0) -> Optional[dict]`
- **Backwards compatible**: all existing positional callers keep the 2.0 s behaviour.

- [ ] **Step 1: Write the failing test**

Create `tests/unit/test_daemon_health_timeout.py`:

```python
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
```

- [ ] **Step 2: Run it to verify it fails**

Run: `uv run pytest tests/unit/test_daemon_health_timeout.py -v`
Expected: FAIL — `assert "timeout" in sig.parameters` fails

- [ ] **Step 3: Add the parameter**

In `jfox/daemon/process.py`, replace the current definition:

```python
def _http_health_check(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> Optional[dict]:
    """HTTP 健康检查，返回健康信息或 None"""
    try:
        import urllib.request

        resp = urllib.request.urlopen(f"http://{host}:{port}/health", timeout=2)
        return json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
```

with:

```python
def _http_health_check(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout: float = 2.0,
) -> Optional[dict]:
    """HTTP 健康检查，返回健康信息或 None

    timeout 默认 2.0s 保持既有调用方（is_daemon_running 等）行为不变；
    检索热路径传 0.2s——健康检查是纯本地往返，超过 200ms 说明 daemon 已异常，
    不如直接回退本地（#609）。
    """
    try:
        import urllib.request

        resp = urllib.request.urlopen(f"http://{host}:{port}/health", timeout=timeout)
        return json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
```

- [ ] **Step 4: Run tests — new and existing**

Run: `uv run pytest tests/unit/test_daemon_health_timeout.py -v`
Expected: PASS (3 tests)

Run: `uv run pytest tests/unit/test_daemon_cli.py -v`
Expected: PASS — confirms no caller broke

- [ ] **Step 5: Commit**

```bash
git add jfox/daemon/process.py tests/unit/test_daemon_health_timeout.py
git commit -m "feat(daemon): _http_health_check gains injectable timeout (#609)

Default stays 2.0s so existing callers are unaffected; the search hot path
passes 0.2s. Refs #609 A15"
```

---

### Task 3: Transport layer and `RemoteSearchEngine`

**Spec IDs:** A4, A6, A12
**Files:**

- Modify: `jfox/search_remote.py` (append)
- Test: `tests/unit/test_remote_engine_client.py` (append)

**Interfaces:**

- Consumes: Task 1 pure functions; Task 2 `_http_health_check(host, port, timeout)`
- Produces:
  - `_post_search(payload: dict, *, timeout: float = DEFAULT_SEARCH_TIMEOUT, url: str | None = None) -> dict`
  - `class RemoteSearchEngine` with `search(query, top_k=5, mode=SearchMode.HYBRID, note_type=None, tags=None, include_archived=False) -> list[dict]`, attributes `last_embed_warning: str | None`, `last_dimension_warning: str | None`
  - `RemoteSearchEngine.__init__(*, kb: str | None = None, timeout: float | None = None)`

- [ ] **Step 1: Write the failing tests**

Append to `tests/unit/test_remote_engine_client.py`:

```python
import json
import os
import urllib.error

from jfox.search_remote import (
    DEFAULT_SEARCH_TIMEOUT,
    RemoteSearchEngine,
    SearchTransportError,
    _post_search,
)


class TestHttpPost:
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


class TestRemoteEngine:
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
```

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/unit/test_remote_engine_client.py -v`
Expected: FAIL — `ImportError: cannot import name 'RemoteSearchEngine'`

- [ ] **Step 3: Append the transport and engine class**

Append to `jfox/search_remote.py`:

```python
def _post_search(
    payload: Dict[str, Any],
    *,
    timeout: float = DEFAULT_SEARCH_TIMEOUT,
    url: Optional[str] = None,
) -> Dict[str, Any]:
    """Single HTTP round-trip to POST /search (A4).

    `timeout` and `url` are explicit parameters so tests can patch *this*
    transport boundary; the timeout value itself is resolved by the caller
    (A12 asserts on the value that reaches urlopen, so patch urlopen, not this).
    """
    import json
    import urllib.error
    import urllib.request

    if url is None:
        from .daemon.process import _get_daemon_url

        url = _get_daemon_url()

    endpoint = url.rstrip("/") + "/search"
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json"},
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise SearchTransportError(f"HTTP {exc.code} from {endpoint}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise SearchTransportError(f"cannot reach {endpoint}: {exc}") from exc

    try:
        return json.loads(raw)
    except ValueError as exc:
        raise SearchTransportError(f"invalid JSON from {endpoint}: {exc}") from exc


class RemoteSearchEngine:
    """Thin client for the daemon-resident HybridSearchEngine.

    Interface-compatible with HybridSearchEngine so every caller
    (note.search_notes, cli.py, prompts/grounding.py) stays unchanged.
    Never initializes a local vector store or BM25 index on the happy path —
    that is the entire point of this class.
    """

    def __init__(
        self,
        *,
        kb: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> None:
        self._kb_override = kb
        self._timeout_override = timeout
        self._local_engine: Any = None
        self.last_embed_warning: Optional[str] = None
        self.last_dimension_warning: Optional[str] = None

    # -- configuration ---------------------------------------------------

    def _resolve_kb(self) -> str:
        if self._kb_override is not None:
            return self._kb_override
        from .config import config

        return config.base_dir.name

    def _resolve_timeout(self) -> float:
        if self._timeout_override is not None:
            return self._timeout_override
        raw = os.environ.get(ENV_TIMEOUT, "").strip()
        if raw:
            try:
                value = float(raw)
            except ValueError:
                logger.warning("%s=%r 不是数字，使用默认 %.1fs", ENV_TIMEOUT, raw, DEFAULT_SEARCH_TIMEOUT)
            else:
                if value > 0:
                    return value
        return DEFAULT_SEARCH_TIMEOUT

    # -- fallback --------------------------------------------------------

    @staticmethod
    def _build_local_engine() -> Any:
        """Construct the local engine once (A4: cached by the caller)."""
        from .search_engine import HybridSearchEngine

        return HybridSearchEngine()

    def _fallback(self, exc: Exception, **search_kwargs: Any) -> List[Dict[str, Any]]:
        level = logging.WARNING if os.environ.get(ENV_DEBUG) else logging.DEBUG
        logger.log(level, "daemon 检索不可用，回退本地: %s", exc)
        if self._local_engine is None:
            self._local_engine = self._build_local_engine()
        results = self._local_engine.search(**search_kwargs)
        # Warnings come from the local engine — never keep stale remote values (A6).
        self.last_embed_warning = self._local_engine.last_embed_warning
        self.last_dimension_warning = getattr(
            self._local_engine, "last_dimension_warning", None
        )
        return results

    # -- public API ------------------------------------------------------

    def search(
        self,
        query: str,
        top_k: int = 5,
        mode: SearchMode = SearchMode.HYBRID,
        note_type: Optional[str] = None,
        tags: Optional[List[str]] = None,
        include_archived: bool = False,
    ) -> List[Dict[str, Any]]:
        self.last_embed_warning = None
        self.last_dimension_warning = None

        search_kwargs = {
            "query": query,
            "top_k": top_k,
            "mode": mode,
            "note_type": note_type,
            "tags": tags,
            "include_archived": include_archived,
        }
        payload = build_search_payload(kb=self._resolve_kb(), **search_kwargs)

        try:
            body = _post_search(payload, timeout=self._resolve_timeout())
            results, embed_warning, dimension_warning = parse_search_response(body)
        except (SearchTransportError, SearchProtocolError) as exc:
            return self._fallback(exc, **search_kwargs)

        self.last_embed_warning = embed_warning
        self.last_dimension_warning = dimension_warning
        return results
```

Note: `build_search_payload` takes keyword-only args including `query`, `top_k`, `mode`, `note_type`, `tags`, `include_archived`, `kb` — `**search_kwargs` covers all but `kb`, which is passed explicitly.

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/unit/test_remote_engine_client.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add jfox/search_remote.py tests/unit/test_remote_engine_client.py
git commit -m "feat(search): add RemoteSearchEngine with fail-open local fallback (#609)

Refs #609 A4 A6 A12"
```

---

### Task 4: Daemon-side engine holder

**Spec IDs:** A5
**Files:**

- Create: `jfox/daemon/search_holder.py`
- Test: `tests/unit/test_daemon_engine_holder.py`

**Interfaces:**

- Consumes: nothing
- Produces:
  - `init_daemon_search(*, kb: str, engine_factory: Callable[[], Any]) -> bool`
  - `get_daemon_search() -> Any | None`
  - `get_daemon_search_kb() -> str | None`
  - `note_request_served() -> int`
  - `get_requests_served() -> int`
  - `clear_daemon_search() -> None`
  - `reset_for_tests() -> None` (test-only convenience that also zeroes the counter)

- [ ] **Step 1: Write the failing tests**

Create `tests/unit/test_daemon_engine_holder.py`:

```python
"""A5: daemon-side engine holder lifecycle (#609)."""

import pytest

from jfox.daemon import search_holder


@pytest.fixture(autouse=True)
def _clean():
    search_holder.reset_for_tests()
    yield
    search_holder.reset_for_tests()


class TestLifecycle:
    def test_init_then_read(self):
        sentinel = object()
        assert search_holder.init_daemon_search(kb="default", engine_factory=lambda: sentinel)
        assert search_holder.get_daemon_search() is sentinel
        assert search_holder.get_daemon_search_kb() == "default"

    def test_factory_failure_degrades_without_raising(self, caplog):
        def boom():
            raise RuntimeError("bm25 pickle corrupt")

        assert search_holder.init_daemon_search(kb="default", engine_factory=boom) is False
        assert search_holder.get_daemon_search() is None
        assert search_holder.get_daemon_search_kb() is None
        # Failure must be logged at ERROR, never propagate.
        assert any("检索引擎初始化失败" in r.message for r in caplog.records)

    def test_clear(self):
        search_holder.init_daemon_search(kb="default", engine_factory=object)
        search_holder.clear_daemon_search()
        assert search_holder.get_daemon_search() is None
        assert search_holder.get_daemon_search_kb() is None

    def test_clear_is_idempotent(self):
        search_holder.clear_daemon_search()
        search_holder.clear_daemon_search()
        assert search_holder.get_daemon_search() is None


class TestRequestCounter:
    def test_increments(self):
        assert search_holder.get_requests_served() == 0
        assert search_holder.note_request_served() == 1
        assert search_holder.note_request_served() == 2
        assert search_holder.get_requests_served() == 2

    def test_counter_survives_clear(self):
        """The counter is a test instrument for the fixture; clearing the engine keeps it."""
        search_holder.note_request_served()
        search_holder.clear_daemon_search()
        assert search_holder.get_requests_served() == 1
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/unit/test_daemon_engine_holder.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'jfox.daemon.search_holder'`

- [ ] **Step 3: Implement**

Create `jfox/daemon/search_holder.py`:

```python
"""Holder for the daemon-resident search engine (#609).

Deliberately independent of ``search_engine._search_engine``: the daemon runs
``use_kb()`` inside auto-summary (``auto_summary/runner.py:647``), which calls
``_reset_singletons()`` and would destroy anything stored in that global slot.

Mirrors the ``fragment/service.py`` set_default_store()/get_default_store()
pattern.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

_engine: Any = None
_engine_kb: Optional[str] = None
_requests_served = 0


def init_daemon_search(*, kb: str, engine_factory: Callable[[], Any]) -> bool:
    """Construct and install the resident engine. Never raises.

    Returns True on success. On failure the daemon keeps serving its other
    endpoints; ``/search`` will answer 503 and clients fall back locally.
    """
    global _engine, _engine_kb
    try:
        engine = engine_factory()
    except Exception as exc:
        logger.error("Daemon: 检索引擎初始化失败（/search 将返回 503）: %s", exc)
        _engine = None
        _engine_kb = None
        return False

    _engine = engine
    _engine_kb = kb
    logger.info("Daemon: 检索引擎就绪 (kb=%s)", kb)
    return True


def get_daemon_search() -> Any:
    return _engine


def get_daemon_search_kb() -> Optional[str]:
    return _engine_kb


def note_request_served() -> int:
    """Increment the served counter; used by tests to prove requests reached the daemon."""
    global _requests_served
    _requests_served += 1
    return _requests_served


def get_requests_served() -> int:
    return _requests_served


def clear_daemon_search() -> None:
    global _engine, _engine_kb
    _engine = None
    _engine_kb = None


def reset_for_tests() -> None:
    """Test-only: clear the engine AND zero the counter."""
    global _requests_served
    clear_daemon_search()
    _requests_served = 0
```

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/unit/test_daemon_engine_holder.py -v`
Expected: PASS (6 tests)

- [ ] **Step 5: Commit**

```bash
git add jfox/daemon/search_holder.py tests/unit/test_daemon_engine_holder.py
git commit -m "feat(daemon): add resident search engine holder (#609)

Refs #609 A5"
```

---

### Task 5: `/search` and `/search/status` endpoints plus lifespan wiring

**Spec IDs:** none directly — this is the server half that A7–A14 exercise
**Files:**

- Modify: `jfox/daemon/server.py`

**Interfaces:**

- Consumes: `jfox.daemon.search_holder` (Task 4), `jfox.search_engine.SearchMode`
- Produces:
  - `POST /search` — 200 `{results, embed_warning, dimension_warning, kb, engine}`, 409 `{detail: {code: "kb_mismatch", daemon_kb, requested_kb}}`, 503 `{detail: "search_unavailable"}`, 500 `{detail: "chroma_handle_stale"}`
  - `GET /search/status` — `{ready, kb, bm25_docs, chroma_count, model, dimension, requests_served}`
  - Lifespan calls `_maybe_init_search()` on startup and `clear_daemon_search()` on shutdown

- [ ] **Step 1: Add the request model next to the other models**

In `jfox/daemon/server.py`, find the existing `class EncodeRequest(BaseModel)` block and add below it:

```python
class SearchRequest(BaseModel):
    """POST /search body (#609)."""

    query: str
    top_k: int = 5
    mode: str = "hybrid"
    note_type: Optional[str] = None
    tags: Optional[List[str]] = None
    include_archived: bool = False
    kb: str
```

- [ ] **Step 2: Add the lifespan hook**

Below `_load_model()` (before `_maybe_init_fragment_store`), add:

```python
def _maybe_init_search() -> None:
    """Install the resident search engine (#609).

    Failure is non-fatal: /search answers 503 and clients fall back locally.
    """
    from . import search_holder
    from ..config import config
    from ..search_engine import HybridSearchEngine

    search_holder.init_daemon_search(
        kb=config.base_dir.name,
        engine_factory=HybridSearchEngine,
    )
```

Then in the `lifespan` function body, add the call and the shutdown cleanup:

```python
async def lifespan(app):
    _maybe_init_fragment_store()
    _load_model()
    _maybe_init_search()
    _maybe_start_auto_summary()
    _maybe_start_backup()
    try:
        yield
    finally:
        await _maybe_stop_backup()
        await _maybe_stop_auto_summary()
        from . import search_holder

        search_holder.clear_daemon_search()
        _maybe_close_fragment_store()
```

- [ ] **Step 3: Add the endpoints**

After the existing `encode_single` handler, add:

```python
def _is_chroma_handle_error(exc: BaseException) -> bool:
    """Detect the known stale-handle failure modes (#318, #391 ledger)."""
    text = str(exc)
    return "Collection does not exist" in text or "Error finding id" in text


@app.post("/search")
def search(req: SearchRequest):
    """Resident search endpoint (#609).

    The engine is pinned to the KB it was built for at daemon start; requests
    for another KB get 409 and the client falls back locally.
    """
    from . import search_holder
    from ..search_engine import SearchMode

    engine = search_holder.get_daemon_search()
    if engine is None:
        raise HTTPException(status_code=503, detail="search_unavailable")

    daemon_kb = search_holder.get_daemon_search_kb()
    if req.kb != daemon_kb:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "kb_mismatch",
                "daemon_kb": daemon_kb,
                "requested_kb": req.kb,
            },
        )

    # C7: a resident engine never reloads on its own. HybridSearchEngine.search()
    # does not call this — the only call site in the repo is __init__:57.
    try:
        engine.bm25_index.check_stale_and_reload()
    except Exception as exc:  # noqa: BLE001 - stale-check must never break search
        logger.warning("Daemon: BM25 stale check 失败（用内存快照兜底）: %s", exc)

    try:
        results = engine.search(
            req.query,
            top_k=req.top_k,
            mode=SearchMode(req.mode),
            note_type=req.note_type,
            tags=req.tags,
            include_archived=req.include_archived,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"invalid mode: {exc}") from exc
    except Exception as exc:  # noqa: BLE001
        if _is_chroma_handle_error(exc):
            raise HTTPException(status_code=500, detail="chroma_handle_stale") from exc
        raise

    search_holder.note_request_served()
    return {
        "results": results,
        "embed_warning": engine.last_embed_warning,
        "dimension_warning": getattr(engine, "last_dimension_warning", None),
        "kb": daemon_kb,
        "engine": "daemon",
    }


@app.get("/search/status")
def search_status():
    """Diagnostics for the resident search engine (#609).

    Every field has a real source — no constants, no derivations.
    """
    from . import search_holder

    engine = search_holder.get_daemon_search()
    served = search_holder.get_requests_served()

    if engine is None:
        return {
            "ready": False,
            "kb": None,
            "bm25_docs": 0,
            "chroma_count": 0,
            "model": None,
            "dimension": None,
            "requests_served": served,
        }

    try:
        bm25_docs = len(getattr(engine.bm25_index, "doc_ids", []) or [])
    except Exception:  # noqa: BLE001
        bm25_docs = 0

    try:
        chroma_count = engine.vector_store.collection.count()
    except Exception:  # noqa: BLE001
        chroma_count = 0

    return {
        "ready": True,
        "kb": search_holder.get_daemon_search_kb(),
        "bm25_docs": bm25_docs,
        "chroma_count": chroma_count,
        "model": _backend.model_name if _backend is not None else None,
        "dimension": _backend.dimension if _backend is not None else None,
        "requests_served": served,
    }
```

- [ ] **Step 4: Verify the app still imports and routes register**

Run:

```bash
uv run python -c "
from jfox.daemon.server import app
paths = sorted({r.path for r in app.routes if hasattr(r, 'path')})
assert '/search' in paths, paths
assert '/search/status' in paths, paths
print('routes ok:', [p for p in paths if 'search' in p])
"
```

Expected: `routes ok: ['/search', '/search/status']`

- [ ] **Step 5: Run the existing daemon tests for regressions**

Run: `uv run pytest tests/unit/test_daemon_cli.py tests/unit/test_status_daemon_source.py -v`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add jfox/daemon/server.py
git commit -m "feat(daemon): add POST /search and GET /search/status (#609)

The handler calls check_stale_and_reload() explicitly because the engine's
search() method does not (C7). requests_served is the fixture's proof that a
query really reached the daemon."
```

---

### Task 6: `get_search_engine()` becomes polymorphic

**Spec IDs:** none directly — enables A7–A14
**Files:**

- Modify: `jfox/search_engine.py:408-424`

**Interfaces:**

- Consumes: `jfox.search_remote.RemoteSearchEngine`, `should_use_daemon_search`
- Produces:
  - `get_search_engine()` returns `RemoteSearchEngine` when the daemon is reachable, else `HybridSearchEngine`
  - `HybridSearchEngine.last_dimension_warning` property
  - `_probe_daemon_alive() -> bool` helper

- [ ] **Step 1: Add the `last_dimension_warning` property**

Inside `class HybridSearchEngine`, right after the `last_embed_warning` assignment in `__init__`, add the property at class level (near the other read-only accessors):

```python
    @property
    def last_dimension_warning(self) -> Optional[str]:
        """Proxy to the vector store's dimension-mismatch warning (#442).

        Exists so RemoteSearchEngine and HybridSearchEngine are interface-compatible
        and cli.py can read the warning without touching get_vector_store() (#609).
        """
        return getattr(self.vector_store, "last_dimension_warning", None)
```

- [ ] **Step 2: Replace `get_search_engine`**

Replace:

```python
def get_search_engine() -> HybridSearchEngine:
    """
    获取搜索引擎实例（单例模式）

    Returns:
        HybridSearchEngine 实例
    """
    global _search_engine
    if _search_engine is None:
        _search_engine = HybridSearchEngine()
    return _search_engine
```

with:

```python
def _probe_daemon_alive() -> bool:
    """One 200 ms health probe against the PID-file-discovered daemon URL (#609).

    Reuses _get_daemon_url() rather than inventing a second address resolver
    (avoids the #600 dual-semantics trap). Never raises.
    """
    try:
        from urllib.parse import urlparse

        from .daemon import DEFAULT_HOST, DEFAULT_PORT
        from .daemon.process import _get_daemon_url, _http_health_check

        parsed = urlparse(_get_daemon_url())
        host = parsed.hostname or DEFAULT_HOST
        port = parsed.port or DEFAULT_PORT
        return _http_health_check(host, port, timeout=0.2) is not None
    except Exception:  # noqa: BLE001
        return False


def get_search_engine():
    """Return the search engine for the current KB (#609).

    Polymorphic: a RemoteSearchEngine when the daemon holds a resident engine
    for the same KB, otherwise the local HybridSearchEngine. Both expose
    search() plus last_embed_warning / last_dimension_warning, so every caller
    stays unchanged.
    """
    global _search_engine
    if _search_engine is not None:
        return _search_engine

    import os

    from .search_remote import RemoteSearchEngine, should_use_daemon_search

    in_daemon = bool(os.environ.get("JFOX_DAEMON_PROCESS"))
    forced_local = bool(os.environ.get("JFOX_SEARCH_LOCAL"))
    daemon_alive = False if (in_daemon or forced_local) else _probe_daemon_alive()

    if should_use_daemon_search(
        in_daemon=in_daemon, forced_local=forced_local, daemon_alive=daemon_alive
    ):
        logger.info("使用 daemon 常驻检索引擎")
        _search_engine = RemoteSearchEngine()
    else:
        _search_engine = HybridSearchEngine()
    return _search_engine
```

- [ ] **Step 3: Verify the local path still works end to end**

Run:

```bash
JFOX_SEARCH_LOCAL=1 uv run python -c "
from jfox.search_engine import get_search_engine
e = get_search_engine()
print(type(e).__name__)
assert type(e).__name__ == 'HybridSearchEngine'
assert hasattr(e, 'last_dimension_warning')
"
```

Expected: `HybridSearchEngine`

- [ ] **Step 4: Run the existing search tests**

Run: `uv run pytest tests/test_hybrid_search.py tests/unit/test_search_engine_embed_warning.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add jfox/search_engine.py
git commit -m "feat(search): get_search_engine() returns a remote proxy when daemon is up (#609)

Refs #609 §4.2"
```

---

### Task 7: Remove the grounding bypass

**Spec IDs:** A10
**Files:**

- Modify: `jfox/prompts/grounding.py:53`

**Interfaces:**

- Consumes: `get_search_engine()` (Task 6)
- Produces: no new API — `grounding.py` now goes through the same polymorphic entry point

- [ ] **Step 1: Write the static check as a test**

Create `tests/unit/test_grounding_uses_shared_engine.py`:

```python
"""A10: no module may construct HybridSearchEngine directly (#609)."""

from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[2] / "jfox"

# Allowed direct constructions:
#   search_engine.py  - the class definition and get_search_engine()'s local branch
#   search_remote.py  - RemoteSearchEngine's lazy fallback engine
ALLOWED_FILES = {"search_engine.py", "search_remote.py"}


def test_no_direct_construction_outside_allowed_files():
    offenders = []
    for path in PACKAGE_ROOT.rglob("*.py"):
        if path.name in ALLOWED_FILES:
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "HybridSearchEngine(" in line and not line.strip().startswith("#"):
                offenders.append(f"{path.relative_to(PACKAGE_ROOT)}:{lineno}: {line.strip()}")

    assert not offenders, "direct HybridSearchEngine construction found:\n" + "\n".join(offenders)
```

- [ ] **Step 2: Run it to confirm it currently fails**

Run: `uv run pytest tests/unit/test_grounding_uses_shared_engine.py -v`
Expected: FAIL listing `prompts/grounding.py:53`

- [ ] **Step 3: Fix grounding.py**

In `jfox/prompts/grounding.py`, replace:

```python
    try:
        engine = HybridSearchEngine()
        results = engine.search(
            query=query, mode=SearchMode.HYBRID, note_type="permanent", top_k=top_k
        )
```

with:

```python
    try:
        from ..search_engine import get_search_engine

        engine = get_search_engine()
        results = engine.search(
            query=query, mode=SearchMode.HYBRID, note_type="permanent", top_k=top_k
        )
```

Then narrow the module-level import. `jfox/prompts/grounding.py:11` currently reads:

```python
from ..search_engine import HybridSearchEngine, SearchMode
```

Replace it with:

```python
from ..search_engine import SearchMode
```

(`SearchMode` is still used directly by the `engine.search(..., mode=SearchMode.HYBRID, ...)` call.)

- [ ] **Step 4: Run the static test and the grounding tests**

Run: `uv run pytest tests/unit/test_grounding_uses_shared_engine.py -v`
Expected: PASS

Run: `uv run pytest tests/ -k grounding -v`
Expected: PASS (or no tests collected — check with `rg -l grounding tests/` first)

- [ ] **Step 5: Commit**

```bash
git add jfox/prompts/grounding.py tests/unit/test_grounding_uses_shared_engine.py
git commit -m "refactor(grounding): route through get_search_engine() (#609)

Removes the only direct HybridSearchEngine construction outside its own
module, so gem-synth grounding also benefits from the resident engine.

Refs #609 A10"
```

---

### Task 8: `cli.py` — dimension warning read and `daemon status --format`

**Spec IDs:** A6 (static half), A11 (data source)
**Files:**

- Modify: `jfox/cli.py:1172`, `jfox/cli.py` daemon command
- Modify: `jfox/daemon/process.py:427-446` (`get_daemon_status`)
- Test: `tests/unit/test_cli_dimension_warning_source.py`

**Interfaces:**

- Consumes: `get_search_engine()` (Task 6), `get_daemon_status()` (extended)
- Produces:
  - `jfox daemon --format {table,json}` and `jfox daemon --json`
  - `get_daemon_status()` return dict gains `"search_engine": dict | None`

- [ ] **Step 1: Write the failing tests**

Create `tests/unit/test_cli_dimension_warning_source.py`:

```python
"""A6: _search_impl must read the warning off the engine, not off get_vector_store()."""

import inspect

from jfox import cli


def test_impl_reads_dimension_warning_off_engine():
    source = inspect.getsource(cli._search_impl)
    assert "get_vector_store().last_dimension_warning" not in source, (
        "_search_impl must read engine.last_dimension_warning; touching get_vector_store() "
        "cold-starts a local Chroma instance and eats the whole daemon benefit"
    )
    assert "engine.last_dimension_warning" in source
```

Create `tests/unit/test_daemon_status_payload.py`:

```python
"""A11 data source: get_daemon_status() must surface /search/status."""

import json

from jfox.daemon import process


def test_status_includes_engine_block(monkeypatch, tmp_path):
    monkeypatch.setattr(
        process, "_read_pid_file", lambda: {"pid": 1, "host": "127.0.0.1", "port": 18700}
    )
    monkeypatch.setattr(
        process, "_http_health_check", lambda *a, **kw: {"pid": 1, "model": "m", "dimension": 8}
    )

    class _Resp:
        def read(self):
            return json.dumps(
                {"ready": True, "kb": "default", "bm25_docs": 3, "chroma_count": 3,
                 "model": "m", "dimension": 8, "requests_served": 5}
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


def test_status_survives_missing_engine_endpoint(monkeypatch):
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
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/unit/test_cli_dimension_warning_source.py tests/unit/test_daemon_status_payload.py -v`
Expected: both FAIL

- [ ] **Step 3: Fix `_search_impl`**

In `jfox/cli.py`, inside `_search_impl`, replace:

```python
    # Dimension-mismatch safety net (#442): vector_store surfaces the warning on
    # its instance; display it so empty semantic results are explainable.
    from .vector_store import get_vector_store

    dim_warning = get_vector_store().last_dimension_warning
```

with:

```python
    # Dimension-mismatch safety net (#442). Read it off the engine: touching
    # get_vector_store() here would cold-start a local Chroma instance on the
    # remote path and cancel out the whole resident-engine win (#609).
    dim_warning = engine.last_dimension_warning
```

- [ ] **Step 4: Extend `get_daemon_status()`**

In `jfox/daemon/process.py`, replace the body of `get_daemon_status` after the health check with:

```python
    search_engine = None
    try:
        import urllib.request

        with urllib.request.urlopen(
            f"http://{host}:{port}/search/status", timeout=1.0
        ) as resp:
            search_engine = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - old daemon without /search must not break status
        search_engine = None

    return {
        "pid": health.get("pid", 0),
        "host": host,
        "port": port,
        "model": health.get("model", "unknown"),
        "dimension": health.get("dimension"),
        "device": health.get("device", "unknown"),
        "started_at": data.get("started_at") if data else None,
        "search_engine": search_engine,
    }
```

- [ ] **Step 5: Add `--format` to the daemon command**

In `jfox/cli.py`, extend the `daemon` signature — add these two options after `no_auto_summary`:

```python
    output_format: str = typer.Option(
        "table", "--format", "-f", help="输出格式: table, json（仅影响 status）"
    ),
    json_output: bool = typer.Option(False, "--json", help="JSON 输出（快捷方式，等同 --format json）"),
```

Then replace the `elif action == "status":` branch with:

```python
        elif action == "status":
            info = get_daemon_status()
            fmt = "json" if json_output else output_format
            if fmt == "json":
                payload = {
                    "running": info is not None,
                    "daemon": info,
                    "search_engine": (info or {}).get("search_engine"),
                }
                print(OutputFormatter.to_json(payload))
            else:
                if info:
                    table = Table(title="Embedding Daemon")
                    table.add_column("属性", style="cyan")
                    table.add_column("值", style="green")
                    table.add_row("状态", "[green]运行中[/green]")
                    table.add_row("PID", str(info["pid"]))
                    table.add_row("端口", str(info["port"]))
                    table.add_row("模型", info.get("model", "unknown"))
                    table.add_row("维度", _display_dimension(info.get("dimension")))
                    table.add_row("设备", info.get("device", "unknown"))
                    search_engine = info.get("search_engine")
                    if search_engine and search_engine.get("ready"):
                        table.add_row(
                            "检索栈",
                            f"[green]就绪[/green] (kb={search_engine.get('kb')}, "
                            f"bm25={search_engine.get('bm25_docs')}, "
                            f"chroma={search_engine.get('chroma_count')})",
                        )
                    else:
                        table.add_row("检索栈", "[dim]未就绪[/dim]")
                    console.print(table)
                else:
                    console.print("[dim]Daemon 未运行[/dim]")
                    console.print("提示: 运行 [cyan]jfox daemon start[/cyan] 启动")
```

`OutputFormatter` is imported *inside* functions in `cli.py` (see `cli.py:1070`), never at module top. So inside the new `status` branch, before building the JSON payload, add:

```python
                from .formatters import OutputFormatter
```

right at the top of the `if fmt == "json":` block.

- [ ] **Step 6: Run the tests**

Run: `uv run pytest tests/unit/test_cli_dimension_warning_source.py tests/unit/test_daemon_status_payload.py -v`
Expected: PASS

Run: `uv run pytest tests/unit/test_daemon_cli.py -v`
Expected: PASS

- [ ] **Step 7: Commit**

```bash
git add jfox/cli.py jfox/daemon/process.py tests/unit/test_cli_dimension_warning_source.py tests/unit/test_daemon_status_payload.py
git commit -m "feat(cli): read dimension warning from engine; add daemon status --format (#609)

Refs #609 A6 A11"
```

---

### Task 9: Integration test harness plus A7 / A13 / A14

**Spec IDs:** A7, A13, A14
**Files:**

- Create: `tests/integration/test_daemon_resident_retrieval.py`

**Interfaces:**

- Consumes: everything from Tasks 1-8
- Produces: `daemon_search` fixture (function-scoped), plus `_free_port()`, `_wait_ready()`, `_post_shutdown()`

- [ ] **Step 1: Write the harness and the three tests**

Create `tests/integration/test_daemon_resident_retrieval.py`:

```python
"""Daemon-resident search integration tests (#609).

Harness rules (spec §5.1) — do NOT deviate:
  * function-scoped: A8 stops the daemon, so a module-scoped fixture would
    break every later test in this file.
  * spawn `python -m jfox.daemon.server` directly — never `jfox daemon start`,
    which refuses to run without the [embed] extra (cli.py:3864-3867) and is
    exactly what the Fast CI job installs.
  * monkeypatch `jfox.daemon.process.PID_FILE` to a tmp path and write our own
    PID content; `setenv("HOME")` does nothing because PID_FILE is bound at
    import time (and Windows ignores HOME anyway).
  * never use the `cli` / `cli_fast` fixtures: they are subprocesses that
    auto-append `--kb` and cannot see monkeypatched PID_FILE.
  * readiness probe is `/search/status`, not `/health` — the latter returns
    200 even when embedding is degraded.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from jfox.search_engine import (
    HybridSearchEngine,
    SearchMode,
    get_search_engine,
    reset_search_engine,
)

pytestmark = [pytest.mark.integration]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _get(url: str, timeout: float = 1.0):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _post_shutdown(port: int) -> None:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/shutdown", data=b"", method="POST"
    )
    try:
        urllib.request.urlopen(req, timeout=3)
    except Exception:  # noqa: BLE001 - best effort
        pass


def _wait_ready(port: int, timeout: float = 60.0) -> dict:
    """Poll /search/status until ready or timeout. Returns the last payload."""
    deadline = time.time() + timeout
    last_error = None
    while time.time() < deadline:
        try:
            status = _get(f"http://127.0.0.1:{port}/search/status")
            if status.get("ready"):
                return status
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        time.sleep(0.2)
    raise AssertionError(f"daemon /search/status never became ready: {last_error}")


@pytest.fixture
def daemon_search(tmp_path, monkeypatch):
    """Function-scoped resident-daemon harness (spec §5.1)."""
    from jfox.config import config, get_default_kb_path
    from jfox.daemon import process as daemon_process
    from jfox.global_config import get_global_config_manager
    from jfox.kb_manager import get_kb_manager

    # --- obstacle 4: daemon and client must resolve to the same KB ----------
    # The registry is frozen at import; reload() reads the disk state that a
    # subprocess may have changed (global_config.py:620-625).
    get_global_config_manager().reload()
    kb_path = get_default_kb_path()

    manager = get_kb_manager()
    if not (kb_path / "notes").exists():
        ok, message = manager.create(
            name="default", path=kb_path, description="integration fixture", set_as_default=True
        )
        assert ok, message

    # --- obstacles 1-3: separate process, isolated PID, ready probe --------
    port = _free_port()
    pid_path = tmp_path / ".jfox_daemon.pid"
    monkeypatch.setattr(daemon_process, "PID_FILE", pid_path)
    monkeypatch.setattr(
        "jfox.daemon.process._get_daemon_url",
        lambda data=None: f"http://127.0.0.1:{port}",
    )
    # Belt and braces: _get_daemon_url is patched above, but pin the default port
    # too so any helper that falls back to DEFAULT_PORT still resolves correctly.
    monkeypatch.setattr(daemon_process, "DEFAULT_PORT", port)

    process = subprocess.Popen(
        [sys.executable, "-m", "jfox.daemon.server", "--port", str(port)],
        env={**os.environ, "ZK_KB_ROOT": os.environ["ZK_KB_ROOT"],
             "ZK_CONFIG_PATH": os.environ["ZK_CONFIG_PATH"]},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    pid_path.write_text(json.dumps({"pid": process.pid, "host": "127.0.0.1", "port": port}))

    try:
        status = _wait_ready(port)
        assert status["kb"] == config.base_dir.name
        reset_search_engine()
        yield {"port": port, "process": process, "status": status}
    finally:
        _post_shutdown(port)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(timeout=10)
        pid_path.unlink(missing_ok=True)
        reset_search_engine()


def _served(port: int) -> int:
    return _get(f"http://127.0.0.1:{port}/search/status")["requests_served"]


def _add_note(title: str, body: str = "fixture note") -> str:
    """Create a note through the in-process API so both engines see it."""
    from jfox import note as note_module
    from jfox.models import NoteType

    created = note_module.create_note(
        content=body, title=title, note_type=NoteType.PERMANENT, tags=[]
    )
    assert note_module.save_note(created)
    return created.id


class TestConsistency:
    """A7: remote and local produce the same result set in keyword mode."""

    def test_keyword_mode_matches_local(self, daemon_search):
        port = daemon_search["port"]
        _add_note("daemon consistency alpha", "alpha beta gamma")
        _add_note("daemon consistency beta", "beta gamma delta")

        before = _served(port)
        reset_search_engine()
        remote_engine = get_search_engine()
        assert type(remote_engine).__name__ == "RemoteSearchEngine", (
            "engine did not go remote — the daemon fixture is not wired correctly"
        )
        remote = remote_engine.search("alpha", top_k=10, mode=SearchMode.KEYWORD)
        assert _served(port) > before, "query never reached the daemon"

        reset_search_engine()
        local = HybridSearchEngine().search("alpha", top_k=10, mode=SearchMode.KEYWORD)

        assert [r["id"] for r in remote] == [r["id"] for r in local]


class TestWarningParity:
    """A13: degradation warnings must be identical on both paths."""

    def test_engine_warnings_match(self, daemon_search, monkeypatch):
        port = daemon_search["port"]
        _add_note("daemon warning parity", "warning parity content")

        before = _served(port)
        reset_search_engine()
        remote_engine = get_search_engine()
        remote_engine.search("warning", top_k=5)
        assert _served(port) > before, "remote leg never reached the daemon"
        remote_warning = remote_engine.last_embed_warning

        reset_search_engine()
        monkeypatch.setenv("JFOX_SEARCH_LOCAL", "1")
        served_before_local = _served(port)
        local_engine = get_search_engine()
        assert type(local_engine).__name__ == "HybridSearchEngine"
        local_engine.search("warning", top_k=5)
        assert _served(port) == served_before_local, "local leg went remote — guard broken"

        assert remote_warning == local_engine.last_embed_warning


class TestFreshness:
    """A14: a note written while the daemon runs must be findable without restart."""

    def test_new_note_visible_in_resident_engine(self, daemon_search):
        port = daemon_search["port"]
        note_id = _add_note("daemon freshness marker xyzzy", "xyzzy unique token")

        reset_search_engine()
        engine = get_search_engine()
        assert type(engine).__name__ == "RemoteSearchEngine"

        before = _served(port)
        results = engine.search("xyzzy", top_k=10, mode=SearchMode.KEYWORD)
        assert _served(port) > before, "query never reached the daemon"

        assert note_id in [r["id"] for r in results], (
            "resident BM25 missed a note written after daemon start — "
            "check_stale_and_reload() was not called by the /search handler"
        )
```

- [ ] **Step 2: Run the tests**

Run: `uv run pytest tests/integration/test_daemon_resident_retrieval.py -v -k "consistency or warning_parity or freshness"`
Expected: PASS

If `test_new_note_visible_in_resident_engine` fails with "resident BM25 missed a note", the `/search` handler is missing the `check_stale_and_reload()` call — that is exactly what this test is for (C7).

- [ ] **Step 3: Commit**

```bash
git add tests/integration/test_daemon_resident_retrieval.py
git commit -m "test(search): add daemon harness with A7/A13/A14 coverage (#609)

The fixture spawns python -m jfox.daemon.server directly (bypassing the
[embed] guard), monkeypatches PID_FILE, and probes /search/status for
readiness. requests_served proves each query really reached the daemon.

Refs #609 A7 A13 A14"
```

---

### Task 10: Integration tests for A8 / A9 / A11

**Spec IDs:** A8, A9, A11
**Files:**

- Modify: `tests/integration/test_daemon_resident_retrieval.py` (append)

**Interfaces:**

- Consumes: `daemon_search` fixture, `_add_note`, `_served`, `_post_shutdown`
- Produces: nothing new

- [ ] **Step 1: Append the three tests**

Append to `tests/integration/test_daemon_resident_retrieval.py`:

```python
class TestFallback:
    """A8: with the daemon stopped, search still works (via the local engine)."""

    def test_retrieval_survives_daemon_shutdown(self, daemon_search):
        port = daemon_search["port"]
        process = daemon_search["process"]
        _add_note("daemon fallback note", "fallback alpha content")

        # Construct the state explicitly — do NOT rely on a previous test's teardown.
        _post_shutdown(port)
        process.wait(timeout=10)
        with pytest.raises(Exception):
            _get(f"http://127.0.0.1:{port}/search/status", timeout=0.5)

        reset_search_engine()
        engine = get_search_engine()
        assert type(engine).__name__ == "HybridSearchEngine", (
            "daemon is down but the engine still went remote — anti-green guard"
        )
        results = engine.search("fallback", top_k=5)
        assert isinstance(results, list)


class TestKbMismatch:
    """A9: a request for another KB gets 409 and falls back locally."""

    def test_other_kb_falls_back_to_its_own_index(self, daemon_search, tmp_path):
        from jfox.config import config
        from jfox.kb_manager import get_kb_manager

        port = daemon_search["port"]
        manager = get_kb_manager()
        other_path = tmp_path / "other_kb"
        ok, message = manager.create(
            name="other", path=other_path, description="second KB", set_as_default=False
        )
        assert ok, message

        # A note that exists ONLY in the other KB.
        from jfox import note as note_module
        from jfox.config import use_kb
        from jfox.models import NoteType

        with use_kb("other"):
            created = note_module.create_note(
                content="other kb unique body", title="other kb exclusive", note_type=NoteType.PERMANENT
            )
            assert note_module.save_note(created)
            other_note_id = created.id

        served_before = _served(port)
        reset_search_engine()

        with use_kb("other"):
            engine = get_search_engine()
            assert type(engine).__name__ == "RemoteSearchEngine"
            results = engine.search("exclusive", top_k=10, mode=SearchMode.KEYWORD)
            assert _served(port) == served_before, (
                "KB mismatch should have fallen back locally, but the daemon was hit"
            )

        assert other_note_id in [r["id"] for r in results], (
            "results did not come from the requested KB"
        )


class TestStatusEndpoint:
    """A11: daemon status exposes the resident search engine."""

    def test_daemon_status_json_contains_resident_engine(self, daemon_search):
        from typer.testing import CliRunner

        from jfox.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["daemon", "status", "--json"])
        assert result.exit_code == 0, result.output

        payload = json.loads(result.output)
        assert payload["running"] is True
        search_engine = payload["search_engine"]
        assert search_engine is not None
        assert search_engine["ready"] is True
        assert search_engine["kb"]
        assert search_engine["bm25_docs"] >= 0
        assert search_engine["chroma_count"] >= 0
```

- [ ] **Step 2: Run the tests**

Run: `uv run pytest tests/integration/test_daemon_resident_retrieval.py -v -k "fallback or kb_mismatch or status_endpoint"`
Expected: PASS

- [ ] **Step 3: Run the whole file to check ordering hazards**

Run: `uv run pytest tests/integration/test_daemon_resident_retrieval.py -v`
Expected: PASS in file order — this is the check that the fixture is truly function-scoped.

- [ ] **Step 4: Commit**

```bash
git add tests/integration/test_daemon_resident_retrieval.py
git commit -m "test(search): cover daemon fallback, KB mismatch, and status (#609)

Refs #609 A8 A9 A11"
```

---

### Task 11: Documentation and generated CLI reference

**Spec IDs:** none (required by repo conventions)
**Files:**

- Modify: `README.md` (daemon section)
- Regenerate: `docs/cli-reference.md`, `docs/cli-descriptions.yaml`

- [ ] **Step 1: Update the README daemon section**

Find the `jfox daemon` section in `README.md` and add, under it:

```markdown
#### 检索常驻化（#609）

daemon 启动后会常驻持有检索引擎。CLI 的 `search` / `query` / `suggest-links`
在 daemon 可用时自动走常驻引擎，单次查询 CPU 从约 4.2 s 降到约 0.6 s。

- 查看状态：`jfox daemon status --format json` 的 `search_engine` 字段
- 强制走本地（逃生舱）：`JFOX_SEARCH_LOCAL=1 jfox search ...`
- 调整检索请求超时：`JFOX_SEARCH_TIMEOUT=5.0`（秒，默认 10）
- 排查回退：`JFOX_SEARCH_DEBUG=1` 会把回退原因从 debug 提升到 warning

daemon 不可用、库不匹配（daemon 只为启动时的那个库服务）或协议异常时，
检索会**静默回退**到进程内执行，功能不受影响，只是失去加速。
```

- [ ] **Step 2: Regenerate the CLI reference**

Run: `uv run python scripts/generate_docs.py`
Expected: `docs/cli-reference.md` and `docs/cli-descriptions.yaml` updated with the new `--format` / `--json` options on `daemon`

- [ ] **Step 3: Verify the drift gate passes**

Run: `uv run pytest tests/integration/test_cli_reference_generation.py -v`
Expected: PASS

- [ ] **Step 4: Lint the markdown**

Run: `npx --yes markdownlint-cli2`
Expected: no errors

- [ ] **Step 5: Commit**

```bash
git add README.md docs/cli-reference.md docs/cli-descriptions.yaml
git commit -m "docs: document resident search engine and its env knobs (#609)"
```

---

### Task 12: Full local verification before PR

**Spec IDs:** all — this is the acceptance sweep

- [ ] **Step 1: Run the fast suite (no embedding, no slow)**

Run: `uv run pytest tests/ -m "not embedding and not slow" -q`
Expected: PASS

- [ ] **Step 2: Run the new integration file alone, twice, to catch flakiness**

Run: `uv run pytest tests/integration/test_daemon_resident_retrieval.py -v`
Run again: `uv run pytest tests/integration/test_daemon_resident_retrieval.py -v`
Expected: PASS both times (function-scoped fixture must make this repeatable)

- [ ] **Step 3: Verify the static acceptance checks**

Run:

```bash
JFOX_SEARCH_LOCAL=1 uv run pytest tests/unit/test_grounding_uses_shared_engine.py \
  tests/unit/test_cli_dimension_warning_source.py -v
```

Expected: PASS

- [ ] **Step 4: Format and lint**

Run: `uv run black jfox/ tests/` then `uv run ruff check jfox/ tests/`
Expected: no changes needed after black; ruff clean

- [ ] **Step 5: Record the manual verification item**

U1 (真实检索流畅度) cannot be automated — it depends on a 3932-note KB and a real GPU. Record it in the PR body as pending user verification with the exact steps from spec §6 U1 (pull, `jfox daemon restart`, `jfox daemon status --format json` confirms `search_engine.ready=true` and `kb` matches, one warm-up query, then 10 `search` + 5 `suggest-links` while watching `top`).

- [ ] **Step 6: Commit any formatting fallout**

```bash
git add -A
git commit -m "chore: apply black/ruff formatting (#609)"
```

(Skip if black/ruff made no changes.)

---

## Acceptance Matrix Traceability

| Spec ID | Task | Verification |
|---|---|---|
| A1 | 1 | `tests/unit/test_remote_engine_client.py -k truth_table` (8-case truth table) |
| A2 | 1 | `-k payload` |
| A3 | 1 | `-k parse` |
| A4 | 3 | `-k transport` + fallback tests |
| A5 | 4 | `tests/unit/test_daemon_engine_holder.py` |
| A6 | 3, 8 | `-k warning` + `test_cli_dimension_warning_source.py` |
| A7 | 9 | `test_daemon_resident_retrieval.py -k consistency` |
| A8 | 10 | `-k fallback` |
| A9 | 10 | `-k kb_mismatch` |
| A10 | 7 | `test_grounding_uses_shared_engine.py` |
| A11 | 8, 10 | `test_daemon_status_payload.py` + `-k status_endpoint` |
| A12 | 3 | `-k env` |
| A13 | 9 | `-k warning_parity` |
| A14 | 9 | `-k freshness` |
| A15 | 2 | `test_daemon_health_timeout.py` |
| U1 | 12 (step 5) | Manual — recorded as pending in PR body |
