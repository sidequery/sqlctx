"""Shared fail-closed security gates for SQL-based transports."""

from __future__ import annotations

import re
from collections.abc import Collection
from typing import Any

from sqlctx.runtime import authoring_engine

# Pure scalar functions safe in table-free constant passthrough queries when
# security controls are active (no file/env/catalog/SQL-execution functions).
_SAFE_PASSTHROUGH_FUNCTIONS = frozenset(
    "ABS ACOS ASIN ATAN ATAN2 CEIL CEILING FLOOR ROUND SIGN SQRT CBRT POWER POW EXP LN LOG LOG2 LOG10 "
    "SIN COS TAN COT DEGREES RADIANS PI MOD GREATEST LEAST COALESCE NULLIF IF IIF CASE CAST TRY_CAST "
    "LOWER UPPER LENGTH CHAR_LENGTH CHARACTER_LENGTH CONCAT CONCAT_WS SUBSTRING SUBSTR LEFT RIGHT "
    "TRIM LTRIM RTRIM REPLACE REPEAT REVERSE LPAD RPAD SPLIT SPLIT_PART STARTS_WITH ENDS_WITH "
    "CONTAINS POSITION STR_POSITION REGEXP_LIKE REGEXP_REPLACE REGEXP_EXTRACT REGEXP_SPLIT "
    "DATE TIME TIMESTAMP DATE_TRUNC TIMESTAMP_TRUNC DATETIME_TRUNC TIME_TRUNC DATE_ADD DATE_SUB "
    "DATE_DIFF DATEDIFF TIMESTAMP_ADD TIMESTAMP_SUB TIMESTAMP_DIFF EXTRACT YEAR MONTH DAY "
    "DAY_OF_MONTH DAY_OF_WEEK DAY_OF_YEAR WEEK WEEK_OF_YEAR QUARTER HOUR MINUTE SECOND "
    "CURRENT_DATE CURRENT_TIME CURRENT_TIMESTAMP CURRENT_DATETIME TIME_TO_STR STR_TO_TIME "
    "TS_OR_DS_TO_DATE TS_OR_DS_TO_TIMESTAMP TS_OR_DS_TO_DATE_STR TIME_TO_UNIX UNIX_TO_TIME "
    "DATE_TO_DATE_STR LAST_DAY DATE_FROM_PARTS TIMESTAMP_FROM_PARTS INTERVAL "
    "ARRAY ARRAY_SIZE ARRAY_LENGTH ARRAY_CONTAINS ARRAY_SLICE ARRAY_TO_STRING "
    "JSON_EXTRACT JSON_EXTRACT_SCALAR JSONB_EXTRACT JSONB_EXTRACT_SCALAR JSON_TYPE "
    "STRUCT MAP ISNULL IFNULL NVL".split()
)

_FALLBACK_FORBIDDEN_KEYWORDS_RE = re.compile(
    r"\b(?:FROM|JOIN|WITH|VALUES|INTO|TABLE|CALL|PRAGMA|SHOW|DESCRIBE|DESC|EXPLAIN|FOR\s+UPDATE|FOR\s+SHARE|"
    r"INSERT|UPDATE|DELETE|MERGE|COPY|CREATE|DROP|ALTER|TRUNCATE|ATTACH|DETACH|LOAD|INSTALL|SET)\b",
    re.IGNORECASE,
)
_FALLBACK_FUNC_CALL_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_.]*)\s*\(")
_FALLBACK_STRIP_LITERALS_AND_COMMENTS_RE = re.compile(
    r"--[^\n]*|/\*.*?\*/|'(?:''|\\.|[^'])*'|\"(?:\"\"|[^\"])*\"",
    re.DOTALL,
)


def has_declared_security(layer: Any) -> bool:
    """Return whether any model declares an access or row-level policy."""
    return any(getattr(model, "security", None) is not None for model in layer.graph.models.values())


def has_enforced_column_restrictions(layer: Any) -> bool:
    """Return whether semantic column visibility is being enforced.

    The enforcement flag itself is the security boundary. Even when every
    declared semantic field is public, physical source columns that are absent
    from the model must not become discoverable or queryable through another
    transport.
    """
    return bool(getattr(layer, "enforce_visibility", False))


def has_invariant_filters(layer: Any) -> bool:
    """Return whether any model requires unconditional row scoping."""
    return any(bool(getattr(model, "invariant_filters", [])) for model in layer.graph.models.values())


def has_schema_exposure_controls(layer: Any) -> bool:
    """Return whether any model declares physical schema-exposure controls."""
    return any(getattr(model, "schema_exposure", None) is not None for model in layer.graph.models.values())


def controls_are_active(layer: Any) -> bool:
    from sqlctx.core.required_filters import has_required_filters

    return (
        has_declared_security(layer)
        or has_enforced_column_restrictions(layer)
        or has_invariant_filters(layer)
        or has_required_filters(layer.graph)
        or has_schema_exposure_controls(layer)
    )


def _is_safe_constant_passthrough_fallback(sql: str) -> bool:
    """Fail-closed constant-SELECT check used only when SQLGlot is unavailable."""
    stripped = _FALLBACK_STRIP_LITERALS_AND_COMMENTS_RE.sub(" ", sql).strip().rstrip(";").strip()
    if not stripped or ";" in stripped:
        return False
    if not re.match(r"^(?:\(\s*)*SELECT\b", stripped, re.IGNORECASE):
        return False
    if _FALLBACK_FORBIDDEN_KEYWORDS_RE.search(stripped):
        return False
    for match in _FALLBACK_FUNC_CALL_RE.finditer(stripped):
        fn_name = match.group(1)
        if "." in fn_name:
            return False
        if fn_name.upper() not in _SAFE_PASSTHROUGH_FUNCTIONS:
            return False
    return True


def is_safe_constant_passthrough_sql(sql: str, dialect: str) -> bool:
    """Return whether SQL is strictly a table-free constant/pure-scalar SELECT.

    Under active security controls, plain SQL passthrough must not permit
    table-free calls to dangerous scalar functions (e.g. ``getenv``,
    ``pg_read_file``, ``readfile``, ``query_to_xml``), ``VALUES`` clauses,
    CTEs, or nested subqueries.
    """
    try:
        import sqlglot
        from sqlglot import exp
        from sqlglot.errors import SqlglotError
    except ImportError:
        return _is_safe_constant_passthrough_fallback(sql)

    try:
        statements = [stmt for stmt in sqlglot.parse(sql, read=dialect) if stmt is not None]
    except SqlglotError:
        return False
    if len(statements) != 1:
        return False

    root = statements[0]
    while isinstance(root, exp.Subquery) and not root.args.get("alias"):
        root = root.this
    if not isinstance(root, (exp.Select, exp.SetOperation)):
        return False

    # Collect direct SELECT / SetOperation branches of a top-level set operation.
    allowed_queries: set[int] = set()
    stack: list[exp.Expression] = [root]
    while stack:
        current = stack.pop()
        if isinstance(current, exp.Subquery) and not current.args.get("alias"):
            current = current.this
        if isinstance(current, exp.Select):
            allowed_queries.add(id(current))
        elif isinstance(current, exp.SetOperation):
            allowed_queries.add(id(current))
            if current.this is not None:
                stack.append(current.this)
            if current.expression is not None:
                stack.append(current.expression)
        else:
            return False

    disallowed_nodes: tuple[type[exp.Expression], ...] = tuple(
        node_type
        for node_type in (
            exp.Table,
            exp.From,
            exp.Join,
            exp.With,
            exp.CTE,
            exp.Values,
            exp.DML,
            exp.DDL,
            exp.Into,
            exp.Command,
            exp.Column,
            exp.Star,
            getattr(exp, "Lock", None),
            getattr(exp, "Lateral", None),
            getattr(exp, "Pivot", None),
            getattr(exp, "TableFromRows", None),
        )
        if node_type is not None
    )

    for node in root.walk():
        if isinstance(node, disallowed_nodes):
            return False
        if isinstance(node, exp.Subquery):
            # Only allow bare parenthesized top-level set-operation branches.
            if node.args.get("alias") or id(node.this) not in allowed_queries:
                return False
            continue
        if isinstance(node, (exp.Select, exp.SetOperation)) and id(node) not in allowed_queries:
            return False
        if isinstance(node, exp.Dot) and isinstance(node.expression, exp.Func):
            return False
        if isinstance(node, exp.Func) and not isinstance(node, (exp.And, exp.Or, exp.Xor)):
            name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
            if name.upper() not in _SAFE_PASSTHROUGH_FUNCTIONS:
                return False
    return True


def _reads_from_source(sql: str, dialect: str) -> bool:
    """Conservatively detect source reads in SQL that the semantic rewriter passed through."""
    import sqlglot
    from sqlglot import exp

    try:
        parsed = sqlglot.parse_one(sql, dialect=dialect)
    except Exception:
        # Under active controls, an unparseable passthrough can never be proven safe.
        return True
    source_nodes = tuple(
        node_type
        for node_type in (
            exp.Table,
            exp.From,
            exp.Join,
            exp.Values,
            exp.With,
            exp.CTE,
            getattr(exp, "TableFromRows", None),
        )
        if node_type is not None
    )
    return any(isinstance(node, source_nodes) for node in parsed.walk())


def is_semantic_source(
    name: str, schema: str | None, catalog: str | None, *, models: Collection[str], transport: str
) -> bool:
    """Match a declared model or the unqualified virtual metrics relation."""
    name = name.lower()
    if catalog:
        return False
    if not schema:
        return name == "metrics" or name in models
    if transport != "PostgreSQL" or name == "metrics" or name not in models:
        return False
    # Wire clients qualify discovered models with the advertised schema or
    # DuckDB's default schema. Both planners bind these to the semantic model.
    from sqlctx.server.pg_catalog import SEMANTIC_SCHEMA

    return schema.lower() in {"main", SEMANTIC_SCHEMA}


def _unrecognized_sources(sql: str, layer: Any, *, transport: str) -> list[str]:
    """Return source tables or table functions that are neither semantic models nor local CTEs."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.optimizer.scope import traverse_scope

    try:
        parsed = sqlglot.parse_one(sql, dialect=layer.dialect)
        scopes = traverse_scope(parsed)
    except Exception:
        return ["<unparseable SQL>"]

    semantic_sources = {name.lower() for name in layer.graph.models}
    unrecognized: set[str] = set()

    # Reject any non-(Table, Subquery) FROM/JOIN sources (e.g. DuckDB read_csv,
    # read_parquet, glob, string-literal replacement scans) and Values sources.
    for clause in parsed.find_all((exp.From, exp.Join)):
        target = clause.this
        if target is None:
            continue
        if not isinstance(target, (exp.Table, exp.Subquery)):
            unrecognized.add(target.sql(dialect=layer.dialect))
        elif isinstance(target, exp.Table) and not isinstance(target.this, exp.Identifier):
            unrecognized.add(target.sql(dialect=layer.dialect))

    try:
        for scope in scopes:
            for _name, (_node, source) in scope.selected_sources.items():
                # In-scope CTEs and derived tables resolve to another Scope.
                # A Table source is a real database read in this exact scope.
                if isinstance(source, exp.Table):
                    if not isinstance(source.this, exp.Identifier) or not is_semantic_source(
                        source.name, source.db, source.catalog, models=semantic_sources, transport=transport
                    ):
                        unrecognized.add(source.sql(dialect=layer.dialect))
    except Exception:
        return ["<unparseable SQL>"]
    return sorted(unrecognized)


def _has_unsafe_subquery(sql: str, dialect: str) -> bool:
    """Return whether an expression embeds a SELECT the rewriter cannot secure."""
    import sqlglot
    from sqlglot import exp

    try:
        parsed = sqlglot.parse_one(sql, dialect=dialect)
    except Exception:
        return True

    for select in parsed.find_all(exp.Select):
        query: exp.Expression = select
        while isinstance(query.parent, exp.SetOperation):
            query = query.parent

        parent = query.parent
        if parent is None or isinstance(parent, exp.CTE):
            continue
        if isinstance(parent, exp.Subquery):
            container = parent.parent
            if isinstance(container, exp.SetOperation):
                continue
            if isinstance(container, (exp.From, exp.Join)) and container.this is parent:
                continue
        return True
    return False


def _validate_query_statement(sql: str, dialect: str, transport: str) -> None:
    """Require one supported read query before applying semantic source checks.

    Backend statements such as TABLE, SHOW and PRAGMA need not contain Table
    nodes in SQLGlot. An empty source list therefore does not prove they are
    source-free. Only query forms handled by the semantic planner qualify.
    """
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import SqlglotError

    from sqlctx.core.semantic_layer import SecurityError

    try:
        statements = [statement for statement in sqlglot.parse(sql, dialect=dialect) if statement is not None]
    except SqlglotError as exc:
        raise SecurityError(
            f"{transport} requires a supported SELECT query while security controls are active."
        ) from exc
    if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.SetOperation)):
        raise SecurityError(f"{transport} requires a single SELECT query while security controls are active.")
    forbidden = tuple(
        node_type
        for node_type in (exp.DML, exp.DDL, exp.Into, exp.Command, getattr(exp, "Lock", None))
        if node_type is not None
    )
    if any(isinstance(node, forbidden) for node in statements[0].walk()):
        raise SecurityError(f"{transport} refused a non-read query while security controls are active.")


def _has_unrewritten_sources(rewritten_sql: str, layer: Any, *, chosen_plan: str, generated_sql: list[str]) -> bool:
    """Verify post-rewrite that zero unrewritten source/model table references remain.

    Population and join-key plans can place physical reads directly in
    generated SELECTs. Other physical table reads may only appear inside a
    generated ``<model>_cte`` (or authorized rollup table when no security policy
    is declared). Any raw ``exp.Table`` left in an outer ``SELECT``, outer
    ``JOIN``, ``UNION`` branch, or unrewritten user CTE indicates a partial
    rewrite bypass.
    """
    if chosen_plan == "direct_semantic":
        return False

    import sqlglot
    from sqlglot import exp
    from sqlglot.optimizer.scope import traverse_scope

    try:
        parsed = sqlglot.parse_one(rewritten_sql, dialect=layer.dialect)
        scopes = traverse_scope(parsed)
    except Exception:
        return True

    generated_selects = None

    def was_generated(select: exp.Expression | None) -> bool:
        # Only parse compiler output when we encounter an otherwise unaccounted
        # source. Match the complete SELECT including joins and predicates.
        nonlocal generated_selects
        if generated_selects is None:
            try:
                generated_selects = {
                    scope
                    for sql in generated_sql
                    for scope in sqlglot.parse_one(sql, dialect=layer.dialect).find_all(exp.Select)
                }
            except sqlglot.errors.SqlglotError:
                return False
        return select in generated_selects

    graph = layer.graph
    if getattr(graph, "_adjacency_dirty", False):
        graph.build_adjacency()

    # Map each generated model CTE alias -> allowed physical table names for that model.
    cte_allowed_tables: dict[str, set[str] | None] = {}

    def allowed_tables_for_model(model: Any) -> set[str] | None:
        # Derived-SQL models or models with subquery row/invariant filters may
        # read tables declared in their trusted SQL definitions.
        if getattr(model, "sql", None):
            return None
        allowed: set[str] = set()
        table_name = getattr(model, "table", None)
        if isinstance(table_name, str) and table_name:
            allowed.add(table_name.lower())
            allowed.add(table_name.rsplit(".", 1)[-1].strip('"`[]').lower())
        policy = getattr(model, "security", None)
        if policy is not None and any("select" in rf.lower() for rf in policy.row_filters):
            return None
        if any("select" in inv.lower() for inv in getattr(model, "invariant_filters", [])):
            return None
        return allowed

    for model_name, model in graph.models.items():
        cte_allowed_tables[f"{model_name.lower()}_cte"] = allowed_tables_for_model(model)
    for role_name, canonical_name in getattr(graph, "_role_models", {}).items():
        if canonical_name in graph.models:
            cte_allowed_tables[f"{role_name.lower()}_cte"] = allowed_tables_for_model(graph.models[canonical_name])

    rollup_tables: set[str] = set()
    if not has_declared_security(layer) and hasattr(layer, "_rollup_tables"):
        rollup_tables = {t.lower() for t in layer._rollup_tables()}

    def enclosing_model_cte(node: exp.Expression) -> str | None:
        current = node.parent
        while current is not None:
            if isinstance(current, exp.CTE):
                alias = current.alias.lower()
                if alias in cte_allowed_tables:
                    return alias
            current = current.parent
        return None

    for clause in parsed.find_all((exp.From, exp.Join)):
        target = clause.this
        if target is None:
            continue
        if not isinstance(target, (exp.Table, exp.Subquery)):
            if enclosing_model_cte(clause) is None and not was_generated(clause.find_ancestor(exp.Select)):
                return True

    for scope in scopes:
        cte_alias = enclosing_model_cte(scope.expression)
        for _name, (_node, source) in scope.selected_sources.items():
            if not isinstance(source, exp.Table):
                continue
            source_full = source.sql(dialect=layer.dialect).lower()
            source_name = source.name.lower()
            if cte_alias is None:
                if source_name in rollup_tables or source_full in rollup_tables or was_generated(scope.expression):
                    continue
                return True
            allowed = cte_allowed_tables[cte_alias]
            if allowed is not None and source_name not in allowed and source_full not in allowed:
                return True
    return False


def rewrite_transport_sql(
    layer: Any,
    query: str,
    *,
    user_attributes: dict | None,
    transport: str,
    strict: bool = True,
    use_preaggregations: bool | None = None,
    freeze_current_time: bool = True,
) -> str:
    """Rewrite SQL with row/access/column controls and reject unsafe passthrough.

    When controls are active, SQL that reads a source must be recognized and
    regenerated as semantic SQL. A query that the rewriter leaves untouched is
    denied before execution because its policies cannot be proven to apply.
    Projection-only queries such as ``SELECT 1`` remain safe and available.

    ``freeze_current_time`` applies the layer's current-time freezing (see
    ``SemanticLayer.freeze_current_time``); callers that cache the rewrite pass
    False and freeze each use of the cached SQL themselves.
    """
    rewritten = _plan_transport_sql(
        layer,
        query,
        user_attributes=user_attributes,
        transport=transport,
        strict=strict,
        use_preaggregations=use_preaggregations,
        explain=False,
    )
    freeze = getattr(layer, "_freeze_current_time_sql", None)
    return freeze(rewritten) if freeze_current_time and freeze is not None else rewritten


def explain_transport_sql(layer: Any, query: str, *, strict: bool = True):
    """Explain using the same compiler selection and gates as layer.sql()."""
    return _plan_transport_sql(
        layer,
        query,
        user_attributes=None,
        transport="SemanticLayer.explain_sql()",
        strict=strict,
        use_preaggregations=None,
        explain=True,
    )


def _plan_transport_sql(
    layer: Any,
    query: str,
    *,
    user_attributes: dict | None,
    transport: str,
    strict: bool,
    use_preaggregations: bool | None,
    explain: bool,
):
    explicit_engine = getattr(layer, "_explicit_engine", False)
    fallback_reason = getattr(layer, "_rust_unavailable_reason", None) if explicit_engine else None
    if getattr(layer, "_native_active", False):
        from sqlctx.semantic_handoff import RustBackendUnavailableError, UnsupportedSemanticFeaturesError
        from sqlctx.sql.native_rewrite import (
            YardstickBindingError,
            explain_native_sql,
            python_only_yardstick_capabilities,
            reads_measure_through_relation,
        )

        may_fall_back = not layer._rust_no_fallback and not controls_are_active(layer)
        try:
            if may_fall_back and (missing := python_only_yardstick_capabilities(layer, query)):
                raise UnsupportedSemanticFeaturesError(missing)
            plan = explain_native_sql(
                layer,
                query,
                strict=strict,
                user_attributes=user_attributes,
                transport=transport,
                use_preaggregations=use_preaggregations,
            )
        except (RustBackendUnavailableError, UnsupportedSemanticFeaturesError) as exc:
            if not may_fall_back:
                raise
            fallback_reason = f"{type(exc).__name__}: {exc}"
        except YardstickBindingError:
            # Rust follows a measure through SELECT * only. Python can also
            # compose a relation that filters or renames the measure view.
            if not may_fall_back or not reads_measure_through_relation(layer, query):
                raise
            exc = UnsupportedSemanticFeaturesError(["query.yardstick_measure_lineage"])
            fallback_reason = f"{type(exc).__name__}: {exc}"
        else:
            return plan if explain else plan.rewritten_sql

    return _plan_python_transport_sql(
        layer,
        query,
        user_attributes=user_attributes,
        transport=transport,
        strict=strict,
        use_preaggregations=use_preaggregations,
        explain=explain,
        fallback_reason=fallback_reason,
    )


@authoring_engine("python")
def _plan_python_transport_sql(
    layer: Any,
    query: str,
    *,
    user_attributes: dict | None,
    transport: str,
    strict: bool,
    use_preaggregations: bool | None,
    explain: bool,
    fallback_reason: str | None,
):
    from sqlctx.core.semantic_layer import SecurityError
    from sqlctx.sql.query_rewriter import QueryRewriter

    secured = controls_are_active(layer)
    requested_preaggregations = (
        getattr(layer, "use_preaggregations", False) if use_preaggregations is None else use_preaggregations
    )
    # Rollups are materialized without per-user row scope. Structured compile
    # already disables them for active row filters; SQL transports take the
    # conservative equivalent and bypass rollups for every secured graph.
    if has_declared_security(layer):
        requested_preaggregations = False

    # Re-run the complete Python transport checks on fallback, without asking
    # the legacy rewriter to invoke the same unsupported native compiler again.
    use_rust = getattr(layer, "_use_rust_sql_generator", None) if getattr(layer, "_explicit_engine", False) else None
    rewriter = QueryRewriter(
        layer.graph,
        dialect=layer.dialect,
        use_preaggregations=requested_preaggregations,
        enforce_visibility=getattr(layer, "enforce_visibility", False),
        use_rust_rewriter=False if fallback_reason is not None else use_rust,
        rust_no_fallback=getattr(layer, "_rust_no_fallback", None),
        allow_non_additive_unsafe=getattr(layer, "allow_non_additive_unsafe", False),
        model_columns=getattr(layer, "_get_model_columns", None),
    )

    if secured:
        _validate_query_statement(query, layer.dialect, transport)
        # Yardstick's explicit, implicit, and table-function measure paths expand
        # directly against physical model tables and cannot enforce policies.
        if rewriter.would_use_yardstick_rewrite(query) or rewriter._has_measure_table_function(query):
            raise SecurityError(
                f"{transport} refused Yardstick semantic SQL while security controls are active "
                "because that rewrite path cannot prove access gates, row filters, and column "
                "restrictions were enforced. Use a structured query or standard semantic SQL."
            )
        unrecognized = _unrecognized_sources(query, layer, transport=transport)
        if unrecognized:
            sources = ", ".join(unrecognized)
            raise SecurityError(
                f"{transport} refused non-semantic source(s) {sources} while security controls "
                "are active. Query semantic model fields, or use a structured query transport "
                "so access gates, row filters, and column restrictions are enforced."
            )
        if _has_unsafe_subquery(query, layer.dialect):
            raise SecurityError(
                f"{transport} refused a predicate subquery, projection subquery, or other expression subquery "
                "while security controls are active because nested expression reads cannot currently prove "
                "that access gates, row "
                "filters, and column restrictions were enforced. Rewrite it as structured "
                "semantic filters or a supported semantic join."
            )

    if secured:
        rewriter._generated_sql = []
        try:
            explanation = rewriter.explain(query, strict=strict, user_attributes=user_attributes)
        except ValueError as exc:
            message = str(exc)
            if (
                "Ossie relational queries are unavailable" in message
                or "while semantic security controls are active" in message
                or message.startswith("Explicit JOINs involving semantic models require a semantic model in FROM")
            ):
                raise SecurityError(message) from exc
            raise
        if explanation.chosen_plan == "passthrough_plain_sql" and not is_safe_constant_passthrough_sql(
            query, layer.dialect
        ):
            raise SecurityError(
                f"{transport} refused SQL that could not be proven to use the semantic layer while "
                "security controls are active. Query semantic model fields, or use a structured "
                "query transport so access gates, row filters, and column restrictions are enforced."
            )
        island_rejection = explanation.rejected_rules.get("semantic_island_optimization")
        if island_rejection and _reads_from_source(query, layer.dialect):
            raise SecurityError(
                f"{transport} refused a semantic subquery that could not be secured ({island_rejection}). "
                "Rewrite the nested query using declared semantic fields, or use a structured query "
                "transport so access gates, row filters, and column restrictions are enforced."
            )
        if explanation.chosen_plan != "passthrough_plain_sql" and _has_unrewritten_sources(
            explanation.rewritten_sql, layer, chosen_plan=explanation.chosen_plan, generated_sql=rewriter._generated_sql
        ):
            raise SecurityError(
                f"{transport} refused SQL containing unrewritten source references while security "
                "controls are active. Query declared semantic models or use a structured query."
            )
        result = explanation if explain else explanation.rewritten_sql
    else:
        compile_sql = rewriter.explain if explain else rewriter.rewrite
        result = compile_sql(query, strict=strict, user_attributes=user_attributes)
    layer.last_engine_selection = (
        {"engine": "python", "reason": fallback_reason}
        if fallback_reason is not None
        else rewriter.last_engine_selection
    )
    return result


def deny_raw_sql(layer: Any, *, transport: str) -> None:
    """Disable a raw database bypass whenever a declared control needs enforcement."""
    from sqlctx.core.required_filters import has_required_filters
    from sqlctx.core.semantic_layer import SecurityError

    controls: list[str] = []
    if has_declared_security(layer):
        controls.append("model access/row policies")
    if has_enforced_column_restrictions(layer):
        controls.append("column visibility restrictions")
    if has_invariant_filters(layer):
        controls.append("model invariant filters")
    if has_required_filters(layer.graph):
        controls.append("model required filters")
    if has_schema_exposure_controls(layer):
        controls.append("model schema exposure restrictions")
    if controls:
        raise SecurityError(
            f"{transport} is disabled because {' and '.join(controls)} are active and raw SQL "
            "bypasses semantic enforcement. Use structured queries or semantic SQL instead."
        )
