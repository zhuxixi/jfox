"""挂载目录过滤规则与标准 frontmatter 笔记解析（#536）。

核心契约：
- 支持任意自定义子目录布局（如 shared/、hosts/laptop/、notes/permanent/）；
- 固定排除内部目录（.git、.zk、bookshelf）；
- exclude（黑名单）优先于 include（白名单）；
- 仅解析带合法 jfox YAML frontmatter（含非空 id）的 .md 文件，无 frontmatter
  杂项文档（如 README.md）安全跳过，不污染索引。
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
from pathlib import Path, PurePosixPath
from typing import List, Optional, Sequence, Tuple

from ..models import Note
from ..note_index import _parse_frontmatter_only

# 固定排除的顶级/任意层级内部目录名（绝不进入挂载索引）
_ALWAYS_EXCLUDED_DIRS = frozenset({".git", ".zk", "bookshelf"})

_REMOTE_GIT_URL_RE = re.compile(
    r"^(https?://|ssh://|git://|file://|[^/\s]+@[^:\s]+:)",
    re.IGNORECASE,
)


def is_remote_git_url(source: str) -> bool:
    """判断来源字符串是否为远端 Git URL（含 scp 风格 git@host:owner/repo）。"""
    s = source.strip()
    if not s:
        return False
    # 排除 Windows 盘符路径（如 C:\repo 或 C:/repo）
    if len(s) >= 2 and s[1] == ":" and s[0].isalpha():
        return False
    return bool(_REMOTE_GIT_URL_RE.match(s))


def normalize_rel_posix(path: str) -> str:
    """将相对路径规范化为 POSIX 形式（去前导 ./ 与重复斜杠）。"""
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    return str(PurePosixPath(cleaned)) if cleaned else ""


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """将支持 ** 递归通配的 POSIX glob 转为完整匹配正则。"""
    pat = normalize_rel_posix(pattern)
    if pat.endswith("/"):
        pat = pat + "**"
    i = 0
    n = len(pat)
    parts: List[str] = ["^"]
    while i < n:
        ch = pat[i]
        if ch == "*":
            if i + 1 < n and pat[i + 1] == "*":
                # **/ 匹配零或多级目录
                if i + 2 < n and pat[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                else:
                    parts.append(".*")
                    i += 2
            else:
                parts.append("[^/]*")
                i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        elif ch == "[":
            end = pat.find("]", i + 1)
            if end == -1:
                parts.append(re.escape(ch))
                i += 1
            else:
                parts.append(fnmatch.translate(pat[i : end + 1]).removesuffix(r"\Z"))
                i = end + 1
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def _match_any_pattern(rel_posix: str, patterns: Sequence[str]) -> bool:
    for raw in patterns:
        if not raw or not raw.strip():
            continue
        if _glob_to_regex(raw).match(rel_posix):
            return True
    return False


def match_mount_path(
    rel_posix: str,
    include_patterns: Sequence[str] = (),
    exclude_patterns: Sequence[str] = (),
) -> bool:
    """判断源目录内的相对 POSIX 路径是否应纳入挂载索引（纯函数）。"""
    norm = normalize_rel_posix(rel_posix)
    if not norm or norm == ".":
        return False

    # 仅索引 Markdown 文件
    if not norm.lower().endswith(".md"):
        return False

    # 固定排除 .git / .zk / bookshelf 内部目录
    path_parts = PurePosixPath(norm).parts
    if any(part in _ALWAYS_EXCLUDED_DIRS for part in path_parts[:-1]):
        return False

    # exclude 黑名单优先
    if exclude_patterns and _match_any_pattern(norm, exclude_patterns):
        return False

    # include 为空表示全放行；非空需至少命中一条
    if include_patterns:
        return _match_any_pattern(norm, include_patterns)

    return True


def compute_filter_signature(
    include_patterns: Sequence[str] = (),
    exclude_patterns: Sequence[str] = (),
) -> str:
    """计算过滤规则的确定性指纹，用于检测用户是否修改过 include/exclude。"""
    inc = sorted({normalize_rel_posix(p) for p in include_patterns if p and p.strip()})
    exc = sorted({normalize_rel_posix(p) for p in exclude_patterns if p and p.strip()})
    payload = f"inc={inc!r}|exc={exc!r}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def file_sha256(filepath: Path) -> str:
    """计算文件内容 sha256 十六进制摘要。"""
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def iter_mounted_markdown_files(
    source_root: Path,
    include_patterns: Sequence[str] = (),
    exclude_patterns: Sequence[str] = (),
    errors_out: Optional[List[str]] = None,
) -> List[Tuple[str, Path]]:
    """递归遍历源目录中通过过滤规则的全部 .md 文件，按相对 POSIX 路径排序返回。

    不跟随目录符号链接以防循环；遍历中直接剪枝 .git/.zk/bookshelf 提升大仓性能。
    若提供 errors_out，则通过 os.walk(onerror=...) 收集遍历期间的权限/IO 错误（#622 fail-closed）。
    """
    root = source_root.expanduser().resolve()
    if not root.is_dir():
        return []

    def _on_walk_error(exc: OSError) -> None:
        if errors_out is not None:
            target = getattr(exc, "filename", None) or str(root)
            errors_out.append(f"{target}: {exc}")

    matched: List[Tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_on_walk_error):
        # 原地剪枝内部目录，避免深入 .git 或 4GB bookshelf
        dirnames[:] = sorted(d for d in dirnames if d not in _ALWAYS_EXCLUDED_DIRS)
        current_dir = Path(dirpath)
        for fname in sorted(filenames):
            if not fname.lower().endswith(".md"):
                continue
            full_path = current_dir / fname
            try:
                rel_posix = full_path.relative_to(root).as_posix()
            except ValueError:
                continue
            if match_mount_path(rel_posix, include_patterns, exclude_patterns):
                matched.append((rel_posix, full_path))

    matched.sort(key=lambda pair: pair[0])
    return matched


def load_mounted_note(filepath: Path) -> Optional[Note]:
    """严格解析标准 jfox frontmatter 笔记；无合法 frontmatter 或缺 id 返回 None 安全跳过。"""
    fm = _parse_frontmatter_only(filepath)
    if fm is None or not fm.get("id"):
        return None
    try:
        content = filepath.read_text(encoding="utf-8-sig")
        note = Note.from_markdown(content, filepath=filepath)
        if not note.id:
            return None
        return note
    except Exception:  # noqa: BLE001 - 非法或半成品 Markdown 安全跳过，不中断整仓同步
        return None
