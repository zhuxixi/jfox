"""daemon 常驻检索引擎的多库持有者（#609 / #534）。

刻意独立于 ``search_engine._search_engine``：daemon 在 auto-summary
（``auto_summary/runner.py:647``）里运行 ``use_kb()``，后者会调
``_reset_singletons()``，摧毁存放在那个全局槽位里的一切。

#534 起从单库槽位升级为按库名索引的 LRU 缓存池（默认上限 8 个库，
可通过 JFOX_DAEMON_MAX_KBS 覆盖），保留原有单库访问函数向后兼容。
"""

from __future__ import annotations

import logging
import os
import threading
from collections import OrderedDict
from typing import Any, Callable, List, Optional

logger = logging.getLogger(__name__)

DEFAULT_MAX_CACHED_KBS = 8
ENV_MAX_CACHED_KBS = "JFOX_DAEMON_MAX_KBS"

_lock = threading.RLock()
_kb_init_locks: dict[str, threading.Lock] = {}
_engines: "OrderedDict[str, Any]" = OrderedDict()
_primary_kb: Optional[str] = None
_requests_served = 0


def _get_kb_init_lock(kb: str) -> threading.Lock:
    """为每个 KB 返回独立初始化锁，避免并发冷未命中构造重复引擎（#534 CR）。"""
    with _lock:
        lock = _kb_init_locks.get(kb)
        if lock is None:
            lock = threading.Lock()
            _kb_init_locks[kb] = lock
        return lock


def _resolve_max_cached_kbs(max_kbs: Optional[int] = None) -> int:
    if max_kbs is not None:
        return max(1, int(max_kbs))
    raw = os.environ.get(ENV_MAX_CACHED_KBS, "").strip()
    if raw:
        try:
            val = int(raw)
            if val >= 1:
                return val
        except ValueError:
            logger.warning(
                "%s=%r 非正整数，使用默认 %d", ENV_MAX_CACHED_KBS, raw, DEFAULT_MAX_CACHED_KBS
            )
    return DEFAULT_MAX_CACHED_KBS


def _evict_if_needed(limit: int) -> None:
    """LRU 淘汰超出上限的最旧库（尽量保留主默认库）。

    仅移除池中引用，由在途请求结束后自然 GC 回收，避免在途并发检索被强行关句柄。
    """
    while len(_engines) > limit:
        evict_key = None
        for key in _engines:
            if key != _primary_kb or len(_engines) == 1:
                evict_key = key
                break
        if evict_key is None:
            break
        _engines.pop(evict_key, None)
        logger.info("Daemon: LRU 淘汰常驻检索引擎 (kb=%s)", evict_key)


def init_daemon_search(*, kb: str, engine_factory: Callable[[], Any]) -> bool:
    """构造并安装主默认库的常驻引擎。绝不抛异常。

    成功返回 True；失败时清空主槽位并让 daemon 继续服务其他端点，
    ``/search`` 将应答 503，客户端回退本地。
    """
    global _primary_kb
    try:
        engine = engine_factory()
    except Exception as exc:
        logger.error("Daemon: 检索引擎初始化失败（/search 将返回 503）: %s", exc)
        with _lock:
            _engines.clear()
            _primary_kb = None
        return False

    with _lock:
        _engines.clear()
        _engines[kb] = engine
        _primary_kb = kb
    logger.info("Daemon: 检索引擎就绪 (kb=%s)", kb)
    return True


def get_daemon_search() -> Any:
    """获取主默认库的常驻引擎（向后兼容旧单库调用方）。"""
    with _lock:
        if _primary_kb is None:
            return None
        return _engines.get(_primary_kb)


def get_daemon_search_kb() -> Optional[str]:
    """获取主默认库名称（向后兼容旧单库调用方）。"""
    with _lock:
        return _primary_kb


def get_daemon_search_for_kb(kb: str) -> Any:
    """按库名获取已缓存的常驻引擎，命中时刷新 LRU 顺序。"""
    with _lock:
        engine = _engines.get(kb)
        if engine is not None:
            _engines.move_to_end(kb)
        return engine


def get_or_init_daemon_search(
    *,
    kb: str,
    engine_factory: Callable[[], Any],
    max_kbs: Optional[int] = None,
) -> Any:
    """按库名获取常驻引擎；未缓存时按库加锁懒加载并纳入 LRU 池。

    工厂抛异常时返回 None（不污染已有缓存）。
    """
    with _lock:
        existing = _engines.get(kb)
        if existing is not None:
            _engines.move_to_end(kb)
            return existing

    init_lock = _get_kb_init_lock(kb)
    with init_lock:
        with _lock:
            existing = _engines.get(kb)
            if existing is not None:
                _engines.move_to_end(kb)
                return existing

        try:
            engine = engine_factory()
        except Exception as exc:
            logger.error("Daemon: 懒加载检索引擎失败 (kb=%s): %s", kb, exc)
            return None

        limit = _resolve_max_cached_kbs(max_kbs)
        with _lock:
            _engines[kb] = engine
            _engines.move_to_end(kb)
            _evict_if_needed(limit)
        logger.info("Daemon: 懒加载检索引擎就绪 (kb=%s, cached=%d)", kb, len(_engines))

    return engine


def list_cached_kbs() -> List[str]:
    """返回当前常驻缓存中的所有知识库名称（按 LRU 顺序）。"""
    with _lock:
        return list(_engines.keys())


def is_vector_store_pinned(store: Any) -> bool:
    """判断给定 VectorStore 实例是否正被 daemon 常驻引擎池持有（#683）。

    用于防止 daemon 内 auto-summary 触发 use_kb() -> reset_vector_store() 时，
    误关主库常驻检索引擎共享的 VectorStore 句柄。
    """
    if store is None:
        return False
    with _lock:
        return any(getattr(engine, "vector_store", None) is store for engine in _engines.values())


def invalidate_daemon_search_kb(kb: str) -> bool:
    """安全移除指定非主库的常驻检索引擎缓存（#702）。

    先获取该库专属初始化锁 `_kb_init_locks[kb]` 再从 `_engines` 摘除，
    防止与 `get_or_init_daemon_search()` 的并发懒加载发生 TOCTOU 装回旧句柄。
    不关闭在途请求持有的底层句柄，由 GC 自然回收。主默认库永不在此处摘除。
    """
    init_lock = _get_kb_init_lock(kb)
    with init_lock:
        with _lock:
            if kb == _primary_kb:
                return False
            removed = _engines.pop(kb, None)
    if removed is not None:
        cfg = getattr(removed, "_cfg", None)
        if cfg is not None and getattr(cfg, "base_dir", None) is not None:
            try:
                from ..note_index import invalidate_note_index

                invalidate_note_index(cfg.base_dir)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Daemon: 失效 NoteIndex 缓存失败 (kb=%s): %s", kb, exc)
        logger.info("Daemon: 已失效常驻检索引擎缓存 (kb=%s)", kb)
        return True
    return False


def note_request_served() -> int:
    """递增已服务计数；测试用它证明请求确实到达了 daemon。"""
    global _requests_served
    with _lock:
        _requests_served += 1
        return _requests_served


def get_requests_served() -> int:
    with _lock:
        return _requests_served


def clear_daemon_search() -> None:
    global _primary_kb
    with _lock:
        _engines.clear()
        _primary_kb = None


def reset_for_tests() -> None:
    """仅测试用：清空引擎并归零计数器。"""
    global _requests_served
    with _lock:
        _engines.clear()
        _kb_init_locks.clear()
        _primary_kb = None
        _requests_served = 0
