import duckdb
import yaml

from sqlctx import Metric, Model
from sqlctx.adapters.bsl import BSLAdapter
from sqlctx.core.semantic_graph import SemanticGraph


def test_compound_negation_in_aggregate_and_filter(tmp_path):
    source = tmp_path / "orders.yml"
    source.write_text("""
orders:
  table: orders
  filter: (-(_.sales - _.cost)).between(-8, -6)
  measures:
    loss: -(_.sales.sum() - _.cost.sum())
""")
    model = BSLAdapter().parse(source).models["orders"]
    with duckdb.connect() as db:
        db.execute("create table orders as select 10 as sales, 3 as cost")
        assert db.execute(f"select {model.get_metric('loss').sql} from ({model.sql})").fetchone() == (-7,)


def test_quoted_cast_aggregate_roundtrip(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            metrics=[
                Metric(name="total", agg="sum", sql='CAST("order amount" AS DOUBLE)'),
            ],
        )
    )
    adapter = BSLAdapter()
    output = tmp_path / "orders.yml"
    adapter.export(graph, output)
    total = adapter.parse(output).models["orders"].get_metric("total")
    assert total.agg == "sum"
    with duckdb.connect() as db:
        assert db.execute(f"""select {total.to_sql()} from (values ('3'), ('4')) t("order amount")""").fetchone() == (
            7,
        )


def test_cleared_model_filter_is_not_restored(tmp_path):
    source = tmp_path / "orders.yml"
    source.write_text("orders:\n  table: orders\n  filter: _.sales > 0\n")
    adapter = BSLAdapter()
    graph = adapter.parse(source)
    assert graph.models["orders"].sql
    graph.models["orders"].sql = None
    output = tmp_path / "edited.yml"
    adapter.export(graph, output)
    assert "filter" not in yaml.safe_load(output.read_text())["orders"]
    assert adapter.parse(output).models["orders"].sql is None
