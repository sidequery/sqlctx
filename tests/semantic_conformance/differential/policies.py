"""Seeded policy and filtered aggregate cases with direct physical result queries."""

import random

from .harness import Case

FAMILIES = ("tenant_filters", "joined_policies")


def generate_case(seed: int, index: int, family: str, variant: int) -> Case:
    key = f"policies:{seed}:{index}:{family}"
    rng = random.Random(key)
    data = random.Random(f"{key}:rows:{variant}")
    tenant = rng.randint(1, 100)
    subject = rng.choice(["sam", "O'Brien", "a.b", "sales east"])
    status = rng.choice(["paid", "open"])
    floor = rng.randint(-5, 5)
    joined = family == "joined_policies"
    count = rng.choice(["count(2)", "count(1 + 0)", "sum(1)", "count(distinct 1)", "count(cast(null as integer))"])
    metric_filter = f"status = '{status}'"
    facts = {
        "name": "orders",
        "table": "policy_orders",
        "primary_key": "id",
        "dimensions": [
            {"name": "region", "type": "categorical"},
            {"name": "amount", "type": "numeric"},
            {"name": "status", "type": "categorical"},
        ],
        "metrics": [
            {"name": "selected", "sql": count, "sql_is_complete": True, "filters": [metric_filter]},
            {"name": "total", "agg": "sum", "sql": "amount"},
        ],
        "security": {"row_filters": ["tenant = {{ user.tenant }}", "actor = {{ user.actor }}"]},
        "invariant_filters": ["deleted = 0"],
        "required_filters": ["amount"],
    }
    rows = [
        [1, tenant, subject, 0, 1, "east", status, 50 + variant],
        [2, tenant, subject, 0, 2, "west", "void", 20],
        [3, tenant + 1, subject, 0, 1, "east", status, 10000],
        [4, tenant, "other", 0, 2, "east", status, 20000],
        [5, tenant, subject, 1, 3, "west", status, 40000],
        [6, tenant, subject, 0, 3, None, status, 30],
    ]
    for i in range(data.randrange(1, 14)):
        rows.append(
            [
                i + 7,
                data.choice([tenant, tenant + 1]),
                data.choice([subject, "other", None]),
                data.choice([0, 0, 1]),
                data.choice([1, 2, 3, None, 99]),
                data.choice(["east", "west", None]),
                data.choice(["open", "paid", None]),
                data.choice([None, -10, floor, 0, 4, 12]),
            ]
        )
    models = [facts]
    tables = [
        {
            "name": "policy_orders",
            "columns": [
                ["id", "integer"],
                ["tenant", "integer"],
                ["actor", "varchar"],
                ["deleted", "integer"],
                ["account_id", "integer"],
                ["region", "varchar"],
                ["status", "varchar"],
                ["amount", "integer"],
            ],
            "rows": rows,
        }
    ]
    source = "policy_orders o"
    group, physical = "orders.region", "o.region"
    if joined:
        facts["relationships"] = [{"name": "accounts", "type": "many_to_one", "foreign_key": "account_id"}]
        models.append(
            {
                "name": "accounts",
                "table": "policy_accounts",
                "primary_key": "id",
                "dimensions": [{"name": "region", "type": "categorical"}],
                "security": {"row_filters": ["tenant = {{ user.tenant }}"]},
            }
        )
        tables.append(
            {
                "name": "policy_accounts",
                "columns": [["id", "integer"], ["tenant", "integer"], ["region", "varchar"]],
                "rows": [[1, tenant, "north"], [2, tenant, "south"], [3, tenant + 1, "hidden"]],
            }
        )
        # A required row restriction on the joined model excludes unmatched facts.
        source += f" join policy_accounts a on a.id = o.account_id and a.tenant = {tenant}"
        group, physical = "accounts.region", "a.region"
    order = rng.choice(["asc nulls last", "desc nulls first"])
    query = {
        "dimensions": [group],
        "metrics": ["orders.selected", "orders.total"],
        "filters": [f"orders.amount >= {floor}"],
        "order_by": [f"{group} {order}"],
    }
    actor = subject.replace("'", "''")
    reference = f"""
        select {physical} as region, {count} filter (where {metric_filter}) as selected, sum(o.amount) as total
        from {source}
        where o.tenant = {tenant} and o.actor = '{actor}' and o.deleted = 0 and o.amount >= {floor}
        group by {physical} order by region {order}
    """
    return Case(
        seed=seed,
        index=index,
        family=family,
        models=models,
        metrics=[],
        query=query,
        tables=tables,
        features=[family, "invariant", "required_filter", f"complete:{count}"],
        data_variant=variant,
        reference_sql=reference,
        user_attributes={"tenant": tenant, "actor": subject},
        rewrite_shape=rng.choice(["direct", "cte"]),
    )
