"""Generate bounded, valid semantic graphs, queries, and physical populations.

The index determines the family; a private RNG determines everything else. A
case can therefore be regenerated without generating any preceding cases.
"""

import json
import random
from copy import deepcopy
from datetime import date, timedelta

from . import advanced, policies, rollups, temporal
from .harness import Case

REFERENCE_GENERATORS = {
    family: module.generate_case for module in (advanced, policies, temporal, rollups) for family in module.FAMILIES
}
INTERACTION_GENERATORS = {
    family: module.generate_case for module in (advanced, temporal) for family in module.INTERACTIONS
}
REFERENCE_FAMILIES = tuple(REFERENCE_GENERATORS)
INTERACTION_FAMILIES = tuple(INTERACTION_GENERATORS)


def generate_reference_case(seed: int, index: int) -> Case:
    family = REFERENCE_FAMILIES[index % len(REFERENCE_FAMILIES)]
    return REFERENCE_GENERATORS[family](seed, index, family, 0)


def generate_interaction_case(seed: int, index: int) -> Case:
    # A separate index space preserves all existing reference reproducers.
    family = INTERACTION_FAMILIES[index % len(INTERACTION_FAMILIES)]
    return INTERACTION_GENERATORS[family](seed, index, family, 0)


FAMILIES = (
    "base",
    "derived",
    "ratio",
    "cumulative",
    "filtered",
    "dimension_join",
    "fanout",
    "multi_source",
    "double_fanout",
    "nested_derived",
    "graph_metrics",
    "composite_join",
    "default_time",
)
JOIN_FAMILIES = ("dimension_join", "fanout", "multi_source", "double_fanout", "composite_join")
JOIN_METRICS = ("total", "filtered", "derived", "ratio", "running", "nested")
CAMPAIGN_CYCLE = len(FAMILIES) * len(JOIN_METRICS)


def selected_join_metrics(case: Case) -> set[str]:
    """Require the selected fields and relationships that define each topology."""
    if case.family not in JOIN_FAMILIES:
        return set()
    relationships = {rel["name"]: rel for rel in case.models[0].get("relationships", [])}
    dimensions = case.query["dimensions"]
    metrics = case.query["metrics"]
    if "facts.rows" not in metrics:
        return set()
    if case.family in {"fanout", "double_fanout"}:
        children = ["items", "refunds"] if case.family == "double_fanout" else ["items"]
        for child in children:
            if f"{child}.label" not in dimensions or relationships.get(child, {}).get("type") != "one_to_many":
                return set()
    else:
        account = relationships.get("accounts", {})
        if "accounts.region" not in dimensions or account.get("type") != "many_to_one":
            return set()
        if case.family == "composite_join" and (
            account.get("foreign_key") != ["account_id", "tenant"] or account.get("primary_key") != ["id", "tenant"]
        ):
            return set()
        if case.family == "multi_source" and "accounts.quota" not in metrics:
            return set()
    return {f"{case.family}:{metric}" for metric in JOIN_METRICS if f"facts.{metric}" in metrics}


def witnessed_join_metrics(case: Case, columns: list[str], rows: list) -> set[str]:
    """Require a fact and a non-NULL metric and related fields in the same output row."""
    selected = selected_join_metrics(case)
    if not selected:
        return set()
    related = {
        "fanout": ["label"],
        "double_fanout": ["items_label", "refunds_label"],
        "multi_source": ["region", "quota"],
    }.get(case.family, ["region"])
    count = columns.index("rows")
    related_indices = [columns.index(field) for field in related]
    witnessed = set()
    for pair in selected:
        metric = columns.index(pair.split(":")[1])
        required = [metric, *related_indices]
        if any(row[count] and all(row[i] is not None for i in required) for row in rows):
            witnessed.add(pair)
    return witnessed


def generate_case(seed: int, index: int) -> Case:
    rng = random.Random(f"sqlctx-differential-v1:{seed}:{index}")
    family = FAMILIES[index % len(FAMILIES)]
    numeric_type = rng.choice(["integer", "double", "decimal(12,2)"])
    amount = rng.choice(["amount", "amount * quantity", "coalesce(amount, 0)", "amount - quantity"])
    aggregation = rng.choice(["sum", "avg", "min", "max", "count", "count_distinct"])
    metric_filter = rng.choice(["status = 'paid'", "amount > 0", "status IS NULL", "quantity >= 2"])
    models = [
        {
            "name": "facts",
            "table": "generated_facts",
            "primary_key": "id",
            "dimensions": [
                {"name": "id", "type": "numeric"},
                {"name": "category", "type": "categorical", "sql": rng.choice(["category", "upper(category)"])},
                {"name": "status", "type": "categorical"},
                {"name": "amount", "type": "numeric"},
                {"name": "quantity", "type": "numeric"},
                {"name": "account_id", "type": "numeric"},
                {"name": "day", "type": "time", "granularity": "day"},
            ],
            "metrics": [
                {"name": "total", "agg": "sum", "sql": amount},
                {"name": "observed", "agg": aggregation, "sql": rng.choice(["amount", "quantity"])},
                {"name": "rows", "agg": "count"},
                {
                    "name": "filtered",
                    "agg": rng.choice(["sum", "count", "avg"]),
                    "sql": amount,
                    "filters": [metric_filter],
                },
                {"name": "derived", "type": "derived", "sql": f"total + rows * {rng.randint(1, 7)}"},
                {
                    "name": "ratio",
                    "type": "ratio",
                    "numerator": "total",
                    "denominator": rng.choice(["rows", "observed", "filtered"]),
                },
                {"name": "running", "type": "cumulative", "sql": "total"},
                {"name": "nested", "type": "derived", "sql": "derived + coalesce(ratio, 0)"},
            ],
            "segments": [
                {
                    "name": "selected",
                    "sql": rng.choice(
                        ["{model}.quantity >= 1", "{model}.status = 'paid'", "{model}.category IS NOT NULL"]
                    ),
                }
            ],
            "relationships": [],
        }
    ]
    facts = models[0]
    if rng.randrange(4) == 0:
        facts["metrics"][0]["fill_nulls_with"] = rng.choice([0, -1])
    if rng.randrange(5) == 0:
        facts["invariant_filters"] = ["quantity >= 0"]
    if family == "cumulative":
        window = rng.choice([None, "7 days", "1 month"])
        if window:
            facts["metrics"][6]["window"] = window
    row_count = rng.choice([0, 1, 2, 5, 9, 17])
    rows = []
    for row_id in range(1, row_count + 1):
        rows.append(
            [
                row_id,
                rng.choice([None, "a", "b", "a", "O'Brien"]),
                rng.choice([None, "paid", "open"]),
                rng.choice([None, 0, -4, 1, 1, 8, 12.5])
                if numeric_type != "integer"
                else rng.choice([None, 0, -4, 1, 1, 8]),
                rng.choice([0, 1, 2, 3]),
                rng.choice([None, 1, 2, 3, 99]),
                None
                if rng.randrange(8) == 0
                else (date(2024, 1, 1) + timedelta(days=rng.choice([0, 0, 1, 6, 31, 65]))).isoformat(),
            ]
        )
    tables = [
        {
            "name": "generated_facts",
            "columns": [
                ["id", "integer"],
                ["category", "varchar"],
                ["status", "varchar"],
                ["amount", numeric_type],
                ["quantity", "integer"],
                ["account_id", "integer"],
                ["day", "date"],
            ],
            "rows": rows,
        }
    ]
    dimensions = rng.sample(["facts.category", "facts.status"], rng.randrange(3))
    selected = {
        "base": ["total", "observed", "rows"],
        "derived": ["derived"],
        "ratio": ["ratio", "rows"],
        "cumulative": ["running"],
        "filtered": ["filtered", "rows"],
        "nested_derived": ["nested", "derived"],
    }.get(family, ["total", "rows", "observed"])
    if family in JOIN_FAMILIES:
        # Cross metric semantics with relational topology, rather than keeping
        # filtering/windows/ratios isolated in their simplest single-table form.
        shape_index = (index // len(FAMILIES) + JOIN_FAMILIES.index(family)) % len(JOIN_METRICS)
        selected = [JOIN_METRICS[shape_index], "rows"]
    metrics = [f"facts.{name}" for name in selected]
    global_metrics = []
    features = [family, f"numeric:{numeric_type}", f"aggregation:{aggregation}"]
    if not rows:
        features.append("empty_source")
    if any(value is None for row in rows for value in row):
        features.append("null_values")
    if family == "default_time":
        facts["default_time_dimension"] = "day"
    elif "running" in selected or rng.randrange(4) == 0:
        grain = rng.choice(["day", "week", "month", "quarter", "year"])
        dimensions.insert(0, f"facts.day__{grain}")
        features.append(f"grain:{grain}")

    if family in {"dimension_join", "multi_source", "composite_join", "default_time"}:
        accounts = {
            "name": "accounts",
            "table": "generated_accounts",
            "primary_key": "id",
            "dimensions": [{"name": "region", "type": "categorical"}],
            "metrics": [{"name": "quota", "agg": "sum", "sql": "quota"}],
        }
        relationship = {"name": "accounts", "type": "many_to_one", "foreign_key": "account_id"}
        account_columns = [["id", "integer"], ["region", "varchar"], ["quota", numeric_type]]
        account_rows = [[i, rng.choice([None, "east", "west"]), rng.choice([None, 0, 10, 25])] for i in range(1, 5)]
        if family == "composite_join":
            accounts["primary_key"] = ["id", "tenant"]
            account_columns.append(["tenant", "integer"])
            for row in account_rows:
                row.append(1)
            account_rows += [[i, "other", 999, 2] for i in range(1, 3)]
            tables[0]["columns"].append(["tenant", "integer"])
            for row in rows:
                row.append(rng.choice([1, 2]))
            relationship.update(foreign_key=["account_id", "tenant"], primary_key=["id", "tenant"])
        facts["relationships"].append(relationship)
        models.append(accounts)
        tables.append({"name": "generated_accounts", "columns": account_columns, "rows": account_rows})
        if family != "default_time":
            dimensions.append("accounts.region")
        features.append("many_to_one")
        if family in {"multi_source", "default_time"}:
            global_metrics.append({"name": "combined", "type": "derived", "sql": "facts.total + accounts.quota"})
            metrics = ["combined", "accounts.quota", *metrics]
            if family == "default_time":
                metrics = ["combined"]
                dimensions = []

    if family in {"fanout", "double_fanout"}:
        for child in ["items", "refunds"] if family == "double_fanout" else ["items"]:
            facts["relationships"].append({"name": child, "type": "one_to_many", "foreign_key": "fact_id"})
            models.append(
                {
                    "name": child,
                    "table": f"generated_{child}",
                    "primary_key": "id",
                    "dimensions": [{"name": "label", "type": "categorical"}],
                    "metrics": [{"name": f"{child}_value", "agg": "sum", "sql": "value"}],
                }
            )
            child_rows = [
                [
                    i,
                    rng.choice(list(range(1, row_count + 1)) + [None, 99]),
                    rng.choice([None, "x", "y"]),
                    rng.choice([None, 0, 3, 5]),
                ]
                for i in range(1, rng.randint(3, 20))
            ]
            tables.append(
                {
                    "name": f"generated_{child}",
                    "columns": [["id", "integer"], ["fact_id", "integer"], ["label", "varchar"], ["value", "integer"]],
                    "rows": child_rows,
                }
            )
            dimensions.append(f"{child}.label")
            if rng.choice([False, True]):
                metrics.append(f"{child}.{child}_value")
        features.append("one_to_many")
        # Explicit duplication means fanout coverage does not depend on chance.
        if rows:
            tables[1]["rows"].extend([[100, 1, "duplicate", 2], [101, 1, "duplicate", 3]])

    if family == "graph_metrics":
        global_metrics = [
            {"name": "global_derived", "type": "derived", "sql": "facts.total - facts.rows"},
            {"name": "global_ratio", "type": "ratio", "numerator": "facts.filtered", "denominator": "facts.rows"},
        ]
        metrics = [metric["name"] for metric in global_metrics]

    features.extend(f"selected:{metric}" for metric in metrics)
    if any(row[6] is None for row in rows):
        features.append("null_time")
    query = {"metrics": metrics, "dimensions": dimensions}
    if rng.randrange(3) == 0:
        query["segments"] = ["facts.selected"]
        features.append("segment")
    filters = []
    if rng.randrange(3) == 0:
        filters.append(
            rng.choice(
                ["facts.amount IS NULL", "facts.quantity >= 2", "facts.status != 'open'", "facts.category = 'absent'"]
            )
        )
    if "facts.running" not in metrics and rng.randrange(4) == 0:
        filters.append(f"{metrics[0]} > {rng.choice([-1, 0, 5])}")
        features.append("metric_filter")
    if filters:
        query["filters"] = filters
    if family != "default_time" and rng.randrange(3) != 0:
        # Every group key is a final tie breaker, including nullable keys.
        query["order_by"] = ([f"{metrics[0]} DESC"] if rng.choice([False, True]) else []) + dimensions
        if not query["order_by"]:
            query.pop("order_by")
        if dimensions and rng.choice([False, True]):
            query["limit"] = rng.randint(1, 5)
            features.append("limit")
            if rng.randrange(3) == 0:
                query["offset"] = rng.randint(1, 3)
                features.append("offset")
    # SQL has an explicit projection. Structured defaults/window dependency
    # outputs and segment controls have separate result contracts.
    rewrite_shape = None
    if family != "default_time" and "facts.running" not in metrics and not query.get("segments"):
        rewrite_shape = rng.choice(["direct", "cte"])
        features.append(f"rewrite:{rewrite_shape}")
        if query.get("order_by") and rng.choice([False, True]):
            query["order_by"] = [
                f"{key} NULLS FIRST" if key.endswith(" DESC") else f"{key} ASC NULLS LAST" for key in query["order_by"]
            ]
            features.append("explicit_null_order")

    return Case(
        seed=seed,
        index=index,
        family=family,
        models=models,
        metrics=global_metrics,
        query=query,
        tables=tables,
        features=features,
        rewrite_shape=rewrite_shape,
    )


def join_witness(family: str, metric: str) -> Case:
    """A fixed matched population for each join shape, independent of the rotating campaign."""
    case = generate_case(42, FAMILIES.index(family))
    facts = case.models[0]
    facts["invariant_filters"] = ["quantity >= 0"]
    facts["metrics"] = [
        {"name": "total", "agg": "sum", "sql": "amount"},
        {"name": "rows", "agg": "count"},
        {"name": "filtered", "agg": "sum", "sql": "amount", "filters": ["status = 'paid'"]},
        {"name": "derived", "type": "derived", "sql": "total + rows * 2"},
        {"name": "ratio", "type": "ratio", "numerator": "total", "denominator": "rows"},
        {"name": "running", "type": "cumulative", "sql": "total"},
        {"name": "nested", "type": "derived", "sql": "derived + ratio"},
    ]
    case.tables[0]["rows"] = [
        [1, "a", "paid", 10, 1, 1, "2024-01-01"],
        [2, "a", "open", 6, 1, 1, "2024-01-01"],
        [3, "a", "paid", 4, 1, 1, "2024-01-02"],
        [4, "a", "paid", 500, -1, 1, "2024-01-02"],
    ]
    dimensions = []
    projections = []
    if metric == "running":
        dimensions.append("facts.day__day")
        projections.append("day as day__day")
    if family in {"fanout", "double_fanout"}:
        for table in case.tables[1:]:
            child = table["name"].removeprefix("generated_")
            dimensions.append(f"{child}.label")
            alias = f"{child}_label" if family == "double_fanout" else "label"
            projections.append(f"'{child}' as {alias}")
            # Duplicate fact 1 on each leg, yielding four physical copies for double fanout.
            table["rows"] = [[i, key, child, 1] for i, key in enumerate([1, 1, 2, 3, 4], start=1)]
    else:
        dimensions.append("accounts.region")
        projections.append("'west' as region")
        case.tables[1]["rows"] = [[1, "west", 40]]
        if family == "composite_join":
            for row in case.tables[0]["rows"]:
                row.append(1)
            case.tables[1]["rows"] = [[1, "west", 40, 1], [1, "east", 500, 2]]
    metrics = [f"facts.{metric}", "facts.rows"]
    if family == "multi_source":
        metrics.insert(0, "accounts.quota")
        projections.append("40 as quota")
    # Every visible fact has exactly one distinct dimension tuple. The independent
    # answer can aggregate raw facts, avoiding any join or deduplication algorithm.
    if metric == "running":
        projections.extend(
            ["sum(amount) as total", 'count(*) as "rows"', "sum(sum(amount)) over (order by day) as running"]
        )
    else:
        expression = {
            "total": "sum(amount)",
            "filtered": "sum(amount) filter (where status = 'paid')",
            "derived": "sum(amount) + 2 * count(*)",
            "ratio": "avg(amount)",
            "nested": "sum(amount) + 2 * count(*) + avg(amount)",
        }[metric]
        projections.extend([f"{expression} as {metric}", 'count(*) as "rows"'])
    case.query = {"dimensions": dimensions, "metrics": metrics}
    case.rewrite_shape = None if metric == "running" else "direct"
    case.features = [family, f"selected:facts.{metric}", "matched_join"]
    case.reference_sql = f"select {', '.join(projections)} from generated_facts where quantity >= 0"
    if metric == "running":
        case.reference_sql += " group by day"
    return case


def data_variant(case: Case, variant: int) -> Case:
    """Independently seed physical rows without changing any compiler input."""
    if variant == 0:
        return deepcopy(case)
    generate = REFERENCE_GENERATORS.get(case.family) or INTERACTION_GENERATORS.get(case.family)
    if generate:
        return generate(case.seed, case.index, case.family, variant)
    result = deepcopy(case)
    result.data_variant = variant
    rng = random.Random(f"sqlctx-population-v1:{case.seed}:{case.index}:{variant}")
    models_by_table = {model["table"]: model for model in result.models}
    models_by_name = {model["name"]: model for model in result.models}
    table_by_name = {table["name"]: table for table in result.tables}
    for table in result.tables:
        model = models_by_table[table["name"]]
        primary = model.get("primary_key") or []
        primary = [primary] if isinstance(primary, str) else primary
        rows = []
        for row_index in range(rng.choice([0, 1, 2, 5, 9, 17])):
            row = []
            for column, dtype in table["columns"]:
                if column in primary:
                    # Exercise composite targets with repeated first-key values.
                    value = row_index // 2 + 1 if len(primary) > 1 and column == primary[0] else row_index + 1
                    if len(primary) > 1 and column == primary[1]:
                        value = row_index % 2 + 1
                elif dtype == "date":
                    value = (
                        None
                        if rng.randrange(5) == 0
                        else (date(2024, 1, 1) + timedelta(days=rng.choice([0, 1, 6, 31, 65]))).isoformat()
                    )
                elif dtype == "varchar":
                    choices = {
                        "category": [None, "a", "b", "O'Brien"],
                        "status": [None, "paid", "open"],
                        "region": [None, "east", "west"],
                    }.get(column, [None, "x", "y", "duplicate"])
                    value = rng.choice(choices)
                elif column == "quantity":
                    value = rng.choice([0, 1, 2, 3])
                else:
                    value = rng.choice([None, 0, 0, -4, 1, 3, 8, 25])
                    if value is not None and dtype != "integer" and rng.choice([False, True]):
                        value += rng.choice([0.25, 0.5, 0.75])
                row.append(value)
            rows.append(row)
        table["rows"] = rows

    # Assign foreign-key tuples together after all parent populations exist.
    # Repeated references, absent parents and null keys remain valid data.
    for model in result.models:
        for relationship in model.get("relationships", []):
            target = models_by_name[relationship.get("target_model", relationship["name"])]
            parent, child = (target, model) if relationship["type"] == "many_to_one" else (model, target)
            foreign = relationship["foreign_key"]
            foreign = [foreign] if isinstance(foreign, str) else foreign
            primary = relationship.get("primary_key") or parent["primary_key"]
            primary = [primary] if isinstance(primary, str) else primary
            parent_table = table_by_name[parent["table"]]
            child_table = table_by_name[child["table"]]
            parent_positions = [
                next(i for i, c in enumerate(parent_table["columns"]) if c[0] == key) for key in primary
            ]
            child_positions = [next(i for i, c in enumerate(child_table["columns"]) if c[0] == key) for key in foreign]
            references = [tuple(row[i] for i in parent_positions) for row in parent_table["rows"]]
            choices = references + [tuple(None for _ in primary), tuple(999 for _ in primary)]
            for row in child_table["rows"]:
                values = rng.choice(choices)
                for position, value in zip(child_positions, values):
                    row[position] = value
    result.features = [
        feature for feature in result.features if feature not in {"empty_source", "null_values", "null_time"}
    ]
    if not result.tables[0]["rows"]:
        result.features.append("empty_source")
    if any(value is None for table in result.tables for row in table["rows"] for value in row):
        result.features.append("null_values")
    if any(
        row[position] is None
        for table in result.tables
        for position, (_, dtype) in enumerate(table["columns"])
        if dtype == "date"
        for row in table["rows"]
    ):
        result.features.append("null_time")
    return result


def population_cases(case: Case, count: int):
    """Yield distinct populations per immutable compiler input, reproducibly.

    Empty-source draws may repeat. Skip exact duplicate populations so requested
    volume never includes the same data twice for a model/query/schema input.
    The stored variant index identifies the actual RNG draw, including retries.
    """
    seen = set()
    variant = 0
    while len(seen) < count:
        candidate = data_variant(case, variant)
        variant += 1
        signature = json.dumps(candidate.tables, sort_keys=True, separators=(",", ":"))
        if signature not in seen:
            seen.add(signature)
            yield candidate
