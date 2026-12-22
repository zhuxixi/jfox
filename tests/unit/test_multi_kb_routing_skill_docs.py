"""Static contracts for multi-KB explicit routing in jfox-session-to-permanent (#694).

Naming discipline: conftest auto-marks nodeids containing search/suggest/query as slow
and vector/semantic/embedding as embedding+very_slow. Keep filenames and test function
names free of those substrings so Fast CI (`-m "not embedding and not slow"`) selects
100% of tests here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_PATH = REPO_ROOT / "skills-recommend" / "pi" / "jfox-session-to-permanent" / "SKILL.md"
FENCE_RE = re.compile(r"```[a-z]*\n(.*?)```", re.DOTALL)


def _read_skill() -> str:
    return SKILL_PATH.read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    rest = text[start:]
    level = heading.split(" ", 1)[0]
    nxt = re.search(rf"\n{re.escape(level)} ", rest[1:])
    return rest if nxt is None else rest[: nxt.start() + 1]


def test_discovers_writable_kbs_with_dynamic_current_fallback() -> None:
    """Step 1 must call kb list, exclude readonly mounts, and use dynamic current fallback."""
    text = _read_skill()
    step1 = _section(text, "### Step 1:")
    assert "jfox kb list --json" in step1
    assert '"readonly": true' in step1
    assert "<default_kb>" in step1
    assert "不硬编码" in step1
    assert "test_" in step1 and "zk_test_" in step1


def test_forbids_kb_switch_and_requires_explicit_kb_on_writes() -> None:
    """Must forbid jfox kb switch and pass explicit --kb on add/edit/show/moc writes."""
    text = _read_skill()
    assert "严禁调用 `jfox kb switch`" in text
    step5 = _section(text, "### Step 5:")
    assert "--kb <target_kb>" in step5
    assert 'code: "kb_readonly"' in step5
    assert "kb_warning" in step5
    assert "jfox moc add-member <MOC_ID> <NEW_NOTE_ID> --kb <target_kb>" in step5


def test_separates_cross_kb_dedup_from_target_kb_linking_and_moc() -> None:
    """Step 2 must dedup across --all-kb while scoping links/MOC/list baseline to --kb."""
    text = _read_skill()
    step2 = _section(text, "### Step 2:")
    assert "--type permanent --all-kb --json" in step2
    assert "--kb <target_kb> --json" in step2
    assert "jfox list --type permanent --limit 10 --kb <target_kb> --json" in step2
    assert "hit.readonly: true" in step2
    assert "绝不把其他库的 MOC 当作本条候选的挂载信号" in step2


def test_review_card_displays_target_kb_and_rechecks_links_on_change() -> None:
    """Step 4 must show Target KB in review cards and require link/MOC refresh after change."""
    text = _read_skill()
    step4 = _section(text, "### Step 4:")
    assert "目标库：" in step4
    assert "改目标库联动硬约束" in step4
    assert "--kb B --json" in step4
    assert "jfox show <MOC_ID> --kb <target_kb> --json" in step4


def test_auto_tier_fails_closed_on_ambiguous_target_kb() -> None:
    """Step 3.5 S2 must pass --kb and S5 must fail-closed on ambiguous target KB routing."""
    text = _read_skill()
    step35 = _section(text, "### Step 3.5:")
    assert "jfox similarity check --kb <target_kb>" in step35
    assert "jfox search --type candidate --kb <target_kb>" in step35
    assert "路由歧义" in step35
    assert "fail-closed" in step35


def test_codemode_templates_propagate_and_quote_kb() -> None:
    """Both codemode templates must propagate kb through shq(...) and isolate MOC signals."""
    text = _read_skill()
    t1_blocks = "\n".join(FENCE_RE.findall(_section(text, "### 模板一")))
    t2_blocks = "\n".join(FENCE_RE.findall(_section(text, "### 模板二")))
    assert "--all-kb" in t1_blocks
    assert "shq(c.kb)" in t1_blocks
    assert "r.kb === c.kb" in t1_blocks
    assert "shq(d.kb)" in t2_blocks
    assert "added.kb || d.kb" in t2_blocks
