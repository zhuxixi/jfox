"""端到端：daemon API → user_prompts（#399 新链路）与旧 /api/fragment 退役契约。

标记 integration：依赖真实运行的 daemon（jfox daemon start）。
用户手动跑：uv run pytest tests/integration/test_fragment_capture_flow.py -v -m integration

历史：#399/#493 退役旧分类采集（PostToolUse/Stop → retired），session id 一律随机，
避免真实 daemon 持久库的固定 session 残留污染（#523 根因之一）。
"""

import json
import urllib.request
import uuid

import pytest

pytestmark = pytest.mark.integration

DAEMON = "http://127.0.0.1:18700"


def _daemon_up() -> bool:
    try:
        with urllib.request.urlopen(f"{DAEMON}/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def _sess() -> str:
    """随机 session id：杜绝固定 id 在真实库累积/污染。"""
    return f"it-{uuid.uuid4().hex[:8]}"


def _post_api(event: dict) -> dict:
    req = urllib.request.Request(
        f"{DAEMON}/api/prompt",
        data=json.dumps(event).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read())


@pytest.fixture(scope="module")
def require_daemon():
    if not _daemon_up():
        pytest.skip("JFox daemon 未运行；先 `jfox daemon start`（需用户手动启动，会加载模型）")


@pytest.mark.usefixtures("require_daemon")
def test_prompt_api_stores_full_prompt():
    """POST /api/prompt（UserPromptSubmit）→ stored + prompt 原文完整回显。
    隐含前提：真实 daemon 的 prompt_capture.enabled 为 true（默认）。
    若返回 skipped，检查 ~/.zk_config.json 是否禁用了采集。"""
    sess, text = _sess(), "不对，应该用 patch 而不是 put（集成测试随机注入）"
    body = _post_api({"hook_event_name": "UserPromptSubmit", "session_id": sess, "prompt": text})
    assert body["status"] == "stored"
    assert body["prompt"] == text


@pytest.mark.usefixtures("require_daemon")
def test_prompt_api_idempotent():
    """同 capture_id 重复 POST → duplicate（幂等键 source_key=capture:<id>）"""
    cid = str(uuid.uuid4())
    event = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": _sess(),
        "prompt": "幂等探针（集成测试随机注入）",
        "jfox_capture_id": cid,
    }
    first = _post_api(event)
    second = _post_api(event)
    assert first["status"] == "stored"  # 随机新 uuid 必为新行
    assert second["status"] == "duplicate"
    assert second["prompt_id"] == first["prompt_id"]


@pytest.mark.usefixtures("require_daemon")
def test_legacy_fragment_endpoint_retired():
    """旧 /api/fragment 端点：PostToolUse/Stop → retired（#399 退役契约）"""
    for event_name in ("PostToolUse", "Stop"):
        req = urllib.request.Request(
            f"{DAEMON}/api/fragment",
            data=json.dumps({"hook_event_name": event_name, "session_id": _sess()}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            body = json.loads(r.read())
        assert body["status"] == "retired"
        assert event_name in body["reason"]
