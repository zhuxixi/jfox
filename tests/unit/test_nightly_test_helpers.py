"""nightly_test_helpers 纯逻辑单测。"""

import sys
from datetime import date
from pathlib import Path

# 让 tests 能 import scripts/ 下的模块
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import nightly_test_helpers
from nightly_test_helpers import (
    check_backup_last_ok,
    compute_signature,
    decide_issue_action,
    embed_components_available,
    extract_failure_lines,
    extract_failures,
    extract_traceback_excerpt,
)


def test_extract_failures_parses_nodeids():
    output = (
        "==== FAILURES ====\n"
        "FAILED tests/test_core_workflow.py::TestDevelopPhase::test_emb - AssertionError\n"
        "PASSED tests/test_other.py::test_x\n"
        "FAILED tests/test_hybrid.py::TestSearch::test_integration - TypeError\n"
    )
    assert extract_failures(output) == [
        "tests/test_core_workflow.py::TestDevelopPhase::test_emb",
        "tests/test_hybrid.py::TestSearch::test_integration",
    ]


def test_extract_failures_dedup_keeps_order():
    output = (
        "FAILED tests/a.py::test_1 - x\n"
        "FAILED tests/a.py::test_1 - x\n"
        "FAILED tests/b.py::test_2 - y\n"
    )
    assert extract_failures(output) == ["tests/a.py::test_1", "tests/b.py::test_2"]


def test_extract_failures_empty_when_no_failure():
    assert extract_failures("===== 5 passed in 3s =====") == []


def test_extract_failures_parses_error_lines_and_ignores_log_noise():
    """#617/#683: setup/teardown ERROR 行纳入提取，同时过滤普通日志中的 ERROR 前缀。"""
    output = (
        "ERROR    jfox.vector_store:vector_store.py:120 something noisy\n"
        "ERROR: file or directory not found: tests/nope.py\n"
        "ERROR tests/unit/test_prompt_actions.py::test_promote_rejects - OSError: EMFILE\n"
        "FAILED tests/unit/test_note_promote.py::test_promote_links - PanicException\n"
        "ERROR tests/unit/test_prompt_actions.py::test_promote_rejects - duplicate\n"
    )
    assert extract_failures(output) == [
        "tests/unit/test_prompt_actions.py::test_promote_rejects",
        "tests/unit/test_note_promote.py::test_promote_links",
    ]


def test_extract_failures_handles_parametrized_spaces_and_dashes():
    """参数化 nodeid 含空格、连字符或空白 ID 时须完整提取，且多空格日志行不得误匹配。"""
    output = (
        "ERROR    root:foo.py - noisy logger line with multiple spaces\n"
        "FAILED tests/unit/test_moc_draft.py::test_group[   ] - AssertionError\n"
        "ERROR tests/unit/test_demo.py::test_case[a - b] - OSError: EMFILE\n"
        "FAILED tests/unit/test_demo.py::test_case[a-b] - RuntimeError\n"
        "ERROR tests/unit/test_demo.py::test_plain\n"
    )
    assert extract_failures(output) == [
        "tests/unit/test_moc_draft.py::test_group[   ]",
        "tests/unit/test_demo.py::test_case[a - b]",
        "tests/unit/test_demo.py::test_case[a-b]",
        "tests/unit/test_demo.py::test_plain",
    ]
    assert len(extract_failure_lines(output, limit=10)) == 4


def test_extract_failure_lines_caps_limit_and_includes_errors():
    lines_in = "\n".join(
        [
            "PASSED tests/a.py::ok",
            "ERROR tests/unit/test_a.py::test_setup_err - OSError: [Errno 24]",
            "FAILED tests/unit/test_b.py::test_fail_1 - AssertionError",
            "FAILED tests/unit/test_b.py::test_fail_2 - RuntimeError",
        ]
    )
    got = extract_failure_lines(lines_in, limit=2)
    assert got == [
        "ERROR tests/unit/test_a.py::test_setup_err - OSError: [Errno 24]",
        "FAILED tests/unit/test_b.py::test_fail_1 - AssertionError",
    ]
    assert extract_failure_lines(lines_in, limit=0) == []


def test_extract_traceback_excerpt_handles_errors_only_and_utf8_cap():
    output = (
        "collecting ... collected 10 items\n"
        "==================================== ERRORS ====================================\n"
        "________________ ERROR at setup of test_promote_rejects ________________________\n"
        "E   OSError: [Errno 24] Too many open files: 中文路径测试\n"
        "=========================== short test summary info ============================\n"
        "ERROR tests/unit/test_prompt_actions.py::test_promote_rejects - OSError\n"
    )
    excerpt = extract_traceback_excerpt(output, max_lines=50, max_bytes=4096)
    assert "==== ERRORS ====" in excerpt
    assert "Too many open files" in excerpt
    assert "short test summary info" in excerpt
    assert "collecting" not in excerpt

    # 多字节 UTF-8 截断不抛异常且不超过字节上限
    capped = extract_traceback_excerpt(output, max_lines=50, max_bytes=120)
    assert len(capped.encode("utf-8")) <= 120


def test_cli_failure_lines_and_traceback_subcommands(monkeypatch, capsys):
    sample = (
        "=================================== FAILURES ===================================\n"
        "E   AssertionError: boom\n"
        "=========================== short test summary info ============================\n"
        "ERROR tests/unit/test_x.py::test_err - OSError\n"
        "FAILED tests/unit/test_y.py::test_fail - AssertionError\n"
    )
    import io

    monkeypatch.setattr(sys, "argv", ["nightly_test_helpers.py", "failure-lines", "10"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(sample))
    assert nightly_test_helpers._cli() == 0
    out = capsys.readouterr().out
    assert "ERROR tests/unit/test_x.py::test_err" in out
    assert "FAILED tests/unit/test_y.py::test_fail" in out

    monkeypatch.setattr(sys, "argv", ["nightly_test_helpers.py", "traceback", "20", "1024"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(sample))
    assert nightly_test_helpers._cli() == 0
    tb_out = capsys.readouterr().out
    assert "FAILURES" in tb_out
    assert "AssertionError: boom" in tb_out


def test_compute_signature_order_invariant():
    a = compute_signature(["tests/c.py::t", "tests/a.py::t", "tests/b.py::t"])
    b = compute_signature(["tests/b.py::t", "tests/c.py::t", "tests/a.py::t"])
    assert a == b  # 排序后稳定
    assert len(a) == 12  # sha1[:12]


def test_compute_signature_large_set_order_invariant():
    """失败数 > top_n（15 项 vs top_n=10）时，不同输入顺序签名仍相同。

    回归 #263 review round 1：prior impl 用 `sorted(failures[:top_n])`，
    先按出现顺序截断再排序，输入顺序变化会导致截断到不同子集 → 签名不同，
    违反 spec §5「签名对相同失败集合与顺序无关」的去重承诺。正确实现
    `sorted(failures)[:top_n]` 在任意顺序下取到同一组字典序最小 top_n。
    """
    items = [f"tests/x.py::test_{i:02d}" for i in range(15)]
    forward = list(items)
    backward = list(reversed(items))
    shuffled = items[::2] + items[1::2]  # 奇偶重排，非纯反转
    assert compute_signature(forward) == compute_signature(backward)
    assert compute_signature(forward) == compute_signature(shuffled)


def test_compute_signature_top_n_caps():
    """spec: 排序后超出 top_n 的失败（字典序靠后）不影响签名。

    用零填充命名 test_00..test_19，确保字典序=数值序，test_10..test_19
    严格排在 test_00..test_09 之后，被 top_n 截断。
    """
    base = [f"tests/x.py::test_{i:02d}" for i in range(10)]
    extra = base + [f"tests/x.py::test_{i:02d}" for i in range(10, 20)]
    assert compute_signature(base, top_n=10) == compute_signature(extra, top_n=10)


def test_compute_signature_empty_input():
    """边界：空失败列表返回长度 12 的稳定签名。"""
    sig = compute_signature([])
    assert isinstance(sig, str)
    assert len(sig) == 12
    assert compute_signature([]) == sig  # 多次调用稳定


def test_compute_signature_top_n_zero():
    """边界：top_n=0 时签名仍与顺序无关、长度 12。"""
    items = [f"tests/x.py::test_{i:02d}" for i in range(5)]
    sig = compute_signature(items, top_n=0)
    assert isinstance(sig, str)
    assert len(sig) == 12
    assert compute_signature(list(reversed(items)), top_n=0) == sig


def test_decide_reuses_matching_open_issue():
    issues = [
        {"number": 42, "title": "nightly-test 失败 2026-07-28 [sig:abc123def456]"},
        {"number": 7, "title": "nightly-test 失败 2026-07-21 [sig:zzz999]"},
    ]
    assert decide_issue_action("abc123def456", issues) == ("comment", 42)


def test_decide_creates_when_no_match():
    assert decide_issue_action("new123sig456", []) == ("create", None)
    assert decide_issue_action("new123sig456", [{"number": 1, "title": "unrelated"}]) == (
        "create",
        None,
    )


def test_check_backup_ok_when_today_and_true(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(
        '{"last_run": "2026-07-28T08:00:00", "last_ok": true, "last_archive": "x"}',
        encoding="utf-8",
    )
    assert check_backup_last_ok(state, date(2026, 7, 28)) is True


def test_check_backup_false_when_not_ok(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(
        '{"last_run": "2026-07-28T08:00:00", "last_ok": false, "last_archive": null}',
        encoding="utf-8",
    )
    assert check_backup_last_ok(state, date(2026, 7, 28)) is False


def test_check_backup_false_when_other_day(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(
        '{"last_run": "2026-07-27T08:00:00", "last_ok": true, "last_archive": "x"}',
        encoding="utf-8",
    )
    assert check_backup_last_ok(state, date(2026, 7, 28)) is False


def test_check_backup_false_when_missing(tmp_path):
    assert check_backup_last_ok(tmp_path / "nope.json", date(2026, 7, 28)) is False


class TestEmbedComponentsAvailable:
    """A1: embed 组件探测纯函数（假 importer 注入，不碰真实环境）。"""

    @staticmethod
    def _fake_importer(available: set[str]):
        def _import(name: str):
            if name not in available:
                raise ImportError(f"No module named {name!r}")
            return object()

        return _import

    def test_all_present(self):
        ok, missing = embed_components_available(
            self._fake_importer({"torch", "sentence_transformers"})
        )
        assert ok is True
        assert missing == []

    def test_all_missing(self):
        ok, missing = embed_components_available(self._fake_importer(set()))
        assert ok is False
        assert missing == ["torch", "sentence_transformers"]

    def test_partial_missing_keeps_order(self):
        ok, missing = embed_components_available(self._fake_importer({"torch"}))
        assert ok is False
        assert missing == ["sentence_transformers"]


class TestCliCheckEmbedEnv:
    """A2: check-embed-env 子命令分发（argv 注入 + 探测函数打桩）。"""

    def test_ok_returns_zero_without_output(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["nightly_test_helpers.py", "check-embed-env"])
        monkeypatch.setattr(
            nightly_test_helpers,
            "embed_components_available",
            lambda: (True, []),
        )
        assert nightly_test_helpers._cli() == 0
        assert capsys.readouterr().out == ""

    def test_missing_returns_one_and_lists_components(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["nightly_test_helpers.py", "check-embed-env"])
        monkeypatch.setattr(
            nightly_test_helpers,
            "embed_components_available",
            lambda: (False, ["torch", "sentence_transformers"]),
        )
        assert nightly_test_helpers._cli() == 1
        out = capsys.readouterr().out
        assert "torch" in out
        assert "sentence_transformers" in out
