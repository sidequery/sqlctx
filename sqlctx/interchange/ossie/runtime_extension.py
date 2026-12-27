"""Versioned native runtime preservation for consumers supporting sqlctx.

The core fingerprint detects edits to a projection; it is not a signature or a
trust boundary. Native SQL and security templates retain the same trust model
as an authored sqlctx model and are never evaluated while importing.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from copy import deepcopy

from pydantic import BaseModel, ConfigDict, TypeAdapter

from sqlctx.core.consumption import Explore, SavedQuery
from sqlctx.core.inheritance import (
    resolve_metric_inheritance,
    resolve_model_inheritance,
    resolve_model_metric_inheritance,
)
from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.parameter import Parameter
from sqlctx.core.registry import reset_current_layer, set_current_layer
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.core.table_calculation import TableCalculation
from sqlctx.interchange.ossie.documents import thaw_json
from sqlctx.validation import validate_model

RUNTIME_VENDOR = "SQLCTX"
_FORMAT = "sqlctx.runtime"
_READABLE_FORMATS = {RUNTIME_VENDOR: _FORMAT, "SIDEMANTIC": "sidemantic.runtime"}
_VERSION = 1
_COLLECTIONS = {
    "models": Model,
    "metrics": Metric,
    "parameters": Parameter,
    "table_calculations": TableCalculation,
    "explores": Explore,
    "saved_queries": SavedQuery,
}


class _RuntimePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    format: str
    version: int
    expression_dialect: str
    core_sha256: str
    graph: dict[str, object]


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _extension_key(semantic_model: Mapping[str, object]) -> str:
    return "nonportable_extensions" if semantic_model.get("version") == "0.3.0.dev0" else "custom_extensions"


def _core_hash(semantic_model: Mapping[str, object]) -> str:
    core = {key: thaw_json(value) for key, value in semantic_model.items() if key != _extension_key(semantic_model)}
    return hashlib.sha256(_json(core).encode()).hexdigest()


def _graph_data(graph: SemanticGraph) -> dict[str, object]:
    data = {key: {name: _native_data(item) for name, item in getattr(graph, key).items()} for key in _COLLECTIONS}
    data.update(metric_owners=dict(graph.metric_owners), metadata=graph.metadata, import_warnings=graph.import_warnings)
    return data


def _native_data(item: BaseModel) -> dict[str, object]:
    """Preserve authored defaults and in-place collection edits for inheritance."""
    full = item.model_dump(mode="json")
    result = {}
    for name, field in type(item).model_fields.items():
        value = getattr(item, name)
        if name not in item.model_fields_set and value == field.get_default(call_default_factory=True):
            continue
        if isinstance(value, BaseModel):
            result[name] = _native_data(value)
        elif isinstance(value, list):
            result[name] = [
                _native_data(child) if isinstance(child, BaseModel) else serialized
                for child, serialized in zip(value, full[name], strict=True)
            ]
        else:
            # Some native execution fields (edge IDs and logical/time roles)
            # are excluded from ordinary model export, but belong here.
            result[name] = full[name] if name in full else TypeAdapter(field.annotation).dump_python(value, mode="json")
    return result


def resolve_runtime_graph(graph: SemanticGraph) -> SemanticGraph:
    """Resolve inheritance on isolated copies using the native runtime rules."""
    resolved = deepcopy(graph)
    token = set_current_layer(None)
    try:
        resolved.models = resolve_model_inheritance(resolved.models)
        resolved.metrics = resolve_metric_inheritance(resolved.metrics)
        # Native inheritance uses ordinary model_dump, which intentionally
        # omits interchange-only fields. Restore those from the declaration
        # that owns each merged member, without changing inheritance rules.
        for model in resolved.models.values():
            lineage = _lineage(graph.models[model.name], graph.models)
            for collection in ("dimensions", "metrics", "relationships"):
                members = {item.name: item for ancestor in lineage for item in getattr(ancestor, collection)}
                for item in getattr(model, collection):
                    _restore_excluded_fields(item, [members[item.name]])
        for metric in resolved.metrics.values():
            _restore_excluded_fields(metric, _lineage(graph.metrics[metric.name], graph.metrics))
        for model in resolved.models.values():
            declared_metrics = {metric.name: metric for metric in model.metrics}
            resolve_model_metric_inheritance(model)
            for metric in model.metrics:
                _restore_excluded_fields(metric, _lineage(declared_metrics[metric.name], declared_metrics))
            if bool(model.table) == bool(model.sql):
                raise ValueError(f"Runtime model {model.name!r} requires exactly one table or SQL source")
            if model.has_untranslated_dax or any(
                item.has_untranslated_dax for item in [*model.dimensions, *model.metrics]
            ):
                raise ValueError(f"Runtime model {model.name!r} contains untranslated DAX")
            errors = validate_model(model)
            if errors:
                raise ValueError("; ".join(errors))
            for relationship in model.relationships:
                if relationship.related_model not in resolved.models:
                    raise ValueError(f"Runtime relationship references unknown model {relationship.related_model!r}")
                if relationship.through is not None and relationship.through not in resolved.models:
                    raise ValueError(f"Runtime relationship references unknown junction {relationship.through!r}")
        if any(metric.has_untranslated_dax for metric in resolved.metrics.values()):
            raise ValueError("Runtime graph contains untranslated DAX metrics")
        resolved.build_adjacency()
    finally:
        reset_current_layer(token)
    return resolved


def _lineage(item: BaseModel, declarations: Mapping[str, BaseModel]) -> list[BaseModel]:
    ancestors = [item]
    while getattr(item, "extends", None):
        item = declarations[item.extends]
        ancestors.append(item)
    return list(reversed(ancestors))


def _restore_excluded_fields(item: BaseModel, ancestors: list[BaseModel]) -> None:
    for name, field in type(item).model_fields.items():
        if not field.exclude:
            continue
        for ancestor in ancestors:
            if name in ancestor.model_fields_set:
                setattr(item, name, deepcopy(getattr(ancestor, name)))


def encode_runtime_extension(
    graph: SemanticGraph,
    semantic_model: Mapping[str, object],
    *,
    expression_dialect: str,
) -> dict[str, object]:
    """Capture declarative graph state without connection or request/user state."""
    payload = {
        "format": _FORMAT,
        "version": _VERSION,
        "expression_dialect": expression_dialect.upper(),
        "core_sha256": _core_hash(semantic_model),
        "graph": _graph_data(graph),
    }
    key = _extension_key(semantic_model)
    # Detach mutable graph metadata and reject non-JSON values before publication.
    serialized = _json(payload)
    extension = {
        "vendor_name": RUNTIME_VENDOR,
        "data": json.loads(serialized) if key == "nonportable_extensions" else serialized,
    }
    # Exercise exactly the same validation before publishing native state.
    decode_runtime_extension(
        {**semantic_model, key: [extension]},
        target_dialect=expression_dialect,
    )
    return extension


def _object_without_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate runtime extension JSON key {key!r}")
        result[key] = value
    return result


def _lower_portable_runtime(graph: SemanticGraph, target: str, *, draft: bool) -> None:
    """Lower declarative scalar SQL before an extension replaces the core projection."""
    from sqlctx.interchange.ossie.portable import lower_ossie_sql, supports_ossie_sql_target
    from sqlctx.sql.fragment import replace_outside_sql_protected

    if not supports_ossie_sql_target(target):
        raise ValueError(f"Unsupported OSSIE_SQL_2026 target {target!r}")

    def lower(sql: str) -> str:
        if "{{" in sql or "{%" in sql:
            raise ValueError("OSSIE_SQL_2026 runtime expressions cannot lower dynamic SQL templates")
        # Hide native relation placeholders while translating the scalar.
        replacements = {}
        for name in ("model", "from", "to"):
            placeholder = "{" + name + "}"
            if placeholder in sql:
                marker = f"__sqlctx_{name}"
                while marker in sql.lower():
                    marker += "_"
                sql = replace_outside_sql_protected(sql, placeholder, marker)
                replacements[marker] = placeholder
        lowered = lower_ossie_sql(sql, target, draft=draft)
        for marker, placeholder in replacements.items():
            lowered = replace_outside_sql_protected(lowered, marker, placeholder)
        return lowered

    def translate(obj: BaseModel, *keys: str) -> None:
        for key in keys:
            value = getattr(obj, key)
            if value:
                setattr(obj, key, [lower(item) for item in value] if isinstance(value, list) else lower(value))

    metrics = list(graph.metrics.values())
    for model in graph.models.values():
        if model.sql or any(
            rollup.sql or (rollup.refresh_key and rollup.refresh_key.sql) for rollup in model.pre_aggregations
        ):
            raise ValueError("OSSIE_SQL_2026 runtime expressions cannot lower native SQL queries")
        translate(model, "invariant_filters")
        if model.security:
            translate(model.security, "row_filters")
        for field in model.dimensions:
            translate(field, "sql", "window")
        for field in [*model.segments, *model.relationships]:
            translate(field, "sql")
        for rollup in model.pre_aggregations:
            translate(rollup, "build_range_start", "build_range_end")
        metrics.extend(model.metrics)
    for metric in metrics:
        if metric.sql and not (metric.agg == "count" and metric.sql.strip() == "*"):
            translate(metric, "sql")
        translate(
            metric,
            "filters",
            "window_expression",
            "base_event",
            "conversion_event",
            "steps",
            "cohort_event",
            "activity_event",
            "having",
        )
        for inner in metric.inner_metrics or ():
            if inner.get("sql") and inner["sql"] != "*":
                inner["sql"] = lower(inner["sql"])
    for explore in graph.explores.values():
        translate(explore, "filters", "default_filters")
    for query in graph.saved_queries.values():
        translate(query, "filters")


def decode_runtime_extension(semantic_model: Mapping[str, object], *, target_dialect: str) -> SemanticGraph | None:
    """Restore native state, refusing malformed, unsupported, or stale payloads."""
    key = _extension_key(semantic_model)
    extensions = semantic_model.get(key, [])
    if not isinstance(extensions, (list, tuple)):
        raise ValueError(f"{key} must be an array")
    recognized = [
        item
        for item in extensions
        if isinstance(item, Mapping)
        and isinstance(item.get("vendor_name"), str)
        and item["vendor_name"] in _READABLE_FORMATS
    ]
    if not recognized:
        return None
    if len(recognized) != 1:
        raise ValueError("Exactly one sqlctx runtime extension is allowed per scope")
    extension = recognized[0]
    structured = key == "nonportable_extensions"
    if set(extension) != {"vendor_name", "data"} or not isinstance(
        extension.get("data"), Mapping if structured else str
    ):
        raise ValueError("Malformed sqlctx runtime extension envelope")
    payload = _RuntimePayload.model_validate(
        thaw_json(extension["data"])
        if structured
        else json.loads(extension["data"], object_pairs_hook=_object_without_duplicates)
    )
    if payload.format != _READABLE_FORMATS[extension["vendor_name"]] or payload.version != _VERSION:
        raise ValueError("Unsupported sqlctx runtime extension format or version")
    dialect = payload.expression_dialect
    if dialect not in {
        "ANSI_SQL",
        "OSSIE_SQL_2026",
        "BIGQUERY",
        "DATABRICKS",
        "SNOWFLAKE",
        "DUCKDB",
        "POSTGRES",
        "CLICKHOUSE",
        "SPARK",
    }:
        raise ValueError(f"Unsupported runtime expression dialect {dialect!r}")
    target = target_dialect.strip().lower()
    if dialect not in {"ANSI_SQL", "OSSIE_SQL_2026"} and dialect.lower() != (
        "postgres" if target == "postgresql" else target
    ):
        raise ValueError(f"Runtime extension requires target dialect {dialect!r}, received {target_dialect!r}")
    if payload.core_sha256 != _core_hash(semantic_model):
        raise ValueError("sqlctx runtime extension is stale: the Ossie core projection was edited")
    data = payload.graph
    if set(data) != {*_COLLECTIONS, "metric_owners", "metadata", "import_warnings"}:
        raise ValueError("Runtime graph has missing or unknown state collections")
    graph = SemanticGraph()
    token = set_current_layer(None)
    try:
        for collection, item_type in _COLLECTIONS.items():
            values = data[collection]
            if not isinstance(values, dict):
                raise ValueError(f"Runtime {collection} must be a named object")
            restored = {}
            for name, value in values.items():
                item = item_type.model_validate(deepcopy(value))
                if item.name != name:
                    raise ValueError(f"Runtime {collection} key {name!r} does not match its declared name")
                # Native models historically ignore unknown fields. Requiring the
                # canonical form prevents silently dropping future policy.
                if _json(_native_data(item)) != _json(value):
                    raise ValueError(f"Runtime {collection} entry {name!r} contains noncanonical or unknown fields")
                restored[name] = item
            setattr(graph, collection, restored)
    finally:
        reset_current_layer(token)
    owners = data["metric_owners"]
    if not isinstance(owners, dict) or any(
        name not in graph.metrics or not isinstance(owner, str) or owner not in graph.models
        for name, owner in owners.items()
    ):
        raise ValueError("Runtime metric owners reference unknown metrics or models")
    if not isinstance(data["metadata"], dict) or not isinstance(data["import_warnings"], list):
        raise ValueError("Runtime metadata and import warnings have invalid types")
    graph.metric_owners = owners
    graph.metadata = data["metadata"]
    graph.import_warnings = data["import_warnings"]
    # The encoder validates its own payload against the expression label.
    # An actual warehouse import needs the target-specific scalar lowering.
    if dialect == "OSSIE_SQL_2026" and target != "ossie_sql_2026":
        _lower_portable_runtime(graph, target, draft=structured)
    resolve_runtime_graph(graph)
    graph.build_adjacency()
    return graph
