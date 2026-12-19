"""Noninteractive semantic layer validation."""

from dataclasses import dataclass, field
from pathlib import Path

from sqlctx import SemanticLayer, load_from_directory
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.runtime import current_authoring_engine
from sqlctx.validation import validate_metric, validate_model, validate_model_warnings


@dataclass
class ValidationReport:
    directory: Path
    # Reuse this exact import for runtime validation, including executable Python models.
    graph: SemanticGraph = field(default_factory=SemanticGraph, repr=False, compare=False, kw_only=True)
    dialect: str = field(default="duckdb", kw_only=True)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.errors


def _find_orphaned_models(models: dict[str, object]) -> list[str]:
    """Return models with neither outgoing nor incoming relationships in O(V+E)."""
    incoming_targets = {
        getattr(relationship, "related_model", relationship.name)
        for source_name, source in models.items()
        for relationship in source.relationships
        if getattr(relationship, "related_model", relationship.name) != source_name
    }
    return [
        model_name
        for model_name, model in models.items()
        if not model.relationships and model_name not in incoming_targets
    ]


def validate_directory(
    directory: str | Path,
    *,
    ossie_scope_id: str | None = None,
    authoring_mode: str = "sqlctx",
    ossie_expression_dialect: str | None = None,
    ossie_consumer_profile: str = "ossie-core",
) -> ValidationReport:
    """Load and validate semantic layer definitions from a directory."""
    directory = Path(directory)

    if authoring_mode not in {"sqlctx", "ossie-portable"}:
        raise ValueError("authoring_mode must be sqlctx or ossie-portable")
    if authoring_mode == "ossie-portable" and not ossie_expression_dialect:
        raise ValueError("Portable authoring requires an explicit ossie_expression_dialect")

    with SemanticLayer(engine=current_authoring_engine()) as layer:
        load_from_directory(layer, str(directory), ossie_scope_id=ossie_scope_id)
        graph = layer.graph
        report = ValidationReport(directory=directory, graph=graph, dialect=layer.dialect)

    if not graph.models:
        report.errors.append("No models found in directory")
        return report

    report.info.append(f"Loaded {len(graph.models)} models")

    for model_name, model in graph.models.items():
        report.errors.extend(validate_model(model))
        report.warnings.extend(validate_model_warnings(model))

        if not model.dimensions:
            report.warnings.append(f"Model '{model_name}' has no dimensions")
        if not model.metrics:
            report.warnings.append(f"Model '{model_name}' has no metrics")

        for metric in model.metrics:
            report.errors.extend(validate_metric(metric, graph))

        for rel in model.relationships:
            if rel.related_model not in graph.models:
                role_detail = f" role '{rel.name}' targeting" if rel.target_model else " relationship to"
                report.errors.append(f"Model '{model_name}' has{role_detail} '{rel.related_model}' which doesn't exist")

        # Hex ``view`` resources reference a base model by name and carry their
        # own ``contents``. Both are required by the Hex spec, but views are
        # exempt from the physical-source check in ``validate_model``, so a
        # missing/misspelled base or absent contents would otherwise pass
        # silently on the CLI validation path.
        model_meta = getattr(model, "meta", None) or {}
        if model_meta.get("hex_resource_type") == "view":
            base = model_meta.get("base")
            if not base:
                report.errors.append(f"Hex view '{model_name}' must have a 'base' model reference defined")
            elif base not in graph.models:
                report.errors.append(f"Hex view '{model_name}' references base model '{base}' which doesn't exist")
            if not model_meta.get("contents"):
                report.errors.append(f"Hex view '{model_name}' must have non-empty 'contents' defined")

    for metric in graph.metrics.values():
        report.errors.extend(validate_metric(metric, graph))

    if len(graph.models) > 1:
        orphaned = _find_orphaned_models(graph.models)

        if orphaned:
            report.warnings.append(f"Orphaned models (no relationships): {', '.join(orphaned)}")

    total_dims = sum(len(model.dimensions) for model in graph.models.values())
    total_metrics = sum(len(model.metrics) for model in graph.models.values())
    total_rels = sum(len(model.relationships) for model in graph.models.values())

    report.info.append(f"Total dimensions: {total_dims}")
    report.info.append(f"Total metrics: {total_metrics}")
    report.info.append(f"Total relationships: {total_rels}")

    # A single query intentionally ignores unused definitions. An explicit
    # project validation checks every contract after loading all sidecars.
    from sqlctx.validation import validate_explore, validate_saved_query

    for definitions, validate, kind in (
        (layer.graph.explores, validate_explore, "Explore"),
        (layer.graph.saved_queries, validate_saved_query, "Saved query"),
    ):
        for name, definition in definitions.items():
            errors, warnings = validate(definition, layer.graph)
            label = f"{kind} '{name}'"
            for error in dict.fromkeys(errors):
                report.errors.append(error if error.startswith(label) else f"{label} has an invalid reference. {error}")
            report.warnings.extend(warnings)

    if authoring_mode == "ossie-portable" and not report.errors:
        from sqlctx.interchange.ossie import synthesize_ossie_document
        from sqlctx.interchange.ossie.profiles import DBT_1_12_0_1_1, OSSIE_CORE_0_2_0_DEV0

        # Exercise the export contract without exporting or replacing source.
        # The scope is only an in-memory validation envelope, never a new identity.
        profile = DBT_1_12_0_1_1 if ossie_consumer_profile == "dbt-1.12" else OSSIE_CORE_0_2_0_DEV0
        result = synthesize_ossie_document(
            graph,
            scope_name=ossie_scope_id or "authoring_validation",
            expression_dialect=ossie_expression_dialect,
            schema_version=profile.schema_version,
            consumer_profile=ossie_consumer_profile,
            portable_only=True,
        )
        destinations = {"error": report.errors, "warning": report.warnings, "info": report.info}
        for diagnostic in result.diagnostics:
            message = f"{diagnostic.code} {diagnostic.json_pointer}: {diagnostic.message}"
            destinations[diagnostic.severity.value].append(message)
    return report
