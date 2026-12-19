"""Server SQL framing and response limits without optional HTTP or MCP dependencies."""

import pytest

from sqlctx import SemanticLayer
from sqlctx.server.common import (
    ServerLimits,
    bounded_sql,
    execute_bounded,
    native_server_module,
    request_limits,
    validate_filter_expression,
)

native = pytest.importorskip("sqlctx_rs")


def test_filter_is_one_complete_predicate(monkeypatch):
    monkeypatch.setenv("SQLCTX_ENGINE", "rust")
    validate_filter_expression("orders.status = 'é;中' AND tenant = 1", "duckdb")
    validate_filter_expression("status IN (SELECT name FROM statuses)", "postgres")
    with pytest.raises(ValueError, match="multi-statement"):
        validate_filter_expression("tenant = 1; SELECT 2", "duckdb")
    for invalid in ("tenant =", "tenant = 1 LIMIT 2"):
        with pytest.raises(ValueError, match="Invalid filter"):
            validate_filter_expression(invalid, "duckdb")


@pytest.mark.parametrize(
    "source",
    [
        "SELECT 1; SELECT 2",
        "DELETE FROM items",
        "WITH changed AS (DELETE FROM items RETURNING id) SELECT * FROM changed",
        "SELECT 1 INTO items",
    ],
)
def test_raw_select_required_before_execution(source):
    with pytest.raises(ValueError, match="Multiple SQL statements|Only SELECT"):
        native.server_query_sql(source, "duckdb", True)


def test_bounded_driver_query_preserves_sort_paging_and_unicode():
    token = request_limits.set(ServerLimits(max_rows=2))
    try:
        with SemanticLayer(engine="rust", fallback=False, auto_register=False) as layer:
            assert native_server_module(layer) is native
            query = "SELECT 'é;中' AS value, i FROM range(9) t(i) ORDER BY i DESC LIMIT 2 OFFSET 1; -- trailing"
            assert execute_bounded(layer, query) == [{"value": "é;中", "i": 7}, {"value": "é;中", "i": 6}]
            assert execute_bounded(layer, "SELECT * FROM range(9) LIMIT 0") == []
            query = "SELECT i FROM range(9) t(i) -- no trailing newline"
            # Fetch one extra row to distinguish an oversized result from a full page.
            sql = bounded_sql(query, "duckdb", layer=layer)
            assert layer.adapter.execute(sql).fetchall() == [(0,), (1,), (2,)]
            with pytest.raises(ValueError, match="row or byte limit"):
                execute_bounded(layer, query)
    finally:
        request_limits.reset(token)


@pytest.mark.parametrize("suffix", ["", " LIMIT 1"])
def test_driver_cap_does_not_rename_projected_columns(suffix):
    with SemanticLayer(engine="rust", fallback=False, auto_register=False) as layer:
        sql = bounded_sql(f"SELECT 1 AS n, 2 AS n{suffix}", "duckdb", layer=layer)
        assert [field[0] for field in layer.adapter.execute(sql).description] == ["n", "n"]
