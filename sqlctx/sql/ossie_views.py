"""Persist Layer 2 view recipes alongside their database view definitions."""

from __future__ import annotations

import json
from copy import copy, deepcopy
from dataclasses import dataclass

from sqlctx.rust_bridge import _call_semantic_entrypoint
from sqlctx.semantic_handoff import RustBackendUnavailableError, UnsupportedSemanticFeaturesError


def _view_key(table, dialect="duckdb"):
    from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

    if dialect == "duckdb":
        # DuckDB compares identifiers case insensitively, including quoted ones.
        return tuple(part.name.lower() for part in table.parts)
    # Stored identities are quoted database names. Match authored unquoted names
    # using the database's folding rules (lowercase in PostgreSQL, uppercase in
    # Snowflake), rather than Ossie's portable identifier normalization.
    return tuple(normalize_identifiers(part.copy(), dialect=dialect).name for part in table.parts)


def resolve_view_name(graph, table, dialect="duckdb"):
    """Resolve a view using the session's database bindings, when available."""
    import sqlglot
    from sqlglot import exp

    metadata = graph.metadata or {}
    key = _view_key(table, dialect)
    bindings = metadata.get("ossie_view_bindings")
    if bindings is not None:
        return next((item["name"] for item in bindings if tuple(item["parts"]) == key), None)
    for name in metadata.get("ossie_views", {}):
        if _view_key(sqlglot.parse_one(name, read=dialect, into=exp.Table), dialect) == key:
            return name
    return None


def _qualified(identity):
    from sqlglot import exp

    catalog, schema, name = identity
    return exp.Table(
        this=exp.to_identifier(name, quoted=True),
        db=exp.to_identifier(schema, quoted=True),
        catalog=exp.to_identifier(catalog, quoted=True),
    )


class _AmbiguousViewNameError(ValueError):
    pass


class _ViewCatalog:
    """A database snapshot used for DDL identity and query name resolution."""

    def __init__(self, layer, native):
        self.dialect = layer.dialect
        self.native = native
        context = "SELECT CURRENT_CATALOG, CURRENT_SCHEMA"
        if self.dialect == "clickhouse":
            # ClickHouse exposes its database as both catalog and schema in
            # information_schema, and has no CURRENT_CATALOG/SCHEMA keywords.
            context = "SELECT currentDatabase() AS catalog, currentDatabase() AS schema"
        if self.dialect == "duckdb":
            context += ", current_setting('search_path')"
        row = layer.adapter.execute(context).fetchone()
        self.catalog, self.schema = row[:2]
        self.schemas = set(
            layer.adapter.execute("SELECT catalog_name, schema_name FROM information_schema.schemata").fetchall()
        )
        self.relations = {
            tuple(row)
            for row in layer.adapter.execute(
                "SELECT table_catalog, table_schema, table_name FROM information_schema.tables "
                "UNION ALL SELECT table_catalog, table_schema, table_name FROM information_schema.views"
            ).fetchall()
        }
        self.paths = []
        if self.dialect == "duckdb":
            self.paths.append(("temp", "main"))
            if row[2]:
                # Parsing identifiers keeps quoted dots and commas intact.
                if self.native:
                    names = _call_semantic_entrypoint(self.native, "ossie_view_names", row[2], self.dialect)
                else:
                    import sqlglot

                    items = sqlglot.parse_one("SELECT " + row[2], read=self.dialect).expressions
                    names = [[part.name for part in item.parts] for item in items]
                for parts in names:
                    self.paths.append((self.catalog, parts[0]) if len(parts) == 1 else tuple(parts))
        if len(self.paths) <= (1 if self.dialect == "duckdb" else 0):
            self.paths.append((self.catalog, self.schema))
        if self.dialect == "duckdb":
            self.paths.extend([(self.catalog, "main"), ("system", "main"), ("system", "pg_catalog")])

    def key(self, identity):
        if self.dialect in {"duckdb", "bigquery", "redshift", "spark", "databricks"}:
            return tuple(part.lower() for part in identity)
        return tuple(identity)

    def identity(self, name):
        if self.native:
            return tuple(_call_semantic_entrypoint(self.native, "ossie_view_names", name, self.dialect)[0])
        import sqlglot
        from sqlglot import exp

        table = sqlglot.parse_one(name, read=self.dialect, into=exp.Table)
        return table.catalog, table.db, table.name

    def candidates(self, table, *, create=False, temporary=False):
        if isinstance(table, tuple):
            catalog, db, name = ("",) * (3 - len(table)) + table
        else:
            from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

            table = normalize_identifiers(table.copy(), dialect=self.dialect)
            catalog, db, name = table.catalog, table.db, table.name
        if temporary:
            return [("temp", "main", name)]
        if catalog:
            return [(catalog, db, name)]
        if db:
            # DuckDB allows catalog.table as shorthand for catalog.main.table.
            schema = (self.catalog, db)
            if self.dialect == "duckdb":
                schema_exists = any(
                    c.lower() == self.catalog.lower() and s.lower() == db.lower() for c, s in self.schemas
                )
                catalog = next((c for c, _ in self.schemas if c.lower() == db.lower()), None)
                if schema_exists and catalog is not None:
                    raise _AmbiguousViewNameError(f"Ambiguous catalog or schema {db!r}; use a fully qualified name")
                if catalog is not None:
                    schema = (catalog, "main")
                elif not create and db.lower() == "main":
                    return [("temp", "main", name), (*schema, name)]
            return [(*schema, name)]
        paths = [(self.catalog, self.schema)] if create else self.paths
        return [(*path, name) for path in paths]

    def resolve(self, table, *, create=False, temporary=False):
        candidates = self.candidates(table, create=create, temporary=temporary)
        for candidate in candidates:
            existing = next((item for item in self.relations if self.key(item) == self.key(candidate)), None)
            if existing is not None:
                return existing
        return candidates[0]

    def bindings(self, registry):
        bindings = []
        live = {self.key(identity) for identity in self.relations}
        for name in registry:
            identity = self.identity(name)
            if self.key(identity) not in live:
                continue
            aliases = [identity, identity[1:], identity[2:]]
            if self.dialect == "duckdb" and identity[1] == "main":
                aliases.append((identity[0], identity[2]))
            for alias in aliases:
                try:
                    resolved = self.resolve(alias)
                except _AmbiguousViewNameError:
                    continue
                if self.key(resolved) == self.key(identity):
                    entry = {"parts": list(self.key(alias)), "name": name}
                    if entry not in bindings:
                        bindings.append(entry)
        return bindings


def _relation_references(query):
    from sqlglot import exp
    from sqlglot.optimizer.scope import traverse_scope

    for scope in traverse_scope(query):
        for _, source in scope.selected_sources.values():
            if isinstance(source, exp.Table):
                yield source


def _set_identity(table, identity, dialect):
    qualified = _qualified(identity)
    if dialect == "clickhouse":
        # The catalog/schema pair in INFORMATION_SCHEMA denotes one database;
        # ClickHouse SQL accepts database.table, not catalog.schema.table.
        qualified.set("catalog", None)
    for part in ("catalog", "db", "this"):
        table.set(part, qualified.args.get(part))


def _refresh_bindings(layer, snapshot):
    registry = (layer.graph.metadata or {}).get("ossie_views", {})
    live = {snapshot.key(identity) for identity in snapshot.relations}
    removed = [name for name in registry if snapshot.key(snapshot.identity(name)) not in live]
    for name in removed:
        registry.pop(name)
        layer.graph.metadata.get("ossie_view_columns", {}).pop(name, None)
    bindings = snapshot.bindings(registry)
    if removed or layer.graph.metadata.get("ossie_view_bindings") != bindings:
        layer.graph.metadata["ossie_view_bindings"] = bindings
        layer.graph._version += 1


def _parse_python_ddl(sql, dialect):
    import sqlglot
    from sqlglot import exp

    from sqlctx.sql.ossie_relational import _measure_syntax

    statements = sqlglot.parse(_measure_syntax(sql, dialect), read=dialect)
    if len(statements) != 1:
        return None
    statement = statements[0]
    if not isinstance(statement, (exp.Create, exp.Drop)) or str(statement.args.get("kind", "")).upper() != "VIEW":
        return None
    if isinstance(statement, exp.Drop):
        tables = statement.args.get("tables") or [statement.this]
        return {"drop": [table for table in tables if isinstance(table, exp.Table)]}
    table = statement.this
    aliases = []
    if isinstance(table, exp.Schema):
        aliases = table.expressions
        table = table.this
    if not isinstance(table, exp.Table):
        raise ValueError("Ossie CREATE VIEW requires a relation name")
    temporary = statement.find(exp.TemporaryProperty) is not None
    definition = statement.args.get("expression")
    if definition is None:
        raise ValueError("Ossie CREATE VIEW requires a query")
    if aliases:
        definition = exp.select("*").from_(
            exp.Subquery(
                this=definition.copy(),
                alias=exp.TableAlias(
                    this=exp.to_identifier("__ossie_view_columns"), columns=[alias.copy() for alias in aliases]
                ),
            )
        )
    return {
        "create": table,
        "temporary": temporary,
        "exists": statement.args.get("exists"),
        "query": definition.sql(dialect=dialect),
        "definition": definition,
        "statement": statement,
    }


def _bind_python_view(definition, compilation_graph, definition_catalog):
    from sqlglot import exp

    from sqlctx.sql.ossie_relational import RelationalCompiler

    dialect = definition_catalog.dialect
    compiler = RelationalCompiler(compilation_graph, dialect)
    for reference in _relation_references(definition):
        bound = resolve_view_name(compilation_graph, reference, dialect)
        if bound is not None:
            resolved = definition_catalog.identity(bound)
        else:
            if compiler.model_for(reference) is not None:
                continue
            resolved = definition_catalog.resolve(reference)
            if resolved not in definition_catalog.relations:
                continue
        if not reference.args.get("alias"):
            reference.set("alias", exp.TableAlias(this=reference.this.copy()))
        _set_identity(reference, resolved, dialect)
    return definition.sql(dialect=dialect), compiler.relevant(definition)


def _render_view(snapshot, sql, ddl, physical):
    if snapshot.native:
        from sqlctx.sql.native_ossie import bind_view

        physical, _ = bind_view(snapshot, physical)
        return _call_semantic_entrypoint(snapshot.native, "ossie_view_ddl", sql, snapshot.dialect, physical)
    import sqlglot

    physical_query = sqlglot.parse_one(physical, read=snapshot.dialect)
    for reference in _relation_references(physical_query):
        resolved = snapshot.resolve(reference)
        if resolved in snapshot.relations:
            _set_identity(reference, resolved, snapshot.dialect)
    statement = ddl["statement"]
    statement.set("expression", physical_query)
    return statement.sql(dialect=snapshot.dialect)


@dataclass
class _ViewDDL:
    sql: str
    removed: tuple[str, ...] = ()
    recipe: tuple[str, str, list[dict]] | None = None
    bindings: list[dict] | None = None


def execute_ossie_view_ddl(layer, sql, *, user_attributes=None):
    """Return (handled, result), registering a recipe only after successful DDL."""
    if not any((model.metadata or {}).get("ossie_scope_name") for model in layer.graph.models.values()):
        return False, None
    reason = layer._rust_unavailable_reason
    try:
        plan = _plan_view_ddl(layer, sql, user_attributes, module=layer._rust_module)
    except (RustBackendUnavailableError, UnsupportedSemanticFeaturesError) as error:
        if layer._rust_no_fallback or layer._rust_module is None:
            raise
        reason = str(error)
        plan = _plan_view_ddl(layer, sql, user_attributes, module=None)
    if plan is None:
        return False, None

    # Only planning can fall back. Never replay an executed CREATE or DROP.
    if reason is not None:
        layer.last_engine_selection = {"engine": "python", "reason": reason}
    result = layer.adapter.execute(plan.sql)
    for removed in plan.removed:
        layer.graph.metadata["ossie_views"].pop(removed)
        layer.graph.metadata.get("ossie_view_columns", {}).pop(removed, None)
    if plan.recipe is not None:
        if layer.graph.metadata is None:
            layer.graph.metadata = {}
        name, definition_sql, columns = plan.recipe
        layer.graph.metadata.setdefault("ossie_views", {})[name] = definition_sql
        layer.graph.metadata.setdefault("ossie_view_columns", {})[name] = columns
        layer.graph.metadata["ossie_view_bindings"] = plan.bindings
    elif plan.removed:
        if plan.bindings is not None:
            layer.graph.metadata["ossie_view_bindings"] = plan.bindings
        elif layer.graph.metadata and "ossie_view_bindings" in layer.graph.metadata:
            removed_set = set(plan.removed)
            layer.graph.metadata["ossie_view_bindings"] = {
                k: v for k, v in layer.graph.metadata["ossie_view_bindings"].items() if v not in removed_set
            }
    if plan.removed or plan.recipe is not None:
        layer.graph._version += 1
    return True, result


def _plan_view_ddl(layer, sql, user_attributes, *, module) -> _ViewDDL | None:
    native = module if layer._native_active else None
    snapshot = None
    if (layer.graph.metadata or {}).get("ossie_views"):
        snapshot = _ViewCatalog(layer, native)
        _refresh_bindings(layer, snapshot)
    if "VIEW" not in sql.upper():
        return None
    if native:
        parsed = _call_semantic_entrypoint(native, "ossie_view_ddl", sql, layer.dialect)
        ddl = json.loads(parsed) if parsed is not None else None
    else:
        ddl = _parse_python_ddl(sql, layer.dialect)
    if ddl is None:
        return None
    from sqlctx.core.transport_security import controls_are_active

    if controls_are_active(layer) or user_attributes is not None:
        from sqlctx.core.semantic_layer import SecurityError

        raise SecurityError("Ossie view DDL cannot enforce active semantic security controls")
    snapshot = snapshot or _ViewCatalog(layer, native)
    registry = (layer.graph.metadata or {}).get("ossie_views", {})
    if "drop" in ddl:
        tables = (tuple(table) if snapshot.native else table for table in ddl["drop"])
        keys = {snapshot.key(snapshot.resolve(table)) for table in tables}
        removed = tuple(name for name in registry if snapshot.key(snapshot.identity(name)) in keys)
        remaining = {name: defn for name, defn in registry.items() if name not in removed}
        return _ViewDDL(sql, removed=removed, bindings=snapshot.bindings(remaining) if removed else None)
    table = tuple(ddl["create"]) if snapshot.native else ddl["create"]
    identity = snapshot.resolve(table, create=True, temporary=ddl["temporary"])
    key = snapshot.key(identity)
    existing = next((name for name in registry if snapshot.key(snapshot.identity(name)) == key), None)
    if ddl["exists"] and any(snapshot.key(relation) == key for relation in snapshot.relations):
        # Preserve the database's no-op semantics and never register a recipe
        # that did not replace the existing physical definition.
        return _ViewDDL(_render_view(snapshot, sql, ddl, "SELECT 1"))
    definition_sql = ddl["query"]
    if snapshot.native:
        quote = "`" if layer.dialect in {"bigquery", "spark", "databricks", "mysql"} else '"'
        name = ".".join(quote + part.replace(quote, quote * 2) + quote for part in identity)
    else:
        name = _qualified(identity).sql(dialect=layer.dialect)
    # Validate against the proposed registry, including self/transitive references,
    # without exposing a failed replacement to concurrent readers or cached queries.
    compilation_graph = copy(layer.graph)
    compilation_graph.metadata = deepcopy(layer.graph.metadata or {})
    proposed_views = compilation_graph.metadata.setdefault("ossie_views", {})
    if existing is not None:
        proposed_views.pop(existing)
    proposed_views[name] = definition_sql
    snapshot.relations.add(identity)
    definition_catalog = copy(snapshot)
    if layer.dialect == "duckdb":
        definition_catalog.catalog, definition_catalog.schema = identity[:2]
        definition_catalog.paths = [identity[:2], *snapshot.paths]
    compilation_graph.metadata["ossie_view_bindings"] = definition_catalog.bindings(proposed_views)
    # Database views bind their referenced relations at creation time. Preserve
    # that binding when a later caller changes schema or search_path.
    if snapshot.native:
        from sqlctx.sql.native_ossie import bind_view

        definition_sql, relevant = bind_view(definition_catalog, definition_sql, compilation_graph)
    else:
        definition_sql, relevant = _bind_python_view(ddl["definition"], compilation_graph, definition_catalog)
    proposed_views[name] = definition_sql
    removed = (existing,) if existing is not None else ()
    if not relevant:
        proposed_views.pop(name, None)
        return _ViewDDL(sql, removed=removed, bindings=snapshot.bindings(proposed_views) if removed else None)
    if module is not None:
        from sqlctx.rust_bridge import compile_ossie_view_semantic_input

        physical, columns = compile_ossie_view_semantic_input(
            compilation_graph, definition_sql, dialect=layer.dialect, rust_module=module
        )
        layer.last_engine_selection = {"engine": "rust", "reason": None}
    else:
        from sqlctx.sql.ossie_relational import compile_ossie_view_definition

        physical, columns = compile_ossie_view_definition(definition_sql, compilation_graph, layer.dialect)
        layer.last_engine_selection = {"engine": "python", "reason": None}
    return _ViewDDL(
        _render_view(snapshot, sql, ddl, physical),
        removed=removed,
        recipe=(name, definition_sql, columns),
        bindings=snapshot.bindings(proposed_views),
    )
