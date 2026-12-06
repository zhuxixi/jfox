"""#620 写路径告警字段组装（纯函数；命名避开 conftest 自动标记关键词）。"""

from types import SimpleNamespace

from jfox.cli import _write_path_warnings


def test_no_warnings_returns_empty():
    assert _write_path_warnings(SimpleNamespace()) == {}


def test_dim_warning_only():
    vs = SimpleNamespace(last_dimension_warning="dim mismatch")
    assert _write_path_warnings(vs) == {"vector_dimension_warning": "dim mismatch"}


def test_embed_warning_only():
    vs = SimpleNamespace(last_embed_warning="no torch")
    assert _write_path_warnings(vs) == {"semantic_index_warning": "no torch"}


def test_both_warnings_kept_separately():
    vs = SimpleNamespace(last_dimension_warning="dim mismatch", last_embed_warning="no torch")
    assert _write_path_warnings(vs) == {
        "vector_dimension_warning": "dim mismatch",
        "semantic_index_warning": "no torch",
    }
