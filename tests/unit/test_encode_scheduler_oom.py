"""#776 长文本长度分桶切批、daemon CUDA OOM 拆半重试、客户端分级防护与显存回收单测。

文件名、类名、方法名与参数化 ID 刻意避开 tests/conftest.py 自动打标词，
确保全部用例进入 Fast CI（0 deselected）。
"""

from __future__ import annotations

import io
import json
import sys
import types
import urllib.error
from datetime import datetime
from pathlib import Path
from typing import Any, List
from unittest.mock import MagicMock

import numpy as np
import pytest
from fastapi.testclient import TestClient

from jfox.config import ZKConfig
from jfox.daemon import server as daemon_server
from jfox.daemon.client import DaemonClient, DaemonEncodeError
from jfox.embedding_backend import EmbeddingBackend
from jfox.encode_scheduler import (
    CudaOomSingleItemError,
    EncodeBudget,
    clear_cuda_cache,
    encode_with_oom_backoff,
    is_cuda_oom_error,
    maybe_release_cuda_cache,
    plan_length_bucketed_batches,
    query_cuda_memory_mb,
    resolve_encode_budget,
    restore_ordered_results,
    should_release_cuda_cache,
    sort_note_files_by_size_bucket,
    sort_notes_by_length_bucket,
)
from jfox.indexer import Indexer
from jfox.models import Note, NoteType
from jfox.vector_store import VectorStore, _resolve_backend_encode_budget

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class OutOfMemoryError(RuntimeError):
    """模拟 torch.cuda.OutOfMemoryError（无需导入 torch）。"""


def _make_note(note_id: str, title: str, content: str) -> Note:
    now = datetime(2026, 12, 31, 9, 0, 0)
    return Note(
        id=note_id,
        title=title,
        content=content,
        type=NoteType.PERMANENT,
        created=now,
        updated=now,
        tags=["t"],
    )


def _make_http_error(code: int, payload: Any) -> urllib.error.HTTPError:
    raw = json.dumps(payload).encode("utf-8") if not isinstance(payload, bytes) else payload
    return urllib.error.HTTPError(
        url="http://127.0.0.1:18700/encode",
        code=code,
        msg=f"HTTP {code}",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(raw),
    )


class TestBudgetAndBucketPlanning:
    """A1: 硬件自适应预算档位、粗分桶保序与双预算动态切批纯函数测试。"""

    def test_budget_tiers_adapt_to_device_and_vram(self):
        high = resolve_encode_budget("cuda", free_vram_mb=18_000, max_batch_size=32)
        mid = resolve_encode_budget("cuda:0", free_vram_mb=8_192, max_batch_size=32)
        low = resolve_encode_budget("cuda:1", free_vram_mb=3_072, max_batch_size=32)
        unknown_gpu = resolve_encode_budget("cuda", free_vram_mb=None, max_batch_size=32)
        cpu = resolve_encode_budget("cpu", free_vram_mb=None, max_batch_size=32)

        assert high.max_padded_chars > mid.max_padded_chars > low.max_padded_chars
        assert high.max_quadratic_score > mid.max_quadratic_score > low.max_quadratic_score
        assert unknown_gpu.max_quadratic_score < high.max_quadratic_score
        assert cpu.max_batch_size == 32
        assert cpu.max_padded_chars == 32_000

        # max_seq_length 转为 4 倍字符上限，短上下文模型（512）不被过度缩批
        b512 = resolve_encode_budget("cuda", free_vram_mb=16_000, max_seq_length=512)
        assert b512.max_seq_chars == 2048

        with pytest.raises(ValueError, match="at least 1"):
            resolve_encode_budget("cpu", max_batch_size=0)
        with pytest.raises(ValueError, match="at least 1"):
            resolve_encode_budget("cpu", max_batch_size=True)  # type: ignore[arg-type]

    def test_bucket_keeps_short_order_isolates_long_and_restores_indices(self):
        # 短文 <= 1024 保原序；长文按长度升序排尾并按双预算缩批/单篇隔离
        items = [
            ("s1", "a" * 300),
            ("huge1", "h" * 15_000),
            ("s2", "b" * 120),
            ("med1", "m" * 4_000),
            ("s3", "c" * 800),
            ("med2", "m" * 4_200),
            ("huge2", "h" * 20_000),
        ]
        budget = resolve_encode_budget("cuda", free_vram_mb=16_000, max_batch_size=32)
        planned = plan_length_bucketed_batches(items, lambda pair: len(pair[1]), budget)

        # 第一批全是短文且严格保留原始顺序 s1 -> s2 -> s3
        assert [pair[0] for _, pair in planned[0]] == ["s1", "s2", "s3"]
        # 两个 4K 中长文可合并在中间组，两个超长 15K / 20K 必须各自单篇隔离
        flat_ids = [[pair[0] for _, pair in grp] for grp in planned]
        assert flat_ids[1] == ["med1", "med2"]
        assert flat_ids[2] == ["huge1"]
        assert flat_ids[3] == ["huge2"]

        # 按 orig_idx 精确还原输入顺序
        outputs = [[f"vec:{pair[0]}" for _, pair in grp] for grp in planned]
        restored = restore_ordered_results(planned, outputs)
        assert restored == [f"vec:{pair[0]}" for pair in items]

    def test_bucket_handles_empty_and_extreme_single_item(self):
        budget = EncodeBudget(max_batch_size=4, max_padded_chars=2_000, max_quadratic_score=100_000)
        assert plan_length_bucketed_batches([], len, budget) == []

        # 单篇远超双预算时仍形成独立 1 元素批，不丢弃、不死循环
        planned = plan_length_bucketed_batches(["x" * 100_000, "ok"], len, budget)
        assert [[item for _, item in grp] for grp in planned] == [["ok"], ["x" * 100_000]]

    def test_sort_files_and_notes_by_coarse_buckets(self, tmp_path: Path):
        f_short_a = tmp_path / "a.md"
        f_huge = tmp_path / "b.md"
        f_short_c = tmp_path / "c.md"
        f_med = tmp_path / "d.md"
        f_missing = tmp_path / "missing.md"

        f_short_a.write_text("x" * 500, encoding="utf-8")
        f_huge.write_text("y" * 15_000, encoding="utf-8")
        f_short_c.write_text("z" * 100, encoding="utf-8")
        f_med.write_text("m" * 4_000, encoding="utf-8")

        ordered = sort_note_files_by_size_bucket(
            [f_short_a, f_huge, f_short_c, f_med, f_missing], short_bytes=2048
        )
        # 短文件（含 stat 失败兜底）保持原相对顺序，大文件按字节升序排尾
        assert ordered == [f_short_a, f_short_c, f_missing, f_med, f_huge]

        notes = [
            _make_note("n1", "T1", "a" * 200),
            _make_note("n2", "T2", "b" * 9_000),
            _make_note("n3", "T3", "c" * 50),
            _make_note("n4", "T4", "d" * 3_000),
        ]
        ordered_notes = sort_notes_by_length_bucket(
            notes, lambda n: len(n.content), short_chars=1024
        )
        assert [n.id for n in ordered_notes] == ["n1", "n3", "n4", "n2"]


class TestOomBackoffAndCacheRelease:
    """A2: OOM 识别、迭代拆半状态机与 CUDA 缓存回收判定纯函数测试。"""

    def test_oom_classifier_matches_cuda_oom_and_rejects_unrelated_errors(self):
        assert is_cuda_oom_error(OutOfMemoryError("CUDA out of memory. Tried to allocate 4.96 GiB"))
        assert is_cuda_oom_error(RuntimeError("CUDA out of memory"))
        assert is_cuda_oom_error(RuntimeError("CUBLAS_STATUS_ALLOC_FAILED when calling cublas"))
        assert not is_cuda_oom_error(CudaOomSingleItemError("already terminal"))
        assert not is_cuda_oom_error(ValueError("CUDA out of memory"))
        assert not is_cuda_oom_error(RuntimeError("normal runtime bug"))

    def test_backoff_splits_down_to_isolate_poison_len_and_preserves_order(self):
        # 16 条里第 13 条（index 12）要求单篇独立编码，其余可整批通过
        texts = [f"doc-{i}" for i in range(16)]
        texts[12] = "HUGE-DOC-12"
        seen_calls: List[tuple[int, int]] = []
        cache_clears = 0

        def fake_encode(sub_texts, cur_bs, sub_titles, sub_contents):
            seen_calls.append((len(sub_texts), cur_bs))
            if len(sub_texts) > 1 and "HUGE-DOC-12" in sub_texts:
                raise OutOfMemoryError("CUDA out of memory")
            return np.array(
                [[float(texts.index(t)), float(len(t))] for t in sub_texts],
                dtype=np.float32,
            )

        def fake_clear():
            nonlocal cache_clears
            cache_clears += 1

        arr, had_oom = encode_with_oom_backoff(
            texts,
            batch_size=16,
            encode_fn=fake_encode,
            clear_cache_fn=fake_clear,
        )
        assert had_oom is True
        assert cache_clears >= 4  # 16 -> 8 -> 4 -> 2 -> 1 至少 4 次清缓存
        assert arr.shape == (16, 2)
        assert arr[:, 0].tolist() == [float(i) for i in range(16)]
        # 左半区 8 条一次成功，无需拆解
        assert (8, 8) in seen_calls
        assert (1, 1) in seen_calls

    def test_backoff_raises_single_item_error_and_rethrows_non_oom_immediately(self):
        clears = 0

        def always_oom(sub_texts, cur_bs, *_):
            raise OutOfMemoryError("CUDA out of memory")

        def inc_clear():
            nonlocal clears
            clears += 1

        with pytest.raises(CudaOomSingleItemError, match="batch_size=1"):
            encode_with_oom_backoff(
                ["mega-text"],
                batch_size=32,
                encode_fn=always_oom,
                clear_cache_fn=inc_clear,
            )
        assert clears == 1

        # 非 OOM 错误零重试、不清缓存直接上抛
        non_oom_calls = 0
        non_oom_clears = 0

        def non_oom(sub_texts, cur_bs, *_):
            nonlocal non_oom_calls
            non_oom_calls += 1
            raise ValueError("bad input payload")

        with pytest.raises(ValueError, match="bad input payload"):
            encode_with_oom_backoff(
                ["a", "b"],
                batch_size=2,
                encode_fn=non_oom,
                clear_cache_fn=lambda: None,
            )
        assert non_oom_calls == 1
        assert non_oom_clears == 0

    def test_cache_release_policy_and_fake_torch_integration(self, monkeypatch):
        mib = 1024 * 1024
        assert should_release_cuda_cache(2000 * mib, 2200 * mib, had_oom=False) is False
        assert should_release_cuda_cache(2000 * mib, 2600 * mib, had_oom=False) is True
        assert should_release_cuda_cache(2000 * mib, 2000 * mib, had_oom=True) is True

        empty_calls = 0
        fake_cuda = types.SimpleNamespace(
            is_available=lambda: True,
            mem_get_info=lambda idx: (16_000 * mib, 22_528 * mib),
            memory_allocated=lambda idx: 2_200 * mib,
            memory_reserved=lambda idx: 16_800 * mib,
            empty_cache=lambda: _inc(),
        )

        def _inc():
            nonlocal empty_calls
            empty_calls += 1

        fake_torch = types.SimpleNamespace(cuda=fake_cuda)
        monkeypatch.setitem(sys.modules, "torch", fake_torch)

        assert query_cuda_memory_mb("cuda:0") == (16_000, 22_528)
        assert query_cuda_memory_mb("cpu") == (None, None)
        assert maybe_release_cuda_cache("cuda", had_oom=False) is True
        assert empty_calls == 1
        assert clear_cuda_cache("cuda") is True
        assert empty_calls == 2
        assert maybe_release_cuda_cache("cpu", had_oom=True) is False


class TestDaemonEndpointOomAndHealth:
    """A3: daemon /encode 拆半自愈、单篇 507 隔离与 /health 可选显存字段测试。"""

    def test_daemon_endpoint_splits_on_oom_and_returns_200(self, monkeypatch):
        calls: List[int] = []
        cache_clears: List[str] = []
        release_flags: List[bool] = []

        class _FlakyCudaBackend:
            model_name = "BAAI/bge-m3"
            dimension = 4
            resolved_device = "cuda"
            adapter_fingerprint = "fp11223344556677"

            def encode(self, texts, batch_size=32, *, mode="document", titles=None, contents=None):
                calls.append(len(texts))
                if len(texts) > 2:
                    raise OutOfMemoryError("CUDA out of memory")
                return np.array(
                    [[float(len(t)), 1.0, 0.0, 0.0] for t in texts],
                    dtype=np.float32,
                )

        monkeypatch.setattr(daemon_server, "_backend", _FlakyCudaBackend())
        monkeypatch.setattr(
            "jfox.encode_scheduler.clear_cuda_cache",
            lambda dev=None: cache_clears.append(str(dev)) or True,
        )
        monkeypatch.setattr(
            "jfox.encode_scheduler.maybe_release_cuda_cache",
            lambda dev=None, *, had_oom=False, **kw: release_flags.append(had_oom) or True,
        )

        client = TestClient(daemon_server.app)
        resp = client.post(
            "/encode",
            json={"texts": ["a", "bb", "ccc", "dddd"], "batch_size": 4},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert [row[0] for row in body["embeddings"]] == [1.0, 2.0, 3.0, 4.0]
        assert calls == [4, 2, 2]
        assert len(cache_clears) == 1
        assert release_flags == [True]

    def test_daemon_endpoint_returns_507_when_single_item_still_ooms(self, monkeypatch):
        class _AlwaysOomBackend:
            model_name = "BAAI/bge-m3"
            dimension = 4
            resolved_device = "cuda"
            adapter_fingerprint = "fp11223344556677"

            def encode(self, texts, batch_size=32, *, mode="document", titles=None, contents=None):
                raise OutOfMemoryError("CUDA out of memory")

            def encode_single(self, text, *, mode="document", title=None, content=None):
                raise OutOfMemoryError("CUDA out of memory")

        monkeypatch.setattr(daemon_server, "_backend", _AlwaysOomBackend())
        monkeypatch.setattr("jfox.encode_scheduler.clear_cuda_cache", lambda dev=None: True)
        monkeypatch.setattr(
            "jfox.encode_scheduler.maybe_release_cuda_cache", lambda dev=None, **kw: True
        )

        client = TestClient(daemon_server.app)
        r_group = client.post("/encode", json={"texts": ["mega"], "batch_size": 4})
        assert r_group.status_code == 507
        assert r_group.json()["detail"]["code"] == "cuda_oom"

        r_single = client.post("/encode_single", json={"text": "mega"})
        assert r_single.status_code == 507
        assert r_single.json()["detail"]["code"] == "cuda_oom"

    def test_daemon_endpoint_health_reports_optional_vram_and_degrades_safely(self, monkeypatch):
        class _CudaStub:
            model_name = "BAAI/bge-m3"
            dimension = 1024
            resolved_device = "cuda"
            adapter_fingerprint = "abcd1234abcd1234"

        monkeypatch.setattr(daemon_server, "_backend", _CudaStub())
        monkeypatch.setattr(
            "jfox.encode_scheduler.query_cuda_memory_mb", lambda dev: (17_500, 22_528)
        )
        client = TestClient(daemon_server.app)

        r_ok = client.get("/health")
        assert r_ok.status_code == 200
        data = r_ok.json()
        assert data["vram_free_mb"] == 17_500
        assert data["vram_total_mb"] == 22_528

        # 降级态返回 None，兼容旧协议
        monkeypatch.setattr(daemon_server, "_backend", None)
        r_deg = client.get("/health")
        assert r_deg.status_code == 200
        assert r_deg.json()["vram_free_mb"] is None
        assert r_deg.json()["vram_total_mb"] is None

    def test_daemon_endpoint_load_sets_expandable_segments_only_on_linux(self, monkeypatch):
        class _DummyBackend:
            model_name = "m"
            _resolved_device = "cpu"
            _resolved_dim = 4

            def load(self):
                pass

        # 隔离 _load_model() 对全局 _backend 与环境变量的写入，避免污染同进程其他测试
        monkeypatch.setattr(daemon_server, "_backend", None)
        monkeypatch.setenv("JFOX_DAEMON_PROCESS", "")
        monkeypatch.delenv("JFOX_DAEMON_PROCESS", raising=False)
        monkeypatch.setenv("PYTORCH_CUDA_ALLOC_CONF", "")
        monkeypatch.delenv("PYTORCH_CUDA_ALLOC_CONF", raising=False)
        monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: _DummyBackend())
        monkeypatch.setattr("jfox.embedding_backend.reset_backend", lambda: None)

        # Linux 未配置时自动设默认值
        monkeypatch.setattr(daemon_server.sys, "platform", "linux")
        daemon_server._load_model()
        assert daemon_server.os.environ.get("PYTORCH_CUDA_ALLOC_CONF") == "expandable_segments:True"

        # 用户已显式配置时不覆盖
        monkeypatch.setenv("PYTORCH_CUDA_ALLOC_CONF", "max_split_size_mb:128")
        daemon_server._load_model()
        assert daemon_server.os.environ.get("PYTORCH_CUDA_ALLOC_CONF") == "max_split_size_mb:128"

        # 非 Linux（如 Windows）不设置
        monkeypatch.setattr(daemon_server.sys, "platform", "win32")
        monkeypatch.delenv("PYTORCH_CUDA_ALLOC_CONF", raising=False)
        daemon_server._load_model()
        assert "PYTORCH_CUDA_ALLOC_CONF" not in daemon_server.os.environ


class TestClientGuardAndFallback:
    """A4: DaemonClient 错误分级与 EmbeddingBackend 防永久降级本地重载测试。"""

    def test_client_guard_classifies_http_errors_and_caches_health_vram(self, monkeypatch):
        class _HealthResp:
            def read(self):
                return json.dumps(
                    {
                        "status": "ok",
                        "model": "BAAI/bge-m3",
                        "dimension": 1024,
                        "device": "cuda",
                        "adapter_fingerprint": "fp00112233445566",
                        "vram_free_mb": 16_200,
                        "vram_total_mb": 22_528,
                    }
                ).encode("utf-8")

        monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: _HealthResp())
        dc = DaemonClient("http://127.0.0.1:18700")
        assert dc.available is True
        assert dc.device == "cuda"
        assert dc.vram_free_mb == 16_200
        assert dc.vram_total_mb == 22_528

        # HTTP 507 -> DaemonEncodeError(retryable_split=True, error_code="cuda_oom")
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda req, timeout=None: (_ for _ in ()).throw(
                _make_http_error(507, {"detail": {"code": "cuda_oom", "message": "oom"}})
            ),
        )
        with pytest.raises(DaemonEncodeError) as e507:
            dc.encode(["x"])
        assert e507.value.status_code == 507
        assert e507.value.error_code == "cuda_oom"
        assert e507.value.retryable_split is True

        # HTTP 500 -> DaemonEncodeError(retryable_split=True)
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda req, timeout=None: (_ for _ in ()).throw(
                _make_http_error(500, {"detail": "Internal Server Error"})
            ),
        )
        with pytest.raises(DaemonEncodeError) as e500:
            dc.encode(["x", "y"])
        assert e500.value.status_code == 500
        assert e500.value.retryable_split is True

        # HTTP 422 -> DaemonEncodeError(retryable_split=False)
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda req, timeout=None: (_ for _ in ()).throw(
                _make_http_error(422, {"detail": "bad mode"})
            ),
        )
        with pytest.raises(DaemonEncodeError) as e422:
            dc.encode(["x"])
        assert e422.value.status_code == 422
        assert e422.value.retryable_split is False

        # HTTP 503 (degraded daemon) 原样抛出 HTTPError，保留回退本地契约
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda req, timeout=None: (_ for _ in ()).throw(
                _make_http_error(503, {"detail": "embedding model unavailable"})
            ),
        )
        with pytest.raises(urllib.error.HTTPError) as e503:
            dc.encode(["x"])
        assert e503.value.code == 503

    def test_client_guard_splits_on_500_and_never_poisons_daemon_or_loads_local(self):
        backend = EmbeddingBackend(model_name="BAAI/bge-m3", device="cpu")
        backend._use_daemon = True
        load_calls: List[int] = []
        backend.load = lambda: load_calls.append(1)  # type: ignore[method-assign]

        sent_lens: List[int] = []

        class _OldDaemonClient:
            def encode(self, texts, batch_size=32, **kw):
                sent_lens.append(len(texts))
                if len(texts) > 1:
                    raise DaemonEncodeError(
                        "HTTP 500 OOM",
                        status_code=500,
                        error_code="cuda_oom",
                        retryable_split=True,
                    )
                return np.array([[float(len(texts[0])), 1.0]], dtype=np.float32)

        backend._daemon_client = _OldDaemonClient()
        res = backend.encode(["a", "bb", "ccc", "dddd"], batch_size=4)
        assert res[:, 0].tolist() == [1.0, 2.0, 3.0, 4.0]
        assert backend._use_daemon is True
        assert load_calls == []
        assert sent_lens[0] == 4
        assert sent_lens.count(1) == 4

    def test_client_guard_single_507_raises_without_disabling_daemon_or_loading_local(self):
        backend = EmbeddingBackend(model_name="BAAI/bge-m3", device="cpu")
        backend._use_daemon = True
        load_calls: List[int] = []
        backend.load = lambda: load_calls.append(1)  # type: ignore[method-assign]

        client = MagicMock()
        client.encode.side_effect = DaemonEncodeError(
            "single text OOM",
            status_code=507,
            error_code="cuda_oom",
            retryable_split=True,
        )
        backend._daemon_client = client

        with pytest.raises(DaemonEncodeError) as exc_info:
            backend.encode(["mega-note"], batch_size=1)

        assert exc_info.value.status_code == 507
        assert backend._use_daemon is True
        assert load_calls == []

    def test_client_guard_503_and_connection_error_still_fall_back_to_local(self):
        class _LocalSentinel(Exception):
            pass

        for err in (
            _make_http_error(503, {"detail": "embedding model unavailable"}),
            urllib.error.URLError("connection refused"),
        ):
            backend = EmbeddingBackend(model_name="BAAI/bge-m3", device="cpu")
            backend._use_daemon = True
            client = MagicMock()
            client.encode.side_effect = err
            backend._daemon_client = client

            load_calls: List[int] = []

            def _fail_load(_calls=load_calls):
                _calls.append(1)
                raise _LocalSentinel()

            backend.load = _fail_load  # type: ignore[method-assign]

            with pytest.raises(_LocalSentinel):
                backend.encode(["hello"])
            assert load_calls == [1]
            assert backend._use_daemon is False

    def test_client_guard_local_cuda_encode_splits_on_oom_and_releases_cache(self, monkeypatch):
        backend = EmbeddingBackend(model_name="BAAI/bge-m3", device="cuda")
        backend._use_daemon = False
        backend._resolved_device = "cuda"

        calls: List[int] = []
        clears: List[str] = []
        releases: List[bool] = []

        class _FakeStModel:
            prompts = None

            def encode(self, sub_texts, batch_size=32, **kw):
                calls.append(len(sub_texts))
                if len(sub_texts) > 2:
                    raise OutOfMemoryError("CUDA out of memory")
                return np.array([[float(len(t)), 0.5] for t in sub_texts], dtype=np.float32)

        backend.model = _FakeStModel()
        monkeypatch.setattr(
            "jfox.encode_scheduler.clear_cuda_cache",
            lambda dev=None: clears.append(str(dev)) or True,
        )
        monkeypatch.setattr(
            "jfox.encode_scheduler.maybe_release_cuda_cache",
            lambda dev=None, *, had_oom=False, **kw: releases.append(had_oom) or True,
        )

        out = backend.encode(["a", "bb", "ccc", "dddd"], batch_size=4)
        assert out[:, 0].tolist() == [1.0, 2.0, 3.0, 4.0]
        assert calls == [4, 2, 2]
        assert clears == ["cuda"]
        assert releases == [True]


class TestStoreAndIndexerMixedLengths:
    """A5: VectorStore 与 Indexer 混合长短笔记动态拆批、单篇 507 容错及预算探测测试。"""

    def test_resolve_budget_from_daemon_client_without_torch_or_load(self):
        backend = EmbeddingBackend(model_name="BAAI/bge-m3", device="cpu")
        backend._use_daemon = True
        dc = DaemonClient("http://127.0.0.1:18700")
        dc._device = "cuda"
        dc._vram_free_mb = 18_000
        backend._daemon_client = dc

        budget = _resolve_backend_encode_budget(backend, 32)
        assert budget.max_padded_chars == 36_000
        assert budget.max_quadratic_score == 100_000_000
        assert backend.model is None

        # MagicMock 客户端安全回退默认档，不触发误读属性
        backend._daemon_client = MagicMock()
        mock_budget = _resolve_backend_encode_budget(backend, 32)
        assert mock_budget.max_padded_chars == 32_000

    def test_store_splits_mixed_lengths_and_isolates_single_daemon_507(self, tmp_path: Path):
        recorded_lots: List[List[int]] = []

        class _MixedLenBackend:
            model_name = "BAAI/bge-m3"
            adapter_fingerprint = "fp99887766554433"
            dimension = 4
            _resolved_dim = 4
            _use_daemon = True
            model = None

            class _FakeClient:
                device = "cuda"
                vram_free_mb = 16_000

            _daemon_client = _FakeClient()

            def encode_documents(
                self, texts, batch_size=32, *, titles=None, contents=None, daemon_only=False
            ):
                recorded_lots.append([len(t) for t in texts])
                if len(texts) == 1 and "POISON-OOM" in texts[0]:
                    raise DaemonEncodeError(
                        "single mega note OOM",
                        status_code=507,
                        error_code="cuda_oom",
                        retryable_split=True,
                    )
                return np.ones((len(texts), 4), dtype=np.float32) * 0.5

            def encode_document(self, text, **_kw):
                raise AssertionError(
                    "single-item DaemonEncodeError must not retry via single fallback"
                )

        notes = [
            _make_note("s1", "S1", "short body 1"),
            _make_note("huge_ok", "H1", "x" * 12_000),
            _make_note("s2", "S2", "short body 2"),
            _make_note("huge_oom", "H2", "POISON-OOM " + "y" * 14_000),
            _make_note("s3", "S3", "short body 3"),
        ]
        backend = _MixedLenBackend()
        with VectorStore(persist_directory=tmp_path / "chroma", backend=backend) as store:
            res = store.upsert_notes_batch(notes, batch_size=32, skip_delete=True)
            assert res.aborted_reason is None
            assert res.succeeded_ids == ["s1", "s2", "s3", "huge_ok"]
            assert [f["id"] for f in res.failed] == ["huge_oom"]
            # 三组：短文合批（3 篇）+ 2 篇超长各自独立单篇批，无长短混批
            assert [len(lot) for lot in recorded_lots] == [3, 1, 1]

    def test_indexer_full_rebuild_groups_short_files_before_huge_files(self, tmp_path: Path):
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        perm = cfg.notes_dir / "permanent"
        perm.mkdir(parents=True, exist_ok=True)

        # 刻意让大文件按字母序排在前面，验证全量重建会先处理全部短文件再单独处理大文件
        specs = [
            ("20261231000001", "A-Huge", "H" * 12_000),
            ("20261231000002", "B-Short", "short 1"),
            ("20261231000003", "C-Short", "short 2"),
            ("20261231000004", "D-Short", "short 3"),
        ]
        for nid, title, body in specs:
            (perm / f"{nid}-{title.lower()}.md").write_text(
                f"---\nid: '{nid}'\ntitle: {title}\ntype: permanent\n"
                f"created: '2026-12-31T08:00:00'\nupdated: '2026-12-31T08:00:00'\n"
                f"tags: [t]\n---\n\n{body}\n",
                encoding="utf-8",
            )

        call_shapes: List[int] = []

        class _RecordingBackend:
            model_name = "BAAI/bge-m3"
            adapter_fingerprint = "fp12341234123412"
            dimension = 4
            _resolved_dim = 4
            model = object()
            resolved_device = "cpu"

            def encode_documents(self, texts, batch_size=32, **_kw):
                call_shapes.append(len(texts))
                return np.ones((len(texts), 4), dtype=np.float32) * 0.5

        with VectorStore(persist_directory=cfg.chroma_dir, backend=_RecordingBackend()) as store:
            indexer = Indexer(cfg, store)
            report = indexer.rebuild_index(force=True, batch_size=32, quiet=True)
            assert report.indexed == 4
            assert report.failed == 0
            # 3 篇短文合 1 批 + 1 篇 12K 超长文单独 1 批
            assert call_shapes == [3, 1]
