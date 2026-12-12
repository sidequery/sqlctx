"""Persist model policies, never a caller's attributes or rendered predicates."""

import copy
import json
import os

import pytest
from test_catalog_host import execute, literal
from test_semantic_input_host import QUERY, SOURCE, call

MODEL = """
models:
  - name: sales
    table: facts
    primary_key: id
    dimensions:
      - {name: region, type: categorical}
      - {name: status, type: categorical}
      - {name: tenant, type: categorical, public: false}
    metrics:
      - {name: revenue, agg: sum, sql: amount}
      - {name: cost, agg: sum, sql: expense, public: false}
    security:
      access: user.allowed
      row_filters: ["tenant = {{ user.tenant }}"]
    invariant_filters: ["active"]
"""
FACTS = """
create table facts(id int, region varchar, status varchar, tenant varchar, amount double, expense double, active bool);
insert into facts values
    (1, 'west', 'paid', 'alice', 100, 10, true),
    (2, 'west', 'paid', 'bob', 60, 6, true),
    (3, 'east', 'paid', 'alice', 25, 2, false);
"""
ALICE = """set sqlctx_user_attributes = '{"tenant":"alice","allowed":true}';"""
BOB = """set sqlctx_user_attributes = '{"tenant":"bob","allowed":true}';"""
ENFORCE = "set sqlctx_enforce_visibility = true;"


def setup(model=MODEL):
    return FACTS + f"select * from sqlctx_load({literal(model)});"


def test_sessions_do_not_share_attributes_or_compiled_results():
    duckdb = pytest.importorskip("duckdb")
    with duckdb.connect(config={"allow_unsigned_extensions": "true", "threads": "2"}) as first:
        first.execute(f"load {literal(os.environ['SQLCTX_DUCKDB_EXTENSION'])}")
        first.execute(setup() + ALICE + ENFORCE)
        with first.cursor() as second:
            query = "select revenue from sales"
            assert first.execute(query).fetchall() == [(100,)]
            with pytest.raises(duckdb.Error, match="user_attributes"):
                second.execute(query)
            second.execute(BOB)
            assert second.execute(query).fetchall() == [(60,)]
            assert second.execute("select cost from sales").fetchall() == [(6,)]
            with pytest.raises(duckdb.Error, match="not public"):
                first.execute("select cost from sales")
            assert first.execute(query).fetchall() == [(100,)]


def test_policy_rebind_and_reopen(tmp_path):
    database = tmp_path / "policy.duckdb"
    results = execute(
        f"""
        {ALICE}
        prepare report as select revenue from sales;
        execute report;
        {BOB}
        execute report;
        {ALICE}
        execute report;
        export semantic catalog;
        """,
        setup=setup(),
        database=database,
    )
    assert [rows[0]["revenue"] for rows in results if rows and "revenue" in rows[0]] == [100, 60, 100]
    payload = next(iter(results[-1][0].values()))
    assert "alice" not in payload and "bob" not in payload
    model = json.loads(payload)["models"][0]
    assert model["security"]["row_filters"] == ["tenant = {{ user.tenant }}"]
    assert model["invariant_filters"] == ["active"]
    execute("select revenue from sales;", setup="", database=database, error="user_attributes")
    assert execute("select revenue from sales;", setup=BOB, database=database) == [[{"revenue": 60}]]


def test_private_fields_follow_visibility_on_discovery_and_query():
    metrics, columns, description = execute(
        """
        show metrics from sales;
        select column_name from information_schema.columns where table_schema='semantic' and table_name='sales';
        describe model sales;
        """,
        setup=setup() + ALICE + ENFORCE,
    )
    assert [metric["name"] for metric in metrics] == ["revenue"]
    assert {row["column_name"] for row in columns} == {"status", "region", "revenue"}
    definition = json.loads(next(row["definition"] for row in description if row["kind"] == "model"))
    assert {field["name"] for field in definition["metrics"]} == {"revenue"}
    assert execute("select cost from sales;", setup=setup() + ALICE) == [[{"cost": 10}]]
    for query in ("select cost from sales;", "select revenue from sales where tenant = 'alice';"):
        execute(query, setup=setup() + ALICE + ENFORCE, error="not public")


def test_secure_views_rebind_without_storing_the_creator_identity():
    execute("create view frozen as select revenue from sales;", setup=setup() + ALICE, error="user_attributes")
    statements = f"""
        select * from sqlctx_load({literal(MODEL)});
        create semantic view report as select revenue as gross from sales;
        select count(*) as visible from sqlctx_models();
        {ALICE}
        select gross from report;
        {BOB}
        select gross from report;
        reset sqlctx_user_attributes;
        select count(*) as visible from sqlctx_models();
    """
    loaded, _, before, alice, bob, after = execute(statements, setup=FACTS)
    assert loaded == [{"result": "Created model sales"}]
    assert before == after == [{"visible": 0}]
    assert alice == [{"gross": 100}] and bob == [{"gross": 60}]


def test_rewrite_and_nested_catalog_queries_use_current_identity():
    result, first, second = execute(
        f"""
        select sqlctx_rewrite_sql('select revenue from sales') as compiled;
        select * from (select revenue from sales) s;
        {BOB}
        select revenue from semantic.sales;
        """,
        setup=setup() + ALICE,
    )
    assert "'alice'" in result[0]["compiled"]
    assert first == [{"revenue": 100}] and second == [{"revenue": 60}]


@pytest.mark.parametrize(
    ("statement", "error"),
    [
        ("select revenue from sales;", "user_attributes"),
        ("""set sqlctx_user_attributes = '{"allowed":false}'; select revenue from sales;""", "Access denied"),
        ("set sqlctx_user_attributes = '[]';", "JSON object"),
        ("set global sqlctx_enforce_visibility = true;", "session-only"),
        (ALICE + "reset sqlctx_user_attributes; select revenue from sales;", "user_attributes"),
    ],
)
def test_caller_validation(statement, error):
    execute(statement, setup=setup(), error=error)


def test_required_filters_only_count_caller_references():
    model = (
        MODEL
        + """
    required_filters: [sales.status]
    required_filters_or_groups: [region]
"""
    )
    source = setup(model) + ALICE
    execute("select revenue from sales;", setup=source, error="must filter sales.status")
    execute(
        "select revenue from sales where status='paid';",
        setup=source,
        error="must filter or group by sales.region",
    )
    execute(
        "select revenue from sales where region='west' and exists(select 1 from facts where status='paid');",
        setup=source,
        error="rewrite.policy_select_shape",
    )
    assert execute("select region, revenue from sales where status='paid';", setup=source) == [
        [{"region": "west", "revenue": 100}]
    ]
    assert execute("select revenue from sales where status='paid' and region='west';", setup=source) == [
        [{"revenue": 100}]
    ]


def test_structured_required_filter_ignores_security_predicates():
    source = copy.deepcopy(SOURCE)
    source["models"][0]["required_filters"] = ["tenant"]
    assert "must filter orders.tenant" in call(source=source, error=True)
    assert "tenant" in call(
        source=source, query={**QUERY, "filters": ["orders.tenant = 'a'"], "enforce_visibility": False}
    )
    assert "must filter orders.tenant" in call(source=source, sql="select revenue from orders", error=True)
