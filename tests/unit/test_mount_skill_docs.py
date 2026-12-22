"""四端 SKILL.md 只读挂载（jfox mount）与跨库检索只读边界的静态防漂移测试（#685）。

命名纪律：conftest 按 nodeid 小写子串自动打标（search/suggest/query -> slow；
vector/semantic/embedding -> embedding+very_slow；bulk/batch/large/many -> slow+bulk）。
本文件的文件名与函数名均避开这些子串，且文件遍历在函数内部循环，不按含 `search/` 的路径做 parametrize，
确保 Fast CI 的 `-m "not embedding and not slow"` 100% 选中。
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[2]

MANAGE_MIRRORS: tuple[Path, ...] = (
    REPO_ROOT / "packages" / "cc-plugin" / "skills" / "manage" / "SKILL.md",
    REPO_ROOT / "packages" / "kimi-plugin" / "skills" / "jfox-manage" / "SKILL.md",
    REPO_ROOT / "skills-recommend" / "pi" / "jfox-common" / "SKILL.md",
    REPO_ROOT / "skills-recommend" / "kimi-cli" / "jfox-common" / "SKILL.md",
)

RETRIEVAL_MIRRORS: tuple[Path, ...] = (
    REPO_ROOT / "packages" / "cc-plugin" / "skills" / "search" / "SKILL.md",
    REPO_ROOT / "packages" / "kimi-plugin" / "skills" / "jfox-search" / "SKILL.md",
    REPO_ROOT / "skills-recommend" / "pi" / "jfox-search" / "SKILL.md",
    REPO_ROOT / "skills-recommend" / "kimi-cli" / "jfox-search" / "SKILL.md",
)

OVERVIEW_MIRRORS: tuple[Path, ...] = (
    REPO_ROOT / "packages" / "cc-plugin" / "skills" / "using-jfox" / "SKILL.md",
    REPO_ROOT / "packages" / "kimi-plugin" / "skills" / "using-jfox" / "SKILL.md",
    REPO_ROOT / "skills-recommend" / "pi" / "jfox-overview" / "SKILL.md",
)


def test_manage_mirrors_document_mount_lifecycle_and_guard() -> None:
    """四端管理/通用 skill 必须同步覆盖 mount 五个子命令、pull 策略、过滤与 kb_readonly 边界。"""
    required_tokens = (
        "挂载知识库",
        "jfox mount add",
        "jfox mount list",
        "jfox mount info",
        "jfox mount sync",
        "jfox mount remove",
        "--pull",
        "--no-pull",
        "--include",
        "--exclude",
        "kb_readonly",
        "mounted read-only",
        "semantic_pending",
        ".mounts/",
    )
    missing: list[str] = []
    for path in MANAGE_MIRRORS:
        text = path.read_text(encoding="utf-8")
        for token in required_tokens:
            if token not in text:
                missing.append(f"{path.relative_to(REPO_ROOT)}: 缺少 {token!r}")
    assert missing == [], "manage/jfox-common 副本缺少只读挂载指引:\n" + "\n".join(missing)


def test_retrieval_mirrors_document_cross_kb_and_readonly_boundary() -> None:
    """四端检索 skill 必须同步覆盖跨库检索、readonly 标注、show --kb 查阅与 mount sync 刷新。"""
    required_tokens = (
        "跨库搜索",
        "--all-kb",
        "default_scope",
        '"readonly": true',
        "[<kb>:ro]",
        "jfox show <note_id> --kb <hit.kb>",
        'code: "kb_readonly"',
        "mounted read-only",
        "jfox mount sync",
    )
    missing: list[str] = []
    for path in RETRIEVAL_MIRRORS:
        text = path.read_text(encoding="utf-8")
        for token in required_tokens:
            if token not in text:
                missing.append(f"{path.relative_to(REPO_ROOT)}: 缺少 {token!r}")
    assert missing == [], "retrieval skill 副本缺少跨库/只读挂载边界指引:\n" + "\n".join(missing)


def test_overview_mirrors_route_mount_and_cross_kb() -> None:
    """三端总览/路由 skill 必须覆盖只读挂载（jfox mount）与跨库检索（--all-kb）。"""
    required_tokens = (
        "jfox mount",
        "--all-kb",
        "只读挂载",
    )
    missing: list[str] = []
    for path in OVERVIEW_MIRRORS:
        text = path.read_text(encoding="utf-8")
        for token in required_tokens:
            if token not in text:
                missing.append(f"{path.relative_to(REPO_ROOT)}: 缺少 {token!r}")
    assert missing == [], "overview/router skill 副本缺少挂载与跨库路由:\n" + "\n".join(missing)
