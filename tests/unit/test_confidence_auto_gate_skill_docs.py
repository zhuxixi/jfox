"""Static contracts for default confidence-driven auto-write gate (#709).

Naming discipline: conftest auto-marks nodeids containing search/suggest/query or
bulk/batch/large/many as slow, and vector/semantic/embedding as embedding+very_slow.
Keep filenames and test function names free of those substrings so Fast CI
(`-m "not embedding and not slow"`) selects 100% of tests here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_PATH = REPO_ROOT / "skills-recommend" / "pi" / "jfox-session-to-permanent" / "SKILL.md"
OVERVIEW_PATH = REPO_ROOT / "skills-recommend" / "pi" / "jfox-overview" / "SKILL.md"
SKILLS_README_PATH = REPO_ROOT / "skills-recommend" / "README.md"


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    rest = text[start:]
    level = heading.split(" ", 1)[0]
    nxt = re.search(rf"\n{re.escape(level)} ", rest[1:])
    return rest if nxt is None else rest[: nxt.start() + 1]


def test_gate_enabled_by_default_with_manual_escape_hatch() -> None:
    """Frontmatter and Step 3.5 must enable the gate by default with manual escape hatch and veto."""
    text = _read_text(SKILL_PATH)
    frontmatter = text.split("---\n", 2)[1]
    assert "默认开启" in frontmatter
    assert "默认关" not in frontmatter

    step35 = _section(text, "### Step 3.5:")
    assert "默认开启" in step35
    assert "默认关" not in step35
    assert "逐条审阅" in step35
    assert "全部手动确认" in step35
    assert "veto" in step35
    assert "本会话剩余候选全部降回人工确认" in step35


def test_s3_allows_grounded_adr_and_blocks_speculation() -> None:
    """S3 whitelist must allow grounded ADR/concepts while keeping speculation/conflicts manual."""
    step35 = _section(_read_text(SKILL_PATH), "### Step 3.5:")
    s3_rows = [line for line in step35.splitlines() if "S3 类型白名单" in line]
    assert len(s3_rows) == 1
    row = s3_rows[0]
    assert "ADR" in row
    assert "概念/机制结论" in row
    assert "未验证推测" in row
    assert "未决待办" in row
    assert "冲突或矛盾" in row


def test_s4_allows_safe_append_and_preserves_existing_tags() -> None:
    """S4 must permit append-only edit while preserving existing tags."""
    text = _read_text(SKILL_PATH)
    step35 = _section(text, "### Step 3.5:")
    s4_rows = [line for line in step35.splitlines() if "S4 安全变更边界" in line]
    assert len(s4_rows) == 1
    row = s4_rows[0]
    assert "末尾增量追加" in row
    assert "jfox edit" in row
    assert "jfox show" in row
    assert "替换全部标签" in row

    step5 = _section(text, "### Step 5:")
    assert "自动末尾增量追加" in step5
    assert "jfox show <已有笔记_id> --kb <target_kb> --json" in step5
    assert "严禁只传 `--tag auto-distilled`" in step5
    assert "--tag <原tag1>" in step5


def test_moc_skips_per_note_prompt_by_default_with_unique_high_score_mount() -> None:
    """Default mode skips per-note MOC prompts and auto-mounts unique high-score MOC."""
    text = _read_text(SKILL_PATH)
    step4 = _section(text, "### Step 4:")
    assert "默认跳过每条新笔记的逐条 MOC 归属弹窗" in step4
    assert "显式全手动模式" in step4

    step5 = _section(text, "### Step 5:")
    assert "唯一高分" in step5
    assert "score >= 0.75" in step5
    assert ">= 0.08" in step5
    assert "jfox moc add-member <MOC_ID> <NEW_NOTE_ID> --kb <target_kb> --json" in step5
    assert "jfox moc update --kb <target_kb>" in step5


def test_auto_mode_advances_chunks_continuously_and_aggregates_manual_items() -> None:
    """Default auto mode advances chunks continuously and emits post-hoc audit table."""
    text = _read_text(SKILL_PATH)
    step4 = _section(text, "### Step 4:")
    assert "跨批自动连续推进" in step4
    assert "人工档汇总队列" in step4

    step5 = _section(text, "### Step 5:")
    assert "本次自动沉淀审计清单" in step5
    assert "| 动作 | 标题 | ID | 目标库 | MOC 挂载 | 放行依据摘要 |" in step5
    assert "jfox edit <ID> --kb <target_kb>" in step5
    assert "jfox delete <ID> --kb <target_kb>" in step5
    assert "jfox list --tag auto-distilled --kb <target_kb>" in step5


def test_overview_and_readme_sync_auto_gate_summary() -> None:
    """Overview skill and skills README must reflect default auto-write with manual review fallback."""
    overview = _read_text(OVERVIEW_PATH)
    readme = _read_text(SKILLS_README_PATH)
    assert "高确信度默认自动落库" in overview
    assert "高确信度默认自动落库" in readme
    assert "强制去重 + 落库前审阅" not in overview
    assert "强制去重 + 落库前审阅" not in readme
