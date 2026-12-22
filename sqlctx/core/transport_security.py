"""Shared fail-closed security gates for SQL-based transports."""

from __future__ import annotations

from typing import Any

from sqlctx.runtime import authoring_engine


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


def controls_are_active(layer: Any) -> bool:
    from sqlctx.core.required_filters import has_required_filters

    return (
        has_declared_security(layer)
        or has_enforced_column_restrictions(layer)
        or has_invariant_filters(layer)
        or has_required_filters(layer.graph)
    )


def _reads_from_source(sql: str, dialect: str) -> bool:
    """Conservatively detect source reads in SQL that the semantic rewriter passed through."""
    import sqlglot
    from sqlglot import exp

    try:
        parsed = sqlglot.parse_one(sql, dialect=dialect)
    except Exception:
        # Under active controls, an unparseable passthrough can never be proven safe.
        return True
    return any(True for _ in parsed.find_all(exp.Table))


def _unrecognized_sources(sql: str, layer: Any) -> list[str]:
    """Return source tables that are neither semantic models nor local CTEs."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.optimizer.scope import traverse_scope

    try:
        parsed = sqlglot.parse_one(sql, dialect=layer.dialect)
        scopes = traverse_scope(parsed)
    except Exception:
        return ["<unparseable SQL>"]

    semantic_sources = {name.lower() for name in layer.graph.models}
    semantic_sources.add("metrics")
    unrecognized: set[str] = set()
    try:
        for scope in scopes:
            for _name, (_node, source) in scope.selected_sources.items():
                # In-scope CTEs and derived tables resolve to another Scope.
                # A Table source is a real database read in this exact scope.
                if isinstance(source, exp.Table) and source.name.lower() not in semantic_sources:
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
    if any(isinstance(node, (exp.DML, exp.DDL, exp.Into, exp.Command)) for node in statements[0].walk()):
        raise SecurityError(f"{transport} refused a non-read query while security controls are active.")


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
            if layer._rust_no_fallback:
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
    if secured:
        _validate_query_statement(query, layer.dialect, transport)
        unrecognized = _unrecognized_sources(query, layer)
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
    # Yardstick's explicit and implicit measure paths expand directly against
    # physical model tables. They do not currently route those reads through
    # SQLGenerator, so they cannot apply per-user access checks, row filters,
    # or field visibility. Deny every query the rewriter would send through
    # either path until those controls can be enforced there.
    if secured and rewriter.would_use_yardstick_rewrite(query):
        raise SecurityError(
            f"{transport} refused Yardstick semantic SQL while security controls are active "
            "because that rewrite path cannot prove access gates, row filters, and column "
            "restrictions were enforced. Use a structured query or standard semantic SQL."
        )
    if secured:
        explanation = rewriter.explain(query, strict=strict, user_attributes=user_attributes)
        if explanation.chosen_plan == "passthrough_plain_sql" and _reads_from_source(query, layer.dialect):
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
    if controls:
        raise SecurityError(
            f"{transport} is disabled because {' and '.join(controls)} are active and raw SQL "
            "bypasses semantic enforcement. Use structured queries or semantic SQL instead."
        )
