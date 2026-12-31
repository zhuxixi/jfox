"""长文本长度分桶动态批调度、CUDA OOM 迭代拆半重试与显存缓存回收（#776）。

本模块严格保持零重依赖：顶层不导入 ``torch``、``numpy`` 或 ``sentence_transformers``，
以守住 CLI 延迟导入（#678）与精简安装软依赖降级（#519）。所有调度、预算解析、
OOM 识别、拆半状态机与显存回收判定均为纯函数，可在无 GPU 的 Fast CI 中完整单测。
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Tuple, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

# 默认短文本保序阈值与空闲 CUDA 缓存回收阈值
DEFAULT_SHORT_BUCKET_CHARS = 1024
DEFAULT_SHORT_FILE_BYTES = 2048
DEFAULT_CUDA_CACHE_IDLE_THRESHOLD_BYTES = 512 * 1024 * 1024  # 512 MiB


class CudaOomSingleItemError(RuntimeError):
    """即使拆半至单篇（batch_size=1）后依然触发 CUDA OOM。"""


@dataclass(frozen=True)
class EncodeBudget:
    """批量文本编码的硬件自适应切批预算（不可变纯数据契约）。

    同时约束线性补零面积 ``B * max_len <= max_padded_chars``（控制 FFN/QKV 激活）
    与二次注意力开销 ``B * max_len^2 <= max_quadratic_score``（控制 self-attention
    O(B * L^2) 激活峰值），确保短笔记高吞吐成批、长笔记自动缩批或单篇隔离。
    """

    max_batch_size: int = 32
    max_padded_chars: int = 32_000
    max_quadratic_score: int = 64_000_000
    short_bucket_threshold: int = DEFAULT_SHORT_BUCKET_CHARS
    max_seq_chars: Optional[int] = None


def _validate_positive_int(value: int, name: str) -> int:
    """校验正整数参数，排除 bool 与非正数。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be at least 1")
    return value


def resolve_encode_budget(
    device: Optional[str],
    *,
    free_vram_mb: Optional[int] = None,
    max_batch_size: int = 32,
    max_seq_length: Optional[int] = None,
) -> EncodeBudget:
    """按运行时硬件能力（设备类型、可用显存与模型上下文上限）解析批预算（纯函数）。

    不写死主机名或具体显卡型号：
    - CUDA >= 12 GiB 可用显存：高吞吐档（短文满批 32，>=10K 字符单篇隔离）；
    - CUDA 6–12 GiB 可用显存：均衡档；
    - CUDA < 6 GiB 可用显存：低显存保护档；
    - CUDA 但未上报可用显存（如旧版 daemon）：保守安全 GPU 档；
    - CPU / 其他 / 未知设备：保守安全默认档（短文保持满批，长文自动缩批防内存尖峰）。
    """
    bs = _validate_positive_int(max_batch_size, "max_batch_size")

    max_seq_chars: Optional[int] = None
    if (
        isinstance(max_seq_length, int)
        and not isinstance(max_seq_length, bool)
        and max_seq_length > 0
    ):
        max_seq_chars = max_seq_length * 4

    dev_norm = device.strip().lower() if isinstance(device, str) else ""
    valid_free_mb = (
        free_vram_mb
        if isinstance(free_vram_mb, int)
        and not isinstance(free_vram_mb, bool)
        and free_vram_mb >= 0
        else None
    )

    if dev_norm.startswith("cuda"):
        if valid_free_mb is not None and valid_free_mb >= 12_288:
            return EncodeBudget(
                max_batch_size=bs,
                max_padded_chars=36_000,
                max_quadratic_score=100_000_000,
                max_seq_chars=max_seq_chars,
            )
        if valid_free_mb is not None and valid_free_mb >= 6_144:
            return EncodeBudget(
                max_batch_size=bs,
                max_padded_chars=24_000,
                max_quadratic_score=50_000_000,
                max_seq_chars=max_seq_chars,
            )
        if valid_free_mb is not None:
            return EncodeBudget(
                max_batch_size=bs,
                max_padded_chars=16_000,
                max_quadratic_score=25_000_000,
                max_seq_chars=max_seq_chars,
            )
        # CUDA 设备但未获知 free_vram_mb：回落保守安全 GPU 档
        return EncodeBudget(
            max_batch_size=bs,
            max_padded_chars=24_000,
            max_quadratic_score=48_000_000,
            max_seq_chars=max_seq_chars,
        )

    # CPU / MPS / 未知设备：保持短文满批兼容，长文平滑缩批
    return EncodeBudget(
        max_batch_size=bs,
        max_padded_chars=32_000,
        max_quadratic_score=64_000_000,
        max_seq_chars=max_seq_chars,
    )


def _effective_length(raw_len: int, max_seq_chars: Optional[int]) -> int:
    """将原始字符长度规整为非负整数，并在已知模型上下文截断上限时封顶。"""
    length = max(0, raw_len)
    if max_seq_chars is not None and max_seq_chars > 0:
        return min(length, max_seq_chars)
    return length


def plan_length_bucketed_batches(
    items: Sequence[T],
    length_fn: Callable[[T], int],
    budget: EncodeBudget,
) -> List[List[Tuple[int, T]]]:
    """按长度粗分桶并基于双预算动态切批，返回 ``[(orig_idx, item), ...]`` 批次列表（纯函数）。

    排序策略：
    - 有效长度 ``<= budget.short_bucket_threshold``（默认 1,024 字符）的元素归入短桶并
      借助 Python 稳定排序严格保留原始相对顺序；
    - 超过阈值的长文本按有效长度升序排在末尾，相近篇幅成批、超长笔记自动单篇隔离。
    """
    max_bs = _validate_positive_int(budget.max_batch_size, "budget.max_batch_size")
    max_padded = _validate_positive_int(budget.max_padded_chars, "budget.max_padded_chars")
    max_quad = _validate_positive_int(budget.max_quadratic_score, "budget.max_quadratic_score")

    if not items:
        return []

    indexed: List[Tuple[int, T, int, int]] = []
    short_limit = max(0, int(budget.short_bucket_threshold))
    for orig_idx, item in enumerate(items):
        eff_len = _effective_length(int(length_fn(item)), budget.max_seq_chars)
        bucket_id = 0 if eff_len <= short_limit else 1
        indexed.append((orig_idx, item, eff_len, bucket_id))

    indexed.sort(key=lambda entry: (0, 0) if entry[3] == 0 else (1, entry[2]))

    batches: List[List[Tuple[int, T]]] = []
    current: List[Tuple[int, T]] = []
    current_max_len = 0
    current_bucket: Optional[int] = None

    for orig_idx, item, eff_len, bucket_id in indexed:
        cand_count = len(current) + 1
        cand_max_len = max(current_max_len, eff_len)
        cost_len = max(cand_max_len, 1)

        if current and (
            current_bucket != bucket_id
            or cand_count > max_bs
            or cand_count * cost_len > max_padded
            or cand_count * cost_len * cost_len > max_quad
        ):
            batches.append(current)
            current = [(orig_idx, item)]
            current_max_len = eff_len
            current_bucket = bucket_id
        else:
            current.append((orig_idx, item))
            current_max_len = cand_max_len
            current_bucket = bucket_id

    if current:
        batches.append(current)

    return batches


def restore_ordered_results(
    planned_batches: Sequence[Sequence[Tuple[int, Any]]],
    batch_outputs: Sequence[Sequence[T]],
) -> List[T]:
    """将分桶重排后的编码结果按 ``orig_idx`` 精确还原为输入顺序（纯函数）。"""
    total = sum(len(b) for b in planned_batches)
    if len(planned_batches) != len(batch_outputs):
        raise ValueError(
            f"batch count mismatch: planned={len(planned_batches)}, outputs={len(batch_outputs)}"
        )
    restored: List[Any] = [None] * total
    for batch_meta, outputs in zip(planned_batches, batch_outputs):
        if len(batch_meta) != len(outputs):
            raise ValueError(
                f"batch item count mismatch: planned={len(batch_meta)}, outputs={len(outputs)}"
            )
        for (orig_idx, _), value in zip(batch_meta, outputs):
            restored[orig_idx] = value
    return restored


def sort_note_files_by_size_bucket(
    note_files: Sequence[Path],
    *,
    short_bytes: int = DEFAULT_SHORT_FILE_BYTES,
) -> List[Path]:
    """按文件字节数粗分桶排序：``<= short_bytes`` 保持原序，超出部分按字节升序排尾。

    单个文件 ``stat()`` 失败（权限/已消失）时回退至短桶 ``(0, 0)``，绝不中断调用方枚举流程。
    """
    threshold = max(0, int(short_bytes))

    def _key(path: Path) -> Tuple[int, int]:
        try:
            size = path.stat().st_size
        except OSError:
            return (0, 0)
        return (0, 0) if size <= threshold else (1, size)

    return sorted(note_files, key=_key)


def sort_notes_by_length_bucket(
    notes: Sequence[T],
    length_fn: Callable[[T], int],
    *,
    short_chars: int = DEFAULT_SHORT_BUCKET_CHARS,
) -> List[T]:
    """按笔记文本字符数粗分桶排序：``<= short_chars`` 保持原序，长笔记按长度升序排尾。"""
    threshold = max(0, int(short_chars))

    def _key(note: T) -> Tuple[int, int]:
        length = max(0, int(length_fn(note)))
        return (0, 0) if length <= threshold else (1, length)

    return sorted(notes, key=_key)


def is_cuda_oom_error(exc: BaseException) -> bool:
    """无 ``torch`` 依赖识别 CUDA / GPU 显存溢出异常（纯函数）。

    注意：对已终态的 ``CudaOomSingleItemError`` 返回 False，防止内外两层
    ``encode_with_oom_backoff`` 对已经拆到单篇失败的请求重复拆分。
    """
    if isinstance(exc, CudaOomSingleItemError):
        return False

    for cls in type(exc).__mro__:
        if cls.__name__ == "OutOfMemoryError":
            return True

    if isinstance(exc, RuntimeError):
        msg = str(exc).lower()
        if any(
            marker in msg
            for marker in (
                "cuda out of memory",
                "hip out of memory",
                "cudnn_status_alloc_failed",
                "cublas_status_alloc_failed",
            )
        ):
            return True
        if "out of memory" in msg and any(
            gpu_kw in msg for gpu_kw in ("cuda", "gpu", "vram", "cublas", "cudnn")
        ):
            return True

    return False


def encode_with_oom_backoff(
    texts: Sequence[str],
    *,
    batch_size: int,
    encode_fn: Callable[
        [List[str], int, Optional[List[Optional[str]]], Optional[List[str]]],
        Any,
    ],
    clear_cache_fn: Optional[Callable[[], None]] = None,
    titles: Optional[Sequence[Optional[str]]] = None,
    contents: Optional[Sequence[str]] = None,
    is_retryable_fn: Callable[[BaseException], bool] = is_cuda_oom_error,
    on_oom_split: Optional[Callable[[int, int, int, BaseException], None]] = None,
) -> Tuple[Any, bool]:
    """显式栈迭代式二分拆半 OOM 重试状态机（纯逻辑，无 torch 依赖）。

    遇到可重试显存溢出时：
    1. 先调用 ``clear_cache_fn()`` 释放 PyTorch 碎片/空闲缓存；
    2. 若当前分片长度 > 1，拆为左右两半（保持严格原序）并压栈重试，
       避免重算已成功半区；
    3. 若拆到单篇（len == 1）依然 OOM，抛出 ``CudaOomSingleItemError``；
    4. 非 OOM 业务或参数异常零重试直接上抛。

    Returns:
        ``(embeddings, had_oom)`` 二元组。
    """
    bs = _validate_positive_int(batch_size, "batch_size")
    text_list = list(texts)
    title_list = list(titles) if titles is not None else None
    content_list = list(contents) if contents is not None else None

    if not text_list:
        return encode_fn([], bs, title_list, content_list), False

    # 显式栈保存 (start, end, current_batch_size)，首次尝试原样透传 caller 的 batch_size
    stack: List[Tuple[int, int, int]] = [(0, len(text_list), bs)]
    parts: List[Any] = []
    had_oom = False

    while stack:
        start, end, cur_bs = stack.pop()
        sub_texts = text_list[start:end]
        sub_titles = title_list[start:end] if title_list is not None else None
        sub_contents = content_list[start:end] if content_list is not None else None

        try:
            part = encode_fn(sub_texts, cur_bs, sub_titles, sub_contents)
        except Exception as exc:
            if not is_retryable_fn(exc):
                raise

            had_oom = True
            if clear_cache_fn is not None:
                try:
                    clear_cache_fn()
                except Exception as cache_exc:  # noqa: BLE001
                    logger.debug("清理 CUDA 缓存失败（已忽略）: %s", cache_exc)

            seg_len = end - start
            if seg_len <= 1:
                text_chars = len(sub_texts[0]) if sub_texts else 0
                raise CudaOomSingleItemError(
                    f"CUDA out of memory even at batch_size=1 (text_chars={text_chars}): {exc}"
                ) from exc

            mid = start + seg_len // 2
            left_len = mid - start
            right_len = end - mid
            left_bs = max(1, min(cur_bs, left_len))
            right_bs = max(1, min(cur_bs, right_len))
            if on_oom_split is not None:
                on_oom_split(seg_len, left_len, right_len, exc)

            # 先压右半再压左半，确保弹栈顺序严格从左到右与输入一一对应
            stack.append((mid, end, right_bs))
            stack.append((start, mid, left_bs))
            continue

        parts.append(part)

    if len(parts) == 1:
        return parts[0], had_oom

    import numpy as np

    return np.concatenate([np.asarray(p) for p in parts], axis=0), had_oom


def should_release_cuda_cache(
    allocated_bytes: int,
    reserved_bytes: int,
    *,
    had_oom: bool = False,
    idle_threshold_bytes: int = DEFAULT_CUDA_CACHE_IDLE_THRESHOLD_BYTES,
) -> bool:
    """判定编码后是否应调用 ``torch.cuda.empty_cache()`` 归还闲置显存池（纯函数）。"""
    if had_oom:
        return True
    if reserved_bytes <= allocated_bytes:
        return False
    return (reserved_bytes - allocated_bytes) >= max(0, int(idle_threshold_bytes))


def _parse_cuda_device_index(device: Optional[str]) -> Optional[int]:
    """从设备字符串解析 CUDA 设备索引；非 CUDA 返回 None。"""
    if not isinstance(device, str):
        return None
    norm = device.strip().lower()
    if not norm.startswith("cuda"):
        return None
    if ":" not in norm:
        return 0
    try:
        idx = int(norm.split(":", 1)[1])
        return idx if idx >= 0 else None
    except ValueError:
        return None


def _get_loaded_torch(*, allow_import: bool = False) -> Any:
    """获取 torch 模块；默认仅复用已加载模块，避免破坏 #678 CLI 懒加载契约。"""
    mod = sys.modules.get("torch")
    if mod is not None:
        return mod
    if not allow_import:
        return None
    try:
        import torch

        return torch
    except Exception:  # noqa: BLE001
        return None


def query_cuda_memory_mb(
    device: Optional[str],
    *,
    allow_import: bool = False,
) -> Tuple[Optional[int], Optional[int]]:
    """查询目标 CUDA 设备的 (free_mb, total_mb)；非 CUDA 或不可用返回 (None, None)。"""
    idx = _parse_cuda_device_index(device)
    if idx is None:
        return None, None
    torch = _get_loaded_torch(allow_import=allow_import)
    if torch is None:
        return None, None
    try:
        if not torch.cuda.is_available():
            return None, None
        free_bytes, total_bytes = torch.cuda.mem_get_info(idx)
        return int(free_bytes // (1024 * 1024)), int(total_bytes // (1024 * 1024))
    except Exception:  # noqa: BLE001
        return None, None


def clear_cuda_cache(device: Optional[str] = "cuda") -> bool:
    """释放当前已加载 torch 的 CUDA 闲置缓存池（非 CUDA / 无 torch 时静默空操作）。"""
    if device is not None and _parse_cuda_device_index(device) is None:
        return False
    torch = _get_loaded_torch(allow_import=False)
    if torch is None:
        return False
    try:
        if not torch.cuda.is_available():
            return False
        torch.cuda.empty_cache()
        return True
    except Exception:  # noqa: BLE001
        return False


def maybe_release_cuda_cache(
    device: Optional[str],
    *,
    had_oom: bool = False,
    idle_threshold_bytes: int = DEFAULT_CUDA_CACHE_IDLE_THRESHOLD_BYTES,
) -> bool:
    """按需释放 CUDA 缓存池：OOM 恢复后或闲置保留显存达阈值时调用 ``empty_cache()``。"""
    idx = _parse_cuda_device_index(device)
    if idx is None:
        return False
    torch = _get_loaded_torch(allow_import=False)
    if torch is None:
        return False
    try:
        if not torch.cuda.is_available():
            return False
        allocated = int(torch.cuda.memory_allocated(idx))
        reserved = int(torch.cuda.memory_reserved(idx))
        if should_release_cuda_cache(
            allocated,
            reserved,
            had_oom=had_oom,
            idle_threshold_bytes=idle_threshold_bytes,
        ):
            torch.cuda.empty_cache()
            logger.debug(
                "已释放 CUDA 空闲缓存池 (device=%s, allocated=%.1f MiB, reserved=%.1f MiB, had_oom=%s)",
                device,
                allocated / (1024 * 1024),
                reserved / (1024 * 1024),
                had_oom,
            )
            return True
        return False
    except Exception:  # noqa: BLE001
        return False
