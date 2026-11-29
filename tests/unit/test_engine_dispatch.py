"""Task 6 wiring: get_search_engine() dispatch and re-evaluation after reset (#609)."""

import pytest

from jfox import search_engine


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    search_engine.reset_search_engine()
    for var in ("JFOX_DAEMON_PROCESS", "JFOX_SEARCH_LOCAL"):
        monkeypatch.delenv(var, raising=False)
    yield
    search_engine.reset_search_engine()


class TestDispatch:
    def test_daemon_alive_returns_remote(self, monkeypatch):
        monkeypatch.setattr(search_engine, "_probe_daemon_alive", lambda: True)
        assert type(search_engine.get_search_engine()).__name__ == "RemoteSearchEngine"

    def test_daemon_down_returns_local(self, monkeypatch):
        monkeypatch.setattr(search_engine, "_probe_daemon_alive", lambda: False)
        assert type(search_engine.get_search_engine()).__name__ == "HybridSearchEngine"

    def test_forced_local_skips_probe(self, monkeypatch):
        calls = {"n": 0}

        def probe():
            calls["n"] += 1
            return True

        monkeypatch.setattr(search_engine, "_probe_daemon_alive", probe)
        monkeypatch.setenv("JFOX_SEARCH_LOCAL", "1")

        assert type(search_engine.get_search_engine()).__name__ == "HybridSearchEngine"
        assert calls["n"] == 0, "forced local must not pay the probe cost"

    def test_in_daemon_skips_probe(self, monkeypatch):
        calls = {"n": 0}

        def probe():
            calls["n"] += 1
            return True

        monkeypatch.setattr(search_engine, "_probe_daemon_alive", probe)
        monkeypatch.setenv("JFOX_DAEMON_PROCESS", "1")

        assert type(search_engine.get_search_engine()).__name__ == "HybridSearchEngine"
        assert calls["n"] == 0, "the daemon must never proxy to itself"

    def test_singleton_is_reused(self, monkeypatch):
        monkeypatch.setattr(search_engine, "_probe_daemon_alive", lambda: True)
        first = search_engine.get_search_engine()
        second = search_engine.get_search_engine()
        assert first is second


class TestReEvaluation:
    def test_reset_re_evaluates_daemon_state(self, monkeypatch):
        """After reset_search_engine() the probe must run again — no cached decision."""
        alive = {"value": False}
        monkeypatch.setattr(search_engine, "_probe_daemon_alive", lambda: alive["value"])

        assert type(search_engine.get_search_engine()).__name__ == "HybridSearchEngine"

        alive["value"] = True
        search_engine.reset_search_engine()

        assert type(search_engine.get_search_engine()).__name__ == "RemoteSearchEngine"

    def test_reset_re_evaluates_to_local(self, monkeypatch):
        alive = {"value": True}
        monkeypatch.setattr(search_engine, "_probe_daemon_alive", lambda: alive["value"])

        assert type(search_engine.get_search_engine()).__name__ == "RemoteSearchEngine"

        alive["value"] = False
        search_engine.reset_search_engine()

        assert type(search_engine.get_search_engine()).__name__ == "HybridSearchEngine"
