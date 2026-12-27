import duckdb
import pytest
import yaml

from sqlctx import SemanticLayer
from sqlctx.adapters.snowflake import SnowflakeAdapter


def test_segment_rebinds_logical_fact_only_once(tmp_path):
    source = tmp_path / "orders.yml"
    source.write_text("""
name: sales
tables:
  - name: orders
    base_table: {table: orders}
    dimensions:
      - {name: id, expr: id}
    facts:
      - {name: amount, expr: amount / 100}
    filters:
      - {name: large, expr: amount > 10}
""")
    adapter = SnowflakeAdapter()
    graph = adapter.parse(source)
    exported = tmp_path / "export.yml"
    adapter.export(graph, exported)
    assert yaml.safe_load(exported.read_text())["tables"][0]["filters"][0]["expr"] == "amount > 10"
    with duckdb.connect() as db:
        db.execute("create table orders as select * from (values (1,500), (2,1500)) t(id,amount)")
        for version in (graph, adapter.parse(exported)):
            with SemanticLayer(auto_register=False) as layer:
                layer.graph = version
                sql = layer.compile(dimensions=["orders.id"], segments=["orders.large"])
                assert db.execute(sql).fetchall() == [(2,)]
                # A semantic metric filter still applies to the total, not individual rows.
                total = layer.compile(metrics=["orders.amount"], filters=["orders.amount > 18"])
                assert db.execute(total).fetchone() == (20,)

    # A changed fact cannot safely bind an old reference to the same physical column.
    model = graph.models["orders"]
    model.get_metric("amount").sql = "amount / 1000"
    with pytest.raises(ValueError, match="would rebind"):
        adapter.export(graph, exported)
    model.segments[0].sql = "{model}.id = 1"
    adapter.export(graph, exported)
    assert adapter.parse(exported).models["orders"].segments[0].sql == "{model}.id = 1"


@pytest.mark.parametrize("section", ["facts", "metrics"])
def test_snapshot_requires_one_local_dimension(tmp_path, section):
    source = tmp_path / "balances.yml"
    snapshot = {"table": "balances", "dimension": "as_of"}
    metric = {
        "name": "ending",
        "expr": "amount" if section == "facts" else "SUM(amount)",
        "non_additive_dimensions": [snapshot],
    }
    table = {
        "name": "balances",
        "base_table": {"table": "balances"},
        "time_dimensions": [{"name": "as_of", "expr": "as_of", "data_type": "date"}],
        section: [metric],
    }
    document = {"name": "finance", "tables": [table]}
    source.write_text(yaml.safe_dump(document))
    adapter = SnowflakeAdapter()
    graph = adapter.parse(source)
    output = tmp_path / "export.yml"
    adapter.export(graph, output)
    with duckdb.connect() as db:
        db.execute(
            "create table balances as select * from (values (date '2025-01-01',10), (date '2025-01-02',20)) t(as_of,amount)"
        )
        for version in (graph, adapter.parse(output)):
            with SemanticLayer(auto_register=False) as layer:
                layer.graph = version
                assert db.execute(layer.compile(metrics=["balances.ending"])).fetchone() == (20,)

    for declarations, error in [
        ([{"table": "calendar", "dimension": "as_of"}], "owning table"),
        ([snapshot, {"dimension": "other"}], "exactly one dimension"),
    ]:
        metric["non_additive_dimensions"] = declarations
        source.write_text(yaml.safe_dump(document))
        with pytest.raises(ValueError, match=error):
            adapter.parse(source)
