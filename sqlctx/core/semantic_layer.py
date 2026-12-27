"""Semantic layer main API."""

from __future__ import annotations

import itertools
import os
import re
import threading
import weakref
from collections import OrderedDict
from collections.abc import Callable
from contextvars import ContextVar, Token
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlctx.core.consumption import (
    Explore,
    SavedQuery,
    expression_field_references,
    qualify_expression_fields,
    qualify_order_by_fields,
)
from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.runtime import authoring_engine, default_engine
from sqlctx.rust_bridge import PreparedGraph, get_rust_module
from sqlctx.rust_parity import is_strict_for
from sqlctx.semantic_handoff import RustBackendUnavailableError, UnsupportedSemanticFeaturesError
from sqlctx.sql.time_patterns import uses_current_time

_ADAPTER_INSTANCE_COUNTER = itertools.count(1)
_ADAPTER_INSTANCE_IDS: weakref.WeakKeyDictionary[object, int] = weakref.WeakKeyDictionary()
_ADAPTER_ID_LOCK = threading.Lock()

_LIVE_LAYERS: weakref.WeakSet[SemanticLayer] = weakref.WeakSet()
_LIVE_LAYERS_LOCK = threading.Lock()


def _adapter_instance_id(adapter: object) -> str:
    """Return a monotonic process-unique identity token for an adapter instance."""
    with _ADAPTER_ID_LOCK:
        try:
            instance_id = _ADAPTER_INSTANCE_IDS.get(adapter)
            if instance_id is None:
                instance_id = next(_ADAPTER_INSTANCE_COUNTER)
                _ADAPTER_INSTANCE_IDS[adapter] = instance_id
            return f"adapter:{instance_id}"
        except TypeError:
            return f"adapter-id:{id(adapter)}"


def _is_memory_connection_string(connection_string: str | None) -> bool:
    if not connection_string:
        return False
    lowered = connection_string.strip().lower()
    return (
        ":memory:" in lowered
        or lowered.endswith("://memory")
        or lowered.partition("?")[0] in {"duckdb://", "duckdb:///"}
    )


_UNFROZEN_TIME_HINT_RE = re.compile(
    r"\b(?:current_date|current_timestamp|current_time|localtimestamp|localtime|"
    r"now|today|getdate|getutcdate|sysdate|clock_timestamp|transaction_timestamp|"
    r"statement_timestamp|get_current_timestamp)\b",
    re.IGNORECASE,
)
_UNFROZEN_TIME_FUNC_NAMES = frozenset(
    {
        "current_date",
        "current_timestamp",
        "current_time",
        "localtimestamp",
        "localtime",
        "now",
        "today",
        "getdate",
        "getutcdate",
        "sysdate",
        "clock_timestamp",
        "transaction_timestamp",
        "statement_timestamp",
        "get_current_timestamp",
    }
)


def _has_unfrozen_current_time(sql: str, dialect: str | None = None) -> bool:
    """Return True when compiled SQL still invokes a wall-clock/current-date function."""
    if not uses_current_time(sql) and not _UNFROZEN_TIME_HINT_RE.search(sql or ""):
        return False
    try:
        import sqlglot
        from sqlglot import exp

        parsed = sqlglot.parse_one(sql, read=dialect or "duckdb")
        for node in parsed.walk():
            if isinstance(node, (exp.CurrentDate, exp.CurrentTimestamp, exp.CurrentTime)):
                return True
            if isinstance(node, exp.Func):
                sql_name = (node.sql_name() or "").lower()
                raw_name = (getattr(node, "name", "") or "").lower()
                if sql_name in _UNFROZEN_TIME_FUNC_NAMES or raw_name in _UNFROZEN_TIME_FUNC_NAMES:
                    return True
        return False
    except Exception:
        # Fail closed when a candidate current-time token is present and SQL fails to parse.
        return True


def notify_connection_mutated(connection: Any, *, pending: Callable[[], bool] | None = None) -> None:
    """Bump result generation on any live SemanticLayer sharing ``connection`` (e.g. after preagg refresh)."""
    if connection is None:
        return
    raw = getattr(connection, "raw_connection", None)
    with _LIVE_LAYERS_LOCK:
        layers = list(_LIVE_LAYERS)
    for layer in layers:
        adapter = getattr(layer, "_adapter", None)
        if adapter is None:
            continue
        adapter_raw = layer._registered_connection
        if adapter is connection or (adapter_raw is not None and (adapter_raw is connection or adapter_raw is raw)):
            with layer._publication_lock:
                layer._pending_publication = pending
                layer.bump_generation()


class PreaggregationStrictError(RuntimeError):
    """Raised in strict (rollup-only) mode when a query cannot be served from a pre-aggregation."""


class SecurityError(Exception):
    """Raised by the security enforcement layer when a query violates a model's SecurityPolicy.

    Covers denied model access (falsy ``access`` expression), missing user attributes under
    deny-by-default, and failures rendering a row-filter template (e.g. an undefined ``user``
    attribute reference).
    """


class UnsupportedMetricError(RuntimeError):
    """Raised when a queried metric uses a feature the generator cannot serve correctly.

    Currently raised for metrics with ``non_additive_dimension`` set, which would
    otherwise be silently over-aggregated (wrong results). Suppress with
    ``SemanticLayer(allow_non_additive_unsafe=True)``.
    """


class SchemaIntrospectionError(RuntimeError):
    """Raised when strict model schema exposure cannot inspect its backing source."""


# Extract the relation name from common adapter diagnostics. A missing
# dimension table or a failed post-processing join must not trigger fallback.
_MISSING_RELATION = re.compile(
    r"\b(?:no such table:|unknown table(?: expression identifier)?|not found:\s*table)\s+(\S+)"
    r"|\b(?:table(?: with name| or view)?|relation|view|object)\s+(\S+)\s+"
    r"(?:does not exist|doesn't exist|not found|cannot be found)\b",
    re.IGNORECASE,
)


class SemanticLayer:
    """Main semantic layer interface.

    Provides a high-level API for defining models and querying data.
    """

    def __init__(
        self,
        connection: str | BaseDatabaseAdapter = "duckdb:///:memory:",  # type: ignore # noqa: F821
        dialect: str | None = None,
        auto_register: bool = True,
        use_preaggregations: bool = False,
        preagg_strict: bool = False,
        preagg_database: str | None = None,
        preagg_schema: str | None = None,
        init_sql: list[str] | None = None,
        engine: str | None = None,
        fallback: bool | None = None,
        default_limit: int | None = None,
        max_limit: int | None = None,
        allow_non_additive_unsafe: bool = False,
        enforce_visibility: bool = False,
        freeze_current_time: bool | None = None,
    ):
        """Initialize semantic layer.

        Args:
            connection: Database connection string or adapter instance (default: in-memory DuckDB)
                Supported URLs:
                - duckdb:///:memory: (default)
                - duckdb:///path/to/db.duckdb
                - duckdb://md:database_name (MotherDuck)
                - postgres://user:pass@host:port/dbname
                - bigquery://project_id/dataset_id
                - snowflake://user:password@account/database/schema
                - clickhouse://user:password@host:port/database
                - databricks://token@server-hostname/http-path
                - spark://host:port/database
                - adbc://driver/uri (e.g., adbc://postgresql/postgresql://localhost/mydb)
            dialect: SQL dialect for query generation (optional, inferred from adapter)
            auto_register: Set as current layer for auto-registration (default: True)
            use_preaggregations: Enable automatic pre-aggregation routing (default: False)
            preagg_strict: Rollup-only mode. When True, queries must be served from a
                pre-aggregation; if none matches or its table is not built, raise
                PreaggregationStrictError instead of falling back to raw tables (default: False)
            preagg_database: Optional database name for pre-aggregation tables
            preagg_schema: Optional schema name for pre-aggregation tables
            init_sql: SQL statements to run after connecting (DuckDB only, e.g.,
                loading extensions, attaching catalogs, creating secrets)
            engine: Runtime engine for native query validation/compilation.
                Supported values are "python", "rust", and "auto". If omitted,
                defaults to Rust-first auto on supported platforms and Python
                elsewhere. SQLCTX_ENGINE overrides that default and
                legacy SQLCTX_RS_* flags; explicit engine selection takes precedence.
            fallback: Whether an unavailable Rust backend or a known unsupported capability
                may fall back to Python. Invalid input and unexpected compiler failures propagate.
                Defaults to False for engine="rust" and True for engine="auto".
            default_limit: Opt-in row limit applied when a query specifies no explicit
                limit (default: None, i.e. unlimited). Safety cap to avoid accidental
                full-table scans.
            max_limit: Opt-in maximum row limit; an explicit (or defaulted) limit larger
                than this is capped to it (default: None, i.e. uncapped).
            allow_non_additive_unsafe: When True, skip the generator's semi-additive
                (non_additive_dimension) rewrite entirely and aggregate such metrics naively
                over ALL snapshots -- i.e. over-aggregated (wrong) results. By default the
                generator implements semi-additive handling correctly (QUALIFY last/first
                snapshot per group) for QUALIFY dialects and raises UnsupportedMetricError
                only for cases it does not implement; this flag opts back into the old,
                naive behavior explicitly (default: False).
            enforce_visibility: When True, requesting a dimension/metric whose ``public=False``
                raises during compile, and catalog/introspection listings omit non-public
                fields. Defaults to False so library users are unaffected.
            freeze_current_time: Replace ``CURRENT_DATE``/``today()``/``now()``/
                ``CURRENT_TIMESTAMP`` in compiled query SQL with literals taken from one
                compile-time instant (``self.clock``) so storage planners such as DuckDB's
                Iceberg scan can prune on time filters. ``None`` (default) enables it only
                for the DuckDB dialect, and freezes ``CURRENT_DATE`` only when the
                connection's ``TimeZone`` setting can be read; remote engines evaluate
                ``CURRENT_DATE`` in a server/session timezone the client cannot know.
                ``True`` also freezes other dialects, using the DuckDB session timezone when
                available and the process timezone otherwise.
                See ``sqlctx.sql.frozen_time`` for the exact rewrite rules.
        """
        from sqlctx.db.base import BaseDatabaseAdapter

        # The process-wide choice takes precedence over legacy parity controls.
        # Preserve legacy routing only when no engine choice has been supplied.
        if engine is None and (
            "SQLCTX_ENGINE" in os.environ or not any(key.startswith("SQLCTX_RS_") for key in os.environ)
        ):
            engine = default_engine()
        if engine is not None:
            engine = engine.lower()
            if engine not in {"python", "rust", "auto"}:
                raise ValueError("engine must be one of: python, rust, auto")

        self._sql_rewrite_cache_lock = threading.Lock()
        self._sql_rewrite_cache: OrderedDict[tuple[object, ...], tuple[str, dict[str, str | None] | None]] = (
            OrderedDict()
        )
        self._sql_rewrite_cache_limit = 256
        self._duckdb_tz_lock = threading.Lock()
        self._publication_lock = threading.Lock()
        self._pending_publication: Callable[[], bool] | None = None
        self._retired_graph_versions = 0
        self._conn_revision = 0
        # Monotonic counter bumped whenever the model/metric graph or query-affecting
        # config mutates. Included in result-cache keys so cached Arrow results are
        # invalidated the moment the layer definition changes.
        self._generation = 0
        self._prepared_rust_input: PreparedGraph | None = None
        self._graph = SemanticGraph()
        # Populated by ``from_catalog`` when this layer is bound to one explicit
        # compiled semantic scope. Ordinary/native layers remain catalog-free.
        self.catalog = None
        self.compiled_scope = None
        self.use_preaggregations = use_preaggregations
        self.preagg_strict = preagg_strict
        self.preagg_database = preagg_database
        self.preagg_schema = preagg_schema
        self.engine = engine or "python"
        self._explicit_engine = engine is not None
        self.default_limit = default_limit
        self.max_limit = max_limit
        self.allow_non_additive_unsafe = allow_non_additive_unsafe
        self.enforce_visibility = enforce_visibility
        self.freeze_current_time = freeze_current_time
        # Source of the instant frozen into compiled SQL; replaceable for deterministic tests.
        self.clock: Callable[[], datetime] = lambda: datetime.now(UTC)
        self._strict_rust_sql_generator_entrypoint = is_strict_for("sql_generator_entrypoint")
        self._strict_rust_query_validation = is_strict_for("semantic_core_query_validation")
        if engine == "python":
            # Keep template initialization off the first Python query and
            # out of native-only processes.
            from sqlctx.core.security import policy_environments

            policy_environments()
            self._use_rust_sql_generator = False
            self._use_rust_query_validation = False
            self._rust_sql_verify = False
            self._rust_no_fallback = fallback is False
        elif engine == "rust":
            self._use_rust_sql_generator = True
            self._use_rust_query_validation = True
            self._rust_sql_verify = False
            self._rust_no_fallback = not (fallback if fallback is not None else False)
        elif engine == "auto":
            self._use_rust_sql_generator = True
            self._use_rust_query_validation = True
            self._rust_sql_verify = False
            self._rust_no_fallback = not (fallback if fallback is not None else True)
        else:
            self._use_rust_sql_generator = (
                os.getenv("SQLCTX_RS_SQL_GENERATOR", "0") == "1" or self._strict_rust_sql_generator_entrypoint
            )
            self._use_rust_query_validation = (
                os.getenv("SQLCTX_RS_QUERY_VALIDATION", "0") == "1" or self._strict_rust_query_validation
            )
            self._rust_sql_verify = (
                os.getenv("SQLCTX_RS_SQL_GENERATOR_VERIFY", "1") == "1"
                and not self._strict_rust_sql_generator_entrypoint
            )
            self._rust_no_fallback = os.getenv("SQLCTX_RS_NO_FALLBACK", "0") == "1"
        # Validation, compilation and post-processing consult this selection.
        # A concurrent SQL rewrite on the same layer must never change it.
        self._engine_selection: ContextVar[dict[str, str | None] | None] = ContextVar(
            "sqlctx_engine_selection", default=None
        )
        self._rust_unavailable_reason: str | None = None
        self._rust_module = None
        if self._use_rust_sql_generator:
            try:
                self._rust_module = get_rust_module()
            except RustBackendUnavailableError as exc:
                if self._rust_no_fallback or self._strict_rust_sql_generator_entrypoint:
                    raise
                self._rust_unavailable_reason = str(exc)
        # Fallback permission must not force a second Python planning pass.
        # Older extensions lack native expression and transport checks.
        self._native_active = self._native_only or (
            self._explicit_engine and callable(getattr(self._rust_module, "inspect_transport_sql", None))
        )

        # Initialize adapter from connection string or use provided adapter
        if isinstance(connection, BaseDatabaseAdapter):
            self.adapter = connection
            self.dialect = dialect or connection.dialect
            self.connection_string = None
        elif isinstance(connection, str):
            self.connection_string = connection

            if connection.startswith("duckdb://md:"):
                from sqlctx.db.motherduck import MotherDuckAdapter

                self.adapter = MotherDuckAdapter.from_url(connection)
                self.dialect = dialect or "duckdb"
                # Run init_sql after MotherDuck connection
                if init_sql:
                    for stmt in init_sql:
                        self.adapter.execute(stmt)
            elif connection.startswith("duckdb://"):
                try:
                    from sqlctx.db.duckdb import DuckDBAdapter
                except ModuleNotFoundError as exc:
                    if exc.name != "duckdb":
                        raise
                    from sqlctx.db.unavailable import UnavailableDatabaseAdapter

                    self.adapter = UnavailableDatabaseAdapter(
                        dialect="duckdb",
                        package="duckdb",
                        install_hint="Install with `pip install duckdb` or use a database adapter available in this environment.",
                    )
                    if init_sql:
                        for stmt in init_sql:
                            self.adapter.execute(stmt)
                else:
                    self.adapter = DuckDBAdapter.from_url(connection, init_sql=init_sql)
                self.dialect = dialect or "duckdb"
            elif connection.startswith(("postgres://", "postgresql://")):
                from sqlctx.db.postgres import PostgreSQLAdapter

                self.adapter = PostgreSQLAdapter.from_url(connection)
                self.dialect = dialect or "postgres"
            elif connection.startswith("bigquery://"):
                from sqlctx.db.bigquery import BigQueryAdapter

                self.adapter = BigQueryAdapter.from_url(connection)
                self.dialect = dialect or "bigquery"
            elif connection.startswith("snowflake://"):
                from sqlctx.db.snowflake import SnowflakeAdapter

                self.adapter = SnowflakeAdapter.from_url(connection)
                self.dialect = dialect or "snowflake"
            elif connection.startswith("clickhouse://"):
                from sqlctx.db.clickhouse import ClickHouseAdapter

                self.adapter = ClickHouseAdapter.from_url(connection)
                self.dialect = dialect or "clickhouse"
            elif connection.startswith("databricks://"):
                from sqlctx.db.databricks import DatabricksAdapter

                self.adapter = DatabricksAdapter.from_url(connection)
                self.dialect = dialect or "databricks"
            elif connection.startswith("spark://"):
                from sqlctx.db.spark import SparkAdapter

                self.adapter = SparkAdapter.from_url(connection)
                self.dialect = dialect or "spark"
            elif connection.startswith("adbc://"):
                from sqlctx.db.adbc import ADBCAdapter

                self.adapter = ADBCAdapter.from_url(connection)
                self.dialect = dialect or self.adapter.dialect
            else:
                raise ValueError(
                    f"Unsupported connection URL: {connection}. "
                    "Supported: duckdb:///, duckdb://md:, postgres://, bigquery://, snowflake://, clickhouse://, databricks://, spark://, adbc://, or BaseDatabaseAdapter instance"
                )
        else:
            raise TypeError(f"connection must be a string URL or BaseDatabaseAdapter instance, got {type(connection)}")

        self._registration_token = None
        self._context_registration_tokens: ContextVar[tuple[Token, ...]] = ContextVar(
            f"semantic_layer_registration_tokens_{id(self)}", default=()
        )
        with _LIVE_LAYERS_LOCK:
            _LIVE_LAYERS.add(self)
        if auto_register:
            from .registry import set_current_layer

            self._registration_token = set_current_layer(self)

    def _clear_sql_rewrite_cache(self) -> None:
        with self._sql_rewrite_cache_lock:
            self._sql_rewrite_cache.clear()

    def bump_generation(self) -> None:
        """Increment the layer generation counter and clear cached SQL rewrites."""
        self._generation += 1
        self._clear_sql_rewrite_cache()

    @property
    def graph(self) -> SemanticGraph:
        """Semantic graph backing this layer."""
        return self._graph

    @graph.setter
    def graph(self, value: SemanticGraph) -> None:
        replacing = hasattr(self, "_graph") and self._graph is not value
        if replacing:
            self._retired_graph_versions += getattr(self._graph, "_version", 0)
        self._graph = value
        if replacing:
            self._prepared_rust_input = None
            self.bump_generation()

    @property
    def last_engine_selection(self) -> dict[str, str | None] | None:
        """Engine and fallback reason for this caller's most recent request."""
        return self._engine_selection.get()

    @last_engine_selection.setter
    def last_engine_selection(self, selection: dict[str, str | None] | None) -> None:
        self._engine_selection.set(selection)

    @property
    def _native_only(self) -> bool:
        return self._use_rust_sql_generator and self._rust_no_fallback

    @property
    def _authoring_engine(self) -> str:
        return "rust" if self._native_active else "python"

    def __enter__(self):
        """Context manager entry - set as current layer."""
        from .registry import set_current_layer

        token = set_current_layer(self)
        tokens = self._context_registration_tokens.get()
        self._context_registration_tokens.set((*tokens, token))
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit - restore the prior layer and close adapter."""
        from .registry import get_current_layer, reset_current_layer

        tokens = self._context_registration_tokens.get()
        if tokens:
            token = tokens[-1]
            remaining_tokens = tokens[:-1]
            self._context_registration_tokens.set(remaining_tokens)
            reset_current_layer(token)

            # An inline ``with SemanticLayer(auto_register=True)`` should still
            # restore the layer that preceded construction. A copied async
            # context cannot reset the constructor's token, so leave that token
            # for its owning context instead of raising from ``__exit__``.
            if not remaining_tokens and self._registration_token is not None and get_current_layer() is self:
                try:
                    reset_current_layer(self._registration_token)
                except ValueError:
                    pass
                else:
                    self._registration_token = None
        if hasattr(self.adapter, "close"):
            self.adapter.close()

    @property
    def adapter(self):
        """Database adapter accessor with legacy _adapter compatibility."""
        return self._adapter

    @adapter.setter
    def adapter(self, value):
        replacing = hasattr(self, "_adapter") and self._adapter is not value
        self._adapter: Any = value
        try:
            self._registered_connection: Any = getattr(value, "raw_connection", None)
        except (ModuleNotFoundError, NotImplementedError):
            # Compile-only adapters expose no live database handle.
            self._registered_connection = None
        self._pending_publication = None
        if replacing:
            self.connection_string = None
            adapter_dialect = getattr(value, "dialect", None)
            if adapter_dialect:
                self.dialect = adapter_dialect
            self.bump_generation()

    @property
    def conn(self):
        """Get raw database connection for backward compatibility."""
        return self.adapter.raw_connection

    @conn.setter
    def conn(self, value):
        """Set raw database connection for backward compatibility.

        This updates the adapter's internal connection.
        Used by tests that directly assign connections.
        """
        self.adapter.conn = value
        self._registered_connection = value
        self._pending_publication = None
        self._conn_revision += 1
        self.bump_generation()

    @property
    def connection_fingerprint(self) -> str:
        """Stable string identifying which database this layer talks to.

        Included in result-cache keys so identical SQL against different
        databases, separate ``:memory:`` instances, or distinct custom adapters
        never shares a cached Arrow result.
        """
        connection_string = getattr(self, "connection_string", None)
        adapter_id = _adapter_instance_id(self.adapter)
        if not connection_string:
            base = f"custom:{adapter_id}"
        elif _is_memory_connection_string(connection_string):
            base = f"{connection_string}#{adapter_id}"
        else:
            base = connection_string
        if self._conn_revision:
            base = f"{base}#conn:{self._conn_revision}"
        return f"{self.dialect}|{base}"

    @property
    def result_generation(self) -> int:
        """Capture before planning so a concurrent model change cannot rekey an older query."""
        return self._generation + self._retired_graph_versions + getattr(self.graph, "_version", 0)

    def build_result_key(
        self,
        compiled_sql: str,
        user_attributes: dict | None = None,
        *,
        generation: int | None = None,
        dialect: str | None = None,
    ) -> str | None:
        """Build a content-addressed result-cache key for a compiled query.

        Returns ``None`` when ``compiled_sql`` still contains unfrozen current-time
        functions (``CURRENT_DATE``, ``NOW()``, etc.) so callers skip caching
        time-dependent results.
        """
        from sqlctx.core.result_cache import build_result_key

        effective_dialect = dialect or self.dialect
        if _has_unfrozen_current_time(compiled_sql, effective_dialect):
            return None

        # Other cursors can still see the previous image until a caller-owned
        # refresh transaction finishes. Never put that image under the new key.
        with self._publication_lock:
            if self._pending_publication is not None:
                try:
                    if self._pending_publication():
                        return None
                except Exception:
                    return None
                self._pending_publication = None

            # Capture generation under the same lock as the pending check.
            if generation is None:
                generation = self.result_generation
        scope_key = self.compiled_scope.cache_key if self.compiled_scope is not None else None
        return build_result_key(
            compiled_sql=compiled_sql,
            dialect=effective_dialect,
            connection_fingerprint=self.connection_fingerprint,
            generation=generation,
            user_attributes=user_attributes,
            scope_key=scope_key,
        )

    def add_model(self, model: Model) -> None:
        """Add a model to the semantic layer.

        Args:
            model: Model to add

        Raises:
            ModelValidationError: If model validation fails
        """
        from sqlctx.validation import ModelValidationError, validate_model

        # Skip registration if an identical model instance is already present.
        #
        # This can happen when models are created while a semantic layer context
        # is active. The model auto-registers itself with the current layer and
        # later user code (or tests) may explicitly call ``add_model`` with the
        # same instance. Treating that call as a no-op keeps ``add_model``
        # idempotent without weakening the duplicate detection performed by the
        # underlying graph (which will still raise when a different definition
        # with the same name is added).
        existing = self.graph.models.get(model.name)
        if existing is not None:
            if existing is model:
                return
            existing_dump = existing.model_dump()
            new_dump = model.model_dump()
            if existing_dump == new_dump:
                return
            # When both models use auto_dimensions, the existing model has
            # introspected dimensions that the new model doesn't yet. Compare
            # excluding dimensions to preserve idempotent add_model behavior.
            if existing.auto_dimensions and model.auto_dimensions:
                existing_dump.pop("dimensions", None)
                new_dump.pop("dimensions", None)
                if existing_dump == new_dump:
                    return

        self._normalize_model_table(model)

        # Auto-introspect dimensions from DB schema if requested
        if model.auto_dimensions:
            self._introspect_dimensions(model)

        with authoring_engine(self._authoring_engine):
            errors = validate_model(model)
        if errors:
            raise ModelValidationError(
                f"Model '{model.name}' validation failed:\n" + "\n".join(f"  - {e}" for e in errors)
            )

        self.graph.add_model(model)
        self.bump_generation()

    def _normalize_model_table(self, model: Model) -> None:
        """Normalize model.table for the active dialect when needed."""
        if not model.table or model.sql:
            return

        if self.dialect != "duckdb":
            return

        if not self._is_simple_table_reference(model.table):
            return

        normalized = self._normalize_duckdb_table_reference(model.table)
        if normalized != model.table:
            model.table = normalized

    @staticmethod
    def _is_simple_table_reference(table: str) -> bool:
        """Return True if table looks like a plain table reference (not a subquery)."""
        return not any(ch in table for ch in (" ", "\n", "\t", "(", ")"))

    def _normalize_duckdb_table_reference(self, table: str) -> str:
        """Drop unattached catalog qualifiers for DuckDB."""
        if table.count(".") < 2:
            return table

        if self._native_active:
            from sqlctx_rs import duckdb_drop_catalog, duckdb_table_parts

            try:
                catalog, _, _ = duckdb_table_parts(table)
                if catalog and catalog not in self._duckdb_catalogs():
                    return duckdb_drop_catalog(table)
            except ValueError:
                # Non-table expressions are left to the source validator.
                return table
            return table

        import sqlglot
        from sqlglot import exp

        try:
            parsed = sqlglot.parse_one(table, into=exp.Table, dialect="duckdb")
        except Exception:
            return table

        catalog_expr = parsed.args.get("catalog")
        if not catalog_expr:
            return table

        catalog = getattr(catalog_expr, "name", None) or getattr(catalog_expr, "this", None)
        if not catalog:
            return table

        if catalog in self._duckdb_catalogs():
            return table

        parsed.set("catalog", None)
        return parsed.sql(dialect="duckdb")

    def _duckdb_catalogs(self) -> set[str]:
        """Return attached DuckDB catalog names."""
        try:
            result = self.adapter.execute("PRAGMA database_list")
            rows = result.fetchall()
        except Exception:
            return set()

        catalogs = set()
        for row in rows:
            if len(row) >= 2:
                catalogs.add(row[1])
            elif row:
                catalogs.add(row[0])
        return catalogs

    def _introspect_dimensions(self, model: Model) -> None:
        """Auto-discover dimensions from database schema.

        Queries the database for column metadata and creates Dimension objects
        for columns that don't already have explicit definitions.

        Args:
            model: Model to introspect dimensions for
        """
        from sqlctx.core.dimension import Dimension

        existing_dim_names = {dim.name for dim in model.dimensions}
        pk_columns = set(model.primary_key_columns)
        exposure = model.schema_exposure

        columns = self._get_model_columns(model, strict=bool(exposure and exposure.strict))
        if not columns:
            return

        for col in columns:
            col_name = col["column_name"]

            # Imported semantic sources may constrain wildcard/schema exposure.
            # Apply those rules before creating a queryable Dimension object.
            if exposure is not None and not exposure.allows(col_name):
                continue

            # Skip columns that already have explicit dimensions
            if col_name in existing_dim_names:
                continue

            # Skip primary key columns
            if col_name in pk_columns and not (exposure and exposure.include_primary_key):
                continue

            dim_type, granularity = self._map_db_type(col["data_type"])
            dim = Dimension(name=col_name, type=dim_type, granularity=granularity)
            model.dimensions.append(dim)

    def _get_model_columns(self, model: Model, *, strict: bool = False) -> list[dict]:
        """Get column metadata for a model's backing table or SQL.

        Returns:
            List of dicts with 'column_name' and 'data_type' keys
        """
        if model.table:
            # Parse table reference: "table", "schema.table", or "catalog.schema.table"
            parts = model.table.split(".")
            if len(parts) >= 3:
                # catalog.schema.table -- use last two parts
                schema, table_name = parts[-2], parts[-1]
            elif len(parts) == 2:
                schema, table_name = parts
            else:
                schema, table_name = None, parts[-1]
            try:
                columns = self.adapter.get_columns(table_name, schema=schema)
            except Exception as exc:
                if strict:
                    raise SchemaIntrospectionError(
                        f"Could not introspect schema for model '{model.name}' from table '{model.table}'"
                    ) from exc
                return []
            if strict and not columns:
                raise SchemaIntrospectionError(
                    f"Could not introspect schema for model '{model.name}' from table '{model.table}': no columns returned"
                )
            return columns
        elif model.sql:
            # For SQL-based models, run a LIMIT 0 query to get column types
            try:
                result = self.adapter.execute(f"SELECT * FROM ({model.sql}) AS _introspect LIMIT 0")
                # DuckDB returns column info via .description
                if hasattr(result, "description") and result.description:
                    return [
                        {
                            "column_name": desc[0],
                            "data_type": str(desc[1]) if len(desc) > 1 and desc[1] is not None else "VARCHAR",
                        }
                        for desc in result.description
                    ]
            except Exception as exc:
                if strict:
                    raise SchemaIntrospectionError(
                        f"Could not introspect schema for model '{model.name}' from its SQL source"
                    ) from exc
                return []
            if strict:
                raise SchemaIntrospectionError(
                    f"Could not introspect schema for model '{model.name}' from its SQL source: no columns returned"
                )
        elif strict:
            raise SchemaIntrospectionError(
                f"Could not introspect schema for model '{model.name}': model has no table or SQL source"
            )
        return []

    @staticmethod
    def _map_db_type(db_type: str) -> tuple[str, str | None]:
        """Map a database column type to a sqlctx dimension type and granularity.

        Args:
            db_type: Database column type string (e.g., 'VARCHAR', 'TIMESTAMP', 'INTEGER')

        Returns:
            Tuple of (dimension_type, granularity). Granularity is only set for time types.
        """
        upper = db_type.upper()

        # Strip precision/length info: "VARCHAR(255)" -> "VARCHAR", "DECIMAL(10,2)" -> "DECIMAL"
        base_type = upper.split("(")[0].strip()

        # Also handle array/complex types: "INTEGER[]" -> "INTEGER"
        base_type = base_type.rstrip("[]")

        time_types = {
            "DATE": "day",
            "TIMESTAMP": "second",
            "TIMESTAMPTZ": "second",
            "TIMESTAMP WITH TIME ZONE": "second",
            "TIMESTAMP WITHOUT TIME ZONE": "second",
            "DATETIME": "second",
            "TIME": "second",
            "TIMETZ": "second",
        }
        if base_type in time_types:
            return "time", time_types[base_type]

        boolean_types = {"BOOLEAN", "BOOL"}
        if base_type in boolean_types:
            return "boolean", None

        numeric_types = {
            "INTEGER",
            "INT",
            "INT2",
            "INT4",
            "INT8",
            "BIGINT",
            "SMALLINT",
            "TINYINT",
            "HUGEINT",
            "FLOAT",
            "FLOAT4",
            "FLOAT8",
            "DOUBLE",
            "DECIMAL",
            "NUMERIC",
            "REAL",
            "NUMBER",
        }
        if base_type in numeric_types:
            return "numeric", None

        # Everything else (VARCHAR, TEXT, CHAR, STRING, ENUM, BLOB, JSON, etc.)
        return "categorical", None

    def add_metric(self, measure: Metric) -> None:
        """Add a measure to the semantic layer.

        Args:
            measure: Metric to add

        Raises:
            MetricValidationError: If measure validation fails
        """
        from sqlctx.validation import MetricValidationError, validate_metric

        existing = self.graph.metrics.get(measure.name)
        if existing is not None:
            if existing is measure:
                return
            if existing.model_dump() == measure.model_dump():
                return

        with authoring_engine(self._authoring_engine):
            errors = validate_metric(measure, self.graph)
        if errors:
            raise MetricValidationError(
                f"Measure '{measure.name}' validation failed:\n" + "\n".join(f"  - {e}" for e in errors)
            )

        self.graph.add_metric(measure)
        self.bump_generation()

    def _validate_consumption_definition(self, validate: Callable, definition: Explore | SavedQuery) -> list[str]:
        # Native catalog validation decodes the entire graph. An unrelated
        # unsupported declaration can require Python even for a simple Explore.
        try:
            with authoring_engine(self._authoring_engine):
                errors, _warnings = validate(definition, self.graph)
        except (RustBackendUnavailableError, UnsupportedSemanticFeaturesError):
            if self._rust_no_fallback or not self._native_active:
                raise
            with authoring_engine("python"):
                errors, _warnings = validate(definition, self.graph)
        return errors

    def add_explore(self, explore: Explore) -> None:
        """Validate and add a curated Explore/View contract."""
        from sqlctx.validation import validate_explore

        errors = self._validate_consumption_definition(validate_explore, explore)
        if errors:
            raise ValueError(f"Explore '{explore.name}' validation failed:\n" + "\n".join(f"  - {e}" for e in errors))
        self.graph.add_explore(explore)
        self._generation += 1

    def add_saved_query(self, saved_query: SavedQuery) -> None:
        """Validate and add an immutable SavedQuery contract."""
        from sqlctx.validation import validate_saved_query

        errors = self._validate_consumption_definition(validate_saved_query, saved_query)
        if errors:
            raise ValueError(
                f"Saved query '{saved_query.name}' validation failed:\n" + "\n".join(f"  - {e}" for e in errors)
            )
        self.graph.add_saved_query(saved_query)
        self._generation += 1

    def get_explore(self, name: str) -> Explore:
        """Get a curated Explore/View by name."""
        return self.graph.get_explore(name)

    def get_saved_query(self, name: str) -> SavedQuery:
        """Get a SavedQuery by name."""
        return self.graph.get_saved_query(name)

    def query(
        self,
        metrics: list[str] | None = None,
        dimensions: list[str] | None = None,
        filters: list[str] | None = None,
        segments: list[str] | None = None,
        order_by: list[str] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        ungrouped: bool = False,
        parameters: dict[str, Any] | None = None,
        use_preaggregations: bool | None = None,
        preagg_strict: bool | None = None,
        post_process: str | None = None,
        timezone: str | None = None,
        with_totals: bool = False,
        user_attributes: dict | None = None,
        explore: str | None = None,
        saved_query: str | None = None,
        table_calculations: list[str] | None = None,
    ):
        """Execute a query against the semantic layer.

        Args:
            metrics: List of metric references (e.g., ["orders.revenue"])
            dimensions: List of dimension references (e.g., ["orders.status", "orders.order_date__month"])
            filters: List of filter expressions (e.g., ["orders.status = 'completed'"])
            segments: List of segment references (e.g., ["orders.active_users"])
            order_by: List of fields to order by
            table_calculations: Named result calculations, applied in selection order after pagination.
                Sequential calculations require explicit selected-column order_by.
            limit: Maximum number of rows to return
            offset: Number of rows to skip
            ungrouped: If True, return raw rows without aggregation (no GROUP BY)
            parameters: Template parameters for Jinja2 rendering
            user_attributes: Per-request attributes bound to the ``user`` namespace when
                enforcing model security policies (access gates and row-level filters). A
                model with a declared security policy but ``user_attributes is None`` is
                denied (deny-by-default); pass ``{}`` for an empty attribute set.
            use_preaggregations: Override pre-aggregation routing setting for this query
            preagg_strict: Override rollup-only mode for this query. When True, raise
                PreaggregationStrictError if no rollup matches or its table is missing,
                instead of falling back to raw tables.
            post_process: Optional SQL to wrap around the semantic query result.
                Use {inner} as a placeholder for the compiled semantic query, e.g.:
                "SELECT *, revenue / count AS avg_value FROM ({inner})"
            timezone: Optional query timezone applied to time-dimension truncation
            with_totals: If True, add a grand-total row via GROUPING SETS, marked with a
                trailing _is_total column (1 for the grand total, 0 for detail rows) so it
                is distinguishable from a real all-NULL dimension group. Cannot be combined
                with ungrouped, limit, or offset

        Returns:
            DuckDB relation object (can convert to DataFrame with .df() or .to_df())
        """
        use_preaggs = use_preaggregations if use_preaggregations is not None else self.use_preaggregations
        strict = preagg_strict if preagg_strict is not None else self.preagg_strict

        # Detect pre-aggregation routing from the un-post-processed compile: post_process
        # wraps the query and strips the `-- sqlctx ... used_preagg=true` marker.
        routing_sql = self.compile(
            metrics=metrics,
            dimensions=dimensions,
            filters=filters,
            segments=segments,
            order_by=order_by,
            limit=limit,
            offset=offset,
            ungrouped=ungrouped,
            parameters=parameters,
            use_preaggregations=use_preaggregations,
            timezone=timezone,
            with_totals=with_totals,
            user_attributes=user_attributes,
            explore=explore,
            saved_query=saved_query,
            table_calculations=table_calculations,
        )
        used_preagg = self._uses_preagg(routing_sql)

        if post_process:
            sql = self.compile(
                metrics=metrics,
                dimensions=dimensions,
                filters=filters,
                segments=segments,
                order_by=order_by,
                limit=limit,
                offset=offset,
                with_totals=with_totals,
                ungrouped=ungrouped,
                parameters=parameters,
                use_preaggregations=use_preaggregations,
                post_process=post_process,
                timezone=timezone,
                user_attributes=user_attributes,
                explore=explore,
                saved_query=saved_query,
                table_calculations=table_calculations,
            )
        else:
            sql = routing_sql

        def recompile_raw():
            return self.compile(
                metrics=metrics,
                dimensions=dimensions,
                filters=filters,
                segments=segments,
                order_by=order_by,
                limit=limit,
                offset=offset,
                with_totals=with_totals,
                ungrouped=ungrouped,
                parameters=parameters,
                use_preaggregations=False,
                post_process=post_process,
                timezone=timezone,
                user_attributes=user_attributes,
                explore=explore,
                saved_query=saved_query,
                table_calculations=table_calculations,
            )

        return self._execute_with_preagg_fallback(
            sql, recompile_raw, use_preaggs=use_preaggs, strict=strict, used_preagg=used_preagg
        )

    @staticmethod
    def _has_rollup_suffix(sql: str) -> bool:
        # Both compilers append routing metadata. Comments inside dimensions,
        # filters and source expressions are not evidence of a routed plan.
        if "used_preagg=true" not in sql:
            return False
        body, _, last = sql.rstrip().rpartition("\n")
        if last.startswith("-- sqlctx: "):
            # Python emits one instrumentation line. The Rust bridge may
            # append that line after the native generator's standalone flag.
            return last.endswith(" used_preagg=true") or body.endswith("\n-- used_preagg=true")
        return last == "-- used_preagg=true"

    def _rollup_tables(self) -> set[str]:
        return {
            f"{model.name}_preagg_{rollup.name}".lower()
            for model in self.graph.models.values()
            for rollup in model.pre_aggregations
        }

    def _uses_preagg(self, sql: str, *, source_sql: str | None = None) -> bool:
        """Distinguish physical rollup reads from expressions containing routing comments."""
        if source_sql is None:
            return self._has_rollup_suffix(sql)
        # Nested rewrites may move, duplicate or entirely drop instrumentation
        # comments (e.g. UNION). Check which rollup reads the rewrite introduced.
        if "_preagg_" not in sql.lower():
            return False
        if self._native_active and (self.last_engine_selection or {}).get("engine") != "python":
            from sqlctx.sql.native_rewrite import uses_native_preagg

            return uses_native_preagg(self, sql, source_sql)
        import sqlglot
        from sqlglot import exp
        from sqlglot.errors import SqlglotError
        from sqlglot.optimizer.scope import traverse_scope

        def physical_tables(statement: exp.Expression) -> set[str]:
            # Resolve local aliases and CTEs before checking physical names.
            return {
                source.name.lower()
                for scope in traverse_scope(statement)
                for _, source in scope.selected_sources.values()
                if isinstance(source, exp.Table)
            }

        try:
            tables = physical_tables(sqlglot.parse_one(sql, dialect=self.dialect))
            original = set()
            if "_preagg_" in source_sql.lower():
                original = physical_tables(sqlglot.parse_one(source_sql, dialect=self.dialect))
        except SqlglotError:
            return False
        routed = (tables - original) & self._rollup_tables()
        if not routed:
            return False
        # An unrelated rollup in a CTE cannot authorize a raw branch. A
        # complete compiler-owned join-key or lambda plan can itself include
        # additional sources for dimension lookup or the fresh-data leg.
        if not self.preagg_strict or tables == routed:
            return True
        if not self._has_rollup_suffix(sql):
            return False
        try:
            source = sqlglot.parse_one(source_sql, dialect=self.dialect)
        except SqlglotError:
            return False
        return isinstance(source, exp.Select) and len(list(source.find_all(exp.Select))) == 1

    def _execute_with_preagg_fallback(
        self,
        primary_sql,
        recompile_raw,
        *,
        use_preaggs: bool,
        strict: bool,
        used_preagg: bool,
        execute=None,
    ):
        """Execute primary_sql, falling back to raw tables when a routed rollup is missing.

        Shared by query() and sql() so both the Python API and the SQL/CLI path get
        identical missing-rollup behavior. ``used_preagg`` says whether routing selected
        a rollup (the caller detects it before any post-processing strips the marker):
        - if no rollup matched and strict is set, raise (rollup-only mode);
        - if the routed rollup table does not exist, fall back to recompile_raw() (or
          raise in strict mode). Any other error surfaces unchanged.
        """
        execute_query = execute or self.adapter.execute
        # Rollup-only: a query no rollup can serve must error rather than scan raw tables.
        if strict and (not use_preaggs or not used_preagg):
            raise PreaggregationStrictError(
                "Strict pre-aggregation mode: no pre-aggregation matched this query "
                "(its metrics/dimensions/granularity are not covered by any rollup)."
            )

        try:
            return execute_query(primary_sql)
        except Exception as exc:
            # Only intervene when a routed pre-aggregation table is missing; every
            # other error surfaces unchanged.
            if not use_preaggs or not used_preagg:
                raise
            if not self._is_missing_relation_error(exc, primary_sql, self._rollup_tables()):
                raise
            if strict:
                raise PreaggregationStrictError(
                    "Strict pre-aggregation mode: the matching pre-aggregation table is not built. "
                    "Materialize it (e.g. `sqlctx preagg refresh`) before querying."
                ) from exc
            # A pure optimization fell through: recompile against raw tables so the
            # query still returns correct results.
            return execute_query(recompile_raw())

    @staticmethod
    def _is_missing_relation_error(error: Exception, sql: str, rollups: set[str]) -> bool:
        """Match a missing rollup in the diagnostic, excluding echoed SQL context."""
        match = _MISSING_RELATION.search(str(error).partition("\nLINE ")[0])
        if not match:
            return False
        name = (match[1] or match[2]).split(".")[-1].strip("`'\"").lower()
        return name in rollups and re.search(rf"\b{re.escape(name)}\b", sql, re.IGNORECASE) is not None

    def get_import_warnings(self) -> list[dict[str, object]]:
        """Return structured warnings produced while importing model definitions."""
        return list(getattr(self.graph, "import_warnings", []) or [])

    def describe_models(self, model_names: list[str] | None = None) -> dict[str, object]:
        """Return UI/FFI-friendly model metadata, including source and DAX/TMDL state."""
        from sqlctx.core.introspection import describe_graph

        return describe_graph(self.graph, model_names=model_names, enforce_visibility=self.enforce_visibility)

    def chart(
        self,
        metric: str | list[str],
        *,
        by: str | list[str] | None = None,
        mark: str = "auto",
        filters: list[str] | None = None,
        segments: list[str] | None = None,
        order_by: list[str] | None = None,
        limit: int | None = None,
        title: str | None = None,
        use_preaggregations: bool | None = None,
    ):
        """Create a headless chart builder from semantic fields.

        Examples:
            >>> chart = layer.chart("orders.revenue", by="orders.created_at__month").line().brush("x")
            >>> chart.to_vegalite()
            >>> chart.to_plotly()
        """
        from sqlctx.viz import ChartBuilder

        return ChartBuilder(
            self,
            metric,
            by=by,
            mark=mark,
            filters=filters,
            segments=segments,
            order_by=order_by,
            limit=limit,
            title=title,
            use_preaggregations=use_preaggregations,
        )

    def _resolve_row_limit(self, limit: int | None) -> int | None:
        """Apply opt-in default/max row-limit safety caps.

        - When no explicit limit is given, fall back to ``default_limit`` (if set).
        - When an explicit (or defaulted) limit exceeds ``max_limit`` (if set), cap it.

        Both ``default_limit`` and ``max_limit`` default to ``None`` so behavior is
        unchanged unless configured on the ``SemanticLayer``.
        """
        if limit is None and self.default_limit is not None:
            limit = self.default_limit
        if self.max_limit is not None and limit is not None and limit > self.max_limit:
            limit = self.max_limit
        return limit

    @staticmethod
    def _consumption_reference(reference: str, base_model: str) -> str:
        """Qualify a simple Explore field against its base model."""
        if "." in reference or "(" in reference or " " in reference:
            return reference
        return f"{base_model}.{reference}"

    def _consumption_metric_reference(self, reference: str, base_model: str) -> str:
        """Keep graph metrics graph-scoped; qualify model-local metrics."""
        if reference in self.graph.metrics:
            return reference
        return self._consumption_reference(reference, base_model)

    def _resolve_consumption_contract(
        self,
        *,
        explore_name: str | None,
        saved_query_name: str | None,
        metrics: list[str] | None,
        dimensions: list[str] | None,
        filters: list[str] | None,
        segments: list[str] | None,
        order_by: list[str] | None,
        limit: int | None,
        offset: int | None,
        ungrouped: bool,
        parameters: dict | None,
        timezone: str | None,
    ) -> tuple:
        """Resolve defaults and enforce a named consumption contract."""
        caller_supplied_order_by = order_by is not None
        if saved_query_name:
            supplied = {
                "explore": explore_name,
                "metrics": metrics,
                "dimensions": dimensions,
                "filters": filters,
                "segments": segments,
                "order_by": order_by,
                "limit": limit,
                "offset": offset,
                "ungrouped": True if ungrouped else None,
                "parameters": parameters,
                "timezone": timezone,
            }
            overridden = [name for name, value in supplied.items() if value is not None]
            if overridden:
                raise ValueError(
                    f"Saved query '{saved_query_name}' is immutable; remove overrides for: {', '.join(overridden)}"
                )
            definition = self.graph.get_saved_query(saved_query_name)
            if definition.visibility != "public" and self.enforce_visibility:
                raise ValueError(f"Saved query '{saved_query_name}' is not public")
            metricflow_metadata = (definition.metadata or {}).get("metricflow", {})
            if metricflow_metadata.get("executable") is False:
                message = metricflow_metadata.get("compatibility_message") or "source syntax is not executable"
                raise ValueError(f"Saved query '{saved_query_name}' cannot execute: {message}")
            explore_name = definition.explore
            metrics = list(definition.metrics)
            dimensions = list(definition.dimensions)
            filters = list(definition.filters)
            segments = list(definition.segments)
            order_by = list(definition.order_by)
            limit = definition.limit
            parameters = dict(definition.parameters) if definition.parameters is not None else None

        if not explore_name:
            return metrics, dimensions, filters, segments, order_by, limit, parameters, None

        contract = self.graph.get_explore(explore_name)
        if contract.visibility != "public" and self.enforce_visibility:
            raise ValueError(f"Explore '{explore_name}' is not public")
        base_model = self.graph.models.get(contract.model)
        if self.enforce_visibility and (base_model is None or base_model.visibility != "public"):
            raise SecurityError(f"Explore '{explore_name}' base model '{contract.model}' is not public")

        if metrics is None:
            metrics = list(contract.default_metrics)
        if dimensions is None:
            dimensions = list(contract.default_dimensions)
        if (
            not metrics
            and not dimensions
            and (contract.allowed_metrics is not None or contract.allowed_dimensions is not None)
        ):
            raise ValueError(f"Explore '{explore_name}' must select at least one metric or dimension")
        metrics = [self._consumption_metric_reference(ref, contract.model) for ref in metrics]
        dimensions = [self._consumption_reference(ref, contract.model) for ref in dimensions]
        if segments is not None:
            segments = [self._consumption_reference(ref, contract.model) for ref in segments]

        if contract.allowed_metrics is not None:
            allowed = {self._consumption_metric_reference(ref, contract.model) for ref in contract.allowed_metrics}
            denied = [ref for ref in metrics if ref not in allowed]
            if denied:
                raise ValueError(f"Explore '{explore_name}' does not allow metric(s): {', '.join(denied)}")
        if contract.allowed_dimensions is not None:
            allowed = {self._consumption_reference(ref, contract.model) for ref in contract.allowed_dimensions}
            denied = [ref for ref in dimensions if ref not in allowed]
            if denied:
                raise ValueError(f"Explore '{explore_name}' does not allow dimension(s): {', '.join(denied)}")

        selected_filters = list(contract.default_filters) if filters is None else list(filters)
        from sqlctx.core.parameter import ParameterSet

        parameter_set = ParameterSet(self.graph.parameters, parameters)
        mandatory_filters = [parameter_set.interpolate(expression) for expression in contract.filters]
        selected_filters = [parameter_set.interpolate(expression) for expression in selected_filters]
        graph_metrics = self.graph.metrics.keys()
        if contract.allowed_filter_fields is not None:
            allowed = {
                self._consumption_metric_reference(ref, contract.model) for ref in contract.allowed_filter_fields
            }
            denied = sorted(
                expression_field_references(
                    selected_filters,
                    contract.model,
                    graph_metrics=graph_metrics,
                    graph_models=self.graph.models.keys(),
                )
                - allowed
            )
            if denied:
                raise ValueError(f"Explore '{explore_name}' does not allow filter field(s): {', '.join(denied)}")
        filters = qualify_expression_fields(
            [*mandatory_filters, *selected_filters],
            contract.model,
            graph_metrics=graph_metrics,
        )
        if order_by is None:
            order_by = list(contract.default_order_by)
        if contract.allowed_order_by is not None:
            allowed = {self._consumption_metric_reference(ref, contract.model) for ref in contract.allowed_order_by}
            order_references = expression_field_references(
                order_by,
                contract.model,
                order=True,
                graph_metrics=graph_metrics,
                graph_models=self.graph.models.keys(),
            )
            denied = sorted(order_references - allowed)
            if denied:
                raise ValueError(f"Explore '{explore_name}' does not allow ordering by: {', '.join(denied)}")
        else:
            order_references = expression_field_references(
                order_by,
                contract.model,
                order=True,
                graph_metrics=graph_metrics,
                graph_models=self.graph.models.keys(),
            )
        unselected_order_fields = sorted(order_references - {*metrics, *dimensions})
        if caller_supplied_order_by and unselected_order_fields:
            raise ValueError(
                f"Explore '{explore_name}' ordering field(s) must be selected by the query: "
                f"{', '.join(unselected_order_fields)}"
            )
        order_by = qualify_order_by_fields(order_by, contract.model, graph_metrics=graph_metrics)
        if limit is None:
            limit = contract.default_limit
        if contract.max_limit is not None and limit is not None and limit > contract.max_limit:
            raise ValueError(f"Explore '{explore_name}' limit {limit} exceeds max_limit {contract.max_limit}")
        return metrics, dimensions, filters, segments, order_by, limit, parameters, contract.model

    def compile(
        self,
        metrics: list[str] | None = None,
        dimensions: list[str] | None = None,
        filters: list[str] | None = None,
        segments: list[str] | None = None,
        order_by: list[str] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        dialect: str | None = None,
        ungrouped: bool = False,
        parameters: dict[str, Any] | None = None,
        use_preaggregations: bool | None = None,
        aliases: dict[str, str] | None = None,
        post_process: str | None = None,
        timezone: str | None = None,
        with_totals: bool = False,
        user_attributes: dict | None = None,
        explore: str | None = None,
        saved_query: str | None = None,
        table_calculations: list[str] | None = None,
    ) -> str:
        """Compile a query to SQL without executing.

        Args:
            metrics: List of metric references
            dimensions: List of dimension references
            filters: List of filter expressions
            segments: List of segment references (e.g., ["orders.active_users"])
            order_by: List of fields to order by
            table_calculations: Named result calculations, applied in selection order after pagination.
                Sequential calculations require explicit selected-column order_by.
            limit: Maximum number of rows to return
            offset: Number of rows to skip
            dialect: SQL dialect override (defaults to layer's dialect)
            ungrouped: If True, return raw rows without aggregation (no GROUP BY)
            user_attributes: Per-request attributes bound to the ``user`` namespace when
                enforcing model security policies (access gates and row-level filters). A
                model with a declared security policy but ``user_attributes is None`` is
                denied (deny-by-default); pass ``{}`` for an empty attribute set.
            use_preaggregations: Override pre-aggregation routing setting for this query
            aliases: Custom output aliases keyed by semantic field reference
            post_process: Optional SQL to wrap around the semantic query result.
                Use {inner} as a placeholder for the compiled semantic query, e.g.:
                "SELECT *, revenue / count AS avg_value FROM ({inner})"
            timezone: Optional query timezone. When set, time-dimension expressions are
                converted to this timezone before truncation. Most meaningful on
                TIMESTAMPTZ columns. Truncation-side only: time-dimension filter
                comparisons are not timezone-shifted.
            with_totals: If True, add a grand-total row via GROUPING SETS, marked with a
                trailing _is_total column (1 for the grand total, 0 for detail rows) so it
                is distinguishable from a real all-NULL dimension group. Cannot be combined
                with ungrouped, limit, or offset

        Returns:
            SQL query string

        Raises:
            QueryValidationError: If query validation fails
        """
        from sqlctx.validation import QueryValidationError, validate_query

        self.last_engine_selection = None
        if explore or saved_query:
            with authoring_engine(self._authoring_engine):
                (
                    metrics,
                    dimensions,
                    filters,
                    segments,
                    order_by,
                    limit,
                    parameters,
                    consumption_base_model,
                ) = self._resolve_consumption_contract(
                    explore_name=explore,
                    saved_query_name=saved_query,
                    metrics=metrics,
                    dimensions=dimensions,
                    filters=filters,
                    segments=segments,
                    order_by=order_by,
                    limit=limit,
                    offset=offset,
                    ungrouped=ungrouped,
                    parameters=parameters,
                    timezone=timezone,
                )
        else:
            consumption_base_model = None
        metrics = metrics or []
        dimensions = dimensions or []

        from sqlctx.core.required_filters import has_required_filters, validate_required_filters

        if not metrics and not dimensions:
            raise QueryValidationError("Query must have at least one metric or dimension")
        if "omni" in self.graph.metadata:
            from sqlctx.adapters.omni import validate_omni_dimensions

            validate_omni_dimensions(self.graph, dimensions, filters, order_by)
        for name, value in (("limit", limit), ("offset", offset)):
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
                raise QueryValidationError(f"{name} must be a non-negative integer")
        for reference in segments or []:
            model_name, separator, segment_name = reference.partition(".")
            if not separator:
                raise QueryValidationError(f"Segment reference must be in format 'model.segment': {reference}")
            try:
                model = self.graph.get_model(model_name)
            except KeyError as missing_model:
                raise QueryValidationError(
                    f"Model '{model_name}' not found for segment '{reference}'"
                ) from missing_model
            if not model.get_segment(segment_name):
                raise QueryValidationError(f"Segment '{segment_name}' not found on model '{model_name}'")

        if not self._native_active:
            validate_required_filters(
                self.graph,
                metrics=metrics,
                dimensions=dimensions,
                filters=filters,
                segments=segments,
                ungrouped=ungrouped,
                base_model=consumption_base_model,
                parameters=parameters,
                dialect=dialect or self.dialect,
            )

        if with_totals and (limit is not None or offset is not None):
            raise ValueError(
                "with_totals cannot be combined with limit/offset: the grand-total row shares "
                "the grouped result set with the detail rows, so pagination could page it out. "
                "Paginate in a wrapper (post_process) or omit with_totals."
            )

        # Apply opt-in default/max row-limit caps before engine dispatch so both the Rust and
        # Python compile paths see the resolved limit. Skip the caps when with_totals is set so
        # a configured default_limit/max_limit cannot page out the grand-total row.
        if not with_totals:
            limit = self._resolve_row_limit(limit)

        allow_rust = True
        if self._use_rust_sql_generator and self._rust_module is None:
            error = RustBackendUnavailableError(
                self._rust_unavailable_reason or "Rust SQL generator backend is not initialized"
            )
            if self._rust_no_fallback or self._strict_rust_sql_generator_entrypoint:
                raise error
            allow_rust = False
            self.last_engine_selection = {"engine": "python", "reason": str(error)}

        filter_context = None
        if self._use_rust_query_validation and has_required_filters(self.graph):
            filter_context = {
                "filters": filters or [],
                "segments": segments or [],
                "parameter_values": parameters or {},
                "ungrouped": ungrouped,
                "consumption_base_model": consumption_base_model,
                "query_dialect": dialect or self.dialect,
            }
        errors, prepared = self._validate_query(
            metrics, dimensions, validate_query, allow_rust=allow_rust, filter_context=filter_context
        )
        if errors:
            raise QueryValidationError("Query validation failed:\n" + "\n".join(f"  - {e}" for e in errors))
        if self.last_engine_selection is not None and self.last_engine_selection["reason"] is not None:
            allow_rust = False

        # Visibility: when enforce_visibility is set, requesting a non-public field is rejected
        # before any SQL is generated.
        if self.enforce_visibility and not self._native_active:
            self._enforce_visibility_for_query(metrics, dimensions, filters, order_by, segments)

        # Determine if pre-aggregations should be used
        use_preaggs = use_preaggregations if use_preaggregations is not None else self.use_preaggregations

        # Pre-agg interaction: if any participating model has active row filters for this query,
        # disable pre-aggregation routing. A rollup is pre-materialized without per-user row
        # filtering, so serving a security-filtered query from it would leak unfiltered rows.
        # This is the simplest correct v1; filtered rollups would need identical filtering.
        if (
            use_preaggs
            and not self._native_active
            and self._query_has_active_row_filters(
                metrics,
                dimensions,
                filters,
                user_attributes,
                segments=segments,
                base_model=consumption_base_model,
            )
        ):
            use_preaggs = False

        inner_sql = None
        if self._use_rust_sql_generator and allow_rust:
            inner_sql = self._compile_with_rust(
                prepared=prepared,
                metrics=metrics,
                dimensions=dimensions,
                filters=filters,
                segments=segments,
                order_by=order_by,
                limit=limit,
                offset=offset,
                dialect=dialect,
                ungrouped=ungrouped,
                parameters=parameters,
                use_preaggregations=use_preaggs,
                aliases=aliases,
                timezone=timezone,
                with_totals=with_totals,
                user_attributes=user_attributes,
                base_model=consumption_base_model,
                table_calculations=table_calculations,
            )
            if inner_sql is None and self.last_engine_selection is None:
                raise ValueError("Rust SQL generator returned no SQL")
            if inner_sql is not None:
                self.last_engine_selection = {"engine": "rust", "reason": None}
            if inner_sql is not None and self._rust_sql_verify:
                python_sql = self._compile_with_python(
                    metrics=metrics,
                    dimensions=dimensions,
                    filters=filters,
                    segments=segments,
                    order_by=order_by,
                    limit=limit,
                    offset=offset,
                    dialect=dialect,
                    ungrouped=ungrouped,
                    parameters=parameters,
                    use_preaggregations=use_preaggs,
                    aliases=aliases,
                    timezone=timezone,
                    with_totals=with_totals,
                    base_model=consumption_base_model,
                    user_attributes=user_attributes,
                )
                if table_calculations:
                    from sqlctx.sql.selected_table_calculations import wrap_table_calculations

                    python_sql = wrap_table_calculations(
                        python_sql,
                        self.graph.table_calculations,
                        table_calculations,
                        order_by,
                        dialect or self.dialect,
                        aliases=aliases,
                    )
                if inner_sql.strip() != python_sql.strip():
                    raise ValueError("Rust SQL generator output mismatch with Python SQL generator")

        if inner_sql is None:
            if self.last_engine_selection is None:
                self.last_engine_selection = {"engine": "python", "reason": None}
            inner_sql = self._compile_with_python(
                metrics=metrics,
                dimensions=dimensions,
                filters=filters,
                segments=segments,
                order_by=order_by,
                limit=limit,
                offset=offset,
                dialect=dialect,
                ungrouped=ungrouped,
                parameters=parameters,
                use_preaggregations=use_preaggs,
                aliases=aliases,
                timezone=timezone,
                with_totals=with_totals,
                user_attributes=user_attributes,
                base_model=consumption_base_model,
            )

            if table_calculations:
                from sqlctx.sql.selected_table_calculations import wrap_table_calculations

                inner_sql = wrap_table_calculations(
                    inner_sql,
                    self.graph.table_calculations,
                    table_calculations,
                    order_by,
                    dialect or self.dialect,
                    aliases=aliases,
                )
        return self._freeze_current_time_sql(self._apply_post_process(inner_sql, post_process), dialect or self.dialect)

    def compile_ossie_wide(
        self, query: dict, *, dialect: str | None = None, user_attributes: dict | None = None
    ) -> str:
        """Compile an Ossie Layer 3 dimensions/metrics/filter request.

        This strict interface applies the imported model's directed relationship
        and independent-population semantics. It accepts only the draft's JSON
        request properties; native query extensions remain on ``compile``.
        """
        from sqlctx.core.transport_security import controls_are_active
        from sqlctx.rust_bridge import compile_ossie_wide_semantic_input
        from sqlctx.sql.native_ossie import OssieWideQueryError

        if controls_are_active(self) or user_attributes is not None:
            raise OssieWideQueryError("E_INVALID_QUERY", "The strict wide-table interface has no security context")
        target = dialect or self.dialect
        self.last_engine_selection = None
        if self._use_rust_sql_generator:
            try:
                if self._rust_module is None:
                    raise RustBackendUnavailableError(
                        self._rust_unavailable_reason or "Rust SQL generator backend is not initialized"
                    )
                sql = compile_ossie_wide_semantic_input(
                    self.graph,
                    query,
                    dialect=target,
                    input_dialect=self.dialect,
                    rust_module=self._rust_module,
                )
            except (RustBackendUnavailableError, UnsupportedSemanticFeaturesError) as error:
                if self._rust_no_fallback or self._strict_rust_sql_generator_entrypoint:
                    raise
                self.last_engine_selection = {"engine": "python", "reason": str(error)}
            else:
                self.last_engine_selection = {"engine": "rust", "reason": None}
                return self._freeze_current_time_sql(sql, target)
        if self.last_engine_selection is None:
            self.last_engine_selection = {"engine": "python", "reason": None}
        from sqlctx.sql.ossie_wide import compile_ossie_wide_query

        return self._freeze_current_time_sql(
            compile_ossie_wide_query(self.graph, query, target, input_dialect=self.dialect), target
        )

    def query_ossie_wide(self, query: dict, *, user_attributes: dict | None = None):
        """Execute a strict Ossie Layer 3 request with this layer's adapter."""
        return self.adapter.execute(self.compile_ossie_wide(query, user_attributes=user_attributes))

    def _freeze_current_time_sql(self, sql: str, dialect: str | None = None) -> str:
        """Freeze current-time functions in compiled query SQL when enabled for ``dialect``.

        Applied after generation (and after the generator/rewrite caches) so cached SQL
        never carries a stale instant and both the Python and Rust engines are covered.
        """
        dialect = dialect or self.dialect
        enabled = self.freeze_current_time if self.freeze_current_time is not None else dialect == "duckdb"
        if not enabled or not uses_current_time(sql):
            return sql
        if self._native_active and (self.last_engine_selection or {}).get("engine") != "python":
            from sqlctx.sql.native_time import freeze_current_time, uses_current_date
        else:
            from sqlctx.sql.frozen_time import freeze_current_time, uses_current_date

        # CURRENT_DATE depends on the connection's TimeZone setting, which init_sql or SET can
        # change, so read it from the live DuckDB session. When it is unknown, only an explicit
        # opt-in falls back to the process timezone; otherwise CURRENT_DATE stays unchanged.
        timezone = self._duckdb_session_timezone() if uses_current_date(sql) else None
        return freeze_current_time(
            sql,
            dialect,
            now=self.clock(),
            timezone=timezone,
            freeze_dates=timezone is not None or self.freeze_current_time is True,
        )

    def _duckdb_session_timezone(self) -> tzinfo | None:
        """Return the ``TimeZone`` of this layer's DuckDB connection, or None if it cannot be read.

        The setting is session-scoped, so it must be read on the layer's own connection rather
        than a cursor. Guard access with a lock so concurrent threads never race on the shared
        DuckDB connection handle.
        """
        if getattr(self.adapter, "dialect", None) != "duckdb":
            return None
        try:
            with self._duckdb_tz_lock:
                row = self.adapter.raw_connection.execute("SELECT current_setting('TimeZone')").fetchone()
            return ZoneInfo(row[0])
        except Exception:
            return None

    def _validate_query(
        self,
        metrics: list[str],
        dimensions: list[str],
        python_validate_query: Callable[[list[str], list[str], SemanticGraph], list[str]],
        *,
        allow_rust: bool = True,
        filter_context: dict | None = None,
    ) -> tuple[list[str], PreparedGraph | None]:
        if self._use_rust_query_validation and allow_rust:
            try:
                from sqlctx.rust_bridge import prepare_semantic_input, validate_semantic_input

                dialect = "duckdb" if self.dialect == "postgres" else self.dialect
                prepared = prepare_semantic_input(self.graph, self._rust_module, dialect, self._prepared_rust_input)
                # Keep the same snapshot for this request even when another
                # caller replaces the layer's most recently used graph.
                self._prepared_rust_input = prepared
                errors = validate_semantic_input(
                    self.graph,
                    metrics,
                    dimensions,
                    input_dialect=dialect,
                    rust_module=self._rust_module,
                    **({"prepared": prepared} if prepared is not None else {}),
                    **({"filter_context": filter_context} if filter_context else {}),
                    **({"allow_non_additive_unsafe": True} if self.allow_non_additive_unsafe else {}),
                )
                return errors, prepared
            except (RustBackendUnavailableError, UnsupportedSemanticFeaturesError) as exc:
                if self._strict_rust_query_validation or self._rust_no_fallback:
                    raise
                self.last_engine_selection = {"engine": "python", "reason": str(exc)}

        return python_validate_query(metrics, dimensions, self.graph), None

    @authoring_engine("python")
    def _compile_with_python(
        self,
        metrics: list[str] | None,
        dimensions: list[str] | None,
        filters: list[str] | None,
        segments: list[str] | None,
        order_by: list[str] | None,
        limit: int | None,
        offset: int | None,
        dialect: str | None,
        ungrouped: bool,
        parameters: dict[str, Any] | None,
        use_preaggregations: bool,
        aliases: dict[str, str] | None,
        timezone: str | None = None,
        with_totals: bool = False,
        user_attributes: dict | None = None,
        base_model: str | None = None,
    ) -> str:
        from sqlctx.sql.generator import SQLGenerator

        if self._native_active:
            # A typed unsupported capability can be reported before Rust
            # checks the query. Apply the full Python contract on retry.
            from sqlctx.core.required_filters import validate_required_filters

            validate_required_filters(
                self.graph,
                metrics=metrics,
                dimensions=dimensions,
                filters=filters,
                segments=segments,
                ungrouped=ungrouped,
                base_model=base_model,
                parameters=parameters,
                dialect=dialect or self.dialect,
            )
            if self.enforce_visibility:
                self._enforce_visibility_for_query(metrics, dimensions, filters, order_by, segments)
            if use_preaggregations and self._query_has_active_row_filters(
                metrics,
                dimensions,
                filters,
                user_attributes,
                segments=segments,
                base_model=base_model,
            ):
                use_preaggregations = False

        generator = SQLGenerator(
            self.graph,
            dialect=dialect or self.dialect,
            preagg_database=self.preagg_database,
            preagg_schema=self.preagg_schema,
            timezone=timezone,
            allow_non_additive_unsafe=self.allow_non_additive_unsafe,
            enforce_visibility=self.enforce_visibility,
            base_model=base_model,
        )

        return generator.generate(
            metrics=metrics,
            dimensions=dimensions,
            filters=filters,
            segments=segments,
            order_by=order_by,
            limit=limit,
            offset=offset,
            ungrouped=ungrouped,
            parameters=parameters,
            use_preaggregations=use_preaggregations,
            aliases=aliases,
            with_totals=with_totals,
            user_attributes=user_attributes,
        )

    def _security_participating_models(
        self,
        metrics: list[str] | None,
        dimensions: list[str] | None,
        filters: list[str] | None,
        segments: list[str] | None = None,
        base_model: str | None = None,
    ) -> set[str]:
        """Resolve the full participating-model set (base + joined + intermediate) for a query.

        Delegates to the SQLGenerator so this set matches exactly what the generator's
        ``_enforce_security`` iterates over. Segments are named filters on a model, so a
        ``model.segment`` reference also makes that model participate.
        """
        from sqlctx.sql.generator import SQLGenerator

        generator = SQLGenerator(self.graph, dialect=self.dialect, base_model=base_model)
        model_names = list(generator._find_required_models(metrics or [], dimensions or [], filters or []))
        if base_model and base_model not in model_names:
            model_names.append(base_model)
        for segment_ref in segments or []:
            if "." in segment_ref:
                seg_model = segment_ref.split(".", 1)[0]
                if seg_model not in model_names:
                    model_names.append(seg_model)
        if not model_names:
            return set()
        return generator._participating_models(model_names)

    def _resolve_model_for_policy(self, model_name: str) -> Model | None:
        try:
            return self.graph.get_model(model_name)
        except (KeyError, ValueError):
            return None

    def _query_touches_secured_model(
        self,
        metrics: list[str] | None,
        dimensions: list[str] | None,
        filters: list[str] | None,
        segments: list[str] | None = None,
        base_model: str | None = None,
    ) -> bool:
        """Whether any participating model declares a security policy."""
        for model_name in self._security_participating_models(
            metrics, dimensions, filters, segments=segments, base_model=base_model
        ):
            model = self._resolve_model_for_policy(model_name)
            if model is not None and model.security is not None:
                return True
        return False

    def _query_touches_invariant_model(
        self,
        metrics: list[str] | None,
        dimensions: list[str] | None,
        filters: list[str] | None,
        segments: list[str] | None = None,
        base_model: str | None = None,
    ) -> bool:
        """Whether any participating model declares an invariant row scope."""
        for model_name in self._security_participating_models(
            metrics, dimensions, filters, segments=segments, base_model=base_model
        ):
            model = self._resolve_model_for_policy(model_name)
            if model is not None and model.invariant_filters:
                return True
        return False

    def _query_has_active_row_filters(
        self,
        metrics: list[str] | None,
        dimensions: list[str] | None,
        filters: list[str] | None,
        user_attributes: dict | None,
        segments: list[str] | None = None,
        base_model: str | None = None,
    ) -> bool:
        """Whether any participating model contributes at least one row filter for this query.

        Used to disable pre-aggregation routing: a rollup is materialized without the per-user
        row filter, so serving a filtered query from it would leak unfiltered rows.
        """
        if user_attributes is None:
            # Deny-by-default handles the secured-model case; without attributes there is no
            # rendered row filter to worry about here.
            return False
        for model_name in self._security_participating_models(
            metrics, dimensions, filters, segments=segments, base_model=base_model
        ):
            model = self._resolve_model_for_policy(model_name)
            if model is not None and model.security is not None and model.security.row_filters:
                return True
        return False

    def _field_is_public(self, model_name: str, field_name: str) -> bool:
        """Return whether ``model.field`` is public. Unknown fields are treated as public
        (they are not a hidden definition being leaked)."""
        model = self.graph.models.get(model_name)
        if model is None:
            return True
        dimension = model.get_dimension(field_name)
        if dimension is not None:
            return dimension.public
        metric_obj = model.get_metric(field_name)
        if metric_obj is not None:
            return metric_obj.public
        return True

    def _enforce_visibility_for_query(
        self,
        metrics: list[str] | None,
        dimensions: list[str] | None,
        filters: list[str] | None = None,
        order_by: list[str] | None = None,
        segments: list[str] | None = None,
    ) -> None:
        """Reject requests that reference non-public fields when enforce_visibility is set.

        Covers projected metrics/dimensions AND fields referenced only in ``filters`` or
        ``order_by`` -- otherwise a hidden field could be used as an information-disclosure
        oracle (e.g. ``filters=["orders.margin > 100"]`` or ``order_by=["orders.margin"]``
        against a ``public=False`` column).

        Raises:
            SecurityError: If a referenced field's owning definition has ``public=False``.
        """
        from sqlctx.core.security import enforce_field_visibility

        enforce_field_visibility(self.graph, metrics, dimensions, filters, order_by, segments)

    def _compile_with_rust(
        self,
        metrics: list[str] | None,
        dimensions: list[str] | None,
        filters: list[str] | None,
        segments: list[str] | None,
        order_by: list[str] | None,
        limit: int | None,
        offset: int | None,
        dialect: str | None,
        ungrouped: bool,
        parameters: dict[str, Any] | None,
        use_preaggregations: bool,
        aliases: dict[str, str] | None,
        user_attributes: dict[str, Any] | None = None,
        base_model: str | None = None,
        table_calculations: list[str] | None = None,
        timezone: str | None = None,
        with_totals: bool = False,
        prepared: PreparedGraph | None = None,
    ) -> str | None:
        if not self._rust_module:
            if self._rust_no_fallback or self._strict_rust_sql_generator_entrypoint:
                raise RustBackendUnavailableError("Rust SQL generator backend is not initialized")
            self.last_engine_selection = {"engine": "python", "reason": "Rust backend is not initialized"}
            return None
        # QueryInput defaults absent collections to empty and optional fields
        # to None. Preserve explicit zero limits and empty user contexts.
        payload: dict[str, Any] = {
            "metrics": metrics or [],
            "dimensions": dimensions or [],
            "use_preaggregations": bool(use_preaggregations),
            "preagg_database": self.preagg_database,
            "preagg_schema": self.preagg_schema,
            "dialect": dialect or self.dialect,
        }
        if base_model is not None:
            payload["consumption_base_model"] = base_model
        if table_calculations:
            payload["table_calculations"] = table_calculations
        if filters:
            payload["filters"] = list(filters)
        if parameters:
            payload["parameter_values"] = parameters
        if segments:
            payload["segments"] = segments
        if order_by:
            payload["order_by"] = order_by
        if aliases:
            payload["aliases"] = aliases
        if timezone is not None:
            payload["timezone"] = timezone
        if with_totals is not False:
            payload["with_totals"] = with_totals
        if limit is not None:
            payload["limit"] = limit
        if offset is not None:
            payload["offset"] = offset
        if ungrouped is not False:
            payload["ungrouped"] = ungrouped
        if user_attributes is not None:
            payload["user_attributes"] = user_attributes
        if self.enforce_visibility is not False:
            payload["enforce_visibility"] = self.enforce_visibility
        if self.allow_non_additive_unsafe:
            payload["allow_non_additive_unsafe"] = True

        try:
            from sqlctx.rust_bridge import compile_semantic_input

            # The adapter selects output/query syntax, not model-expression syntax.
            sql = compile_semantic_input(
                self.graph,
                payload,
                input_dialect="duckdb" if self.dialect == "postgres" else self.dialect,
                rust_module=self._rust_module,
                **({"prepared": prepared} if prepared is not None else {}),
                **({"query_dialect": "postgres"} if self.dialect == "postgres" else {}),
            )
            if not sql.strip():
                raise ValueError("Rust SQL generator returned empty SQL")

            if "-- sqlctx:" not in sql:
                # Older extensions do not emit their own query-log metadata.
                from sqlctx.sql.generator import SQLGenerator

                generator = SQLGenerator(
                    self.graph,
                    dialect=dialect or self.dialect,
                    preagg_database=self.preagg_database,
                    preagg_schema=self.preagg_schema,
                    base_model=base_model,
                )
                segment_filters = generator._resolve_segments(segments or [])
                all_filters = list(filters or []) + segment_filters
                model_names = generator._find_required_models(metrics or [], dimensions or [], all_filters)
                comment = generator._generate_instrumentation_comment(
                    model_names, metrics or [], dimensions or [], used_preagg=False
                )
                sql = sql + "\n" + comment

            return sql
        except (RustBackendUnavailableError, UnsupportedSemanticFeaturesError) as exc:
            if self._rust_no_fallback or self._strict_rust_sql_generator_entrypoint:
                raise
            self.last_engine_selection = {"engine": "python", "reason": str(exc)}
            return None

    def _apply_post_process(self, inner_sql: str, post_process: str | None) -> str:
        if post_process is not None:
            if "{inner}" not in post_process:
                raise ValueError("post_process must contain a {inner} placeholder")

            # Strip sqlctx instrumentation comment
            stripped = inner_sql.rstrip()
            last_line = stripped.split("\n")[-1].strip()
            if last_line.startswith("-- sqlctx:"):
                stripped = "\n".join(stripped.split("\n")[:-1])

            # Inner SQL (including any CTEs) is placed directly in the
            # subquery position. CTEs inside subqueries are valid SQL in
            # all target databases and naturally scoped, avoiding name
            # collisions with CTEs in the post_process SQL.
            # Native compilation can leave a routing marker (or source SQL can
            # end in a line comment). Terminate it before the wrapper's closing
            # parenthesis, preserving the SQL and its comments verbatim.
            return post_process.replace("{inner}", stripped + "\n")

        return inner_sql

    def explain(
        self,
        metrics: list[str] | None = None,
        dimensions: list[str] | None = None,
        filters: list[str] | None = None,
        segments: list[str] | None = None,
        order_by: list[str] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        dialect: str | None = None,
        ungrouped: bool = False,
        parameters: dict[str, Any] | None = None,
        use_preaggregations: bool | None = None,
    ):
        """Explain query routing, showing whether pre-aggregations are used and why.

        Same parameters as compile(). Returns a QueryPlan with structured
        information about the routing decision and per-candidate check details.

        Example::

            plan = layer.explain(
                metrics=["events.event_count"],
                dimensions=["events.event_type"],
            )
            print(plan)
        """
        query: dict[str, Any] = {
            "metrics": metrics,
            "dimensions": dimensions,
            "filters": filters,
            "segments": segments,
            "order_by": order_by,
            "limit": limit,
            "offset": offset,
            "dialect": dialect,
            "ungrouped": ungrouped,
            "parameters": parameters,
            "use_preaggregations": use_preaggregations,
        }
        if self._native_active:
            from sqlctx.core.native_explain import explain_native

            return explain_native(self, query)
        return self._explain_python(self.compile(**query), query)

    @authoring_engine("python")
    def _explain_python(self, sql: str, query: dict[str, Any]):
        """Explain Python's routing for the SQL already compiled by this request."""
        from sqlctx.core.preagg_matcher import PreAggregationMatcher
        from sqlctx.core.query_plan import QueryPlan
        from sqlctx.sql.generator import SQLGenerator

        metrics = query["metrics"] or []
        dimensions = query["dimensions"] or []
        filters = list(query["filters"] or [])
        segments = query["segments"] or []
        ungrouped = query["ungrouped"]
        use_preaggregations = query["use_preaggregations"]
        use_preaggs = use_preaggregations if use_preaggregations is not None else self.use_preaggregations

        generator = SQLGenerator(
            self.graph,
            dialect=query["dialect"] or self.dialect,
            preagg_database=self.preagg_database,
            preagg_schema=self.preagg_schema,
        )
        segment_filters = generator._resolve_segments(segments)
        all_filters = filters + segment_filters
        model_names = generator._find_required_models(metrics, dimensions, all_filters)

        # Strip model prefixes from metrics and dimensions for matcher
        bare_metrics = []
        for m in metrics:
            bare_metrics.append(m.split(".", 1)[1] if "." in m else m)

        bare_dims = []
        time_granularities: dict[str, list[str | None]] = {}
        for d in dimensions:
            dim_name = d.split(".", 1)[1] if "." in d else d
            # Check for granularity suffix (e.g., "order_date__month")
            if "__" in dim_name:
                base, gran = dim_name.rsplit("__", 1)
                bare_dims.append(base)
                time_granularities.setdefault(base, []).append(gran)
            else:
                bare_dims.append(dim_name)
                time_granularities.setdefault(dim_name, []).append(None)

        bare_filters = []
        for f in all_filters:
            for mn in model_names:
                f = f.replace(f"{mn}.", "")
                f = f.replace(f"{mn}_cte.", "")
            bare_filters.append(f)

        # Check preconditions for preagg routing
        if not use_preaggs:
            return QueryPlan(
                sql=sql,
                model=model_names[0] if model_names else None,
                metrics=bare_metrics,
                dimensions=bare_dims,
                used_preaggregation=False,
                routing_reason="pre-aggregations not enabled (use_preaggregations=False)",
            )

        if len(model_names) != 1:
            return QueryPlan(
                sql=sql,
                model=None,
                metrics=bare_metrics,
                dimensions=bare_dims,
                used_preaggregation=False,
                routing_reason=f"multi-model query ({', '.join(sorted(model_names))}), preaggs only work for single-model queries",
            )

        model_name = model_names[0]
        try:
            model = self.get_model(model_name)
        except KeyError:
            return QueryPlan(
                sql=sql,
                model=model_name,
                metrics=bare_metrics,
                dimensions=bare_dims,
                used_preaggregation=False,
                routing_reason=f"model '{model_name}' not found",
            )

        if not model.pre_aggregations:
            return QueryPlan(
                sql=sql,
                model=model_name,
                metrics=bare_metrics,
                dimensions=bare_dims,
                used_preaggregation=False,
                routing_reason="model has no pre-aggregations defined",
            )

        # Run the matcher explanation
        matcher = PreAggregationMatcher(model, dialect=query["dialect"] or self.dialect)
        candidates = matcher.explain_matching(
            metrics=bare_metrics,
            dimensions=bare_dims,
            time_granularities=time_granularities,
            filters=bare_filters,
        )

        if ungrouped:
            # Drill-to-detail can only be served from a rollup that stores the
            # full primary key (rows are unique) and only for metrics whose raw
            # column is the per-row value. Mirror the routing gate in
            # _try_use_preaggregation so explain reflects actual routing.
            non_derivable = [
                m
                for m in bare_metrics
                if (metric := model.get_metric(m)) is None
                or metric.type in {"ratio", "derived"}
                or metric.agg in {"avg", "count_distinct", "approx_count_distinct"}
            ]
            if non_derivable:
                return QueryPlan(
                    sql=sql,
                    model=model_name,
                    metrics=bare_metrics,
                    dimensions=bare_dims,
                    used_preaggregation=False,
                    routing_reason=(
                        f"ungrouped query, metric(s) {', '.join(non_derivable)} are not derivable from stored rows"
                    ),
                    candidates=candidates,
                )
            pk_columns = set(model.primary_key_columns)
            for candidate in candidates:
                preagg = next((p for p in model.pre_aggregations if p.name == candidate.name), None)
                if candidate.selected and (
                    not pk_columns or preagg is None or not pk_columns.issubset(set(preagg.dimensions or []))
                ):
                    candidate.selected = False
            if not any(c.selected for c in candidates):
                reason = (
                    "ungrouped query, model has no declared primary key for unique rows"
                    if not pk_columns
                    else "ungrouped query, no rollup carries the primary key for unique rows"
                )
                return QueryPlan(
                    sql=sql,
                    model=model_name,
                    metrics=bare_metrics,
                    dimensions=bare_dims,
                    used_preaggregation=False,
                    routing_reason=reason,
                    candidates=candidates,
                )

        selected = next((c for c in candidates if c.selected), None)
        if selected:
            return QueryPlan(
                sql=sql,
                model=model_name,
                metrics=bare_metrics,
                dimensions=bare_dims,
                used_preaggregation=True,
                selected_preagg=selected.name,
                routing_reason=f"matched '{selected.name}' (score: {selected.score})",
                candidates=candidates,
            )
        else:
            return QueryPlan(
                sql=sql,
                model=model_name,
                metrics=bare_metrics,
                dimensions=bare_dims,
                used_preaggregation=False,
                routing_reason="no pre-aggregation matched the query",
                candidates=candidates,
            )

    def get_model(self, name: str) -> Model:
        """Get model by name.

        Args:
            name: Model name

        Returns:
            Model instance
        """
        return self.graph.get_model(name)

    def get_metric(self, name: str) -> Metric:
        """Get measure by name.

        Args:
            name: Metric name

        Returns:
            Measure instance
        """
        return self.graph.get_metric(name)

    def list_models(self) -> list[str]:
        """List all model names.

        Returns:
            List of model names
        """
        return list(self.graph.models.keys())

    def list_metrics(self) -> list[str]:
        """List all metric names.

        Returns:
            List of metric names
        """
        return list(self.graph.metrics.keys())

    def get_catalog_metadata(self, schema: str = "public") -> dict:
        """Export semantic layer as Postgres-compatible catalog metadata.

        Returns metadata that can be used to populate information_schema
        and pg_catalog tables, enabling Postgres protocol compatibility.

        Similar to Cube.dev's SQL API, this exposes:
        - Models as tables in information_schema.tables
        - Dimensions and metrics as columns in information_schema.columns
        - Relationships as foreign keys in table_constraints

        Args:
            schema: Schema name to use (default: 'public')

        Returns:
            Dictionary containing:
            - tables: List of table metadata
            - columns: List of column metadata
            - constraints: List of constraint metadata
            - key_column_usage: Foreign key column mappings

        Example:
            >>> catalog = layer.get_catalog_metadata()
            >>> # Use for Postgres wire protocol
            >>> for table in catalog['tables']:
            ...     print(f"{table['table_name']}: {len([c for c in catalog['columns'] if c['table_name'] == table['table_name']])} columns")
        """
        from sqlctx.core.catalog import get_catalog_metadata

        return get_catalog_metadata(self.graph, schema=schema, enforce_visibility=self.enforce_visibility)

    @classmethod
    def from_catalog(
        cls,
        catalog,
        *,
        scope_id: str | None = None,
        connection: str | BaseDatabaseAdapter = "duckdb:///:memory:",  # type: ignore # noqa: F821
        dialect: str | None = None,
        allow_invalid: bool = False,
        **layer_options,
    ) -> SemanticLayer:
        """Bind a layer to one explicitly resolved compiled semantic scope.

        A catalog never merges namespaces. Omitting ``scope_id`` is accepted
        only when the catalog contains exactly one scope. The compiled target
        dialect must match the runtime connection dialect so a projection can
        never be executed against a different backend by accident.
        """
        from sqlctx.core.semantic_catalog import SemanticCatalog

        if not isinstance(catalog, SemanticCatalog):
            raise TypeError("catalog must be a SemanticCatalog")

        compiled_scope = catalog.resolve_scope(scope_id)
        if not compiled_scope.valid and not allow_invalid:
            raise ValueError(
                f"Compiled semantic scope '{compiled_scope.scope_id}' contains validation errors; "
                "pass allow_invalid=True only for an explicit permissive/unsafe runtime binding"
            )

        # Defer registry mutation until the catalog binding and dialect guard
        # have both succeeded. Constructing with the caller's default
        # ``auto_register=True`` would otherwise leave a rejected layer as the
        # current layer when target/runtime dialects do not match.
        auto_register = layer_options.pop("auto_register", True)
        layer = cls(connection=connection, dialect=dialect, auto_register=False, **layer_options)

        normalized_target = cls._normalize_catalog_dialect(compiled_scope.target_dialect)
        normalized_runtime = cls._normalize_catalog_dialect(layer.dialect)
        if normalized_target != normalized_runtime:
            close_adapter = getattr(layer.adapter, "close", None)
            if close_adapter:
                close_adapter()
            raise ValueError(
                f"Compiled semantic scope '{compiled_scope.scope_id}' targets "
                f"'{compiled_scope.target_dialect}', but the runtime dialect is '{layer.dialect}'"
            )

        layer.catalog = catalog
        layer.compiled_scope = compiled_scope
        # Runtime layers receive isolated clones. Query-time or user mutation
        # in one layer must not mutate the compiled catalog or another layer.
        layer.graph = compiled_scope.clone_runtime()
        if auto_register:
            from .registry import set_current_layer

            layer._registration_token = set_current_layer(layer)
        return layer

    @staticmethod
    def _normalize_catalog_dialect(dialect: str) -> str:
        normalized = dialect.strip().lower().replace("-", "_")
        aliases = {
            "postgresql": "postgres",
            "google_bigquery": "bigquery",
        }
        return aliases.get(normalized, normalized)

    @classmethod
    def from_yaml(
        cls,
        path: str | Path,
        connection: str | BaseDatabaseAdapter | None = None,  # type: ignore # noqa: F821
    ) -> SemanticLayer:
        """Load semantic layer from a native YAML or standalone TMDL file.

        Args:
            path: Path to YAML, SQL, or standalone TMDL file
            connection: Database connection string, adapter instance, or None
                (overrides connection in YAML file). Pass an adapter instance
                when your model files don't include connection config, e.g.:
                ``SemanticLayer.from_yaml("models.yaml", connection=ADBCAdapter(...))``

        Returns:
            SemanticLayer instance
        """
        path_obj = Path(path)
        if path_obj.suffix.lower() == ".tmdl":
            from sqlctx.adapters.tmdl import TMDLAdapter

            graph = TMDLAdapter().parse(path)
        else:
            import yaml

            from sqlctx.adapters.sqlctx import SqlctxAdapter, substitute_env_vars

            adapter = SqlctxAdapter()
            graph = adapter.parse(path)
            cls._mark_loaded_file_source(graph, source_format="sqlctx", source_file=path_obj.name)

            # If connection not provided as parameter, try to read from YAML file
            # (skip for .sql files which may have multi-document YAML frontmatter)
            if connection is None and path_obj.suffix in (".yml", ".yaml"):
                with open(path) as f:
                    content = f.read()
                # Substitute environment variables
                content = substitute_env_vars(content)
                data = yaml.safe_load(content)
                if data and "connection" in data:
                    connection = data["connection"]

        # Convert dict-style connection config to URL string
        if isinstance(connection, dict):
            connection = cls._connection_dict_to_url(connection)

        # Create layer with connection (or use default if still None)
        if connection:
            layer = cls(connection=connection)
        else:
            layer = cls()
        layer.graph = graph

        return layer

    @staticmethod
    def _mark_loaded_file_source(graph, *, source_format: str, source_file: str) -> None:
        for model in graph.models.values():
            if not hasattr(model, "_source_format"):
                model._source_format = source_format
            if not hasattr(model, "_source_file"):
                model._source_file = source_file
        for metric in graph.metrics.values():
            if not hasattr(metric, "_source_format"):
                metric._source_format = source_format
            if not hasattr(metric, "_source_file"):
                metric._source_file = source_file

    @staticmethod
    def _connection_dict_to_url(config: dict) -> str:
        """Convert dict-style connection config to URL string.

        Supports YAML connection configurations like:
            connection:
              type: duckdb
              path: data/warehouse.db

            connection:
              type: postgres
              host: localhost
              port: 5432
              database: mydb
              user: myuser
              password: mypass

            connection:
              type: adbc
              driver: postgresql
              uri: postgresql://localhost/mydb

            connection:
              type: adbc
              driver: snowflake
              account: myaccount
              database: mydb

        Args:
            config: Connection configuration dictionary

        Returns:
            Connection URL string
        """
        from urllib.parse import quote, urlencode

        def quote_userinfo(value) -> str:
            return quote(str(value), safe="")

        conn_type = config.get("type", "duckdb").lower()

        if conn_type == "duckdb":
            path = config.get("path", ":memory:")
            if path.startswith("md:"):
                return f"duckdb://{path}"
            return f"duckdb:///{path}"

        elif conn_type in ("postgres", "postgresql"):
            host = config.get("host", "localhost")
            port = config.get("port", 5432)
            database = config.get("database", "postgres")
            user = config.get("user", "")
            password = config.get("password", "")

            if user and password:
                return f"postgres://{quote_userinfo(user)}:{quote_userinfo(password)}@{host}:{port}/{database}"
            elif user:
                return f"postgres://{quote_userinfo(user)}@{host}:{port}/{database}"
            else:
                return f"postgres://{host}:{port}/{database}"

        elif conn_type == "bigquery":
            project = config.get("project")
            dataset = config.get("dataset", "")
            if project:
                return f"bigquery://{project}/{dataset}"
            raise ValueError("BigQuery connection requires 'project' field")

        elif conn_type == "snowflake":
            account = config.get("account")
            user = config.get("user", "")
            password = config.get("password", "")
            database = config.get("database", "")
            schema = config.get("schema", "")

            if not account:
                raise ValueError("Snowflake connection requires 'account' field")

            path = f"/{database}" if database else ""
            if schema:
                path += f"/{schema}"

            if user and password:
                return f"snowflake://{quote_userinfo(user)}:{quote_userinfo(password)}@{account}{path}"
            elif user:
                return f"snowflake://{quote_userinfo(user)}@{account}{path}"
            else:
                return f"snowflake://{account}{path}"

        elif conn_type == "clickhouse":
            host = config.get("host", "localhost")
            port = config.get("port", 8123)
            database = config.get("database", "default")
            user = config.get("user", "")
            password = config.get("password", "")

            if user and password:
                return f"clickhouse://{quote_userinfo(user)}:{quote_userinfo(password)}@{host}:{port}/{database}"
            elif user:
                return f"clickhouse://{quote_userinfo(user)}@{host}:{port}/{database}"
            else:
                return f"clickhouse://{host}:{port}/{database}"

        elif conn_type == "databricks":
            server = config.get("server") or config.get("host")
            http_path = config.get("http_path")
            token = config.get("token", "")

            if not server:
                raise ValueError("Databricks connection requires 'server' or 'host' field")
            if not http_path:
                raise ValueError("Databricks connection requires 'http_path' field")

            return f"databricks://{quote_userinfo(token)}@{server}/{http_path}"

        elif conn_type == "spark":
            host = config.get("host", "localhost")
            port = config.get("port", 10000)
            database = config.get("database", "default")
            return f"spark://{host}:{port}/{database}"

        elif conn_type == "adbc":
            # ADBC connection: driver + optional uri + optional params
            driver = config.get("driver")
            if not driver:
                raise ValueError("ADBC connection requires 'driver' field")

            uri = config.get("uri")

            # Build query params from remaining fields
            params = {k: v for k, v in config.items() if k not in ("type", "driver", "uri")}

            if uri:
                params["uri"] = uri

            if params:
                return f"adbc://{driver}?{urlencode(params)}"
            return f"adbc://{driver}"

        else:
            raise ValueError(
                f"Unknown connection type: {conn_type}. "
                "Supported: duckdb, postgres, bigquery, snowflake, clickhouse, databricks, spark, adbc"
            )

    def _validate_yardstick_join(self, query: str) -> None:
        if self.dialect != "duckdb" or not re.search(r"\b(?:aggregate|visible)\b", query, re.I):
            return
        if not any("yardstick" in (model.metadata or {}) for model in self.graph.models.values()):
            return
        from sqlctx.core.transport_security import controls_are_active
        from sqlctx.db.duckdb import DuckDBAdapter
        from sqlctx.sql.yardstick_catalog import validate_join_replay

        if isinstance(self.adapter, DuckDBAdapter) and not controls_are_active(self):
            validate_join_replay(self.adapter, self.graph, query)

    def sql(self, query: str, *, user_attributes: dict | None = None):
        """Execute a SQL query against the semantic layer.

        Rewrites the SQL to use semantic layer metrics/dimensions and executes it.

        Args:
            query: SQL query like "SELECT revenue, status FROM orders WHERE status = 'completed'"
            user_attributes: Per-request attributes used for model access gates and row filters.
                A secured model is denied when this is omitted.

        Returns:
            DuckDB relation object (can convert to DataFrame with .df() or .to_df())

        Raises:
            ValueError: If SQL cannot be rewritten

        Example:
            >>> layer.sql("SELECT orders.revenue, orders.status FROM orders WHERE orders.status = 'completed'")
        """
        from sqlctx.core.transport_security import rewrite_transport_sql
        from sqlctx.sql.native_rewrite import yardstick_warnings_may_apply
        from sqlctx.sql.ossie_views import execute_ossie_view_ddl

        handled, result = execute_ossie_view_ddl(self, query, user_attributes=user_attributes)
        if handled:
            return result

        self._validate_yardstick_join(query)

        # Recompile warning-sensitive queries so changing a warnings policy also
        # applies to repeated SQL, rather than silently returning cached rewrites.
        use_cache = user_attributes is None and not yardstick_warnings_may_apply(self.graph, query)
        cache_key = (
            getattr(self.graph, "_version", 0),
            self._generation,
            # Policy/rollup lists can be assigned or mutated without a graph version
            # change. A cached rewrite must still satisfy the current obligations.
            tuple(
                (
                    name,
                    tuple(model.required_filters),
                    tuple(model.required_filters_or_groups),
                    tuple(model.invariant_filters),
                    (model.security.access, tuple(model.security.row_filters)) if model.security is not None else None,
                    tuple(
                        (
                            p.name,
                            p.type,
                            tuple(p.measures or ()),
                            tuple(p.dimensions or ()),
                            p.time_dimension,
                            p.granularity,
                            p._partial_build,
                            tuple(p.rollups or ()),
                            p.build_range_start,
                            p.build_range_end,
                            p.union_with_source_data,
                        )
                        for p in model.pre_aggregations
                    ),
                )
                for name, model in self.graph.models.items()
            ),
            self.dialect,
            self.use_preaggregations,
            self.preagg_strict,
            self.preagg_database,
            self.preagg_schema,
            self.default_limit,
            self.max_limit,
            self.enforce_visibility,
            self.allow_non_additive_unsafe,
            self._explicit_engine,
            self._use_rust_sql_generator,
            self._rust_no_fallback,
            os.getenv("SQLCTX_RS_REWRITER", "0"),
            os.getenv("SQLCTX_RS_NO_FALLBACK", "0"),
            query,
        )
        cached = None
        if use_cache:
            with self._sql_rewrite_cache_lock:
                cached = self._sql_rewrite_cache.get(cache_key)
                if cached is not None:
                    self._sql_rewrite_cache.move_to_end(cache_key)
        if cached is not None:
            rewritten_sql, selection = cached
            self.last_engine_selection = dict(selection) if selection is not None else None
        else:
            rewritten_sql = rewrite_transport_sql(
                self,
                query,
                user_attributes=user_attributes,
                transport="SemanticLayer.sql()",
                freeze_current_time=False,
            )
            if use_cache:
                selection = dict(self.last_engine_selection) if self.last_engine_selection is not None else None
                with self._sql_rewrite_cache_lock:
                    self._sql_rewrite_cache[cache_key] = (rewritten_sql, selection)
                    self._sql_rewrite_cache.move_to_end(cache_key)
                    while len(self._sql_rewrite_cache) > self._sql_rewrite_cache_limit:
                        self._sql_rewrite_cache.popitem(last=False)
        # The cache holds unfrozen SQL; each execution freezes its own instant.
        rewritten_sql = self._freeze_current_time_sql(rewritten_sql)

        def recompile_raw():
            return rewrite_transport_sql(
                self,
                query,
                user_attributes=user_attributes,
                transport="SemanticLayer.sql()",
                use_preaggregations=False,
            )

        return self._execute_with_preagg_fallback(
            rewritten_sql,
            recompile_raw,
            use_preaggs=self.use_preaggregations,
            strict=self.preagg_strict,
            used_preagg=self._uses_preagg(rewritten_sql, source_sql=query),
        )

    def explain_sql(self, query: str, strict: bool = True):
        """Explain semantic SQL rewrite planning without executing the query.

        Args:
            query: SQL query like "SELECT orders.revenue, orders.status FROM orders"
            strict: If True, raise errors for invalid SQL or unsupported rewrites.
                    If False, return a passthrough explanation when possible.

        Returns:
            RewriteExplanation with the chosen plan, candidate plans, and rewritten SQL.
        """
        from sqlctx.core.transport_security import explain_transport_sql

        return explain_transport_sql(self, query, strict=strict)

    def to_yaml(self, path: str | Path) -> None:
        """Export semantic layer to native YAML file.

        Args:
            path: Output file path
        """
        from sqlctx.adapters.sqlctx import SqlctxAdapter

        adapter = SqlctxAdapter()
        adapter.export(self.graph, path)
