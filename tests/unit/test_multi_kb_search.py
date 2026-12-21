"""Issue #534 单元测试：parse_kb_spec / fuse_multi_kb_results / execute_multi_kb_search (A1-A3)。"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from jfox.multi_kb_search import (
    execute_multi_kb_search,
    fuse_multi_kb_results,
    parse_kb_spec,
)


@dataclass
class _Entry:
    searchable: bool = True


def _entries(**flags: bool):
    return {name: _Entry(searchable=flag) for name, flag in flags.items()}


class TestParseKbSpec:
    """A1: 多库参数解析、优先级、互斥与存在性校验。"""

    def test_comma_and_repeated_kb_dedupe_preserves_order(self):
        entries = _entries(default=True, private=True, work=True)
        got = parse_kb_spec(
            kb_options=["default, private", "work", "default"],
            all_kb=False,
            env_kb=None,
            default_scope="default",
            default_kb="default",
            entries=entries,
        )
        assert got == ["default", "private", "work"]

    def test_kb_and_all_kb_mutually_exclusive(self):
        with pytest.raises(ValueError, match="cannot be used together"):
            parse_kb_spec(
                kb_options=["default"],
                all_kb=True,
                env_kb=None,
                default_scope="default",
                default_kb="default",
                entries=_entries(default=True, private=True),
            )

    def test_empty_kb_tokens_fail_fast(self):
        with pytest.raises(ValueError, match="No valid knowledge base"):
            parse_kb_spec(
                kb_options=[" , , "],
                all_kb=False,
                env_kb=None,
                default_scope="default",
                default_kb="default",
                entries=_entries(default=True),
            )

    def test_unknown_kb_fail_fast_lists_missing(self):
        with pytest.raises(ValueError, match="ghost, missing"):
            parse_kb_spec(
                kb_options=["default,ghost,missing"],
                all_kb=False,
                env_kb=None,
                default_scope="default",
                default_kb="default",
                entries=_entries(default=True),
            )

    def test_all_kb_filters_non_searchable(self):
        entries = _entries(default=True, private=True, test_tmp=False)
        got = parse_kb_spec(
            kb_options=None,
            all_kb=True,
            env_kb=None,
            default_scope="default",
            default_kb="default",
            entries=entries,
        )
        assert got == ["default", "private"]

    def test_all_kb_fails_when_none_searchable(self):
        with pytest.raises(ValueError, match="No searchable knowledge bases"):
            parse_kb_spec(
                kb_options=None,
                all_kb=True,
                env_kb=None,
                default_scope="default",
                default_kb="default",
                entries=_entries(default=False),
            )

    def test_env_kb_supports_multi_and_beats_default_scope(self):
        entries = _entries(default=True, private=True, work=True)
        got = parse_kb_spec(
            kb_options=None,
            all_kb=False,
            env_kb="private, work",
            default_scope="default",
            default_kb="default",
            entries=entries,
        )
        assert got == ["private", "work"]

    def test_default_scope_all_and_list_and_default(self):
        entries = _entries(default=True, private=True, archived_kb=False)
        assert parse_kb_spec(
            kb_options=None,
            all_kb=False,
            env_kb=None,
            default_scope="all",
            default_kb="default",
            entries=entries,
        ) == ["default", "private"]
        assert parse_kb_spec(
            kb_options=None,
            all_kb=False,
            env_kb=None,
            default_scope=["private", "default"],
            default_kb="default",
            entries=entries,
        ) == ["private", "default"]
        assert parse_kb_spec(
            kb_options=None,
            all_kb=False,
            env_kb=None,
            default_scope="default",
            default_kb="default",
            entries=entries,
        ) == ["default"]

    def test_default_scope_list_unknown_kb_raises(self):
        with pytest.raises(ValueError, match="search.default_scope"):
            parse_kb_spec(
                kb_options=None,
                all_kb=False,
                env_kb=None,
                default_scope=["default", "deleted_kb"],
                default_kb="default",
                entries=_entries(default=True),
            )


class TestFuseMultiKbResults:
    """A2: 跨库 RRF 融合、复合键防 ID 碰撞与确定性排序。"""

    def test_same_note_id_across_different_kbs_not_merged(self):
        per_kb = [
            ("default", [{"id": "20260101000001", "score": 0.9, "metadata": {"title": "A"}}]),
            ("private", [{"id": "20260101000001", "score": 0.8, "metadata": {"title": "B"}}]),
        ]
        fused = fuse_multi_kb_results(per_kb, top_k=5, rrf_k=60)
        assert len(fused) == 2
        assert [(r["kb"], r["id"], r["metadata"]["title"]) for r in fused] == [
            ("default", "20260101000001", "A"),
            ("private", "20260101000001", "B"),
        ]
        assert fused[0]["score"] == pytest.approx(1.0 / 61)
        assert fused[1]["score"] == pytest.approx(1.0 / 61)
        assert fused[0]["kb_score"] == 0.9
        assert fused[1]["kb_rank"] == 1

    def test_rrf_ranking_and_top_k_truncation(self):
        per_kb = [
            (
                "default",
                [
                    {"id": "d1", "metadata": {"title": "D1"}},
                    {"id": "d2", "metadata": {"title": "D2"}},
                ],
            ),
            (
                "private",
                [
                    {"id": "p1", "metadata": {"title": "P1"}},
                    {"id": "p2", "metadata": {"title": "P2"}},
                ],
            ),
        ]
        fused = fuse_multi_kb_results(per_kb, top_k=3, rrf_k=60)
        # 排名 1 的 d1/p1 分数相等，按 kb_order 排前；排名 2 的 d2 排第 3
        assert [(r["kb"], r["id"]) for r in fused] == [
            ("default", "d1"),
            ("private", "p1"),
            ("default", "d2"),
        ]

    def test_top_k_zero_returns_empty(self):
        assert fuse_multi_kb_results([("default", [{"id": "1"}])], top_k=0) == []


class TestExecuteMultiKbSearch:
    """A3: 编排层过采样、部分库失败容错与全失败报错。"""

    def test_partial_failure_returns_healthy_kbs_with_kb_errors(self):
        seen_top_k = []

        def searcher(kb: str, top_k: int):
            seen_top_k.append((kb, top_k))
            if kb == "broken":
                raise RuntimeError("corrupt index")
            return (
                [{"id": f"{kb}-1", "score": 1.0, "metadata": {"title": f"Title {kb}"}}],
                "no embed" if kb == "default" else None,
                "dim mismatch" if kb == "private" else None,
            )

        outcome = execute_multi_kb_search(
            ["default", "broken", "private"], top_k=5, kb_searcher=searcher
        )
        assert seen_top_k == [("default", 10), ("broken", 10), ("private", 10)]
        assert [(r["kb"], r["id"]) for r in outcome.results] == [
            ("default", "default-1"),
            ("private", "private-1"),
        ]
        assert outcome.kb_errors == {"broken": "corrupt index"}
        assert outcome.embed_warnings == {"default": "no embed"}
        assert outcome.dimension_warnings == {"private": "dim mismatch"}

    def test_all_kbs_fail_raises_runtime_error(self):
        def boom(kb: str, top_k: int):
            raise OSError(f"{kb} unreadable")

        with pytest.raises(RuntimeError, match="All target knowledge bases failed"):
            execute_multi_kb_search(["a", "b"], top_k=5, kb_searcher=boom)
