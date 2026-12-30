"""Linux user-level systemd 自动感知与 daemon 生命周期委托单元测试（#744）。

所有用例均显式清除 conftest 默认隔离开关并全程 mock systemctl / subprocess / HTTP / 信号，
绝不触碰宿主机真实的 ~/.config/systemd/user/ 或在线 jfox-daemon.service。
"""

import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest
from rich.console import Console
from typer.testing import CliRunner

from jfox.cli import app
from jfox.daemon import process
from jfox.daemon.systemd import (
    DEFAULT_SYSTEMD_UNIT,
    ENV_NO_SYSTEMD,
    ENV_SYSTEMD_SERVICE,
    SystemdUnitInfo,
    is_systemd_disabled_by_env,
    is_systemd_unit_configured,
    parse_exec_start_host_port,
    parse_systemctl_show,
    query_systemd_unit,
    resolve_managed_by,
    resolve_systemd_unit_name,
    run_systemctl_action,
    should_delegate_to_systemd,
)


@pytest.fixture
def enable_systemd_probe(monkeypatch):
    """清除 conftest 默认的 JFOX_DAEMON_NO_SYSTEMD=1 并模拟 Linux + 存在 systemctl。"""
    monkeypatch.delenv(ENV_NO_SYSTEMD, raising=False)
    monkeypatch.delenv(ENV_SYSTEMD_SERVICE, raising=False)
    monkeypatch.setattr("jfox.daemon.systemd.sys.platform", "linux")
    monkeypatch.setattr("jfox.daemon.process.sys.platform", "linux")
    monkeypatch.setattr("jfox.daemon.systemd.shutil.which", lambda name: "/usr/bin/systemctl")


def _make_unit(
    *,
    unit: str = DEFAULT_SYSTEMD_UNIT,
    load_state: str = "loaded",
    unit_file_state: str = "enabled",
    active_state: str = "active",
    main_pid: int = 4088397,
    host: str = "127.0.0.1",
    port: int = 18700,
) -> SystemdUnitInfo:
    return SystemdUnitInfo(
        unit=unit,
        load_state=load_state,
        unit_file_state=unit_file_state,
        active_state=active_state,
        main_pid=main_pid,
        host=host,
        port=port,
    )


def _completed(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(
        args=["systemctl"], returncode=returncode, stdout=stdout, stderr=stderr
    )


class TestPureEnvAndUnitName:
    """A1：环境变量逃生开关与 unit 名称规范化纯函数。"""

    @pytest.mark.parametrize("raw", ["1", "true", "TRUE", " yes ", "On"])
    def test_env_truthy_disables_systemd(self, raw):
        assert is_systemd_disabled_by_env({ENV_NO_SYSTEMD: raw}) is True

    @pytest.mark.parametrize("raw", ["", "   ", "0", "false", "no", "off", "random"])
    def test_env_falsy_keeps_systemd_enabled(self, raw):
        assert is_systemd_disabled_by_env({ENV_NO_SYSTEMD: raw}) is False

    def test_env_missing_defaults_false(self):
        assert is_systemd_disabled_by_env({}) is False

    def test_unit_name_default_and_override(self):
        assert resolve_systemd_unit_name({}) == DEFAULT_SYSTEMD_UNIT
        assert resolve_systemd_unit_name({ENV_SYSTEMD_SERVICE: "  "}) == DEFAULT_SYSTEMD_UNIT
        assert (
            resolve_systemd_unit_name({ENV_SYSTEMD_SERVICE: "custom-jfox.service"})
            == "custom-jfox.service"
        )
        assert (
            resolve_systemd_unit_name({ENV_SYSTEMD_SERVICE: "custom-jfox"}) == "custom-jfox.service"
        )

    @pytest.mark.parametrize(
        "bad",
        ["--malicious", "../escape.service", "a/b.service", "bad name.service", "a\\b"],
    )
    def test_unit_name_rejects_unsafe_values(self, bad):
        assert resolve_systemd_unit_name({ENV_SYSTEMD_SERVICE: bad}) == DEFAULT_SYSTEMD_UNIT


class TestPureSystemctlParsers:
    """A1：Key=Value 输出解析与 ExecStart 地址解析。"""

    def test_parse_real_systemd_show_out_of_order(self):
        stdout = (
            "MainPID=4088397\n"
            "ExecStart={ path=/home/u/.local/bin/python3 ; "
            "argv[]=/home/u/.local/bin/python3 -m jfox.daemon.server --host 127.0.0.1 --port 18700 ; "
            "ignore_errors=no ; start_time=[Wed] ; pid=4088397 }\n"
            "LoadState=loaded\n"
            "ActiveState=active\n"
            "UnitFileState=enabled\n"
        )
        info = parse_systemctl_show("jfox-daemon.service", stdout)
        assert info == SystemdUnitInfo(
            unit="jfox-daemon.service",
            load_state="loaded",
            unit_file_state="enabled",
            active_state="active",
            main_pid=4088397,
            host="127.0.0.1",
            port=18700,
        )

    def test_parse_not_found_unit_with_empty_unit_file_state(self):
        stdout = "MainPID=0\nLoadState=not-found\nActiveState=inactive\nUnitFileState=\n"
        info = parse_systemctl_show("jfox-daemon.service", stdout)
        assert info.load_state == "not-found"
        assert info.unit_file_state == ""
        assert info.active_state == "inactive"
        assert info.main_pid == 0
        assert (info.host, info.port) == ("127.0.0.1", 18700)

    def test_parse_exec_start_variants(self):
        assert parse_exec_start_host_port("") == ("127.0.0.1", 18700)
        assert parse_exec_start_host_port(
            "{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 -m jfox.daemon.server --port=19888 ; ignore_errors=no }"
        ) == ("127.0.0.1", 19888)
        assert parse_exec_start_host_port(
            "/usr/bin/python3 -m jfox.daemon.server --host=0.0.0.0 -p 19001"
        ) == ("0.0.0.0", 19001)
        assert parse_exec_start_host_port(
            "{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 -m jfox.daemon.server --port notanint ; ignore_errors=no }"
        ) == ("127.0.0.1", 18700)
        assert parse_exec_start_host_port(
            "{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 -m jfox.daemon.server --port 99999 ; ignore_errors=no }"
        ) == ("127.0.0.1", 18700)


class TestPurePolicyDecisions:
    """A1：configured / should_delegate / managed_by 真值表。"""

    @pytest.mark.parametrize(
        ("load_state", "unit_file_state", "active_state", "expected"),
        [
            ("loaded", "enabled", "active", True),
            ("loaded", "enabled", "inactive", True),
            ("loaded", "enabled", "failed", True),
            ("loaded", "enabled-runtime", "inactive", True),
            ("loaded", "disabled", "active", True),
            ("loaded", "static", "activating", True),
            ("loaded", "disabled", "inactive", False),
            ("loaded", "disabled", "failed", False),
            ("not-found", "", "inactive", False),
            ("masked", "masked", "inactive", False),
        ],
    )
    def test_is_configured_truth_table(self, load_state, unit_file_state, active_state, expected):
        info = _make_unit(
            load_state=load_state,
            unit_file_state=unit_file_state,
            active_state=active_state,
        )
        assert is_systemd_unit_configured(info) is expected

    def test_should_delegate_conditions(self):
        info = _make_unit(host="127.0.0.1", port=18700)
        assert (
            should_delegate_to_systemd(info, host="127.0.0.1", port=18700, platform="linux", env={})
            is True
        )
        assert (
            should_delegate_to_systemd(info, host="127.0.0.1", port=19999, platform="linux", env={})
            is False
        )
        assert (
            should_delegate_to_systemd(info, host="0.0.0.0", port=18700, platform="linux", env={})
            is False
        )
        assert (
            should_delegate_to_systemd(info, host="127.0.0.1", port=18700, platform="win32", env={})
            is False
        )
        assert (
            should_delegate_to_systemd(
                info, host="127.0.0.1", port=18700, platform="darwin", env={}
            )
            is False
        )
        assert (
            should_delegate_to_systemd(
                info,
                host="127.0.0.1",
                port=18700,
                platform="linux",
                env={ENV_NO_SYSTEMD: "1"},
            )
            is False
        )
        assert (
            should_delegate_to_systemd(None, host="127.0.0.1", port=18700, platform="linux", env={})
            is False
        )

    def test_resolve_managed_by_variants(self):
        active_unit = _make_unit(active_state="active", main_pid=4242)
        assert (
            resolve_managed_by(4242, active_unit, platform="linux", env={})
            == "systemd:jfox-daemon.service"
        )
        # 端口上跑的是孤儿进程（PID 不一致）→ 绝不误报为 systemd
        assert resolve_managed_by(9999, active_unit, platform="linux", env={}) == "process"
        assert resolve_managed_by(4242, active_unit, platform="win32", env={}) == "process"
        assert (
            resolve_managed_by(4242, active_unit, platform="linux", env={ENV_NO_SYSTEMD: "1"})
            == "process"
        )
        inactive_unit = _make_unit(active_state="inactive", main_pid=0)
        assert resolve_managed_by(4242, inactive_unit, platform="linux", env={}) == "process"


class TestSystemctlSubprocessBoundary:
    """A4：subprocess 探测与动作执行的异常降级边界。"""

    def test_probe_returns_none_on_non_linux_and_missing_binary(self, monkeypatch):
        monkeypatch.delenv(ENV_NO_SYSTEMD, raising=False)
        monkeypatch.setattr("jfox.daemon.systemd.sys.platform", "darwin")
        with patch("jfox.daemon.systemd.subprocess.run") as mock_run:
            assert query_systemd_unit() is None
            mock_run.assert_not_called()

        monkeypatch.setattr("jfox.daemon.systemd.sys.platform", "linux")
        monkeypatch.setattr("jfox.daemon.systemd.shutil.which", lambda _: None)
        with patch("jfox.daemon.systemd.subprocess.run") as mock_run:
            assert query_systemd_unit() is None
            mock_run.assert_not_called()

    def test_probe_returns_none_on_dbus_error_or_timeout(self, enable_systemd_probe):
        with patch(
            "jfox.daemon.systemd.subprocess.run",
            return_value=_completed(returncode=1, stderr="Failed to connect to bus"),
        ):
            assert query_systemd_unit() is None

        with patch(
            "jfox.daemon.systemd.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["systemctl"], timeout=5),
        ):
            assert query_systemd_unit() is None

    def test_probe_honors_service_env_override(self, enable_systemd_probe, monkeypatch):
        monkeypatch.setenv(ENV_SYSTEMD_SERVICE, "my-jfox")
        stdout = "LoadState=loaded\nUnitFileState=enabled\nActiveState=active\nMainPID=777\n"
        with patch(
            "jfox.daemon.systemd.subprocess.run",
            return_value=_completed(returncode=0, stdout=stdout),
        ) as mock_run:
            info = query_systemd_unit()

        assert info is not None
        assert info.unit == "my-jfox.service"
        assert info.main_pid == 777
        cmd = mock_run.call_args[0][0]
        assert cmd == [
            "/usr/bin/systemctl",
            "--user",
            "show",
            "my-jfox.service",
            "-p",
            "LoadState,UnitFileState,ActiveState,MainPID,ExecStart",
            "--no-pager",
        ]

    def test_run_systemctl_action_error_and_timeout(self, enable_systemd_probe):
        with patch(
            "jfox.daemon.systemd.subprocess.run",
            return_value=_completed(returncode=1, stderr="Unit failed"),
        ):
            ok, detail = run_systemctl_action("restart", "jfox-daemon.service")
            assert ok is False
            assert "Unit failed" in detail

        with patch(
            "jfox.daemon.systemd.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["systemctl"], timeout=30),
        ):
            ok, detail = run_systemctl_action("start", "jfox-daemon.service")
            assert ok is False
            assert "超时" in detail

        with pytest.raises(ValueError):
            run_systemctl_action("daemon-reload", "jfox-daemon.service")


class TestProcessDelegation:
    """A2/A3/A4：start_daemon / stop_daemon / restart_daemon 委托、孤儿自愈与回退。"""

    def test_delegate_start_uses_systemctl_and_skips_popen(self, enable_systemd_probe, monkeypatch):
        unit = _make_unit(active_state="inactive", main_pid=0)
        notices = []
        written_pids = []
        monkeypatch.setattr(process, "query_systemd_unit", lambda: unit)
        monkeypatch.setattr(process, "time", MagicMock())
        monkeypatch.setattr(
            process,
            "_check_model_cache",
            lambda: {"needs_download": False, "model_name": "m", "size_hint": ""},
        )
        monkeypatch.setattr(process, "_write_pid_file", lambda data: written_pids.append(data))
        health_seq = iter([None, {"pid": 5555, "model": "m", "device": "cuda"}])
        monkeypatch.setattr(process, "_http_health_check", lambda *a, **kw: next(health_seq))

        with (
            patch(
                "jfox.daemon.process.run_systemctl_action", return_value=(True, "")
            ) as mock_action,
            patch("jfox.daemon.process.subprocess.Popen") as mock_popen,
        ):
            ok = process.start_daemon(notice=notices.append)

        assert ok is True
        mock_action.assert_called_once_with("start", DEFAULT_SYSTEMD_UNIT)
        mock_popen.assert_not_called()
        assert written_pids and written_pids[0]["pid"] == 5555
        assert any("systemctl --user start" in n for n in notices)

    def test_delegate_start_failure_does_not_fallback_to_popen(
        self, enable_systemd_probe, monkeypatch
    ):
        unit = _make_unit(active_state="inactive", main_pid=0)
        notices = []
        monkeypatch.setattr(process, "query_systemd_unit", lambda: unit)
        monkeypatch.setattr(process, "_http_health_check", lambda *a, **kw: None)

        with (
            patch(
                "jfox.daemon.process.run_systemctl_action",
                return_value=(False, "Job failed"),
            ),
            patch("jfox.daemon.process.subprocess.Popen") as mock_popen,
        ):
            ok = process.start_daemon(notice=notices.append)

        assert ok is False
        mock_popen.assert_not_called()
        assert any("journalctl --user -u" in n for n in notices)

    def test_delegate_start_orphan_guard_skips_systemctl_start(
        self, enable_systemd_probe, monkeypatch
    ):
        """A3：端口已被非 systemd 孤儿进程占用时，start_daemon 绝不调 systemctl start 制造冲突。"""
        unit = _make_unit(active_state="inactive", main_pid=0)
        notices = []
        monkeypatch.setattr(process, "query_systemd_unit", lambda: unit)
        monkeypatch.setattr(process, "_http_health_check", lambda *a, **kw: {"pid": 8888})
        monkeypatch.setattr(process, "_write_pid_file", lambda data: None)

        with patch("jfox.daemon.process.run_systemctl_action") as mock_action:
            ok = process.start_daemon(notice=notices.append)

        assert ok is True
        mock_action.assert_not_called()
        assert any("非 systemd 进程" in n and "jfox daemon restart" in n for n in notices)

    def test_delegate_stop_uses_systemctl_and_cleans_pid(self, enable_systemd_probe, monkeypatch):
        unit = _make_unit(active_state="active", main_pid=4088397)
        notices = []
        removed = []
        monkeypatch.setattr(process, "query_systemd_unit", lambda: unit)
        monkeypatch.setattr(
            process, "_read_pid_file", lambda: {"pid": 4088397, "host": "127.0.0.1", "port": 18700}
        )
        monkeypatch.setattr(process, "_http_health_check", lambda *a, **kw: None)
        monkeypatch.setattr(process, "_remove_pid_file", lambda: removed.append(1))

        with (
            patch(
                "jfox.daemon.process.run_systemctl_action", return_value=(True, "")
            ) as mock_action,
            patch("jfox.daemon.process._http_shutdown") as mock_shutdown,
        ):
            ok = process.stop_daemon(notice=notices.append)

        assert ok is True
        mock_action.assert_called_once_with("stop", DEFAULT_SYSTEMD_UNIT)
        mock_shutdown.assert_not_called()
        assert removed == [1]
        assert any("systemctl --user stop" in n for n in notices)

    def test_stop_custom_port_does_not_kill_systemd_unit(self, enable_systemd_probe, monkeypatch):
        """A4：PID 文件记录自定义端口 19999 且可达时，stop_daemon 只停 19999，不委托停 18700 unit。"""
        unit = _make_unit(active_state="active", main_pid=4088397, port=18700)
        removed = []
        monkeypatch.setattr(process, "query_systemd_unit", lambda: unit)
        monkeypatch.setattr(
            process, "_read_pid_file", lambda: {"pid": 6666, "host": "127.0.0.1", "port": 19999}
        )
        health_calls = iter([{"pid": 6666}, {"pid": 6666}, None])
        monkeypatch.setattr(process, "_http_health_check", lambda *a, **kw: next(health_calls))
        monkeypatch.setattr(process, "_http_shutdown", lambda *a, **kw: True)
        monkeypatch.setattr(process, "_is_pid_alive", lambda pid: False)
        monkeypatch.setattr(process, "_remove_pid_file", lambda: removed.append(1))

        with patch("jfox.daemon.process.run_systemctl_action") as mock_action:
            ok = process.stop_daemon()

        assert ok is True
        mock_action.assert_not_called()
        assert removed == [1]

    def test_stop_stale_custom_pid_still_delegates_to_active_systemd_unit(
        self, enable_systemd_probe, monkeypatch
    ):
        """A4：stale PID 文件指向死掉的自定义端口，但活跃 systemd unit 在跑时，仍正确委托停 unit。"""
        unit = _make_unit(active_state="activating", main_pid=0, port=18700)
        removed = []
        monkeypatch.setattr(process, "query_systemd_unit", lambda: unit)
        monkeypatch.setattr(
            process, "_read_pid_file", lambda: {"pid": 9999, "host": "127.0.0.1", "port": 19999}
        )
        monkeypatch.setattr(process, "_http_health_check", lambda *a, **kw: None)
        monkeypatch.setattr(process, "_remove_pid_file", lambda: removed.append(1))

        with patch(
            "jfox.daemon.process.run_systemctl_action", return_value=(True, "")
        ) as mock_action:
            ok = process.stop_daemon()

        assert ok is True
        mock_action.assert_called_once_with("stop", DEFAULT_SYSTEMD_UNIT)
        assert removed == [1]

    def test_stop_stale_pid_reused_by_unrelated_process_never_sends_signal(self, monkeypatch):
        """CR-R1 回归：/health 不可达且 stale PID 已被无关进程复用时，只删 PID 文件、绝不发 SIGTERM。"""
        removed = []
        kill_calls = []
        monkeypatch.setattr(process, "query_systemd_unit", lambda: None)
        monkeypatch.setattr(
            process, "_read_pid_file", lambda: {"pid": 54321, "host": "127.0.0.1", "port": 18700}
        )
        monkeypatch.setattr(process, "_http_health_check", lambda *a, **kw: None)
        monkeypatch.setattr(process, "_is_pid_alive", lambda pid: True)
        monkeypatch.setattr(process, "_is_jfox_daemon_pid", lambda pid: False)
        monkeypatch.setattr(process, "_remove_pid_file", lambda: removed.append(1))
        monkeypatch.setattr(process.os, "kill", lambda pid, sig: kill_calls.append((pid, sig)))

        ok = process.stop_daemon()

        assert ok is True
        assert kill_calls == []
        assert removed == [1]

    def test_stop_stale_pid_verified_jfox_daemon_cmdline_sends_sigterm(self, monkeypatch):
        """CR-R1 回归：/health 已释放但 /proc 确认为滞留 jfox.daemon.server 进程时，补发 SIGTERM 释放资源。"""
        removed = []
        kill_calls = []
        alive_seq = iter([True, False])
        monkeypatch.setattr(process, "query_systemd_unit", lambda: None)
        monkeypatch.setattr(process, "time", MagicMock())
        monkeypatch.setattr(process.sys, "platform", "linux")
        monkeypatch.setattr(
            process, "_read_pid_file", lambda: {"pid": 54322, "host": "127.0.0.1", "port": 18700}
        )
        monkeypatch.setattr(process, "_http_health_check", lambda *a, **kw: None)
        monkeypatch.setattr(process, "_is_pid_alive", lambda pid: next(alive_seq))
        monkeypatch.setattr(process, "_is_jfox_daemon_pid", lambda pid: True)
        monkeypatch.setattr(process, "_remove_pid_file", lambda: removed.append(1))
        monkeypatch.setattr(process.os, "kill", lambda pid, sig: kill_calls.append((pid, sig)))

        ok = process.stop_daemon()

        assert ok is True
        assert kill_calls == [(54322, 15)]
        assert removed == [1]

    def test_is_jfox_daemon_pid_reads_proc_cmdline(self, monkeypatch, tmp_path):
        """_is_jfox_daemon_pid 仅对含 jfox.daemon.server 的 /proc cmdline 返回 True，否则 fail-closed。"""
        monkeypatch.setattr(process.sys, "platform", "linux")
        fake_jfox = tmp_path / "jfox_cmdline"
        fake_jfox.write_bytes(
            b"/usr/bin/python3\x00-m\x00jfox.daemon.server\x00--port\x0018700\x00"
        )
        fake_other = tmp_path / "other_cmdline"
        fake_other.write_bytes(b"/usr/bin/firefox\x00--profile\x00default\x00")

        orig_path = process.Path

        def fake_path(arg):
            if arg == "/proc/1111/cmdline":
                return fake_jfox
            if arg == "/proc/2222/cmdline":
                return fake_other
            if arg == "/proc/3333/cmdline":
                return tmp_path / "missing"
            return orig_path(arg)

        monkeypatch.setattr(process, "Path", fake_path)
        assert process._is_jfox_daemon_pid(1111) is True
        assert process._is_jfox_daemon_pid(2222) is False
        assert process._is_jfox_daemon_pid(3333) is False

        monkeypatch.setattr(process.sys, "platform", "win32")
        assert process._is_jfox_daemon_pid(1111) is False

    def test_delegate_restart_enabled_active_uses_systemctl_restart(
        self, enable_systemd_probe, monkeypatch
    ):
        unit = _make_unit(active_state="active", main_pid=4000)
        notices = []
        written_pids = []
        monkeypatch.setattr(process, "query_systemd_unit", lambda: unit)
        monkeypatch.setattr(process, "time", MagicMock())
        monkeypatch.setattr(
            process,
            "_check_model_cache",
            lambda: {"needs_download": False, "model_name": "m", "size_hint": ""},
        )
        monkeypatch.setattr(process, "_write_pid_file", lambda data: written_pids.append(data))
        # 初始 health=旧 PID 4000；重启后第一次仍读到旧 PID 4000 跳过，第二次读到新 PID 4001 就绪
        health_seq = iter([{"pid": 4000}, {"pid": 4000}, {"pid": 4001}])
        monkeypatch.setattr(process, "_http_health_check", lambda *a, **kw: next(health_seq))

        with patch(
            "jfox.daemon.process.run_systemctl_action", return_value=(True, "")
        ) as mock_action:
            ok = process.restart_daemon(notice=notices.append)

        assert ok is True
        mock_action.assert_called_once_with("restart", DEFAULT_SYSTEMD_UNIT)
        assert written_pids and written_pids[0]["pid"] == 4001
        assert any("systemctl --user restart" in n for n in notices)

    def test_orphan_self_heal_stops_activating_loop_and_lingering_pid_then_starts_unit(
        self, enable_systemd_probe, monkeypatch
    ):
        """A3：unit 为 activating（或 inactive）且端口存在孤儿进程时，刹循环 → /shutdown → 补 SIGTERM → start。"""
        unit = _make_unit(active_state="activating", main_pid=0)
        notices = []
        written_pids = []
        removed = []
        kill_signals = []
        actions = []

        monkeypatch.setattr(process, "query_systemd_unit", lambda: unit)
        monkeypatch.setattr(process, "time", MagicMock())
        monkeypatch.setattr(
            process,
            "_check_model_cache",
            lambda: {"needs_download": False, "model_name": "m", "size_hint": ""},
        )
        monkeypatch.setattr(process, "_write_pid_file", lambda data: written_pids.append(data))
        monkeypatch.setattr(process, "_remove_pid_file", lambda: removed.append(1))

        # /health 顺序：
        # 1. restart_daemon 检测孤儿 → {"pid": 3837990}
        # 2. _stop_unmanaged_process 初始检查 → {"pid": 3837990}
        # 3. /shutdown 后轮询 → None（端口已释放！）
        # 4. SIGTERM 后等待退出检查 → None
        # 5. systemctl start 后 _wait_for_daemon_ready → {"pid": 4088397}
        health_seq = iter([{"pid": 3837990}, {"pid": 3837990}, None, None, {"pid": 4088397}])
        monkeypatch.setattr(process, "_http_health_check", lambda *a, **kw: next(health_seq))
        monkeypatch.setattr(process, "_http_shutdown", lambda *a, **kw: True)

        # 模拟 2026-12-30 实测：端口释放后旧 PID 仍存活占显存，收到 SIGTERM 后退出
        alive_seq = iter([True, False])
        monkeypatch.setattr(process, "_is_pid_alive", lambda pid: next(alive_seq))
        monkeypatch.setattr(process.os, "kill", lambda pid, sig: kill_signals.append((pid, sig)))

        def fake_action(action, unit_name, timeout=30.0):
            actions.append((action, unit_name))
            return True, ""

        monkeypatch.setattr(process, "run_systemctl_action", fake_action)

        ok = process.restart_daemon(notice=notices.append)

        assert ok is True
        assert actions == [
            ("stop", DEFAULT_SYSTEMD_UNIT),
            ("start", DEFAULT_SYSTEMD_UNIT),
        ]
        assert kill_signals == [(3837990, 15)]
        assert removed == [1]
        assert written_pids and written_pids[0]["pid"] == 4088397
        assert any("非 systemd 托管进程" in n for n in notices)

    def test_custom_port_start_and_restart_skip_systemd(self, enable_systemd_probe, monkeypatch):
        """A4：自定义 --port 不委托给 systemd，走原 subprocess.Popen 直启语义。"""
        unit = _make_unit(active_state="active", main_pid=4088397, port=18700)
        monkeypatch.setattr(process, "query_systemd_unit", lambda: unit)
        monkeypatch.setattr(process, "time", MagicMock())
        monkeypatch.setattr(
            process,
            "_check_model_cache",
            lambda: {"needs_download": False, "model_name": "m", "size_hint": ""},
        )
        monkeypatch.setattr(process, "_write_pid_file", lambda data: None)
        health_seq = iter([None, {"pid": 7777}])
        monkeypatch.setattr(process, "_http_health_check", lambda *a, **kw: next(health_seq))

        with (
            patch("jfox.daemon.process.run_systemctl_action") as mock_action,
            patch("jfox.daemon.process.subprocess.Popen") as mock_popen,
        ):
            mock_popen.return_value.pid = 7777
            ok = process.start_daemon(port=19999)

        assert ok is True
        mock_action.assert_not_called()
        mock_popen.assert_called_once()
        cmd = mock_popen.call_args[0][0]
        assert "--port" in cmd and "19999" in cmd

    def test_no_systemd_env_skips_delegation(self, enable_systemd_probe, monkeypatch):
        """A4：JFOX_DAEMON_NO_SYSTEMD=1 逃生开关生效，完全跳过 systemctl 探测。"""
        monkeypatch.setenv(ENV_NO_SYSTEMD, "1")
        monkeypatch.setattr(process, "time", MagicMock())
        monkeypatch.setattr(
            process,
            "_check_model_cache",
            lambda: {"needs_download": False, "model_name": "m", "size_hint": ""},
        )
        monkeypatch.setattr(process, "_write_pid_file", lambda data: None)
        health_seq = iter([None, {"pid": 3333}])
        monkeypatch.setattr(process, "_http_health_check", lambda *a, **kw: next(health_seq))

        with (
            patch("jfox.daemon.systemd.subprocess.run") as mock_sys_run,
            patch("jfox.daemon.process.subprocess.Popen") as mock_popen,
        ):
            mock_popen.return_value.pid = 3333
            ok = process.start_daemon()

        assert ok is True
        mock_sys_run.assert_not_called()
        mock_popen.assert_called_once()


class TestStatusManagedByAndCli:
    """A5：get_daemon_status 与 jfox daemon status（table/--json）托管方式及 activating stop。"""

    def test_get_daemon_status_reports_systemd_managed_by(self, enable_systemd_probe, monkeypatch):
        unit = _make_unit(active_state="active", main_pid=4088397)
        monkeypatch.setattr(process, "query_systemd_unit", lambda: unit)
        monkeypatch.setattr(
            process,
            "_read_pid_file",
            lambda: {"pid": 4088397, "host": "127.0.0.1", "port": 18700, "started_at": 1.0},
        )
        monkeypatch.setattr(
            process,
            "_http_health_check",
            lambda *a, **kw: {
                "pid": 4088397,
                "model": "BAAI/bge-m3",
                "dimension": 1024,
                "device": "cuda",
            },
        )
        monkeypatch.setattr(
            "urllib.request.urlopen", lambda *a, **kw: (_ for _ in ()).throw(OSError("no route"))
        )

        info = process.get_daemon_status()
        assert info is not None
        assert info["managed_by"] == "systemd:jfox-daemon.service"

    def test_cli_status_table_and_json_render_managed_by(self):
        runner = CliRunner()
        sample_info = {
            "pid": 4088397,
            "host": "127.0.0.1",
            "port": 18700,
            "model": "BAAI/bge-m3",
            "dimension": 1024,
            "device": "cuda",
            "adapter_fingerprint": None,
            "started_at": 1.0,
            "managed_by": "systemd:jfox-daemon.service",
            "search_engine": None,
            "git_sync": None,
        }
        with (
            patch("jfox.daemon.process.get_daemon_status", return_value=sample_info),
            patch("jfox.cli._build_daemon_index_consistency", return_value=None),
            patch("jfox.cli.console", Console(width=240, height=40, legacy_windows=False)),
        ):
            table_res = runner.invoke(app, ["daemon", "status"])
            json_res = runner.invoke(app, ["daemon", "status", "--json"])

        assert table_res.exit_code == 0, table_res.output
        assert "托管方式" in table_res.output
        assert "systemd:jfox-daemon.service" in table_res.output

        assert json_res.exit_code == 0, json_res.output
        payload = json.loads(json_res.output)
        assert payload["daemon"]["managed_by"] == "systemd:jfox-daemon.service"

    def test_cli_stop_allows_stopping_activating_systemd_unit(self):
        """A5：/health 尚未就绪但 systemd unit 处于 activating 时，jfox daemon stop 仍应触发停止。"""
        runner = CliRunner()
        with (
            patch("jfox.daemon.process.is_daemon_running", return_value=False),
            patch("jfox.daemon.process.has_active_systemd_unit", return_value=True),
            patch("jfox.daemon.process.stop_daemon", return_value=True) as mock_stop,
        ):
            res = runner.invoke(app, ["daemon", "stop"])

        assert res.exit_code == 0, res.output
        mock_stop.assert_called_once()
        assert "Daemon 已停止" in res.output
