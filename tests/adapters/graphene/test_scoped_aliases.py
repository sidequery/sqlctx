from sqlctx import SemanticLayer, load_from_directory
from sqlctx.adapters.graphene import GrapheneAdapter
from tests.utils import df_rows


def test_alias_and_scoped_alias_both_collide(tmp_path):
    source = tmp_path / "flights.gsql"
    source.write_text("""
table flights (
  id BIGINT
  origin_code VARCHAR
  join one airports as origin on origin_code = origin.code
  origin_city: origin.city
)
table airports (
  code VARCHAR
  city VARCHAR
)
table origin (
  unrelated VARCHAR
)
table flights__origin (
  unrelated VARCHAR
)
""")
    graph = GrapheneAdapter().parse(source)
    relationship = graph.models["flights"].relationships[0]
    target = graph.models[relationship.related_model]
    assert target.table == "airports"
    assert graph.models["flights"].get_dimension("origin_city").sql == f"{target.name}.city"
    assert target.get_dimension("city") is not None
    assert target.primary_key == relationship.primary_key == "code"
    for reserved in ("origin", "flights__origin"):
        assert graph.models[reserved].get_dimension("unrelated") is not None


def test_scoped_aliases_bind_fields_to_their_own_join(tmp_path):
    (tmp_path / "roles.gsql").write_text("""
table orders (
  id BIGINT
  buyer_id BIGINT
  amount BIGINT
  join one customers as buyer on buyer_id = buyer.id
  buyer_name: buyer.name
  paid: sum(case when buyer.name = 'Alice' then amount else 0 end)
  total: sum(amount)
)
table refunds (
  id BIGINT
  buyer_id BIGINT
  amount BIGINT
  join one stores as buyer on buyer_id = buyer.id
  buyer_name: concat('buyer.name:', buyer.name)
  paid: sum(buyer.rate * amount)
)
table customers (
  id BIGINT
  name VARCHAR
)
table stores (
  id BIGINT
  name VARCHAR
  rate BIGINT
)
""")
    with SemanticLayer(connection="duckdb:///:memory:", auto_register=False) as layer:
        layer.adapter.execute("create table orders as select * from (values (1,2,7),(2,3,9)) t(id,buyer_id,amount)")
        layer.adapter.execute("create table refunds as select 1 id, 2 buyer_id, 3 amount")
        layer.adapter.execute("create table customers as select * from (values (2,'Alice'),(3,'Bob')) t(id,name)")
        layer.adapter.execute("create table stores as select 2 id, 'Shop' as name, 4 rate")
        load_from_directory(layer, tmp_path)
        assert df_rows(
            layer.query(dimensions=["orders.buyer_name"], metrics=["orders.paid"], order_by=["orders.buyer_name"])
        ) == [("Alice", 7), ("Bob", 0)]
        assert df_rows(layer.query(metrics=["orders.total"], filters=["orders.buyer_name = 'Alice'"])) == [(7,)]
        assert df_rows(layer.query(dimensions=["refunds.buyer_name"])) == [("buyer.name:Shop",)]
        assert df_rows(layer.query(metrics=["refunds.paid"])) == [(12,)]
