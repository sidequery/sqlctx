"""Name resolution for the Ossie logical profiles with dataset-scoped metrics."""

from collections.abc import Mapping

import sqlglot
from sqlglot import exp

from sqlctx.interchange.ossie.expression_validation import scalar_sql_expression_error
from sqlctx.interchange.ossie.identifier import normalize_identifier
from sqlctx.interchange.ossie.profiles import OSSIE_CORE_0_3_0_DEV0

_DIALECTS = {
    "OSSIE_SQL_2026": "snowflake",
    "ANSI_SQL": None,
    "DUCKDB": "duckdb",
    "SPARK": "spark",
    "BIGQUERY": "bigquery",
    "DATABRICKS": "databricks",
    "SNOWFLAKE": "snowflake",
    "POSTGRES": "postgres",
    "REDSHIFT": "redshift",
    "TRINO": "trino",
    "CLICKHOUSE": "clickhouse",
}


def _items(value):
    return value if isinstance(value, (list, tuple)) else ()


def expression_variants(expression, *, include_nonportable=True):
    """Enumerate authored variants, optionally limiting inspection to declared SQL languages."""
    if not isinstance(expression, Mapping):
        return
    if isinstance(expression.get("sql"), str):
        yield "OSSIE_SQL_2026", expression["sql"]
    keys = ("dialects", "nonportable_dialects") if include_nonportable else ("dialects",)
    for key in keys:
        for variant in _items(expression.get(key)):
            if not isinstance(variant, Mapping):
                continue
            label, text = variant.get("dialect"), variant.get("expression")
            if label == "OSSIE_SQL_2026" and "sql" in expression:
                continue
            if isinstance(label, str) and isinstance(text, str):
                yield label.upper(), text


def identifier_key(identifier, dialect):
    # BigQuery/Databricks quoting is syntactic and does not opt a logical name
    # into ANSI delimited-identifier case sensitivity (the lowering contract).
    quoted = identifier.args.get("quoted") and dialect not in {"BIGQUERY", "DATABRICKS", "SPARK"}
    return identifier.name if quoted else normalize_identifier(identifier.name)


def is_measure_call(node):
    # SQLGlot before 30.19 parses AGG as an anonymous function.
    return (
        isinstance(node, exp.Func)
        and (node.name.upper() if isinstance(node, exp.Anonymous) else node.sql_name()) == "AGG"
    )


def measure_argument(call):
    """Return a qualified AGG operand only for an unmodified evaluation."""
    if isinstance(call, exp.Anonymous):
        argument = call.expressions[0] if len(call.expressions) == 1 else None
    else:
        argument = call.this
    parent = call.parent
    while isinstance(parent, exp.Paren):
        parent = parent.parent
    if (
        not isinstance(argument, exp.Column)
        or len(argument.parts) != 2
        or not isinstance(argument.this, exp.Identifier)
        or isinstance(parent, (exp.Dot, exp.Filter, exp.Window, exp.WithinGroup, exp.IgnoreNulls, exp.RespectNulls))
    ):
        return None
    return argument


def aggregate_atom(aggregate):
    """Include the predicate and ordering that belong to one aggregate."""
    atom = aggregate
    while isinstance(atom.parent, (exp.Filter, exp.WithinGroup)) and atom.parent.this is atom:
        atom = atom.parent
    return atom


def has_nested_aggregate(tree):
    # FILTER predicates and WITHIN GROUP orderings are siblings of their
    # aggregate in SQLGlot. A nested aggregate there is just as invalid.
    return any(
        aggregate_atom(aggregate).find_ancestor(exp.AggFunc, exp.Filter, exp.WithinGroup) is not None
        for aggregate in tree.find_all(exp.AggFunc)
    )


def is_dataset_measure(tree):
    """A dataset measure yields one aggregate result at the consuming grain."""
    if tree.find(exp.Window) or has_nested_aggregate(tree):
        return False
    aggregate_nodes = set()
    for aggregate in tree.find_all(exp.AggFunc):
        aggregate_nodes.update(id(node) for node in aggregate_atom(aggregate).walk())
    return bool(aggregate_nodes) and all(id(column) in aggregate_nodes for column in tree.find_all(exp.Column))


def field_expression_error(tree, dialect, local_qualifiers=()):
    """Check before the planners replace physical qualifiers with a source alias."""
    for column in tree.find_all(exp.Column):
        if (
            column.is_star
            or len(column.parts) > 2
            or (column.table and identifier_key(column.args["table"], dialect) not in {"SOURCE", *local_qualifiers})
        ):
            return "ossie.semantic.field.reference_invalid", "Field expressions must refer to columns of their source."
    for aggregate in tree.find_all(exp.AggFunc):
        # Only the function directly governed by OVER preserves rows. An
        # aggregate inside its arguments or ORDER BY still collapses them.
        atom = aggregate
        while (
            isinstance(atom.parent, (exp.Filter, exp.WithinGroup, exp.IgnoreNulls, exp.RespectNulls))
            and atom.parent.this is atom
        ):
            atom = atom.parent
        if not isinstance(atom.parent, exp.Window) or atom.parent.this is not atom:
            return "ossie.semantic.field.aggregate_invalid", "A field must not aggregate source rows."
    if any(is_measure_call(call) for call in tree.find_all(exp.Func)):
        return "ossie.semantic.expression.agg_reserved", "A field cannot evaluate a measure with AGG."
    return None


def validate_latest_scope(validator, model, pointer, scope):
    """Validate known SQL dialects; unknown dialects remain opaque source data."""
    datasets = {
        normalize_identifier(dataset["name"]): dataset
        for dataset in _items(model.get("datasets"))
        if isinstance(dataset, Mapping) and isinstance(dataset.get("name"), str)
    }
    fields = {
        name: {
            normalize_identifier(field["name"])
            for field in _items(dataset.get("fields"))
            if isinstance(field, Mapping) and isinstance(field.get("name"), str)
        }
        for name, dataset in datasets.items()
    }

    draft = validator.profile == OSSIE_CORE_0_3_0_DEV0
    dataset_metrics = {
        name: {
            normalize_identifier(metric["name"])
            for metric in _items(dataset.get("metrics"))
            if isinstance(metric, Mapping) and isinstance(metric.get("name"), str)
        }
        for name, dataset in datasets.items()
    }

    def emit(message, location, code="ossie.semantic.metric.reference_invalid"):
        validator.emit(code, message, location, scope=scope)

    def declared_variants(definition):
        # In 0.3 only `sql` declares a language for semantic validation.
        # Vendor payloads are structurally validated, then parsed and bound
        # by lowering only when selected for the requested source or target.
        return expression_variants(definition.get("expression"), include_nonportable=not draft)

    def check_portable_calls(definition, location, *, metric=False):
        if not isinstance(definition, Mapping):
            return
        for label, text in declared_variants(definition):
            if label != "OSSIE_SQL_2026":
                if label in _DIALECTS:
                    error = scalar_sql_expression_error(text, sqlglot_dialect=_DIALECTS[label], row_level=not metric)
                    if error:
                        emit(error, location, "ossie.semantic.expression.invalid_sql")
                continue
            from sqlctx.interchange.ossie.portable import parse_portable_expression

            try:
                tree = parse_portable_expression(text)
            except ValueError as exc:
                emit(str(exc), location, "ossie.semantic.expression.invalid_sql")
                continue
            if draft and not metric:
                if error := field_expression_error(tree, label):
                    emit(error[1], location, error[0])
            if not draft and any(is_measure_call(call) for call in tree.find_all(exp.Func)):
                emit(
                    "AGG is reserved for measure evaluation and cannot be called in this declaration.",
                    location,
                    "ossie.semantic.expression.agg_reserved",
                )

    def check_metric(metric, location, owner=None):
        check_portable_calls(metric, location, metric=True)
        if not isinstance(metric, Mapping):
            return
        for label, text in declared_variants(metric):
            if label not in _DIALECTS:
                continue
            try:
                if label == "OSSIE_SQL_2026":
                    from sqlctx.interchange.ossie.portable import parse_portable_expression

                    tree = parse_portable_expression(text)
                else:
                    tree = sqlglot.parse_one(text, read=_DIALECTS[label])
            except (sqlglot.errors.SqlglotError, ValueError):
                continue  # Expression structural/lowering validation owns syntax errors.
            if tree is None:
                continue
            if draft:
                for call in tree.find_all(exp.Func):
                    if is_measure_call(call) and measure_argument(call) is None:
                        emit("AGG requires a single qualified measure reference without modifiers.", location)
            for column in tree.find_all(exp.Column):
                if not isinstance(column.this, exp.Identifier):
                    continue
                field = identifier_key(column.this, label)
                table = column.args.get("table")
                table_key = identifier_key(table, label) if isinstance(table, exp.Identifier) else None
                if draft and is_measure_call(column.parent):
                    if owner is None:
                        if field not in dataset_metrics.get(table_key, ()):
                            emit(f"AGG requires a declared dataset metric, got {column.sql()!r}.", location)
                    elif table_key != "SOURCE" or "SOURCE" in fields[owner]:
                        emit("Dataset metric AGG requires an unambiguous source.measure.", location)
                    continue
                if owner is not None:
                    if len(column.parts) == 1 and field in fields[owner]:
                        continue
                    if len(column.parts) == 2 and table_key == "SOURCE" and "SOURCE" not in fields[owner]:
                        continue
                    emit(
                        f"Dataset metric references must name a declared local field or source.column; invalid reference {column.sql()!r}.",
                        location,
                    )
                elif len(column.parts) != 2 or table_key not in fields or field not in fields[table_key]:
                    emit(
                        f"Model metric references must name a declared dataset.field; metric references are not allowed: {column.sql()!r}.",
                        location,
                    )
            for filtered in tree.find_all(exp.Filter):
                if owner is not None:
                    continue
                argument_tables = {
                    identifier_key(c.args["table"], label)
                    for c in filtered.this.find_all(exp.Column)
                    if isinstance(c.args.get("table"), exp.Identifier)
                }
                predicate_tables = {
                    identifier_key(c.args["table"], label)
                    for c in filtered.expression.find_all(exp.Column)
                    if isinstance(c.args.get("table"), exp.Identifier)
                }
                if len(argument_tables | predicate_tables) > 1:
                    emit(
                        "FILTER predicate and aggregate arguments must refer to the same dataset.",
                        location,
                        "ossie.semantic.metric.filter_scope_invalid",
                    )

    for index, dataset in enumerate(_items(model.get("datasets"))):
        if not isinstance(dataset, Mapping) or not isinstance(dataset.get("name"), str):
            continue
        owner = normalize_identifier(dataset["name"])
        for field_index, field in enumerate(_items(dataset.get("fields"))):
            check_portable_calls(field, f"{pointer}/datasets/{index}/fields/{field_index}/expression")
        seen = set(fields[owner])
        for metric_index, metric in enumerate(_items(dataset.get("metrics"))):
            if not isinstance(metric, Mapping):
                continue
            location = f"{pointer}/datasets/{index}/metrics/{metric_index}"
            name = metric.get("name")
            if isinstance(name, str):
                validator.validate_identifier_length(name, location + "/name", scope=scope)
                normalized = normalize_identifier(name)
                if normalized in seen:
                    emit(
                        "Dataset fields and metrics share a namespace; this name is already declared.",
                        location + "/name",
                        "ossie.semantic.dataset.member_duplicate",
                    )
                seen.add(normalized)
            validator.validate_expression(
                metric.get("expression"), expression_pointer=location + "/expression", scope=scope
            )
            check_metric(metric, location + "/expression", owner)
    for index, metric in enumerate(_items(model.get("metrics"))):
        check_metric(metric, f"{pointer}/metrics/{index}/expression")
