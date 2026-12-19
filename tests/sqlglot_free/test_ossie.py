"""Strict queries and persistent measure views over an already lowered Ossie graph."""

import pytest

from sqlctx import Dimension, Metric, Model, SemanticLayer
from sqlctx.sql.native_ossie import OssieWideQueryError

REVISION = "172a3e566f2fc9c0a733ebbb470e97c33d2bd8b1"


@pytest.fixture
def layer():
    pytest.importorskip("sqlctx_rs")
    with SemanticLayer(engine="rust", fallback=False) as layer:
        layer.graph.metadata = {"ossie_schema_revision": REVISION}
        Model(
            name="orders",
            sql="SELECT 1 AS amount UNION ALL SELECT 3",
            dimensions=[
                Dimension(name="amount", sql="amount", type="categorical", metadata={"ossie_source_name": "amount"})
            ],
            metadata={
                "ossie_scope_name": "commerce",
                "ossie_schema_revision": REVISION,
                "ossie_source_kind": "query",
                "ossie_source_name": "orders",
                "ossie_target_dialect": "duckdb",
            },
        )
        Metric(
            name="orders.total",
            sql="SUM(orders.amount)",
            sql_is_complete=True,
            metadata={
                "ossie_expression_dialect": "OSSIE_SQL_2026",
                "ossie_target_dialect": "duckdb",
                "ossie_dataset_metric": True,
                "ossie_dataset_metric_index": 0,
                "ossie_dataset_owner": "orders",
                "ossie_dataset_name": "orders",
                "ossie_source_name": "total",
            },
        )
        yield layer


def test_wide_query_and_error_code(layer):
    result = layer.query_ossie_wide({"metrics": ["orders.total"], "filter": "orders.amount > 1"})
    assert result.fetchall() == [(3,)]
    assert layer.last_engine_selection == {"engine": "rust", "reason": None}
    with pytest.raises(OssieWideQueryError) as error:
        layer.compile_ossie_wide({"metrics": ["orders.total"], "limit": 1})
    assert error.value.code == "E_INVALID_QUERY"


def test_persistent_view_binding_and_discovery(layer):
    layer.sql('CREATE VIEW "sales.q1" AS SELECT TO_MEASURE(SUM(amount)) AS revenue FROM commerce.orders')
    assert layer.last_engine_selection == {"engine": "rust", "reason": None}
    layer.sql('CREATE VIEW summary AS SELECT revenue FROM "sales.q1"')
    assert layer.sql("SELECT AGG(revenue) FROM summary").fetchall() == [(4,)]
    assert layer.sql("DESCRIBE summary").fetchall()[0][1].endswith("MEASURE")
    layer.sql("DROP VIEW summary")
    layer.sql('DROP VIEW main."sales.q1"')
    assert not layer.graph.metadata["ossie_views"]


@pytest.mark.parametrize(
    "dialect, name, expected",
    [
        ("duckdb", '"Sales.Q1"', ["sales.q1"]),
        ("postgres", 'SALES."Q1"', ["sales", "Q1"]),
        ("snowflake", 'sales."q1"', ["SALES", "q1"]),
        ("spark", "`Sales`.`Q1`", ["sales", "q1"]),
        ("databricks", "`Sales`.`Q1`", ["sales", "q1"]),
    ],
)
def test_view_binding_uses_database_identifier_rules(dialect, name, expected):
    native = pytest.importorskip("sqlctx_rs")
    assert native.ossie_view_names(name, dialect) == [expected]
