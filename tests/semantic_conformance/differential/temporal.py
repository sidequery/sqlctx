"""Calendar and snapshot cases with physical SQL independent of both planners."""

import random
from collections import defaultdict
from datetime import date, timedelta

from .harness import Case

FAMILIES = ("rolling", "grain_to_date", "time_comparison", "snapshot")
INTERACTIONS = (
    "daily_rolling",
    "daily_grain_to_date",
    "daily_time_comparison",
    "scoped_rolling",
    "scoped_grain_to_date",
    "scoped_time_comparison",
    "scoped_snapshot",
)


def _population(rng, snapshot):
    # Cross calendar boundaries, repeat a bucket, skip a date and include a
    # zero denominator. The nullable partition must never borrow another's lag.
    start = rng.choice([date(2023, 12, 30), date(2024, 2, 28), date(2024, 3, 30)])
    rows = []

    def add(account, offset, amount):
        day = (start + timedelta(days=offset)).isoformat() if offset is not None else None
        rows.append([len(rows) + 1, day, account, rng.choice(["east", "west"]), amount])

    for account in ("alpha", None, "beta"):
        add(account, 0, rng.randint(2, 20))
        add(account, 0, rng.randint(-5, 5))
        add(account, 1, 0)
        add(account, 2, rng.randint(1, 15))
        add(account, 4, None)
        for offset in rng.sample([6, 7, 8, 14, 31, 32, 61, 94], rng.randint(2, 5)):
            add(account, offset, rng.choice([None, -2, 0, 3, 11]))
    if snapshot:
        # A tie at the latest date must preserve both rows. An all-NULL time
        # partition contributes to additive activity but has no snapshot.
        add("alpha", 95, 4)
        add("alpha", 95, 9)
        add("unknown", None, 101)
    rng.shuffle(rows)
    return rows


def _period_query(rng, family, model, features, source="temporal_rows", floor=None):
    grain = rng.choice(["day", "day", "week", "month"])
    group = f"day__{grain}"
    partitioned = rng.choice([True, True, False])
    dimensions = [f"events.{group}"]
    projection = f"p.bucket as {group}"
    partition = ""
    if partitioned:
        dimensions.append("events.account")
        projection += ", p.account"
        partition = " and q.account is not distinct from p.account"
    features.append(f"grain:{grain}")
    if floor is None:
        base = rng.choice(["sum", "avg", "min", "max"])
        model["metrics"].append({"name": "total", "agg": base, "sql": "amount"})
        features.append(f"period_aggregate:{base}")
        measures = f"{base}(amount) as total"
        dependency = "total"
    else:
        # A ratio of sums must be reconstructed after regrouping, before
        # computing the window. Nonmatching rows still count in its denominator.
        model["metrics"].extend(
            [
                {"name": "total", "agg": "sum", "sql": "amount", "filters": [f"amount >= {floor}"]},
                {"name": "n", "agg": "count"},
                {"name": "per_row", "type": "ratio", "numerator": "total", "denominator": "n"},
            ]
        )
        features.extend(["filtered_sum", "ratio"])
        measures = f"sum(amount) filter (where amount >= {floor}) as total, count(*) as n, total / n as per_row"
        dependency = "per_row"
        if family == "time_comparison":
            projection += ", p.total, p.n"
    projection += f", p.{dependency}"

    # Join each observed period to the precise set of calendar buckets it
    # should see. This oracle uses neither RANGE frames nor positional LAG.
    if family == "time_comparison":
        periods = rng.choice([1, 2, 3])
        calculation = rng.choice(["difference", "ratio", "percent_change"])
        metric = {
            "name": "change",
            "type": "time_comparison",
            "base_metric": f"events.{dependency}",
            "comparison_type": {"day": "dod", "week": "wow", "month": "mom"}[grain],
            "calculation": calculation,
        }
        if periods != 1:
            metric["time_offset"] = f"{periods} {grain}s"
        match = f"q.bucket = p.bucket - interval '{periods} {grain}'"
        value = {
            "difference": f"p.{dependency} - q.{dependency}",
            "ratio": f"p.{dependency} / nullif(q.{dependency}, 0)",
            "percent_change": f"(p.{dependency} - q.{dependency}) * 100.0 / nullif(q.{dependency}, 0)",
        }[calculation]
        features.extend([f"comparison:{calculation}", f"offset:{periods}"])
    else:
        agg = rng.choice(["sum", "avg", "min", "max", "count"])
        metric = {"name": "progress", "type": "cumulative", "sql": f"events.{dependency}", "agg": agg}
        if family == "rolling":
            metric["window"] = f"{rng.choice([1, 2, 4])} {grain}s"
            lower = f"p.bucket - interval '{metric['window']}'"
            features.append(f"window:{metric['window']}")
        else:
            reset = rng.choice(["quarter", "year"] if grain == "month" else ["month", "quarter", "year"])
            metric["grain_to_date"] = reset
            lower = f"date_trunc('{reset}', p.bucket)"
            features.append(f"grain_to_date:{reset}")
        match = f"q.bucket between {lower} and p.bucket"
        value = f"{agg}(q.{dependency})"
        features.append(f"window_aggregate:{agg}")
    if rng.choice([True, False]):
        metric["fill_nulls_with"] = rng.randint(-50, -10)
        value = f"coalesce({value}, {metric['fill_nulls_with']})"
        features.append("final_fill")
    query = {"metrics": [metric["name"]], "dimensions": dimensions}
    reference = f"""
        with periods as (
            select date_trunc('{grain}', day) as bucket, {"account," if partitioned else ""}
                   {measures} from {source} group by all
        )
        select {projection}, {value} as {metric["name"]}
        from periods p left join periods q on {match}{partition}
        {"group by all" if family != "time_comparison" else ""}
    """
    return [metric], query, reference


def _snapshot_query(rng, model, features, source="temporal_rows"):
    dimension = rng.choice(["account", "region", "day__month"])
    selection = rng.choice(["min", "max"])
    agg = rng.choice(["sum", "avg", "max"])
    model["metrics"] = [
        {
            "name": "balance",
            "agg": agg,
            "sql": "amount",
            "non_additive_dimension": "day",
            "non_additive_window": selection,
            "non_additive_window_groupings": ["account"],
        },
        {"name": "activity", "agg": "sum", "sql": "amount"},
    ]
    query = {"metrics": ["events.balance", "events.activity"], "dimensions": [f"events.{dimension}"]}
    features.extend([f"snapshot:{selection}", f"snapshot_group:{dimension}", f"aggregation:{agg}"])
    # Compute the chosen date per account, before grouping into regions.
    # Reporting by month additionally restricts date selection to that month.
    same_month = "and date_trunc('month', s.day) = date_trunc('month', t.day)" if dimension == "day__month" else ""
    group = "date_trunc('month', t.day)" if dimension == "day__month" else f"t.{dimension}"
    reference = f"""
        with chosen as (
            select {group} as {dimension}, t.amount, t.day = (
                select {selection}(s.day) from {source} s
                where s.account is not distinct from t.account {same_month}
            ) as selected
            from {source} t
        )
        select {dimension}, {agg}(amount) filter (where selected) as balance, sum(amount) as activity
        from chosen group by {dimension}
    """
    return [], query, reference


def _daily_states(rows, floor):
    # Independently construct daily states, deliberately unscoped, like
    # materializations that predate the tenant restriction.
    groups = defaultdict(list)
    for _, day, account, region, amount, _ in rows:
        groups[day, account, region].append(amount)
    states = []
    for key, amounts in groups.items():
        values = [v for v in amounts if v is not None and (floor is None or v >= floor)]
        states.append([*key, sum(values) if values else None, len(amounts)])
    return {
        "name": "events_preagg_daily",
        "columns": [
            ["day_day", "date"],
            ["account", "varchar"],
            ["region", "varchar"],
            ["total_raw" if floor is not None else "activity_raw", "integer"],
            ["n_raw", "integer"],
        ],
        "rows": states,
    }


def generate_case(seed: int, index: int, family: str, variant: int) -> Case:
    key = f"sqlctx-temporal-v1:{family}:{seed}:{index}"
    rng = random.Random(key)
    model = {
        "name": "events",
        "table": "temporal_rows",
        "primary_key": "id",
        "dimensions": [
            {"name": "day", "type": "time", "granularity": "day"},
            {"name": "account", "type": "categorical"},
            {"name": "region", "type": "categorical"},
        ],
        "metrics": [],
    }
    features = [family]
    kind = family.removeprefix("scoped_").removeprefix("daily_")
    scoped = family.startswith("scoped_")
    source = "temporal_rows"
    floor = None
    attributes = None
    expected_rollup = None
    if family in INTERACTIONS:
        region = rng.choice(["east", "west"])
        tenant = rng.randint(1, 100)
        model["dimensions"].append({"name": "tenant", "type": "numeric"})
        model["required_filters"] = ["region"]
        predicate = f"region = '{region}'"
        features.append("required_filter")
        if scoped:
            model["security"] = {"row_filters": ["tenant = {{ user.tenant }}"]}
            attributes = {"tenant": tenant}
            predicate += f" and tenant = {tenant}"
            features.append("tenant_policy")
        source = f"(select * from temporal_rows where {predicate})"
        if kind != "snapshot":
            floor = rng.randint(-3, 4)
    if kind == "snapshot":
        metrics, query, reference = _snapshot_query(rng, model, features, source)
    else:
        metrics, query, reference = _period_query(rng, kind, model, features, source, floor)
    order = rng.sample(query["dimensions"], len(query["dimensions"]))
    query["order_by"] = [f"{ref} {rng.choice(['ASC NULLS LAST', 'DESC NULLS FIRST'])}" for ref in order]
    reference += " order by " + ", ".join(item.removeprefix("events.") for item in query["order_by"])
    if rng.randrange(3) == 0:
        query.update(limit=rng.randint(2, 7), offset=1)
        reference += f" limit {query['limit']} offset 1"
        features.append("pagination")
    table = {
        "name": "temporal_rows",
        "columns": [
            ["id", "integer"],
            ["day", "date"],
            ["account", "varchar"],
            ["region", "varchar"],
            ["amount", "integer"],
        ],
        "rows": _population(random.Random(f"{key}:{variant}"), kind == "snapshot"),
    }
    tables = [table]
    if family in INTERACTIONS:
        table["columns"].append(["tenant", "integer"])
        rows = table["rows"]
        for row in rows:
            row.append(tenant)
        # Inject both same-bucket contamination and hidden extremes that
        # would move the first or last snapshot if policy were applied late.
        for day, owner, value in [
            ("2024-02-28", tenant, 10 + variant),
            ("2024-02-28", tenant + 1, 7000),
            ("2022-01-01", tenant + 1, 8000),
            ("2026-01-01", tenant + 1, 9000),
        ]:
            rows.append([len(rows) + 1, day, "alpha", region, value, owner])
        if kind == "snapshot":
            model["metrics"].append({"name": "n", "agg": "count"})
        model["pre_aggregations"] = [
            {
                "name": "daily",
                "time_dimension": "day",
                "granularity": "day",
                "dimensions": ["account", "region"],
                "measures": ["activity" if kind == "snapshot" else "total", "n"],
            }
        ]
        tables.append(_daily_states(rows, floor))
        query.update(filters=[f"events.region = '{region}'"], use_preaggregations=True)
        expected_rollup = "" if scoped else "events_preagg_daily"
        features.append("raw_fallback" if scoped else "daily_rollup")
    return Case(
        seed=seed,
        index=index,
        family=family,
        models=[model],
        metrics=metrics,
        query=query,
        tables=tables,
        expected_rollup=expected_rollup,
        user_attributes=attributes,
        features=features,
        data_variant=variant,
        reference_sql=reference,
    )
