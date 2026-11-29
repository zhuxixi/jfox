"""daemon 常驻检索引擎的持有者（#609）。

刻意独立于 ``search_engine._search_engine``：daemon 在 auto-summary
（``auto_summary/runner.py:647``）里运行 ``use_kb()``，后者会调
``_reset_singletons()``，摧毁存放在那个全局槽位里的一切。

镜像 ``fragment/service.py`` 的 set_default_store()/get_default_store()
模式。
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

_engine: Any = None
_engine_kb: Optional[str] = None
_requests_served = 0


def init_daemon_search(*, kb: str, engine_factory: Callable[[], Any]) -> bool:
    """构造并安装常驻引擎。绝不抛异常。

    成功返回 True；失败时 daemon 继续服务其他端点，
    ``/search`` 将应答 503，客户端回退本地。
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
    """递增已服务计数；测试用它证明请求确实到达了 daemon。"""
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
    """仅测试用：清空引擎并归零计数器。"""
    global _requests_served
    clear_daemon_search()
    _requests_served = 0
