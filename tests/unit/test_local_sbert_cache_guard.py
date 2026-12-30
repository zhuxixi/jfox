"""Unit tests for #731 SBERT modules completeness check and legacy local cache guard.

Naming intentionally avoids conftest.py slow/model auto-marker substrings so every
test runs in CI Fast.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from jfox.embedding_backend import EmbeddingBackend
from jfox.model_downloader import (
    ModelDownloader,
    _resolve_hf_hub_cache_dir,
    find_hf_hub_snapshot_dir,
    has_complete_sbert_modules,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _write_basic_model_dir(model_dir: Path) -> None:
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "config.json").write_text('{"model_type": "xlm-roberta"}', encoding="utf-8")
    (model_dir / "model.safetensors").write_bytes(b"weights")


def _write_complete_sbert_modules(model_dir: Path, *, with_dense: bool = False) -> None:
    modules = [
        {"idx": 0, "name": "0", "path": "", "type": "sentence_transformers.models.Transformer"},
        {
            "idx": 1,
            "name": "1",
            "path": "1_Pooling",
            "type": "sentence_transformers.models.Pooling",
        },
    ]
    if with_dense:
        modules.append(
            {"idx": 2, "name": "2", "path": "2_Dense", "type": "sentence_transformers.models.Dense"}
        )
    modules.append(
        {
            "idx": len(modules),
            "name": str(len(modules)),
            "path": f"{len(modules)}_Normalize",
            "type": "sentence_transformers.models.Normalize",
        }
    )
    (model_dir / "modules.json").write_text(json.dumps(modules), encoding="utf-8")
    pooling_dir = model_dir / "1_Pooling"
    pooling_dir.mkdir(parents=True, exist_ok=True)
    (pooling_dir / "config.json").write_text('{"pooling_mode_cls_token": true}', encoding="utf-8")
    if with_dense:
        dense_dir = model_dir / "2_Dense"
        dense_dir.mkdir(parents=True, exist_ok=True)
        (dense_dir / "config.json").write_text('{"in_features": 16}', encoding="utf-8")
        (dense_dir / "model.safetensors").write_bytes(b"dense-weights")


class TestHasCompleteSbertModules:
    """A4: pure validation of SBERT modules.json and referenced submodule files."""

    def test_missing_or_broken_modules_json_returns_false(self, tmp_path: Path):
        model_dir = tmp_path / "m"
        _write_basic_model_dir(model_dir)
        assert has_complete_sbert_modules(model_dir) is False

        (model_dir / "modules.json").write_text("{invalid json", encoding="utf-8")
        assert has_complete_sbert_modules(model_dir) is False

        (model_dir / "modules.json").write_text(
            json.dumps([{"path": "../escape", "type": "sentence_transformers.models.Pooling"}]),
            encoding="utf-8",
        )
        assert has_complete_sbert_modules(model_dir) is False

    def test_complete_pooling_and_normalize_returns_true(self, tmp_path: Path):
        model_dir = tmp_path / "bge"
        _write_basic_model_dir(model_dir)
        _write_complete_sbert_modules(model_dir)
        assert has_complete_sbert_modules(model_dir) is True

        # Removing 1_Pooling/config.json invalidates the SBERT modules bundle.
        (model_dir / "1_Pooling" / "config.json").unlink()
        assert has_complete_sbert_modules(model_dir) is False

    def test_dense_submodule_requires_config_and_nonempty_weight(self, tmp_path: Path):
        model_dir = tmp_path / "dense_model"
        _write_basic_model_dir(model_dir)
        _write_complete_sbert_modules(model_dir, with_dense=True)
        assert has_complete_sbert_modules(model_dir) is True

        # Empty dense weight is rejected.
        (model_dir / "2_Dense" / "model.safetensors").write_bytes(b"")
        assert has_complete_sbert_modules(model_dir) is False

    def test_find_hf_hub_snapshot_prefers_complete_sbert_over_newer_incomplete(
        self, tmp_path: Path
    ):
        hub = tmp_path / "hub"
        snaps = hub / "models--BAAI--bge-m3" / "snapshots"
        snap_complete = snaps / "older_complete"
        snap_incomplete = snaps / "newer_incomplete"
        _write_basic_model_dir(snap_complete)
        _write_complete_sbert_modules(snap_complete)
        _write_basic_model_dir(snap_incomplete)

        os.utime(snap_complete, (1000, 1000))
        os.utime(snap_incomplete, (2000, 2000))

        chosen = find_hf_hub_snapshot_dir("BAAI/bge-m3", hub_cache=hub)
        assert chosen == snap_complete

    def test_find_hf_hub_snapshot_overrides_incomplete_refs_main_with_complete_sbert(
        self, tmp_path: Path
    ):
        hub = tmp_path / "hub"
        model_cache = hub / "models--BAAI--bge-m3"
        snaps = model_cache / "snapshots"
        snap_complete = snaps / "older_complete"
        snap_incomplete = snaps / "newer_incomplete"
        _write_basic_model_dir(snap_complete)
        _write_complete_sbert_modules(snap_complete)
        _write_basic_model_dir(snap_incomplete)

        refs_dir = model_cache / "refs"
        refs_dir.mkdir(parents=True)
        (refs_dir / "main").write_text("newer_incomplete\n", encoding="utf-8")
        os.utime(snap_complete, (1000, 1000))
        os.utime(snap_incomplete, (2000, 2000))

        # Even when refs/main points to an incomplete snapshot, pick the complete SBERT snapshot.
        assert find_hf_hub_snapshot_dir("BAAI/bge-m3", hub_cache=hub) == snap_complete

        # When both snapshots are complete, refs/main takes precedence.
        _write_complete_sbert_modules(snap_incomplete)
        assert find_hf_hub_snapshot_dir("BAAI/bge-m3", hub_cache=hub) == snap_incomplete

    def test_resolve_hf_hub_cache_dir_respects_runtime_env_precedence(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """#754: 运行时环境变量 HF_HUB_CACHE > HUGGINGFACE_HUB_CACHE > HF_HOME/hub 优先于导入期常量。"""
        stale_const_hub = tmp_path / "stale_import_time_hub"
        fake_constants = SimpleNamespace(
            HF_HUB_CACHE=str(stale_const_hub),
            HUGGINGFACE_HUB_CACHE=str(stale_const_hub),
        )
        fake_hf_pkg = SimpleNamespace(constants=fake_constants)

        monkeypatch.delenv("HF_HUB_CACHE", raising=False)
        monkeypatch.delenv("HUGGINGFACE_HUB_CACHE", raising=False)
        monkeypatch.delenv("HF_HOME", raising=False)

        with patch.dict(
            "sys.modules",
            {"huggingface_hub": fake_hf_pkg, "huggingface_hub.constants": fake_constants},
        ):
            # 未设环境变量时回退到 huggingface_hub.constants
            assert _resolve_hf_hub_cache_dir() == stale_const_hub
            assert ModelDownloader("BAAI/bge-m3")._get_hf_hub_cache() == stale_const_hub

            # 运行时设置 HF_HOME 时必须覆盖导入期常量
            custom_home = tmp_path / "custom_hf_home"
            monkeypatch.setenv("HF_HOME", str(custom_home))
            assert _resolve_hf_hub_cache_dir() == custom_home / "hub"
            assert ModelDownloader("BAAI/bge-m3")._get_hf_hub_cache() == custom_home / "hub"

            # HUGGINGFACE_HUB_CACHE 优先于 HF_HOME
            legacy_hub = tmp_path / "legacy_hub"
            monkeypatch.setenv("HUGGINGFACE_HUB_CACHE", str(legacy_hub))
            assert _resolve_hf_hub_cache_dir() == legacy_hub

            # HF_HUB_CACHE 优先于 HUGGINGFACE_HUB_CACHE
            primary_hub = tmp_path / "primary_hub"
            monkeypatch.setenv("HF_HUB_CACHE", str(primary_hub))
            assert _resolve_hf_hub_cache_dir() == primary_hub

            # 空白字符串视为未设置，自动降级至下一优先级
            monkeypatch.setenv("HF_HUB_CACHE", "   ")
            assert _resolve_hf_hub_cache_dir() == legacy_hub

            # 显式参数优先级最高
            explicit_hub = tmp_path / "explicit_hub"
            assert _resolve_hf_hub_cache_dir(explicit_hub) == explicit_hub


class TestLegacyLocalCacheGuard:
    """A4: ModelDownloader.repair_local_sbert_modules and EmbeddingBackend.load guard."""

    def test_repair_local_sbert_modules_backfills_and_is_idempotent(self, tmp_path: Path):
        local_dir = tmp_path / "local" / "BAAI--bge-small-zh-v1.5"
        _write_basic_model_dir(local_dir)
        dl = ModelDownloader("BAAI/bge-small-zh-v1.5")

        def fake_http_download(_mirror, _local_path, remote_name, dest_override=None):
            target = dest_override if dest_override is not None else local_dir / remote_name
            target.parent.mkdir(parents=True, exist_ok=True)
            if remote_name == "modules.json":
                target.write_text(
                    json.dumps(
                        [
                            {"path": "", "type": "sentence_transformers.models.Transformer"},
                            {"path": "1_Pooling", "type": "sentence_transformers.models.Pooling"},
                            {
                                "path": "2_Normalize",
                                "type": "sentence_transformers.models.Normalize",
                            },
                        ]
                    ),
                    encoding="utf-8",
                )
                return True
            if remote_name == "1_Pooling/config.json":
                target.write_text('{"pooling_mode_cls_token": true}', encoding="utf-8")
                return True
            return False

        with (
            patch.object(dl, "_get_local_model_path", return_value=local_dir),
            patch.object(dl, "_download_modelscope_file_http", side_effect=fake_http_download) as m,
        ):
            assert dl.repair_local_sbert_modules() is True
            assert has_complete_sbert_modules(local_dir) is True
            # Second call short-circuits without network I/O.
            m.reset_mock()
            assert dl.repair_local_sbert_modules() is True
            m.assert_not_called()

    def test_load_prefers_complete_hf_hub_when_local_dir_lacks_modules(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        local_dir = tmp_path / "local" / "BAAI--bge-small-zh-v1.5"
        hf_snap = tmp_path / "hub" / "snap_complete"
        _write_basic_model_dir(local_dir)
        _write_basic_model_dir(hf_snap)
        _write_complete_sbert_modules(hf_snap)

        loaded_sources: list[str] = []

        class _SpyST:
            def __init__(self, source, device=None, **_kwargs):
                loaded_sources.append(source)

            def get_sentence_embedding_dimension(self):
                return 512

        backend = EmbeddingBackend(model_name="BAAI/bge-small-zh-v1.5", device="cpu")
        with (
            caplog.at_level(logging.WARNING, logger="jfox.embedding_backend"),
            patch.dict(
                "sys.modules",
                {"sentence_transformers": SimpleNamespace(SentenceTransformer=_SpyST)},
            ),
            patch.object(backend, "_check_daemon", return_value=False),
            patch.object(backend, "_get_local_model_path", return_value=local_dir),
            patch("jfox.model_downloader.find_hf_hub_snapshot_dir", return_value=hf_snap),
            patch(
                "jfox.model_downloader.ModelDownloader.repair_local_sbert_modules"
            ) as mock_repair,
        ):
            backend.load()

        # Must load the verified complete HF Hub snapshot directory directly.
        assert loaded_sources == [str(hf_snap)]
        mock_repair.assert_not_called()
        assert any("改用完整的 HuggingFace Hub 缓存" in rec.message for rec in caplog.records)

    def test_load_attempts_repair_and_warns_when_offline_without_hf_cache(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        local_dir = tmp_path / "local" / "BAAI--bge-small-zh-v1.5"
        _write_basic_model_dir(local_dir)

        loaded_sources: list[str] = []

        class _SpyST:
            def __init__(self, source, device=None, **_kwargs):
                loaded_sources.append(source)

            def get_sentence_embedding_dimension(self):
                return 512

        backend = EmbeddingBackend(model_name="BAAI/bge-small-zh-v1.5", device="cpu")
        with (
            caplog.at_level(logging.WARNING, logger="jfox.embedding_backend"),
            patch.dict(
                "sys.modules",
                {"sentence_transformers": SimpleNamespace(SentenceTransformer=_SpyST)},
            ),
            patch.object(backend, "_check_daemon", return_value=False),
            patch.object(backend, "_get_local_model_path", return_value=local_dir),
            patch("jfox.model_downloader.find_hf_hub_snapshot_dir", return_value=None),
            patch(
                "jfox.model_downloader.ModelDownloader.repair_local_sbert_modules",
                return_value=False,
            ) as mock_repair,
        ):
            backend.load()

        # Degrades gracefully (still loads local_dir offline) while emitting a clear warning.
        mock_repair.assert_called_once()
        assert loaded_sources == [str(local_dir)]
        assert any("回退默认 Mean Pooling" in rec.message for rec in caplog.records)
