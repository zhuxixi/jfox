"""
嵌入模型 HTTP 客户端

通过 HTTP 调用 daemon 获取 embedding，接口与 EmbeddingBackend 一致。
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence

if TYPE_CHECKING:
    import numpy as np

# 健康检查结果缓存时间（秒）
_HEALTH_CACHE_TTL = 30.0

# HTTP 请求超时（秒）
_REQUEST_TIMEOUT = 120.0
_HEALTH_TIMEOUT = 2.0


class DaemonEncodeError(RuntimeError):
    """Daemon 编码端点返回 HTTP 服务端/参数错误（服务本身仍可达，不应永久退回本地重载，#776）。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        error_code: Optional[str] = None,
        retryable_split: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.retryable_split = retryable_split


def _parse_optional_nonneg_int(value: Any) -> Optional[int]:
    """容错解析非负整数（排除 bool 与非法类型）。"""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _raise_for_encode_http_error(exc: Any) -> None:
    """将 /encode /encode_single 的 HTTPError 按语义分类（#776）。

    - HTTP 503（daemon degraded 无模型）原样抛出，保留 #609 回退本地契约；
    - HTTP 500 / 507 转为可拆半重试的 DaemonEncodeError，避免客户端永久置 _use_daemon=False；
    - HTTP 400 / 422 转为不可重试的 DaemonEncodeError，同样不毒化 _use_daemon。
    """
    status = getattr(exc, "code", None)
    if status == 503:
        raise exc

    raw_body = b""
    try:
        raw_body = exc.read()
    except Exception:
        pass
    finally:
        close_fn = getattr(exc, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    detail_text = ""
    error_code: Optional[str] = None
    if raw_body:
        decoded = raw_body.decode("utf-8", errors="replace").strip()
        try:
            parsed = json.loads(decoded)
            detail = parsed.get("detail") if isinstance(parsed, dict) else parsed
            if isinstance(detail, dict):
                raw_code = detail.get("code")
                if isinstance(raw_code, str) and raw_code.strip():
                    error_code = raw_code.strip()
                detail_text = str(detail.get("message") or detail)
            elif detail is not None:
                detail_text = str(detail)
        except ValueError:
            detail_text = decoded

    if status in (500, 507):
        if error_code is None:
            lowered = detail_text.lower()
            error_code = (
                "cuda_oom" if (status == 507 or "out of memory" in lowered) else "server_error"
            )
        msg = f"Daemon HTTP {status} ({error_code}): {detail_text or exc}"
        raise DaemonEncodeError(
            msg,
            status_code=status,
            error_code=error_code,
            retryable_split=True,
        ) from exc

    if status in (400, 422):
        msg = f"Daemon HTTP {status} (bad_request): {detail_text or exc}"
        raise DaemonEncodeError(
            msg,
            status_code=status,
            error_code=error_code or "bad_request",
            retryable_split=False,
        ) from exc

    raise exc


class DaemonClient:
    """HTTP 客户端，代理 embedding 请求到 daemon"""

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self._health_cache_time: float = 0.0
        self._health_cache_result: Optional[bool] = None
        self._dimension: int = 512
        # True only when /health actually reported an integer "dimension";
        # the 512 fallback above must not be mistaken for a real value (#442).
        self._dimension_from_health: bool = False
        self._model: Optional[str] = None
        self._adapter_fingerprint: Optional[str] = None
        self._device: Optional[str] = None
        self._loaded_dtype: Optional[str] = None
        self._vram_free_mb: Optional[int] = None
        self._vram_total_mb: Optional[int] = None

    @property
    def available(self) -> bool:
        """检查 daemon 是否可用（带缓存）"""
        now = time.time()
        cached = self._health_cache_result
        if cached is not None and (now - self._health_cache_time) < _HEALTH_CACHE_TTL:
            return cached

        try:
            import urllib.request

            resp = urllib.request.urlopen(f"{self.base_url}/health", timeout=_HEALTH_TIMEOUT)
            data = json.loads(resp.read().decode("utf-8"))
            self._dimension = data.get("dimension", 512)
            self._dimension_from_health = isinstance(data.get("dimension"), int) and not isinstance(
                data.get("dimension"), bool
            )
            raw_model = data.get("model")
            self._model = (
                raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
            )
            fp = data.get("adapter_fingerprint")
            self._adapter_fingerprint = fp.strip() if isinstance(fp, str) and fp.strip() else None
            raw_device = data.get("device")
            self._device = (
                raw_device.strip() if isinstance(raw_device, str) and raw_device.strip() else None
            )
            raw_dtype = data.get("loaded_dtype")
            self._loaded_dtype = (
                raw_dtype.strip() if isinstance(raw_dtype, str) and raw_dtype.strip() else None
            )
            self._vram_free_mb = _parse_optional_nonneg_int(data.get("vram_free_mb"))
            self._vram_total_mb = _parse_optional_nonneg_int(data.get("vram_total_mb"))
            self._health_cache_result = True
        except Exception:
            self._health_cache_result = False

        self._health_cache_time = now
        return self._health_cache_result

    def encode(
        self,
        texts: List[str],
        batch_size: int = 32,
        *,
        mode: str = "document",
        titles: Optional[Sequence[Optional[str]]] = None,
        contents: Optional[Sequence[str]] = None,
    ) -> np.ndarray:
        """批量文本编码（支持透传 query/document 语义，兼容旧版 daemon）"""
        import urllib.error
        import urllib.request

        import numpy as np

        body: Dict[str, Any] = {"texts": texts, "batch_size": batch_size}
        if mode != "document":
            body["mode"] = mode
        if titles is not None:
            body["titles"] = list(titles)
        if contents is not None:
            body["contents"] = list(contents)

        payload = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/encode",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            resp = urllib.request.urlopen(req, timeout=_REQUEST_TIMEOUT)
        except urllib.error.HTTPError as exc:
            _raise_for_encode_http_error(exc)
        result = json.loads(resp.read().decode("utf-8"))

        return np.array(result["embeddings"], dtype=np.float32)

    def encode_single(
        self,
        text: str,
        *,
        mode: str = "document",
        title: Optional[str] = None,
        content: Optional[str] = None,
    ) -> np.ndarray:
        """单文本编码（支持透传 query/document 语义，兼容旧版 daemon）"""
        import urllib.error
        import urllib.request

        import numpy as np

        body: Dict[str, Any] = {"text": text}
        if mode != "document":
            body["mode"] = mode
        if title is not None:
            body["title"] = title
        if content is not None:
            body["content"] = content

        payload = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/encode_single",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            resp = urllib.request.urlopen(req, timeout=_REQUEST_TIMEOUT)
        except urllib.error.HTTPError as exc:
            _raise_for_encode_http_error(exc)
        result = json.loads(resp.read().decode("utf-8"))

        return np.array(result["embedding"], dtype=np.float32)

    @property
    def health_model(self) -> Optional[str]:
        """返回最近一次 /health 缓存的模型名（不触发额外 HTTP 请求，未就绪为 None）。"""
        return self._model

    @property
    def model_name(self) -> str:
        """获取模型名称（命中有效期内的健康检查缓存时免额外 HTTP 往返）"""
        if (
            self._health_cache_result is True
            and self._model
            and (time.time() - self._health_cache_time) < _HEALTH_CACHE_TTL
        ):
            return self._model
        try:
            import urllib.request

            resp = urllib.request.urlopen(f"{self.base_url}/health", timeout=_HEALTH_TIMEOUT)
            data = json.loads(resp.read().decode("utf-8"))
            raw_model = data.get("model")
            if isinstance(raw_model, str) and raw_model.strip():
                self._model = raw_model.strip()
                return self._model
            return "unknown"
        except Exception:
            return "daemon"

    @property
    def dimension(self) -> int:
        return self._dimension

    @property
    def adapter_fingerprint(self) -> Optional[str]:
        return self._adapter_fingerprint

    @property
    def device(self) -> Optional[str]:
        """返回最近一次 /health 缓存的设备类型（如 cuda / cpu）。"""
        return self._device

    @property
    def loaded_dtype(self) -> Optional[str]:
        """返回最近一次 /health 缓存的实际加载精度（旧版 daemon 缺字段为 None，#777）。"""
        return self._loaded_dtype

    @property
    def vram_free_mb(self) -> Optional[int]:
        """返回最近一次 /health 缓存的可用显存（MiB），非 CUDA 或旧版 daemon 为 None。"""
        return self._vram_free_mb

    @property
    def vram_total_mb(self) -> Optional[int]:
        """返回最近一次 /health 缓存的总显存（MiB），非 CUDA 或旧版 daemon 为 None。"""
        return self._vram_total_mb
