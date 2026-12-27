"""远程检索客户端：daemon 存活时代理检索请求（issue #609）。

deamon 常驻持有 HybridSearchEngine，CLI 每次检索不再重复支付
~2.7s 的 Chroma/BM25/backend 初始化开销。
"""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .search_engine import SearchMode

logger = logging.getLogger(__name__)

DEFAULT_SEARCH_TIMEOUT = 10.0
ENV_FORCE_LOCAL = "JFOX_SEARCH_LOCAL"
ENV_TIMEOUT = "JFOX_SEARCH_TIMEOUT"
ENV_DEBUG = "JFOX_SEARCH_DEBUG"


class SearchProtocolError(RuntimeError):
    """daemon 应答体不符合 /search 契约。"""


class SearchTransportError(RuntimeError):
    """传输层故障：超时、连接拒绝、非 2xx、非法 JSON。"""


def should_use_daemon_search(*, in_daemon: bool, forced_local: bool, daemon_alive: bool) -> bool:
    """纯决策函数（A1）：不读环境变量、不做 IO。

    `in_daemon` 防止 daemon 代理自己；`forced_local` 是用户逃生舱；
    其余情况要求 daemon 确实存活。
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
    include_deprecated: bool = False,
    subtype: Optional[str] = None,
    status: Optional[str] = None,
) -> Dict[str, Any]:
    """构造 POST /search 请求体（A2，#736 仅在非默认过滤条件时附加新键以保向后兼容）。"""
    payload: Dict[str, Any] = {
        "query": query,
        "top_k": top_k,
        "mode": mode.value,
        "note_type": note_type,
        "tags": tags,
        "include_archived": include_archived,
        "kb": kb,
    }
    if include_deprecated:
        payload["include_deprecated"] = True
    if subtype is not None:
        payload["subtype"] = subtype
    if status is not None:
        payload["status"] = status
    return payload


def parse_search_response(
    body: Any,
) -> Tuple[List[Dict[str, Any]], Optional[str], Optional[str]]:
    """校验并解包 /search 响应（A3）。

    返回 (results, embed_warning, dimension_warning)。
    任何形状违规抛 SearchProtocolError——调用方据此回退本地。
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
    """单次 POST /search HTTP 往返（A4）。

    `timeout` 与 `url` 是显式参数，便于测试 patch *本*传输边界；
    超时值本身由调用方解析（A12 断言的是到达 urlopen 的值，
    所以 patch urlopen 而不是这里）。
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
            raw_bytes = response.read()
    except urllib.error.HTTPError as exc:
        raise SearchTransportError(f"HTTP {exc.code} from {endpoint}") from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        # IncompleteRead（daemon 在响应体中途死亡）是 HTTPException 而非 OSError；
        # 不接住它会逃出 search() 的回退 catch，违反 fail-open。
        raise SearchTransportError(f"cannot reach {endpoint}: {exc}") from exc

    try:
        raw = raw_bytes.decode("utf-8")
        return json.loads(raw)
    except ValueError as exc:
        # UnicodeDecodeError 是 ValueError 子类，与非法 JSON 统一转为传输错误（#611 项 4）
        raise SearchTransportError(f"invalid JSON from {endpoint}: {exc}") from exc


class RemoteSearchEngine:
    """daemon 常驻 HybridSearchEngine 的薄客户端。

    与 HybridSearchEngine 接口兼容，所有调用方
    （note.search_notes、cli.py、prompts/grounding.py）无需改动。
    happy path 上绝不初始化本地向量库或 BM25 索引——
    这正是本类的全部意义。
    """

    def __init__(
        self,
        *,
        kb: Optional[str] = None,
        kb_path: Optional[Path] = None,
        kb_cfg: Any = None,
        timeout: Optional[float] = None,
    ) -> None:
        self._kb_override = kb
        self._kb_path = kb_path
        self._kb_cfg = kb_cfg
        self._timeout_override = timeout
        self._local_engine: Any = None
        self.last_embed_warning: Optional[str] = None
        self.last_dimension_warning: Optional[str] = None

    # -- 配置 ------------------------------------------------------------

    def _resolve_kb(self) -> str:
        if self._kb_override is not None:
            return self._kb_override
        from .config import current_kb_name

        return current_kb_name()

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

    # -- 回退 ------------------------------------------------------------

    def _build_local_engine(self) -> Any:
        """构造本地引擎（A4：由调用方缓存，仅构造一次；有 kb_cfg/kb_path 时绑定独立配置）。"""
        if self._kb_cfg is not None:
            from .search_engine import create_search_engine_for_kb

            return create_search_engine_for_kb(self._kb_cfg.base_dir, kb_cfg=self._kb_cfg)
        if self._kb_path is not None:
            from .search_engine import create_search_engine_for_kb

            return create_search_engine_for_kb(self._kb_path)

        from .search_engine import HybridSearchEngine

        return HybridSearchEngine()

    def _fallback(self, exc: Exception, **search_kwargs: Any) -> List[Dict[str, Any]]:
        level = logging.WARNING if os.environ.get(ENV_DEBUG) else logging.DEBUG
        logger.log(level, "daemon 检索不可用，回退本地: %s", exc)
        if self._local_engine is None:
            self._local_engine = self._build_local_engine()
        results = self._local_engine.search(**search_kwargs)
        # 告警取自本地引擎——绝不保留过期的远端值（A6）。
        self.last_embed_warning = self._local_engine.last_embed_warning
        self.last_dimension_warning = getattr(self._local_engine, "last_dimension_warning", None)
        return results

    # -- 公开 API --------------------------------------------------------

    def search(
        self,
        query: str,
        top_k: int = 5,
        mode: SearchMode = SearchMode.HYBRID,
        note_type: Optional[str] = None,
        tags: Optional[List[str]] = None,
        include_archived: bool = False,
        include_deprecated: bool = False,
        subtype: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        self.last_embed_warning = None
        self.last_dimension_warning = None

        needs_status_filters = include_deprecated or subtype is not None or status is not None
        search_kwargs: Dict[str, Any] = {
            "query": query,
            "top_k": top_k,
            "mode": mode,
            "note_type": note_type,
            "tags": tags,
            "include_archived": include_archived,
        }
        if needs_status_filters:
            search_kwargs["include_deprecated"] = include_deprecated
            search_kwargs["subtype"] = subtype
            search_kwargs["status"] = status
        payload = build_search_payload(kb=self._resolve_kb(), **search_kwargs)

        try:
            body = _post_search(payload, timeout=self._resolve_timeout())
            results, embed_warning, dimension_warning = parse_search_response(body)
            if needs_status_filters and body.get("supports_status_filters") is not True:
                raise SearchProtocolError(
                    "daemon does not advertise supports_status_filters; falling back to local"
                )
        except (SearchTransportError, SearchProtocolError) as exc:
            return self._fallback(exc, **search_kwargs)

        self.last_embed_warning = embed_warning
        self.last_dimension_warning = dimension_warning
        return results
