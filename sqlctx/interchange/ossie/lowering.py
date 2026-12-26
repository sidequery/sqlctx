"""Loss-aware lowering from Apache Ossie documents into executable scopes."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

import sqlglot
from sqlglot import expressions as exp

from sqlctx.core.dimension import Dimension
from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.registry import reset_current_layer, set_current_layer
from sqlctx.core.relationship import Relationship
from sqlctx.core.semantic_catalog import CompiledSemanticScope, SemanticCatalog
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.interchange.ossie.diagnostics import (
    OssieDiagnostic,
    OssieDiagnosticSeverity,
    OssieSourceLocation,
    sort_diagnostics,
)
from sqlctx.interchange.ossie.documents import (
    OssieLogicalDocument,
    OssieMappingDocument,
    OssieOntologyDocument,
    logical_model_entries,
)
from sqlctx.interchange.ossie.expression_validation import scalar_sql_expression_error
from sqlctx.interchange.ossie.identifier import identifier_within_limit, is_quoted_identifier, normalize_identifier
from sqlctx.interchange.ossie.latest_semantics import (
    field_expression_error,
    identifier_key,
    is_dataset_measure,
    is_measure_call,
    measure_argument,
)
from sqlctx.interchange.ossie.parser import OssieParseResult
from sqlctx.interchange.ossie.profiles import DATASET_METRIC_REVISIONS, OSSIE_CORE_0_3_0_DEV0, OssieImportPolicy
from sqlctx.interchange.ossie.runtime_extension import decode_runtime_extension, resolve_runtime_graph
from sqlctx.interchange.ossie.semantic_validation import (
    SemanticValidationResult,
    validate_ossie_semantics,
)
from sqlctx.interchange.ossie.validation import SchemaValidationResult, validate_ossie_schema

JSONObject = Mapping[str, object]
_TEMPORAL_TYPES = frozenset({"Date", "Time", "DateTime", "DateTimeTz"})
_NUMERIC_TYPES = frozenset({"Integer", "Decimal", "Float"})
_DIALECT_LABELS = {
    "clickhouse": "CLICKHOUSE",
    "spark": "SPARK",
    "bigquery": "BIGQUERY",
    "databricks": "DATABRICKS",
    "snowflake": "SNOWFLAKE",
}
_SQLGLOT_DIALECTS = {
    "clickhouse": "clickhouse",
    "bigquery": "bigquery",
    "databricks": "databricks",
    "duckdb": "duckdb",
    "postgres": "postgres",
    "snowflake": "snowflake",
    "spark": "spark",
}
_LOWERING_IMPLEMENTATION = "sqlctx-ossie-lowering-v1"


@dataclass(frozen=True, slots=True)
class OssieLoweringResult:
    """A preserved source document plus any safely executable scope projections."""

    parse_result: OssieParseResult
    catalog: SemanticCatalog
    schema_validation: SchemaValidationResult | None
    semantic_validation: SemanticValidationResult | None
    lowering_diagnostics: tuple[OssieDiagnostic, ...]

    @property
    def document(self):
        return self.parse_result.document

    @property
    def diagnostics(self) -> tuple[OssieDiagnostic, ...]:
        schema = (
            self.schema_validation.diagnostics
            if self.schema_validation is not None and self.schema_validation is not self.parse_result.schema_validation
            else ()
        )
        semantic = self.semantic_validation.diagnostics if self.semantic_validation else ()
        return sort_diagnostics((*self.parse_result.diagnostics, *schema, *semantic, *self.lowering_diagnostics))

    @property
    def executable(self) -> bool:
        return len(self.catalog) > 0

    @property
    def valid(self) -> bool:
        return not any(diagnostic.severity is OssieDiagnosticSeverity.ERROR for diagnostic in self.diagnostics)


def _mapping(value: object) -> JSONObject | None:
    return value if isinstance(value, Mapping) else None


def _array(value: object) -> Sequence[object] | None:
    return value if isinstance(value, (list, tuple)) else None


def _name(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _source_location(result: OssieParseResult) -> OssieSourceLocation | None:
    source = result.document.source
    if source is None or source.identifier is None:
        return None
    return OssieSourceLocation(identifier=source.identifier)


def _diagnostic(
    result: OssieParseResult,
    *,
    code: str,
    message: str,
    pointer: str,
    scope: str | None = None,
) -> OssieDiagnostic:
    return OssieDiagnostic(
        severity=OssieDiagnosticSeverity.ERROR,
        code=code,
        message=message,
        json_pointer=pointer,
        source=_source_location(result),
        scope=scope,
        profile=result.profile,
    )


def _canonical_hash(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def _document_id(result: OssieParseResult) -> str:
    source = result.document.source
    if source and source.sha256:
        return f"sha256:{source.sha256}"
    return _canonical_hash(result.document.to_parsed_data())


def _normalize_dialect(value: str) -> str:
    name = value.strip().lower().replace("-", "_")
    return "postgres" if name == "postgresql" else name


def _expression_for_target(
    expression: object, target_dialect: str, source_dialect: str | None = None
) -> tuple[str, str] | None:
    expression_object = _mapping(expression)
    if not expression_object:
        return None
    draft_variants = "nonportable_dialects" in expression_object
    variants = _array(expression_object.get("nonportable_dialects" if draft_variants else "dialects"))
    portable_sql = expression_object.get("sql")
    if not variants and not isinstance(portable_sql, str):
        return None

    by_dialect: dict[str, str] = {}
    for value in variants or ():
        variant = _mapping(value)
        if variant is None:
            continue
        dialect = variant.get("dialect")
        text = variant.get("expression")
        if isinstance(dialect, str) and dialect and isinstance(text, str) and text.strip():
            by_dialect.setdefault(dialect.upper(), text)

    normalized = _normalize_dialect(target_dialect)
    if draft_variants:
        # Only sql is portable in the current draft. A vendor variant is
        # executable only when we understand that specific SQL dialect.
        if isinstance(portable_sql, str) and portable_sql.strip():
            return portable_sql, "OSSIE_SQL_2026"
        for candidate in (normalized, _normalize_dialect(source_dialect) if source_dialect else None):
            if candidate in _SQLGLOT_DIALECTS:
                label = _SQLGLOT_DIALECTS[candidate].upper()
                if label in by_dialect:
                    return by_dialect[label], label
        return (by_dialect["ANSI_SQL"], "ANSI_SQL") if "ANSI_SQL" in by_dialect else None
    if isinstance(portable_sql, str) and portable_sql.strip():
        by_dialect["OSSIE_SQL_2026"] = portable_sql
    target_label = _DIALECT_LABELS.get(normalized)
    if target_label and target_label in by_dialect:
        return by_dialect[target_label], target_label
    if "OSSIE_SQL_2026" in by_dialect:
        from sqlctx.interchange.ossie.portable import supports_ossie_sql_target

        # A supplied ANSI alternative remains usable on targets such as Spark
        # that have a SQL parser but no portable-expression lowering yet.
        if supports_ossie_sql_target(normalized) or "ANSI_SQL" not in by_dialect:
            return by_dialect["OSSIE_SQL_2026"], "OSSIE_SQL_2026"
    if "ANSI_SQL" in by_dialect:
        return by_dialect["ANSI_SQL"], "ANSI_SQL"
    return None


def _sql_expression_error(expression: str, target_dialect: str, *, row_level: bool = False) -> str | None:
    dialect = _SQLGLOT_DIALECTS.get(_normalize_dialect(target_dialect))
    if dialect is None:
        return f"target dialect {target_dialect!r} has no configured SQL parser"
    return scalar_sql_expression_error(expression, sqlglot_dialect=dialect, row_level=row_level)


def _lower_selected_sql(
    selected: tuple[str, str], target_dialect: str, *, row_level: bool = False, draft: bool = False
) -> tuple[str, str | None]:
    expression, dialect = selected
    if dialect == "OSSIE_SQL_2026":
        from sqlctx.interchange.ossie.portable import lower_ossie_sql

        try:
            expression = lower_ossie_sql(expression, target_dialect, draft=draft)
        except ValueError as exc:
            return expression, str(exc)
    elif dialect.lower() in _SQLGLOT_DIALECTS and dialect.lower() != _SQLGLOT_DIALECTS.get(
        _normalize_dialect(target_dialect)
    ):
        source = _SQLGLOT_DIALECTS[dialect.lower()]
        error = scalar_sql_expression_error(expression, sqlglot_dialect=source, row_level=row_level)
        if error:
            return expression, error
        try:
            expression = sqlglot.parse_one(expression, read=source).sql(
                dialect=_SQLGLOT_DIALECTS.get(_normalize_dialect(target_dialect)),
                unsupported_level=sqlglot.ErrorLevel.RAISE,
            )
        except sqlglot.errors.SqlglotError as exc:
            return expression, str(exc)
    return expression, _sql_expression_error(expression, target_dialect, row_level=row_level)


def _bare_field_name(name: str, dialect: str) -> bool:
    """A synthesized dataset metric must resolve its unqualified field as a column."""
    try:
        return exp.column(name).sql(dialect=dialect) == name and isinstance(
            sqlglot.parse_one(name, read=dialect), exp.Column
        )
    except sqlglot.errors.SqlglotError:
        return False


def _runtime_names(names: Sequence[str], *, field_dialect: str | None = None) -> dict[str, str]:
    """Decode quoted declarations without merging distinct source identities.

    Runtime planners also target engines with case-insensitive aliases. Keep
    ordinary names when possible; mangle unsafe or colliding quoted names with
    a stable FNV-1a suffix (also used by the native importer).
    """

    candidates = {name: normalize_identifier(name) if is_quoted_identifier(name) else name for name in names}
    counts = Counter(candidate.lower() for candidate in candidates.values())
    used = {candidate.lower() for candidate in candidates.values()}
    result = {}
    for name in sorted(names):
        candidate = candidates[name]
        safe = re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", candidate) is not None
        if safe and field_dialect:
            # Dataset metric export drops qualifiers. A decoded "true" would
            # then become a literal, and "source" would shadow source.column.
            safe = not (is_quoted_identifier(name) and candidate.upper() == "SOURCE") and all(
                _bare_field_name(candidate, dialect) for dialect in {"snowflake", field_dialect}
            )
        if safe and (not is_quoted_identifier(name) or counts[candidate.lower()] == 1):
            result[name] = candidate
            continue
        fingerprint = 0xCBF29CE484222325
        for byte in name.encode():
            fingerprint = ((fingerprint ^ byte) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
        base = f"__ossie_{fingerprint:016x}"
        candidate = base
        suffix = 1
        while candidate.lower() in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        used.add(candidate.lower())
        result[name] = candidate
    return result


def _dimension_declarations(model: Model) -> dict[str, str]:
    return {
        normalize_identifier((dimension.metadata or {}).get("ossie_source_name", dimension.name)): dimension.name
        for dimension in model.dimensions
        if "ossie_internal_expression" not in (dimension.metadata or {})
    }


def _bind_metric_expression(
    expression: str,
    *,
    models: Mapping[str, Model],
    metric_expressions: Mapping[str, tuple[str, str, str]],
    target_dialect: str,
    expression_dialect: str,
    active_metrics: tuple[str, ...],
    dataset_metrics: Mapping[tuple[str, str], str] | None = None,
) -> str:
    """Resolve logical fields and expand metric references before entering the native graph.

    Bind declared fields before native complete-SQL planning, which otherwise
    treats differently spelled references as physical columns. Physical column
    references remain available when no logical field matches the source name.
    """

    dialect = _SQLGLOT_DIALECTS[_normalize_dialect(target_dialect)]
    parsed = sqlglot.parse_one(expression, read=dialect)
    changed = False
    for column in list(parsed.find_all(exp.Column)):
        if dataset_metrics is not None and is_measure_call(column.parent):
            continue
        if len(column.parts) > 2 or not isinstance(column.this, exp.Identifier):
            raise ValueError(f"Unsupported logical field reference {column.sql(dialect=dialect)!r}")
        if dataset_metrics is not None and not column.table:
            raise ValueError("Model metric references must name a declared dataset.field")
        field_key = identifier_key(column.this, expression_dialect)
        if column.table:
            table = column.args.get("table")
            model = models.get(identifier_key(table, expression_dialect)) if isinstance(table, exp.Identifier) else None
            if model is None:
                raise ValueError(f"Unknown logical dataset in {column.sql(dialect=dialect)!r}")
            candidates = [
                (model, dimension)
                for dimension in model.dimensions
                if _dimension_declarations(model).get(field_key) == dimension.name
            ]
            if not candidates:
                if dataset_metrics is not None:
                    raise ValueError(f"Unknown logical field {column.sql(dialect=dialect)!r}")
                if column.table != model.name:
                    column.set("table", exp.to_identifier(model.name, quoted=model.name.startswith('"')))
                    changed = True
                continue
        elif field_key in metric_expressions:
            name, metric_sql, metric_dialect = metric_expressions[field_key]
            if field_key in active_metrics:
                raise ValueError(f"Cyclic metric reference involving {name!r}")
            bound = _bind_metric_expression(
                metric_sql,
                models=models,
                metric_expressions=metric_expressions,
                target_dialect=target_dialect,
                expression_dialect=metric_dialect,
                active_metrics=(*active_metrics, field_key),
            )
            replacement = exp.Paren(this=sqlglot.parse_one(bound, read=dialect))
            if column is parsed:
                parsed = replacement
            else:
                column.replace(replacement)
            changed = True
            continue
        else:
            candidates = [
                (model, dimension)
                for model in models.values()
                for dimension in model.dimensions
                if _dimension_declarations(model).get(field_key) == dimension.name
            ]
        if not candidates and len(models) == 1:
            model = next(iter(models.values()))
            column.set("table", exp.to_identifier(model.name, quoted=model.name.startswith('"')))
            changed = True
            continue
        if len(candidates) != 1:
            reason = "Ambiguous" if candidates else "Unknown"
            raise ValueError(f"{reason} logical field {column.sql(dialect=dialect)!r}")
        model, dimension = candidates[0]
        # Runtime identifiers are decoded or safely aliased; source identity is
        # retained separately and used for every lookup above.
        if column.table != model.name or column.name != dimension.name:
            column.set("table", exp.to_identifier(model.name, quoted=model.name.startswith('"')))
            column.set("this", exp.to_identifier(dimension.name, quoted=dimension.name.startswith('"')))
            changed = True
    if dataset_metrics is not None:
        for filtered in parsed.find_all(exp.Filter):
            argument_tables = {
                identifier_key(c.args["table"], expression_dialect)
                for c in filtered.this.find_all(exp.Column)
                if isinstance(c.args.get("table"), exp.Identifier)
            }
            predicate_tables = {
                identifier_key(c.args["table"], expression_dialect)
                for c in filtered.expression.find_all(exp.Column)
                if isinstance(c.args.get("table"), exp.Identifier)
            }
            if len(argument_tables | predicate_tables) > 1:
                raise ValueError("FILTER predicate and aggregate arguments must refer to the same dataset")
        # Inline only after field binding: local metric SQL already uses runtime
        # aliases, which can differ from the source's quoted identifiers.
        for call in list(parsed.find_all(exp.Func)):
            if not is_measure_call(call):
                continue
            argument = measure_argument(call)
            if argument is None:
                raise ValueError("AGG requires a single qualified measure reference without modifiers")
            binding = (
                identifier_key(argument.parts[0], expression_dialect),
                identifier_key(argument.this, expression_dialect),
            )
            if binding not in dataset_metrics:
                raise ValueError(f"AGG cannot resolve dataset metric {argument.sql()!r}")
            measure = sqlglot.parse_one(dataset_metrics[binding], read=dialect)
            if not is_dataset_measure(measure):
                raise ValueError(f"AGG requires a valid aggregate measure, got {argument.sql()!r}")
            replacement = exp.Paren(this=measure)
            if call is parsed:
                parsed = replacement
            else:
                call.replace(replacement)
            changed = True
    return parsed.sql(dialect=dialect) if changed else expression


def _bind_dataset_metric(
    expression: str,
    model: Model,
    target_dialect: str,
    expression_dialect: str,
    *,
    draft: bool = False,
    reserved_names: Collection[str] = (),
) -> str:
    """Resolve dataset fields separately from physical source columns and row anchors."""
    dialect = _SQLGLOT_DIALECTS[_normalize_dialect(target_dialect)]
    tree = sqlglot.parse_one(expression, read=dialect)
    if draft and any(is_measure_call(call) for call in tree.find_all(exp.Func)):
        raise ValueError("AGG(source.measure) requires a source measure relation with known row identity")
    declarations = _dimension_declarations(model)

    def private_field(sql: str, prefix: str) -> str:
        for dimension in model.dimensions:
            if (dimension.metadata or {}).get("ossie_internal_expression") == sql:
                return dimension.name
        used = {dimension.name.lower() for dimension in model.dimensions}
        used.update(normalize_identifier(name).lower() for name in reserved_names)
        index = 0
        name = prefix
        while name.lower() in used:
            index += 1
            name = f"{prefix}_{index}"
        model.dimensions.append(
            Dimension(name=name, type="categorical", sql=sql, metadata={"ossie_internal_expression": sql})
        )
        return name

    for column in list(tree.find_all(exp.Column)):
        if not isinstance(column.this, exp.Identifier) or len(column.parts) > 2:
            raise ValueError("Dataset metric references must be local fields or source.column")
        if column.table:
            table = column.args.get("table")
            if not isinstance(table, exp.Identifier) or identifier_key(table, expression_dialect) != "SOURCE":
                raise ValueError("Dataset metric cannot reference another dataset")
            if "SOURCE" in declarations:
                raise ValueError("source.column is ambiguous when the dataset declares a field named source")
            name = private_field(column.this.sql(dialect=dialect), "__ossie_source")
        else:
            name = declarations.get(identifier_key(column.this, expression_dialect))
            if name is None:
                raise ValueError(f"Unknown dataset field {column.name!r}; qualify physical columns with source")
        column.set("this", exp.to_identifier(name))
        column.set("table", exp.to_identifier(model.name))

    for aggregate in tree.find_all(exp.AggFunc):
        if list(aggregate.find_all(exp.Column)):
            continue
        row_name = private_field("1", "__ossie_row")
        row = exp.column(row_name, table=model.name)
        if isinstance(aggregate, exp.Count) and isinstance(aggregate.this, exp.Star):
            aggregate.set("this", row)
        elif aggregate.this is not None:
            # DISTINCT modifies aggregate arguments; it cannot appear as a
            # scalar CASE result. Anchor its arguments inside the modifier.
            distinct = isinstance(aggregate.this, exp.Distinct)
            arguments = aggregate.this.expressions if distinct else [aggregate.this]
            anchored = [
                exp.Case(
                    ifs=[
                        exp.If(
                            this=exp.Not(this=exp.Is(this=row.copy(), expression=exp.Null())),
                            true=argument.copy(),
                        )
                    ],
                    default=exp.Null(),
                )
                for argument in arguments
            ]
            if distinct:
                aggregate.this.set("expressions", anchored)
            else:
                aggregate.set("this", anchored[0])
    return tree.sql(dialect=dialect)


def _classify_source(
    source: str, source_dialect: str | None, target_dialect: str | None = None
) -> tuple[str, str, str | None] | None:
    source_name = _normalize_dialect(source_dialect) if source_dialect else None
    target = _normalize_dialect(target_dialect) if target_dialect else None
    dialects = [None if source_name == "ansi_sql" else source_name]
    if target and not source_name and "`" in source:
        # Try the original grammar first (backticks in literals need no
        # conversion). Honor BigQuery's dotted paths on backtick fallback.
        dialects.append(target if target in {"bigquery", "databricks", "spark", "clickhouse"} else "databricks")
    for dialect in dialects:
        try:
            try:
                statements = sqlglot.parse(source, read=dialect)
                if len(statements) != 1:
                    return None
                parsed = statements[0]
            except sqlglot.errors.ParseError:
                parsed = None
            if isinstance(parsed, (exp.Query, exp.Subquery)):
                if any(not select.expressions for select in parsed.find_all(exp.Select)):
                    return None
                kind = "query"
            else:
                parsed = sqlglot.parse_one(source, read=dialect, into=exp.Table)
                kind = "table"
            if not source_name and dialect and dialect != target:
                source = parsed.sql(dialect=_SQLGLOT_DIALECTS.get(target), unsupported_level=sqlglot.ErrorLevel.RAISE)
            qualifier = None
            if kind == "table" and isinstance(parsed.this, exp.Identifier):
                qualifier = identifier_key(parsed.this, (dialect or "").upper())
            return kind, source, qualifier
        except (sqlglot.errors.SqlglotError, ValueError):
            continue
    return None


def _runtime_dimension_type(logical_type: str | None, is_time: bool) -> str:
    if is_time:
        return "time"
    if logical_type == "Boolean":
        return "boolean"
    if logical_type in _NUMERIC_TYPES:
        return "numeric"
    return "categorical"


def _key_value(columns: Sequence[object] | None) -> str | list[str] | None:
    if not columns or not all(isinstance(column, str) and column for column in columns):
        return None
    values = list(columns)
    return values[0] if len(values) == 1 else values


def _canonical_name_lookup(names: Sequence[str]) -> dict[str, str]:
    """Map comparison keys to exact declarations, excluding ambiguous names."""

    counts = Counter(normalize_identifier(name) for name in names if identifier_within_limit(name))
    return {
        normalize_identifier(name): name
        for name in names
        if identifier_within_limit(name) and counts[normalize_identifier(name)] == 1
    }


def _canonical_columns(columns: Sequence[object] | None, declarations: Mapping[str, str]) -> list[str] | None:
    if not columns or not all(isinstance(column, str) and column for column in columns):
        return None
    resolved: list[str] = []
    seen: set[str] = set()
    for column in columns:
        if not identifier_within_limit(column):
            return None
        declaration = declarations.get(normalize_identifier(column))
        if declaration is None or declaration in seen:
            return None
        resolved.append(declaration)
        seen.add(declaration)
    return resolved


def _unique_named_items(values: Sequence[object] | None) -> list[tuple[int, JSONObject, str]]:
    entries: list[tuple[int, JSONObject, str]] = []
    names: list[str] = []
    for index, value in enumerate(values or ()):
        item = _mapping(value)
        item_name = _name(item.get("name")) if item else None
        if item is not None and item_name is not None:
            entries.append((index, item, item_name))
            names.append(item_name)
    counts = Counter(normalize_identifier(name) for name in names if identifier_within_limit(name))
    return [
        entry for entry in entries if identifier_within_limit(entry[2]) and counts[normalize_identifier(entry[2])] == 1
    ]


def _lower_scope(
    result: OssieParseResult,
    semantic_model: JSONObject,
    *,
    scope_id: str,
    scope_index: int,
    scope_pointer: str,
    document_id: str,
    target_dialect: str,
    diagnostics: list[OssieDiagnostic],
    document_diagnostics: tuple[OssieDiagnostic, ...],
    runtime_override: SemanticGraph | None = None,
) -> CompiledSemanticScope:
    graph = runtime_override if runtime_override is not None else SemanticGraph()
    if runtime_override is None and result.profile and result.profile.schema_revision:
        graph.metadata["ossie_schema_revision"] = result.profile.schema_revision
    source_dialect = result.options.source_dialect if result.options else None
    dataset_values = _array(semantic_model.get("datasets")) if runtime_override is None else ()
    dataset_names = _runtime_names([name for _, _, name in _unique_named_items(dataset_values)])
    lowered_models: dict[str, Model] = {}
    draft = result.profile == OSSIE_CORE_0_3_0_DEV0
    bound_dataset_metrics: dict[tuple[str, str], str] = {}

    def select_expression(definition: JSONObject):
        return _expression_for_target(definition.get("expression"), target_dialect, source_dialect if draft else None)

    def member_metadata(definition: JSONObject, selected: tuple[str, str], lowered_sql: str) -> dict:
        metadata = {
            f"ossie_{key}": definition[key] for key in ("display_name", "extended_metadata") if key in definition
        }
        if draft and selected[1] == "OSSIE_SQL_2026":
            # SQL lowering can erase distinctions (date parts, measure references)
            # that synthesis cannot recover from the target SQL alone.
            metadata.update(ossie_portable_sql=selected[0], ossie_lowered_sql=lowered_sql)
        return metadata

    def unsafe_latest_construct(pointer: str) -> bool:
        return bool(result.profile and result.profile.schema_revision in DATASET_METRIC_REVISIONS) and any(
            diagnostic.severity is OssieDiagnosticSeverity.ERROR
            and (diagnostic.json_pointer == pointer or diagnostic.json_pointer.startswith(pointer + "/"))
            for diagnostic in document_diagnostics
        )

    # Model/Metric construction has a legacy auto-registration hook. Lowering
    # must be isolated from any ambient user layer.
    registration_token = set_current_layer(None)
    try:
        for dataset_index, dataset, dataset_name in _unique_named_items(dataset_values):
            pointer = f"{scope_pointer}/datasets/{dataset_index}"
            source = dataset.get("source")
            if not isinstance(source, str) or not source.strip():
                diagnostics.append(
                    _diagnostic(
                        result,
                        code="ossie.lowering.source_unusable",
                        message=f"Dataset {dataset_name!r} has no executable source.",
                        pointer=f"{pointer}/source",
                        scope=scope_id,
                    )
                )
                continue
            classified_source = _classify_source(source, source_dialect, target_dialect if draft else None)
            if classified_source is None:
                diagnostics.append(
                    _diagnostic(
                        result,
                        code="ossie.lowering.source_ambiguous",
                        message=f"Dataset source for {dataset_name!r} is neither a table reference nor a SQL query.",
                        pointer=f"{pointer}/source",
                        scope=scope_id,
                    )
                )
                continue

            source_kind, source_text, source_qualifier = classified_source
            dimensions: list[Dimension] = []
            fields = _array(dataset.get("fields"))
            member_names = [name for _, _, name in _unique_named_items(fields)]
            if draft:
                # Fields and measures share the dataset's identifier namespace.
                member_names.extend(name for _, _, name in _unique_named_items(_array(dataset.get("metrics"))))
            field_names = _runtime_names(
                member_names, field_dialect=_SQLGLOT_DIALECTS.get(_normalize_dialect(target_dialect)) if draft else None
            )
            for field_index, field, field_name in _unique_named_items(fields):
                field_pointer = f"{pointer}/fields/{field_index}"
                if unsafe_latest_construct(field_pointer):
                    continue
                selected = select_expression(field)
                if selected is None:
                    diagnostics.append(
                        _diagnostic(
                            result,
                            code="ossie.lowering.expression_unavailable",
                            message=(
                                f"Field {dataset_name}.{field_name} has no expression for "
                                f"target dialect {target_dialect!r} or ANSI_SQL."
                            ),
                            pointer=f"{field_pointer}/expression",
                            scope=scope_id,
                        )
                    )
                    continue
                expression, expression_error = _lower_selected_sql(
                    selected, target_dialect, row_level=True, draft=draft
                )
                if draft and not expression_error and selected[1] != "OSSIE_SQL_2026":
                    tree = sqlglot.parse_one(expression, read=_SQLGLOT_DIALECTS[_normalize_dialect(target_dialect)])
                    qualifiers = (normalize_identifier(dataset_name), source_qualifier)
                    if error := field_expression_error(tree, selected[1], qualifiers):
                        expression_error = error[1]
                if expression_error is not None:
                    diagnostics.append(
                        _diagnostic(
                            result,
                            code="ossie.lowering.expression_invalid",
                            message=(
                                f"Field {dataset_name}.{field_name} is not one executable "
                                f"{target_dialect} SQL expression: {expression_error}"
                            ),
                            pointer=f"{field_pointer}/expression",
                            scope=scope_id,
                        )
                    )
                    continue
                logical_type = field.get("datatype") if isinstance(field.get("datatype"), str) else None
                dimension = _mapping(field.get("dimension"))
                declared_is_time = dimension.get("is_time") if dimension and "is_time" in dimension else None
                declared_is_time = declared_is_time if isinstance(declared_is_time, bool) else None
                effective_is_time = (
                    declared_is_time if declared_is_time is not None else logical_type in _TEMPORAL_TYPES
                )
                try:
                    runtime_dimension = Dimension(
                        name=field_names[field_name],
                        type=_runtime_dimension_type(logical_type, effective_is_time),
                        logical_data_type=logical_type,
                        declared_is_time=declared_is_time,
                        sql=expression,
                        description=field.get("description") if isinstance(field.get("description"), str) else None,
                        label=field.get("label") if isinstance(field.get("label"), str) else None,
                        metadata={
                            "ossie_source_name": field_name,
                            **member_metadata(field, selected, expression),
                            **({"ossie_measure_only": True} if draft and dimension is None else {}),
                        },
                    )
                except (TypeError, ValueError) as exc:
                    diagnostics.append(
                        _diagnostic(
                            result,
                            code="ossie.lowering.field_unexecutable",
                            message=f"Field {dataset_name}.{field_name} cannot be represented safely: {exc}",
                            pointer=field_pointer,
                            scope=scope_id,
                        )
                    )
                    continue
                dimensions.append(runtime_dimension)

            field_declarations = {
                normalize_identifier(dimension.metadata["ossie_source_name"]): dimension.name
                for dimension in dimensions
            }
            primary_columns = _canonical_columns(_array(dataset.get("primary_key")), field_declarations)
            primary_key = _key_value(primary_columns)
            unique_keys: list[list[str]] = []
            for value in _array(dataset.get("unique_keys")) or ():
                resolved_key = _canonical_columns(_array(value), field_declarations)
                if resolved_key is not None:
                    unique_keys.append(resolved_key)
            try:
                model = Model(
                    name=dataset_names[dataset_name],
                    table=source_text if source_kind == "table" else None,
                    sql=source_text if source_kind == "query" else None,
                    description=dataset.get("description") if isinstance(dataset.get("description"), str) else None,
                    primary_key=primary_key,
                    unique_keys=unique_keys or None,
                    dimensions=dimensions,
                    default_time_dimension=None,
                    metadata={
                        "ossie_scope_name": scope_id,
                        "ossie_target_dialect": _normalize_dialect(target_dialect),
                        **({"ossie_source_dialect": _normalize_dialect(source_dialect)} if source_dialect else {}),
                        **(
                            {"ossie_schema_revision": result.profile.schema_revision}
                            if result.profile and result.profile.schema_revision
                            else {}
                        ),
                        "ossie_source_kind": source_kind,
                        "ossie_pointer": pointer,
                        "ossie_source_name": dataset_name,
                    },
                )
            except (TypeError, ValueError) as exc:
                diagnostics.append(
                    _diagnostic(
                        result,
                        code="ossie.lowering.dataset_unexecutable",
                        message=f"Dataset {dataset_name!r} cannot be represented safely: {exc}",
                        pointer=pointer,
                        scope=scope_id,
                    )
                )
                continue
            graph.add_model(model)
            lowered_models[normalize_identifier(dataset_name)] = model

        if runtime_override is None:
            for dataset_index, dataset, dataset_name in _unique_named_items(dataset_values):
                model = lowered_models.get(normalize_identifier(dataset_name))
                if model is None:
                    continue
                local_metrics = _array(dataset.get("metrics"))
                local_names = _runtime_names([name for _, _, name in _unique_named_items(local_metrics)])
                for metric_index, metric, metric_name in _unique_named_items(local_metrics):
                    pointer = f"{scope_pointer}/datasets/{dataset_index}/metrics/{metric_index}"
                    if unsafe_latest_construct(pointer):
                        continue
                    selected = select_expression(metric)
                    try:
                        if selected is None:
                            raise ValueError("No expression is available for the requested target")
                        expression, error = _lower_selected_sql(selected, target_dialect, draft=draft)
                        if error:
                            raise ValueError(error)
                        expression = _bind_dataset_metric(
                            expression,
                            model,
                            target_dialect,
                            selected[1],
                            draft=draft,
                            reserved_names=local_names if draft else (),
                        )
                        runtime_name = f"{model.name}.{local_names[metric_name]}"
                        metric_object = Metric(
                            name=runtime_name,
                            sql=expression,
                            sql_is_complete=True,
                            metadata={
                                "ossie_expression_dialect": selected[1],
                                "ossie_target_dialect": _normalize_dialect(target_dialect),
                                "ossie_dataset_metric": True,
                                "ossie_dataset_metric_index": metric_index,
                                "ossie_dataset_owner": model.name,
                                "ossie_dataset_name": dataset_name,
                                "ossie_source_name": metric_name,
                                **member_metadata(metric, selected, expression),
                            },
                            logical_data_type=metric.get("datatype")
                            if isinstance(metric.get("datatype"), str)
                            else None,
                            description=metric.get("description")
                            if isinstance(metric.get("description"), str)
                            else None,
                        )
                        graph.add_metric(metric_object, model_name=model.name)
                        bound_dataset_metrics[normalize_identifier(dataset_name), normalize_identifier(metric_name)] = (
                            expression
                        )
                    except (TypeError, ValueError) as exc:
                        diagnostics.append(
                            _diagnostic(
                                result,
                                code="ossie.lowering.metric_unexecutable",
                                message=f"Dataset metric {dataset_name}.{metric_name} cannot be represented safely: {exc}",
                                pointer=pointer,
                                scope=scope_id,
                            )
                        )

        relationships = _array(semantic_model.get("relationships")) if runtime_override is None else ()
        for relationship_index, relationship, edge_id in _unique_named_items(relationships):
            pointer = f"{scope_pointer}/relationships/{relationship_index}"
            from_name = _name(relationship.get("from"))
            to_name = _name(relationship.get("to"))
            from_columns = _array(relationship.get("from_columns"))
            to_columns = _array(relationship.get("to_columns"))
            from_model = (
                lowered_models.get(normalize_identifier(from_name))
                if from_name and identifier_within_limit(from_name)
                else None
            )
            to_model = (
                lowered_models.get(normalize_identifier(to_name))
                if to_name and identifier_within_limit(to_name)
                else None
            )
            from_declarations = _dimension_declarations(from_model) if from_model else {}
            to_declarations = _dimension_declarations(to_model) if to_model else {}
            canonical_from_columns = _canonical_columns(from_columns, from_declarations)
            canonical_to_columns = _canonical_columns(to_columns, to_declarations)
            from_key = _key_value(canonical_from_columns)
            to_key = _key_value(canonical_to_columns)
            target_keys = (
                {frozenset(to_model.primary_key_columns)} if to_model and to_model.primary_key_columns else set()
            )
            if to_model:
                target_keys.update(frozenset(key) for key in to_model.unique_keys or ())
            cardinality = relationship.get("cardinality", "ManyToOne") if draft else "ManyToOne"
            safe = (
                cardinality in ("ManyToOne", "OneToMany", "OneToOne")
                and from_model is not None
                and to_model is not None
                and from_key is not None
                and to_key is not None
                and len(canonical_from_columns or ()) == len(canonical_to_columns or ())
                and (draft or frozenset(canonical_to_columns or ()) in target_keys)
                and all(from_model.get_dimension(column) is not None for column in canonical_from_columns or ())
                and all(to_model.get_dimension(column) is not None for column in canonical_to_columns or ())
            )
            if not safe:
                diagnostics.append(
                    _diagnostic(
                        result,
                        code="ossie.lowering.relationship_unsafe",
                        message=f"Relationship {edge_id!r} is preserved but excluded from executable topology.",
                        pointer=pointer,
                        scope=scope_id,
                    )
                )
                continue
            from_model.relationships.append(
                Relationship(
                    name=to_model.name,
                    edge_id=edge_id,
                    type={"ManyToOne": "many_to_one", "OneToMany": "one_to_many", "OneToOne": "one_to_one"}[
                        cardinality
                    ],
                    foreign_key=from_key if cardinality == "ManyToOne" else to_key,
                    primary_key=to_key if cardinality == "ManyToOne" else from_key,
                )
            )

        metrics = _array(semantic_model.get("metrics")) if runtime_override is None else ()
        metric_names = _runtime_names([name for _, _, name in _unique_named_items(metrics)])
        metric_expressions = {
            normalize_identifier(name): (name, lowered[0], selected[1])
            for _, metric, name in _unique_named_items(metrics)
            if (selected := select_expression(metric)) is not None
            if (lowered := _lower_selected_sql(selected, target_dialect, draft=draft))[1] is None
        }
        for metric_index, metric, metric_name in _unique_named_items(metrics):
            pointer = f"{scope_pointer}/metrics/{metric_index}"
            if unsafe_latest_construct(pointer):
                continue
            selected = select_expression(metric)
            if selected is None:
                diagnostics.append(
                    _diagnostic(
                        result,
                        code="ossie.lowering.expression_unavailable",
                        message=(
                            f"Metric {metric_name!r} has no expression for target dialect "
                            f"{target_dialect!r} or ANSI_SQL."
                        ),
                        pointer=f"{pointer}/expression",
                        scope=scope_id,
                    )
                )
                continue
            _, expression_dialect = selected
            expression, expression_error = _lower_selected_sql(selected, target_dialect, draft=draft)
            if expression_error is not None:
                diagnostics.append(
                    _diagnostic(
                        result,
                        code="ossie.lowering.expression_invalid",
                        message=(
                            f"Metric {metric_name!r} is not one executable {target_dialect} "
                            f"SQL expression: {expression_error}"
                        ),
                        pointer=f"{pointer}/expression",
                        scope=scope_id,
                    )
                )
                continue
            try:
                expression = _bind_metric_expression(
                    expression,
                    models=lowered_models,
                    metric_expressions=metric_expressions,
                    target_dialect=target_dialect,
                    expression_dialect=expression_dialect,
                    active_metrics=(normalize_identifier(metric_name),),
                    dataset_metrics=bound_dataset_metrics if draft else None,
                )
                metric_object = Metric(
                    name=metric_names[metric_name],
                    sql=expression,
                    # The selected target SQL must bypass Metric's implicit DuckDB extraction.
                    sql_is_complete=True,
                    metadata={
                        "ossie_expression_dialect": expression_dialect,
                        "ossie_target_dialect": _normalize_dialect(target_dialect),
                        **member_metadata(metric, selected, expression),
                        **({"ossie_source_name": metric_name} if metric_names[metric_name] != metric_name else {}),
                    },
                    logical_data_type=(metric.get("datatype") if isinstance(metric.get("datatype"), str) else None),
                    description=metric.get("description") if isinstance(metric.get("description"), str) else None,
                )
            except (TypeError, ValueError) as exc:
                diagnostics.append(
                    _diagnostic(
                        result,
                        code="ossie.lowering.metric_unexecutable",
                        message=f"Metric {metric_name!r} cannot be represented safely: {exc}",
                        pointer=pointer,
                        scope=scope_id,
                    )
                )
                continue
            graph.add_metric(metric_object)
    finally:
        reset_current_layer(registration_token)

    graph.build_adjacency()
    scope_data = semantic_model
    content_id = _canonical_hash(scope_data)
    compilation_id = _canonical_hash(
        {
            "implementation": _LOWERING_IMPLEMENTATION,
            "document_version": result.document.version,
            "consumer_profile": result.profile.identifier if result.profile else None,
            "schema_commit": result.schema_validation.schema_commit if result.schema_validation else None,
            "source_dialect": _normalize_dialect(source_dialect) if source_dialect else None,
            "target_dialect": _normalize_dialect(target_dialect),
            "lowering_policy": result.options.import_policy.value if result.options else "unknown",
        }
    )
    scope_diagnostics = sort_diagnostics(
        (
            *(diagnostic for diagnostic in document_diagnostics if diagnostic.scope in (None, scope_id)),
            *(diagnostic for diagnostic in diagnostics if diagnostic.scope == scope_id),
        )
    )
    scope_valid = not any(diagnostic.severity is OssieDiagnosticSeverity.ERROR for diagnostic in scope_diagnostics)
    return CompiledSemanticScope(
        scope_id=scope_id,
        document_id=document_id,
        content_id=content_id,
        compilation_id=compilation_id,
        runtime=graph,
        target_dialect=target_dialect,
        lowering_policy=result.options.import_policy.value if result.options else "unknown",
        valid=scope_valid,
        diagnostics=scope_diagnostics,
        provenance={
            "document_version": result.document.version,
            "semantic_model_index": scope_index,
            "source_identifier": result.document.source.identifier if result.document.source else None,
        },
    )


def lower_ossie_document(
    parse_result: OssieParseResult,
    *,
    target_dialect: str | None = None,
) -> OssieLoweringResult:
    """Validate and project each logical semantic model into an isolated scope."""

    if not isinstance(parse_result, OssieParseResult):
        raise TypeError("parse_result must be an OssieParseResult")

    document = parse_result.document
    schema_validation = parse_result.schema_validation
    if schema_validation is None and isinstance(
        document, (OssieLogicalDocument, OssieOntologyDocument, OssieMappingDocument)
    ):
        schema_validation = validate_ossie_schema(
            document.to_parsed_data(),
            profile=parse_result.profile,
            consumer_profile=parse_result.parse_options.consumer_profile,
        )

    semantic_validation = None
    if isinstance(document, (OssieLogicalDocument, OssieOntologyDocument, OssieMappingDocument)):
        semantic_validation = validate_ossie_semantics(document, profile=parse_result.profile)

    diagnostics: list[OssieDiagnostic] = []
    selected_target = target_dialect or (parse_result.options.target_dialect if parse_result.options else None)
    if selected_target is None and isinstance(document, OssieLogicalDocument):
        diagnostics.append(
            _diagnostic(
                parse_result,
                code="ossie.lowering.target_dialect_required",
                message="Executable lowering requires an explicit target dialect.",
                pointer="",
            )
        )

    all_pre_lowering = [*parse_result.diagnostics]
    if schema_validation and schema_validation is not parse_result.schema_validation:
        all_pre_lowering.extend(schema_validation.diagnostics)
    if semantic_validation:
        all_pre_lowering.extend(semantic_validation.diagnostics)
    strict = parse_result.options is None or parse_result.options.import_policy is OssieImportPolicy.STRICT
    has_errors = any(diagnostic.severity is OssieDiagnosticSeverity.ERROR for diagnostic in all_pre_lowering)
    if (
        selected_target is None
        or not isinstance(document, OssieLogicalDocument)
        or parse_result.options is None
        or (strict and has_errors)
    ):
        return OssieLoweringResult(
            parse_result=parse_result,
            catalog=SemanticCatalog(),
            schema_validation=schema_validation,
            semantic_validation=semantic_validation,
            lowering_diagnostics=tuple(diagnostics),
        )

    named_models = [
        (index, pointer, model, model_name)
        for index, (pointer, value) in enumerate(logical_model_entries(document.to_parsed_data()))
        if (model := _mapping(value)) is not None
        if (model_name := _name(model.get("name"))) is not None
    ]
    latest = bool(parse_result.profile and parse_result.profile.schema_revision in DATASET_METRIC_REVISIONS)
    extensions = "nonportable_extensions" if parse_result.profile == OSSIE_CORE_0_3_0_DEV0 else "custom_extensions"
    name_counts = Counter(
        normalize_identifier(name) for _, _, _, name in named_models if latest or identifier_within_limit(name)
    )
    document_id = _document_id(parse_result)
    scopes = []
    for index, scope_pointer, semantic_model, name in named_models:
        if not latest and not identifier_within_limit(name):
            continue
        scope_id = name if name_counts[normalize_identifier(name)] == 1 else f"{name}@{index}"
        try:
            runtime_override = decode_runtime_extension(semantic_model, target_dialect=selected_target)
            if runtime_override is not None:
                runtime_override = resolve_runtime_graph(runtime_override)
        except (ValueError, TypeError) as exc:
            diagnostics.append(
                _diagnostic(
                    parse_result,
                    code="ossie.lowering.runtime_extension_invalid",
                    message=f"sqlctx runtime extension cannot be restored safely: {exc}",
                    pointer=f"{scope_pointer}/{extensions}",
                    scope=scope_id,
                )
            )
            # Even permissive imports must never fall back to a potentially
            # unrestricted core projection after rejecting native policies.
            continue
        if runtime_override is not None:
            diagnostics.append(
                OssieDiagnostic(
                    severity=OssieDiagnosticSeverity.WARNING,
                    code="ossie.lowering.runtime_extension_restored",
                    message="Restored native sqlctx runtime semantics; other consumers require sqlctx extension support.",
                    json_pointer=f"{scope_pointer}/{extensions}",
                    scope=scope_id,
                    source=_source_location(parse_result),
                    profile=parse_result.profile,
                )
            )
        scopes.append(
            _lower_scope(
                parse_result,
                semantic_model,
                scope_id=scope_id,
                scope_index=index,
                scope_pointer=scope_pointer,
                document_id=document_id,
                target_dialect=selected_target,
                diagnostics=diagnostics,
                document_diagnostics=tuple(all_pre_lowering),
                runtime_override=runtime_override,
            )
        )

    if strict and any(diagnostic.severity is OssieDiagnosticSeverity.ERROR for diagnostic in diagnostics):
        scopes = []

    return OssieLoweringResult(
        parse_result=parse_result,
        catalog=SemanticCatalog(scopes),
        schema_validation=schema_validation,
        semantic_validation=semantic_validation,
        lowering_diagnostics=sort_diagnostics(diagnostics),
    )
