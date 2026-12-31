"""PyPI 版本探测、语义版本比较与失败冷却纯函数（#747）。"""

from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timedelta
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urlparse

from packaging.version import InvalidVersion, Version

DEFAULT_PYPI_INDEX_URL = "https://pypi.org"
DEFAULT_PACKAGE_NAME = "jfox-cli"


def sanitize_pypi_index_url(raw: Optional[str]) -> str:
    """校验并规范化 PyPI 索引基地址（仅允许 http/https，非法值回落默认官方源）。"""
    if not isinstance(raw, str):
        return DEFAULT_PYPI_INDEX_URL
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return DEFAULT_PYPI_INDEX_URL
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return DEFAULT_PYPI_INDEX_URL
    return cleaned


def _parse_version(raw: Any) -> Optional[Version]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return Version(raw.strip())
    except InvalidVersion:
        return None


def _release_has_active_files(files: Any) -> bool:
    """判断某个 release 版本是否至少包含一个未 yanked 的分发文件。"""
    if not isinstance(files, list) or not files:
        return False
    for entry in files:
        if isinstance(entry, dict) and not bool(entry.get("yanked", False)):
            return True
    return False


def select_latest_pypi_version(
    payload: Mapping[str, Any],
    *,
    allow_prerelease: bool = False,
) -> Optional[str]:
    """从 PyPI JSON API 响应中选择最高可用语义版本（过滤空 release、全 yanked 与默认 pre-release）。"""
    if not isinstance(payload, Mapping):
        return None

    releases = payload.get("releases")
    if isinstance(releases, Mapping) and releases:
        best_ver: Optional[Version] = None
        best_raw: Optional[str] = None
        for ver_str, files in releases.items():
            if not _release_has_active_files(files):
                continue
            parsed = _parse_version(ver_str)
            if parsed is None:
                continue
            if not allow_prerelease and (parsed.is_prerelease or parsed.is_devrelease):
                continue
            if best_ver is None or parsed > best_ver:
                best_ver = parsed
                best_raw = ver_str.strip()
        return best_raw

    # 降级：响应不含 releases 字段时检查 info.version
    info = payload.get("info")
    if isinstance(info, Mapping):
        if bool(info.get("yanked", False)):
            return None
        ver_raw = info.get("version")
        parsed = _parse_version(ver_raw)
        if parsed is None:
            return None
        if not allow_prerelease and (parsed.is_prerelease or parsed.is_devrelease):
            return None
        return str(ver_raw).strip()

    return None


def is_newer_version(current: str, candidate: str) -> bool:
    """判断 candidate 是否严格高于 current（语义版本比较；非法版本返回 False）。"""
    cur_v = _parse_version(current)
    cand_v = _parse_version(candidate)
    if cur_v is None or cand_v is None:
        return False
    return cand_v > cur_v


def is_version_at_least(installed: str, target: str) -> bool:
    """判断 installed 是否大于等于 target（用于升级后版本落地核验）。"""
    inst_v = _parse_version(installed)
    target_v = _parse_version(target)
    if inst_v is None or target_v is None:
        return False
    return inst_v >= target_v


def _parse_iso_datetime(raw: Optional[str]) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.strip())
    except ValueError:
        return None


def is_check_due(
    last_check_at: Optional[str],
    interval_hours: int,
    now: datetime,
) -> bool:
    """判断距离上次检查是否已达到 interval_hours 周期。"""
    prev = _parse_iso_datetime(last_check_at)
    if prev is None:
        return True
    # 兼容 naive 与 aware 时间戳对比
    if (prev.tzinfo is None) != (now.tzinfo is None):
        prev = prev.replace(tzinfo=None)
        now = now.replace(tzinfo=None)
    return (now - prev) >= timedelta(hours=max(1, interval_hours))


def is_in_cooldown(
    timestamp_iso: Optional[str],
    cooldown_hours: int,
    now: datetime,
) -> bool:
    """判断指定时间点是否仍处于 cooldown_hours 冷却窗口内。"""
    ts = _parse_iso_datetime(timestamp_iso)
    if ts is None:
        return False
    if (ts.tzinfo is None) != (now.tzinfo is None):
        ts = ts.replace(tzinfo=None)
        now = now.replace(tzinfo=None)
    elapsed = now - ts
    return timedelta(0) <= elapsed < timedelta(hours=max(1, cooldown_hours))


def prune_expired_blocks(
    blocked_versions: Mapping[str, str],
    cooldown_hours: int,
    now: datetime,
) -> Dict[str, str]:
    """清理已过冷却期的版本记录，返回仍处于冷却期内的映射副本。"""
    active: Dict[str, str] = {}
    for ver, ts in blocked_versions.items():
        if is_in_cooldown(ts, cooldown_hours, now):
            active[ver] = ts
    return active


def is_version_blocked(
    version: str,
    blocked_versions: Mapping[str, str],
    cooldown_hours: int,
    now: datetime,
) -> bool:
    """判断指定目标版本当前是否处于失败冷却期。"""
    ts = blocked_versions.get(version)
    if not ts:
        return False
    return is_in_cooldown(ts, cooldown_hours, now)


def fetch_pypi_metadata(
    package: str = DEFAULT_PACKAGE_NAME,
    *,
    index_base_url: str = DEFAULT_PYPI_INDEX_URL,
    timeout: float = 10.0,
) -> Mapping[str, Any]:
    """通过 PyPI JSON API 只读获取包发布元数据。"""
    base = sanitize_pypi_index_url(index_base_url)
    url = f"{base}/pypi/{package}/json"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "jfox-daemon-auto-upgrade",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("PyPI JSON response is not an object")
    return data
