"""模型雷达发现源、配置解析与零权重准入过滤离线单元测试（#720）。

命名严格避开 tests/conftest.py 自动慢测打标关键词，确保 Fast CI 0 deselected。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Mapping, Tuple

import pytest

from jfox.eval.radar import run_radar_discover
from jfox.eval.radar_admission import (
    estimate_params_b_from_name,
    evaluate_candidate_admission,
    extract_hf_model_metadata,
)
from jfox.eval.radar_models import (
    DEFAULT_HARDWARE_ADMISSION_LIMITS,
    DiscoveredCandidate,
    HFHubSourceConfig,
    LeaderboardSourceConfig,
    ManualCandidateSpec,
    RadarConfig,
    is_valid_model_id,
    load_manual_candidates_file,
    load_radar_config,
)
from jfox.eval.radar_sources import (
    discover_from_hf_hub,
    discover_from_leaderboard,
    merge_discovered_candidates,
    resolve_hf_endpoint,
)


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


class TestRadarConfigAndParsing:
    """配置解析、手工清单读取与 model_id 安全校验。"""

    def test_valid_and_unsafe_model_ids(self) -> None:
        assert is_valid_model_id("BAAI/bge-m3")
        assert is_valid_model_id("Qwen/Qwen3-Model-0.6B")
        assert is_valid_model_id("microsoft/harrier-oss-v1-270m")
        assert not is_valid_model_id("plain-name-no-org")
        assert not is_valid_model_id("../escape/model")
        assert not is_valid_model_id("org/model?foo=1")
        assert not is_valid_model_id("org/model#frag")
        assert not is_valid_model_id("org\\model")

    def test_load_radar_config_yaml_and_overrides(self, tmp_path: Path) -> None:
        cfg_file = tmp_path / "radar.yaml"
        cfg_file.write_text(
            "\n".join(
                [
                    "hf_hub:",
                    "  enabled: true",
                    "  organizations: [BAAI, Qwen]",
                    "  lookback_days: 30",
                    "  limit_per_org: 5",
                    "  endpoint: https://hf-mirror.com",
                    "hardware_limits:",
                    "  gpu:",
                    "    max_params_b: 2.0",
                    "    max_weight_gb: 8.0",
                    "allow_unlisted_license: true",
                    "min_max_seq_length: 1024",
                    "manual_models:",
                    "  - BAAI/bge-m3",
                    "  - model_id: Qwen/Qwen3-0.6B",
                    "    license: apache-2.0",
                    "    params_b: 0.6",
                    "exclude_models: [Org/old-model]",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        cfg = load_radar_config(cfg_file)
        assert cfg.hf_hub.organizations == ("BAAI", "Qwen")
        assert cfg.hf_hub.lookback_days == 30
        assert cfg.hf_hub.limit_per_org == 5
        assert cfg.hf_hub.endpoint == "https://hf-mirror.com"
        assert cfg.limits_for("gpu").max_params_b == 2.0
        assert cfg.limits_for("cpu_8c").max_params_b == 0.6
        assert cfg.allow_unlisted_license is True
        assert cfg.min_max_seq_length == 1024
        assert len(cfg.manual_models) == 2
        assert cfg.manual_models[1].license == "apache-2.0"
        assert cfg.exclude_models == ("Org/old-model",)

    def test_load_radar_config_rejects_unknown_field(self, tmp_path: Path) -> None:
        cfg_file = tmp_path / "bad.yaml"
        cfg_file.write_text("unknown_top_key: 123\n", encoding="utf-8")
        with pytest.raises(ValueError, match="未识别字段"):
            load_radar_config(cfg_file)

    def test_load_manual_candidates_txt_and_yaml(self, tmp_path: Path) -> None:
        txt = tmp_path / "manual.txt"
        txt.write_text(
            "# comment line\nBAAI/bge-m3\nQwen/Qwen3-0.6B # inline note\nBAAI/bge-m3\n",
            encoding="utf-8",
        )
        specs = load_manual_candidates_file(txt)
        assert [s.model_id for s in specs] == ["BAAI/bge-m3", "Qwen/Qwen3-0.6B"]

        yml = tmp_path / "manual.yaml"
        yml.write_text(
            "models:\n  - model_id: Org/demo-0.5b\n    license: mit\n    revision_sha: abc123\n",
            encoding="utf-8",
        )
        specs_y = load_manual_candidates_file(yml)
        assert len(specs_y) == 1
        assert specs_y[0].revision_sha == "abc123"
        assert specs_y[0].license == "mit"


class TestMetadataExtractionAndAdmission:
    """HF 元数据提取、参数/体积防重复计重与零权重准入过滤。"""

    def test_estimate_params_from_name_conservative(self) -> None:
        assert estimate_params_b_from_name("Qwen/Qwen3-Model-0.6B") == 0.6
        assert estimate_params_b_from_name("microsoft/harrier-oss-v1-270m") == 0.27
        assert estimate_params_b_from_name("Org/model-1.5b-instruct") == 1.5
        # 版本号与无单位后缀绝不误算
        assert estimate_params_b_from_name("BAAI/bge-m3") is None
        assert estimate_params_b_from_name("BAAI/bge-small-zh-v1.5") is None

    def test_extract_hf_metadata_avoids_double_counting_weights(self) -> None:
        one_gb = 1024**3
        raw = {
            "id": "Org/multi-format-0.6b",
            "sha": "deadbeef12345678",
            "gated": "manual",
            "cardData": {"license": "Apache-2.0"},
            "safetensors": {"total": 600_000_000},
            "pipeline_tag": "feature-extraction",
            "tags": ["sentence-transformers", "license:mit"],
            "siblings": [
                {"rfilename": "model.safetensors", "size": one_gb},
                {"rfilename": "pytorch_model.bin", "size": one_gb},
                {"rfilename": "onnx/model.onnx", "size": one_gb},
                {"rfilename": "gguf/model-q8.gguf", "size": one_gb},
            ],
        }
        meta = extract_hf_model_metadata(raw)
        assert meta["revision_sha"] == "deadbeef12345678"
        assert meta["gated"] is True
        assert meta["license"] == "apache-2.0"
        assert meta["license_source"] == "hf_card_data"
        assert meta["params_b"] == 0.6
        assert meta["params_source"] == "hf_safetensors"
        # 仅计主根级 .safetensors（1.0 GB），绝不把 .bin / onnx / gguf 累加为 4.0 GB
        assert meta["weight_gb"] == 1.0

    def test_admission_license_rules_and_unlisted_switch(self) -> None:
        native_types = {"qwen3", "xlm-roberta", "bert"}
        limits = DEFAULT_HARDWARE_ADMISSION_LIMITS["gpu"]

        # 1. 白名单商用开源放行
        ok_cand = DiscoveredCandidate(
            model_id="Org/good-0.6b",
            revision_sha="rev1",
            license="apache-2.0",
            license_source="hf_card_data",
            gated=False,
            params_b=0.6,
            weight_gb=1.2,
            config_data={"model_type": "qwen3", "max_position_embeddings": 8192},
        )
        res_ok = evaluate_candidate_admission(
            ok_cand,
            hardware_profile="gpu",
            limits=limits,
            installed_model_types=native_types,
        )
        assert res_ok.status == "admitted"
        assert res_ok.model_type == "qwen3"
        assert res_ok.max_seq_length == 8192

        # 2. 受限非商用许可拦截
        nc_cand = DiscoveredCandidate(
            model_id="Org/nc-model",
            revision_sha="rev2",
            license="cc-by-nc-4.0",
            gated=False,
            params_b=0.5,
            config_data={"model_type": "bert"},
        )
        res_nc = evaluate_candidate_admission(
            nc_cand,
            hardware_profile="gpu",
            limits=limits,
            installed_model_types=native_types,
        )
        assert res_nc.status == "filtered"
        assert res_nc.filter_reason == "disallowed_license"

        # 3. 无协议声明默认拦截
        no_lic = DiscoveredCandidate(
            model_id="Org/nolic-model",
            revision_sha="rev3",
            license=None,
            gated=False,
            params_b=0.5,
            config_data={"model_type": "bert"},
        )
        res_nolic = evaluate_candidate_admission(
            no_lic,
            hardware_profile="gpu",
            limits=limits,
            installed_model_types=native_types,
        )
        assert res_nolic.status == "filtered"
        assert res_nolic.filter_reason == "missing_license"

        # 4. 非标准许可（如 gemma）默认拦截，allow_unlisted_license=True 放行并带 warning
        gemma = DiscoveredCandidate(
            model_id="google/demo-gemma",
            revision_sha="rev4",
            license="gemma",
            gated=False,
            params_b=0.5,
            config_data={"model_type": "bert"},
        )
        res_gemma_block = evaluate_candidate_admission(
            gemma,
            hardware_profile="gpu",
            limits=limits,
            installed_model_types=native_types,
            allow_unlisted_license=False,
        )
        assert res_gemma_block.status == "filtered"
        assert res_gemma_block.filter_reason == "unapproved_license"

        res_gemma_allow = evaluate_candidate_admission(
            gemma,
            hardware_profile="gpu",
            limits=limits,
            installed_model_types=native_types,
            allow_unlisted_license=True,
        )
        assert res_gemma_allow.status == "admitted"
        assert any("unlisted_license_requires_review" in w for w in res_gemma_allow.warnings)

    def test_admission_gated_hardware_limits_and_arch_checks(self) -> None:
        native_types = {"bert", "qwen3"}

        # Gated 仓库拦截
        gated_res = evaluate_candidate_admission(
            DiscoveredCandidate(
                model_id="Org/gated-model",
                license="mit",
                gated=True,
                params_b=0.3,
                config_data={"model_type": "bert"},
            ),
            hardware_profile="gpu",
            limits=DEFAULT_HARDWARE_ADMISSION_LIMITS["gpu"],
            installed_model_types=native_types,
        )
        assert gated_res.status == "filtered"
        assert gated_res.filter_reason == "gated_model"

        # CPU 档参数量上限拦截（0.8B > cpu_8c 0.6B）
        oversize_res = evaluate_candidate_admission(
            DiscoveredCandidate(
                model_id="Org/mid-0.8b",
                license="mit",
                gated=False,
                params_b=0.8,
                weight_gb=1.6,
                config_data={"model_type": "bert"},
            ),
            hardware_profile="cpu_8c",
            limits=DEFAULT_HARDWARE_ADMISSION_LIMITS["cpu_8c"],
            installed_model_types=native_types,
        )
        assert oversize_res.status == "filtered"
        assert oversize_res.filter_reason == "exceeds_param_limit"

        # 权重体积超限拦截（gpu 6.0GB）
        heavy_weight_res = evaluate_candidate_admission(
            DiscoveredCandidate(
                model_id="Org/heavy-weight",
                license="mit",
                gated=False,
                params_b=1.2,
                weight_gb=7.5,
                config_data={"model_type": "bert"},
            ),
            hardware_profile="gpu",
            limits=DEFAULT_HARDWARE_ADMISSION_LIMITS["gpu"],
            installed_model_types=native_types,
        )
        assert heavy_weight_res.status == "filtered"
        assert heavy_weight_res.filter_reason == "exceeds_weight_limit"

        # auto_map 未开 allow_remote_code 拦截；开启后放行
        remote_cand = DiscoveredCandidate(
            model_id="Alibaba-NLP/custom-arch",
            license="apache-2.0",
            gated=False,
            params_b=0.3,
            config_data={"model_type": "new", "auto_map": {"AutoModel": "modeling.NewModel"}},
        )
        remote_block = evaluate_candidate_admission(
            remote_cand,
            hardware_profile="gpu",
            limits=DEFAULT_HARDWARE_ADMISSION_LIMITS["gpu"],
            installed_model_types=native_types,
            allow_remote_code=False,
        )
        assert remote_block.status == "filtered"
        assert remote_block.filter_reason == "requires_trust_remote_code"
        assert remote_block.requires_trust_remote_code is True

        remote_ok = evaluate_candidate_admission(
            remote_cand,
            hardware_profile="gpu",
            limits=DEFAULT_HARDWARE_ADMISSION_LIMITS["gpu"],
            installed_model_types=native_types,
            allow_remote_code=True,
        )
        assert remote_ok.status == "admitted"

        # 不支持的原生 model_type 拦截
        unsup_res = evaluate_candidate_admission(
            DiscoveredCandidate(
                model_id="Org/future-arch",
                license="mit",
                gated=False,
                params_b=0.3,
                config_data={"model_type": "future_transformer_v9"},
            ),
            hardware_profile="gpu",
            limits=DEFAULT_HARDWARE_ADMISSION_LIMITS["gpu"],
            installed_model_types=native_types,
        )
        assert unsup_res.status == "filtered"
        assert unsup_res.filter_reason == "unsupported_model_type"

        # 无 transformers 环境（installed_model_types=None）仍拦截 auto_map，正常架构带 warning 放行
        no_tf_remote = evaluate_candidate_admission(
            remote_cand,
            hardware_profile="gpu",
            limits=DEFAULT_HARDWARE_ADMISSION_LIMITS["gpu"],
            installed_model_types=None,
            allow_remote_code=False,
        )
        assert no_tf_remote.filter_reason == "requires_trust_remote_code"

        no_tf_ok = evaluate_candidate_admission(
            DiscoveredCandidate(
                model_id="Org/plain-bert",
                license="mit",
                gated=False,
                params_b=0.3,
                config_data={"model_type": "bert"},
            ),
            hardware_profile="gpu",
            limits=DEFAULT_HARDWARE_ADMISSION_LIMITS["gpu"],
            installed_model_types=None,
        )
        assert no_tf_ok.status == "admitted"
        assert "transformers_not_installed_model_type_unchecked" in no_tf_ok.warnings


class TestSourcesAndDegradation:
    """多源发现合并、HF_ENDPOINT 支持、单源超时降级与离线零外网保障。"""

    def test_resolve_hf_endpoint_env_and_validation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HF_ENDPOINT", "https://hf-mirror.com/")
        assert resolve_hf_endpoint(None) == "https://hf-mirror.com"
        assert resolve_hf_endpoint("https://custom.hf.local") == "https://custom.hf.local"
        with pytest.raises(ValueError, match="仅允许 http/https"):
            resolve_hf_endpoint("file:///etc/passwd")

    def test_hf_hub_single_org_failure_degrades_cleanly(self) -> None:
        now = datetime(2026, 12, 28, tzinfo=timezone.utc)

        def fake_http(
            url: str, headers: Mapping[str, str], timeout: float, max_bytes: int
        ) -> Tuple[int, bytes]:
            if "author=BadOrg" in url:
                raise RuntimeError("timed out")
            return (
                200,
                _json_bytes(
                    [
                        {
                            "id": "GoodOrg/new-0.6b",
                            "sha": "rev_new_1",
                            "gated": False,
                            "cardData": {"license": "mit"},
                            "pipeline_tag": "feature-extraction",
                            "lastModified": "2026-12-20T00:00:00Z",
                            "safetensors": {"total": 600_000_000},
                        },
                        {
                            "id": "GoodOrg/too-old-0.6b",
                            "sha": "rev_old",
                            "gated": False,
                            "cardData": {"license": "mit"},
                            "pipeline_tag": "feature-extraction",
                            "lastModified": "2024-01-01T00:00:00Z",
                        },
                        {
                            "id": "GoodOrg/wrong-task",
                            "sha": "rev_task",
                            "pipeline_tag": "text-generation",
                            "lastModified": "2026-12-25T00:00:00Z",
                        },
                    ]
                ),
            )

        cands, errs = discover_from_hf_hub(
            HFHubSourceConfig(
                organizations=("BadOrg", "GoodOrg"),
                lookback_days=90,
                limit_per_org=10,
            ),
            timeout_seconds=5.0,
            http_get=fake_http,
            now_utc=now,
        )
        assert [c.model_id for c in cands] == ["GoodOrg/new-0.6b"]
        assert len(errs) == 1
        assert errs[0].source == "hf_hub:BadOrg"

    def test_leaderboard_local_and_remote_never_leaks_hf_token(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HF_TOKEN", "hf_super_secret_token")
        local_lb = tmp_path / "cmteb.json"
        local_lb.write_text(
            json.dumps(
                {
                    "models": [
                        {"model_id": "Org/top-zh", "score": 72.5, "languages": ["zh", "en"]},
                        {"model_id": "Org/en-only", "score": 80.0, "languages": ["en"]},
                        {"model_id": "Org/low-zh", "score": 50.0, "languages": ["zh"]},
                    ]
                }
            ),
            encoding="utf-8",
        )
        cands, err = discover_from_leaderboard(
            LeaderboardSourceConfig(
                name="cmteb-local",
                path=str(local_lb),
                min_score=65.0,
                languages=("zh",),
            ),
            offline=True,
            timeout_seconds=5.0,
        )
        assert err is None
        assert [c.model_id for c in cands] == ["Org/top-zh"]

        seen_headers: List[Mapping[str, str]] = []

        def fake_http(
            url: str, headers: Mapping[str, str], timeout: float, max_bytes: int
        ) -> Tuple[int, bytes]:
            seen_headers.append(dict(headers))
            return 200, _json_bytes(["Org/remote-a", "Org/remote-b"])

        rcands, rerr = discover_from_leaderboard(
            LeaderboardSourceConfig(
                name="mteb-remote",
                url="https://example.org/leaderboard.json",
                top_n=1,
            ),
            offline=False,
            timeout_seconds=5.0,
            http_get=fake_http,
        )
        assert rerr is None
        assert [c.model_id for c in rcands] == ["Org/remote-a"]
        assert seen_headers and "Authorization" not in seen_headers[0]

    def test_merge_discovered_candidates_priority(self) -> None:
        merged = merge_discovered_candidates(
            [
                DiscoveredCandidate(
                    model_id="Org/m1",
                    sources=("leaderboard:cmteb",),
                    license="mit",
                    license_source="leaderboard",
                    leaderboard_score=71.2,
                ),
                DiscoveredCandidate(
                    model_id="Org/m1",
                    sources=("manual",),
                    revision_sha="rev_manual",
                    license="apache-2.0",
                    license_source="manual_override",
                ),
            ]
        )
        assert len(merged) == 1
        assert merged[0].sources == ("leaderboard:cmteb", "manual")
        assert merged[0].license == "apache-2.0"
        assert merged[0].revision_sha == "rev_manual"
        assert merged[0].leaderboard_score == 71.2

    def test_run_radar_discover_degrades_on_external_failure_and_preserves_manual(
        self, tmp_path: Path
    ) -> None:
        def fake_http(
            url: str, headers: Mapping[str, str], timeout: float, max_bytes: int
        ) -> Tuple[int, bytes]:
            if "/api/models?" in url:
                raise RuntimeError("connection timeout")
            if "/api/models/Org/manual-ok" in url:
                return (
                    200,
                    _json_bytes(
                        {
                            "id": "Org/manual-ok",
                            "sha": "rev_ok_001",
                            "gated": False,
                            "cardData": {"license": "mit"},
                            "safetensors": {"total": 500_000_000},
                        }
                    ),
                )
            if "/Org/manual-ok/resolve/rev_ok_001/config.json" in url:
                return 200, _json_bytes({"model_type": "bert", "max_position_embeddings": 512})
            if "/api/models/Org/manual-gated" in url:
                return 401, b"unauthorized"
            return 404, b"not found"

        cfg = RadarConfig(
            hf_hub=HFHubSourceConfig(enabled=True, organizations=("DownOrg",)),
            manual_models=(
                ManualCandidateSpec(model_id="Org/manual-ok"),
                ManualCandidateSpec(model_id="Org/manual-gated"),
            ),
        )
        report = run_radar_discover(
            config=cfg,
            hardware_profile="gpu",
            snapshot_hash="snap001",
            ledger_path=tmp_path / "ledger.json",
            offline=False,
            http_get=fake_http,
            installed_model_types={"bert"},
            use_detected_model_types=False,
        )
        assert len(report.source_errors) == 1
        assert report.source_errors[0].source == "hf_hub:DownOrg"
        assert [c.model_id for c in report.candidates] == ["Org/manual-ok"]
        assert [f.model_id for f in report.filtered] == ["Org/manual-gated"]
        assert report.filtered[0].filter_reason == "gated_model"

    def test_run_radar_discover_offline_zero_http_and_local_cache(self, tmp_path: Path) -> None:
        called: List[str] = []

        def forbid_http(
            url: str, headers: Mapping[str, str], timeout: float, max_bytes: int
        ) -> Tuple[int, bytes]:
            called.append(url)
            raise AssertionError("offline 模式下禁止任何 HTTP 请求")

        local_models = tmp_path / "local_models"
        model_dir = local_models / "BAAI--bge-m3"
        model_dir.mkdir(parents=True)
        (model_dir / "config.json").write_text(
            json.dumps({"model_type": "xlm-roberta", "max_position_embeddings": 8192}),
            encoding="utf-8",
        )

        report = run_radar_discover(
            manual_models=("BAAI/bge-m3", "Org/not-cached"),
            hardware_profile="gpu",
            snapshot_hash="snap_offline",
            ledger_path=tmp_path / "ledger.json",
            offline=True,
            http_get=forbid_http,
            installed_model_types={"xlm-roberta"},
            use_detected_model_types=False,
            local_models_root=local_models,
            hf_hub_cache_root=tmp_path / "empty_hf",
        )
        assert called == []
        assert [c.model_id for c in report.candidates] == ["BAAI/bge-m3"]
        assert report.candidates[0].license == "mit"
        assert [f.model_id for f in report.filtered] == ["Org/not-cached"]
        # Org/not-cached 缺少协议，先被 missing_license 过滤；若补手工许可则触发 metadata_unavailable_offline
        report2 = run_radar_discover(
            config=RadarConfig(
                hf_hub=HFHubSourceConfig(enabled=False),
                manual_models=(ManualCandidateSpec(model_id="Org/not-cached", license="mit"),),
            ),
            hardware_profile="gpu",
            snapshot_hash="snap_offline",
            ledger_path=tmp_path / "ledger.json",
            offline=True,
            http_get=forbid_http,
            installed_model_types={"xlm-roberta"},
            use_detected_model_types=False,
            local_models_root=local_models,
            hf_hub_cache_root=tmp_path / "empty_hf",
        )
        assert report2.filtered[0].filter_reason == "metadata_unavailable_offline"
        assert report2.filtered[0].retryable is True

    def test_token_401_classified_as_retryable_auth_failed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HF_TOKEN", "hf_expired_token_123")

        def fake_http(
            url: str, headers: Mapping[str, str], timeout: float, max_bytes: int
        ) -> Tuple[int, bytes]:
            if "/api/models/Org/expired-token-target" in url:
                return 401, b"Invalid credentials"
            if "/api/models/Org/real-forbidden-target" in url:
                return 403, b"Forbidden gated repo"
            return 404, b"not found"

        cfg = RadarConfig(
            hf_hub=HFHubSourceConfig(enabled=False),
            manual_models=(
                ManualCandidateSpec(model_id="Org/expired-token-target"),
                ManualCandidateSpec(model_id="Org/real-forbidden-target"),
            ),
        )
        report = run_radar_discover(
            config=cfg,
            hardware_profile="gpu",
            snapshot_hash="snap_auth",
            ledger_path=tmp_path / "ledger.json",
            offline=False,
            http_get=fake_http,
            installed_model_types={"bert"},
            use_detected_model_types=False,
        )
        by_id = {f.model_id: f for f in report.filtered}
        assert by_id["Org/expired-token-target"].filter_reason == "auth_failed"
        assert by_id["Org/expired-token-target"].retryable is True
        assert by_id["Org/expired-token-target"].gated is False
        assert by_id["Org/real-forbidden-target"].filter_reason == "gated_model"
        assert by_id["Org/real-forbidden-target"].retryable is False
        assert any("auth_failed" in w for w in report.warnings)

    def test_cross_origin_redirect_strips_authorization_and_rejects_bad_scheme(self) -> None:
        from urllib.error import URLError
        from urllib.request import Request

        from jfox.eval.radar_sources import _CrossOriginSafeRedirectHandler

        handler = _CrossOriginSafeRedirectHandler()
        orig = Request(
            "https://huggingface.co/Org/m/resolve/main/config.json",
            headers={"Authorization": "Bearer secret-tok", "Accept": "application/json"},
        )

        # 同源重定向保留 Authorization
        same_origin = handler.redirect_request(
            orig, None, 302, "Found", {}, "https://huggingface.co/other/path/config.json"
        )
        assert same_origin is not None
        assert same_origin.get_header("Authorization") == "Bearer secret-tok"

        # 跨主机重定向自动剥离 Authorization，但保留普通 Accept 头
        cross_origin = handler.redirect_request(
            orig, None, 302, "Found", {}, "https://cdn-lfs.other-host.example/config.json"
        )
        assert cross_origin is not None
        assert cross_origin.get_header("Authorization") is None
        assert cross_origin.get_header("Accept") == "application/json"

        # 非 http/https 协议重定向直接拒绝
        with pytest.raises(URLError, match="非法协议"):
            handler.redirect_request(orig, None, 302, "Found", {}, "file:///etc/passwd")

    def test_conftest_isolates_model_radar_ledger_env(self) -> None:
        import os

        env_ledger = os.environ.get("JFOX_MODEL_RADAR_LEDGER", "")
        assert env_ledger
        assert ".jfox-eval" not in env_ledger
        assert "model_radar_ledger_test.json" in env_ledger
