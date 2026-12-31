"""#693 index rebuild 基于 content_sha256 增量跳过、--force 与 Fail-Closed 兜底单测。

文件名、类名与方法名刻意避开 tests/conftest.py 的慢测自动打标词，确保全部进入 CI Fast（0 deselected）。
"""

from __future__ import annotations

import json
import types
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from typer.testing import CliRunner

from jfox.config import ZKConfig
from jfox.index_state import RuntimeModelIdentity, load_index_state, save_index_state
from jfox.indexer import (
    Indexer,
    RebuildReport,
    _resolve_rebuild_runtime_identity,
    decide_rebuild_mode,
    plan_incremental_rebuild,
)
from jfox.models import Note, NoteType
from jfox.vector_store import (
    CONTENT_SHA256_KEY,
    VectorStore,
    VectorStoreReadError,
    _build_note_metadata,
    compute_note_content_sha256,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _make_note(
    note_id: str,
    title: str = "Title",
    content: str = "Body content",
    *,
    note_type: NoteType = NoteType.PERMANENT,
    tags: Optional[List[str]] = None,
    filepath: Optional[Path] = None,
) -> Note:
    now = datetime(2026, 12, 31, 8, 0, 0)
    note = Note(
        id=note_id,
        title=title,
        content=content,
        type=note_type,
        created=now,
        updated=now,
        tags=list(tags or []),
    )
    if filepath is not None:
        note._filepath = filepath
    return note


def _write_note_file(
    notes_dir: Path,
    note_id: str,
    title: str,
    content: str,
    *,
    note_type: str = "permanent",
    tags: Optional[List[str]] = None,
) -> Path:
    sub = notes_dir / note_type
    sub.mkdir(parents=True, exist_ok=True)
    path = sub / f"{note_id}-{note_id}.md"
    tag_list = ", ".join(tags or [])
    path.write_text(
        f"---\nid: '{note_id}'\ntitle: '{title}'\ntype: {note_type}\n"
        f"tags: [{tag_list}]\n---\n\n{content}\n",
        encoding="utf-8",
    )
    return path


class _CountingEncoder:
    """确定性轻量编码替身：统计编码调用次数与篇数，不加载任何模型权重。"""

    def __init__(
        self,
        *,
        model_name: str = "BAAI/bge-m3",
        adapter_fingerprint: str = "fp_bge_m3_0001",
        dimension: int = 4,
    ) -> None:
        self.model_name = model_name
        self.adapter_fingerprint = adapter_fingerprint
        self.dimension = dimension
        self.model = object()  # 标记为已就绪，便于 resolve_runtime_identity_from_backend 识别
        self._resolved_dim = dimension
        self.single_calls: int = 0
        self.group_calls: List[int] = []

    @property
    def total_encoded_notes(self) -> int:
        return self.single_calls + sum(self.group_calls)

    def reset_counts(self) -> None:
        self.single_calls = 0
        self.group_calls.clear()

    def _encode_one(self, text: str) -> np.ndarray:
        seed = sum(ord(ch) for ch in text) % 97 + 1
        raw = np.array([(seed + i) / 100.0 for i in range(self.dimension)], dtype=np.float32)
        norm = float(np.linalg.norm(raw))
        return raw / norm if norm > 0 else raw

    def encode_document(
        self,
        text: str,
        *,
        title: Optional[str] = None,
        content: Optional[str] = None,
        daemon_only: bool = False,
    ):
        self.single_calls += 1
        return self._encode_one(text)

    def encode_documents(
        self,
        texts: List[str],
        *,
        batch_size: int = 32,
        titles: Optional[List[Optional[str]]] = None,
        contents: Optional[List[str]] = None,
        daemon_only: bool = False,
    ) -> np.ndarray:
        self.group_calls.append(len(texts))
        return np.vstack([self._encode_one(t) for t in texts])


class _InMemoryColl:
    """轻量内存集合替身，支持 add/upsert/delete/get/peek/update/count。"""

    def __init__(self, *, support_update: bool = True, support_peek: bool = True) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.update_calls: int = 0
        self._support_update = support_update
        self._support_peek = support_peek

    def count(self) -> int:
        return len(self.rows)

    def add(self, ids, documents, embeddings, metadatas) -> None:
        for nid, doc, emb, meta in zip(ids, documents, embeddings, metadatas):
            self.rows[nid] = {"doc": doc, "emb": list(emb), "meta": dict(meta)}

    def upsert(self, ids, documents, embeddings, metadatas) -> None:
        self.add(ids, documents, embeddings, metadatas)

    def delete(self, ids) -> None:
        for nid in ids:
            self.rows.pop(nid, None)

    def get(self, ids=None, include=None) -> Dict[str, Any]:
        inc = set(include or [])
        target_ids = list(self.rows.keys()) if ids is None else [i for i in ids if i in self.rows]
        res: Dict[str, Any] = {"ids": target_ids}
        if "documents" in inc:
            res["documents"] = [self.rows[i]["doc"] for i in target_ids]
        if "metadatas" in inc:
            res["metadatas"] = [dict(self.rows[i]["meta"]) for i in target_ids]
        if "embeddings" in inc:
            res["embeddings"] = np.array(
                [self.rows[i]["emb"] for i in target_ids], dtype=np.float32
            )
        return res

    def peek(self, limit: int = 1) -> Dict[str, Any]:
        if not self._support_peek:
            raise RuntimeError("peek disabled")
        target_ids = list(self.rows.keys())[:limit]
        if not target_ids:
            return {"ids": [], "embeddings": np.empty((0, 0), dtype=np.float32)}
        return {
            "ids": target_ids,
            "embeddings": np.array([self.rows[i]["emb"] for i in target_ids], dtype=np.float32),
        }

    def update(self, ids, metadatas) -> None:
        if not self._support_update:
            raise RuntimeError("update disabled")
        self.update_calls += 1
        for nid, meta in zip(ids, metadatas):
            if nid in self.rows:
                self.rows[nid]["meta"] = dict(meta)


class _InMemoryClient:
    def __init__(self, coll: _InMemoryColl) -> None:
        self.coll = coll
        self.reset_count = 0

    def delete_collection(self, name: str) -> None:
        self.coll.rows.clear()
        self.reset_count += 1

    def get_or_create_collection(self, name: str, metadata=None) -> _InMemoryColl:
        return self.coll


def _make_memory_store(
    tmp_path: Path, encoder: _CountingEncoder, *, support_update: bool = True
) -> tuple[ZKConfig, VectorStore, _InMemoryColl, _InMemoryClient]:
    cfg = ZKConfig(base_dir=tmp_path)
    cfg.ensure_dirs()
    coll = _InMemoryColl(support_update=support_update)
    client = _InMemoryClient(coll)
    store = VectorStore(persist_directory=cfg.chroma_dir, backend=encoder)
    store.client = client
    store.collection = coll
    return cfg, store, coll, client


class TestContentSha256AndMetadataSingleSource:
    """A1: 校验 content_sha256 归一化与全写入口单一真源。"""

    def test_sha256_normalizes_line_endings_and_detects_edits(self):
        h_lf = compute_note_content_sha256("Title", "line1\nline2")
        h_crlf = compute_note_content_sha256("Title", "line1\r\nline2")
        h_cr = compute_note_content_sha256("Title", "line1\rline2")
        assert h_lf == h_crlf == h_cr
        assert len(h_lf) == 64
        assert h_lf != compute_note_content_sha256("Title2", "line1\nline2")
        assert h_lf != compute_note_content_sha256("Title", "line1\nline3")

    def test_single_upsert_and_import_write_identical_metadata_sha256(self, tmp_path: Path):
        enc = _CountingEncoder()
        _, store, coll, _ = _make_memory_store(tmp_path, enc)
        note_a = _make_note("n1", "Alpha", "Body A\r\nLine 2", tags=["t1", "t2"])
        note_b = _make_note("n2", "Alpha", "Body A\nLine 2", tags=["t1", "t2"])
        expected_sha = compute_note_content_sha256("Alpha", "Body A\nLine 2")

        assert store.add_note(note_a) is True
        res = store.upsert_notes_batch([note_b], batch_size=4)
        assert res.succeeded_ids == ["n2"]
        assert coll.rows["n1"]["meta"][CONTENT_SHA256_KEY] == expected_sha
        assert coll.rows["n2"]["meta"][CONTENT_SHA256_KEY] == expected_sha
        assert _build_note_metadata(note_a)[CONTENT_SHA256_KEY] == expected_sha

        # 验证 performance.bulk_import_notes 也通过同一单一真源写入 content_sha256
        from jfox.performance import bulk_import_notes

        note_c = _make_note("n3", "Alpha", "Body A\nLine 2", tags=["t1"])
        fake_bm25 = MagicMock()
        fake_bm25.add_documents_batch.return_value = 1
        with (
            patch("jfox.embedding_backend.get_backend", return_value=enc),
            patch("jfox.vector_store.get_vector_store", return_value=store),
            patch("jfox.bm25_index.get_bm25_index", return_value=fake_bm25),
            patch("jfox.note.create_note", return_value=note_c),
            patch("jfox.performance._atomic_write"),
        ):
            res_import = bulk_import_notes(
                [{"title": "Alpha", "content": "Body A\nLine 2", "tags": ["t1"]}],
                note_type="permanent",
                batch_size=4,
                show_progress=False,
            )
        assert res_import["imported"] == 1
        assert res_import["failed"] == 0
        assert coll.rows["n3"]["meta"][CONTENT_SHA256_KEY] == expected_sha

    def test_get_all_metadatas_and_peek_dimension_strict_guards(self, tmp_path: Path):
        enc = _CountingEncoder(dimension=4)
        _, store, coll, _ = _make_memory_store(tmp_path, enc)

        # 空集合
        assert store.get_all_metadatas(strict=True) == {}
        assert store.peek_dimension(strict=True) is None

        # 正常行 + None metadata 规整
        coll.rows["a"] = {"doc": "d", "emb": [1.0, 0.0, 0.0, 0.0], "meta": {"title": "A"}}
        assert store.peek_dimension(strict=True) == 4
        metas = store.get_all_metadatas(strict=True)
        assert metas == {"a": {"title": "A"}}

        # 逐行 None metadata 容错规整为空 dict
        store.collection = types.SimpleNamespace(
            get=lambda include=None: {"ids": ["a", "b"], "metadatas": [{"title": "A"}, None]},
            peek=lambda limit=1: {"ids": ["a"], "embeddings": np.ones((1, 4), dtype=np.float32)},
        )
        assert store.get_all_metadatas(strict=True) == {"a": {"title": "A"}, "b": {}}
        assert store.peek_dimension(strict=True) == 4

        # 长度失配或非 dict 返回必须抛 VectorStoreReadError
        store.collection = types.SimpleNamespace(
            get=lambda include=None: {"ids": ["a", "b"], "metadatas": [{"title": "A"}]},
            peek=lambda limit=1: {"ids": ["a"], "embeddings": []},
        )
        with pytest.raises(VectorStoreReadError):
            store.get_all_metadatas(strict=True)
        with pytest.raises(VectorStoreReadError):
            store.peek_dimension(strict=True)

        # 无 peek 方法时 strict=True 抛错
        store.collection = types.SimpleNamespace(
            get=lambda include=None: {"ids": [], "metadatas": []}
        )
        with pytest.raises(VectorStoreReadError):
            store.peek_dimension(strict=True)

    def test_update_notes_metadata_helper_handles_success_and_missing_update(self, tmp_path: Path):
        enc = _CountingEncoder()
        _, store, coll, _ = _make_memory_store(tmp_path, enc)
        note = _make_note("n1", "T", "Body", tags=["old"])
        assert store.add_note(note) is True
        enc.reset_counts()

        updated_note = _make_note("n1", "T", "Body", tags=["new1", "new2"])
        assert store.update_notes_metadata_batch([updated_note], batch_size=2) is True
        assert enc.total_encoded_notes == 0
        assert coll.rows["n1"]["meta"]["tags"] == "new1,new2"

        # 集合不支持 update 时返回 False
        store.collection = types.SimpleNamespace()
        assert store.update_notes_metadata_batch([updated_note], batch_size=2) is False


class TestDecideRebuildModeMatrix:
    """A2: decide_rebuild_mode 全状态 fail-closed 决策矩阵。"""

    @staticmethod
    def _state() -> Dict[str, Any]:
        return {
            "last_rebuild": "2026-12-31T00:00:00",
            "semantic": True,
            "notes": 5,
            "embedding_model": "BAAI/bge-m3",
            "adapter_fingerprint": "fp_bge_m3_0001",
            "embedding_dimension": 1024,
        }

    @staticmethod
    def _runtime(**overrides: Any) -> RuntimeModelIdentity:
        base: Dict[str, Any] = {
            "model": "BAAI/bge-m3",
            "adapter_fingerprint": "fp_bge_m3_0001",
            "dimension": 1024,
            "source": "daemon",
        }
        base.update(overrides)
        return RuntimeModelIdentity(**base)

    def test_decide_consistent_and_complete_allows_incremental(self):
        dec = decide_rebuild_mode(
            self._state(),
            self._runtime(),
            force=False,
            collection_readable=True,
            existing_count=5,
            observed_dimension=1024,
        )
        assert dec.mode == "incremental"
        assert dec.reasons == ()

    def test_decide_force_returns_full_with_force_and_mismatch_reasons(self):
        dec_same = decide_rebuild_mode(
            self._state(),
            self._runtime(),
            force=True,
            existing_count=5,
            observed_dimension=1024,
        )
        assert dec_same.mode == "full"
        assert dec_same.reasons == ("force",)

        dec_diff = decide_rebuild_mode(
            self._state(),
            self._runtime(model="Qwen/Qwen3-Embedding-0.6B", adapter_fingerprint="fp_other"),
            force=True,
            existing_count=5,
            observed_dimension=1024,
        )
        assert dec_diff.mode == "full"
        assert dec_diff.reasons[0] == "force"
        assert "model_mismatch" in dec_diff.reasons

    def test_decide_unreadable_and_empty_collection_return_full(self):
        dec_bad = decide_rebuild_mode(
            self._state(), self._runtime(), collection_readable=False, existing_count=None
        )
        assert dec_bad.mode == "full"
        assert dec_bad.reasons == ("collection_unreadable",)

        dec_empty = decide_rebuild_mode(
            self._state(), self._runtime(), collection_readable=True, existing_count=0
        )
        assert dec_empty.mode == "full"
        assert dec_empty.reasons == ("empty_collection",)

    def test_decide_mismatch_legacy_and_unknown_return_full(self):
        dec_model = decide_rebuild_mode(
            self._state(),
            self._runtime(model="Qwen/Qwen3-Embedding-0.6B", adapter_fingerprint="fp_qwen"),
            existing_count=5,
            observed_dimension=1024,
        )
        assert dec_model.mode == "full"
        assert "model_mismatch" in dec_model.reasons

        dec_dim = decide_rebuild_mode(
            self._state(),
            self._runtime(dimension=512),
            existing_count=5,
            observed_dimension=1024,
        )
        assert dec_dim.mode == "full"
        assert "dimension_mismatch" in dec_dim.reasons

        dec_legacy = decide_rebuild_mode(
            {"last_rebuild": "2026-01-01T00:00:00", "semantic": True, "notes": 5},
            self._runtime(),
            existing_count=5,
            observed_dimension=1024,
        )
        assert dec_legacy.mode == "full"
        assert dec_legacy.reasons == ("legacy_unknown",)

        dec_unknown = decide_rebuild_mode(
            self._state(),
            RuntimeModelIdentity(source="unknown"),
            existing_count=5,
            observed_dimension=1024,
        )
        assert dec_unknown.mode == "full"
        assert dec_unknown.reasons == ("runtime_unknown",)

    def test_decide_incomplete_runtime_fails_closed_to_full(self):
        # 存量有 adapter_fingerprint，但运行态缺 adapter_fingerprint（如旧版 daemon / fallback 模型）
        dec_no_fp = decide_rebuild_mode(
            self._state(),
            self._runtime(adapter_fingerprint=None),
            existing_count=5,
            observed_dimension=1024,
        )
        assert dec_no_fp.mode == "full"
        assert dec_no_fp.reasons == ("runtime_incomplete",)

        # 运行态缺 dimension
        dec_no_dim = decide_rebuild_mode(
            self._state(),
            self._runtime(dimension=None),
            existing_count=5,
            observed_dimension=1024,
        )
        assert dec_no_dim.mode == "full"
        assert dec_no_dim.reasons == ("runtime_incomplete",)

        # 集合缺 observed_dimension
        dec_no_obs = decide_rebuild_mode(
            self._state(),
            self._runtime(),
            existing_count=5,
            observed_dimension=None,
        )
        assert dec_no_obs.mode == "full"
        assert dec_no_obs.reasons == ("runtime_incomplete",)


class TestPlanIncrementalRebuild:
    """A2: plan_incremental_rebuild 纯函数差集分类。"""

    def test_plan_classifies_all_buckets_and_honors_allow_deletions(self):
        n_same = _make_note("same", "S", "Body S", tags=["a"])
        n_meta = _make_note("meta", "M", "Body M", tags=["new-tag"])
        n_edit = _make_note("edit", "E", "Updated body", tags=["a"])
        n_nohash = _make_note("nohash", "L", "Legacy body")
        n_new = _make_note("new", "N", "New body")

        existing = {
            "same": _build_note_metadata(n_same),
            "meta": {
                **_build_note_metadata(n_meta),
                "tags": "old-tag",  # 哈希相同但标签漂移
            },
            "edit": {
                **_build_note_metadata(n_edit),
                CONTENT_SHA256_KEY: compute_note_content_sha256("E", "Old body"),
            },
            "nohash": {"title": "L", "type": "permanent", "filepath": "/tmp/nohash.md", "tags": ""},
            "orphan": {"title": "O", "type": "permanent", CONTENT_SHA256_KEY: "0" * 64},
        }

        plan = plan_incremental_rebuild(
            [n_same, n_meta, n_edit, n_nohash, n_new], existing, allow_deletions=True
        )
        assert [n.id for n in plan.to_index] == ["edit", "nohash", "new"]
        assert plan.reused_ids == ["same", "meta"]
        assert [n.id for n in plan.metadata_only_updates] == ["meta"]
        assert plan.to_remove == ["orphan"]

        # #622 allow_deletions=False 时不删除孤儿
        plan_no_del = plan_incremental_rebuild(
            [n_same, n_meta, n_edit, n_nohash, n_new], existing, allow_deletions=False
        )
        assert plan_no_del.to_remove == []

    def test_plan_dedupes_duplicate_disk_ids_keeping_last(self):
        n1_old = _make_note("dup", "Old", "Old body")
        n1_new = _make_note("dup", "New", "New body")
        existing = {"dup": _build_note_metadata(n1_new)}
        plan = plan_incremental_rebuild([n1_old, n1_new], existing)
        assert plan.to_index == []
        assert plan.reused_ids == ["dup"]


class TestIncrementalRebuildEndToEnd:
    """A3: 端到端增量跳过、单篇修改/删除、元数据同步与 #622 保护。"""

    def test_incremental_first_backfill_then_second_zero_encode_calls(self, tmp_path: Path):
        enc = _CountingEncoder(dimension=4)
        cfg, store, coll, client = _make_memory_store(tmp_path, enc)
        _write_note_file(cfg.notes_dir, "n1", "Note One", "Content one")
        _write_note_file(cfg.notes_dir, "n2", "Note Two", "Content two")

        indexer = Indexer(cfg, store)

        # 第一次：空集合 -> 回退 full，写入 content_sha256 与初始模型指纹
        r1 = indexer.rebuild_index(force=False, batch_size=2)
        assert r1.mode == "full"
        assert r1.fallback_reasons == ["empty_collection"]
        assert r1.indexed == 2
        assert r1.reused == 0
        assert r1.removed == 0
        assert client.reset_count == 1
        assert enc.total_encoded_notes == 2
        assert CONTENT_SHA256_KEY in coll.rows["n1"]["meta"]

        # 第二次无改动 -> incremental，零编码调用、零 reset
        enc.reset_counts()
        progress_events: List[tuple[int, int]] = []
        r2 = indexer.rebuild_index(
            force=False,
            progress_callback=lambda cur, tot: progress_events.append((cur, tot)),
            batch_size=2,
        )
        assert r2.mode == "incremental"
        assert r2.fallback_reasons == []
        assert r2.indexed == 0
        assert r2.reused == 2
        assert r2.removed == 0
        assert client.reset_count == 1
        assert enc.total_encoded_notes == 0
        assert progress_events == [(2, 2)]

    def test_incremental_edit_single_note_and_delete_orphan(self, tmp_path: Path):
        enc = _CountingEncoder(dimension=4)
        cfg, store, coll, client = _make_memory_store(tmp_path, enc)
        p1 = _write_note_file(cfg.notes_dir, "n1", "Note One", "Original 1")
        p2 = _write_note_file(cfg.notes_dir, "n2", "Note Two", "Original 2")
        _write_note_file(cfg.notes_dir, "n3", "Note Three", "Original 3")

        indexer = Indexer(cfg, store)
        r1 = indexer.rebuild_index(force=False, batch_size=2)
        assert r1.indexed == 3
        enc.reset_counts()

        # 仅修改 n1 正文
        p1.write_text(
            "---\nid: 'n1'\ntitle: 'Note One'\ntype: permanent\ntags: []\n---\n\nEdited 1\n",
            encoding="utf-8",
        )
        r2 = indexer.rebuild_index(force=False, batch_size=2)
        assert r2.mode == "incremental"
        assert r2.indexed == 1
        assert r2.reused == 2
        assert r2.removed == 0
        assert enc.total_encoded_notes == 1
        assert client.reset_count == 1

        # 仅删除 n2 文件 -> 零编码删除孤儿
        enc.reset_counts()
        p2.unlink()
        r3 = indexer.rebuild_index(force=False, batch_size=2)
        assert r3.mode == "incremental"
        assert r3.indexed == 0
        assert r3.reused == 2
        assert r3.removed == 1
        assert enc.total_encoded_notes == 0
        assert "n2" not in coll.rows

    def test_incremental_metadata_drift_updates_without_encode_and_falls_back_on_error(
        self, tmp_path: Path
    ):
        enc = _CountingEncoder(dimension=4)
        cfg, store, coll, _ = _make_memory_store(tmp_path, enc, support_update=True)
        p1 = _write_note_file(cfg.notes_dir, "n1", "Note One", "Same body", tags=["alpha"])
        indexer = Indexer(cfg, store)
        indexer.rebuild_index(force=False)
        enc.reset_counts()

        # 仅改 tags，不动标题和正文 -> 走 collection.update，0 编码
        p1.write_text(
            "---\nid: 'n1'\ntitle: 'Note One'\ntype: permanent\ntags: [beta, gamma]\n---\n\nSame body\n",
            encoding="utf-8",
        )
        r2 = indexer.rebuild_index(force=False)
        assert r2.mode == "incremental"
        assert r2.indexed == 0
        assert r2.reused == 1
        assert r2.metadata_updated == 1
        assert enc.total_encoded_notes == 0
        assert coll.update_calls == 1
        assert coll.rows["n1"]["meta"]["tags"] == "beta,gamma"

        # 当 collection.update 失败时，自动回退重算写入并从 reused 扣减
        coll._support_update = False
        p1.write_text(
            "---\nid: 'n1'\ntitle: 'Note One'\ntype: permanent\ntags: [delta]\n---\n\nSame body\n",
            encoding="utf-8",
        )
        r3 = indexer.rebuild_index(force=False)
        assert r3.mode == "incremental"
        assert r3.indexed == 1
        assert r3.reused == 0
        assert r3.metadata_updated == 0
        assert enc.total_encoded_notes == 1
        assert coll.rows["n1"]["meta"]["tags"] == "delta"

    def test_incremental_legacy_rows_without_sha256_backfill_then_reuse(self, tmp_path: Path):
        enc = _CountingEncoder(dimension=4)
        cfg, store, coll, _ = _make_memory_store(tmp_path, enc)
        _write_note_file(cfg.notes_dir, "n1", "Note One", "Body 1")
        _write_note_file(cfg.notes_dir, "n2", "Note Two", "Body 2")

        # 模拟已有 #718 指纹、但 ChromaDB 存量行缺少 content_sha256
        save_index_state(
            {
                "last_rebuild": "2026-12-28T00:00:00",
                "semantic": True,
                "notes": 2,
                "embedding_model": "BAAI/bge-m3",
                "adapter_fingerprint": "fp_bge_m3_0001",
                "embedding_dimension": 4,
            },
            cfg,
        )
        coll.rows["n1"] = {"doc": "d1", "emb": [1.0, 0.0, 0.0, 0.0], "meta": {"title": "Note One"}}
        coll.rows["n2"] = {"doc": "d2", "emb": [0.0, 1.0, 0.0, 0.0], "meta": {"title": "Note Two"}}

        indexer = Indexer(cfg, store)
        r1 = indexer.rebuild_index(force=False)
        assert r1.mode == "incremental"
        assert r1.indexed == 2
        assert r1.reused == 0
        assert enc.total_encoded_notes == 2
        assert CONTENT_SHA256_KEY in coll.rows["n1"]["meta"]

        enc.reset_counts()
        r2 = indexer.rebuild_index(force=False)
        assert r2.mode == "incremental"
        assert r2.indexed == 0
        assert r2.reused == 2
        assert enc.total_encoded_notes == 0

    def test_incremental_unreadable_file_suppresses_orphan_deletion(self, tmp_path: Path):
        enc = _CountingEncoder(dimension=4)
        cfg, store, coll, _ = _make_memory_store(tmp_path, enc)
        _write_note_file(cfg.notes_dir, "n1", "Note One", "Body 1")
        p2 = _write_note_file(cfg.notes_dir, "n2", "Note Two", "Body 2")

        indexer = Indexer(cfg, store)
        indexer.rebuild_index(force=False)
        enc.reset_counts()

        # 把 n2 改为损坏 YAML（读不到 != 已删除），绝不可误删 n2 既有向量
        p2.write_text("---\ninvalid: [yaml\n---\n", encoding="utf-8")
        r2 = indexer.rebuild_index(force=False)
        assert r2.mode == "incremental"
        assert r2.reused == 1
        assert r2.removed == 0
        assert r2.indexed == 0
        assert "n2" in coll.rows
        assert enc.total_encoded_notes == 0

    def test_incremental_real_tmp_chromadb_two_runs(self, tmp_path: Path):
        """使用真实临时目录 ChromaDB 实测首次回填与二次零编码跳过。"""
        enc = _CountingEncoder(dimension=4)
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        _write_note_file(cfg.notes_dir, "real1", "Chroma One", "Alpha body")
        _write_note_file(cfg.notes_dir, "real2", "Chroma Two", "Beta body")

        store = VectorStore(persist_directory=cfg.chroma_dir, backend=enc)
        try:
            indexer = Indexer(cfg, store)
            r1 = indexer.rebuild_index(force=False, batch_size=2)
            assert r1.mode == "full"
            assert r1.indexed == 2
            assert enc.total_encoded_notes == 2

            enc.reset_counts()
            r2 = indexer.rebuild_index(force=False, batch_size=2)
            assert r2.mode == "incremental"
            assert r2.indexed == 0
            assert r2.reused == 2
            assert r2.removed == 0
            assert enc.total_encoded_notes == 0
        finally:
            store.close()


class TestFallbackForceAndCliContract:
    """A4: --force、模型/维度切换、集合损坏、reset 失败与 CLI / index_state 契约。"""

    def test_force_and_model_switch_fallback_to_full_reset(self, tmp_path: Path):
        enc_v1 = _CountingEncoder(
            model_name="BAAI/bge-m3", adapter_fingerprint="fp_v1", dimension=4
        )
        cfg, store, _, client = _make_memory_store(tmp_path, enc_v1)
        _write_note_file(cfg.notes_dir, "n1", "Note One", "Body 1")
        _write_note_file(cfg.notes_dir, "n2", "Note Two", "Body 2")

        indexer = Indexer(cfg, store)
        indexer.rebuild_index(force=False)
        assert client.reset_count == 1

        # 显式 --force 必须清库全量重算
        enc_v1.reset_counts()
        r_force = indexer.rebuild_index(force=True)
        assert r_force.mode == "full"
        assert r_force.fallback_reasons == ["force"]
        assert r_force.indexed == 2
        assert r_force.reused == 0
        assert client.reset_count == 2
        assert enc_v1.total_encoded_notes == 2

        # 切换同维度不同模型 -> 自动回退 full 并清空重算
        enc_v2 = _CountingEncoder(
            model_name="Qwen/Qwen3-Embedding-0.6B", adapter_fingerprint="fp_v2", dimension=4
        )
        store._backend = enc_v2
        r_switch = indexer.rebuild_index(force=False)
        assert r_switch.mode == "full"
        assert "model_mismatch" in r_switch.fallback_reasons
        assert r_switch.indexed == 2
        assert client.reset_count == 3
        assert enc_v2.total_encoded_notes == 2

    def test_fallback_on_corrupt_collection_and_reset_false_abort(self, tmp_path: Path):
        enc = _CountingEncoder(dimension=4)
        cfg, store, _, client = _make_memory_store(tmp_path, enc)
        _write_note_file(cfg.notes_dir, "n1", "Note One", "Body 1")

        indexer = Indexer(cfg, store)
        indexer.rebuild_index(force=False)
        enc.reset_counts()

        # 模拟 collection 读取损坏 -> fail-closed 回退全量
        with patch.object(
            store, "get_all_metadatas", side_effect=VectorStoreReadError("corrupt sqlite")
        ):
            r_corrupt = indexer.rebuild_index(force=False)
        assert r_corrupt.mode == "full"
        assert r_corrupt.fallback_reasons == ["collection_unreadable"]
        assert r_corrupt.indexed == 1
        assert client.reset_count == 2

        # 模拟 reset_collection() 显式返回 False -> 立即中止，绝不继续写入
        enc.reset_counts()
        with patch.object(store, "reset_collection", return_value=False):
            r_abort = indexer.rebuild_index(force=True)
        assert r_abort.mode == "full"
        assert r_abort.reset_performed is False
        assert r_abort.aborted_reason == "reset_collection failed"
        assert r_abort.indexed == 0
        assert enc.total_encoded_notes == 0

    def test_cli_rebuild_json_force_index_state_and_unavailable(self, tmp_path: Path, monkeypatch):
        from jfox.cli import app

        enc = _CountingEncoder(dimension=4)
        cfg, store, coll, client = _make_memory_store(tmp_path, enc)
        p1 = _write_note_file(cfg.notes_dir, "n1", "Note One", "Body 1")
        p2 = _write_note_file(cfg.notes_dir, "n2", "Note Two", "Body 2")

        fake_bm25 = MagicMock()
        fake_bm25.rebuild_from_notes.return_value = True

        monkeypatch.setattr("jfox.cli.config", cfg)
        runner = CliRunner()

        def _invoke(args: List[str], *, avail: bool = True) -> dict:
            with (
                patch("jfox.config.use_kb", side_effect=lambda _kb: _NullCtx()),
                patch("jfox.cli._guard_writable_cli"),
                patch("jfox.embedding_backend.is_embedding_service_available", return_value=avail),
                patch("jfox.embedding_backend.get_backend", return_value=enc),
                patch("jfox.vector_store.get_vector_store", return_value=store),
                patch("jfox.bm25_index.get_bm25_index", return_value=fake_bm25),
                patch("jfox.note.list_notes", side_effect=lambda **_kw: _load_all_disk(cfg)),
            ):
                res = runner.invoke(app, args)
            assert res.exit_code == 0, res.output
            return json.loads(res.output)

        # 1. 首次 rebuild -> full，写入指纹与 content_sha256
        out1 = _invoke(["index", "rebuild", "--json"])
        assert out1["success"] is True
        assert out1["mode"] == "full"
        assert out1["indexed"] == 2
        assert out1["reused"] == 0
        assert out1["removed"] == 0
        st1 = load_index_state(cfg)
        assert st1 is not None
        assert st1["semantic"] is True
        assert st1["embedding_model"] == "BAAI/bge-m3"
        assert st1["adapter_fingerprint"] == "fp_bge_m3_0001"
        assert st1["embedding_dimension"] == 4

        # 2. 二次无改动 rebuild -> incremental，零编码且指纹完好保留
        enc.reset_counts()
        out2 = _invoke(["index", "rebuild", "--json"])
        assert out2["mode"] == "incremental"
        assert out2["fallback_reasons"] == []
        assert out2["indexed"] == 0
        assert out2["reused"] == 2
        assert out2["removed"] == 0
        assert enc.total_encoded_notes == 0
        st2 = load_index_state(cfg)
        assert st2 is not None
        assert st2["semantic"] is True
        assert st2["embedding_model"] == "BAAI/bge-m3"
        assert st2["adapter_fingerprint"] == "fp_bge_m3_0001"
        assert st2["embedding_dimension"] == 4

        # 3. 第三次依然是 incremental（验证指纹未被第二次清空）
        out3 = _invoke(["index", "rebuild", "--json"])
        assert out3["mode"] == "incremental"
        assert out3["reused"] == 2
        assert enc.total_encoded_notes == 0

        # 4. --force 触发全量重置
        out4 = _invoke(["index", "rebuild", "--force", "--json"])
        assert out4["mode"] == "full"
        assert out4["fallback_reasons"] == ["force"]
        assert out4["indexed"] == 2
        assert out4["reused"] == 0
        assert enc.total_encoded_notes == 2

        # 5. 语义服务不可用（#519）-> 即使传 --force 也跳过且不清空向量库
        enc.reset_counts()
        resets_before = client.reset_count
        out5 = _invoke(["index", "rebuild", "--force", "--json"], avail=False)
        assert out5["mode"] == "skipped"
        assert out5["semantic_skipped"] is True
        assert out5["indexed"] == 0
        assert out5["reused"] == 0
        assert out5["removed"] == 0
        assert client.reset_count == resets_before
        assert len(coll.rows) == 2

        # 6. 全删所有磁盘笔记 -> incremental 清理全部孤儿且保留状态合法
        p1.unlink()
        p2.unlink()
        out6 = _invoke(["index", "rebuild", "--json"])
        assert out6["mode"] == "incremental"
        assert out6["indexed"] == 0
        assert out6["reused"] == 0
        assert out6["removed"] == 2
        assert len(coll.rows) == 0
        st6 = load_index_state(cfg)
        assert st6 is not None
        assert st6["semantic"] is True
        assert st6["notes"] == 0

    def test_cli_incremental_failure_preserves_fingerprint_and_clears_ready_flag(
        self, tmp_path: Path, monkeypatch, capsys
    ):
        from jfox.cli import _index_impl

        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        save_index_state(
            {
                "last_rebuild": "2026-12-30T00:00:00",
                "semantic": True,
                "notes": 2,
                "embedding_model": "BAAI/bge-m3",
                "adapter_fingerprint": "fp_bge_m3_0001",
                "embedding_dimension": 1024,
            },
            cfg,
        )
        fake_indexer = types.SimpleNamespace(
            rebuild_index=lambda force=False, quiet=False: RebuildReport(
                mode="incremental",
                indexed=0,
                reused=1,
                removed=0,
                failed=1,
                reset_performed=False,
            )
        )
        fake_bm25 = types.SimpleNamespace(rebuild_from_notes=lambda _notes: True)

        monkeypatch.setattr("jfox.cli.config", cfg)
        with (
            patch("jfox.cli._guard_writable_cli"),
            patch("jfox.embedding_backend.is_embedding_service_available", return_value=True),
            patch("jfox.vector_store.get_vector_store", return_value=MagicMock()),
            patch("jfox.indexer.Indexer", return_value=fake_indexer),
            patch("jfox.bm25_index.get_bm25_index", return_value=fake_bm25),
            patch("jfox.note.list_notes", return_value=[_make_note("n1"), _make_note("n2")]),
        ):
            _index_impl("rebuild", "json")

        capsys.readouterr()
        st = load_index_state(cfg)
        assert st is not None
        assert st["semantic"] is False
        assert st["embedding_model"] == "BAAI/bge-m3"
        assert st["adapter_fingerprint"] == "fp_bge_m3_0001"
        assert st["embedding_dimension"] == 1024

    def test_resolve_runtime_identity_auto_local_without_loading_weights(self, tmp_path: Path):
        from jfox.embedding_backend import EmbeddingBackend

        backend = EmbeddingBackend(model_name="auto", device="cpu", use_daemon=False)
        store = VectorStore(persist_directory=tmp_path / "chroma", backend=backend)

        with patch.object(backend, "load", side_effect=AssertionError("must not load weights")):
            rt = _resolve_rebuild_runtime_identity(store)

        assert rt.model == "BAAI/bge-small-zh-v1.5"
        assert rt.dimension == 512
        assert rt.adapter_fingerprint is not None
        assert rt.source == "config"


class _NullCtx:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


def _load_all_disk(cfg: ZKConfig) -> List[Note]:
    from jfox.note import NoteManager

    notes: List[Note] = []
    if not cfg.notes_dir.exists():
        return notes
    for path in sorted(cfg.notes_dir.rglob("*.md")):
        n = NoteManager.load_note(path)
        if n is not None:
            notes.append(n)
    return notes
