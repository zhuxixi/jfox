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
