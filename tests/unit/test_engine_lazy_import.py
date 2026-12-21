"""延迟导入契约回归测试（#678）。

文件名与测试名刻意避开 tests/conftest.py:300-316 的自动慢测子串，
确保在 CI Fast（not embedding and not slow）中始终被选中执行。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_isolated(code: str) -> dict:
    """在全新 Python 进程中执行片段并解析 JSON 输出，确保从本工作树导入 jfox。"""
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    # 取消 conftest 设定的强制本地变量，允许片段自行控制分流环境
    env.pop("JFOX_SEARCH_LOCAL", None)
    env.pop("JFOX_DAEMON_PROCESS", None)

    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, (
        f"isolated subprocess failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


class TestDispatchLazyImport:
    """A1: 代理分流路径不得加载本地索引重依赖。"""

    def test_dispatch_avoids_heavy_deps(self):
        snippet = """
import json, sys
from pathlib import Path
import jfox
from jfox import search_engine

search_engine.reset_search_engine()
search_engine._probe_daemon_alive = lambda: True
engine = search_engine.get_search_engine()

forbidden = [
    "chromadb",
    "rank_bm25",
    "numpy",
    "jfox.vector_store",
    "jfox.bm25_index",
    "jfox.embedding_backend",
]
loaded = [name for name in forbidden if name in sys.modules]
print(json.dumps({
    "jfox_file": str(Path(jfox.__file__).resolve()),
    "engine_type": type(engine).__name__,
    "mode_values": [m.value for m in search_engine.SearchMode],
    "loaded": loaded,
}))
"""
        data = _run_isolated(snippet)
        assert Path(data["jfox_file"]).is_relative_to(REPO_ROOT)
        assert data["engine_type"] == "RemoteSearchEngine"
        assert set(data["mode_values"]) == {"hybrid", "semantic", "keyword"}
        assert data["loaded"] == [], f"unexpected heavy imports on proxy path: {data['loaded']}"


class TestProbeLazyImport:
    """A2: 语义服务探测与 daemon 健康检查不得加载 numpy 或 chromadb。"""

    def test_probe_and_health_skip_numpy(self):
        snippet = """
import json, sys
from pathlib import Path
import jfox
from jfox import embedding_backend
from jfox.daemon import process as daemon_process
from jfox.daemon.client import DaemonClient

# 模拟轻量安装（无本地 sentence_transformers），并将 daemon URL 隔离到本地未监听端口，覆盖完整探测链
embedding_backend._local_embed_available = False
daemon_process.is_daemon_running = lambda: True
daemon_process._get_daemon_url = lambda: "http://127.0.0.1:1"

client = DaemonClient("http://127.0.0.1:1")
avail_client = client.available
avail_service = embedding_backend.is_embedding_service_available()

forbidden = ["numpy", "chromadb", "rank_bm25"]
loaded = [name for name in forbidden if name in sys.modules]
print(json.dumps({
    "jfox_file": str(Path(jfox.__file__).resolve()),
    "avail_client": avail_client,
    "avail_service": avail_service,
    "loaded": loaded,
}))
"""
        data = _run_isolated(snippet)
        assert Path(data["jfox_file"]).is_relative_to(REPO_ROOT)
        assert data["avail_client"] is False
        assert data["avail_service"] is False
        assert data["loaded"] == [], f"unexpected heavy imports on probe path: {data['loaded']}"


class TestUnavailableGuard:
    """A3: _is_vector_store_unavailable 纯函数边界测试。"""

    def test_unavailable_guard_when_module_unloaded(self):
        snippet = """
import json, sys
from jfox.search_engine import _is_vector_store_unavailable

before = "jfox.vector_store" in sys.modules
result = _is_vector_store_unavailable(RuntimeError("boom"))
after = "jfox.vector_store" in sys.modules
print(json.dumps({"before": before, "result": result, "after": after}))
"""
        data = _run_isolated(snippet)
        assert data["before"] is False
        assert data["result"] is False
        assert data["after"] is False

    def test_unavailable_guard_matches_target_error(self):
        from jfox.search_engine import _is_vector_store_unavailable
        from jfox.vector_store import VectorStoreUnavailableError

        assert _is_vector_store_unavailable(VectorStoreUnavailableError("stale")) is True

    def test_unavailable_guard_ignores_other_errors(self):
        from jfox.search_engine import _is_vector_store_unavailable

        assert _is_vector_store_unavailable(RuntimeError("other")) is False
        assert _is_vector_store_unavailable(ValueError("bad")) is False


class TestLocalEngineOnDemand:
    """A4: 本地引擎异常契约与按需加载。"""

    def test_local_engine_propagates_unavailable_error(self):
        from jfox.search_engine import HybridSearchEngine, SearchMode
        from jfox.vector_store import VectorStoreUnavailableError

        class FailingStore:
            def search(self, *args, **kwargs):
                raise VectorStoreUnavailableError("collection gone")

        class EmptyBM25:
            needs_rebuild = False

            def search(self, *args, **kwargs):
                return []

        engine = HybridSearchEngine(vector_store=FailingStore(), bm25_index=EmptyBM25())
        with pytest.raises(VectorStoreUnavailableError):
            engine.search("hello", mode=SearchMode.SEMANTIC, include_archived=True)
        with pytest.raises(VectorStoreUnavailableError):
            engine.search("hello", mode=SearchMode.HYBRID, include_archived=True)

        class FailingBM25:
            needs_rebuild = False

            def search(self, *args, **kwargs):
                raise VectorStoreUnavailableError("collection gone")

        kw_engine = HybridSearchEngine(vector_store=FailingStore(), bm25_index=FailingBM25())
        with pytest.raises(VectorStoreUnavailableError):
            kw_engine.search("hello", mode=SearchMode.KEYWORD, include_archived=True)

    def test_local_engine_records_missing_dep_warning(self):
        from jfox.embedding_backend import EmbedDependencyMissingError, format_embed_hint
        from jfox.search_engine import HybridSearchEngine, SearchMode

        class MissingEmbedStore:
            def search(self, *args, **kwargs):
                raise EmbedDependencyMissingError(format_embed_hint("语义检索"))

        class EmptyBM25:
            needs_rebuild = False

            def search(self, *args, **kwargs):
                return []

        engine = HybridSearchEngine(vector_store=MissingEmbedStore(), bm25_index=EmptyBM25())
        results = engine.search("hello", mode=SearchMode.SEMANTIC, include_archived=True)
        assert results == []
        assert engine.last_embed_warning is not None
        assert "UV_TORCH_BACKEND" in engine.last_embed_warning

    def test_local_engine_loads_stores_when_omitted(self, monkeypatch):
        from jfox import bm25_index, vector_store
        from jfox.search_engine import HybridSearchEngine

        sentinel_vs = SimpleNamespace(last_dimension_warning=None)
        reloaded = {"called": 0}

        class SentinelBM25:
            needs_rebuild = False

            def check_stale_and_reload(self):
                reloaded["called"] += 1

        sentinel_bm25 = SentinelBM25()
        monkeypatch.setattr(vector_store, "get_vector_store", lambda: sentinel_vs)
        monkeypatch.setattr(bm25_index, "get_bm25_index", lambda: sentinel_bm25)

        engine = HybridSearchEngine()
        assert engine.vector_store is sentinel_vs
        assert engine.bm25_index is sentinel_bm25
        assert reloaded["called"] == 1
