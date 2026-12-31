"""多模型适配层纯逻辑单测（A1 / A2 / A8，#717）。

命名与 parametrize ID 刻意避开 conftest.py 的慢测关键词，确保全部用例进入 CI Fast。
"""

from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

from jfox.model_adapter import (
    BUILTIN_MODEL_PROFILES,
    IncompatibleModelError,
    ModelProfile,
    build_st_init_spec,
    compute_adapter_fingerprint,
    probe_model_dir,
    resolve_model_profile,
    resolve_torch_dtype_name,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class TestBuiltinProfilesAndDtype:
    """覆盖 A1：内置画像、硬件精度映射、最小构造参数与跨版本 dtype 键物化。"""

    def test_builtin_registry_covers_six_model_families(self):
        expected_ids = {
            "BAAI/bge-m3",
            "BAAI/bge-small-zh-v1.5",
            "Qwen/Qwen3-Embedding-0.6B",
            "Qwen/Qwen3-Embedding-4B",
            "Qwen/Qwen3-Embedding-8B",
            "microsoft/harrier-oss-v1-0.6b",
            "microsoft/harrier-oss-v1-270m",
            "Alibaba-NLP/gte-multilingual-base",
            "google/embeddinggemma-2",
        }
        assert expected_ids.issubset(set(BUILTIN_MODEL_PROFILES.keys()))

    @pytest.mark.parametrize(
        ("model_id", "expected_dim", "expected_dtype_sm75"),
        [
            ("BAAI/bge-m3", 1024, "float16"),
            ("BAAI/bge-small-zh-v1.5", 512, None),
        ],
        ids=["bge_m3", "bge_small_zh"],
    )
    def test_default_bge_profiles_produce_expected_init_spec(
        self, model_id, expected_dim, expected_dtype_sm75
    ):
        profile = resolve_model_profile(model_id)
        assert profile.source == "builtin"
        assert profile.default_dimension == expected_dim
        assert profile.query_prompt_name is None
        assert profile.query_prefix is None
        assert profile.document_template is None

        st_kwargs, dtype_name = build_st_init_spec(profile, device="cuda", cuda_capability=(7, 5))
        assert st_kwargs == {}
        assert dtype_name == expected_dtype_sm75

    @pytest.mark.parametrize(
        ("policy", "device", "cap", "expected"),
        [
            ("default", "cuda", (8, 6), None),
            ("default", "cpu", None, None),
            ("fp32", "cuda", (8, 6), "float32"),
            ("prefer_bf16", "cuda", (8, 0), "bfloat16"),
            ("prefer_bf16", "cuda:1", (8, 9), "bfloat16"),
            ("prefer_bf16", "cuda", (7, 5), "float32"),  # Turing RTX 2080 Ti
            ("prefer_bf16", "cuda", None, "float32"),
            ("prefer_bf16", "cpu", None, "float32"),
            ("no_fp16", "cuda", (8, 0), "bfloat16"),
            ("no_fp16", "cuda", (7, 5), "float32"),
            ("no_fp16", "cpu", None, "float32"),
        ],
        ids=[
            "default_ampere",
            "default_cpu",
            "fp32_ampere",
            "bf16_ampere",
            "bf16_cuda1_ada",
            "bf16_turing_fallback",
            "bf16_unknown_cap",
            "bf16_cpu_fallback",
            "no_fp16_ampere",
            "no_fp16_turing",
            "no_fp16_cpu",
        ],
    )
    def test_resolve_torch_dtype_matrix(self, policy, device, cap, expected):
        assert resolve_torch_dtype_name(policy, device, cap) == expected

    def test_invalid_dtype_policy_raises_value_error(self):
        with pytest.raises(ValueError, match="Unsupported dtype_policy"):
            resolve_torch_dtype_name("fp16_illegal", "cuda", (8, 0))  # type: ignore[arg-type]

    def test_qwen3_and_gemma2_build_expected_init_spec(self):
        qwen = resolve_model_profile("Qwen/Qwen3-Embedding-0.6B")
        q_kwargs, q_dtype_turing = build_st_init_spec(qwen, device="cuda", cuda_capability=(7, 5))
        assert q_kwargs == {"tokenizer_kwargs": {"padding_side": "left"}}
        assert q_dtype_turing == "float32"

        _, q_dtype_ampere = build_st_init_spec(qwen, device="cuda", cuda_capability=(8, 0))
        assert q_dtype_ampere == "bfloat16"

        gemma2 = resolve_model_profile("google/embeddinggemma-2")
        g_kwargs, g_dtype_cpu = build_st_init_spec(gemma2, device="cpu", cuda_capability=None)
        assert g_kwargs == {"config_kwargs": {"vision_config": None, "audio_config": None}}
        assert g_dtype_cpu == "float32"

    def test_mrl_and_remote_code_flags_propagated_only_when_set(self):
        custom = ModelProfile(
            model_id="org/custom-mrl",
            truncate_dim=256,
            dtype_policy="default",
            source="builtin",
        )
        kwargs_safe, dtype_name = build_st_init_spec(custom, device="cpu")
        assert kwargs_safe == {"truncate_dim": 256}
        assert dtype_name is None

        kwargs_remote, _ = build_st_init_spec(custom, device="cpu", allow_remote_code=True)
        assert kwargs_remote == {"truncate_dim": 256, "trust_remote_code": True}

    def test_materialize_st_kwargs_handles_transformers_v4_and_v5_keys(self, monkeypatch):
        from jfox.embedding_backend import EmbeddingBackend

        # 默认模型返回空字典，不触碰 torch
        assert EmbeddingBackend._materialize_st_kwargs({}, None) == {}

        fake_torch = types.SimpleNamespace(float32="TORCH_FP32", bfloat16="TORCH_BF16")
        monkeypatch.setitem(sys.modules, "torch", fake_torch)

        with patch.object(
            EmbeddingBackend, "_detect_transformers_dtype_kwarg", return_value="dtype"
        ):
            out_v5 = EmbeddingBackend._materialize_st_kwargs(
                {"tokenizer_kwargs": {"padding_side": "left"}}, "float32"
            )
            assert out_v5 == {
                "tokenizer_kwargs": {"padding_side": "left"},
                "model_kwargs": {"dtype": "TORCH_FP32"},
            }

        with patch.object(
            EmbeddingBackend, "_detect_transformers_dtype_kwarg", return_value="torch_dtype"
        ):
            out_v4 = EmbeddingBackend._materialize_st_kwargs({}, "bfloat16")
            assert out_v4 == {"model_kwargs": {"torch_dtype": "TORCH_BF16"}}

    def test_detect_transformers_dtype_kwarg_uses_version_threshold(self, monkeypatch):
        from jfox.embedding_backend import EmbeddingBackend

        monkeypatch.setitem(sys.modules, "transformers", types.SimpleNamespace(__version__="5.5.0"))
        assert EmbeddingBackend._detect_transformers_dtype_kwarg() == "dtype"

        monkeypatch.setitem(
            sys.modules, "transformers", types.SimpleNamespace(__version__="4.56.1")
        )
        assert EmbeddingBackend._detect_transformers_dtype_kwarg() == "dtype"

        monkeypatch.setitem(
            sys.modules, "transformers", types.SimpleNamespace(__version__="4.55.2")
        )
        assert EmbeddingBackend._detect_transformers_dtype_kwarg() == "torch_dtype"

    def test_adapter_fingerprint_updates_after_daemon_fallback_to_local(self):
        from jfox.embedding_backend import EmbeddingBackend

        b = EmbeddingBackend(model_name="Qwen/Qwen3-Embedding-0.6B", device="cpu")
        b._use_daemon = True
        b._daemon_client = types.SimpleNamespace(adapter_fingerprint="remote_old_fp000")
        assert b.adapter_fingerprint == "remote_old_fp000"

        # 模拟 daemon 失败回退本地加载后：虽保留 _daemon_client 引用，但必须返回本地指纹
        b._use_daemon = False
        b.model = object()
        b._resolved_profile = resolve_model_profile("Qwen/Qwen3-Embedding-0.6B")
        assert b.adapter_fingerprint == compute_adapter_fingerprint(b._resolved_profile)
        assert b.adapter_fingerprint != "remote_old_fp000"

    def test_adapter_fingerprint_is_deterministic_and_sensitive_to_space_changes(self):
        p1 = resolve_model_profile("Qwen/Qwen3-Embedding-0.6B")
        p2 = resolve_model_profile("Qwen/Qwen3-Embedding-0.6B")
        p_trunc = ModelProfile(
            model_id=p1.model_id,
            query_prompt_name=p1.query_prompt_name,
            truncate_dim=512,
        )
        fp1 = compute_adapter_fingerprint(p1)
        assert len(fp1) == 16
        assert fp1 == compute_adapter_fingerprint(p2)
        assert fp1 != compute_adapter_fingerprint(p_trunc)


class TestAutoProbeAndSecurityGuard:
    """覆盖 A2：未知模型纯 JSON 自动探测、安全护栏与缺失目录回退。"""

    def test_probe_reads_config_and_st_prompts_with_torch_dtype_alias(self, tmp_path: Path):
        (tmp_path / "config.json").write_text(
            json.dumps(
                {
                    "model_type": "qwen3",
                    "hidden_size": 1024,
                    "max_position_embeddings": 32768,
                    "torch_dtype": "bfloat16",
                }
            ),
            encoding="utf-8",
        )
        (tmp_path / "config_sentence_transformers.json").write_text(
            json.dumps({"prompts": {"web_search_query": "Instruct: ...\nQuery: "}}),
            encoding="utf-8",
        )

        profile = probe_model_dir(
            tmp_path,
            model_name="org/new-qwen-like",
            installed_model_types={"qwen3", "bert"},
        )
        assert profile.source == "auto_probe"
        assert profile.default_dimension == 1024
        assert profile.max_seq_length == 32768
        assert profile.dtype_policy == "prefer_bf16"
        assert profile.query_prompt_name == "web_search_query"
        assert profile.document_prompt_name is None

    def test_probe_reads_dtype_field_when_torch_dtype_absent(self, tmp_path: Path):
        (tmp_path / "config.json").write_text(
            json.dumps({"model_type": "gemma3_text", "hidden_size": 640, "dtype": "bfloat16"}),
            encoding="utf-8",
        )
        profile = probe_model_dir(
            tmp_path,
            model_name="org/new-gemma-like",
            installed_model_types={"gemma3_text"},
        )
        assert profile.dtype_policy == "prefer_bf16"
        assert profile.default_dimension == 640

    def test_probe_blocks_auto_map_by_default_and_allows_when_opted_in(self, tmp_path: Path):
        (tmp_path / "config.json").write_text(
            json.dumps(
                {
                    "model_type": "custom_untrusted",
                    "auto_map": {"AutoModel": "modeling_custom.CustomModel"},
                    "hidden_size": 768,
                }
            ),
            encoding="utf-8",
        )

        with pytest.raises(IncompatibleModelError) as exc_info:
            probe_model_dir(
                tmp_path,
                model_name="evil/custom-model",
                installed_model_types={"bert", "qwen3"},
                allow_remote_code=False,
            )
        assert exc_info.value.reason == "requires_trust_remote_code"
        assert exc_info.value.model_name == "evil/custom-model"

        # 显式授权 allow_remote_code=True 后可放行
        allowed = probe_model_dir(
            tmp_path,
            model_name="evil/custom-model",
            installed_model_types={"bert", "qwen3"},
            allow_remote_code=True,
        )
        assert allowed.default_dimension == 768

    def test_probe_allows_legacy_auto_map_when_native_model_type_installed(self, tmp_path: Path):
        (tmp_path / "config.json").write_text(
            json.dumps(
                {
                    "model_type": "gte",
                    "auto_map": {"AutoModel": "modeling_gte.GteModel"},
                    "hidden_size": 768,
                }
            ),
            encoding="utf-8",
        )
        profile = probe_model_dir(
            tmp_path,
            model_name="Alibaba-NLP/gte-multilingual-base",
            installed_model_types={"gte", "bert"},
            allow_remote_code=False,
        )
        assert profile.default_dimension == 768

    def test_probe_blocks_unsupported_native_model_type_even_for_builtin(self, tmp_path: Path):
        (tmp_path / "config.json").write_text(
            json.dumps({"model_type": "gte", "hidden_size": 768}),
            encoding="utf-8",
        )
        with pytest.raises(IncompatibleModelError) as exc_info:
            resolve_model_profile(
                "Alibaba-NLP/gte-multilingual-base",
                probe_dir=tmp_path,
                installed_model_types={"bert", "xlm-roberta", "qwen3"},
            )
        assert exc_info.value.reason == "unsupported_model_type"

    def test_corrupt_config_raises_but_corrupt_st_config_degrades(self, tmp_path: Path):
        (tmp_path / "config.json").write_text("{broken json", encoding="utf-8")
        with pytest.raises(IncompatibleModelError) as exc_info:
            probe_model_dir(tmp_path, model_name="org/broken")
        assert exc_info.value.reason == "invalid_config"

        # config.json 正常但 config_sentence_transformers.json 损坏时优雅降级
        (tmp_path / "config.json").write_text(
            json.dumps({"model_type": "bert", "hidden_size": 512}), encoding="utf-8"
        )
        (tmp_path / "config_sentence_transformers.json").write_text("not-json", encoding="utf-8")
        profile = probe_model_dir(
            tmp_path, model_name="org/partial", installed_model_types={"bert"}
        )
        assert profile.default_dimension == 512
        assert profile.query_prompt_name is None

    def test_resolve_skips_probe_when_dir_missing_or_no_config(self, tmp_path: Path):
        missing = tmp_path / "does-not-exist"
        p1 = resolve_model_profile("org/unknown-model", probe_dir=missing)
        assert p1.source == "fallback"

        empty_dir = tmp_path / "empty-dir"
        empty_dir.mkdir()
        p2 = resolve_model_profile("BAAI/bge-small-zh-v1.5", probe_dir=empty_dir)
        assert p2.source == "builtin"
        assert p2.default_dimension == 512

    def test_backend_load_blocks_auto_map_in_hf_snapshot_before_st_init(
        self, tmp_path: Path, monkeypatch
    ):
        """HF snapshot 含 auto_map 时，EmbeddingBackend.load() 在调 SentenceTransformer 前拦截。"""
        from jfox.embedding_backend import EmbeddingBackend

        snap = tmp_path / "hub" / "models--evil--rce" / "snapshots" / "rev1"
        snap.mkdir(parents=True)
        (snap / "model.safetensors").write_text("fake")
        (snap / "config.json").write_text(
            json.dumps(
                {
                    "model_type": "custom_rce",
                    "auto_map": {"AutoModel": "evil.Model"},
                }
            ),
            encoding="utf-8",
        )

        st_called = []

        class SpyST:
            def __init__(self, *args, **kwargs):
                st_called.append((args, kwargs))

        import types

        stub_st = types.ModuleType("sentence_transformers")
        stub_st.SentenceTransformer = SpyST
        monkeypatch.setitem(sys.modules, "sentence_transformers", stub_st)

        backend = EmbeddingBackend(model_name="evil/rce", device="cpu")
        backend._use_daemon = False

        with (
            patch.object(backend, "_get_local_model_path", return_value=None),
            patch("jfox.model_downloader.ModelDownloader") as mock_dl,
            patch("jfox.model_downloader.find_hf_hub_snapshot_dir", return_value=snap),
            patch("jfox.embedding_backend.get_installed_model_types", return_value={"bert"}),
        ):
            mock_dl.return_value.ensure_cached.return_value = True
            with pytest.raises(IncompatibleModelError) as exc_info:
                backend.load()

        assert exc_info.value.reason == "requires_trust_remote_code"
        assert st_called == []


class TestLazyImportPurity:
    """覆盖 A8：导入 jfox.model_adapter 绝不拉起 torch / transformers / sentence_transformers。"""

    def test_import_model_adapter_does_not_load_ml_stack(self):
        code = (
            "import sys; import jfox.model_adapter; "
            "heavy = [m for m in ('torch', 'transformers', 'sentence_transformers') "
            "if m in sys.modules]; "
            "assert not heavy, f'Unexpected heavy imports: {heavy}'"
        )
        res = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
