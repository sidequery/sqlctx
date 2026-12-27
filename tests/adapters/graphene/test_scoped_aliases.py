from sqlctx.adapters.graphene import GrapheneAdapter


def test_alias_and_scoped_alias_both_collide(tmp_path):
    source = tmp_path / "flights.gsql"
    source.write_text("""
table flights (
  id BIGINT
  origin_code VARCHAR
  join one airports as origin on origin_code = origin.code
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
    assert target.get_dimension("city") is not None
    assert target.primary_key == relationship.primary_key == "code"
    for reserved in ("origin", "flights__origin"):
        assert graph.models[reserved].get_dimension("unrelated") is not None
