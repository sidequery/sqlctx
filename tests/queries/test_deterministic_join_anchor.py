import duckdb

from sqlctx import Metric, Model
from sqlctx.core.relationship import Relationship
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.sql.generator import SQLGenerator
from tests.engine_helpers import compile_graph


def _shift_graph():
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="shifts",
            table="shifts",
            primary_key="id",
            relationships=[
                Relationship(
                    name="shift_finances",
                    type="one_to_one",
                    foreign_key="shift_id",
                )
            ],
        )
    )
    graph.add_model(
        Model(
            name="shift_finances",
            table="shift_finances",
            primary_key="shift_id",
        )
    )
    graph.add_metric(
        Metric(
            name="total_amount",
            agg="sum",
            sql="COALESCE(shifts.amount + shifts.adjustment, shift_finances.amount)",
        )
    )

    return graph


def test_python_generator_preserves_reference_order():
    graph = _shift_graph()
    generator = SQLGenerator(graph)

    assert generator._extract_models_from_sql(graph.get_metric("total_amount").sql) == [
        "shifts",
        "shift_finances",
    ]
    assert generator._find_required_models(["total_amount"], []) == ["shifts", "shift_finances"]


def test_graph_metric_sql_reference_order_determines_one_to_one_join_anchor():
    sql = compile_graph(_shift_graph(), metrics=["total_amount"], dimensions=[])
    # Keep the unmatched shift (12), include the matched fallback (30) and
    # exclude the unmatched finance (100). Only a shifts anchor yields 42.
    with duckdb.connect() as conn:
        conn.execute("create table shifts(id integer, amount integer, adjustment integer)")
        conn.execute("insert into shifts values (1, 10, 2), (2, null, 1)")
        conn.execute("create table shift_finances(shift_id integer, amount integer)")
        conn.execute("insert into shift_finances values (2, 30), (3, 100)")
        assert conn.execute(sql).fetchall() == [(42,)]
