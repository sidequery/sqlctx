"""Tableau interoperability cases from Apache Ossie converters, exercised as queries."""

import zipfile

import duckdb
import pytest

from sqlctx.adapters.tableau import TableauAdapter
from sqlctx.fidelity import capture_import_report
from tests.engine_helpers import compile_graph


def _parse(tmp_path, xml):
    path = tmp_path / "model.tds"
    path.write_text(xml)
    return TableauAdapter().parse(path)


def test_logical_table_grains_counts_and_compound_key(tmp_path):
    fields = [
        ("lines", "tenant", "line_tenant"),
        ("lines", "order_id", "order_id"),
        ("lines", "category", "category"),
        ("orders", "tenant", "tenant"),
        ("orders", "id", "id"),
        ("orders", "total", "total"),
    ]
    records = "".join(
        f"""<metadata-record class="column"><parent-name>[{table}]</parent-name>
            <local-name>[{local}]</local-name><remote-alias>{remote}</remote-alias></metadata-record>"""
        for table, remote, local in fields
    )
    graph = _parse(
        tmp_path,
        f"""<datasource formatted-name="federated.demo">
          <connection>
            <relation type="collection">
              <relation name="lines" type="table" table="[lines]"/>
              <relation name="orders" type="table" table="[orders]"/>
            </relation>
            <metadata-records>{records}</metadata-records>
          </connection>
          <column name="[total]" role="measure" aggregation="sum"/>
          <column name="[mixed]" role="measure" datatype="real">
            <calculation formula="SUM([total]) / COUNTD([category])"/>
          </column>
          <column name="[__tableau_internal_object_id__].[a]" datatype="table" role="measure"/>
          <column name="[__tableau_internal_object_id__].[b]" datatype="table" role="measure"/>
          <object-graph>
            <objects><object id="a" caption="lines"/><object id="b" caption="orders"/></objects>
            <relationships><relationship>
              <first-end-point object-id="a"/><second-end-point object-id="b" unique-key="true"/>
              <expression op="AND">
                <expression op="="><expression op="[line_tenant]"/><expression op="[tenant]"/></expression>
                <expression op="="><expression op="[id]"/><expression op="[order_id]"/></expression>
              </expression>
            </relationship></relationships>
          </object-graph>
        </datasource>""",
    )
    root = graph.models["federated_demo"]
    assert root.metadata["tableau_source_name"] == "federated.demo"
    mixed = root.get_metric("mixed")
    assert mixed.sql == "NULL"
    assert not mixed.public
    assert mixed.metadata["tableau_formula"] == "SUM([total]) / COUNTD([category])"
    rel = root.relationships[0]
    assert rel.foreign_key_columns == ["line_tenant", "order_id"]
    assert rel.primary_key_columns == ["tenant", "id"]
    assert graph.models[rel.name].primary_key_columns == ["tenant", "id"]
    with duckdb.connect() as db:
        db.execute("create table lines(tenant int, order_id int, category varchar)")
        db.execute("insert into lines values (1,1,'a'), (1,1,'a'), (2,1,'b')")
        db.execute("create table orders(tenant int, id int, total int)")
        db.execute("insert into orders values (1,1,100), (2,1,200)")
        for metric, expected in [("total", 300), ("lines_Count", 3), ("orders_Count", 2)]:
            sql = compile_graph(graph, metrics=[f"federated_demo.{metric}"], dimensions=[])
            assert db.execute(sql).fetchall() == [(expected,)]
        sql = compile_graph(graph, metrics=["federated_demo.total"], dimensions=["federated_demo.category"])
        assert sorted(db.execute(sql).fetchall()) == [("a", 100), ("b", 200)]


@pytest.mark.parametrize(
    "first,second,cardinality",
    [("true", "true", "one_to_one"), ("true", "false", "one_to_many"), ("false", "false", "many_to_many")],
)
def test_logical_join_direction_and_duplicate_rows(tmp_path, first, second, cardinality):
    graph = _parse(
        tmp_path,
        f"""<datasource name="orders">
      <connection>
        <relation type="collection">
          <relation name="sales" type="table" table="[sales]"/>
          <relation name="buyers" type="table" table="[buyers]"/>
        </relation>
        <cols>
          <map key="[buyer_id]" value="[sales].[buyer]"/>
          <map key="[total]" value="[sales].[amount]"/>
          <map key="[id]" value="[buyers].[id]"/>
          <map key="[region]" value="[buyers].[region]"/>
        </cols>
      </connection>
      <column name="[total]" role="measure" datatype="real"/>
      <object-graph>
        <objects><object id="a" caption="sales"/><object id="b" caption="buyers"/></objects>
        <relationships><relationship>
          <first-end-point object-id="a" unique-key="{first}"/>
          <second-end-point object-id="b" unique-key="{second}"/>
          <expression op="="><expression op="[buyer_id]"/><expression op="[id]"/></expression>
        </relationship></relationships>
      </object-graph>
    </datasource>""",
    )
    assert graph.models["orders"].relationships[0].type == cardinality
    with duckdb.connect() as db:
        db.execute("create table sales as select 1 buyer, 10 amount union all select 2,20")
        db.execute("create table buyers as select 1 id, 'east' region union all select 2,'west'")
        if second == "false":
            db.execute("insert into buyers values (2,'west')")
        sql = compile_graph(graph, metrics=["orders.total"], dimensions=["orders_buyers.region"])
        assert sorted(db.execute(sql).fetchall()) == [("east", 10), ("west", 20)]


@pytest.mark.parametrize(
    "all_rows,expected", [("true", [(1, 2, None), (1, 2, None), (None, 4, 3)]), ("false", [(1, 2, None), (None, 4, 3)])]
)
def test_union_by_name(tmp_path, all_rows, expected):
    graph = _parse(
        tmp_path,
        f"""<datasource name="events"><connection>
        <relation type="union" all="{all_rows}">
          <relation type="table" table="[a]"><columns><column name="x"/><column name="y"/></columns></relation>
          <relation type="table" table="[b]"><columns><column name="y"/><column name="x"/></columns></relation>
          <relation type="table" table="[c]"><columns><column name="z"/><column name="y"/></columns></relation>
        </relation></connection></datasource>""",
    )
    with duckdb.connect() as db:
        db.execute("create table a as select 1 x, 2 y")
        db.execute("create table b as select 2 y, 1 x")
        db.execute("create table c as select 3 z, 4 y")
        assert db.execute(graph.models["events"].sql + " order by x").fetchall() == expected


def test_all_package_members_share_the_size_budget(tmp_path, monkeypatch):
    xml = '<datasource name="sales"><connection><relation type="table" table="[{}]"/></connection></datasource>'
    path = tmp_path / "sales.tdsx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("b.tds", xml.format("second"))
        archive.writestr("a.tds", xml.format("first"))
    with capture_import_report() as report:
        graph = TableauAdapter().parse(path)
    assert {name: model.table for name, model in graph.models.items()} == {"sales": "first", "sales_2": "second"}
    assert [n.construct for n in report.notes] == ["tableau.duplicate_datasource"]
    monkeypatch.setattr("sqlctx.adapters.tableau._MAX_PACKAGE_XML_BYTES", len(xml) + 10)
    with pytest.raises(ValueError, match="expanded size"):
        TableauAdapter().parse(path)


@pytest.mark.parametrize(
    "xml,reason",
    [
        ('<!DOCTYPE datasource><datasource name="foo"/>', "DOCTYPE"),
        ('<datasource name="foo"><filter/></datasource>', "filters"),
        ('<datasource name="foo"><connection><filters><filter/></filters></connection></datasource>', "filters"),
        ('<datasource name="foo"><connection/><connection/></datasource>', "multiple independent"),
        (
            '<datasource name="foo"><connection><relation type="union">'
            '<relation type="table" table="[sales_*]"/></relation></connection></datasource>',
            "wildcard",
        ),
        ('<datasource name="foo"><connection><one-time-sql/></connection></datasource>', "initial SQL"),
        ('<datasource name="foo"><connection one-time-sql="set role x"/></datasource>', "initial SQL"),
        (
            '<datasource name="foo"><connection><relation type="table"/><relation type="text"/></connection></datasource>',
            "multiple independent",
        ),
    ],
)
def test_rejects_unrepresentable_source_contracts(tmp_path, xml, reason):
    with pytest.raises(ValueError, match=reason):
        _parse(tmp_path, xml)


def test_workbook_fidelity(tmp_path):
    with capture_import_report() as report:
        _parse(
            tmp_path,
            """<workbook><datasources><datasource name="sales"/>
            <datasource name="users"><connection><relation type="table" table="[users]"/></connection>
            <column name="[me]" role="dimension"><calculation formula="USERNAME()"/></column>
            </datasource></datasources>
            <worksheets><worksheet name="sheet"><datasources>
            <datasource name="sales"/><datasource name="users"/>
            </datasources></worksheet></worksheets></workbook>""",
        )
    assert report.is_blocked
    assert {n.construct for n in report.notes} >= {"tableau.blend", "tableau.no_tables", "tableau.identity"}


def test_logical_calculation_grain_and_qualified_references(tmp_path):
    graph = _parse(
        tmp_path,
        """<datasource name="sales">
          <connection>
            <relation type="collection">
              <relation name="items" type="table" table="[items]"/>
              <relation name="labels" type="table" table="[labels]"/>
            </relation>
            <cols>
              <map key="[id]" value="[items].[id]"/>
              <map key="[amount]" value="[items].[amount]"/>
              <map key="[units]" value="[items].[units]"/>
              <map key="[label_id]" value="[labels].[id]"/>
              <map key="[region]" value="[labels].[region]"/>
            </cols>
          </connection>
          <column name="[amount]" role="measure" datatype="real"/>
          <column name="[units]" role="measure" datatype="integer"/>
          <column name="[gross]" role="measure" datatype="real">
            <calculation formula="[amount] * [units]"/>
          </column>
          <column name="[ratio]" role="measure" datatype="real">
            <calculation formula="SUM([amount]) / SUM([units])"/>
          </column>
          <column name="[twice_avg]" role="measure" datatype="real">
            <calculation formula="[avg_sales] * 2"/>
          </column>
          <column name="[passthrough]" role="measure" datatype="real" aggregation="User">
            <calculation formula="[avg_sales] * 2"/>
          </column>
          <column name="[avg_sales]" role="measure" datatype="real">
            <calculation formula="AVG([amount])"/>
          </column>
          <column name="[adjusted]" role="measure" datatype="real">
            <calculation formula="SUM([amount] * [units]) - MIN([units])"/>
          </column>
          <column name="[invalid]" role="measure" datatype="real">
            <calculation formula="[items].[id] + [labels].[id]"/>
          </column>
          <column name="[__tableau_internal_object_id__].[b]" role="measure" hidden="true"/>
          <object-graph>
            <objects>
              <object id="a" caption="items"/>
              <object id="b" caption="Renamed"><properties><relation name="labels" type="table"/></properties></object>
            </objects>
            <relationships><relationship>
              <first-end-point object-id="a"/><second-end-point object-id="b"/>
              <expression op="="><expression op="[items].[id]"/><expression op="[labels].[id]"/></expression>
            </relationship></relationships>
          </object-graph>
        </datasource>""",
    )
    root = graph.models["sales"]
    assert not root.get_metric("labels_Count").public
    assert root.get_metric("invalid").visibility == "private"
    assert root.get_metric("invalid").sql == "NULL"
    with duckdb.connect() as db:
        db.execute("create table items as select 1 id, 10 amount, 2 units union all select 2,20,3")
        db.execute(
            "create table labels as select 1 id, 'east' region union all select 1,'east' union all select 2,'east'"
        )
        for metric, expected in [("gross", 80), ("ratio", 6), ("adjusted", 78), ("twice_avg", 30), ("passthrough", 30)]:
            sql = compile_graph(graph, metrics=[f"sales.{metric}"], dimensions=["sales_labels.region"])
            assert db.execute(sql).fetchall() == [("east", expected)]


def test_single_table_aliases_in_calculated_fields(tmp_path):
    graph = _parse(
        tmp_path,
        """<datasource name="sales"><connection>
          <relation type="table" table="[items]"/>
          <cols><map key="[Unit Price]" value="[items].[amount]"/></cols>
        </connection>
        <column name="[discounted]" role="measure" datatype="real">
          <calculation formula="[Unit Price] * 0.5"/>
        </column>
        <column name="[avg_sales]" role="measure" datatype="real">
          <calculation formula="AVG([Unit Price])"/>
        </column>
        <column name="[twice_avg]" role="measure" datatype="real">
          <calculation formula="[avg_sales] * 2"/>
        </column>
        <column name="[passthrough]" role="measure" datatype="real" aggregation="User">
          <calculation formula="[avg_sales] * 2"/>
        </column>
        </datasource>""",
    )
    with duckdb.connect() as db:
        db.execute("create table items as select 10 amount union all select 20")
        sql = compile_graph(graph, metrics=["sales.discounted", "sales.twice_avg", "sales.passthrough"], dimensions=[])
        assert db.execute(sql).fetchall() == [(15, 30, 30)]


@pytest.mark.parametrize("source", ["jan.csv", "order"])
def test_bracketed_table_is_one_identifier(tmp_path, source):
    graph = _parse(
        tmp_path,
        f"""<datasource name="sales"><connection><relation type="table" table="[{source}]"/></connection>
        <column name="[amount]" role="measure" datatype="real"/></datasource>""",
    )
    with duckdb.connect() as db:
        db.execute(f'create table "{source}" as select 10 amount')
        sql = compile_graph(graph, metrics=["sales.amount"], dimensions=[])
        assert db.execute(sql).fetchall() == [(10,)]


def test_custom_sql_ignores_quoted_parameter_text(tmp_path):
    with capture_import_report() as report:
        graph = _parse(
            tmp_path,
            """<datasource name="sales"><connection><relation type="text"><![CDATA[
              select '<[Parameters].[x]>' as label /* <[Parameters].[other]> */
            ]]></relation></connection>
            <column name="[label]" role="dimension" datatype="string"/></datasource>""",
        )
    assert report.is_ready
    with duckdb.connect() as db:
        sql = compile_graph(graph, metrics=[], dimensions=["sales.label"])
        assert db.execute(sql).fetchall() == [("<[Parameters].[x]>",)]


def test_qualified_aliases_and_calculation_dependencies(tmp_path):
    with capture_import_report() as report:
        graph = _parse(
            tmp_path,
            """<datasource name="sales"><connection>
              <relation type="table" name="items" table="[items]"/>
              <cols><map key="[Price]" value="[items].[amount]"/></cols>
            </connection>
            <column name="[discounted]" role="measure" datatype="real">
              <calculation formula="[gross] * 0.5"/>
            </column>
            <column name="[gross]" role="measure" datatype="real">
              <calculation formula="[items].[Price] * [items].[units] // line total"/>
            </column>
            <column name="[units]" role="measure" datatype="integer"/>
            <column name="[parameter]" role="measure" datatype="real">
              <calculation formula="[Parameters].[amount] * [units]"/>
            </column>
            <column name="[other]" role="measure" datatype="real">
              <calculation formula="[other].[amount] * [units]"/>
            </column>
            <column name="[cycle]" role="measure" datatype="real">
              <calculation formula="[cycle] + 1"/>
            </column>
            </datasource>""",
        )
    assert report.is_blocked
    for name in ("parameter", "other", "cycle"):
        metric = graph.models["sales"].get_metric(name)
        assert not metric.public and metric.sql == "NULL"
    with duckdb.connect() as db:
        db.execute("create table items as select 10 amount, 2 units union all select 20,3 union all select 40,2")
        sql = compile_graph(graph, metrics=["sales.discounted"], dimensions=[])
        assert db.execute(sql).fetchall() == [(80,)]


def test_scalar_extrema_preserve_nulls_and_aggregate_after_comparison(tmp_path):
    graph = _parse(
        tmp_path,
        """<datasource name="sales"><connection><relation type="table" table="[items]"/></connection>
        <column name="[capped]" role="measure" datatype="real" aggregation="sum">
          <calculation formula="MIN([amount], [units])"/>
        </column>
        <column name="[floor_value]" role="measure" datatype="real">
          <calculation formula="MAX([amount], 0)"/>
        </column>
        <column name="[nested]" role="measure" datatype="real">
          <calculation formula="MIN(MAX([amount], 0), 15)"/>
        </column>
        </datasource>""",
    )
    with duckdb.connect() as db:
        db.execute("create table items as select 10 amount, 2 units union all select 20,3 union all select NULL,4")
        sql = compile_graph(graph, metrics=["sales.capped", "sales.floor_value", "sales.nested"], dimensions=[])
        assert db.execute(sql).fetchall() == [(5, 30, 25)]


def test_one_to_one_does_not_require_matching_rows(tmp_path):
    graph = _parse(
        tmp_path,
        """<datasource name="sales"><connection>
          <relation type="collection">
            <relation name="items" type="table" table="[items]"/>
            <relation name="labels" type="table" table="[labels]"/>
          </relation>
          <cols>
            <map key="[id]" value="[items].[id]"/>
            <map key="[amount]" value="[items].[amount]"/>
            <map key="[label_id]" value="[labels].[id]"/>
            <map key="[cost]" value="[labels].[cost]"/>
          </cols>
        </connection>
        <column name="[amount]" role="measure" datatype="real"/>
        <column name="[cost]" role="measure" datatype="real"/>
        <column name="[__tableau_internal_object_id__].[a]" role="measure"/>
        <column name="[__tableau_internal_object_id__].[b]" role="measure"/>
        <object-graph>
          <objects><object id="a" caption="items"/><object id="b" caption="labels"/></objects>
          <relationships><relationship>
            <first-end-point object-id="a" unique-key="true"/><second-end-point object-id="b" unique-key="true"/>
            <expression op="="><expression op="[id]"/><expression op="[label_id]"/></expression>
          </relationship></relationships>
        </object-graph></datasource>""",
    )
    with duckdb.connect() as db:
        db.execute("create table items as select 1 id, 10 amount union all select 2,20")
        db.execute("create table labels as select 1 id, 10 as cost union all select 3,35")
        metrics = ["sales.amount", "sales.cost", "sales.items_Count", "sales.labels_Count"]
        sql = compile_graph(graph, metrics=metrics, dimensions=[])
        assert db.execute(sql).fetchall() == [(30, 45, 2, 2)]


def test_workbook_parameter_datasource_is_not_a_blend(tmp_path):
    with capture_import_report() as report:
        graph = _parse(
            tmp_path,
            """<workbook><datasources>
              <datasource name="sales"><connection><relation type="table" table="[sales]"/></connection></datasource>
              <datasource name="params" formatted-name="Parameters"/>
            </datasources>
            <worksheets><worksheet><datasources><datasource name="sales"/><datasource name="params"/>
            </datasources></worksheet></worksheets></workbook>""",
        )
    assert list(graph.models) == ["sales"]
    assert report.is_ready


def test_physical_join_rejects_unsupported_predicate(tmp_path):
    with pytest.raises(ValueError, match="join predicate"):
        _parse(
            tmp_path,
            """<datasource name="sales"><connection>
              <relation type="join" join="inner">
                <clause><expression op="&gt;"><expression op="[a].[x]"/><expression op="[b].[y]"/></expression></clause>
                <relation type="table" table="[a]"/><relation type="table" table="[b]"/>
              </relation>
            </connection></datasource>""",
        )


def test_physical_join_projects_distinct_columns_with_the_same_remote_name(tmp_path):
    graph = _parse(
        tmp_path,
        """<datasource name="sales"><connection>
          <relation type="join" join="inner">
            <clause><expression op="="><expression op="[s].[buyer]"/><expression op="[b].[id]"/></expression></clause>
            <relation type="table" name="s" table="[sales]"/><relation type="table" name="b" table="[buyers]"/>
          </relation>
          <cols>
            <map key="[amount]" value="[s].[amount]"/>
            <map key="[credit]" value="[b].[amount]"/>
          </cols>
        </connection>
        <column name="[amount]" role="measure" datatype="real"/>
        <column name="[credit]" role="measure" datatype="real"/>
        </datasource>""",
    )
    with duckdb.connect() as db:
        db.execute("create table sales as select 1 buyer, 20 amount")
        db.execute("create table buyers as select 1 id, 5 amount")
        sql = compile_graph(graph, metrics=["sales.amount", "sales.credit"], dimensions=[])
        assert db.execute(sql).fetchall() == [(20, 5)]


def test_nested_right_join_preserves_outer_rows(tmp_path):
    graph = _parse(
        tmp_path,
        """<datasource name="sales"><connection>
          <relation type="join" join="left">
            <clause><expression op="="><expression op="[s].[buyer]"/><expression op="[b].[id]"/></expression></clause>
            <relation type="table" name="s" table="[sales]"/>
            <relation type="join" join="inner">
              <clause><expression op="="><expression op="[b].[id]"/><expression op="[a].[buyer]"/></expression></clause>
              <relation type="table" name="b" table="[buyers]"/>
              <relation type="table" name="a" table="[addresses]"/>
            </relation>
          </relation>
        </connection>
        <column name="[amount]" role="measure" datatype="real"/>
        </datasource>""",
    )
    with duckdb.connect() as db:
        db.execute("create table sales as select 1 buyer, 20 amount union all select 2, 5")
        db.execute("create table buyers as select 1 id union all select 2")
        db.execute("create table addresses as select 1 buyer")
        sql = compile_graph(graph, metrics=["sales.amount"], dimensions=[])
        assert db.execute(sql).fetchall() == [(25,)]


def test_union_resolves_named_warehouse_and_quoted_tables(tmp_path):
    graph = _parse(
        tmp_path,
        """<datasource name="sales"><connection>
          <named-connections><named-connection name="sf"><connection class="snowflake" dbname="warehouse"/>
          </named-connection></named-connections>
          <relation type="union">
            <relation type="table" table="[main].[sales data]" connection="sf"><columns><column name="amount"/></columns></relation>
            <relation type="text">select 2 amount<columns><column name="amount"/></columns></relation>
          </relation>
        </connection>
        <column name="[amount]" role="measure" datatype="real"/>
        </datasource>""",
    )
    with duckdb.connect() as db:
        db.execute("attach ':memory:' as warehouse")
        db.execute('create table warehouse.main."sales data" as select 1 amount')
        sql = compile_graph(graph, metrics=["sales.amount"], dimensions=[])
        assert db.execute(sql).fetchall() == [(3,)]
