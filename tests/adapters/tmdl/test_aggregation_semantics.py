"""Execute native and fallback TMDL translations against physical source data."""

import duckdb
import pytest

from sqlctx.adapters import tmdl
from sqlctx.fidelity import capture_import_report
from tests.engine_helpers import compile_graph


@pytest.fixture(params=["native", "fallback"])
def parser_mode(request, monkeypatch):
    if request.param == "native":
        pytest.importorskip("sqlctx_dax")
    else:

        def unavailable(*args):
            raise tmdl.DaxRuntimeUnavailableError("Native parser disabled for fallback regression")

        monkeypatch.setattr(tmdl, "_parse_dax_expression", unavailable)
    return request.param


@pytest.mark.parametrize(
    "physical_name", ["amount", "source amount", "select", "group", "by", "check", "amount.raw", 'amount"quoted']
)
@pytest.mark.parametrize("reference", ["sAlEs[rEvEnUe]", "[rEvEnUe]"])
def test_aggregations_use_physical_source_column(tmp_path, parser_mode, physical_name, reference):
    path = tmp_path / "Sales.tmdl"
    # TMDL property values may contain spaces, dots and double quotes verbatim.
    path.write_text(
        f"table Sales\n"
        f"    column Revenue\n"
        f"        dataType: double\n"
        f"        sourceColumn: {physical_name}\n"
        f"    measure Total = SUM({reference})\n"
    )
    graph = tmdl.TMDLAdapter().parse(path)
    if parser_mode == "native":
        assert graph.import_warnings == []
    sql = compile_graph(graph, metrics=["Sales.Total"])
    grouped = compile_graph(graph, dimensions=["Sales.Revenue"], metrics=["Sales.Total"])
    quoted = '"' + physical_name.replace('"', '""') + '"'
    with duckdb.connect() as conn:
        # A same-named logical column must not silently supply the wrong value.
        conn.execute(f"CREATE TABLE Sales AS SELECT 10 AS {quoted}, 999 AS Revenue")
        assert conn.execute(sql).fetchone() == (10,)
        assert conn.execute(grouped).fetchone() == (10, 10)
        conn.execute("DROP TABLE Sales")
        conn.execute(f"CREATE TABLE Sales AS SELECT 10 AS {quoted}")
        assert conn.execute(sql).fetchone() == (10,)


@pytest.mark.parametrize("dialect", ["bigquery", "mysql"])
@pytest.mark.parametrize("via_yaml", [False, True])
def test_quoted_inputs_keep_column_semantics_in_backtick_dialects(tmp_path, dialect, via_yaml):
    import sqlglot

    from sqlctx.adapters.sqlctx import SqlctxAdapter
    from sqlctx.rust_bridge import compile_semantic_input
    from tests.engine_helpers import _use_rust

    pytest.importorskip("sqlctx_dax")
    path = tmp_path / "Sales.tmdl"
    path.write_text(
        "table Sales\n"
        "    column Quantity\n        dataType: int64\n        sourceColumn: unit count\n"
        "    column Price\n        dataType: double\n        sourceColumn: unit price\n"
        "    measure Revenue = SUMX(Sales, Sales[Quantity] * Sales[Price])\n"
        "    measure Total = SUM(Sales[Price])\n"
        "    measure N = COUNT(Sales[Price])\n"
    )
    graph = tmdl.TMDLAdapter().parse(path)
    if via_yaml:
        target = tmp_path / "sales.yml"
        SqlctxAdapter().export(graph, target)
        graph = SqlctxAdapter().parse(target)
    query = dict(metrics=["Sales.Total", "Sales.Revenue", "Sales.N"], dimensions=["Sales.Quantity"], dialect=dialect)
    if _use_rust():
        sql = compile_semantic_input(graph, query, input_dialect=dialect)
    else:
        sql = compile_graph(graph, **query)
    executable = sqlglot.transpile(sql, read=dialect, write="duckdb")[0]
    with duckdb.connect() as db:
        db.execute('create table Sales("unit count" int, "unit price" double)')
        db.execute("insert into Sales values (3, 7), (3, null), (2, 4)")
        assert sorted(db.execute(executable).fetchall()) == [(2, 4, 8, 1), (3, 7, 21, 1)]
    sales = graph.models["Sales"]
    assert sales.get_dimension("Price").sql == '"unit price"'
    assert sales.get_metric("Total").sql == '"unit price"'
    assert sales.get_metric("N").sql == 'NULLIF(COUNT("unit price"), 0)'


@pytest.mark.parametrize("literal", ["1", "TRUE", "FALSE"])
def test_dax_literals_never_bind_to_matching_physical_names(tmp_path, parser_mode, literal):
    path = tmp_path / "Sales.tmdl"
    path.write_text(
        f"table '{literal}'\n"
        f"    column '{literal}'\n        dataType: int64\n        sourceColumn: {literal}\n"
        f"    measure Literal = MAX({literal})\n"
        f"    measure Named = MAX([{literal}])\n"
        f"    measure LiteralRows = COUNTROWS({literal})\n"
        f"    measure NamedRows = COUNTROWS('{literal}')\n"
    )
    model = tmdl.TMDLAdapter().parse(path).models[literal]
    assert model.get_metric("Literal").has_untranslated_dax
    assert model.get_metric("LiteralRows").has_untranslated_dax
    assert model.get_metric("NamedRows").sql == "NULLIF(COUNT(*), 0)"
    assert model.get_metric("Named").agg == "max"
    assert model.get_metric("Named").sql == f'"{literal}"'


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([1, 1, None], (2, 1)),
        ([None, None], (1, None)),
        ([1, 1, 2], (2, 2)),
        ([], (None, None)),
    ],
)
def test_distinctcount_preserves_blank_and_empty_input(tmp_path, parser_mode, values, expected):
    path = tmp_path / "Sales.tmdl"
    path.write_text(
        "table Sales\n"
        "    column Amount\n"
        "        dataType: double\n"
        "        sourceColumn: source_amount\n"
        "    measure Distinct = DISTINCTCOUNT(Sales[Amount])\n"
        "    measure Nonblank = DISTINCTCOUNTNOBLANK(Sales[Amount])\n"
    )
    graph = tmdl.TMDLAdapter().parse(path)
    if parser_mode == "native":
        assert graph.import_warnings == []
    metric = graph.models["Sales"].get_metric("Distinct")
    assert metric.sql_is_complete
    assert metric.agg is None
    sql = compile_graph(graph, metrics=["Sales.Distinct", "Sales.Nonblank"])
    with duckdb.connect() as conn:
        conn.execute("CREATE TABLE Sales(source_amount DOUBLE)")
        if values:
            conn.executemany("INSERT INTO Sales VALUES (?)", [(value,) for value in values])
        assert conn.execute(sql).fetchone() == expected


def test_distinctcount_applies_to_each_group_and_preserves_dax_on_export(tmp_path, parser_mode):
    path = tmp_path / "Sales.tmdl"
    path.write_text(
        "table Sales\n"
        "    column Amount\n"
        "        dataType: double\n"
        "    column segment\n"
        "        dataType: string\n"
        "    measure Distinct = DISTINCTCOUNT([Amount])\n"
    )
    adapter = tmdl.TMDLAdapter()
    graph = adapter.parse(path)
    sql = compile_graph(graph, metrics=["Sales.Distinct"], dimensions=["Sales.segment"])
    with duckdb.connect() as conn:
        conn.execute(
            "CREATE TABLE Sales AS SELECT * FROM (VALUES (1, 'a'), (NULL, 'a'), (NULL, 'b')) t(Amount, segment)"
        )
        assert sorted(conn.execute(sql).fetchall()) == [("a", 2), ("b", 1)]
    output = tmp_path / "exported"
    adapter.export(graph, output)
    assert "DISTINCTCOUNT([Amount])" in next(output.rglob("Sales.tmdl")).read_text()


def test_tmdl_counts_distinguish_dax_blank_from_sql_origin_zero(tmp_path, parser_mode):
    source = tmp_path / "counts.tmdl"
    source.write_text(
        "table Sales\n"
        "    column Flag\n        dataType: boolean\n"
        "    column Amount\n        dataType: double\n"
        "    measure Values = COUNT(Sales[Amount])\n"
        "    measure Flags = COUNTA(Sales[Flag])\n"
        "    measure Rows = COUNTROWS(Sales)\n"
        "    measure RowsZero = COALESCE(COUNTROWS(Sales), 0)\n"
        "    measure FlagsZero = COALESCE(COUNTA(Sales[Flag]), 0)\n"
    )
    graph = tmdl.TMDLAdapter().parse(source)
    sql = compile_graph(
        graph, metrics=["Sales.Values", "Sales.Flags", "Sales.Rows", "Sales.RowsZero", "Sales.FlagsZero"]
    )
    with duckdb.connect() as db:
        db.execute("create table Sales(Flag boolean, Amount double)")
        assert db.execute(sql).fetchone() == (None, None, None, 0, 0)
        db.execute("insert into Sales values (null, null)")
        assert db.execute(sql).fetchone() == (None, None, 1, 1, 0)
        db.execute("insert into Sales values (false, 1)")
        assert db.execute(sql).fetchone() == (1, 1, 2, 2, 1)


def test_typed_dax_measures_with_blank_zero_and_context(tmp_path):
    pytest.importorskip("sqlctx_dax")
    path = tmp_path / "measures.tmdl"
    path.write_text(
        "table Sales\n"
        "    column Quantity\n        dataType: int64\n        sourceColumn: qty\n"
        "    column Price\n        dataType: double\n        sourceColumn: unit price\n"
        "    column City\n        dataType: string\n"
        "    column State\n        dataType: string\n"
        "    measure Revenue = SUMX(Sales, Sales[Quantity] * Sales[Price])\n"
        "    measure Ratio = DIVIDE(SUM(Sales[Price]), SUM(Sales[Quantity]))\n"
        "    measure Bulk = CALCULATE(SUM(Sales[Price]), KEEPFILTERS(Sales[Quantity] >= 2))\n"
        "    measure Deviation = STDEV.S(Sales[Quantity])\n"
        "    measure CityState = MAX(Sales[City]) & MAX(Sales[State])\n"
        "    measure StateCity = CONCATENATE(MAX(Sales[State]), MAX(Sales[City]))\n"
    )
    graph = tmdl.TMDLAdapter().parse(path)
    metrics = ["Sales.Revenue", "Sales.Ratio", "Sales.Bulk", "Sales.Deviation", "Sales.CityState", "Sales.StateCity"]
    sql = compile_graph(graph, metrics=metrics)
    with duckdb.connect() as db:
        db.execute('create table Sales(qty int, "unit price" double, City varchar, State varchar)')
        assert db.execute(sql).fetchone() == (None,) * 6
        db.execute("insert into Sales values (0, 3, null, 'NY')")
        assert db.execute(sql).fetchone() == (0, None, None, None, "NY", "NY")
        db.execute("insert into Sales values (2, 9, 'Troy', null)")
        assert db.execute(sql).fetchone() == (18, 6, 9, pytest.approx(2**0.5), "TroyNY", "NYTroy")


def test_keepfilters_combines_outer_groups_and_dax_blank_as_zero(tmp_path):
    pytest.importorskip("sqlctx_dax")
    path = tmp_path / "keepfilters.tmdl"
    path.write_text(
        "table Sales\n"
        "    column City\n        dataType: string\n"
        "    column Units\n        dataType: int64\n"
        "    column Price\n        dataType: double\n"
        "    measure Zero = CALCULATE(AVERAGE(Sales[Price]), KEEPFILTERS(Sales[Units] = 0))\n"
    )
    graph = tmdl.TMDLAdapter().parse(path)
    for dialect in ("duckdb", "bigquery", "snowflake"):
        sql = compile_graph(graph, dialect=dialect, dimensions=["Sales.City"], metrics=["Sales.Zero"])
        # BigQuery and Snowflake do not accept the SQL aggregate FILTER syntax.
        assert "FILTER" not in sql.upper()
        if dialect == "duckdb":
            with duckdb.connect() as db:
                db.execute("create table Sales(City varchar, Units int, Price double)")
                db.execute("insert into Sales values ('A', null, 4), ('A', 0, 8), ('A', 2, 99), ('B', 1, 1)")
                assert sorted(db.execute(sql).fetchall()) == [("A", 6), ("B", None)]


@pytest.mark.parametrize(
    "expression",
    [
        "COUNT(Sales[Flag])",
        'COUNTROWS("Sales")',
        'MAX("Price")',
        "IF(COUNT(Sales[Quantity]) >= 2, STDEV.S(Sales[Price]), BLANK())",
        "SUMX(Other, Sales[Quantity] * Sales[Price])",
        "MAX(Sales[Quantity]) & MAX(Sales[State])",
        "CALCULATE(SUM(Sales[Price]), Sales[Quantity] >= 2)",
    ],
)
def test_unsupported_dax_measures_are_preserved_and_refused(tmp_path, parser_mode, expression):
    # Rust checks capabilities for the entire graph, so an unsupported measure
    # belongs in its own compilation contract even when queries omit that measure.
    source = tmp_path / "unsupported.tmdl"
    source.write_text(
        "table Sales\n"
        "    column Flag\n        dataType: boolean\n"
        "    column Quantity\n        dataType: int64\n"
        "    column Price\n        dataType: double\n"
        "    column State\n        dataType: string\n"
        "    measure Revenue = SUM(Sales[Price])\n"
        f"    measure Invalid = {expression}\n"
    )
    graph = tmdl.TMDLAdapter().parse(source)
    invalid = graph.models["Sales"].get_metric("Invalid")
    assert invalid.has_untranslated_dax
    assert invalid.dax == expression
    assert graph.models["Sales"].get_metric("Revenue").agg == "sum"
    with pytest.raises(ValueError, match=r"DAX expression but has no SQL translation|metric\.dax"):
        compile_graph(graph, metrics=["Sales.Invalid"])


def test_sample_statistics_report_native_error_difference_and_guard_sql_export(tmp_path, parser_mode):
    source = tmp_path / "stats.tmdl"
    source.write_text(
        "table Sales\n    column Quantity\n        dataType: int64\n        sourceColumn: qty\n"
        "    measure Deviation = STDEV.S(Sales[Quantity])\n"
        "    measure Variability = VAR.S(Sales[Quantity])\n"
    )
    adapter = tmdl.TMDLAdapter()
    with capture_import_report() as report:
        graph = adapter.parse(source)
    assert [(note.construct, note.severity) for note in report.notes] == [("sample_size", "approximated")] * 2
    target = tmp_path / "stats_export.tmdl"
    adapter.export(graph, target)
    assert "measure Deviation = STDEV.S(Sales[Quantity])" in target.read_text()

    for metric in graph.models["Sales"].metrics:
        metric.dax = None
    adapter.export(graph, target)
    for function in ("STDEV.S", "VAR.S"):
        assert f"IF(COUNT(Sales[Quantity]) >= 2, {function}(Sales[Quantity]), BLANK())" in target.read_text()
    with capture_import_report() as report:
        imported = adapter.parse(target)
    assert not report.notes
    sql = compile_graph(imported, metrics=["Sales.Deviation", "Sales.Variability"])
    with duckdb.connect() as db:
        db.execute("create table Sales(qty int)")
        assert db.execute(sql).fetchone() == (None, None)
        db.execute("insert into Sales values (null), (2)")
        assert db.execute(sql).fetchone() == (None, None)
        db.execute("insert into Sales values (4)")
        assert db.execute(sql).fetchone() == (pytest.approx(2**0.5), 2)


@pytest.mark.parametrize("suffix", [";", " -- note", "; -- note"])
def test_partition_query_executes_as_subquery_and_roundtrips(tmp_path, suffix):
    source = tmp_path / "source.tmdl"
    query = f"SELECT 123 AS amount, ';' AS tag{suffix}"
    source.write_text(
        "table Sales\n    column Amount\n        dataType: double\n"
        "    measure Total = SUM(Sales[Amount])\n"
        f"    partition Sales = query\n        source\n            query = {query}\n"
    )
    adapter = tmdl.TMDLAdapter()
    target = tmp_path / "target.tmdl"
    adapter.export(adapter.parse(source), target)
    assert query in target.read_text()
    sql = compile_graph(adapter.parse(target), metrics=["Sales.Total"])
    with duckdb.connect() as db:
        assert db.execute(sql).fetchone() == (123,)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 'unfinished",
        "SELECT * FROM A; SELECT * FROM B",
        "SELECT * INTO B FROM A",
        "WITH modified AS (DELETE FROM A RETURNING *) SELECT * FROM modified",
    ],
)
def test_non_query_partitions_require_materialization(tmp_path, query):
    source = tmp_path / "source.tmdl"
    source.write_text(f"table Sales\n    partition Sales = query\n        source\n            query = {query}\n")
    graph = tmdl.TMDLAdapter().parse(source)
    assert graph.models["Sales"].table == "Sales"
    assert graph.models["Sales"].sql is None
    assert [warning["code"] for warning in graph.import_warnings] == ["partition_source"]


def test_sumx_preserves_blank_products(tmp_path):
    pytest.importorskip("sqlctx_dax")
    path = tmp_path / "products.tmdl"
    path.write_text(
        "table Sales\n"
        "    column Quantity\n        dataType: int64\n"
        "    column Price\n        dataType: double\n"
        "    measure Revenue = SUMX(Sales, Sales[Quantity] * Sales[Price])\n"
    )
    sql = compile_graph(tmdl.TMDLAdapter().parse(path), metrics=["Sales.Revenue"])
    with duckdb.connect() as db:
        db.execute("create table Sales(Quantity int, Price double)")
        db.execute("insert into Sales values (null, 3), (2, null)")
        assert db.execute(sql).fetchone() == (None,)
        db.execute("insert into Sales values (2, 3)")
        assert db.execute(sql).fetchone() == (6,)
