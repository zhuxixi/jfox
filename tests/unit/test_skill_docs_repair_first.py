"""技能文档 repair-first 口径的静态防漂移测试（#621）。

只做子串匹配、不做语义判定：守住 #618 之后被删掉的旧措辞不再回来，
并确认 repair-first 的新句与合法的 rebuild 保留句都还在。

命名纪律：conftest 按 nodeid 子串自动打标（search/suggest/query → slow；
vector/semantic/embedding → embedding+very_slow；bulk/batch/large/many → slow+bulk），
命中即被 Fast CI 的 ``not embedding and not slow`` 静默 deselect。本文件的
文件名与函数名都避开这些子串，且不按被测文件 parametrize（id 含 skills/search/
会中招），文件遍历在函数内循环。
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# 被废弃的旧措辞：出现即失败（逐行、大小写敏感的子串匹配）。
STALE_PHRASES: tuple[str, ...] = (
    "If search index is stale, run `jfox index rebuild`",
    '**"Index not found"**: Run `jfox index rebuild`',
    "| Index stale or verify failure | Run `jfox index rebuild` |",
    "- Fix: `jfox index rebuild`",
    "索引过时或 `jfox index verify` 异常 | 运行 `jfox index rebuild`",
    "**修复**：`jfox index rebuild` 重建搜索索引",
    "`Index not found` / 索引异常 | `jfox index rebuild`",
    "run `jfox index rebuild` to backfill the semantic index",
)

# 只扫这两棵技能子树：不从 REPO_ROOT 整树 rglob，否则主 checkout 下
# .pi/worktrees/ 里其他分支的陈旧副本会被扫进来。
SKILL_TREES: tuple[Path, ...] = (REPO_ROOT / "packages", REPO_ROOT / "skills-recommend")

# 技能之外的受守文档：旧措辞第 8 条只出现在 README 与 installation；troubleshooting 一并守门。
EXTRA_DOCS: tuple[Path, ...] = (
    REPO_ROOT / "README.md",
    REPO_ROOT / "docs" / "installation.md",
    REPO_ROOT / "docs" / "troubleshooting.md",
)


def find_stale_lines(text: str) -> list[int]:
    """返回含旧措辞的行号（1-based，升序）。纯函数：不读盘、不依赖仓库路径。"""
    hits: list[int] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if any(phrase in line for phrase in STALE_PHRASES):
            hits.append(number)
    return hits


def iter_skill_docs() -> list[Path]:
    """两棵技能子树下的全部 SKILL.md（排序）。"""
    found: list[Path] = []
    for tree in SKILL_TREES:
        found.extend(tree.rglob("SKILL.md"))
    return sorted(found)


def test_stale_line_matcher_is_pure() -> None:
    single = "ok\n" + STALE_PHRASES[4] + "\n"
    assert find_stale_lines(single) == [2]

    multi = "a\n" + STALE_PHRASES[0] + "\nb\n" + STALE_PHRASES[7] + "\n"
    assert find_stale_lines(multi) == [2, 4]

    fresh = "- **修复**：`jfox index repair` 按 verify 差集只修漏索引/孤儿\n"
    assert find_stale_lines(fresh) == []
    assert find_stale_lines("") == []
