"""系统内存/显存探针、吞吐折算与防误删缓存清理（#719 / Epic #723）。

顶层严格零重依赖（仅标准库，不导入 torch / psutil / chromadb / numpy）：
- Linux 内存与峰值 RSS 通过 /proc/self/status、/proc/meminfo 与 resource 读取；
- Windows 内存与峰值 RSS 通过 ctypes 调用 psapi / kernel32 Win32 API 读取；
- GPU 显存仅在显式调用且 CUDA 可用时于子进程内惰性读取 torch.cuda；
- --cleanup-unselected-cache 执行 4 重安全边界校验，严禁触碰既有缓存或受保护生产模型。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Collection, Dict, Iterable, List, Mapping, Optional, Set, Tuple

logger = logging.getLogger(__name__)

_DEFAULT_PROTECTED_MODELS: Tuple[str, ...] = (
    "BAAI/bge-m3",
    "BAAI/bge-small-zh-v1.5",
)


def _parse_linux_proc_status_kb(text: str) -> Optional[float]:
    """从 Linux /proc/self/status 文本解析峰值常驻内存（优先 VmHWM，回退 VmRSS），单位 KB。"""
    for key in ("VmHWM", "VmRSS"):
        match = re.search(rf"^{key}:\s*(\d+)\s*kB\b", text, flags=re.MULTILINE)
        if match:
            return float(int(match.group(1)))
    return None


def _parse_linux_meminfo_available_kb(text: str) -> Optional[float]:
    """从 Linux /proc/meminfo 文本解析当前可用内存（优先 MemAvailable，回退 MemFree），单位 KB。"""
    for key in ("MemAvailable", "MemFree"):
        match = re.search(rf"^{key}:\s*(\d+)\s*kB\b", text, flags=re.MULTILINE)
        if match:
            return float(int(match.group(1)))
    return None


def get_process_peak_rss_mb() -> Optional[float]:
    """读取当前进程峰值常驻内存（MB），跨平台纯标准库实现，不可用时返回 None。"""
    if sys.platform.startswith("linux"):
        try:
            text = Path("/proc/self/status").read_text(encoding="utf-8", errors="ignore")
            kb = _parse_linux_proc_status_kb(text)
            if kb is not None and kb > 0:
                return round(kb / 1024.0, 2)
        except OSError:
            pass
        try:
            import resource

            ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            if ru > 0:
                return round(float(ru) / 1024.0, 2)
        except Exception:  # noqa: BLE001
            return None

    if sys.platform == "darwin":
        try:
            import resource

            ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            if ru > 0:
                # macOS 上 ru_maxrss 单位为字节
                return round(float(ru) / (1024.0 * 1024.0), 2)
        except Exception:  # noqa: BLE001
            return None

    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            get_curr = kernel32.GetCurrentProcess
            get_curr.argtypes = []
            get_curr.restype = wintypes.HANDLE
            get_mem = psapi.GetProcessMemoryInfo
            get_mem.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
            get_mem.restype = wintypes.BOOL
            handle = get_curr()
            ok = get_mem(handle, ctypes.byref(counters), counters.cb)
            if ok and counters.PeakWorkingSetSize > 0:
                return round(float(counters.PeakWorkingSetSize) / (1024.0 * 1024.0), 2)
        except Exception:  # noqa: BLE001
            return None

    return None


def get_available_ram_mb() -> Optional[float]:
    """读取宿主当前可用系统内存（MB），跨平台纯标准库实现，不可用时返回 None。"""
    if sys.platform.startswith("linux"):
        try:
            text = Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore")
            kb = _parse_linux_meminfo_available_kb(text)
            if kb is not None and kb >= 0:
                return round(kb / 1024.0, 2)
        except OSError:
            return None

    if sys.platform == "win32":
        try:
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_uint32),
                    ("dwMemoryLoad", ctypes.c_uint32),
                    ("ullTotalPhys", ctypes.c_uint64),
                    ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64),
                    ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64),
                    ("ullAvailVirtual", ctypes.c_uint64),
                    ("ullAvailExtendedVirtual", ctypes.c_uint64),
                ]

            from ctypes import wintypes

            status = _MEMORYSTATUSEX()
            status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            global_mem = kernel32.GlobalMemoryStatusEx
            global_mem.argtypes = [ctypes.c_void_p]
            global_mem.restype = wintypes.BOOL
            if global_mem(ctypes.byref(status)):
                return round(float(status.ullAvailPhys) / (1024.0 * 1024.0), 2)
        except Exception:  # noqa: BLE001
            return None

    return None


def _parse_cuda_device_index(device: str) -> int:
    if ":" in device:
        try:
            return int(device.split(":", 1)[1])
        except ValueError:
            return 0
    return 0


def get_gpu_memory_info(device: str = "cuda") -> Optional[Tuple[float, float]]:
    """查询目标 CUDA 设备的 (free_mb, total_mb)；仅限隔离 worker 子进程内调用。"""
    if not device.startswith("cuda"):
        return None
    try:
        import torch

        if not torch.cuda.is_available():
            return None
        idx = _parse_cuda_device_index(device)
        free_bytes, total_bytes = torch.cuda.mem_get_info(idx)
        mb = 1024.0 * 1024.0
        return round(free_bytes / mb, 2), round(total_bytes / mb, 2)
    except Exception:  # noqa: BLE001
        return None


def reset_gpu_peak_memory_stats(device: str = "cuda") -> None:
    """在加载模型前清零目标 CUDA 设备的峰值显存计数器（仅限子进程内调用）。"""
    if not device.startswith("cuda"):
        return
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.reset_peak_memory_stats(_parse_cuda_device_index(device))
    except Exception:  # noqa: BLE001
        pass


def get_gpu_peak_vram_mb(device: str = "cuda") -> Optional[float]:
    """读取目标 CUDA 设备本进程峰值显存占用（MB，取 allocated 与 reserved 的较大值）。"""
    if not device.startswith("cuda"):
        return None
    try:
        import torch

        if not torch.cuda.is_available():
            return None
        idx = _parse_cuda_device_index(device)
        alloc = int(torch.cuda.max_memory_allocated(idx))
        reserved = int(torch.cuda.max_memory_reserved(idx))
        peak = max(alloc, reserved)
        return round(float(peak) / (1024.0 * 1024.0), 2)
    except Exception:  # noqa: BLE001
        return None


def compute_throughput_metrics(
    note_count: int,
    build_seconds: float,
    *,
    target_notes: int = 4000,
) -> Tuple[Optional[float], Optional[float]]:
    """计算建索引吞吐（篇/秒）与折算到目标规模（默认 4,000 篇）的预计重建秒数（纯函数）。"""
    if note_count <= 0 or build_seconds <= 0.0:
        return None, None
    notes_per_sec = note_count / build_seconds
    est_target = target_notes / notes_per_sec
    return round(notes_per_sec, 4), round(est_target, 2)


@dataclass(frozen=True)
class ModelCacheSnapshot:
    """单个候选模型运行前后的缓存目录快照，用于精准识别本轮新下载目录。"""

    model_id: str
    hf_cache_dir: Path
    hf_existed_before: bool
    local_model_dir: Path
    local_existed_before: bool


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        if path.is_file() or path.is_symlink():
            return path.lstat().st_size
        for root, _dirs, files in os.walk(path):
            root_path = Path(root)
            for fname in files:
                try:
                    total += (root_path / fname).lstat().st_size
                except OSError:
                    continue
    except OSError:
        return 0
    return total


def _is_direct_child_without_escape(
    candidate: Path, allowed_parent: Path, expected_name: str
) -> bool:
    """严格校验待删路径是允许缓存根目录的直接子目录，且无符号链接逃逸。"""
    if candidate.name != expected_name:
        return False
    if candidate.is_symlink():
        return False
    try:
        resolved_parent = allowed_parent.resolve()
        resolved_candidate = candidate.resolve()
        return (
            resolved_candidate.parent == resolved_parent
            and resolved_candidate.name == expected_name
        )
    except OSError:
        return False


def resolve_protected_models(
    *,
    baseline_models: Iterable[str] = (),
    extra_protected: Iterable[str] = (),
    kb_base_dir: Optional[Path] = None,
) -> Set[str]:
    """只读收集受保护的生产与基线模型集合（绝不写入任何 ~/.zettelkasten 文件）。

    当当前知识库配置为 ``auto`` 或空时，同时保护内置默认模型（BAAI/bge-m3、BAAI/bge-small-zh-v1.5）；
    同时只读读取 ``<kb>/.zk/index_state.json`` 中记录的线上已索引模型。
    """
    protected: Set[str] = {m.strip() for m in baseline_models if isinstance(m, str) and m.strip()}
    protected.update(m.strip() for m in extra_protected if isinstance(m, str) and m.strip())

    kb_dir: Optional[Path] = None
    try:
        from ..config import ZKConfig, get_default_kb_path

        kb_dir = kb_base_dir if kb_base_dir is not None else get_default_kb_path()
    except Exception as exc:  # noqa: BLE001
        logger.debug("解析默认知识库目录失败，回落保护内置默认模型: %s", exc)
        protected.update(_DEFAULT_PROTECTED_MODELS)
        return protected

    # 1. 独立只读解析 <kb_dir>/.zk/config.yaml（容忍空文件或畸形 YAML，绝不阻断后续 index_state 读取）
    config_loaded_explicit = False
    try:
        import yaml

        cfg_file = kb_dir / ".zk" / "config.yaml"
        if cfg_file.is_file():
            raw_cfg = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
            if isinstance(raw_cfg, Mapping):
                configured = raw_cfg.get("embedding_model")
                if (
                    isinstance(configured, str)
                    and configured.strip()
                    and configured.strip().lower() != "auto"
                ):
                    protected.add(configured.strip())
                    config_loaded_explicit = True
    except Exception as exc:  # noqa: BLE001
        logger.debug("只读解析 %s/.zk/config.yaml 失败: %s", kb_dir, exc)

    if not config_loaded_explicit:
        protected.update(_DEFAULT_PROTECTED_MODELS)

    # 2. 独立只读解析 <kb_dir>/.zk/index_state.json 中已落盘的线上模型
    try:
        from ..index_state import extract_index_fingerprint, load_index_state

        state = load_index_state(ZKConfig.for_kb(kb_dir))
        if state:
            fp = extract_index_fingerprint(state)
            if fp.embedding_model:
                protected.add(fp.embedding_model)
    except Exception as exc:  # noqa: BLE001
        logger.debug("只读解析 %s/.zk/index_state.json 失败: %s", kb_dir, exc)

    return protected


def snapshot_model_cache_state(
    model_ids: Iterable[str],
    *,
    hf_hub_cache: Optional[Path] = None,
    local_model_root: Optional[Path] = None,
) -> Dict[str, ModelCacheSnapshot]:
    """在评测开始前记录每个候选模型在 HF Hub 与本地 .models 目录的存在状态。"""
    from ..model_downloader import (
        _LOCAL_MODEL_DIR,
        _resolve_hf_hub_cache_dir,
        _safe_model_name,
    )

    resolved_hf = _resolve_hf_hub_cache_dir(hf_hub_cache)
    resolved_local = local_model_root if local_model_root is not None else _LOCAL_MODEL_DIR

    snapshots: Dict[str, ModelCacheSnapshot] = {}
    for mid in model_ids:
        safe = _safe_model_name(mid)
        hf_dir = resolved_hf / f"models--{safe}"
        loc_dir = resolved_local / safe
        snapshots[mid] = ModelCacheSnapshot(
            model_id=mid,
            hf_cache_dir=hf_dir,
            hf_existed_before=hf_dir.exists(),
            local_model_dir=loc_dir,
            local_existed_before=loc_dir.exists(),
        )
    return snapshots


def cleanup_unselected_caches(
    snapshots: Mapping[str, ModelCacheSnapshot],
    verdicts: Mapping[str, str],
    *,
    protected_models: Collection[str],
    hf_hub_cache: Optional[Path] = None,
    local_model_root: Optional[Path] = None,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """安全清理本轮新下载且未入选模型的权重缓存（4 重防误删护栏）。

    仅清理同时满足以下条件的精确单模型目录：
    1. 目标模型不在 ``protected_models`` 中（非基线、非当前生产模型、非内置保护模型）；
    2. 目标模型的最终 verdict 为 ``keep_current`` 或 ``incompatible``（永久保留 ``recommend_switch`` 与 ``needs_manual_review``）；
    3. 该目录在本轮评测启动前不存在（``existed_before == False``），且现在存在；
    4. 规范化解析后的路径严格为允许缓存根目录的直接子目录，无符号链接逃逸。
    """
    from ..model_downloader import (
        _LOCAL_MODEL_DIR,
        _resolve_hf_hub_cache_dir,
        _safe_model_name,
    )

    resolved_hf = _resolve_hf_hub_cache_dir(hf_hub_cache)
    resolved_local = local_model_root if local_model_root is not None else _LOCAL_MODEL_DIR
    protected_set = set(protected_models)

    per_model: Dict[str, Dict[str, Any]] = {}
    total_reclaimed = 0
    total_removed_dirs = 0
    errors: List[str] = []

    for model_id, snap in snapshots.items():
        verdict = verdicts.get(model_id, "incompatible")
        safe = _safe_model_name(model_id)
        entry: Dict[str, Any] = {
            "attempted": False,
            "removed_paths": [],
            "reclaimed_bytes": 0,
            "skipped_reason": None,
        }

        if model_id in protected_set:
            entry["skipped_reason"] = "protected_model"
            per_model[model_id] = entry
            continue

        if verdict not in ("keep_current", "incompatible"):
            entry["skipped_reason"] = f"retained_verdict:{verdict}"
            per_model[model_id] = entry
            continue

        targets: List[Tuple[Path, Path, str]] = []
        if not snap.hf_existed_before and snap.hf_cache_dir.exists():
            targets.append((snap.hf_cache_dir, resolved_hf, f"models--{safe}"))
        if not snap.local_existed_before and snap.local_model_dir.exists():
            targets.append((snap.local_model_dir, resolved_local, safe))

        if not targets:
            entry["skipped_reason"] = (
                "preexisting_cache_preserved"
                if (snap.hf_existed_before or snap.local_existed_before)
                else "no_new_cache_created"
            )
            per_model[model_id] = entry
            continue

        entry["attempted"] = True
        for target_path, allowed_parent, expected_name in targets:
            if not _is_direct_child_without_escape(target_path, allowed_parent, expected_name):
                msg = f"拒绝清理越界或符号链接缓存路径: {target_path}"
                errors.append(msg)
                logger.warning(msg)
                continue
            size_bytes = _dir_size_bytes(target_path)
            try:
                shutil.rmtree(target_path)
                entry["removed_paths"].append(str(target_path))
                entry["reclaimed_bytes"] += size_bytes
                total_reclaimed += size_bytes
                total_removed_dirs += 1
            except OSError as exc:
                msg = f"清理模型 {model_id} 缓存 {target_path} 失败: {exc}"
                errors.append(msg)
                logger.warning(msg)

        per_model[model_id] = entry

    summary = {
        "enabled": True,
        "removed_dir_count": total_removed_dirs,
        "reclaimed_bytes": total_reclaimed,
        "reclaimed_mb": round(total_reclaimed / (1024.0 * 1024.0), 2),
        "protected_models": sorted(protected_set),
        "errors": errors,
    }
    return per_model, summary
