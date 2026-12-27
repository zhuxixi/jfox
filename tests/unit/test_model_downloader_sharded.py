"""ModelDownloader 多分片权重、HF Snapshot 定位与安全校验单测（A6，#717）。

命名与 parametrize ID 刻意避开 conftest.py 的慢测关键词，确保全部用例进入 CI Fast。
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import pytest

from jfox.model_downloader import (
    _OPTIONAL_ADAPTER_FILES,
    ModelDownloader,
    find_hf_hub_snapshot_dir,
    has_valid_model_weights,
    parse_safetensors_index,
    parse_sbert_modules,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class TestShardedIndexAndWeightValidation:
    """覆盖 parse_safetensors_index、路径遍历防护与 has_valid_model_weights。"""

    def test_parse_safetensors_index_deduplicates_and_sorts(self):
        data = {
            "weight_map": {
                "layer.1": "model-00002-of-00002.safetensors",
                "layer.0": "model-00001-of-00002.safetensors",
                "layer.2": "model-00001-of-00002.safetensors",
            }
        }
        assert parse_safetensors_index(data) == [
            "model-00001-of-00002.safetensors",
            "model-00002-of-00002.safetensors",
        ]

    @pytest.mark.parametrize(
        "bad_shard",
        [
            "../escape.safetensors",
            "sub/model-00001.safetensors",
            "sub\\model-00001.safetensors",
            "/etc/passwd",
            "C:evil.safetensors",
            ".",
            "bad\x00name.safetensors",
            "",
        ],
        ids=["dotdot", "slash", "backslash", "abs_path", "win_drive", "dot", "nul", "empty"],
    )
    def test_parse_safetensors_index_rejects_unsafe_paths(self, bad_shard):
        with pytest.raises(ValueError):
            parse_safetensors_index({"weight_map": {"w": bad_shard}})

    def test_has_valid_model_weights_single_and_sharded(self, tmp_path: Path):
        assert has_valid_model_weights(tmp_path) is False

        # 单文件存在即可（不要求 config.json）
        single_dir = tmp_path / "single"
        single_dir.mkdir()
        (single_dir / "model.safetensors").write_text("weights")
        assert has_valid_model_weights(single_dir) is True

        # 分片齐全为 True，缺任一片或空片为 False
        shard_dir = tmp_path / "sharded"
        shard_dir.mkdir()
        (shard_dir / "model.safetensors.index.json").write_text(
            json.dumps(
                {
                    "weight_map": {
                        "a": "model-00001-of-00002.safetensors",
                        "b": "model-00002-of-00002.safetensors",
                    }
                }
            ),
            encoding="utf-8",
        )
        (shard_dir / "model-00001-of-00002.safetensors").write_text("part1")
        assert has_valid_model_weights(shard_dir) is False

        (shard_dir / "model-00002-of-00002.safetensors").write_text("part2")
        assert has_valid_model_weights(shard_dir) is True

    def test_optional_adapter_files_excludes_bare_modules_json(self):
        assert "config_sentence_transformers.json" in _OPTIONAL_ADAPTER_FILES
        assert "modules.json" not in _OPTIONAL_ADAPTER_FILES

    def test_find_hf_hub_snapshot_dir_prefers_refs_main(self, tmp_path: Path):
        hub = tmp_path / "hub"
        model_cache = hub / "models--Qwen--Qwen3-0.6B"
        snap_old = model_cache / "snapshots" / "rev_old"
        snap_main = model_cache / "snapshots" / "rev_main"
        snap_old.mkdir(parents=True)
        snap_main.mkdir(parents=True)
        (snap_old / "model.safetensors").write_text("old")
        (snap_main / "config.json").write_text("{}")
        (model_cache / "refs").mkdir(parents=True)
        (model_cache / "refs" / "main").write_text("rev_main\n")

        found = find_hf_hub_snapshot_dir("Qwen/Qwen3-0.6B", hub_cache=hub)
        assert found == snap_main


class TestShardedDownloadAndCleanup:
    """覆盖 HF / ModelScope HTTP / curl 分片下载回退、404 容错与半截清理。"""

    def _make_downloader(self, tmp_path: Path):
        local_path = tmp_path / "local" / "org--sharded-model"
        with (
            patch.object(ModelDownloader, "_get_hf_hub_cache", return_value=tmp_path / "hub"),
            patch.object(ModelDownloader, "_get_local_model_path", return_value=local_path),
        ):
            d = ModelDownloader("org/sharded-model")
        # 绑定固定路径便于断言
        d._get_local_model_path = lambda: local_path  # type: ignore[method-assign]
        return d, local_path

    def test_hf_hub_sharded_fallback_and_optional_404_tolerated(self, tmp_path: Path):
        d, _ = self._make_downloader(tmp_path)
        index_path = tmp_path / "downloaded_index.json"
        index_path.write_text(
            json.dumps(
                {
                    "weight_map": {
                        "a": "model-00001-of-00002.safetensors",
                        "b": "model-00002-of-00002.safetensors",
                    }
                }
            ),
            encoding="utf-8",
        )
        seen_files = []

        class FakeEntryNotFound(Exception):
            """模拟 huggingface_hub.errors.EntryNotFoundError（非 OSError 子类）。"""

        def fake_hf_download(*, repo_id, filename, cache_dir, local_files_only):
            seen_files.append(filename)
            if filename in ("model.safetensors", "pytorch_model.bin"):
                raise FakeEntryNotFound(filename)
            if filename == "model.safetensors.index.json":
                return str(index_path)
            if filename == "config_sentence_transformers.json":
                raise FakeEntryNotFound("optional missing")
            return str(tmp_path / filename)

        with patch("huggingface_hub.hf_hub_download", side_effect=fake_hf_download):
            assert d._try_hf_hub_download() is True

        assert seen_files[:3] == [
            "model.safetensors",
            "pytorch_model.bin",
            "model.safetensors.index.json",
        ]
        assert "model-00001-of-00002.safetensors" in seen_files
        assert "model-00002-of-00002.safetensors" in seen_files
        assert "config_sentence_transformers.json" in seen_files

    def test_modelscope_http_sharded_success_and_partial_cleanup_on_failure(self, tmp_path: Path):
        d, local_path = self._make_downloader(tmp_path)
        index_bytes = json.dumps(
            {
                "weight_map": {
                    "a": "model-00001-of-00002.safetensors",
                    "b": "model-00002-of-00002.safetensors",
                }
            }
        ).encode("utf-8")

        def make_resp(payload: bytes):
            m = MagicMock()
            m.read.side_effect = [payload, b""]
            m.__enter__ = MagicMock(return_value=m)
            m.__exit__ = MagicMock(return_value=False)
            return m

        # 场景 1：第 2 片失败 -> 返回 False 且清理已下载的第 1 片和 index
        def fail_second_shard(url, timeout=None):
            s = str(url)
            if "model.safetensors.index.json" in s:
                return make_resp(index_bytes)
            if "model-00001-of-00002.safetensors" in s:
                return make_resp(b"shard1")
            raise URLError("404")

        with patch("jfox.model_downloader.urlopen", side_effect=fail_second_shard):
            assert d._try_modelscope_http() is False
        assert has_valid_model_weights(local_path) is False
        assert not (local_path / "model-00001-of-00002.safetensors").exists()
        assert not (local_path / "model.safetensors.index.json").exists()

        # 场景 2：全部分片 + config.json + config_sentence_transformers.json 成功
        def all_shards_ok(url, timeout=None):
            s = str(url)
            if "model.safetensors.index.json" in s:
                return make_resp(index_bytes)
            if "model.safetensors" in s or "pytorch_model.bin" in s:
                raise URLError("404")
            if "config.json" in s:
                return make_resp(b'{"model_type":"qwen3"}')
            return make_resp(b"ok")

        with patch("jfox.model_downloader.urlopen", side_effect=all_shards_ok):
            assert d._try_modelscope_http() is True
        assert has_valid_model_weights(local_path) is True
        assert (local_path / "config_sentence_transformers.json").is_file()

    def test_curl_sharded_download_and_daemon_cache_check_accept_shards(self, tmp_path: Path):
        from jfox.daemon.process import _check_model_cache

        d, local_path = self._make_downloader(tmp_path)
        index_text = json.dumps(
            {
                "weight_map": {
                    "a": "model-00001-of-00002.safetensors",
                    "b": "model-00002-of-00002.safetensors",
                }
            }
        )

        def fake_curl(cmd, **kwargs):
            url = cmd[-1]
            outfile = Path(cmd[cmd.index("-o") + 1])
            if "model.safetensors.index.json" in url:
                outfile.write_text(index_text, encoding="utf-8")
                return MagicMock(returncode=0)
            if "model.safetensors" in url or "pytorch_model.bin" in url:
                return MagicMock(returncode=22)
            if "config.json" in url:
                outfile.write_text('{"model_type": "qwen3"}', encoding="utf-8")
                return MagicMock(returncode=0)
            outfile.write_text("ok", encoding="utf-8")
            return MagicMock(returncode=0)

        with (
            patch("jfox.model_downloader.shutil.which", return_value="curl"),
            patch("jfox.model_downloader.subprocess.run", side_effect=fake_curl),
        ):
            assert d._try_curl_download() is True
        assert has_valid_model_weights(local_path) is True

        # 验证 daemon/process._check_model_cache 识别多分片缓存
        with (
            patch("jfox.model_downloader._LOCAL_MODEL_DIR", local_path.parent),
            patch("jfox.config.config") as mock_cfg,
            patch.dict("os.environ", {"HF_HOME": str(tmp_path / "empty_hf")}),
        ):
            mock_cfg.embedding_model = "org/sharded-model"
            cache_info = _check_model_cache()
        assert cache_info["needs_download"] is False

    def test_modelscope_error_json_rejected_and_sbert_modules_atomic(self, tmp_path: Path):
        d, local_path = self._make_downloader(tmp_path)
        modules_bytes = json.dumps(
            [
                {
                    "idx": 0,
                    "name": "0",
                    "path": "",
                    "type": "sentence_transformers.models.Transformer",
                },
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
        ).encode("utf-8")
        pooling_bytes = json.dumps(
            {"word_embedding_dimension": 1024, "pooling_mode_lasttoken": True}
        ).encode("utf-8")
        ms_err_bytes = json.dumps(
            {"Code": 10990101007, "Message": "获取模型文件失败", "Success": False}
        ).encode("utf-8")

        def make_resp(payload: bytes):
            m = MagicMock()
            m.read.side_effect = [payload, b""]
            m.__enter__ = MagicMock(return_value=m)
            m.__exit__ = MagicMock(return_value=False)
            return m

        # 场景 1：1_Pooling/config.json 返回 ModelScope HTTP 200 错误 JSON → 拒绝写入并回滚删掉 modules.json
        def pooling_missing_via_ms_err(url, timeout=None):
            s = str(url)
            if "modules.json" in s:
                return make_resp(modules_bytes)
            if "1_Pooling" in s:
                return make_resp(ms_err_bytes)
            if "config.json" in s:
                return make_resp(b'{"model_type":"qwen3"}')
            return make_resp(b"ok")

        with patch("jfox.model_downloader.urlopen", side_effect=pooling_missing_via_ms_err):
            assert d._try_modelscope_http() is True
        assert not (local_path / "modules.json").exists()
        assert not (local_path / "1_Pooling").exists()

        # 场景 2：modules.json 与 1_Pooling/config.json 均完整 → 原子提交落盘
        def all_sbert_ok(url, timeout=None):
            s = str(url)
            if "modules.json" in s:
                return make_resp(modules_bytes)
            if "1_Pooling" in s:
                return make_resp(pooling_bytes)
            if "config.json" in s:
                return make_resp(b'{"model_type":"qwen3"}')
            return make_resp(b"ok")

        with patch("jfox.model_downloader.urlopen", side_effect=all_sbert_ok):
            assert d._try_modelscope_http() is True
        assert (local_path / "modules.json").is_file()
        assert (local_path / "1_Pooling" / "config.json").is_file()

        # parse_sbert_modules 拒绝路径遍历与 Windows 盘符
        for bad_path in ("../evil", "C:evil", ".", "a\x00b"):
            with pytest.raises(ValueError):
                parse_sbert_modules(
                    [
                        {
                            "idx": 1,
                            "name": "1",
                            "path": bad_path,
                            "type": "sentence_transformers.models.Pooling",
                        }
                    ]
                )

    def test_hf_hub_sbert_modules_rolls_back_bare_modules_json_on_failure(self, tmp_path: Path):
        d, _ = self._make_downloader(tmp_path)
        modules_path = tmp_path / "hf_snap" / "modules.json"
        modules_path.parent.mkdir(parents=True)
        modules_path.write_text(
            json.dumps(
                [
                    {
                        "idx": 0,
                        "name": "0",
                        "path": "",
                        "type": "sentence_transformers.models.Transformer",
                    },
                    {
                        "idx": 1,
                        "name": "1",
                        "path": "1_Pooling",
                        "type": "sentence_transformers.models.Pooling",
                    },
                ]
            ),
            encoding="utf-8",
        )

        def fake_hf_dl(*, repo_id, filename, cache_dir, local_files_only):
            if filename == "modules.json":
                return str(modules_path)
            raise RuntimeError("1_Pooling/config.json missing")

        d._try_hf_hub_sbert_modules(fake_hf_dl)
        assert not modules_path.exists()
