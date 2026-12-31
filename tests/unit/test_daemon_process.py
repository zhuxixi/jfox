"""Daemon 进程管理单元测试"""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest


class TestGetPythonwExecutable:
    """测试 _get_pythonw_executable 辅助函数"""

    def test_returns_pythonw_on_windows(self):
        """Windows 上返回 pythonw.exe"""
        if sys.platform != "win32":
            pytest.skip("Windows only")

        from jfox.daemon.process import _get_pythonw_executable

        result = _get_pythonw_executable()
        assert result.endswith("pythonw.exe"), f"Expected pythonw.exe, got {result}"

    def test_fallback_when_pythonw_missing(self):
        """pythonw.exe 不存在时回退到 python.exe"""
        if sys.platform != "win32":
            pytest.skip("Windows only")

        from jfox.daemon.process import _get_pythonw_executable

        with patch("jfox.daemon.process.Path") as mock_path_cls:
            # 模拟 pythonw.exe 不存在
            mock_path_instance = mock_path_cls.return_value
            mock_path_instance.exists.return_value = False
            result = _get_pythonw_executable()
            assert result == sys.executable

    def test_non_windows_returns_sys_executable(self):
        """非 Windows 平台返回 sys.executable"""
        from jfox.daemon.process import _get_pythonw_executable

        with patch("jfox.daemon.process.sys") as mock_sys:
            mock_sys.platform = "linux"
            mock_sys.executable = "/usr/bin/python3"
            result = _get_pythonw_executable()
            assert result == "/usr/bin/python3"


class TestStartDaemonWindowsExecutable:
    """测试 start_daemon 在 Windows 上使用 pythonw.exe"""

    @patch("jfox.daemon.process.subprocess.Popen")
    @patch("jfox.daemon.process._http_health_check")
    @patch(
        "jfox.daemon.process._check_model_cache",
        return_value={"needs_download": False, "model_name": "mock", "size_hint": ""},
    )
    def test_uses_pythonw_on_windows(self, mock_cache, mock_health, mock_popen):
        """Windows 上 start_daemon 使用 pythonw.exe 启动子进程"""
        if sys.platform != "win32":
            pytest.skip("Windows only")

        from jfox.daemon.process import start_daemon

        # daemon 未运行 → 启动新进程
        mock_health.side_effect = [None, {"pid": 9999}]
        mock_popen.return_value.pid = 1234

        start_daemon()

        call_args = mock_popen.call_args
        cmd = call_args[0][0]
        assert cmd[0].endswith("pythonw.exe"), f"Expected pythonw.exe, got {cmd[0]}"

    @patch("jfox.daemon.process.subprocess.Popen")
    @patch("jfox.daemon.process._http_health_check")
    @patch(
        "jfox.daemon.process._check_model_cache",
        return_value={"needs_download": False, "model_name": "mock", "size_hint": ""},
    )
    def test_creationflags_present(self, mock_cache, mock_health, mock_popen):
        """Windows 上 creationflags 包含 CREATE_NO_WINDOW"""
        if sys.platform != "win32":
            pytest.skip("Windows only")

        from jfox.daemon.process import start_daemon

        mock_health.side_effect = [None, {"pid": 9999}]
        mock_popen.return_value.pid = 1234

        start_daemon()

        kwargs = mock_popen.call_args[1]
        flags = kwargs.get("creationflags", 0)
        CREATE_NO_WINDOW = 0x08000000
        assert flags & CREATE_NO_WINDOW, "CREATE_NO_WINDOW flag not set"


class TestDaemonLogFile:
    """测试 daemon 子进程日志落盘"""

    @patch("jfox.daemon.process.subprocess.Popen")
    @patch("jfox.daemon.process._http_health_check")
    @patch(
        "jfox.daemon.process._check_model_cache",
        return_value={"needs_download": False, "model_name": "mock", "size_hint": ""},
    )
    def test_start_daemon_writes_to_log_file(self, mock_cache, mock_health, mock_popen):
        """start_daemon 应将子进程 stdout/stderr 重定向到日志文件"""
        import subprocess

        from jfox.daemon.process import start_daemon

        mock_health.side_effect = [None, {"pid": 9999}]
        mock_popen.return_value.pid = 1234

        start_daemon()

        call_kwargs = mock_popen.call_args[1]
        # stdout 和 stderr 不应是 DEVNULL
        assert call_kwargs["stdout"] != subprocess.DEVNULL
        assert call_kwargs["stderr"] != subprocess.DEVNULL

    @patch("jfox.daemon.process.subprocess.Popen")
    @patch("jfox.daemon.process._http_health_check")
    def test_daemon_log_file_path(self, mock_health, mock_popen):
        """DAEMON_LOG_FILE 应在用户 home 目录下"""
        from jfox.daemon.process import DAEMON_LOG_FILE

        assert str(DAEMON_LOG_FILE).endswith(".jfox_daemon.log")
        assert DAEMON_LOG_FILE.parent == Path.home()


class TestDaemonModelCacheCheck:
    """测试模型缓存预检"""

    def test_check_model_cache_returns_dict(self):
        """_check_model_cache 应返回包含必要键的字典"""
        from jfox.daemon.process import _check_model_cache

        result = _check_model_cache()
        assert "needs_download" in result
        assert "model_name" in result
        assert "size_hint" in result
        assert isinstance(result["needs_download"], bool)

    @patch("jfox.daemon.process.os.environ", {})
    def test_first_run_timeout_is_longer(self):
        """FIRST_RUN_TIMEOUT 应大于 STARTUP_TIMEOUT"""
        from jfox.daemon.process import FIRST_RUN_TIMEOUT, STARTUP_TIMEOUT

        assert FIRST_RUN_TIMEOUT > STARTUP_TIMEOUT
        assert FIRST_RUN_TIMEOUT >= 300

    @patch("jfox.model_downloader.ModelDownloader.ensure_cached", return_value=True)
    @patch("jfox.daemon.process._check_model_cache")
    @patch("jfox.daemon.process.subprocess.Popen")
    @patch("jfox.daemon.process._http_health_check")
    def test_first_run_uses_extended_timeout(
        self, mock_health, mock_popen, mock_cache, mock_ensure
    ):
        """首次下载模型时应使用 FIRST_RUN_TIMEOUT"""
        from jfox.daemon.process import start_daemon

        mock_health.side_effect = [None, {"pid": 9999}]
        mock_popen.return_value.pid = 1234
        mock_cache.return_value = {
            "needs_download": True,
            "model_name": "BAAI/bge-m3",
            "size_hint": "2GB",
        }

        start_daemon()

        # 验证 health check 被调用了足够多次（使用 FIRST_RUN_TIMEOUT）
        # 由于第二次就返回了，至少被调用了 2 次
        assert mock_health.call_count >= 2


class TestStartDaemonBlocking:
    """测试下载失败时阻断启动"""

    @patch("jfox.daemon.process._http_health_check", return_value=None)
    @patch("jfox.daemon.process._check_model_cache")
    @patch("jfox.model_downloader.ModelDownloader.ensure_cached", return_value=False)
    @patch(
        "jfox.model_downloader.ModelDownloader.get_manual_instructions",
        return_value="test instructions",
    )
    def test_blocks_when_download_fails(
        self, mock_instructions, mock_ensure, mock_cache, mock_health
    ):
        """模型下载失败时应阻断启动"""
        from jfox.daemon.process import start_daemon

        mock_cache.return_value = {
            "needs_download": True,
            "model_name": "sentence-transformers/all-MiniLM-L6-v2",
            "size_hint": "90MB",
        }
        result = start_daemon()
        assert result is False
        mock_ensure.assert_called_once()

    @patch("jfox.daemon.process._check_model_cache")
    @patch("jfox.model_downloader.ModelDownloader.ensure_cached", return_value=True)
    @patch("jfox.daemon.process.subprocess.Popen")
    @patch("jfox.daemon.process._http_health_check")
    def test_starts_when_download_succeeds(self, mock_health, mock_popen, mock_ensure, mock_cache):
        """模型下载成功时正常启动"""
        from jfox.daemon.process import start_daemon

        mock_cache.return_value = {
            "needs_download": True,
            "model_name": "sentence-transformers/all-MiniLM-L6-v2",
            "size_hint": "90MB",
        }
        mock_health.side_effect = [None, {"pid": 9999}]
        mock_popen.return_value.pid = 1234

        result = start_daemon()
        assert result is True


class TestCheckModelCacheLocalDir:
    """测试本地模型目录预检"""

    def test_local_dir_with_weight(self, tmp_path):
        """本地目录存在权重文件和 config.json 时 needs_download=False"""
        from jfox.daemon.process import _check_model_cache
        from jfox.model_downloader import _LOCAL_MODEL_DIR

        local_path = _LOCAL_MODEL_DIR / "sentence-transformers--all-MiniLM-L6-v2"
        local_path.mkdir(parents=True, exist_ok=True)
        (local_path / "model.safetensors").write_text("fake")
        (local_path / "config.json").write_text("{}")

        try:
            with patch("jfox.config.config") as mock_cfg:
                mock_cfg.embedding_model = "sentence-transformers/all-MiniLM-L6-v2"
                # 隔离 HF Hub 缓存，确保测试走本地目录分支
                with patch.dict("os.environ", {"HF_HOME": str(tmp_path / "empty_hf_home")}):
                    result = _check_model_cache()
                    assert result["needs_download"] is False
                    assert result["model_name"] == "sentence-transformers/all-MiniLM-L6-v2"
        finally:
            import shutil

            if local_path.exists():
                shutil.rmtree(local_path, ignore_errors=True)

    def test_local_dir_without_weight(self, tmp_path):
        """本地目录存在但无权重文件时，HF Hub 也无缓存，needs_download=True"""
        from jfox.daemon.process import _check_model_cache
        from jfox.model_downloader import _LOCAL_MODEL_DIR

        local_path = _LOCAL_MODEL_DIR / "sentence-transformers--all-MiniLM-L6-v2"
        local_path.mkdir(parents=True, exist_ok=True)
        (local_path / "config.json").write_text("fake")

        try:
            with patch("jfox.config.config") as mock_cfg:
                mock_cfg.embedding_model = "sentence-transformers/all-MiniLM-L6-v2"
                # 隔离 HF Hub 缓存，避免测试机已有缓存导致结果不确定
                with patch.dict("os.environ", {"HF_HOME": str(tmp_path / "empty_hf_home")}):
                    result = _check_model_cache()
                    assert result["needs_download"] is True
        finally:
            import shutil

            if local_path.exists():
                shutil.rmtree(local_path, ignore_errors=True)


class TestRestartDaemon:
    """测试 restart_daemon 函数"""

    @patch("jfox.daemon.process.start_daemon", return_value=True)
    @patch("jfox.daemon.process.stop_daemon", return_value=True)
    def test_graceful_restart(self, mock_stop, mock_start):
        """stop 成功时直接 start"""
        from jfox.daemon.process import restart_daemon

        result = restart_daemon()
        assert result is True
        mock_stop.assert_called_once()
        mock_start.assert_called_once()

    @patch("jfox.daemon.process.subprocess.run")
    @patch("jfox.daemon.process.os.kill")
    @patch("jfox.daemon.process.start_daemon", return_value=True)
    @patch("jfox.daemon.process._http_health_check", return_value=None)
    @patch(
        "jfox.daemon.process._read_pid_file",
        return_value={"pid": 1234, "host": "127.0.0.1", "port": 18700},
    )
    @patch("jfox.daemon.process.stop_daemon", return_value=False)
    def test_force_kill_on_stop_failure(
        self, mock_stop, mock_pid, mock_health, mock_start, mock_os_kill, mock_run
    ):
        """stop 失败时强制 kill 后 start"""
        from jfox.daemon.process import restart_daemon

        result = restart_daemon()
        assert result is True
        mock_stop.assert_called_once()
        if sys.platform == "win32":
            mock_run.assert_called_once()
            mock_os_kill.assert_not_called()
        else:
            mock_os_kill.assert_called_once()
            mock_run.assert_not_called()
        mock_start.assert_called_once()

    @patch("jfox.daemon.process.start_daemon", return_value=True)
    @patch("jfox.daemon.process._http_health_check", return_value=None)
    @patch("jfox.daemon.process._read_pid_file", return_value=None)
    @patch("jfox.daemon.process.stop_daemon", return_value=False)
    def test_force_kill_no_pid_file(self, mock_stop, mock_pid, mock_health, mock_start):
        """stop 失败且无 PID 文件时仍尝试 start"""
        from jfox.daemon.process import restart_daemon

        result = restart_daemon()
        assert result is True
        mock_start.assert_called_once()

    @patch("jfox.daemon.process.start_daemon", return_value=False)
    @patch("jfox.daemon.process.stop_daemon", return_value=True)
    def test_start_failure_propagates(self, mock_stop, mock_start):
        """stop 成功但 start 失败时返回 False"""
        from jfox.daemon.process import restart_daemon

        result = restart_daemon()
        assert result is False

    @patch("jfox.daemon.process.start_daemon", return_value=True)
    @patch("jfox.daemon.process.stop_daemon", return_value=True)
    def test_passes_host_port(self, mock_stop, mock_start):
        """host/port 参数透传到 start_daemon"""
        from jfox.daemon.process import restart_daemon

        restart_daemon(host="0.0.0.0", port=9999)
        mock_start.assert_called_once_with(host="0.0.0.0", port=9999)


class TestGetDaemonStatus:
    """A7：get_daemon_status() 本体行为（此前零覆盖）。"""

    @staticmethod
    def _patch(monkeypatch, health, pid_data=None):
        from jfox.daemon import process

        monkeypatch.setattr(process, "_read_pid_file", lambda: pid_data)
        monkeypatch.setattr(process, "_http_health_check", lambda *a, **k: health)
        removed = []
        monkeypatch.setattr(process, "_remove_pid_file", lambda: removed.append(1))
        return process, removed

    def test_assembles_dict_from_health(self, monkeypatch):
        health = {"pid": 347901, "model": "BAAI/bge-m3", "dimension": 1024, "device": "cuda"}
        pid_data = {"host": "127.0.0.1", "port": 18700, "started_at": "t0"}
        process, removed = self._patch(monkeypatch, health, pid_data)

        def _refuse(*a, **kw):
            raise OSError("connection refused")

        monkeypatch.setattr("urllib.request.urlopen", _refuse)

        info = process.get_daemon_status()

        assert info == {
            "pid": 347901,
            "host": "127.0.0.1",
            "port": 18700,
            "model": "BAAI/bge-m3",
            "dimension": 1024,
            "device": "cuda",
            "loaded_dtype": None,
            "adapter_fingerprint": None,
            "started_at": "t0",
            "managed_by": "process",
            "search_engine": None,
            "git_sync": None,
            "auto_upgrade": None,
        }
        assert removed == []

    def test_health_failure_returns_none_and_cleans_pid_file(self, monkeypatch):
        process, removed = self._patch(monkeypatch, None)

        assert process.get_daemon_status() is None
        assert removed == [1]

    def test_missing_dimension_key_is_none_not_512(self, monkeypatch):
        process, _ = self._patch(monkeypatch, {"pid": 1, "model": "m", "device": "cpu"})

        assert process.get_daemon_status()["dimension"] is None

    def test_stale_pid_falls_back_to_default_port_without_deleting_pid(self, monkeypatch):
        """#600：stale PID 指向死端口但默认端口存活时，回落默认地址且不删 PID 文件。"""
        from jfox.daemon import process

        stale_pid = {"pid": 999999, "host": "127.0.0.1", "port": 19000, "started_at": "old-t0"}
        default_health = {"pid": 12345, "model": "BAAI/bge-m3", "dimension": 1024, "device": "cuda"}
        probed = []

        def fake_health(host=process.DEFAULT_HOST, port=process.DEFAULT_PORT, timeout=2.0):
            probed.append((host, port))
            if (host, port) == (process.DEFAULT_HOST, process.DEFAULT_PORT):
                return default_health
            return None

        removed = []
        monkeypatch.setattr(process, "_read_pid_file", lambda: stale_pid)
        monkeypatch.setattr(process, "_http_health_check", fake_health)
        monkeypatch.setattr(process, "_remove_pid_file", lambda: removed.append(1))
        monkeypatch.setattr(
            "urllib.request.urlopen", lambda *a, **kw: (_ for _ in ()).throw(OSError("no route"))
        )

        assert process.is_daemon_running() is True
        info = process.get_daemon_status()

        assert info is not None
        assert info["pid"] == 12345
        assert info["host"] == process.DEFAULT_HOST
        assert info["port"] == process.DEFAULT_PORT
        assert info["started_at"] is None
        assert removed == []
        assert probed == [
            ("127.0.0.1", 19000),
            (process.DEFAULT_HOST, process.DEFAULT_PORT),
            ("127.0.0.1", 19000),
            (process.DEFAULT_HOST, process.DEFAULT_PORT),
        ]

    def test_both_pid_and_default_unreachable_cleans_pid_only_on_status(self, monkeypatch):
        """#600：两处地址均不可达时，get_daemon_status 才清理 PID，is_daemon_running 只读不删。"""
        from jfox.daemon import process

        stale_pid = {"pid": 999999, "host": "127.0.0.1", "port": 19000}
        probed = []
        removed = []

        def fake_health(host=process.DEFAULT_HOST, port=process.DEFAULT_PORT, timeout=2.0):
            probed.append((host, port))
            return None

        monkeypatch.setattr(process, "_read_pid_file", lambda: stale_pid)
        monkeypatch.setattr(process, "_http_health_check", fake_health)
        monkeypatch.setattr(process, "_remove_pid_file", lambda: removed.append(1))

        assert process.is_daemon_running() is False
        assert removed == []

        assert process.get_daemon_status() is None
        assert removed == [1]
        assert probed == [
            ("127.0.0.1", 19000),
            (process.DEFAULT_HOST, process.DEFAULT_PORT),
            ("127.0.0.1", 19000),
            (process.DEFAULT_HOST, process.DEFAULT_PORT),
        ]

    def test_default_pid_unreachable_does_not_probe_default_twice(self, monkeypatch):
        """#600：PID 文件本身就是默认地址且不可达时，只发一次健康检查。"""
        from jfox.daemon import process

        pid_data = {"pid": 888, "host": process.DEFAULT_HOST, "port": process.DEFAULT_PORT}
        probed = []
        removed = []

        def fake_health(host=process.DEFAULT_HOST, port=process.DEFAULT_PORT, timeout=2.0):
            probed.append((host, port))
            return None

        monkeypatch.setattr(process, "_read_pid_file", lambda: pid_data)
        monkeypatch.setattr(process, "_http_health_check", fake_health)
        monkeypatch.setattr(process, "_remove_pid_file", lambda: removed.append(1))

        assert process.get_daemon_status() is None
        assert probed == [(process.DEFAULT_HOST, process.DEFAULT_PORT)]
        assert removed == [1]
