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

import re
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
    "索引过时或 `jfox index verify` 异常",
    "Index stale or verify failure",
    "no full rebuild needed",
    "时才 `jfox index rebuild`",
    "run `jfox index rebuild` only after switching the embedding model",
    "the notes changed outside the CLI with their IDs unchanged — re-save",
    "a full `jfox index rebuild` is only needed if",
    "`jfox edit` 重新保存该笔记",
    "re-save the note with `jfox edit`",
    "re-save them with `jfox edit`",
    "`jfox edit` re-saves a single note",
    "need `jfox edit` (one note)",
    "`jfox edit` 重存",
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


# ---- 期望子串（正面断言）----

_MANAGE_ZH = (
    "- **信号**：`jfox index verify` 报告漏索引 / 孤儿",
    "- **修复**：`jfox index repair` 按 verify 差集只修漏索引/孤儿（日常首选）。repair 修不了的三种情况：",
    "verify 通过但检索结果陈旧 | verify 看不到原因（只对账 ID、不比对内容）",
    "| 仅 BM25 关键词索引漂移 | `jfox index bm25-status` 查看，`jfox index rebuild-bm25` 重建 |",
    "| 需要 `jfox index rebuild` 的场景 | 切换 embedding 模型；repair 报 `vector_dimension_warning`（先确认 embedding 模型一致）",
)
_MANAGE_EN = (
    "- Signal: `jfox index verify` reports missing entries or orphans",
    "- Fix: `jfox index repair` fixes only the verify-reported gaps/orphans (preferred). "
    "repair cannot help in three cases:",
    "| Verify passes but results are stale | Verify cannot tell why (it compares IDs, not content)",
    "| BM25-only drift | Inspect with `jfox index bm25-status`, rebuild with `jfox index rebuild-bm25` |",
    "| When `jfox index rebuild` is needed | Switching the embedding model; repair reporting "
    "`vector_dimension_warning` (confirm the embedding model is consistent first)",
)
_SEARCH_EN = (
    "If `jfox index verify` reports missing entries or orphans, run `jfox index repair` first "
    "(it fixes only those). Verify compares IDs, not content, and cannot tell why results are stale: "
    "if notes were changed outside the CLI with their IDs unchanged",
    "Run `jfox index repair` to backfill the missing vector index entries; for BM25-only drift run "
    "`jfox index rebuild-bm25`; see Prerequisites for the remaining `rebuild` cases",
)
_USING_JFOX_ROW = (
    "| `Index not found` / 索引异常 | `jfox index repair` 补齐缺失的向量索引条目（只修 verify 报出的漏索引/孤儿）；",
)
_BACKFILL = (
    "run `jfox index repair` to backfill the missing semantic index entries; "
    "missing entries alone do not need a full rebuild. Run `jfox index rebuild` instead "
    "when notes were edited while the component was missing"
)
_README_83 = (
    "prefer `repair` for everyday index inconsistency; use `rebuild` for a full re-embed after switching "
    "the embedding model, when `repair` reports `vector_dimension_warning` "
    "(confirm the embedding model is consistent first)"
)
_TROUBLESHOOTING = (
    "If `index verify` passes but results are still stale",
    "prefer `repair` for everyday index inconsistency",
    "Use `jfox index rebuild` for a full rebuild after switching the embedding model, when `repair` reports "
    "`vector_dimension_warning` (confirm the embedding model is consistent first)",
)


def _p(*parts: str) -> Path:
    return REPO_ROOT.joinpath(*parts)


# (文件, 该文件必须包含的子串)——按文件语言分组，逐文件钉死。
EXPECTED_SUBSTRINGS: tuple[tuple[Path, tuple[str, ...]], ...] = (
    (_p("packages", "cc-plugin", "skills", "manage", "SKILL.md"), _MANAGE_ZH),
    (_p("packages", "kimi-plugin", "skills", "jfox-manage", "SKILL.md"), _MANAGE_ZH),
    (_p("skills-recommend", "pi", "jfox-common", "SKILL.md"), _MANAGE_ZH),
    (_p("skills-recommend", "kimi-cli", "jfox-common", "SKILL.md"), _MANAGE_EN),
    (_p("packages", "cc-plugin", "skills", "search", "SKILL.md"), _SEARCH_EN),
    (_p("packages", "kimi-plugin", "skills", "jfox-search", "SKILL.md"), _SEARCH_EN),
    (_p("skills-recommend", "pi", "jfox-search", "SKILL.md"), _SEARCH_EN),
    (_p("skills-recommend", "kimi-cli", "jfox-search", "SKILL.md"), _SEARCH_EN),
    (_p("packages", "kimi-plugin", "skills", "using-jfox", "SKILL.md"), _USING_JFOX_ROW),
    (REPO_ROOT / "README.md", (_BACKFILL, _README_83)),
    (_p("docs", "installation.md"), (_BACKFILL,)),
    (_p("docs", "troubleshooting.md"), _TROUBLESHOOTING),
)

# 命令 + 注释成对钉死（多行 regex，^ $ 锚定整行，[ \t]+ 容忍对齐空格但不跨行）：
# 只匹配裸注释会被「命令互换、注释不动」绕过。
_COMMAND_COMMENT_PINS: tuple[tuple[Path, str], ...] = (
    (
        _p("packages", "cc-plugin", "skills", "manage", "SKILL.md"),
        r"^jfox index repair[ \t]+# 按 verify 差集只修漏索引/孤儿（日常首选）$",
    ),
    (
        _p("packages", "cc-plugin", "skills", "manage", "SKILL.md"),
        r"^jfox index rebuild[ \t]+# 全量重建（日常不用；",
    ),
    (
        _p("packages", "kimi-plugin", "skills", "jfox-manage", "SKILL.md"),
        r"^jfox index repair[ \t]+# 按 verify 差集只修漏索引/孤儿（日常首选）$",
    ),
    (
        _p("packages", "kimi-plugin", "skills", "jfox-manage", "SKILL.md"),
        r"^jfox index rebuild[ \t]+# 全量重建（日常不用；",
    ),
    (
        _p("skills-recommend", "pi", "jfox-common", "SKILL.md"),
        r"^jfox index repair[ \t]+# 按 verify 差集只修漏索引/孤儿（日常首选）$",
    ),
    (
        _p("skills-recommend", "pi", "jfox-common", "SKILL.md"),
        r"^jfox index rebuild[ \t]+# 全量重建（日常不用；",
    ),
    (
        _p("skills-recommend", "kimi-cli", "jfox-common", "SKILL.md"),
        r"^jfox index repair[ \t]+# Fix only verify-reported gaps/orphans \(preferred\)$",
    ),
    (
        _p("skills-recommend", "kimi-cli", "jfox-common", "SKILL.md"),
        r"^jfox index rebuild[ \t]+# Full rebuild \(not for daily use: ",
    ),
)

# using-jfox 速查清单必须保持 verify → repair → rebuild 相邻（允许行尾空白，不允许插入其他行）。
_USING_JFOX_SEQUENCE = (
    r"^jfox index verify[ \t]*\njfox index repair[ \t]*\njfox index rebuild[ \t]*$"
)

# 合法的 rebuild 保留句：防过度删除。
KEEP_SUBSTRINGS: tuple[tuple[Path, tuple[str, ...]], ...] = (
    (
        _p("packages", "kimi-plugin", "skills", "jfox-manage", "SKILL.md"),
        (
            "切换后向量维度可能变化，建议随后运行 `jfox index rebuild` 重建索引",
            "jfox index rebuild-bm25",
        ),
    ),
    (REPO_ROOT / "README.md", ("prefer `repair` for everyday index inconsistency",)),
    (
        _p("docs", "troubleshooting.md"),
        (
            "Repair only the missing/orphaned entries reported by verify (preferred)",
            "jfox index repair",
        ),
    ),
)


def test_stale_line_matcher_is_pure() -> None:
    single = "ok\n" + STALE_PHRASES[4] + "\n"
    assert find_stale_lines(single) == [2]

    multi = "a\n" + STALE_PHRASES[0] + "\nb\n" + STALE_PHRASES[7] + "\n"
    assert find_stale_lines(multi) == [2, 4]

    fresh = "- **修复**：`jfox index repair` 按 verify 差集只修漏索引/孤儿\n"
    assert find_stale_lines(fresh) == []
    assert find_stale_lines("") == []


def test_no_stale_rebuild_guidance() -> None:
    violations: list[str] = []
    for path in [*iter_skill_docs(), *EXTRA_DOCS]:
        lines = path.read_text(encoding="utf-8").splitlines()
        for number in find_stale_lines("\n".join(lines)):
            violations.append(
                f"{path.relative_to(REPO_ROOT)}:{number}: {lines[number - 1].strip()}"
            )
    assert violations == [], "旧措辞仍在:\n" + "\n".join(violations)


def test_repair_first_sentences_present() -> None:
    missing: list[str] = []
    for path, fragments in [*EXPECTED_SUBSTRINGS, *KEEP_SUBSTRINGS]:
        content = path.read_text(encoding="utf-8")
        for fragment in fragments:
            if fragment not in content:
                missing.append(f"{path.relative_to(REPO_ROOT)}: 缺少 {fragment[:70]!r}")
    for path, pattern in _COMMAND_COMMENT_PINS:
        if not re.search(pattern, path.read_text(encoding="utf-8"), flags=re.MULTILINE):
            missing.append(f"{path.relative_to(REPO_ROOT)}: 命令与注释未成对匹配 {pattern!r}")
    using_jfox = _p("packages", "kimi-plugin", "skills", "using-jfox", "SKILL.md").read_text(
        encoding="utf-8"
    )
    if not re.search(_USING_JFOX_SEQUENCE, using_jfox, flags=re.MULTILINE):
        missing.append(
            "packages/kimi-plugin/skills/using-jfox/SKILL.md: 速查清单不是 verify → repair → rebuild"
        )
    assert missing == [], "repair-first 新句或保留句缺失:\n" + "\n".join(missing)
