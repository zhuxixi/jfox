#!/usr/bin/env python3
"""
jfox release 兼容包装脚本（#734）

正式编排与实现已升格至 `scripts/release.py`。本文件保留向后兼容的 CLI 与
模块导出（供历史调用及 `tests/unit/test_release_helper*.py` 使用）。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
_RELEASE_SCRIPT = PROJECT_ROOT / "scripts" / "release.py"


def _load_release_module():
    spec = importlib.util.spec_from_file_location("jfox_release_core", _RELEASE_SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载发版核心脚本: {_RELEASE_SCRIPT}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_core = _load_release_module()
_orig_functional_commits = _core.functional_commits_since_last_tag
_orig_changelog_top_prs = _core.changelog_top_prs

# 向后兼容的模块级导出（含供 unittest.mock.patch 注入的钩子）
_git = _core._git
_repo_has_v_tag = _core._repo_has_v_tag
output_json = _core.output_json
output_error = _core.output_error
parse_bump = _core.parse_bump
generate_changelog = _core.generate_changelog
summarize_entries = _core.summarize_entries


def functional_commits_since_last_tag(root: Path) -> list[str]:
    """透传至 scripts/release.py（支持单测对本模块 `_git` 的 patch 注入）。"""
    orig_git = _core._git
    _core._git = _git
    try:
        return _orig_functional_commits(root)
    finally:
        _core._git = orig_git


def changelog_top_prs(root: Path) -> set[int]:
    """透传至 scripts/release.py。"""
    return _orig_changelog_top_prs(root)


def verify(root: Path | None = None) -> dict:
    """透传至 scripts/release.py（支持单测对本模块函数的 patch 注入）。"""
    orig_func = _core.functional_commits_since_last_tag
    orig_prs = _core.changelog_top_prs
    orig_git = _core._git
    _core.functional_commits_since_last_tag = (
        lambda r, ref="HEAD": functional_commits_since_last_tag(r)
    )
    _core.changelog_top_prs = lambda r, ref=None, version=None: changelog_top_prs(r)
    _core._git = _git
    try:
        return _core.verify(root)
    finally:
        _core.functional_commits_since_last_tag = orig_func
        _core.changelog_top_prs = orig_prs
        _core._git = orig_git


def main(argv: list[str] | None = None) -> None:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "verify":
        _core.main(["verify", *raw[1:]])
        return
    if not raw:
        output_error("用法: release_helper.py <version|patch|minor|major|verify> [--dry-run]")
    _core.main(["bump", *raw])


if __name__ == "__main__":
    main()
