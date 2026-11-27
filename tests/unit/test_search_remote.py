"""Unit tests for the pure layer of the remote search client (#609 A1/A2/A3)."""

import pytest

from jfox.search_engine import SearchMode
from jfox.search_remote import (
    SearchProtocolError,
    build_search_payload,
    parse_search_response,
    should_use_daemon_search,
)


class TestShouldUseDaemonSearch:
    """A1: pure fallback decision, 2**3 truth table."""

    @pytest.mark.parametrize(
        "in_daemon,forced_local,daemon_alive,expected",
        [
            (False, False, True, True),  # happy path
            (False, False, False, False),  # daemon down
            (False, True, True, False),  # escape hatch wins
            (False, True, False, False),
            (True, False, True, False),  # inside daemon: never self-call
            (True, False, False, False),
            (True, True, True, False),
            (True, True, False, False),
        ],
    )
    def test_truth_table(self, in_daemon, forced_local, daemon_alive, expected):
        assert (
            should_use_daemon_search(
                in_daemon=in_daemon,
                forced_local=forced_local,
                daemon_alive=daemon_alive,
            )
            is expected
        )


class TestBuildSearchPayload:
    """A2: request shape."""

    def test_full_payload(self):
        payload = build_search_payload(
            query="RRF 融合",
            top_k=7,
            mode=SearchMode.SEMANTIC,
            note_type="permanent",
            tags=["jfox", "search"],
            include_archived=True,
            kb="default",
        )
        assert payload == {
            "query": "RRF 融合",
            "top_k": 7,
            "mode": "semantic",
            "note_type": "permanent",
            "tags": ["jfox", "search"],
            "include_archived": True,
            "kb": "default",
        }

    def test_none_tags_stay_none(self):
        payload = build_search_payload(
            query="q",
            top_k=5,
            mode=SearchMode.HYBRID,
            note_type=None,
            tags=None,
            include_archived=False,
            kb="default",
        )
        assert payload["tags"] is None
        assert payload["note_type"] is None
        assert payload["mode"] == "hybrid"


class TestParseSearchResponse:
    """A3: response parsing and protocol errors."""

    def test_happy_path(self):
        results, embed_warning, dim_warning = parse_search_response(
            {
                "results": [{"id": "20260101000000", "score": 0.9}],
                "embed_warning": "语义组件缺失",
                "dimension_warning": None,
                "kb": "default",
                "engine": "daemon",
            }
        )
        assert results == [{"id": "20260101000000", "score": 0.9}]
        assert embed_warning == "语义组件缺失"
        assert dim_warning is None

    def test_empty_results_is_valid(self):
        results, embed_warning, dim_warning = parse_search_response({"results": []})
        assert results == []
        assert embed_warning is None
        assert dim_warning is None

    @pytest.mark.parametrize("body", ["not-a-dict", None, [], 42])
    def test_non_object_body(self, body):
        with pytest.raises(SearchProtocolError):
            parse_search_response(body)

    @pytest.mark.parametrize("results", [None, "x", {"a": 1}, 3])
    def test_results_not_a_list(self, results):
        with pytest.raises(SearchProtocolError):
            parse_search_response({"results": results})

    def test_result_item_missing_id(self):
        with pytest.raises(SearchProtocolError):
            parse_search_response({"results": [{"score": 0.5}]})

    def test_result_item_not_dict(self):
        with pytest.raises(SearchProtocolError):
            parse_search_response({"results": ["20260101000000"]})

    def test_warning_wrong_type(self):
        with pytest.raises(SearchProtocolError):
            parse_search_response({"results": [], "embed_warning": 123})
