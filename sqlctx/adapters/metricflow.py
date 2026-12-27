"""MetricFlow adapter for importing dbt semantic layer models."""

import re
from collections.abc import Iterable
from copy import deepcopy
from pathlib import Path

import yaml

from sqlctx.adapters.base import BaseAdapter, filtered_measure_sql, reject_unsupported_export
from sqlctx.core.dimension import Dimension
from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.relationship import Relationship
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import record_export_note, record_import_note
from sqlctx.yaml_compat import safe_load as _yaml_safe_load


def _source_properties(definition: dict, *keys: str) -> dict:
    """Retain dbt-only properties separately from editable sqlctx fields."""
    properties = {key: deepcopy(definition[key]) for key in keys if key in definition}
    if (definition.get("config") or {}).get("meta") is not None:
        properties["config"] = {"meta": deepcopy(definition["config"]["meta"])}
    return {"metricflow_properties": properties} if properties else {}


def _properties(obj) -> dict:
    return deepcopy((obj.metadata or {}).get("metricflow_properties", {}))


def _bound_input(graph: SemanticGraph, ref: str) -> dict | None:
    """Only the fields captured by a filtered copy affect its validity."""
    try:
        model_name, metric = graph.resolve_metric_reference(ref)
    except KeyError:
        return None
    return {
        "model": model_name or graph.metric_owners.get(ref),
        **metric.model_dump(include={"type", "agg", "sql", "sql_is_complete", "filters", "fill_nulls_with"}),
    }


def _boolean_sum(sql: str, metadata: dict) -> str:
    # SUM(bool) can return NULL for an all-NULL group and is not portable.
    expression = f"CASE WHEN ({sql}) THEN 1 ELSE 0 END"
    metadata["metricflow_boolean"] = {"input": sql, "expression": expression}
    return expression


def _percentile_sql(definition: dict, metadata: dict) -> str | None:
    params = definition.get("agg_params") or {}
    fraction = params.get("percentile")
    if type(fraction) not in (int, float) or not 0 <= fraction <= 1 or params.get("use_approximate_percentile"):
        return None
    column = str(definition["expr"] if definition.get("expr") is not None else definition["name"])
    function = "PERCENTILE_DISC" if params.get("use_discrete_percentile") else "PERCENTILE_CONT"
    expression = f"{function}({fraction}) WITHIN GROUP (ORDER BY {column})"
    metadata["metricflow_percentile"] = {"input": column, "expression": expression, "params": deepcopy(params)}
    return expression


def _restore_aggregation(measure: Metric, definition: dict) -> None:
    metadata = measure.metadata or {}
    original = metadata.get("metricflow_boolean")
    if original and measure.agg == "sum" and measure.sql == original["expression"]:
        definition.update(agg="sum_boolean", expr=original["input"])
    percentile = metadata.get("metricflow_percentile")
    if percentile:
        if measure.sql != percentile["expression"] or measure.agg or not measure.sql_is_complete:
            raise ValueError(
                f"Reconcile edited percentile '{measure.name}' with its MetricFlow parameters before export"
            )
        definition.update(agg="percentile", expr=percentile["input"], agg_params=deepcopy(percentile["params"]))


class MetricFlowAdapter(BaseAdapter):
    """Adapter for importing/exporting dbt MetricFlow semantic models.

    Transforms MetricFlow definitions into sqlctx format:
    - Semantic models → Models
    - Entities → Entities (direct mapping)
    - Dimensions → Dimensions
    - Measures → Measures
    - Simple/ratio/derived/cumulative metrics → Metrics
    - Conversion metrics and saved queries → retained source metadata

    Supports both the legacy MetricFlow YAML spec (top-level ``semantic_models:`` /
    ``metrics:`` with ``type_params``) and the latest spec used by dbt Core 1.12 /
    the dbt Fusion engine (top-level ``models:`` with a nested ``semantic_model:``
    block, column-based ``entity:`` / ``dimension:`` under ``columns:``, measures
    folded into ``type: simple`` metrics with ``agg`` / ``expr``, and promoted
    top-level metric keys such as ``input_metrics`` / ``input_metric`` /
    ``base_metric`` / ``conversion_metric`` / ``numerator`` / ``denominator``).
    """

    def __init__(self):
        # Parsed top-level ``saved_queries`` keyed by name. Saved queries are a
        # MetricFlow concept without a direct sqlctx equivalent, so they are
        # retained here (and on ``graph.metadata["saved_queries"]``) rather than
        # turned into models or metrics.
        self.saved_queries: dict[str, dict] = {}
        self.saved_query_definitions: dict[str, dict] = {}
        # Parsed conversion metrics keyed by name. MetricFlow conversion metrics
        # reference base/conversion *measures*, which have no faithful mapping to
        # sqlctx's event-filter conversion funnel. Rather than register a
        # queryable ``type: conversion`` metric that would generate wrong SQL
        # (filtering an ``event_type`` dimension by a measure name), the spec is
        # retained here (and on ``graph.metadata["metricflow_conversion_metrics"]``)
        # for round-tripping without exposing a broken queryable metric.
        self.conversion_metrics: dict[str, dict] = {}

    def parse(self, source: str | Path) -> SemanticGraph:
        """Parse MetricFlow YAML files into semantic graph.

        Args:
            source: Path to YAML file or directory containing semantic models

        Returns:
            Semantic graph with imported models and metrics
        """
        source_path = Path(source)
        if source_path.is_dir():
            return self.parse_files(path for pattern in ("*.yml", "*.yaml") for path in source_path.rglob(pattern))
        return self.parse_files([source_path])

    def parse_files(self, files: Iterable[Path]) -> SemanticGraph:
        """Resolve references once across the selected dbt source files."""
        graph = SemanticGraph()
        # Reset per-parse state so reusing the adapter does not leak saved
        # queries or conversion metrics from a previously parsed source into this
        # graph's metadata.
        self.saved_queries = {}
        self.saved_query_definitions = {}
        self.conversion_metrics = {}

        for file_path in files:
            self._parse_file(file_path, graph)

        # Resolve entity names to actual model names
        # MetricFlow uses singular entity names (e.g., "customer") while models may be plural (e.g., "customers")
        self._resolve_relationship_names(graph)
        self._bind_metric_inputs(graph)

        # Rebuild adjacency graph after resolving relationship names
        graph.build_adjacency()

        # Expose parsed saved queries on the graph for downstream consumers.
        if self.saved_queries:
            graph.metadata["saved_queries"] = self.saved_queries
            graph.metadata["metricflow_saved_query_definitions"] = self.saved_query_definitions

        # Expose parsed conversion metrics (retained as non-queryable metadata).
        if self.conversion_metrics:
            graph.metadata["metricflow_conversion_metrics"] = self.conversion_metrics

        return graph

    def _parse_file(self, file_path: Path, graph: SemanticGraph) -> None:
        """Parse a single MetricFlow YAML file.

        Args:
            file_path: Path to YAML file
            graph: Semantic graph to add models/metrics to
        """
        with open(file_path) as f:
            data = _yaml_safe_load(f)

        if not data:
            return
        if "project_configuration" in data or any("node_relation" in m for m in data.get("semantic_models") or []):
            raise ValueError("MetricFlowAdapter expects dbt source YAML, not a compiled semantic_manifest.json")

        # Latest spec (dbt Core 1.12 / Fusion): semantic models embedded under a
        # top-level ``models:`` block, each with a nested ``semantic_model:`` key.
        # Metrics may be declared inline on the model and/or at the top level.
        for model_def in data.get("models") or []:
            if not isinstance(model_def, dict) or "semantic_model" not in model_def:
                continue
            model = self._parse_model_spec(model_def)
            if not model:
                # ``semantic_model.enabled: false`` (or an otherwise unparseable
                # model) yields no model. Its inline metrics are model-local and
                # fold a measure on that model, so without the owning model they
                # have no SQL context and a CLI query for one would raise
                # ``No models found for query``. Skip them so the graph never
                # exposes a metric that cannot be queried.
                continue
            model._source_file = str(file_path)
            graph.add_model(model)
            # Inline aggregates have an explicit model even when the expression
            # has no columns. Do not turn row counts into counts of a guessed key.
            for metric_def in model_def.get("metrics") or []:
                metric = self._parse_metric(metric_def)
                if not metric:
                    continue
                metric._source_file = str(file_path)
                if metric_def.get("type", "simple") == "simple" and (metric.agg or metric.sql_is_complete):
                    if metric.agg == "count" and metric.sql in (None, "*"):
                        metric.sql = "1"
                    else:
                        metric.sql = self._qualify_measure_sql(metric.sql or metric.name, model.name)
                    for key in ("metricflow_boolean", "metricflow_percentile"):
                        if (metric.metadata or {}).get(key):
                            metric.metadata[key]["expression"] = metric.sql
                    self._add_metric(graph, metric, model.name)
                else:
                    self._add_metric(graph, metric)

        # Legacy spec: top-level ``semantic_models:``.
        for model_def in data.get("semantic_models") or []:
            model = self._parse_semantic_model(model_def)
            if model:
                model._source_file = str(file_path)
                graph.add_model(model)

        # Parse top-level metrics (shared by both specs)
        for metric_def in data.get("metrics") or []:
            metric = self._parse_metric(metric_def)
            if metric:
                metric._source_file = str(file_path)
                self._add_metric(graph, metric)

        # Parse saved queries (top-level, both specs). These have no direct
        # sqlctx equivalent, so retain them for downstream consumers.
        self._parse_saved_queries(data.get("saved_queries"))

    @staticmethod
    def _qualify_measure_sql(sql: str, model_name: str) -> str:
        """Qualify unqualified column references in a folded measure's SQL.

        A latest-spec ``type: simple`` metric folds a model measure, so its
        ``expr`` refers to columns on the owning model. The resulting graph-level
        metric needs at least one model-qualified column (e.g. ``orders.amount``)
        so the query planner can infer the model when the metric is selected on
        its own. Already-qualified references are left untouched.
        """
        import sqlglot
        from sqlglot import exp
        from sqlglot.errors import SqlglotError

        try:
            parsed = sqlglot.parse_one(sql)
        except SqlglotError:
            return sql

        for column in parsed.find_all(exp.Column):
            if not column.table:
                column.set("table", exp.to_identifier(model_name))
        return parsed.sql()

    @staticmethod
    def _add_metric(graph: SemanticGraph, metric: Metric, owner: str | None = None) -> None:
        """Add a metric to the graph, ignoring duplicate names across files."""
        if metric.name in graph.metrics:
            return
        graph.add_metric(metric, model_name=owner)

    @staticmethod
    def _render_filter(predicate: str, model: Model) -> str:
        """Resolve only local MetricFlow references. Never evaluate arbitrary Jinja."""
        metadata = model.metadata or {}
        entities = {e["name"]: e.get("expr") or e["name"] for e in metadata.get("metricflow_entities", [])}
        primary = metadata.get("metricflow_primary_entity")

        def replace(match: re.Match) -> str:
            kind, _, name = match.groups()
            if kind == "Entity" and name in entities:
                return f"({entities[name]})"
            if kind == "Dimension":
                if "__" in name:
                    prefix, name = name.split("__", 1)
                    if prefix != primary:
                        return match.group()
                dimension = model.get_dimension(name)
                if dimension:
                    return f"({dimension.sql or name})"
            return match.group()

        return re.sub(r"""\{\{\s*(Dimension|Entity)\(\s*(['"])(\w+)\2\s*\)\s*\}\}""", replace, predicate)

    def _bind_metric_inputs(self, graph: SemanticGraph) -> None:
        """Bind after all files load, so references can cross file boundaries."""
        measures: dict[str, list[tuple[Model, Metric]]] = {}
        unbound = set()
        for model in graph.models.values():
            for measure in model.metrics:
                measures.setdefault(measure.name, []).append((model, measure))
                measures[f"{model.name}.{measure.name}"] = [(model, measure)]

        def bind_filters(filters: list[str], owner: Model, name: str) -> tuple[list[str], bool]:
            from sqlglot import exp

            from sqlctx.sql.fragment import parse_sql_fragment

            def local_predicate(value: str) -> bool:
                if "{{" in value or "{%" in value:
                    return False
                parsed = parse_sql_fragment(value)
                return (
                    parsed is not None
                    and not parsed.find(exp.Select, exp.Window, exp.AggFunc)
                    and all(
                        not column.db and column.table in ("", owner.name) for column in parsed.find_all(exp.Column)
                    )
                )

            rendered = [self._render_filter(value, owner) for value in filters]
            valid = all(local_predicate(value) for value in rendered)
            if not valid:
                record_import_note(
                    "metric_filter",
                    f"Metric '{name}' uses a filter outside the local dimension/entity subset",
                    severity="unsupported",
                    source="MetricFlow",
                )
            return rendered, valid

        def local_aggregate(model: Model, measure: Metric) -> str:
            sql = measure.sql_expr
            return "1" if sql == "*" else self._qualify_measure_sql(sql, model.name)

        def bindable(measure: Metric) -> bool:
            return bool(measure.agg or measure.sql_is_complete) and not measure.non_additive_dimension

        for metric in graph.metrics.values():
            if metric.type is not None:
                continue
            metadata = metric.metadata or {}
            reference = metadata.get("metricflow_measure", {})
            filters = list(metric.filters or [])
            if reference.get("filter"):
                filters.append(reference["filter"])
            if not filters:
                if not metric.agg and metric.sql == metric.name and len(measures.get(metric.name, [])) == 1:
                    # A legacy metric may intentionally share its measure name.
                    # Without qualification it recursively references itself.
                    model, _ = measures[metric.name][0]
                    metric.sql = f"{model.name}.{metric.name}"
                    metadata["metricflow_self_reference"] = metric.sql
                    metric.metadata = metadata
                continue
            owner = graph.models.get(graph.metric_owners.get(metric.name))
            if owner is None:
                candidates = measures.get(metric.sql, [])
                if len(candidates) != 1 or not bindable(candidates[0][1]):
                    record_import_note(
                        "metric_filter",
                        f"Cannot bind filter on '{metric.name}' to one simple measure",
                        severity="unsupported",
                        source="MetricFlow",
                    )
                    if graph.models:
                        unbound.add(metric.name)
                    continue
                owner, base = candidates[0]
                source_ref = f"{owner.name}.{base.name}"
                metadata["metricflow_bound_operands"] = {source_ref: _bound_input(graph, source_ref)}
                metadata["metricflow_base_measure"] = metric.sql
                metric.agg = base.agg
                metric.sql_is_complete = base.sql_is_complete
                metric.sql = local_aggregate(owner, base)
                metadata["metricflow_bound_expression"] = [metric.agg, metric.sql, metric.sql_is_complete]
                graph.metric_owners[metric.name] = owner.name
                filters.extend(base.filters or [])
            rendered, filters_bound = bind_filters(filters, owner, metric.name)
            metadata["metricflow_source_filters"] = metric.filters
            metadata["metricflow_bound_filters"] = rendered.copy()
            metric.metadata = metadata
            metric.filters = rendered
            if not filters_bound and graph.models:
                unbound.add(metric.name)

        # Bind cumulative metric filters against the owning model of their input
        # measure/metric so local Dimension()/Entity() Jinja does not leak to SQL.
        for metric in graph.metrics.values():
            if metric.type != "cumulative":
                continue
            metadata = metric.metadata or {}
            cum_input = metadata.get("metricflow_cumulative_input")
            filters = list(metric.filters or [])
            if isinstance(cum_input, dict) and cum_input.get("filter"):
                filters.append(cum_input["filter"])
            if not filters:
                continue
            owner = graph.models.get(graph.metric_owners.get(metric.name))
            if owner is None and metric.sql:
                owner = graph.models.get(graph.metric_owners.get(metric.sql))
            if owner is None and metric.sql:
                base_metric = graph.metrics.get(metric.sql)
                lookup_ref = (
                    base_metric.sql if (base_metric and not base_metric.type and base_metric.sql) else metric.sql
                )
                candidates = measures.get(lookup_ref, [])
                if len(candidates) == 1:
                    owner = candidates[0][0]
            if owner is None:
                record_import_note(
                    "metric_filter",
                    f"Cannot bind filter on cumulative metric '{metric.name}' to one model",
                    severity="unsupported",
                    source="MetricFlow",
                )
                if graph.models:
                    unbound.add(metric.name)
                continue
            rendered, filters_bound = bind_filters(filters, owner, metric.name)
            metadata["metricflow_source_filters"] = metric.filters
            metadata["metricflow_bound_filters"] = rendered.copy()
            metric.metadata = metadata
            metric.filters = rendered
            if not filters_bound and graph.models:
                unbound.add(metric.name)

        # A filter on one operand must not modify the sibling or the original
        # aggregate. Bind each affected reference to a private, owned aggregate.
        dependents: dict[str, set[str]] = {}
        for metric in list(graph.metrics.values()):
            metadata = metric.metadata or {}
            if metric.type == "cumulative" and metadata.get("metricflow_cumulative_input_key") == "metric":
                dependents.setdefault(metric.sql, set()).add(metric.name)
            if metric.type not in ("ratio", "derived"):
                continue
            if metric.type == "ratio":
                inputs = metadata["metricflow_ratio_inputs"]
            else:
                inputs = {}
                for descriptor in metadata.get("input_metrics", []):
                    alias = descriptor.get("alias") or descriptor["name"]
                    if alias in inputs and inputs[alias] != descriptor:
                        raise ValueError(
                            f"Ambiguous MetricFlow input '{alias}' in '{metric.name}'; use distinct aliases"
                        )
                    inputs[alias] = descriptor
                if metric.filters and not inputs:
                    raise ValueError(f"Filtered derived metric '{metric.name}' requires explicit inputs")
                if not inputs:
                    for ref in metric.get_dependencies(graph):
                        dependents.setdefault(ref, set()).add(metric.name)
            scoped = metric.filters or any(d.get("filter") for d in inputs.values())
            bindings = {}
            for role, descriptor in inputs.items():
                ref = descriptor["name"]
                dependents.setdefault(ref, set()).add(metric.name)
                filters = list(metric.filters or [])
                if descriptor.get("filter"):
                    filters.append(descriptor["filter"])
                if any(descriptor.get(key) for key in ("offset_window", "offset_to_grain", "join_to_timespine")):
                    record_import_note(
                        f"{metric.type}_input_modifiers",
                        f"Metric '{metric.name}' retains input offsets/time-spine modifiers for export only",
                        severity="unsupported",
                        source="MetricFlow",
                    )
                    # Even an alias can resolve to an unrelated current metric
                    # or make its enclosing calculation reference itself.
                    if graph.models:
                        unbound.add(metric.name)
                    continue
                base = graph.metrics.get(ref)
                fill = descriptor.get("fill_nulls_with", base.fill_nulls_with if base else None)
                if (
                    not filters
                    and descriptor.get("fill_nulls_with") is None
                    and (metric.type == "derived" or not scoped or (base and (bindable(base) or base.type)))
                ):
                    bindings[role] = ref
                    continue
                owner = graph.models.get(graph.metric_owners.get(ref))
                source_refs = [ref] if base else []
                if base is None or not bindable(base):
                    candidates = measures.get(base.sql if base else ref, []) if not base or not base.type else []
                    if len(candidates) != 1 or not bindable(candidates[0][1]):
                        if filters or fill is not None:
                            record_import_note(
                                f"{metric.type}_filter",
                                f"Cannot bind '{role}' of '{metric.name}' to one simple measure",
                                severity="unsupported",
                                source="MetricFlow",
                            )
                            if graph.models:
                                unbound.add(metric.name)
                        continue
                    owner, base = candidates[0]
                    if not filters and fill is None:
                        bindings[role] = f"{owner.name}.{base.name}"
                        continue
                    source_refs.append(f"{owner.name}.{base.name}")
                    sql = local_aggregate(owner, base)
                else:
                    sql = base.sql
                if owner is None:
                    raise ValueError(f"Missing model for filtered input '{role}' of '{metric.name}'")
                helper = f"{metric.name}_{role}"
                while helper in graph.metrics or helper in measures:
                    helper += "_input"
                rendered_filters, filters_bound = bind_filters(filters, owner, metric.name)
                if not filters_bound and graph.models:
                    unbound.add(metric.name)
                bound = (base.filters or []) + rendered_filters
                graph.add_metric(
                    Metric(
                        name=helper,
                        agg=base.agg,
                        sql=sql,
                        sql_is_complete=base.sql_is_complete,
                        filters=bound or None,
                        fill_nulls_with=fill,
                        public=False,
                        metadata={"metricflow_input_helper": metric.name},
                    ),
                    model_name=owner.name,
                )
                graph.metrics[helper]._source_file = metric._source_file
                # The helper copies its source. Editing either side independently
                # must not produce a different result after export and re-import.
                snapshots = metadata.setdefault("metricflow_bound_operands", {})
                for source_ref in [*source_refs, helper]:
                    snapshots[source_ref] = _bound_input(graph, source_ref)
                bindings[role] = helper
            if metric.type == "ratio":
                for role, ref in bindings.items():
                    setattr(metric, role, ref)
                metadata["metricflow_ratio_bindings"] = bindings
            elif inputs:
                metric.sql = self._rewrite_input_aliases(metadata["metricflow_source_expression"], bindings)
                metadata["metricflow_imported_expression"] = metric.sql
            if inputs and graph.models:
                # Predicates now live on the individual aggregates. Leaving the
                # source templates on the calculation would expose Jinja to SQL.
                metadata["metricflow_source_filters"] = metric.filters
                metric.filters = None

        # A calculation that depends on a source-only definition is itself
        # source-only. A dangling reference can invalidate the entire graph
        # or resolve to an unrelated model measure with the same name.
        pending = list(unbound)
        while pending:
            ref = pending.pop()
            for name in dependents.get(ref, ()):
                if name not in unbound:
                    unbound.add(name)
                    pending.append(name)

        # The planner does not apply a calculation's filters after aggregation.
        # Publishing a partially bound calculation would return unfiltered data.
        for name in sorted(unbound):
            metric = graph.metrics.pop(name)
            owner = graph.metric_owners.pop(name, None)
            graph.metadata.setdefault("metricflow_unbound_metrics", {})[name] = self._export_metric(metric, graph)
            if (
                not metric.type
                and (metric.agg or (metric.metadata or {}).get("metricflow_percentile"))
                and not (metric.metadata or {}).get("metricflow_base_measure")
            ):
                # A folded metric has no legacy measure yet. Retain its owner
                # (also for COUNT(*)) and aggregation metadata for export only.
                graph.metadata.setdefault("metricflow_unbound_aggregates", {})[name] = {
                    "owner": owner,
                    "metric": metric.model_dump(mode="json", exclude_unset=True),
                }
            for ref in (metric.metadata or {}).get("metricflow_bound_operands", {}):
                operand = graph.metrics.get(ref)
                if operand and (operand.metadata or {}).get("metricflow_input_helper") == name:
                    graph.metrics.pop(ref)
                    graph.metric_owners.pop(ref, None)

    def _parse_saved_queries(self, saved_queries) -> None:
        """Parse top-level ``saved_queries`` into ``self.saved_queries``.

        Saved queries can be a list (canonical MetricFlow form) or a mapping
        keyed by name (latest spec form). Each entry retains ``query_params``
        (metrics/group_by/where/order_by/limit) and ``exports``.

        Args:
            saved_queries: Raw ``saved_queries`` value from the YAML file.
        """
        if not saved_queries:
            return

        entries = []
        if isinstance(saved_queries, dict):
            for key, value in saved_queries.items():
                if not isinstance(value, dict):
                    continue
                entry = dict(value)
                entry.setdefault("name", key)
                entries.append(entry)
        else:
            entries = [sq for sq in saved_queries if isinstance(sq, dict)]

        for sq in entries:
            name = sq.get("name")
            if not name:
                continue
            self.saved_query_definitions[name] = deepcopy(sq)
            record_import_note(
                "saved_query",
                f"Saved query '{name}' is retained for export but not executed",
                severity="unsupported",
                source="MetricFlow",
            )
            query_params = sq.get("query_params") or {}
            self.saved_queries[name] = {
                "name": name,
                "description": sq.get("description"),
                "label": sq.get("label"),
                "metrics": list(query_params.get("metrics") or []),
                "group_by": list(query_params.get("group_by") or []),
                "where": query_params.get("where"),
                "order_by": query_params.get("order_by"),
                "limit": query_params.get("limit"),
                "exports": sq.get("exports") or [],
            }

    def _parse_semantic_model(self, model_def: dict) -> Model | None:
        """Parse MetricFlow semantic model into Model.

        Args:
            model_def: Semantic model definition dictionary

        Returns:
            Model instance or None
        """
        name = model_def.get("name")
        if not name:
            return None

        # Get table from model ref or config
        model_ref = model_def.get("model", "")
        table = None

        # Extract table from config.meta.hex if present
        config = model_def.get("config", {})
        meta = config.get("meta", {})
        hex_config = meta.get("hex", {})
        table = hex_config.get("table")

        # If no table in config, use model name as fallback
        if not table:
            # Try to extract from ref()
            if "ref(" in model_ref:
                ref_model = model_ref.replace("ref('", "").replace("')", "").replace('ref("', "").replace('")', "")
                table = ref_model

        # Read sql field (used for filtered/derived models)
        model_sql = model_def.get("sql")

        # Parse entities to extract primary key and relationships
        primary_key = None
        primary_entity_name = model_def.get("primary_entity") or name
        relationships = []
        # Map entity name -> backing SQL column, so semi-additive window_groupings that name an
        # entity (e.g. `user`, backed by `user_id`) resolve to the real column the generator can
        # partition by, rather than a non-existent `user` column.
        entity_column_by_name: dict[str, str] = {}

        for entity_def in model_def.get("entities") or []:
            entity_type = entity_def.get("type", "primary")
            entity_name = entity_def.get("name")
            entity_expr = entity_def.get("expr", entity_name)
            if entity_type == "natural":
                record_import_note(
                    "natural_entity",
                    f"Natural entity '{entity_name}' is retained for export; SCD joins are not executed",
                    severity="unsupported",
                    source="MetricFlow",
                )
            if entity_name:
                entity_column_by_name[entity_name] = entity_expr

            if entity_type == "primary":
                # Use this as the primary key
                primary_key = entity_expr
                primary_entity_name = entity_name or name
            elif entity_type == "foreign":
                # Create a many_to_one relationship
                relationships.append(Relationship(name=entity_name, type="many_to_one", foreign_key=entity_expr))

        # Parse dimensions
        dimensions = []
        for dim_def in model_def.get("dimensions") or []:
            dim = self._parse_dimension(dim_def)
            if dim:
                dimensions.append(dim)

        # Parse measures
        measures = []
        dimension_names = {dim.name for dim in dimensions}
        for measure_def in model_def.get("measures") or []:
            measure = self._parse_measure(measure_def)
            if measure:
                # Resolve semi-additive window_groupings: an entity name maps to its backing
                # column; a dimension name is kept as-is. This avoids partitioning by a name
                # that has no projectable column on the model.
                if measure.non_additive_window_groupings:
                    original_groupings = measure.non_additive_window_groupings
                    measure.non_additive_window_groupings = [
                        grouping if grouping in dimension_names else entity_column_by_name.get(grouping, grouping)
                        for grouping in original_groupings
                    ]
                    if original_groupings != measure.non_additive_window_groupings:
                        measure.metadata = {
                            **(measure.metadata or {}),
                            "metricflow_groupings": {
                                "source": original_groupings,
                                "resolved": measure.non_additive_window_groupings.copy(),
                            },
                        }
                measures.append(measure)

        # Parse segments from meta
        from sqlctx.core.segment import Segment

        segments = []
        meta = model_def.get("meta", {})
        for segment_def in meta.get("segments") or []:
            segment_name = segment_def.get("name")
            segment_sql = segment_def.get("sql")
            if segment_name and segment_sql:
                segments.append(
                    Segment(
                        name=segment_name,
                        sql=segment_sql,
                        description=segment_def.get("description"),
                    )
                )

        # Parse inheritance
        extends = meta.get("extends")

        # Parse default time dimension (MetricFlow uses defaults.agg_time_dimension)
        defaults = model_def.get("defaults", {})
        default_time_dimension = defaults.get("agg_time_dimension")
        default_grain = meta.get("default_grain")

        return Model(
            name=name,
            table=table,
            sql=model_sql,
            description=model_def.get("description"),
            primary_key=primary_key,
            relationships=relationships,
            dimensions=dimensions,
            metrics=measures,
            segments=segments,
            extends=extends,
            default_time_dimension=default_time_dimension,
            default_grain=default_grain,
            metadata={
                **_source_properties(model_def, "primary_entity"),
                "metricflow_primary_entity": primary_entity_name,
                "metricflow_entities": deepcopy(model_def.get("entities") or []),
            },
        )

    def _parse_model_spec(self, model_def: dict) -> Model | None:
        """Parse a latest-spec model entry (``models:`` with nested ``semantic_model:``).

        In the latest spec entities and dimensions are declared column-by-column
        under ``columns:`` (each column carries an ``entity:`` and/or
        ``dimension:`` block), measures are folded into ``type: simple`` metrics,
        and the aggregation time dimension is a top-level ``agg_time_dimension``
        key. This translates that shape into the same Model the legacy parser
        produces.

        Args:
            model_def: A single entry from the top-level ``models:`` list.

        Returns:
            Model instance or None
        """
        semantic_model = model_def.get("semantic_model")
        if not isinstance(semantic_model, dict):
            return None
        # ``enabled: false`` disables semantic model generation for the model.
        if semantic_model.get("enabled") is False:
            return None

        # The semantic model name defaults to the dbt model name.
        name = semantic_model.get("name") or model_def.get("name")
        if not name:
            return None

        # The underlying table is the dbt model itself.
        table = model_def.get("name")

        primary_key = None
        primary_entity_name = semantic_model.get("primary_entity") or name
        relationships = []
        dimensions = []

        entity_definitions = []
        for column_def in model_def.get("columns") or []:
            if not isinstance(column_def, dict):
                continue
            column_name = column_def.get("name")

            entity_def = column_def.get("entity")
            if entity_def is not None:
                # ``entity: primary`` shorthand or a full mapping.
                if isinstance(entity_def, str):
                    entity_def = {"type": entity_def}
                entity_type = entity_def.get("type", "primary")
                entity_name = entity_def.get("name") or column_name
                # The column name is the SQL expression backing the entity.
                entity_expr = entity_def.get("expr") or column_name
                entity_definitions.append({**deepcopy(entity_def), "name": entity_name, "expr": entity_expr})
                if entity_type == "primary":
                    primary_key = entity_expr
                    primary_entity_name = entity_name or name
                elif entity_type == "foreign":
                    relationships.append(Relationship(name=entity_name, type="many_to_one", foreign_key=entity_expr))
                elif entity_type == "natural":
                    record_import_note(
                        "natural_entity",
                        f"Natural entity '{entity_name}' is retained for export; SCD joins are not executed",
                        severity="unsupported",
                        source="MetricFlow",
                    )

            dimension_def = column_def.get("dimension")
            if dimension_def is not None:
                if isinstance(dimension_def, str):
                    dimension_def = {"type": dimension_def}
                # Build a legacy-shaped dimension dict so we can reuse _parse_dimension.
                # Granularity lives at the column level in the latest spec.
                legacy_dim = {
                    "name": dimension_def.get("name") or column_name,
                    "type": dimension_def.get("type", "categorical"),
                    "expr": dimension_def.get("expr", column_name),
                    "description": dimension_def.get("description") or column_def.get("description"),
                    "label": dimension_def.get("label"),
                    "meta": dimension_def.get("meta", {}),
                    "config": dimension_def.get("config") or column_def.get("config"),
                }
                granularity = column_def.get("granularity") or dimension_def.get("granularity")
                if granularity:
                    legacy_dim["type_params"] = {"time_granularity": granularity}
                if dimension_def.get("validity_params"):
                    legacy_dim.setdefault("type_params", {})["validity_params"] = dimension_def["validity_params"]
                dim = self._parse_dimension(legacy_dim)
                if dim:
                    dimensions.append(dim)

        # Measures fold into inline ``type: simple`` metrics in the latest spec, so
        # the model itself has no separate measures list.
        measures = []

        agg_time_dimension = model_def.get("agg_time_dimension") or semantic_model.get("agg_time_dimension")
        defaults = model_def.get("defaults") or semantic_model.get("defaults") or {}
        default_time_dimension = agg_time_dimension or defaults.get("agg_time_dimension")

        return Model(
            name=name,
            table=table,
            description=semantic_model.get("description") or model_def.get("description"),
            primary_key=primary_key,
            relationships=relationships,
            dimensions=dimensions,
            metrics=measures,
            default_time_dimension=default_time_dimension,
            metadata={
                **_source_properties({**model_def, **semantic_model}, "primary_entity"),
                "metricflow_primary_entity": primary_entity_name,
                "metricflow_entities": entity_definitions,
            },
        )

    def _parse_dimension(self, dim_def: dict) -> Dimension | None:
        """Parse MetricFlow dimension into sqlctx dimension.

        Args:
            dim_def: Dimension definition dictionary

        Returns:
            Dimension instance or None
        """
        name = dim_def.get("name")
        if not name:
            return None

        dim_type = dim_def.get("type", "categorical")

        # MetricFlow has categorical and time types
        type_mapping = {
            "categorical": "categorical",
            "time": "time",
        }

        sqlctx_type = type_mapping.get(dim_type, "categorical")

        # For time dimensions, extract granularity from type_params
        granularity = None
        if dim_type == "time":
            type_params = dim_def.get("type_params", {})
            granularity = type_params.get("time_granularity", "day")

        # Parse metadata fields from meta
        meta = dim_def.get("meta", {})
        format_str = meta.get("format")
        value_format_name = meta.get("value_format_name")
        parent = meta.get("parent")

        # Convert expr to string if it's not None (can be various types)
        expr = dim_def.get("expr")
        sql_expr = str(expr) if expr is not None else None

        return Dimension(
            name=name,
            type=sqlctx_type,
            sql=sql_expr,
            granularity=granularity,
            description=dim_def.get("description"),
            label=dim_def.get("label"),
            format=format_str,
            value_format_name=value_format_name,
            parent=parent,
            metadata=_source_properties(dim_def, "is_partition", "type_params") or None,
        )

    @staticmethod
    def _map_agg(agg_type: str | None) -> str | None:
        """Map a MetricFlow aggregation name to a sqlctx aggregation name.

        Returns ``None`` for an aggregation sqlctx cannot represent (e.g.
        ``percentile``). Callers must skip such measures/metrics rather than
        coerce them: defaulting an unrepresentable aggregation to ``sum`` would
        silently emit wrong SQL (``SUM(amount)`` for ``agg: percentile``). A
        missing ``agg`` still defaults to ``sum`` as before.
        """
        if agg_type is None:
            return "sum"
        type_mapping = {
            "sum": "sum",
            "count": "count",
            "count_distinct": "count_distinct",
            "average": "avg",
            "avg": "avg",
            "min": "min",
            "max": "max",
            "median": "median",
            "sum_boolean": "sum",
        }
        # MetricFlow aggregation names are case-insensitive (e.g. ``SUM``).
        return type_mapping.get(agg_type.lower())

    def _parse_measure(self, measure_def: dict) -> Metric | None:
        """Parse MetricFlow measure into sqlctx measure.

        Args:
            measure_def: Metric definition dictionary

        Returns:
            Measure instance or None
        """
        name = measure_def.get("name")
        if not name:
            return None

        raw_agg = measure_def.get("agg", "sum")
        sqlctx_agg = self._map_agg(raw_agg)
        metadata = _source_properties(measure_def, "agg_time_dimension", "create_metric")
        if measure_def.get("agg_time_dimension"):
            record_import_note(
                "metric_time",
                f"Measure '{name}' retains per-measure time configuration for export only",
                severity="unsupported",
                source="MetricFlow",
            )
        percentile = _percentile_sql(measure_def, metadata) if raw_agg and raw_agg.lower() == "percentile" else None
        if sqlctx_agg is None and not percentile:
            # Aggregation sqlctx cannot represent (e.g. ``percentile``). Skip
            # rather than coerce to ``sum``, which would silently return a wrong
            # value for the measure.
            record_import_note(
                "unsupported_aggregation",
                f"measure '{name}' uses aggregation '{raw_agg}' that sqlctx cannot represent; dropped",
                severity="dropped",
                source="MetricFlow",
            )
            return None

        # Parse metadata and filters from meta
        meta = measure_def.get("meta", {})
        filters = meta.get("filters")
        format_str = meta.get("format")
        value_format_name = meta.get("value_format_name")
        drill_fields = meta.get("drill_fields")

        # Parse non_additive_dimension. MetricFlow allows a window_choice of "min"/"max"
        # (default "max" = keep the last snapshot) and window_groupings (the dimensions the
        # snapshot is taken per, e.g. balance-per-user).
        non_additive = measure_def.get("non_additive_dimension")
        non_additive_dimension = None
        non_additive_window = "max"
        non_additive_window_groupings = None
        if non_additive and isinstance(non_additive, dict):
            non_additive_dimension = non_additive.get("name")
            window_choice = non_additive.get("window_choice")
            if window_choice in ("min", "max"):
                non_additive_window = window_choice
            groupings = non_additive.get("window_groupings")
            if groupings:
                non_additive_window_groupings = list(groupings)

        # Convert expr to string if it's not None (can be int, like 1 for count)
        expr = measure_def.get("expr")
        sql_expr = str(expr) if expr is not None else None
        if sqlctx_agg == "count" and sql_expr in (None, "*"):
            sql_expr = "1"
        if raw_agg and raw_agg.lower() == "sum_boolean":
            sql_expr = _boolean_sum(sql_expr or name, metadata)

        return Metric(
            name=name,
            agg=sqlctx_agg,
            sql=percentile or sql_expr,
            sql_is_complete=bool(percentile),
            description=measure_def.get("description"),
            label=measure_def.get("label"),
            filters=filters,
            format=format_str,
            value_format_name=value_format_name,
            drill_fields=drill_fields,
            non_additive_dimension=non_additive_dimension,
            non_additive_window=non_additive_window,
            non_additive_window_groupings=non_additive_window_groupings,
            metadata=metadata or None,
        )

    @staticmethod
    def _ref_name(value):
        """Resolve a measure/metric reference that may be a bare name or a dict.

        MetricFlow allows measure/metric inputs to be either a string name or a
        mapping like ``{name: bookers, fill_nulls_with: 0, join_to_timespine: true}``.
        """
        if isinstance(value, dict):
            return value.get("name")
        return value

    def _parse_metric(self, metric_def: dict) -> Metric | None:
        """Parse MetricFlow metric into sqlctx measure.

        Supports both the legacy spec (parameters nested under ``type_params``)
        and the latest spec (parameters promoted to top-level keys, e.g.
        ``input_metrics`` / ``input_metric`` / ``numerator`` / ``base_metric``).

        Args:
            metric_def: Metric definition dictionary

        Returns:
            Measure instance or None
        """
        name = metric_def.get("name")
        if not name:
            return None

        metric_type = metric_def.get("type", "simple")

        # Map MetricFlow metric types to sqlctx metric types.
        # Note: "simple" maps to None (untyped) since we removed the simple type.
        type_mapping = {
            "simple": None,  # Untyped metric with sql expression
            "ratio": "ratio",
            "derived": "derived",
            "cumulative": "cumulative",
            "conversion": "conversion",
        }

        if metric_type not in type_mapping:
            record_import_note(
                "unsupported_metric_type",
                f"metric '{name}' has unsupported type '{metric_type}'; dropped",
                severity="dropped",
                source="MetricFlow",
            )
            return None  # Skip genuinely unsupported metric types
        sqlctx_type = type_mapping[metric_type]

        # Type-specific parameters. In the latest spec these are promoted to the
        # top level; in the legacy spec they live under ``type_params``.
        type_params = metric_def.get("type_params") or {}

        # Conversion metrics have a dedicated parsing path.
        if metric_type == "conversion":
            return self._parse_conversion_metric(name, metric_def, type_params)

        expr = None
        agg = None
        numerator = None
        denominator = None
        window = None
        grain_to_date = None
        metadata = _source_properties(metric_def, "time_granularity", "agg_time_dimension")
        fill_nulls_with = metric_def.get("fill_nulls_with", type_params.get("fill_nulls_with"))
        if "time_granularity" in metric_def or "agg_time_dimension" in metric_def:
            record_import_note(
                "metric_time",
                f"Metric '{name}' retains per-metric time configuration for export only",
                severity="unsupported",
                source="MetricFlow",
            )
        if metric_def.get("join_to_timespine") or type_params.get("join_to_timespine"):
            metadata["metricflow_join_to_timespine"] = True

        if metric_type == "simple":
            # ``measure`` (legacy) or ``agg``/``expr`` (latest). Latest-spec simple
            # metrics defined inline on a model fold the measure into the metric and
            # carry ``agg`` plus an optional ``expr`` at the top level.
            measure = type_params.get("measure")
            if measure is None and "measure" in metric_def:
                measure = metric_def.get("measure")
            top_agg = metric_def.get("agg")
            if top_agg is not None:
                # Latest-spec folded measure: keep the aggregation and column expr.
                agg = self._map_agg(top_agg)
                percentile = _percentile_sql(metric_def, metadata) if top_agg.lower() == "percentile" else None
                if agg is None and not percentile:
                    # Aggregation sqlctx cannot represent (e.g. ``percentile``).
                    # Skip the metric rather than coerce to ``sum``, which would
                    # silently return a wrong value.
                    record_import_note(
                        "unsupported_aggregation",
                        f"metric '{name}' uses unsupported aggregation '{top_agg}'; dropped",
                        severity="dropped",
                        source="MetricFlow",
                    )
                    return None
                raw_expr = metric_def.get("expr")
                expr = percentile or (str(raw_expr) if raw_expr is not None else None)
                if top_agg.lower() == "sum_boolean":
                    expr = _boolean_sum(expr or name, metadata)
            elif measure is not None:
                expr = self._ref_name(measure)
                if isinstance(measure, dict):
                    metadata["metricflow_measure"] = deepcopy(measure)
                    fill_nulls_with = measure.get("fill_nulls_with", fill_nulls_with)
                    if measure.get("join_to_timespine"):
                        metadata["metricflow_join_to_timespine"] = True
            elif metric_def.get("expr") is not None:
                expr = str(metric_def.get("expr"))
            else:
                # Inline latest-spec simple metric: the measure shares the metric name.
                expr = name

        elif metric_type == "ratio":
            inputs = {}
            for role in ("numerator", "denominator"):
                value = type_params.get(role, metric_def.get(role))
                inputs[role] = deepcopy(value) if isinstance(value, dict) else {"name": value}
            numerator = inputs["numerator"]["name"]
            denominator = inputs["denominator"]["name"]
            metadata["metricflow_ratio_inputs"] = inputs

        elif metric_type == "derived":
            expr = type_params.get("expr", metric_def.get("expr"))
            # Per-input modifiers (offset_window / offset_to_grain / alias) live on
            # each entry of the metrics list. sqlctx auto-detects derived
            # dependencies from the expression, so retain the raw inputs in
            # metadata for round-tripping and offset support.
            input_metrics = type_params.get("metrics")
            if input_metrics is None:
                input_metrics = metric_def.get("input_metrics")
            input_summary = self._summarize_input_metrics(input_metrics)
            if input_summary:
                metadata["input_metrics"] = input_summary
                metadata["metricflow_source_expression"] = expr

        elif metric_type == "cumulative":
            # Base measure: ``measure`` (legacy) or ``input_metric`` (latest).
            cumulative_params = type_params.get("cumulative_type_params") or {}
            measure = type_params.get("measure")
            if measure is None:
                measure = cumulative_params.get("metric", metric_def.get("input_metric"))
            expr = self._ref_name(measure)
            if measure is not None:
                metadata["metricflow_cumulative_input"] = deepcopy(measure)
                metadata["metricflow_cumulative_input_key"] = "measure" if "measure" in type_params else "metric"
                if isinstance(measure, dict) and any(
                    measure.get(key) is not None
                    for key in ("filter", "offset_window", "offset_to_grain", "fill_nulls_with", "join_to_timespine")
                ):
                    record_import_note(
                        "cumulative_input_modifiers",
                        f"Metric '{name}' retains input modifiers for export; they are not executed",
                        severity="unsupported",
                        source="MetricFlow",
                    )

            # Window / grain_to_date / period_agg can sit directly under
            # type_params (legacy convenience), under cumulative_type_params
            # (canonical legacy), or be promoted to the top level (latest).
            cumulative_params = type_params.get("cumulative_type_params") or {}
            window = type_params.get("window") or cumulative_params.get("window") or metric_def.get("window")
            grain_to_date = (
                type_params.get("grain_to_date")
                or cumulative_params.get("grain_to_date")
                or metric_def.get("grain_to_date")
            )
            period_agg = (
                cumulative_params.get("period_agg") or type_params.get("period_agg") or metric_def.get("period_agg")
            )
            if period_agg:
                metadata["period_agg"] = period_agg
                record_import_note(
                    "cumulative_period_agg",
                    f"Metric '{name}' retains period_agg '{period_agg}' for export; it is not executed",
                    severity="unsupported",
                    source="MetricFlow",
                )

        # Parse filter (single string in MetricFlow)
        filter_expr = metric_def.get("filter")
        filters = [filter_expr] if filter_expr else None
        if metadata.get("metricflow_join_to_timespine"):
            record_import_note(
                "join_to_timespine",
                f"Metric '{name}' requires a dbt time spine; missing time buckets are not generated",
                severity="unsupported",
                source="MetricFlow",
            )

        # Parse display metadata from meta
        meta = metric_def.get("meta", {})
        format_str = meta.get("format")
        value_format_name = meta.get("value_format_name")
        drill_fields = meta.get("drill_fields")
        extends = meta.get("extends")

        return Metric(
            name=name,
            type=sqlctx_type,
            agg=agg,
            description=metric_def.get("description"),
            label=metric_def.get("label"),
            sql=expr,
            sql_is_complete="metricflow_percentile" in metadata,
            numerator=numerator,
            denominator=denominator,
            window=window,
            grain_to_date=grain_to_date,
            filters=filters,
            fill_nulls_with=fill_nulls_with,
            format=format_str,
            value_format_name=value_format_name,
            drill_fields=drill_fields,
            extends=extends,
            metadata=metadata or None,
        )

    def _summarize_input_metrics(self, input_metrics) -> list[dict] | None:
        """Capture per-input derived modifiers (offset_window / offset_to_grain / alias / filter).

        Args:
            input_metrics: The ``metrics`` (legacy) / ``input_metrics`` (latest) list.

        Returns:
            A normalized list of input descriptors, or None when there is nothing
            worth retaining.
        """
        if not input_metrics:
            return None
        summary = []
        for entry in input_metrics:
            if isinstance(entry, dict):
                summary.append(deepcopy(entry))
            else:
                summary.append({"name": entry})
        return summary or None

    @staticmethod
    def _rewrite_input_aliases(expr: str, bindings: dict[str, str]) -> str:
        """Replace parsed column spans once, preserving SQL literals, comments and functions."""
        from sqlctx.sql.fragment import rewrite_sql_column_spans

        aliases = {alias: ref for alias, ref in bindings.items() if alias != ref}
        if not aliases:
            return expr
        rewritten = rewrite_sql_column_spans(
            expr, lambda column, _: aliases.get(column.name) if not column.table else None
        )
        if rewritten is None:
            raise ValueError(f"Cannot resolve MetricFlow input aliases in {expr!r}")
        return rewritten

    def _parse_conversion_metric(self, name: str, metric_def: dict, type_params: dict) -> Metric | None:
        """Record a MetricFlow conversion metric as non-queryable metadata.

        Handles both the legacy shape (``type_params.conversion_type_params`` with
        ``base_measure`` / ``conversion_measure``) and the latest shape (promoted
        top-level ``base_metric`` / ``conversion_metric`` / ``entity`` keys).

        MetricFlow conversion metrics reference base/conversion *measures*, but
        sqlctx's ``type: conversion`` funnel filters an ``event_type``
        dimension by a string literal (e.g. ``WHERE event_type = 'visit'``). The
        measure name is not such a filter, so registering a queryable conversion
        metric would either fail to find an ``event_type`` dimension or silently
        compute wrong conversions (``WHERE event_type = 'order_count'``). Until a
        faithful measure-predicate mapping exists, the spec is captured in
        ``self.conversion_metrics`` (surfaced on
        ``graph.metadata["metricflow_conversion_metrics"]``) and no metric is
        registered, so the parsed graph never exposes a broken conversion metric.

        Args:
            name: Metric name.
            metric_def: Raw metric definition.
            type_params: The metric's ``type_params`` (may be empty in latest spec).

        Returns:
            ``None`` always; the conversion spec is retained as metadata instead.
        """
        conv = type_params.get("conversion_type_params") or {}

        # base/conversion event measures: legacy uses base_measure/conversion_measure,
        # latest uses base_metric/conversion_metric promoted to the top level.
        base = self._ref_name(conv.get("base_measure"))
        if base is None:
            base = self._ref_name(metric_def.get("base_metric"))
        conversion = self._ref_name(conv.get("conversion_measure"))
        if conversion is None:
            conversion = self._ref_name(metric_def.get("conversion_metric"))

        entity = conv.get("entity") or metric_def.get("entity")
        window = conv.get("window") or metric_def.get("window")
        # MetricFlow uses both "conversion" and "conversions" for the count flavor.
        calculation = conv.get("calculation") or metric_def.get("calculation") or "conversion_rate"
        constant_properties = conv.get("constant_properties") or metric_def.get("constant_properties")

        if not base or not conversion or not entity:
            # Not enough information to describe a valid conversion metric.
            return None

        self.conversion_metrics[name] = {
            "name": name,
            "description": metric_def.get("description"),
            "label": metric_def.get("label"),
            "entity": entity,
            "base_measure": base,
            "conversion_measure": conversion,
            "window": window,
            "calculation": calculation,
            "constant_properties": constant_properties,
            "filter": metric_def.get("filter"),
            "source_definition": deepcopy(metric_def),
        }
        record_import_note(
            "conversion_metric",
            f"Metric '{name}' is retained for export but conversion semantics are not executed",
            severity="unsupported",
            source="MetricFlow",
        )
        return None

    def export(self, graph: SemanticGraph, output_path: str | Path) -> None:
        """Export semantic graph to MetricFlow YAML format.

        Args:
            graph: Semantic graph to export
            output_path: Path to output YAML file
        """
        output_path = Path(output_path)

        # Resolve inheritance first
        from sqlctx.core.inheritance import (
            resolve_metric_inheritance,
            resolve_model_inheritance,
        )

        resolved_models = resolve_model_inheritance(graph.models)
        resolved_metrics = resolve_metric_inheritance(graph.metrics) if graph.metrics else {}
        security_problems = [
            (
                "security",
                model.name,
                f"Model '{model.name}' declares security rules that MetricFlow export cannot represent",
            )
            for model in resolved_models.values()
            if model.security is not None
        ]
        if security_problems:
            reject_unsupported_export("metricflow", security_problems)

        # Export semantic models
        semantic_models = []
        for model in resolved_models.values():
            semantic_model = self._export_semantic_model(model)
            semantic_models.append(semantic_model)
        self._export_relationship_targets(resolved_models, semantic_models)

        data = {"semantic_models": semantic_models}
        simple_metrics = {}

        # Lower source-only folded metrics through the same legacy conversion
        # without registering them on a live layer or publishing them for queries.
        owners_by_name = dict(graph.metric_owners)
        if unbound_aggregates := graph.metadata.get("metricflow_unbound_aggregates"):
            from sqlctx.core.registry import reset_current_layer, set_current_layer

            resolved_metrics = dict(resolved_metrics)
            token = set_current_layer(None)
            try:
                for name, state in unbound_aggregates.items():
                    if name in resolved_metrics:
                        continue
                    resolved_metrics[name] = Metric.model_validate(state["metric"])
                    if state["owner"]:
                        owners_by_name[name] = state["owner"]
            finally:
                reset_current_layer(token)

        # Export metrics if present
        if resolved_metrics:
            data["metrics"] = []
            measure_names = {measure["name"] for model in semantic_models for measure in model.get("measures", [])}
            for metric in resolved_metrics.values():
                metadata = metric.metadata or {}
                if metadata.get("metricflow_input_helper"):
                    continue
                for ref, original in metadata.get("metricflow_bound_operands", {}).items():
                    if _bound_input(graph, ref) != original:
                        raise ValueError(f"Reconcile edited input '{ref}' with its MetricFlow filter before export")
                exported = self._export_metric(metric, graph)
                if (
                    not metric.type
                    and (metric.agg or metadata.get("metricflow_percentile"))
                    and not metadata.get("metricflow_base_measure")
                ):
                    # This exporter emits the legacy semantic_models schema.
                    # Lower folded latest-spec aggregates into model measures
                    # and a simple reference instead of mixing schema versions.
                    import sqlglot
                    from sqlglot import exp

                    if metric.agg and self._map_agg(metric.agg) is None:
                        record_export_note(
                            "metric_aggregation",
                            f"Metric '{metric.name}' has unsupported aggregation '{metric.agg}'",
                            severity="unsupported",
                            source="MetricFlow",
                        )
                        continue
                    expression = sqlglot.parse_one("1" if metric.sql_expr == "*" else metric.sql_expr)
                    owners = {column.table for column in expression.find_all(exp.Column) if column.table}
                    if metric.name in owners_by_name:
                        owners.add(owners_by_name[metric.name])
                    if len(owners) != 1 or not owners.issubset(resolved_models):
                        raise ValueError(f"Cannot determine owning model for MetricFlow metric {metric.name!r}")
                    owner = owners.pop()
                    for column in expression.find_all(exp.Column):
                        if column.table == owner:
                            column.set("table", None)
                    # Use a distinct, globally unique measure name so resolving
                    # the simple metric does not self-reference the graph metric.
                    measure_name = f"{metric.name}_measure"
                    suffix = 2
                    while measure_name in measure_names or measure_name in resolved_metrics:
                        measure_name = f"{metric.name}_measure_{suffix}"
                        suffix += 1
                    measure_names.add(measure_name)
                    model_def = next(model for model in semantic_models if model["name"] == owner)
                    measure_def = {
                        "name": measure_name,
                        "agg": "average" if metric.agg == "avg" else metric.agg,
                        "expr": expression.sql(),
                    }
                    _restore_aggregation(metric, measure_def)
                    if "agg_time_dimension" in exported:
                        measure_def["agg_time_dimension"] = exported.pop("agg_time_dimension")
                    model_def.setdefault("measures", []).append(measure_def)
                    exported.pop("agg", None)
                    exported.pop("expr", None)
                    exported["type_params"] = {"measure": self._measure_reference(metric, measure_name)}
                if exported["type"] == "simple" and "measure" in exported.get("type_params", {}):
                    simple_metrics[metric.name] = exported
                data["metrics"].append(exported)

        # Saved queries and conversion metrics have source representations even though
        # they are not executable graph objects. Keep them out of native query planning.
        saved_definitions = graph.metadata.get("metricflow_saved_query_definitions") or {}
        if "saved_queries" in graph.metadata:
            data["saved_queries"] = [
                self._export_saved_query(sq, saved_definitions.get(name))
                for name, sq in graph.metadata["saved_queries"].items()
            ]
        elif saved_definitions:
            data["saved_queries"] = deepcopy(list(saved_definitions.values()))
        for spec in (graph.metadata.get("metricflow_conversion_metrics") or {}).values():
            data.setdefault("metrics", []).append(self._export_conversion_metric(spec, simple_metrics))
        for name, source in graph.metadata.get("metricflow_unbound_metrics", {}).items():
            if name not in resolved_metrics:
                data.setdefault("metrics", []).append(deepcopy(source))

        output_path.parent.mkdir(parents=True, exist_ok=True)

        with open(output_path, "w") as f:
            yaml.dump(data, f, sort_keys=False, default_flow_style=False)

    @staticmethod
    def _export_relationship_targets(models: dict[str, Model], definitions: list[dict]) -> None:
        """Give a native foreign role a matching primary or unique entity on its target."""
        entities = {definition["name"]: definition["entities"] for definition in definitions}
        owners: dict[str, set[str]] = {}
        for name, declarations in entities.items():
            for entity in declarations:
                if entity.get("type") in ("primary", "unique"):
                    owners.setdefault(entity["name"], set()).add(name)
        for model in models.values():
            for rel in model.relationships:
                if rel.type != "many_to_one" or rel.sql or not rel.foreign_key_columns:
                    continue
                target = models.get(rel.related_model)
                if not target:
                    continue  # A project fragment can refer to entities declared in other files.
                if owners.get(rel.name, set()) - {target.name, model.name}:
                    record_export_note(
                        "ambiguous_entity",
                        f"Foreign entity '{model.name}.{rel.name}' would resolve to multiple targets",
                        severity="unsupported",
                        source="MetricFlow",
                    )
                    continue
                key = rel.related_key or next(iter(target.primary_key_columns), None)
                matches = [entity for entity in entities[target.name] if entity["name"] == rel.name]
                if any(
                    entity.get("type") in ("primary", "unique") and (entity.get("expr") or entity["name"]) == key
                    for entity in matches
                ):
                    continue
                if not matches and key and target is not model:
                    entities[target.name].append({"name": rel.name, "type": "unique", "expr": key})
                    owners.setdefault(rel.name, set()).add(target.name)
                    continue
                record_export_note(
                    "relationship",
                    f"Foreign entity '{model.name}.{rel.name}' has no matching key on '{target.name}'",
                    severity="unsupported",
                    source="MetricFlow",
                )

    @staticmethod
    def _export_saved_query(spec: dict, source: dict | None = None) -> dict:
        result = deepcopy(source or {})
        for key in ("name", "description", "label", "exports"):
            if spec.get(key) is None:
                result.pop(key, None)
            elif spec[key] != [] or key in result:
                result[key] = deepcopy(spec[key])
        params = result.setdefault("query_params", {})
        for key in ("metrics", "group_by", "where", "order_by", "limit"):
            if spec.get(key) is None:
                params.pop(key, None)
            elif spec[key] != [] or key in params:
                params[key] = deepcopy(spec[key])
        return result

    @staticmethod
    def _export_conversion_metric(spec: dict, simple_metrics: dict[str, dict]) -> dict:
        source = deepcopy(spec.get("source_definition") or {})
        if source.get("type_params", {}).get("conversion_type_params"):
            params = source["type_params"]["conversion_type_params"]
            for key in ("name", "description", "label", "filter"):
                if spec.get(key) is None:
                    source.pop(key, None)
                else:
                    source[key] = deepcopy(spec[key])
            for key in ("entity", "window", "calculation", "constant_properties"):
                value = spec.get(key)
                if value is None:
                    params.pop(key, None)
                elif key != "calculation" or key in params or value != "conversion_rate":
                    params[key] = deepcopy(value)
            for key in ("base_measure", "conversion_measure"):
                reference = spec.get(key)
                if not reference:
                    raise ValueError(f"Conversion metric '{spec['name']}' requires {key} for export")
                original_reference = params.get(key)
                params[key] = (
                    {**original_reference, "name": reference} if isinstance(original_reference, dict) else reference
                )
            return source
        # Latest folded metrics must refer to their generated legacy measures.
        params = {
            key: deepcopy(spec[key])
            for key in ("entity", "window", "calculation", "constant_properties")
            if spec.get(key) is not None
        }
        for key in ("base_measure", "conversion_measure"):
            reference = spec[key]
            source_key = "base_metric" if key == "base_measure" else "conversion_metric"
            original_reference = source.get(source_key)
            modifiers = deepcopy(original_reference) if isinstance(original_reference, dict) else {}
            if source.get("base_metric") is not None or source.get("conversion_metric") is not None:
                metric = simple_metrics.get(reference)
                if metric is None:
                    raise ValueError(
                        f"Cannot lower conversion metric '{spec['name']}' input '{reference}' to a legacy measure"
                    )
                # A legacy conversion reads the measure directly, bypassing
                # both the simple metric's filter and its input modifiers.
                measure = deepcopy(metric["type_params"]["measure"])
                reference = measure.pop("name")
                predicates = [p for p in (measure.get("filter"), metric.get("filter"), modifiers.get("filter")) if p]
                modifiers = {**measure, **modifiers}
                if predicates:
                    modifiers["filter"] = (
                        predicates[0] if len(predicates) == 1 else " AND ".join(f"({p})" for p in predicates)
                    )
            params[key] = {**modifiers, "name": reference} if modifiers else reference
        promoted = {"base_metric", "conversion_metric", "entity", "window", "calculation", "constant_properties"}
        result = {key: value for key, value in source.items() if key not in promoted}
        for key in ("name", "description", "label", "filter"):
            if spec.get(key) is None:
                result.pop(key, None)
            else:
                result[key] = deepcopy(spec[key])
        result.update(type="conversion", type_params={"conversion_type_params": params})
        return result

    def _export_semantic_model(self, model: Model) -> dict:
        """Export model to MetricFlow semantic model.

        Args:
            model: Model to export

        Returns:
            Semantic model definition dictionary
        """
        result = {"name": model.name, **_properties(model)}

        if model.sql:
            result["sql"] = model.sql
            record_export_note(
                "model_sql",
                f"Model '{model.name}' uses SQL without a dbt model ref; emitted as a sqlctx extension",
                severity="unsupported",
                source="MetricFlow",
            )
        elif model.table:
            result["model"] = f"ref('{model.table.split('.')[-1]}')"
            if "." in model.table:
                record_export_note(
                    "table_qualification",
                    f"Model '{model.name}' loses warehouse qualification '{model.table}' when exported as a dbt ref",
                    severity="approximated",
                    source="MetricFlow",
                )

        if model.description:
            result["description"] = model.description

        # Export entities (convert from relationships and primary_key)
        result["entities"] = []

        # Add primary entity
        source_entities = (model.metadata or {}).get("metricflow_entities")
        if len(model.primary_key_columns) > 1:
            raise ValueError(f"MetricFlow cannot represent composite primary key on '{model.name}'")
        if model.primary_key_columns and (
            source_entities is None or any(e.get("type", "primary") == "primary" for e in source_entities)
        ):
            primary = next((e for e in source_entities or [] if e.get("type", "primary") == "primary"), {})
            result["entities"].append(
                {
                    **deepcopy(primary),
                    "name": (model.metadata or {}).get("metricflow_primary_entity", model.name),
                    "type": "primary",
                    "expr": model.primary_key_columns[0],
                }
            )
        elif model.dimensions and not result.get("primary_entity"):
            record_export_note(
                "missing_primary_entity",
                f"Model '{model.name}' has dimensions without a primary entity",
                severity="unsupported",
                source="MetricFlow",
            )

        for entity in (model.metadata or {}).get("metricflow_entities", []):
            if entity.get("type") == "unique":
                result["entities"].append(deepcopy(entity))
            elif entity.get("type") == "natural":
                result["entities"].append(deepcopy(entity))
                record_export_note(
                    "natural_entity",
                    f"Natural entity '{entity.get('name')}' is preserved without SCD execution",
                    severity="unsupported",
                    source="MetricFlow",
                )

        # Add foreign entities from relationships
        for rel in model.relationships:
            if (rel.metadata or {}).get("metricflow_shared_entity"):
                continue  # Reconstructed from both models' primary/unique declarations.
            if rel.type == "many_to_one":
                if len(rel.foreign_key_columns) > 1 or len(rel.primary_key_columns) > 1:
                    raise ValueError(f"MetricFlow cannot represent composite relationship '{model.name}.{rel.name}'")
                if not rel.foreign_key_columns or rel.sql:
                    record_export_note(
                        "relationship",
                        f"Relationship '{model.name}.{rel.name}' requires a single foreign key",
                        severity="unsupported",
                        source="MetricFlow",
                    )
                    continue
                foreign = next(
                    (e for e in source_entities or [] if e.get("type") == "foreign" and e.get("name") == rel.name), {}
                )
                result["entities"].append(
                    {
                        **deepcopy(foreign),
                        "name": rel.name,
                        "type": "foreign",
                        "expr": rel.foreign_key_columns[0],
                    }
                )
            else:
                record_export_note(
                    "relationship",
                    f"Relationship '{model.name}.{rel.name}' ({rel.type}) has no foreign entity translation; omitted",
                    severity="unsupported",
                    source="MetricFlow",
                )

        # Export dimensions
        if model.dimensions:
            result["dimensions"] = []
            for dim in model.dimensions:
                dim_def = {
                    "name": dim.name,
                    "type": "time" if dim.type == "time" else "categorical",
                    **_properties(dim),
                }

                if dim.sql:
                    dim_def["expr"] = dim.sql

                if dim.type == "time" and dim.granularity:
                    dim_def.setdefault("type_params", {})["time_granularity"] = dim.granularity

                if dim.description:
                    dim_def["description"] = dim.description
                if dim.label:
                    dim_def["label"] = dim.label

                # Add metadata fields
                if dim.format:
                    dim_def["meta"] = dim_def.get("meta", {})
                    dim_def["meta"]["format"] = dim.format
                if dim.value_format_name:
                    dim_def["meta"] = dim_def.get("meta", {})
                    dim_def["meta"]["value_format_name"] = dim.value_format_name

                # Add hierarchy parent info (MetricFlow doesn't have native hierarchies, use meta)
                if dim.parent:
                    dim_def["meta"] = dim_def.get("meta", {})
                    dim_def["meta"]["parent"] = dim.parent

                result["dimensions"].append(dim_def)

        # Export measures
        if model.metrics:
            result["measures"] = []
            for measure in model.metrics:
                measure_def = {"name": measure.name, **_properties(measure)}
                percentile = (measure.metadata or {}).get("metricflow_percentile")
                if measure.type is not None or (measure.agg is None and not percentile):
                    record_export_note(
                        "model_metric",
                        f"Model metric '{model.name}.{measure.name}' cannot be represented as a legacy aggregate measure",
                        severity="unsupported",
                        source="MetricFlow",
                    )

                # Map agg types
                agg_mapping = {
                    "sum": "sum",
                    "count": "count",
                    "count_distinct": "count_distinct",
                    "avg": "average",
                    "min": "min",
                    "max": "max",
                    "median": "median",
                }
                if measure.agg not in agg_mapping and not percentile:
                    if measure.agg:
                        record_export_note(
                            "model_metric",
                            f"Measure '{model.name}.{measure.name}' has unsupported aggregation '{measure.agg}'",
                            severity="unsupported",
                            source="MetricFlow",
                        )
                    continue
                if measure.agg:
                    measure_def["agg"] = agg_mapping[measure.agg]

                if measure.agg == "count" and measure.sql in (None, "*"):
                    measure_def["expr"] = "1"
                elif measure.sql:
                    measure_def["expr"] = measure.sql
                _restore_aggregation(measure, measure_def)

                if measure.description:
                    measure_def["description"] = measure.description
                if measure.label:
                    measure_def["label"] = measure.label

                # Add metric-level filters
                if measure.filters:
                    conditional = filtered_measure_sql(measure, model.name) if measure.agg else None
                    if conditional is None:
                        record_export_note(
                            "measure_filter",
                            f"Measure '{model.name}.{measure.name}' filters are retained in metadata only",
                            severity="unsupported",
                            source="MetricFlow",
                        )
                        measure_def.setdefault("meta", {})["filters"] = measure.filters
                    else:
                        # dbt measures have no filter property. Filter the
                        # aggregate input so dbt itself applies the predicate.
                        measure_def.update(agg=agg_mapping[measure.agg], expr=conditional)

                # Add metadata fields
                if measure.format:
                    measure_def["meta"] = measure_def.get("meta", {})
                    measure_def["meta"]["format"] = measure.format
                if measure.value_format_name:
                    measure_def["meta"] = measure_def.get("meta", {})
                    measure_def["meta"]["value_format_name"] = measure.value_format_name
                if measure.drill_fields:
                    measure_def["meta"] = measure_def.get("meta", {})
                    measure_def["meta"]["drill_fields"] = measure.drill_fields
                if measure.non_additive_dimension:
                    non_additive_def = {"name": measure.non_additive_dimension}
                    # Only emit window_choice when it differs from the MetricFlow default
                    # ("max" = keep the last snapshot), to keep exports minimal.
                    if getattr(measure, "non_additive_window", "max") == "min":
                        non_additive_def["window_choice"] = "min"
                    if getattr(measure, "non_additive_window_groupings", None):
                        groupings = measure.non_additive_window_groupings
                        original = (measure.metadata or {}).get("metricflow_groupings")
                        if original and groupings == original["resolved"]:
                            groupings = original["source"]
                        non_additive_def["window_groupings"] = list(groupings)
                    measure_def["non_additive_dimension"] = non_additive_def

                result["measures"].append(measure_def)

        # Export model-level default_time_dimension
        if model.default_time_dimension:
            result["defaults"] = {"agg_time_dimension": model.default_time_dimension}
            if model.default_grain:
                result["meta"] = result.get("meta", {})
                result["meta"]["default_grain"] = model.default_grain

        # Export segments (as meta since MetricFlow doesn't have native segment support)
        if model.segments:
            result["meta"] = result.get("meta", {})
            result["meta"]["segments"] = []
            for segment in model.segments:
                segment_def = {"name": segment.name, "sql": segment.sql}
                if segment.description:
                    segment_def["description"] = segment.description
                result["meta"]["segments"].append(segment_def)

        # Note: inheritance is resolved before export, so extends field is not exported

        return result

    @staticmethod
    def _measure_reference(metric: Metric, name: str) -> dict:
        metadata = metric.metadata or {}
        reference = deepcopy(metadata.get("metricflow_measure", {}))
        reference["name"] = name
        if metric.fill_nulls_with is not None:
            reference["fill_nulls_with"] = metric.fill_nulls_with
        else:
            reference.pop("fill_nulls_with", None)
        if metadata.get("metricflow_join_to_timespine"):
            reference["join_to_timespine"] = True
        return reference

    def _export_metric(self, measure: Metric, graph) -> dict:
        """Export measure to MetricFlow format.

        Args:
            measure: Metric to export

        Returns:
            Measure definition dictionary
        """
        # Determine export type - untyped metrics with sql should be exported as "simple"
        export_type = measure.type or ("simple" if measure.agg or measure.sql else None)
        if export_type not in {"simple", "ratio", "derived", "cumulative"}:
            record_export_note(
                "metric_type",
                f"Metric '{measure.name}' has no MetricFlow translation for type '{export_type}'",
                severity="unsupported",
                source="MetricFlow",
            )

        result = {
            "name": measure.name,
            "type": export_type,
            **_properties(measure),
        }

        if measure.description:
            result["description"] = measure.description
        if measure.label:
            result["label"] = measure.label

        # Type-specific params
        type_params = {}

        # Folded simple metrics carry their aggregation and row expression in
        # the latest spec; they are not references to a legacy model measure.
        metadata = measure.metadata or {}
        if metadata.get("metricflow_base_measure"):
            if [measure.agg, measure.sql, measure.sql_is_complete] != metadata[
                "metricflow_bound_expression"
            ] or measure.filters != metadata["metricflow_bound_filters"]:
                raise ValueError(
                    f"Reconcile edited filtered metric '{measure.name}' with its original measure before export"
                )
            type_params["measure"] = self._measure_reference(measure, metadata["metricflow_base_measure"])
        elif not measure.type and measure.agg:
            result["agg"] = measure.agg
            if measure.sql is not None:
                result["expr"] = measure.sql

        # Untyped metrics without an aggregation are legacy measure references.
        elif not measure.type and measure.sql:
            reference = measure.name if measure.sql == metadata.get("metricflow_self_reference") else measure.sql
            type_params["measure"] = self._measure_reference(measure, reference)

        elif measure.type == "ratio":
            for role in ("numerator", "denominator"):
                ref = getattr(measure, role)
                source = metadata.get("metricflow_ratio_inputs", {}).get(role, {})
                if ref == metadata.get("metricflow_ratio_bindings", {}).get(role, source.get("name")):
                    type_params[role] = deepcopy(source)
                else:
                    type_params[role] = {"name": ref}

        elif measure.type == "derived":
            if measure.sql:
                type_params["expr"] = measure.sql
            metadata = measure.metadata or {}
            inputs = metadata.get("input_metrics")
            if inputs:
                if measure.sql != metadata.get("metricflow_imported_expression"):
                    raise ValueError(
                        f"Derived metric '{measure.name}' was edited; reconcile its stored input aliases/modifiers before export"
                    )
                type_params["expr"] = metadata.get("metricflow_source_expression", measure.sql)
                type_params["metrics"] = deepcopy(inputs)
            else:
                dependencies = measure.get_dependencies(graph)
                if dependencies:
                    type_params["metrics"] = [{"name": m} for m in sorted(dependencies)]

        elif measure.type == "cumulative":
            metadata = measure.metadata or {}
            params = {}
            if measure.window:
                params["window"] = measure.window
            if measure.grain_to_date:
                params["grain_to_date"] = measure.grain_to_date
            if metadata.get("period_agg") is not None:
                params["period_agg"] = metadata["period_agg"]
            reference = metadata.get("metricflow_cumulative_input")
            if (
                isinstance(reference, dict)
                and reference.get("filter")
                and "metricflow_bound_filters" in metadata
                and measure.filters != metadata["metricflow_bound_filters"]
            ):
                # The edited population now belongs entirely on the cumulative
                # metric. Replaying the old input predicate would apply both.
                reference = deepcopy(reference)
                reference.pop("filter")
            if self._ref_name(reference) != measure.sql:
                reference = measure.sql
            if not reference:
                raise ValueError(
                    f"Cumulative metric '{measure.name}' needs an input metric/measure for MetricFlow export"
                )
            if metadata.get("metricflow_cumulative_input_key", "measure") == "measure":
                type_params["measure"] = deepcopy(reference)
            else:
                params["metric"] = deepcopy(reference)
            if params:
                type_params["cumulative_type_params"] = params

        if measure.type and measure.fill_nulls_with is not None:
            type_params["fill_nulls_with"] = measure.fill_nulls_with
        if measure.type and metadata.get("metricflow_join_to_timespine"):
            type_params["join_to_timespine"] = True
        if type_params:
            result["type_params"] = type_params

        filters = measure.filters
        if measure.type in ("ratio", "derived") and "metricflow_source_filters" in metadata:
            if filters:
                raise ValueError(
                    f"Reconcile edited filters on '{measure.name}' with its MetricFlow inputs before export"
                )
            filters = metadata["metricflow_source_filters"]
        elif filters == metadata.get("metricflow_bound_filters"):
            filters = metadata.get("metricflow_source_filters")
        if filters:
            result["filter"] = (
                filters[0] if len(filters) == 1 else " AND ".join(f"({predicate})" for predicate in filters)
            )

        # Add metadata fields for graph-level metrics
        if measure.format or measure.value_format_name or measure.drill_fields:
            result["meta"] = result.get("meta", {})
            if measure.format:
                result["meta"]["format"] = measure.format
            if measure.value_format_name:
                result["meta"]["value_format_name"] = measure.value_format_name
            if measure.drill_fields:
                result["meta"]["drill_fields"] = measure.drill_fields
            # Note: inheritance is resolved before export, so extends field is not exported

        return result

    def _resolve_relationship_names(self, graph: SemanticGraph) -> None:
        """Resolve MetricFlow entity names to actual model names.

        Declared primary/unique entities determine the model and backing key.
        Singular/plural model names are a fallback for undeclared owners only.

        Args:
            graph: Semantic graph with models
        """
        model_names = set(graph.models)
        owners: dict[str, list[tuple[str, str]]] = {}
        for model in graph.models.values():
            for entity in (model.metadata or {}).get("metricflow_entities", []):
                if entity.get("type", "primary") in ("primary", "unique") and entity.get("name"):
                    owners.setdefault(entity["name"], []).append((model.name, entity.get("expr") or entity["name"]))
        for model in graph.models.values():
            for rel in model.relationships:
                candidates = [(name, key) for name, key in owners.get(rel.name, []) if name != model.name]
                if len(candidates) == 1:
                    resolved_name, key = candidates[0]
                    rel.target_model = resolved_name if resolved_name != rel.name else None
                    rel.primary_key = key
                elif len(candidates) > 1:
                    record_import_note(
                        "ambiguous_entity",
                        f"Entity '{rel.name}' on '{model.name}' has multiple primary/unique owners: {[name for name, _ in candidates]}",
                        severity="unsupported",
                        source="MetricFlow",
                    )
                elif rel.related_model not in model_names:
                    resolved_name = self._resolve_entity_to_model(rel.related_model, model_names)
                    if resolved_name:
                        rel.target_model = resolved_name if resolved_name != rel.name else None

        # A shared primary/unique entity is also joinable without an explicit
        # foreign entity. Only add unambiguous pairs, once, in stable order.
        for entity, entries in owners.items():
            if len(entries) != 2:
                continue
            (left, left_key), (right, right_key) = sorted(entries)
            if left == right:
                continue
            source, target = graph.models[left], graph.models[right]
            if any(r.related_model == right or r.name == right for r in source.relationships) or any(
                r.related_model == left for r in target.relationships
            ):
                record_import_note(
                    "ambiguous_entity",
                    f"Shared entity '{entity}' is an additional join between '{left}' and '{right}'",
                    severity="unsupported",
                    source="MetricFlow",
                )
                continue
            source.relationships.append(
                Relationship(
                    name=right,
                    type="one_to_one",
                    primary_key=left_key,
                    foreign_key=right_key,
                    metadata={"metricflow_shared_entity": entity},
                )
            )

    def _resolve_entity_to_model(self, entity_name: str, model_names: set[str]) -> str | None:
        """Attempt to resolve an entity name to an actual model name.

        Uses inflect library for proper pluralization/singularization.

        Args:
            entity_name: Entity name from MetricFlow
            model_names: Set of available model names

        Returns:
            Resolved model name or None if no match found
        """
        # Try exact match (case-sensitive)
        if entity_name in model_names:
            return entity_name

        # Try pluralization/singularization if inflect is available
        try:
            import inflect

            p = inflect.engine()

            plural = p.plural(entity_name)
            if plural in model_names:
                return plural

            singular = p.singular_noun(entity_name)
            if singular and singular in model_names:
                return singular
        except ImportError:
            # Without inflect, try basic s-suffix heuristics
            if entity_name + "s" in model_names:
                return entity_name + "s"
            if entity_name.endswith("s") and entity_name[:-1] in model_names:
                return entity_name[:-1]

        # Try case-insensitive match
        entity_lower = entity_name.lower()
        for model_name in model_names:
            if model_name.lower() == entity_lower:
                return model_name

        # No match found
        return None
