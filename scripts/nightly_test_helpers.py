"""夜间全量测试脚本的纯逻辑辅助函数（可单元测试）。

bash 编排脚本 scripts/nightly_test.sh 通过本模块的 CLI dispatcher 调用这些
纯逻辑：解析 pytest 失败、算失败签名（issue 去重用）、决定开新 issue 还是
追加评论、检查 #338 备份是否在今天完成。所有函数无副作用、便于 pytest 覆盖。
"""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any, Callable

# pytest -ra 汇总行形如：
#   FAILED <nodeid> - <reason>
#   ERROR <nodeid> - <reason>  （setup/teardown 崩溃，#617/#683）
# 严格要求单空格分隔，并对参数化括号段 [...] 放行空格与连字符；
# ERROR 行额外要求 nodeid 含 .py，避免误匹配捕获日志里的 "ERROR    jfox.xxx" 行。
_FAILED_LINE_RE = re.compile(
    r"^(?:FAILED ([^\s\[]+(?:\[[^\]]*\])?)|"
    r"ERROR ([^\s\[]+?\.py(?:::[^\s\[]+(?:\[[^\]]*\])?)?))(?:\s+-\s+|\s*$)",
    re.MULTILINE,
)

# traceback 段落起止标记（兼容同时出现 ==== ERRORS ==== 与 ==== FAILURES ====）
_SECTION_START_RE = re.compile(r"^=+\s+(?:ERRORS|FAILURES)\s+=+\s*$")
_SUMMARY_START_RE = re.compile(r"^=+\s+short test summary info\s+=+\s*$")


def extract_failures(pytest_output: str) -> list[str]:
    """从 pytest 输出提取失败/错误（FAILED/ERROR）的 test nodeid（去重、保持出现顺序）。"""
    seen: list[str] = []
    for m in _FAILED_LINE_RE.finditer(pytest_output):
        nodeid = (m.group(1) or m.group(2) or "").strip()
        if nodeid and nodeid not in seen:
            seen.append(nodeid)
    return seen


def extract_failure_lines(pytest_output: str, limit: int = 10) -> list[str]:
    """提取前 limit 条 FAILED/ERROR 汇总原文行，用于 GitHub Issue 摘要展示。"""
    if limit <= 0:
        return []
    lines: list[str] = []
    for raw_line in pytest_output.splitlines():
        if _FAILED_LINE_RE.match(raw_line):
            lines.append(raw_line)
            if len(lines) >= limit:
                break
    return lines


def extract_traceback_excerpt(
    pytest_output: str, max_lines: int = 200, max_bytes: int = 8192
) -> str:
    """提取 ERRORS / FAILURES 到 short test summary info 之间的 traceback 摘要。

    同时覆盖仅有 ==== ERRORS ====（如 fixture setup/teardown 报错）、仅有 ==== FAILURES ====、
    以及两者并存的 pytest 输出，并按行数与 UTF-8 字节数双重安全截断。
    """
    if max_lines <= 0 or max_bytes <= 0:
        return ""
    captured: list[str] = []
    in_section = False
    for line in pytest_output.splitlines():
        if not in_section:
            if _SECTION_START_RE.match(line):
                in_section = True
                captured.append(line)
        else:
            captured.append(line)
            if _SUMMARY_START_RE.match(line):
                break
        if len(captured) >= max_lines:
            break

    text = "\n".join(captured)
    encoded = text.encode("utf-8")
    if len(encoded) > max_bytes:
        text = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return text


def compute_signature(failures: list[str], top_n: int = 10) -> str:
    """失败 nodeid 排序后取前 N 个，sha1[:12] 作为去重签名（与顺序无关）。"""
    head = sorted(failures)[:top_n]
    digest = hashlib.sha1("\n".join(head).encode("utf-8")).hexdigest()
    return digest[:12]


def decide_issue_action(signature: str, open_issues: list[dict]) -> tuple[str, int | None]:
    """给定失败签名和当前 open 的 nightly-test-failure issue，决定复用还是新开。

    open_issues: `gh issue list --json number,title` 的结果，每项 {"number": int, "title": str}。
    返回 ("comment", issue_number) 复用既有，或 ("create", None) 新开。
    匹配规则：issue title 含 "sig:<signature>"。
    """
    needle = f"sig:{signature}"
    for issue in open_issues:
        if needle in str(issue.get("title", "")):
            return ("comment", int(issue["number"]))
    return ("create", None)


def check_backup_last_ok(state_path: Path, today: date) -> bool:
    """读 #338 backup state.json，判断今天的备份是否成功。

    state schema（jfox/backup/loop.py:42-48）：{last_run: ISO时间, last_ok: bool, last_archive}。
    要求 last_ok 为真且 last_run 的日期 == today。
    """
    if not state_path.exists():
        return False
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not data.get("last_ok"):
        return False
    last_run = str(data.get("last_run", ""))
    return last_run[:10] == today.isoformat()


def embed_components_available(
    import_module: Callable[[str], Any] = importlib.import_module,
) -> tuple[bool, list[str]]:
    """#559: 探测全量测试所需 embed 组件是否可导入（依赖注入，便于单测）。

    Returns:
        (是否全部可用, 缺失组件清单；固定顺序 torch → sentence_transformers)
    """
    missing: list[str] = []
    for name in ("torch", "sentence_transformers"):
        try:
            import_module(name)
        except ImportError:
            missing.append(name)
    return (not missing, missing)


def _cli() -> int:
    """供 bash 脚本调用的 CLI。用法见各分支 stderr --help。"""
    if len(sys.argv) < 2:
        print(
            "usage: nightly_test_helpers.py "
            "{check-backup|signature|failure-lines|traceback|decide|check-embed-env} ...",
            file=sys.stderr,
        )
        return 2
    cmd = sys.argv[1]
    if cmd == "check-backup":
        # argv[2] = state.json 路径；退出码 0=今天已备份成功，1=否
        ok = check_backup_last_ok(Path(sys.argv[2]), date.today())
        return 0 if ok else 1
    if cmd == "signature":
        # stdin = pytest 输出；stdout = "signature\t首个失败nodeid\t失败总数"
        failures = extract_failures(sys.stdin.read())
        sig = compute_signature(failures)
        first = failures[0] if failures else "(none)"
        print(f"{sig}\t{first}\t{len(failures)}")
        return 0
    if cmd == "failure-lines":
        limit = int(sys.argv[2]) if len(sys.argv) >= 3 else 10
        lines = extract_failure_lines(sys.stdin.read(), limit=limit)
        if lines:
            print("\n".join(lines))
        return 0
    if cmd == "traceback":
        max_lines = int(sys.argv[2]) if len(sys.argv) >= 3 else 200
        max_bytes = int(sys.argv[3]) if len(sys.argv) >= 4 else 8192
        excerpt = extract_traceback_excerpt(
            sys.stdin.read(), max_lines=max_lines, max_bytes=max_bytes
        )
        if excerpt:
            print(excerpt)
        return 0
    if cmd == "decide":
        # argv[2] = signature；stdin = gh issue list --json number,title 的 JSON 数组
        issues = json.loads(sys.stdin.read() or "[]")
        action, num = decide_issue_action(sys.argv[2], issues)
        print(f"{action}\t{num if num is not None else ''}")
        return 0
    if cmd == "check-embed-env":
        # 退出码 0=组件齐，1=有缺失（stdout 列缺失清单，供 nightly 日志定位）
        ok, missing = embed_components_available()
        if not ok:
            print("missing: " + ", ".join(missing))
        return 0 if ok else 1
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(_cli())
