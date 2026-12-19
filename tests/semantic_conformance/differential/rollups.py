"""Rollup routing and reconstruction checked against the original fact population."""

import random
from collections import defaultdict
from statistics import median

from .harness import Case

FAMILIES = ("rollup_exact", "rollup_reaggregate", "rollup_filtered", "rollup_fallback")


def _population(rng, variant, status, measures):
    # A buyer crosses buckets and the non-null denominators differ. Distinct
    # counts cannot be added, and bucket averages cannot simply be averaged.
    amount = 20 * variant + rng.randint(1, 20)
    rows = [
        [1, "east", "web", status, 1, amount],
        [2, "east", "web", status, 2, amount + 2],
        [3, "east", "app", status, 1, -amount],
        [4, "east", "app", status, None, None],
        [5, None, "app", "void", 3, 40],
        [6, "west", None, status, 4, None],
    ]
    for i in range(rng.randrange(14)):
        rows.append(
            [
                i + 7,
                rng.choice(["east", "west", None]),
                rng.choice(["web", "app", None]),
                rng.choice(["paid", "open", None]),
                rng.choice([None, 1, 2, 5]),
                rng.choice([None, -1, 0, 1, 7, 11]),
            ]
        )
    # Include empty sources without repeatedly drawing the same population.
    if variant == 0 and rng.randrange(12) == 0:
        rows = []

    # Build physical states independently of both materialization generators.
    # Average stores the sum and a separate non-null denominator.
    groups = defaultdict(list)
    for _, region, channel, state, buyer, value in rows:
        groups[region, channel].append((state, buyer, value))
    materialized = []
    for (region, channel), group in groups.items():
        values = [value for _, _, value in group if value is not None]
        filtered = [value for state, _, value in group if state == status and value is not None]
        states = {
            "buyers": len({buyer for _, buyer, _ in group if buyer is not None}),
            "midpoint": median(values) if values else None,
            "revenue": sum(values) if values else None,
            "orders": len(group),
            "amount_count": len(values),
            "mean_amount": sum(values) if values else None,
            "matching_count": len(filtered),
            "matching_mean": sum(filtered) if filtered else None,
        }
        materialized.append([region, channel, *(states[name] for name in measures)])
    return [
        {
            "name": "source_sales",
            "columns": [
                ["id", "integer"],
                ["region", "varchar"],
                ["channel", "varchar"],
                ["status", "varchar"],
                ["buyer", "integer"],
                ["amount", "integer"],
            ],
            "rows": rows,
        },
        {
            "name": "rollup_sales_preagg_summary",
            "columns": [
                ["region", "varchar"],
                ["channel", "varchar"],
                *[[f"{name}_raw", "double" if name == "midpoint" else "integer"] for name in measures],
            ],
            "rows": materialized,
        },
    ]


def generate_case(seed: int, index: int, family: str, variant: int) -> Case:
    rng = random.Random(f"rollup:{seed}:{index}")
    status = rng.choice(["paid", "open"])
    predicate = f"status = '{status}'"
    metrics = [
        {"name": "buyers", "agg": "count_distinct", "sql": "buyer"},
        {"name": "midpoint", "agg": "median", "sql": "amount"},
        {"name": "revenue", "agg": "sum", "sql": "amount"},
        {"name": "orders", "agg": "count"},
        {"name": "amount_count", "agg": "count", "sql": "amount"},
        {"name": "mean_amount", "agg": "avg", "sql": "amount"},
        {"name": "matching_count", "agg": "count", "sql": "amount", "filters": [predicate]},
        {"name": "matching_mean", "agg": "avg", "sql": "amount", "filters": [predicate]},
        {"name": "per_order", "type": "ratio", "numerator": "revenue", "denominator": "orders"},
    ]
    reference = {
        "buyers": "count(distinct buyer)",
        "midpoint": "median(amount)",
        "revenue": "sum(amount)",
        "orders": "count(*)",
        "amount_count": "count(amount)",
        "mean_amount": "avg(amount)",
        "matching_count": f"count(amount) filter (where {predicate})",
        "matching_mean": f"avg(amount) filter (where {predicate})",
        "per_order": "sum(amount) / nullif(count(*), 0)",
    }
    measures = [metric["name"] for metric in metrics if "agg" in metric]
    groups = rng.choice([[], ["region"], ["channel"]])
    where = None
    threshold = None
    features = [family]
    if family == "rollup_exact":
        groups = rng.sample(["region", "channel"], 2)
        selected = rng.sample(["buyers", "midpoint"], rng.randint(1, 2))
    elif family == "rollup_reaggregate":
        selected = ["mean_amount", "per_order", rng.choice(["orders", "amount_count", "revenue"])]
        if rng.choice([True, False]):
            threshold = rng.randint(-5, 15)
            features.append("metric_filter")
    elif family == "rollup_filtered":
        selected = ["matching_mean", "matching_count", rng.choice(["mean_amount", "revenue"])]
        where = rng.choice([None, "region = 'east'", "channel in ('web', 'app')"])
    elif family == "rollup_fallback":
        reason = rng.choice(["nonadditive", "denominator", "missing_filter"])
        features.append(f"fallback:{reason}")
        if reason == "nonadditive":
            selected = [rng.choice(["buyers", "midpoint"])]
        elif reason == "denominator":
            selected = ["mean_amount"]
            measures.remove("amount_count")
        else:
            selected = ["revenue", "orders"]
            where = predicate
    else:
        raise ValueError(f"Unknown rollup family: {family}")
    rng.shuffle(selected)
    model = {
        "name": "rollup_sales",
        "table": "source_sales",
        "primary_key": "id",
        "dimensions": [{"name": name, "type": "categorical"} for name in ("region", "channel", "status")],
        "metrics": metrics,
        "pre_aggregations": [{"name": "summary", "measures": measures, "dimensions": ["region", "channel"]}],
    }
    query = {
        "dimensions": [f"rollup_sales.{group}" for group in groups],
        "metrics": [f"rollup_sales.{name}" for name in selected],
        "use_preaggregations": True,
    }
    columns = groups + [f"{reference[name]} as {name}" for name in selected]
    sql = f"select {', '.join(columns)} from source_sales"
    if where:
        query["filters"] = [f"rollup_sales.{where}"]
        sql += f" where {where}"
    if groups:
        sql += " group by " + ", ".join(groups)
    if threshold is not None:
        query["filters"] = [f"rollup_sales.revenue > {threshold}"]
        sql += f" having sum(amount) > {threshold}"
    if groups:
        direction = rng.choice(["asc nulls first", "desc nulls last"])
        query["order_by"] = [f"rollup_sales.{group} {direction}" for group in groups]
        sql += " order by " + ", ".join(f"{group} {direction}" for group in groups)
        if rng.randrange(3) == 0:
            query["limit"] = rng.randint(1, 3)
            sql += f" limit {query['limit']}"
    data_rng = random.Random(f"rollup-data:{seed}:{index}:{variant}")
    return Case(
        seed=seed,
        index=index,
        family=family,
        models=[model],
        metrics=[],
        query=query,
        tables=_population(data_rng, variant, status, measures),
        features=features + [f"selected:rollup_sales.{name}" for name in selected],
        data_variant=variant,
        reference_sql=sql,
        expected_rollup="" if family == "rollup_fallback" else "rollup_sales_preagg_summary",
    )
