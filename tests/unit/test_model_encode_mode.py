"""编码语义分流、Daemon HTTP 透传与调用方绑定单测（A3 / A4 / A5，#717）。

命名与 parametrize ID 刻意避开 conftest.py 的慢测关键词，确保全部用例进入 CI Fast。
"""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from fastapi.testclient import TestClient

from jfox.daemon import server as daemon_server
from jfox.daemon.client import DaemonClient
from jfox.embedding_backend import (
    EmbeddingBackend,
    encode_document_with_backend,
    encode_documents_with_backend,
    encode_query_with_backend,
)
from jfox.model_adapter import ModelProfile, prepare_encode_call, resolve_model_profile

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class TestPrepareEncodeCall:
    """覆盖 A3：查询/文档整形、空标题兜底、MRL 强制归一化与长度校验。"""

    def test_qwen3_retrieval_vs_doc_mode(self):
        profile = resolve_model_profile("Qwen/Qwen3-Embedding-0.6B")

        q_texts, q_kwargs = prepare_encode_call(profile, ["本地知识库架构"], mode="query")
        assert q_texts == ["本地知识库架构"]
        assert q_kwargs == {"prompt_name": "query", "normalize_embeddings": True}

        d_texts, d_kwargs = prepare_encode_call(profile, ["正文内容"], mode="document")
        assert d_texts == ["正文内容"]
        assert d_kwargs == {"normalize_embeddings": True}

    def test_gemma2_doc_template_renders_title_without_duplication_and_handles_blank(self):
        profile = resolve_model_profile("google/embeddinggemma-2")

        texts, kwargs = prepare_encode_call(
            profile,
            ["笔记标题\n正文段落", "仅正文", "空标题\n第二篇"],
            mode="document",
            titles=["笔记标题", None, "   "],
            contents=["正文段落", "仅正文", "第二篇"],
        )
        assert kwargs == {"normalize_embeddings": True}
        assert texts == [
            "title: 笔记标题 | text: 正文段落",
            "title: none | text: 仅正文",
            "title: none | text: 第二篇",
        ]

        # contents=None 时回退使用 texts[i]，无标题时填充 none
        fallback_texts, _ = prepare_encode_call(profile, ["单字符串正文"], mode="document")
        assert fallback_texts == ["title: none | text: 单字符串正文"]

    def test_missing_prompt_name_in_model_falls_back_gracefully(self):
        with_prefix = ModelProfile(
            model_id="org/prefix-fallback",
            query_prompt_name="missing_key",
            query_prefix="检索：",
        )
        texts, kwargs = prepare_encode_call(
            with_prefix,
            ["目标"],
            mode="query",
            available_prompts={"other_key": "..."},
        )
        assert texts == ["检索：目标"]
        assert "prompt_name" not in kwargs

        no_prefix = ModelProfile(model_id="org/no-prefix", query_prompt_name="missing_key")
        texts2, kwargs2 = prepare_encode_call(
            no_prefix,
            ["目标"],
            mode="query",
            available_prompts={"other_key": "..."},
        )
        assert texts2 == ["目标"]
        assert "prompt_name" not in kwargs2

        # ST 5.x 默认初始化 {"query": "", "document": ""}（空串）也必须视为缺失并回退 query_prefix
        st5_empty_prompts = resolve_model_profile("Qwen/Qwen3-Embedding-0.6B")
        texts3, kwargs3 = prepare_encode_call(
            st5_empty_prompts,
            ["目标"],
            mode="query",
            available_prompts={"query": "", "document": ""},
        )
        assert texts3[0].startswith("Instruct: Given a web search query")
        assert "prompt_name" not in kwargs3

    def test_mrl_truncate_dim_forces_l2_normalization(self):
        profile = ModelProfile(model_id="org/mrl-demo", truncate_dim=256)
        _, kwargs = prepare_encode_call(profile, ["hello"], mode="document")
        assert kwargs == {"truncate_dim": 256, "normalize_embeddings": True}

    def test_mismatched_titles_or_contents_raises_before_daemon_and_never_poisons(self):
        backend = EmbeddingBackend(model_name="BAAI/bge-m3", device="cpu")
        backend._use_daemon = True
        backend._daemon_client = MagicMock()

        with pytest.raises(ValueError, match="titles length"):
            backend.encode(["a", "b"], titles=["only-one"])
        with pytest.raises(ValueError, match="contents length"):
            backend.encode(["a", "b"], contents=["only-one"])

        # 未触发 daemon 调用且未毒化 _use_daemon 缓存
        backend._daemon_client.encode.assert_not_called()
        assert backend._use_daemon is True


class TestDaemonHttpContract:
    """覆盖 A4：/encode、/encode_single、/health 与 DaemonClient 双向透传。"""

    def test_server_endpoints_forward_mode_and_validate_lengths(self, monkeypatch):
        recorded = []

        class StubBackend:
            model_name = "Qwen/Qwen3-Embedding-0.6B"
            dimension = 4
            resolved_device = "cpu"
            adapter_fingerprint = "0123456789abcdef"

            def encode(
                self,
                texts,
                batch_size=32,
                *,
                mode="document",
                titles=None,
                contents=None,
            ):
                recorded.append(("encode", texts, batch_size, mode, titles, contents))
                return np.ones((len(texts), 4), dtype=np.float32)

            def encode_single(self, text, *, mode="document", title=None, content=None):
                recorded.append(("single", text, mode, title, content))
                return np.ones(4, dtype=np.float32)

        monkeypatch.setattr(daemon_server, "_backend", StubBackend())
        client = TestClient(daemon_server.app)

        # /health 携带 adapter_fingerprint 且保留旧字段
        h = client.get("/health")
        assert h.status_code == 200
        hdata = h.json()
        assert hdata["status"] == "ok"
        assert hdata["adapter_fingerprint"] == "0123456789abcdef"

        # 旧格式 /encode（无 mode）保持 200 且默认 document
        r1 = client.post("/encode", json={"texts": ["hello"]})
        assert r1.status_code == 200
        assert recorded[-1] == ("encode", ["hello"], 32, "document", None, None)

        # 新格式 /encode 透传 mode="query"
        r2 = client.post("/encode", json={"texts": ["ask"], "mode": "query"})
        assert r2.status_code == 200
        assert recorded[-1] == ("encode", ["ask"], 32, "query", None, None)

        # 新格式 /encode_single 透传 title/content
        r3 = client.post(
            "/encode_single",
            json={"text": "T\nC", "mode": "document", "title": "T", "content": "C"},
        )
        assert r3.status_code == 200
        assert recorded[-1] == ("single", "T\nC", "document", "T", "C")

        # 非法 mode 与长度错位均返回 422
        r_bad_mode = client.post("/encode", json={"texts": ["x"], "mode": "invalid"})
        assert r_bad_mode.status_code == 422
        r_bad_len = client.post("/encode", json={"texts": ["a", "b"], "titles": ["only-one"]})
        assert r_bad_len.status_code == 422

    def test_health_degraded_and_mock_fingerprint_guard(self, monkeypatch):
        client = TestClient(daemon_server.app)

        monkeypatch.setattr(daemon_server, "_backend", None)
        r_deg = client.get("/health")
        assert r_deg.status_code == 200
        assert r_deg.json()["status"] == "degraded"
        assert r_deg.json()["adapter_fingerprint"] is None

        # MagicMock 后端的 adapter_fingerprint 非 str 时安全降级为 None（不触发 ValidationError）
        mock_b = MagicMock()
        mock_b.model_name = "m"
        mock_b.dimension = 8
        mock_b.resolved_device = "cpu"
        monkeypatch.setattr(daemon_server, "_backend", mock_b)
        r_mock = client.get("/health")
        assert r_mock.status_code == 200
        assert r_mock.json()["adapter_fingerprint"] is None

    def test_daemon_client_payload_minimal_for_default_and_forwards_non_default(self, monkeypatch):
        sent_bodies = []

        class _FakeResp:
            def __init__(self, data):
                self._data = data

            def read(self):
                return json.dumps(self._data).encode("utf-8")

        def fake_urlopen(req, timeout=None):
            url = req if isinstance(req, str) else req.full_url
            if url.endswith("/health"):
                return _FakeResp(
                    {
                        "status": "ok",
                        "model": "m",
                        "dimension": 4,
                        "adapter_fingerprint": "abcd1234",
                    }
                )
            body = json.loads(req.data.decode("utf-8"))
            sent_bodies.append((url, body))
            if url.endswith("/encode_single"):
                return _FakeResp({"embedding": [0.1, 0.2, 0.3, 0.4], "dimension": 4})
            return _FakeResp({"embeddings": [[0.1, 0.2, 0.3, 0.4]], "dimension": 4})

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        dc = DaemonClient("http://127.0.0.1:18700")
        assert dc.available is True
        assert dc.adapter_fingerprint == "abcd1234"

        # 默认调用保持精简 payload
        dc.encode(["doc1"])
        assert sent_bodies[-1][1] == {"texts": ["doc1"], "batch_size": 32}

        # 非默认参数显式透传
        dc.encode(["ask1"], mode="query")
        assert sent_bodies[-1][1] == {"texts": ["ask1"], "batch_size": 32, "mode": "query"}

        dc.encode_single("T\nC", title="T", content="C")
        assert sent_bodies[-1][1] == {"text": "T\nC", "title": "T", "content": "C"}


class TestCallerModeBindingAndStubCompatibility:
    """覆盖 A5：业务调用方模式绑定 + 1-arg 旧测试桩与 MagicMock 安全兼容。"""

    def test_dispatch_helpers_protect_magicmock_and_one_arg_stubs(self):
        # 1. 无 spec 的 MagicMock 必须走 encode_single / encode，而非生成未配置子 Mock
        mm = MagicMock()
        mm.encode_single.return_value = np.array([1.0, 2.0], dtype=np.float32)
        mm.encode.return_value = np.array([[3.0, 4.0]], dtype=np.float32)

        v1 = encode_query_with_backend(mm, "hi")
        v2 = encode_document_with_backend(mm, "doc", title="t", content="c")
        v3 = encode_documents_with_backend(mm, ["doc"], titles=["t"], contents=["c"])
        assert v1.tolist() == [1.0, 2.0]
        assert v2.tolist() == [1.0, 2.0]
        assert v3.tolist() == [[3.0, 4.0]]
        mm.encode_query.assert_not_called()
        mm.encode_document.assert_not_called()
        mm.encode_documents.assert_not_called()

        # 2. 1-arg 旧测试桩（不接受 daemon_only）
        class OneArgStub:
            def __init__(self):
                self.seen = []

            def encode_single(self, text):
                self.seen.append(text)
                return np.array([0.5, 0.5], dtype=np.float32)

        stub = OneArgStub()
        assert encode_query_with_backend(stub, "q1").tolist() == [0.5, 0.5]
        assert encode_document_with_backend(stub, "d1", title="t", content="c").tolist() == [
            0.5,
            0.5,
        ]
        assert stub.seen == ["q1", "d1"]

        # 3. 真实 EmbeddingBackend 走对应语义方法且正确传递 mode
        real_b = EmbeddingBackend(model_name="Qwen/Qwen3-Embedding-0.6B", device="cpu")
        real_b._use_daemon = False
        fake_st = MagicMock()
        fake_st.prompts = {"query": "Instruct: ..."}
        fake_st.encode.return_value = np.array([[0.25, 0.75]], dtype=np.float32)
        real_b.model = fake_st
        real_b._resolved_profile = resolve_model_profile("Qwen/Qwen3-Embedding-0.6B")

        encode_query_with_backend(real_b, "提问")
        _, q_kw = fake_st.encode.call_args
        assert q_kw["prompt_name"] == "query"

        encode_document_with_backend(real_b, "标题\n正文", title="标题", content="正文")
        _, d_kw = fake_st.encode.call_args
        assert "prompt_name" not in d_kw

    def test_store_add_and_lookup_bind_distinct_modes(self, tmp_path):
        from jfox.models import Note, NoteType
        from jfox.vector_store import VectorStore

        calls = []

        class SpyBackend:
            def encode_query(self, q, *, daemon_only=False):
                calls.append(("ask", q, daemon_only))
                return np.array([1.0, 0.0], dtype=np.float32)

            def encode_document(self, text, *, title=None, content=None, daemon_only=False):
                calls.append(("doc", text, title, content, daemon_only))
                return np.array([1.0, 0.0], dtype=np.float32)

        spy = SpyBackend()
        store = VectorStore(persist_directory=tmp_path / "chroma")
        store.collection = MagicMock()
        store.collection.query.return_value = {
            "ids": [["n1"]],
            "documents": [["T\nC"]],
            "metadatas": [[{"title": "T"}]],
            "distances": [[0.1]],
        }

        now = datetime.now()
        note = Note(
            id="n1",
            title="T",
            content="C",
            type=NoteType.PERMANENT,
            created=now,
            updated=now,
        )
        with patch("jfox.embedding_backend.get_backend", return_value=spy):
            assert store.add_note(note) is True
            res = store.search("我的问题", top_k=1)

        assert len(res) == 1
        assert calls[0] == ("doc", "T\nC", "T", "C", False)
        assert calls[1] == ("ask", "我的问题", False)

    def test_dedup_similarity_and_import_bind_doc_mode(self, tmp_path):
        from jfox import dedup, performance, similarity

        seen = []

        class SpyBackend:
            model = object()

            def load(self):
                pass

            def encode_document(self, text, *, title=None, content=None, daemon_only=False):
                seen.append(("doc", text, title, content, daemon_only))
                return np.array([0.2, 0.8], dtype=np.float32)

            def encode_documents(
                self, texts, batch_size=32, *, titles=None, contents=None, daemon_only=False
            ):
                seen.append(
                    ("docs", list(texts), list(titles or []), list(contents or []), daemon_only)
                )
                return np.ones((len(texts), 2), dtype=np.float32)

        spy = SpyBackend()
        with patch("jfox.embedding_backend.get_backend", return_value=spy):
            vec = dedup._embed("候选项正文", daemon_only=True)
        assert vec is not None
        assert seen[-1] == ("doc", "候选项正文", None, None, True)

        # similarity.check_candidate 透传 title/content 与 daemon_only=True 走 encode_document
        from jfox.config import ZKConfig

        live = similarity.LiveRecords(
            ids=["n1", "n2"],
            titles=["A", "B"],
            matrix=np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32),
        )
        baseline = similarity.Baseline(
            model="mock",
            dimension=2,
            note_count=30,
            sampled=False,
            quantiles={"p50": 0.5, "p75": 0.7, "p90": 0.85, "p95": 0.9, "p99": 0.95},
            nn_values=np.array([0.1, 0.5, 0.9], dtype=np.float32),
            index_rebuilt_at=None,
            computed_at="2026-12-27T00:00:00",
        )
        res = similarity.check_candidate(
            ZKConfig(base_dir=tmp_path),
            "新标题",
            "新正文",
            records=live,
            baseline=baseline,
            backend=spy,
        )
        assert res["verdict"] in ("new", "gray", "covered")
        assert seen[-1] == ("doc", "新标题\n新正文", "新标题", "新正文", True)

        # performance.bulk_import_notes 透传 titles/contents 走 encode_documents
        fake_note = MagicMock()
        fake_note.id = "id1"
        fake_note.title = "导入标题"
        fake_note.content = "导入正文"
        fake_note.type.value = "permanent"
        fake_note.filepath = tmp_path / "id1.md"
        fake_note.tags = []
        fake_note.to_markdown.return_value = "---\n---\n导入正文"

        fake_vs = MagicMock()
        fake_vs.collection = MagicMock()
        fake_bm25 = MagicMock()
        with (
            patch("jfox.embedding_backend.get_backend", return_value=spy),
            patch("jfox.vector_store.get_vector_store", return_value=fake_vs),
            patch("jfox.bm25_index.get_bm25_index", return_value=fake_bm25),
            patch("jfox.note.create_note", return_value=fake_note),
        ):
            stats = performance.bulk_import_notes(
                [{"title": "导入标题", "content": "导入正文"}], show_progress=False
            )
        assert stats["imported"] == 1
        assert seen[-1] == ("docs", ["导入标题\n导入正文"], ["导入标题"], ["导入正文"], False)
