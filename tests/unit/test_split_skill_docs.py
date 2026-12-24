"""Static anti-drift contracts for the jfox-split skill and overview/README routing.

Naming discipline: conftest auto-marks nodeids containing search/suggest/query as slow,
vector/semantic/embedding as embedding+very_slow, and bulk/batch/large/many as slow+bulk.
Keep filenames and test function names free of those substrings so Fast CI
(`-m "not embedding and not slow"`) selects 100% of tests here.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[2]
SPLIT_SKILL = REPO_ROOT / "skills-recommend" / "pi" / "jfox-split" / "SKILL.md"
OVERVIEW_SKILL = REPO_ROOT / "skills-recommend" / "pi" / "jfox-overview" / "SKILL.md"
SKILLS_README = REPO_ROOT / "skills-recommend" / "README.md"


def test_split_skill_exists_with_valid_frontmatter() -> None:
    """jfox-split SKILL.md must exist with standard frontmatter name and triggers."""
    assert SPLIT_SKILL.is_file(), f"Missing skill file: {SPLIT_SKILL}"
    text = SPLIT_SKILL.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    assert "name: jfox-split" in text
    for trigger in ("拆分知识库", "拆库", "下一个拆哪个", "split kb"):
        assert trigger in text, f"Missing trigger {trigger!r} in jfox-split SKILL.md"


def test_split_skill_covers_core_phases_and_guardrails() -> None:
    """jfox-split must document all five phases and key operational guardrails."""
    text = SPLIT_SKILL.read_text(encoding="utf-8")
    required_tokens = (
        "阶段 0",
        "阶段 1",
        "阶段 2",
        "阶段 3",
        "阶段 4",
        "jfox kb list --json",
        "jfox index rebuild --backlinks --kb",
        "jfox index repair --kb",
        "jfox daemon restart --no-auto-summary",
        "jfox index verify --kb",
        "jfox check --links --kb",
        "jfox archive",
        "jfox mount add",
        "sha256",
        "[[ID|标题]]",
        ".zk/",
        "searchable",
        "default_scope",
        "int",
    )
    missing = [token for token in required_tokens if token not in text]
    assert missing == [], f"jfox-split SKILL.md missing required guardrails: {missing}"


def test_split_skill_stays_open_source_clean() -> None:
    """jfox-split SKILL.md must stay vendor/company neutral with no internal names."""
    text = SPLIT_SKILL.read_text(encoding="utf-8").lower()
    forbidden = ("antcode", "alipay", "zoloz", "poolab", "office_hour", "flipping")
    found = [term for term in forbidden if term in text]
    assert found == [], f"Internal/private terms leaked into jfox-split SKILL.md: {found}"


def test_overview_and_readme_register_split_skill() -> None:
    """jfox-overview and skills-recommend/README.md must both list jfox-split."""
    overview = OVERVIEW_SKILL.read_text(encoding="utf-8")
    readme = SKILLS_README.read_text(encoding="utf-8")

    assert "jfox-split" in overview
    assert "拆分知识库" in overview
    assert "14 个 skill" in overview

    assert "jfox-split" in readme
    assert "14 个 skill" in readme
