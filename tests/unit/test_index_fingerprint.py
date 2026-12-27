"""索引模型指纹持久化、联合校验与 #693 协同接口纯逻辑单测（#718 A1）。

命名与 parametrize ID 刻意避开 conftest.py 的慢测关键词，确保全部用例进入 CI Fast（0 deselected）。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from jfox.index_state import (
    UNKNOWN_MODEL_LABEL,
    IndexFingerprint,
    RuntimeModelIdentity,
    build_rebuild_state,
    evaluate_index_compatibility,
    extract_index_fingerprint,
    format_fingerprint_mismatch_warning,
    merge_fingerprint_state,
    requires_full_rebuild,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class TestIndexFingerprintExtraction:
    """纯函数提取与清洗测试：容错畸形字段与占位符。"""

    def test_extract_handles_none_and_legacy_state(self):
        assert extract_index_fingerprint(None) == IndexFingerprint()
        assert extract_index_fingerprint({"last_rebuild": "2026-12-24T09:53:12"}) == (
            IndexFingerprint()
        )
        assert extract_index_fingerprint({"embedding_model": "auto"}).is_empty()
        assert extract_index_fingerprint({"embedding_model": "unknown"}).is_empty()
        assert extract_index_fingerprint({"embedding_dimension": True}).is_empty()
        assert extract_index_fingerprint({"embedding_dimension": 0}).is_empty()

    def test_extract_parses_valid_fields(self):
        fp = extract_index_fingerprint(
            {
                "embedding_model": "BAAI/bge-m3",
                "adapter_fingerprint": "0123456789abcdef",
                "embedding_dimension": 1024,
            }
        )
        assert fp.embedding_model == "BAAI/bge-m3"
        assert fp.adapter_fingerprint == "0123456789abcdef"
        assert fp.embedding_dimension == 1024
        assert fp.has_model_identity() is True
        assert fp.is_empty() is False


class TestEvaluateIndexCompatibilityMatrix:
    """覆盖 #718 四大核心场景 + 空库/旧 daemon/运行未知边界。"""

    def test_same_dim_model_switch_detected(self):
        """场景 1：同维度换模型（1024d BGE-M3 -> 1024d Qwen3-0.6B）必须判 mismatch。"""
        stored = IndexFingerprint(
            embedding_model="BAAI/bge-m3",
            adapter_fingerprint="aaaa1111bbbb2222",
            embedding_dimension=1024,
        )
        current = RuntimeModelIdentity(
            model="Qwen/Qwen3-Embedding-0.6B",
            adapter_fingerprint="cccc3333dddd4444",
            dimension=1024,
            source="daemon",
        )
        res = evaluate_index_compatibility(stored, current, observed_dimension=1024, index_count=42)
        assert res.status == "mismatch"
        assert res.consistent is False
        assert res.needs_full_rebuild is True
        assert res.threshold_recalibration_needed is True
        assert "dimension_mismatch" not in res.reasons
        assert "model_mismatch" in res.reasons
        assert "adapter_fingerprint_mismatch" in res.reasons

    def test_cross_dim_model_switch_detected(self):
        """场景 2：跨维度换模型（512d bge-small-zh -> 1024d bge-m3）触发维度+模型+指纹三联失配。"""
        stored = IndexFingerprint(
            embedding_model="BAAI/bge-small-zh-v1.5",
            adapter_fingerprint="1111aaaa2222bbbb",
            embedding_dimension=512,
        )
        current = RuntimeModelIdentity(
            model="BAAI/bge-m3",
            adapter_fingerprint="3333cccc4444dddd",
            dimension=1024,
            source="daemon",
        )
        res = evaluate_index_compatibility(stored, current, observed_dimension=512, index_count=10)
        assert res.status == "mismatch"
        assert res.reasons == (
            "dimension_mismatch",
            "model_mismatch",
            "adapter_fingerprint_mismatch",
        )
        assert res.indexed_dimension == 512

    def test_same_model_adapter_fingerprint_change_detected(self):
        """场景 3：同模型改适配指纹（如 MRL 截断或提示词变更）即使维度相同也必须判 mismatch。"""
        stored = IndexFingerprint(
            embedding_model="Qwen/Qwen3-Embedding-0.6B",
            adapter_fingerprint="oldfp00001111222",
            embedding_dimension=1024,
        )
        current_same_dim = RuntimeModelIdentity(
            model="Qwen/Qwen3-Embedding-0.6B",
            adapter_fingerprint="newfp33334444555",
            dimension=1024,
            source="local",
        )
        res = evaluate_index_compatibility(stored, current_same_dim, observed_dimension=1024)
        assert res.status == "mismatch"
        assert res.reasons == ("adapter_fingerprint_mismatch",)
        assert res.needs_full_rebuild is True

        # MRL 截断降维到 512：同时命中 dimension_mismatch 与 adapter_fingerprint_mismatch
        current_mrl = RuntimeModelIdentity(
            model="Qwen/Qwen3-Embedding-0.6B",
            adapter_fingerprint="mrlfp51200000000",
            dimension=512,
            source="local",
        )
        res_mrl = evaluate_index_compatibility(stored, current_mrl, observed_dimension=1024)
        assert res_mrl.status == "mismatch"
        assert res_mrl.reasons == ("dimension_mismatch", "adapter_fingerprint_mismatch")

    def test_legacy_index_without_model_fields_is_smooth_when_dim_matches(self):
        """场景 4a：存量旧库无模型字段且维度一致 → legacy_unknown，无误报阻断。"""
        stored = IndexFingerprint()
        current = RuntimeModelIdentity(
            model="BAAI/bge-m3",
            adapter_fingerprint="aaaa1111bbbb2222",
            dimension=1024,
            source="daemon",
        )
        res = evaluate_index_compatibility(
            stored, current, observed_dimension=1024, index_count=152
        )
        assert res.status == "legacy_unknown"
        assert res.consistent is None
        assert res.needs_full_rebuild is False
        assert res.indexed_dimension == 1024

    def test_legacy_index_cross_dim_still_detected_via_observed_dim(self):
        """场景 4b：存量旧库无模型字段但维度不一致 → 仍由 observed_dimension 检出。"""
        stored = IndexFingerprint()
        current = RuntimeModelIdentity(
            model="BAAI/bge-m3",
            adapter_fingerprint="aaaa1111bbbb2222",
            dimension=1024,
            source="daemon",
        )
        res = evaluate_index_compatibility(stored, current, observed_dimension=512, index_count=100)
        assert res.status == "mismatch"
        assert res.reasons == ("dimension_mismatch",)
        assert res.needs_full_rebuild is True

    def test_consistent_and_legacy_daemon_without_adapter_fingerprint(self):
        stored = IndexFingerprint(
            embedding_model="BAAI/bge-m3",
            adapter_fingerprint="aaaa1111bbbb2222",
            embedding_dimension=1024,
        )
        # 新版 daemon 全字段一致
        new_daemon = RuntimeModelIdentity(
            model="BAAI/bge-m3",
            adapter_fingerprint="aaaa1111bbbb2222",
            dimension=1024,
            source="daemon",
        )
        res = evaluate_index_compatibility(stored, new_daemon, observed_dimension=1024)
        assert res.status == "consistent"
        assert res.consistent is True
        assert res.needs_full_rebuild is False

        # 旧版 daemon 未上报 adapter_fingerprint 但模型与维度一致 → 零误报
        old_daemon_same = RuntimeModelIdentity(
            model="BAAI/bge-m3",
            adapter_fingerprint=None,
            dimension=1024,
            source="daemon",
        )
        res_old = evaluate_index_compatibility(stored, old_daemon_same, observed_dimension=1024)
        assert res_old.status == "consistent"

        # 旧版 daemon 换了同维度模型 → 仍能通过 model_mismatch 捕获
        old_daemon_other = RuntimeModelIdentity(
            model="Qwen/Qwen3-Embedding-0.6B",
            adapter_fingerprint=None,
            dimension=1024,
            source="daemon",
        )
        res_old_other = evaluate_index_compatibility(
            stored, old_daemon_other, observed_dimension=1024
        )
        assert res_old_other.status == "mismatch"
        assert res_old_other.reasons == ("model_mismatch",)

    def test_empty_and_runtime_unknown_branches(self):
        stored = IndexFingerprint(
            embedding_model="BAAI/bge-m3",
            adapter_fingerprint="aaaa1111bbbb2222",
            embedding_dimension=1024,
        )
        current = RuntimeModelIdentity(
            model="Qwen/Qwen3-Embedding-0.6B",
            adapter_fingerprint="cccc3333dddd4444",
            dimension=1024,
            source="daemon",
        )
        # 空库（如 reset_collection 后）不判 mismatch
        res_empty = evaluate_index_compatibility(stored, current, index_count=0)
        assert res_empty.status == "empty"
        assert res_empty.needs_full_rebuild is False

        # 运行期未解析模型（如无 daemon 且配置 auto）
        res_rt = evaluate_index_compatibility(stored, RuntimeModelIdentity(source="unknown"))
        assert res_rt.status == "runtime_unknown"
        assert res_rt.consistent is None


class TestRebuildStateAndCoopInterfaces:
    """覆盖 #693 requires_full_rebuild、build_rebuild_state 与告警拼装。"""

    def test_requires_full_rebuild_coop_contract(self):
        state = {
            "last_rebuild": "2026-12-27T00:00:00",
            "semantic": True,
            "notes": 50,
            "embedding_model": "BAAI/bge-m3",
            "adapter_fingerprint": "aaaa1111bbbb2222",
            "embedding_dimension": 1024,
        }
        same_rt = RuntimeModelIdentity(
            model="BAAI/bge-m3",
            adapter_fingerprint="aaaa1111bbbb2222",
            dimension=1024,
            source="daemon",
        )
        other_rt = RuntimeModelIdentity(
            model="Qwen/Qwen3-Embedding-0.6B",
            adapter_fingerprint="cccc3333dddd4444",
            dimension=1024,
            source="daemon",
        )
        assert requires_full_rebuild(state, same_rt) == (False, [])
        assert requires_full_rebuild(state, same_rt, force=True) == (True, ["force"])
        need, reasons = requires_full_rebuild(state, other_rt)
        assert need is True
        assert "model_mismatch" in reasons
        assert "adapter_fingerprint_mismatch" in reasons

    def test_build_rebuild_state_preserves_and_overwrites_fingerprints(self):
        now = datetime(2026, 12, 27, 13, 0, 0)
        # 1. 无可选参数保持 3 键向后兼容
        plain = build_rebuild_state(semantic=True, notes=5, now=now)
        assert plain == {"last_rebuild": "2026-12-27T13:00:00", "semantic": True, "notes": 5}

        # 2. 全量重建写入完整指纹
        full = build_rebuild_state(
            semantic=True,
            notes=10,
            now=now,
            embedding_model="BAAI/bge-m3",
            adapter_fingerprint="aaaa1111bbbb2222",
            embedding_dimension=1024,
        )
        assert full["embedding_model"] == "BAAI/bge-m3"
        assert full["adapter_fingerprint"] == "aaaa1111bbbb2222"
        assert full["embedding_dimension"] == 1024

        # 3. rebuild-bm25 / semantic_skipped 保留既有向量指纹不抹除
        bm25_only = build_rebuild_state(semantic=False, notes=10, now=now, existing_state=full)
        assert bm25_only["semantic"] is False
        assert bm25_only["embedding_model"] == "BAAI/bge-m3"
        assert bm25_only["adapter_fingerprint"] == "aaaa1111bbbb2222"
        assert bm25_only["embedding_dimension"] == 1024

        # 4. merge_fingerprint_state 替换旧模型且清除旧残留 adapter_fingerprint
        merged = merge_fingerprint_state(
            {**full, "last_repair": "2026-12-27T12:00:00"},
            IndexFingerprint(
                embedding_model="Qwen/Qwen3-Embedding-0.6B",
                adapter_fingerprint=None,
                embedding_dimension=1024,
            ),
        )
        assert merged["last_repair"] == "2026-12-27T12:00:00"
        assert merged["embedding_model"] == "Qwen/Qwen3-Embedding-0.6B"
        assert "adapter_fingerprint" not in merged

    def test_format_warning_mentions_recalibration_and_readonly_command(self):
        stored = IndexFingerprint(
            embedding_model="BAAI/bge-m3",
            adapter_fingerprint="aaaa1111bbbb2222",
            embedding_dimension=1024,
        )
        current = RuntimeModelIdentity(
            model="Qwen/Qwen3-Embedding-0.6B",
            adapter_fingerprint="cccc3333dddd4444",
            dimension=1024,
            source="daemon",
        )
        check = evaluate_index_compatibility(stored, current)

        msg_rw = format_fingerprint_mismatch_warning(stored, current, check)
        assert "BAAI/bge-m3" in msg_rw
        assert "Qwen/Qwen3-Embedding-0.6B" in msg_rw
        assert "jfox index rebuild" in msg_rw
        assert "dedup_threshold" in msg_rw

        msg_ro = format_fingerprint_mismatch_warning(
            stored, current, check, for_readonly_mount=True, kb_name="team_docs"
        )
        assert "jfox mount sync --full team_docs" in msg_ro
        assert UNKNOWN_MODEL_LABEL == "unknown"

    def test_observed_dim_overrides_stale_stored_dim(self):
        # 实测 Chroma 维度与当前一致时，不因陈旧 stored_dim 报自相矛盾的 dimension_mismatch
        stored = IndexFingerprint(
            embedding_model="BAAI/bge-m3",
            adapter_fingerprint="aaaa1111bbbb2222",
            embedding_dimension=512,
        )
        current = RuntimeModelIdentity(
            model="BAAI/bge-m3",
            adapter_fingerprint="aaaa1111bbbb2222",
            dimension=1024,
            source="daemon",
        )
        res = evaluate_index_compatibility(stored, current, observed_dimension=1024)
        assert res.status == "consistent"
        assert res.indexed_dimension == 1024
        assert res.reasons == ()

        # 清洗规则与 has_model_identity / is_empty 保持一致
        dirty = IndexFingerprint(
            embedding_model="auto", adapter_fingerprint="  ", embedding_dimension=0
        )
        assert dirty.is_empty() is True
        assert dirty.has_model_identity() is False
