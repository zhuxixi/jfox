"""Static contracts for dual-host plugin global rules mounting (#695).

Naming discipline: conftest auto-marks nodeids containing search/suggest/query as slow
and vector/semantic/embedding as embedding+very_slow. Keep filenames and test function
names free of those substrings so Fast CI (`-m "not embedding and not slow"`) selects
100% of tests here.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[2]
CANONICAL_RULES = REPO_ROOT / "packages" / "antigravity-plugin" / "rules" / "AGENTS.md"
PI_RULES_EXT = REPO_ROOT / "packages" / "pi-plugin" / "extensions" / "jfox-rules.ts"
ROOT_PACKAGE_JSON = REPO_ROOT / "package.json"
AGY_README = REPO_ROOT / "packages" / "antigravity-plugin" / "README.md"
PI_README = REPO_ROOT / "packages" / "pi-plugin" / "README.md"

ANTIGRAVITY_RULE_BYTE_CAP = 24_000
DYNAMIC_PLACEHOLDER_RE = re.compile(r"\{\{[^}]+\}\}|\$\{[^}]+\}|<timestamp>|YYYY-MM-DD")


def test_canonical_rules_file_exists_and_within_budget() -> None:
    """Canonical rules/AGENTS.md must be a regular non-empty UTF-8 file <= 24,000 bytes."""
    assert CANONICAL_RULES.exists(), f"Missing canonical rules file: {CANONICAL_RULES}"
    assert (
        not CANONICAL_RULES.is_symlink()
    ), "rules/AGENTS.md must be a regular file for Windows + cp -r"
    raw = CANONICAL_RULES.read_bytes()
    assert 0 < len(raw) <= ANTIGRAVITY_RULE_BYTE_CAP
    text = raw.decode("utf-8")
    assert text.startswith("# "), "rules/AGENTS.md must start with an H1 heading"


def test_canonical_rules_has_no_dynamic_placeholders() -> None:
    """Static rules must never contain template/timestamp placeholders that break prefix cache."""
    text = CANONICAL_RULES.read_text(encoding="utf-8")
    assert DYNAMIC_PLACEHOLDER_RE.search(text) is None


def test_canonical_rules_covers_four_core_policies() -> None:
    """Canonical rules must cover cross-KB lookup, show --kb, explicit --kb writes, and readonly guard."""
    text = CANONICAL_RULES.read_text(encoding="utf-8")
    assert "--all-kb" in text
    assert "--type permanent --json" in text
    assert "jfox show <note_id> --kb <hit.kb>" in text
    assert "jfox kb list --json" in text
    assert "--kb <target_kb>" in text
    assert "jfox kb switch" in text
    assert '"readonly": true' in text
    assert "jfox mount sync" in text


def test_root_package_json_exposes_rules_extension_without_auto_enabling_capture() -> None:
    """Root package.json must auto-expose jfox-rules.ts while keeping prompt-capture opt-in."""
    pkg = json.loads(ROOT_PACKAGE_JSON.read_text(encoding="utf-8"))
    pi_cfg = pkg.get("pi", {})
    extensions = pi_cfg.get("extensions", [])
    assert extensions == ["./packages/pi-plugin/extensions/jfox-rules.ts"]
    assert PI_RULES_EXT.is_file()

    ext_source = PI_RULES_EXT.read_text(encoding="utf-8")
    assert '"antigravity-plugin", "rules", "AGENTS.md"' in ext_source
    assert "before_agent_start" in ext_source
    assert "JFOX_INTERNAL_SESSION" in ext_source
    assert "JFOX_RULES_DISABLE" in ext_source
    assert "JFOX_RULES_FILE" in ext_source


def test_plugin_readmes_document_global_agents_migration() -> None:
    """Both host READMEs must guide users to remove duplicated JFox sections from personal AGENTS.md."""
    agy_doc = AGY_README.read_text(encoding="utf-8")
    pi_doc = PI_README.read_text(encoding="utf-8")

    assert "rules/AGENTS.md" in agy_doc
    assert "~/.gemini/config/AGENTS.md" in agy_doc

    assert "jfox-rules.ts" in pi_doc
    assert "packages/antigravity-plugin/rules/AGENTS.md" in pi_doc
    assert "~/.pi/agent/AGENTS.md" in pi_doc
    assert "JFOX_RULES_FILE" in pi_doc
    assert "JFOX_RULES_DISABLE" in pi_doc
