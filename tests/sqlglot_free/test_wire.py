"""Run the PostgreSQL query handler without SQLGlot or a listening socket."""

from datetime import UTC, date, datetime

import pytest

from sqlctx import Dimension, Metric, Model, SecurityPolicy, SemanticLayer
from sqlctx.core.semantic_layer import SecurityError
from tests.optional_dep_stubs import scoped_fake_riffq

pytest.importorskip("sqlctx_rs")


@pytest.fixture
def wire():
    with scoped_fake_riffq():
        from sqlctx.server.connection import SemanticLayerConnection

        with SemanticLayer(engine="rust", fallback=False, auto_register=False) as layer:
            layer.adapter.execute(
                "create table sales as select * from (values (1, 'it''s;', 10),(2,'ok',20)) t(id, label, amount)"
            )
            layer.add_model(
                Model(
                    name="orders",
                    table="sales",
                    primary_key="id",
                    dimensions=[Dimension(name="label", type="categorical")],
                    metrics=[Metric(name="total", agg="sum", sql="amount")],
                )
            )
            connection = SemanticLayerConnection(1, None, layer, user_attrs_map={"alice": {"tenant": 1}})
            rows = []
            connection.send_reader = lambda reader, callback: rows.extend(reader.read_all().to_pylist())
            yield connection, rows


def test_wire_binding_preserves_types_quoting_and_placeholders(wire):
    connection, rows = wire
    connection._handle_query(
        "select orders.label, orders.total from orders where orders.label = $1",
        None,
        query_args=["it's;"],
    )
    assert rows == [{"label": "it's;", "total": 10}]
    assert connection.layer.last_engine_selection == {"engine": "rust", "reason": None}
    rows.clear()
    day = date(2026, 3, 14)
    instant = datetime(2026, 3, 14, 23, 59, 59, 123456, tzinfo=UTC)
    connection._handle_query(
        "select 'é;$4' as label, $2 as d, $1 as ts, 7-$3 as n, $$;$5$$ as s; -- $6",
        None,
        query_args=[instant, day, -2],
    )
    assert rows == [{"label": "é;$4", "d": day, "ts": instant, "n": 9, "s": ";$5"}]


def test_wire_describe_and_dialect_specific_literals(wire):
    from sqlctx.server.connection import ParameterError, inline_parameters, split_statements
    from sqlctx.server.pg_catalog import use_compatibility_objects

    connection, _ = wire
    native = connection.layer._rust_module
    columns = []
    connection.send_reader = lambda reader, callback: columns.extend(reader.schema.names)
    connection._handle_query("select label, total from orders where label = $1", None, do_describe=True)
    assert columns == ["label", "total"]
    assert inline_parameters("select $1", ["a\\'b"], dialect="bigquery", native=native) == r"select 'a\\\'b'"
    with pytest.raises(ParameterError, match="binary format"):
        inline_parameters("select $1", ["\x00\x00%8"], dialect="duckdb", native=native)
    assert split_statements("begin; select $$;$$; -- done", "duckdb", native=native) == ["begin", " select $$;$$"]
    assert (
        use_compatibility_objects(
            "select pg_catalog.pg_attribute.attname from pg_catalog.pg_attribute where attname <> 'pg_attribute'",
            native=native,
        )
        == "select pg_attribute.attname from pg_attribute_compat() AS pg_attribute where attname <> 'pg_attribute'"
    )


def test_wire_catalog_preserves_aliases_compatibility_objects_and_visibility(wire):
    connection, rows = wire
    connection.layer.graph.models["orders"].security = SecurityPolicy(row_filters=["id = {{ user.tenant }}"])
    connection.session_user = "alice"
    connection._handle_query("select pg_catalog.version(), current_database() as db", None)
    assert rows[0]["version"].startswith("PostgreSQL ")
    assert rows[0]["db"] == "sqlctx"
    rows.clear()
    connection._handle_query(
        "select a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod) as ty "
        "from pg_catalog.pg_attribute a join pg_catalog.pg_class c on c.oid = a.attrelid "
        "where c.relname = $1 order by a.attnum",
        None,
        query_args=["orders"],
    )
    assert rows == [{"attname": "label", "ty": "character varying"}, {"attname": "total", "ty": "double precision"}]
    rows.clear()
    connection._handle_query("select table_name from information_schema.tables", None)
    assert rows == [{"table_name": "orders"}]
    rows.clear()
    connection._handle_query("select orders.total from orders", None)
    assert rows == [{"total": 10}]
    with pytest.raises(SecurityError):
        connection._handle_query("select current_database() from sales", None)


@pytest.mark.parametrize(
    ("sql", "state"),
    [
        ("with changed as (delete from sales returning *) select * from changed", "25006"),
        ("explain analyze delete from sales", "25006"),
        ("select 1 into copied", "25006"),
        ("begin; drop table sales; commit", "25006"),
        ("select 1; select 2", "42601"),
        ("SELEC nonsense", "42601"),
        ("select $1", "08P01"),
    ],
)
def test_wire_errors_have_postgres_sqlstates(wire, sql, state):
    connection, rows = wire
    errors = []
    connection._run_query(sql, lambda result, is_error=False: errors.append((result[1], is_error)))
    assert errors == [(state, True)]
    assert not rows
    assert connection.layer.adapter.execute("select count(*) from sales").fetchone() == (2,)
