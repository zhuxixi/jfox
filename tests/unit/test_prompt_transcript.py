"""transcript context 测试：full/targeted/prompt_only 三种模式与 occurrence 定位。"""

import json
from pathlib import Path

import pytest

from jfox.prompts.transcript import (
    read_transcript,
    select_context,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

# 允许的 transcript 根目录（测试内虚拟）
ALLOWED_ROOT = "/allowed"


def _write_transcript(tmp_path, messages, name="t.jsonl"):
    """写一个 CC transcript JSONL 文件，返回路径。"""
    path = tmp_path / name
    lines = []
    for msg in messages:
        lines.append(json.dumps(msg, ensure_ascii=False))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _user_msg(text, uuid="u1"):
    return {
        "type": "user",
        "message": {"role": "user", "content": text},
        "uuid": uuid,
    }


def _assistant_msg(text):
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


def _simple_session():
    return [
        _user_msg("第一条消息", uuid="u1"),
        _assistant_msg("回复一"),
        _user_msg("第二条消息", uuid="u2"),
        _assistant_msg("回复二"),
        _user_msg("第三条消息", uuid="u3"),
        _assistant_msg("回复三"),
    ]


# ---------------------------------------------------------------------------
# read_transcript
# ---------------------------------------------------------------------------


def test_read_transcript_parses_user_assistant(tmp_path):
    path = _write_transcript(tmp_path, _simple_session())
    doc = read_transcript(path)
    assert doc.total_messages == 6
    assert doc.user_count == 3
    # user 消息有序号
    assert doc.user_texts == ["第一条消息", "第二条消息", "第三条消息"]


def test_read_transcript_skips_metadata_lines(tmp_path):
    """非 user/assistant 行（summary/ai-title 等）跳过。"""
    msgs = [
        {"type": "summary", "summary": "AI title"},
        _user_msg("实际消息"),
        {"type": "system", "content": "sys"},
    ]
    path = _write_transcript(tmp_path, msgs)
    doc = read_transcript(path)
    assert doc.user_count == 1


def test_read_transcript_missing_file_returns_empty(tmp_path):
    doc = read_transcript(tmp_path / "nonexistent.jsonl")
    assert doc.total_messages == 0


# ---------------------------------------------------------------------------
# select_context：full mode
# ---------------------------------------------------------------------------


def test_select_context_full_when_under_limit(tmp_path):
    path = _write_transcript(tmp_path, _simple_session())
    doc = read_transcript(path)
    targets = [
        {"prompt_id": 1, "prompt": "第二条消息", "transcript_user_index": 2},
    ]
    result = select_context(doc, targets, max_transcript_chars=100000)
    assert result.mode == "full"
    assert "第一条消息" in result.text  # 完整 session 在上下文里
    assert "第三条消息" in result.text


# ---------------------------------------------------------------------------
# select_context：targeted mode（超预算时降级）
# ---------------------------------------------------------------------------


def test_select_context_targeted_when_over_limit(tmp_path):
    path = _write_transcript(tmp_path, _simple_session())
    doc = read_transcript(path)
    targets = [
        {"prompt_id": 1, "prompt": "第二条消息", "transcript_user_index": 2},
    ]
    # 很小的预算 → 降级为 targeted（目标 prompt 周围的 bounded turns）
    result = select_context(doc, targets, max_transcript_chars=50)
    assert result.mode == "targeted"
    # 目标 prompt 上下文保留
    assert "第二条消息" in result.text


def test_select_context_targeted_includes_nearby_turns(tmp_path):
    path = _write_transcript(tmp_path, _simple_session())
    doc = read_transcript(path)
    targets = [
        {"prompt_id": 1, "prompt": "第二条消息", "transcript_user_index": 2},
    ]
    result = select_context(doc, targets, max_transcript_chars=50, turns_before=1, turns_after=1)
    assert result.mode == "targeted"
    # 前后各 1 个 turn：第一条消息（前）+ 回复二（后）应该在
    assert "第一条消息" in result.text
    assert "回复二" in result.text
    # 但第三条消息（超出 ±1 turn）不该在
    assert "第三条消息" not in result.text


# ---------------------------------------------------------------------------
# select_context：prompt_only mode
# ---------------------------------------------------------------------------


def test_select_context_prompt_only_when_doc_empty(tmp_path):
    from jfox.prompts.transcript import TranscriptDocument

    empty_doc = TranscriptDocument(messages=[], user_texts=[], user_indices=[])
    targets = [{"prompt_id": 1, "prompt": "只有prompt"}]
    result = select_context(empty_doc, targets, max_transcript_chars=100000)
    assert result.mode == "prompt_only"
    assert "只有prompt" in result.text


def test_select_context_prompt_only_when_occurrence_not_found(tmp_path):
    path = _write_transcript(tmp_path, _simple_session())
    doc = read_transcript(path)
    targets = [
        {"prompt_id": 1, "prompt": "不存在的消息", "transcript_user_index": None},
    ]
    result = select_context(doc, targets, max_transcript_chars=100000)
    assert result.mode == "prompt_only"


# ---------------------------------------------------------------------------
# occurrence 定位：重复文本不能永远命中第一条
# ---------------------------------------------------------------------------


def test_repeated_identical_prompts_consume_different_occurrences(tmp_path):
    """同一文本出现 3 次，3 个 target 应各自定位到不同 occurrence。"""
    msgs = [
        _user_msg("重复的问题", uuid="u1"),
        _assistant_msg("回答一"),
        _user_msg("重复的问题", uuid="u2"),
        _assistant_msg("回答二"),
        _user_msg("重复的问题", uuid="u3"),
        _assistant_msg("回答三"),
    ]
    path = _write_transcript(tmp_path, msgs)
    doc = read_transcript(path)
    # 三个 target 都指向相同文本但不同 index
    targets = [
        {"prompt_id": 1, "prompt": "重复的问题", "transcript_user_index": 1},
        {"prompt_id": 2, "prompt": "重复的问题", "transcript_user_index": 2},
        {"prompt_id": 3, "prompt": "重复的问题", "transcript_user_index": 3},
    ]
    result = select_context(doc, targets, max_transcript_chars=100000)
    assert result.mode == "full"
    # 三个都找到了各自的 occurrence
    assert len(result.found_occurrences) == 3
    assert result.found_occurrences[1] == 1  # prompt 1 → user index 1
    assert result.found_occurrences[2] == 2
    assert result.found_occurrences[3] == 3


# ---------------------------------------------------------------------------
# transcript root 安全校验
# ---------------------------------------------------------------------------


def test_path_outside_allowed_root_rejected(tmp_path):
    """transcript path 不在允许的根目录内 → 返回空文档（prompt-only 降级）。"""
    from jfox.prompts.transcript import read_transcript_safe

    outside = tmp_path / "outside" / "t.jsonl"
    outside.parent.mkdir()
    _write_transcript(tmp_path / "outside", _simple_session())
    doc = read_transcript_safe(outside, allowed_roots=[str(tmp_path / "allowed")])
    assert doc.total_messages == 0


def test_path_inside_allowed_root_accepted(tmp_path):
    from jfox.prompts.transcript import read_transcript_safe

    allowed = tmp_path / "allowed"
    allowed.mkdir()
    path = _write_transcript(allowed, _simple_session())
    doc = read_transcript_safe(path, allowed_roots=[str(allowed)])
    assert doc.user_count == 3


# ---------------------------------------------------------------------------
# Antigravity transcript.jsonl 适配（#651）
# ---------------------------------------------------------------------------


def _antigravity_session():
    return [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "content": (
                "<USER_REQUEST>\n分析 Antigravity transcript 解析\n</USER_REQUEST>\n"
                "<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-20T10:00:00+08:00.\n"
                "</ADDITIONAL_METADATA>"
            ),
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "thinking": "internal secret chain-of-thought only",
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "thinking": "should never appear in output",
            "tool_calls": [{"name": "read_file", "args": {"Path": "/tmp/a.py"}}],
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "GENERIC",
            "content": "raw tool output should be skipped",
        },
        {
            "step_index": 4,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "thinking": "more private reasoning",
            "content": "已经读完文件，结论如下。",
        },
        {
            "step_index": 5,
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "content": "system notice skipped",
        },
        {
            "step_index": 6,
            "source": "SYSTEM",
            "type": "CHECKPOINT",
            "content": "checkpoint skipped",
        },
        {
            "step_index": 7,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "content": "纯文本无标签追问",
        },
        {
            "step_index": 8,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "content": "收到追问并执行。",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}],
        },
    ]


def test_read_transcript_parses_antigravity_user_and_planner(tmp_path):
    path = _write_transcript(tmp_path, _antigravity_session(), name="transcript.jsonl")
    doc = read_transcript(path)

    assert doc.user_count == 2
    assert doc.user_texts == ["分析 Antigravity transcript 解析", "纯文本无标签追问"]
    # 2 user + 3 non-empty assistant (thinking-only step 1 & GENERIC/SYSTEM_MESSAGE/CHECKPOINT skipped)
    assert doc.total_messages == 5
    all_text = "\n".join(m["text"] for m in doc.messages)
    assert "internal secret" not in all_text
    assert "should never appear" not in all_text
    assert "more private reasoning" not in all_text
    assert "ADDITIONAL_METADATA" not in all_text
    assert "raw tool output" not in all_text
    assert "[工具调用:read_file]" in doc.messages[1]["text"]
    assert doc.messages[2]["text"] == "已经读完文件，结论如下。"
    assert "收到追问并执行。" in doc.messages[4]["text"]
    assert "[工具调用:run_command]" in doc.messages[4]["text"]


def test_select_context_antigravity_occurrence_and_modes(tmp_path):
    path = _write_transcript(tmp_path, _antigravity_session(), name="transcript.jsonl")
    doc = read_transcript(path)
    targets = [
        {
            "prompt_id": 10,
            "prompt": "分析 Antigravity transcript 解析",
            "transcript_user_index": None,
        },
    ]
    full = select_context(doc, targets, max_transcript_chars=100000)
    assert full.mode == "full"
    assert full.found_occurrences == {10: 1}
    assert "[用户] 分析 Antigravity transcript 解析" in full.text
    assert "[助手] [工具调用:read_file]" in full.text
    assert "[助手] 已经读完文件，结论如下。" in full.text

    targeted = select_context(doc, targets, max_transcript_chars=40, turns_before=0, turns_after=1)
    assert targeted.mode == "targeted"
    assert "分析 Antigravity transcript 解析" in targeted.text


def test_read_transcript_safe_expands_tilde_in_path(tmp_path, monkeypatch):
    """#651 CR issue-2: transcript_path 含 ~ 前缀时应先 expanduser 再校验白名单。"""
    from jfox.prompts.transcript import read_transcript_safe

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    brain_dir = tmp_path / ".gemini" / "antigravity" / "brain" / "conv-1"
    brain_dir.mkdir(parents=True)
    _write_transcript(brain_dir, _antigravity_session(), name="transcript.jsonl")

    tilde_path = Path("~/.gemini/antigravity/brain/conv-1/transcript.jsonl")
    doc = read_transcript_safe(tilde_path, allowed_roots=["~/.gemini/antigravity/brain"])
    assert doc.user_count == 2
    assert doc.user_texts[0] == "分析 Antigravity transcript 解析"
