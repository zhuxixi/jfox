"""Prompt 采集配置 + ingest_prompt + 内部来源过滤测试。"""

import json

import pytest

from jfox.prompts.service import ingest_prompt
from jfox.prompts.store import PromptStore

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _store(tmp_path):
    return PromptStore(db_path=tmp_path / "fragments.db")


# ---------------------------------------------------------------------------
# ingest_prompt
# ---------------------------------------------------------------------------


def test_ingest_prompt_stores_full_text(tmp_path):
    store = _store(tmp_path)
    long_prompt = "很长的中文prompt" * 200
    result = ingest_prompt(
        {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": long_prompt},
        store=store,
        capture_id="cap-1",
    )
    assert result["status"] == "stored"
    row = store.get_prompt(result["prompt_id"])
    assert row["prompt"] == long_prompt


def test_ingest_prompt_duplicate_capture(tmp_path):
    store = _store(tmp_path)
    ev = {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "重复"}
    r1 = ingest_prompt(ev, store=store, capture_id="cap-1")
    r2 = ingest_prompt(ev, store=store, capture_id="cap-1")
    assert r1["status"] == "stored"
    assert r2["status"] == "duplicate"


def test_ingest_prompt_rejects_post_tool_use(tmp_path):
    store = _store(tmp_path)
    result = ingest_prompt(
        {"hook_event_name": "PostToolUse", "session_id": "s1", "prompt": "x"},
        store=store,
    )
    assert result["status"] == "error"


def test_ingest_prompt_rejects_missing_session(tmp_path):
    store = _store(tmp_path)
    result = ingest_prompt(
        {"hook_event_name": "UserPromptSubmit", "prompt": "x"},
        store=store,
    )
    assert result["status"] == "error"


@pytest.mark.parametrize("source", ["auto-summary", "gem-synth", "prompt-judge"])
def test_ingest_prompt_skips_internal_sources(tmp_path, source):
    """JFox 内部 session 不进 prompt 链路（#297 反馈循环教训）。"""
    store = _store(tmp_path)
    result = ingest_prompt(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "prompt": "内部",
            "source": source,
        },
        store=store,
    )
    assert result["status"] == "skipped"
    assert store.count_prompts() == 0


def test_ingest_prompt_preserves_transcript_path(tmp_path):
    store = _store(tmp_path)
    result = ingest_prompt(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "prompt": "带transcript",
            "transcript_path": "/home/u/.claude/projects/x/abc.jsonl",
        },
        store=store,
        capture_id="cap-1",
    )
    row = store.get_prompt(result["prompt_id"])
    assert row["transcript_path"] == "/home/u/.claude/projects/x/abc.jsonl"
    # metadata_json 保留完整原始 event
    md = json.loads(row["metadata_json"])
    assert md["transcript_path"] == "/home/u/.claude/projects/x/abc.jsonl"


def test_ingest_prompt_disabled_config_skips(tmp_path):
    from jfox.global_config import PromptCaptureConfig

    store = _store(tmp_path)
    result = ingest_prompt(
        {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "x"},
        store=store,
        config=PromptCaptureConfig(enabled=False),
    )
    assert result["status"] == "skipped"


# ---------------------------------------------------------------------------
# PromptCaptureConfig
# ---------------------------------------------------------------------------


def test_prompt_capture_config_defaults():
    from jfox.global_config import PromptCaptureConfig

    cfg = PromptCaptureConfig()
    assert cfg.enabled is True
    assert cfg.spool_dir is None  # None → 默认路径
    assert cfg.endpoint_timeout_seconds == 1
    assert cfg.max_payload_bytes == 16 * 1024 * 1024
    assert cfg.max_spool_bytes == 1024 * 1024 * 1024
    assert cfg.retain_raw_event is True
    assert "~/.claude/projects" in cfg.transcript_roots
    assert "~/.gemini/antigravity/brain" in cfg.transcript_roots
    assert "~/.gemini/antigravity-cli/brain" in cfg.transcript_roots
    assert "~/.gemini/antigravity-ide/brain" in cfg.transcript_roots


def test_prompt_capture_config_from_dict():
    from jfox.global_config import DEFAULT_TRANSCRIPT_ROOTS, PromptCaptureConfig

    cfg = PromptCaptureConfig.from_dict(
        {"enabled": False, "max_payload_bytes": 1024, "transcript_roots": ["/custom"]}
    )
    assert cfg.enabled is False
    assert cfg.max_payload_bytes == 1024
    assert cfg.transcript_roots == ["/custom"]

    # #651 CR issue-3: 旧版持久化默认 ["~/.claude/projects"] 自动升级纳入 Antigravity 目录
    legacy = PromptCaptureConfig.from_dict({"transcript_roots": ["~/.claude/projects"]})
    assert legacy.transcript_roots == list(DEFAULT_TRANSCRIPT_ROOTS)

    # 显式清空 [] 不被覆盖（尊重主动 opt-out）
    opted_out = PromptCaptureConfig.from_dict({"transcript_roots": []})
    assert opted_out.transcript_roots == []


def test_prompt_capture_config_from_empty():
    from jfox.global_config import PromptCaptureConfig

    cfg = PromptCaptureConfig.from_dict(None)
    assert cfg.enabled is True


def test_global_config_includes_prompt_capture():
    from jfox.global_config import GlobalConfig

    gc = GlobalConfig()
    assert hasattr(gc, "prompt_capture")
    d = gc.to_dict()
    assert "prompt_capture" in d


def test_global_config_from_dict_inherits_legacy_enabled():
    """没有 prompt_capture 时从旧 fragment_capture.enabled 继承。"""
    from jfox.global_config import GlobalConfig

    gc = GlobalConfig.from_dict({"fragment_capture": {"enabled": False}, "knowledge_bases": {}})
    assert gc.prompt_capture.enabled is False


def test_global_config_from_dict_keeps_prompt_capture():
    from jfox.global_config import GlobalConfig

    gc = GlobalConfig.from_dict({"prompt_capture": {"enabled": False}, "knowledge_bases": {}})
    assert gc.prompt_capture.enabled is False


def test_ingest_prompt_rejects_oversized_payload(tmp_path):
    """payload 超过 max_payload_bytes 时拒绝（spec §5.2 执行点）。"""
    from jfox.global_config import PromptCaptureConfig
    from jfox.prompts.service import ingest_prompt
    from jfox.prompts.store import PromptStore

    store = PromptStore(db_path=tmp_path / "fragments.db")
    cfg = PromptCaptureConfig(max_payload_bytes=100)  # 100 字节小上限
    result = ingest_prompt(
        {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "x" * 500},
        store=store,
        config=cfg,
    )
    assert result["status"] == "error"
    assert "max_payload_bytes" in result["error"]


def test_drain_spool_stops_on_total_size_cap(tmp_path, monkeypatch):
    """spool 总量超过 max_spool_bytes 时 drain 停止导入并报告。"""
    import json as _json

    from jfox.prompts import service as svc
    from jfox.prompts.store import PromptStore

    spool = tmp_path / "spool"
    spool.mkdir()
    for i in range(3):
        (spool / f"f{i}.json").write_text(
            _json.dumps({"prompt": "x" * 400, "session_id": "s"}), encoding="utf-8"
        )
    monkeypatch.setattr(
        svc,
        "get_global_config_manager",
        lambda: type(
            "M",
            (),
            {
                "get_prompt_capture_config": lambda self: type(
                    "C",
                    (),
                    {
                        "spool_dir": None,
                        "max_spool_bytes": 500,
                        "max_payload_bytes": 16 * 1024 * 1024,
                    },
                )()
            },
        )(),
    )
    store = PromptStore(db_path=tmp_path / "fragments.db")
    result = svc.drain_spool(spool_dir=spool, store=store)
    assert result["imported"] == 0
    assert "max_spool_bytes" in result.get("error", "")
    assert len(list(spool.glob("*.json"))) == 3  # 文件原样保留


# ---------------------------------------------------------------------------
# source 透传（#462 D4：pi 扩展 event 的来源标记进 DB source 列）
# ---------------------------------------------------------------------------


def test_ingest_prompt_passes_through_pi_source(tmp_path):
    """event 顶层 source=pi-coding-agent 透传为 DB source（#462）。"""
    store = _store(tmp_path)
    result = ingest_prompt(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "prompt": "pi 侧输入",
            "source": "pi-coding-agent",
        },
        store=store,
        capture_id="cap-pi-1",
    )
    assert result["status"] == "stored"
    row = store.get_prompt(result["prompt_id"])
    assert row["source"] == "pi-coding-agent"


def test_ingest_prompt_defaults_source_without_field(tmp_path):
    """无 source 字段的 CC 形 event 保持默认 claude-code（零回归）。"""
    store = _store(tmp_path)
    result = ingest_prompt(
        {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "cc 输入"},
        store=store,
        capture_id="cap-cc-1",
    )
    assert result["status"] == "stored"
    row = store.get_prompt(result["prompt_id"])
    assert row["source"] == "claude-code"


# ---------------------------------------------------------------------------
# #594: spool 目录解析/计数、原始采集时间保留、daemon 启动自动 drain、CC hook 时间注入
# ---------------------------------------------------------------------------


def test_resolve_spool_dir_precedence(tmp_path, monkeypatch):
    """spool 目录优先级：显式参数 > JFOX_PROMPT_SPOOL_DIR > config.spool_dir > 默认路径。"""
    from jfox.global_config import PromptCaptureConfig
    from jfox.prompts.service import default_spool_dir, resolve_spool_dir

    explicit = tmp_path / "explicit"
    env_dir = tmp_path / "from-env"
    cfg_dir = tmp_path / "from-cfg"
    cfg = PromptCaptureConfig(spool_dir=str(cfg_dir))

    monkeypatch.setenv("JFOX_PROMPT_SPOOL_DIR", str(env_dir))
    assert resolve_spool_dir(spool_dir=explicit, config=cfg) == explicit
    assert resolve_spool_dir(config=cfg) == env_dir

    monkeypatch.delenv("JFOX_PROMPT_SPOOL_DIR", raising=False)
    assert resolve_spool_dir(config=cfg) == cfg_dir
    assert resolve_spool_dir(config=PromptCaptureConfig(spool_dir=None)) == default_spool_dir()


def test_count_spool_pending_counts_only_json_files(tmp_path, monkeypatch):
    """count_spool_pending 只统计 *.json 常规文件，跳过 .tmp 和子目录，目录不存在返回 0。"""
    from jfox.prompts.service import count_spool_pending

    missing = tmp_path / "missing-spool"
    monkeypatch.setenv("JFOX_PROMPT_SPOOL_DIR", str(missing))
    assert count_spool_pending() == 0

    spool = tmp_path / "spool"
    spool.mkdir()
    (spool / "a.json").write_text("{}", encoding="utf-8")
    (spool / "b.json").write_text("{}", encoding="utf-8")
    (spool / "c.json.tmp").write_text("{}", encoding="utf-8")
    (spool / "dir.json").mkdir()
    monkeypatch.setenv("JFOX_PROMPT_SPOOL_DIR", str(spool))
    assert count_spool_pending() == 2


def test_insert_prompt_preserves_valid_captured_at_and_normalizes_utc(tmp_path):
    """事件自带合法带时区 captured_at 或 ts 时保留原采集时间并统一为 UTC Z 后缀。"""
    store = _store(tmp_path)
    r1 = store.insert_prompt(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "prompt": "utc time",
            "captured_at": "2026-10-26T02:09:15Z",
        },
        source_key="capture:ts-1",
    )
    assert store.get_prompt(r1["prompt_id"])["captured_at"] == "2026-10-26T02:09:15Z"

    r2 = store.insert_prompt(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "prompt": "offset time",
            "captured_at": "2026-10-26T10:09:15+08:00",
        },
        source_key="capture:ts-2",
    )
    assert store.get_prompt(r2["prompt_id"])["captured_at"] == "2026-10-26T02:09:15Z"

    r3 = store.insert_prompt(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "prompt": "ts fallback",
            "ts": "2026-10-26T03:00:00Z",
        },
        source_key="capture:ts-3",
    )
    assert store.get_prompt(r3["prompt_id"])["captured_at"] == "2026-10-26T03:00:00Z"


@pytest.mark.parametrize(
    "bad_ts",
    [
        "",
        "not-a-timestamp",
        "2026-10-26T02:09:15",  # naive without tzinfo
        "2019-12-31T23:59:59Z",  # before 2020
        "2099-01-01T00:00:00Z",  # far future
        1234567890,  # non-string
    ],
)
def test_insert_prompt_falls_back_on_invalid_or_untrusted_captured_at(tmp_path, bad_ts):
    """非法、无时区、过早或超前未来的 captured_at 必须安全回退为当前 UTC 时间。"""
    store = _store(tmp_path)
    res = store.insert_prompt(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "prompt": "bad ts",
            "captured_at": bad_ts,
        },
        source_key="capture:bad-ts",
    )
    assert res["status"] == "stored"
    stored_ts = store.get_prompt(res["prompt_id"])["captured_at"]
    assert stored_ts.endswith("Z")
    assert stored_ts != str(bad_ts)


def test_drain_spool_preserves_original_captured_at(tmp_path, monkeypatch):
    """离线 spool 文件在后续 drain 补录后保留原始 captured_at，不再覆写为 drain 瞬间。"""
    from jfox.prompts.service import drain_spool

    spool = tmp_path / "spool"
    spool.mkdir()
    orig_ts = "2026-10-26T02:09:30Z"
    (spool / "cap-offline.json").write_text(
        json.dumps(
            {
                "hook_event_name": "UserPromptSubmit",
                "source": "pi-coding-agent",
                "session_id": "sess-offline",
                "prompt": "停机期间发送的问题",
                "jfox_capture_id": "cap-offline",
                "captured_at": orig_ts,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("JFOX_PROMPT_SPOOL_DIR", str(spool))
    store = _store(tmp_path)
    result = drain_spool(store=store)
    assert result == {"imported": 1, "duplicates": 0, "failed": 0, "remaining": 0}
    row = store.get_prompt(1)
    assert row["captured_at"] == orig_ts
    assert row["source"] == "pi-coding-agent"


def test_startup_spool_drain_recovers_backlog_and_skips_when_disabled(tmp_path, monkeypatch):
    """daemon 启动期 _run_startup_spool_drain 自动恢复积压；禁用时跳过不触碰 spool。"""
    from jfox.daemon.server import _run_startup_spool_drain
    from jfox.global_config import PromptCaptureConfig

    spool = tmp_path / "spool"
    spool.mkdir()
    db_path = tmp_path / "fragments.db"
    (spool / "cap-boot.json").write_text(
        json.dumps(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "sess-boot",
                "prompt": "停机期积压消息",
                "jfox_capture_id": "cap-boot",
                "captured_at": "2026-10-26T02:15:00Z",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("JFOX_PROMPT_SPOOL_DIR", str(spool))
    monkeypatch.setenv("JFOX_FRAGMENTS_DB", str(db_path))

    # 1) disabled → 跳过且保留 spool 文件
    monkeypatch.setattr(
        "jfox.global_config.get_global_config_manager",
        lambda: type(
            "M", (), {"get_prompt_capture_config": lambda self: PromptCaptureConfig(enabled=False)}
        )(),
    )
    assert _run_startup_spool_drain() is None
    assert (spool / "cap-boot.json").exists()

    # 2) enabled → 自动导入并清空 spool，保留原采集时间
    monkeypatch.setattr(
        "jfox.global_config.get_global_config_manager",
        lambda: type(
            "M", (), {"get_prompt_capture_config": lambda self: PromptCaptureConfig(enabled=True)}
        )(),
    )
    res = _run_startup_spool_drain()
    assert res == {"imported": 1, "duplicates": 0, "failed": 0, "remaining": 0}
    assert not (spool / "cap-boot.json").exists()

    store = PromptStore(db_path=db_path)
    try:
        row = store.get_prompt(1)
        assert row["prompt"] == "停机期积压消息"
        assert row["captured_at"] == "2026-10-26T02:15:00Z"
    finally:
        store.close()


def test_cc_hook_injects_utc_captured_at_into_spool(tmp_path):
    """CC fragment-capture.sh 离线写 spool 时自动注入合法 UTC captured_at（不覆盖已有值）。"""
    import os
    import re
    import shutil
    import subprocess
    from pathlib import Path

    bash = shutil.which("bash")
    if not bash or os.name == "nt":
        pytest.skip("bash hook test runs on POSIX")

    hook = Path(__file__).resolve().parents[2] / "packages/cc-plugin/hooks/fragment-capture.sh"
    spool = tmp_path / "cc-spool"
    env = {
        **os.environ,
        "JFOX_PROMPT_SPOOL_DIR": str(spool),
        "JFOX_DAEMON_URL": "http://127.0.0.1:1",  # 强制离线留 spool，绝不触碰 live daemon
    }
    env.pop("JFOX_INTERNAL_SESSION", None)

    event = {"hook_event_name": "UserPromptSubmit", "session_id": "cc-s1", "prompt": "hi cc"}
    proc = subprocess.run(
        [bash, str(hook)],
        input=json.dumps(event),
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0
    files = list(spool.glob("*.json"))
    assert len(files) == 1
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    assert payload["jfox_capture_id"]
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", payload["captured_at"])


def test_conftest_isolates_spool_dir_outside_real_home():
    """conftest 必须把 JFOX_PROMPT_SPOOL_DIR 隔离在临时目录，绝不能指向真实 HOME spool（#594 CR）。"""
    import os
    from pathlib import Path

    from jfox.prompts.service import default_spool_dir, resolve_spool_dir

    env_val = os.environ.get("JFOX_PROMPT_SPOOL_DIR", "")
    assert env_val, "tests/conftest.py must set JFOX_PROMPT_SPOOL_DIR"
    resolved = resolve_spool_dir().resolve()
    real_default = default_spool_dir().resolve()
    assert resolved != real_default
    assert not resolved.is_relative_to(Path.home().resolve() / ".zettelkasten")


def test_drain_spool_respects_stop_event_and_pause_callback(tmp_path):
    """stop_event 置位或 should_pause 返回 True 时立即停止循环并保留未处理 spool 文件。"""
    import threading

    from jfox.prompts.service import drain_spool

    spool = tmp_path / "spool"
    spool.mkdir()
    for i in range(2):
        (spool / f"cap-{i}.json").write_text(
            json.dumps(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "s1",
                    "prompt": f"msg {i}",
                    "jfox_capture_id": f"cap-{i}",
                }
            ),
            encoding="utf-8",
        )
    store = _store(tmp_path)

    stop = threading.Event()
    stop.set()
    r_stop = drain_spool(spool_dir=spool, store=store, stop_event=stop)
    assert r_stop == {"imported": 0, "duplicates": 0, "failed": 0, "remaining": 2}

    r_pause = drain_spool(spool_dir=spool, store=store, should_pause=lambda: True)
    assert r_pause == {"imported": 0, "duplicates": 0, "failed": 0, "remaining": 2}


def test_startup_spool_drain_yields_when_backup_running(tmp_path, monkeypatch):
    """BackupCoordinator.quiesce() 期间启动期 spool drain 必须主动跳过，保护备份 tar 快照。"""
    from jfox.backup.manager import BackupCoordinator
    from jfox.daemon.server import _run_startup_spool_drain
    from jfox.global_config import PromptCaptureConfig

    spool = tmp_path / "spool"
    spool.mkdir()
    (spool / "cap-bk.json").write_text(
        json.dumps(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s-bk",
                "prompt": "during backup",
                "jfox_capture_id": "cap-bk",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("JFOX_PROMPT_SPOOL_DIR", str(spool))
    monkeypatch.setenv("JFOX_FRAGMENTS_DB", str(tmp_path / "fragments.db"))
    monkeypatch.setattr(
        "jfox.global_config.get_global_config_manager",
        lambda: type(
            "M", (), {"get_prompt_capture_config": lambda self: PromptCaptureConfig(enabled=True)}
        )(),
    )

    with BackupCoordinator.quiesce():
        assert _run_startup_spool_drain() is None
    assert (spool / "cap-bk.json").exists()


def test_antigravity_spool_drain_preserves_source_and_captured_at(tmp_path):
    """#651: antigravity-plugin 落盘的 spool 文件经 drain 入库保留 source='antigravity' 与原时间戳。"""
    from jfox.prompts.service import drain_spool

    spool = tmp_path / "spool"
    spool.mkdir()
    tp = str(tmp_path / "brain" / "conv-agy" / ".system_generated" / "logs" / "transcript.jsonl")
    (spool / "cap-agy.json").write_text(
        json.dumps(
            {
                "hook_event_name": "UserPromptSubmit",
                "source": "antigravity",
                "session_id": "conv-agy",
                "prompt": "Antigravity 会话测试输入",
                "transcript_path": tp,
                "cwd": "/repo/jfox",
                "jfox_capture_id": "cap-agy",
                "captured_at": "2026-12-20T03:15:00Z",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    store = _store(tmp_path)
    report = drain_spool(spool_dir=spool, store=store)
    assert report == {"imported": 1, "duplicates": 0, "failed": 0, "remaining": 0}
    rows = store.list_prompts(session_id="conv-agy")
    assert len(rows) == 1
    assert rows[0]["source"] == "antigravity"
    assert rows[0]["captured_at"] == "2026-12-20T03:15:00Z"
    assert rows[0]["transcript_path"] == tp
    assert rows[0]["prompt"] == "Antigravity 会话测试输入"
