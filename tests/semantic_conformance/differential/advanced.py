"""Seeded event populations checked against independent physical DuckDB queries."""

import random
from collections import Counter
from datetime import date, timedelta

from .harness import Case

FAMILIES = ("cohort", "conversion", "retention")
INTERACTIONS = tuple(f"scoped_{name}" for name in FAMILIES)


def _events(rng, tenant, window):
    """Include a known successful path, an inactive entrant, and adversarial near misses."""
    rows = []
    start = rng.choice([date(2023, 12, 31), date(2024, 2, 29), date(2024, 3, 3)])

    def add(person, event, day, channel="web", amount=12, owner=tenant):
        occurred = (start + timedelta(days=day)).isoformat() if day is not None else None
        rows.append([len(rows) + 1, person, event, occurred, channel, amount, owner])

    add("a", "signup", 0)
    add("a", "view", 0, "app")
    add("a", "buy", window, "app")
    add("a", "buy", window, "app")
    add("b", "signup", 0)
    add("b", "buy", -1)
    add("b", "buy", 0, owner=tenant + 1)
    add("c", "signup", 0, None)
    add("c", "buy", window + 1)
    add(None, "signup", 1)
    add(None, "view", 1)
    add("d", "signup", None)
    for _ in range(rng.randint(5, 25)):
        add(
            rng.choice(["a", "c", "d", "e", "f", None]),
            rng.choice(["signup", "view", "buy", "cancel"]),
            rng.choice([None, -3, 0, 1, 2, 7, 31, 62, 93]),
            rng.choice(["web", "app", "store", None]),
            rng.choice([None, -3, 0, 2, 7, 40]),
            rng.choice([tenant, tenant, tenant + 1]),
        )
    rng.shuffle(rows)
    return rows


def _cohort(rng, metric, group):
    outer = rng.choice(["count", "count_distinct", "sum", "avg", "min", "max"])
    threshold = rng.randint(1, 24)
    distinct_key = "event_type" if group else rng.choice(["event_type", "channel"])
    having = rng.choice(["kinds >= 2", f"amount >= {threshold}", f"kinds >= 1 and amount > {threshold}"])
    metric.update(
        agg=outer,
        inner_metrics=[
            {"name": "kinds", "agg": "count_distinct", "sql": distinct_key},
            {"name": "amount", "agg": "sum", "sql": "amount"},
        ],
        having=having,
    )
    if outer in ("count", "count_distinct"):
        result = "count(*)" if outer == "count" else "count(distinct person)"
    else:
        metric["sql"] = "amount"
        result = f"{outer}(amount)"
    # Qualify the entity in its requested group before aggregating across entities.
    return f"""
        , per_person as (
            select {group} person, count(distinct {distinct_key}) as kinds, sum(amount) as amount
            from visible group by all
        )
        select {group} {result} as cohort from per_person where {having} group by all
    """


def _conversion(rng, metric, group, window):
    if rng.choice([True, False]):
        metric.update(base_event="signup", conversion_event="buy", conversion_window=f"{window} days")
        # Score each signup independently, then count a person once if any signup succeeded.
        # DuckDB returns this metric at FLOAT precision, including repeating fractions.
        return f"""
            , signups as (
                select *, exists (
                    select 1 from visible b where b.person = a.person and b.event_type = 'buy'
                    and b.occurred - a.occurred between 0 and {window}
                ) as success
                from visible a where event_type = 'signup'
            )
            select {group} cast(count(distinct person) filter (where success)
                   / nullif(count(distinct person), 0) as float) as conversion
            from signups group by all
        """
    middle = rng.choice(["view", "cancel"])
    metric["steps"] = [f"event_type = '{event}'" for event in ("signup", middle, "buy")]
    # Enumerate every legal path instead of computing the earliest event at each step.
    base_group = f"a.{group}" if group else ""
    return f"""
        select {base_group}
               count(distinct a.person) as total_entities, count(distinct a.person) as step_1_count,
               count(distinct b.person) as step_2_count, count(distinct c.person) as step_3_count,
               count(distinct c.person) as conversion
        from visible a
        left join visible b on a.person = b.person and b.event_type = '{middle}' and b.occurred >= a.occurred
        left join visible c on b.person = c.person and c.event_type = 'buy' and c.occurred >= b.occurred
        where a.event_type = 'signup' group by all
    """


def _retention(rng, metric):
    grain = rng.choice(["day", "week", "month"])
    periods = rng.randint(1, 8)
    activity = rng.choice([None, "event_type = 'view'", "event_type = 'buy'"])
    metric.update(
        cohort_event="event_type = 'signup'",
        activity_event=activity,
        retention_granularity=grain,
        periods=periods,
    )
    # Annotate each event with the first signup bucket, then count everyone in
    # that bucket before filtering activity, including people who never return.
    return f"""
        , buckets as (
            select person, event_type, date_trunc('{grain}', occurred) as bucket
            from visible where person is not null and occurred is not null
        ), entrants as (
            select *, min(bucket) filter (where event_type = 'signup') over (partition by person) as cohort_date
            from buckets
        ), periods as (
            select *, count(distinct person) over (partition by cohort_date) as cohort_size,
                   date_diff('{grain}', cohort_date, bucket) as age
            from entrants
        )
        select cohort_date, age as {grain}s_since, count(distinct person) as active_users,
               cohort_size, round(100.0 * count(distinct person) / cohort_size, 1) as retention_pct
        from periods where age between 0 and {periods} and ({activity or "true"})
        group by cohort_date, age, cohort_size
    """


def generate_case(seed: int, index: int, family: str, variant: int) -> Case:
    rng = random.Random(f"advanced:{seed}:{index}:{family}")
    data = random.Random(f"advanced-rows:{seed}:{index}:{family}:{variant}")
    tenant = rng.randint(1, 12)
    window = rng.randint(1, 14)
    kind = family.removeprefix("scoped_")
    metric = {"name": kind, "type": kind, "entity": "person"}
    model = {
        "name": "events",
        "table": "generated_events",
        "primary_key": "id",
        "security": {"row_filters": ["tenant = {{ user.tenant }}"]},
        "dimensions": [
            {"name": "event_type", "type": "categorical"},
            {"name": "person", "type": "categorical"},
            {"name": "occurred", "type": "time", "granularity": "day"},
            {"name": "channel", "type": "categorical"},
            {"name": "amount", "type": "numeric"},
        ],
        "metrics": [metric],
    }
    query = {"metrics": [f"events.{kind}"], "dimensions": []}
    features = [family, "tenant_policy"]
    rows = _events(data, tenant, window)
    rollup = None
    visible = "*"
    predicates = [f"tenant = {tenant}"]
    if rng.choice([True, False]):
        metric["filters"] = [f"amount >= {rng.randint(-3, 10)}"]
        predicates.extend(metric["filters"])
    if rng.choice([True, False]):
        predicate = rng.choice(["channel <> 'store'", "event_type <> 'cancel'", "person is not null"])
        query["filters"] = [f"events.{predicate}"]
        predicates.append(predicate)
    dimension = None
    if family in INTERACTIONS:
        # The day totals cannot recover event sequences or tenant-scoped entity
        # qualifications. Include excluded events for the very same people.
        cutoff = rng.choice(["2023-12-30", "2023-12-31"])
        query.setdefault("filters", []).append(f"events.occurred >= '{cutoff}'")
        model["required_filters"] = ["occurred"]
        model["invariant_filters"] = ["channel is null or channel <> 'offline'"]
        predicates.extend([f"occurred >= '{cutoff}'", "(channel is null or channel <> 'offline')"])
        day = next(row[3] for row in rows if row[0] == 1)
        for event, channel, owner, when in [
            ("signup", "web", tenant, "2023-12-29"),
            ("signup", "offline", tenant, day),
            ("buy", "offline", tenant, day),
            ("view", "web", tenant + 1, day),
        ]:
            rows.append([len(rows) + 1, "b", event, when, channel, 500, owner])
        model["metrics"].append({"name": "visits", "agg": "count"})
        model["pre_aggregations"] = [
            {"name": "daily", "time_dimension": "occurred", "granularity": "day", "measures": ["visits"]}
        ]
        query["use_preaggregations"] = True
        rollup = {
            "name": "events_preagg_daily",
            "columns": [["occurred_day", "date"], ["visits_raw", "integer"]],
            "rows": [list(item) for item in Counter(row[3] for row in rows).items()],
        }
        features.extend(["required_filter", "invariant", "raw_fallback"])
        if kind != "retention":
            grain = rng.choice(["day", "week", "month"])
            dimension = f"occurred__{grain}"
            visible += f", date_trunc('{grain}', occurred) as {dimension}"
            features.append(f"grain:{grain}")
    elif kind != "retention" and rng.choice([True, False]):
        dimension = "channel"
    group = f"{dimension}, " if dimension else ""
    if dimension:
        query["dimensions"] = [f"events.{dimension}"]
    if kind == "cohort":
        result = _cohort(rng, metric, group)
    elif kind == "conversion":
        result = _conversion(rng, metric, group, window)
    elif kind == "retention":
        result = _retention(rng, metric)
    else:
        raise ValueError(f"Unknown event family {family}")
    if group and rng.choice([True, False]):
        order = rng.choice(["asc nulls last", "desc nulls first"])
        query["order_by"] = [f"events.{dimension} {order}"]
        query["limit"] = rng.randint(1, 4)
        result += f" order by {dimension} {order} limit {query['limit']}"
    if metric.get("steps"):
        features.append(f"steps:{len(metric['steps'])}")
    if kind == "retention":
        features.append(f"retention:{metric['retention_granularity']}")
    return Case(
        seed=seed,
        index=index,
        family=family,
        models=[model],
        metrics=[],
        query=query,
        tables=[
            {
                "name": "generated_events",
                "columns": [
                    ["id", "integer"],
                    ["person", "varchar"],
                    ["event_type", "varchar"],
                    ["occurred", "date"],
                    ["channel", "varchar"],
                    ["amount", "integer"],
                    ["tenant", "integer"],
                ],
                "rows": rows,
            },
        ]
        + ([rollup] if rollup else []),
        user_attributes={"tenant": tenant},
        expected_rollup="" if rollup else None,
        reference_sql=f"with visible as (select {visible} from generated_events where {' and '.join(predicates)}) {result}",
        features=features,
        data_variant=variant,
    )
