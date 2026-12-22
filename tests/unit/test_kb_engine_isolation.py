"""Issue #534 单元测试：HybridSearchEngine 显式 cfg 隔离与 RemoteSearchEngine 按库回退 (A4)。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from jfox.config import ZKConfig
from jfox.models import Note, NoteType
from jfox.search_engine import HybridSearchEngine, SearchMode
from jfox.search_remote import RemoteSearchEngine, SearchTransportError


class _FakeVectorStore:
    def __init__(self, items):
        self._items = items
        self.last_dimension_warning = None

    def search(self, query, top_k=5, note_type=None, tags=None):
        return [dict(x) for x in self._items[:top_k]]


class _FakeBM25:
    def __init__(self, items):
        self._items = items
        self.needs_rebuild = False
        self._loaded_write_version = 1

    def check_stale_and_reload(self):
        return False

    def search(self, query, top_k=5, note_type=None):
        return [dict(x) for x in self._items[:top_k]]


def _write_note(kb_dir: Path, note_id: str, title: str, content: str, archived: bool = False):
    cfg = ZKConfig.for_kb(kb_dir)
    note = Note(
        id=note_id,
        title=title,
        content=content,
        type=NoteType.PERMANENT,
        created=datetime(2026, 12, 1, 10, 0, 0),
        updated=datetime(2026, 12, 1, 10, 0, 0),
        archived=archived,
    )
    target = cfg.notes_dir / note.type.value / note.filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(note.to_markdown(), encoding="utf-8")
    return cfg


def test_hybrid_engine_explicit_cfg_isolated_from_global_config(tmp_path, monkeypatch):
    """两个显式绑定不同 cfg 的引擎交叉检索互不串库，且忽略全局 config 指向。"""
    kb_a = tmp_path / "kb_a"
    kb_b = tmp_path / "kb_b"
    cfg_a = _write_note(kb_a, "20261201000001", "Alpha Active", "alpha body", archived=False)
    _write_note(kb_a, "20261201000002", "Alpha Archived", "alpha archived", archived=True)
    cfg_b = _write_note(kb_b, "20261201000001", "Beta Active", "beta body", archived=False)
    _write_note(kb_b, "20261201000002", "Beta Also Active", "beta second", archived=False)

    # 故意把全局 config 指向一个不存在的目录，验证显式 cfg 引擎完全不碰全局 config
    from jfox import config as config_mod

    monkeypatch.setattr(config_mod.config, "base_dir", tmp_path / "nonexistent")
    monkeypatch.setattr(config_mod.config, "notes_dir", tmp_path / "nonexistent" / "notes")

    engine_a = HybridSearchEngine(
        vector_store=_FakeVectorStore([]),
        bm25_index=_FakeBM25(
            [
                {"note_id": "20261201000001", "score": 2.0},
                {"note_id": "20261201000002", "score": 1.0},
            ]
        ),
        cfg=cfg_a,
    )
    engine_b = HybridSearchEngine(
        vector_store=_FakeVectorStore([]),
        bm25_index=_FakeBM25(
            [
                {"note_id": "20261201000001", "score": 2.0},
                {"note_id": "20261201000002", "score": 1.0},
            ]
        ),
        cfg=cfg_b,
    )

    res_a = engine_a.search("body", top_k=5, mode=SearchMode.KEYWORD, include_archived=False)
    res_b = engine_b.search("body", top_k=5, mode=SearchMode.KEYWORD, include_archived=False)

    # kb_a 的 0002 已归档被过滤；kb_b 的 0002 未归档保留，且标题互不串库
    assert [(r["id"], r["metadata"]["title"]) for r in res_a] == [
        ("20261201000001", "Alpha Active"),
    ]
    assert [(r["id"], r["metadata"]["title"]) for r in res_b] == [
        ("20261201000001", "Beta Active"),
        ("20261201000002", "Beta Also Active"),
    ]


def test_hybrid_engine_archived_filter_uses_own_note_index(tmp_path):
    """语义检索归档过滤应基于各引擎独立的 NoteIndex。"""
    kb_a = tmp_path / "kb_a"
    kb_b = tmp_path / "kb_b"
    cfg_a = _write_note(kb_a, "20261201000009", "Only Archived In A", "text", archived=True)
    cfg_b = _write_note(kb_b, "20261201000009", "Active In B", "text", archived=False)

    same_hit = [{"id": "20261201000009", "score": 0.9, "metadata": {"title": "Note"}}]
    engine_a = HybridSearchEngine(
        vector_store=_FakeVectorStore(same_hit),
        bm25_index=_FakeBM25([]),
        cfg=cfg_a,
    )
    engine_b = HybridSearchEngine(
        vector_store=_FakeVectorStore(same_hit),
        bm25_index=_FakeBM25([]),
        cfg=cfg_b,
    )

    assert engine_a.search("text", mode=SearchMode.SEMANTIC, include_archived=False) == []
    got_b = engine_b.search("text", mode=SearchMode.SEMANTIC, include_archived=False)
    assert [r["id"] for r in got_b] == ["20261201000009"]


def test_remote_engine_fallback_uses_explicit_kb_path(tmp_path, monkeypatch):
    """daemon 不可用时，带 kb_path 的 RemoteSearchEngine 回退到该库本地引擎而非全局默认库。"""
    target_path = tmp_path / "private"
    created_paths = []

    class _StubLocal:
        last_embed_warning = None
        last_dimension_warning = None

        def search(self, **kwargs):
            return [{"id": "p-1", "score": 0.5}]

    def fake_factory(path: Path):
        created_paths.append(path)
        return _StubLocal()

    def boom_post(*args, **kwargs):
        raise SearchTransportError("daemon down")

    monkeypatch.setattr("jfox.search_remote._post_search", boom_post)
    monkeypatch.setattr("jfox.search_engine.create_search_engine_for_kb", fake_factory)

    remote = RemoteSearchEngine(kb="private", kb_path=target_path)
    results = remote.search("hello", top_k=3, mode=SearchMode.HYBRID)

    assert created_paths == [target_path]
    assert results == [{"id": "p-1", "score": 0.5}]
    assert SimpleNamespace(ok=True).ok


def test_external_archive_refreshes_single_note_without_full_rebuild(tmp_path, monkeypatch):
    """跨进程修改磁盘归档状态时仅单条刷新 frontmatter，绝不触发全量 NoteIndex.rebuild()（#534 CR）。"""
    import os

    from jfox.note_index import NoteIndex, reset_note_index

    reset_note_index()
    kb_dir = tmp_path / "kb_live"
    cfg = _write_note(kb_dir, "20261201000010", "Live Note", "body text", archived=False)
    hit = [{"id": "20261201000010", "score": 0.9, "metadata": {"title": "Live Note"}}]
    engine = HybridSearchEngine(
        vector_store=_FakeVectorStore(hit),
        bm25_index=_FakeBM25([]),
        cfg=cfg,
    )

    # 首次查询冷建一次 NoteIndex，命中未归档笔记
    first = engine.search("body", mode=SearchMode.SEMANTIC, include_archived=False)
    assert [r["id"] for r in first] == ["20261201000010"]

    # 之后禁止任何全量 rebuild()，验证跨进程改盘归档仅靠单文件 mtime 刷新生效
    rebuild_calls = []
    orig_rebuild = NoteIndex.rebuild

    def spy_rebuild(self):
        rebuild_calls.append(True)
        return orig_rebuild(self)

    monkeypatch.setattr(NoteIndex, "rebuild", spy_rebuild)

    # 模拟外部进程将磁盘上的该笔记改为 archived=True 并推进 mtime
    _write_note(kb_dir, "20261201000010", "Live Note", "body text", archived=True)
    note_file = next((kb_dir / "notes" / "permanent").glob("20261201000010-*.md"))
    st = note_file.stat()
    os.utime(note_file, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

    second = engine.search("body", mode=SearchMode.SEMANTIC, include_archived=False)
    assert second == []
    assert (
        rebuild_calls == []
    ), "single-note external update must not trigger full NoteIndex.rebuild"
    reset_note_index()
