"""Inheritance utilities for models and metrics."""

from contextlib import contextmanager

from sqlctx.core.governance import GOVERNANCE_FIELDS
from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.registry import reset_current_layer, set_current_layer
from sqlctx.core.relationship import Relationship
from sqlctx.core.security import SecurityPolicy

_VISIBILITY_RANK = {"public": 0, "internal": 1, "private": 2}


@contextmanager
def _suppress_auto_registration():
    """Prevent Model/Metric construction during inheritance merge from mutating the ambient layer."""
    token = set_current_layer(None)
    try:
        yield
    finally:
        reset_current_layer(token)


def _strip_jinja_braces(expression: str) -> str:
    text = expression.strip()
    if text.startswith("{{") and text.endswith("}}"):
        return text[2:-2].strip()
    return text


def _merge_security(parent: SecurityPolicy | None, child: SecurityPolicy | None) -> SecurityPolicy | None:
    """Combine parent and child security policies conjunctively without dropping either."""
    if parent is None and child is None:
        return None
    if parent is None:
        return child.model_copy(deep=True)
    if child is None:
        return parent.model_copy(deep=True)

    if parent.access is False or child.access is False:
        access: str | bool = False
    elif parent.access is True:
        access = child.access
    elif child.access is True:
        access = parent.access
    else:
        access = f"({_strip_jinja_braces(parent.access)}) and ({_strip_jinja_braces(child.access)})"

    row_filters = list(dict.fromkeys([*parent.row_filters, *child.row_filters]))
    return SecurityPolicy(access=access, row_filters=row_filters)


def _merge_relationships(parent_rels: list[Relationship], child_rels: list[Relationship]) -> list[Relationship]:
    """Merge relationships keyed by (name, edge_id) so distinct edges sharing a name survive."""
    child_by_key: dict[tuple[str, str | None], list[Relationship]] = {}
    for rel in child_rels:
        child_by_key.setdefault((rel.name, rel.edge_id), []).append(rel.model_copy(deep=True))

    merged: list[Relationship] = []
    emitted: set[tuple[str, str | None]] = set()
    for rel in parent_rels:
        key = (rel.name, rel.edge_id)
        if key in child_by_key:
            if key not in emitted:
                merged.extend(child_by_key[key])
                emitted.add(key)
        else:
            merged.append(rel.model_copy(deep=True))

    for key, rels in child_by_key.items():
        if key not in emitted:
            merged.extend(rels)
    return merged


def merge_model(child: Model, parent: Model) -> Model:
    """Merge child model with parent model using inheritance.

    Child model inherits all fields from parent, with child values taking precedence.
    Security policies, invariant filters, required filters, and stricter visibility
    are combined conjunctively so inheritance can never weaken parent controls or
    drop child security declarations.
    """
    # Start with parent's scalar/metadata data (collections & security are merged directly
    # as Pydantic objects so exclude=True fields like edge_id/logical_data_type/declared_is_time
    # are never stripped by model_dump).
    collection_fields = {"dimensions", "metrics", "relationships", "segments", "pre_aggregations"}
    merged_data = parent.model_dump(exclude={"name", "security", *collection_fields})

    # Override with child's explicitly set data (excluding extends).
    # Using include=model_fields_set instead of exclude_none so that
    # a child can explicitly set a field to None to clear a parent value.
    child_fields = child.model_fields_set - {"extends"}
    child_data = child.model_dump(include=child_fields, exclude_unset=True)

    # Invariant filters are refinements, not an overrideable named collection.
    # Read directly from attributes so in-place .append() mutations are preserved.
    merged_data["invariant_filters"] = [
        *parent.invariant_filters,
        *child.invariant_filters,
    ]
    for policy in ("required_filters", "required_filters_or_groups"):
        merged_data[policy] = list(dict.fromkeys([*getattr(parent, policy), *getattr(child, policy)]))

    # Merge named collections as deep-copied Pydantic instances to retain exclude=True attrs.
    for field in ("dimensions", "metrics", "segments", "pre_aggregations"):
        parent_by_name = {item.name: item.model_copy(deep=True) for item in getattr(parent, field)}
        for item in getattr(child, field):
            parent_by_name[item.name] = item.model_copy(deep=True)
        merged_data[field] = list(parent_by_name.values())

    merged_data["relationships"] = _merge_relationships(parent.relationships, child.relationships)

    # Combine security conjunctively (never drop parent or child RLS/access).
    merged_data["security"] = _merge_security(parent.security, child.security)

    # A child switching from a derived query to a physical table (or DAX) must not
    # retain the parent's conflicting source definition.
    sources = ("table", "sql", "source_uri", "dax")
    if any(child_data.get(field) is not None for field in sources):
        for field in sources:
            merged_data.pop(field, None)

    # Override scalar, expression, and governance fields with child values.
    scalar_fields = [
        *sources,
        "expression_language",
        "description",
        "primary_key",
        "unique_keys",
        "default_time_dimension",
        "default_grain",
        "metadata",
        "auto_dimensions",
        "schema_exposure",
        "meta",
        *(GOVERNANCE_FIELDS - {"visibility"}),
    ]
    for field in scalar_fields:
        if field in child_data:
            merged_data[field] = child_data[field]

    # Visibility is monotonic: take the stricter of parent and child.
    parent_vis = parent.visibility
    child_vis = child.visibility if "visibility" in child_data else parent_vis
    merged_data["visibility"] = (
        child_vis if _VISIBILITY_RANK.get(child_vis, 0) >= _VISIBILITY_RANK.get(parent_vis, 0) else parent_vis
    )

    # Keep child's name
    merged_data["name"] = child.name

    with _suppress_auto_registration():
        return Model(**merged_data)


def merge_metric(child: Metric, parent: Metric) -> Metric:
    """Merge child metric with parent metric using inheritance.

    Child metric inherits all fields from parent, with child values taking precedence.
    """
    # Start with parent's data
    merged_data = parent.model_dump(exclude={"name"})

    # Preserve exclude=True logical_data_type from parent unless child overrides it.
    if parent.logical_data_type is not None:
        merged_data["logical_data_type"] = parent.logical_data_type

    # Override with child's explicitly set data (excluding extends).
    child_fields = child.model_fields_set - {"extends"}
    child_data = child.model_dump(include=child_fields, exclude_unset=True)
    if "logical_data_type" in child_fields or child.logical_data_type is not None:
        merged_data["logical_data_type"] = child.logical_data_type

    # Handle list fields - append non-empty child lists, but allow explicit empty/None clears.
    for field in ["filters", "drill_fields"]:
        parent_items = merged_data.get(field) or []
        if field in child_data:
            child_items = child_data[field]
            if child_items is None:
                merged_data[field] = None
            elif len(child_items) == 0:
                merged_data[field] = []
            else:
                merged_data[field] = parent_items + child_items
        else:
            merged_data[field] = parent_items if parent_items else None

    # Clear inherited agg when child switches to a non-simple metric type without specifying agg.
    if (
        "type" in child_data
        and child_data["type"] != parent.type
        and child_data["type"] not in (None, "simple", "cumulative")
        and "agg" not in child_data
    ):
        merged_data["agg"] = None

    # Override all other fields with child values
    for field, value in child_data.items():
        if field not in ["filters", "drill_fields", "extends", "name"]:
            merged_data[field] = value

    # Keep public and visibility synchronized when child overrides one of them.
    if "public" in child_data and "visibility" not in child_data:
        if child_data["public"] is False:
            merged_data["visibility"] = "private"
    if "visibility" in child_data and "public" not in child_data:
        if child_data["visibility"] in {"internal", "private"}:
            merged_data["public"] = False

    # Keep child's name
    merged_data["name"] = child.name

    with _suppress_auto_registration():
        return Metric(**merged_data)


def resolve_model_inheritance(models: dict[str, Model]) -> dict[str, Model]:
    """Resolve inheritance for all models in a graph.

    Args:
        models: Dictionary of model name to model

    Returns:
        Dictionary of model name to resolved model (with inheritance applied)

    Raises:
        ValueError: If circular inheritance detected or parent not found
    """
    resolved = {}
    in_progress = set()

    def resolve(name: str) -> Model:
        if name in resolved:
            return resolved[name]

        if name in in_progress:
            raise ValueError(f"Circular inheritance detected for model '{name}'")

        model = models.get(name)
        if not model:
            raise ValueError(f"Model '{name}' not found")

        # If no inheritance, just return as-is
        if not model.extends:
            resolved[name] = model
            return model

        # Resolve parent first
        in_progress.add(name)
        parent = resolve(model.extends)
        in_progress.remove(name)

        # Merge child with parent
        merged = merge_model(model, parent)
        resolved[name] = merged
        return merged

    # Resolve all models
    for name in models:
        resolve(name)

    return resolved


def resolve_metric_inheritance(metrics: dict[str, Metric]) -> dict[str, Metric]:
    """Resolve inheritance for all metrics in a graph.

    Args:
        metrics: Dictionary of metric name to metric

    Returns:
        Dictionary of metric name to resolved metric (with inheritance applied)

    Raises:
        ValueError: If circular inheritance detected or parent not found
    """
    resolved = {}
    in_progress = set()

    def resolve(name: str) -> Metric:
        if name in resolved:
            return resolved[name]

        if name in in_progress:
            raise ValueError(f"Circular inheritance detected for metric '{name}'")

        metric = metrics.get(name)
        if not metric:
            raise ValueError(f"Metric '{name}' not found")

        # If no inheritance, just return as-is
        if not metric.extends:
            resolved[name] = metric
            return metric

        # Resolve parent first
        in_progress.add(name)
        parent = resolve(metric.extends)
        in_progress.remove(name)

        # Merge child with parent
        merged = merge_metric(metric, parent)
        resolved[name] = merged
        return merged

    # Resolve all metrics
    for name in metrics:
        resolve(name)

    return resolved


def resolve_model_metric_inheritance(model: Model) -> None:
    """Resolve inheritance between metrics declared on a single model."""
    if not any(metric.extends for metric in model.metrics):
        return

    resolved_metrics = resolve_metric_inheritance({metric.name: metric for metric in model.metrics})
    model.metrics = list(resolved_metrics.values())
