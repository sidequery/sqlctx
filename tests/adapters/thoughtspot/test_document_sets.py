"""Execution and native round trips for ThoughtSpot Model document sets."""

import duckdb
import pytest
import yaml

from sqlctx import SemanticLayer
from sqlctx.adapters.sqlctx import SqlctxAdapter
from sqlctx.adapters.thoughtspot import ThoughtSpotAdapter
from sqlctx.fidelity import capture_import_report


@pytest.fixture
def documents(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "report.model.tml").write_text(
        """
guid: report-document
export_schema_version: "2"
model:
  name: report
  model_tables:
    - name: orders
      joins:
        - with: customers
          referencing_join: buyers
    - name: customers
  columns:
    - {name: order_id, column_id: 'orders::order_id'}
    - {name: buyer, column_id: 'customers::name'}
    - {name: revenue, formula_id: gross, properties: {column_type: MEASURE}}
    - {name: margin, formula_id: margin, properties: {column_type: MEASURE}}
    - {name: buyers, formula_id: num, properties: {column_type: MEASURE}}
    - {name: prior, formula_id: previous, properties: {column_type: MEASURE}}
  formulas:
    - {id: gross, name: revenue, expr: 'sum([orders::price])'}
    - {id: margin, name: margin, expr: "if('[gross]' = 'gross', 0, [gross] / 2)"}
    - {id: num, name: buyers, expr: 'unique count ([orders::buyer_id])'}
    - {id: previous, name: prior, expr: 'last_value([gross], query_groups(), {})'}
"""
    )
    (source / "orders.table.tml").write_text(
        """
guid: orders-document
table:
  name: orders
  db_table: raw_orders
  columns:
    - {name: order_id, data_type: INT64}
    - {name: buyer_id}
    - {name: tenant}
    - {name: price, db_column_name: amount}
  joins_with:
    - name: buyers
      destination: {name: customers}
      type: INNER
      cardinality: ONE_TO_ONE
      'on': '[customers::id] = [orders::buyer_id] and [orders::tenant] = [customers::organization]'
"""
    )
    (source / "customers.sql_view.tml").write_text(
        """
guid: customers-document
sql_view:
  name: customers
  sql_query: select id, organization, full_name as customer_name from buyers;
  sql_view_columns:
    - {name: id}
    - {name: organization}
    - {name: name, sql_output_column: customer_name}
"""
    )
    return source


def test_referenced_composite_join_and_formula_bindings(documents, tmp_path):
    adapter = ThoughtSpotAdapter()
    with capture_import_report() as report:
        graph = adapter.parse(documents)
    orders = graph.models["orders"]
    rel = orders.relationships[0]
    assert rel.type == "one_to_one"
    assert rel.primary_key == ["buyer_id", "tenant"]
    assert rel.foreign_key == ["id", "organization"]
    model = graph.models["report"]
    assert model.get_dimension("order_id").type == "numeric"
    assert model.get_metric("prior") is None
    assert any(note.location == "report.prior" and "query_groups" in note.detail for note in report.notes)
    destination = tmp_path / "export"
    adapter.export(graph, destination)
    for document in documents.glob("*.tml"):
        assert yaml.safe_load((destination / document.name).read_text()) == yaml.safe_load(document.read_text())
    layer = SemanticLayer()
    for model in adapter.parse(destination).models.values():
        layer.add_model(model)
    with duckdb.connect() as con:
        con.execute("create table raw_orders(order_id int, buyer_id int, tenant int, amount int)")
        con.execute("insert into raw_orders values (1, 2, 3, 12), (2, 4, 3, 125)")
        con.execute("create table buyers(id int, organization int, full_name varchar)")
        con.execute("insert into buyers values (2, 3, 'Jane'), (2, 4, 'Wrong tenant')")
        query = layer.compile(dimensions=["report.buyer"], metrics=["report.revenue", "report.margin", "report.buyers"])
        assert con.execute(query).fetchall() == [("Jane", 12, 6, 1)]


def test_referenced_one_to_many_blocks_parent_amount_without_losing_native_measure(documents, tmp_path):
    orders = documents / "orders.table.tml"
    orders.write_text(orders.read_text().replace("ONE_TO_ONE", "ONE_TO_MANY"))
    adapter = ThoughtSpotAdapter()
    with capture_import_report() as report:
        graph = adapter.parse(documents)
    assert report.is_blocked
    assert {f.location for f in report.features if f.feature == "join_fanout"} == {"report.revenue", "report.margin"}
    assert graph.models["report"].get_metric("revenue") is None
    destination = tmp_path / "native"
    adapter.export(graph, destination)
    assert yaml.safe_load((destination / "report.model.tml").read_text()) == yaml.safe_load(
        (documents / "report.model.tml").read_text()
    )
    layer = SemanticLayer()
    for model in graph.models.values():
        layer.add_model(model)
    with duckdb.connect() as con:
        con.execute("create table raw_orders as select 1 order_id, 2 buyer_id, 3 tenant, 12 amount")
        con.execute(
            "create table buyers as select * from (values (2, 3, 'Jane'), (2, 3, 'Jack')) t(id, organization, full_name)"
        )
        # Both buyers match the same order, so summing after the join would return 24.
        assert con.execute(layer.compile(metrics=["report.buyers"])).fetchall() == [(1,)]
        with pytest.raises(ValueError, match="revenue"):
            layer.compile(metrics=["report.revenue"])


def test_unaliased_table_keeps_its_own_role_when_an_alias_is_also_declared(tmp_path):
    source = tmp_path / "report.model.tml"
    source.write_text("""
model:
  name: report
  model_tables:
    - name: employees
      joins:
        - with: manager
          'on': '[employees::manager_id] = [manager::id]'
          cardinality: MANY_TO_ONE
    - {name: employees, alias: manager}
  columns:
    - {name: id, column_id: 'employees::id'}
    - {name: manager_name, column_id: 'manager::full_name'}
    - {name: pay, column_id: 'employees::salary', properties: {column_type: MEASURE, aggregation: SUM}}
    - {name: manager_pay, column_id: 'manager::salary', properties: {column_type: MEASURE, aggregation: SUM}}
""")
    with capture_import_report() as report:
        model = ThoughtSpotAdapter().parse(source).models["report"]
    assert report.is_blocked
    assert model.get_metric("manager_pay") is None
    layer = SemanticLayer()
    layer.add_model(model)
    with duckdb.connect() as con:
        con.execute("create table employees(id int, manager_id int, full_name varchar, salary int)")
        con.execute("insert into employees values (1, 3, 'Jo', 12), (2, 3, 'Jill', 8), (3, null, 'Pat', 25)")
        assert con.execute(layer.compile(metrics=["report.pay"], dimensions=["report.manager_name"])).fetchall() == [
            ("Pat", 20)
        ]


@pytest.mark.parametrize("name", ["report", "customers"])
def test_edited_native_documents_cannot_replay_stale_expressions(documents, tmp_path, name):
    adapter = ThoughtSpotAdapter()
    graph = adapter.parse(documents)
    graph.models[name].dimensions[0].sql = "new_column"
    with pytest.raises(ValueError, match="edited native"):
        adapter.export(graph, tmp_path / "export")
    assert not (tmp_path / "export").exists()


def test_unresolved_reference_is_not_silently_skipped(documents):
    with pytest.raises(ValueError, match="cannot resolve referencing_join 'buyers'"):
        ThoughtSpotAdapter().parse(documents / "report.model.tml")


def test_missing_source_cannot_replay_native_model(documents, tmp_path):
    adapter = ThoughtSpotAdapter()
    graph = adapter.parse(documents)
    del graph.models["orders"]
    with pytest.raises(ValueError, match="missing or edited native source 'orders'"):
        adapter.export(graph, tmp_path / "export")
    assert not (tmp_path / "export").exists()


def test_preloaded_document_set_preserves_provenance_and_native_headers_via_yaml(documents, tmp_path):
    adapter = ThoughtSpotAdapter()
    paths = sorted(documents.glob("*.tml"), reverse=True)
    graph = adapter.parse_documents((path, yaml.safe_load(path.read_text())) for path in paths)
    assert {model._source_file for model in graph.models.values()} == {str(path) for path in paths}
    native = tmp_path / "native.yaml"
    SqlctxAdapter().export(graph, native)
    output = tmp_path / "output"
    adapter.export(SqlctxAdapter().parse(native), output)
    for path in paths:
        assert yaml.safe_load((output / path.name).read_text()) == yaml.safe_load(path.read_text())


@pytest.mark.parametrize("change", ["replace", "connection", "join", "query"])
def test_native_source_revision_must_match_on_export(documents, tmp_path, change):
    adapter = ThoughtSpotAdapter()
    graph = adapter.parse(documents)
    source = graph.models["orders"].metadata["thoughtspot"]
    if change == "replace":
        path = documents / "orders.table.tml"
        path.write_text(path.read_text().replace("raw_orders", "different_orders"))
        graph.models["orders"] = adapter.parse(path).models["orders"]
    elif change == "connection":
        source["connection_name"] = "different warehouse"
    elif change == "join":
        source["joins_with"][0]["on"] = "[orders::order_id] = [customers::id]"
    else:
        view = graph.models["customers"].metadata["thoughtspot"]["document"]["sql_view"]
        view["sql_query"] = "SELECT * FROM unrelated"
    with pytest.raises(ValueError, match="edited native"):
        adapter.export(graph, tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_distinct_formula_still_projects_renamed_input_when_sum_is_omitted(documents):
    orders = documents / "orders.table.tml"
    orders.write_text(
        orders.read_text()
        .replace("ONE_TO_ONE", "ONE_TO_MANY")
        .replace(
            "db_column_name: amount",
            "db_column_name: amount, properties: {column_type: MEASURE, aggregation: VARIANCE}",
        )
    )
    path = documents / "report.model.tml"
    data = yaml.safe_load(path.read_text())
    definition = data["model"]
    definition["columns"].append(
        {
            "name": "unit_price",
            "column_id": "orders::price",
            "properties": {"column_type": "MEASURE", "aggregation": "SUM"},
        }
    )
    definition["formulas"][2]["expr"] = "unique count([unit_price])"
    path.write_text(yaml.safe_dump(data))
    model = ThoughtSpotAdapter().parse(documents).models["report"]
    assert model.get_metric("unit_price") is None
    layer = SemanticLayer()
    layer.add_model(model)
    with duckdb.connect() as con:
        con.execute("create table raw_orders as select 1 order_id, 2 buyer_id, 3 tenant, 12 amount")
        con.execute(
            "create table buyers as select * from (values (2, 3, 'Jane'), (2, 3, 'Jack')) t(id, organization, full_name)"
        )
        assert con.execute(layer.compile(metrics=["report.buyers"])).fetchall() == [(1,)]


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        ("missing_formula", "unresolved formula_id"),
        ("cycle", "cyclic formula reference"),
        ("missing_join", "missing join predicate"),
        ("extra_table", "disconnected join graph"),
        ("duplicate_role", "distinct table names"),
    ],
)
def test_invalid_model_bindings_cannot_silently_change_meaning(documents, edit, message):
    path = documents / "report.model.tml"
    data = yaml.safe_load(path.read_text())
    tables = data["model"]["model_tables"]
    if edit == "missing_formula":
        data["model"]["columns"][2]["formula_id"] = "wrong"
    elif edit == "cycle":
        data["model"]["formulas"][0]["expr"] = "[margin]"
    elif edit == "missing_join":
        del tables[0]["joins"][0]["referencing_join"]
    elif edit == "extra_table":
        tables.append({"name": "invoices"})
    else:
        tables.append({"name": "orders"})
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match=message):
        ThoughtSpotAdapter().parse(documents)


def test_source_keys_declared_as_measures_bind_to_physical_columns(documents):
    orders = documents / "orders.table.tml"
    orders.write_text(
        orders.read_text()
        .replace(
            "name: buyer_id}",
            "name: buyer_id, db_column_name: account_id, properties: {column_type: MEASURE, aggregation: SUM}}",
        )
        .replace("name: price,", "name: price, properties: {column_type: MEASURE, aggregation: SUM},")
    )
    customers = documents / "customers.sql_view.tml"
    customers.write_text(
        customers.read_text()
        .replace("select id,", "select id as account_key,")
        .replace(
            "name: id}",
            "name: id, sql_output_column: account_key, properties: {column_type: MEASURE, aggregation: SUM}}",
        )
    )
    layer = SemanticLayer()
    for model in ThoughtSpotAdapter().parse(documents).models.values():
        layer.add_model(model)
    with duckdb.connect() as con:
        con.execute("create table raw_orders as select 1 order_id, 2 account_id, 3 tenant, 12 amount")
        con.execute("create table buyers as select 2 id, 3 organization, 'Jane' full_name")
        for metric, dimension in [("report.revenue", "report.buyer"), ("orders.price", "customers.name")]:
            assert con.execute(layer.compile(metrics=[metric], dimensions=[dimension])).fetchall() == [("Jane", 12)]


def test_named_join_alias_resolves_by_id_and_retains_source_target(documents):
    path = documents / "report.model.tml"
    data = yaml.safe_load(path.read_text())
    orders, customers = data["model"]["model_tables"]
    customers.update(alias="buyer_role", id="customer_key")
    orders["joins"][0]["with"] = "customer_key"
    data["model"]["columns"][1]["column_id"] = "buyer_role::name"
    path.write_text(yaml.safe_dump(data))
    graph = ThoughtSpotAdapter().parse(documents)
    rel = graph.models["report"].relationships[0]
    assert (rel.name, rel.related_model) == ("buyer_role", "customers")
    layer = SemanticLayer()
    for model in graph.models.values():
        layer.add_model(model)
    with duckdb.connect() as con:
        con.execute("create table raw_orders as select 1 order_id, 2 buyer_id, 3 tenant, 12 amount")
        con.execute("create table buyers as select 2 id, 3 organization, 'Jane' full_name")
        query = layer.compile(metrics=["report.revenue"], dimensions=["report.buyer"])
        assert con.execute(query).fetchall() == [("Jane", 12)]


def test_display_names_and_quoted_physical_names_survive_model_projection(documents):
    report = documents / "report.model.tml"
    report.write_text(report.read_text().replace("customers", "Customer Directory"))
    orders = documents / "orders.table.tml"
    orders.write_text(
        orders.read_text()
        .replace("customers", "Customer Directory")
        .replace(
            "db_column_name: amount",
            'db_column_name: "unit-price", properties: {column_type: MEASURE, aggregation: SUM}',
        )
    )
    customers = documents / "customers.sql_view.tml"
    customers.write_text(
        customers.read_text().replace("customers", "Customer Directory").replace("customer_name", '"Customer Name"')
    )
    layer = SemanticLayer()
    for model in ThoughtSpotAdapter().parse(documents).models.values():
        layer.add_model(model)
    with duckdb.connect() as con:
        con.execute('create table raw_orders as select 1 order_id, 2 buyer_id, 3 tenant, 12 "unit-price"')
        con.execute("create table buyers as select 2 id, 3 organization, 'Jane' full_name")
        query = layer.compile(metrics=["report.revenue"], dimensions=["report.buyer"])
        assert con.execute(query).fetchall() == [("Jane", 12)]
        assert con.execute(layer.compile(metrics=["orders.price"])).fetchall() == [(12,)]


def test_quoted_target_key_does_not_leak_derived_alias_into_cross_model_join(documents):
    view = documents / "customers.sql_view.tml"
    view.write_text(
        view.read_text()
        .replace("select id,", 'select id as "Buyer ID",')
        .replace("name: id}", 'name: id, sql_output_column: "Buyer ID"}')
    )
    layer = SemanticLayer()
    for model in ThoughtSpotAdapter().parse(documents).models.values():
        layer.add_model(model)
    with duckdb.connect() as con:
        con.execute("create table raw_orders as select 1 order_id, 2 buyer_id, 3 tenant, 12 amount")
        con.execute("create table buyers as select 2 id, 3 organization, 'Jane' full_name")
        query = layer.compile(metrics=["report.revenue"], dimensions=["customers.name"])
        assert con.execute(query).fetchall() == [("Jane", 12)]


def test_no_cardinality_does_not_prove_uniqueness(documents):
    orders = documents / "orders.table.tml"
    orders.write_text(orders.read_text().replace("cardinality: ONE_TO_ONE", ""))
    with capture_import_report() as report:
        graph = ThoughtSpotAdapter().parse(documents)
    model = graph.models["report"]
    assert report.is_blocked
    assert not model.relationships[0].active
    assert not graph.models["orders"].relationships[0].active
    assert model.get_metric("revenue") is None
    assert model.get_metric("buyers") is not None


def test_formula_only_model_does_not_require_an_undeclared_id(tmp_path):
    source = tmp_path / "report.model.tml"
    source.write_text("""
model:
  name: report
  model_tables:
    - {name: orders, alias: o}
  columns:
    - {name: buyers, formula_id: num, properties: {column_type: MEASURE}}
  formulas:
    - {id: num, name: buyers, expr: 'unique count([o::buyer_id])'}
""")
    layer = SemanticLayer()
    layer.add_model(ThoughtSpotAdapter().parse(source).models["report"])
    with duckdb.connect() as con:
        con.execute("create table orders as select 2 buyer_id")
        assert con.execute(layer.compile(metrics=["report.buyers"])).fetchall() == [(1,)]


def test_extra_predicate_between_joined_sources_filters_without_duplicate_join(documents):
    file = documents / "report.model.tml"
    doc = yaml.safe_load(file.read_text())
    doc["model"]["model_tables"][1]["joins"] = [
        {"with": "orders", "type": "INNER", "on": "[orders::price] <= [customers::id]"}
    ]
    file.write_text(yaml.safe_dump(doc))
    model = ThoughtSpotAdapter().parse(documents).models["report"]
    with duckdb.connect() as con:
        con.execute("create table raw_orders(order_id int, buyer_id int, tenant int, amount int)")
        con.execute("insert into raw_orders values (1, 2, 3, 12), (2, 4, 3, 1)")
        con.execute("create table buyers(id int, organization int, full_name varchar)")
        con.execute("insert into buyers values (2, 3, 'Jane'), (4, 3, 'Jack')")
        assert con.execute(f"select order_id from ({model.sql})").fetchall() == [(2,)]


@pytest.mark.parametrize(
    "query",
    [
        "select 1; select 2",
        "select 1 into other",
        "with rows as (delete from buyers returning *) select * from rows",
        "select (",
        "-- comment only",
    ],
)
def test_sql_view_must_contain_one_query(documents, query):
    view = documents / "customers.sql_view.tml"
    data = yaml.safe_load(view.read_text())
    data["sql_view"]["sql_query"] = query
    view.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="single query"):
        ThoughtSpotAdapter().parse(view)


@pytest.mark.parametrize("suffix", [" -- notes", "; -- notes", " /* notes */;"])
def test_sql_view_trailing_comments_do_not_swallow_derived_query(documents, suffix):
    view = documents / "customers.sql_view.tml"
    view.write_text(view.read_text().replace("from buyers;", "from buyers" + suffix))
    model = ThoughtSpotAdapter().parse(documents).models["report"]
    with duckdb.connect() as con:
        con.execute("create table raw_orders as select 1 order_id, 2 buyer_id, 3 tenant, 12 amount")
        con.execute("create table buyers as select 2 id, 3 organization, 'Jane' full_name")
        assert con.execute(f"select order_id from ({model.sql})").fetchall() == [(1,)]


def test_modern_model_roundtrip_preserves_inline_join_and_literals(tmp_path):
    adapter = ThoughtSpotAdapter()
    graph = adapter.parse("tests/fixtures/thoughtspot/sales.model.tml")
    output = tmp_path / "sales.model.tml"
    adapter.export(graph, output)
    model = yaml.safe_load(output.read_text())["model"]
    assert model["model_tables"][0]["joins"][1]["type"] == "INNER"
    model["formulas"][0]["expr"] = "if('[x]' = 'x', [sales::gross_revenue], 0)"
    output.write_text(yaml.safe_dump({"model": model}))
    assert "'[x]' = 'x'" in adapter.parse(output).models["sales_model"].get_metric("net_revenue").sql


def test_flattened_child_measure_cannot_rejoin_all_its_siblings(tmp_path):
    (tmp_path / "orders.table.tml").write_text("""
table:
  name: orders
  columns: [{name: id}]
  joins_with:
    - name: details
      destination: {name: lines}
      cardinality: ONE_TO_MANY
      'on': '[orders::id] = [lines::order_id]'
""")
    (tmp_path / "lines.table.tml").write_text("""
table:
  name: lines
  columns: [{name: order_id}, {name: item}, {name: price}]
""")
    (tmp_path / "report.model.tml").write_text("""
model:
  name: report
  model_tables:
    - name: orders
      joins: [{with: lines, referencing_join: details}]
    - name: lines
  columns:
    - {name: id, column_id: 'orders::id'}
    - {name: item, column_id: 'lines::item'}
    - {name: paid, column_id: 'lines::price', properties: {column_type: MEASURE, aggregation: SUM}}
""")
    adapter = ThoughtSpotAdapter()
    with capture_import_report() as report:
        graph = adapter.parse(tmp_path)
    assert any("already includes the child rows" in note.detail for note in report.notes)
    assert graph.models["orders"].relationships[0].active
    assert graph.models["report"].primary_key is None
    output = tmp_path / "output"
    adapter.export(graph, output)
    layer = SemanticLayer()
    for model in adapter.parse(output).models.values():
        layer.add_model(model)
    with duckdb.connect() as con:
        con.execute("create table orders as select 1 id")
        con.execute("create table lines as select * from (values (1,'Book',10),(1,'Card',2)) t(order_id,item,price)")
        query = layer.compile(metrics=["report.paid"], dimensions=["report.item"])
        assert sorted(con.execute(query).fetchall()) == [("Book", 10), ("Card", 2)]
        with pytest.raises(ValueError, match="No join path"):
            layer.compile(metrics=["report.paid"], dimensions=["lines.item"])


def test_residual_join_filter_cannot_be_lost_by_a_cross_model_query(documents):
    orders = documents / "orders.table.tml"
    orders.write_text(
        orders.read_text()
        .replace("[customers::organization]", "[customers::organization] and [customers::active] = true")
        .replace(
            "db_column_name: amount", "db_column_name: amount, properties: {column_type: MEASURE, aggregation: SUM}"
        )
    )
    customers = documents / "customers.sql_view.tml"
    customers.write_text(customers.read_text().replace("select id,", "select id, active,"))
    layer = SemanticLayer()
    with capture_import_report() as report:
        graph = ThoughtSpotAdapter().parse(documents)
    assert any("beyond the equality keys" in note.detail for note in report.notes)
    for model in graph.models.values():
        layer.add_model(model)
    with duckdb.connect() as con:
        con.execute("create table raw_orders as select 1 order_id, 2 buyer_id, 3 tenant, 12 amount")
        con.execute("""
            create table buyers as select * from (values (2,3,'New',true),(2,3,'Old',false))
            t(id,organization,full_name,active)
        """)
        query = layer.compile(metrics=["report.revenue"], dimensions=["report.buyer"])
        assert con.execute(query).fetchall() == [("New", 12)]
        for metric in ("report.revenue", "orders.price"):
            with pytest.raises(ValueError, match="No join path"):
                layer.compile(metrics=[metric], dimensions=["customers.name"])


def test_named_self_join_requires_distinguishable_target(tmp_path):
    source = tmp_path / "employees.table.tml"
    source.write_text("""
table:
  name: employees
  columns: [{name: id}, {name: manager_id}, {name: full_name}, {name: salary}]
  joins_with:
    - name: reports_to
      destination: {name: employees}
      cardinality: MANY_TO_ONE
      'on': '[employees::manager_id] = [employees::id]'
""")
    (tmp_path / "report.model.tml").write_text("""
model:
  name: report
  model_tables:
    - name: employees
      joins: [{with: manager, referencing_join: reports_to}]
    - {name: employees, alias: manager}
  columns:
    - {name: boss, column_id: 'manager::full_name'}
    - {name: pay, column_id: 'employees::salary', properties: {column_type: MEASURE, aggregation: SUM}}
""")
    with pytest.raises(ValueError, match="ambiguous self-join"):
        ThoughtSpotAdapter().parse(tmp_path)
    source.write_text(source.read_text().replace("employees::id", "employees (hr.employees)::id"))
    layer = SemanticLayer()
    for model in ThoughtSpotAdapter().parse(tmp_path).models.values():
        layer.add_model(model)
    with duckdb.connect() as con:
        con.execute("""
            create table employees as select * from (values (1,2,'Frank',10),(2,2,'Boss',20))
            t(id,manager_id,full_name,salary)
        """)
        query = layer.compile(metrics=["report.pay"], dimensions=["report.boss"])
        assert con.execute(query).fetchall() == [("Boss", 30)]


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("formula_only", [True, False])
def test_outer_branch_keeps_unmatched_orders_and_projects_correct_chained_key(tmp_path, reverse, formula_only):
    data = yaml.safe_load("""
model:
  name: report
  model_tables:
    - name: orders
      joins:
        - {with: buyers, type: LEFT_OUTER, cardinality: MANY_TO_ONE, 'on': '[orders::buyer_id] = [buyers::id]'}
    - name: buyers
      joins:
        - {with: profiles, type: INNER, cardinality: ONE_TO_ONE, 'on': '[buyers::id] = [profiles::id]'}
    - name: profiles
  columns:
    - {name: id, column_id: 'orders::id'}
    - {name: region, column_id: 'profiles::region'}
    - {name: amount, column_id: 'orders::amount', properties: {column_type: MEASURE, aggregation: SUM}}
""")
    if formula_only:
        model = data["model"]
        model["model_tables"][0]["joins"][0]["cardinality"] = "ONE_TO_ONE"
        model["formulas"] = [{"id": "n", "expr": "count(*)"}]
        model["columns"] = [{"name": "rows_counted", "formula_id": "n", "properties": {"column_type": "MEASURE"}}]
    if reverse:
        data["model"]["model_tables"].reverse()
    (tmp_path / "report.model.tml").write_text(yaml.safe_dump(data))
    (tmp_path / "profiles.table.tml").write_text("table: {name: profiles, columns: [{name: id}, {name: region}]}")
    layer = SemanticLayer()
    for model in ThoughtSpotAdapter().parse(tmp_path).models.values():
        layer.add_model(model)
    with duckdb.connect() as con:
        con.execute("create table orders as select * from (values (1,11,12),(2,22,25)) t(id,buyer_id,amount)")
        con.execute("create table buyers as select 11 id")
        con.execute("create table profiles as select * from (values (11,'Europe'),(1,'US')) t(id,region)")
        if formula_only:
            query = layer.compile(metrics=["report.rows_counted"], dimensions=["profiles.region"])
            assert set(con.execute(query).fetchall()) == {("Europe", 1), (None, 1)}
        else:
            for dimension in ("report.region", "profiles.region"):
                query = layer.compile(metrics=["report.amount"], dimensions=[dimension])
                assert set(con.execute(query).fetchall()) == {("Europe", 12), (None, 25)}
