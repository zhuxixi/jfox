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

        resp = urllib.request.urlopen(req, timeout=_REQUEST_TIMEOUT)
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

        resp = urllib.request.urlopen(req, timeout=_REQUEST_TIMEOUT)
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
