"""#363 status 的 backend 接线：daemon 值优先、三格式同源（A2/A3/A4）。"""

import json
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from jfox.cli import app
from jfox.embedding_backend import reset_backend

runner = CliRunner()

DAEMON = {
    "pid": 19793,
    "host": "127.0.0.1",
    "port": 18700,
    "model": "BAAI/bge-m3",
    "dimension": 1024,
    "device": "cuda",
    "started_at": None,
}


@pytest.fixture
def no_daemon():
    # 进程内 get_backend() 单例可能被前序用例加载过模型（顺序性）：重置以还原未加载态
    reset_backend()
    with (
        patch("jfox.daemon.process.get_daemon_status", return_value=None),
        patch("jfox.daemon.process.is_daemon_running", return_value=False),
    ):
        yield


@pytest.fixture
def running_daemon():
    with (
        patch("jfox.daemon.process.get_daemon_status", return_value=DAEMON),
        patch("jfox.daemon.process.is_daemon_running", return_value=True),
    ):
        yield


def _reset_global_config_cache():
    """进程内 runner 复用全局配置缓存：清掉以读到本用例刚注册的临时 KB。"""
    from jfox import global_config as gc
    from jfox import kb_manager as km

    km._kb_manager = None
    if gc._global_config_manager is not None:
        gc._global_config_manager._config = None
    gc._global_config_manager = None


def _invoke(cli, *args):
    result = runner.invoke(app, ["status", "--kb", cli.kb_name, *args])
    assert result.exit_code == 0, result.output
    return result


def _extract_status_table_value(output: str, label: str) -> str:
    """从 jfox status 渲染的 Rich 表格按属性名提取对应单元格值（抗 Base Path 随机字符抖动）。"""
    for raw_line in output.splitlines():
        stripped = raw_line.strip()
        for sep in ("│", "|"):
            if stripped.startswith(sep) and stripped.endswith(sep):
                key, found, val = stripped[1:-1].partition(sep)
                if found and key.strip() == label:
                    return val.strip()
    raise AssertionError(f"Row {label!r} not found in status table:\n{output}")


class TestDaemonRunning:
    """A2/A4：daemon 在跑时三格式都用 daemon 值。"""

    def test_json_backend_block(self, cli, running_daemon):
        _reset_global_config_cache()
        data = json.loads(_invoke(cli, "--json").output)

        assert data["backend"] == {
            "type": "cuda",
            "model": "BAAI/bge-m3",
            "dimension": 1024,
            "source": "daemon",
            "loaded_dtype": None,
        }

    def test_daemon_model_not_shadowed_by_local_fallback(self, cli, running_daemon):
        _reset_global_config_cache()
        data = json.loads(_invoke(cli, "--json").output)

        assert data["backend"]["model"] != "auto (未加载)"

    def test_yaml_backend_block(self, cli, running_daemon):
        _reset_global_config_cache()
        out = _invoke(cli, "--format", "yaml").output

        assert "source: daemon" in out
        assert "dimension: 1024" in out

    def test_table_shows_source_row(self, cli, running_daemon):
        _reset_global_config_cache()
        out = _invoke(cli).output

        assert "Backend Source" in out
        assert "daemon" in out


class TestNoDaemon:
    """A3：无 daemon 时不伪造维度。"""

    def test_json_backend_block(self, cli, no_daemon):
        _reset_global_config_cache()
        data = json.loads(_invoke(cli, "--json").output)

        assert data["backend"]["source"] == "unloaded"
        assert data["backend"]["dimension"] is None
        assert data["backend"]["model"] == "auto (未加载)"

    def test_table_dimension_renders_unknown(self, cli, no_daemon):
        _reset_global_config_cache()
        out = _invoke(cli).output

        assert _extract_status_table_value(out, "Backend Source") == "unloaded"
        dimension = _extract_status_table_value(out, "Dimension")
        assert dimension == "unknown"
        assert "512" not in dimension

    def test_table_dimension_assertion_ignores_512_in_base_path(self, no_daemon):
        from rich.console import Console

        from tests.utils.temp_kb import temp_kb_registered

        _reset_global_config_cache()
        with (
            temp_kb_registered("zk_test_0f3e5512") as kb_name,
            # Windows 临时目录路径较长，固定宽终端避免 Rich 在 80 列截断 Base Path 末尾的 "512"
            patch("jfox.cli.console", Console(width=240, height=40, legacy_windows=False)),
        ):
            _reset_global_config_cache()
            result = runner.invoke(app, ["status", "--kb", kb_name])
            assert result.exit_code == 0, result.output
            out = result.output

        assert "512" in _extract_status_table_value(out, "Base Path")
        assert _extract_status_table_value(out, "Backend Source") == "unloaded"
        assert _extract_status_table_value(out, "Dimension") == "unknown"
        # 反向验证：若 Dimension 行真被伪造为 512，提取器应准确捕获
        assert _extract_status_table_value("│ Dimension │ 512 │", "Dimension") == "512"


class TestStatusSingleProbeReuse:
    """#600：jfox status 一次渲染复用同一次 daemon 探测，不出现自相矛盾。"""

    def test_status_reuses_single_daemon_probe(self, cli):
        _reset_global_config_cache()
        with (
            patch("jfox.daemon.process.get_daemon_status", return_value=DAEMON) as mock_status,
            patch("jfox.daemon.process.is_daemon_running") as mock_running,
            patch("jfox.embedding_backend.is_embedding_service_available", return_value=True),
            patch("jfox.embedding_backend.is_local_embed_available", return_value=True),
        ):
            data = json.loads(_invoke(cli, "--json").output)

        assert data["backend"]["source"] == "daemon"
        assert data["embedding"]["daemon_running"] is True
        mock_status.assert_called_once()
        mock_running.assert_not_called()

    def test_status_consistent_when_daemon_absent(self, cli):
        reset_backend()
        _reset_global_config_cache()
        with (
            patch("jfox.daemon.process.get_daemon_status", return_value=None) as mock_status,
            patch("jfox.daemon.process.is_daemon_running") as mock_running,
            patch("jfox.embedding_backend.is_embedding_service_available", return_value=False),
            patch("jfox.embedding_backend.is_local_embed_available", return_value=False),
        ):
            data = json.loads(_invoke(cli, "--json").output)

        assert data["backend"]["source"] == "unloaded"
        assert data["embedding"]["daemon_running"] is False
        mock_status.assert_called_once()
        mock_running.assert_not_called()
