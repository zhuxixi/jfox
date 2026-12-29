"""Static contracts for default confidence-driven auto-write gate (#709, #712).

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
CLAUDE_MD_PATH = REPO_ROOT / "CLAUDE.md"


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
    """Default mode skips per-note MOC prompts and auto-mounts via jfox moc assign (#709/#751)."""
    text = _read_text(SKILL_PATH)
    step4 = _section(text, "### Step 4:")
    assert "默认跳过每条新笔记的逐条 MOC 归属弹窗" in step4
    assert "显式全手动模式" in step4
    assert "jfox moc assign --note-id <NEW_NOTE_ID> --kb <target_kb> --json" in step4

    step5 = _section(text, "### Step 5:")
    assert "jfox moc assign --note-id <NEW_NOTE_ID> --kb <target_kb> --json" in step5
    assert 'decision == "auto_mount"' in step5
    assert "score >= 0.60" in step5
    assert "margin >= 0.25" in step5
    assert "support_count >= 3" in step5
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
    assert "jfox archive <ID> --kb <target_kb>" in step5
    assert "jfox list --tag auto-distilled --kb <target_kb>" in step5


def test_audit_rollback_prefers_archive_and_handles_moc_links() -> None:
    """Rollback guidance must prefer reversible archive, unlink MOC before forced delete (#712),
    and distinguish add rows from append rows (#715 low advisory)."""
    text = _read_text(SKILL_PATH)
    step35 = _section(text, "### Step 3.5:")
    assert "jfox archive" in step35
    assert "jfox unarchive" in step35
    assert "jfox moc remove-member" in step35
    assert "jfox delete --force" in step35
    assert "「新增」行" in step35
    assert "「追加」行" in step35
    assert "切勿对其执行 `archive` 或 `delete`" in step35
    assert "回撤本次末尾增量段" in step35

    step5 = _section(text, "### Step 5:")
    audit_block = step5[step5.index("#### 本次自动沉淀审计清单") :]
    archive_cmd = "jfox archive <ID> --kb <target_kb>"
    unarchive_cmd = "jfox unarchive <ID> --kb <target_kb>"
    remove_cmd = "jfox moc remove-member <MOC_ID> <ID> --kb <target_kb>"
    delete_cmd = "jfox delete <ID> --kb <target_kb> --force"
    edit_cmd = "jfox edit <ID> --kb <target_kb>"

    assert archive_cmd in audit_block
    assert unarchive_cmd in audit_block
    assert remove_cmd in audit_block
    assert delete_cmd in audit_block
    assert edit_cmd in audit_block
    assert "--allow-dangling" not in audit_block
    assert audit_block.index(archive_cmd) < audit_block.index(delete_cmd)
    assert audit_block.index(remove_cmd) < audit_block.index(delete_cmd)
    assert "「新增」行" in audit_block
    assert "「追加」行" in audit_block
    assert "切勿执行 `archive` 或 `delete`" in audit_block
    assert "回撤本次末尾增量段" in audit_block
    assert audit_block.index("「新增」行") < audit_block.index(archive_cmd)
    assert audit_block.index("「追加」行") < audit_block.index(edit_cmd)


def test_s2_policy_documents_dimension_calibration_and_config_override() -> None:
    """S2② must document 512-dim (20/90) vs 1024-dim bge-m3 (45/90) defaults and config override (#714)."""
    step35 = _section(_read_text(SKILL_PATH), "### Step 3.5:")
    s2_rows = [line for line in step35.splitlines() if "S2 去重余量" in line]
    assert len(s2_rows) == 1
    row = s2_rows[0]
    assert "512 维 `20/90`" in row
    assert "1024 维 `bge-m3` `45/90`" in row
    assert "#714" in row
    assert "~/.zk_config.json" in row
    assert "--pass-below" in row


def test_edited_draft_moc_guard_applies_to_default_mode() -> None:
    """MOC signal refresh/skip guard after editing a draft must cover default mode as well (#712/#751)."""
    text = _read_text(SKILL_PATH)
    step4 = _section(text, "### Step 4:")
    moc_block = step4[
        step4.index("**MOC 归属确认") : step4.index("**显式全手动模式（或人工档汇总超 5 条）")
    ]
    before_manual, manual_only = moc_block.split("- **显式全手动模式", 1)

    assert "- **改稿后 MOC 信号刷新守卫" in before_manual
    assert "默认模式与全手动模式通用" in before_manual
    assert "不得复用修改前的 Step 2 信号" in before_manual
    assert "jfox moc assign" in before_manual
    assert "--kb <target_kb>" in before_manual
    assert "jfox moc update --kb <target_kb>" in before_manual
    assert "重新跑 `suggest-links" not in manual_only

    step5 = _section(text, "### Step 5:")
    auto_mount_lines = [line for line in step5.splitlines() if "MOC 自动挂载" in line]
    assert len(auto_mount_lines) == 1
    auto_mount = auto_mount_lines[0]
    assert "严禁复用改稿前的旧信号" in auto_mount
    assert "jfox moc assign --note-id <NEW_NOTE_ID> --kb <target_kb> --json" in auto_mount
    assert "跳过自动挂载" in auto_mount
    assert "jfox moc update --kb <target_kb>" in auto_mount


def test_claude_md_registers_auto_gate_contract_test() -> None:
    """CLAUDE.md Agent Integrations & Skills section must list this static contract test (#712)."""
    claude_text = _read_text(CLAUDE_MD_PATH)
    skills_section = _section(claude_text, "## Agent Integrations & Skills")
    assert "tests/unit/test_confidence_auto_gate_skill_docs.py" in skills_section
    assert "jfox-session-to-permanent" in skills_section
    assert "#709" in skills_section


def test_overview_and_readme_sync_auto_gate_summary() -> None:
    """Overview skill and skills README must reflect default auto-write with manual review fallback."""
    overview = _read_text(OVERVIEW_PATH)
    readme = _read_text(SKILLS_README_PATH)
    assert "高确信度默认自动落库" in overview
    assert "高确信度默认自动落库" in readme
    assert "强制去重 + 落库前审阅" not in overview
    assert "强制去重 + 落库前审阅" not in readme
