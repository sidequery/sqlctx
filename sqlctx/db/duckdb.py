"""DuckDB database adapter."""

import math
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import duckdb

from sqlctx.db.base import BaseDatabaseAdapter, redact_url, validate_identifier

# Safe DuckDB configuration options permitted from untrusted connection URLs.
# Dangerous extension/filesystem options (allow_unsigned_extensions,
# custom_extension_repository, autoinstall_known_extensions, etc.) are rejected.
_SAFE_URL_CONFIG_KEYS = frozenset(
    {
        "access_mode",
        "default_null_order",
        "default_order",
        "enable_external_access",
        "enable_object_cache",
        "enable_progress_bar",
        "lock_configuration",
        "max_memory",
        "memory_limit",
        "preserve_insertion_order",
        "temp_directory",
        "threads",
        "timezone",
    }
)


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class _SessionCursor:
    """Independent handle with lazy session setup covered by transport deadlines."""

    def __init__(self, cursor, initialize):
        self._cursor = cursor
        self._initialize = initialize
        self._init_failed = False

    def __getattr__(self, name):
        return getattr(self._cursor, name)

    def __enter__(self):
        self._cursor.__enter__()
        return self

    def __exit__(self, *args):
        return self._cursor.__exit__(*args)

    def _ensure_initialized(self):
        if self._init_failed:
            raise RuntimeError("DuckDB cursor session initialization previously failed")
        if self._initialize is not None:
            init_fn = self._initialize
            try:
                init_fn(self._cursor)
            except BaseException:
                # Never retry or run queries on a partially initialized cursor
                # (earlier temp tables/settings may already have been applied).
                self._init_failed = True
                self._initialize = None
                raise
            self._initialize = None

    def execute(self, *args, **kwargs):
        self._ensure_initialized()
        return self._cursor.execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        self._ensure_initialized()
        return self._cursor.executemany(*args, **kwargs)


class DuckDBAdapter(BaseDatabaseAdapter):
    """DuckDB database adapter.

    Wraps DuckDB connection to provide unified adapter interface.
    """

    def __init__(
        self,
        path: str = ":memory:",
        read_only: bool = False,
        config: dict[str, Any] | None = None,
        init_sql: list[str] | None = None,
        *,
        enable_external_access: bool = True,
    ):
        """Initialize DuckDB adapter.

        Args:
            path: Database file path or ":memory:" for in-memory database
            read_only: Open database in read-only mode
            config: DuckDB configuration options
            init_sql: SQL statements to run immediately after connecting
                (e.g., loading extensions, attaching catalogs, creating secrets)
            enable_external_access: When False, disables DuckDB file/network/env
                external access after running init_sql (recommended for servers)
        """
        effective_config = dict(config) if config is not None else None
        if not enable_external_access and not init_sql:
            effective_config = dict(effective_config or {})
            effective_config["enable_external_access"] = False

        if not read_only and effective_config is None:
            self.conn = duckdb.connect(path)
        elif effective_config is None:
            self.conn = duckdb.connect(path, read_only=read_only)
        else:
            self.conn = duckdb.connect(path, read_only=read_only, config=effective_config)

        self._session_settings = []
        self._session_tables = []
        self._session_views = []
        self._session_database = None
        try:
            if init_sql:
                for stmt in init_sql:
                    self.conn.execute(stmt)
                if not enable_external_access:
                    self.conn.execute("SET enable_external_access = false")

            if init_sql or effective_config or not enable_external_access:
                self._capture_session()
        except BaseException:
            try:
                self.conn.close()
            except Exception:
                pass
            raise

    def _capture_session(self) -> None:
        """Snapshot configured settings, temporary tables and views.

        DuckDB cursors share attached catalogs and persistent objects, but not
        settings or temporary objects. Capture initialization once, before any
        request can use the parent connection. Temporary data stays in memory
        and requires no optional Arrow dependency. This captures initialization,
        not later mutations or other session objects such as temporary macros.
        """
        with self.conn.cursor() as baseline:
            defaults = dict(baseline.execute("SELECT name, value FROM duckdb_settings()").fetchall())
        self._session_settings = [
            (name, value)
            for name, value in self.conn.execute("SELECT name, value FROM duckdb_settings()").fetchall()
            if value != defaults.get(name) and name != "schema"
        ]
        self._session_database = self.conn.execute("SELECT current_database()").fetchone()[0]
        tables = self.conn.execute(
            "SELECT table_oid, schema_name, table_name, sql FROM duckdb_tables() WHERE temporary ORDER BY table_oid"
        ).fetchall()
        for oid, schema_name, name, ddl in tables:
            schema_ident = _quote_identifier(schema_name or "main")
            table = f"temp.{schema_ident}.{_quote_identifier(name)}"
            # DuckDB's column catalogs expose generated expressions as defaults,
            # without a generated-column flag. Ask DuckDB's own binder which
            # of those columns accept inserts, without executing an insert.
            columns = []
            for column, default in self.conn.execute(
                "SELECT column_name, column_default FROM duckdb_columns() WHERE table_oid = ? ORDER BY column_index",
                [oid],
            ).fetchall():
                quoted = _quote_identifier(column)
                if default is not None:
                    try:
                        self.conn.execute(f"EXPLAIN INSERT INTO {table} ({quoted}) VALUES (DEFAULT)")
                    except duckdb.BinderException as exc:
                        if "generated column" in str(exc).lower():
                            continue
                        raise
                columns.append(quoted)
            if not columns:
                # A temp table whose columns are all generated has no insertable columns.
                self._session_tables.append((table, ddl, "", []))
                continue
            column_sql = ", ".join(columns)
            rows = self.conn.execute(f"SELECT {column_sql} FROM {table}").fetchall()
            self._session_tables.append((table, ddl, column_sql, rows))
        self._session_views = [
            row[0]
            for row in self.conn.execute(
                "SELECT sql FROM duckdb_views() WHERE temporary AND NOT internal ORDER BY view_oid"
            ).fetchall()
        ]

    def _initialize_cursor(self, cursor) -> None:
        if self._session_database is not None:
            cursor.execute(f"USE {_quote_identifier(self._session_database)}")
        for name, value in self._session_settings:
            cursor.execute(f"SET {_quote_identifier(name)} = ?", [value])
        for table, ddl, column_sql, rows in self._session_tables:
            cursor.execute(ddl)
            if rows and column_sql:
                placeholders = ", ".join("?" for _ in rows[0])
                cursor.executemany(f"INSERT INTO {table} ({column_sql}) VALUES ({placeholders})", rows)
        for ddl in self._session_views:
            cursor.execute(ddl)

    def cursor(self) -> Any:
        """Return an independent DuckDB cursor for concurrent reads.

        In duckdb-python, ``conn.cursor()`` creates a new connection that shares
        the same underlying database. This is the sanctioned pattern for
        multithreaded reads: each thread gets its own handle, so concurrent
        ``execute`` calls do not serialize on a single connection. The returned
        cursor restores configured session settings and temporary data lazily,
        so transport deadlines also cover setup. It exposes ``execute`` returning
        a relation with ``fetch_record_batch``
        and ``fetchone``, matching the result API used across the codebase.
        """
        cursor = self.conn.cursor()
        if self._session_database is not None:
            return _SessionCursor(cursor, self._initialize_cursor)
        return cursor

    def execute(self, sql: str) -> Any:
        """Execute SQL and return DuckDB relation."""
        return self.conn.execute(sql)

    def executemany(self, sql: str, params: list) -> Any:
        """Execute SQL with multiple parameter sets."""
        return self.conn.executemany(sql, params)

    def fetchone(self, result: Any) -> tuple | None:
        """Fetch one row from result."""
        return result.fetchone()

    def fetch_record_batch(self, result: Any) -> Any:
        """Fetch result as Arrow RecordBatch."""
        from sqlctx.db._duckdb_compat import fetch_arrow_reader

        return fetch_arrow_reader(result)

    def get_tables(self) -> list[dict]:
        """Get list of tables in database."""
        result = self.conn.execute(
            """
            SELECT table_name, schema_name as schema
            FROM duckdb_tables()
            WHERE database_name = current_database()
              AND schema_name NOT IN ('information_schema', 'pg_catalog')
        """
        )
        rows = result.fetchall()
        return [{"table_name": row[0], "schema": row[1]} for row in rows]

    def get_columns(self, table_name: str, schema: str | None = None) -> list[dict]:
        """Get columns for a table."""
        # Validate identifiers to prevent SQL injection
        validate_identifier(table_name, "table name")
        if schema:
            validate_identifier(schema, "schema")
            result = self.conn.execute(
                """
                SELECT column_name, data_type
                FROM duckdb_columns()
                WHERE database_name = current_database()
                  AND table_name = ?
                  AND schema_name = ?
                """,
                [table_name, schema],
            )
        else:
            result = self.conn.execute(
                """
                SELECT column_name, data_type
                FROM duckdb_columns()
                WHERE database_name = current_database()
                  AND table_name = ?
                """,
                [table_name],
            )
        rows = result.fetchall()
        return [{"column_name": row[0], "data_type": row[1]} for row in rows]

    def close(self) -> None:
        """Close database connection."""
        self.conn.close()

    @property
    def dialect(self) -> str:
        """Get SQLGlot dialect name."""
        return "duckdb"

    @property
    def raw_connection(self) -> Any:
        """Get underlying DuckDB connection."""
        return self.conn

    @classmethod
    def from_url(
        cls,
        url: str,
        init_sql: list[str] | None = None,
        *,
        allow_url_init_sql: bool = False,
        enable_external_access: bool = True,
    ) -> "DuckDBAdapter":
        """Create adapter from connection URL.

        Args:
            url: Connection URL: "duckdb:///:memory:", "duckdb:///abs/path/db.duckdb"
                (three slashes, absolute path), or "duckdb://relative/db.duckdb"
                (two slashes, path relative to the working directory)
            init_sql: SQL statements to run after connecting (overrides any init_sql in URL params)
            allow_url_init_sql: Explicitly allow executing ``?init_sql=...`` from the URL
                (disabled by default to prevent arbitrary SQL execution from untrusted URLs)
            enable_external_access: When False, disables DuckDB external file/network access

        Returns:
            DuckDBAdapter instance
        """
        if not url.startswith("duckdb://"):
            raise ValueError(f"Invalid DuckDB URL: {redact_url(url)}")

        parsed = urlparse(url)
        if parsed.scheme != "duckdb":
            raise ValueError(f"Invalid DuckDB URL: {redact_url(url)}")

        # Remove protocol prefix while preserving leading slash in file paths.
        # A path written after two slashes parses as the URL host; keep it
        # rather than silently opening a different database.
        # duckdb:///:memory: -> :memory:
        # duckdb:///tmp/app.db -> /tmp/app.db
        # duckdb://data/app.db -> data/app.db (relative to the working directory)
        # duckdb:/// -> :memory:
        db_path = unquote(parsed.netloc + parsed.path)

        # Handle :memory: special case (may have leading slash from URI)
        if db_path in ("/:memory:", ":memory:", "", "/"):
            db_path = ":memory:"

        query = parse_qs(parsed.query)
        read_only = False
        config: dict[str, Any] = {}
        url_init_sql: list[str] | None = None

        def parse_value(value: str) -> Any:
            lowered = value.lower()
            if lowered in ("true", "false"):
                return lowered == "true"
            if value.isdigit():
                return int(value)
            try:
                num = float(value)
            except ValueError:
                return value
            return num if math.isfinite(num) else value

        for key, values in query.items():
            if not values:
                continue
            if key == "init_sql":
                url_init_sql = values
                continue
            value = values[-1]
            if key == "read_only":
                read_only = bool(parse_value(value))
            else:
                if key.lower() not in _SAFE_URL_CONFIG_KEYS:
                    raise ValueError(
                        f"Disallowed DuckDB URL configuration option: {key!r}. "
                        "Pass privileged DuckDB config options explicitly via DuckDBAdapter(config=...)."
                    )
                config[key] = parse_value(value)

        if url_init_sql is not None and init_sql is None and not allow_url_init_sql:
            raise ValueError(
                "DuckDB URL query parameter 'init_sql' is disabled by default for security. "
                "Pass allow_url_init_sql=True or supply init_sql=... explicitly."
            )

        # Parameter init_sql overrides any init_sql found in URL query params
        effective_init_sql = init_sql if init_sql is not None else url_init_sql
        return cls(
            db_path,
            read_only=read_only,
            config=config or None,
            init_sql=effective_init_sql,
            enable_external_access=enable_external_access,
        )
