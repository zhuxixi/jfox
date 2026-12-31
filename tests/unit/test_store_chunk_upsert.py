"""#691 批量编码与批量 upsert 单元测试。

文件名与所有测试标识符均避开 tests/conftest.py 自动标记关键词，确保 Fast CI 完整选中。
"""

import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import patch

import numpy as np
import pytest

from jfox.bm25_index import BM25Index
from jfox.config import ZKConfig
from jfox.embedding_backend import EmbedDependencyMissingError, format_embed_hint
from jfox.index_state import load_index_state, save_index_state
from jfox.indexer import Indexer, RepairPlan, execute_repair
from jfox.models import Note, NoteType
from jfox.vector_store import (
    BatchWriteResult,
    VectorStore,
    _chunk_items,
    _dedupe_batch_notes,
    _normalize_batch_embeddings,
)


def _make_note(
    note_id: str,
    title: str = "Title",
    content: str = "Body text",
    *,
    tags: List[str] | None = None,
) -> Note:
    now = datetime(2026, 12, 31, 8, 0, 0)
    return Note(
        id=note_id,
        title=title,
        content=content,
        type=NoteType.PERMANENT,
        created=now,
        updated=now,
        tags=list(tags or ["tag1"]),
    )


class _StubGroupBackend:
    """支持批量与单条文档编码的内存后端桩。"""

    def __init__(
        self,
        dim: int = 8,
        *,
        model_name: str = "BAAI/bge-m3",
        adapter_fingerprint: str = "fp11112222333344",
        fail_doc_substring: str | None = None,
    ):
        self.dim = dim
        self.model_name = model_name
        self.adapter_fingerprint = adapter_fingerprint
        self.dimension = dim
        self._resolved_dim = dim
        self.model = object()
        self.fail_doc_substring = fail_doc_substring
        self.group_calls: List[List[str]] = []
        self.single_calls: List[str] = []

    def encode_documents(
        self,
        texts: List[str],
        batch_size: int = 32,
        *,
        titles=None,
        contents=None,
        daemon_only: bool = False,
    ) -> np.ndarray:
        self.group_calls.append(list(texts))
        if self.fail_doc_substring and any(self.fail_doc_substring in t for t in texts):
            raise RuntimeError(f"corrupted doc in group: {self.fail_doc_substring}")
        return np.ones((len(texts), self.dim), dtype=np.float32) * 0.25

    def encode_document(
        self,
        text: str,
        *,
        title=None,
        content=None,
        daemon_only: bool = False,
    ) -> np.ndarray:
        self.single_calls.append(text)
        if self.fail_doc_substring and self.fail_doc_substring in text:
            raise RuntimeError(f"corrupted single doc: {self.fail_doc_substring}")
        return np.ones(self.dim, dtype=np.float32) * 0.25


class _NoUpsertCollection:
    """仅实现 add/delete/count 的轻量集合替身（用于验证无 upsert 时的 skip_delete 分支）。"""

    def __init__(self):
        self.rows: dict[str, dict[str, Any]] = {}
        self.delete_calls: List[List[str]] = []
        self.add_calls: List[List[str]] = []

    def count(self) -> int:
        return len(self.rows)

    def delete(self, ids: List[str]) -> None:
        self.delete_calls.append(list(ids))
        for nid in ids:
            self.rows.pop(nid, None)

    def add(self, ids, documents, embeddings, metadatas) -> None:
        self.add_calls.append(list(ids))
        for nid, doc, emb, meta in zip(ids, documents, embeddings, metadatas):
            self.rows[nid] = {"doc": doc, "emb": emb, "meta": meta}


class TestChunkHelpers:
    """纯函数边界测试（无 I/O）。"""

    def test_chunk_items_splits_and_validates_size(self):
        assert _chunk_items([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]
        assert _chunk_items([], 4) == []
        with pytest.raises(ValueError, match="at least 1"):
            _chunk_items([1], 0)
        with pytest.raises(ValueError, match="at least 1"):
            _chunk_items([1], -3)
        with pytest.raises(ValueError, match="at least 1"):
            _chunk_items([1], True)  # type: ignore[arg-type]

    def test_dedupe_notes_keeps_last_in_order(self):
        n1 = _make_note("a", title="old-a")
        n2 = _make_note("b", title="only-b")
        n3 = _make_note("a", title="new-a")
        deduped = _dedupe_batch_notes([n1, n2, n3])
        assert [(n.id, n.title) for n in deduped] == [("b", "only-b"), ("a", "new-a")]

    def test_normalize_rows_handles_ndarray_and_lists_and_rejects_bad_shape(self):
        arr = np.zeros((2, 4), dtype=np.float32)
        assert _normalize_batch_embeddings(arr, 2) == [[0.0] * 4, [0.0] * 4]
        assert _normalize_batch_embeddings([[1.0, 2.0], np.array([3.0, 4.0])], 2) == [
            [1.0, 2.0],
            [3.0, 4.0],
        ]
        with pytest.raises(ValueError):
            _normalize_batch_embeddings(np.zeros((4,), dtype=np.float32), 1)
        with pytest.raises(ValueError):
            _normalize_batch_embeddings([[1.0, 2.0], [3.0]], 2)
        with pytest.raises(ValueError):
            _normalize_batch_embeddings([[1.0]], 2)


class TestStoreUpsertLots:
    """VectorStore 正常批量 upsert 与返回值契约测试。"""

    def test_empty_list_is_noop_without_init(self, tmp_path: Path):
        store = VectorStore(persist_directory=tmp_path / "chroma")
        res = store.upsert_notes_batch([])
        assert res == BatchWriteResult()
        assert store.add_notes_batch([]) == 0
        assert store.client is None
        assert store.collection is None

    def test_invalid_size_raises_value_error(self, tmp_path: Path):
        store = VectorStore(persist_directory=tmp_path / "chroma")
        with pytest.raises(ValueError, match="at least 1"):
            store.upsert_notes_batch([], batch_size=0)
        with pytest.raises(ValueError, match="at least 1"):
            store.add_notes_batch([], batch_size=-1)

    def test_upsert_ok_real_chroma_and_returns_int_count(self, tmp_path: Path):
        backend = _StubGroupBackend(dim=8)
        notes = [_make_note(f"n{i}", title=f"T{i}", content=f"C{i}") for i in range(5)]
        progress_events: list[tuple[int, int]] = []

        with VectorStore(persist_directory=tmp_path / "chroma", backend=backend) as store:
            count = store.add_notes_batch(
                notes,
                batch_size=2,
                skip_delete=True,
                on_batch_done=lambda cur, tot: progress_events.append((cur, tot)),
            )
            assert isinstance(count, int) and not isinstance(count, bool)
            assert count == 5
            assert sorted(store.get_all_ids(strict=True)) == [f"n{i}" for i in range(5)]
            assert [len(c) for c in backend.group_calls] == [2, 2, 1]
            assert backend.single_calls == []
            assert progress_events == [(2, 5), (4, 5), (5, 5)]

    def test_upsert_ok_replaces_existing_without_delete(self, tmp_path: Path):
        backend = _StubGroupBackend(dim=8)
        n1_old = _make_note("n1", title="Old", content="Old body")
        n1_new = _make_note("n1", title="New", content="New body")
        n2 = _make_note("n2", title="Two", content="Body two")

        with VectorStore(persist_directory=tmp_path / "chroma", backend=backend) as store:
            assert store.add_notes_batch([n1_old], batch_size=2) == 1
            res = store.upsert_notes_batch([n1_new, n2], batch_size=2, skip_delete=False)
            assert res.succeeded_ids == ["n1", "n2"]
            assert res.failed == []
            got = store.collection.get(ids=["n1"], include=["documents", "metadatas"])
            assert got["documents"] == ["New\nNew body"]
            assert got["metadatas"][0]["title"] == "New"

    def test_upsert_ok_dedupes_duplicate_ids_within_chunk(self, tmp_path: Path):
        backend = _StubGroupBackend(dim=8)
        n_first = _make_note("dup", title="First", content="old")
        n_second = _make_note("dup", title="Second", content="new")
        n_other = _make_note("ok", title="Other", content="body")

        with VectorStore(persist_directory=tmp_path / "chroma", backend=backend) as store:
            res = store.upsert_notes_batch([n_first, n_other, n_second], batch_size=4)
            assert res.succeeded_ids == ["ok", "dup"]
            assert res.failed == []
            got = store.collection.get(ids=["dup"], include=["documents"])
            assert got["documents"] == ["Second\nnew"]

    def test_upsert_ok_custom_collection_without_upsert_honors_skip_delete(self, tmp_path: Path):
        backend = _StubGroupBackend(dim=4)
        col = _NoUpsertCollection()
        store = VectorStore(persist_directory=tmp_path / "chroma", backend=backend)
        store.collection = col

        res_skip = store.upsert_notes_batch([_make_note("a")], batch_size=2, skip_delete=True)
        assert res_skip.succeeded_ids == ["a"]
        assert col.delete_calls == []
        assert col.add_calls == [["a"]]

        res_replace = store.upsert_notes_batch(
            [_make_note("a", title="Updated")], batch_size=2, skip_delete=False
        )
        assert res_replace.succeeded_ids == ["a"]
        assert col.delete_calls == [["a"]]
        assert col.rows["a"]["meta"]["title"] == "Updated"

    def test_upsert_ok_records_initial_fingerprint_once(self, tmp_path: Path):
        zk_dir = tmp_path / ".zk"
        chroma_dir = zk_dir / "chroma"
        chroma_dir.mkdir(parents=True)
        backend = _StubGroupBackend(
            dim=8, model_name="Qwen/Qwen3-0.6B", adapter_fingerprint="aaaa1111bbbb2222"
        )
        notes = [_make_note(f"k{i}") for i in range(4)]

        with VectorStore(persist_directory=chroma_dir, backend=backend) as store:
            with patch.object(
                store, "_record_initial_fingerprint", wraps=store._record_initial_fingerprint
            ) as spy_rec:
                assert store.add_notes_batch(notes, batch_size=2) == 4
                assert spy_rec.call_count == 1
        st = load_index_state(SimpleNamespace(zk_dir=zk_dir))  # type: ignore[arg-type]
        assert st is not None
        assert st["embedding_model"] == "Qwen/Qwen3-0.6B"
        assert st["embedding_dimension"] == 8


class TestStoreUpsertGuardsAndFallback:
    """依赖缺失、指纹/维度失配快速止损与单批损坏降级测试。"""

    def test_missing_embed_raises_and_sets_warning_without_fallback(self, tmp_path: Path):
        class _MissingBackend:
            def __init__(self):
                self.single_called = False

            def encode_documents(self, texts, **_kw):
                raise EmbedDependencyMissingError(format_embed_hint("写入索引"))

            def encode_document(self, text, **_kw):
                self.single_called = True
                raise AssertionError("must not fall back to single write on missing embed")

        backend = _MissingBackend()
        with VectorStore(persist_directory=tmp_path / "chroma", backend=backend) as store:
            with pytest.raises(EmbedDependencyMissingError):
                store.upsert_notes_batch([_make_note("m1"), _make_note("m2")], batch_size=2)
            assert store.last_embed_warning is not None
            assert "UV_TORCH_BACKEND" in store.last_embed_warning
            assert backend.single_called is False

    def test_fingerprint_mismatch_aborts_remaining_chunks(self, tmp_path: Path):
        zk_dir = tmp_path / ".zk"
        chroma_dir = zk_dir / "chroma"
        chroma_dir.mkdir(parents=True)
        old_backend = _StubGroupBackend(
            dim=8, model_name="BAAI/bge-m3", adapter_fingerprint="oldfp11112222333"
        )
        new_backend = _StubGroupBackend(
            dim=8, model_name="Qwen/Qwen3-0.6B", adapter_fingerprint="newfp44445555666"
        )

        with VectorStore(persist_directory=chroma_dir, backend=old_backend) as store:
            assert store.add_notes_batch([_make_note("seed")], batch_size=2) == 1

        save_index_state(
            {
                "last_rebuild": "2026-12-30T00:00:00",
                "semantic": True,
                "notes": 1,
                "embedding_model": "BAAI/bge-m3",
                "adapter_fingerprint": "oldfp11112222333",
                "embedding_dimension": 8,
            },
            SimpleNamespace(zk_dir=zk_dir),  # type: ignore[arg-type]
        )

        notes = [_make_note(f"x{i}") for i in range(4)]
        with VectorStore(persist_directory=chroma_dir, backend=new_backend) as store:
            res = store.upsert_notes_batch(notes, batch_size=2)
            assert res.succeeded_ids == []
            assert res.aborted_reason is not None
            assert store.last_dimension_warning == res.aborted_reason
            assert [f["id"] for f in res.failed] == ["x0", "x1", "x2", "x3"]
            # 第二批绝不白编码
            assert len(new_backend.group_calls) == 1
            assert new_backend.single_calls == []

    def test_dim_mismatch_aborts_remaining_chunks_and_sets_warning(self, tmp_path: Path):
        backend_8 = _StubGroupBackend(
            dim=8, model_name="m8", adapter_fingerprint="fp88888888888888"
        )
        backend_16 = _StubGroupBackend(
            dim=16, model_name="m16", adapter_fingerprint="fp16161616161616"
        )
        chroma_dir = tmp_path / "chroma"

        with VectorStore(persist_directory=chroma_dir, backend=backend_8) as store:
            assert store.add_notes_batch([_make_note("seed")], batch_size=2) == 1

        notes = [_make_note(f"d{i}") for i in range(4)]
        with VectorStore(persist_directory=chroma_dir, backend=backend_16) as store:
            res = store.upsert_notes_batch(notes, batch_size=2)
            assert res.succeeded_ids == []
            assert res.aborted_reason is not None
            assert "维度" in res.aborted_reason
            assert store.last_dimension_warning == res.aborted_reason
            assert [f["id"] for f in res.failed] == ["d0", "d1", "d2", "d3"]
            assert len(backend_16.group_calls) == 1
            assert backend_16.single_calls == []

    def test_fallback_single_write_isolates_corrupted_note(self, tmp_path: Path):
        backend = _StubGroupBackend(dim=8, fail_doc_substring="POISON")
        notes = [
            _make_note("ok1", title="Good 1", content="normal"),
            _make_note("bad", title="Bad", content="contains POISON payload"),
            _make_note("ok2", title="Good 2", content="normal"),
            _make_note("ok3", title="Good 3", content="normal"),
        ]
        with VectorStore(persist_directory=tmp_path / "chroma", backend=backend) as store:
            res = store.upsert_notes_batch(notes, batch_size=3, skip_delete=True)
            assert res.aborted_reason is None
            assert sorted(res.succeeded_ids) == ["ok1", "ok2", "ok3"]
            assert [f["id"] for f in res.failed] == ["bad"]
            assert sorted(store.get_all_ids(strict=True)) == ["ok1", "ok2", "ok3"]
            # 第一批降级逐条重试，第二批（ok3）恢复正常批量写入
            assert len(backend.group_calls) == 2
            assert len(backend.single_calls) == 3

    def test_fallback_single_write_supports_single_encode_stub(self, tmp_path: Path):
        class _SingleOnlyBackend:
            def __init__(self):
                self.calls = 0

            def encode_single(self, text: str) -> np.ndarray:
                self.calls += 1
                return np.ones(6, dtype=np.float32)

        backend = _SingleOnlyBackend()
        notes = [_make_note("s1"), _make_note("s2")]
        with VectorStore(persist_directory=tmp_path / "chroma", backend=backend) as store:
            assert store.add_notes_batch(notes, batch_size=2) == 2
            assert backend.calls == 2

    def test_fallback_single_write_aborts_when_dim_mismatch_detected(self, tmp_path: Path):
        class _SingleOnlyDim16Backend:
            def __init__(self):
                self.calls = 0

            def encode_single(self, text: str) -> np.ndarray:
                self.calls += 1
                return np.ones(16, dtype=np.float32)

        chroma_dir = tmp_path / "chroma"
        with VectorStore(persist_directory=chroma_dir, backend=_StubGroupBackend(dim=8)) as seed:
            assert seed.add_notes_batch([_make_note("seed")], batch_size=2) == 1

        backend = _SingleOnlyDim16Backend()
        notes = [_make_note(f"f{i}") for i in range(4)]
        with VectorStore(persist_directory=chroma_dir, backend=backend) as store:
            res = store.upsert_notes_batch(notes, batch_size=2)
            assert res.succeeded_ids == []
            assert res.aborted_reason is not None
            assert "维度" in res.aborted_reason
            assert [f["id"] for f in res.failed] == ["f0", "f1", "f2", "f3"]
            # 第一条单篇降级即检出维度不匹配并止损，不再尝试剩余 3 篇
            assert backend.calls == 1


class TestIndexerIndexAllChunks:
    """Indexer.index_all() 批量写入路径测试。"""

    @staticmethod
    def _write_md(notes_dir: Path, note_id: str, title: str, body: str) -> Path:
        p = notes_dir / "permanent" / f"{note_id}-{title.lower()}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            f"---\nid: '{note_id}'\ntitle: {title}\ntype: permanent\n"
            f"created: '2026-12-31T08:00:00'\nupdated: '2026-12-31T08:00:00'\n"
            f"tags: [t]\n---\n\n# {title}\n\n{body}\n",
            encoding="utf-8",
        )
        return p

    def test_index_all_chunks_skips_delete_and_tracks_progress(self, tmp_path: Path):
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        for i in range(5):
            self._write_md(cfg.notes_dir, f"2026123100000{i}", f"Note{i}", f"Body {i}")
        # 放一个损坏文件验证不中断
        (cfg.notes_dir / "permanent" / "broken.md").write_text(
            "---\n: invalid: [yaml\n---\n", encoding="utf-8"
        )

        backend = _StubGroupBackend(dim=8)
        progress_events: list[tuple[int, int]] = []
        with VectorStore(persist_directory=cfg.chroma_dir, backend=backend) as store:
            indexer = Indexer(cfg, store)
            indexer._handler = SimpleNamespace(stats=SimpleNamespace(total_indexed=0))  # type: ignore[assignment]
            count = indexer.index_all(
                progress_callback=lambda cur, tot: progress_events.append((cur, tot)),
                batch_size=2,
            )
            assert count == 5
            assert indexer._handler.stats.total_indexed == 5
            assert len(backend.group_calls) == 3
            assert progress_events[-1] == (6, 6)

    def test_index_all_aborts_on_fingerprint_mismatch(self, tmp_path: Path):
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        for i in range(4):
            self._write_md(cfg.notes_dir, f"2026123100010{i}", f"N{i}", f"Body {i}")

        calls = []

        class _AbortingStore:
            def reset_collection(self):
                return True

            def upsert_notes_batch(self, notes, batch_size=32, *, skip_delete=False):
                calls.append(len(notes))
                return BatchWriteResult(
                    failed=[{"id": n.id, "error": "dim mismatch"} for n in notes],
                    aborted_reason="dim mismatch",
                )

        indexer = Indexer(cfg, _AbortingStore())  # type: ignore[arg-type]
        assert indexer.index_all(batch_size=2) == 0
        # 首批命中 aborted_reason 后立刻停止，不处理第二批
        assert calls == [2]

    def test_index_all_aborts_on_missing_embed(self, tmp_path: Path):
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        for i in range(4):
            self._write_md(cfg.notes_dir, f"2026123100020{i}", f"M{i}", f"Body {i}")

        calls = []

        class _MissingStore:
            def reset_collection(self):
                return True

            def upsert_notes_batch(self, notes, batch_size=32, *, skip_delete=False):
                calls.append(len(notes))
                raise EmbedDependencyMissingError("missing embed")

        indexer = Indexer(cfg, _MissingStore())  # type: ignore[arg-type]
        assert indexer.index_all(batch_size=2) == 0
        assert calls == [2]

    def test_index_all_supports_add_only_stub(self, tmp_path: Path):
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        for i in range(3):
            self._write_md(cfg.notes_dir, f"2026123100030{i}", f"A{i}", f"Body {i}")

        seen = []

        class _AddOnlyStore:
            def reset_collection(self):
                return True

            def add_notes_batch(self, notes, batch_size=32, *, skip_delete=False):
                seen.append((skip_delete, len(notes)))
                return len(notes)

        indexer = Indexer(cfg, _AddOnlyStore())  # type: ignore[arg-type]
        assert indexer.index_all(batch_size=2) == 3
        assert seen == [(True, 2), (True, 1)]


class TestExecuteRepairChunks:
    """execute_repair() 批量补录、降级与中断检查点测试。"""

    @staticmethod
    def _setup_kb(tmp_path: Path, note_ids: List[str], *, poison_id: str | None = None) -> ZKConfig:
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        for nid in note_ids:
            body = "POISON payload" if nid == poison_id else f"content for {nid}"
            p = cfg.notes_dir / "permanent" / f"{nid}-note.md"
            p.write_text(
                f"---\nid: '{nid}'\ntitle: Title-{nid}\ntype: permanent\n"
                f"created: '2026-12-31T08:00:00'\nupdated: '2026-12-31T08:00:00'\n"
                f"tags: []\n---\n\n# Title-{nid}\n\n{body}\n",
                encoding="utf-8",
            )
        return cfg

    def test_repair_chunks_upserts_and_populates_bm25(self, tmp_path: Path):
        ids = [f"2026123110000{i}" for i in range(5)]
        cfg = self._setup_kb(tmp_path, ids)
        backend = _StubGroupBackend(dim=8)
        bm25 = BM25Index(index_dir=cfg.zk_dir)
        plan = RepairPlan(to_index=ids, bm25_to_add=ids, checked="vector_store+bm25", noop=False)

        with VectorStore(persist_directory=cfg.chroma_dir, backend=backend) as store:
            report = execute_repair(plan, store, bm25, cfg, batch_size=2)
            assert report.repaired == ids
            assert report.failed == []
            assert report.aborted is False
            assert report.bm25_saved is True
            assert report.bm25_added == 5
            assert sorted(store.get_all_ids(strict=True)) == ids
            assert [len(c) for c in backend.group_calls] == [2, 2, 1]

    def test_repair_chunk_fallback_isolates_bad_note_and_keeps_bm25(self, tmp_path: Path):
        ids = ["20261231100101", "20261231100102", "20261231100103"]
        cfg = self._setup_kb(tmp_path, ids, poison_id="20261231100102")
        backend = _StubGroupBackend(dim=8, fail_doc_substring="POISON")
        bm25 = BM25Index(index_dir=cfg.zk_dir)
        plan = RepairPlan(to_index=ids, bm25_to_add=ids, checked="vector_store+bm25", noop=False)

        with VectorStore(persist_directory=cfg.chroma_dir, backend=backend) as store:
            report = execute_repair(plan, store, bm25, cfg, batch_size=3)
            assert report.repaired == ["20261231100101", "20261231100103"]
            assert [f["id"] for f in report.failed] == ["20261231100102"]
            assert report.failed[0]["stage"] == "index"
            # 向量失败的笔记仍应补齐到 BM25
            assert report.bm25_added == 3
            assert set(bm25.doc_ids) == set(ids)

    def test_repair_chunk_aborts_remaining_on_dim_mismatch_and_keeps_bm25(self, tmp_path: Path):
        ids = [f"2026123110020{i}" for i in range(4)]
        cfg = self._setup_kb(tmp_path, ids)
        backend_8 = _StubGroupBackend(
            dim=8, model_name="m8", adapter_fingerprint="fp88888888888888"
        )
        backend_16 = _StubGroupBackend(
            dim=16, model_name="m16", adapter_fingerprint="fp16161616161616"
        )
        bm25 = BM25Index(index_dir=cfg.zk_dir)
        plan = RepairPlan(to_index=ids, bm25_to_add=ids, checked="vector_store+bm25", noop=False)

        with VectorStore(persist_directory=cfg.chroma_dir, backend=backend_8) as seed_store:
            assert seed_store.add_notes_batch([_make_note("seed")], batch_size=2) == 1

        with VectorStore(persist_directory=cfg.chroma_dir, backend=backend_16) as store:
            report = execute_repair(plan, store, bm25, cfg, batch_size=2)
            assert report.repaired == []
            assert report.aborted is False
            assert [f["id"] for f in report.failed] == ids
            # 仅第一批触发了编码，第二批止损不编码
            assert len(backend_16.group_calls) == 1
            # 即使向量全部因维度错失败，BM25 仍完成 4 篇关键词修复
            assert report.bm25_added == 4
            assert set(bm25.doc_ids) == set(ids)

    def test_repair_chunk_stops_between_lots_on_stop_event(self, tmp_path: Path):
        ids = [f"2026123110030{i}" for i in range(4)]
        cfg = self._setup_kb(tmp_path, ids)
        stop_ev = threading.Event()
        bm25 = BM25Index(index_dir=cfg.zk_dir)

        class _StoppingStore:
            def __init__(self):
                self.lots: List[List[str]] = []

            def upsert_notes_batch(self, notes, batch_size=32, *, skip_delete=False):
                self.lots.append([n.id for n in notes])
                stop_ev.set()  # 第一批写完即触发停机信号
                return BatchWriteResult(succeeded_ids=[n.id for n in notes])

        store = _StoppingStore()
        plan = RepairPlan(to_index=ids, bm25_to_add=ids, checked="vector_store+bm25", noop=False)
        report = execute_repair(plan, store, bm25, cfg, stop_event=stop_ev, batch_size=2)  # type: ignore[arg-type]

        assert report.aborted is True
        assert store.lots == [ids[:2]]
        assert report.repaired == ids[:2]
        assert report.failed == []
        # shutdown 中断仍冲刷已收集批次的 BM25
        assert report.bm25_added == 2

    def test_repair_chunk_pauses_between_lots_on_should_pause(self, tmp_path: Path):
        ids = [f"2026123110040{i}" for i in range(4)]
        cfg = self._setup_kb(tmp_path, ids)
        paused = {"flag": False}
        bm25 = BM25Index(index_dir=cfg.zk_dir)

        class _PausingStore:
            def __init__(self):
                self.lots: List[List[str]] = []

            def upsert_notes_batch(self, notes, batch_size=32, *, skip_delete=False):
                self.lots.append([n.id for n in notes])
                paused["flag"] = True  # 第一批后触发备份静默
                return BatchWriteResult(succeeded_ids=[n.id for n in notes])

        store = _PausingStore()
        plan = RepairPlan(to_index=ids, bm25_to_add=ids, checked="vector_store+bm25", noop=False)
        report = execute_repair(
            plan,
            store,  # type: ignore[arg-type]
            bm25,
            cfg,
            should_pause=lambda: paused["flag"],
            batch_size=2,
        )

        assert report.aborted is True
        assert store.lots == [ids[:2]]
        assert report.repaired == ids[:2]
        # 备份静默期间不落盘 BM25
        assert report.bm25_added == 0

    def test_repair_supports_add_only_stub_and_partial_fallback(self, tmp_path: Path):
        ids = ["20261231100501", "20261231100502"]
        cfg = self._setup_kb(tmp_path, ids)
        bm25 = BM25Index(index_dir=cfg.zk_dir)

        class _PartialAddOnlyStore:
            def __init__(self):
                self.single_ids: List[str] = []

            def add_notes_batch(self, notes, batch_size=32, *, skip_delete=False):
                return 1  # 返回数 != len(notes)，触发批内逐条诊断

            def add_or_update_note(self, note):
                self.single_ids.append(note.id)
                return note.id != "20261231100502"

        store = _PartialAddOnlyStore()
        plan = RepairPlan(to_index=ids, bm25_to_add=ids, checked="vector_store+bm25", noop=False)
        report = execute_repair(plan, store, bm25, cfg, batch_size=2)  # type: ignore[arg-type]

        assert store.single_ids == ids
        assert report.repaired == ["20261231100501"]
        assert [f["id"] for f in report.failed] == ["20261231100502"]
        assert report.bm25_added == 2

    def test_repair_missing_file_within_chunk_does_not_block_valid_notes(self, tmp_path: Path):
        valid_ids = ["20261231100601", "20261231100603"]
        cfg = self._setup_kb(tmp_path, valid_ids)
        backend = _StubGroupBackend(dim=8)
        bm25 = BM25Index(index_dir=cfg.zk_dir)
        plan = RepairPlan(
            to_index=["20261231100601", "20261231100602", "20261231100603"],
            bm25_to_add=["20261231100601", "20261231100603"],
            checked="vector_store+bm25",
            noop=False,
        )

        with VectorStore(persist_directory=cfg.chroma_dir, backend=backend) as store:
            report = execute_repair(plan, store, bm25, cfg, batch_size=3)
            assert report.repaired == valid_ids
            assert report.failed == [
                {"id": "20261231100602", "stage": "index", "error": "file not found"}
            ]
            assert len(backend.group_calls) == 1
            assert report.bm25_added == 2
