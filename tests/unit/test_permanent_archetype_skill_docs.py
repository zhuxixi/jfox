"""Static contract tests for permanent note 9-archetype and status-axis Skill docs (#736).

Naming discipline: avoid substrings that trigger conftest slow/embedding markers
(search/suggest/query/bulk/batch/vector/semantic/embedding).
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS_ROOT = REPO_ROOT / "skills-recommend" / "pi"

NINE_ARCHETYPES: tuple[str, ...] = (
    "gotcha",
    "playbook",
    "mechanism",
    "profile",
    "adr",
    "rule",
    "eval",
    "study",
    "snapshot",
)


def _read(rel: str) -> str:
    return (SKILLS_ROOT / rel).read_text(encoding="utf-8")


def test_session_to_permanent_documents_nine_archetypes_and_status_axis() -> None:
    text = _read("jfox-session-to-permanent/SKILL.md")
    for archetype in NINE_ARCHETYPES:
        assert f"`{archetype}`" in text, f"Missing archetype `{archetype}` in session-to-permanent"
    assert "--subtype" in text
    assert "--status hypothesis" in text
    assert "--as-of" in text
    assert "jfox deprecate" in text
    assert "> 依据：" in text
    assert "## 变更日志" in text
    # Legacy rigid v1 headings must not reappear as the mandatory template skeleton
    assert "## 为什么（背景与依据）" not in text
    assert "## 类型段目录" not in text


def test_common_skill_documents_archetype_and_deprecate_commands() -> None:
    text = _read("jfox-common/SKILL.md")
    for archetype in NINE_ARCHETYPES:
        assert archetype in text
    assert "jfox deprecate" in text
    assert "--include-deprecated" in text
    assert "--status hypothesis" in text
    assert "--status active" in text


def test_retrieval_skill_documents_status_filtering_and_hypothesis_guard() -> None:
    text = _read("jfox-search/SKILL.md")
    assert "--subtype" in text
    assert "--status" in text
    assert "--include-deprecated" in text
    assert "hypothesis" in text
    assert "never cite it as established fact" in text


def test_organize_and_promote_skills_link_archetypes_and_deprecate() -> None:
    for rel in ("jfox-organize/SKILL.md", "jfox-promote/SKILL.md"):
        text = _read(rel)
        for archetype in NINE_ARCHETYPES:
            assert archetype in text, f"{rel} missing archetype {archetype}"
        assert "--subtype" in text
        assert "jfox deprecate" in text


def test_readme_documents_permanent_archetypes_and_deprecate() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for archetype in NINE_ARCHETYPES:
        assert f"`{archetype}`" in readme
    assert "jfox deprecate" in readme
    assert "`hypothesis`" in readme
    assert "`deprecated`" in readme
