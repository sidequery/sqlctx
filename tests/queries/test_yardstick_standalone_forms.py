"""Yardstick forms the Python engine evaluates without the DuckDB extension.

Rust cannot compile these forms, so lanes that select Rust reach Python through the permitted fallback.
"""

import pytest

from sqlctx import SemanticLayer
from sqlctx.loaders import load_from_directory
from sqlctx.sql.native_rewrite import YardstickBindingError

VIEWS = """
create view v as
select year, region, sum(amount) as measure revenue, count(*) as measure orders,
       sum(amount) / count(*) as measure average, list(amount) as measure amounts from t;
create view raw_v as select year, region, amount, sum(amount) as measure revenue from t;
create view s as select year, detail, sum(amount) as measure revenue from nested;
"""


@pytest.fixture
def layer(tmp_path):
    (tmp_path / "measures.sql").write_text(VIEWS)
    with SemanticLayer(connection="duckdb:///:memory:", fallback=True) as layer:
        layer.adapter.execute(
            "create table t as select * from (values (2023,'w',10),(2024,'w',30),(2023,'e',80)) x(year,region,amount)"
        )
        layer.adapter.execute("create table nested as select year, {'area': region} as detail, amount from t")
        load_from_directory(layer, tmp_path)
        yield layer


def rows(layer, sql):
    return sorted(layer.sql(sql).fetchall(), key=str)


@pytest.mark.parametrize(
    "sql, expected",
    [
        ("select aggregate(revenue) filter (where region = 'w') from v", [(40,)]),
        ("select aggregate(average) filter (where region = 'w') from v", [(20,)]),
        ("select year, aggregate(revenue) filter (where region = 'w') from v group by year", [(2023, 10), (2024, 30)]),
        # A FILTER belongs to the aggregate, so removing the context keeps it.
        ("select aggregate(revenue) filter (where region = 'w') at (all) from v where year = 2023", [(40,)]),
        ("select aggregate(distinct orders) from v", [(3,)]),
        ("select aggregate(amounts order by amount desc) from raw_list", [([80, 30, 10],)]),
    ],
)
def test_aggregate_clauses(layer, tmp_path, sql, expected):
    if "raw_list" in sql:
        (tmp_path / "more.sql").write_text(
            "create view raw_list as select amount, list(amount) as measure amounts from t;"
        )
        load_from_directory(layer, tmp_path)
    assert rows(layer, sql) == expected


@pytest.mark.parametrize(
    "sql, expected",
    [
        ("select region, aggregate(revenue) over () from v group by region", [("e", 120), ("w", 120)]),
        (
            "select region, aggregate(average) over (partition by region) from v group by region",
            [("e", 80), ("w", 20)],
        ),
        # The ratio comes from the frame's rows. Averaging 45 and 30 would give 37.5.
        ("select year, aggregate(average) over (order by year) from v group by year", [(2023, 45), (2024, 40)]),
        # Two matches for each row must not double the total.
        ("select distinct aggregate(revenue) over () from v join (values ('w'),('w')) d(r) on d.r = v.region", [(40,)]),
        ("select distinct aggregate(revenue) over () at (all) from v where region = 'w'", [(120,)]),
        (
            "select region, aggregate(revenue) filter (where region = 'w') over () from v group by region",
            [("e", 40), ("w", 40)],
        ),
        # The 1 in year + 1 is a value, not the first projection.
        (
            "select year + 1 as y, aggregate(revenue) over () from v group by year + 1",
            [(2024, 120), (2025, 120)],
        ),
        ("select year + 1 as y, aggregate(revenue) over () from v group by 1", [(2024, 120), (2025, 120)]),
    ],
)
def test_aggregate_over_recomputes_the_measure_for_each_frame(layer, sql, expected):
    assert rows(layer, sql) == expected


@pytest.mark.parametrize(
    "sql, expected",
    [
        ("pivot v on region using aggregate(revenue) group by year", [(2023, 80, 10), (2024, None, 30)]),
        ("pivot v on region using aggregate(revenue)", [(2023, 80, 10), (2024, None, 30)]),
        (
            "pivot v on region using aggregate(revenue) / aggregate(orders) group by year",
            [(2023, 80, 10), (2024, None, 30)],
        ),
        ("pivot v on upper(region) using aggregate(revenue) group by year", [(2023, 80, 10), (2024, None, 30)]),
        ("select * from v pivot (aggregate(revenue) for region in ('e', 'w'))", [(2023, 80, 10), (2024, None, 30)]),
        (
            "pivot (select year, region, aggregate(revenue) as r from v) on region using sum(r) group by year",
            [(2023, 80, 10), (2024, None, 30)],
        ),
        (
            "pivot v on region using aggregate(revenue) at (all region) group by year",
            [(2023, 90, 90), (2024, None, 30)],
        ),
        (
            "with c as (select year as y, region, revenue from v where y = 2023) "
            "pivot c on region using aggregate(revenue) at (all y) group by y",
            [(2023, 80, 40)],
        ),
        # AT (ALL) discards the source's own filter. A plain AGGREGATE keeps it.
        (
            "with c as (select * from raw_v where amount > 10) pivot c on region using aggregate(revenue) group by year",
            [(2023, 80, None), (2024, None, 30)],
        ),
        (
            "with c as (select * from raw_v where amount > 10) "
            "pivot c on region using aggregate(revenue) at (all) group by year",
            [(2023, 120, None), (2024, None, 120)],
        ),
    ],
)
def test_pivot_measures(layer, sql, expected):
    assert rows(layer, sql) == expected


@pytest.mark.parametrize(
    "sql, expected",
    [
        (
            "select region, aggregate(m) from (select region, sum(amount) as measure m from t) group by region",
            [("e", 80), ("w", 40)],
        ),
        ("with q as (select region, sum(amount) as measure m from t) select * from q", [("e", 80), ("w", 40)]),
        ("with q as (select region, sum(amount) as measure m from t) select count(*) from q", [(3,)]),
        (
            "with q as (select year, sum(amount) as measure m from t), "
            "r as (select year, m * 2 as measure doubled from q) select year, aggregate(doubled) from r",
            [(2023, 180), (2024, 60)],
        ),
        # LIMIT applies to the groups, not to the rows inside the measure.
        ("select year, sum(amount) as measure m from t order by year limit 1", [(2023, 90)]),
        # The CTE t replaces the table only where it is visible.
        (
            "with t as (select * from t where year = 2024), q as (select region, sum(amount) as measure m from t) "
            "select q.region, aggregate(q.m), (select aggregate(revenue) from v) from q",
            [("w", 30, 120)],
        ),
    ],
)
def test_inline_measures(layer, sql, expected):
    assert rows(layer, sql) == expected


@pytest.mark.parametrize(
    "sql, expected",
    [
        ("with c as (select * from v where region = 'w') select aggregate(revenue) from c", [(40,)]),
        (
            "with c as (select year as y, average as a from v where region = 'w') select y, aggregate(a) from c",
            [(2023, 10), (2024, 30)],
        ),
        (
            "with a as (select * from raw_v where amount > 10), region as (select * from a where year = 2024) "
            "select aggregate(revenue) from region",
            [(30,)],
        ),
        ("select aggregate(revenue) from (select * from v where year = 2023) q", [(90,)]),
        ("with c as (select year as y, revenue from v where y = 2024) select aggregate(revenue) from c", [(30,)]),
        (
            "with c as (select year + 1 as y, region, revenue from v where y = 2024 and region = 'e') "
            "select y, aggregate(revenue) from c",
            [(2024, 80)],
        ),
        # A source column takes precedence over an alias with the same name.
        (
            "with c as (select year + 1 as year, revenue from v where year = 2024) select year, aggregate(revenue) from c",
            [(2025, 30)],
        ),
    ],
)
def test_measures_through_filtered_relations(layer, sql, expected):
    assert rows(layer, sql) == expected


@pytest.mark.parametrize("clause", ["group by region, revenue", "limit 1", "distinct"])
def test_relations_that_hide_rows_are_rejected(layer, clause):
    select = "select distinct" if clause == "distinct" else "select"
    tail = "" if clause == "distinct" else clause
    with pytest.raises(YardstickBindingError, match="groups or limits its rows"):
        layer.sql(f"with c as ({select} region, revenue from v {tail}) select aggregate(revenue) from c")


@pytest.mark.parametrize(
    "sql, message",
    [
        ("select aggregate(revenue) export_state from v", "requires the sqlctx DuckDB extension"),
        ("select aggregate(revenue) over () at (all region) from v", "only supports AT"),
        ("with c as (select * from v where random() < 2) select aggregate(revenue) from c", "volatile function"),
    ],
)
def test_unsupported_forms_explain_the_reason(layer, sql, message):
    with pytest.raises(YardstickBindingError, match=message):
        layer.sql(sql)


@pytest.mark.parametrize(
    "sql, expected",
    [
        ("select year, aggregate(revenue) + 1 as z, z * 2 from v", [(2023, 91, 182), (2024, 31, 62)]),
        (
            "select aggregate(revenue) from v o where exists (select 1 from t where t.year = o.year and t.amount = 30)",
            [(30,)],
        ),
        (
            "select d.y, aggregate(v.revenue) from v join lateral "
            "(select k.y from (values (2023),(2024)) k(y) where k.y = v.year) d on true group by d.y",
            [(2023, 90), (2024, 30)],
        ),
        ("select detail.area, aggregate(revenue) from s group by detail.area", [("e", 80), ("w", 40)]),
        ("select detail.area, revenue from s", [("e", 80), ("w", 40)]),
        ("select aggregate(revenue) at (set detail.area = 'w') from s", [(40,)]),
        ("select year, aggregate(revenue) at (set /* pinned */ year = 2024) from v", [(2023, 30), (2024, 30)]),
    ],
)
def test_measures_keep_the_query_grain(layer, sql, expected):
    assert rows(layer, sql) == expected


def test_auto_reports_the_fallback_and_keeps_rust_for_supported_queries(tmp_path):
    pytest.importorskip("sqlctx_rs")
    (tmp_path / "measures.sql").write_text(VIEWS)
    with SemanticLayer(connection="duckdb:///:memory:", engine="auto") as layer:
        load_from_directory(layer, tmp_path)
        for sql, capability in [
            ("select aggregate(revenue) over () from v", "query.yardstick_window"),
            ("select aggregate(revenue) filter (where year = 1) from v", "query.yardstick_aggregate_clauses"),
            ("pivot v on region using aggregate(revenue)", "query.yardstick_pivot"),
            ("select aggregate(m) from (select sum(amount) as measure m from t) q", "query.yardstick_inline_measure"),
            ("select aggregate(revenue) from (select * from v where year = 1) q", "query.yardstick_measure_lineage"),
        ]:
            layer.explain_sql(sql)
            assert layer.last_engine_selection["engine"] == "python", sql
            assert capability in layer.last_engine_selection["reason"]
        layer.explain_sql("select region, aggregate(revenue) at (all region) from v group by region")
        assert layer.last_engine_selection == {"engine": "rust", "reason": None}
