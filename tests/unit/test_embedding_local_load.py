"""EmbeddingBackend 本地路径加载测试"""

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def _populate_complete_local_model_dir(model_dir: Path) -> None:
    """写入含权重与完整 SBERT modules.json/Pooling 配置的本地模型目录（满足 #731 守卫）。"""
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "config.json").write_text('{"model_type": "bert"}', encoding="utf-8")
    (model_dir / "model.safetensors").write_bytes(b"fake-weights")
    modules = [
        {"idx": 0, "name": "0", "path": "", "type": "sentence_transformers.models.Transformer"},
        {
            "idx": 1,
            "name": "1",
            "path": "1_Pooling",
            "type": "sentence_transformers.models.Pooling",
        },
        {
            "idx": 2,
            "name": "2",
            "path": "2_Normalize",
            "type": "sentence_transformers.models.Normalize",
        },
    ]
    (model_dir / "modules.json").write_text(json.dumps(modules), encoding="utf-8")
    pooling_dir = model_dir / "1_Pooling"
    pooling_dir.mkdir(parents=True, exist_ok=True)
    (pooling_dir / "config.json").write_text('{"pooling_mode_cls_token": true}', encoding="utf-8")


@pytest.fixture(autouse=True)
def _isolate_model_caches(monkeypatch, tmp_path: Path):
    """隔离宿主机 HF Hub 与 ~/.zettelkasten/.models 缓存，避免单测受宿主机真实缓存影响（#754）。"""
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf_home"))
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hf_hub"))
    monkeypatch.setenv("HUGGINGFACE_HUB_CACHE", str(tmp_path / "hf_hub"))
    monkeypatch.setattr("jfox.model_downloader._LOCAL_MODEL_DIR", tmp_path / ".models")


class TestEmbeddingLocalLoad:
    """测试本地模型目录加载"""

    @pytest.fixture
    def backend(self):
        from jfox.embedding_backend import EmbeddingBackend

        return EmbeddingBackend(device="cpu", model_name="sentence-transformers/all-MiniLM-L6-v2")

    def test_get_local_model_path_when_exists(self, backend, tmp_path):
        """本地目录存在有效模型文件时返回路径"""
        fake_local = tmp_path / ".models" / "sentence-transformers--all-MiniLM-L6-v2"
        fake_local.mkdir(parents=True)
        (fake_local / "config.json").write_text("{}")
        (fake_local / "model.safetensors").write_text("fake")

        with patch("jfox.model_downloader._LOCAL_MODEL_DIR", tmp_path / ".models"):
            result = backend._get_local_model_path()
            assert result is not None
            assert "all-MiniLM-L6-v2" in str(result)

    def test_get_local_model_path_when_not_exists(self, backend, tmp_path):
        """本地目录不存在时返回 None"""
        with patch("jfox.model_downloader._LOCAL_MODEL_DIR", tmp_path / ".models"):
            result = backend._get_local_model_path()
            assert result is None

    def test_get_local_model_path_empty_dir(self, backend, tmp_path):
        """本地目录存在但为空时返回 None"""
        fake_local = tmp_path / ".models" / "sentence-transformers--all-MiniLM-L6-v2"
        fake_local.mkdir(parents=True)

        with patch("jfox.model_downloader._LOCAL_MODEL_DIR", tmp_path / ".models"):
            result = backend._get_local_model_path()
            assert result is None

    def test_get_local_model_path_config_only(self, backend, tmp_path):
        """仅有 config.json 无权重文件时返回 None"""
        fake_local = tmp_path / ".models" / "sentence-transformers--all-MiniLM-L6-v2"
        fake_local.mkdir(parents=True)
        (fake_local / "config.json").write_text("{}")

        with patch("jfox.model_downloader._LOCAL_MODEL_DIR", tmp_path / ".models"):
            result = backend._get_local_model_path()
            assert result is None

    def test_get_local_model_path_weight_only(self, backend, tmp_path):
        """仅有权重文件无 config.json 时返回 None"""
        fake_local = tmp_path / ".models" / "sentence-transformers--all-MiniLM-L6-v2"
        fake_local.mkdir(parents=True)
        (fake_local / "model.safetensors").write_text("fake")

        with patch("jfox.model_downloader._LOCAL_MODEL_DIR", tmp_path / ".models"):
            result = backend._get_local_model_path()
            assert result is None

    def test_load_uses_local_path_when_available(self, backend, tmp_path):
        """本地目录存在且 SBERT 模块完整时优先使用本地路径加载"""
        mock_model = MagicMock()
        mock_model.get_sentence_embedding_dimension.return_value = 384
        fake_path = tmp_path / "local-model"
        _populate_complete_local_model_dir(fake_path)

        with patch.object(backend, "_get_local_model_path", return_value=fake_path):
            with patch(
                "sentence_transformers.SentenceTransformer", return_value=mock_model
            ) as mock_st:
                with patch.object(backend, "_check_daemon", return_value=False):
                    backend.load()
                    mock_st.assert_called_once_with(str(fake_path), device="cpu")

    def test_load_uses_model_name_when_no_local(self, backend):
        """本地目录不存在时使用模型名加载"""
        mock_model = MagicMock()
        mock_model.get_sentence_embedding_dimension.return_value = 384

        with patch.object(backend, "_get_local_model_path", return_value=None):
            # ensure_cached is on the new load() path; mock it so this test
            # stays hermetic (no real download attempts in CI).
            with patch("jfox.model_downloader.ModelDownloader") as mock_downloader:
                mock_downloader.return_value.ensure_cached.return_value = False
                with patch(
                    "sentence_transformers.SentenceTransformer", return_value=mock_model
                ) as mock_st:
                    with patch.object(backend, "_check_daemon", return_value=False):
                        backend.load()
                        mock_st.assert_called_once_with(
                            "sentence-transformers/all-MiniLM-L6-v2", device="cpu"
                        )


@pytest.fixture(autouse=True)
def _stub_sentence_transformers(monkeypatch):
    """Stub the sentence_transformers module when it is not installed.

    CI installs the real dependency, so this is a no-op there. Local dev
    venvs without the heavy ML stack can still run these tests: the stub
    lets attribute-level patches ("sentence_transformers.SentenceTransformer")
    resolve against an importable module.
    """
    import sys
    import types

    try:
        import sentence_transformers  # noqa: F401

        return
    except ImportError:
        pass
    stub = types.ModuleType("sentence_transformers")
    stub.SentenceTransformer = object
    monkeypatch.setitem(sys.modules, "sentence_transformers", stub)


class TestLoadFallsBackToModelDownloader:
    """load() must try ModelDownloader.ensure_cached() when local dir misses (#374)."""

    def _make_backend(self, monkeypatch):
        from jfox import embedding_backend as eb

        backend = eb.EmbeddingBackend()
        backend.model_name = "BAAI/bge-small-zh-v1.5"
        backend._resolved_device = "cpu"
        monkeypatch.setattr(eb.EmbeddingBackend, "_check_daemon", lambda self: False)
        return backend, eb

    def test_ensure_cached_called_when_local_missing(self, monkeypatch):
        backend, eb = self._make_backend(monkeypatch)
        monkeypatch.setattr(eb.EmbeddingBackend, "_get_local_model_path", lambda self: None)

        calls = []

        class FakeDownloader:
            def __init__(self, model_name):
                calls.append(model_name)

            def ensure_cached(self):
                return False  # all three fallbacks fail

        monkeypatch.setattr("jfox.model_downloader.ModelDownloader", FakeDownloader)

        class FakeST:
            def __init__(self, name, device=None):
                raise RuntimeError("network unreachable")

        monkeypatch.setattr("sentence_transformers.SentenceTransformer", FakeST)

        with pytest.raises(RuntimeError):
            backend.load()
        assert calls == ["BAAI/bge-small-zh-v1.5"]

    def test_load_uses_local_dir_after_download(self, monkeypatch, tmp_path, caplog):
        backend, eb = self._make_backend(monkeypatch)
        local_dir = tmp_path / "downloaded-model"
        _populate_complete_local_model_dir(local_dir)

        # 即使隔离 HF Hub 缓存中同时存在完整快照，完整的本地下载目录仍应优先加载
        hf_snap = (
            tmp_path / "hf_hub" / "models--BAAI--bge-small-zh-v1.5" / "snapshots" / "complete_snap"
        )
        _populate_complete_local_model_dir(hf_snap)

        # First probe misses, second probe (after download) hits
        probes = []

        def fake_local_path(self):
            probes.append(1)
            return local_dir if len(probes) > 1 else None

        monkeypatch.setattr(eb.EmbeddingBackend, "_get_local_model_path", fake_local_path)

        class FakeDownloader:
            def __init__(self, model_name):
                pass

            def ensure_cached(self):
                return True

        monkeypatch.setattr("jfox.model_downloader.ModelDownloader", FakeDownloader)

        loaded_with = []

        class FakeST:
            def __init__(self, name, device=None):
                loaded_with.append(name)

            def get_sentence_embedding_dimension(self):
                return 512

        monkeypatch.setattr("sentence_transformers.SentenceTransformer", FakeST)

        with caplog.at_level(logging.WARNING, logger="jfox.embedding_backend"):
            backend.load()
        assert loaded_with == [str(local_dir)]
        assert backend.dimension == 512
        assert not any("缺少完整的 SBERT" in rec.message for rec in caplog.records)

    def test_ensure_cached_true_but_no_local_dir_loads_by_name(self, monkeypatch):
        # ensure_cached() landed the model in the HF hub cache (not
        # ~/.zettelkasten/.models/): load() must fall through to a name-based
        # SentenceTransformer construction, which then reads the HF cache.
        backend, eb = self._make_backend(monkeypatch)
        monkeypatch.setattr(eb.EmbeddingBackend, "_get_local_model_path", lambda self: None)

        class FakeDownloader:
            def __init__(self, model_name):
                pass

            def ensure_cached(self):
                return True  # downloaded, but to the HF hub cache

        monkeypatch.setattr("jfox.model_downloader.ModelDownloader", FakeDownloader)

        loaded_with = []

        class FakeST:
            def __init__(self, name, device=None):
                loaded_with.append(name)

            def get_sentence_embedding_dimension(self):
                return 512

        monkeypatch.setattr("sentence_transformers.SentenceTransformer", FakeST)

        backend.load()
        assert loaded_with == ["BAAI/bge-small-zh-v1.5"]  # by name, not a path
        assert backend.dimension == 512
