"""#560：CLI 检索与推荐命令 --json 输出同构性纯单元测试。

测试类型: 单元测试
目标模块: jfox.cli (_format_search_json_item, _build_suggest_links_payload, _search_impl, _suggest_links_impl)
预估耗时: < 1 秒
依赖要求: 无外部依赖（不触碰常驻 daemon 或真实 KB）
"""

import json
from unittest.mock import MagicMock, patch

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class TestRetrievalJsonItem:
    """_format_search_json_item 纯函数测试"""

    def test_promotes_title_and_type_while_preserving_metadata(self):
        from jfox.cli import _format_search_json_item

        raw = {
            "id": "20260929000001",
            "document": "body snippet",
            "metadata": {"title": "Python 异步", "type": "permanent", "tags": "python"},
            "score": 0.42,
        }
        out = _format_search_json_item(raw)

        assert out["id"] == "20260929000001"
        assert out["title"] == "Python 异步"
        assert out["type"] == "permanent"
        assert out["metadata"] == raw["metadata"]
        assert out["score"] == 0.42
        # 不修改调用方原字典
        assert "title" not in raw

    def test_missing_or_non_dict_metadata_is_safe(self):
        from jfox.cli import _format_search_json_item

        assert _format_search_json_item({"id": "1", "score": 0.1}) == {"id": "1", "score": 0.1}
        assert _format_search_json_item({"id": "2", "metadata": None}) == {
            "id": "2",
            "metadata": None,
        }

    def test_does_not_overwrite_existing_top_level_title_or_type(self):
        from jfox.cli import _format_search_json_item

        raw = {
            "id": "3",
            "title": "Explicit",
            "type": "structure",
            "metadata": {"title": "Meta", "type": "permanent"},
        }
        out = _format_search_json_item(raw)
        assert out["title"] == "Explicit"
        assert out["type"] == "structure"


class TestLinkHintJsonPayload:
    """_build_suggest_links_payload 纯函数与两命令同构性测试"""

    def test_payload_exposes_results_and_suggestions_aliases(self):
        from jfox.cli import _build_suggest_links_payload

        items = [
            {
                "id": "20260929000001",
                "title": "笔记甲",
                "type": "permanent",
                "score": 0.72,
                "match_type": "keyword",
            }
        ]
        payload = _build_suggest_links_payload("摘要内容", items, 0.6)

        assert payload["success"] is True
        assert payload["total"] == 1
        assert payload["total_suggestions"] == 1
        assert payload["threshold"] == 0.6
        assert payload["results"] == items
        assert payload["suggestions"] == items
        assert "warnings" not in payload

    def test_payload_truncates_long_content_and_attaches_warning(self):
        from jfox.cli import _build_suggest_links_payload

        long_text = "x" * 250
        warn = {"code": "embedding_unavailable", "message": "fallback", "fallback": "keyword"}
        payload = _build_suggest_links_payload(long_text, [], 0.5, warning=warn)

        assert payload["content"] == "x" * 200 + "..."
        assert payload["total"] == 0
        assert payload["results"] == []
        assert payload["suggestions"] == []
        assert payload["warnings"] == [warn]

    def test_both_commands_share_results_title_and_type_contract(self, capsys):
        """两条命令在 --json 下均能通过 .results[] + .title/.type/.score 统一读取"""
        from jfox.cli import _search_impl, _suggest_links_impl

        fake_engine = MagicMock()
        fake_engine.last_embed_warning = None
        fake_engine.last_dimension_warning = None

        raw_hit = [
            {
                "id": "20260929000001",
                "document": "doc",
                "metadata": {"title": "共享标题", "type": "permanent", "tags": ""},
                "score": 0.75,
            }
        ]
        raw_hint = [
            {
                "id": "20260929000001",
                "title": "共享标题",
                "type": "permanent",
                "score": 0.75,
                "match_type": "keyword",
            }
        ]

        with patch("jfox.search_engine.get_search_engine", return_value=fake_engine):
            with patch("jfox.note.search_notes", return_value=raw_hit):
                _search_impl("共享", 5, None, None, "keyword", "json")
        data_a = json.loads(capsys.readouterr().out)

        with patch("jfox.search_engine.get_search_engine", return_value=fake_engine):
            with patch("jfox.note.suggest_links", return_value=raw_hint):
                _suggest_links_impl("共享", 5, 0.6, "json", True)
        data_b = json.loads(capsys.readouterr().out)

        for data in (data_a, data_b):
            assert data["success"] is True
            assert data["total"] == 1
            assert [(r["id"], r["title"], r["type"], r["score"]) for r in data["results"]] == [
                ("20260929000001", "共享标题", "permanent", 0.75)
            ]
        # 向后兼容旧字段不丢
        assert data_a["results"][0]["metadata"]["title"] == "共享标题"
        assert data_b["suggestions"] == data_b["results"]
        assert data_b["total_suggestions"] == 1
