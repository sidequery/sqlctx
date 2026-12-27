"""Snowflake Cortex Semantic Model adapter for importing/exporting semantic models."""

import re
from collections.abc import Callable, Iterable
from pathlib import Path

import sqlglot
import yaml
from sqlglot import exp

from sqlctx.adapters.base import (
    BaseAdapter,
    filtered_aggregate_sql,
    foreign_ratio_operands,
    graph_only_metric_names,
    reject_unsupported_export,
    strip_model_qualifier,
)
from sqlctx.core.dimension import Dimension
from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.relationship import Relationship
from sqlctx.core.segment import Segment
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import record_export_note, record_import_note
from sqlctx.sql.fragment import parse_sql_fragment, rewrite_sql_column_spans
from sqlctx.yaml_compat import safe_load as _yaml_safe_load


def _qualify_columns(sql_expr: str, qualifier: str = "{model}") -> str:
    """Add {model} qualifier to bare column names in SQL expression.

    Snowflake semantic model expressions use bare column names (e.g., "status = 'delivered'").
    sqlctx requires {model} placeholder for column references.

    Args:
        sql_expr: SQL expression with bare column names
        qualifier: Owning table name, or the native model placeholder

    Returns:
        SQL expression with {model}.column qualified references
    """
    if not sql_expr:
        return sql_expr

    def qualify(column: exp.Column, source: str) -> str | None:
        return f"{qualifier}.{source}" if len(column.parts) == 1 else None

    rewritten = rewrite_sql_column_spans(sql_expr, qualify, dialect="snowflake", mask_kinds={"placeholder"})
    return rewritten if rewritten is not None else sql_expr


_SIMPLE_AGGREGATES = {
    exp.Sum: "sum",
    exp.Count: "count",
    exp.Avg: "avg",
    exp.Min: "min",
    exp.Max: "max",
    exp.Median: "median",
}
_FACT_AGGREGATES = {*_SIMPLE_AGGREGATES.values(), "count_distinct"}


def _find_field(model: Model, column: exp.Column) -> Dimension | Metric | None:
    field = model.get_dimension(column.name) or model.get_metric(column.name)
    if field is None and not column.this.args.get("quoted"):
        return next(
            (f for f in [*model.dimensions, *model.metrics] if f.name.casefold() == column.name.casefold()),
            None,
        )
    return field


def _find_table(models: dict[str, Model], name: str) -> Model | None:
    return models.get(name) or next((m for m in models.values() if m.name.casefold() == name.casefold()), None)


def _bind_sql(field: Dimension | Metric, expanded: str, inputs: list[dict], *, qualified: bool) -> None:
    """Keep the vendor expression only while its native interpretation is unchanged."""
    if not field.sql or (expanded == field.sql and not qualified and not inputs):
        return
    field.metadata = field.metadata or {}
    field.metadata.setdefault("snowflake", {})["binding"] = {
        "source": field.sql,
        "expanded": expanded,
        "inputs": inputs,
    }
    field.sql = expanded


def _source_sql(field: Dimension | Metric, models: dict[str, Model]) -> str | None:
    binding = (field.metadata or {}).get("snowflake", {}).get("binding")
    if not binding or binding["expanded"] != field.sql:
        return None
    unchanged = True
    for item in binding["inputs"]:
        model = models.get(item["table"])
        if not model:
            return None
        source = model.get_dimension(item["name"]) or model.get_metric(item["name"])
        if not source:
            unchanged = False
            continue
        if source.sql != item["sql"]:
            unchanged = False
            # An expanded physical input cannot bypass a newly shadowing
            # logical field in Cortex. Re-emitting it would change results.
            tree = parse_sql_fragment(field.sql, "snowflake", mask_kinds={"placeholder"})
            if tree is not None and any(c.name.casefold() == source.name.casefold() for c in tree.find_all(exp.Column)):
                raise ValueError(
                    f"Snowflake field {field.name} would rebind the edited input {model.name}.{source.name}"
                )
        if "agg" in item and (not isinstance(source, Metric) or source.agg != item["agg"] or source.filters):
            unchanged = False
    return binding["source"] if unchanged else None


def _resolve_row_definitions(model: Model) -> None:
    """Resolve local fact and dimension chains in dependency order, including forward references."""
    resolved = set()
    visiting = set()

    def expand(field: Dimension | Metric) -> None:
        if not field.sql or field.name in resolved:
            return
        if field.name in visiting:
            raise ValueError(f"Cyclic Snowflake row expression at {model.name}.{field.name}")
        visiting.add(field.name)
        inputs = []
        qualified = False

        def resolve(column: exp.Column, source: str) -> str | None:
            nonlocal qualified
            if column.table:
                qualified = True
            if column.table and column.table.casefold() != model.name.casefold():
                return None
            dependency = _find_field(model, column)
            # Snowflake resolves a field's reference to itself to its base column.
            if dependency is None or dependency is field:
                return None
            expand(dependency)
            inputs.append({"table": model.name, "name": dependency.name, "sql": dependency.sql})
            if not dependency.sql or dependency.sql == dependency.name:
                return None
            return f"({dependency.sql})"

        expanded = rewrite_sql_column_spans(field.sql, resolve, dialect="snowflake")
        _bind_sql(field, expanded or field.sql, inputs, qualified=qualified)
        visiting.remove(field.name)
        resolved.add(field.name)

    for field in [*model.dimensions, *model.metrics]:
        expand(field)


def _expand_filter_sql(expr: str, model: Model) -> str:
    """Bind a table filter to the current physical row expressions."""

    def resolve_segment(column: exp.Column, source: str) -> str | None:
        if column.table and column.table.casefold() != model.name.casefold():
            return None
        dependency = _find_field(model, column)
        if dependency is None or not dependency.sql or dependency.sql == dependency.name:
            return None
        if isinstance(dependency, Metric) and (dependency.metadata or {}).get("snowflake", {}).get("source_metric"):
            return None
        return f"({dependency.sql})"

    return rewrite_sql_column_spans(expr, resolve_segment, dialect="snowflake") or expr


def _simple_aggregate(sql_expr: str) -> tuple[str, str] | None:
    """Return an outer aggregate and its source argument, if the whole expression is one."""
    tree = parse_sql_fragment(sql_expr, "snowflake")
    if tree is None:
        return None
    for count in tree.find_all(exp.Count):
        # COUNT(t.*) skips rows with any null column. COUNT(*) includes them.
        # Without the physical schema we cannot lower that distinction safely.
        if any(isinstance(column.this, exp.Star) and column.table for column in count.find_all(exp.Column)):
            raise ValueError("Snowflake COUNT with a qualified wildcard requires explicit input columns")
    agg = next((name for node_type, name in _SIMPLE_AGGREGATES.items() if isinstance(tree, node_type)), None)
    if agg is None:
        return None
    try:
        tokens = sqlglot.tokenize(sql_expr, dialect="snowflake")
    except Exception:
        return None
    if len(tokens) < 4 or tokens[1].token_type != sqlglot.tokens.TokenType.L_PAREN:
        return None
    if tokens[-1].token_type != sqlglot.tokens.TokenType.R_PAREN:
        return None
    # A simple measure projects exactly one row expression. Keep other
    # aggregate forms intact, including comments that need their final newline.
    if (
        tree.expressions
        or any(token.comments for token in tokens)
        or tokens[2].token_type == sqlglot.tokens.TokenType.ALL
    ):
        return None

    argument_start = tokens[2].start
    if isinstance(tree.this, exp.Distinct):
        if not isinstance(tree, exp.Count) or len(tree.this.expressions) != 1:
            return None
        if tokens[2].token_type != sqlglot.tokens.TokenType.DISTINCT:
            return None
        agg = "count_distinct"
        argument_start = tokens[3].start
    return agg, sql_expr[argument_start : tokens[-1].start].strip()


class SnowflakeAdapter(BaseAdapter):
    """Adapter for importing/exporting Snowflake Cortex Semantic Models.

    Transforms Snowflake Cortex Analyst semantic model definitions into sqlctx format:
    - tables -> Models
    - dimensions -> Dimensions (categorical)
    - time_dimensions -> Dimensions (time)
    - facts (a.k.a. legacy `measures`) -> Metrics (with default_aggregation)
    - metrics -> Metrics (derived, table-scoped aggregations)
    - relationships -> Relationships
    - filters -> Segments

    Also imports newer Cortex Analyst spec features:
    - `synonyms` on dimensions/facts/measures/metrics
    - `sample_values` and `cortex_search_service` / `cortex_search_service_name` on dimensions
    - top-level `verified_queries`, `custom_instructions`, `module_custom_instructions`
    - per-field keys preserved in metadata: access_modifier, is_enum, unique, labels,
      tags, non_additive_dimensions, using_relationships

    Reference: https://docs.snowflake.com/en/user-guide/views-semantic/semantic-view-yaml-spec
    """

    def parse(self, source: str | Path) -> SemanticGraph:
        """Parse Snowflake semantic model YAML files into semantic graph.

        Args:
            source: Path to YAML file or directory containing semantic model definitions

        Returns:
            Semantic graph with imported models and metrics
        """
        source_path = Path(source)
        if not source_path.is_dir():
            return self.parse_files([source_path])

        graph = self.parse_files(sorted([*source_path.rglob("*.yml"), *source_path.rglob("*.yaml")]))
        # Only a complete directory parse can conclude a referenced table is
        # absent. Keep its metrics at view scope rather than losing them.
        pending = getattr(graph, "_pending_table_metrics", [])
        for _table_name, metric in pending:
            self._add_view_metric(graph, metric)
        pending.clear()
        return graph

    def parse_files(self, files: Iterable[Path]) -> SemanticGraph:
        """Load a selected Cortex project, deferring references to other formats."""
        graph = SemanticGraph()

        # Top-level metrics and relationships are resolved after every file's tables
        # are loaded, so a metric or relationship referencing a table defined in a
        # later file still resolves regardless of directory traversal order.
        deferred_metrics: list[tuple[Path, dict]] = []
        deferred_relationships: list[dict] = []
        for path in files:
            self._parse_file(path, graph, deferred_metrics, deferred_relationships)

        self._apply_relationships(deferred_relationships, graph)
        self._apply_top_level_metrics(deferred_metrics, graph)

        return graph

    @staticmethod
    def resolve_pending_table_metrics(
        models: dict, pending_metrics: list, *, on_error: Callable[[Metric, ValueError], None] | None = None
    ) -> None:
        """Attach pending metrics that reference a now-loaded table.

        A top-level metric with ``table: orders`` can reference a table from
        a separate project, so it is collected as a ``(table_name, Metric)`` pending entry. Once
        every file's models are loaded, attach each to its table and re-qualify its
        expression with the ``{model}`` placeholder. Pending entries are a list (not
        a name-keyed map) so same-named scoped metrics on different tables do not
        overwrite one another. Unresolved entries are left in place. A best-effort
        loader can report individual failures via on_error and retain valid siblings.
        """
        remaining = []
        attached = []
        for table_name, metric in pending_metrics:
            model = _find_table(models, table_name)
            if model is None:
                remaining.append((table_name, metric))
                continue
            if metric.type == "derived" and metric.sql:
                metric.sql = _qualify_columns(metric.sql)
            try:
                SnowflakeAdapter._add_table_metric(model, metric)
            except ValueError as error:
                if on_error is None:
                    raise
                on_error(metric, error)
                continue
            attached.append((model, metric))
        for model, metric in sorted(attached, key=lambda item: not item[1].agg):
            try:
                SnowflakeAdapter._bind_row_fields(metric, owner=model)
            except ValueError as error:
                if on_error is None:
                    raise
                model.metrics.remove(metric)
                on_error(metric, error)
        pending_metrics[:] = remaining

    @staticmethod
    def _add_view_metric(graph: SemanticGraph, metric: Metric) -> None:
        if any(name.casefold() == metric.name.casefold() for name in graph.metrics):
            raise ValueError(f"Duplicate Snowflake view metric {metric.name!r}")
        owner = SnowflakeAdapter._bind_row_fields(metric, models=graph.models)
        graph.add_metric(metric, model_name=owner)

    @staticmethod
    def _add_table_metric(model: Model, metric: Metric) -> None:
        if any(existing.name.casefold() == metric.name.casefold() for existing in model.metrics):
            raise ValueError(f"Duplicate Snowflake table metric {model.name}.{metric.name}")
        model.metrics.append(metric)

    @staticmethod
    def _bind_row_fields(
        metric: Metric, *, owner: Model | None = None, models: dict[str, Model] | None = None
    ) -> str | None:
        """Resolve logical fields inside aggregates against their physical row expressions."""
        if not metric.sql:
            return None
        inputs = []
        referenced = set()
        foreign = False
        formula = False
        qualified = False

        def resolve(column: exp.Column, source: str) -> str | None:
            nonlocal foreign, formula, qualified
            if column.table and not source.startswith("{model}."):
                qualified = True
            model = owner
            if model is None and models and column.table:
                model = models.get(column.table) if column.parts[-2].quoted else _find_table(models, column.table)
            if model is None or len(column.parts) > 2:
                foreign = True
                return None
            if column.table and not source.startswith("{model}.") and column.table.casefold() != model.name.casefold():
                foreign = True
                return None
            field = _find_field(model, column)
            if not metric.agg and not column.find_ancestor(exp.AggFunc):
                # Formula dependencies use real model names, never the physical
                # row placeholder. This also handles a forward reference.
                if owner and isinstance(field, Metric) and column.root().find(exp.AggFunc):
                    # Native inline aggregates already contain complete SQL.
                    # A referenced measure must contribute its aggregate here,
                    # not the underlying row value.
                    if not field.agg or field.filters:
                        raise ValueError(
                            f"Cannot combine Snowflake metric {model.name}.{field.name} with inline aggregates"
                        )
                    inputs.append({"table": model.name, "name": field.name, "sql": field.sql, "agg": field.agg})
                    referenced.add(model.name)
                    return f"({_qualify_columns(field.to_sql())})"
                formula = True
                name = field.name if isinstance(field, Metric) else column.this
                return exp.column(name, table=model.name).sql(dialect="snowflake")
            referenced.add(model.name)
            if isinstance(field, Metric) and (
                field.type or (field.metadata or {}).get("snowflake", {}).get("source_metric")
            ):
                return None
            if field:
                inputs.append({"table": model.name, "name": field.name, "sql": field.sql})
            if field is None or not field.sql or field.sql == field.name:
                if column.table and not source.startswith("{model}.") and column.table != model.name:
                    return exp.column(column.this, table=model.name).sql(dialect="snowflake")
                return None
            if owner is None:
                expression = _qualify_columns(field.sql, exp.to_identifier(model.name).sql(dialect="snowflake"))
            else:
                expression = field.sql if metric.agg else _qualify_columns(field.sql)
            return f"({expression})"

        expanded = rewrite_sql_column_spans(metric.sql, resolve, dialect="snowflake", mask_kinds={"placeholder"})
        _bind_sql(metric, expanded or metric.sql, inputs, qualified=qualified)
        if inputs and not foreign and not formula and len(referenced) == 1:
            # Once expanded, these are physical rows. Do not apply an identically
            # named logical calculation a second time in the query planner.
            if not metric.agg:
                metric.sql_is_complete = True
            return next(iter(referenced))
        return None

    def _apply_top_level_metrics(self, metric_defs: list[tuple[Path, dict]], graph: SemanticGraph) -> None:
        """Attach collected top-level metrics once all tables are loaded."""
        view_metrics = []
        for path, metric_def in metric_defs:
            table_name = metric_def.get("table")
            owner = _find_table(graph.models, table_name) if table_name else None
            # Only resolved table metrics can qualify bare references right away.
            metric = self._parse_metric(metric_def, qualify=owner is not None, table_name=table_name)
            if metric is None:
                continue
            metric._source_file = str(path)
            if owner:
                self._add_table_metric(owner, metric)
            elif table_name:
                if not hasattr(graph, "_pending_table_metrics"):
                    graph._pending_table_metrics = []
                graph._pending_table_metrics.append((table_name, metric))
            else:
                view_metrics.append(metric)

        # A formula can reference a metric later in its table or a sidecar.
        # Bind simple inputs before formulas that may inline their aggregates.
        for model in graph.models.values():
            for metric in sorted(model.metrics, key=lambda item: not item.agg):
                if (metric.metadata or {}).get("snowflake", {}).get("source_metric"):
                    self._bind_row_fields(metric, owner=model)
        for metric in view_metrics:
            self._add_view_metric(graph, metric)

    def _parse_file(
        self,
        file_path: Path,
        graph: SemanticGraph,
        deferred_metrics: list[tuple[Path, dict]],
        deferred_relationships: list[dict],
    ) -> None:
        """Parse a single Snowflake semantic model YAML file.

        Args:
            file_path: Path to YAML file
            graph: Semantic graph to add models/metrics to
            deferred_metrics: Accumulator for top-level metric definitions, resolved
                after every file's tables are loaded.
            deferred_relationships: Accumulator for top-level relationship
                definitions, applied after every file's tables are loaded.
        """
        with open(file_path) as f:
            data = _yaml_safe_load(f)

        if not data:
            return

        # Snowflake semantic model has top-level "name" and "tables" keys
        # Each table becomes a Model in sqlctx
        tables = data.get("tables") or []

        for table_def in tables:
            model = self._parse_table(table_def)
            if model:
                model._source_file = str(file_path)
                for metric in model.metrics:
                    metric._source_file = str(file_path)
                graph.add_model(model)

        # Defer relationships (defined at the semantic-model level) until all files'
        # tables are loaded so they resolve regardless of traversal order.
        deferred_relationships.extend(data.get("relationships") or [])

        # Defer top-level metrics (semantic-model-scoped metrics referencing tables)
        # until all files are parsed, so a metric whose table lives in a later file
        # still attaches correctly regardless of traversal order.
        deferred_metrics.extend((file_path, definition) for definition in data.get("metrics") or [])

        # Parse top-level Cortex Analyst sections onto the graph.
        self._apply_top_level_sections(data, graph)

    def _parse_table(self, table_def: dict) -> Model | None:
        """Parse Snowflake table definition into Model.

        Args:
            table_def: Table definition dictionary

        Returns:
            Model instance or None
        """
        name = table_def.get("name")
        if not name:
            return None

        # Get physical table reference
        base_table = table_def.get("base_table", {})
        database = base_table.get("database", "")
        schema = base_table.get("schema", "")
        table = base_table.get("table", "")

        # Build fully qualified table name
        table_name = None
        if table:
            parts = [p for p in [database, schema, table] if p]
            table_name = ".".join(parts)

        # Parse primary key
        primary_key_def = table_def.get("primary_key", {})
        primary_key_columns = primary_key_def.get("columns") or []
        primary_key = self._key_value(primary_key_columns)

        # Parse dimensions (categorical attributes)
        dimensions = []
        for dim_def in table_def.get("dimensions") or []:
            dim = self._parse_dimension(dim_def)
            if dim:
                dimensions.append(dim)

        # Parse time dimensions
        for time_dim_def in table_def.get("time_dimensions") or []:
            dim = self._parse_time_dimension(time_dim_def)
            if dim:
                dimensions.append(dim)

        # Parse facts (row-level measures with default aggregation).
        # Cortex Analyst's table-level `measures:` key is a legacy alias of `facts:`;
        # accept both so current Cortex Analyst files import without silent data loss.
        metrics = []
        for fact_def in (table_def.get("facts") or []) + (table_def.get("measures") or []):
            metric = self._parse_fact(fact_def, table_name=name)
            if metric:
                metrics.append(metric)

        seen_names = set()
        for metric in metrics:
            if metric.name.casefold() in seen_names:
                raise ValueError(f"Duplicate Snowflake table metric {name}.{metric.name}")
            seen_names.add(metric.name.casefold())

        metadata = self._collect_metadata(table_def, ("synonyms",)) or {"snowflake": {}}
        if base_table and not base_table.get("definition"):
            metadata["snowflake"]["base_table"] = dict(base_table)
            metadata["snowflake"]["source_table"] = table_name

        unique_keys = [key["columns"] for key in table_def.get("unique_keys") or []]
        for field in [*dimensions, *metrics]:
            if (field.metadata or {}).get("snowflake", {}).get("unique") and [field.name] not in unique_keys:
                unique_keys.append([field.name])

        model = Model(
            name=name,
            table=table_name,
            sql=base_table.get("definition"),
            metadata=metadata,
            description=table_def.get("description"),
            primary_key=primary_key,
            unique_keys=unique_keys or None,
            dimensions=dimensions,
            metrics=metrics,
        )
        _resolve_row_definitions(model)
        for filter_def in table_def.get("filters") or []:
            segment = self._parse_filter(filter_def, model)
            if segment:
                model.segments.append(segment)
                # Segment has no metadata slot. Keep the authored SQL on its
                # owner and verify the binding against current fields on export.
                model.metadata["snowflake"].setdefault("filter_sources", {})[segment.name] = filter_def["expr"]
        for metric_def in table_def.get("metrics") or []:
            metric = self._parse_metric(metric_def, table_name=name)
            if metric:
                self._add_table_metric(model, metric)
        return model

    @staticmethod
    def _key_value(columns: list[str]) -> str | list[str] | None:
        return columns[0] if len(columns) == 1 else columns or None

    @staticmethod
    def _dimension_type(data_type: str) -> str:
        base_type = re.split(r"[\s(]", data_type.strip().upper(), maxsplit=1)[0]
        if base_type in {
            "NUMBER",
            "INT",
            "INTEGER",
            "BIGINT",
            "SMALLINT",
            "TINYINT",
            "BYTEINT",
            "FLOAT",
            "FLOAT4",
            "FLOAT8",
            "REAL",
            "DECIMAL",
            "DEC",
            "NUMERIC",
            "DOUBLE",
        }:
            return "numeric"
        if base_type in {"BOOLEAN", "BOOL"}:
            return "boolean"
        if base_type in {"DATE", "TIME", "DATETIME", "TIMESTAMP", "TIMESTAMP_NTZ", "TIMESTAMP_LTZ", "TIMESTAMP_TZ"}:
            return "time"
        return "categorical"

    def _export_data_type(self, dim: Dimension, default: str) -> str:
        source = (dim.metadata or {}).get("snowflake", {})
        original = source.get("data_type")
        logical = {
            "String": "TEXT",
            "Integer": "NUMBER(38,0)",
            "Decimal": "NUMBER",
            "Float": "FLOAT",
            "Boolean": "BOOLEAN",
            "Date": "DATE",
            "Time": "TIME",
            "DateTime": "TIMESTAMP_NTZ",
            "DateTimeTz": "TIMESTAMP_TZ",
        }.get(dim.logical_data_type)
        # A time role is independent of storage type (e.g. an integer year).
        if logical and (
            self._dimension_type(logical) == dim.type
            or (dim.declared_is_time is True and dim.type == "time")
            or (dim.declared_is_time is False and dim.type == "categorical" and self._dimension_type(logical) == "time")
        ):
            return logical
        if original and source.get("dimension_section") == "time_dimensions" and dim.type == "time":
            return original
        return original if original and self._dimension_type(original) == dim.type else default

    def _parse_dimension(self, dim_def: dict) -> Dimension | None:
        """Parse Snowflake dimension into sqlctx dimension.

        Args:
            dim_def: Dimension definition dictionary

        Returns:
            Dimension instance or None
        """
        name = dim_def.get("name")
        if not name:
            return None

        dim_type = self._dimension_type(dim_def.get("data_type") or "TEXT")
        metadata = self._dimension_metadata(dim_def)
        if not dim_def.get("data_type"):
            metadata = metadata or {"snowflake": {}}
            metadata["snowflake"]["implicit_data_type"] = dim_type
        if dim_type == "time":
            metadata = metadata or {"snowflake": {}}
            metadata["snowflake"]["dimension_section"] = "dimensions"

        return Dimension(
            name=name,
            type=dim_type,
            sql=dim_def.get("expr"),
            description=dim_def.get("description"),
            synonyms=dim_def.get("synonyms"),
            sample_values=self._sample_values(dim_def),
            cortex_search_service_name=self._cortex_search_service_name(dim_def),
            metadata=metadata,
            public=self._public_from_access_modifier(dim_def),
        )

    def _parse_time_dimension(self, dim_def: dict) -> Dimension | None:
        """Parse Snowflake time dimension into sqlctx dimension.

        Args:
            dim_def: Time dimension definition dictionary

        Returns:
            Dimension instance or None
        """
        name = dim_def.get("name")
        if not name:
            return None

        metadata = self._dimension_metadata(dim_def)
        storage = dim_def.get("data_type")
        granularity = None
        if not storage:
            metadata = metadata or {"snowflake": {}}
            metadata["snowflake"]["implicit_data_type"] = "time"
        elif self._dimension_type(storage) != "time":
            metadata["snowflake"]["dimension_section"] = "time_dimensions"
        elif storage.split("(")[0].strip().upper() != "TIME":
            # Only date-bearing values support the default daily truncation.
            granularity = "day"
        return Dimension(
            name=name,
            type="time",
            sql=dim_def.get("expr"),
            description=dim_def.get("description"),
            granularity=granularity,
            synonyms=dim_def.get("synonyms"),
            sample_values=self._sample_values(dim_def),
            cortex_search_service_name=self._cortex_search_service_name(dim_def),
            metadata=metadata,
            public=self._public_from_access_modifier(dim_def),
        )

    def _parse_fact(self, fact_def: dict, *, table_name: str | None = None) -> Metric | None:
        """Parse Snowflake fact into sqlctx metric.

        Facts are row-level numerical values with a default aggregation.

        Args:
            fact_def: Fact definition dictionary
            table_name: Owning logical table

        Returns:
            Metric instance or None
        """
        name = fact_def.get("name")
        if not name:
            return None

        # Map Snowflake default_aggregation to sqlctx agg
        declared = fact_def.get("default_aggregation")
        default_agg = "sum" if declared is None else str(declared).lower()
        agg = "avg" if default_agg == "average" else default_agg
        if agg not in _FACT_AGGREGATES:
            raise ValueError(f"Unsupported Snowflake default_aggregation {default_agg!r} on fact {name!r}")
        metadata = self._measure_metadata(fact_def) or {"snowflake": {}}
        # A fact with no declared default still needs a runtime aggregation.
        # Keep that inference local unless the user changes the aggregation.
        if declared is None:
            metadata["snowflake"]["implicit_default_aggregation"] = True
        if not fact_def.get("data_type"):
            metadata["snowflake"]["implicit_data_type"] = True

        non_add_dim, non_add_win, non_add_groupings = self._parse_non_additive_dimensions(
            fact_def.get("non_additive_dimensions"), table_name
        )

        return Metric(
            name=name,
            agg=agg,
            sql=fact_def.get("expr"),
            description=fact_def.get("description"),
            synonyms=fact_def.get("synonyms"),
            non_additive_dimension=non_add_dim,
            non_additive_window=non_add_win,
            non_additive_window_groupings=non_add_groupings,
            metadata=metadata,
            public=self._public_from_access_modifier(fact_def),
        )

    def _parse_metric(self, metric_def: dict, qualify: bool = True, *, table_name: str | None = None) -> Metric | None:
        """Parse Snowflake metric into sqlctx metric.

        Metrics in Snowflake are table-scoped aggregations (already contain aggregate functions).

        Args:
            metric_def: Metric definition dictionary
            table_name: Owning logical table, if known
            qualify: When True (table-scoped metrics), bare column references in
                complex/derived expressions are qualified with the {model}
                placeholder. When False (graph-level metrics), the expression is
                left as-is because it already uses ``model.field`` references that
                must not be rewritten.

        Returns:
            Metric instance or None
        """
        name = metric_def.get("name")
        if not name:
            return None

        expr = metric_def.get("expr", "")
        non_add_dim, non_add_win, non_add_groupings = self._parse_non_additive_dimensions(
            metric_def.get("non_additive_dimensions"), table_name
        )
        if metric_def.get("using_relationships"):
            record_import_note(
                "using_relationships",
                f"Snowflake metric '{name}' declares using_relationships={metric_def['using_relationships']!r}; "
                "explicit relationship-path routing is preserved for export only and not enforced at execution",
                severity="unsupported",
                source="snowflake",
            )

        simple_aggregate = _simple_aggregate(expr)
        if simple_aggregate is not None:
            agg_func, inner_expr = simple_aggregate
            return Metric(
                name=name,
                agg=agg_func,
                sql=inner_expr,
                description=metric_def.get("description"),
                synonyms=metric_def.get("synonyms"),
                non_additive_dimension=non_add_dim,
                non_additive_window=non_add_win,
                non_additive_window_groupings=non_add_groupings,
                metadata=self._metric_metadata(metric_def),
                public=self._public_from_access_modifier(metric_def),
            )

        # Complex expression (multiple aggregations or couldn't parse simple one)
        # Mark as derived. Table-scoped metrics qualify bare column references with
        # the {model} placeholder; graph-level metrics already use `model.field`
        # references and must be left untouched.
        derived_expr = _qualify_columns(expr) if qualify else expr
        return Metric(
            name=name,
            type="derived",
            sql=derived_expr,
            description=metric_def.get("description"),
            synonyms=metric_def.get("synonyms"),
            non_additive_dimension=non_add_dim,
            non_additive_window=non_add_win,
            non_additive_window_groupings=non_add_groupings,
            metadata=self._metric_metadata(metric_def),
            public=self._public_from_access_modifier(metric_def),
        )

    @staticmethod
    def _parse_non_additive_dimensions(raw, table_name: str | None) -> tuple[str | None, str, list[str] | None]:
        """The runtime can snapshot on exactly one dimension of the owning table."""
        if raw is None or raw == []:
            return None, "max", None
        if not isinstance(raw, list) or len(raw) != 1:
            raise ValueError("Snowflake non_additive_dimensions requires exactly one dimension")
        item = raw[0]
        if isinstance(item, str):
            item = {"dimension": item}
        if not isinstance(item, dict):
            raise ValueError("Invalid Snowflake non_additive_dimensions entry")

        owner = item.get("table")
        if not table_name or (owner is not None and str(owner).casefold() != table_name.casefold()):
            raise ValueError("Snowflake non_additive_dimensions requires a dimension on the owning table")
        name = item.get("dimension") or item.get("name")
        if not isinstance(name, str) or not name.strip() or "." in name:
            raise ValueError("Snowflake non_additive_dimensions requires a local dimension name")
        choice = str(item.get("window_choice") or "max").strip().lower()
        if choice not in {"min", "max"}:
            raise ValueError(f"Unsupported Snowflake non_additive_dimensions window_choice {choice!r}")
        groupings_raw = item.get("window_groupings") or item.get("groupings")
        groupings = [str(g) for g in groupings_raw if g] if isinstance(groupings_raw, list) else None
        return name.strip(), choice, groupings or None

    @staticmethod
    def _cortex_search_service_name(dim_def: dict) -> str | None:
        """Resolve the linked Cortex Search service name for a dimension.

        Supports both the legacy flat ``cortex_search_service_name`` string and
        the newer nested ``cortex_search_service`` object (``{service, ...}``).
        """
        flat = dim_def.get("cortex_search_service_name")
        if flat:
            return flat
        nested = dim_def.get("cortex_search_service")
        if isinstance(nested, dict):
            return nested.get("service")
        if isinstance(nested, str):
            return nested
        return None

    @staticmethod
    def _public_from_access_modifier(definition: dict) -> bool:
        """Map Snowflake ``access_modifier`` onto sqlctx visibility (case-insensitive).

        Snowflake uses ``private_access`` (or ``PRIVATE_ACCESS``) for hidden helper
        fields. The original modifier is still preserved in metadata, but reflect
        it on ``public`` so CLI ``info``/catalog and visibility enforcement treat
        the field as non-public.
        """
        modifier = definition.get("access_modifier")
        return not (isinstance(modifier, str) and modifier.strip().lower() == "private_access")

    @staticmethod
    def _sample_values(dim_def: dict) -> list[str] | None:
        """Coerce Snowflake ``sample_values`` to strings.

        Snowflake documents ``sample_values`` as raw column values, so numeric or
        time dimensions can legally contain unquoted YAML scalars (e.g.
        ``sample_values: [1001, 1002]``). ``Dimension.sample_values`` is typed as
        ``list[str]``, so coerce any scalar to ``str`` to avoid rejecting valid
        Cortex files.
        """
        values = dim_def.get("sample_values")
        if values is None:
            return None
        return [str(value) for value in values]

    @staticmethod
    def _collect_metadata(definition: dict, keys: tuple[str, ...]) -> dict | None:
        """Preserve newer Cortex Analyst per-field keys under a snowflake namespace."""
        extra = {key: definition[key] for key in keys if definition.get(key) is not None}
        if not extra:
            return None
        return {"snowflake": extra}

    def _dimension_metadata(self, dim_def: dict) -> dict | None:
        return self._collect_metadata(
            dim_def,
            ("data_type", "unique", "is_enum", "access_modifier", "labels", "tags", "cortex_search_service"),
        )

    def _measure_metadata(self, measure_def: dict) -> dict | None:
        return self._collect_metadata(
            measure_def,
            (
                "data_type",
                "unique",
                "sample_values",
                "access_modifier",
                "is_enum",
                "labels",
                "tags",
                "non_additive_dimensions",
            ),
        )

    def _metric_metadata(self, metric_def: dict) -> dict:
        metadata = self._collect_metadata(
            metric_def,
            ("data_type", "access_modifier", "labels", "tags", "non_additive_dimensions", "using_relationships"),
        ) or {"snowflake": {}}
        metadata["snowflake"]["source_metric"] = True
        return metadata

    @staticmethod
    def _apply_top_level_sections(data: dict, graph: SemanticGraph) -> None:
        """Attach top-level Cortex Analyst sections to the graph.

        Cortex Analyst defines several semantic-model-level sections that have no
        direct sqlctx equivalent. We expose them both as direct attributes on
        the graph (for ergonomic access) and inside ``graph.metadata`` so they
        survive serialization.
        """
        verified_queries = data.get("verified_queries") or []
        custom_instructions = data.get("custom_instructions")
        module_custom_instructions = data.get("module_custom_instructions")

        # Accumulate verified queries across files in a directory parse.
        existing = list(getattr(graph, "verified_queries", []) or [])
        existing.extend(verified_queries)
        graph.verified_queries = existing

        if custom_instructions is not None:
            graph.custom_instructions = custom_instructions
        elif not hasattr(graph, "custom_instructions"):
            graph.custom_instructions = None

        if module_custom_instructions is not None:
            existing_mci = getattr(graph, "module_custom_instructions", None)
            if isinstance(existing_mci, dict) and isinstance(module_custom_instructions, dict):
                # Accumulate module instruction keys across files in a directory
                # parse instead of overwriting with the last file's value.
                graph.module_custom_instructions = {**existing_mci, **module_custom_instructions}
            else:
                graph.module_custom_instructions = module_custom_instructions
        elif not hasattr(graph, "module_custom_instructions"):
            graph.module_custom_instructions = None

        snowflake_meta = graph.metadata.setdefault("snowflake", {})
        for key in ("name", "description"):
            if data.get(key) is not None:
                snowflake_meta.setdefault(key, data[key])
        if existing:
            snowflake_meta["verified_queries"] = existing
        if graph.custom_instructions is not None:
            snowflake_meta["custom_instructions"] = graph.custom_instructions
        if graph.module_custom_instructions is not None:
            snowflake_meta["module_custom_instructions"] = graph.module_custom_instructions

    def _parse_filter(self, filter_def: dict, model: Model) -> Segment | None:
        """Parse Snowflake filter into sqlctx segment.

        Snowflake filters use bare column names (e.g., "status = 'delivered'").
        sqlctx segments require {model} placeholder for column references.

        Args:
            filter_def: Filter definition dictionary
            model: Owning table

        Returns:
            Segment instance or None
        """
        name = filter_def.get("name")
        expr = filter_def.get("expr")

        if not name or not expr:
            return None

        # Qualify bare column references with {model} placeholder
        qualified_expr = _qualify_columns(_expand_filter_sql(expr, model))

        return Segment(
            name=name,
            sql=qualified_expr,
            description=filter_def.get("description"),
        )

    def _parse_relationship(self, rel_def: dict) -> tuple[str, Relationship]:
        """Validate both direct and deferred joins before they can be discarded or shortened."""
        left_table = rel_def.get("left_table")
        right_table = rel_def.get("right_table")
        if not left_table or not right_table:
            raise ValueError("Snowflake relationship requires left_table and right_table")
        columns = rel_def.get("relationship_columns")
        if (
            not isinstance(columns, list)
            or not columns
            or any(
                not isinstance(pair, dict)
                or any(
                    not isinstance(pair.get(key), str) or not pair[key].strip()
                    for key in ("left_column", "right_column")
                )
                for pair in columns
            )
        ):
            raise ValueError(
                f"Snowflake relationship {left_table} to {right_table} requires complete relationship_columns pairs"
            )
        left = self._key_value([pair["left_column"] for pair in columns])
        right = self._key_value([pair["right_column"] for pair in columns])
        rel_type = rel_def.get("relationship_type", "many_to_one")
        if rel_type not in {"many_to_one", "one_to_one", "one_to_many"}:
            raise ValueError(f"Unsupported Snowflake relationship_type {rel_type!r}")
        join_type = rel_def.get("join_type", "left_outer")
        if join_type not in {"left_outer", "inner"}:
            raise ValueError(f"Unsupported Snowflake join_type {join_type!r}")

        # Metrics can reference this name via using_relationships. The native
        # relationship name already identifies the target model.
        source: dict = {"source_join_type": join_type}
        if rel_def.get("name"):
            source["name"] = rel_def["name"]
        if "relationship_type" not in rel_def:
            source["implicit_relationship_type"] = True
        metadata: dict = {"snowflake": source, "join_type": join_type}
        if "join_type" in rel_def:
            metadata["bsl_how"] = join_type.removesuffix("_outer")
        else:
            source["implicit_join_type"] = True

        reversed_keys = rel_type in {"one_to_many", "one_to_one"}
        return left_table, Relationship(
            name=right_table,
            type=rel_type,
            foreign_key=right if reversed_keys else left,
            primary_key=left if reversed_keys else right,
            metadata=metadata,
        )

    @staticmethod
    def _add_relationship(model: Model, incoming: Relationship) -> None:
        """Preserve named alternatives and reject conflicting sidecar definitions."""
        incoming_name = incoming.metadata["snowflake"].get("name")
        for existing in model.relationships:
            existing_name = (existing.metadata or {}).get("snowflake", {}).get("name")
            if incoming_name != existing_name:
                continue
            same_keys = (
                existing.related_model == incoming.related_model
                and existing.foreign_key_columns == incoming.foreign_key_columns
                and existing.primary_key_columns == incoming.primary_key_columns
            )
            if not incoming_name and not same_keys:
                continue
            if (
                same_keys
                and existing.type == incoming.type
                and (existing.metadata or {}).get("bsl_how") == incoming.metadata.get("bsl_how")
            ):
                return
            raise ValueError(f"Conflicting Snowflake relationship {model.name}.{incoming_name or incoming.name}")
        model.relationships.append(incoming)

    def apply_pending_relationships(self, relationships_def: list, models: dict) -> None:
        """Attach joins from separately parsed sidecars before foreign-key inference."""
        for rel_def in relationships_def:
            left_table, relationship = self._parse_relationship(rel_def)
            model = models.get(left_table)
            if model is not None:
                self._add_relationship(model, relationship)

    def _apply_relationships(self, relationships_def: list, graph: SemanticGraph) -> None:
        """Attach direct relationships and defer joins to tables loaded from other files."""
        for rel_def in relationships_def:
            left_table, relationship = self._parse_relationship(rel_def)
            if left_table in graph.models:
                self._add_relationship(graph.models[left_table], relationship)
            else:
                if not hasattr(graph, "_pending_relationships"):
                    graph._pending_relationships = []
                graph._pending_relationships.append(rel_def)
        if relationships_def:
            graph.build_adjacency()

    def export(self, graph: SemanticGraph, output_path: str | Path) -> None:
        """Export semantic graph to Snowflake semantic model YAML format.

        Args:
            graph: Semantic graph to export
            output_path: Path to output YAML file
        """
        output_path = Path(output_path)

        # Resolve inheritance first
        from sqlctx.core.inheritance import resolve_model_inheritance

        resolved_models = resolve_model_inheritance(graph.models)

        security_problems = [
            (
                "security",
                model_name,
                f"Model '{model_name}' defines security policies that Snowflake semantic model YAML cannot represent",
            )
            for model_name, model in resolved_models.items()
            if model.security is not None
        ]
        reject_unsupported_export("snowflake", security_problems)

        # Build semantic model structure
        semantic_model = {
            "name": (graph.metadata.get("snowflake") or {}).get("name", output_path.stem),
            "tables": [],
            "relationships": [],
        }

        # Export each model as a table
        for model in resolved_models.values():
            table = self._export_table(model)
            semantic_model["tables"].append(table)

        # Export relationships
        named_relationships = {}
        for model in resolved_models.values():
            for rel in model.relationships:
                if not rel.active:
                    record_export_note(
                        "inactive_relationship",
                        f"Inactive Snowflake relationship {model.name}.{rel.name} omitted",
                        source="snowflake",
                    )
                    continue
                rel_def = self._export_relationship(model, rel, resolved_models.get(rel.related_model))
                if name := rel_def.get("name"):
                    if name in named_relationships:
                        if named_relationships[name] == rel_def:
                            continue
                        raise ValueError(f"Conflicting Snowflake relationship {name!r}")
                    named_relationships[name] = rel_def
                semantic_model["relationships"].append(rel_def)

        # Remove empty relationships list
        if not semantic_model["relationships"]:
            del semantic_model["relationships"]

        description = (graph.metadata.get("snowflake") or {}).get("description")
        if description is not None:
            semantic_model["description"] = description

        # Export graph-level (top-level) metrics. These have no owning table and
        # were parsed from the semantic model's top-level `metrics:` section, so
        # they must be serialized back there to survive a parse/export round-trip.
        #
        # ``graph.metrics`` also contains model-owned metrics that ``add_model()``
        # auto-registers at graph level (``time_comparison``/``conversion``). Those
        # are already serialized inside their table and have no valid Snowflake
        # top-level representation, so skip any metric that is owned by a model.
        # Match by object identity, not name, so a distinct top-level metric that
        # merely shares a name with a model-local metric still round-trips.
        top_level_metrics = []
        for name in graph_only_metric_names(graph, resolved_models):
            metric = graph.metrics[name]
            metric_def = self._export_metric(metric, top_level=True, source_sql=_source_sql(metric, resolved_models))
            # Skip metric types Snowflake cannot represent (no `expr`) rather than
            # emitting an invalid stub that would fail to re-parse.
            if "expr" not in metric_def:
                if metric.filters:
                    record_export_note(
                        "metric_filter",
                        f"Snowflake cannot represent the filter on graph metric {metric.name!r}",
                        severity="unsupported",
                        source="snowflake",
                    )
                    continue
                record_export_note(
                    "unsupported_metric",
                    f"Snowflake cannot represent graph metric {metric.name!r} of type {metric.type!r}",
                    severity="unsupported",
                    source="snowflake",
                )
                continue
            top_level_metrics.append(metric_def)
        if top_level_metrics:
            semantic_model["metrics"] = top_level_metrics

        # Export top-level Cortex Analyst sections if present on the graph. These
        # live as dynamic attributes when parsed directly, but only survive a
        # native (SqlctxAdapter) round-trip via ``graph.metadata["snowflake"]``,
        # so fall back to that when the attributes are absent.
        snowflake_meta = graph.metadata.get("snowflake") or {}
        verified_queries = getattr(graph, "verified_queries", None) or snowflake_meta.get("verified_queries")
        if verified_queries:
            semantic_model["verified_queries"] = verified_queries
        custom_instructions = getattr(graph, "custom_instructions", None) or snowflake_meta.get("custom_instructions")
        if custom_instructions:
            semantic_model["custom_instructions"] = custom_instructions
        module_custom_instructions = getattr(graph, "module_custom_instructions", None) or snowflake_meta.get(
            "module_custom_instructions"
        )
        if module_custom_instructions:
            semantic_model["module_custom_instructions"] = module_custom_instructions

        output_path.parent.mkdir(parents=True, exist_ok=True)

        with open(output_path, "w") as f:
            yaml.dump(semantic_model, f, sort_keys=False, default_flow_style=False)

    def _export_table(self, model: Model) -> dict:
        """Export model to Snowflake table definition.

        Args:
            model: Model to export

        Returns:
            Table definition dictionary
        """
        table = {"name": model.name}

        if model.description:
            table["description"] = model.description

        # Export base_table
        if model.sql:
            table["base_table"] = {"definition": model.sql}
        elif model.table:
            reference = sqlglot.parse_one(model.table, read="snowflake", into=exp.Table)
            if not 1 <= len(reference.parts) <= 3:
                raise ValueError(f"Snowflake table source {model.table!r} must contain at most three identifiers")
            parts = [part.sql(dialect="snowflake") for part in reference.parts]
            table["base_table"] = dict(zip(("database", "schema", "table")[-len(parts) :], parts))

        original = (model.metadata or {}).get("snowflake", {})
        if not model.sql and model.table == original.get("source_table") and original.get("base_table"):
            table["base_table"] = dict(original["base_table"])

        # Export primary key
        if model.primary_key:
            table["primary_key"] = {"columns": model.primary_key_columns}
        if original.get("synonyms") is not None:
            table["synonyms"] = original["synonyms"]

        # Separate dimensions by type
        dimensions = []
        time_dimensions = []

        local_models = {model.name: model}
        for dim in model.dimensions:
            if source_sql := _source_sql(dim, local_models):
                dim = dim.model_copy(update={"sql": source_sql})
            if (
                dim.type == "time"
                and (dim.metadata or {}).get("snowflake", {}).get("dimension_section") != "dimensions"
            ):
                time_dim = self._export_time_dimension(dim)
                time_dimensions.append(time_dim)
            else:
                dim_def = self._export_dimension(dim)
                dimensions.append(dim_def)

        if dimensions:
            table["dimensions"] = dimensions
        if time_dimensions:
            table["time_dimensions"] = time_dimensions

        # Separate metrics into facts and metrics
        facts = []
        metrics = []

        # Parsing a simple aggregate must not turn an authored metric into a
        # row-level fact. A row count also has no fact expression to emit.
        metric_only_keys = ("source_metric", "using_relationships")
        for metric in model.metrics:
            source_sql = _source_sql(metric, local_models)
            snowflake_meta = (metric.metadata or {}).get("snowflake", {})
            has_metric_only_key = any(key in snowflake_meta for key in metric_only_keys)
            if (
                metric.agg in _FACT_AGGREGATES
                and not metric.type
                and not has_metric_only_key
                and not metric.filters
                and not metric.sql_expr.rstrip().endswith("*")
            ):
                # Simple aggregation -> fact
                fact = self._export_fact(metric, model.name, source_sql)
                facts.append(fact)
            else:
                # Complex metric or derived -> metric. Snowflake has no
                # representation for metric types like time_comparison or
                # conversion, so _export_metric() cannot build an `expr` for
                # them; skip those rather than emitting an invalid stub that
                # would fail to re-parse. A fact has no filter slot, so a
                # filtered aggregation is also written as a metric expression.
                foreign = foreign_ratio_operands(metric, model.name) if metric.type == "ratio" else []
                if foreign:
                    # A table-scoped expression names its operands bare; stripping
                    # another table's qualifier would bind a same-named local metric.
                    record_export_note(
                        "metric_operand",
                        f"Snowflake table metric {model.name}.{metric.name} uses {', '.join(foreign)} "
                        "from another table; define it as a graph-level metric",
                        severity="unsupported",
                        source="snowflake",
                    )
                    continue
                metric_def = self._export_metric(metric, model_name=model.name, source_sql=source_sql)
                if "expr" not in metric_def and metric.filters:
                    record_export_note(
                        "metric_filter",
                        f"Snowflake cannot represent the filter on metric {model.name}.{metric.name}",
                        severity="unsupported",
                        source="snowflake",
                    )
                    continue
                if "expr" not in metric_def:
                    record_export_note(
                        "unsupported_metric",
                        f"Snowflake cannot represent metric {model.name}.{metric.name} of type {metric.type!r}",
                        severity="unsupported",
                        source="snowflake",
                    )
                    continue
                metrics.append(metric_def)

        if facts:
            table["facts"] = facts
        if metrics:
            table["metrics"] = metrics

        # Keep single-column flags in their original location while respecting
        # native key edits. Avoid declaring a key twice, even in another order.
        unique_keys = model.unique_keys or []
        seen_keys = {frozenset(model.primary_key_columns)}
        for field in [*dimensions, *time_dimensions, *facts]:
            if field.get("unique"):
                if [field["name"]] in unique_keys and [field["name"]] != model.primary_key_columns:
                    seen_keys.add(frozenset([field["name"]]))
                else:
                    del field["unique"]
        for key in unique_keys:
            if frozenset(key) not in seen_keys:
                table.setdefault("unique_keys", []).append({"columns": key})
                seen_keys.add(frozenset(key))

        # Export segments as filters
        if model.segments:
            table["filters"] = []
            for segment in model.segments:
                filter_def = self._export_filter(segment, model)
                table["filters"].append(filter_def)

        return table

    def _export_dimension(self, dim: Dimension) -> dict:
        """Export dimension to Snowflake dimension format.

        Args:
            dim: Dimension to export

        Returns:
            Dimension definition dictionary
        """
        dim_def = {"name": dim.name}

        if dim.description:
            dim_def["description"] = dim.description

        dim_def["expr"] = strip_model_qualifier(dim.sql_expr, dialect="snowflake")

        # Map sqlctx types to Snowflake data types
        type_mapping = {
            "categorical": "TEXT",
            "numeric": "NUMBER",
            "boolean": "BOOLEAN",
        }
        dim_def["data_type"] = self._export_data_type(dim, type_mapping.get(dim.type, "TEXT"))

        self._export_dimension_extras(dim, dim_def)

        return dim_def

    def _export_time_dimension(self, dim: Dimension) -> dict:
        """Export time dimension to Snowflake time_dimension format.

        Args:
            dim: Time dimension to export

        Returns:
            Time dimension definition dictionary
        """
        dim_def = {"name": dim.name}

        if dim.description:
            dim_def["description"] = dim.description

        dim_def["expr"] = strip_model_qualifier(dim.sql_expr, dialect="snowflake")

        dim_def["data_type"] = self._export_data_type(dim, "TIMESTAMP")

        self._export_dimension_extras(dim, dim_def)

        return dim_def

    @staticmethod
    def _export_dimension_extras(dim: Dimension, dim_def: dict) -> None:
        """Attach Cortex Analyst enrichment keys to an exported dimension."""
        if dim.synonyms:
            dim_def["synonyms"] = dim.synonyms
        if dim.sample_values:
            dim_def["sample_values"] = dim.sample_values
        snowflake_meta = dict((dim.metadata or {}).get("snowflake", {}))
        snowflake_meta.pop("binding", None)
        snowflake_meta.pop("dimension_section", None)
        if snowflake_meta.pop("implicit_data_type", None) == dim.type and not dim.logical_data_type:
            dim_def.pop("data_type", None)
        # Snowflake documents the nested ``cortex_search_service`` object as
        # replacing the deprecated flat ``cortex_search_service_name`` string, so
        # emit only one shape. Prefer the nested object (it can carry extra keys
        # like ``literal_column``/``database``/``schema``) and keep its ``service``
        # in sync with the first-class ``cortex_search_service_name`` so a user
        # edit to the native name wins instead of leaving a stale nested value.
        nested = snowflake_meta.pop("cortex_search_service", None)
        if dim.cortex_search_service_name:
            if isinstance(nested, dict):
                nested = {**nested, "service": dim.cortex_search_service_name}
            else:
                nested = {"service": dim.cortex_search_service_name}
            dim_def["cortex_search_service"] = nested
        elif nested is not None:
            dim_def["cortex_search_service"] = nested
        for key, value in snowflake_meta.items():
            dim_def.setdefault(key, value)
        if not dim.public:
            # The sqlctx ``public`` flag is authoritative: hide private fields.
            dim_def["access_modifier"] = "private_access"
        elif str(dim_def.get("access_modifier") or "").strip().lower() == "private_access":
            # Drop a stale ``private_access`` carried over in metadata so flipping
            # ``public`` back to true actually unhides the field on export.
            del dim_def["access_modifier"]

    def _export_fact(self, metric: Metric, model_name: str, source_sql: str | None) -> dict:
        """Export metric as Snowflake fact.

        Args:
            metric: Metric to export
            model_name: Owning table name for local column resolution
            source_sql: Original fact expression if its inputs are unchanged

        Returns:
            Fact definition dictionary
        """
        fact = {"name": metric.name}

        if metric.description:
            fact["description"] = metric.description

        fact["expr"] = self._local_metric_sql(
            source_sql or metric.sql_expr, model_name, metric, authored=bool(source_sql)
        )
        snowflake_meta = dict((metric.metadata or {}).get("snowflake", {}))
        snowflake_meta.pop("binding", None)
        implicit = snowflake_meta.pop("implicit_default_aggregation", False)
        if not implicit or metric.agg != "sum":
            fact["default_aggregation"] = metric.agg
        if not snowflake_meta.pop("implicit_data_type", False):
            fact["data_type"] = snowflake_meta.get("data_type", "NUMBER")

        if metric.synonyms:
            fact["synonyms"] = metric.synonyms
        for key, value in snowflake_meta.items():
            fact.setdefault(key, value)
        if not metric.public:
            # The sqlctx ``public`` flag is authoritative: hide private fields.
            fact["access_modifier"] = "private_access"
        elif str(fact.get("access_modifier") or "").strip().lower() == "private_access":
            # Drop a stale ``private_access`` carried over in metadata so flipping
            # ``public`` back to true actually unhides the field on export.
            del fact["access_modifier"]

        return fact

    @staticmethod
    def _local_metric_sql(sql: str, model_name: str, metric: Metric, *, authored: bool = False) -> str:
        """Unqualify local references without rebinding another table's columns."""
        sql = strip_model_qualifier(sql, dialect="snowflake")
        if "." not in sql:
            return sql

        def local(column: exp.Column, source: str) -> str | None:
            if not column.table:
                return None
            if len(column.parts) == 2:
                # Cortex can refer to related fields without using_relationships
                # when there is only one join path. Keep those authored references.
                if authored:
                    return None
                if column.table.casefold() == model_name.casefold():
                    return source[column.this.meta["start"] - column.parts[0].meta["start"] :]
                if (metric.metadata or {}).get("snowflake", {}).get("using_relationships"):
                    return None
            raise ValueError(f"Snowflake table metric {model_name}.{metric.name} references {source} outside its table")

        rewritten = rewrite_sql_column_spans(sql, local, dialect="snowflake")
        return sql if rewritten is None else rewritten

    def _export_metric(
        self, metric: Metric, *, top_level: bool = False, model_name: str | None = None, source_sql: str | None = None
    ) -> dict:
        """Export metric to Snowflake metric format.

        Args:
            metric: Metric to export
            top_level: When True the metric is a graph-level (view) metric whose
                references already use ``model.field`` qualifiers that Snowflake
                needs to resolve cross-table references, so they are preserved.
                When False the metric is table-scoped and ``{model}`` placeholders
                are stripped to bare column references.
            model_name: Owning table of a table-scoped metric. Row filters are
                folded into the aggregated expression against this table's rows.
            source_sql: Original expression if its inputs are unchanged

        Returns:
            Metric definition dictionary
        """
        metric_def = {"name": metric.name}
        snowflake_meta = dict((metric.metadata or {}).get("snowflake", {}))
        snowflake_meta.pop("binding", None)
        if source_sql:
            metric = metric.model_copy(update={"sql": source_sql})

        if metric.description:
            metric_def["description"] = metric.description

        # Build expression based on metric type
        if metric.filters:
            # Snowflake metrics have no filter key. A simple aggregate carries its
            # filters inside the aggregated expression; anything else is left
            # without an `expr` so the caller reports the loss.
            folded = (
                filtered_aggregate_sql(metric, model_name, dialect="snowflake")
                if metric.agg and not metric.type and model_name
                else None
            )
            if folded is not None:
                metric_def["expr"] = folded
        elif metric.type == "ratio" and metric.numerator and metric.denominator:
            if top_level:
                # Graph-level metric: keep qualified references so Snowflake can
                # resolve cross-table members (e.g. ``orders.revenue``).
                num = metric.numerator
                denom = metric.denominator
            else:
                # Table-scoped metric: Snowflake expressions use bare column names.
                num = metric.numerator.split(".")[-1] if "." in metric.numerator else metric.numerator
                denom = metric.denominator.split(".")[-1] if "." in metric.denominator else metric.denominator
            metric_def["expr"] = f"{num} / NULLIF({denom}, 0)"
        elif metric.type in {None, "derived"} and (metric.agg or metric.sql):
            expression = metric.to_sql() if metric.agg and not metric.type else metric.sql
            if expression:
                if model_name:
                    expression = self._local_metric_sql(expression, model_name, metric, authored=bool(source_sql))
                metric_def["expr"] = expression

        if metric.synonyms:
            metric_def["synonyms"] = metric.synonyms
        snowflake_meta.pop("source_metric", None)
        snowflake_meta.pop("implicit_default_aggregation", None)
        snowflake_meta.pop("implicit_data_type", None)
        for key, value in snowflake_meta.items():
            metric_def.setdefault(key, value)
        if not metric.public:
            # The sqlctx ``public`` flag is authoritative: hide private fields.
            metric_def["access_modifier"] = "private_access"
        elif str(metric_def.get("access_modifier") or "").strip().lower() == "private_access":
            # Drop a stale ``private_access`` carried over in metadata so flipping
            # ``public`` back to true actually unhides the field on export.
            del metric_def["access_modifier"]

        return metric_def

    def _export_filter(self, segment: Segment, model: Model) -> dict:
        """Export segment as Snowflake filter.

        Args:
            segment: Segment to export
            model: Owning table

        Returns:
            Filter definition dictionary
        """
        filter_def = {"name": segment.name}

        if segment.description:
            filter_def["description"] = segment.description

        if segment.sql:
            source = (model.metadata or {}).get("snowflake", {}).get("filter_sources", {}).get(segment.name)
            if source and _qualify_columns(_expand_filter_sql(source, model)) == segment.sql:
                filter_def["expr"] = source
            else:
                current = strip_model_qualifier(segment.sql, dialect="snowflake")
                if _expand_filter_sql(current, model) != current:
                    raise ValueError(f"Snowflake filter {model.name}.{segment.name} would rebind a logical field")
                filter_def["expr"] = current

        return filter_def

    def _export_relationship(self, model: Model, rel: Relationship, target: Model | None = None) -> dict:
        """Export relationship to Snowflake relationship format.

        Args:
            model: Model containing the relationship
            rel: Relationship to export

        Returns:
            Relationship definition dictionary
        """
        if rel.type not in {"many_to_one", "one_to_one", "one_to_many"}:
            raise ValueError(f"Snowflake relationship {model.name}.{rel.name} has unsupported cardinality {rel.type!r}")
        if rel.sql or rel.through:
            raise ValueError(f"Snowflake relationship {model.name}.{rel.name} requires explicit column pairs")
        if rel.type in {"one_to_many", "one_to_one"}:
            left = rel.primary_key_columns or model.primary_key_columns
            right = rel.foreign_key_columns
        else:
            left = rel.foreign_key_columns
            right = rel.primary_key_columns or (target.primary_key_columns if target else [])
        if not left or len(left) != len(right) or any(not key.strip() for key in [*left, *right]):
            raise ValueError(f"Snowflake relationship {model.name}.{rel.name} has missing or mismatched join keys")
        metadata = rel.metadata or {}
        join_type = metadata.get("join_type")
        if "bsl_how" in metadata:
            runtime_type = {
                "left": "left_outer",
                "inner": "inner",
                "right": "right_outer",
                "outer": "full_outer",
                "full": "full_outer",
            }.get(metadata["bsl_how"])
            if runtime_type is None:
                raise ValueError(f"Unsupported Snowflake join type {metadata['bsl_how']!r}")
            original_type = metadata.get("snowflake", {}).get("source_join_type")
            if join_type is None or join_type == runtime_type or join_type == original_type:
                join_type = runtime_type
            elif runtime_type != original_type:
                raise ValueError(f"Conflicting Snowflake join types on {model.name}.{rel.name}")
        original = metadata.get("snowflake", {})
        implicit_join = join_type is None or (
            join_type == "left_outer" and original.get("implicit_join_type") and "bsl_how" not in metadata
        )
        left_table, right_table = model.name, rel.related_model
        cardinality = rel.type
        if rel.type == "one_to_many":
            # Snowflake requires the referencing side on the left. Swapping
            # an explicit left join would change which unmatched rows survive.
            if metadata.get("reversible") is False or (not implicit_join and join_type != "inner"):
                raise ValueError(f"Unsupported reversal of Snowflake relationship {model.name}.{rel.name}")
            left_table, right_table = right_table, left_table
            left, right = right, left
            cardinality = "many_to_one"
        if join_type is None:
            join_type = "left_outer"
        if join_type not in {"left_outer", "inner"}:
            raise ValueError(f"Unsupported Snowflake join type {join_type!r}")
        rel_def = {
            "left_table": left_table,
            "right_table": right_table,
            "relationship_columns": [
                {"left_column": local, "right_column": remote} for local, remote in zip(left, right)
            ],
            "relationship_type": cardinality,
            "join_type": join_type,
        }

        if implicit_join:
            del rel_def["join_type"]
        if cardinality == "many_to_one" and original.get("implicit_relationship_type"):
            del rel_def["relationship_type"]

        # Preserve the original Snowflake relationship name so metric
        # `using_relationships` references resolve after a round-trip.
        snowflake_name = original.get("name")
        if snowflake_name:
            rel_def = {"name": snowflake_name, **rel_def}
        elif rel.name != rel.related_model:
            rel_def = {"name": rel.name, **rel_def}
        elif not original:
            rel_def = {"name": f"{left_table}_to_{right_table}", **rel_def}

        return rel_def
