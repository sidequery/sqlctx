"""Fail-closed synthesis of Apache Ossie documents from runtime graphs.

This path is intentionally distinct from source-document serialization. A
``SemanticGraph`` is a lowered runtime projection and cannot reproduce lexical
source form, alternate dialect expressions, ontology documents, or every Ossie
field. Synthesis therefore requires the caller to name the output scope and the
actual dialect of every emitted expression, and refuses constructs that would
need invented semantic meaning.
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlglot
from pydantic import BaseModel
from sqlglot import expressions as exp

from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.interchange.ossie.diagnostics import (
    OssieDiagnostic,
    OssieDiagnosticSeverity,
    sort_diagnostics,
)
from sqlctx.interchange.ossie.documents import OssieLogicalDocument
from sqlctx.interchange.ossie.expression_validation import scalar_sql_expression_error
from sqlctx.interchange.ossie.identifier import normalize_identifier
from sqlctx.interchange.ossie.latest_semantics import identifier_key, is_measure_call
from sqlctx.interchange.ossie.lowering import _bind_dataset_metric, _bind_metric_expression, _dimension_declarations
from sqlctx.interchange.ossie.portable import lower_ossie_sql, parse_portable_expression
from sqlctx.interchange.ossie.profiles import (
    CURRENT_OSSIE_SCHEMA_COMMIT,
    DATASET_METRIC_REVISIONS,
    LATEST_OSSIE_SCHEMA_COMMIT,
    LEGACY_OSSIE_SCHEMA_COMMIT,
    OssieConsumerProfile,
    OssieProfileError,
    OssieSerialization,
    resolve_ossie_profile,
)
from sqlctx.interchange.ossie.runtime_extension import encode_runtime_extension
from sqlctx.interchange.ossie.semantic_validation import validate_ossie_semantics
from sqlctx.interchange.ossie.validation import validate_ossie_schema
from sqlctx.sql.fragment import replace_outside_sql_protected

_SQL_DIALECTS = frozenset({"ANSI_SQL", "BIGQUERY", "DATABRICKS", "SNOWFLAKE"})
_SQLGLOT_DIALECTS = {
    "ANSI_SQL": None,
    "BIGQUERY": "bigquery",
    "DATABRICKS": "databricks",
    "SNOWFLAKE": "snowflake",
    "OSSIE_SQL_2026": "snowflake",
    "DUCKDB": "duckdb",
    "POSTGRES": "postgres",
}
_CARDINALITIES = {"many_to_one": "ManyToOne", "one_to_many": "OneToMany", "one_to_one": "OneToOne"}
_DATA_TYPES = frozenset(
    {"String", "Integer", "Decimal", "Float", "Boolean", "Date", "Time", "DateTime", "DateTimeTz", "Opaque"}
)


@dataclass(frozen=True, slots=True)
class OssieSynthesisResult:
    """A schema-valid synthesized document, or diagnostics explaining refusal."""

    document: OssieLogicalDocument | None
    diagnostics: tuple[OssieDiagnostic, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "diagnostics", sort_diagnostics(self.diagnostics))

    @property
    def valid(self) -> bool:
        return self.document is not None and not any(
            diagnostic.severity is OssieDiagnosticSeverity.ERROR for diagnostic in self.diagnostics
        )


class OssieSynthesisError(ValueError):
    """Graph synthesis refusal carrying stable structured diagnostics."""

    def __init__(self, diagnostics: tuple[OssieDiagnostic, ...]) -> None:
        self.diagnostics = sort_diagnostics(diagnostics)
        super().__init__("; ".join(diagnostic.message for diagnostic in self.diagnostics))


def _error(code: str, message: str, pointer: str = "") -> OssieDiagnostic:
    return OssieDiagnostic(
        severity=OssieDiagnosticSeverity.ERROR,
        code=code,
        message=message,
        json_pointer=pointer,
    )


def _warning(code: str, message: str, pointer: str = "") -> OssieDiagnostic:
    return OssieDiagnostic(
        severity=OssieDiagnosticSeverity.WARNING,
        code=code,
        message=message,
        json_pointer=pointer,
    )


def _expression(text: str, dialect: str, *, draft: bool) -> dict[str, object]:
    # Only explicitly authored Ossie SQL may occupy the portable slot. An ANSI
    # or warehouse expression is not necessarily equivalent in OSSIE_SQL_2026.
    if dialect == "OSSIE_SQL_2026":
        return {"sql": text}
    key = "nonportable_dialects" if draft else "dialects"
    return {key: [{"dialect": dialect, "expression": text}]}


def _scalar_expression_error(text: str, dialect: str) -> str | None:
    return scalar_sql_expression_error(text, sqlglot_dialect=_SQLGLOT_DIALECTS[dialect])


def _portable_source(sql: str, metadata: dict | None) -> str | None:
    """Only reuse the source of an unchanged projection."""
    if metadata and metadata.get("ossie_lowered_sql") == sql:
        source = metadata.get("ossie_portable_sql")
        if isinstance(source, str):
            return source
    return None


def _portable_measures(graph: SemanticGraph) -> dict[tuple[str, str], str]:
    """Map source measure names to their current, fully bound bodies for AGG."""
    measures = {}
    for name, dependency in graph.metrics.items():
        info = dependency.metadata or {}
        dataset = graph.metric_owners.get(name)
        if (
            info.get("ossie_dataset_metric")
            and dataset in graph.models
            and isinstance(info.get("ossie_source_name"), str)
            and dependency.sql_is_complete
            and dependency.sql
            and dependency.fill_nulls_with is None
        ):
            dataset_name = (graph.models[dataset].metadata or {}).get("ossie_source_name", dataset)
            key = normalize_identifier(dataset_name), normalize_identifier(info["ossie_source_name"])
            measures[key] = dependency.sql
    return measures


def _portable_metric_source(
    metric: Metric, owner: Model | None, datasets: dict[str, Model], measures: dict[tuple[str, str], str]
) -> str | None:
    """Rebind before restoring source SQL. AGG may have been inlined from a now-edited measure."""
    if not metric.sql_is_complete or not metric.sql or metric.fill_nulls_with is not None:
        return None
    source = _portable_source(metric.sql, metric.metadata)
    if source is None:
        return None
    metadata = metric.metadata or {}
    runtime = metadata.get("ossie_target_dialect")
    if not isinstance(runtime, str):
        return None
    try:
        lowered = lower_ossie_sql(source, runtime, draft=True)
        if metadata.get("ossie_dataset_metric"):
            if owner is None:
                return None
            if any(
                "ossie_internal_expression" in (field.metadata or {})
                and field.metadata["ossie_internal_expression"] != field.sql_expr
                for field in owner.dimensions
            ):
                return None
            # Binding may add row anchors. Never mutate the caller's graph.
            probe = owner.model_copy(update={"dimensions": list(owner.dimensions)})
            current = _bind_dataset_metric(lowered, probe, runtime, "OSSIE_SQL_2026", draft=True)
            if len(probe.dimensions) != len(owner.dimensions):
                return None
        else:
            current = _bind_metric_expression(
                lowered,
                models=datasets,
                metric_expressions={},
                target_dialect=runtime,
                expression_dialect="OSSIE_SQL_2026",
                active_metrics=(),
                dataset_metrics=measures,
            )
        if current != metric.sql:
            return None
        parsed = parse_portable_expression(source)
        # The emitted datasets and fields use the graph's runtime aliases.
        # Keep physical source.column and AGG's measure name as authored.
        renamed = False
        for column in parsed.find_all(exp.Column):
            if metadata.get("ossie_dataset_metric"):
                if column.table:
                    continue
                model = owner
            else:
                model = datasets[identifier_key(column.args["table"], "OSSIE_SQL_2026")]
                if column.table != model.name or column.args["table"].quoted:
                    column.set("table", exp.to_identifier(model.name))
                    renamed = True
                if is_measure_call(column.parent):
                    continue
            name = _dimension_declarations(model)[identifier_key(column.this, "OSSIE_SQL_2026")]
            if column.name != name or column.this.quoted:
                column.set("this", exp.to_identifier(name))
                renamed = True
        if isinstance(parsed, exp.Count) and isinstance(parsed.this, exp.Star) and not parsed.expressions:
            parsed.set("this", exp.Literal.number(1))
        # The source parser's generator can emit vendor-specific spellings,
        # e.g. COUNT_IF in place of a portable FILTER. Keep those untouched.
        canonical = parsed.sql(dialect="snowflake")
        if parse_portable_expression(canonical) == parsed:
            return canonical
        return None if renamed else source
    except (KeyError, ValueError, sqlglot.errors.SqlglotError):
        return None


def _portable_date_parts(text: str, metadata: dict | None, dialect: str) -> str:
    """Restore part-first Ossie syntax before parsing a lowered expression as portable SQL."""
    if dialect != "OSSIE_SQL_2026" or not metadata or not metadata.get("ossie_target_dialect"):
        return text
    runtime = metadata["ossie_target_dialect"]
    # The same DATEDIFF spelling binds different arguments in different
    # dialects. Only the runtime parser knows which argument is the unit.
    try:
        expressions = sqlglot.parse(text, read=runtime)
    except (sqlglot.errors.SqlglotError, ValueError) as exc:
        raise ValueError(f"Invalid lowered {runtime} expression: {exc}") from exc
    if len(expressions) != 1 or expressions[0] is None:
        raise ValueError(f"Expected one lowered {runtime} expression")
    tree = expressions[0]
    if isinstance(tree, exp.Column):
        # Private physical inputs from BigQuery and Databricks use backticks.
        return tree.sql(dialect=_SQLGLOT_DIALECTS[dialect])
    changed = False
    for node in reversed(list(tree.walk())):
        if isinstance(node, exp.DateDiff):
            unit = node.args.get("unit")
            if unit is None or not unit.name:
                raise ValueError("Cannot export a date difference without an explicit date part")
            part = unit.name.upper()
            if runtime == "bigquery" and isinstance(unit, exp.WeekStart):
                if part != "MONDAY":
                    raise ValueError("Ossie week boundaries require Monday as the first day of the week")
                part = "WEEK"
            replacement = exp.Anonymous(
                this="DATEDIFF", expressions=[exp.Var(this=part), node.expression.copy(), node.this.copy()]
            )
        elif isinstance(node, exp.Extract) and node.this.name.upper() == "ISODOW":
            replacement = exp.Extract(this=exp.Var(this="DAYOFWEEK"), expression=node.expression.copy())
        else:
            continue
        if node is tree:
            tree = replacement
        else:
            node.replace(replacement)
        changed = True
    return tree.sql(dialect=runtime) if changed else text


def _field_expression(text: str, dialect: str) -> str:
    """Remove native owner qualifiers from dataset-local SQL, not literals."""
    try:
        tokens = sqlglot.tokenize(text, read=_SQLGLOT_DIALECTS[dialect])
    except sqlglot.errors.SqlglotError:
        return text  # The expression validator reports malformed SQL below.
    for index in reversed(range(len(tokens) - 3)):
        first, last = tokens[index], tokens[index + 3]
        if (
            first.token_type is sqlglot.TokenType.L_BRACE
            and last.token_type is sqlglot.TokenType.DOT
            and text[first.start : tokens[index + 2].end + 1] == "{model}"
        ):
            text = text[: first.start] + text[last.end + 1 :]
    return text


def _metric_expression(metric: Metric) -> str | None:
    if metric.type not in {None, "ratio", "derived"}:
        return None
    if metric.sql_is_complete and metric.sql:
        return metric.sql
    if metric.type == "ratio":
        if not metric.numerator or not metric.denominator:
            return None
        return f"{metric.numerator} / NULLIF({metric.denominator}, 0)"
    if metric.agg:
        inner = metric.sql or "*"
        if metric.filters:
            condition = " AND ".join(f"({item})" for item in metric.filters)
            inner = f"CASE WHEN {condition} THEN {'1' if inner == '*' else inner} ELSE NULL END"
        if metric.agg == "count_distinct":
            return f"COUNT(DISTINCT {inner})"
        aggregate = {"variance_pop": "VAR_POP"}.get(metric.agg, metric.agg.upper())
        return f"{aggregate}({inner})"
    return metric.sql


def _generated_field(
    graph: SemanticGraph, fields: dict[str, dict[str, str]], owner: str, expression: str, preferred: str
) -> str:
    generated = fields.setdefault(owner, {})
    for name, existing in generated.items():
        if existing == expression:
            return name
    names = {normalize_identifier(d.name) for d in graph.models[owner].dimensions}
    names.update(normalize_identifier(m.name) for m in graph.models[owner].metrics)
    names.update(normalize_identifier(name) for name in generated)
    name = preferred
    while normalize_identifier(name) in names:
        name += "_"
    generated[name] = expression
    return name


def _qualify_metric_expression(
    expression: str,
    metric: Metric,
    owner: str | None,
    graph: SemanticGraph,
    dialect: str,
    generated_fields: dict[str, dict[str, str]],
    model_local: bool,
    latest: bool = False,
) -> str | None:
    """Move model-local column expressions into Ossie's scope-wide namespace."""
    parsed = sqlglot.parse_one(expression, read=_SQLGLOT_DIALECTS[dialect])
    # Aggregate and opaque SQL consume source columns, even when a column has
    # the same name as a metric. Derived formulas instead consume metric refs.
    raw_columns = metric.sql_is_complete or bool(metric.agg) or any(parsed.find_all(exp.AggFunc))
    if owner and raw_columns and not any(parsed.find_all(exp.Column)):
        # An explicit constant dataset field retains the row source even when
        # the aggregate contains only literals (including COUNT(*)).
        name = _generated_field(graph, generated_fields, owner, "1", "__sqlctx_row")
        for aggregate in parsed.find_all(exp.AggFunc):
            inner = aggregate.this
            if inner is None or isinstance(inner, exp.Distinct):
                return None
            anchor = exp.column(name, table=owner)
            aggregate.set(
                "this",
                anchor if isinstance(inner, exp.Star) else exp.Case().when(anchor.eq(1), inner),
            )
    metric_names = set(graph.metrics)
    metric_names.update(item.name for model in graph.models.values() for item in model.metrics)
    for column in parsed.find_all(exp.Column):
        if not raw_columns and (
            column.name in metric_names or (latest and f"{column.table}.{column.name}" in metric_names)
        ):
            if column.table and not latest:
                model = graph.models.get(column.table)
                if model is not None and model.get_metric(column.name) is not None:
                    column.set("table", None)
            continue
        if owner and not column.table:
            column.set("table", exp.to_identifier(owner))
        if model_local and raw_columns and column.table == owner:
            dimension = graph.models[owner].get_dimension(column.name)
            if dimension is not None and dimension.sql_expr != column.name:
                # Model measures consume physical columns. A scope metric that
                # uses the same field name would instead apply its dimension's
                # expression, changing both measure inputs and filter operands.
                raw = column.copy()
                raw.set("table", None)
                field_name = _generated_field(
                    graph,
                    generated_fields,
                    owner,
                    raw.sql(dialect=_SQLGLOT_DIALECTS[dialect]),
                    "__sqlctx_raw",
                )
                column.set("this", exp.to_identifier(field_name))
        if latest and raw_columns and column.table in graph.models:
            model = graph.models[column.table]
            known = {normalize_identifier(d.name) for d in model.dimensions}
            known.update(normalize_identifier(name) for name in generated_fields.get(column.table, {}))
            source_name = column.this.sql(dialect=_SQLGLOT_DIALECTS[dialect])
            if normalize_identifier(source_name) not in known:
                # Native measures may read source columns not exposed as
                # dimensions. Ossie model metrics can only name declared
                # fields, so expose a private-to-this-export pass-through.
                raw = column.copy()
                raw.set("table", None)
                name = _generated_field(
                    graph,
                    generated_fields,
                    column.table,
                    raw.sql(dialect=_SQLGLOT_DIALECTS[dialect]),
                    column.name if not column.this.args.get("quoted") else "__sqlctx_raw",
                )
                column.set("this", exp.to_identifier(name))
    return parsed.sql(dialect=_SQLGLOT_DIALECTS[dialect])


def _latest_metric_expression(
    metric: Metric,
    owner: str | None,
    model_local: bool,
    graph: SemanticGraph,
    dialect: str,
    generated_fields: dict[str, dict[str, str]],
    visiting: frozenset[tuple[int, str | None]] = frozenset(),
) -> str:
    """Inline native metric dependencies without changing their owner or inputs."""
    identity = (id(metric), owner)
    if identity in visiting:
        raise ValueError(f"Cyclic metric reference at {owner + '.' if owner else ''}{metric.name}")
    if _unsupported_metric_options(metric) or metric.has_untranslated_dax:
        raise ValueError(f"Referenced metric {metric.name!r} requires unsupported runtime semantics")
    expression = _metric_expression(metric)
    if expression is None:
        raise ValueError(f"Metric {metric.name!r} has no portable scalar expression")
    expression = _portable_date_parts(expression, metric.metadata, dialect)
    if owner:
        expression = replace_outside_sql_protected(expression, "{model}", owner)
    if metric.fill_nulls_with is not None:
        value = exp.convert(metric.fill_nulls_with).sql(dialect=_SQLGLOT_DIALECTS[dialect])
        expression = f"COALESCE({expression}, {value})"
    error = _scalar_expression_error(expression, dialect)
    if error is not None:
        raise ValueError(f"Metric {metric.name!r} is not one {dialect} SQL expression: {error}")
    parsed = sqlglot.parse_one(expression, read=_SQLGLOT_DIALECTS[dialect])
    raw_columns = metric.sql_is_complete or bool(metric.agg) or any(parsed.find_all(exp.AggFunc))
    qualified = _qualify_metric_expression(
        expression, metric, owner, graph, dialect, generated_fields, model_local, latest=True
    )
    if qualified is None:
        raise ValueError(f"Metric {metric.name!r} cannot preserve its dataset binding")
    if raw_columns:
        return qualified

    def resolve(column: exp.Column) -> tuple[Metric, str | None, bool] | None:
        reference = f"{column.table}.{column.name}" if column.table else column.name
        # Match the native runtime's exact graph identity / model-context
        # precedence before interpreting a dotted name as a model reference.
        if column.table:
            if reference in graph.metrics:
                return graph.metrics[reference], graph.metric_owners.get(reference), False
            model = graph.models.get(column.table)
            match = model.get_metric(column.name) if model else None
            return (match, column.table, True) if match is not None else None
        if owner and (match := graph.models[owner].get_metric(column.name)) is not None:
            return match, owner, True
        if reference in graph.metrics:
            return graph.metrics[reference], graph.metric_owners.get(reference), False
        matches = [
            (match, model.name, True)
            for model in graph.models.values()
            if (match := model.get_metric(column.name)) is not None
        ]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous metric reference {reference!r}; use a model-qualified name")
        return matches[0] if matches else None

    def inline(node: exp.Expression) -> exp.Expression:
        if not isinstance(node, exp.Column) or (dependency := resolve(node)) is None:
            return node
        source, source_owner, source_local = dependency
        expanded = _latest_metric_expression(
            source, source_owner, source_local, graph, dialect, generated_fields, visiting | {identity}
        )
        return exp.Paren(this=sqlglot.parse_one(expanded, read=_SQLGLOT_DIALECTS[dialect]))

    return (
        sqlglot.parse_one(qualified, read=_SQLGLOT_DIALECTS[dialect])
        .transform(inline)
        .sql(dialect=_SQLGLOT_DIALECTS[dialect])
    )


def _unsupported_metric_options(metric: Metric) -> list[str]:
    # These require query context or additional runtime rewrites. Emitting just
    # sql would silently discard filters, null handling, or time semantics.
    options = (
        "non_additive_dimension",
        "non_additive_window_groupings",
        "offset_window",
        "window",
        "grain_to_date",
        "window_expression",
        "window_frame",
        "window_order",
        "base_metric",
        "comparison_type",
        "time_offset",
        "calculation",
        "entity",
        "base_event",
        "conversion_event",
        "conversion_window",
        "steps",
        "cohort_event",
        "activity_event",
        "periods",
        "retention_granularity",
        "inner_metrics",
        "entity_dimensions",
        "having",
        "extends",
    )
    unsupported = [name for name in options if getattr(metric, name) is not None and getattr(metric, name) != []]
    if metric.filters and (not metric.agg or metric.sql_is_complete):
        unsupported.append("filters")
    if not metric.public:
        unsupported.append("public=False")
    return unsupported


def _unrepresented_state_diagnostics(graph: SemanticGraph, *, draft: bool) -> list[OssieDiagnostic]:
    """Fail closed for populated fields outside the core projection's contract.

    List handled fields rather than omitted ones so new native options cannot
    silently become portable. Existing projection checks still validate the
    supported combinations of these fields.
    """
    diagnostics: list[OssieDiagnostic] = []
    source_revisions = (*DATASET_METRIC_REVISIONS, CURRENT_OSSIE_SCHEMA_COMMIT, LEGACY_OSSIE_SCHEMA_COMMIT)
    presentation = {"ossie_display_name", "ossie_extended_metadata"} if draft else set()
    portable_source = {"ossie_portable_sql", "ossie_lowered_sql"}
    field_annotations = {"ossie_source_name", "ossie_internal_expression"} | portable_source
    if draft:
        field_annotations.update(presentation | {"ossie_measure_only"})

    def check(item: BaseModel, handled: set[str], location: str) -> None:
        omitted = [
            name
            for name, field in type(item).model_fields.items()
            if name not in handled and getattr(item, name) != field.get_default(call_default_factory=True)
        ]
        if omitted:
            diagnostics.append(
                _error(
                    "ossie.synthesis.native_state_unrepresented",
                    f"{location} has native state not represented in Ossie core: {', '.join(omitted)}.",
                )
            )

    for model in graph.models.values():
        # Lowering adds these source-location annotations to every core model.
        # They describe the input document, not native state to synthesize.
        model_source_annotations = {"ossie_source_kind", "ossie_pointer", "ossie_source_name", "ossie_scope_name"}
        for dialect_annotation in ("ossie_source_dialect", "ossie_target_dialect"):
            if (model.metadata or {}).get(dialect_annotation) in (
                "ansi_sql",
                "clickhouse",
                "duckdb",
                "snowflake",
                "bigquery",
                "databricks",
                "postgres",
                "postgresql",
                "spark",
            ):
                model_source_annotations.add(dialect_annotation)
        if (model.metadata or {}).get("ossie_schema_revision") in source_revisions:
            model_source_annotations.add("ossie_schema_revision")
        source_annotations = {"metadata"} if not set(model.metadata or {}) - model_source_annotations else set()
        check(
            model,
            {
                "name",
                "table",
                "sql",
                "description",
                "primary_key",
                "unique_keys",
                "dimensions",
                "metrics",
                "relationships",
            }
            | source_annotations,
            f"Model {model.name!r}",
        )
        for dimension in model.dimensions:
            # Imported identifiers are already bound to runtime names. Their
            # original spelling is archival provenance, not executable state.
            source_annotations = {"metadata"} if not set(dimension.metadata or {}) - field_annotations else set()
            check(
                dimension,
                {"name", "type", "sql", "logical_data_type", "declared_is_time", "description", "label", "public"}
                | source_annotations,
                f"Field {model.name}.{dimension.name}",
            )
        for relationship in model.relationships:
            check(
                relationship,
                {"name", "edge_id", "type", "foreign_key", "primary_key", "target_model", "sql", "active"},
                f"Relationship {model.name}.{relationship.name}",
            )
    for metric in [*graph.metrics.values(), *(metric for model in graph.models.values() for metric in model.metrics)]:
        # Lowering records dialect provenance alongside the selected SQL. As
        # with model source annotations, these do not add native semantics.
        metric_source_annotations = {
            "ossie_expression_dialect",
            "ossie_target_dialect",
            "ossie_source_name",
            "ossie_dataset_metric",
            "ossie_dataset_owner",
            "ossie_dataset_name",
        }
        declaration_index = (metric.metadata or {}).get("ossie_dataset_metric_index")
        if type(declaration_index) is int and declaration_index >= 0:
            metric_source_annotations.add("ossie_dataset_metric_index")
        source_annotations = (
            {"metadata"}
            if not set(metric.metadata or {}) - metric_source_annotations - presentation - portable_source
            else set()
        )
        check(
            metric,
            {
                "name",
                "type",
                "agg",
                "sql",
                "sql_is_complete",
                "numerator",
                "denominator",
                "filters",
                "fill_nulls_with",
                "logical_data_type",
                "description",
                "public",
            }
            | source_annotations,
            f"Metric {metric.name!r}",
        )
    for name in ("parameters", "table_calculations", "explores", "saved_queries", "metadata", "import_warnings"):
        if (
            name == "metadata"
            and graph.metadata == {"ossie_schema_revision": graph.metadata.get("ossie_schema_revision")}
            and graph.metadata.get("ossie_schema_revision") in source_revisions
        ):
            continue
        if getattr(graph, name):
            diagnostics.append(
                _error("ossie.synthesis.native_state_unrepresented", f"Graph {name} is not represented in Ossie core.")
            )
    return diagnostics


def _runtime_expression_diagnostics(graph: SemanticGraph, dialect: str) -> list[OssieDiagnostic]:
    """Keep native modifiers from masking otherwise invalid SQL declarations."""
    diagnostics: list[OssieDiagnostic] = []
    expressions: list[tuple[str, str]] = []
    for model in graph.models.values():
        for dimension in model.dimensions:
            if dimension.has_untranslated_dax:
                diagnostics.append(
                    _error(
                        "ossie.synthesis.expression_language_unsupported",
                        f"Field {model.name}.{dimension.name} contains untranslated DAX.",
                    )
                )
            expressions.append((f"{model.name}.{dimension.name}", dimension.sql_expr))
            if dimension.window:
                expressions.append((f"{model.name}.{dimension.name} window", dimension.window))
        expressions.extend((f"{model.name}.{segment.name}", segment.sql) for segment in model.segments)
    metrics = [*graph.metrics.values(), *(metric for model in graph.models.values() for metric in model.metrics)]
    for metric in metrics:
        if metric.has_untranslated_dax:
            diagnostics.append(
                _error(
                    "ossie.synthesis.expression_language_unsupported",
                    f"Metric {metric.name!r} contains untranslated DAX.",
                )
            )
        # A bare star is a valid COUNT argument, never a standalone scalar.
        if metric.sql and not (metric.agg == "count" and not metric.sql_is_complete and metric.sql.strip() == "*"):
            expressions.append((metric.name, metric.sql))
        expressions.extend((metric.name, item) for item in metric.filters or ())
    for name, expression in expressions:
        # Parameter templates need native request context. The extension keeps
        # them verbatim; it never renders them using the exporting user's data.
        if "{{" in expression or "{%" in expression:
            continue
        error = _scalar_expression_error(replace_outside_sql_protected(expression, "{model}", "runtime_model"), dialect)
        if error is not None:
            diagnostics.append(
                _error("ossie.synthesis.expression_invalid", f"Expression for {name!r} is invalid: {error}")
            )
    return diagnostics


def _presentation(metadata: dict | None) -> dict[str, object]:
    return {
        key: metadata[f"ossie_{key}"]
        for key in ("display_name", "extended_metadata")
        if metadata and f"ossie_{key}" in metadata
    }


def _dataset(
    model: Model, dialect: str, index: int, diagnostics: list[OssieDiagnostic], scope_pointer: str, *, draft: bool
) -> dict[str, object] | None:
    pointer = f"{scope_pointer}/datasets/{index}"
    if (
        model.extends
        or model.invariant_filters
        or model.default_time_dimension
        or model.schema_exposure
        or (model.security and (model.security.access is not True or model.security.row_filters))
    ):
        diagnostics.append(
            _error(
                "ossie.synthesis.model_semantics_unsupported",
                f"Model {model.name!r} requires sqlctx inheritance, row scope, time defaults, or security semantics.",
                pointer,
            )
        )
        return None
    if model.table and model.sql:
        diagnostics.append(
            _error(
                "ossie.synthesis.source_ambiguous",
                f"Model {model.name!r} has both table and SQL sources; choose one before Ossie synthesis.",
                f"{pointer}/source",
            )
        )
        return None
    source = model.sql or model.table
    if not source:
        diagnostics.append(
            _error(
                "ossie.synthesis.source_missing",
                f"Model {model.name!r} has no source; Ossie requires one and sqlctx will not invent it.",
                f"{pointer}/source",
            )
        )
        return None
    if model.has_untranslated_dax:
        diagnostics.append(
            _error(
                "ossie.synthesis.source_language_unsupported",
                f"Model {model.name!r} contains untranslated DAX and cannot be emitted as SQL.",
                f"{pointer}/source",
            )
        )
        return None

    dataset: dict[str, object] = {"name": model.name, "source": source}
    if model.primary_key is not None:
        dataset["primary_key"] = model.primary_key_columns
    if model.unique_keys is not None:
        dataset["unique_keys"] = model.unique_keys
    if model.description is not None:
        dataset["description"] = model.description

    fields: list[dict[str, object]] = []
    for field_index, dimension in enumerate(model.dimensions):
        field_pointer = f"{pointer}/fields/{field_index}"
        if not dimension.public:
            diagnostics.append(
                _error(
                    "ossie.synthesis.field_semantics_unsupported",
                    f"Field {model.name}.{dimension.name} is private; Ossie synthesis cannot preserve its access restriction.",
                    field_pointer,
                )
            )
            continue
        if dimension.has_untranslated_dax:
            diagnostics.append(
                _error(
                    "ossie.synthesis.expression_language_unsupported",
                    f"Field {model.name}.{dimension.name} contains untranslated DAX.",
                    f"{field_pointer}/expression",
                )
            )
            continue
        expression = _field_expression(dimension.sql_expr, dialect)
        try:
            source_sql = _portable_source(expression, dimension.metadata) if dialect == "OSSIE_SQL_2026" else None
            expression = source_sql or _portable_date_parts(expression, model.metadata, dialect)
        except ValueError as exc:
            diagnostics.append(_error("ossie.synthesis.expression_invalid", str(exc), f"{field_pointer}/expression"))
            continue
        expression_error = _scalar_expression_error(expression, dialect)
        if expression_error is not None:
            diagnostics.append(
                _error(
                    "ossie.synthesis.expression_invalid",
                    f"Field {model.name}.{dimension.name} is not one {dialect} SQL expression: {expression_error}",
                    f"{field_pointer}/expression",
                )
            )
            continue
        field: dict[str, object] = {
            "name": dimension.name,
            "expression": _expression(expression, dialect, draft=draft),
        }
        if draft:
            field.update(_presentation(dimension.metadata))
            if not (dimension.metadata or {}).get("ossie_measure_only") and "ossie_internal_expression" not in (
                dimension.metadata or {}
            ):
                field["dimension"] = {}
        if dimension.logical_data_type is not None:
            if dimension.logical_data_type not in _DATA_TYPES:
                diagnostics.append(
                    _error(
                        "ossie.synthesis.datatype_unsupported",
                        f"Field {model.name}.{dimension.name} has unsupported logical datatype {dimension.logical_data_type!r}.",
                        f"{field_pointer}/datatype",
                    )
                )
            else:
                field["datatype"] = dimension.logical_data_type
        if dimension.declared_is_time is not None:
            field["dimension"] = {"is_time": dimension.declared_is_time}
        elif dimension.type == "time" and dimension.logical_data_type not in {"Date", "Time", "DateTime", "DateTimeTz"}:
            # Preserve runtime time-role semantics when datatype omission would
            # otherwise make Ossie default this field to non-time.
            field["dimension"] = {"is_time": True}
        elif dimension.type != "time" and dimension.logical_data_type in {"Date", "Time", "DateTime", "DateTimeTz"}:
            # A native non-time role must override Ossie's temporal-type default.
            field["dimension"] = {"is_time": False}
        if dimension.description is not None:
            field["description"] = dimension.description
        if dimension.label is not None:
            field["label"] = dimension.label
        fields.append(field)
    if fields:
        dataset["fields"] = fields
    return dataset


def _relationships(
    models: dict[str, Model], diagnostics: list[OssieDiagnostic], scope_pointer: str, *, draft: bool
) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    used_names: set[str] = set()
    relationship_index = 0
    for from_model in models.values():
        for relationship in from_model.relationships:
            pointer = f"{scope_pointer}/relationships/{relationship_index}"
            relationship_index += 1
            if relationship.target_model is not None:
                diagnostics.append(
                    _error(
                        "ossie.synthesis.relationship_semantics_unsupported",
                        f"Relationship role {relationship.name!r} targets {relationship.target_model!r}; Ossie synthesis cannot preserve its distinct query instance.",
                        pointer,
                    )
                )
                continue
            if relationship.sql is not None or not relationship.active:
                diagnostics.append(
                    _error(
                        "ossie.synthesis.relationship_semantics_unsupported",
                        f"Relationship from {from_model.name!r} to {relationship.name!r} has custom SQL or is inactive; Ossie key equality cannot preserve that behavior.",
                        pointer,
                    )
                )
                continue
            if relationship.type not in _CARDINALITIES or (not draft and relationship.type != "many_to_one"):
                diagnostics.append(
                    _error(
                        "ossie.synthesis.relationship_cardinality_unsupported",
                        f"Relationship from {from_model.name!r} to {relationship.name!r} is {relationship.type!r}, unsupported by this Ossie profile.",
                        pointer,
                    )
                )
                continue
            edge_id = relationship.edge_id or (relationship.metadata or {}).get("osi_name")
            if not isinstance(edge_id, str) or not edge_id:
                diagnostics.append(
                    _error(
                        "ossie.synthesis.relationship_identity_missing",
                        f"Relationship from {from_model.name!r} to {relationship.name!r} has no declared edge identity.",
                        f"{pointer}/name",
                    )
                )
                continue
            if edge_id in used_names:
                diagnostics.append(
                    _error(
                        "ossie.synthesis.relationship_identity_duplicate",
                        f"Relationship identity {edge_id!r} is duplicated.",
                        f"{pointer}/name",
                    )
                )
                continue
            used_names.add(edge_id)
            target = models.get(relationship.name)
            from_columns = relationship.foreign_key_columns
            to_columns = relationship.primary_key_columns
            if relationship.type != "many_to_one":
                from_columns, to_columns = to_columns, from_columns
            if target is None or not from_columns or not to_columns or len(from_columns) != len(to_columns):
                diagnostics.append(
                    _error(
                        "ossie.synthesis.relationship_keys_unusable",
                        f"Relationship {edge_id!r} lacks a valid target or equal non-empty key lists; keys will not be invented.",
                        pointer,
                    )
                )
                continue
            for side, model, columns, many in (
                ("to", target, to_columns, "one_to_many"),
                ("from", from_model, from_columns, "many_to_one"),
            ):
                if relationship.type == many:
                    continue
                keys = [key for key in [model.primary_key_columns, *(model.unique_keys or ())] if key]
                bound = {normalize_identifier(column) for column in columns}
                # Current Ossie permits an explicit cardinality without a declared
                # key. When keys exist the one side must cover one of them.
                declared = [{normalize_identifier(column) for column in key} for key in keys]
                if draft and (not declared or any(key <= bound for key in declared)):
                    continue
                if bound not in declared:
                    diagnostics.append(
                        _error(
                            "ossie.synthesis.relationship_target_not_unique",
                            f"Relationship {edge_id!r} {side} columns are not declared primary or unique.",
                            f"{pointer}/{side}_columns",
                        )
                    )
                    break
            else:
                result.append(
                    {
                        "name": edge_id,
                        "from": from_model.name,
                        "to": relationship.name,
                        "from_columns": from_columns,
                        "to_columns": to_columns,
                        **({"cardinality": _CARDINALITIES[relationship.type]} if draft else {}),
                    }
                )
    return result


def _restore_local_sources(parsed: exp.Expression, model: Model, dialect: str, restored: set[tuple[str, str]]) -> None:
    """Restore physical references that lowering isolated from logical names."""
    for column in list(parsed.find_all(exp.Column)):
        dimension = model.get_dimension(column.name)
        if dimension is None:
            continue
        original = (dimension.metadata or {}).get("ossie_internal_expression")
        if not original or original != dimension.sql_expr:
            continue
        source = sqlglot.parse_one(original, read=_SQLGLOT_DIALECTS[dialect])
        if isinstance(source, exp.Column) and len(source.parts) == 1:
            source.set("table", exp.to_identifier("source"))
        elif not (isinstance(source, exp.Literal) and original == "1"):
            continue
        column.replace(source)
        restored.add((model.name, dimension.name))


def _metrics(
    graph: SemanticGraph,
    models: dict[str, Model],
    dialect: str,
    diagnostics: list[OssieDiagnostic],
    generated_fields: dict[str, dict[str, str]],
    fields_to_omit: dict[str, set[str]],
    latest: bool = False,
    draft: bool = False,
    dataset_metrics: dict[str, list[dict[str, object]]] | None = None,
) -> list[dict[str, object]]:
    candidates: list[tuple[Metric, str | None, bool]] = [
        (metric, graph.metric_owners.get(name), False) for name, metric in graph.metrics.items()
    ]
    candidates.extend((metric, model.name, True) for model in models.values() for metric in model.metrics)
    result: list[dict[str, object]] = []
    seen: dict[str, str] = {}
    restored: set[tuple[str, str]] = set()
    referenced: set[tuple[str, str]] = set()
    if dialect == "OSSIE_SQL_2026":
        datasets = {
            normalize_identifier((model.metadata or {}).get("ossie_source_name", model.name)): model
            for model in models.values()
        }
        measures = _portable_measures(graph)
    for metric, owner, model_local in candidates:
        unsupported = _unsupported_metric_options(metric)
        if unsupported or metric.has_untranslated_dax:
            diagnostics.append(
                _error(
                    "ossie.synthesis.metric_semantics_unsupported",
                    f"Metric {metric.name!r} has unsupported runtime semantics: "
                    + (", ".join(unsupported) if unsupported else "untranslated DAX")
                    + ".",
                )
            )
            continue
        expression = _metric_expression(metric)
        if expression is None:
            diagnostics.append(
                _error(
                    "ossie.synthesis.metric_unrepresentable",
                    f"Metric {metric.name!r} cannot be represented as one Ossie SQL expression.",
                )
            )
            continue
        retained = None
        if dialect == "OSSIE_SQL_2026":
            retained = _portable_metric_source(metric, models.get(owner), datasets, measures)
        if retained:
            expression = retained
        elif owner:
            expression = replace_outside_sql_protected(expression, "{model}", owner)
        if metric.fill_nulls_with is not None:
            value = exp.convert(metric.fill_nulls_with).sql(dialect=_SQLGLOT_DIALECTS[dialect])
            expression = f"COALESCE({expression}, {value})"
        expression_error = _scalar_expression_error(expression, dialect)
        if expression_error is not None:
            diagnostics.append(
                _error(
                    "ossie.synthesis.expression_invalid",
                    f"Metric {metric.name!r} is not one {dialect} SQL expression: {expression_error}",
                )
            )
            continue
        if latest and not retained:
            try:
                expression = _latest_metric_expression(metric, owner, model_local, graph, dialect, generated_fields)
            except ValueError as exc:
                diagnostics.append(_error("ossie.synthesis.metric_reference_invalid", str(exc)))
                continue
        elif not latest:
            expression = _qualify_metric_expression(
                expression, metric, owner, graph, dialect, generated_fields, model_local
            )
        if expression is None:
            diagnostics.append(
                _error(
                    "ossie.synthesis.metric_owner_unrepresentable",
                    f"Metric {metric.name!r} depends on rows of {owner!r} without a column reference; Ossie cannot preserve its dataset binding.",
                )
            )
            continue
        previous = seen.get(metric.name)
        if previous is not None:
            if previous != expression:
                diagnostics.append(
                    _error(
                        "ossie.synthesis.metric_name_collision",
                        f"Metric {metric.name!r} has multiple distinct runtime definitions.",
                    )
                )
            continue
        seen[metric.name] = expression
        metadata = metric.metadata or {}
        dataset_metric = latest and metadata.get("ossie_dataset_metric") is True
        if dataset_metric and retained:
            restored.update(
                (owner, field.name)
                for field in models[owner].dimensions
                if (field.metadata or {}).get("ossie_internal_expression") == field.sql_expr
            )
        elif dataset_metric:
            parsed = sqlglot.parse_one(expression, read=_SQLGLOT_DIALECTS[dialect])
            if owner not in models or any(column.table != owner for column in parsed.find_all(exp.Column)):
                diagnostics.append(
                    _error(
                        "ossie.synthesis.metric_reference_invalid",
                        f"Dataset metric {metric.name!r} references fields outside its owning dataset.",
                    )
                )
                continue
            for column in parsed.find_all(exp.Column):
                column.set("table", None)
            if draft:
                _restore_local_sources(parsed, models[owner], dialect, restored)
                referenced.update((owner, col.name) for col in parsed.find_all(exp.Column) if not col.table)
            expression = parsed.sql(dialect=_SQLGLOT_DIALECTS[dialect])
        elif draft:
            # A model metric may contain the inlined body of a dataset metric.
            # Its raw inputs must remain declared fields at model scope.
            parsed = sqlglot.parse_one(expression, read=_SQLGLOT_DIALECTS[dialect])
            referenced.update((col.table, col.name) for col in parsed.find_all(exp.Column))
        value: dict[str, object] = {
            "name": metadata.get("ossie_source_name", metric.name) if dataset_metric else metric.name,
            "expression": _expression(expression, dialect, draft=draft),
        }
        if draft:
            value.update(_presentation(metric.metadata))
        if metric.logical_data_type is not None:
            if metric.logical_data_type not in _DATA_TYPES:
                diagnostics.append(
                    _error(
                        "ossie.synthesis.datatype_unsupported",
                        f"Metric {metric.name!r} has unsupported logical datatype {metric.logical_data_type!r}.",
                    )
                )
            else:
                value["datatype"] = metric.logical_data_type
        if metric.description is not None:
            value["description"] = metric.description
        if dataset_metric and dataset_metrics is not None:
            dataset_metrics.setdefault(owner, []).append(value)
        else:
            result.append(value)
    if restored:
        for model_name, name in restored - referenced:
            fields_to_omit.setdefault(model_name, set()).add(name)
    return result


def synthesize_ossie_document(
    graph: SemanticGraph,
    *,
    scope_name: str,
    expression_dialect: str,
    schema_version: str = "0.2.0.dev0",
    schema_revision: str | None = None,
    serialization: OssieSerialization | str = OssieSerialization.YAML,
    consumer_profile: OssieConsumerProfile | str = OssieConsumerProfile.OSSIE_CORE,
    portable_only: bool = False,
) -> OssieSynthesisResult:
    """Synthesize one logical document without guessing scope or dialect."""

    if not isinstance(graph, SemanticGraph):
        raise TypeError("graph must be a SemanticGraph")
    if not isinstance(scope_name, str) or not scope_name.strip():
        raise ValueError("scope_name must be an explicit non-empty string")
    if not isinstance(expression_dialect, str):
        raise TypeError("expression_dialect must be a string")
    dialect = expression_dialect.strip().upper()
    draft = schema_version == "0.3.0.dev0"
    dialects = set(_SQLGLOT_DIALECTS) if draft else _SQL_DIALECTS
    if dialect not in dialects:
        supported = ", ".join(sorted(dialects))
        raise ValueError(f"expression_dialect must identify emitted SQL exactly; supported: {supported}")

    diagnostics: list[OssieDiagnostic] = []
    try:
        revision = schema_revision
        if revision is None and schema_version == "0.2.0.dev0":
            revision = LATEST_OSSIE_SCHEMA_COMMIT
        profile = resolve_ossie_profile(schema_version, consumer_profile, revision)
    except OssieProfileError as exc:
        return OssieSynthesisResult(
            document=None,
            diagnostics=(_error("ossie.synthesis.profile_unsupported", str(exc), "/version"),),
        )
    latest = profile.schema_revision in DATASET_METRIC_REVISIONS
    current_shape = latest or profile.schema_revision == CURRENT_OSSIE_SCHEMA_COMMIT
    scope_pointer = "" if current_shape else "/semantic_model/0"
    models = dict(graph.models)
    datasets = [
        dataset
        for index, model in enumerate(models.values())
        if (dataset := _dataset(model, dialect, index, diagnostics, scope_pointer, draft=draft)) is not None
    ]
    semantic_model: dict[str, object] = {"name": scope_name, "datasets": datasets}
    relationships = _relationships(models, diagnostics, scope_pointer, draft=draft)
    generated_fields: dict[str, dict[str, str]] = {}
    dataset_metrics: dict[str, list[dict[str, object]]] = {}
    fields_to_omit: dict[str, set[str]] = {}
    metrics = _metrics(
        graph,
        models,
        dialect,
        diagnostics,
        generated_fields,
        fields_to_omit,
        latest=latest,
        draft=draft,
        dataset_metrics=dataset_metrics,
    )
    for dataset in datasets:
        if omitted := fields_to_omit.get(dataset["name"]):
            fields = [field for field in dataset.pop("fields", []) if field["name"] not in omitted]
            if fields:
                dataset["fields"] = fields
        if dataset["name"] in dataset_metrics:
            dataset["metrics"] = dataset_metrics[dataset["name"]]
        for field_name, expression in generated_fields.get(dataset["name"], {}).items():
            dataset.setdefault("fields", []).append(
                {"name": field_name, "expression": _expression(expression, dialect, draft=draft)}
            )
    if relationships:
        semantic_model["relationships"] = relationships
    if metrics:
        semantic_model["metrics"] = metrics
    data = (
        {"version": schema_version, **semantic_model}
        if current_shape
        else {"version": schema_version, "semantic_model": [semantic_model]}
    )

    diagnostics.extend(_unrepresented_state_diagnostics(graph, draft=draft))
    extension_codes = {
        "ossie.synthesis.native_state_unrepresented",
        "ossie.synthesis.model_semantics_unsupported",
        "ossie.synthesis.field_semantics_unsupported",
        "ossie.synthesis.metric_semantics_unsupported",
        "ossie.synthesis.metric_unrepresentable",
        "ossie.synthesis.metric_owner_unrepresentable",
        "ossie.synthesis.metric_name_collision",
        "ossie.synthesis.relationship_semantics_unsupported",
        "ossie.synthesis.relationship_cardinality_unsupported",
        "ossie.synthesis.relationship_identity_missing",
    }
    if diagnostics and not portable_only and all(item.code in extension_codes for item in diagnostics):
        expression_diagnostics = _runtime_expression_diagnostics(graph, dialect)
        if expression_diagnostics:
            return OssieSynthesisResult(document=None, diagnostics=tuple(expression_diagnostics))
        # Core-only consumers must not see an unrestricted source or a metric
        # with silently simplified behavior. The authoritative graph lives in
        # the vendor extension; the required core dataset is an empty sentinel.
        semantic_model = {
            "name": scope_name,
            "description": "Requires the sqlctx runtime extension; core datasets contain no business data.",
            "datasets": [
                {
                    "name": "sqlctx_runtime_required",
                    "source": "SELECT NULL AS runtime_extension_required WHERE 1 = 0",
                }
            ],
        }
        if current_shape:
            # The extension fingerprints the exact containing core object.
            semantic_model = {"version": schema_version, **semantic_model}
        try:
            extension = encode_runtime_extension(graph, semantic_model, expression_dialect=dialect)
        except (TypeError, ValueError) as exc:
            diagnostics.append(_error("ossie.synthesis.runtime_extension_invalid", str(exc)))
        else:
            semantic_model["nonportable_extensions" if draft else "custom_extensions"] = [extension]
            data = (
                semantic_model
                if current_shape
                else {"version": schema_version, "vendors": ["SQLCTX"], "semantic_model": [semantic_model]}
            )
            diagnostics = [
                _warning(
                    "ossie.synthesis.runtime_extension_required",
                    "This document requires sqlctx runtime extension v1 to execute. "
                    "Other consumers see only an empty dataset; use portable_only=True to require Ossie core output.",
                )
            ]

    validation = validate_ossie_schema(data, profile=profile, consumer_profile=profile.consumer_profile)
    diagnostics.extend(validation.diagnostics)
    semantic_validation = validate_ossie_semantics(data, profile=profile)
    diagnostics.extend(semantic_validation.diagnostics)
    if any(diagnostic.severity is OssieDiagnosticSeverity.ERROR for diagnostic in diagnostics):
        return OssieSynthesisResult(document=None, diagnostics=tuple(diagnostics))

    document = OssieLogicalDocument(
        canonical_data=data, serialization=serialization, schema_revision=profile.schema_revision
    )
    return OssieSynthesisResult(document=document, diagnostics=tuple(diagnostics))


def require_synthesized_document(result: OssieSynthesisResult) -> OssieLogicalDocument:
    """Return a successful document or raise its structured refusal."""

    if result.document is None:
        raise OssieSynthesisError(result.diagnostics)
    return result.document
