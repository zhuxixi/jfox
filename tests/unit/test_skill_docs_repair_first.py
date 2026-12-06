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


# ---- 期望子串（正面断言）----

_ZH_CONDITION = (
    "仅当切换了 embedding 模型、repair 报 `vector_dimension_warning`、"
    "或 ChromaDB 报 `Error finding id` 时才 `jfox index rebuild`"
)
_EN_CONDITION = (
    "run `jfox index rebuild` only after switching the embedding model, "
    "if repair reports `vector_dimension_warning`, or if ChromaDB reports `Error finding id`"
)

_MANAGE_ZH = (
    "- **修复**：`jfox index repair` 按 verify 差集只修漏索引/孤儿；" + _ZH_CONDITION,
    "| 索引过时或 `jfox index verify` 异常 | 运行 `jfox index repair`（只修 verify 报出的漏索引/孤儿）；"
    + _ZH_CONDITION
    + " |",
    "# 按 verify 差集只修漏索引/孤儿（日常首选）",
    "# 全量重建（日常不用；仅切换 embedding 模型 / repair 报 vector_dimension_warning / "
    "ChromaDB 报 Error finding id 时）",
)
_MANAGE_EN = (
    "- Fix: `jfox index repair` (fixes only the verify-reported gaps/orphans); " + _EN_CONDITION,
    "| Index stale or verify failure | Run `jfox index repair` (fixes only the verify-reported gaps/orphans); "
    + _EN_CONDITION
    + " |",
    "# Fix only verify-reported gaps/orphans (preferred)\n",
    "# Full rebuild (not for daily use: only after switching embedding models, when repair reports "
    'vector_dimension_warning, or on ChromaDB "Error finding id" corruption)',
)
_SEARCH_EN = (
    "If `jfox index verify` reports mismatches, run `jfox index repair` first; "
    + _EN_CONDITION
    + ".",
    "Run `jfox index repair` to backfill the missing index entries; "
    "run `jfox index rebuild` only under the conditions listed in Prerequisites",
)
_USING_JFOX = (
    "\njfox index repair\n",
    "| `Index not found` / 索引异常 | `jfox index repair`（只修 verify 报出的漏索引/孤儿）；"
    + _ZH_CONDITION
    + " |",
)
_BACKFILL = "run `jfox index repair` to backfill the semantic index (no full rebuild needed)."
_README_83 = (
    "prefer `repair` for everyday index inconsistency; use `rebuild` only when switching the embedding "
    "model, when `repair` reports `vector_dimension_warning`, or when ChromaDB reports `Error finding id` "
    "corruption."
)
_TROUBLESHOOTING_41 = (
    "Use `jfox index rebuild` for a full rebuild after switching the embedding model, when `repair` reports "
    "`vector_dimension_warning`, or when ChromaDB reports `Error finding id` corruption."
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
    (_p("packages", "kimi-plugin", "skills", "using-jfox", "SKILL.md"), _USING_JFOX),
    (REPO_ROOT / "README.md", (_BACKFILL, _README_83)),
    (_p("docs", "installation.md"), (_BACKFILL,)),
    (_p("docs", "troubleshooting.md"), (_TROUBLESHOOTING_41,)),
)

# 合法的 rebuild 保留句：防过度删除。
KEEP_SUBSTRINGS: tuple[tuple[Path, tuple[str, ...]], ...] = (
    (
        _p("packages", "kimi-plugin", "skills", "jfox-manage", "SKILL.md"),
        ("切换后向量维度可能变化，建议随后运行 `jfox index rebuild` 重建索引",),
    ),
    (
        _p("packages", "kimi-plugin", "skills", "jfox-manage", "SKILL.md"),
        ("jfox index rebuild-bm25",),
    ),
    (REPO_ROOT / "README.md", ("prefer `repair` for everyday index inconsistency",)),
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
    assert missing == [], "repair-first 新句或保留句缺失:\n" + "\n".join(missing)
