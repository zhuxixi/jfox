"""
Daemon 进程管理

负责启动、停止、查询 daemon 后台进程。
PID 文件存储在 ~/.jfox_daemon.pid。
"""

import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

from . import DEFAULT_HOST, DEFAULT_PORT
from .systemd import (
    ACTIVE_SYSTEMD_STATES,
    query_systemd_unit,
    resolve_managed_by,
    run_systemctl_action,
    should_delegate_to_systemd,
)


def _get_pythonw_executable() -> str:
    """获取 pythonw.exe 路径（Windows 无控制台入口）

    Windows 上优先使用 pythonw.exe 避免 daemon 子进程弹出控制台窗口。
    如果 pythonw.exe 不存在则回退到 sys.executable。
    非 Windows 平台直接返回 sys.executable。
    """
    if sys.platform != "win32":
        return sys.executable

    pythonw = sys.executable.replace("python.exe", "pythonw.exe")
    if pythonw != sys.executable and Path(pythonw).exists():
        return pythonw
    return sys.executable


logger = logging.getLogger(__name__)

STARTUP_TIMEOUT = 60  # 模型加载可能较慢
FIRST_RUN_TIMEOUT = 300  # 首次下载模型超时（秒）
DAEMON_LOG_FILE = Path.home() / ".jfox_daemon.log"
PID_FILE = Path.home() / ".jfox_daemon.pid"


def _read_pid_file() -> Optional[dict]:
    """读取 PID 文件"""
    if not PID_FILE.exists():
        return None
    try:
        return json.loads(PID_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_pid_file(data: dict):
    """写入 PID 文件"""
    PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    logger.debug(f"PID 文件已写入: {PID_FILE}")


def _remove_pid_file():
    """删除 PID 文件"""
    try:
        PID_FILE.unlink()
    except OSError:
        pass


def _get_daemon_url(data: Optional[dict] = None) -> str:
    """获取 daemon URL"""
    if data is None:
        data = _read_pid_file()
    if data is None:
        return f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"
    host = data.get("host", DEFAULT_HOST)
    port = data.get("port", DEFAULT_PORT)
    return f"http://{host}:{port}"


def _http_health_check(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout: float = 2.0,
) -> Optional[dict]:
    """HTTP 健康检查，返回健康信息或 None

    timeout 默认 2.0s 保持既有调用方（is_daemon_running 等）行为不变；
    检索热路径传 0.2s——健康检查是纯本地往返，超过 200ms 说明 daemon 已异常，
    不如直接回退本地（#609）。
    """
    try:
        import urllib.request

        resp = urllib.request.urlopen(f"http://{host}:{port}/health", timeout=timeout)
        return json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError):
        return None


def _http_shutdown(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> bool:
    """请求 daemon 通过 /shutdown endpoint 自行停止"""
    try:
        import urllib.request

        req = urllib.request.Request(f"http://{host}:{port}/shutdown", method="POST", data=b"")
        with urllib.request.urlopen(req, timeout=3) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        return result.get("status") == "shutting_down"
    except (OSError, ValueError):
        return False


def _probe_daemon(*, clean_stale_pid: bool = False) -> Optional[dict]:
    """统一探测运行中的 daemon：先探 PID 文件地址，失败后回落默认地址。

    Args:
        clean_stale_pid: 两处地址均不可达时是否清理残留 PID 文件。

    Returns:
        命中时返回 ``{"host", "port", "health", "pid_data"}``；均不可达返回 ``None``。
        回落默认地址命中时 ``pid_data`` 为 ``None``（避免把死端口旧进程的元数据张冠李戴）。
    """
    pid_data = _read_pid_file()
    tried_default = False

    if pid_data is not None:
        host = pid_data.get("host", DEFAULT_HOST)
        port = pid_data.get("port", DEFAULT_PORT)
        if (host, port) == (DEFAULT_HOST, DEFAULT_PORT):
            tried_default = True
        health = _http_health_check(host, port)
        if health is not None:
            return {
                "host": host,
                "port": port,
                "health": health,
                "pid_data": pid_data,
            }

    if not tried_default:
        health = _http_health_check(DEFAULT_HOST, DEFAULT_PORT)
        if health is not None:
            return {
                "host": DEFAULT_HOST,
                "port": DEFAULT_PORT,
                "health": health,
                "pid_data": None,
            }

    if clean_stale_pid:
        _remove_pid_file()
    return None


def is_daemon_running() -> bool:
    """检查 daemon 是否在运行（以 HTTP 健康检查为准）"""
    return _probe_daemon(clean_stale_pid=False) is not None


def has_active_systemd_unit() -> bool:
    """检查 Linux systemd 用户服务是否处于 active/activating/reloading 状态（#744）。

    用于在服务处于 activating（如端口冲突重启循环）尚未通过 /health 就绪时，
    仍允许 `jfox daemon stop` 委托 `systemctl --user stop` 停止该服务。
    """
    unit_info = query_systemd_unit()
    return bool(
        unit_info is not None
        and unit_info.load_state == "loaded"
        and unit_info.active_state in ACTIVE_SYSTEMD_STATES
    )


def _emit_notice(
    notice: Optional[Callable[[str], None]],
    message: str,
    *,
    level: str = "info",
) -> None:
    """写日志并按需通过回调向 CLI 终端输出提示（避免黑盒委托）。"""
    log_fn = getattr(logger, level, logger.info)
    log_fn(message)
    if notice is not None:
        notice(message)


def _extract_valid_pid(raw: object) -> int:
    """安全提取正整数 PID，排除 bool 及非法类型。"""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return 0


def _is_pid_alive(pid: int) -> bool:
    """检查 POSIX 进程是否仍存活（用于复核 /shutdown 释放端口后的显存滞留进程）。"""
    if sys.platform == "win32" or _extract_valid_pid(pid) == 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_jfox_daemon_pid(pid: int) -> bool:
    """在 Linux 上通过 /proc/<pid>/cmdline 校验目标 PID 是否确为 jfox.daemon.server 进程。

    采用 fail-closed：非 Linux、读取失败或命令行不含 jfox.daemon.server 一律返回 False，
    防止 stale PID 文件被 OS 回收复用后误杀无关进程。
    """
    if not sys.platform.startswith("linux") or _extract_valid_pid(pid) == 0:
        return False
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    if not raw:
        return False
    tokens = [part.decode("utf-8", errors="ignore") for part in raw.split(b"\x00") if part]
    return any(token == "jfox.daemon.server" for token in tokens)


def _wait_for_daemon_ready(
    host: str,
    port: int,
    timeout: int,
    *,
    exclude_pid: int = 0,
) -> Optional[dict]:
    """轮询 /health 等待 daemon 就绪。"""
    for _ in range(timeout):
        time.sleep(1)
        health = _http_health_check(host, port)
        if health is not None:
            hp = _extract_valid_pid(health.get("pid", 0))
            if exclude_pid > 0 and hp == exclude_pid:
                continue
            return health
    return None


def _wait_for_daemon_stopped(
    host: str,
    port: int,
    *,
    attempts: int = 20,
    interval: float = 0.5,
) -> bool:
    """轮询 /health 直到端口不可达。"""
    for idx in range(attempts):
        if _http_health_check(host, port) is None:
            return True
        if idx + 1 < attempts:
            time.sleep(interval)
    return _http_health_check(host, port) is None


def _stop_unmanaged_process(
    host: str,
    port: int,
    *,
    known_pid: int = 0,
    pid_verified_by_health: bool = False,
    force_kill: bool = False,
) -> bool:
    """停止非 systemd 托管的独立 daemon 进程。

    顺序：HTTP /shutdown → 端口释放后复核已验明身份的旧 PID 存活（防 GPU 显存滞留，2026-12-30 实测）
    → SIGTERM / taskkill → force_kill=True 时升级 SIGKILL。
    若初始 /health 不可达且 PID 仅来自残留 PID 文件（无法通过 /proc 确认为 jfox.daemon.server），
    仅清理 PID 文件并返回 True，绝不向被 OS 复用的无关进程发送信号。
    """
    pid = _extract_valid_pid(known_pid)
    verified = pid_verified_by_health and pid > 0
    health = _http_health_check(host, port)

    if health is None:
        can_signal_stale = pid > 0 and (verified or _is_jfox_daemon_pid(pid))
        if not can_signal_stale or not _is_pid_alive(pid):
            _remove_pid_file()
            return True
    else:
        health_pid = _extract_valid_pid(health.get("pid", 0))
        if health_pid > 0:
            pid = health_pid
            verified = True

        # 1. 优先通过 HTTP /shutdown 让 daemon 自行退出
        logger.info("正在通过 /shutdown 请求 daemon 停止...")
        shutdown_ok = _http_shutdown(host, port)

        if shutdown_ok:
            for _ in range(6):
                if _http_health_check(host, port) is None:
                    should_recheck = pid > 0 and (verified or _is_jfox_daemon_pid(pid))
                    if not should_recheck or not _is_pid_alive(pid):
                        _remove_pid_file()
                        logger.info("Daemon 已通过 /shutdown 停止")
                        return True
                    # 端口已释放但进程仍滞留（可能仍占用 GPU 显存），跳出补发 SIGTERM
                    logger.warning(
                        f"Daemon 端口已释放但旧进程 (PID: {pid}) 仍存活，补发 SIGTERM 释放资源"
                    )
                    break
                time.sleep(0.5)

    # 2. /shutdown 失败、超时，或端口释放后旧进程仍滞留：补查 PID 后发送终止信号
    if pid == 0:
        health = _http_health_check(host, port)
        if health:
            pid = _extract_valid_pid(health.get("pid", 0))
            if pid > 0:
                verified = True

    if pid > 0:
        try:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    timeout=10,
                )
            else:
                os.kill(pid, 15)  # SIGTERM
        except ProcessLookupError:
            logger.debug(f"进程 {pid} 已退出")
        except (OSError, subprocess.SubprocessError) as e:
            logger.warning(f"停止 daemon 失败: {e}")

    # 等待进程与端口均退出（最多 5 秒）
    for _ in range(10):
        if _http_health_check(host, port) is None and (pid == 0 or not _is_pid_alive(pid)):
            _remove_pid_file()
            logger.info(f"Daemon 已停止 (PID: {pid})")
            return True
        time.sleep(0.5)

    # 3. 若允许强制终止（如 restart 孤儿进程自愈），升级 SIGKILL 再等最多 5 秒
    if force_kill and pid > 0:
        logger.warning(f"Daemon 未能优雅停止，强制终止 (PID: {pid})")
        try:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    timeout=10,
                )
            else:
                import signal

                os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            logger.debug(f"进程 {pid} 已退出，无需强制终止")
        except (OSError, subprocess.SubprocessError, subprocess.TimeoutExpired) as e:
            logger.warning(f"强制终止失败: {e}")

        for _ in range(10):
            if _http_health_check(host, port) is None and not _is_pid_alive(pid):
                _remove_pid_file()
                logger.info(f"Daemon 已强制停止 (PID: {pid})")
                return True
            time.sleep(0.5)

    # 超时未退出 — 不删 PID 文件，保留追踪信息
    logger.warning(f"Daemon 停止超时 (PID: {pid})")
    return False


def _check_model_cache() -> dict:
    """
    检查当前模型是否已缓存

    Returns:
        dict: {"needs_download": bool, "model_name": str, "size_hint": str}
    """
    try:
        from ..config import config as _cfg
        from ..embedding_backend import _CPU_DEFAULT_MODEL, _GPU_DEFAULT_MODEL

        # 确定目标模型名
        model_name = _cfg.embedding_model
        if model_name == "auto" or not model_name:
            try:
                import torch

                if torch.cuda.is_available():
                    model_name = _GPU_DEFAULT_MODEL
                else:
                    model_name = _CPU_DEFAULT_MODEL
            except (ImportError, OSError):
                model_name = _CPU_DEFAULT_MODEL

        # 检查本地模型目录（统一复用 has_valid_model_weights，兼容单文件与多分片）
        from ..model_downloader import (
            _LOCAL_MODEL_DIR,
            _safe_model_name,
            has_valid_model_weights,
        )

        safe_name = _safe_model_name(model_name)
        local_path = _LOCAL_MODEL_DIR / safe_name
        if local_path.exists():
            if has_valid_model_weights(local_path) and (local_path / "config.json").is_file():
                size_hint = "2GB" if "bge-m3" in model_name else "90MB"
                return {
                    "needs_download": False,
                    "model_name": model_name,
                    "size_hint": size_hint,
                }
            # 本地目录存在但无有效权重，继续检查 HF Hub 缓存

        # 检查 HuggingFace 缓存
        hf_home = os.environ.get("HF_HOME", str(Path.home() / ".cache" / "huggingface"))
        hub_cache = os.environ.get("HUGGINGFACE_HUB_CACHE", str(Path(hf_home) / "hub"))
        model_cache_dir = Path(hub_cache) / f"models--{safe_name}"

        size_hint = "2GB" if "bge-m3" in model_name else "90MB"

        if model_cache_dir.exists():
            snapshots_dir = model_cache_dir / "snapshots"
            has_valid = snapshots_dir.exists() and any(
                snap.is_dir() and has_valid_model_weights(snap) for snap in snapshots_dir.iterdir()
            )
            return {
                "needs_download": not has_valid,
                "model_name": model_name,
                "size_hint": size_hint,
            }

        return {
            "needs_download": True,
            "model_name": model_name,
            "size_hint": size_hint,
        }
    except (ImportError, OSError, ValueError) as e:
        logger.debug(f"Model cache check failed, assuming download needed: {e}")
        return {"needs_download": True, "model_name": "unknown", "size_hint": ""}


def start_daemon(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    notice: Optional[Callable[[str], None]] = None,
) -> bool:
    """
    启动 daemon 后台进程（Linux 上已配置 systemd 用户服务时自动委托 systemctl --user）

    Returns:
        True 表示启动成功
    """
    unit_info = query_systemd_unit()
    if should_delegate_to_systemd(unit_info, host=host, port=port):
        assert unit_info is not None
        unit = unit_info.unit
        health = _http_health_check(host, port)
        if health is not None:
            running_pid = _extract_valid_pid(health.get("pid", 0))
            is_orphan = unit_info.active_state != "active" or (
                unit_info.main_pid > 0 and running_pid != unit_info.main_pid
            )
            if is_orphan:
                _emit_notice(
                    notice,
                    f"检测到端口 {port} 正由非 systemd 进程 (PID: {running_pid or 'unknown'}) 占用，"
                    f"已跳过 systemctl --user start {unit}（避免端口冲突）；"
                    "请执行 `jfox daemon restart` 切回 systemd 托管。",
                    level="warning",
                )
            else:
                _emit_notice(
                    notice,
                    f"Daemon 已由 systemd 用户服务 ({unit}) 托管运行 (PID: {running_pid})",
                )
            _write_pid_file(
                {
                    "pid": running_pid,
                    "host": host,
                    "port": port,
                    "started_at": time.time(),
                }
            )
            return True

        _emit_notice(
            notice,
            f"检测到 Linux systemd 用户服务 ({unit})，委托执行: systemctl --user start {unit}",
        )
        ok, err = run_systemctl_action("start", unit)
        if not ok:
            _emit_notice(
                notice,
                f"systemctl --user start {unit} 失败: {err}（请运行 journalctl --user -u {unit} -n 50 查看日志）",
                level="error",
            )
            return False

        cache_info = _check_model_cache()
        timeout = FIRST_RUN_TIMEOUT if cache_info.get("needs_download") else STARTUP_TIMEOUT
        health = _wait_for_daemon_ready(host, port, timeout)
        if health is not None:
            real_pid = _extract_valid_pid(health.get("pid", 0)) or unit_info.main_pid
            _write_pid_file(
                {
                    "pid": real_pid,
                    "host": host,
                    "port": port,
                    "started_at": time.time(),
                }
            )
            logger.info(f"Daemon 已由 systemd ({unit}) 就绪 (PID: {real_pid}, port: {port})")
            return True

        _emit_notice(
            notice,
            f"systemd 服务 {unit} 启动等待 /health 超时（{timeout}秒），"
            f"请运行 journalctl --user -u {unit} -n 50 查看日志",
            level="warning",
        )
        return False

    # 检查是否已在运行
    health = _http_health_check(host, port)
    if health is not None:
        logger.info("Daemon 已在运行")
        _write_pid_file(
            {
                "pid": health.get("pid", 0),
                "host": host,
                "port": port,
                "started_at": time.time(),
            }
        )
        return True

    # 首次启动预检：检查模型缓存是否存在
    timeout = STARTUP_TIMEOUT
    cache_info = _check_model_cache()
    if cache_info["needs_download"]:
        logger.info(
            f"首次启动需要下载模型 {cache_info['model_name']}" f"（约 {cache_info['size_hint']}）"
        )
        timeout = FIRST_RUN_TIMEOUT

        # 自动下载模型（内网降级重试）
        try:
            from ..model_downloader import ModelDownloader

            downloader = ModelDownloader(cache_info["model_name"])
            if not downloader.ensure_cached():
                logger.error("模型自动下载失败")
                print(downloader.get_manual_instructions(), file=sys.stderr)
                return False
        except (ImportError, OSError) as e:
            logger.warning(f"模型下载检查异常: {e}")

    # 构建启动命令（Windows 使用 pythonw.exe 避免控制台窗口）
    cmd = [
        _get_pythonw_executable(),
        "-m",
        "jfox.daemon.server",
        "--host",
        host,
        "--port",
        str(port),
    ]

    kwargs = {}
    if sys.platform == "win32":
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        DETACHED_PROCESS = 0x00000008
        CREATE_NO_WINDOW = 0x08000000
        kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS | CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True

    # 子进程日志落盘（stdout/stderr → 日志文件）
    log_file = open(DAEMON_LOG_FILE, "a", encoding="utf-8")

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=log_file,
            stderr=log_file,
            stdin=subprocess.DEVNULL,
            **kwargs,
        )
        logger.info(f"Daemon 进程已启动 (PID: {proc.pid})")
        logger.info(f"Daemon 日志文件: {DAEMON_LOG_FILE}")
    except (OSError, subprocess.SubprocessError) as e:
        log_file.close()
        logger.error(f"启动 daemon 失败: {e}")
        return False

    # 等待 daemon 就绪（用 HTTP 健康检查判断，不用 PID）
    try:
        for i in range(timeout):
            time.sleep(1)
            health = _http_health_check(host, port)
            if health is not None:
                real_pid = health.get("pid", proc.pid)
                _write_pid_file(
                    {
                        "pid": real_pid,
                        "host": host,
                        "port": port,
                        "started_at": time.time(),
                    }
                )
                logger.info(f"Daemon 已就绪 (PID: {real_pid}, port: {port})")
                return True

        logger.warning(f"Daemon 启动超时（{timeout}秒），日志见 {DAEMON_LOG_FILE}")
        return False
    finally:
        log_file.close()


def stop_daemon(*, notice: Optional[Callable[[str], None]] = None) -> bool:
    """
    停止 daemon 进程（Linux 上由 systemd 用户服务托管时自动委托 systemctl --user stop）

    Returns:
        True 表示停止成功
    """
    data = _read_pid_file()
    host = DEFAULT_HOST
    port = DEFAULT_PORT
    pid = 0

    if data is not None:
        pid = _extract_valid_pid(data.get("pid", 0))
        host = data.get("host", DEFAULT_HOST)
        port = data.get("port", DEFAULT_PORT)

    # 若 PID 文件指向不可达的非默认地址，回落探测默认地址（与 #600 一致）
    if (host, port) != (DEFAULT_HOST, DEFAULT_PORT) and _http_health_check(host, port) is None:
        if _http_health_check(DEFAULT_HOST, DEFAULT_PORT) is not None:
            host = DEFAULT_HOST
            port = DEFAULT_PORT
            pid = 0

    unit_info = query_systemd_unit()
    # 若当前探测地址不可达（无 PID 文件或 PID 文件已过期），但活跃 systemd unit 配置了不同地址，则对齐到 unit 地址
    if (
        unit_info is not None
        and unit_info.active_state in ACTIVE_SYSTEMD_STATES
        and (unit_info.host, unit_info.port) != (host, port)
        and _http_health_check(host, port) is None
    ):
        host = unit_info.host
        port = unit_info.port
        pid = 0

    if (
        should_delegate_to_systemd(unit_info, host=host, port=port)
        and unit_info is not None
        and unit_info.active_state in ACTIVE_SYSTEMD_STATES
    ):
        unit = unit_info.unit
        _emit_notice(
            notice,
            f"检测到 Linux systemd 用户服务 ({unit})，委托执行: systemctl --user stop {unit}",
        )
        ok, err = run_systemctl_action("stop", unit)
        if not ok:
            _emit_notice(
                notice,
                f"systemctl --user stop {unit} 失败: {err}（请运行 journalctl --user -u {unit} -n 50 查看日志）",
                level="error",
            )
            return False

        if _wait_for_daemon_stopped(host, port, attempts=20, interval=0.5):
            _remove_pid_file()
            logger.info(f"Daemon 已通过 systemd ({unit}) 停止")
            return True

        remaining = _http_health_check(host, port)
        rem_pid = _extract_valid_pid((remaining or {}).get("pid", 0))
        _emit_notice(
            notice,
            f"已执行 systemctl --user stop {unit}，但端口 {port} 仍被进程 (PID: {rem_pid or 'unknown'}) 占用",
            level="warning",
        )
        return False

    return _stop_unmanaged_process(host, port, known_pid=pid, force_kill=False)


def restart_daemon(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    notice: Optional[Callable[[str], None]] = None,
) -> bool:
    """
    重启 daemon 进程（Linux 上已配置 systemd 用户服务时自动委托 systemctl --user，
    若检测到端口上存在非 systemd 孤儿进程则自动清理并拉回 systemd 托管）。

    Returns:
        True 表示重启成功
    """
    unit_info = query_systemd_unit()
    if should_delegate_to_systemd(unit_info, host=host, port=port):
        assert unit_info is not None
        unit = unit_info.unit
        health = _http_health_check(host, port)
        health_pid = _extract_valid_pid((health or {}).get("pid", 0))
        has_orphan = health is not None and (
            unit_info.active_state not in {"active", "reloading"}
            or (unit_info.main_pid > 0 and health_pid != unit_info.main_pid)
        )

        if has_orphan:
            _emit_notice(
                notice,
                f"检测到端口 {port} 存在非 systemd 托管进程 (PID: {health_pid or 'unknown'})，"
                f"正在清理并切回 systemd 用户服务 ({unit})...",
            )
            if unit_info.active_state == "activating":
                # 先刹停可能因端口冲突触发的 RestartSec 重试循环（#744 / 2026-12-27 实测）
                stop_unit_ok, stop_unit_err = run_systemctl_action("stop", unit)
                if not stop_unit_ok:
                    logger.warning(f"预停 {unit} 失败（继续清理孤儿进程）: {stop_unit_err}")

            if not _stop_unmanaged_process(
                host,
                port,
                known_pid=health_pid,
                pid_verified_by_health=health_pid > 0,
                force_kill=True,
            ):
                _emit_notice(
                    notice,
                    f"未能终止端口 {port} 上的非 systemd 进程 (PID: {health_pid or 'unknown'})，"
                    f"已中止拉起 {unit} 以避免端口冲突",
                    level="error",
                )
                return False

            _emit_notice(
                notice,
                f"非 systemd 进程已清理，委托执行: systemctl --user start {unit}",
            )
            ok, err = run_systemctl_action("start", unit)
            if not ok:
                _emit_notice(
                    notice,
                    f"systemctl --user start {unit} 失败: {err}（请运行 journalctl --user -u {unit} -n 50 查看日志）",
                    level="error",
                )
                return False

            cache_info = _check_model_cache()
            timeout = FIRST_RUN_TIMEOUT if cache_info.get("needs_download") else STARTUP_TIMEOUT
            new_health = _wait_for_daemon_ready(host, port, timeout)
            if new_health is not None:
                real_pid = _extract_valid_pid(new_health.get("pid", 0))
                _write_pid_file(
                    {
                        "pid": real_pid,
                        "host": host,
                        "port": port,
                        "started_at": time.time(),
                    }
                )
                logger.info(f"Daemon 已切换回 systemd ({unit}) 托管并就绪 (PID: {real_pid})")
                return True

            _emit_notice(
                notice,
                f"systemd 服务 {unit} 启动等待 /health 超时（{timeout}秒），"
                f"请运行 journalctl --user -u {unit} -n 50 查看日志",
                level="warning",
            )
            return False

        _emit_notice(
            notice,
            f"检测到 Linux systemd 用户服务 ({unit})，委托执行: systemctl --user restart {unit}",
        )
        old_pid = unit_info.main_pid if unit_info.main_pid > 0 else health_pid
        ok, err = run_systemctl_action("restart", unit)
        if not ok:
            _emit_notice(
                notice,
                f"systemctl --user restart {unit} 失败: {err}（请运行 journalctl --user -u {unit} -n 50 查看日志）",
                level="error",
            )
            return False

        cache_info = _check_model_cache()
        timeout = FIRST_RUN_TIMEOUT if cache_info.get("needs_download") else STARTUP_TIMEOUT
        new_health = _wait_for_daemon_ready(host, port, timeout, exclude_pid=old_pid)
        if new_health is not None:
            real_pid = _extract_valid_pid(new_health.get("pid", 0))
            _write_pid_file(
                {
                    "pid": real_pid,
                    "host": host,
                    "port": port,
                    "started_at": time.time(),
                }
            )
            logger.info(f"Daemon 已通过 systemd ({unit}) 重启并就绪 (PID: {real_pid})")
            return True

        _emit_notice(
            notice,
            f"systemd 服务 {unit} 重启等待 /health 超时（{timeout}秒），"
            f"请运行 journalctl --user -u {unit} -n 50 查看日志",
            level="warning",
        )
        return False

    stop_ok = stop_daemon() if notice is None else stop_daemon(notice=notice)
    if not stop_ok:
        # stop 失败，强制 kill
        data = _read_pid_file()
        pid = 0
        stop_host = host
        stop_port = port

        if data is not None:
            pid = data.get("pid") or 0
            stop_host = data.get("host", host)
            stop_port = data.get("port", port)

        # 从 /health 获取真实 PID
        if pid == 0:
            health = _http_health_check(stop_host, stop_port)
            if health:
                pid = health.get("pid") or 0
                if not isinstance(pid, int) or isinstance(pid, bool):
                    pid = 0

        # 强制终止
        if pid > 0:
            logger.warning(f"Daemon 未能优雅停止，强制终止 (PID: {pid})")
            try:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        capture_output=True,
                        timeout=10,
                    )
                else:
                    import signal

                    os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                logger.debug(f"进程 {pid} 已退出，无需强制终止")
            except (OSError, subprocess.SubprocessError, subprocess.TimeoutExpired) as e:
                logger.warning(f"强制终止失败: {e}")

        # 等待进程退出（最多 10 秒）
        for _ in range(20):
            if _http_health_check(stop_host, stop_port) is None:
                _remove_pid_file()
                break
            time.sleep(0.5)
        else:
            logger.error("Daemon 未能在 10s 内终止，放弃重启")
            return False

    if notice is None:
        return start_daemon(host=host, port=port)
    return start_daemon(host=host, port=port, notice=notice)


def get_daemon_status() -> Optional[dict]:
    """获取 daemon 状态信息（含健康检查）"""
    probe = _probe_daemon(clean_stale_pid=True)
    if probe is None:
        return None

    host = probe["host"]
    port = probe["port"]
    health = probe["health"]
    pid_data = probe["pid_data"]

    # 常驻检索引擎状态（#609）：GET /search/status。
    # 老 daemon 没有 /search 路由时不能破坏 `jfox daemon status`，降级为 None。
    search_engine = None
    try:
        import urllib.request

        with urllib.request.urlopen(f"http://{host}:{port}/search/status", timeout=1.0) as resp:
            search_engine = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - old daemon without /search must not break status
        search_engine = None

    # 定时 Git 同步状态（#702）：GET /git_sync/status。
    # 校验响应含 "enabled" 键，既兼容老 daemon 无该路由，也避免全局 mock urlopen 串读。
    git_sync = None
    try:
        import urllib.request

        with urllib.request.urlopen(f"http://{host}:{port}/git_sync/status", timeout=1.0) as resp:
            parsed_gs = json.loads(resp.read().decode("utf-8"))
            if isinstance(parsed_gs, dict) and "enabled" in parsed_gs:
                git_sync = parsed_gs
    except Exception:  # noqa: BLE001 - old daemon without /git_sync/status must not break status
        git_sync = None

    # 后台自动升级状态（#747）：GET /auto_upgrade/status。
    # 校验响应同时含 "enabled" 与 "current_version"，既兼容老 daemon 也避免全局 mock urlopen 串读。
    auto_upgrade = None
    try:
        import urllib.request

        with urllib.request.urlopen(
            f"http://{host}:{port}/auto_upgrade/status", timeout=1.0
        ) as resp:
            parsed_au = json.loads(resp.read().decode("utf-8"))
            if (
                isinstance(parsed_au, dict)
                and "enabled" in parsed_au
                and "current_version" in parsed_au
            ):
                auto_upgrade = parsed_au
    except (
        Exception
    ):  # noqa: BLE001 - old daemon without /auto_upgrade/status must not break status
        auto_upgrade = None

    # Linux systemd 托管方式（#744）：只读探测，异常一律降级为 "process"
    managed_by = "process"
    try:
        unit_info = query_systemd_unit()
        managed_by = resolve_managed_by(health.get("pid", 0), unit_info)
    except Exception:  # noqa: BLE001 - systemd probe failure must not break status
        managed_by = "process"

    raw_dtype = health.get("loaded_dtype")
    loaded_dtype = raw_dtype.strip() if isinstance(raw_dtype, str) and raw_dtype.strip() else None

    return {
        "pid": health.get("pid", 0),
        "host": host,
        "port": port,
        "model": health.get("model", "unknown"),
        "dimension": health.get("dimension"),
        "device": health.get("device", "unknown"),
        "loaded_dtype": loaded_dtype,
        "adapter_fingerprint": health.get("adapter_fingerprint"),
        "started_at": pid_data.get("started_at") if pid_data else None,
        "managed_by": managed_by,
        "search_engine": search_engine,
        "git_sync": git_sync,
        "auto_upgrade": auto_upgrade,
    }
