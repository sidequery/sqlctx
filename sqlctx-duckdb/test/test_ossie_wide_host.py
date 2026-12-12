"""Catalog scope and relational composition for the Layer 3 table function."""

from pathlib import Path

import pytest
from test_catalog_host import execute, literal

RETAIL = Path(__file__).resolve().parents[2] / "tests/ossie-fixtures/upstream/ba526df/compliance/wide_table/retail"
NATIVE = """
models:
  - name: unrelated
    table: unbound_native_source
    primary_key: id
    dimensions:
      - name: region
        type: categorical
"""
SETUP = (
    (RETAIL / "retail.sql").read_text()
    + f"""
select * from sqlctx_load_file({literal(str(RETAIL / "retail_model.ossie.yaml"))});
select * from sqlctx_load({literal(NATIVE)});
"""
)


def test_wide_query_binds_only_its_ossie_scope_in_a_mixed_catalog():
    results = execute(
        """
        select * from sqlctx_ossie_query('retail_model', '{"metrics": ["revenue_per_customer"]}');
        select r.region, r.total_revenue::int as total_revenue from sqlctx_ossie_query('retail_model',
          '{"dimensions": ["customers.region"], "metrics": ["orders.total_revenue"]}') r
        where r.total_revenue > 300;
        """,
        setup=SETUP,
    )
    assert results == [[{"revenue_per_customer": 162.5}], [{"region": "EAST", "total_revenue": 350}]]


@pytest.mark.parametrize(
    ("scope", "query", "code"),
    [
        ("unrelated", '{"metrics": ["orders.total_revenue"]}', "E_NAME_NOT_FOUND"),
        ("retail_model", '{"dimensions": ["unrelated.region"]}', "E_NAME_NOT_FOUND"),
        ("retail_model", '{"metrics": ["orders.total_revenue"], "filter": "TRUE"}', "E_INVALID_QUERY"),
        ("retail_model", '{"metrics": ["orders.total_revenue"], "limit": 1}', "E_INVALID_QUERY"),
        ("retail_model", '{"metrics": [null]}', "E_INVALID_QUERY"),
        ("retail_model", '{"metrics": [], "metrics": ["orders.total_revenue"]}', "E_INVALID_QUERY"),
        ("retail_model", '{"metrics": [{"metric": "unknown", "metric": "orders.total_revenue"}]}', "E_INVALID_QUERY"),
        ("retail_model", "{", "E_INVALID_QUERY"),
    ],
)
def test_wide_query_never_falls_back_to_native_query_semantics(scope, query, code):
    execute(
        f"select * from sqlctx_ossie_query({literal(scope)}, {literal(query)});",
        setup=SETUP,
        error=code,
    )
