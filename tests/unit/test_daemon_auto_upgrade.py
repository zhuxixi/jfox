"""Daemon 后台定时自动升级与安全重启单元测试（#747）。

全部用例均在断网/本地隔离环境中通过依赖注入与 mock 运行，绝不发起外网请求，
绝不调用真实 uv/pip/systemctl/systemd-run，绝不触碰宿主机在线 daemon。
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from rich.console import Console
from typer.testing import CliRunner

from jfox.auto_upgrade.loop import (
    build_auto_upgrade_status_payload,
    reconcile_post_restart_verification,
    run_auto_upgrade_tick,
)
from jfox.auto_upgrade.state import (
    AutoUpgradeState,
    acquire_upgrade_lock,
    load_auto_upgrade_state,
    update_auto_upgrade_state,
)
from jfox.auto_upgrade.upgrader import (
    UpgradeExecutionResult,
    build_auto_upgrade_command,
    build_detached_restart_command,
    execute_package_upgrade,
    trigger_detached_restart,
)
from jfox.auto_upgrade.version import (
    is_check_due,
    is_newer_version,
    is_version_blocked,
    prune_expired_blocks,
    sanitize_pypi_index_url,
    select_latest_pypi_version,
)
from jfox.cli import app
from jfox.daemon import process, server
from jfox.global_config import AutoUpgradeConfig, GlobalConfigManager

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _make_gm(tmp_path, auto_upgrade_cfg: dict | None = None) -> GlobalConfigManager:
    cfg_path = tmp_path / "zk_config.json"
    payload: dict = {
        "default": "default",
        "knowledge_bases": {
            "default": {"path": str(tmp_path / "default"), "created": "2026-01-01T00:00:00"}
        },
    }
    if auto_upgrade_cfg is not None:
        payload["auto_upgrade"] = auto_upgrade_cfg
    cfg_path.write_text(json.dumps(payload), encoding="utf-8")
    return GlobalConfigManager(config_path=cfg_path)


class TestVersionSelectionAndCooldown:
    """A1：PyPI 版本解析（相同/更新/降级/yanked/prerelease/空文件）与到期/冷却计算。"""

    def test_select_latest_version_skips_yanked_empty_and_prerelease(self):
        payload = {
            "info": {"version": "1.29.0rc1"},
            "releases": {
                "1.26.0": [{"filename": "jfox_cli-1.26.0-py3-none-any.whl", "yanked": False}],
                "1.27.0": [{"filename": "jfox_cli-1.27.0-py3-none-any.whl", "yanked": False}],
                # 全 yanked 应跳过
                "1.28.0": [{"filename": "jfox_cli-1.28.0-py3-none-any.whl", "yanked": True}],
                # 空文件列表应跳过
                "1.28.1": [],
                # 预发布默认跳过
                "1.29.0rc1": [{"filename": "jfox_cli-1.29.0rc1-py3-none-any.whl", "yanked": False}],
                "not-a-version": [{"filename": "bad.whl", "yanked": False}],
            },
        }
        assert select_latest_pypi_version(payload, allow_prerelease=False) == "1.27.0"
        assert select_latest_pypi_version(payload, allow_prerelease=True) == "1.29.0rc1"

    def test_select_latest_version_fallback_to_info_when_no_releases(self):
        assert select_latest_pypi_version({"info": {"version": "1.27.5"}}) == "1.27.5"
        assert select_latest_pypi_version({"info": {"version": "1.27.5", "yanked": True}}) is None
        assert select_latest_pypi_version({"info": {"version": "1.28.0a1"}}) is None
        assert select_latest_pypi_version({}) is None

    def test_version_compare_same_newer_downgrade_and_invalid(self):
        assert is_newer_version("1.27.0", "1.27.1") is True
        assert is_newer_version("1.27.0", "1.27.0") is False
        assert is_newer_version("1.27.1", "1.27.0") is False
        assert is_newer_version("1.27.0", "invalid") is False
        assert is_newer_version("unknown", "1.27.0") is False

    def test_check_due_and_version_cooldown_windows(self):
        now = datetime(2026, 12, 30, 12, 0, 0)
        assert is_check_due(None, 6, now) is True
        assert is_check_due((now - timedelta(hours=5, minutes=59)).isoformat(), 6, now) is False
        assert is_check_due((now - timedelta(hours=6)).isoformat(), 6, now) is True

        blocks = {
            "1.27.1": (now - timedelta(hours=2)).isoformat(),
            "1.26.9": (now - timedelta(hours=25)).isoformat(),
        }
        assert is_version_blocked("1.27.1", blocks, 24, now) is True
        assert is_version_blocked("1.26.9", blocks, 24, now) is False
        pruned = prune_expired_blocks(blocks, 24, now)
        assert list(pruned.keys()) == ["1.27.1"]

    def test_sanitize_pypi_index_url_rejects_unsafe_schemes(self):
        assert sanitize_pypi_index_url("https://pypi.org/") == "https://pypi.org"
        assert sanitize_pypi_index_url("file:///etc/passwd") == "https://pypi.org"
        assert sanitize_pypi_index_url("   ") == "https://pypi.org"


class TestAutoUpgradeConfigAndState:
    """A2：AutoUpgradeConfig 默认关闭、脏值兜底与状态持久化锁。"""

    def test_config_defaults_and_dirty_value_clamping(self):
        cfg = AutoUpgradeConfig()
        assert cfg.enabled is False
        assert cfg.interval_hours == 6
        assert cfg.tick_seconds == 300
        assert cfg.auto_restart is True
        assert cfg.allow_prerelease is False

        dirty = AutoUpgradeConfig.from_dict(
            {
                "enabled": "false",
                "interval_hours": -5,
                "tick_seconds": True,
                "auto_restart": "0",
                "failure_cooldown_hours": 999,
                "max_consecutive_failures": "bad",
                "pypi_index_url": "ftp://invalid.example",
                "upgrade_timeout_seconds": 10,
            }
        )
        assert dirty.enabled is False
        assert dirty.interval_hours == 1
        assert dirty.tick_seconds == 300
        assert dirty.auto_restart is False
        assert dirty.failure_cooldown_hours == 168
        assert dirty.max_consecutive_failures == 3
        assert dirty.pypi_index_url == "https://pypi.org"
        assert dirty.upgrade_timeout_seconds == 60

    def test_disabled_by_default_starts_no_daemon_task(self, tmp_path, monkeypatch):
        gm = _make_gm(tmp_path)  # 默认不写 auto_upgrade → enabled=False
        monkeypatch.setattr("jfox.global_config.get_global_config_manager", lambda: gm)
        server._auto_upgrade_task = None
        server._auto_upgrade_stop_event = None

        with patch("jfox.daemon.server.asyncio.create_task") as mock_create:
            server._maybe_start_auto_upgrade()

        mock_create.assert_not_called()
        assert server._auto_upgrade_task is None

    def test_state_corrupt_json_falls_back_cleanly_and_lock_is_nonblocking(self, tmp_path):
        state_dir = tmp_path / "au_state"
        state_dir.mkdir(parents=True)
        (state_dir / "state.json").write_text("{corrupt", encoding="utf-8")
        st = load_auto_upgrade_state(state_dir)
        assert st.consecutive_failures == 0
        assert st.last_action is None

        with acquire_upgrade_lock(state_dir) as first:
            assert first is True
            with acquire_upgrade_lock(state_dir) as second:
                assert second is False


class TestUpgradeCommandAndRestartBuilder:
    """A4/A5：升级命令构建（uv 保 [embed] 绕镜像延迟）、落盘核验与脱钩重启构造。"""

    def test_command_builder_uv_pipx_pip_and_dev(self):
        assert build_auto_upgrade_command("dev") is None
        uv_cmd = build_auto_upgrade_command("uv", pypi_index_url="https://pypi.org/")
        assert uv_cmd == [
            "uv",
            "tool",
            "upgrade",
            "jfox-cli",
            "--default-index",
            "https://pypi.org/simple",
            "--reinstall-package",
            "jfox-cli",
        ]
        assert "--refresh-package" not in uv_cmd
        assert build_auto_upgrade_command("pipx") == ["pipx", "upgrade", "jfox-cli"]

    def test_execute_upgrade_verifies_installed_version_changed(self):
        fake_ok = subprocess.CompletedProcess(args=["uv"], returncode=0, stdout="ok", stderr="")
        res_ok = execute_package_upgrade(
            "uv",
            previous_version="1.27.0",
            target_version="1.27.1",
            run_fn=lambda *a, **kw: fake_ok,
            get_installed_version_fn=lambda: "1.27.1",
        )
        assert res_ok.ok is True
        assert res_ok.installed_version == "1.27.1"

        # 升级命令返回 0 但实际未升到目标版本 → 必须判失败，绝不触发重启
        res_stale = execute_package_upgrade(
            "uv",
            previous_version="1.27.0",
            target_version="1.27.1",
            run_fn=lambda *a, **kw: fake_ok,
            get_installed_version_fn=lambda: "1.27.0",
        )
        assert res_stale.ok is False
        assert "落盘版本未达目标" in res_stale.error

    def test_detached_restart_prefers_systemd_run_and_falls_back_to_popen(self):
        built_sr = build_detached_restart_command(
            "jfox-daemon.service",
            systemd_run_path="/usr/bin/systemd-run",
            systemctl_path="/usr/bin/systemctl",
            timestamp_tag="12345",
        )
        assert built_sr is not None
        cmd, via_sr = built_sr
        assert via_sr is True
        assert cmd == [
            "/usr/bin/systemd-run",
            "--user",
            "--no-block",
            "--collect",
            "--unit=jfox-auto-restart-12345",
            "--",
            "/usr/bin/systemctl",
            "--user",
            "restart",
            "jfox-daemon.service",
        ]

        # systemd-run 成功时不调 Popen
        popen_mock = MagicMock()
        ok, err = trigger_detached_restart(
            "jfox-daemon.service",
            which_fn=lambda n: f"/usr/bin/{n}",
            run_fn=lambda *a, **kw: subprocess.CompletedProcess(
                args=a[0], returncode=0, stdout="", stderr=""
            ),
            popen_fn=popen_mock,
            timestamp_tag="12345",
        )
        assert ok is True and err == ""
        popen_mock.assert_not_called()

        # 缺失 systemd-run 时降级为 start_new_session=True 的脱钩 Popen
        ok2, err2 = trigger_detached_restart(
            "jfox-daemon.service",
            which_fn=lambda n: "/usr/bin/systemctl" if n == "systemctl" else None,
            popen_fn=popen_mock,
            timestamp_tag="12345",
        )
        assert ok2 is True and err2 == ""
        popen_mock.assert_called_once()
        assert popen_mock.call_args[0][0] == [
            "/usr/bin/systemctl",
            "--user",
            "restart",
            "jfox-daemon.service",
        ]
        assert popen_mock.call_args[1]["start_new_session"] is True


class TestAutoUpgradeTickOrchestration:
    """A2/A3/A4/A5：单轮 tick 状态机全分支（禁用/备份/dev/防环冷却/systemd重启/非systemd降级/重启后核验）。"""

    def test_disabled_tick_makes_zero_network_or_upgrade_calls(self, tmp_path):
        gm = _make_gm(tmp_path, {"enabled": False})
        fetcher = MagicMock()
        upgrader = MagicMock()
        msg = run_auto_upgrade_tick(
            gm=gm,
            state_dir=tmp_path / "st",
            current_version="1.27.0",
            fetch_pypi_fn=fetcher,
            execute_upgrade_fn=upgrader,
        )
        assert "禁用" in msg
        fetcher.assert_not_called()
        upgrader.assert_not_called()

    def test_backup_running_defers_tick(self, tmp_path):
        gm = _make_gm(tmp_path, {"enabled": True})
        fetcher = MagicMock()
        msg = run_auto_upgrade_tick(
            gm=gm,
            state_dir=tmp_path / "st",
            current_version="1.27.0",
            fetch_pypi_fn=fetcher,
            backup_running_fn=lambda: True,
        )
        assert "backup 进行中" in msg
        fetcher.assert_not_called()

    def test_dev_mode_skips_upgrade_and_records_state(self, tmp_path):
        gm = _make_gm(tmp_path, {"enabled": True})
        state_dir = tmp_path / "st"
        fetcher = MagicMock()
        msg = run_auto_upgrade_tick(
            gm=gm,
            state_dir=state_dir,
            current_version="1.27.0",
            detect_install_method_fn=lambda: "dev",
            fetch_pypi_fn=fetcher,
            backup_running_fn=lambda: False,
        )
        assert "dev" in msg
        fetcher.assert_not_called()
        st = load_auto_upgrade_state(state_dir)
        assert st.last_action == "skipped_dev"
        assert st.last_ok is True

    def test_upgrade_failure_blocks_version_and_prevents_loop(self, tmp_path):
        gm = _make_gm(
            tmp_path, {"enabled": True, "interval_hours": 1, "failure_cooldown_hours": 24}
        )
        state_dir = tmp_path / "st"
        t0 = datetime(2026, 12, 30, 10, 0, 0)
        pypi_payload = {
            "releases": {
                "1.27.1": [{"filename": "jfox_cli-1.27.1-py3-none-any.whl", "yanked": False}]
            }
        }
        upgrader = MagicMock(
            return_value=UpgradeExecutionResult(
                ok=False,
                method="uv",
                previous_version="1.27.0",
                installed_version="1.27.0",
                command=["uv"],
                error="network error",
            )
        )
        restarter = MagicMock()

        msg1 = run_auto_upgrade_tick(
            gm=gm,
            state_dir=state_dir,
            now_fn=lambda: t0,
            current_version="1.27.0",
            detect_install_method_fn=lambda: "uv",
            fetch_pypi_fn=lambda **kw: pypi_payload,
            execute_upgrade_fn=upgrader,
            trigger_restart_fn=restarter,
            backup_running_fn=lambda: False,
        )
        assert "升级失败" in msg1
        restarter.assert_not_called()
        st1 = load_auto_upgrade_state(state_dir)
        assert st1.consecutive_failures == 1
        assert "1.27.1" in st1.blocked_versions

        # 2 小时后再次到期，同一失败版本仍在 24h 冷却期内 → 不应重复触发升级
        t1 = t0 + timedelta(hours=2)
        msg2 = run_auto_upgrade_tick(
            gm=gm,
            state_dir=state_dir,
            now_fn=lambda: t1,
            current_version="1.27.0",
            detect_install_method_fn=lambda: "uv",
            fetch_pypi_fn=lambda **kw: pypi_payload,
            execute_upgrade_fn=upgrader,
            trigger_restart_fn=restarter,
            backup_running_fn=lambda: False,
        )
        assert "失败冷却期" in msg2
        assert upgrader.call_count == 1
        restarter.assert_not_called()

    def test_systemd_managed_upgrades_persists_state_and_triggers_detached_restart(self, tmp_path):
        gm = _make_gm(tmp_path, {"enabled": True, "auto_restart": True})
        state_dir = tmp_path / "st"
        t0 = datetime(2026, 12, 30, 10, 0, 0)
        pypi_payload = {
            "releases": {
                "1.27.2": [{"filename": "jfox_cli-1.27.2-py3-none-any.whl", "yanked": False}]
            }
        }
        seen_state_before_restart: dict = {}

        def fake_restart(unit: str):
            # 断言触发重启前状态已原子落盘（包含 pending_verify_version）
            st_disk = load_auto_upgrade_state(state_dir)
            seen_state_before_restart["pending"] = st_disk.pending_verify_version
            seen_state_before_restart["unit"] = unit
            return True, ""

        msg = run_auto_upgrade_tick(
            gm=gm,
            state_dir=state_dir,
            now_fn=lambda: t0,
            current_version="1.27.0",
            detect_install_method_fn=lambda: "uv",
            fetch_pypi_fn=lambda **kw: pypi_payload,
            execute_upgrade_fn=lambda *a, **kw: UpgradeExecutionResult(
                ok=True,
                method="uv",
                previous_version="1.27.0",
                installed_version="1.27.2",
                command=["uv"],
            ),
            resolve_managed_by_fn=lambda: "systemd:jfox-daemon.service",
            trigger_restart_fn=fake_restart,
            backup_running_fn=lambda: False,
        )

        assert "restarting jfox-daemon.service" in msg
        assert seen_state_before_restart == {
            "pending": "1.27.2",
            "unit": "jfox-daemon.service",
        }

        # 模拟重启后新进程以 1.27.2 启动，下一轮 tick 自动核验成功
        run_auto_upgrade_tick(
            gm=gm,
            state_dir=state_dir,
            now_fn=lambda: t0 + timedelta(minutes=1),
            current_version="1.27.2",
            backup_running_fn=lambda: False,
        )
        st_after = load_auto_upgrade_state(state_dir)
        assert st_after.last_action == "upgraded"
        assert st_after.pending_verify_version is None
        assert st_after.consecutive_failures == 0

    def test_post_restart_verify_failure_blocks_version(self):
        st = AutoUpgradeState(pending_verify_version="1.27.2", consecutive_failures=0)
        outcome = reconcile_post_restart_verification(st, "1.27.0", "2026-12-30T10:05:00")
        assert outcome == "restart_verify_failed"
        assert st.pending_verify_version is None
        assert st.consecutive_failures == 1
        assert "1.27.2" in st.blocked_versions

    def test_non_systemd_degrades_to_pending_restart_without_killing(self, tmp_path):
        gm = _make_gm(tmp_path, {"enabled": True, "auto_restart": True})
        state_dir = tmp_path / "st"
        pypi_payload = {
            "releases": {
                "1.27.3": [{"filename": "jfox_cli-1.27.3-py3-none-any.whl", "yanked": False}]
            }
        }
        restarter = MagicMock()

        msg = run_auto_upgrade_tick(
            gm=gm,
            state_dir=state_dir,
            current_version="1.27.0",
            detect_install_method_fn=lambda: "uv",
            fetch_pypi_fn=lambda **kw: pypi_payload,
            execute_upgrade_fn=lambda *a, **kw: UpgradeExecutionResult(
                ok=True,
                method="uv",
                previous_version="1.27.0",
                installed_version="1.27.3",
                command=["uv"],
            ),
            resolve_managed_by_fn=lambda: "process",
            trigger_restart_fn=restarter,
            backup_running_fn=lambda: False,
        )

        assert "待重启生效" in msg
        restarter.assert_not_called()
        st = load_auto_upgrade_state(state_dir)
        assert st.last_action == "upgraded_pending_restart"
        assert st.pending_restart_version == "1.27.3"

    def test_non_systemd_manual_restart_clears_pending_restart_version(self, tmp_path):
        """CR-R1 回归：非 systemd 升级到 1.27.3 后用户手动重启，状态展示与下轮 tick 均应清除 pending。"""
        gm = _make_gm(tmp_path, {"enabled": True, "auto_restart": True})
        state_dir = tmp_path / "st"
        t0 = datetime(2026, 12, 30, 10, 0, 0)
        pypi_payload = {
            "releases": {
                "1.27.3": [{"filename": "jfox_cli-1.27.3-py3-none-any.whl", "yanked": False}]
            }
        }
        run_auto_upgrade_tick(
            gm=gm,
            state_dir=state_dir,
            now_fn=lambda: t0,
            current_version="1.27.0",
            detect_install_method_fn=lambda: "uv",
            fetch_pypi_fn=lambda **kw: pypi_payload,
            execute_upgrade_fn=lambda *a, **kw: UpgradeExecutionResult(
                ok=True,
                method="uv",
                previous_version="1.27.0",
                installed_version="1.27.3",
                command=["uv"],
            ),
            resolve_managed_by_fn=lambda: "process",
            backup_running_fn=lambda: False,
        )
        assert load_auto_upgrade_state(state_dir).pending_restart_version == "1.27.3"

        # 手动重启后新进程已在 1.27.3 运行：即便尚未到下轮 tick，status 视图已不再误报待重启
        status_payload = build_auto_upgrade_status_payload(
            gm=gm, state_dir=state_dir, task_running=True, current_version="1.27.3"
        )
        assert status_payload["pending_restart_version"] is None

        # 下轮 tick 持久化清除 pending_restart_version（即便尚未到 6h 检查周期也应立刻清理）
        run_auto_upgrade_tick(
            gm=gm,
            state_dir=state_dir,
            now_fn=lambda: t0 + timedelta(minutes=5),
            current_version="1.27.3",
            backup_running_fn=lambda: False,
        )
        st_after = load_auto_upgrade_state(state_dir)
        assert st_after.pending_restart_version is None
        assert st_after.last_action == "upgraded"

    def test_upgrade_in_progress_guard_and_extended_shutdown_wait(self, tmp_path, monkeypatch):
        """CR-R1 回归：包升级在途时 is_upgrade_in_progress 为 True，关停等待超时延长保护 tool venv。"""
        import asyncio
        import threading

        from jfox.auto_upgrade.upgrader import is_upgrade_in_progress

        observed_in_progress = []

        def fake_run(*a, **kw):
            observed_in_progress.append(is_upgrade_in_progress())
            return subprocess.CompletedProcess(args=["uv"], returncode=0, stdout="", stderr="")

        assert is_upgrade_in_progress() is False
        res = execute_package_upgrade(
            "uv",
            previous_version="1.27.0",
            target_version="1.27.1",
            run_fn=fake_run,
            get_installed_version_fn=lambda: "1.27.1",
        )
        assert res.ok is True
        assert observed_in_progress == [True]
        assert is_upgrade_in_progress() is False

        # 验证升级期间若收到 stop_event，完成后跳过脱钩重启并落盘 pending_restart
        stop_ev = threading.Event()
        gm = _make_gm(
            tmp_path, {"enabled": True, "auto_restart": True, "upgrade_timeout_seconds": 180}
        )
        state_dir = tmp_path / "st"
        pypi_payload = {
            "releases": {
                "1.27.4": [{"filename": "jfox_cli-1.27.4-py3-none-any.whl", "yanked": False}]
            }
        }
        restarter = MagicMock()

        def fake_upgrade(*a, **kw):
            stop_ev.set()  # 模拟升级期间 daemon 收到关停信号
            return UpgradeExecutionResult(
                ok=True,
                method="uv",
                previous_version="1.27.0",
                installed_version="1.27.4",
                command=["uv"],
            )

        run_auto_upgrade_tick(
            stop_ev,
            gm=gm,
            state_dir=state_dir,
            current_version="1.27.0",
            detect_install_method_fn=lambda: "uv",
            fetch_pypi_fn=lambda **kw: pypi_payload,
            execute_upgrade_fn=fake_upgrade,
            resolve_managed_by_fn=lambda: "systemd:jfox-daemon.service",
            trigger_restart_fn=restarter,
            backup_running_fn=lambda: False,
        )
        restarter.assert_not_called()
        assert load_auto_upgrade_state(state_dir).pending_restart_version == "1.27.4"

        # 验证 _maybe_stop_auto_upgrade 在 is_upgrade_in_progress()=True 时延长 wait_for 超时（> 15s）
        captured_timeouts = []
        monkeypatch.setattr("jfox.global_config.get_global_config_manager", lambda: gm)
        monkeypatch.setattr("jfox.auto_upgrade.upgrader.is_upgrade_in_progress", lambda: True)

        async def _run_stop():
            async def _noop():
                return None

            server._auto_upgrade_stop_event = threading.Event()
            server._auto_upgrade_task = asyncio.create_task(_noop())
            orig_wait_for = asyncio.wait_for

            async def spy_wait_for(aw, timeout):
                captured_timeouts.append(timeout)
                return await orig_wait_for(aw, timeout=timeout)

            with patch("jfox.daemon.server.asyncio.wait_for", side_effect=spy_wait_for):
                await server._maybe_stop_auto_upgrade()

        asyncio.run(_run_stop())
        assert captured_timeouts and captured_timeouts[0] == 190.0


class TestDaemonServerEndpointAndCli:
    """A6：GET /auto_upgrade/status、get_daemon_status 挂载、CLI 展示与 --enable-auto-upgrade 开关。"""

    def test_http_endpoint_and_daemon_status_surface_auto_upgrade(self, tmp_path, monkeypatch):
        gm = _make_gm(tmp_path, {"enabled": True, "interval_hours": 12, "auto_restart": False})
        state_dir = tmp_path / "au_state"
        monkeypatch.setenv("JFOX_AUTO_UPGRADE_DIR", str(state_dir))
        monkeypatch.setattr("jfox.auto_upgrade.loop.get_global_config_manager", lambda: gm)

        def _seed(st: AutoUpgradeState) -> None:
            st.last_check_at = "2026-12-30T10:00:00"
            st.last_remote_version = "99.0.0"
            st.last_action = "upgraded_pending_restart"
            st.last_ok = True
            st.pending_restart_version = "99.0.0"

        update_auto_upgrade_state(_seed, state_dir=state_dir)

        client = TestClient(server.app)
        resp = client.get("/auto_upgrade/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["enabled"] is True
        assert body["interval_hours"] == 12
        assert body["auto_restart"] is False
        assert body["pending_restart_version"] == "99.0.0"

        # 验证 get_daemon_status() 挂载与 CLI table/--json 渲染
        monkeypatch.setattr(
            process, "_read_pid_file", lambda: {"pid": 42, "host": "127.0.0.1", "port": 18700}
        )
        monkeypatch.setattr(
            process,
            "_http_health_check",
            lambda *a, **kw: {"pid": 42, "model": "m", "dimension": 8, "device": "cpu"},
        )

        class _Resp:
            def __init__(self, payload: dict):
                self._payload = payload

            def read(self):
                return json.dumps(self._payload).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(url, timeout=1.0):
            if str(url).endswith("/auto_upgrade/status"):
                return _Resp(body)
            raise OSError("not mocked")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        status = process.get_daemon_status()
        assert status is not None
        assert status["auto_upgrade"]["pending_restart_version"] == "99.0.0"

        runner = CliRunner()
        with (
            patch("jfox.daemon.process.get_daemon_status", return_value=status),
            patch("jfox.cli._build_daemon_index_consistency", return_value=None),
            patch("jfox.cli.console", Console(width=240, height=40, legacy_windows=False)),
        ):
            table_res = runner.invoke(app, ["daemon", "status"])
            json_res = runner.invoke(app, ["daemon", "status", "--json"])

        assert table_res.exit_code == 0, table_res.output
        assert "自动升级" in table_res.output
        assert "99.0.0" in table_res.output

        assert json_res.exit_code == 0, json_res.output
        jpayload = json.loads(json_res.output)
        assert jpayload["auto_upgrade"]["pending_restart_version"] == "99.0.0"
        assert jpayload["daemon"]["auto_upgrade"]["interval_hours"] == 12

    def test_cli_auto_upgrade_flags_mutual_exclusion_and_rollback(self, tmp_path):
        runner = CliRunner()
        gm = _make_gm(tmp_path, {"enabled": False})

        with patch("jfox.embedding_backend.is_local_embed_available", return_value=True):
            res_conflict = runner.invoke(
                app, ["daemon", "restart", "--enable-auto-upgrade", "--no-auto-upgrade"]
            )
            assert res_conflict.exit_code != 0

        # 成功重启后保持 enabled=True
        with (
            patch("jfox.embedding_backend.is_local_embed_available", return_value=True),
            patch("jfox.global_config.get_global_config_manager", return_value=gm),
            patch("jfox.daemon.process.restart_daemon", return_value=True),
            patch(
                "jfox.daemon.process.get_daemon_status",
                return_value={
                    "pid": 1,
                    "port": 18700,
                    "model": "m",
                    "dimension": 8,
                    "device": "cpu",
                },
            ),
        ):
            res_ok = runner.invoke(app, ["daemon", "restart", "--enable-auto-upgrade"])
        assert res_ok.exit_code == 0, res_ok.output
        assert gm.get_auto_upgrade_config().enabled is True

        # 重启失败时自动回滚到原值 True
        with (
            patch("jfox.embedding_backend.is_local_embed_available", return_value=True),
            patch("jfox.global_config.get_global_config_manager", return_value=gm),
            patch("jfox.daemon.process.restart_daemon", return_value=False),
        ):
            res_fail = runner.invoke(app, ["daemon", "restart", "--no-auto-upgrade"])
        assert res_fail.exit_code != 0
        assert gm.get_auto_upgrade_config().enabled is True

    def test_build_status_payload_helper_exposes_state_fields(self, tmp_path):
        gm = _make_gm(tmp_path, {"enabled": False})
        payload = build_auto_upgrade_status_payload(
            gm=gm,
            state_dir=tmp_path / "empty_st",
            task_running=False,
            current_version="1.27.0",
        )
        assert payload["enabled"] is False
        assert payload["task_running"] is False
        assert payload["current_version"] == "1.27.0"
        assert payload["blocked_versions"] == {}
