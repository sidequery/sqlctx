"""Hex adapter for importing/exporting Hex semantic models."""

import re
from collections.abc import Callable, Iterable
from pathlib import Path

import yaml
from sqlglot import exp

from sqlctx.adapters.base import BaseAdapter, reject_unsupported_export
from sqlctx.core.dimension import Dimension
from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.relationship import Relationship
from sqlctx.core.security import SecurityPolicy
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import record_export_feature, record_export_note, record_import_feature, record_import_note
from sqlctx.paths import output_child
from sqlctx.sql.aggregation_detection import sql_has_aggregate
from sqlctx.sql.fragment import parse_sql_fragment, protected_sql_spans
from sqlctx.yaml_compat import safe_load_all as _yaml_safe_load_all

_LOGICAL_TYPES = {
    "String": "string",
    "Integer": "number",
    "Decimal": "number",
    "Float": "number",
    "Boolean": "boolean",
    "Date": "date",
    "DateTime": "timestamp_naive",
    "DateTimeTz": "timestamp_tz",
    "Time": "other",
    "Opaque": "other",
}


def _display_properties(member: Dimension | Metric) -> dict:
    """Map Ossie display hints without changing sqlctx access or governance settings."""
    metadata = member.metadata or {}
    properties = {}
    label = metadata.get("ossie_display_name") or member.label
    if label:
        properties["name"] = label
    visibility = (member.meta or {}).get("visibility")
    if visibility and member.public == (visibility == "public"):
        properties["visibility"] = visibility
    elif isinstance(member, Metric) and not member.public and member.visibility in ("private", "internal"):
        properties["visibility"] = member.visibility
    elif not member.public or (metadata.get("ossie_extended_metadata") or {}).get("hidden"):
        properties["visibility"] = "internal"
    return properties


def _resolve_references(sql: str, resolve: Callable[[str], str], *, join_aliases: tuple[str, ...] = ()) -> str:
    """Resolve Hex references without interpreting placeholders inside SQL literals or comments."""
    parts: list[str] = []
    cursor = 0
    for start, end, kind in protected_sql_spans(sql):
        if kind == "placeholder" and sql.startswith("${", start):
            ref = sql[start + 2 : end - 1]
            # Legacy ${buyer}.pk names the relation even when a local
            # dimension named buyer also appears as ${buyer} in this join.
            legacy_target = ref in join_aliases and sql.startswith(".", end)
            parts.extend((sql[cursor:start], "__hex_target" if legacy_target else resolve(ref)))
            cursor = end
    parts.append(sql[cursor:])
    return "".join(parts)


def _place_metric(metric: Metric, models: dict[str, Model], owner_name: str | None) -> tuple[Model, Metric] | None:
    """Place qualified aggregate expressions only when the owning Hex model is unambiguous."""
    if (
        not metric.sql
        or metric.type not in (None, "derived")
        or metric.expression_language == "dax"
        or metric.extends
        or metric.filters
        or metric.fill_nulls_with is not None
        or metric.non_additive_dimension
        or metric.non_additive_window_groupings
        or metric.offset_window
        or metric.time_offset
        or metric.grain_to_date
        or metric.window
        or metric.window_expression
        or metric.window_frame
        or metric.window_order
    ):
        return None
    # A native simple aggregate stores only its argument. Recreate the aggregate
    # so references still resolve as semantic dimensions, including calculated ones.
    expr = parse_sql_fragment(metric.to_sql() if metric.agg else metric.sql)
    if expr is None or expr.find(exp.Select):
        return None
    # The planner collects models in SQL reference order, not breadth-first
    # traversal order. A different root changes which rows survive a LEFT JOIN.
    columns = list(expr.find_all(exp.Column, bfs=False))
    if not columns or any(
        column.db or column.table not in models or not models[column.table].get_dimension(column.name)
        for column in columns
    ):
        return None
    datasets = {column.table for column in columns}
    role = None
    if len(datasets) == 1:
        owner = models[next(iter(datasets))]
    elif len(datasets) == 2:
        edges = [
            (models[name], rel)
            for name in datasets
            for rel in models[name].relationships
            if rel.active and rel.related_model in datasets - {name}
        ]
        if len(edges) != 1:
            return None
        owner, relation = edges[0]
        role = relation.name
        if owner.name != (owner_name or columns[0].table):
            return None
        # A graph-level aggregate over the target alone reads the entire
        # target population. Moving it onto the owner repeats or omits rows
        # even when a different aggregate references the owner first. A
        # one-to-many join can also repeat an owner-only aggregate.
        for aggregate in expr.find_all(exp.AggFunc):
            inputs = {column.table for column in aggregate.find_all(exp.Column)}
            if (inputs and owner.name not in inputs) or (relation.type == "one_to_many" and inputs != datasets):
                return None
    else:
        return None
    if not expr.find(exp.AggFunc):
        return None

    def reference(node):
        if isinstance(node, exp.Column):
            field = node.name if node.table == owner.name else f"{role}.{node.name}"
            return exp.Var(this=f"${{{field}}}")
        return node

    return owner, metric.model_copy(update={"type": "derived", "agg": None, "sql": expr.transform(reference).sql()})


def _allocate_measure_id(owner: Model, metric: Metric, reserved: set[str]) -> Metric:
    """Only newly placed graph measures can be renamed without breaking existing references."""
    occupied = {item.name.casefold() for item in [*owner.dimensions, *owner.metrics, *owner.relationships]}
    # Export also creates dimensions for single-column keys that are not exposed yet.
    occupied.update(
        key[0].casefold() for key in [owner.primary_key_columns, *(owner.unique_keys or [])] if len(key) == 1
    )
    if metric.name.casefold() not in occupied:
        return metric
    for index in range(2, len(occupied) + len(reserved) + 3):
        suffix = f"_{index}"
        candidate = metric.name[: 128 - len(suffix)] + suffix
        if candidate.casefold() not in occupied | reserved:
            record_export_note(
                "identifier_collision",
                f"Hex member {metric.name} already exists. Exported as {candidate}",
                severity="approximated",
                source="hex",
                location=owner.name,
            )
            return metric.model_copy(update={"name": candidate})
    raise ValueError(f"Unable to place Hex measure {metric.name} on {owner.name}")


def _key_dimension(model: Model | None, key: str) -> str | None:
    """Only emit a semantic reference when it binds to exactly this physical key."""
    if not model:
        return None
    candidates = [d.name for d in model.dimensions if (d.sql or d.name) == key]
    if key in candidates:
        return key
    return candidates[0] if len(candidates) == 1 else None


def _bind_dimensions(model: Model) -> None:
    """Inline references between dimensions, whose SQL runs against physical columns."""
    resolved: set[str] = set()
    visiting: set[str] = set()

    def resolve(name: str) -> str:
        dim = model.get_dimension(name)
        if dim is None or name in visiting:
            raise ValueError(f"Unknown or cyclic Hex dimension reference {model.name}.{name}")
        if name not in resolved:
            visiting.add(name)
            original = dim.sql or name
            dim.sql = _resolve_references(original, resolve)
            if dim.sql != original:
                dim.meta = {**(dim.meta or {}), "hex_expr_sql": original, "hex_bound_sql": dim.sql}
            visiting.remove(name)
            resolved.add(name)
        return f"({dim.sql})"

    for dimension in model.dimensions:
        resolve(dimension.name)


def _inline_dimensions(model: Model, source: str | dict) -> str:
    """Bind Hex dimension references using the model's current physical expressions."""

    def resolve(ref: str) -> str:
        dim = model.get_dimension(ref)
        if not dim:
            raise ValueError(f"Unknown or non-local Hex filter dimension {ref!r} in {model.name}")
        return f"({dim.sql or dim.name})"

    if isinstance(source, str):
        return resolve(source)
    return _resolve_references(source.get("expr_sql") or source["expr_calc"], resolve)


def _can_restore_expression(model: Model, source: str | dict, sql: str) -> bool:
    # A native edit to an input leaves already-inlined expressions untouched.
    # Restoring a stale reference would change their values on reimport.
    try:
        return _inline_dimensions(model, source) == sql
    except ValueError:
        return False


def _can_restore_of(model: Model, metric: Metric) -> bool:
    meta = metric.meta or {}
    if not metric.sql or metric.sql != meta.get("hex_bound_sql") or not meta.get("hex_of"):
        return False
    field = _resolve_references(meta["hex_of"], lambda ref: ref)
    dim = model.get_dimension(field)
    return bool(dim and (dim.sql or dim.name) == metric.sql)


def _bind_measure_sql(model: Model, graph: SemanticGraph, source: str, *, derived: bool) -> str:
    # A complete aggregate expression treats bare measure names as raw inputs.
    # Expand simple measures in mixed formulas such as ${sales} / COUNT(*).
    inline = derived and "${" in source and sql_has_aggregate(_resolve_references(source, lambda _: "x"))

    def resolve(ref: str) -> str:
        role, dot, field = ref.partition(".")
        if dot:
            relation = next((rel for rel in model.relationships if rel.name == role), None)
            target = graph.models.get(relation.related_model) if relation else None
            if target and target.get_dimension(field):
                return ref
        elif model.get_dimension(ref):
            return f"{model.name}.{ref}" if derived else ref
        elif derived and (measure := model.get_metric(ref)):
            if not inline:
                return ref
            if measure.agg and not measure.filters and not measure.non_additive_dimension:
                if measure.agg == "count" and not measure.sql:
                    return "COUNT(*)"
                if measure.sql and (field := _key_dimension(model, measure.sql)):
                    return measure.model_copy(update={"sql": f"{model.name}.{field}"}).to_sql()
            raise ValueError(f"Cannot inline Hex measure {model.name}.{ref} into an aggregate expression")
        raise ValueError(f"Unknown Hex measure reference {ref!r} in {model.name}")

    return _resolve_references(source, resolve)


def _can_restore_formula(model: Model, graph: SemanticGraph, metric: Metric) -> bool:
    meta = metric.meta or {}
    if not metric.sql or metric.sql != meta.get("hex_bound_sql") or "hex_func_sql" not in meta:
        return False
    try:
        return _bind_measure_sql(model, graph, meta["hex_func_sql"], derived=True) == metric.sql
    except ValueError:
        return False


def _bind_measures(model: Model, graph: SemanticGraph) -> None:
    # Bind aggregate arguments before formulas, including forward references.
    for metric in sorted(model.metrics, key=lambda item: item.type == "derived"):
        if metric.sql:
            original = metric.sql
            metric.sql = _bind_measure_sql(model, graph, original, derived=metric.type == "derived")
            # Simple aggregates read physical expressions, while derived
            # measures use the planner's semantic member resolution.
            if metric.agg and (dim := model.get_dimension(metric.sql)):
                metric.sql = dim.sql or dim.name
            elif metric.agg and re.fullmatch(r"\w+\.\w+", metric.sql):
                role, field = metric.sql.split(".")
                relation = next((rel for rel in model.relationships if rel.name == role), None)
                if relation and relation.related_model in graph.models:
                    if not graph.models[relation.related_model].get_dimension(field):
                        raise ValueError(f"Unknown Hex measure reference {metric.sql!r} in {model.name}")
                    if metric.filters or metric.non_additive_dimension:
                        raise ValueError(f"Cannot scope related Hex measure {model.name}.{metric.name} before its join")
                    # A simple aggregate projects its argument before joins.
                    # Related fields must be evaluated in the joined query.
                    metric.meta = {**(metric.meta or {}), "hex_func": metric.agg}
                    metric.sql = metric.to_sql()
                    metric.type = "derived"
                    metric.agg = None
            if metric.sql != original:
                source_key = "hex_of" if metric.agg or (metric.meta or {}).get("hex_func") else "hex_func_sql"
                metric.meta = {**(metric.meta or {}), source_key: original, "hex_bound_sql": metric.sql}
        if metric.filters:
            if not metric.agg:
                raise ValueError(f"Cannot apply Hex filters to custom measure {model.name}.{metric.name}")
            source_filters = (metric.meta or {})["hex_filters"]
            metric.filters = [_inline_dimensions(model, source) for source in source_filters]
            metric.meta = {**(metric.meta or {}), "hex_bound_filters": list(metric.filters)}


class HexAdapter(BaseAdapter):
    """Adapter for importing/exporting Hex semantic models.

    Transforms Hex definitions into sqlctx format:
    - Models → Models
    - Dimensions → Dimensions
    - Measures → Metrics
    - Relations → Relationships
    """

    def parse(self, source: str | Path) -> SemanticGraph:
        """Parse Hex YAML files into semantic graph.

        Args:
            source: Path to Hex YAML file or directory

        Returns:
            Semantic graph with imported models
        """
        source_path = Path(source)
        if source_path.is_dir():
            return self.parse_files(sorted([*source_path.rglob("*.yml"), *source_path.rglob("*.yaml")]))
        return self.parse_files([source_path])

    def parse_files(self, files: Iterable[Path]) -> SemanticGraph:
        """Resolve the loader's Hex resources together without reading unrelated project YAML."""
        graph = SemanticGraph()
        resources = []

        # Targets may follow their referring model in another file.
        for path in files:
            for resource in self._parse_file(path):
                model = self._parse_resource(resource)
                if model:
                    model._source_file = str(path)
                    _bind_dimensions(model)
                    graph.add_model(model)
                    resources.append(resource)
        for resource in resources:
            if resource.get("type") == "view":
                continue
            model = graph.models[resource["id"]]
            for definition in resource.get("relations") or []:
                # A legacy chained join can refer to another relation's alias.
                # A two-sided sqlctx predicate cannot execute the third operand.
                join = definition.get("join_sql") or ""
                if any(
                    kind == "placeholder"
                    and join[end:].startswith(".")
                    and join[start + 2 : end - 1] not in (definition.get("id"), definition.get("target"))
                    for start, end, kind in protected_sql_spans(join)
                ):
                    model.meta = model.meta or {}
                    model.meta.setdefault("hex_chained_relations", []).append(definition)
                    record_import_note(
                        "relationship",
                        "Chained Hex join retained for export only",
                        source="hex",
                        location=definition.get("id"),
                    )
                    continue
                relation = self._parse_relation(definition, model, graph)
                if relation:
                    model.relationships.append(relation)
            _bind_measures(model, graph)
        return graph

    def _parse_file(self, file_path: Path) -> list[dict]:
        """Parse a single Hex YAML file.

        A file may contain multiple resources separated by ``---`` (multi-document
        YAML). Each document carries a top-level ``type:`` discriminator
        (``model`` or ``view``). Legacy single-document files without a ``type``
        are treated as models.

        Args:
            file_path: Path to YAML file
        """
        with open(file_path) as f:
            return [data for data in _yaml_safe_load_all(f) if data and isinstance(data, dict)]

    def _parse_resource(self, resource_def: dict) -> Model | None:
        """Dispatch a Hex resource to the correct parser based on ``type``.

        Args:
            resource_def: Resource definition dictionary

        Returns:
            Model instance or None
        """
        # ``type`` is the resource discriminator on current Hex YAML. Legacy
        # files omit it and are always models.
        resource_type = resource_def.get("type", "model")

        if resource_type == "view":
            return self._parse_view(resource_def)
        return self._parse_model(resource_def)

    def _parse_model(self, model_def: dict) -> Model | None:
        """Parse a Hex model definition into a Model.

        Args:
            model_def: Model definition dictionary

        Returns:
            Model instance or None if parsing fails
        """
        model_id = model_def.get("id")
        if not model_id:
            return None

        # Get table name or SQL
        table = model_def.get("base_sql_table")
        sql = model_def.get("base_sql_query")

        # Parse dimensions and find primary key
        dimensions = []
        unique_keys = []

        for dim_def in model_def.get("dimensions") or []:
            dim = self._parse_dimension(dim_def)
            if dim:
                dimensions.append(dim)

                # Check if this is unique (could be primary key)
                if dim_def.get("unique"):
                    unique_keys.append([dim.name])

        # Without a unique dimension the key is unknown. Assume the conventional
        # ``id`` only when the model declares that column; never invent one.
        primary_key = unique_keys[0][0] if unique_keys else None
        if primary_key is None and any(
            dim.get("id") == "id" and dim.get("unique") is not False for dim in model_def.get("dimensions") or []
        ):
            primary_key = "id"

        # Parse measures
        measures = []
        for measure_def in model_def.get("measures") or []:
            measure = self._parse_measure(measure_def)
            if measure:
                measures.append(measure)

        # Visibility: public/internal/private. Only "public" stays visible.
        visibility = model_def.get("visibility")
        meta = {}
        if visibility is not None:
            meta["visibility"] = visibility
        vis_lower = str(visibility).strip().lower() if isinstance(visibility, str) else ""
        security: SecurityPolicy | None = None
        if vis_lower in ("private", "internal"):
            for dim in dimensions:
                dim.public = False
            for measure in measures:
                measure.public = False
        if vis_lower == "private":
            security = SecurityPolicy(access=False)
            record_import_feature(
                "model_visibility",
                "rejected",
                source="hex",
                location=model_id,
                detail=f"Hex model '{model_id}' has visibility 'private'; failing closed (access=False)",
            )

        # Display label (Model has no `label`, so it rides on `metadata`).
        name = model_def.get("name")
        metadata: dict = {}
        if name:
            metadata["label"] = name
        if security is not None:
            metadata["hex_private_visibility_security"] = True

        return Model(
            name=model_id,
            table=table,
            sql=sql,
            description=model_def.get("description"),
            primary_key=primary_key,
            unique_keys=unique_keys[1:] or None,
            dimensions=dimensions,
            metrics=measures,
            metadata=metadata or None,
            meta=meta or None,
            security=security,
        )

    def _parse_view(self, view_def: dict) -> Model | None:
        """Parse a Hex ``view`` resource into a Model.

        Views (``type: view``) are fit-for-purpose entrypoints layered on top of
        a base model. sqlctx has no native view concept, so the view's
        structure (``base`` model reference and ``contents`` groups) is preserved
        on the model's ``meta`` payload for faithful round-tripping.

        Args:
            view_def: View definition dictionary

        Returns:
            Model instance or None if parsing fails
        """
        view_id = view_def.get("id")
        if not view_id:
            return None

        meta = {"hex_resource_type": "view"}

        base = view_def.get("base")
        if base is not None:
            meta["base"] = base

        contents = view_def.get("contents")
        if contents is not None:
            meta["contents"] = contents

        name = view_def.get("name")
        visibility = view_def.get("visibility")
        if visibility is not None:
            meta["visibility"] = visibility
        vis_lower = str(visibility).strip().lower() if isinstance(visibility, str) else ""
        security: SecurityPolicy | None = None
        metadata: dict = {}
        if name:
            metadata["label"] = name
        if vis_lower == "private":
            security = SecurityPolicy(access=False)
            metadata["hex_private_visibility_security"] = True

        return Model(
            name=view_id,
            description=view_def.get("description"),
            metadata=metadata or None,
            meta=meta,
            security=security,
        )

    def _parse_dimension(self, dim_def: dict) -> Dimension | None:
        """Parse Hex dimension into sqlctx dimension.

        Args:
            dim_def: Dimension definition dictionary

        Returns:
            Dimension instance or None
        """
        dim_id = dim_def.get("id")
        if not dim_id:
            return None

        dim_type = dim_def.get("type", "string")

        # Map Hex types to sqlctx types
        type_mapping = {
            "string": "categorical",
            "number": "numeric",
            "timestamp_tz": "time",
            "timestamp_naive": "time",
            "date": "time",
            "boolean": "boolean",
            "other": "categorical",
        }

        sqlctx_type = type_mapping.get(dim_type, "categorical")

        # Get expression - defaults to id if not specified
        expr_sql = dim_def.get("expr_sql")
        expr_calc = dim_def.get("expr_calc")

        # Prefer expr_sql, but use expr_calc if that's all we have
        expr = expr_sql or expr_calc or dim_id

        # Determine granularity for time dimensions
        granularity = None
        if sqlctx_type == "time":
            if dim_type == "date":
                granularity = "day"
            elif "timestamp" in dim_type:
                granularity = "hour"  # Default to hour for timestamps

        # Visibility: public/internal/private. Only "public" stays visible.
        visibility = dim_def.get("visibility")
        meta = {"hex_type": dim_type}
        if expr_calc and not expr_sql:
            meta["hex_expr_calc"] = expr_calc
        if visibility is not None:
            meta["visibility"] = visibility
        public = visibility is None or visibility == "public"

        return Dimension(
            name=dim_id,
            type=sqlctx_type,
            sql=expr,
            granularity=granularity,
            description=dim_def.get("description"),
            label=dim_def.get("name"),
            public=public,
            meta=meta,
        )

    def _parse_measure(self, measure_def: dict) -> Metric | None:
        """Parse Hex measure into sqlctx metric.

        Args:
            measure_def: Measure definition dictionary

        Returns:
            Metric instance or None
        """
        measure_id = measure_def.get("id")
        if not measure_id:
            return None

        # Check for standard func
        func = measure_def.get("func")
        func_sql = measure_def.get("func_sql")
        func_calc = measure_def.get("func_calc")

        # Map Hex func to sqlctx aggregation type
        agg_type = None
        metric_type = None
        expr = None

        if func:
            # Standard aggregation
            type_mapping = {
                "count": "count",
                "count_distinct": "count_distinct",
                "sum": "sum",
                "avg": "avg",
                "median": "median",
                "min": "min",
                "max": "max",
                "stddev": "stddev",
                "stddev_pop": "stddev_pop",
                "variance": "variance",
                "variance_pop": "variance_pop",
            }

            if func not in type_mapping:
                record_import_note(
                    "aggregation", f"Unsupported Hex aggregation {func!r}", source="hex", location=measure_id
                )
                raise ValueError(f"Unsupported Hex aggregation {func!r} on measure {measure_id!r}")
            agg_type = type_mapping[func]

            # Get the dimension being aggregated
            of_dim = measure_def.get("of")
            if of_dim:
                expr = of_dim

        elif func_sql or func_calc:
            # Custom aggregation - treat as derived metric
            metric_type = "derived"
            expr = func_sql or func_calc

        # Parse filters
        filters = []
        filter_defs = measure_def.get("filters") or []
        for filter_def in filter_defs:
            if isinstance(filter_def, dict):
                # Inline dimension definition
                filter_expr = filter_def.get("expr_sql") or filter_def.get("expr_calc")
                if filter_expr:
                    filters.append(filter_expr)
            elif isinstance(filter_def, str):
                # Reference to existing dimension
                filters.append(filter_def)

        # Semi-additive measures: non-additive across the given dimension(s).
        semi_additive = measure_def.get("semi_additive")
        non_additive_dimension, non_additive_window, non_additive_window_groupings = self._parse_semi_additive_details(
            semi_additive
        )

        # Build metadata payload.
        meta = {}
        if func_calc and not func_sql and not func:
            meta["hex_func_calc"] = func_calc
        if measure_def.get("type"):
            meta["hex_type"] = measure_def["type"]
        if len(filters) != len(filter_defs):
            raise ValueError(f"Unsupported Hex filter on measure {measure_id!r}")
        if filter_defs:
            meta["hex_filters"] = filter_defs

        # Visibility: public/internal/private. Only "public" stays visible.
        visibility = measure_def.get("visibility")
        if visibility is not None:
            meta["visibility"] = visibility
        public = visibility is None or visibility == "public"

        # Preserve the full object-form ``semi_additive`` config for round-tripping.
        if isinstance(semi_additive, dict):
            meta["hex_semi_additive"] = semi_additive

        return Metric(
            name=measure_id,
            type=metric_type,
            agg=agg_type,
            sql=expr,
            filters=filters if filters else None,
            description=measure_def.get("description"),
            label=measure_def.get("name"),
            non_additive_dimension=non_additive_dimension,
            non_additive_window=non_additive_window,
            non_additive_window_groupings=non_additive_window_groupings,
            public=public,
            meta=meta or None,
        )

    @staticmethod
    def _parse_semi_additive_details(semi_additive) -> tuple[str | None, str, list[str] | None]:
        """Extract ``(dimension, pick, groupings)`` from a Hex ``semi_additive`` config."""
        if not semi_additive or not isinstance(semi_additive, dict):
            return None, "max", None

        dim_id: str | None = None
        window: str = "max"
        over = semi_additive.get("over") or []
        for entry in over:
            if isinstance(entry, dict) and entry.get("dimension") is not None:
                dimension = entry["dimension"]
                if isinstance(dimension, dict):
                    candidate = dimension.get("id")
                    if isinstance(candidate, str):
                        dim_id = candidate
                elif isinstance(dimension, str):
                    dim_id = dimension
                if dim_id is not None:
                    raw_pick = entry.get("pick")
                    if isinstance(raw_pick, str) and raw_pick.strip().lower() == "min":
                        window = "min"
                    break
            elif isinstance(entry, str):
                dim_id = entry
                break

        groupings_raw = semi_additive.get("groupings")
        groupings: list[str] | None = None
        if isinstance(groupings_raw, list) and groupings_raw:
            parsed_groupings: list[str] = []
            for item in groupings_raw:
                if isinstance(item, str) and item.strip():
                    parsed_groupings.append(item.strip())
                elif isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip():
                    parsed_groupings.append(item["id"].strip())
            if parsed_groupings:
                groupings = parsed_groupings

        return dim_id, window, groupings

    @classmethod
    def _parse_semi_additive(cls, semi_additive) -> str | None:
        """Extract the non-additive dimension from a Hex ``semi_additive`` config."""
        dim_id, _, _ = cls._parse_semi_additive_details(semi_additive)
        return dim_id

    def _parse_relation(self, relation_def: dict, model: Model, graph: SemanticGraph) -> Relationship | None:
        """Parse Hex relation into sqlctx relationship.

        Args:
            relation_def: Relation definition dictionary

        Returns:
            Relationship instance or None
        """
        relation_id = relation_def.get("id")
        if not relation_id:
            return None

        target = relation_def.get("target", relation_id)
        rel_type = relation_def.get("type", "many_to_one")

        # Map Hex relation types to sqlctx
        type_mapping = {
            "many_to_one": "many_to_one",
            "one_to_many": "one_to_many",
            "one_to_one": "one_to_one",
        }

        if rel_type not in type_mapping:
            raise ValueError(f"Unsupported Hex relationship type {rel_type!r} on {relation_id!r}")
        sqlctx_type = type_mapping[rel_type]

        # Hex predicates orient keys by local/target operands, independently
        # of equality operand order. Native one-to-many keys point back from
        # the target child to the local parent.
        join_sql = relation_def.get("join_sql", "")
        foreign_key = None
        primary_key = None

        def resolve(ref: str) -> str:
            role, dot, field = ref.partition(".")
            if dot and role not in (relation_id, target):
                raise ValueError(f"Unsupported Hex join reference {ref!r} on {relation_id!r}")
            owner = graph.models.get(target) if dot else model
            name = field if dot else ref
            dim = owner.get_dimension(name) if owner else None
            if not dim and (owner or not dot):
                raise ValueError(f"Unknown Hex join dimension {ref!r} on {relation_id!r}")
            expression = dim.sql if dim and dim.sql else name
            parsed = parse_sql_fragment(expression)
            if parsed is None or any(c.table for c in parsed.find_all(exp.Column)):
                raise ValueError(f"Unsupported Hex join dimension SQL {expression!r}")
            for column in parsed.find_all(exp.Column):
                # A join key is projected from the model CTE. A different
                # dimension under the physical column's name would shadow it.
                shadow = owner.get_dimension(column.name) if owner else None
                if shadow and (shadow.sql or shadow.name) != column.name:
                    raise ValueError(f"Hex join dimension {ref!r} uses shadowed column {column.name!r}")
                if dot:
                    column.set("table", exp.to_identifier("__hex_target"))
            return parsed.sql() if isinstance(parsed, exp.Column) else f"({parsed.sql()})"

        normalized = _resolve_references(join_sql, resolve, join_aliases=(relation_id, target))
        predicate = parse_sql_fragment(normalized) if normalized else None
        if isinstance(predicate, exp.EQ):
            left, right = predicate.left, predicate.right
            if isinstance(left, exp.Column) and isinstance(right, exp.Column):
                if left.table == "__hex_target":
                    left, right = right, left
                if not left.table and right.table == "__hex_target":
                    local_key, target_key = left.name, right.name
                    if sqlctx_type in ("one_to_many", "one_to_one"):
                        foreign_key, primary_key = target_key, local_key
                    else:
                        foreign_key, primary_key = local_key, target_key

        sql = None
        if join_sql:
            if predicate is None:
                raise ValueError(f"Invalid Hex join_sql on relation {relation_id!r}: {join_sql}")

            def rewrite_column(node):
                if isinstance(node, exp.Column):
                    if node.table not in ("", "__hex_target"):
                        raise ValueError(f"Unsupported Hex join reference {node.sql()!r} on {relation_id!r}")
                    side = "{to}" if node.table else "{from}"
                    return exp.Var(this=f"{side}.{node.this.sql()}")
                return node

            sql = predicate.transform(rewrite_column).sql()

        return Relationship(
            name=relation_id,
            target_model=target if target != relation_id else None,
            type=sqlctx_type,
            foreign_key=foreign_key,
            primary_key=primary_key,
            sql=sql if foreign_key is None else None,
        )

    def export(self, graph: SemanticGraph, output_path: str | Path) -> None:
        """Export semantic graph to Hex YAML format.

        Args:
            graph: Semantic graph to export
            output_path: Path to output directory (will create one file per model)
        """
        output_path = Path(output_path)

        # Resolve inheritance first
        from sqlctx.core.inheritance import resolve_model_inheritance

        resolved_models = resolve_model_inheritance(graph.models)

        security_problems = []
        for model_name, model in resolved_models.items():
            if model.security is None:
                continue
            is_preserved_private = (
                (model.metadata or {}).get("hex_private_visibility_security") is True
                and model.security == SecurityPolicy(access=False)
                and str((model.meta or {}).get("visibility") or "").strip().lower() == "private"
            )
            if not is_preserved_private:
                security_problems.append(
                    (
                        "security",
                        model_name,
                        f"Model '{model_name}' defines security policies that Hex export cannot preserve",
                    )
                )
        reject_unsupported_export("hex", security_problems)

        local_metrics = [metric for model in resolved_models.values() for metric in model.metrics]
        reserved = {name.casefold() for name in graph.metrics}
        graph_only = []
        for name, metric in graph.metrics.items():
            if metric in local_metrics:
                continue
            source = metric
            if owner_name := graph.metric_owners.get(name):
                source = metric.model_copy(update={"name": name.removeprefix(f"{owner_name}.")})
            placement = _place_metric(source, resolved_models, owner_name)
            if placement is None:
                graph_only.append(name)
                continue
            owner, placed = placement
            if owner_name and owner.name != owner_name:
                graph_only.append(name)
                continue
            placed = _allocate_measure_id(owner, placed, reserved)
            resolved_models[owner.name] = owner.model_copy(update={"metrics": [*owner.metrics, placed]})
        if graph_only:
            detail = "Graph-level metrics have no hex model placement: " + ", ".join(graph_only)
            record_export_feature("graph_metrics", "rejected", source="hex", detail=detail)
            raise ValueError(detail)

        # If output_path is a file, export all models to that file (non-standard)
        # If it's a directory, export one file per model
        if output_path.suffix in [".yml", ".yaml"]:
            if len(resolved_models) > 1:
                record_export_feature(
                    "multiple_models",
                    "rejected",
                    source="hex",
                    detail="Single-file export would omit models; use a directory",
                )
                raise ValueError(
                    "Hex single-file export requires exactly one model; use a directory for multiple models"
                )
            # Single-resource output.
            if resolved_models:
                model = next(iter(resolved_models.values()))
                model_data = self._export_model(model, graph)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                with open(output_path, "w") as f:
                    yaml.dump(model_data, f, sort_keys=False, default_flow_style=False)
        else:
            # Reject unsupported joins and aggregations before writing a partial project.
            documents = {
                output_child(output_path, f"{model.name}.yml"): self._export_model(model, graph)
                for model in resolved_models.values()
            }
            output_path.mkdir(parents=True, exist_ok=True)
            for model_file, model_data in documents.items():
                with open(model_file, "w") as f:
                    yaml.dump(model_data, f, sort_keys=False, default_flow_style=False)

    def _export_model(self, model: Model, graph: SemanticGraph) -> dict:
        """Export model to Hex definition.

        Args:
            model: Model to export
            graph: Semantic graph (for context)

        Returns:
            Model definition dictionary
        """
        meta = model.meta or {}

        # Round-trip Hex views back to ``type: view`` resources.
        if meta.get("hex_resource_type") == "view":
            return self._export_view(model)

        # ``type`` is the resource discriminator required on current Hex YAML.
        model_def = {"id": model.name, "type": "model"}

        label = (model.metadata or {}).get("label")
        if label:
            model_def["name"] = label

        if model.sql:
            model_def["base_sql_query"] = model.sql
        elif model.table:
            model_def["base_sql_table"] = model.table

        if model.description:
            model_def["description"] = model.description

        if meta.get("visibility"):
            model_def["visibility"] = meta["visibility"]

        # Export dimensions
        dimensions = []
        simple_keys = []
        for key in [model.primary_key_columns, *(model.unique_keys or [])]:
            if len(key) == 1 and key[0] not in simple_keys:
                simple_keys.append(key[0])
            elif len(key) > 1:
                record_export_note(
                    "composite_key",
                    f"Hex cannot express a composite key on {', '.join(key)}",
                    source="hex",
                    location=model.name,
                )
        for dim in model.dimensions:
            dim_def = {"id": dim.name, **_display_properties(dim)}

            # Map sqlctx types to Hex types
            type_mapping = {
                "categorical": "string",
                "numeric": "number",
                "time": "timestamp_tz",
                "boolean": "boolean",
            }

            # For time dimensions, be more specific
            if dim.type == "time":
                if dim.granularity == "day":
                    dim_def["type"] = "date"
                elif dim.granularity in ["second", "minute", "hour"]:
                    dim_def["type"] = "timestamp_tz"
                else:
                    dim_def["type"] = "timestamp_tz"
            else:
                dim_def["type"] = type_mapping.get(dim.type, "string")

            original_type = (dim.meta or {}).get("hex_type") or _LOGICAL_TYPES.get(dim.logical_data_type)
            if (
                original_type
                and {
                    "string": "categorical",
                    "number": "numeric",
                    "boolean": "boolean",
                    "date": "time",
                    "timestamp_naive": "time",
                    "timestamp_tz": "time",
                    "other": "categorical",
                }.get(original_type)
                == dim.type
                and (
                    dim.type != "time" or not dim.granularity or (original_type == "date") == (dim.granularity == "day")
                )
            ):
                dim_def["type"] = original_type

            # Only add expr_sql if it's different from id
            source_meta = dim.meta or {}
            if (
                dim.sql
                and dim.sql == source_meta.get("hex_bound_sql")
                and "hex_expr_sql" in source_meta
                and _can_restore_expression(model, {"expr_sql": source_meta["hex_expr_sql"]}, dim.sql)
            ):
                key = "expr_calc" if "hex_expr_calc" in source_meta else "expr_sql"
                dim_def[key] = source_meta["hex_expr_sql"]
            elif dim.sql and dim.sql == source_meta.get("hex_expr_calc"):
                dim_def["expr_calc"] = dim.sql
            elif dim.sql and dim.sql != dim.name:
                # Replace {model} placeholder with column reference
                expr_sql = dim.sql.replace("{model}.", "")
                dim_def["expr_sql"] = expr_sql

            if dim.description:
                dim_def["description"] = dim.description

            # Mark unique dimensions
            if dim.name in simple_keys:
                dim_def["unique"] = True
            elif dim.name == "id" and not simple_keys:
                # An unmarked id would be inferred as a single-column key on reimport.
                dim_def["unique"] = False

            dimensions.append(dim_def)

        # Hex marks the key with ``unique`` on a dimension. Declare a key column
        # that is not already a dimension so import does not assume ``id``.
        for key in simple_keys:
            if not model.get_dimension(key):
                dimensions.append({"id": key, "type": "string", "visibility": "internal", "unique": True})

        # The first unique dimension determines the imported primary key.
        if len(simple_keys) > 1:
            first = next(index for index, dim in enumerate(dimensions) if dim.get("unique"))
            primary = next(index for index, dim in enumerate(dimensions) if dim["id"] == simple_keys[0])
            if primary != first:
                dimensions.insert(first, dimensions.pop(primary))

        if dimensions:
            model_def["dimensions"] = dimensions

        # Export measures
        measures = []
        for metric in model.metrics:
            measure_def = {"id": metric.name, **_display_properties(metric)}
            metric_meta = metric.meta or {}
            measure_type = metric_meta.get("hex_type") or _LOGICAL_TYPES.get(metric.logical_data_type)
            if measure_type:
                measure_def["type"] = measure_type

            # Handle different metric types
            if metric.type == "derived":
                # Custom SQL aggregation
                if metric.sql and metric.sql == metric_meta.get("hex_bound_sql") and "hex_func" in metric_meta:
                    measure_def["func"] = metric_meta["hex_func"]
                    measure_def["of"] = metric_meta["hex_of"]
                elif _can_restore_formula(model, graph, metric):
                    key = "func_calc" if "hex_func_calc" in metric_meta else "func_sql"
                    measure_def[key] = metric_meta["hex_func_sql"]
                elif metric.sql and metric.sql == metric_meta.get("hex_func_calc"):
                    measure_def["func_calc"] = metric.sql
                elif metric.sql:
                    measure_def["func_sql"] = metric.sql
            elif metric.type == "ratio":
                # Ratio metrics - export as func_sql
                if metric.numerator and metric.denominator:
                    measure_def["func_sql"] = f"{metric.numerator} / NULLIF({metric.denominator}, 0)"
            else:
                # Standard aggregation
                if metric.agg:
                    type_mapping = {
                        "count": "count",
                        "count_distinct": "count_distinct",
                        "sum": "sum",
                        "avg": "avg",
                        "min": "min",
                        "max": "max",
                        "median": "median",
                        "stddev": "stddev",
                        "stddev_pop": "stddev_pop",
                        "variance": "variance",
                        "variance_pop": "variance_pop",
                    }
                    if metric.agg not in type_mapping:
                        record_export_feature(
                            "aggregation",
                            "rejected",
                            source="hex",
                            location=metric.name,
                            detail=f"Unsupported aggregate {metric.agg}",
                        )
                        raise ValueError(f"Unsupported Hex aggregation {metric.agg!r} on {metric.name!r}")
                    measure_def["func"] = type_mapping[metric.agg]

                    # Add 'of' dimension if specified
                    if _can_restore_of(model, metric):
                        measure_def["of"] = metric_meta["hex_of"]
                    elif metric.sql:
                        # Native simple measures take physical SQL, but Hex
                        # resolves "of" against the model's dimension IDs.
                        dimension_id = _key_dimension(model, metric.sql)
                        if not dimension_id and model.get_dimension(metric.sql):
                            raise ValueError(
                                f"Hex measure {model.name}.{metric.name} uses shadowed column {metric.sql!r}"
                            )
                        measure_def["of"] = dimension_id or metric.sql

            # Add filters
            if (
                metric.filters
                and metric.filters == metric_meta.get("hex_bound_filters")
                and "hex_filters" in metric_meta
                and all(
                    _can_restore_expression(model, source, sql)
                    for source, sql in zip(metric_meta["hex_filters"], metric.filters, strict=True)
                )
            ):
                measure_def["filters"] = metric_meta["hex_filters"]
            elif metric.filters:
                filters = []
                for filter_expr in metric.filters:
                    # Export as inline dimension with expr_sql
                    filters.append({"expr_sql": filter_expr})
                measure_def["filters"] = filters

            if metric.description:
                measure_def["description"] = metric.description

            # Semi-additive: prefer the preserved object-form config only when
            # dimension, pick, and groupings still match; otherwise emit from Metric fields.
            preserved_semi_additive = (metric.meta or {}).get("hex_semi_additive")
            if (
                preserved_semi_additive
                and self._parse_semi_additive_details(preserved_semi_additive)
                == (
                    metric.non_additive_dimension,
                    metric.non_additive_window or "max",
                    metric.non_additive_window_groupings,
                )
            ):
                measure_def["semi_additive"] = preserved_semi_additive
            elif metric.non_additive_dimension:
                over_entry: dict[str, object] = {"dimension": metric.non_additive_dimension}
                if metric.non_additive_window and metric.non_additive_window != "max":
                    over_entry["pick"] = metric.non_additive_window
                semi_def: dict[str, object] = {"over": [over_entry]}
                if metric.non_additive_window_groupings:
                    semi_def["groupings"] = list(metric.non_additive_window_groupings)
                measure_def["semi_additive"] = semi_def

            measures.append(measure_def)

        if measures:
            model_def["measures"] = measures

        # Export relations
        relations = list(meta.get("hex_chained_relations", []))
        for rel in model.relationships:
            if not rel.active:
                record_export_note(
                    "relationship", "Omitted inactive relationship", source="hex", location=f"{model.name}.{rel.name}"
                )
                continue
            if rel.type not in {"many_to_one", "one_to_many", "one_to_one"}:
                raise ValueError(f"Unsupported Hex relationship type {rel.type!r} on {rel.name!r}")
            relation_def = {
                "id": rel.name,
                "type": rel.type,
            }
            if rel.name != rel.related_model:
                relation_def["target"] = rel.related_model

            # Build join_sql
            if rel.sql:
                if "{from}" not in rel.sql and "{to}" not in rel.sql:
                    raise ValueError(f"Hex relation {rel.name!r} requires placeholder-based join SQL")
                normalized = re.sub(
                    r"('(?:''|[^'])*')|\{(from|to)\}",
                    lambda match: match[0] if match[1] else f"__hex_{match[2]}",
                    rel.sql,
                )
                predicate = parse_sql_fragment(normalized)
                if predicate is None:
                    raise ValueError(f"Invalid Hex join SQL on {rel.name!r}")

                def rewrite_join(node):
                    if isinstance(node, exp.Column):
                        if node.table not in ("__hex_from", "__hex_to"):
                            raise ValueError(f"Unsupported Hex join reference {node.sql()!r}")
                        prefix = f"${{{rel.name}}}." if node.table == "__hex_to" else ""
                        return exp.Var(this=prefix + node.this.sql())
                    return node

                relation_def["join_sql"] = predicate.transform(rewrite_join).sql()
            elif rel.foreign_key:
                if rel.type in ("one_to_many", "one_to_one"):
                    local_key = rel.primary_key or model.primary_key
                    target_key = rel.foreign_key
                else:
                    local_key = rel.foreign_key
                    target_model = graph.models.get(rel.related_model)
                    target_key = rel.primary_key or (target_model.primary_key if target_model else "id")
                local_keys = local_key if isinstance(local_key, list) else [local_key]
                target_keys = target_key if isinstance(target_key, list) else [target_key]
                if not local_key or not target_key or len(local_keys) != len(target_keys):
                    raise ValueError(f"Mismatched Hex join key counts on {rel.name!r}")
                pairs = []
                for local, target in zip(local_keys, target_keys, strict=True):
                    local_id = _key_dimension(model, local)
                    remote_id = _key_dimension(graph.models.get(rel.related_model), target)
                    if local_id and remote_id:
                        pairs.append(f"${{{local_id}}} = ${{{rel.name}.{remote_id}}}")
                    else:
                        pairs.append(f"{local} = ${{{rel.name}}}.{target}")
                relation_def["join_sql"] = " AND ".join(pairs)

            relations.append(relation_def)

        if relations:
            model_def["relations"] = relations

        return model_def

    def _export_view(self, model: Model) -> dict:
        """Export a model that was imported from a Hex ``view`` resource.

        Reconstructs the ``type: view`` resource from the metadata captured during
        import (``base`` and ``contents``).

        Args:
            model: Model carrying ``hex_resource_type == "view"`` metadata

        Returns:
            View definition dictionary
        """
        meta = model.meta or {}
        view_def = {"id": model.name, "type": "view"}

        label = (model.metadata or {}).get("label")
        if label:
            view_def["name"] = label

        if model.description:
            view_def["description"] = model.description

        if meta.get("visibility"):
            view_def["visibility"] = meta["visibility"]

        if meta.get("base") is not None:
            view_def["base"] = meta["base"]

        if meta.get("contents") is not None:
            view_def["contents"] = meta["contents"]

        return view_def
