"""CUDA 算力自适应半精度策略、配置护栏与 loaded_dtype 状态回显纯逻辑单测（#777）。

命名与 parametrize ID 严格避开 conftest.py 慢测关键词，确保 100% 进入 Fast CI（0 deselected）。
"""

from __future__ import annotations

import json
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from typer.testing import CliRunner

from jfox.config import ZKConfig
from jfox.daemon import process as daemon_process
from jfox.daemon.client import DaemonClient
from jfox.model_adapter import (
    BUILTIN_MODEL_PROFILES,
    ModelProfile,
    build_st_init_spec,
    compute_adapter_fingerprint,
    normalize_embedding_dtype,
    resolve_embedding_dtype_preference,
    resolve_model_profile,
    resolve_torch_dtype_name,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class TestDtypeMatrixAndGuards:
    """覆盖 A1：设备 × CUDA SM 算力 × 模型策略 × 用户覆写全矩阵与安全护栏。"""

    @pytest.mark.parametrize(
        ("policy", "device", "cap", "pref", "expected"),
        [
            # prefer_gpu_half（auto 模式）覆盖 CPU / MPS / SM 6.1 / 7.0 / 7.5 / 8.0 / 8.6 / 8.9 / unknown
            ("prefer_gpu_half", "cpu", None, "auto", "float32"),
            ("prefer_gpu_half", "mps", None, "auto", "float32"),
            ("prefer_gpu_half", "cuda", None, "auto", "float32"),
            ("prefer_gpu_half", "cuda", (6, 1), "auto", "float32"),
            ("prefer_gpu_half", "cuda", (7, 0), "auto", "float16"),
            ("prefer_gpu_half", "cuda", (7, 5), "auto", "float16"),
            ("prefer_gpu_half", "cuda:1", (7, 5), "auto", "float16"),
            ("prefer_gpu_half", "cuda", (8, 0), "auto", "bfloat16"),
            ("prefer_gpu_half", "cuda", (8, 6), "auto", "bfloat16"),
            ("prefer_gpu_half", "cuda", (8, 9), "auto", "bfloat16"),
            # default / prefer_bf16 / no_fp16 / fp32 在 auto 模式下保持既有语义
            ("default", "cpu", None, "auto", None),
            ("default", "cuda", (7, 5), "auto", None),
            ("default", "cuda", (8, 6), "auto", None),
            ("prefer_bf16", "cpu", None, "auto", "float32"),
            ("prefer_bf16", "cuda", (7, 5), "auto", "float32"),
            ("prefer_bf16", "cuda", (8, 6), "auto", "bfloat16"),
            ("no_fp16", "cuda", (7, 5), "auto", "float32"),
            ("no_fp16", "cuda", (8, 6), "auto", "bfloat16"),
            ("fp32", "cuda", (8, 9), "auto", "float32"),
            # 用户显式 fp32：任何设备与策略恒返回 float32
            ("prefer_gpu_half", "cuda", (7, 5), "fp32", "float32"),
            ("prefer_gpu_half", "cuda", (8, 9), "fp32", "float32"),
            ("default", "cpu", None, "fp32", "float32"),
            ("prefer_bf16", "cuda", (8, 6), "fp32", "float32"),
            # 用户显式 fp16：SM >= 7.0 且非 no_fp16 允许 float16；CPU/MPS/SM<7.0/no_fp16 安全降级
            ("default", "cuda", (7, 5), "fp16", "float16"),
            ("prefer_bf16", "cuda", (7, 5), "fp16", "float16"),
            ("prefer_gpu_half", "cuda", (8, 6), "fp16", "float16"),
            ("prefer_gpu_half", "cpu", None, "fp16", "float32"),
            ("prefer_gpu_half", "mps", None, "fp16", "float32"),
            ("prefer_gpu_half", "cuda", (6, 1), "fp16", "float32"),
            ("prefer_gpu_half", "cuda", None, "fp16", "float32"),
            ("no_fp16", "cuda", (7, 5), "fp16", "float32"),
            ("no_fp16", "cuda", (8, 6), "fp16", "bfloat16"),
            # 用户显式 bf16：仅 CUDA SM >= 8.0 允许 bfloat16；其余安全降级 float32
            ("default", "cuda", (8, 0), "bf16", "bfloat16"),
            ("prefer_gpu_half", "cuda", (8, 9), "bf16", "bfloat16"),
            ("no_fp16", "cuda", (8, 6), "bf16", "bfloat16"),
            ("prefer_gpu_half", "cuda", (7, 5), "bf16", "float32"),
            ("prefer_gpu_half", "cuda", (6, 1), "bf16", "float32"),
            ("prefer_gpu_half", "cpu", None, "bf16", "float32"),
            ("prefer_gpu_half", "mps", None, "bf16", "float32"),
        ],
        ids=[
            "half_cpu",
            "half_mps",
            "half_cuda_nocap",
            "half_sm61",
            "half_sm70",
            "half_sm75",
            "half_cuda1_sm75",
            "half_sm80",
            "half_sm86",
            "half_sm89",
            "def_cpu",
            "def_sm75",
            "def_sm86",
            "pbf16_cpu",
            "pbf16_sm75",
            "pbf16_sm86",
            "nofp16_sm75",
            "nofp16_sm86",
            "fp32_sm89",
            "user_fp32_sm75",
            "user_fp32_sm89",
            "user_fp32_cpu",
            "user_fp32_pbf16",
            "user_fp16_def_sm75",
            "user_fp16_pbf16_sm75",
            "user_fp16_half_sm86",
            "user_fp16_cpu_guard",
            "user_fp16_mps_guard",
            "user_fp16_sm61_guard",
            "user_fp16_nocap_guard",
            "user_fp16_nofp16_sm75_guard",
            "user_fp16_nofp16_sm86_guard",
            "user_bf16_def_sm80",
            "user_bf16_half_sm89",
            "user_bf16_nofp16_sm86",
            "user_bf16_sm75_guard",
            "user_bf16_sm61_guard",
            "user_bf16_cpu_guard",
            "user_bf16_mps_guard",
        ],
    )
    def test_full_dtype_resolution_matrix(self, policy, device, cap, pref, expected):
        assert resolve_torch_dtype_name(policy, device, cap, preferred_dtype=pref) == expected

    def test_invalid_preferred_dtype_raises_value_error(self):
        with pytest.raises(ValueError, match="Unsupported preferred_dtype"):
            resolve_torch_dtype_name(
                "prefer_gpu_half", "cuda", (7, 5), preferred_dtype="int8"  # type: ignore[arg-type]
            )

    def test_bge_m3_builtin_uses_prefer_gpu_half_and_preserves_others(self):
        assert BUILTIN_MODEL_PROFILES["BAAI/bge-m3"].dtype_policy == "prefer_gpu_half"
        assert BUILTIN_MODEL_PROFILES["BAAI/bge-small-zh-v1.5"].dtype_policy == "default"
        assert BUILTIN_MODEL_PROFILES["google/embeddinggemma-2"].dtype_policy == "no_fp16"
        assert BUILTIN_MODEL_PROFILES["Qwen/Qwen3-Embedding-0.6B"].dtype_policy == "prefer_bf16"

        bge_m3 = resolve_model_profile("BAAI/bge-m3")
        assert build_st_init_spec(bge_m3, device="cuda", cuda_capability=(7, 5)) == ({}, "float16")
        assert build_st_init_spec(bge_m3, device="cuda", cuda_capability=(8, 6)) == ({}, "bfloat16")
        assert build_st_init_spec(bge_m3, device="cpu") == ({}, "float32")
        assert build_st_init_spec(
            bge_m3, device="cuda", cuda_capability=(7, 5), preferred_dtype="fp32"
        ) == ({}, "float32")


class TestConfigAndEnvDtype:
    """覆盖 A2：配置校验、环境变量优先级、fail-closed 与 config set 落盘。"""

    def test_normalize_and_env_precedence_fail_closed(self):
        assert normalize_embedding_dtype("  FP16 ") == "fp16"
        assert normalize_embedding_dtype("BF16") == "bf16"
        assert normalize_embedding_dtype("fp32") == "fp32"
        assert normalize_embedding_dtype("auto") == "auto"
        assert normalize_embedding_dtype("float16", strict=False) == "auto"
        assert normalize_embedding_dtype(True, strict=False) == "auto"
        assert normalize_embedding_dtype(None, strict=False) == "auto"

        with pytest.raises(ValueError, match="仅支持 auto, fp16, bf16, fp32"):
            normalize_embedding_dtype("float16", strict=True)

        # 环境变量优先于配置文件；非法非空环境变量 fail-closed 回落 auto
        assert resolve_embedding_dtype_preference("fp32", None) == "fp32"
        assert resolve_embedding_dtype_preference("fp32", "   ") == "fp32"
        assert resolve_embedding_dtype_preference("fp32", "fp16") == "fp16"
        assert resolve_embedding_dtype_preference("fp32", "bad_val") == "auto"
        assert resolve_embedding_dtype_preference("bad_cfg", None) == "auto"

    def test_zkconfig_save_load_and_dirty_yaml_fallback(self, tmp_path: Path):
        cfg_file = tmp_path / "config.yaml"
        cfg = ZKConfig(base_dir=tmp_path, embedding_dtype="FP16")
        assert cfg.embedding_dtype == "fp16"
        cfg.save(cfg_file)

        reloaded = ZKConfig.load(cfg_file)
        assert reloaded.embedding_dtype == "fp16"

        # 手写脏 YAML 值 fail-closed 回落 auto
        cfg_file.write_text(
            yaml.safe_dump({"base_dir": str(tmp_path), "embedding_dtype": "bogus"}),
            encoding="utf-8",
        )
        dirty = ZKConfig.load(cfg_file)
        assert dirty.embedding_dtype == "auto"

    def test_cli_config_set_dtype_option_valid_and_invalid(self, tmp_path: Path):
        from jfox.cli import _VALID_CONFIG_KEYS, _config_set_impl

        assert "embedding_dtype" in _VALID_CONFIG_KEYS
        zk_dir = tmp_path / "kb" / ".zk"
        zk_dir.mkdir(parents=True)
        stub_cfg = types.SimpleNamespace(
            zk_dir=zk_dir,
            device="auto",
            embedding_model="auto",
            embedding_dtype="auto",
        )
        with (
            patch("jfox.cli.config", stub_cfg),
            patch("jfox.embedding_backend.reset_backend") as mock_reset,
        ):
            _config_set_impl("embedding_dtype", "FP32")
            assert stub_cfg.embedding_dtype == "fp32"
            saved = yaml.safe_load((zk_dir / "config.yaml").read_text(encoding="utf-8"))
            assert saved["embedding_dtype"] == "fp32"
            mock_reset.assert_called_once()

            with pytest.raises(ValueError, match="仅支持 auto, fp16, bf16, fp32"):
                _config_set_impl("embedding_dtype", "int4")

        # 非法值不得污染已落盘配置
        saved_after = yaml.safe_load((zk_dir / "config.yaml").read_text(encoding="utf-8"))
        assert saved_after["embedding_dtype"] == "fp32"

    def test_backend_uses_env_override_and_passes_preferred_dtype(self, monkeypatch):
        from jfox import embedding_backend as eb

        monkeypatch.setenv("JFOX_EMBED_DTYPE", "")
        monkeypatch.delenv("JFOX_EMBED_DTYPE", raising=False)
        monkeypatch.setenv("JFOX_EMBED_DTYPE", "fp32")

        stub_cfg = types.SimpleNamespace(
            embedding_model="BAAI/bge-m3",
            device="cuda",
            embedding_allow_remote_code=False,
            embedding_dtype="fp16",
        )
        eb.reset_backend()
        try:
            with patch("jfox.config.config", stub_cfg):
                backend = eb.get_backend()
                assert backend._embedding_dtype == "fp32"
        finally:
            eb.reset_backend()


class TestDaemonAndStatusDtypeSurface:
    """覆盖 A3：/health、DaemonClient、get_daemon_status、status 与 daemon status 回显与兼容。"""

    def test_daemon_health_and_client_propagate_loaded_dtype(self, monkeypatch):
        from jfox.daemon import server as daemon_server

        # 1. daemon degraded 状态返回 loaded_dtype=None
        monkeypatch.setattr(daemon_server, "_backend", None)
        degraded = daemon_server.health()
        assert degraded["status"] == "degraded"
        assert degraded["loaded_dtype"] is None

        # 2. daemon 正常态透传 _backend.loaded_dtype
        fake_backend = types.SimpleNamespace(
            model_name="BAAI/bge-m3",
            dimension=1024,
            resolved_device="cuda",
            loaded_dtype="float16",
            adapter_fingerprint="def8fb258fa9128e",
        )
        monkeypatch.setattr(daemon_server, "_backend", fake_backend)
        monkeypatch.setattr(
            "jfox.encode_scheduler.query_cuda_memory_mb", lambda _dev: (15000, 22000)
        )
        ok_health = daemon_server.health()
        assert ok_health.loaded_dtype == "float16"

        # 3. DaemonClient 缓存 loaded_dtype，且旧版 daemon 缺字段时安全降级 None
        class _FakeResp:
            def __init__(self, payload: dict):
                self._payload = payload

            def read(self) -> bytes:
                return json.dumps(self._payload).encode("utf-8")

        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda _url, timeout=None: _FakeResp(
                {
                    "status": "ok",
                    "model": "BAAI/bge-m3",
                    "dimension": 1024,
                    "device": "cuda",
                    "loaded_dtype": "float16",
                }
            ),
        )
        client_new = DaemonClient("http://127.0.0.1:18700")
        assert client_new.available is True
        assert client_new.loaded_dtype == "float16"

        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda _url, timeout=None: _FakeResp(
                {"status": "ok", "model": "BAAI/bge-m3", "dimension": 1024, "device": "cuda"}
            ),
        )
        client_old = DaemonClient("http://127.0.0.1:18700")
        assert client_old.available is True
        assert client_old.loaded_dtype is None

    def test_get_daemon_status_and_cli_surface_loaded_dtype_and_legacy_compat(
        self, tmp_path: Path, monkeypatch
    ):
        from jfox.cli import app

        monkeypatch.setattr(
            daemon_process,
            "_read_pid_file",
            lambda: {"pid": 101, "host": "127.0.0.1", "port": 18700},
        )
        monkeypatch.setattr(
            daemon_process,
            "_http_health_check",
            lambda *a, **kw: {
                "pid": 101,
                "model": "BAAI/bge-m3",
                "dimension": 1024,
                "device": "cuda",
                "loaded_dtype": "float16",
                "adapter_fingerprint": "def8fb258fa9128e",
            },
        )
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda *a, **kw: (_ for _ in ()).throw(OSError("no sub-routes")),
        )
        st = daemon_process.get_daemon_status()
        assert st is not None
        assert st["loaded_dtype"] == "float16"

        # CLI `daemon status --json` 与表格同时回显 loaded_dtype
        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        monkeypatch.setattr("jfox.cli.config", cfg)
        monkeypatch.setattr("jfox.cli.current_kb_name", lambda: "default")
        monkeypatch.setattr("jfox.daemon.process.get_daemon_status", lambda: st)

        runner = CliRunner()
        res_json = runner.invoke(app, ["daemon", "status", "--json"])
        assert res_json.exit_code == 0, res_json.output
        payload = json.loads(res_json.output)
        assert payload["daemon"]["loaded_dtype"] == "float16"

        res_tbl = runner.invoke(app, ["daemon", "status"])
        assert res_tbl.exit_code == 0, res_tbl.output
        assert "加载精度" in res_tbl.output
        assert "float16" in res_tbl.output

        # 旧版 daemon 缺失 loaded_dtype 时：JSON 为 null，表格不出现 "unknown"
        legacy_info = {**st, "loaded_dtype": None}
        monkeypatch.setattr("jfox.daemon.process.get_daemon_status", lambda: legacy_info)
        res_old_json = runner.invoke(app, ["daemon", "status", "--json"])
        assert res_old_json.exit_code == 0
        assert json.loads(res_old_json.output)["daemon"]["loaded_dtype"] is None

        res_old_tbl = runner.invoke(app, ["daemon", "status"])
        assert res_old_tbl.exit_code == 0
        assert "未上报（旧版 daemon）" in res_old_tbl.output
        assert "unknown" not in res_old_tbl.output

    def test_jfox_status_json_and_table_include_loaded_dtype(self, tmp_path: Path, monkeypatch):
        from jfox.cli import app

        cfg = ZKConfig(base_dir=tmp_path)
        cfg.ensure_dirs()
        daemon_info = {
            "pid": 202,
            "host": "127.0.0.1",
            "port": 18700,
            "model": "BAAI/bge-m3",
            "dimension": 1024,
            "device": "cuda",
            "loaded_dtype": "float16",
            "adapter_fingerprint": "def8fb258fa9128e",
        }
        fake_backend = MagicMock()
        fake_backend.resolved_device = "unknown"
        fake_backend.model_name = None
        fake_backend.model = None
        fake_backend.dimension = 512
        fake_backend.loaded_dtype = None

        monkeypatch.setattr("jfox.cli.config", cfg)
        monkeypatch.setattr(
            "jfox.cli.note.get_stats",
            lambda: {"total": 0, "by_type": {"fleeting": 0, "literature": 0, "permanent": 0}},
        )
        monkeypatch.setattr("jfox.daemon.process.get_daemon_status", lambda: daemon_info)
        monkeypatch.setattr("jfox.embedding_backend.get_backend", lambda: fake_backend)
        monkeypatch.setattr("jfox.embedding_backend.is_local_embed_available", lambda: False)
        monkeypatch.setattr("jfox.embedding_backend.is_embedding_service_available", lambda: True)
        monkeypatch.setattr(
            "jfox.cli._collect_status_index_health",
            lambda _cfg: {
                "checked": "vector_store+bm25",
                "healthy": True,
                "vector_missing": 0,
                "vector_orphaned": 0,
                "bm25_missing": 0,
                "bm25_orphaned": 0,
            },
        )

        runner = CliRunner()
        res_json = runner.invoke(app, ["status", "--json"])
        assert res_json.exit_code == 0, res_json.output
        data = json.loads(res_json.output)
        assert data["backend"]["loaded_dtype"] == "float16"

        res_tbl = runner.invoke(app, ["status"])
        assert res_tbl.exit_code == 0, res_tbl.output
        assert "Loaded Dtype" in res_tbl.output
        assert "float16" in res_tbl.output


class TestAdapterFingerprintStability:
    """覆盖 A4：dtype_policy 演进不改变 #718 适配指纹，老索引无感升级零误报。"""

    def test_bge_m3_fingerprint_unchanged_across_dtype_policies(self):
        p_default = ModelProfile(
            model_id="BAAI/bge-m3",
            default_dimension=1024,
            max_seq_length=8192,
            dtype_policy="default",
            source="builtin",
        )
        p_half = resolve_model_profile("BAAI/bge-m3")
        assert p_half.dtype_policy == "prefer_gpu_half"
        assert compute_adapter_fingerprint(p_half) == compute_adapter_fingerprint(p_default)
        # 锁定历史已知指纹值，防无意回归破坏既有 index_state.json
        assert compute_adapter_fingerprint(p_half) == "def8fb258fa9128e"

    def test_server_snapshot_preserves_dtype_config(self, tmp_path: Path, monkeypatch):
        from jfox.daemon.server import _snapshot_kb_config

        cfg = ZKConfig(base_dir=tmp_path, embedding_dtype="fp32")
        monkeypatch.setattr("jfox.config.config", cfg)
        snap = _snapshot_kb_config()
        assert snap.embedding_dtype == "fp32"
        assert snap is not cfg
