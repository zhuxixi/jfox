"""模型指纹护栏、漂移检测与 PR #729 三项建议单测（#718 A1）。

命名与 parametrize ID 刻意避开 conftest.py 的慢测关键词（embedding/semantic/vector/search/suggest/query/bulk/batch/large/many），
确保全部用例进入 CI Fast（0 deselected）。
"""

from __future__ import annotations

import json
import types
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import yaml
from typer.testing import CliRunner

from jfox.config import ZKConfig
from jfox.daemon.client import DaemonClient
from jfox.embedding_backend import (
    EmbeddingBackend,
    resolve_allow_remote_code,
    resolve_runtime_identity_from_backend,
)
from jfox.global_config import (
    KnowledgeBaseEntry,
    NoteAddConfig,
    SimilarityConfig,
    SimilarityPolicyOverride,
)
from jfox.index_state import load_index_state, save_index_state
from jfox.model_adapter import (
    ModelProfile,
    build_st_init_spec,
    compute_adapter_fingerprint,
    detect_daemon_drift,
    profile_requires_encode_mode,
    resolve_model_profile,
)
from jfox.models import Note, NoteType

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _make_note(note_id: str = "n1", title: str = "T", content: str = "Body") -> Note:
    now = datetime(2026, 12, 27, 13, 0, 0)
    note = Note(
        id=note_id,
        title=title,
        content=content,
        type=NoteType.PERMANENT,
        created=now,
        updated=now,
    )
    note.set_filepath(Path(f"/tmp/{note_id}.md"))
    return note


class _StubModelBackend:
    """模拟固定模型与 1024 维向量的轻量后端桩（不触发任何 ML 依赖）。"""

    def __init__(self, model_name: str, fp: str, dim: int = 4) -> None:
        self.model = object()
        self.model_name = model_name
        self.adapter_fingerprint = fp
        self._resolved_dim = dim
        self.dimension = dim

    def load(self) -> None:
        pass

    def encode_query(self, text: str, *, daemon_only: bool = False) -> np.ndarray:
        return np.ones(self.dimension, dtype=np.float32)

    def encode_document(
        self, text: str, *, title=None, content=None, daemon_only: bool = False
    ) -> np.ndarray:
        return np.ones(self.dimension, dtype=np.float32)

    def encode_documents(
        self, texts, batch_size=32, *, titles=None, contents=None, daemon_only: bool = False
    ) -> np.ndarray:
        return np.ones((len(texts), self.dimension), dtype=np.float32)


class _MemoryCollection:
    """纯内存集合桩：验证删旧顺序、防污染与重建全量写入。"""

    def __init__(self) -> None:
        self.rows: dict[str, list[float]] = {}
        self.delete_calls: list[list[str]] = []
        self.add_calls: list[list[str]] = []
        self.lookup_calls: int = 0

    def count(self) -> int:
        return len(self.rows)

    def add(self, ids, documents, embeddings, metadatas) -> None:
        self.add_calls.append(list(ids))
        for nid, emb in zip(ids, embeddings):
            self.rows[nid] = list(emb)

    def delete(self, ids) -> None:
        self.delete_calls.append(list(ids))
        for nid in ids:
            self.rows.pop(nid, None)

    def query(self, **kwargs):
        self.lookup_calls += 1
        return {
            "ids": [["n1"]],
            "documents": [["T\nBody"]],
            "metadatas": [[{"title": "T"}]],
            "distances": [[0.1]],
        }


class TestStoreFingerprintProtection:
    """覆盖同维度读写防污染、先校验后删（B2）、重建防自锁（B1）与批量导入防护（B5）。"""

    def test_same_dim_mismatch_blocks_lookup_add_and_preserves_existing_on_replace(
        self, tmp_path: Path, monkeypatch
    ):
        from jfox.vector_store import VectorStore

        zk_dir = tmp_path / ".zk"
        chroma_dir = zk_dir / "chroma_db"
        chroma_dir.mkdir(parents=True)
        # 落盘旧模型 BAAI/bge-m3（4 维模拟 1024 维同维场景）
        save_index_state(
            {
                "last_rebuild": "2026-12-27T00:00:00",
                "semantic": True,
                "notes": 1,
                "embedding_model": "BAAI/bge-m3",
                "adapter_fingerprint": "aaaa1111bbbb2222",
                "embedding_dimension": 4,
            },
            types.SimpleNamespace(zk_dir=zk_dir),  # type: ignore[arg-type]
        )

        store = VectorStore(persist_directory=chroma_dir)
        coll = _MemoryCollection()
        coll.rows["n1"] = [0.1, 0.2, 0.3, 0.4]
        store.collection = coll

        # 当前切到同维度 Qwen3
        qwen_backend = _StubModelBackend("Qwen/Qwen3-Embedding-0.6B", "cccc3333dddd4444", dim=4)
        monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: qwen_backend)
        monkeypatch.setattr("jfox.vector_store.is_embedding_service_available", lambda: True)

        # 1. 检索拦截：返回 []，不调底层 collection.query，透出 last_dimension_warning
        hits = store.search("测试提问", top_k=3)
        assert hits == []
        assert coll.lookup_calls == 0
        assert store.last_dimension_warning is not None
        assert "BAAI/bge-m3" in store.last_dimension_warning
        assert "Qwen/Qwen3-Embedding-0.6B" in store.last_dimension_warning

        # 2. 新增拦截：不写入污染向量
        assert store.add_note(_make_note("n2")) is False
        assert "n2" not in coll.rows
        assert store.last_dimension_warning is not None

        # 3. 更新拦截（B2）：绝不先删既有 n1！
        assert store.add_or_update_note(_make_note("n1", title="Updated")) is False
        assert coll.delete_calls == []
        assert "n1" in coll.rows
        assert store.last_dimension_warning is not None

    def test_reset_and_rebuild_overwrites_stale_fingerprint_without_self_lock(
        self, tmp_path: Path, monkeypatch
    ):
        """覆盖 B1：reset_collection 后重建 N 篇笔记不得从第 2 篇起自锁，全部写入并刷新指纹。"""
        from jfox.indexer import Indexer
        from jfox.vector_store import VectorStore

        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        # 写入旧模型 BGE-M3 指纹
        save_index_state(
            {
                "last_rebuild": "2026-12-27T00:00:00",
                "semantic": True,
                "notes": 3,
                "embedding_model": "BAAI/bge-m3",
                "adapter_fingerprint": "aaaa1111bbbb2222",
                "embedding_dimension": 4,
            },
            cfg,
        )

        # 创建 3 篇磁盘笔记
        for i in range(1, 4):
            note = _make_note(f"id{i}", title=f"Title {i}", content=f"Content {i}")
            p = cfg.notes_dir / "permanent" / f"id{i}.md"
            p.write_text(note.to_markdown(), encoding="utf-8")

        store = VectorStore(persist_directory=cfg.chroma_dir)
        coll = _MemoryCollection()
        coll.rows["stale"] = [0.0, 0.0, 0.0, 0.0]

        def fake_reset():
            coll.rows.clear()
            store.collection = coll
            store._invalidate_index_state_cache()
            return True

        store.collection = coll
        monkeypatch.setattr(store, "reset_collection", fake_reset)
        monkeypatch.setattr("jfox.vector_store.is_embedding_service_available", lambda: True)

        qwen_backend = _StubModelBackend("Qwen/Qwen3-Embedding-0.6B", "cccc3333dddd4444", dim=4)
        monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: qwen_backend)

        indexer = Indexer(cfg, store)
        indexed_count = indexer.index_all()

        assert indexed_count == 3
        assert set(coll.rows.keys()) == {"id1", "id2", "id3"}
        new_state = load_index_state(cfg)
        assert new_state is not None
        assert new_state["embedding_model"] == "Qwen/Qwen3-Embedding-0.6B"
        assert new_state["adapter_fingerprint"] == "cccc3333dddd4444"
        assert new_state["embedding_dimension"] == 4

    def test_import_helper_skips_store_write_on_mismatch_and_stamps_when_empty(
        self, tmp_path: Path, monkeypatch
    ):
        """覆盖 B5：bulk_import_notes 失配跳过向量写入；空库首次导入自动补录指纹。"""
        from jfox import performance
        from jfox.vector_store import VectorStore

        zk_dir = tmp_path / ".zk"
        chroma_dir = zk_dir / "chroma_db"
        chroma_dir.mkdir(parents=True)
        save_index_state(
            {
                "embedding_model": "BAAI/bge-m3",
                "adapter_fingerprint": "aaaa1111bbbb2222",
                "embedding_dimension": 4,
            },
            types.SimpleNamespace(zk_dir=zk_dir),  # type: ignore[arg-type]
        )

        store = VectorStore(persist_directory=chroma_dir)
        coll = _MemoryCollection()
        coll.rows["old1"] = [0.5, 0.5, 0.5, 0.5]
        store.collection = coll

        qwen = _StubModelBackend("Qwen/Qwen3-Embedding-0.6B", "cccc3333dddd4444", dim=4)
        fake_note = _make_note("new1", title="NT", content="NC")
        fake_note.set_filepath(tmp_path / "new1.md")
        fake_bm25 = MagicMock()

        with (
            patch("jfox.embedding_backend.get_backend", return_value=qwen),
            patch("jfox.vector_store.get_vector_store", return_value=store),
            patch("jfox.bm25_index.get_bm25_index", return_value=fake_bm25),
            patch("jfox.note.create_note", return_value=fake_note),
        ):
            stats = performance.bulk_import_notes(
                [{"title": "NT", "content": "NC"}], show_progress=False
            )

        assert stats["imported"] == 1
        assert "new1" not in coll.rows  # 向量被安全跳过
        assert store.last_dimension_warning is not None
        fake_bm25.add_documents_batch.assert_called_once()  # BM25 与文件照常保存

        # 空集合首次批量导入成功时自动补录初始指纹
        coll.rows.clear()
        (zk_dir / "index_state.json").unlink()
        store._invalidate_index_state_cache()
        with (
            patch("jfox.embedding_backend.get_backend", return_value=qwen),
            patch("jfox.vector_store.get_vector_store", return_value=store),
            patch("jfox.bm25_index.get_bm25_index", return_value=fake_bm25),
            patch("jfox.note.create_note", return_value=fake_note),
        ):
            stats2 = performance.bulk_import_notes(
                [{"title": "NT", "content": "NC"}], show_progress=False
            )
        assert stats2["imported"] == 1
        assert "new1" in coll.rows
        st = load_index_state(types.SimpleNamespace(zk_dir=zk_dir))  # type: ignore[arg-type]
        assert st is not None
        assert st["embedding_model"] == "Qwen/Qwen3-Embedding-0.6B"


class TestPR729AdvisoriesAndDriftDetection:
    """覆盖 PR #729 遗留的三条非阻塞建议与 B4 陷阱防护。"""

    def test_advisory1_allow_remote_code_resolution_and_config_set(
        self, tmp_path: Path, monkeypatch
    ):
        # 1. 环境变量优先与 fail-closed
        assert resolve_allow_remote_code(False, None) is False
        assert resolve_allow_remote_code(True, None) is True
        assert resolve_allow_remote_code(False, "1") is True
        assert resolve_allow_remote_code(False, "true") is True
        assert resolve_allow_remote_code(True, "false") is False
        assert resolve_allow_remote_code(True, "0") is False
        assert resolve_allow_remote_code(True, "maybe_invalid") is False  # fail-closed

        # 2. ZKConfig 防止 YAML 字符串 "false" 误判为 True
        cfg_file = tmp_path / "config.yaml"
        cfg_file.write_text(
            yaml.safe_dump({"base_dir": str(tmp_path), "embedding_allow_remote_code": "false"}),
            encoding="utf-8",
        )
        loaded = ZKConfig.load(path=cfg_file)
        assert loaded.embedding_allow_remote_code is False

        # 3. CLI config set 写盘与非法值拒绝
        from jfox.cli import _config_set_impl

        zk_dir = tmp_path / "kb" / ".zk"
        zk_dir.mkdir(parents=True)
        stub_cfg = types.SimpleNamespace(
            zk_dir=zk_dir,
            device="auto",
            embedding_model="auto",
            embedding_allow_remote_code=False,
        )
        with patch("jfox.cli.config", stub_cfg):
            _config_set_impl("embedding_allow_remote_code", "true")
            assert stub_cfg.embedding_allow_remote_code is True
            saved = yaml.safe_load((zk_dir / "config.yaml").read_text(encoding="utf-8"))
            assert saved["embedding_allow_remote_code"] is True

            with pytest.raises(ValueError, match="仅支持布尔值"):
                _config_set_impl("embedding_allow_remote_code", "definitely")

    def test_advisory2_max_seq_length_is_metadata_only(self):
        qwen = resolve_model_profile("Qwen/Qwen3-Embedding-0.6B")
        assert qwen.max_seq_length == 32768
        st_kwargs, _ = build_st_init_spec(qwen, device="cuda", cuda_capability=(7, 5))
        assert "max_seq_length" not in st_kwargs
        assert "声明式能力元数据" in (ModelProfile.__doc__ or "")

    def test_advisory3_detect_daemon_drift_matrix_and_b4_guard(self):
        bge = resolve_model_profile("BAAI/bge-m3")
        qwen = resolve_model_profile("Qwen/Qwen3-Embedding-0.6B")
        assert profile_requires_encode_mode(bge) is False
        assert profile_requires_encode_mode(qwen) is True

        # 1. auto + 旧版对称 bge-m3 daemon（无 adapter_fingerprint）→ 零误报
        assert detect_daemon_drift(None, None, "BAAI/bge-m3", None) is None
        assert detect_daemon_drift("auto", None, "BAAI/bge-m3", None) is None

        # 2. 旧版 daemon 服务非对称 Qwen3（缺 adapter_fingerprint）→ 告警
        warn_old_asym = detect_daemon_drift(
            "Qwen/Qwen3-Embedding-0.6B",
            qwen,
            "Qwen/Qwen3-Embedding-0.6B",
            None,
            encode_mode="query",
        )
        assert warn_old_asym is not None
        assert "adapter_fingerprint" in warn_old_asym
        assert "jfox daemon restart" in warn_old_asym

        # 3. 显式配置已切 Qwen3，但 daemon 仍在跑 BGE-M3 → 告警
        warn_model = detect_daemon_drift(
            "Qwen/Qwen3-Embedding-0.6B",
            qwen,
            "BAAI/bge-m3",
            compute_adapter_fingerprint(bge),
        )
        assert warn_model is not None
        assert "BAAI/bge-m3" in warn_model
        assert "Qwen/Qwen3-Embedding-0.6B" in warn_model

        # 4. 同模型但 MRL 适配指纹不一致 → 告警
        qwen_mrl = ModelProfile(
            model_id="Qwen/Qwen3-Embedding-0.6B",
            query_prompt_name="query",
            truncate_dim=512,
        )
        warn_fp = detect_daemon_drift(
            "Qwen/Qwen3-Embedding-0.6B",
            qwen_mrl,
            "Qwen/Qwen3-Embedding-0.6B",
            compute_adapter_fingerprint(qwen),
        )
        assert warn_fp is not None
        assert "适配指纹" in warn_fp

        # 5. B4 防护：config="auto" 连旧版 daemon 时，resolve_runtime_identity 不得伪造 "auto" 指纹
        dc = types.SimpleNamespace(
            health_model="BAAI/bge-m3",
            adapter_fingerprint=None,
            dimension=1024,
            _dimension_from_health=True,
        )
        backend = EmbeddingBackend(model_name=None, device="cpu")
        backend._use_daemon = True
        backend._daemon_client = dc
        rt = resolve_runtime_identity_from_backend(backend)
        assert rt.source == "daemon"
        assert rt.model == "BAAI/bge-m3"
        assert rt.adapter_fingerprint is None
        assert rt.dimension == 1024

        # 6. B4 防护：load() 改写 self.model_name 后 _configured_model_name 仍保持 None，不误报漂移
        backend.model_name = "BAAI/bge-small-zh-v1.5"
        assert backend._configured_model_name is None
        assert backend._check_daemon_drift() is None

    def test_daemon_client_caches_health_model_and_skips_second_request(self, monkeypatch):
        calls = []

        class _Resp:
            def read(self):
                return json.dumps(
                    {
                        "status": "ok",
                        "model": "BAAI/bge-m3",
                        "dimension": 1024,
                        "adapter_fingerprint": "abcd1234ef567890",
                    }
                ).encode("utf-8")

        def fake_urlopen(url, timeout=None):
            calls.append(url)
            return _Resp()

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        dc = DaemonClient("http://127.0.0.1:18700")
        assert dc.available is True
        assert dc.health_model == "BAAI/bge-m3"
        assert dc.model_name == "BAAI/bge-m3"
        assert dc.adapter_fingerprint == "abcd1234ef567890"
        assert len(calls) == 1


class TestPerModelThresholdsAndSimilarityGuard:
    """覆盖 NoteAddConfig / SimilarityConfig 按模型覆写与 similarity fail-closed。"""

    def test_note_add_model_dedup_thresholds_resolve_and_sanitize(self):
        cfg = NoteAddConfig.from_dict(
            {
                "dedup_threshold": 0.95,
                "model_dedup_thresholds": {
                    "Qwen/Qwen3-Embedding-0.6B": 0.89,
                    "bad_nan": float("nan"),
                    "bad_bool": True,
                    "clamped": 1.5,
                    "  ": 0.8,
                },
            }
        )
        assert cfg.resolve_dedup_threshold("Qwen/Qwen3-Embedding-0.6B") == 0.89
        assert cfg.resolve_dedup_threshold("clamped") == 1.0
        assert cfg.resolve_dedup_threshold("BAAI/bge-m3") == 0.95
        assert cfg.resolve_dedup_threshold(None) == 0.95
        assert "bad_nan" not in cfg.model_dedup_thresholds
        assert "bad_bool" not in cfg.model_dedup_thresholds
        assert NoteAddConfig.from_dict(cfg.to_dict()) == cfg

    def test_add_dedup_uses_model_specific_threshold(self, tmp_path: Path, monkeypatch):
        from jfox import add_dedup

        seen_thresholds: list[float] = []
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        note_add_cfg = NoteAddConfig(
            dedup_threshold=0.95,
            model_dedup_thresholds={"Qwen/Qwen3-Embedding-0.6B": 0.87},
        )
        fake_idx = types.SimpleNamespace(get_all_meta=lambda: [], find_by_id=lambda _: None)

        def fake_dedup_check(kb_name, content, threshold=0.88, daemon_only=False):
            seen_thresholds.append(threshold)
            return None

        monkeypatch.setattr(add_dedup, "_load_note_add_config", lambda: note_add_cfg)
        monkeypatch.setattr(add_dedup, "_daemon_available", lambda: True)
        monkeypatch.setattr("jfox.note_index.get_note_index", lambda _cfg=None: fake_idx)
        monkeypatch.setattr("jfox.dedup.dedup_check", fake_dedup_check)
        monkeypatch.setattr(
            "jfox.embedding_backend.get_backend",
            lambda: _StubModelBackend("Qwen/Qwen3-Embedding-0.6B", "cccc3333dddd4444", dim=4),
        )

        add_dedup.check_add_duplicate("Fresh Note", "x" * 80, cfg=cfg)
        assert seen_thresholds == [0.87]

    def test_similarity_five_layer_policy_and_mismatch_fail_closed(self, tmp_path: Path):
        from jfox import similarity

        sim_cfg = SimilarityConfig(
            pass_below=30,
            gray_below=90,
            model_overrides={
                "Qwen/Qwen3-Embedding-0.6B": SimilarityPolicyOverride(pass_below=36, gray_below=86)
            },
            overrides={"special": SimilarityPolicyOverride(pass_below=50)},
        )
        # model_config 覆盖 global_config
        p_model = similarity.resolve_policy(
            dimension=1024,
            kb_name="default",
            model_name="Qwen/Qwen3-Embedding-0.6B",
            config_policy=sim_cfg,
        )
        assert (p_model.pass_below, p_model.gray_below, p_model.source) == (36, 86, "model_config")

        # kb_config 覆盖 model_config
        p_kb = similarity.resolve_policy(
            dimension=1024,
            kb_name="special",
            model_name="Qwen/Qwen3-Embedding-0.6B",
            config_policy=sim_cfg,
        )
        assert (p_kb.pass_below, p_kb.gray_below, p_kb.source) == (50, 86, "kb_config")

        # 同维度换模型时 check_candidate 必须 fail-closed 返回 unavailable
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        save_index_state(
            {
                "embedding_model": "BAAI/bge-m3",
                "adapter_fingerprint": "aaaa1111bbbb2222",
                "embedding_dimension": 4,
            },
            cfg,
        )
        assert similarity.current_model_name(cfg) == "BAAI/bge-m3"

        live = similarity.LiveRecords(
            ids=["n1", "n2"],
            titles=["A", "B"],
            matrix=np.array([[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]], dtype=np.float32),
        )
        baseline = similarity.Baseline(
            model="BAAI/bge-m3",
            dimension=4,
            note_count=30,
            sampled=False,
            quantiles={"p50": 0.5, "p75": 0.7, "p90": 0.85, "p95": 0.9, "p99": 0.95},
            nn_values=np.array([0.1, 0.5, 0.9], dtype=np.float32),
            index_rebuilt_at=None,
            computed_at="2026-12-27T00:00:00",
        )
        qwen = _StubModelBackend("Qwen/Qwen3-Embedding-0.6B", "cccc3333dddd4444", dim=4)
        res = similarity.check_candidate(
            cfg,
            "新笔记",
            "同维度换模型待检正文",
            records=live,
            baseline=baseline,
            backend=qwen,
        )
        assert res["verdict"] == "unavailable"
        assert "BAAI/bge-m3" in (res["unavailable_reason"] or "")
        assert "jfox index rebuild" in (res["unavailable_reason"] or "")


class TestMigrationMountAndCliStatus:
    """覆盖同维度迁移、只读挂载独占失配、mount --full 重置与 daemon/index status 输出。"""

    def test_migration_detects_same_dim_and_readonly_only_skips_confirm(
        self, tmp_path: Path, monkeypatch
    ):
        import jfox.embedding_migration as em

        kb_dir = tmp_path / "ro_kb"
        kb_dir.mkdir()
        mount_root = tmp_path / "root"
        entry = KnowledgeBaseEntry(
            name="team_docs",
            path=str(kb_dir),
            created="2026-12-27",
            readonly=True,
            mount_type="dir",
        )
        ro_cfg = ZKConfig.for_entry(entry, kb_root=mount_root)
        ro_cfg.ensure_dirs()
        save_index_state(
            {
                "embedding_model": "BAAI/bge-m3",
                "adapter_fingerprint": "aaaa1111bbbb2222",
                "embedding_dimension": 1024,
            },
            ro_cfg,
        )

        class _FakeColl:
            def count(self):
                return 5

            def peek(self, limit=1):
                return {"embeddings": [[0.0] * 1024]}

        class _FakeChroma:
            @staticmethod
            def PersistentClient(path=None, settings=None):
                return types.SimpleNamespace(get_collection=lambda name: _FakeColl())

        class _FakeClient:
            def __init__(self, url):
                pass

            available = True
            dimension = 1024
            _dimension_from_health = True
            health_model = "Qwen/Qwen3-Embedding-0.6B"
            adapter_fingerprint = "cccc3333dddd4444"

        monkeypatch.setattr(em, "_is_daemon_running", lambda: True)
        monkeypatch.setattr(em, "_get_daemon_url", lambda: "http://127.0.0.1:18700")
        monkeypatch.setattr(em, "_DaemonClient", _FakeClient)
        monkeypatch.setattr(
            em,
            "_GlobalConfigManager",
            lambda: types.SimpleNamespace(list_knowledge_bases=lambda: [entry]),
        )
        monkeypatch.setattr(em, "chromadb", _FakeChroma)
        monkeypatch.setattr("jfox.global_config.DEFAULT_KB_PATH", mount_root)

        report = em.check_dimension_mismatch()
        assert report is not None
        assert report.affected_kbs == ["team_docs"]
        assert report.readonly_kbs == ["team_docs"]
        assert "model_mismatch" in report.kb_reasons["team_docs"]

        # 独占只读挂载库时 prompt_migration 不得弹 typer.confirm
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr(
            "typer.confirm",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not confirm")),
        )
        em.prompt_migration(report)

    def test_mount_sync_full_calls_reset_collection_and_writes_fingerprint(
        self, tmp_path: Path, monkeypatch
    ):
        from jfox.mount.sync import execute_mount_sync

        src = tmp_path / "src"
        src.mkdir()
        (src / "n1.md").write_text(
            "---\nid: '202612270001'\ntitle: Note1\ntype: permanent\n---\n\nHello mount\n",
            encoding="utf-8",
        )
        kb_root = tmp_path / "kb_root"
        entry = KnowledgeBaseEntry(
            name="ext_docs",
            path=str(src),
            created="2026-12-27",
            readonly=True,
            mount_type="dir",
        )

        reset_called = []

        class _ResettableStore:
            def reset_collection(self):
                reset_called.append(True)
                return True

            def add_or_update_note(self, note):
                return True

            def delete_notes_batch(self, ids):
                return True

        fake_bm25 = types.SimpleNamespace(
            check_stale_and_reload=lambda: None,
            add_documents_batch=lambda docs: len(docs),
            remove_documents_batch=lambda ids: len(ids),
        )
        qwen = _StubModelBackend("Qwen/Qwen3-Embedding-0.6B", "cccc3333dddd4444", dim=1024)
        monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: qwen)

        report = execute_mount_sync(
            entry,
            force_full=True,
            kb_root=kb_root,
            vector_store=_ResettableStore(),
            bm25_index=fake_bm25,
            embed_available_fn=lambda: True,
        )
        assert report.errors == []
        assert reset_called == [True]
        mount_cfg = ZKConfig.for_entry(entry, kb_root=kb_root)
        st = load_index_state(mount_cfg)
        assert st is not None
        assert st["embedding_model"] == "Qwen/Qwen3-Embedding-0.6B"
        assert st["adapter_fingerprint"] == "cccc3333dddd4444"

    def test_daemon_status_json_and_table_show_fingerprint_and_no_unknown_word(
        self, tmp_path: Path, monkeypatch
    ):
        from jfox.cli import app

        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        save_index_state(
            {
                "last_rebuild": "2026-12-27T00:00:00",
                "semantic": True,
                "notes": 2,
                "embedding_model": "BAAI/bge-m3",
                "adapter_fingerprint": "aaaa1111bbbb2222",
                "embedding_dimension": 1024,
            },
            cfg,
        )
        info = {
            "pid": 42,
            "host": "127.0.0.1",
            "port": 18700,
            "model": "Qwen/Qwen3-Embedding-0.6B",
            "dimension": 1024,
            "device": "cuda",
            "adapter_fingerprint": "cccc3333dddd4444",
            "started_at": 1.0,
            "search_engine": None,
            "git_sync": None,
        }
        monkeypatch.setattr("jfox.daemon.process.get_daemon_status", lambda: info)
        monkeypatch.setattr("jfox.cli.config", cfg)
        monkeypatch.setattr("jfox.cli.current_kb_name", lambda: "default")

        runner = CliRunner()
        res_json = runner.invoke(app, ["daemon", "status", "--json"])
        assert res_json.exit_code == 0, res_json.output
        data = json.loads(res_json.output)
        assert data["daemon"]["adapter_fingerprint"] == "cccc3333dddd4444"
        assert data["index_consistency"]["status"] == "mismatch"
        assert data["index_consistency"]["consistent"] is False
        assert "model_mismatch" in data["index_consistency"]["mismatch_reasons"]

        res_tbl = runner.invoke(app, ["daemon", "status"])
        assert res_tbl.exit_code == 0, res_tbl.output
        assert "cccc3333dddd4444" in res_tbl.output
        assert "失配" in res_tbl.output
        assert "unknown" not in res_tbl.output

    def test_index_status_reports_same_dim_mismatch_in_json_and_table(
        self, tmp_path: Path, monkeypatch
    ):
        from jfox.cli import app

        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        save_index_state(
            {
                "last_rebuild": "2026-12-27T00:00:00",
                "semantic": True,
                "notes": 5,
                "embedding_model": "BAAI/bge-m3",
                "adapter_fingerprint": "aaaa1111bbbb2222",
                "embedding_dimension": 1024,
            },
            cfg,
        )
        fake_vs = types.SimpleNamespace(
            get_stats=lambda: {"total_notes": 5, "persist_directory": str(cfg.chroma_dir)},
            collection=None,
        )
        fake_bm25 = types.SimpleNamespace(get_stats=lambda: {"indexed": 5})
        daemon_info = {
            "pid": 42,
            "host": "127.0.0.1",
            "port": 18700,
            "model": "Qwen/Qwen3-Embedding-0.6B",
            "dimension": 1024,
            "device": "cuda",
            "adapter_fingerprint": "cccc3333dddd4444",
            "started_at": 1.0,
            "search_engine": None,
            "git_sync": None,
        }
        monkeypatch.setattr("jfox.cli.config", cfg)
        monkeypatch.setattr("jfox.vector_store.get_vector_store", lambda: fake_vs)
        monkeypatch.setattr("jfox.bm25_index.get_bm25_index", lambda: fake_bm25)
        monkeypatch.setattr("jfox.daemon.process.get_daemon_status", lambda: daemon_info)

        runner = CliRunner()
        res_json = runner.invoke(app, ["index", "status", "--json"])
        assert res_json.exit_code == 0, res_json.output
        data = json.loads(res_json.output)
        mf = data["model_fingerprint"]
        assert mf["indexed_model"] == "BAAI/bge-m3"
        assert mf["current_model"] == "Qwen/Qwen3-Embedding-0.6B"
        assert mf["status"] == "mismatch"
        assert mf["consistent"] is False
        assert "model_mismatch" in mf["mismatch_reasons"]

        res_tbl = runner.invoke(app, ["index", "status"])
        assert res_tbl.exit_code == 0, res_tbl.output
        assert "Mismatch" in res_tbl.output
        assert "jfox index rebuild" in res_tbl.output


class TestPrePushRegressionGuards:
    """覆盖预审拦截项与边界回归：MagicMock 告警隔离、fallback 漂移、rebuild 边界、mount sync 与 dim-only 重建。"""

    def test_edit_surfaces_mismatch_warning_and_ignores_mock_attrs(self, tmp_path: Path, capsys):
        from jfox.cli import _edit_impl, _write_path_warnings
        from jfox.note import create_note, save_note

        # 纯 MagicMock 属性非 str，不得污染写路径告警字典
        assert _write_path_warnings(MagicMock()) == {}

        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()

        with (
            patch("jfox.config.config", cfg),
            patch("jfox.note.config", cfg),
            patch("jfox.cli.config", cfg),
        ):
            n = create_note("original body", title="GuardNote", note_type=NoteType.PERMANENT)
            save_note(n, add_to_index=False)

            # 1. 未显式置空 last_dimension_warning 的 MagicMock 不应触发 JSON TypeError
            bare_mock_vs = MagicMock()
            bare_mock_vs.last_embed_warning = None
            with patch("jfox.vector_store.get_vector_store", return_value=bare_mock_vs):
                _edit_impl(
                    note_id=n.id,
                    content="updated once",
                    content_file=None,
                    title=None,
                    tags=None,
                    note_type=None,
                    source=None,
                    output_format="json",
                )
            data_clean = json.loads(capsys.readouterr().out)
            assert data_clean["success"] is True
            assert "vector_dimension_warning" not in data_clean

            # 2. 真实字符串告警在 JSON 与 table 模式均正确透出
            warn_vs = types.SimpleNamespace(
                add_or_update_note=lambda _note: False,
                last_dimension_warning="模型指纹失配：请执行 jfox index rebuild",
                last_embed_warning=None,
            )
            with patch("jfox.vector_store.get_vector_store", return_value=warn_vs):
                _edit_impl(
                    note_id=n.id,
                    content="updated twice",
                    content_file=None,
                    title=None,
                    tags=None,
                    note_type=None,
                    source=None,
                    output_format="json",
                )
            data_warn = json.loads(capsys.readouterr().out)
            assert data_warn["vector_dimension_warning"] == warn_vs.last_dimension_warning

    def test_custom_fallback_model_no_false_drift_and_no_fake_512_dim(
        self, tmp_path: Path, monkeypatch
    ):
        from jfox.cli import _resolve_readonly_runtime_identity

        # 未知自定义模型无 probe_dir → source=="fallback"
        fallback_prof = resolve_model_profile("org/custom-encoder-xl")
        assert fallback_prof.source == "fallback"

        # 同模型名 + 服务端 auto_probe 出的真实指纹 → 绝不误报漂移
        assert (
            detect_daemon_drift(
                "org/custom-encoder-xl",
                fallback_prof,
                "org/custom-encoder-xl",
                "9999aaaabbbbcccc",
            )
            is None
        )
        # 换模型名仍准确捕获漂移
        drift = detect_daemon_drift(
            "org/custom-encoder-xl",
            fallback_prof,
            "BAAI/bge-m3",
            "9999aaaabbbbcccc",
        )
        assert drift is not None and "BAAI/bge-m3" in drift

        # 未加载的真实 EmbeddingBackend 不得把未知自定义模型虚报为 512 维或猜测 fallback 指纹
        unloaded = EmbeddingBackend(model_name="org/custom-encoder-xl", device="cpu")
        rt = resolve_runtime_identity_from_backend(unloaded)
        assert rt.source == "config"
        assert rt.model == "org/custom-encoder-xl"
        assert rt.dimension is None
        assert rt.adapter_fingerprint is None

        # 只读运行态解析对未知 fallback 模型同样不伪造指纹或维度
        cfg = ZKConfig(base_dir=tmp_path, embedding_model="org/custom-encoder-xl")
        monkeypatch.setattr("jfox.cli.config", cfg)
        monkeypatch.setattr("jfox.embedding_backend._backend", None)
        monkeypatch.setattr("jfox.daemon.process.get_daemon_status", lambda: None)
        ro_rt = _resolve_readonly_runtime_identity()
        assert ro_rt.model == "org/custom-encoder-xl"
        assert ro_rt.adapter_fingerprint is None
        assert ro_rt.dimension is None

    def test_rebuild_zero_indexed_and_bm25_fail_fingerprint_persistence(
        self, tmp_path: Path, monkeypatch, capsys
    ):
        from jfox.cli import _index_impl

        cfg = ZKConfig(base_dir=tmp_path, embedding_model="Qwen/Qwen3-Embedding-0.6B")
        cfg.ensure_dirs()
        save_index_state(
            {
                "last_rebuild": "2026-12-26T00:00:00",
                "semantic": True,
                "notes": 2,
                "embedding_model": "BAAI/bge-m3",
                "adapter_fingerprint": "aaaa1111bbbb2222",
                "embedding_dimension": 1024,
            },
            cfg,
        )
        dummy_notes = [_make_note("n1"), _make_note("n2")]
        unloaded_backend = EmbeddingBackend(model_name="Qwen/Qwen3-Embedding-0.6B", device="cpu")

        monkeypatch.setattr("jfox.cli.config", cfg)
        monkeypatch.setattr("jfox.note.list_notes", lambda **_kw: dummy_notes)
        monkeypatch.setattr("jfox.embedding_backend.is_embedding_service_available", lambda: True)

        # 1. 非空库但 index_all() 返回 0（全量编码失败）→ 不虚报 semantic=True，也不写伪指纹
        fake_indexer_zero = types.SimpleNamespace(index_all=lambda: 0)
        fake_bm25_ok = types.SimpleNamespace(rebuild_from_notes=lambda _notes: True)
        with (
            patch("jfox.vector_store.get_vector_store", return_value=MagicMock()),
            patch("jfox.indexer.Indexer", return_value=fake_indexer_zero),
            patch("jfox.bm25_index.get_bm25_index", return_value=fake_bm25_ok),
            patch("jfox.embedding_backend.get_backend", return_value=unloaded_backend),
        ):
            _index_impl("rebuild", "json")
        capsys.readouterr()
        st_zero = load_index_state(cfg)
        assert st_zero is not None
        assert st_zero["semantic"] is False
        assert "embedding_model" not in st_zero

        # 2. count > 0 且后端已加载，但 BM25 重建失败 → 仍刷新向量指纹
        loaded_backend = EmbeddingBackend(model_name="Qwen/Qwen3-Embedding-0.6B", device="cpu")
        loaded_backend.model = object()
        loaded_backend._resolved_dim = 1024
        fake_indexer_ok = types.SimpleNamespace(index_all=lambda: 2)
        fake_bm25_fail = types.SimpleNamespace(rebuild_from_notes=lambda _notes: False)
        with (
            patch("jfox.vector_store.get_vector_store", return_value=MagicMock()),
            patch("jfox.indexer.Indexer", return_value=fake_indexer_ok),
            patch("jfox.bm25_index.get_bm25_index", return_value=fake_bm25_fail),
            patch("jfox.embedding_backend.get_backend", return_value=loaded_backend),
        ):
            _index_impl("rebuild", "json")
        capsys.readouterr()
        st_bm25_fail = load_index_state(cfg)
        assert st_bm25_fail is not None
        assert st_bm25_fail["embedding_model"] == "Qwen/Qwen3-Embedding-0.6B"
        assert st_bm25_fail["embedding_dimension"] == 1024

        # 3. rebuild-bm25 保留已落盘的向量指纹
        with patch("jfox.bm25_index.get_bm25_index", return_value=fake_bm25_ok):
            _index_impl("rebuild-bm25", "json")
        capsys.readouterr()
        st_after_bm25 = load_index_state(cfg)
        assert st_after_bm25 is not None
        assert st_after_bm25["semantic"] is False
        assert st_after_bm25["embedding_model"] == "Qwen/Qwen3-Embedding-0.6B"

    def test_reset_collection_dim_only_backend_clears_stale_fingerprint(self, tmp_path: Path):
        from jfox.vector_store import VectorStore

        zk_dir = tmp_path / ".zk"
        chroma_dir = zk_dir / "chroma"
        chroma_dir.mkdir(parents=True)
        save_index_state(
            {
                "last_rebuild": "2026-12-27T00:00:00",
                "semantic": True,
                "notes": 2,
                "embedding_model": "BAAI/bge-m3",
                "adapter_fingerprint": "aaaa1111bbbb2222",
                "embedding_dimension": 4,
            },
            types.SimpleNamespace(zk_dir=zk_dir),  # type: ignore[arg-type]
        )

        # 自定义仅提供维度的测试后端（无 model_name / adapter_fingerprint）
        class _DimOnlyBackend:
            dimension = 8

            def encode_document(self, text, *, title=None, content=None, daemon_only=False):
                return np.ones(8, dtype=np.float32)

        store = VectorStore(persist_directory=chroma_dir)
        coll = _MemoryCollection()
        store.collection = coll

        with patch("jfox.embedding_backend.get_backend", return_value=_DimOnlyBackend()):
            # 空集合写第 1 篇：清理陈旧 4 维模型指纹并记为 8 维
            assert store.add_note(_make_note("d1")) is True
            # 第 2 篇不得因陈旧 4 维指纹自锁
            assert store.add_note(_make_note("d2")) is True

        assert set(coll.rows) == {"d1", "d2"}
        st = load_index_state(types.SimpleNamespace(zk_dir=zk_dir))  # type: ignore[arg-type]
        assert st is not None
        assert "embedding_model" not in st
        assert st["embedding_dimension"] == 8

    def test_mount_sync_full_resets_and_surfaces_rejected_warning(self, tmp_path: Path):
        from jfox.mount.sync import execute_mount_sync
        from jfox.vector_store import VectorStore

        source_dir = tmp_path / "src_repo"
        source_dir.mkdir()
        note_file = source_dir / "20261227010000-hello.md"
        note_file.write_text(
            "---\nid: '20261227010000'\ntitle: Hello\ntype: permanent\n---\n\n# Hello\nBody\n",
            encoding="utf-8",
        )
        kb_root = tmp_path / "kb_root"
        entry = KnowledgeBaseEntry(
            name="team_ro",
            path=str(source_dir),
            created="2026-12-27",
            readonly=True,
            mount_type="dir",
        )
        mount_cfg = ZKConfig.for_entry(entry, kb_root=kb_root)
        chroma_dir = mount_cfg.chroma_dir
        chroma_dir.mkdir(parents=True)
        save_index_state(
            {
                "last_rebuild": "2026-12-26T00:00:00",
                "semantic": True,
                "notes": 1,
                "embedding_model": "BAAI/bge-m3",
                "adapter_fingerprint": "aaaa1111bbbb2222",
                "embedding_dimension": 4,
            },
            mount_cfg,
        )

        # 1. 增量写入遇到同维度指纹失配时，上浮 last_dimension_warning 与 --full 指引
        coll = _MemoryCollection()
        coll.rows["existing"] = [0.2, 0.2, 0.2, 0.2]
        store = VectorStore(persist_directory=chroma_dir)
        store.collection = coll
        reset_called = []

        def _fake_reset():
            reset_called.append(True)
            coll.rows.clear()
            store._invalidate_index_state_cache()
            return True

        store.reset_collection = _fake_reset  # type: ignore[method-assign]
        qwen = _StubModelBackend("Qwen/Qwen3-Embedding-0.6B", "cccc3333dddd4444", dim=4)
        fake_bm25 = types.SimpleNamespace(
            check_stale_and_reload=lambda: None,
            add_documents_batch=lambda _docs: 1,
            remove_documents_batch=lambda _ids: 0,
        )

        with patch("jfox.embedding_backend.get_backend", return_value=qwen):
            rep_fail = execute_mount_sync(
                entry,
                force_full=False,
                kb_root=kb_root,
                vector_store=store,
                bm25_index=fake_bm25,
                embed_available_fn=lambda: True,
            )
            assert any("vector upsert rejected" in e for e in rep_fail.errors)
            assert any("Qwen/Qwen3-Embedding-0.6B" in w for w in rep_fail.warnings)
            assert any("jfox mount sync --full team_ro" in w for w in rep_fail.warnings)

            # 2. --full（force_full=True）触发 reset_collection 并刷新挂载库指纹
            rep_ok = execute_mount_sync(
                entry,
                force_full=True,
                kb_root=kb_root,
                vector_store=store,
                bm25_index=fake_bm25,
                embed_available_fn=lambda: True,
            )
        assert reset_called == [True]
        assert rep_ok.errors == []
        st_after = load_index_state(mount_cfg)
        assert st_after is not None
        assert st_after["embedding_model"] == "Qwen/Qwen3-Embedding-0.6B"
        assert st_after["adapter_fingerprint"] == "cccc3333dddd4444"

    def test_mount_sync_full_interrupted_recovers_via_incremental_sync(self, tmp_path: Path):
        """#718 CR-1：--full 在 reset_collection 前先写 semantic_pending 检查点，中途崩溃后增量同步自动补全。"""
        from jfox.mount.state import load_mount_state
        from jfox.mount.sync import execute_mount_sync

        source_dir = tmp_path / "src_crash"
        source_dir.mkdir()
        (source_dir / "a.md").write_text(
            "---\nid: '20261227020001'\ntitle: NoteA\ntype: permanent\n---\n\nBody A\n",
            encoding="utf-8",
        )
        (source_dir / "b.md").write_text(
            "---\nid: '20261227020002'\ntitle: NoteB\ntype: permanent\n---\n\nBody B\n",
            encoding="utf-8",
        )
        kb_root = tmp_path / "kb_root_crash"
        entry = KnowledgeBaseEntry(
            name="crash_ro",
            path=str(source_dir),
            created="2026-12-27",
            readonly=True,
            mount_type="dir",
        )
        mount_cfg = ZKConfig.for_entry(entry, kb_root=kb_root)
        fake_bm25 = types.SimpleNamespace(
            check_stale_and_reload=lambda: None,
            add_documents_batch=lambda docs: len(docs),
            remove_documents_batch=lambda ids: len(ids),
        )

        # 1. 先完成一次基线同步，落盘干净的 mount_state.json（semantic_pending=[]）
        indexed_ids: set[str] = set()
        crash_on_second = False
        upsert_calls = 0

        class _InterruptibleStore:
            def reset_collection(self):
                # 断言 reset 执行时磁盘已先落盘 semantic_pending 检查点
                ckpt = load_mount_state(mount_cfg.zk_dir)
                assert ckpt is not None
                assert set(ckpt.semantic_pending) == {"a.md", "b.md"}
                indexed_ids.clear()
                return True

            def add_or_update_note(self, note):
                nonlocal upsert_calls
                upsert_calls += 1
                if crash_on_second and upsert_calls == 2:
                    raise KeyboardInterrupt("simulated Ctrl-C mid --full")
                indexed_ids.add(note.id)
                return True

            def delete_notes_batch(self, ids):
                return True

        store = _InterruptibleStore()
        qwen = _StubModelBackend("Qwen/Qwen3-Embedding-0.6B", "cccc3333dddd4444", dim=4)
        with patch("jfox.embedding_backend.get_backend", return_value=qwen):
            rep_init = execute_mount_sync(
                entry,
                force_full=False,
                kb_root=kb_root,
                vector_store=store,
                bm25_index=fake_bm25,
                embed_available_fn=lambda: True,
            )
            assert rep_init.errors == []
            assert indexed_ids == {"20261227020001", "20261227020002"}

            # 2. 执行 --full 但在第 2 篇模拟 KeyboardInterrupt 崩溃
            crash_on_second = True
            upsert_calls = 0
            with pytest.raises(KeyboardInterrupt, match="simulated Ctrl-C"):
                execute_mount_sync(
                    entry,
                    force_full=True,
                    kb_root=kb_root,
                    vector_store=store,
                    bm25_index=fake_bm25,
                    embed_available_fn=lambda: True,
                )
            # 此时仅回填了 1 篇，但 mount_state.json 保留了待补全检查点
            assert len(indexed_ids) == 1
            st_mid = load_mount_state(mount_cfg.zk_dir)
            assert st_mid is not None
            assert set(st_mid.semantic_pending) == {"a.md", "b.md"}

            # 3. 后续普通增量同步（force_full=False，模拟 daemon auto-sync）自动补齐全部缺失向量
            crash_on_second = False
            rep_recover = execute_mount_sync(
                entry,
                force_full=False,
                kb_root=kb_root,
                vector_store=store,
                bm25_index=fake_bm25,
                embed_available_fn=lambda: True,
            )
        assert rep_recover.errors == []
        assert indexed_ids == {"20261227020001", "20261227020002"}
        st_final = load_mount_state(mount_cfg.zk_dir)
        assert st_final is not None
        assert st_final.semantic_pending == []

    def test_mount_sync_full_aborts_reset_when_checkpoint_save_fails(self, tmp_path: Path):
        """#718 CR-1 fail-closed：落盘检查点失败时不得清空既有向量集合。"""
        from jfox.mount.sync import execute_mount_sync

        source_dir = tmp_path / "src_fail_ckpt"
        source_dir.mkdir()
        (source_dir / "a.md").write_text(
            "---\nid: '20261227020010'\ntitle: NoteA\ntype: permanent\n---\n\nBody A\n",
            encoding="utf-8",
        )
        kb_root = tmp_path / "kb_root_fail_ckpt"
        entry = KnowledgeBaseEntry(
            name="ckpt_fail_ro",
            path=str(source_dir),
            created="2026-12-27",
            readonly=True,
            mount_type="dir",
        )
        fake_bm25 = types.SimpleNamespace(
            check_stale_and_reload=lambda: None,
            add_documents_batch=lambda docs: len(docs),
            remove_documents_batch=lambda ids: len(ids),
        )
        reset_called = []

        class _GuardStore:
            def reset_collection(self):
                reset_called.append(True)
                return True

            def add_or_update_note(self, note):
                return True

            def delete_notes_batch(self, ids):
                return True

        store = _GuardStore()
        qwen = _StubModelBackend("Qwen/Qwen3-Embedding-0.6B", "cccc3333dddd4444", dim=4)
        with patch("jfox.embedding_backend.get_backend", return_value=qwen):
            execute_mount_sync(
                entry,
                force_full=False,
                kb_root=kb_root,
                vector_store=store,
                bm25_index=fake_bm25,
                embed_available_fn=lambda: True,
            )
            with patch("jfox.mount.sync.save_mount_state", return_value=False):
                rep = execute_mount_sync(
                    entry,
                    force_full=True,
                    kb_root=kb_root,
                    vector_store=store,
                    bm25_index=fake_bm25,
                    embed_available_fn=lambda: True,
                )
        assert reset_called == []
        assert any("pre-reset checkpoint" in e for e in rep.errors)
