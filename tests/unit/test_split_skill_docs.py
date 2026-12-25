"""Static anti-drift contracts for the jfox-split skill and its registry (#701).

Naming discipline: tests/conftest.py auto-marks pytest nodeids containing
search/suggest/query as slow, vector/semantic/embedding as embedding+very_slow,
and bulk/batch/large/many as slow+bulk. Keep this module name, test function
names, and parametrize IDs completely free of those substrings so Fast CI
(`-m "not embedding and not slow"`) selects 100% of tests here.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Sequence

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS_PI_DIR = REPO_ROOT / "skills-recommend" / "pi"
SPLIT_SKILL_PATH = SKILLS_PI_DIR / "jfox-split" / "SKILL.md"
OVERVIEW_SKILL_PATH = SKILLS_PI_DIR / "jfox-overview" / "SKILL.md"
SKILLS_README_PATH = REPO_ROOT / "skills-recommend" / "README.md"

# Open-source hygiene patterns that must never appear in skills-recommend/pi/jfox-split/SKILL.md.
FORBIDDEN_PRIVATE_PATTERNS: tuple[str, ...] = (
    r"/home/elling\b",
    r"/Users/elling\b",
    r"zhuxixi/jfox-kb",
    r"\b7700K\b",
    r"\baliyun\b",
    r"\bdingtalk\b",
    r"\bfeishu\b",
)


def parse_skill_frontmatter(text: str) -> dict[str, str]:
    """Parse YAML frontmatter at the top of a SKILL.md document (pure helper)."""
    match = re.match(r"^---\n(.*?)\n---\n", text, flags=re.DOTALL)
    if match is None:
        raise ValueError("Missing YAML frontmatter block")
    data = yaml.safe_load(match.group(1))
    if not isinstance(data, dict):
        raise ValueError("YAML frontmatter must decode to a mapping")
    return {str(k): str(v) for k, v in data.items()}


def extract_markdown_section(text: str, heading: str) -> str:
    """Extract a markdown section from `heading` up to the next same-level heading (pure helper)."""
    level = heading.split(" ", 1)[0]
    if not level or set(level) != {"#"}:
        raise ValueError(f"Heading must start with markdown hashes: {heading!r}")
    pattern = re.compile(rf"^{re.escape(heading)}[^\n]*$", flags=re.MULTILINE)
    match = pattern.search(text)
    if match is None:
        raise ValueError(f"Heading not found: {heading!r}")
    rest = text[match.start() :]
    next_heading = re.search(rf"^{re.escape(level)} ", rest[1:], flags=re.MULTILINE)
    return rest if next_heading is None else rest[: next_heading.start() + 1]


def find_private_leaks(text: str, patterns: Sequence[str]) -> list[str]:
    """Return all regex patterns matched case-insensitively inside `text` (pure helper)."""
    hits: list[str] = []
    for pattern in patterns:
        if re.search(pattern, text, flags=re.IGNORECASE):
            hits.append(pattern)
    return hits


def test_frontmatter_parser_is_pure() -> None:
    """Frontmatter parser decodes valid blocks and rejects malformed ones."""
    sample = "---\nname: demo-skill\ndescription: |\n  Hello world\n---\n\n# Body\n"
    parsed = parse_skill_frontmatter(sample)
    assert parsed["name"] == "demo-skill"
    assert "Hello world" in parsed["description"]

    with pytest.raises(ValueError, match="Missing YAML frontmatter"):
        parse_skill_frontmatter("# No frontmatter\n")

    with pytest.raises(ValueError, match="mapping"):
        parse_skill_frontmatter("---\n- just-a-list\n---\n")


def test_section_extractor_is_pure() -> None:
    """Section extractor isolates exact heading boundaries without bleeding into siblings."""
    doc = (
        "# Title\n\n"
        "## Stage A\n\n"
        "alpha line\n\n"
        "### Child A1\n\n"
        "child line\n\n"
        "## Stage B\n\n"
        "beta line\n"
    )
    stage_a = extract_markdown_section(doc, "## Stage A")
    assert "alpha line" in stage_a
    assert "child line" in stage_a
    assert "beta line" not in stage_a

    stage_b = extract_markdown_section(doc, "## Stage B")
    assert "beta line" in stage_b
    assert "alpha line" not in stage_b

    with pytest.raises(ValueError, match="Heading not found"):
        extract_markdown_section(doc, "## Missing")


def test_private_leak_scanner_is_pure() -> None:
    """Leak scanner flags forbidden patterns case-insensitively and passes clean text."""
    patterns = (r"/home/alice\b", r"\bCorpInternal\b")
    assert find_private_leaks("use ~/.zettelkasten/<target>", patterns) == []
    assert find_private_leaks("see /home/alice/notes and corpinternal", patterns) == list(patterns)


def test_split_skill_frontmatter_and_triggers() -> None:
    """SKILL.md must declare name `jfox-split` and bilingual trigger keywords."""
    text = SPLIT_SKILL_PATH.read_text(encoding="utf-8")
    fm = parse_skill_frontmatter(text)
    assert fm["name"] == "jfox-split"
    desc = fm["description"]
    for token in ("拆分知识库", "拆库", "split kb", "L0 L1 MOC", "jfox-split"):
        assert token in desc, f"Missing trigger/description token: {token!r}"


def test_split_skill_covers_stage_zero_and_zero_write_gate() -> None:
    """Stage 0 inventory and Stage 1 zero-write boundary audit contracts must be present."""
    text = SPLIT_SKILL_PATH.read_text(encoding="utf-8")

    stage0 = extract_markdown_section(text, "## 阶段 0｜")
    for token in (
        "jfox kb list --json",
        "default_scope",
        "searchable",
        "> 60%",
        "< 40%",
    ):
        assert token in stage0, f"Stage 0 missing {token!r}"

    stage1 = extract_markdown_section(text, "## 阶段 1｜")
    for token in (
        "零写入门禁",
        "permanent",
        "structure",
        "session",
        "fleeting",
        "candidate",
        "literature",
        "跨领域顶层总览 MOC",
        "跨 MOC 重叠笔记",
        "未挂图存量补漏",
        "隐私与敏感项强制拦截排除",
        "明确确认",
    ):
        assert token in stage1, f"Stage 1 missing {token!r}"


def test_split_skill_covers_backup_migration_and_diff_index_repair() -> None:
    """Stage 2 must require tar.gz backup, sha256 log, no kb switch, diff index ops, and restart."""
    text = SPLIT_SKILL_PATH.read_text(encoding="utf-8")
    stage2 = extract_markdown_section(text, "## 阶段 2｜")
    for token in (
        "tar.gz",
        "~/.zk_config.json",
        "sha256",
        "jfox init --name <target>",
        "--no-default",
        "jfox kb current --json",
        "jfox kb switch",
        "jfox index rebuild --backlinks --kb <target>",
        "jfox index repair --kb <source>",
        "jfox daemon restart --no-auto-summary",
        "Error finding id",
        "jfox index verify --kb <target>",
        "jfox index verify --kb <source>",
    ):
        assert token in stage2, f"Stage 2 missing {token!r}"


def test_split_skill_covers_hygiene_pitfalls_and_l0_l1_moc() -> None:
    """Stage 3 must cover pre-push secret rescan, link checks, 3 pitfalls, and 1 L0 + N L1 MOC."""
    text = SPLIT_SKILL_PATH.read_text(encoding="utf-8")
    stage3 = extract_markdown_section(text, "## 阶段 3｜")
    for token in (
        "复扫",
        "jfox check --links",
        "0.88",
        "jfox redirect",
        "jfox archive <old_id>",
        "jfox delete <old_id> --force --kb <target>",
        "archived: true",
        "'<' not supported between instances of 'int' and 'str'",
        "1 L0 + N L1",
        "[[ID|标题]]",
        "100%",
        "0 孤儿节点",
        "单一连通分量",
    ):
        assert token in stage3, f"Stage 3 missing {token!r}"


def test_split_skill_covers_git_publish_mount_and_git_sync() -> None:
    """Stage 4 must cover .gitignore guard, mount handoff, jfox git-sync loop, and final reminders."""
    text = SPLIT_SKILL_PATH.read_text(encoding="utf-8")
    stage4 = extract_markdown_section(text, "## 阶段 4｜")
    for token in (
        ".gitignore",
        ".zk/",
        ".DS_Store",
        "notes/session/",
        "notes/fleeting/",
        "notes/candidate/",
        "git diff --cached",
        "README.md",
        "jfox mount add",
        "jfox mount sync",
        "jfox git-sync enable <target>",
        "jfox git-sync mount enable",
        "jfox daemon restart --no-auto-summary",
        "jfox git-sync status --json",
        "jfox git-sync run",
        'default_scope: "all"',
        "searchable",
        "--no-default-search",
        "删除",
        "护栏",
    ):
        assert token in stage4, f"Stage 4 missing {token!r}"


def test_split_skill_has_no_private_or_host_specific_leaks() -> None:
    """The published skill must remain open-source generic without private paths or identifiers."""
    text = SPLIT_SKILL_PATH.read_text(encoding="utf-8")
    leaks = find_private_leaks(text, FORBIDDEN_PRIVATE_PATTERNS)
    assert leaks == [], f"Found private/host-specific patterns in jfox-split SKILL.md: {leaks}"


def test_overview_and_readme_register_split_skill_with_exact_count() -> None:
    """jfox-overview and skills-recommend/README.md must list jfox-split and match disk count."""
    actual_skills = sorted(p.parent.name for p in SKILLS_PI_DIR.glob("*/SKILL.md"))
    expected_count = len(actual_skills)
    assert "jfox-split" in actual_skills

    overview_text = OVERVIEW_SKILL_PATH.read_text(encoding="utf-8")
    assert "`jfox-split`" in overview_text
    assert "**jfox-split**" in overview_text
    assert f"{expected_count} 个 skill 一句话职责：" in overview_text
    # jfox-overview itself is the router, so the other (N - 1) skills must appear in its bullets.
    for skill_name in actual_skills:
        if skill_name == "jfox-overview":
            continue
        assert f"**{skill_name}**" in overview_text, f"jfox-overview missing {skill_name}"

    readme_text = SKILLS_README_PATH.read_text(encoding="utf-8")
    assert f"（{expected_count} 个 skill）" in readme_text
    assert "jfox-split/" in readme_text
    assert "**jfox-split**" in readme_text
    for skill_name in actual_skills:
        assert f"{skill_name}/" in readme_text, f"README tree missing {skill_name}/"
        assert f"**{skill_name}**" in readme_text, f"README list missing {skill_name}"
