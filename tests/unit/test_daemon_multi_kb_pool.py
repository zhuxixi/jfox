"""Issue #534 单元测试：daemon 多库常驻池与 /search 多库懒加载 (A6)。"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import HTTPException

from jfox.daemon import search_holder, server


class _BoundStubEngine:
    """模拟显式绑定了 _cfg 的独立常驻引擎。"""

    def __init__(self, kb_name: str):
        self._cfg = object()
        self.kb_name = kb_name
        self.last_embed_warning = None
        self.last_dimension_warning = None
        self.bm25_index = type(
            "B", (), {"check_stale_and_reload": lambda self: None, "doc_ids": ["1"]}
        )()
        self.vector_store = type(
            "V",
            (),
            {"collection": type("C", (), {"count": lambda self: 1})()},
        )()

    def search(self, query, **kwargs):
        return [{"id": f"{self.kb_name}-1", "score": 0.9, "metadata": {"title": self.kb_name}}]


@pytest.fixture(autouse=True)
def _clean_holder():
    search_holder.reset_for_tests()
    yield
    search_holder.reset_for_tests()


def test_pool_holder_lru_eviction_keeps_primary_kb():
    search_holder.init_daemon_search(
        kb="default", engine_factory=lambda: _BoundStubEngine("default")
    )
    search_holder.get_or_init_daemon_search(
        kb="kb1", engine_factory=lambda: _BoundStubEngine("kb1"), max_kbs=3
    )
    search_holder.get_or_init_daemon_search(
        kb="kb2", engine_factory=lambda: _BoundStubEngine("kb2"), max_kbs=3
    )
    # 触碰 kb1 使其比 kb2 更新
    assert search_holder.get_daemon_search_for_kb("kb1") is not None
    # 插入 kb3 超出上限 3，淘汰最旧的非主库 kb2，保留主库 default
    search_holder.get_or_init_daemon_search(
        kb="kb3", engine_factory=lambda: _BoundStubEngine("kb3"), max_kbs=3
    )
    cached = search_holder.list_cached_kbs()
    assert "default" in cached
    assert "kb1" in cached
    assert "kb3" in cached
    assert "kb2" not in cached


def test_daemon_pool_lazy_loads_registered_kb_and_ignores_live_kb_flip(tmp_path, monkeypatch):
    """已注册非默认库按需懒加载返回 200，且绑定 _cfg 的引擎不受全局 config 翻转影响。"""
    private_dir = tmp_path / "private"
    private_dir.mkdir()
    created = []

    search_holder.init_daemon_search(
        kb="default", engine_factory=lambda: _BoundStubEngine("default")
    )

    def fake_resolve(kb_name: str):
        return private_dir if kb_name == "private" else None

    def fake_factory(path: Path):
        created.append(path)
        return _BoundStubEngine(path.name)

    from jfox.config import config

    monkeypatch.setattr(config, "base_dir", tmp_path / "some_other_live_kb")
    monkeypatch.setattr(server, "_resolve_registered_kb_path", fake_resolve)
    monkeypatch.setattr("jfox.search_engine.create_search_engine_for_kb", fake_factory)

    res_default = server.search(server.SearchRequest(query="hi", kb="default"))
    res_private_1 = server.search(server.SearchRequest(query="hi", kb="private"))
    res_private_2 = server.search(server.SearchRequest(query="hi", kb="private"))

    assert res_default["kb"] == "default"
    assert res_default["results"][0]["id"] == "default-1"
    assert res_private_1["kb"] == "private"
    assert res_private_1["results"][0]["id"] == "private-1"
    assert res_private_2["results"][0]["id"] == "private-1"
    # 懒加载只构造一次，第二次直接命中缓存
    assert created == [private_dir]

    status = server.search_status()
    assert status["ready"] is True
    assert status["kb"] == "default"
    assert set(status["cached_kbs"]) == {"default", "private"}


def test_daemon_pool_unregistered_kb_returns_409(monkeypatch):
    search_holder.init_daemon_search(
        kb="default", engine_factory=lambda: _BoundStubEngine("default")
    )
    monkeypatch.setattr(server, "_resolve_registered_kb_path", lambda kb: None)

    with pytest.raises(HTTPException) as exc_info:
        server.search(server.SearchRequest(query="hi", kb="unknown_kb"))
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "kb_mismatch"


def test_pool_holder_concurrent_cold_miss_invokes_factory_once():
    """并发冷未命中同一库时，per-KB 锁确保 factory 只构造一次。"""
    import threading
    import time

    calls = []

    def slow_factory():
        calls.append(1)
        time.sleep(0.05)
        return _BoundStubEngine("private")

    results = []

    def worker():
        results.append(
            search_holder.get_or_init_daemon_search(kb="private", engine_factory=slow_factory)
        )

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(calls) == 1
    assert len({id(r) for r in results}) == 1


def test_remote_client_and_daemon_share_registered_kb_name_when_dir_differs(tmp_path, monkeypatch):
    """注册名与目录名不一致时（如 zk_test_x/kb 注册为 custom_alias），默认路径检索直达 daemon（#534 CR）。"""
    from jfox.config import config, current_kb_name
    from jfox.global_config import GlobalConfigManager
    from jfox.search_engine import SearchMode
    from jfox.search_remote import RemoteSearchEngine

    custom_dir = tmp_path / "zk_test_x" / "kb"
    custom_dir.mkdir(parents=True)
    cfg_file = tmp_path / "zk_config.json"
    mgr = GlobalConfigManager(config_path=cfg_file)
    mgr.add_knowledge_base("custom_alias", custom_dir, "Custom path KB")
    mgr.set_default("custom_alias")

    monkeypatch.setattr(
        "jfox.kb_manager.get_kb_manager",
        lambda: type("M", (), {"config_manager": mgr})(),
    )
    monkeypatch.setattr(config, "base_dir", custom_dir)
    monkeypatch.delenv("JFOX_KB", raising=False)

    assert current_kb_name() == "custom_alias"
    search_holder.init_daemon_search(
        kb=current_kb_name(),
        engine_factory=lambda: _BoundStubEngine("custom_alias"),
    )

    remote = RemoteSearchEngine()
    assert remote._resolve_kb() == "custom_alias"

    def dispatch_to_server(payload, *, timeout=10.0, url=None):
        req = server.SearchRequest(**payload)
        return server.search(req)

    monkeypatch.setattr("jfox.search_remote._post_search", dispatch_to_server)
    served_before = search_holder.get_requests_served()
    hits = remote.search("hi", top_k=5, mode=SearchMode.KEYWORD)

    assert search_holder.get_requests_served() == served_before + 1
    assert hits[0]["id"] == "custom_alias-1"
