#!/usr/bin/env python3
"""
jfox 确定性发版编排脚本（#734）

职责：
1. 纯逻辑与校验：版本号计算（auto/patch/minor/major/X.Y.Z）、防空发版守卫、
   CHANGELOG 生成与历史 `## [Unreleased]` 清理、发布窗口期 `verify` 漂移核对、
   纯发版 PR 文件集校验与 CI checks 状态判定。
2. 确定性全链路闭环（`run` 子命令）：在临时隔离 worktree 中更新四文件、
   跑本地极速 lint/build、推送分支开 PR、等待快速 CI 绿灯后 squash 合并、
   拉取精确 `mergeCommit` SHA 跑 `verify` 并锁定 `--target <merge_sha>` 创建
   GitHub Release，自动触发 `.github/workflows/publish.yml` 推送 PyPI。

用法：
    uv run python scripts/release.py check [--bump auto|patch|minor|major|X.Y.Z] [--no-fetch]
    uv run python scripts/release.py bump <auto|patch|minor|major|X.Y.Z> [--dry-run] [--root DIR]
    uv run python scripts/release.py verify [--ref REF] [--version X.Y.Z] [--root DIR]
    uv run python scripts/release.py run [--bump auto|patch|minor|major|X.Y.Z] [--dry-run] [--force]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
REPO_SLUG = "zhuxixi/jfox"

ALLOWED_RELEASE_FILES: frozenset[str] = frozenset(
    {"pyproject.toml", "jfox/__init__.py", "uv.lock", "CHANGELOG.md"}
)
RELEASE_MODIFIED_FILES: tuple[str, ...] = (
    "pyproject.toml",
    "jfox/__init__.py",
    "uv.lock",
    "CHANGELOG.md",
)
# 自动定时模式下触发发版的实质提交类型（纯 docs/chore/test/refactor 安静跳过）
RELEASABLE_TYPES: frozenset[str] = frozenset({"feat", "fix", "perf"})
# verify 校验覆盖的功能性提交类型（延续 #333 契约）
FUNCTIONAL_TYPES: frozenset[str] = frozenset({"feat", "fix", "refactor", "docs", "perf"})

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
PYPROJECT_VERSION_RE = re.compile(r'^version\s*=\s*"(\d+\.\d+\.\d+)"', re.MULTILINE)
INIT_VERSION_RE = re.compile(r'^__version__\s*=\s*"(\d+\.\d+\.\d+)"', re.MULTILINE)
PYPROJECT_VERSION_LINE_RE = re.compile(r'^\s*version\s*=\s*"\d+\.\d+\.\d+"\s*$')
INIT_VERSION_LINE_RE = re.compile(r'^\s*__version__\s*=\s*"\d+\.\d+\.\d+"\s*$')

CONVENTIONAL_SUBJECT_RE = re.compile(
    r"^(feat|fix|refactor|docs|chore|perf|test|ci|build|style)"
    r"(?:\(([^)]*)\))?(!)?:\s*(.+?)(?:\s*\(#(\d+)\))?$",
    re.IGNORECASE,
)


def _log(msg: str) -> None:
    """将诊断进度写入 stderr，保持 stdout 纯净 JSON。"""
    print(f"[release] {msg}", file=sys.stderr, flush=True)


def output_json(data: dict[str, Any]) -> None:
    """输出结构化 JSON 到 stdout。"""
    print(json.dumps(data, ensure_ascii=False))


def output_error(msg: str, **extra: Any) -> None:
    """输出错误 JSON 并以退出码 1 结束进程。"""
    payload: dict[str, Any] = {"ok": False, "error": msg}
    payload.update(extra)
    output_json(payload)
    sys.exit(1)


# =============================================================================
# 纯函数层（无外部进程或文件系统副作用，100% 单元测试覆盖）
# =============================================================================


def read_version_from_pyproject(content: str) -> str:
    """从 pyproject.toml 文本解析版本号。"""
    match = PYPROJECT_VERSION_RE.search(content)
    if not match:
        raise ValueError("未在 pyproject.toml 中找到 version 字段")
    return match.group(1)


def read_version_from_init(content: str) -> str:
    """从 jfox/__init__.py 文本解析版本号。"""
    match = INIT_VERSION_RE.search(content)
    if not match:
        raise ValueError("未在 jfox/__init__.py 中找到 __version__ 字段")
    return match.group(1)


def parse_bump(arg: str, current: str) -> str:
    """解析版本参数（auto/patch/minor/major 或显式 X.Y.Z），返回下一版本号。

    auto 统一映射为 patch（#734 决策）。非法格式或新版本不大于当前版本时抛 ValueError。
    """
    if not SEMVER_RE.match(current):
        raise ValueError(f"当前版本号格式非法: {current}")

    normalized = arg.strip()
    effective = "patch" if normalized == "auto" else normalized

    if effective in ("patch", "minor", "major"):
        parts = [int(x) for x in current.split(".")]
        if effective == "patch":
            parts[2] += 1
        elif effective == "minor":
            parts[1] += 1
            parts[2] = 0
        elif effective == "major":
            parts[0] += 1
            parts[1] = 0
            parts[2] = 0
        return f"{parts[0]}.{parts[1]}.{parts[2]}"

    if not SEMVER_RE.match(effective):
        raise ValueError(f"无效的版本号或 bump 类型: {arg}（期望 auto/patch/minor/major 或 X.Y.Z）")

    new_parts = [int(x) for x in effective.split(".")]
    cur_parts = [int(x) for x in current.split(".")]
    if new_parts <= cur_parts:
        raise ValueError(f"新版本 {effective} 不大于当前版本 {current}")

    return effective


def classify_commit_subjects(
    subjects: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """将 commit subject 列表解析为 (changelog_entries, releasable_commits)。

    - 跳过 bump version 提交、纯 Merge 提交与 docs(changelog) 维护提交。
    - releasable_commits 仅包含 feat / fix / perf，供 auto 模式防空发版守卫使用。
    """
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    for raw in subjects:
        line = raw.strip()
        if not line:
            continue
        if "bump version" in line.lower():
            continue
        if line.startswith("Merge ") and not any(
            x in line for x in ("feat", "fix", "refactor", "docs", "chore", "perf")
        ):
            continue

        match = CONVENTIONAL_SUBJECT_RE.match(line)
        if match:
            ctype = match.group(1).lower()
            scope = (match.group(2) or "").strip()
            message = match.group(4).strip()
            pr = int(match.group(5)) if match.group(5) else None
            # docs(changelog) 维护提交不纳入新版本段，避免 verify 死循环
            if ctype == "docs" and "changelog" in scope.lower():
                continue
            entry: dict[str, Any] = {
                "type": ctype,
                "scope": scope,
                "message": message,
                "pr": pr,
            }
        else:
            pr_match = re.search(r"\(#(\d+)\)\s*$", line)
            entry = {
                "type": "other",
                "scope": "",
                "message": line,
                "pr": int(pr_match.group(1)) if pr_match else None,
            }

        key = (entry["type"], entry["scope"], entry["message"])
        if key not in seen:
            seen.add(key)
            entries.append(entry)

    releasable = [e for e in entries if e["type"] in RELEASABLE_TYPES]
    return entries, releasable


def decide_release(
    bump: str,
    entries: list[dict[str, Any]],
    releasable: list[dict[str, Any]],
    *,
    force: bool = False,
) -> tuple[bool, str]:
    """防空发版守卫：判定本次是否应执行发版，返回 (should_release, reason)。"""
    if force:
        return True, "forced"
    normalized = bump.strip()
    if normalized == "auto":
        if releasable:
            return True, "has_releasable_commits"
        return False, "no_releasable_commits"
    if entries:
        return True, "explicit_bump_with_commits"
    return False, "no_commits_since_last_tag"


def generate_changelog(
    new_version: str,
    current_version: str,
    entries: list[dict[str, Any]],
    last_tag: str = "",
    *,
    release_date: str | None = None,
) -> str:
    """生成符合 markdownlint（MD022/MD032）规范的 CHANGELOG Markdown 段落。"""
    today = release_date or date.today().isoformat()

    features = [e for e in entries if e["type"] == "feat"]
    fixes = [e for e in entries if e["type"] == "fix"]
    perfs = [e for e in entries if e["type"] == "perf"]
    changes = [e for e in entries if e["type"] not in ("feat", "fix", "perf")]

    lines = [f"## [{new_version}] - {today}", ""]

    def format_entry(e: dict[str, Any]) -> str:
        scope = f"**{e['scope']}**: " if e["scope"] else ""
        pr = f" (#{e['pr']})" if e["pr"] else ""
        return f"- {scope}{e['message']}{pr}"

    if features:
        lines.append("### Features")
        lines.append("")
        lines.extend(format_entry(e) for e in features)
        lines.append("")

    if fixes:
        lines.append("### Fixes")
        lines.append("")
        lines.extend(format_entry(e) for e in fixes)
        lines.append("")

    if perfs:
        lines.append("### Performance")
        lines.append("")
        lines.extend(format_entry(e) for e in perfs)
        lines.append("")

    if changes:
        lines.append("### Changes")
        lines.append("")
        lines.extend(format_entry(e) for e in changes)
        lines.append("")

    tag_prev = last_tag.lstrip("v") if last_tag else current_version
    lines.append(
        f"[{new_version}]: https://github.com/{REPO_SLUG}/compare/v{tag_prev}...v{new_version}"
    )

    return "\n".join(lines)


def strip_unreleased_section(content: str) -> tuple[str, bool]:
    """移除 CHANGELOG.md 中任意位置残留的 `## [Unreleased]` 段落及对应参考链接。

    返回 (cleaned_content, removed)。自动压缩多余空行，避免触发 markdownlint MD012。
    """
    removed = False
    section_re = re.compile(
        r"(?ms)^##\s*\[Unreleased\][^\n]*\n.*?(?=^##\s*\[|\Z)",
        re.IGNORECASE,
    )
    new_content, count = section_re.subn("", content)
    if count > 0:
        removed = True

    link_re = re.compile(r"(?im)^\[Unreleased\]:\s*\S+[^\n]*\n?")
    new_content, link_count = link_re.subn("", new_content)
    if link_count > 0:
        removed = True

    if removed:
        new_content = re.sub(r"\n{3,}", "\n\n", new_content)
        new_content = new_content.rstrip("\n") + "\n"

    return new_content, removed


def insert_changelog_section(content: str, new_changelog: str) -> tuple[str, bool]:
    """先清理历史 `## [Unreleased]` 残留，再将新版本段插入首个 `## ` 之前。"""
    cleaned, unreleased_removed = strip_unreleased_section(content)
    insert_pos = cleaned.find("\n## ")
    if insert_pos == -1:
        updated = cleaned.rstrip("\n") + "\n\n" + new_changelog.strip() + "\n"
    else:
        updated = (
            cleaned[: insert_pos + 1] + new_changelog.strip() + "\n\n" + cleaned[insert_pos + 1 :]
        )
    updated = re.sub(r"\n{3,}", "\n\n", updated).rstrip("\n") + "\n"
    return updated, unreleased_removed


def extract_release_section(changelog_text: str, version: str | None = None) -> str | None:
    """提取指定版本（或首个 semver 版本，跳过 Unreleased）的 CHANGELOG 正文。

    返回的文本保留 `## [X.Y.Z] - YYYY-MM-DD` 标题与条目，剥离底部 `[X.Y.Z]: https://...` 链接定义，
    可直接作为 GitHub Release Notes 使用。
    """
    if version is not None:
        escaped = re.escape(version)
        heading_re = re.compile(rf"^##\s*\[{escaped}\][^\n]*$", re.MULTILINE)
    else:
        heading_re = re.compile(r"^##\s*\[\d+\.\d+\.\d+\][^\n]*$", re.MULTILINE)

    match = heading_re.search(changelog_text)
    if not match:
        return None

    rest = changelog_text[match.start() :]
    next_heading = re.search(r"^##\s*\[", rest[1:], re.MULTILINE)
    section = rest if next_heading is None else rest[: next_heading.start() + 1]
    # 剥离底部 markdown 参考链接定义
    section = re.sub(r"^\[[^\]]+\]:\s*\S+[^\n]*$", "", section, flags=re.MULTILINE)
    return section.strip()


def extract_top_section_prs(changelog_text: str, version: str | None = None) -> set[int]:
    """从 CHANGELOG 顶段（指定版本或首个 semver 版本，跳过 Unreleased）提取所有 `(#NNN)` PR 号。"""
    section = extract_release_section(changelog_text, version=version)
    if section is None and version is None:
        # 兼容非 semver 标题的极简历史测试样例
        m = re.search(
            r"^##\s*\[(?!Unreleased\])[^\]]+\][^\n]*\n(.*?)(?=^##\s*\[|\Z)",
            changelog_text,
            re.MULTILINE | re.DOTALL | re.IGNORECASE,
        )
        section = m.group(1) if m else changelog_text
    if section is None:
        return set()
    return {int(x) for x in re.findall(r"\(#(\d+)\)", section)}


def summarize_entries(entries: list[dict[str, Any]]) -> str:
    """生成变更条目计数摘要。"""
    counts: dict[str, int] = {}
    for e in entries:
        t = e["type"]
        if t == "feat":
            counts["feature"] = counts.get("feature", 0) + 1
        elif t == "fix":
            counts["fix"] = counts.get("fix", 0) + 1
        else:
            counts["change"] = counts.get("change", 0) + 1

    parts = []
    plural = {"feature": "features", "fix": "fixes", "change": "changes"}
    for label in ("feature", "fix", "change"):
        if label in counts:
            name = plural[label] if counts[label] > 1 else label
            parts.append(f"{counts[label]} {name}")
    return ", ".join(parts) if parts else "0 changes"


def is_release_only_pr_files(files: list[dict[str, Any]]) -> tuple[bool, str]:
    """校验 PR 变更文件列表是否属于合法的纯发版 PR（与 CI detect-release-only 规则同构）。

    安全不变量：
    1. 变更文件非空，且全部路径严格在 ALLOWED_RELEASE_FILES 内。
    2. 每个文件 status 必须为 modified 且不得含 previous_filename（禁止 rename/add/remove）。
    3. 修改了 pyproject.toml 或 jfox/__init__.py 时，其 patch 必须存在且严格为
       1 行删旧版本 + 1 行加新版本，杜绝夹带任意依赖或业务代码修改。
    """
    if not files:
        return False, "empty_pr_files"

    version_patterns = {
        "pyproject.toml": PYPROJECT_VERSION_LINE_RE,
        "jfox/__init__.py": INIT_VERSION_LINE_RE,
    }

    for item in files:
        filename = item.get("filename", "")
        status = item.get("status", "")
        if filename not in ALLOWED_RELEASE_FILES:
            return False, f"disallowed_file:{filename}"
        if status != "modified" or item.get("previous_filename"):
            return False, f"disallowed_status:{filename}:{status}"
        pattern = version_patterns.get(filename)
        if pattern is not None:
            patch = item.get("patch")
            if not isinstance(patch, str) or not patch.strip():
                return False, f"missing_patch:{filename}"
            added = [
                line[1:]
                for line in patch.splitlines()
                if line.startswith("+") and not line.startswith("+++")
            ]
            removed = [
                line[1:]
                for line in patch.splitlines()
                if line.startswith("-") and not line.startswith("---")
            ]
            if len(added) != 1 or len(removed) != 1:
                return False, f"unexpected_version_diff_count:{filename}"
            if not pattern.match(added[0]) or not pattern.match(removed[0]):
                return False, f"non_version_change:{filename}"

    return True, "release_only_verified"


def evaluate_pr_checks(
    checks: list[dict[str, Any]],
    required_name: str = "quality-gate",
) -> tuple[str, str]:
    """评估 PR statusCheckRollup / gh pr checks 列表状态。

    返回 (state, detail)，其中 state ∈ {"pending", "passed", "failed"}。
    """
    if not checks:
        return "pending", "waiting_for_checks"

    required_state: str | None = None
    has_pending = False

    for item in checks:
        name = str(item.get("name") or item.get("context") or "")
        # 兼容 gh pr checks --json (bucket/state) 与 gh pr view statusCheckRollup (status/conclusion)
        bucket = str(item.get("bucket") or "").lower()
        status = str(item.get("status") or item.get("state") or "").upper()
        conclusion = str(item.get("conclusion") or "").upper()

        if bucket in ("fail", "cancel") or conclusion in (
            "FAILURE",
            "CANCELLED",
            "TIMED_OUT",
            "STARTUP_FAILURE",
            "ACTION_REQUIRED",
        ):
            return "failed", f"check_failed:{name}"

        if status in ("FAILURE", "ERROR"):
            return "failed", f"check_failed:{name}"

        is_completed = bucket in ("pass", "skipping") or status in ("COMPLETED", "SUCCESS")
        is_passed = bucket == "pass" or conclusion == "SUCCESS" or status == "SUCCESS"

        if not is_completed:
            has_pending = True

        if name == required_name:
            if not is_completed:
                required_state = "pending"
            elif is_passed:
                required_state = "passed"
            else:
                # required check 被 skipped/neutral 均视为失败（fail-closed）
                return (
                    "failed",
                    f"required_check_not_passed:{name}:{conclusion or bucket or status}",
                )

    if required_state is None:
        return "pending", f"waiting_for:{required_name}"
    if required_state == "pending" or has_pending:
        return "pending", f"waiting:{required_name}"
    return "passed", f"passed:{required_name}"


# =============================================================================
# Git / 文件 / Verify 层
# =============================================================================


def _run_cmd(
    cmd: list[str],
    cwd: Path,
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """执行外部子进程并统一 UTF-8 解码。"""
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """git 调用封装，确保中文路径与提交信息不转义。"""
    return _run_cmd(
        ["git", "-c", "core.quotepath=false", "-c", "i18n.logoutputencoding=utf-8", *args],
        cwd=cwd,
    )


def _gh(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """GitHub CLI 调用封装。"""
    return _run_cmd(["gh", *args], cwd=cwd)


def _repo_has_v_tag(root: Path) -> bool:
    """仓库是否存在任意 v* tag（locale 无关判定）。"""
    out = _git(["tag", "--list", "v*"], root)
    if out.returncode != 0:
        raise RuntimeError(f"git tag --list 失败: {out.stderr.strip()}")
    return bool(out.stdout.strip())


def get_last_tag(root: Path = PROJECT_ROOT, ref: str = "HEAD") -> str:
    """获取从指定 ref 可达的最新 v* tag；无 tag 时返回空字符串。"""
    out = _git(["describe", "--tags", "--abbrev=0", "--match", "v*", ref], root)
    if out.returncode != 0:
        if not _repo_has_v_tag(root):
            return ""
        raise RuntimeError(f"git describe 失败（ref={ref}）: {out.stderr.strip()}")
    return out.stdout.strip()


def is_ancestor(ancestor_ref: str, descendant_ref: str, root: Path = PROJECT_ROOT) -> bool:
    """判断 ancestor_ref 是否为 descendant_ref 的祖先提交（防孤儿 tag）。"""
    out = _git(["merge-base", "--is-ancestor", ancestor_ref, descendant_ref], root)
    return out.returncode == 0


def git_show_text(ref: str, rel_path: str, root: Path = PROJECT_ROOT) -> str:
    """从指定 git ref 读取仓库内文本文件内容（不依赖工作区状态）。"""
    out = _git(["show", f"{ref}:{rel_path}"], root)
    if out.returncode != 0:
        raise RuntimeError(f"git show {ref}:{rel_path} 失败: {out.stderr.strip()}")
    return out.stdout


def git_log_subjects(range_spec: str, root: Path = PROJECT_ROOT) -> list[str]:
    """读取给定 git range 的 commit subject 列表。"""
    out = _git(["log", range_spec, "--format=%s"], root)
    if out.returncode != 0:
        raise RuntimeError(f"git log 失败（{range_spec}）: {out.stderr.strip()}")
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def functional_commits_since_last_tag(root: Path, ref: str = "HEAD") -> list[str]:
    """返回 last v* tag..ref 之间的功能类 commit subject（白名单：feat/fix/refactor/docs/perf）。

    延续 #333 契约：排除 merge、bump version、docs(changelog) 维护提交，支持 `!` 破坏性标记。
    无 v* tag（首次发版）返回 []；git 命令异常时抛 RuntimeError，由 verify() 转 fail-closed。
    """
    out = _git(["describe", "--tags", "--abbrev=0", "--match", "v*", ref], root)
    if out.returncode != 0:
        if not _repo_has_v_tag(root):
            return []
        raise RuntimeError(f"git describe 失败: {out.stderr.strip()}")
    tag = out.stdout.strip()
    out = _git(["log", f"{tag}..{ref}", "--format=%s"], root)
    if out.returncode != 0:
        raise RuntimeError(f"git log 失败（{tag}..{ref}）: {out.stderr.strip()}")

    result: list[str] = []
    for line in out.stdout.splitlines():
        s = line.strip()
        if not s or "bump version" in s.lower():
            continue
        if s.startswith("Merge "):
            continue
        m = re.match(r"^(\w+)(?:\(([^)]*)\))?!?:", s)
        if not m:
            continue
        ctype = m.group(1).lower()
        scope = (m.group(2) or "").lower()
        if ctype not in FUNCTIONAL_TYPES:
            continue
        if ctype == "docs" and "changelog" in scope:
            continue
        result.append(s)
    return result


def changelog_top_prs(
    root: Path, *, ref: str | None = None, version: str | None = None
) -> set[int]:
    """读取工作区（ref=None）或指定 git ref 的 CHANGELOG.md 顶段 PR 号集合。"""
    if ref is not None:
        text = git_show_text(ref, "CHANGELOG.md", root)
    else:
        cl = root / "CHANGELOG.md"
        if not cl.exists():
            return set()
        text = cl.read_text(encoding="utf-8")
    return extract_top_section_prs(text, version=version)


def verify(
    root: Path | None = None,
    *,
    ref: str | None = None,
    expected_version: str | None = None,
) -> dict[str, Any]:
    """创建 Release 前核对 last_tag..ref 功能 commit 的 PR 号是否全部收录在 CHANGELOG 顶段。

    当指定 expected_version 时，同时校验 CHANGELOG 顶段标题与 pyproject.toml / jfox/__init__.py 版本一致。
    任何异常均 fail-closed 返回 ok=False + error。
    """
    target_root = Path(root) if root else PROJECT_ROOT
    git_ref = ref or "HEAD"
    try:
        func_prs: set[int] = set()
        for subject in functional_commits_since_last_tag(target_root, ref=git_ref):
            m = re.search(r"\(#(\d+)\)\s*$", subject)
            if m:
                func_prs.add(int(m.group(1)))

        cl_prs = changelog_top_prs(target_root, ref=ref, version=expected_version)

        if expected_version is not None:
            if ref is not None:
                pyproject_text = git_show_text(ref, "pyproject.toml", target_root)
                init_text = git_show_text(ref, "jfox/__init__.py", target_root)
                changelog_text = git_show_text(ref, "CHANGELOG.md", target_root)
            else:
                pyproject_text = (target_root / "pyproject.toml").read_text(encoding="utf-8")
                init_text = (target_root / "jfox" / "__init__.py").read_text(encoding="utf-8")
                changelog_text = (target_root / "CHANGELOG.md").read_text(encoding="utf-8")

            py_ver = read_version_from_pyproject(pyproject_text)
            init_ver = read_version_from_init(init_text)
            if py_ver != expected_version or init_ver != expected_version:
                raise ValueError(
                    f"版本号不匹配: expected={expected_version}, "
                    f"pyproject={py_ver}, __init__={init_ver}"
                )
            if extract_release_section(changelog_text, version=expected_version) is None:
                raise ValueError(f"CHANGELOG.md 缺少版本段 ## [{expected_version}]")
    except (RuntimeError, OSError, UnicodeDecodeError, ValueError) as e:
        return {
            "ok": False,
            "error": f"verify 失败: {e}",
            "missing": [],
            "extra": [],
            "functional_commits": 0,
        }

    missing = sorted(func_prs - cl_prs)
    extra = sorted(cl_prs - func_prs)
    return {
        "ok": not missing,
        "missing": missing,
        "extra": extra,
        "functional_commits": len(func_prs),
    }


def read_versions_at_ref(root: Path, ref: str | None = None) -> tuple[str, str]:
    """读取 pyproject.toml 与 jfox/__init__.py 的版本号。"""
    if ref is not None:
        toml_text = git_show_text(ref, "pyproject.toml", root)
        init_text = git_show_text(ref, "jfox/__init__.py", root)
    else:
        toml_path = root / "pyproject.toml"
        init_path = root / "jfox" / "__init__.py"
        if not toml_path.exists():
            raise FileNotFoundError(f"未找到 {toml_path}")
        if not init_path.exists():
            raise FileNotFoundError(f"未找到 {init_path}")
        toml_text = toml_path.read_text(encoding="utf-8")
        init_text = init_path.read_text(encoding="utf-8")
    return read_version_from_pyproject(toml_text), read_version_from_init(init_text)


def update_release_files(root: Path, new_version: str, new_changelog: str) -> bool:
    """在目标目录更新四文件（pyproject.toml / jfox/__init__.py / uv.lock / CHANGELOG.md）。

    `uv lock` 失败时原子回滚前两个文件并抛出 RuntimeError。返回是否清理了 Unreleased 残留。
    """
    pyproject_path = root / "pyproject.toml"
    init_path = root / "jfox" / "__init__.py"
    changelog_path = root / "CHANGELOG.md"

    if not pyproject_path.exists():
        raise FileNotFoundError(f"未找到 {pyproject_path}")
    if not init_path.exists():
        raise FileNotFoundError(f"未找到 {init_path}")

    toml_backup = pyproject_path.read_text(encoding="utf-8")
    init_backup = init_path.read_text(encoding="utf-8")

    new_toml, toml_count = PYPROJECT_VERSION_RE.subn(
        f'version = "{new_version}"', toml_backup, count=1
    )
    if toml_count != 1:
        raise ValueError("未能替换 pyproject.toml 中的 version 字段")

    new_init, init_count = INIT_VERSION_RE.subn(
        f'__version__ = "{new_version}"', init_backup, count=1
    )
    if init_count != 1:
        raise ValueError("未能替换 jfox/__init__.py 中的 __version__ 字段")

    pyproject_path.write_text(new_toml, encoding="utf-8")
    init_path.write_text(new_init, encoding="utf-8")

    lock_res = _run_cmd(["uv", "lock"], cwd=root)
    if lock_res.returncode != 0:
        pyproject_path.write_text(toml_backup, encoding="utf-8")
        init_path.write_text(init_backup, encoding="utf-8")
        raise RuntimeError(f"uv lock 失败，已回滚版本文件: {lock_res.stderr.strip()}")

    old_changelog = (
        changelog_path.read_text(encoding="utf-8") if changelog_path.exists() else "# Changelog\n\n"
    )
    updated_changelog, unreleased_removed = insert_changelog_section(old_changelog, new_changelog)
    changelog_path.write_text(updated_changelog, encoding="utf-8")
    return unreleased_removed


# =============================================================================
# 高层子命令：check / bump / run
# =============================================================================


def check_release_plan(
    *,
    bump: str = "auto",
    root: Path = PROJECT_ROOT,
    ref: str | None = None,
    fetch: bool = False,
    remote: str = "origin",
    base_branch: str = "main",
    force: bool = False,
) -> dict[str, Any]:
    """只读评估发版前置状态与计划，不修改任何本地文件或分支。"""
    if fetch:
        _log(f"正在 fetch {remote}/{base_branch} 与 tags...")
        fetch_res = _git(["fetch", remote, base_branch, "--tags", "--prune"], root)
        if fetch_res.returncode != 0:
            raise RuntimeError(f"git fetch 失败: {fetch_res.stderr.strip()}")

    target_ref = ref or f"{remote}/{base_branch}"
    # 若仅本地单测无 origin/main 且用户未指定 ref，回退到 HEAD
    if ref is None and _git(["rev-parse", "--verify", "--quiet", target_ref], root).returncode != 0:
        target_ref = "HEAD"

    py_ver, init_ver = read_versions_at_ref(root, ref=target_ref)
    if py_ver != init_ver:
        raise ValueError(f"版本号不一致: pyproject.toml={py_ver}, jfox/__init__.py={init_ver}")
    current_version = py_ver

    last_tag = get_last_tag(root, ref=target_ref)
    last_tag_reachable = True
    if last_tag:
        last_tag_reachable = is_ancestor(last_tag, target_ref, root)
        if not last_tag_reachable:
            raise RuntimeError(
                f"最新 tag {last_tag} 不是 {target_ref} 的祖先（孤儿 tag），请先修复后再发版"
            )

    range_spec = f"{last_tag}..{target_ref}" if last_tag else target_ref
    subjects = git_log_subjects(range_spec, root)
    entries, releasable = classify_commit_subjects(subjects)
    should_release, reason = decide_release(bump, entries, releasable, force=force)
    new_version = parse_bump(bump, current_version)
    changelog_preview = generate_changelog(new_version, current_version, entries, last_tag)

    return {
        "ok": True,
        "status": "ready" if should_release else "skipped",
        "should_release": should_release,
        "reason": reason,
        "bump": bump,
        "ref": target_ref,
        "current_version": current_version,
        "new_version": new_version,
        "last_tag": last_tag,
        "last_tag_reachable": last_tag_reachable,
        "total_commits": len(subjects),
        "releasable_count": len(releasable),
        "releasable_commits": releasable,
        "changelog_entries": entries,
        "changelog_summary": summarize_entries(entries),
        "changelog_preview": changelog_preview,
        "files_modified": list(RELEASE_MODIFIED_FILES),
    }


def _check_gh_preflight(root: Path, new_version: str, branch_name: str, remote: str) -> None:
    """发版前检查 gh 登录态、无未关闭 bump PR、tag 与分支未冲突。"""
    auth_res = _gh(["auth", "status"], root)
    if auth_res.returncode != 0:
        raise RuntimeError(f"gh 未登录或认证失效: {auth_res.stderr.strip()}")

    pr_res = _gh(
        ["pr", "list", "--state", "open", "--limit", "50", "--json", "number,headRefName,url"],
        root,
    )
    if pr_res.returncode != 0:
        raise RuntimeError(f"查询 open PR 失败: {pr_res.stderr.strip()}")
    open_prs = json.loads(pr_res.stdout or "[]")
    bump_prs = [
        p for p in open_prs if str(p.get("headRefName", "")).startswith("chore/bump-version-")
    ]
    if bump_prs:
        summary = ", ".join(f"#{p['number']}({p['headRefName']})" for p in bump_prs)
        raise RuntimeError(f"存在未关闭的发版 PR，请先处理后再发版: {summary}")

    tag_name = f"v{new_version}"
    if _git(["rev-parse", "--verify", "--quiet", f"refs/tags/{tag_name}"], root).returncode == 0:
        raise RuntimeError(f"本地已存在 tag {tag_name}")

    ls_tag = _git(["ls-remote", "--tags", remote, f"refs/tags/{tag_name}"], root)
    if ls_tag.returncode != 0:
        raise RuntimeError(f"检查远端 tag 失败: {ls_tag.stderr.strip()}")
    if ls_tag.stdout.strip():
        raise RuntimeError(f"远端 {remote} 已存在 tag {tag_name}")

    ls_branch = _git(["ls-remote", "--heads", remote, branch_name], root)
    if ls_branch.returncode != 0:
        raise RuntimeError(f"检查远端分支失败: {ls_branch.stderr.strip()}")
    if ls_branch.stdout.strip():
        raise RuntimeError(f"远端 {remote} 已存在分支 {branch_name}")


def _run_local_release_checks(wt: Path, project_root: Path) -> None:
    """在临时隔离 worktree 中运行极速本地校验（ruff / black / markdownlint / uv build）。

    ruff 与 black 通过 `--project <project_root>` 复用主仓现有 `.venv`，避免在临时 worktree
    里重复创建虚拟环境。
    """
    init_file = str(wt / "jfox" / "__init__.py")
    checks = [
        ("ruff", ["uv", "run", "--project", str(project_root), "ruff", "check", init_file]),
        (
            "black",
            ["uv", "run", "--project", str(project_root), "black", "--check", init_file],
        ),
        ("markdownlint", ["npx", "--yes", "markdownlint-cli2@0.23.2", "CHANGELOG.md"]),
    ]
    for label, cmd in checks:
        _log(f"本地校验 [{label}]: {' '.join(cmd)}")
        res = _run_cmd(cmd, cwd=wt)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise RuntimeError(f"本地 {label} 校验失败:\n{detail}")

    with tempfile.TemporaryDirectory(prefix="jfox-release-build-") as dist_dir:
        _log("本地校验 [uv build]...")
        build_res = _run_cmd(["uv", "build", "--out-dir", dist_dir], cwd=wt)
        if build_res.returncode != 0:
            detail = (build_res.stderr or build_res.stdout).strip()
            raise RuntimeError(f"uv build 校验失败:\n{detail}")


def _wait_for_pr_checks(
    root: Path,
    pr_number: int,
    *,
    timeout: int = 600,
    poll_interval: int = 10,
) -> dict[str, Any]:
    """轮询等待 PR 的 quality-gate 等检查收敛。"""
    deadline = time.monotonic() + timeout
    last_detail = "init"
    while time.monotonic() < deadline:
        res = _gh(["pr", "view", str(pr_number), "--json", "statusCheckRollup,state"], root)
        if res.returncode != 0:
            raise RuntimeError(f"读取 PR #{pr_number} 检查状态失败: {res.stderr.strip()}")
        data = json.loads(res.stdout or "{}")
        if data.get("state") != "OPEN":
            raise RuntimeError(f"PR #{pr_number} 状态异常变为 {data.get('state')}")

        rollup = data.get("statusCheckRollup") or []
        state, detail = evaluate_pr_checks(rollup, required_name="quality-gate")
        if detail != last_detail:
            _log(f"PR #{pr_number} checks: {state} ({detail})")
            last_detail = detail

        if state == "passed":
            return {"state": state, "detail": detail, "checks_count": len(rollup)}
        if state == "failed":
            raise RuntimeError(f"PR #{pr_number} CI 检查失败: {detail}")

        time.sleep(poll_interval)

    raise RuntimeError(f"等待 PR #{pr_number} CI 超时（>{timeout}s），最后状态: {last_detail}")


def _wait_for_publish_workflow(
    root: Path,
    tag_name: str,
    created_after_iso: str,
    *,
    timeout: int = 300,
    poll_interval: int = 10,
) -> dict[str, Any]:
    """轮询等待 `.github/workflows/publish.yml` 完成 PyPI 发布。"""
    deadline = time.monotonic() + timeout
    run_id: int | None = None
    run_url: str | None = None

    while time.monotonic() < deadline:
        res = _gh(
            [
                "run",
                "list",
                "--workflow",
                "publish.yml",
                "--limit",
                "10",
                "--json",
                "databaseId,headBranch,status,conclusion,url,event,createdAt",
            ],
            root,
        )
        if res.returncode == 0:
            runs = json.loads(res.stdout or "[]")
            matched = None
            for r in runs:
                if run_id is not None and r.get("databaseId") == run_id:
                    matched = r
                    break
            if matched is None:
                for r in runs:
                    if r.get("event") == "release" and r.get("headBranch") == tag_name:
                        matched = r
                        break
            if matched is None:
                for r in runs:
                    if (
                        r.get("event") == "release"
                        and str(r.get("createdAt", "")) >= created_after_iso
                    ):
                        matched = r
                        break
            if matched:
                run_id = matched.get("databaseId")
                run_url = matched.get("url")
                status = str(matched.get("status", "")).lower()
                conclusion = str(matched.get("conclusion", "")).lower()
                _log(f"publish.yml run {run_id}: status={status} conclusion={conclusion or '-'}")
                if status == "completed":
                    if conclusion == "success":
                        return {
                            "status": "success",
                            "run_id": run_id,
                            "url": run_url,
                        }
                    raise RuntimeError(f"publish.yml 发布失败 (conclusion={conclusion}): {run_url}")
        time.sleep(poll_interval)

    return {
        "status": "timeout",
        "run_id": run_id,
        "url": run_url,
    }


def run_release(
    *,
    bump: str = "auto",
    dry_run: bool = False,
    force: bool = False,
    ci_timeout: int = 600,
    poll_interval: int = 10,
    wait_publish: bool = True,
    publish_timeout: int = 300,
    root: Path = PROJECT_ROOT,
    remote: str = "origin",
    base_branch: str = "main",
) -> dict[str, Any]:
    """端到端确定性自动发版闭环（全程在临时 worktree 中执行，不碰主仓库工作区）。"""
    # Phase 1: Preflight 与防空发版守卫
    plan = check_release_plan(
        bump=bump,
        root=root,
        ref=f"{remote}/{base_branch}",
        fetch=True,
        remote=remote,
        base_branch=base_branch,
        force=force,
    )
    if not plan["should_release"]:
        _log(f"跳过发版: {plan['reason']}（last_tag={plan['last_tag']}）")
        return plan

    new_version = plan["new_version"]
    current_version = plan["current_version"]
    branch_name = f"chore/bump-version-{new_version}"
    tag_name = f"v{new_version}"

    if dry_run:
        plan["status"] = "dry_run"
        plan["branch_name"] = branch_name
        plan["tag_name"] = tag_name
        plan["steps_planned"] = [
            f"create isolated worktree on {branch_name} from {remote}/{base_branch}",
            "update pyproject.toml, jfox/__init__.py, uv.lock, CHANGELOG.md (strip Unreleased)",
            "run local ruff, black, markdownlint-cli2, uv build",
            f"push {branch_name} and open PR against {base_branch}",
            "wait for fast CI (lint + quality-gate) and squash merge",
            f"fetch {remote}/{base_branch} and run verify at mergeCommit SHA",
            f"gh release create {tag_name} --target <merge_sha>",
        ]
        return plan

    _check_gh_preflight(root, new_version, branch_name, remote)

    # Phase 2: 临时隔离 worktree 更新四文件并运行本地校验
    tmp_parent = Path(tempfile.mkdtemp(prefix=f"jfox-release-{new_version}-"))
    wt_dir = tmp_parent / "wt"
    worktree_created = False
    local_branch_created = False

    try:
        _log(f"创建临时隔离 worktree: {wt_dir} ({branch_name})")
        wt_res = _git(
            ["worktree", "add", "-b", branch_name, str(wt_dir), f"{remote}/{base_branch}"],
            root,
        )
        if wt_res.returncode != 0:
            raise RuntimeError(f"创建临时 worktree 失败: {wt_res.stderr.strip()}")
        worktree_created = True
        local_branch_created = True

        unreleased_removed = update_release_files(wt_dir, new_version, plan["changelog_preview"])

        # 确认工作区仅修改了预期的 4 个发版文件
        st_res = _git(["status", "--porcelain", "-uall"], wt_dir)
        if st_res.returncode != 0:
            raise RuntimeError(f"git status 失败: {st_res.stderr.strip()}")
        changed_paths = {line[3:].strip() for line in st_res.stdout.splitlines() if len(line) >= 4}
        unexpected = changed_paths - ALLOWED_RELEASE_FILES
        if unexpected:
            raise RuntimeError(f"临时 worktree 出现非预期文件改动: {sorted(unexpected)}")
        missing_expected = set(RELEASE_MODIFIED_FILES) - changed_paths
        if missing_expected:
            raise RuntimeError(f"缺少预期的发版文件改动: {sorted(missing_expected)}")

        _run_local_release_checks(wt_dir, root)

        add_res = _git(["add", *RELEASE_MODIFIED_FILES], wt_dir)
        if add_res.returncode != 0:
            raise RuntimeError(f"git add 失败: {add_res.stderr.strip()}")

        commit_msg = f"chore: bump version to {new_version}"
        commit_res = _git(["commit", "-m", commit_msg], wt_dir)
        if commit_res.returncode != 0:
            raise RuntimeError(
                f"git commit 失败: {(commit_res.stderr or commit_res.stdout).strip()}"
            )

        # Phase 3: 推送分支、开 PR、等待快速 CI 并 squash 合并
        _log(f"推送分支 {branch_name} 到 {remote}...")
        push_res = _git(["push", "-u", remote, branch_name], wt_dir)
        if push_res.returncode != 0:
            raise RuntimeError(f"git push 失败: {push_res.stderr.strip()}")

        pr_body = (
            f"## Summary\n\n"
            f"Bump version from `{current_version}` to `{new_version}`.\n\n"
            f"{plan['changelog_preview']}\n\n"
            f"Automated by `scripts/release.py` (#734).\n"
        )
        _log("创建发版 PR...")
        pr_res = _gh(
            [
                "pr",
                "create",
                "--base",
                base_branch,
                "--head",
                branch_name,
                "--title",
                commit_msg,
                "--body",
                pr_body,
            ],
            wt_dir,
        )
        if pr_res.returncode != 0:
            raise RuntimeError(f"创建 PR 失败: {pr_res.stderr.strip()}")
        pr_url = pr_res.stdout.strip().splitlines()[-1].strip()
        pr_num_match = re.search(r"/pull/(\d+)$", pr_url)
        if not pr_num_match:
            raise RuntimeError(f"无法从 PR URL 解析 PR 号: {pr_url}")
        pr_number = int(pr_num_match.group(1))
        _log(f"PR #{pr_number} 已创建: {pr_url}")
    finally:
        # 无论成功还是失败，立即清理临时 worktree 与临时本地分支，绝不污染主仓
        if worktree_created:
            rm_res = _git(["worktree", "remove", "--force", str(wt_dir)], root)
            if rm_res.returncode != 0:
                shutil.rmtree(wt_dir, ignore_errors=True)
                _git(["worktree", "prune"], root)
        if local_branch_created:
            _git(["branch", "-D", branch_name], root)
        shutil.rmtree(tmp_parent, ignore_errors=True)

    # 等待快速通道 CI（~40-60s）
    ci_summary = _wait_for_pr_checks(
        root, pr_number, timeout=ci_timeout, poll_interval=poll_interval
    )

    _log(f"CI 已通过，正在 squash 合并 PR #{pr_number}...")
    merge_res = _gh(["pr", "merge", str(pr_number), "--squash", "--delete-branch"], root)
    if merge_res.returncode != 0:
        raise RuntimeError(f"合并 PR #{pr_number} 失败: {merge_res.stderr.strip()}")

    view_res = _gh(["pr", "view", str(pr_number), "--json", "state,mergeCommit"], root)
    if view_res.returncode != 0:
        raise RuntimeError(f"获取 PR #{pr_number} 合并提交失败: {view_res.stderr.strip()}")
    view_data = json.loads(view_res.stdout or "{}")
    merge_commit = view_data.get("mergeCommit") or {}
    merge_sha = str(merge_commit.get("oid") or "").strip()
    if not merge_sha:
        raise RuntimeError(f"PR #{pr_number} 缺少 mergeCommit SHA，拒绝创建 Release")

    # Phase 4: 拉取精确 mergeCommit SHA 执行 verify 并锁定 --target 创建 Release
    _log(f"拉取 {remote}/{base_branch} 并在 mergeCommit {merge_sha[:8]} 上执行 verify...")
    ancestor_ok = False
    for attempt in range(3):
        post_fetch = _git(["fetch", remote, base_branch, "--tags"], root)
        if post_fetch.returncode != 0:
            raise RuntimeError(f"合并后 git fetch 失败: {post_fetch.stderr.strip()}")
        if is_ancestor(merge_sha, f"{remote}/{base_branch}", root):
            ancestor_ok = True
            break
        if attempt < 2:
            time.sleep(2)

    if not ancestor_ok:
        raise RuntimeError(
            f"合并提交 {merge_sha} 不是 {remote}/{base_branch} 的祖先，拒绝创建孤儿 tag"
        )

    verify_res = verify(root, ref=merge_sha, expected_version=new_version)
    if not verify_res["ok"]:
        raise RuntimeError(
            f"合并后 verify 校验未通过（可能存在并发 PR 抢跑）: {json.dumps(verify_res, ensure_ascii=False)}。"
            f"请补提 docs(changelog) PR 覆盖缺失条目后再手工创建 Release {tag_name}。"
        )

    merged_changelog = git_show_text(merge_sha, "CHANGELOG.md", root)
    release_notes = extract_release_section(merged_changelog, version=new_version)
    if not release_notes:
        raise RuntimeError(f"无法从 {merge_sha}:CHANGELOG.md 提取版本段 ## [{new_version}]")

    release_started_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", suffix=".md", delete=False
    ) as notes_fh:
        notes_fh.write(release_notes + "\n")
        notes_path = Path(notes_fh.name)

    try:
        _log(f"创建 GitHub Release {tag_name}（锁定 --target {merge_sha[:8]}）...")
        rel_res = _gh(
            [
                "release",
                "create",
                tag_name,
                "--target",
                merge_sha,
                "--title",
                tag_name,
                "--notes-file",
                str(notes_path),
            ],
            root,
        )
        if rel_res.returncode != 0:
            raise RuntimeError(f"创建 Release {tag_name} 失败: {rel_res.stderr.strip()}")
        release_url = rel_res.stdout.strip().splitlines()[-1].strip()
    finally:
        notes_path.unlink(missing_ok=True)

    # 二次核验 tag 祖先关系（杜绝孤儿 tag）
    _git(["fetch", remote, "--tags"], root)
    tag_reachable = is_ancestor(tag_name, f"{remote}/{base_branch}", root)
    if not tag_reachable:
        raise RuntimeError(f"新建 tag {tag_name} 不是 {remote}/{base_branch} 祖先（异常孤儿 tag）")

    publish_summary: dict[str, Any] = {"status": "not_waited"}
    if wait_publish:
        _log("等待 publish.yml 发布到 PyPI...")
        publish_summary = _wait_for_publish_workflow(
            root,
            tag_name,
            release_started_iso,
            timeout=publish_timeout,
            poll_interval=poll_interval,
        )

    return {
        "ok": True,
        "status": "released",
        "current_version": current_version,
        "new_version": new_version,
        "tag": tag_name,
        "tag_reachable": tag_reachable,
        "merge_sha": merge_sha,
        "pr_number": pr_number,
        "pr_url": pr_url,
        "release_url": release_url,
        "unreleased_removed": unreleased_removed,
        "ci": ci_summary,
        "verify": verify_res,
        "publish": publish_summary,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="jfox 确定性发版编排脚本（check / bump / verify / run）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="只读检查当前待发布提交、守卫结果与 CHANGELOG 预览")
    p_check.add_argument("--bump", default="auto", help="auto/patch/minor/major 或 X.Y.Z")
    p_check.add_argument(
        "--ref", default=None, help="目标 git ref（默认 origin/main，缺失回退 HEAD）"
    )
    p_check.add_argument(
        "--fetch", action="store_true", help="检查前先 git fetch origin main --tags"
    )
    p_check.add_argument("--force", action="store_true", help="忽略防空发版守卫强制标记可发版")
    p_check.add_argument("--root", default=str(PROJECT_ROOT), help="仓库根目录")

    p_bump = sub.add_parser("bump", help="在本地目录计算并更新四文件（兼容旧 release_helper）")
    p_bump.add_argument("version", help="auto/patch/minor/major 或 X.Y.Z")
    p_bump.add_argument("--dry-run", action="store_true", help="仅预览，不写入任何文件")
    p_bump.add_argument("--root", default=str(PROJECT_ROOT), help="仓库根目录")

    p_verify = sub.add_parser("verify", help="校验 last_tag..ref 功能提交是否全部进 CHANGELOG 顶段")
    p_verify.add_argument("--ref", default=None, help="待校验的 git ref（默认读取工作区 HEAD）")
    p_verify.add_argument("--version", default=None, help="额外校验版本号与 CHANGELOG 顶段标题匹配")
    p_verify.add_argument("--root", default=str(PROJECT_ROOT), help="仓库根目录")

    p_run = sub.add_parser("run", help="端到端全自动发版闭环（隔离 worktree -> PR -> Release）")
    p_run.add_argument("--bump", default="auto", help="auto/patch/minor/major 或 X.Y.Z")
    p_run.add_argument("--dry-run", action="store_true", help="仅预览发版计划，零副作用")
    p_run.add_argument("--force", action="store_true", help="忽略防空发版守卫强制发版")
    p_run.add_argument("--ci-timeout", type=int, default=600, help="等待 PR CI 超时秒数")
    p_run.add_argument("--poll-interval", type=int, default=10, help="轮询间隔秒数")
    p_run.add_argument(
        "--no-wait-publish", action="store_true", help="创建 Release 后不等待 PyPI 发布"
    )
    p_run.add_argument("--publish-timeout", type=int, default=300, help="等待 publish.yml 超时秒数")
    p_run.add_argument("--root", default=str(PROJECT_ROOT), help="仓库根目录")

    return parser


def main(argv: list[str] | None = None) -> None:
    os.environ.setdefault("PYTHONUTF8", "1")
    parser = _build_parser()
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()

    try:
        if args.command == "check":
            res = check_release_plan(
                bump=args.bump,
                root=root,
                ref=args.ref,
                fetch=args.fetch,
                force=args.force,
            )
            output_json(res)
            sys.exit(0)

        if args.command == "verify":
            res = verify(root=root, ref=args.ref, expected_version=args.version)
            output_json(res)
            sys.exit(0 if res["ok"] else 1)

        if args.command == "bump":
            py_ver, _ = read_versions_at_ref(root, ref=None)
            new_version = parse_bump(args.version, py_ver)
            last_tag = get_last_tag(root, ref="HEAD")
            range_spec = f"{last_tag}..HEAD" if last_tag else "HEAD"
            subjects = git_log_subjects(range_spec, root)
            entries, _ = classify_commit_subjects(subjects)
            changelog = generate_changelog(new_version, py_ver, entries, last_tag)
            result: dict[str, Any] = {
                "current_version": py_ver,
                "new_version": new_version,
                "last_tag": last_tag,
                "changelog_preview": changelog,
                "changelog_entries": entries,
                "changelog_summary": summarize_entries(entries),
                "files_modified": list(RELEASE_MODIFIED_FILES),
            }
            if not args.dry_run:
                unreleased_removed = update_release_files(root, new_version, changelog)
                result["unreleased_removed"] = unreleased_removed
            output_json(result)
            sys.exit(0)

        if args.command == "run":
            res = run_release(
                bump=args.bump,
                dry_run=args.dry_run,
                force=args.force,
                ci_timeout=args.ci_timeout,
                poll_interval=args.poll_interval,
                wait_publish=not args.no_wait_publish,
                publish_timeout=args.publish_timeout,
                root=root,
            )
            output_json(res)
            sys.exit(0)
    except Exception as e:  # noqa: BLE001 - CLI 顶层统一 fail-closed JSON 输出
        output_error(str(e))


if __name__ == "__main__":
    main()
