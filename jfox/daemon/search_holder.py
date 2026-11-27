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
