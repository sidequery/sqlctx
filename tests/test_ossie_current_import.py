"""Logical import and execution for Apache Ossie aaa49bc."""

import json

import duckdb
import pytest
import yaml

from sqlctx.adapters.ossie import OssieAdapter, OssieImportError
from sqlctx.interchange.ossie import DRAFT_OSSIE_SCHEMA_COMMIT, OSSIE_CORE_0_3_0_DEV0
from sqlctx.sql.ossie_relational import OssieQueryError, compile_ossie_relational_query
from sqlctx.sql.ossie_wide import OssieWideQueryError, compile_ossie_wide_extended, compile_ossie_wide_query


def member(name, sql):
    return {"name": name, "expression": {"sql": sql}}


def document():
    return {
        "version": "0.3.0.dev0",
        "name": "Sales model",
        "datasets": [
            {
                "name": "orders",
                "source": "order_rows",
                "fields": [member("account_id", "account_id"), member("amount", "raw * 2")],
                "metrics": [member("total", "SUM(amount)"), member("count_rows", "COUNT(*)")],
            }
        ],
        "metrics": [member("average", "AGG(orders.total) / NULLIF(AGG(orders.count_rows), 0)")],
    }


def write(tmp_path, data):
    path = tmp_path / "input.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def test_current_preserves_document_and_uses_primary_sql(tmp_path):
    data = document()
    data["nonportable_extensions"] = [{"vendor_name": "ACME", "data": {"settings": {"enabled": True}}}]
    amount = data["datasets"][0]["fields"][1]
    amount.update(display_name="Order amount", extended_metadata={"default_aggregation": "avg"})
    amount["expression"]["nonportable_dialects"] = [
        {"dialect": "DUCKDB", "expression": "raw * 7"},
        {"dialect": "OSSIE_SQL_2026", "expression": "opaque#value"},
    ]
    data["metrics"][0]["extended_metadata"] = {"desired_direction": "higher_is_better"}
    path = write(tmp_path, data)
    adapter = OssieAdapter()
    result = adapter.parse_document(path)
    assert result.valid, result.diagnostics
    assert result.parse_result.profile is OSSIE_CORE_0_3_0_DEV0
    assert result.document.schema_revision == DRAFT_OSSIE_SCHEMA_COMMIT
    assert not result.document.unknown_data
    adapter.preserve_document(path, tmp_path / "copy.yaml")
    assert (tmp_path / "copy.yaml").read_bytes() == path.read_bytes()
    adapter.preserve_document(path, tmp_path / "copy.json")
    assert json.loads((tmp_path / "copy.json").read_text()) == data
    graph = result.catalog.resolve_scope(None).graph
    metadata = graph.models["orders"].get_dimension("amount").metadata
    assert metadata["ossie_display_name"] == "Order amount"
    assert metadata["ossie_measure_only"] is True
    assert metadata["ossie_extended_metadata"] == amount["extended_metadata"]
    assert graph.metrics["average"].metadata["ossie_extended_metadata"] == data["metrics"][0]["extended_metadata"]
    with duckdb.connect() as db:
        db.execute(
            "create table order_rows(raw int, account_id int); insert into order_rows(raw) values (1), (4), (1), (null)"
        )
        sql = compile_ossie_wide_query(graph, {"metrics": ["average", "orders.total"]})
        assert db.execute(sql).fetchall() == [(3.0, 12)]
        sql = compile_ossie_relational_query("select agg(total) from orders", graph)
        assert db.execute(sql).fetchall() == [(12,)]


@pytest.mark.parametrize("cardinality", ["ManyToOne", "OneToMany", "OneToOne"])
def test_wide_cardinality_uses_declared_direction_and_deduplicates(tmp_path, cardinality):
    data = document()
    data["datasets"].append(
        {
            "name": "accounts",
            "source": "account_rows",
            "fields": [member("id", "id"), member("region", "region")],
            "metrics": [member("population", "count(*)")],
        }
    )
    edge = {
        "name": "order_account",
        "from": "accounts",
        "to": "orders",
        "from_columns": ["id"],
        "to_columns": ["account_id"],
        "cardinality": cardinality,
    }
    if cardinality == "ManyToOne":
        edge.update({"from": "orders", "to": "accounts", "from_columns": ["account_id"], "to_columns": ["id"]})
    data["relationships"] = [edge]
    graph = OssieAdapter().parse(write(tmp_path, data))
    with duckdb.connect() as db:
        db.execute("create table order_rows(raw int, account_id int); insert into order_rows values (3,1),(4,1),(9,2)")
        db.execute("create table account_rows(id int, region varchar); insert into account_rows values (1,'A'),(1,'A')")
        sql = compile_ossie_wide_query(graph, {"metrics": ["orders.total"], "dimensions": ["accounts.region"]})
        assert set(db.execute(sql).fetchall()) == {("A", 14), (None, 18)}
        reverse = {"metrics": ["accounts.population"], "dimensions": ["orders.account_id"]}
        if cardinality == "OneToOne":
            assert db.execute(compile_ossie_wide_query(graph, reverse)).fetchall() == [(1, 2)]
        else:
            with pytest.raises(OssieWideQueryError, match="E_NO_PATH"):
                compile_ossie_wide_query(graph, reverse)


def test_date_and_numeric_semantics(tmp_path):
    data = document()
    data["datasets"][0]["fields"].extend(
        [
            member("weekday", "EXTRACT(DAYOFWEEK FROM day_value)"),
            member("weeks", "DATEDIFF(week, day_value, DATE '2026-01-05')"),
            member("ratio", "5 / 2"),
            member("rounded", "ROUND(-2.5, 0)"),
        ]
    )
    graph = OssieAdapter().parse(write(tmp_path, data))
    with duckdb.connect() as db:
        db.execute(
            "create table order_rows(day_value date); insert into order_rows values ('2026-01-04'),('2026-01-05')"
        )
        sql = compile_ossie_wide_query(
            graph, {"dimensions": ["orders.weekday", "orders.weeks", "orders.ratio", "orders.rounded"]}
        )
        assert set(db.execute(sql).fetchall()) == {(7, 1, 2.5, -3), (1, 0, 2.5, -3)}


def test_relational_date_part_uses_iso_weekdays_from_current_model(tmp_path):
    data = document()
    data["datasets"][0]["fields"].append(member("placed", "day_value"))
    graph = OssieAdapter().parse(write(tmp_path, data))
    sql = compile_ossie_relational_query(
        "select extract(dayofweek from placed), date_part('dayofweek', placed) from orders "
        "where extract(dayofweek from placed) in (6, 7)",
        graph,
    )
    with duckdb.connect() as db:
        db.execute(
            "create table order_rows(day_value date, raw int, account_id int); "
            "insert into order_rows(day_value) values ('2026-01-04'),('2026-01-05')"
        )
        assert db.execute(sql).fetchall() == [(7, 7)]


def test_draft_filter_list_and_duplicate_output_names(tmp_path):
    graph = OssieAdapter().parse(write(tmp_path, document()))
    query = {"metrics": ["orders.total", {"metric": "orders.count_rows", "alias": "total"}]}
    with duckdb.connect() as db:
        db.execute("create table order_rows(raw int); insert into order_rows values (1), (3)")
        for predicates, expected in [([], (8, 2)), (["orders.amount > 2"], (6, 1))]:
            sql = compile_ossie_wide_query(graph, {**query, "filters": predicates})
            result = db.execute(sql)
            assert [column[0] for column in result.description] == ["total", "total"]
            assert result.fetchall() == [expected]
    with pytest.raises(OssieWideQueryError, match="E_DEFERRED_MULTIPLE_FILTERS"):
        compile_ossie_wide_query(graph, {**query, "filters": ["orders.unknown = 0", "orders.amount > 2"]})
    with pytest.raises(OssieWideQueryError, match="E_INVALID_QUERY"):
        compile_ossie_wide_query(graph, {**query, "filters": None})


def test_draft_windowed_metric_is_deferred_at_query_time(tmp_path):
    data = document()
    data["metrics"] = [member("running", "SUM(SUM(orders.amount)) OVER (ORDER BY orders.account_id)")]
    graph = OssieAdapter().parse(write(tmp_path, data))
    with pytest.raises(OssieWideQueryError, match="E_DEFERRED_WINDOWED_METRIC"):
        compile_ossie_wide_query(graph, {"metrics": ["running"]})


def test_structured_order_by_uses_qualified_reference_with_duplicate_output_names(tmp_path):
    data = document()
    data["datasets"].append(
        {"name": "accounts", "source": "account_rows", "fields": [member("id", "id"), member("account_id", "number")]}
    )
    data["relationships"] = [
        {"name": "account", "from": "orders", "to": "accounts", "from_columns": ["account_id"], "to_columns": ["id"]}
    ]
    graph = OssieAdapter().parse(write(tmp_path, data))
    query = {"dimensions": ["orders.account_id", "accounts.account_id"], "metrics": ["orders.total"], "limit": 1}
    with duckdb.connect() as db:
        db.execute("create table order_rows(account_id int, raw int); insert into order_rows values (1, 3), (2, 1)")
        db.execute("create table account_rows(id int, number int); insert into account_rows values (1, 102), (2, 101)")
        result = db.execute(compile_ossie_wide_extended(graph, **query, order_by=["accounts.account_id"]))
        assert [col[0] for col in result.description] == ["account_id", "account_id", "orders.total"]
        assert result.fetchall() == [(2, 101, 2)]
        assert db.execute(compile_ossie_wide_extended(graph, **query, order_by=["orders.account_id"])).fetchall() == [
            (1, 102, 6)
        ]
    with pytest.raises(OssieWideQueryError, match="E_NAME_COLLISION"):
        compile_ossie_wide_extended(graph, **query, order_by=["account_id"])


def test_query_aliases_remain_identifiers_even_for_sql_keywords(tmp_path):
    graph = OssieAdapter().parse(write(tmp_path, document()))
    query = {
        "dimensions": [{"field": "orders.amount", "alias": "from"}],
        "metrics": [
            {"metric": "orders.total", "alias": "true"},
            {"metric": "orders.count_rows", "alias": '"Quoted ""Count"""'},
        ],
    }
    with duckdb.connect() as db:
        db.execute("create table order_rows as select 4 as raw")
        result = db.execute(compile_ossie_wide_query(graph, query))
        assert [column[0] for column in result.description] == ["from", "true", 'Quoted "Count"']
        assert result.fetchall() == [(8, 8, 1)]
    with pytest.raises(OssieWideQueryError, match="E_AGGREGATE_IN_WHERE"):
        compile_ossie_wide_query(graph, {**query, "filters": ["AGG(orders.amount) > 0"]})


@pytest.mark.parametrize("label", ["ANSI_SQL", "DATABRICKS", "SNOWFLAKE", "POSTGRES"])
def test_target_or_explicit_source_variant_when_portable_missing(tmp_path, label):
    data = document()
    data["datasets"][0]["fields"][1]["expression"] = {
        "nonportable_dialects": [
            {"dialect": label, "expression": "raw * 2"},
            {"dialect": "OSSIE_SQL_2026", "expression": "raw * 9"},
        ]
    }
    path = write(tmp_path, data)
    if label != "ANSI_SQL":
        with pytest.raises(OssieImportError, match="expression_unavailable"):
            OssieAdapter().parse(path)
        assert OssieAdapter(target_dialect=label.lower()).parse_document(path).valid
    graph = OssieAdapter(source_dialect="POSTGRESQL" if label == "POSTGRES" else label).parse(path)
    assert graph.models["orders"].get_dimension("amount").sql == "raw * 2"
    with duckdb.connect() as db:
        db.execute("create table order_rows as select 4 as raw, 3 as account_id")
        assert db.execute(compile_ossie_wide_query(graph, {"metrics": ["average"]})).fetchall() == [(8,)]
        assert db.execute(compile_ossie_relational_query("select agg(total) from orders", graph)).fetchall() == [(8,)]


@pytest.mark.parametrize("source", ["`order rows`", "select * from `order rows`"])
def test_current_backtick_sources_and_field_literals(tmp_path, source):
    data = document()
    data["datasets"][0]["source"] = source
    data["datasets"][0]["fields"].append(member("literal", "'{model}'"))
    graph = OssieAdapter().parse(write(tmp_path, data))
    with duckdb.connect() as db:
        db.execute('create table "order rows" as select 4 as raw, 3 as account_id')
        wide = compile_ossie_wide_query(graph, {"metrics": ["average"], "dimensions": ["orders.literal"]})
        assert db.execute(wide).fetchall() == [("{model}", 8)]
        sql = compile_ossie_relational_query("select literal, agg(total) from orders group by literal", graph)
        assert db.execute(sql).fetchall() == [("{model}", 8)]


def test_invalid_source_reports_import_diagnostic(tmp_path):
    data = document()
    data["datasets"][0]["source"] = '"unterminated'
    with pytest.raises(OssieImportError, match="source_ambiguous"):
        OssieAdapter().parse(write(tmp_path, data))


@pytest.mark.parametrize("portable", [True, False])
@pytest.mark.parametrize(
    "sql",
    ["other.raw", "source.*", "SUM(SUM(raw)) OVER ()", "ROW_NUMBER() OVER (ORDER BY COUNT(*))", "AGG(raw) OVER ()"],
)
def test_current_field_cannot_rebind_a_different_source_or_collapse_rows(tmp_path, sql, portable):
    data = document()
    data["datasets"][0]["fields"][1]["expression"] = (
        {"sql": sql} if portable else {"nonportable_dialects": [{"dialect": "DUCKDB", "expression": sql}]}
    )
    with pytest.raises(OssieImportError):
        OssieAdapter().parse(write(tmp_path, data))


@pytest.mark.parametrize("prefix", ["source", "orders", "order_rows"])
def test_selected_vendor_field_can_window_over_its_own_source(tmp_path, prefix):
    data = document()
    data["datasets"][0]["fields"][1]["expression"] = {
        "nonportable_dialects": [{"dialect": "DUCKDB", "expression": f"SUM({prefix}.raw) OVER ()"}]
    }
    graph = OssieAdapter().parse(write(tmp_path, data))
    with duckdb.connect() as db:
        db.execute("create table order_rows(raw int); insert into order_rows values (4), (5)")
        sql = compile_ossie_wide_query(graph, {"metrics": ["average", "orders.count_rows"]})
        assert db.execute(sql).fetchall() == [(9, 2)]


@pytest.mark.parametrize(
    "sql",
    [
        "SUM(amount)",
        "SUM(orders.raw)",
        "SUM(orders.__ossie_row)",
        "orders.total",
        "AGG(orders.total) FILTER (WHERE TRUE)",
        "AGG(orders.total) OVER ()",
    ],
)
def test_selected_vendor_metric_has_to_bind_declared_logical_members(tmp_path, sql):
    data = document()
    data["metrics"][0]["expression"] = {"nonportable_dialects": [{"dialect": "DUCKDB", "expression": sql}]}
    path = write(tmp_path, data)
    with pytest.raises(OssieImportError, match="metric_unexecutable"):
        OssieAdapter().parse(path)
    # Non-selected variants remain opaque even when their label is known.
    data["metrics"][0]["expression"]["sql"] = "AGG(orders.total)"
    assert OssieAdapter().parse_document(write(tmp_path, data)).valid


def test_current_vendor_sql_syntax_is_checked_only_on_selection(tmp_path):
    data = document()
    expression = data["metrics"][0]["expression"]
    expression["nonportable_dialects"] = [{"dialect": "DUCKDB", "expression": "SUM("}]
    adapter = OssieAdapter()
    result = adapter.parse_document(write(tmp_path, data))
    assert result.valid and result.executable, result.diagnostics
    assert result.document.to_parsed_data()["metrics"][0]["expression"] == expression

    del expression["sql"]
    with pytest.raises(OssieImportError) as raised:
        adapter.parse(write(tmp_path, data))
    assert any(
        diagnostic.code == "ossie.lowering.expression_invalid" and diagnostic.json_pointer == "/metrics/0/expression"
        for diagnostic in raised.value.diagnostics
    )


@pytest.mark.parametrize("key", ["dialects", "custom_extensions"])
def test_current_rejects_old_keys(tmp_path, key):
    data = document()
    if key == "dialects":
        data["metrics"][0]["expression"][key] = [{"dialect": "ANSI_SQL", "expression": "42"}]
    else:
        data[key] = [{"vendor_name": "ACME", "data": "{}"}]
    with pytest.raises(OssieImportError, match="additional_properties"):
        OssieAdapter().parse(write(tmp_path, data))


@pytest.mark.parametrize(
    "sql",
    [
        "AGG(orders.amount)",
        "AGG(orders.missing)",
        "orders.total",
        "AGG(orders.total) FILTER (WHERE TRUE)",
        "vendor.AGG(orders.total)",
    ],
)
def test_current_rejects_invalid_metric_references(tmp_path, sql):
    data = document()
    data["metrics"] = [member("bad", sql)]
    with pytest.raises(OssieImportError):
        OssieAdapter().parse(write(tmp_path, data))


@pytest.mark.parametrize(
    "sql",
    ["1", "SUM(amount) + amount", "SUM(SUM(amount))", "SUM(amount) OVER ()", "SUM(amount) FILTER (WHERE COUNT(*) > 0)"],
)
def test_agg_cannot_turn_an_invalid_measure_into_a_valid_model_metric(tmp_path, sql):
    data = document()
    data["datasets"][0]["metrics"][0] = member("total", sql)
    with pytest.raises(OssieImportError, match="valid aggregate measure"):
        OssieAdapter().parse(write(tmp_path, data))
    del data["metrics"]
    graph = OssieAdapter().parse(write(tmp_path, data))
    with pytest.raises(OssieWideQueryError, match="E_INVALID_QUERY"):
        compile_ossie_wide_query(graph, {"metrics": ["orders.total"]})
    with pytest.raises(OssieQueryError, match="valid aggregate measure"):
        compile_ossie_relational_query("select agg(total) from orders", graph)


def test_model_aggregate_filter_cannot_contain_another_aggregate(tmp_path):
    data = document()
    data["metrics"] = [member("bad", "SUM(orders.amount) FILTER (WHERE COUNT(orders.amount) > 0)")]
    graph = OssieAdapter().parse(write(tmp_path, data))
    with pytest.raises(OssieWideQueryError, match="E_INVALID_QUERY"):
        compile_ossie_wide_query(graph, {"metrics": ["bad"]})


@pytest.mark.parametrize("dialect", ["DUCKDB", "OSSIE_SQL_2026"])
@pytest.mark.parametrize("field", ['"true"', '"false"', '"null"', '"from"', '"amount"', '"source"', "true", "order"])
def test_dataset_metric_resynthesis_keeps_quoted_field_and_private_column_bindings(tmp_path, dialect, field):
    data = document()
    orders = data["datasets"][0]
    orders["fields"][1]["name"] = field
    orders["metrics"] = [
        member("amount", f"SUM({field})" if field.startswith('"') else f'SUM("{field.upper()}")'),
        member("__ossie_source", "SUM(source.raw)"),
        member("__ossie_row", "COUNT(*)"),
    ]
    data["metrics"] = [member("combined", "AGG(orders.amount) + AGG(orders.__ossie_source) + AGG(orders.__ossie_row)")]
    adapter = OssieAdapter()
    graph = adapter.parse(write(tmp_path, data))
    out = tmp_path / "returned.json"
    adapter.export(
        graph, out, scope_name="sales", expression_dialect=dialect, schema_version=data["version"], portable_only=True
    )
    query = {"metrics": ["orders.amount", "orders.__ossie_source", "orders.__ossie_row", "combined"]}
    with duckdb.connect() as db:
        db.execute("create table order_rows as select 3 raw, 1 account_id")
        for projected in (graph, adapter.parse(out)):
            assert db.execute(compile_ossie_wide_query(projected, query)).fetchall() == [(6, 3, 1, 10)]


def test_source_measure_preserves_without_assuming_execution(tmp_path):
    data = document()
    data["datasets"][0]["metrics"][0] = member("total", "AGG(source.total)")
    path = write(tmp_path, data)
    OssieAdapter().preserve_document(path, tmp_path / "preserved.yaml")
    with pytest.raises(OssieImportError, match="source measure relation"):
        OssieAdapter().parse(path)


def test_agg_binds_quoted_dataset_before_expanding_runtime_aliases(tmp_path):
    data = document()
    data["datasets"][0]["name"] = '"Order Items"'
    data["metrics"] = [member("total", 'AGG("Order Items".total)')]
    graph = OssieAdapter().parse(write(tmp_path, data))
    with duckdb.connect() as db:
        db.execute("create table order_rows(raw int); insert into order_rows values (4), (6)")
        assert db.execute(compile_ossie_wide_query(graph, {"metrics": ["total"]})).fetchall() == [(20,)]


@pytest.mark.parametrize("dialect", ["OSSIE_SQL_2026", "DUCKDB"])
def test_date_difference_preserves_part_and_operand_order_on_resynthesis(tmp_path, dialect):
    data = document()
    data["datasets"][0]["fields"] = [
        member("ordered", "ordered"),
        member("shipped", "shipped"),
        member("elapsed", "DATEDIFF(day, ordered, shipped)"),
        member("weekday", "EXTRACT(DAYOFWEEK FROM ordered)"),
    ]
    data["datasets"][0]["metrics"] = [member("days", "MAX(DATEDIFF(day, ordered, shipped))")]
    data["metrics"] = [member("average", "AVG(DATEDIFF(day, orders.ordered, orders.shipped))")]
    adapter = OssieAdapter()
    graph = adapter.parse(write(tmp_path, data))
    out = tmp_path / "returned.json"
    adapter.export(
        graph, out, scope_name="sales", expression_dialect=dialect, schema_version=data["version"], portable_only=True
    )
    returned = json.loads(out.read_text())
    expression = returned["metrics"][0]["expression"]
    if dialect == "OSSIE_SQL_2026":
        assert expression["sql"] == "AVG(DATEDIFF(DAY, orders.ordered, orders.shipped))"
    else:
        assert expression["nonportable_dialects"][0]["dialect"] == "DUCKDB"
    query = {"dimensions": ["orders.elapsed", "orders.weekday"], "metrics": ["orders.days", "average"]}
    with duckdb.connect() as db:
        db.execute(
            "create table order_rows(ordered date, shipped date); insert into order_rows values ('2026-01-04','2026-01-09')"
        )
        assert db.execute(compile_ossie_wide_query(adapter.parse(out), query)).fetchall() == [(5, 7, 5, 5)]
