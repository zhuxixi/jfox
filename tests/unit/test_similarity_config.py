"""Unit tests for GlobalConfig similarity S2 policy section (#714)."""

from __future__ import annotations

import json

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

from jfox.global_config import (
    GlobalConfig,
    GlobalConfigManager,
    SimilarityConfig,
    SimilarityPolicyOverride,
)


def test_similarity_config_defaults_to_none_for_dimension_calibration():
    cfg = SimilarityConfig()
    assert cfg.pass_below is None
    assert cfg.gray_below is None
    assert cfg.overrides == {}
    assert cfg.model_overrides == {}
    assert cfg.to_dict() == {
        "pass_below": None,
        "gray_below": None,
        "overrides": {},
        "model_overrides": {},
    }


def test_similarity_config_roundtrip_and_sorted_overrides():
    cfg = SimilarityConfig(
        pass_below=35,
        gray_below=88,
        overrides={
            "z_kb": SimilarityPolicyOverride(pass_below=40),
            "a_kb": SimilarityPolicyOverride(pass_below=30, gray_below=85),
        },
    )
    serialized = cfg.to_dict()
    assert list(serialized["overrides"].keys()) == ["a_kb", "z_kb"]
    restored = SimilarityConfig.from_dict(serialized)
    assert restored == cfg


def test_similarity_config_sanitizes_malformed_values_and_bools():
    cfg = SimilarityConfig.from_dict(
        {
            "pass_below": True,  # bool must not be coerced to 1
            "gray_below": 101,  # out of range
            "overrides": {
                "bad_type": "strict",
                "empty_vals": {"pass_below": None, "gray_below": None},
                "inverted": {"pass_below": 80, "gray_below": 70},
                "float_val": {"pass_below": 42.5, "gray_below": False},
                "  ": {"pass_below": 30},
                "jfox": {"pass_below": 40, "gray_below": 90},
            },
        }
    )
    assert cfg.pass_below is None
    assert cfg.gray_below is None
    assert list(cfg.overrides.keys()) == ["jfox"]
    assert cfg.overrides["jfox"] == SimilarityPolicyOverride(pass_below=40, gray_below=90)


def test_similarity_config_inverted_global_pair_resets_safely():
    cfg = SimilarityConfig(pass_below=90, gray_below=90)
    assert cfg.pass_below is None
    assert cfg.gray_below is None


def test_similarity_config_non_dict_returns_defaults():
    assert SimilarityConfig.from_dict("strict") == SimilarityConfig()
    assert SimilarityConfig.from_dict(None) == SimilarityConfig()
    assert SimilarityConfig.from_dict([45, 90]) == SimilarityConfig()


def test_global_config_roundtrip_and_unknown_keys_preserved(tmp_path):
    cfg_path = tmp_path / "zk_config.json"
    raw = {
        "default": "work",
        "knowledge_bases": {
            "work": {"path": str(tmp_path / "work"), "created": "2026-12-27T00:00:00"}
        },
        "similarity": {
            "pass_below": 42,
            "gray_below": 90,
            "overrides": {"work": {"pass_below": 38}},
            "future_flag": "keep-me",
        },
    }
    cfg_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    mgr = GlobalConfigManager(config_path=cfg_path)
    sim_cfg = mgr.get_similarity_config()
    assert sim_cfg.pass_below == 42
    assert sim_cfg.gray_below == 90
    assert sim_cfg.overrides["work"] == SimilarityPolicyOverride(pass_below=38, gray_below=None)

    assert mgr.update_similarity_config(gray_below=92) is True
    reloaded = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert reloaded["similarity"]["pass_below"] == 42
    assert reloaded["similarity"]["gray_below"] == 92
    assert reloaded["similarity"]["overrides"]["work"]["pass_below"] == 38
    assert reloaded["similarity"]["future_flag"] == "keep-me"


def test_legacy_global_config_without_similarity_section_loads_cleanly():
    gc = GlobalConfig.from_dict({"default": "default", "knowledge_bases": {}})
    assert gc.similarity == SimilarityConfig()


def test_similarity_config_model_overrides_roundtrip_and_sanitization():
    cfg = SimilarityConfig.from_dict(
        {
            "model_overrides": {
                "Qwen/Qwen3-Embedding-0.6B": {"pass_below": 35, "gray_below": 88},
                "BAAI/bge-m3": {"pass_below": 45},
                "bad_inverted": {"pass_below": 90, "gray_below": 80},
                "  ": {"pass_below": 25},
                "bad_type": "strict",
            }
        }
    )
    assert list(cfg.model_overrides.keys()) == [
        "Qwen/Qwen3-Embedding-0.6B",
        "BAAI/bge-m3",
    ]
    serialized = cfg.to_dict()
    assert list(serialized["model_overrides"].keys()) == [
        "BAAI/bge-m3",
        "Qwen/Qwen3-Embedding-0.6B",
    ]
    assert SimilarityConfig.from_dict(serialized) == cfg
