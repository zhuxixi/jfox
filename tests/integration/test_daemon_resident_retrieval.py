"""Daemon-resident search integration tests (#609).

Harness rules (spec §5.1) — do NOT deviate:
  * function-scoped: A8 stops the daemon, so a module-scoped fixture would
    break every later test in this file.
  * spawn `python -m jfox.daemon.server` directly — never `jfox daemon start`,
    which refuses to run without the [embed] extra (cli.py:3864-3867) and is
    exactly what the Fast CI job installs.
  * monkeypatch `jfox.daemon.process.PID_FILE` to a tmp path and write our own
    PID content; `setenv("HOME")` does nothing because PID_FILE is bound at
    import time (and Windows ignores HOME anyway).
  * never use the `cli` / `cli_fast` fixtures: they are subprocesses that
    auto-append `--kb` and cannot see monkeypatched PID_FILE.
  * readiness probe is `/search/status`, not `/health` — the latter returns
    200 even when embedding is degraded.

Two constraints the harness adds beyond spec §5.1 (both required by
conftest.py:31 pinning `JFOX_SEARCH_LOCAL=1` since d349f36):
  * the fixture must `monkeypatch.delenv("JFOX_SEARCH_LOCAL")`, otherwise the
    client is forced local and every `requests_served` guard fails;
  * the spawned daemon must not inherit `JFOX_SEARCH_LOCAL` —
    `monkeypatch.delenv` does not cross the subprocess boundary, so the env
    dict is built explicitly.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Optional

import pytest

from jfox.search_engine import (
    HybridSearchEngine,
    SearchMode,
    get_search_engine,
    reset_search_engine,
)

pytestmark = [pytest.mark.integration]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _get(url: str, timeout: float = 1.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _post_shutdown(port: int) -> None:
    req = urllib.request.Request(f"http://127.0.0.1:{port}/shutdown", data=b"", method="POST")
    try:
        urllib.request.urlopen(req, timeout=3)
    except Exception:  # noqa: BLE001 - best effort
        pass


def _log_tail(log_path: Path, lines: int = 30) -> str:
    """Failure diagnostics: last lines of the daemon's captured output."""
    try:
        content = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "(daemon log unavailable)"
    return "\n".join(content.splitlines()[-lines:])


def _wait_ready(port: int, timeout: float = 60.0, log_path: Optional[Path] = None) -> dict:
    """Poll /search/status until ready or timeout. Returns the last payload."""
    deadline = time.time() + timeout
    last_error: Optional[Exception] = None
    while time.time() < deadline:
        try:
            status = _get(f"http://127.0.0.1:{port}/search/status")
            if status.get("ready"):
                return status
            last_error = RuntimeError(f"/search/status not ready yet: {status}")
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        time.sleep(0.2)
    detail = f" last error: {last_error}" if last_error is not None else ""
    if log_path is not None:
        detail += f"\ndaemon log tail:\n{_log_tail(log_path)}"
    raise AssertionError(f"daemon /search/status never became ready:{detail}")


@pytest.fixture
def daemon_search(tmp_path, monkeypatch):
    """Function-scoped resident-daemon harness (spec §5.1)."""
    from jfox.config import ZKConfig, config, get_default_kb_path
    from jfox.daemon import process as daemon_process
    from jfox.global_config import get_global_config_manager
    from jfox.kb_manager import get_kb_manager

    # conftest pins JFOX_SEARCH_LOCAL=1 for suite hermeticity (d349f36);
    # remove it so the client can take the remote path (Task 6 note for Task 9).
    monkeypatch.delenv("JFOX_SEARCH_LOCAL", raising=False)
    # Remote-client headroom beyond the 10 s production default. The daemon's
    # second-model-load cold start this once covered for was removed in
    # fix round 2 (#609): _load_model() now shares the get_backend() singleton
    # with vector_store, so the first hybrid query loads nothing. The knob
    # stays as cheap insurance for slow first-touch model/device resolution.
    monkeypatch.setenv("JFOX_SEARCH_TIMEOUT", "45")

    # --- obstacle 4: daemon and client must resolve to the same KB ----------
    # The registry is frozen at import; reload() reads the disk state that a
    # subprocess may have changed (global_config.py:619-625). The in-process
    # client sends config.base_dir.name (import-time snapshot), so the disk
    # default must be realigned to that KB before the daemon is spawned.
    manager = get_kb_manager()
    gcm = get_global_config_manager()
    gcm.reload()
    kb_name = config.base_dir.name
    kb_path = get_default_kb_path()
    if kb_path != config.base_dir or not gcm.kb_exists(kb_name):
        if not gcm.kb_exists(kb_name):
            ok, message = manager.create(
                name=kb_name,
                path=config.base_dir,
                description="integration fixture",
                set_as_default=True,
            )
            assert ok, message
        else:
            assert gcm.set_default(kb_name), f"cannot realign default KB to {kb_name!r}"
        gcm.reload()
        kb_path = get_default_kb_path()
        assert (
            kb_path == config.base_dir
        ), f"default KB resolution {kb_path} did not realign to {config.base_dir}"
    # conftest auto-registers the canonical default entry at first _load(),
    # but never creates its directories; the daemon's Chroma/BM25 need them.
    if not (kb_path / "notes").exists():
        ZKConfig(base_dir=kb_path).ensure_dirs()

    # --- obstacles 1-3: separate process, isolated PID, ready probe --------
    port = _free_port()
    pid_path = tmp_path / ".jfox_daemon.pid"
    monkeypatch.setattr(daemon_process, "PID_FILE", pid_path)
    monkeypatch.setattr(
        "jfox.daemon.process._get_daemon_url",
        lambda data=None: f"http://127.0.0.1:{port}",
    )

    # Strip JFOX_SEARCH_LOCAL from the subprocess env: monkeypatch.delenv does
    # not cross the process boundary, and {**os.environ} would carry it over.
    # ZK_KB_ROOT / ZK_CONFIG_PATH (conftest) stay inherited so the daemon
    # resolves the same isolated KB registry as the test process.
    daemon_env = {key: value for key, value in os.environ.items() if key != "JFOX_SEARCH_LOCAL"}
    # Daemon output goes to a file, not PIPE: a full pipe would deadlock the
    # child, and the tail is attachable to readiness failures for diagnosis.
    log_path = tmp_path / "daemon.log"
    log_handle = log_path.open("w", encoding="utf-8")
    try:
        process = subprocess.Popen(
            [sys.executable, "-m", "jfox.daemon.server", "--port", str(port)],
            env=daemon_env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        pid_path.write_text(
            json.dumps({"pid": process.pid, "host": "127.0.0.1", "port": port}),
            encoding="utf-8",
        )

        try:
            status = _wait_ready(port, log_path=log_path)
            assert status["kb"] == config.base_dir.name
            reset_search_engine()
            yield {"port": port, "process": process, "status": status}
        finally:
            _post_shutdown(port)
            try:
                process.terminate()
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            pid_path.unlink(missing_ok=True)
            reset_search_engine()
            # 进程内 get_backend() 单例还持有指向已死端口的 DaemonClient；
            # 不重置的话同 session 内下一个单例用户要白付一次失败代理 + 本地加载
            from jfox.embedding_backend import reset_backend

            reset_backend()
    finally:
        log_handle.close()


def _served(port: int) -> int:
    return _get(f"http://127.0.0.1:{port}/search/status")["requests_served"]


def _add_note(title: str, body: str = "fixture note") -> str:
    """Create a note through the in-process API so both engines see it."""
    from jfox import note as note_module
    from jfox.models import NoteType

    created = note_module.create_note(
        content=body, title=title, note_type=NoteType.PERMANENT, tags=[]
    )
    assert note_module.save_note(created)
    return created.id


class TestConsistency:
    """A7: remote and local produce the same result set in keyword mode."""

    def test_keyword_mode_matches_local(self, daemon_search):
        port = daemon_search["port"]
        _add_note("daemon consistency alpha", "alpha beta gamma")
        _add_note("daemon consistency beta", "beta gamma delta")

        before = _served(port)
        reset_search_engine()
        remote_engine = get_search_engine()
        assert (
            type(remote_engine).__name__ == "RemoteSearchEngine"
        ), "engine did not go remote — the daemon fixture is not wired correctly"
        remote = remote_engine.search("alpha", top_k=10, mode=SearchMode.KEYWORD)
        assert _served(port) > before, "query never reached the daemon"

        reset_search_engine()
        local = HybridSearchEngine().search("alpha", top_k=10, mode=SearchMode.KEYWORD)

        assert [r["id"] for r in remote] == [r["id"] for r in local]


class TestWarningParity:
    """A13: degradation warnings must be identical on both paths."""

    def test_engine_warnings_match(self, daemon_search, monkeypatch):
        port = daemon_search["port"]
        _add_note("daemon warning parity", "warning parity content")

        before = _served(port)
        reset_search_engine()
        remote_engine = get_search_engine()
        assert (
            type(remote_engine).__name__ == "RemoteSearchEngine"
        ), "engine did not go remote — the daemon fixture is not wired correctly"
        remote_engine.search("warning", top_k=5)
        assert _served(port) > before, "remote leg never reached the daemon"
        remote_warning = remote_engine.last_embed_warning

        reset_search_engine()
        monkeypatch.setenv("JFOX_SEARCH_LOCAL", "1")
        served_before_local = _served(port)
        local_engine = get_search_engine()
        assert type(local_engine).__name__ == "HybridSearchEngine"
        local_engine.search("warning", top_k=5)
        assert _served(port) == served_before_local, "local leg went remote — guard broken"

        assert remote_warning == local_engine.last_embed_warning

    def test_traverse_effective_mode_matches(self, daemon_search, monkeypatch):
        """A13 for `query`: effective_mode must be identical on both legs."""
        import json

        from typer.testing import CliRunner

        from jfox.cli import app

        port = daemon_search["port"]
        _add_note("daemon query parity", "query parity body")
        runner = CliRunner()

        before = _served(port)
        reset_search_engine()
        remote = runner.invoke(app, ["query", "daemon query parity", "--json"])
        assert remote.exit_code == 0, remote.output
        assert _served(port) > before, "remote query never reached the daemon"
        remote_payload = json.loads(remote.stdout)

        reset_search_engine()
        monkeypatch.setenv("JFOX_SEARCH_LOCAL", "1")
        served_local = _served(port)
        local = runner.invoke(app, ["query", "daemon query parity", "--json"])
        assert local.exit_code == 0, local.output
        assert _served(port) == served_local, "local query went remote"
        local_payload = json.loads(local.stdout)

        assert remote_payload.get("effective_mode") == local_payload.get("effective_mode")
        assert remote_payload.get("warnings") == local_payload.get("warnings")

    def test_linkhints_warnings_match(self, daemon_search, monkeypatch):
        """A13 for `suggest-links`: warnings must be identical on both legs.

        Its JSON has `suggestions` and optionally `warnings` — no `effective_mode`
        (keyword matching never disappears), so compare `warnings` only.
        """
        import json

        from typer.testing import CliRunner

        from jfox.cli import app

        port = daemon_search["port"]
        _add_note("daemon suggest parity", "suggest parity body")
        runner = CliRunner()

        before = _served(port)
        reset_search_engine()
        remote = runner.invoke(app, ["suggest-links", "daemon suggest parity", "--json"])
        assert remote.exit_code == 0, remote.output
        assert _served(port) > before, "remote suggest-links never reached the daemon"
        remote_payload = json.loads(remote.stdout)

        reset_search_engine()
        monkeypatch.setenv("JFOX_SEARCH_LOCAL", "1")
        served_local = _served(port)
        local = runner.invoke(app, ["suggest-links", "daemon suggest parity", "--json"])
        assert local.exit_code == 0, local.output
        assert _served(port) == served_local, "local suggest-links went remote"
        local_payload = json.loads(local.stdout)

        assert remote_payload.get("warnings") == local_payload.get("warnings")


class TestFreshness:
    """A14: a note written while the daemon runs must be findable without restart."""

    def test_new_note_visible_in_resident_engine(self, daemon_search):
        port = daemon_search["port"]
        note_id = _add_note("daemon freshness marker xyzzy", "xyzzy unique token")

        reset_search_engine()
        engine = get_search_engine()
        assert type(engine).__name__ == "RemoteSearchEngine"

        before = _served(port)
        results = engine.search("xyzzy", top_k=10, mode=SearchMode.KEYWORD)
        assert _served(port) > before, "query never reached the daemon"

        assert note_id in [r["id"] for r in results], (
            "resident BM25 missed a note written after daemon start — "
            "check_stale_and_reload() was not called by the /search handler"
        )


class TestFallback:
    """A8: with the daemon stopped, search still works (via the local engine)."""

    def test_retrieval_survives_daemon_shutdown(self, daemon_search):
        port = daemon_search["port"]
        process = daemon_search["process"]
        _add_note("daemon fallback note", "fallback alpha content")

        # Construct the state explicitly — do NOT rely on a previous test's teardown.
        _post_shutdown(port)
        process.wait(timeout=10)
        # Poll until the port refuses: a single probe could race a socket still
        # draining during graceful shutdown. Refused == the daemon is really gone.
        deadline = time.time() + 10
        refused = False
        while time.time() < deadline:
            try:
                _get(f"http://127.0.0.1:{port}/search/status", timeout=0.5)
            except Exception:  # noqa: BLE001 - refusal is the expected signal
                refused = True
                break
            time.sleep(0.2)
        assert refused, "/search/status still answers after shutdown"

        reset_search_engine()
        engine = get_search_engine()
        assert (
            type(engine).__name__ == "HybridSearchEngine"
        ), "daemon is down but the engine still went remote — anti-green guard"
        results = engine.search("fallback", top_k=5)
        assert isinstance(results, list)


class TestKbMismatch:
    """A9 (#609 -> #534): 已注册非默认库由 daemon 懒加载命中，未注册库仍返回 409 并本地回退。"""

    def test_other_registered_kb_lazy_loads_in_daemon(self, daemon_search):
        from jfox import note as note_module
        from jfox.config import use_kb
        from jfox.global_config import DEFAULT_KB_PATH
        from jfox.kb_manager import get_kb_manager
        from jfox.models import NoteType

        port = daemon_search["port"]
        manager = get_kb_manager()
        # kb_manager.create() 只接受管理根（ZK_KB_ROOT）下的路径，pytest 的 tmp_path
        # 在根外会被拒；第二 KB 建在隔离根下，测试结束注销，注册表不留残留。
        other_path = DEFAULT_KB_PATH / "other"
        ok, message = manager.create(
            name="other", path=other_path, description="second KB", set_as_default=False
        )
        assert ok, message

        try:
            # A note that exists ONLY in the other KB.
            with use_kb("other"):
                created = note_module.create_note(
                    content="other kb unique body",
                    title="other kb exclusive",
                    note_type=NoteType.PERMANENT,
                )
                assert note_module.save_note(created)
                other_note_id = created.id

            served_before = _served(port)
            reset_search_engine()

            # #534：已注册非默认库由 daemon 多库常驻池懒加载并直接服务（200）。
            with use_kb("other"):
                engine = get_search_engine()
                assert type(engine).__name__ == "RemoteSearchEngine"
                results = engine.search("exclusive", top_k=10, mode=SearchMode.KEYWORD)
                assert (
                    _served(port) == served_before + 1
                ), "registered non-default KB should be lazy-loaded and served by daemon"

            assert other_note_id in [
                r["id"] for r in results
            ], "results did not come from the requested KB"
            status_body = _get(f"http://127.0.0.1:{port}/search/status")
            assert "other" in status_body.get("cached_kbs", [])
        finally:
            try:
                manager.remove("other", delete_data=True)
            except Exception:  # noqa: BLE001 - 清理失败不能掩盖测试本身的失败
                pass

    def test_unregistered_kb_gets_409_and_falls_back_locally(self, daemon_search):
        from jfox.search_remote import RemoteSearchEngine

        port = daemon_search["port"]
        served_before = _served(port)

        engine = RemoteSearchEngine(kb="definitely_unregistered_kb")
        results = engine.search("anything", top_k=5, mode=SearchMode.KEYWORD)
        assert isinstance(results, list)
        assert (
            _served(port) == served_before
        ), "unregistered KB should get 409 and fall back locally without bumping served count"


class TestStatusEndpoint:
    """A11: daemon status exposes the resident search engine."""

    def test_daemon_status_json_contains_resident_engine(self, daemon_search):
        from typer.testing import CliRunner

        from jfox.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["daemon", "status", "--json"])
        assert result.exit_code == 0, result.output

        payload = json.loads(result.output)
        assert payload["success"] is True
        assert payload["running"] is True
        search_engine = payload["search_engine"]
        assert search_engine is not None
        assert search_engine["ready"] is True
        assert search_engine["kb"]
        assert search_engine["bm25_docs"] >= 0
        assert search_engine["chroma_count"] >= 0
