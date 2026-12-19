"""#560：检索与推荐命令 JSON 同构字段契约文档防漂移测试。"""

from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
DOC = REPO_ROOT / "docs" / "json-schemas.md"


def test_retrieval_and_link_hint_parity_fields_documented():
    text = DOC.read_text(encoding="utf-8")
    assert "results[]`（每项含 `id, title, type, document" in text
    assert "total, total_suggestions, threshold, results[], suggestions[]" in text
