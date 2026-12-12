"""Catalog ownership across DuckDB measure views and the shared definition store."""

import json

from test_catalog_host import execute, literal

FACTS = """
    create table raw(id integer, amount integer);
    insert into raw values (1, 10), (2, 20);
"""
MODELS = """
    model orders from raw (
        primary key(id)
        sum(amount) as revenue
    );
    create semantic view report as select revenue as gross from orders;
"""
STORE = "set yardstick_definition_table = 'memory.main.definitions';"


def test_export_excludes_measure_views_and_attached_catalogs():
    baseline, with_views, with_store = execute(
        f"""
        export semantic catalog;
        create view local_v as select sum(amount) as measure total from raw;
        create temporary view temp_v(total) as select sum(amount) as measure total from raw;
        attach ':memory:' as extra;
        create view extra.main.ext_v as select sum(amount) as measure total from raw;
        export semantic catalog;
        {STORE}
        create view shared_v as select sum(amount) as measure total from raw;
        export semantic catalog;
        """,
        setup=FACTS + MODELS,
    )
    snapshot = baseline[0]["definition"]
    assert json.loads(with_views[0]["definition"]) == json.loads(snapshot)
    assert json.loads(with_store[0]["definition"]) == json.loads(snapshot)
    models, rows = execute(
        "show models; select gross from report;",
        setup=FACTS + f"import semantic catalog {literal(snapshot)};",
    )
    assert {row["name"] for row in models} == {"orders", "report"}
    assert int(rows[0]["gross"]) == 30


def test_definition_table_preserves_models_and_same_name_table_fields():
    models, report, stored, physical, metric = execute(
        """
        show models;
        select gross from report;
        select total from shared_v;
        select amount from raw order by id;
        select semantic_total from raw;
        """,
        setup=FACTS
        + MODELS
        + STORE
        + """
        create view shared_v as select sum(amount) as measure total from raw;
        model raw from raw (
            primary key(id)
            sum(amount) as semantic_total
        );
        """,
    )
    assert {row["name"] for row in models} == {"orders", "report", "shared_v", "raw"}
    assert int(report[0]["gross"]) == 30
    assert int(stored[0]["total"]) == 30
    assert physical == [{"amount": 10}, {"amount": 20}]
    assert int(metric[0]["semantic_total"]) == 30


def test_prepared_export_reads_transaction_with_definition_table_enabled():
    results = execute(
        """
        prepare read_catalog as export semantic catalog;
        execute read_catalog;
        begin;
        create metric orders.n as count(*);
        execute read_catalog;
        rollback;
        execute read_catalog;
        """,
        setup=FACTS + MODELS + STORE,
    )
    snapshots = [json.loads(rows[0]["definition"]) for rows in results if rows and "definition" in rows[0]]
    before, pending, restored = snapshots
    assert before == restored
    assert before != pending
    orders = next(model for model in pending["models"] if model["name"] == "orders")
    assert {metric["name"] for metric in orders["metrics"]} == {"revenue", "n"}
