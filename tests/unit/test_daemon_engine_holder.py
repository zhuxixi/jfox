"""A5: daemon-side engine holder lifecycle (#609)."""

import pytest

from jfox.daemon import search_holder


@pytest.fixture(autouse=True)
def _clean():
    search_holder.reset_for_tests()
    yield
    search_holder.reset_for_tests()


class TestLifecycle:
    def test_init_then_read(self):
        sentinel = object()
        assert search_holder.init_daemon_search(kb="default", engine_factory=lambda: sentinel)
        assert search_holder.get_daemon_search() is sentinel
        assert search_holder.get_daemon_search_kb() == "default"

    def test_factory_failure_degrades_without_raising(self, caplog):
        def boom():
            raise RuntimeError("bm25 pickle corrupt")

        assert search_holder.init_daemon_search(kb="default", engine_factory=boom) is False
        assert search_holder.get_daemon_search() is None
        assert search_holder.get_daemon_search_kb() is None
        # Failure must be logged at ERROR, never propagate.
        assert any("检索引擎初始化失败" in r.message for r in caplog.records)

    def test_clear(self):
        search_holder.init_daemon_search(kb="default", engine_factory=object)
        search_holder.clear_daemon_search()
        assert search_holder.get_daemon_search() is None
        assert search_holder.get_daemon_search_kb() is None

    def test_clear_is_idempotent(self):
        search_holder.clear_daemon_search()
        search_holder.clear_daemon_search()
        assert search_holder.get_daemon_search() is None


class TestRequestCounter:
    def test_increments(self):
        assert search_holder.get_requests_served() == 0
        assert search_holder.note_request_served() == 1
        assert search_holder.note_request_served() == 2
        assert search_holder.get_requests_served() == 2

    def test_counter_survives_clear(self):
        """The counter is a test instrument for the fixture; clearing the engine keeps it."""
        search_holder.note_request_served()
        search_holder.clear_daemon_search()
        assert search_holder.get_requests_served() == 1
