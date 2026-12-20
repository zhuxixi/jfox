"""Static contracts for the S2 dedup gate docs across three platforms."""

from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[2]
SESSION_SKILLS = [
    REPO_ROOT / "skills-recommend/pi/jfox-session-to-permanent/SKILL.md",
    REPO_ROOT / "packages/cc-plugin/skills/session-to-permanent/SKILL.md",
    REPO_ROOT / "packages/kimi-plugin/skills/jfox-session-to-permanent/SKILL.md",
]
COMMAND_REFS = [
    REPO_ROOT / "skills-recommend/pi/jfox-common/SKILL.md",
    REPO_ROOT / "packages/cc-plugin/skills/manage/SKILL.md",
    REPO_ROOT / "packages/kimi-plugin/skills/jfox-manage/SKILL.md",
]


def test_platform_docs_use_similarity_gate():
    for path in SESSION_SKILLS:
        text = path.read_text(encoding="utf-8")
        assert "jfox similarity check" in text
        assert "verdict=new" in text or "`verdict=new`" in text
        assert "unavailable" in text
        s2_rows = [line for line in text.splitlines() if "S2 去重余量" in line]
        assert s2_rows, f"{path}: missing S2 去重余量 row"
        for row in s2_rows:
            assert "`gray`" in row, f"{path}: S2 row missing gray verdict"
            assert "`covered`" in row, f"{path}: S2 row missing covered verdict"
        assert "0.5–0.65" not in text
        assert text.count("--mode semantic") == 0


def test_s2_recheck_is_pinned_to_similarity_gate():
    for path in SESSION_SKILLS:
        text = path.read_text(encoding="utf-8")
        assert "落库前重跑一次 `jfox similarity check`" in text


def test_command_references_list_similarity():
    for path in COMMAND_REFS:
        text = path.read_text(encoding="utf-8")
        assert "jfox similarity stats" in text
        assert "jfox similarity check" in text


def test_step5_prewrite_dedup_recheck_synced_across_platforms():
    """#528: 三平台 session-to-permanent 均须在 Step 2 记基线、Step 5 执行二次轻复核并统一人工/自动档口径。"""
    for path in SESSION_SKILLS:
        text = path.read_text(encoding="utf-8")
        assert "记录本步基线快照" in text, f"{path}: missing Step 2 baseline snapshot guidance"
        assert (
            "date +%Y-%m-%dT%H:%M:%S" in text
        ), f"{path}: missing local timestamp baseline command"
        assert "落库前二次轻复核（人工确认路径" in text, f"{path}: missing Step 5 pre-write recheck"
        assert (
            "按 ID 倒序" in text
        ), f"{path}: missing accurate ID-descending ordering note for jfox list"
        assert "ID diff" in text, f"{path}: missing ID diff comparison guidance"
        assert "排除本会话自身写入" in text, f"{path}: missing self-write exclusion rule"
        assert "非本会话新建" in text, f"{path}: missing external-new-note overlap scope"
        assert "jfox list --type permanent --limit 10" in text, f"{path}: missing recent list check"
        assert "暂停写入该条" in text, f"{path}: missing pause-and-report guidance"
        assert "默认不传 `--force`" in text, f"{path}: missing no --force dedup gate rule"
        assert (
            "无需重复执行人工路径的二次轻复核" in text
        ), f"{path}: missing unified auto-tier scope"

    pi_text = SESSION_SKILLS[0].read_text(encoding="utf-8")
    assert "基线快照仍按 Step 2 正文先行执行" in pi_text
    assert "Step 2 的基线快照" in pi_text


def test_list_meta_returns_newest_created_id_first(tmp_path):
    """#528 CR 契约钉住：NoteIndex.list_meta(type=PERMANENT, limit=N) 返回最新创建的 N 条（按 ID 倒序）。"""
    from datetime import datetime

    from jfox.config import ZKConfig
    from jfox.models import Note, NoteType
    from jfox.note_index import NoteIndex

    cfg = ZKConfig(base_dir=tmp_path)
    cfg.ensure_dirs()
    perm_dir = cfg.notes_dir / NoteType.PERMANENT.value
    for i in range(1, 5):
        n = Note(
            id=f"2026122000000{i}",
            title=f"Note {i}",
            content=f"Body {i}",
            type=NoteType.PERMANENT,
            created=datetime(2026, 12, 20, 0, 0, i),
            updated=datetime(2026, 12, 20, 0, 0, i),
        )
        (perm_dir / f"{n.id}-note-{i}.md").write_text(n.to_markdown(), encoding="utf-8")

    idx = NoteIndex(cfg)
    idx.rebuild()
    top2 = idx.list_meta(note_type=NoteType.PERMANENT, limit=2)
    assert [m.id for m in top2] == ["20261220000004", "20261220000003"]
