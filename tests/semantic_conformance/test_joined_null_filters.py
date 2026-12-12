"""A null-accepting filter must keep unmatched source rows."""

import pytest

from sqlctx import Dimension, Metric, Model, Relationship, SemanticLayer


@pytest.mark.parametrize("engine", ["python", "rust"])
@pytest.mark.parametrize(
    ("join", "predicate"),
    [
        (None, "facts.amount is null"),
        (None, "facts.amount is null or facts.amount < 0"),
        (None, "coalesce(facts.amount, 0) = 0"),
        (None, "facts.amount is null or items.value = 20"),
        ("left", "facts.amount < 0"),
        ("right", "items.value = 10"),
        ("full", "facts.amount < 0"),
    ],
)
def test_joined_row_filters(engine, join, predicate):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    layer = SemanticLayer(engine=engine, fallback=False, auto_register=False)
    layer.add_model(
        Model(
            name="facts",
            table="raw_facts",
            primary_key="id",
            dimensions=[Dimension(name="amount", type="numeric")],
        )
    )
    layer.add_model(
        Model(
            name="items",
            table="raw_items",
            primary_key="id",
            dimensions=[Dimension(name="value", type="numeric")],
            relationships=[
                Relationship(
                    name="facts",
                    type="many_to_one",
                    foreign_key="fact_id",
                    metadata={"bsl_how": join} if join else {},
                )
            ],
            metrics=[Metric(name="total", agg="sum", sql="value")],
        )
    )
    try:
        layer.adapter.execute("""
            create table raw_facts(id int, amount int);
            insert into raw_facts values (1, -4), (2, null), (3, 1);
            create table raw_items(id int, fact_id int, value int);
            insert into raw_items values (7, null, 5), (8, 2, 10), (9, 1, 20);
        """)
        sql = layer.compile(metrics=["items.total"], dimensions=["facts.amount"], filters=[predicate])
        expected = layer.adapter.execute(f"""
            select facts.amount, sum(items.value)
            from raw_items items {join or "left"} join raw_facts facts on facts.id = items.fact_id
            where {predicate}
            group by facts.amount order by 1 nulls last
        """).fetchall()
        assert layer.adapter.execute(f"select * from ({sql}\n) order by 1 nulls last").fetchall() == expected
    finally:
        layer.adapter.close()
