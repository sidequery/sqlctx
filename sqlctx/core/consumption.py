"""Curated semantic consumption contracts."""

from collections.abc import Collection
from typing import Any

from pydantic import ConfigDict, Field, model_validator

from sqlctx.core.governance import GovernedObject
from sqlctx.runtime import native_authoring


def expression_field_references(
    expressions: Collection[str],
    base_model: str,
    *,
    graph_metrics: Collection[str] = (),
    graph_models: Collection[str] = (),
    order: bool = False,
) -> set[str]:
    """Extract and qualify semantic field references from SQL-like expressions."""
    if native_authoring():
        from sqlctx.core.native_consumption import bind_fields

        return bind_fields(expressions, base_model, graph_metrics, graph_models, order=order)[1]

    from sqlglot import exp, parse_one

    references: set[str] = set()
    semantic_tables = {base_model, *graph_models}
    for expression in expressions:
        wrapper_select: exp.Select | None = None
        if order:
            statement = parse_one(f"SELECT 1 ORDER BY {expression}")
            wrapper_select = statement if isinstance(statement, exp.Select) else None
            parsed = statement.args["order"]
        else:
            parsed = parse_one(expression)
        for column in parsed.find_all(exp.Column):
            select = column.find_ancestor(exp.Select)
            if select is not None and select is not wrapper_select and column.table not in semantic_tables:
                local_tables: set[str] = set()
                has_local_from = False
                current_select: exp.Select | None = select
                while current_select is not None and current_select is not wrapper_select:
                    if current_select.args.get("from_") or current_select.args.get("joins"):
                        has_local_from = True
                        for table in current_select.find_all(exp.Table):
                            if table.find_ancestor(exp.Select) is current_select:
                                local_tables.add(table.name)
                                local_tables.add(table.alias_or_name)
                    parent_select = current_select.find_ancestor(exp.Select)
                    current_select = parent_select if parent_select is not wrapper_select else None
                if not column.table:
                    # Only skip unqualified columns when an enclosing subquery actually
                    # introduces local FROM/JOIN relations; FROM-less correlated subqueries
                    # like `EXISTS (SELECT 1 WHERE secret = 'x')` still read the outer scope.
                    if has_local_from:
                        continue
                elif column.table in local_tables:
                    continue
            if column.table:
                references.add(f"{column.table}.{column.name}")
            elif column.name in graph_metrics:
                references.add(column.name)
            else:
                references.add(f"{base_model}.{column.name}")
    return references


def qualify_expression_fields(
    expressions: Collection[str],
    base_model: str,
    *,
    graph_metrics: Collection[str] = (),
) -> list[str]:
    """Qualify bare semantic fields in SQL-like contract expressions."""
    if native_authoring():
        from sqlctx.core.native_consumption import bind_fields

        return bind_fields(expressions, base_model, graph_metrics)[0]

    from sqlglot import exp, parse_one

    qualified: list[str] = []
    for expression in expressions:
        parsed = parse_one(expression)

        def qualify_column(node: exp.Expression) -> exp.Expression:
            if (
                not isinstance(node, exp.Column)
                or node.table
                or node.name in graph_metrics
                or node.find_ancestor(exp.Select, exp.Subquery) is not None
            ):
                return node
            result = node.copy()
            result.set("table", exp.to_identifier(base_model))
            return result

        qualified.append(parsed.transform(qualify_column).sql())
    return qualified


def qualify_order_by_fields(
    expressions: Collection[str],
    base_model: str,
    *,
    graph_metrics: Collection[str] = (),
) -> list[str]:
    """Qualify bare semantic fields while preserving ORDER BY direction."""
    if native_authoring():
        from sqlctx.core.native_consumption import bind_fields

        return bind_fields(expressions, base_model, graph_metrics, order=True)[0]

    from sqlglot import exp, parse_one

    qualified: list[str] = []
    for expression in expressions:
        statement = parse_one(f"SELECT 1 ORDER BY {expression}")
        ordered = statement.args["order"].expressions

        def qualify_column(node: exp.Expression) -> exp.Expression:
            if not isinstance(node, exp.Column) or node.table or node.name in graph_metrics:
                return node
            ancestor = node.find_ancestor(exp.Select, exp.Subquery)
            if ancestor is not None and ancestor is not statement:
                return node
            result = node.copy()
            result.set("table", exp.to_identifier(base_model))
            return result

        qualified.extend(item.copy().transform(qualify_column).sql() for item in ordered)
    return qualified


class Explore(GovernedObject):
    """Curated entrypoint over one or more models in the semantic graph.

    ``model`` names the base model. Allowed fields constrain callers, defaults
    populate omitted selections, and ``filters`` are mandatory for every query.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., description="Unique explore name")
    model: str = Field(..., description="Base model in the physical semantic graph")
    label: str | None = Field(None, description="Display label")
    description: str | None = Field(None, description="Human-readable description")
    allowed_dimensions: list[str] | None = Field(
        None, description="Dimension allowlist; null means every graph dimension is allowed"
    )
    allowed_metrics: list[str] | None = Field(
        None, description="Metric allowlist; null means every graph metric is allowed"
    )
    allowed_filter_fields: list[str] | None = Field(
        None, description="Field allowlist for caller-supplied filters; null means unrestricted"
    )
    allowed_order_by: list[str] | None = Field(
        None, description="Field allowlist for caller-supplied ordering; null means unrestricted"
    )
    default_dimensions: list[str] = Field(default_factory=list)
    default_metrics: list[str] = Field(default_factory=list)
    filters: list[str] = Field(default_factory=list, description="Mandatory filters applied to every query")
    default_filters: list[str] = Field(default_factory=list, description="Filters used when callers omit filters")
    default_order_by: list[str] = Field(default_factory=list)
    default_limit: int | None = Field(None, ge=0)
    max_limit: int | None = Field(None, ge=0)
    metadata: dict[str, Any] | None = Field(None, description="Source-adapter metadata for lossless round-tripping")

    @model_validator(mode="after")
    def validate_defaults(self) -> "Explore":
        def qualify(value: str) -> str:
            return value if "." in value else f"{self.model}.{value}"

        if self.allowed_dimensions is not None:
            allowed = {qualify(value) for value in self.allowed_dimensions}
            outside = sorted(value for value in self.default_dimensions if qualify(value) not in allowed)
            if outside:
                raise ValueError(f"default_dimensions are not allowed: {', '.join(outside)}")
        if self.allowed_metrics is not None:
            allowed = {qualify(value) for value in self.allowed_metrics}
            outside = sorted(value for value in self.default_metrics if qualify(value) not in allowed)
            if outside:
                raise ValueError(f"default_metrics are not allowed: {', '.join(outside)}")
        if self.allowed_filter_fields is not None:
            from sqlctx.core.template import is_sql_template

            # Parameter declarations may live in another file. Their rendered
            # defaults are checked against this allowlist during graph validation.
            static_filters = [sql for sql in self.default_filters if not is_sql_template(sql)]
            allowed = {qualify(value) for value in self.allowed_filter_fields}
            outside = sorted(expression_field_references(static_filters, self.model) - allowed)
            if outside:
                raise ValueError(f"default_filters reference fields that are not allowed: {', '.join(outside)}")
        if self.allowed_order_by is not None:
            allowed = {qualify(value) for value in self.allowed_order_by}
            outside = sorted(expression_field_references(self.default_order_by, self.model, order=True) - allowed)
            if outside:
                raise ValueError(f"default_order_by references fields that are not allowed: {', '.join(outside)}")
        if self.default_limit is not None and self.max_limit is not None and self.default_limit > self.max_limit:
            raise ValueError("default_limit cannot exceed max_limit")
        return self


# Hex and other tools call this concept a View. Keep one schema and two names.
View = Explore


class SavedQuery(GovernedObject):
    """Named, immutable structured semantic query."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., description="Unique saved-query name")
    explore: str | None = Field(None, description="Optional Explore contract governing this query")
    label: str | None = Field(None, description="Display label")
    description: str | None = Field(None, description="Human-readable description")
    dimensions: list[str] = Field(default_factory=list)
    metrics: list[str] = Field(default_factory=list)
    filters: list[str] = Field(default_factory=list)
    segments: list[str] = Field(default_factory=list)
    order_by: list[str] = Field(default_factory=list)
    limit: int | None = Field(None, ge=0)
    parameters: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = Field(None, description="Source-adapter metadata for lossless round-tripping")
