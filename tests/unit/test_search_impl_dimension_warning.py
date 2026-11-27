"""A6: _search_impl must read the warning off the engine, not off get_vector_store()."""

import inspect

from jfox import cli


def test_search_impl_does_not_touch_vector_store_dimension_warning():
    source = inspect.getsource(cli._search_impl)
    assert "get_vector_store().last_dimension_warning" not in source, (
        "_search_impl must read engine.last_dimension_warning; touching get_vector_store() "
        "cold-starts a local Chroma instance and eats the whole daemon benefit"
    )
    assert "engine.last_dimension_warning" in source
