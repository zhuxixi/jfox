"""
测试类型: 单元测试
目标模块: jfox.cli (update 命令)
预估耗时: < 1 秒
依赖要求: 无外部依赖
"""

import io
import json
import queue
import re
import subprocess
import threading
from unittest.mock import PropertyMock, patch

import pytest
from rich.console import Console
from typer.testing import CliRunner

from jfox.cli import (
    _UPGRADE_IDLE_TIMEOUT,
    _UPGRADE_SENTINEL,
    _UPGRADE_STREAM_PREFIX,
    _UPGRADE_TOTAL_TIMEOUT,
    _build_version_probe_env,
    _coerce_process_text,
    _detect_install_method,
    _error_summary_from_output,
    _format_heartbeat,
    _format_upgrade_command,
    _get_installed_version,
    _is_pipx_installation,
    _is_uv_tool_installation,
    _parse_installed_version_output,
    _path_has_contiguous_parts,
    _pump_upgrade_output,
    _run_upgrade,
    _split_output_lines,
    _update_impl,
    app,
)

_EMPTY = object()  # _ScriptedSource 的事件：抛 queue.Empty


class _ScriptedSource:
    """queue.Queue 协议的最小替身：按脚本依次抛 Empty 或返回数据，记录每次 get 的 timeout"""

    def __init__(self, events):
        self._events = list(events)
        self.timeouts = []

    def get(self, timeout=None):
        self.timeouts.append(timeout)
        event = self._events.pop(0)
        if event is _EMPTY:
            raise queue.Empty
        return event


class _FakeProc:
    """subprocess.Popen 的最小替身：只实现 kill / wait，可脚本化 wait 超时"""

    def __init__(self, wait_times_out_before_kill: bool = False):
        self.killed = 0
        self.wait_timeouts = []
        self._wait_times_out_before_kill = wait_times_out_before_kill

    def kill(self):
        self.killed += 1

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if self._wait_times_out_before_kill and self.killed == 0 and timeout is not None:
            raise subprocess.TimeoutExpired(["fake"], timeout)
        return 0


def _clock(*values):
    """按序返回预设时刻的 clock；超出范围重复最后一个值"""
    it = iter(values)
    last = values[-1]
    return lambda: next(it, last)


def _reader_threads_alive():
    """是否还有存活的升级输出 reader 线程（按线程名识别）"""
    return any(t.name == "jfox-update-reader" and t.is_alive() for t in threading.enumerate())


class _ChunkedRawIO(io.RawIOBase):
    """每次 readinto 最多给 chunk_size 字节，用来模拟 read1 跨 chunk 的多字节字符边界"""

    def __init__(self, data: bytes, chunk_size: int):
        self._data = data
        self._pos = 0
        self._chunk = chunk_size

    def readable(self):
        return True

    def readinto(self, b):
        if self._pos >= len(self._data):
            return 0
        n = min(self._chunk, len(b), len(self._data) - self._pos)
        b[:n] = self._data[self._pos : self._pos + n]
        self._pos += n
        return n


class _FakePopen:
    """subprocess.Popen 的替身：stdout 是真实 BufferedReader，read1 / EOF 行为与真管道一致"""

    def __init__(self, data: bytes, returncode: int = 0, raw=None):
        self.stdout = (
            io.BufferedReader(raw) if raw is not None else io.BufferedReader(io.BytesIO(data))
        )
        self.stdin = None
        self.killed = 0
        self._returncode = returncode

    def kill(self):
        self.killed += 1

    def wait(self, timeout=None):
        return self._returncode


runner = CliRunner()

# Rich Console 会向版本号注入 ANSI 颜色码（如 1.0\x1b[0m.\x1b[1;36m0），断言前需剥离
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


class TestDetectInstallMethod:
    """安装方式检测测试"""

    def test_dev_mode_with_git_and_pyproject(self, tmp_path):
        """源码目录 + .git + pyproject.toml 判定为 dev"""
        repo = tmp_path / "jfox"
        repo.mkdir()
        (repo / ".git").mkdir()
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "jfox-cli"\nversion = "1.0.0"\n',
            encoding="utf-8",
        )
        package = repo / "jfox" / "cli.py"
        package.parent.mkdir(parents=True)
        package.write_text("", encoding="utf-8")

        with patch("jfox.cli.__file__", str(package)):
            assert _detect_install_method() == "dev"

    def test_dev_mode_editable_install(self, tmp_path):
        """site-packages 下存在 jfox_cli.egg-link 判定为 dev"""
        site_packages = tmp_path / "lib" / "python3.11" / "site-packages"
        site_packages.mkdir(parents=True)
        (site_packages / "jfox_cli.egg-link").write_text("/path/to/src\n.", encoding="utf-8")
        package = site_packages / "jfox" / "cli.py"
        package.parent.mkdir(parents=True)
        package.write_text("", encoding="utf-8")

        with patch("jfox.cli.__file__", str(package)):
            assert _detect_install_method() == "dev"

    def test_dev_mode_uv_sync_venv(self, tmp_path):
        """uv sync 场景：.venv/bin/python + 源码目录判定为 dev"""
        repo = tmp_path / "jfox"
        repo.mkdir()
        (repo / ".git").mkdir()
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "jfox-cli"\nversion = "1.0.0"\n',
            encoding="utf-8",
        )
        venv_python = repo / ".venv" / "bin" / "python"
        venv_python.parent.mkdir(parents=True)
        venv_python.write_text("", encoding="utf-8")
        package = repo / "jfox" / "cli.py"
        package.parent.mkdir(parents=True)
        package.write_text("", encoding="utf-8")

        with patch("jfox.cli.__file__", str(package)):
            with patch("jfox.cli.sys.executable", str(venv_python)):
                assert _detect_install_method() == "dev"

    def test_uv_sync_venv_with_wrong_project_name_is_not_dev(self, tmp_path):
        """.venv 目录存在但 project.name 不是 jfox-cli 时不应误判为 dev"""
        repo = tmp_path / "some-project"
        repo.mkdir()
        (repo / ".git").mkdir()
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "other-project"\nversion = "1.0.0"\n',
            encoding="utf-8",
        )
        venv_python = repo / ".venv" / "bin" / "python"
        venv_python.parent.mkdir(parents=True)
        venv_python.write_text("", encoding="utf-8")
        package = repo / "jfox" / "cli.py"
        package.parent.mkdir(parents=True)
        package.write_text("", encoding="utf-8")

        with patch("jfox.cli.__file__", str(package)):
            with patch("jfox.cli.sys.executable", str(venv_python)):
                # 没有正确的 project.name，应走默认 pip 分支
                assert _detect_install_method() == "pip"

    def test_uv_tool_installation(self, tmp_path):
        """uv tool 路径判定为 uv"""
        uv_tools = tmp_path / "uv" / "tools"
        package = uv_tools / "jfox-cli" / "lib" / "python3.11" / "site-packages" / "jfox" / "cli.py"
        package.parent.mkdir(parents=True)
        package.write_text("", encoding="utf-8")

        with patch("jfox.cli.__file__", str(package)):
            with patch("jfox.cli._get_uv_tool_dir", return_value=uv_tools):
                with patch("jfox.cli._get_pipx_home", return_value=None):
                    assert _detect_install_method() == "uv"

    def test_pipx_installation(self, tmp_path):
        """pipx venv 路径判定为 pipx"""
        pipx_home = tmp_path / "pipx"
        package = (
            pipx_home
            / "venvs"
            / "jfox-cli"
            / "lib"
            / "python3.11"
            / "site-packages"
            / "jfox"
            / "cli.py"
        )
        package.parent.mkdir(parents=True)
        package.write_text("", encoding="utf-8")

        with patch("jfox.cli.__file__", str(package)):
            with patch("jfox.cli._get_uv_tool_dir", return_value=None):
                with patch("jfox.cli._get_pipx_home", return_value=pipx_home):
                    assert _detect_install_method() == "pipx"

    def test_pip_installation_fallback(self, tmp_path):
        """普通 site-packages 路径回退为 pip"""
        site_packages = tmp_path / "site-packages"
        package = site_packages / "jfox" / "cli.py"
        package.parent.mkdir(parents=True)
        package.write_text("", encoding="utf-8")

        with patch("jfox.cli.__file__", str(package)):
            with patch("jfox.cli._get_uv_tool_dir", return_value=None):
                with patch("jfox.cli._get_pipx_home", return_value=None):
                    assert _detect_install_method() == "pip"

    def test_dev_detection_stops_at_site_packages(self, tmp_path):
        """向上遍历时遇到 site-packages 即停止，避免误判 venv"""
        repo = tmp_path / "jfox"
        repo.mkdir()
        (repo / ".git").mkdir()
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "jfox-cli"\n',
            encoding="utf-8",
        )
        venv_site = repo / ".venv" / "lib" / "python3.11" / "site-packages"
        package = venv_site / "jfox" / "cli.py"
        package.parent.mkdir(parents=True)
        package.write_text("", encoding="utf-8")

        with patch("jfox.cli.__file__", str(package)):
            with patch("jfox.cli._get_uv_tool_dir", return_value=None):
                with patch("jfox.cli._get_pipx_home", return_value=None):
                    assert _detect_install_method() == "pip"

    def test_uv_tool_installation_fallback_slice(self, tmp_path):
        """uv 二进制不可用时，通过连续路径切片判定为 uv tool"""
        uv_tools = tmp_path / "uv" / "tools"
        package = uv_tools / "jfox-cli" / "lib" / "python3.11" / "site-packages" / "jfox" / "cli.py"
        package.parent.mkdir(parents=True)
        package.write_text("", encoding="utf-8")

        with patch("jfox.cli.__file__", str(package)):
            with patch("jfox.cli._get_uv_tool_dir", return_value=None):
                with patch("jfox.cli._get_pipx_home", return_value=None):
                    assert _detect_install_method() == "uv"

    def test_pipx_installation_fallback_slice(self, tmp_path):
        """pipx 二进制不可用时，通过连续路径切片判定为 pipx"""
        pipx_home = tmp_path / "pipx"
        package = (
            pipx_home
            / "venvs"
            / "jfox-cli"
            / "lib"
            / "python3.11"
            / "site-packages"
            / "jfox"
            / "cli.py"
        )
        package.parent.mkdir(parents=True)
        package.write_text("", encoding="utf-8")

        with patch("jfox.cli.__file__", str(package)):
            with patch("jfox.cli._get_uv_tool_dir", return_value=None):
                with patch("jfox.cli._get_pipx_home", return_value=None):
                    assert _detect_install_method() == "pipx"

    def test_non_contiguous_uv_path_does_not_match(self, tmp_path):
        """非连续的 uv 路径切片不应误判为 uv tool"""
        package = tmp_path / "uv" / "backup" / "tools" / "old" / "jfox-cli" / "jfox" / "cli.py"
        package.parent.mkdir(parents=True)
        package.write_text("", encoding="utf-8")

        with patch("jfox.cli.__file__", str(package)):
            with patch("jfox.cli._get_uv_tool_dir", return_value=None):
                with patch("jfox.cli._get_pipx_home", return_value=None):
                    assert _detect_install_method() == "pip"

    def test_non_contiguous_pipx_path_does_not_match(self, tmp_path):
        """非连续的 pipx 路径切片不应误判为 pipx"""
        package = tmp_path / "pipx" / "backup" / "venvs" / "old" / "jfox-cli" / "jfox" / "cli.py"
        package.parent.mkdir(parents=True)
        package.write_text("", encoding="utf-8")

        with patch("jfox.cli.__file__", str(package)):
            with patch("jfox.cli._get_uv_tool_dir", return_value=None):
                with patch("jfox.cli._get_pipx_home", return_value=None):
                    assert _detect_install_method() == "pip"


class TestIsUvToolInstallation:
    """_is_uv_tool_installation 测试"""

    def test_strict_uv_path_match(self, tmp_path):
        """主路径命中 uv tool 目录"""
        uv_tools = tmp_path / "uv" / "tools"
        package = uv_tools / "jfox-cli" / "lib" / "python3.11" / "site-packages" / "jfox" / "cli.py"
        package.parent.mkdir(parents=True)

        with patch("jfox.cli._get_uv_tool_dir", return_value=uv_tools):
            assert _is_uv_tool_installation(package) is True

    def test_fallback_slice_match(self, tmp_path):
        """主路径失败但连续切片命中"""
        package = (
            tmp_path
            / "uv"
            / "tools"
            / "jfox-cli"
            / "lib"
            / "python3.11"
            / "site-packages"
            / "jfox"
            / "cli.py"
        )
        package.parent.mkdir(parents=True)

        with patch("jfox.cli._get_uv_tool_dir", return_value=None):
            assert _is_uv_tool_installation(package) is True


class TestIsPipxInstallation:
    """_is_pipx_installation 测试"""

    def test_strict_pipx_path_match(self, tmp_path):
        """主路径命中 pipx venv 目录"""
        pipx_home = tmp_path / "pipx"
        package = (
            pipx_home
            / "venvs"
            / "jfox-cli"
            / "lib"
            / "python3.11"
            / "site-packages"
            / "jfox"
            / "cli.py"
        )
        package.parent.mkdir(parents=True)

        with patch("jfox.cli._get_pipx_home", return_value=pipx_home):
            assert _is_pipx_installation(package) is True

    def test_fallback_slice_match(self, tmp_path):
        """主路径失败但连续切片命中"""
        package = (
            tmp_path
            / "pipx"
            / "venvs"
            / "jfox-cli"
            / "lib"
            / "python3.11"
            / "site-packages"
            / "jfox"
            / "cli.py"
        )
        package.parent.mkdir(parents=True)

        with patch("jfox.cli._get_pipx_home", return_value=None):
            assert _is_pipx_installation(package) is True


class TestPathHasContiguousParts:
    """_path_has_contiguous_parts 辅助函数测试"""

    def test_matches_contiguous_sequence(self, tmp_path):
        """完全匹配连续切片"""
        path = tmp_path / "a" / "b" / "c" / "d"
        path.mkdir(parents=True)
        assert _path_has_contiguous_parts(path, ("a", "b", "c")) is True

    def test_rejects_non_contiguous_sequence(self, tmp_path):
        """非连续切片不匹配"""
        path = tmp_path / "a" / "x" / "b" / "c"
        path.mkdir(parents=True)
        assert _path_has_contiguous_parts(path, ("a", "b", "c")) is False

    def test_rejects_longer_sequence_than_path(self, tmp_path):
        """切片长度超过路径部分数时不匹配"""
        path = tmp_path / "a"
        path.mkdir()
        assert _path_has_contiguous_parts(path, ("a", "b", "c")) is False

    def test_matches_case_insensitive(self, tmp_path):
        """大小写不一致时仍能命中"""
        path = tmp_path / "UV" / "Tools" / "JFOX-CLI"
        path.mkdir(parents=True)
        assert _path_has_contiguous_parts(path, ("uv", "tools", "jfox-cli")) is True


class TestUpdateImpl:
    """_update_impl 行为测试"""

    def test_dev_mode_returns_instruction(self):
        """dev 模式不执行升级命令，返回提示"""
        with patch("jfox.cli._detect_install_method", return_value="dev"):
            with patch("jfox.__version__", "1.0.0"):
                result = _update_impl()
                assert result["success"] is True
                assert result["method"] == "dev"
                assert "git pull" in result["message"]

    def test_uv_upgrade_success(self):
        """uv 模式下调用正确命令并返回版本对比"""
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch(
                    "jfox.cli._run_upgrade",
                    return_value={"stdout": "Upgraded", "stderr": ""},
                ):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = _update_impl()
                        assert result["success"] is True
                        assert result["method"] == "uv"
                        assert result["command"] == "uv tool upgrade jfox-cli"
                        assert result["previous_version"] == "1.0.0"
                        assert result["current_version"] == "1.1.0"

    def test_pipx_upgrade_success(self):
        """pipx 模式下调用正确命令"""
        with patch("jfox.cli._detect_install_method", return_value="pipx"):
            with patch("jfox.__version__", "1.0.0"):
                with patch(
                    "jfox.cli._run_upgrade",
                    return_value={"stdout": "Upgraded", "stderr": ""},
                ):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = _update_impl()
                        assert result["command"] == "pipx upgrade jfox-cli"

    def test_pip_upgrade_success(self):
        """pip 模式下调用正确命令"""
        with patch("jfox.cli._detect_install_method", return_value="pip"):
            with patch("jfox.__version__", "1.0.0"):
                with patch(
                    "jfox.cli._run_upgrade",
                    return_value={"stdout": "Upgraded", "stderr": ""},
                ):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = _update_impl()
                        assert "pip install --upgrade jfox-cli" in result["command"]

    def test_pip_upgrade_in_user_site_adds_user_flag(self, tmp_path):
        """pip 用户级安装时追加 --user"""
        user_site = tmp_path / "user-site"
        user_site.mkdir(parents=True)
        package = user_site / "jfox" / "cli.py"
        package.parent.mkdir(parents=True)
        package.write_text("", encoding="utf-8")

        with patch("jfox.cli._detect_install_method", return_value="pip"):
            with patch("jfox.__version__", "1.0.0"):
                with patch(
                    "jfox.cli._run_upgrade",
                    return_value={"stdout": "Upgraded", "stderr": ""},
                ):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        with patch(
                            "jfox.cli.site.getusersitepackages", return_value=str(user_site)
                        ):
                            with patch("jfox.cli.__file__", str(package)):
                                result = _update_impl()
                                assert "--user" in result["command"]

    def test_upgrade_failure_returns_manual_command(self):
        """升级失败时返回统一 schema：output/stderr/error 均存在"""
        error = subprocess.CalledProcessError(1, ["uv", "tool", "upgrade", "jfox-cli"])
        error.stderr = "network error"

        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch("jfox.cli._run_upgrade", side_effect=error):
                    result = _update_impl()
                    assert result["success"] is False
                    assert "network error" in result["stderr"]
                    assert "network error" in result["error"]
                    assert "uv tool upgrade jfox-cli" in result["message"]

    def test_upgrade_timeout_returns_failure(self):
        """升级超时时返回统一 schema"""
        error = subprocess.TimeoutExpired(["uv", "tool", "upgrade", "jfox-cli"], timeout=300)

        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch("jfox.cli._run_upgrade", side_effect=error):
                    result = _update_impl()
                    assert result["success"] is False
                    assert "stderr" in result
                    assert "error" in result
                    assert "uv tool upgrade jfox-cli" in result["message"]

    def test_success_separates_stdout_and_stderr(self):
        """成功路径保持统一 schema：output/stderr/error 均存在，error 为空"""
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch(
                    "jfox.cli._run_upgrade",
                    return_value={"stdout": "stdout msg", "stderr": "stderr msg"},
                ):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = _update_impl()
                        assert result["success"] is True
                        assert result["output"] == "stdout msg"
                        assert result["stderr"] == "stderr msg"
                        assert result["error"] == ""

    def test_upgrade_already_latest_by_version(self):
        """升级前后版本一致时应标记 already_latest，不依赖工具输出文案"""
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.1.0"):
                with patch(
                    "jfox.cli._run_upgrade",
                    return_value={"stdout": "Nothing to upgrade", "stderr": ""},
                ):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = _update_impl()
                        assert result["success"] is True
                        assert result["already_latest"] is True
                        assert result["previous_version"] == "1.1.0"
                        assert result["current_version"] == "1.1.0"

    def test_pip_upgrade_already_latest_by_version(self):
        """pip 方式升级前后版本一致时也应正确标记 already_latest"""
        with patch("jfox.cli._detect_install_method", return_value="pip"):
            with patch("jfox.__version__", "1.1.0"):
                with patch(
                    "jfox.cli._run_upgrade",
                    return_value={"stdout": "Requirement already satisfied", "stderr": ""},
                ):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = _update_impl()
                        assert result["success"] is True
                        assert result["already_latest"] is True

    def test_pipx_upgrade_already_latest_by_version(self):
        """pipx 方式升级前后版本一致时也应正确标记 already_latest"""
        with patch("jfox.cli._detect_install_method", return_value="pipx"):
            with patch("jfox.__version__", "1.1.0"):
                with patch(
                    "jfox.cli._run_upgrade",
                    return_value={"stdout": "already up-to-date", "stderr": ""},
                ):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = _update_impl()
                        assert result["success"] is True
                        assert result["already_latest"] is True


class TestRunUpgrade:
    """_run_upgrade 辅助函数测试"""

    def test_returns_stdout_and_stderr_separately(self):
        """分别返回 stdout 与 stderr，不合并"""
        mock_result = type(
            "obj",
            (object,),
            {"stdout": "standard output\n", "stderr": "standard error\n"},
        )()
        with patch("jfox.cli.subprocess.run", return_value=mock_result) as mock_run:
            result = _run_upgrade(["uv", "tool", "upgrade", "jfox-cli"])
            assert result["stdout"] == "standard output"
            assert result["stderr"] == "standard error"
            mock_run.assert_called_once()

    def test_uses_devnull_stdin(self):
        """子进程 stdin 应指向 DEVNULL，避免等待交互输入而挂住"""
        mock_result = type(
            "obj",
            (object,),
            {"stdout": "Upgraded\n", "stderr": ""},
        )()
        with patch("jfox.cli.subprocess.run", return_value=mock_result) as mock_run:
            _run_upgrade(["uv", "tool", "upgrade", "jfox-cli"])
            mock_run.assert_called_once()
            assert mock_run.call_args.kwargs["stdin"] == subprocess.DEVNULL


class TestUpdateCommand:
    """jfox update CLI 命令测试"""

    def test_dev_mode_shows_instruction(self):
        """dev 模式在 table 输出中显示提示"""
        with patch("jfox.cli._detect_install_method", return_value="dev"):
            with patch("jfox.__version__", "1.0.0"):
                result = runner.invoke(app, ["update"])
                assert result.exit_code == 0
                assert "开发模式" in result.output
                assert "git pull" in result.output

    def test_table_output_success(self):
        """table 输出显示版本对比"""
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch(
                    "jfox.cli._run_upgrade",
                    return_value={"stdout": "Upgraded", "stderr": ""},
                ):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = runner.invoke(app, ["update"])
                        assert result.exit_code == 0
                        assert "uv" in result.output
                        assert "1.0.0 → 1.1.0" in _strip_ansi(result.output)

    def test_table_output_streams_lines_with_prefix_and_no_replay(self):
        """table 模式走流式：『执行:』在流式行之前且只出现一次；行带前缀；不回放；markup 不解析（A8）"""

        def fake_run_upgrade(command, *, stream=None, emit=None, heartbeat=None, **kwargs):
            emit("Upgraded")
            emit("warning: old metadata")
            emit("[red]not-a-tag[/red]")
            return {"stdout": "Upgraded", "stderr": ""}

        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch("jfox.cli._run_upgrade", side_effect=fake_run_upgrade):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = runner.invoke(app, ["update"])
                        assert result.exit_code == 0
                        out = _strip_ansi(result.output)
                        exec_line = "执行: uv tool upgrade jfox-cli"
                        assert out.count(exec_line) == 1
                        assert out.index(exec_line) < out.index(f"{_UPGRADE_STREAM_PREFIX}Upgraded")
                        assert out.count("Upgraded") == 1
                        assert f"{_UPGRADE_STREAM_PREFIX}warning: old metadata" in out
                        assert "1.0.0 → 1.1.0" in out
                        # markup=False：方括号标签原样出现在原始输出里，没被 Rich 吃掉
                        assert "[red]not-a-tag[/red]" in result.output

    def test_table_output_already_latest(self):
        """已是最新版本时 table 输出显示当前版本，而非升级完成"""
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.1.0"):
                with patch(
                    "jfox.cli._run_upgrade",
                    return_value={"stdout": "up-to-date", "stderr": ""},
                ):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = runner.invoke(app, ["update"])
                        assert result.exit_code == 0
                        assert "当前已是最新版本" in result.output
                        assert "1.1.0" in _strip_ansi(result.output)
                        assert "→" not in result.output

    def test_table_output_shows_upgrading_status(self):
        """升级前显示正在升级的提示，避免用户误以为命令挂住"""
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch(
                    "jfox.cli._run_upgrade",
                    return_value={"stdout": "Upgraded", "stderr": ""},
                ):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = runner.invoke(app, ["update"])
                        assert result.exit_code == 0
                        assert "正在升级" in _strip_ansi(result.output)

    def test_table_output_failure(self):
        """升级失败时 table 输出显示错误和手动命令"""
        error = subprocess.CalledProcessError(1, ["uv", "tool", "upgrade", "jfox-cli"])
        error.stderr = "network error"

        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch("jfox.cli._run_upgrade", side_effect=error):
                    result = runner.invoke(app, ["update"])
                    assert result.exit_code == 1
                    assert "升级失败" in result.output
                    assert "network error" in result.output
                    assert "uv tool upgrade jfox-cli" in result.output

    def test_table_output_unknown_version_does_not_claim_upgraded(self):
        """探测版本为 unknown 时不应虚报「升级完成」，应提示手动复核"""
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.16.1"):
                with patch(
                    "jfox.cli._run_upgrade",
                    return_value={"stdout": "Upgraded", "stderr": ""},
                ):
                    with patch("jfox.cli._get_installed_version", return_value="unknown"):
                        result = runner.invoke(app, ["update"])
                        assert result.exit_code == 0
                        out = _strip_ansi(result.output)
                        assert "升级完成" not in out
                        assert "无法确认升级后版本" in out
                        assert "1.16.1" in out

    def test_json_output_already_latest(self):
        """已是最新版本时 --json 输出包含 already_latest"""
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.1.0"):
                with patch(
                    "jfox.cli._run_upgrade",
                    return_value={"stdout": "up-to-date", "stderr": ""},
                ):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = runner.invoke(app, ["update", "--json"])
                        assert result.exit_code == 0
                        data = json.loads(result.output)
                        assert data["success"] is True
                        assert data["already_latest"] is True
                        assert data["previous_version"] == "1.1.0"
                        assert data["current_version"] == "1.1.0"

    def test_json_output_success(self):
        """--json 输出合法 JSON 且 schema 统一"""
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch(
                    "jfox.cli._run_upgrade",
                    return_value={"stdout": "Upgraded", "stderr": ""},
                ):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = runner.invoke(app, ["update", "--json"])
                        assert result.exit_code == 0
                        data = json.loads(result.output)
                        assert data["success"] is True
                        assert data["method"] == "uv"
                        assert data["previous_version"] == "1.0.0"
                        assert data["current_version"] == "1.1.0"
                        assert "stderr" in data
                        assert data["error"] == ""

    def test_json_output_failure(self):
        """失败时 --json 输出 success=false"""
        error = subprocess.CalledProcessError(1, ["uv", "tool", "upgrade", "jfox-cli"])
        error.stderr = "network error"

        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch("jfox.cli._run_upgrade", side_effect=error):
                    result = runner.invoke(app, ["update", "--json"])
                    assert result.exit_code == 1
                    data = json.loads(result.output)
                    assert data["success"] is False
                    assert "network error" in data["error"]

    def test_invalid_format_exits_with_error(self):
        """--format 传入非法值时返回非零退出码"""
        result = runner.invoke(app, ["update", "--format", "josn"])
        assert result.exit_code == 2
        assert "table" in result.output or "json" in result.output


class TestGetInstalledVersion:
    """_get_installed_version 与纯函数辅助测试"""

    def test_build_version_probe_env_strips_pythonpath_and_sets_safepath(self):
        """剔除各种大小写 PYTHONPATH 并设置 PYTHONSAFEPATH=1，不修改原字典"""
        original = {"PATH": "/usr/bin", "PYTHONPATH": "/repo", "PythonPath": "/repo2"}
        probe = _build_version_probe_env(original)
        assert "PYTHONPATH" not in probe
        assert "PythonPath" not in probe
        assert probe["PYTHONSAFEPATH"] == "1"
        assert probe["PATH"] == "/usr/bin"
        # 不修改调用方传入字典
        assert original["PYTHONPATH"] == "/repo"

    def test_parse_installed_version_output_handles_normal_warnings_and_empty(self):
        """正常输出、带前置警告行与空/异常输出均正确解析"""
        assert _parse_installed_version_output("jfox 1.20.0\n") == "1.20.0"
        assert _parse_installed_version_output("UserWarning: something\njfox 1.20.0\n") == "1.20.0"
        assert _parse_installed_version_output("") is None
        assert _parse_installed_version_output("   \n") is None
        assert _parse_installed_version_output("unexpected output\n") is None

    def test_prefers_sys_executable_module_in_isolated_cwd(self, tmp_path, monkeypatch):
        """优先使用 sys.executable -m jfox --version，且传入中立 cwd、净化 env 与 DEVNULL"""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PYTHONPATH", str(tmp_path))
        with patch("jfox.cli.sys.executable", "/usr/bin/python3"):
            with patch("jfox.cli.shutil.which", return_value="/usr/local/bin/jfox"):
                with patch("jfox.cli.subprocess.run") as mock_run:
                    mock_run.return_value.stdout = "jfox 1.1.0\n"
                    version = _get_installed_version()
                    assert version == "1.1.0"
                    mock_run.assert_called_once()
                    assert mock_run.call_args[0][0] == [
                        "/usr/bin/python3",
                        "-m",
                        "jfox",
                        "--version",
                    ]
                    kwargs = mock_run.call_args.kwargs
                    assert kwargs["cwd"] != str(tmp_path)
                    assert kwargs["stdin"] == subprocess.DEVNULL
                    assert "PYTHONPATH" not in kwargs["env"]
                    assert kwargs["env"]["PYTHONSAFEPATH"] == "1"

    def test_falls_back_to_path_jfox(self):
        """sys.executable 方式失败时回退到 PATH 中的 jfox"""
        with patch("jfox.cli.sys.executable", "/usr/bin/python3"):
            with patch("jfox.cli.shutil.which", return_value="/usr/local/bin/jfox"):
                with patch("jfox.cli.subprocess.run") as mock_run:
                    mock_run.side_effect = [
                        subprocess.CalledProcessError(1, ["python3", "-m", "jfox"]),
                        type("obj", (object,), {"stdout": "jfox 1.2.0\n"})(),
                    ]
                    version = _get_installed_version()
                    assert version == "1.2.0"
                    assert mock_run.call_count == 2

    def test_empty_stdout_falls_back_to_next_candidate(self):
        """首个候选返回空输出时不返回空串，继续回退到下一个候选"""
        with patch("jfox.cli.sys.executable", "/usr/bin/python3"):
            with patch("jfox.cli.shutil.which", return_value="/usr/local/bin/jfox"):
                with patch("jfox.cli.subprocess.run") as mock_run:
                    mock_run.side_effect = [
                        type("obj", (object,), {"stdout": "   \n"})(),
                        type("obj", (object,), {"stdout": "jfox 1.3.0\n"})(),
                    ]
                    assert _get_installed_version() == "1.3.0"
                    assert mock_run.call_count == 2

    def test_tempdir_oserror_falls_back_to_executable_parent(self):
        """TemporaryDirectory 抛出 OSError 时回退到解释器目录而不崩溃"""
        with patch("jfox.cli.sys.executable", "/opt/venv/bin/python3"):
            with patch("jfox.cli.tempfile.TemporaryDirectory", side_effect=OSError("read-only")):
                with patch("jfox.cli.subprocess.run") as mock_run:
                    mock_run.return_value.stdout = "jfox 1.4.0\n"
                    assert _get_installed_version() == "1.4.0"
                    assert mock_run.call_args.kwargs["cwd"].endswith("bin")

    def test_returns_unknown_when_all_fail(self):
        """所有方式均失败时返回 unknown"""
        with patch("jfox.cli.sys.executable", "/usr/bin/python3"):
            with patch("jfox.cli.shutil.which", return_value=None):
                with patch(
                    "jfox.cli.subprocess.run",
                    side_effect=subprocess.CalledProcessError(1, ["python3"]),
                ):
                    assert _get_installed_version() == "unknown"

    def test_real_subprocess_resists_cwd_shadowing_and_pythonpath(self, tmp_path, monkeypatch):
        """真实子进程回归：cwd 含假 jfox(9.9.9) 且 PYTHONPATH 指向该目录时仍读到真实安装版"""
        import sys as _sys

        import jfox

        fake_repo = tmp_path / "fake-jfox-repo"
        fake_pkg = fake_repo / "jfox"
        fake_pkg.mkdir(parents=True)
        (fake_pkg / "__init__.py").write_text('__version__ = "9.9.9"\n', encoding="utf-8")
        (fake_pkg / "__main__.py").write_text('print("jfox 9.9.9")\n', encoding="utf-8")

        # 先验证未隔离时确实会被假包遮蔽（确保测试有效复现 #555）
        unisolated = subprocess.run(
            [_sys.executable, "-m", "jfox", "--version"],
            cwd=str(fake_repo),
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        assert unisolated.stdout.strip() == "jfox 9.9.9"

        monkeypatch.chdir(fake_repo)
        monkeypatch.setenv("PYTHONPATH", str(fake_repo))

        detected = _get_installed_version()
        assert detected != "9.9.9"
        assert detected == jfox.__version__


class TestStreamingUpgrade:
    """update 流式输出的纯函数与 pump 测试（不启动真实子进程）"""

    # --- A1: \n / \r 切行与残片携带 ---

    def test_split_output_lines_mixed_cr_and_lf(self):
        assert _split_output_lines("a\rb\n") == (["a", "b"], "")
        assert _split_output_lines("a\nb") == (["a"], "b")
        assert _split_output_lines("ab") == ([], "ab")
        assert _split_output_lines("") == ([], "")

    def test_split_output_lines_crlf(self):
        """Windows 风格 \\r\\n 行尾只产生一行，不产生空行"""
        assert _split_output_lines("a\r\nb\r\n") == (["a", "b"], "")
        assert _split_output_lines("a\r") == (["a"], "")

    def test_split_output_lines_drops_blank_lines_keeps_leading_space(self):
        """空行丢弃；uv 的『 + pkg==ver』前导空格有语义，保留"""
        assert _split_output_lines("\n\n + six==1.0\n\n") == ([" + six==1.0"], "")

    # --- A2: 心跳文案 ---

    def test_format_heartbeat_rounds_down(self):
        assert _format_heartbeat(45.4) == "│  …仍在进行（已 45s）"
        assert _format_heartbeat(0) == "│  …仍在进行（已 0s）"

    # --- A3: 失败摘要取最后一个非空行 ---

    def test_error_summary_from_output(self):
        assert _error_summary_from_output("Resolved 1\nerror: x\n", "boom") == "error: x"
        assert _error_summary_from_output("a\nb", "boom") == "b"
        assert _error_summary_from_output("\n  \n", "boom") == "boom"
        assert _error_summary_from_output("", "") == ""

    # --- A4: 命令展示串 ---

    def test_format_upgrade_command_posix(self):
        with patch("jfox.cli.sys.platform", "linux"):
            assert _format_upgrade_command(["uv", "tool", "upgrade", "jfox-cli"]) == (
                "uv tool upgrade jfox-cli"
            )
            assert _format_upgrade_command(["a b"]) == "'a b'"

    def test_format_upgrade_command_windows(self):
        with patch("jfox.cli.sys.platform", "win32"):
            assert _format_upgrade_command(["a b", "c"]) == '"a b" c'

    # --- A7: 心跳触发条件 ---

    def test_pump_heartbeat_only_after_idle_interval(self):
        """空闲 ≥ idle_interval 才打心跳，且打印后重新计时"""
        source = _ScriptedSource([_EMPTY] * 5 + [_UPGRADE_SENTINEL])
        proc = _FakeProc()
        beats = []
        emitted = []
        out = _pump_upgrade_output(
            source,
            proc,
            command=["uv"],
            emit=emitted.append,
            heartbeat=lambda elapsed: beats.append(elapsed),
            idle_interval=10.0,
            poll_interval=0.5,
            timeout=300.0,
            start=0.0,
            clock=_clock(0, 9, 10, 15, 20, 20, 20),
        )
        assert out == ""
        assert beats == [10.0, 20.0]
        assert emitted == []
        assert proc.killed == 0
        assert proc.wait_timeouts == [280.0]

    def test_pump_no_heartbeat_without_callback(self):
        source = _ScriptedSource([_EMPTY] * 3 + [_UPGRADE_SENTINEL])
        proc = _FakeProc()
        out = _pump_upgrade_output(
            source,
            proc,
            command=["uv"],
            emit=lambda _l: None,
            heartbeat=None,
            idle_interval=10.0,
            poll_interval=0.5,
            timeout=300.0,
            start=0.0,
            clock=_clock(0, 11, 22, 33, 33),
        )
        assert out == ""
        assert proc.killed == 0

    def test_pump_heartbeat_reset_after_output(self):
        """有新输出时重新计时：5s 一行输出后，15s 处才第一次心跳"""
        source = _ScriptedSource(["hello\n", _EMPTY, _EMPTY, _UPGRADE_SENTINEL])
        beats = []
        _pump_upgrade_output(
            source,
            _FakeProc(),
            command=["uv"],
            emit=lambda _l: None,
            heartbeat=beats.append,
            idle_interval=10.0,
            poll_interval=0.5,
            timeout=300.0,
            start=0.0,
            clock=_clock(5, 14, 15, 15, 15),
        )
        assert beats == [15.0]

    # --- A11: 超时止损 ---

    def test_pump_timeout_kills_proc(self):
        """timeout=0：第一轮即超时，kill 一次并抛 TimeoutExpired"""
        source = _ScriptedSource([_EMPTY])
        proc = _FakeProc()
        with pytest.raises(subprocess.TimeoutExpired) as excinfo:
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=lambda _l: None,
                heartbeat=None,
                idle_interval=10.0,
                poll_interval=0.0,
                timeout=0.0,
                start=0.0,
                clock=_clock(0),
            )
        assert excinfo.value.timeout == 0.0
        assert excinfo.value.output == ""
        assert proc.killed == 1

    def test_pump_timeout_keeps_partial_output(self):
        source = _ScriptedSource(["partial out\n"])
        proc = _FakeProc()
        emitted = []
        with pytest.raises(subprocess.TimeoutExpired) as excinfo:
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=emitted.append,
                heartbeat=None,
                idle_interval=10.0,
                poll_interval=0.5,
                timeout=5.0,
                start=0.0,
                clock=_clock(0, 6),
            )
        assert emitted == ["partial out"]
        assert excinfo.value.output == "partial out\n"
        assert proc.killed == 1

    def test_pump_continuous_output_extends_idle_timeout(self):
        """子进程持续有输出时不断顺延空闲超时，不因累计时长超过 timeout 被强杀（#663）"""
        source = _ScriptedSource(["a\n", "b\n", "c\n", _UPGRADE_SENTINEL])
        proc = _FakeProc()
        emitted = []
        out = _pump_upgrade_output(
            source,
            proc,
            command=["uv"],
            emit=emitted.append,
            heartbeat=None,
            idle_interval=10.0,
            poll_interval=0.5,
            timeout=5.0,
            start=0.0,
            clock=_clock(0, 3, 6, 9, 9),
        )
        assert out == "a\nb\nc\n"
        assert emitted == ["a", "b", "c"]
        assert proc.killed == 0

    def test_pump_heartbeat_does_not_reset_idle_timeout(self):
        """静默期间反复打心跳不能重置空闲超时计时，满 timeout 仍须止损（#663）"""
        source = _ScriptedSource([_EMPTY, _EMPTY, _EMPTY, _EMPTY])
        proc = _FakeProc()
        beats = []
        with pytest.raises(subprocess.TimeoutExpired) as excinfo:
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=lambda _l: None,
                heartbeat=beats.append,
                idle_interval=10.0,
                poll_interval=0.5,
                timeout=25.0,
                start=0.0,
                clock=_clock(0, 10, 20, 25),
            )
        assert beats == [10.0, 20.0]
        assert excinfo.value.timeout == 25.0
        assert proc.killed == 1

    def test_pump_max_timeout_caps_even_continuous_output(self):
        """达到 max_timeout 硬总上限时，即使持续输出也强制止损（#663）"""
        source = _ScriptedSource(["a\n", "b\n", "c\n"])
        proc = _FakeProc()
        with pytest.raises(subprocess.TimeoutExpired) as excinfo:
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=lambda _l: None,
                heartbeat=None,
                idle_interval=10.0,
                poll_interval=0.5,
                timeout=5.0,
                max_timeout=5.0,
                start=0.0,
                clock=_clock(0, 3, 5, 6),
            )
        assert excinfo.value.timeout == 5.0
        assert proc.killed == 1

    # --- A16: reader 提前哨兵、子进程仍存活 ---

    def test_pump_early_sentinel_waits_with_deadline_then_kills(self):
        """哨兵先到、子进程还活着：用剩余 deadline 等它，等不到就 kill（A16）"""
        source = _ScriptedSource([_UPGRADE_SENTINEL])
        proc = _FakeProc(wait_times_out_before_kill=True)
        with pytest.raises(subprocess.TimeoutExpired) as excinfo:
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=lambda _l: None,
                heartbeat=None,
                idle_interval=10.0,
                poll_interval=0.5,
                timeout=10.0,
                start=0.0,
                clock=_clock(0, 0),
            )
        assert excinfo.value.output == ""
        assert proc.killed == 1
        assert proc.wait_timeouts == [10.0, None]

    # --- A12: 异常路径不留孤儿 ---

    def test_pump_kills_proc_when_emit_raises(self):
        source = _ScriptedSource(["boom\n"])
        proc = _FakeProc()

        def _explode(_line):
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=_explode,
                heartbeat=None,
                idle_interval=10.0,
                poll_interval=0.5,
                timeout=300.0,
                start=0.0,
                clock=_clock(0),
            )
        assert proc.killed == 1

    def test_pump_kills_proc_when_heartbeat_raises(self):
        """心跳回调抛异常（Ctrl+C 落在心跳打印上）：子进程被 kill（Review Focus 5）"""
        source = _ScriptedSource([_EMPTY])
        proc = _FakeProc()

        def _explode(_elapsed):
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=lambda _l: None,
                heartbeat=_explode,
                idle_interval=0.0,
                poll_interval=0.5,
                timeout=300.0,
                start=0.0,
                clock=_clock(0),
            )
        assert proc.killed == 1

    # --- 非零退出码（A6 的 pump 层）与残片 flush（Review Focus 2）---

    def test_pump_raises_called_process_error_on_nonzero(self):
        source = _ScriptedSource(["Resolved 1\nerror: boom\n", _UPGRADE_SENTINEL])
        proc = _FakeProc()
        proc.wait = lambda timeout=None: 2  # noqa: E731 — 非零退出码
        emitted = []
        with pytest.raises(subprocess.CalledProcessError) as excinfo:
            _pump_upgrade_output(
                source,
                proc,
                command=["uv"],
                emit=emitted.append,
                heartbeat=None,
                idle_interval=10.0,
                poll_interval=0.5,
                timeout=300.0,
                start=0.0,
                clock=_clock(0, 0, 0),
            )
        assert excinfo.value.returncode == 2
        assert excinfo.value.output == "Resolved 1\nerror: boom\n"
        assert excinfo.value.stderr == "Resolved 1\nerror: boom\n"
        assert emitted == ["Resolved 1", "error: boom"]
        assert proc.killed == 0

    def test_pump_flushes_carry_after_sentinel(self):
        """最后一行没有换行就结束：残片在哨兵后 flush 一次，不丢也不重复"""
        source = _ScriptedSource(["par", "tial", _UPGRADE_SENTINEL])
        emitted = []
        out = _pump_upgrade_output(
            source,
            _FakeProc(),
            command=["uv"],
            emit=emitted.append,
            heartbeat=None,
            idle_interval=10.0,
            poll_interval=0.5,
            timeout=300.0,
            start=0.0,
            clock=_clock(0, 0, 0, 0),
        )
        assert emitted == ["partial"]
        assert out == "partial"

    # --- A5: 流式路径按序即时 emit ---

    def test_stream_emits_lines_in_order_before_return(self):
        order = []
        fake = _FakePopen(b"Resolved 1\nInstalled 1\n")
        with patch("jfox.cli.subprocess.Popen", return_value=fake) as mock_popen:
            result = _run_upgrade(
                ["uv", "tool", "upgrade", "jfox-cli"],
                stream=True,
                emit=lambda line: order.append(("emit", line)),
            )
        order.append(("return", None))
        kwargs = mock_popen.call_args.kwargs
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stdout"] == subprocess.PIPE
        assert kwargs["stderr"] == subprocess.STDOUT
        assert "text" not in kwargs  # 二进制管道，解码由 reader 线程的增量解码器负责
        assert order == [("emit", "Resolved 1"), ("emit", "Installed 1"), ("return", None)]
        assert result == {"stdout": "Resolved 1\nInstalled 1\n", "stderr": ""}
        assert fake.killed == 0

    def test_stream_without_emit_silently_accumulates(self):
        """emit=None 时静默累积，不丢内容"""
        fake = _FakePopen(b"quiet\n")
        with patch("jfox.cli.subprocess.Popen", return_value=fake):
            result = _run_upgrade(["uv"], stream=True)
        assert result == {"stdout": "quiet\n", "stderr": ""}

    # --- A6: 非零退出码 ---

    def test_stream_nonzero_exit_raises_with_output(self):
        fake = _FakePopen(b"Resolved 1\nerror: boom\n", returncode=2)
        emitted = []
        with patch("jfox.cli.subprocess.Popen", return_value=fake):
            with pytest.raises(subprocess.CalledProcessError) as excinfo:
                _run_upgrade(["uv"], stream=True, emit=emitted.append)
        assert excinfo.value.returncode == 2
        assert excinfo.value.output == "Resolved 1\nerror: boom\n"
        assert excinfo.value.stderr == "Resolved 1\nerror: boom\n"
        assert excinfo.value.cmd == ["uv"]
        assert emitted == ["Resolved 1", "error: boom"]
        assert fake.killed == 0  # 正常退出路径不 kill

    # --- A15: 跨 chunk 边界的多字节字符不被切碎 ---

    def test_stream_multibyte_across_chunks_stays_intact(self):
        """每个 UTF-8 字符 3 字节、read1 每次只给 2 字节：增量解码器保证不切碎"""
        raw = _ChunkedRawIO("中文输出\n".encode("utf-8"), chunk_size=2)
        fake = _FakePopen(b"", raw=raw)
        emitted = []
        with patch("jfox.cli.subprocess.Popen", return_value=fake):
            result = _run_upgrade(["uv"], stream=True, emit=emitted.append)
        assert emitted == ["中文输出"]
        assert result["stdout"] == "中文输出\n"
        assert "\ufffd" not in result["stdout"]

    # --- Review Focus 4: 非 UTF-8 字节不抛异常 ---

    def test_stream_replaces_invalid_bytes(self):
        fake = _FakePopen(b"\xff\xfebad bytes\nok\n")
        emitted = []
        with patch("jfox.cli.subprocess.Popen", return_value=fake):
            result = _run_upgrade(["uv"], stream=True, emit=emitted.append)
        assert emitted[0] == "\ufffd\ufffdbad bytes"
        assert emitted[1] == "ok"
        assert result["stdout"] == "\ufffd\ufffdbad bytes\nok\n"

    # --- 回归：非流式路径不受影响 ---

    def test_non_stream_path_unchanged(self):
        """stream=False 仍走 subprocess.run(capture_output=True)，stdout / stderr 分离"""
        mock_result = type("obj", (object,), {"stdout": "out\n", "stderr": "err\n"})()
        with patch("jfox.cli.subprocess.run", return_value=mock_result) as mock_run:
            with patch("jfox.cli.subprocess.Popen") as mock_popen:
                result = _run_upgrade(["uv"])
        assert result == {"stdout": "out", "stderr": "err"}
        assert mock_run.call_args.kwargs["capture_output"] is True
        mock_popen.assert_not_called()

    # --- CR #638 round 1: 关闭管道 + 异常路径也 join reader ---

    def test_stream_closes_stdout_on_success(self):
        fake = _FakePopen(b"hi\n")
        with patch("jfox.cli.subprocess.Popen", return_value=fake):
            _run_upgrade(["uv"], stream=True, emit=lambda _l: None)
        assert fake.stdout.closed is True
        assert not _reader_threads_alive()

    def test_stream_closes_stdout_and_joins_reader_on_error(self):
        fake = _FakePopen(b"Resolved 1\nerror: boom\n", returncode=2)
        with patch("jfox.cli.subprocess.Popen", return_value=fake):
            with pytest.raises(subprocess.CalledProcessError):
                _run_upgrade(["uv"], stream=True, emit=lambda _l: None)
        assert fake.stdout.closed is True
        assert not _reader_threads_alive()

    def test_stream_closes_stdout_and_joins_reader_on_timeout(self):
        """超时路径：pump 抛 TimeoutExpired 后 reader 被 join、管道被关闭"""
        fake = _FakePopen(b"partial\n")
        with patch("jfox.cli.subprocess.Popen", return_value=fake):
            with patch(
                "jfox.cli._pump_upgrade_output",
                side_effect=subprocess.TimeoutExpired(["uv"], 0),
            ):
                with pytest.raises(subprocess.TimeoutExpired):
                    _run_upgrade(["uv"], stream=True, emit=lambda _l: None, timeout=0)
        assert fake.stdout.closed is True
        assert not _reader_threads_alive()


class TestStreamingUpgradeIntegration:
    """update 命令接线：流式 / 非流式路径选择与心跳开关（A9 / A10）"""

    def test_json_output_uses_buffered_path(self):
        """--json 走缓冲路径：stream=False，不传 emit / heartbeat（A9）"""
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch(
                    "jfox.cli._run_upgrade", return_value={"stdout": "Upgraded", "stderr": ""}
                ) as mock_run:
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        result = runner.invoke(app, ["update", "--json"])
                        assert result.exit_code == 0
                        assert json.loads(result.output)["success"] is True
                        kwargs = mock_run.call_args.kwargs
                        assert kwargs["stream"] is False
                        assert kwargs["emit"] is None
                        assert kwargs["heartbeat"] is None

    def test_table_output_passes_emit_and_heartbeat_to_run_upgrade(self):
        seen = {}

        def fake_run_upgrade(command, *, stream=None, emit=None, heartbeat=None, **kwargs):
            seen["stream"] = stream
            seen["emit"] = emit
            seen["heartbeat"] = heartbeat
            return {"stdout": "Upgraded", "stderr": ""}

        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch("jfox.cli._run_upgrade", side_effect=fake_run_upgrade):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        runner.invoke(app, ["update"])
                        assert seen["stream"] is True
                        assert callable(seen["emit"])

    def test_heartbeat_only_when_terminal(self):
        """非 TTY（CliRunner / 重定向 / CI）heartbeat=None；TTY 时为可调用（A10）"""
        seen = []

        def fake_run_upgrade(command, *, stream=None, emit=None, heartbeat=None, **kwargs):
            seen.append(heartbeat)
            return {"stdout": "Upgraded", "stderr": ""}

        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch("jfox.cli._run_upgrade", side_effect=fake_run_upgrade):
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        runner.invoke(app, ["update"])
                        with patch.object(
                            Console, "is_terminal", new_callable=PropertyMock, return_value=True
                        ):
                            runner.invoke(app, ["update"])
        assert seen[0] is None
        assert callable(seen[1])

    def test_table_failure_in_stream_mode_prints_summary_once(self):
        """流式失败：error 取合并流最后一行，『执行:』与『请手动执行』各一次，不重复回放"""
        error = subprocess.CalledProcessError(
            1,
            ["uv", "tool", "upgrade", "jfox-cli"],
            output="Resolved 1\nerror: network\n",
            stderr="Resolved 1\nerror: network\n",
        )
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch("jfox.cli._run_upgrade", side_effect=error):
                    result = runner.invoke(app, ["update"])
                    assert result.exit_code == 1
                    out = _strip_ansi(result.output)
                    assert "升级失败: error: network" in out
                    assert out.count("执行: uv tool upgrade jfox-cli") == 2  # 流式前 + 请手动执行
                    assert "Resolved 1" not in out  # 合并流不在收尾回放

    def test_dev_mode_not_streamed(self):
        with patch("jfox.cli._detect_install_method", return_value="dev"):
            with patch("jfox.__version__", "1.0.0"):
                result = runner.invoke(app, ["update"])
                assert result.exit_code == 0
                assert "正在升级" not in result.output
                assert "开发模式" in result.output


class TestUpdateTimeoutAndBytesNormalization:
    """#663: TimeoutExpired bytes 解码归一化、空闲/总超时默认值与 --timeout 选项"""

    def test_coerce_process_text_handles_bytes_invalid_utf8_and_none(self):
        assert _coerce_process_text(None) == ""
        assert _coerce_process_text("plain") == "plain"
        assert _coerce_process_text(b"Downloading torch\n") == "Downloading torch\n"
        assert _coerce_process_text(bytearray(b"ok")) == "ok"
        assert _coerce_process_text(b"\xff\xfeerr\n") == "\ufffd\ufffderr\n"

    def test_error_summary_from_output_accepts_bytes(self):
        """直接传入 TimeoutExpired.stderr (bytes) 时也返回 str 且可 JSON 序列化"""
        raw = b"Downloading torch\nDownloaded nvidia-cublas\n"
        summary = _error_summary_from_output(raw, "fallback")
        assert isinstance(summary, str)
        assert summary == "Downloaded nvidia-cublas"
        assert json.loads(json.dumps({"error": summary}))["error"] == "Downloaded nvidia-cublas"

    def test_update_impl_decodes_bytes_on_timeout_expired(self):
        """_update_impl 捕获携带 bytes 的 TimeoutExpired 时，output/stderr/error 均为 str"""
        err = subprocess.TimeoutExpired(
            ["uv", "tool", "upgrade", "jfox-cli"],
            timeout=300,
            output=b"stdout bytes \xff\n",
            stderr=b"Downloading torch\nDownloaded nvidia-cublas\n",
        )
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.20.0"):
                with patch("jfox.cli._run_upgrade", side_effect=err):
                    result = _update_impl()
                    assert result["success"] is False
                    assert isinstance(result["output"], str)
                    assert isinstance(result["stderr"], str)
                    assert isinstance(result["error"], str)
                    assert result["error"] == "Downloaded nvidia-cublas"
                    assert "b'" not in result["stderr"]
                    # 必须可被 json.dumps 序列化
                    serialized = json.dumps(result, ensure_ascii=False)
                    assert "Downloaded nvidia-cublas" in serialized

    def test_json_cli_timeout_with_bytes_returns_valid_json(self):
        """jfox update --json 超时携带 bytes 时返回合法 JSON，绝不报 bytes not JSON serializable"""
        err = subprocess.TimeoutExpired(
            ["uv", "tool", "upgrade", "jfox-cli"],
            timeout=300,
            output=b"",
            stderr=b"Downloading nvidia-nccl\nerror-line\n",
        )
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.20.0"):
                with patch("jfox.cli._run_upgrade", side_effect=err):
                    result = runner.invoke(app, ["update", "--json"])
                    assert result.exit_code == 1
                    data = json.loads(result.output)
                    assert data["success"] is False
                    assert data["error"] == "error-line"
                    assert "not JSON serializable" not in result.output

    def test_table_cli_timeout_with_bytes_never_prints_bytes_repr(self):
        """table 模式收到 bytes 超时异常时不输出 b'...' repr，保留可读错误与手动命令"""
        err = subprocess.TimeoutExpired(
            ["uv", "tool", "upgrade", "jfox-cli"],
            timeout=300,
            output=b"partial stdout\n",
            stderr=b"Downloading torch (521.8MiB)\n",
        )
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.20.0"):
                with patch("jfox.cli._run_upgrade", side_effect=err):
                    result = runner.invoke(app, ["update"])
                    assert result.exit_code == 1
                    out = _strip_ansi(result.output)
                    assert "b'" not in out
                    assert "Downloading torch (521.8MiB)" in out
                    assert "请手动执行: uv tool upgrade jfox-cli" in out

    def test_real_subprocess_timeout_buffered_path_serializes_cleanly(self):
        """真实子进程回归：缓冲路径超时产生的 bytes stderr 经 _update_impl + --json 完整输出合法 JSON"""
        import sys as _sys

        cmd = [
            _sys.executable,
            "-c",
            "import sys, time; sys.stderr.write('err-line\\n'); sys.stderr.flush(); time.sleep(5)",
        ]
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.20.0"):
                with patch("jfox.cli._build_upgrade_command", return_value=cmd):
                    result = runner.invoke(app, ["update", "--json", "--timeout", "0.2"])
                    assert result.exit_code == 1
                    data = json.loads(result.output)
                    assert data["success"] is False
                    assert isinstance(data["error"], str)
                    assert data["error"] != ""
                    assert "not JSON serializable" not in data["error"]

    def test_run_upgrade_default_timeouts_cover_embed_install(self):
        """默认超时：缓冲模式 1800s，流式模式空闲 300s / 硬总上限 1800s"""
        mock_result = type("obj", (object,), {"stdout": "ok\n", "stderr": ""})()
        with patch("jfox.cli.subprocess.run", return_value=mock_result) as mock_run:
            _run_upgrade(["uv"], stream=False)
        assert mock_run.call_args.kwargs["timeout"] == _UPGRADE_TOTAL_TIMEOUT

        fake = _FakePopen(b"ok\n")
        with patch("jfox.cli.subprocess.Popen", return_value=fake):
            with patch("jfox.cli._pump_upgrade_output", return_value="ok\n") as mock_pump:
                _run_upgrade(["uv"], stream=True)
        assert mock_pump.call_args.kwargs["timeout"] == _UPGRADE_IDLE_TIMEOUT
        assert mock_pump.call_args.kwargs["max_timeout"] == _UPGRADE_TOTAL_TIMEOUT

    def test_cli_timeout_option_forwarded_and_validated(self):
        """--timeout 正数透传给 _run_upgrade；<= 0 或 nan 在 table 返回 2、在 --json 返回 1"""
        with patch("jfox.cli._detect_install_method", return_value="uv"):
            with patch("jfox.__version__", "1.0.0"):
                with patch(
                    "jfox.cli._run_upgrade", return_value={"stdout": "ok", "stderr": ""}
                ) as mock_run:
                    with patch("jfox.cli._get_installed_version", return_value="1.1.0"):
                        res = runner.invoke(app, ["update", "--json", "--timeout", "600"])
                        assert res.exit_code == 0
                        assert mock_run.call_args.kwargs["timeout"] == 600.0

        bad_table = runner.invoke(app, ["update", "--timeout", "0"])
        assert bad_table.exit_code == 2

        bad_json = runner.invoke(app, ["update", "--json", "--timeout", "-10"])
        assert bad_json.exit_code == 1
        data = json.loads(bad_json.output)
        assert data["success"] is False
        assert "--timeout" in data["error"]

        bad_nan = runner.invoke(app, ["update", "--json", "--timeout", "nan"])
        assert bad_nan.exit_code == 1
        data_nan = json.loads(bad_nan.output)
        assert data_nan["success"] is False
