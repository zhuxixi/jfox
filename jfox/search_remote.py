"""Remote search client: proxy queries to the always-on daemon when it is reachable.

Issue #609. The daemon holds a live HybridSearchEngine so the CLI stops paying
~2.7 s of Chroma/BM25/backend re-initialization on every single query.
"""

from __future__ import annotations

import logging
import math
import os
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


def should_use_daemon_search(*, in_daemon: bool, forced_local: bool, daemon_alive: bool) -> bool:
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
    import http.client
    import json
    import urllib.error
    import urllib.request

    if url is None:
        from .daemon.process import _get_daemon_url

        url = _get_daemon_url()

    endpoint = url.rstrip("/") + "/search"
    try:
        data = json.dumps(payload).encode("utf-8")
    except TypeError as exc:
        # 不可序列化的 payload 属传输侧故障：按 fail-open 契约回退本地，而不是崩溃
        raise SearchTransportError(f"payload is not JSON serializable: {exc}") from exc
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
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        # IncompleteRead（daemon 在响应体中途死亡）是 HTTPException 而非 OSError；
        # 不接住它会逃出 search() 的回退 catch，违反 fail-open。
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
                logger.warning(
                    "%s=%r 不是数字，使用默认 %.1fs", ENV_TIMEOUT, raw, DEFAULT_SEARCH_TIMEOUT
                )
            else:
                # 非有限值（inf/NaN）等于让 urlopen 无超时，拒绝并回落默认值
                if value > 0 and math.isfinite(value):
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
        self.last_dimension_warning = getattr(self._local_engine, "last_dimension_warning", None)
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
