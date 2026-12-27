"""ADBC (Arrow Database Connectivity) adapter.

This adapter uses the ADBC driver manager to connect to databases using
ADBC drivers installed via the `dbc` CLI tool (https://docs.columnar.tech/dbc/).

Supported drivers include: BigQuery, DuckDB, Flight SQL, SQL Server, MySQL,
PostgreSQL, Redshift, Snowflake, SQLite, and Trino.

Example usage:
    # Connect using a DBC-installed driver
    adapter = ADBCAdapter(driver="postgresql", uri="postgresql://localhost/mydb")

    # Or with explicit connection parameters
    adapter = ADBCAdapter(
        driver="postgresql",
        db_kwargs={"host": "localhost", "database": "mydb"}
    )
"""

from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse
from weakref import WeakSet

from sqlctx.db._deadline import cancel_after, submission_budget
from sqlctx.db.base import BaseDatabaseAdapter, redact_url, validate_identifier


class ADBCResult:
    """Wrapper for ADBC cursor to match the DuckDB result API."""

    def __init__(self, cursor, *, close_after_fetch=True):
        """Initialize result wrapper.

        Args:
            cursor: ADBC DB-API cursor object
        """
        self.cursor = cursor
        self._closed = False
        self._close_after_fetch = close_after_fetch
        self._description = cursor.description

    def fetchone(self) -> tuple | None:
        """Fetch one row from the result, closing the cursor on exhaustion."""
        try:
            row = self.cursor.fetchone()
        except BaseException:
            if self._close_after_fetch:
                self.close()
            raise
        if row is None and self._close_after_fetch:
            self.close()
        return row

    def fetchall(self) -> list[tuple]:
        """Fetch all rows."""
        try:
            return self.cursor.fetchall()
        finally:
            if self._close_after_fetch:
                self.close()

    @property
    def description(self):
        """Get column descriptions."""
        return self._description

    def close(self) -> None:
        """Close the cursor."""
        if self._closed:
            return
        try:
            self.cursor.close()
        except Exception:
            # Preserve fetch results and errors. A live statement can be
            # retried during adapter shutdown, when the driver checks them.
            return
        self._closed = True

    def fetch_record_batch(self) -> Any:
        """Fetch result as Arrow RecordBatch.

        Uses ADBC's native Arrow support for efficient data transfer.
        """
        try:
            # ADBC cursors have native Arrow support
            table = self.cursor.fetch_arrow_table()
        finally:
            if self._close_after_fetch:
                self.close()
        import pyarrow as pa

        return pa.RecordBatchReader.from_batches(table.schema, table.to_batches())


# Map driver names to SQLGlot dialect names
DRIVER_DIALECT_MAP = {
    "bigquery": "bigquery",
    "clickhouse": "clickhouse",
    "duckdb": "duckdb",
    "flightsql": None,  # Generic SQL, no specific dialect
    "mssql": "tsql",
    "mysql": "mysql",
    "postgresql": "postgres",
    "postgres": "postgres",
    "redshift": "redshift",
    "snowflake": "snowflake",
    "sqlite": "sqlite",
    "trino": "trino",
}

_ALLOWED_DRIVER_PACKAGES = frozenset(
    f"adbc_driver_{'postgresql' if name == 'postgres' else name}" for name in DRIVER_DIALECT_MAP
)
_ALLOWED_DRIVER_NAMES = frozenset(DRIVER_DIALECT_MAP) | _ALLOWED_DRIVER_PACKAGES
_FORBIDDEN_URL_DB_KWARGS = frozenset({"driver", "entrypoint", "additional_search_paths"})


def _normalize_allowed_driver(driver: str) -> tuple[str, str]:
    """Validate an ADBC driver identifier against the allowlist.

    Returns ``(normalized_driver_name, python_package_name)``.
    """
    normalized = driver.strip().lower()
    if not normalized or normalized not in _ALLOWED_DRIVER_NAMES:
        allowed = ", ".join(sorted(DRIVER_DIALECT_MAP))
        raise ValueError(f"Unsupported or disallowed ADBC driver {driver!r}. Supported drivers: {allowed}")
    if normalized.startswith("adbc_driver_"):
        package_name = normalized
    else:
        canonical = "postgresql" if normalized == "postgres" else normalized
        package_name = f"adbc_driver_{canonical}"
    return normalized, package_name


class ADBCAdapter(BaseDatabaseAdapter):
    """ADBC (Arrow Database Connectivity) adapter.

    Uses the adbc_driver_manager to load and connect to databases using ADBC
    drivers. Drivers can be installed via the `dbc` CLI tool or as Python
    packages (e.g., adbc_driver_postgresql).

    This adapter provides a unified interface for databases that have ADBC
    drivers, leveraging Arrow's columnar format for efficient data transfer.
    """

    def __init__(
        self,
        driver: str | Path,
        uri: str | None = None,
        *,
        entrypoint: str | None = None,
        db_kwargs: dict[str, Any] | None = None,
        conn_kwargs: dict[str, Any] | None = None,
        autocommit: bool = True,
        allow_custom_driver: bool = False,
    ):
        """Initialize ADBC adapter.

        Args:
            driver: Driver name (e.g., "postgresql", "snowflake"), manifest name
                (e.g., "adbc_driver_postgresql"), or path to a shared library
                (requires ``allow_custom_driver=True``).
            uri: Database connection URI. If provided, takes precedence over
                values in db_kwargs.
            entrypoint: Driver-specific entry point function name (optional).
            db_kwargs: Key-value options for database initialization.
            conn_kwargs: Key-value options for connection initialization.
            autocommit: Whether to enable autocommit mode (default: True).
            allow_custom_driver: Allow loading arbitrary driver paths outside the
                built-in driver allowlist (default: False).

        Example:
            # Using a connection URI
            adapter = ADBCAdapter("postgresql", uri="postgresql://localhost/mydb")

            # Using explicit parameters
            adapter = ADBCAdapter(
                "snowflake",
                db_kwargs={
                    "account": "myaccount",
                    "warehouse": "mywarehouse",
                    "database": "mydb",
                }
            )
        """
        package_name: str | None = None
        if isinstance(driver, str) and driver.strip().lower() in _ALLOWED_DRIVER_NAMES:
            self._driver_name, package_name = _normalize_allowed_driver(driver)
            driver = self._driver_name
        elif allow_custom_driver:
            self._driver_name = str(driver).lower()
        else:
            allowed = ", ".join(sorted(DRIVER_DIALECT_MAP))
            raise ValueError(
                f"Unsupported or disallowed ADBC driver {driver!r}. "
                f"Supported drivers: {allowed}. Pass allow_custom_driver=True to load a custom library path."
            )

        if entrypoint is not None and not allow_custom_driver:
            raise ValueError("Custom ADBC entrypoint requires allow_custom_driver=True")

        try:
            import adbc_driver_manager.dbapi as adbc
        except ImportError:
            raise ImportError(
                "adbc_driver_manager is required for ADBC support. "
                "Install with: pip install 'sqlctx[adbc] @ git+https://github.com/sidequery/sqlctx' or pip install adbc-driver-manager"
            )

        if package_name is not None and package_name in _ALLOWED_DRIVER_PACKAGES:
            # Python wheels locate their bundled library themselves; the driver
            # manager searches manifests and system library paths, not site-packages.
            from importlib import import_module

            try:
                driver_package = import_module(package_name)
            except ModuleNotFoundError as error:
                if error.name != package_name:
                    raise
            else:
                locate_driver = getattr(driver_package, "_driver_path", None)
                if callable(locate_driver):
                    driver = locate_driver()
        self.conn = adbc.connect(
            driver=driver,
            uri=uri,
            entrypoint=entrypoint,
            db_kwargs=db_kwargs,
            conn_kwargs=conn_kwargs,
            autocommit=autocommit,
        )

    def _track_result(self, cursor: Any) -> ADBCResult:
        # A single fetchone() need not exhaust the result. Retain no rows or
        # discarded results, but close live statements before the connection.
        if not hasattr(self, "_results"):
            self._results: WeakSet[ADBCResult] = WeakSet()
        result = ADBCResult(cursor)
        self._results.add(result)
        return result

    def execute(self, sql: str) -> ADBCResult:
        """Execute SQL and return wrapped cursor."""
        with self._connection_lock():
            cursor = self.conn.cursor()
            try:
                cursor.execute(_ensure_trailing_newline(sql))
                return self._track_result(cursor)
            except BaseException:
                close_fn = getattr(cursor, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
                raise

    @contextmanager
    def bounded_execution(self, sql: str, timeout_seconds: float):
        with self._connection_lock(), closing(self.conn.cursor()) as cursor:
            with cancel_after(submission_budget(timeout_seconds), getattr(cursor, "adbc_cancel", None)):
                cursor.execute(_ensure_trailing_newline(sql))
                yield ADBCResult(cursor, close_after_fetch=False)

    def executemany(self, sql: str, params: list) -> ADBCResult:
        """Execute SQL with multiple parameter sets."""
        with self._connection_lock():
            cursor = self.conn.cursor()
            try:
                cursor.executemany(sql, params)
                return self._track_result(cursor)
            except BaseException:
                close_fn = getattr(cursor, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
                raise

    def fetchone(self, result: ADBCResult) -> tuple | None:
        """Fetch one row from result."""
        return result.fetchone()

    def fetch_record_batch(self, result: ADBCResult) -> Any:
        """Fetch result as Arrow RecordBatch."""
        return result.fetch_record_batch()

    def get_tables(self) -> list[dict]:
        """Get list of tables in database.

        Uses ADBC's metadata retrieval capabilities when available,
        falling back to information_schema queries.
        """
        with self._connection_lock():
            try:
                # Try to use ADBC's native metadata retrieval
                reader = self.conn.adbc_get_objects()
                arrow_table = reader.read_all()
                data = arrow_table.to_pydict()

                tables = []
                catalog_schemas = data.get("catalog_db_schemas", [])
                for db_schemas in catalog_schemas:
                    if db_schemas is None:
                        continue
                    for schema in db_schemas:
                        schema_name = schema.get("db_schema_name", "")
                        db_tables = schema.get("db_schema_tables") or []
                        for table in db_tables:
                            tables.append(
                                {
                                    "table_name": table.get("table_name"),
                                    "schema": schema_name or None,
                                }
                            )
                if tables:
                    return tables
            except Exception:
                pass  # Fall back to SQL query

            # Fall back to information_schema query
            result = self.execute(
                """
                SELECT table_name, table_schema as schema
                FROM information_schema.tables
                WHERE table_schema NOT IN ('information_schema', 'pg_catalog')
                    AND table_type = 'BASE TABLE'
            """
            )
            try:
                rows = result.fetchall()
            finally:
                close_fn = getattr(result, "close", None)
                if callable(close_fn):
                    close_fn()
            return [{"table_name": row[0], "schema": row[1]} for row in rows]

    def _snowflake_case_variants(self, name: str) -> list[str]:
        """Return case variants to try for Snowflake identifier matching.

        Snowflake stores unquoted identifiers as uppercase, but quoted identifiers
        preserve original case. Returns [UPPER, original] if they differ, else [name].
        """
        upper = name.upper()
        return [upper, name] if upper != name else [name]

    def get_columns(self, table_name: str, schema: str | None = None) -> list[dict]:
        """Get columns for a table.

        For Snowflake, checks both uppercase (unquoted) and original case (quoted).
        """
        validate_identifier(table_name, "table name")
        if schema:
            validate_identifier(schema, "schema")

        is_snowflake = self.dialect == "snowflake"
        table_variants = self._snowflake_case_variants(table_name) if is_snowflake else [table_name]
        schema_variants = self._snowflake_case_variants(schema) if is_snowflake and schema else [schema]

        with self._connection_lock():
            for t_name in table_variants:
                for s_name in schema_variants:
                    try:
                        arrow_schema = self.conn.adbc_get_table_schema(
                            table_name=t_name,
                            db_schema_filter=s_name,
                        )
                        return [{"column_name": field.name, "data_type": str(field.type)} for field in arrow_schema]
                    except Exception:
                        pass

                    try:
                        reader = self.conn.adbc_get_objects(
                            db_schema_filter=s_name,
                            table_name_filter=t_name,
                        )
                        arrow_table = reader.read_all()
                        data = arrow_table.to_pydict()

                        for db_schemas in data.get("catalog_db_schemas", []):
                            if db_schemas is None:
                                continue
                            for db_schema in db_schemas:
                                for table in db_schema.get("db_schema_tables") or []:
                                    if table.get("table_name") == t_name:
                                        columns = []
                                        for col in table.get("table_columns") or []:
                                            columns.append(
                                                {
                                                    "column_name": col.get("column_name"),
                                                    "data_type": col.get("xdbc_type_name", "unknown"),
                                                }
                                            )
                                        if columns:
                                            return columns
                    except Exception:
                        pass

            # SQL fallback: use IN clause to check both cases in one query
            lookup_table = table_variants[0]
            lookup_schema = schema_variants[0]
            if is_snowflake and len(table_variants) > 1:
                table_filter = f"table_name IN ('{table_variants[0]}', '{table_variants[1]}')"
            else:
                table_filter = f"table_name = '{lookup_table}'"

            if lookup_schema:
                if is_snowflake and len(schema_variants) > 1:
                    schema_filter = f"AND table_schema IN ('{schema_variants[0]}', '{schema_variants[1]}')"
                else:
                    schema_filter = f"AND table_schema = '{lookup_schema}'"
            else:
                schema_filter = ""

            result = self.execute(
                f"""
                SELECT column_name, data_type
                FROM information_schema.columns
                WHERE {table_filter} {schema_filter}
            """
            )
            try:
                rows = result.fetchall()
            finally:
                close_fn = getattr(result, "close", None)
                if callable(close_fn):
                    close_fn()
            return [{"column_name": row[0], "data_type": row[1]} for row in rows]

    def close(self) -> None:
        """Close database connection."""
        with self._connection_lock():
            for result in list(getattr(self, "_results", ())):
                result.close()
            self.conn.close()

    @property
    def dialect(self) -> str:
        """Get SQLGlot dialect name.

        Maps the ADBC driver name to the corresponding SQLGlot dialect.
        Returns an empty string for drivers without a specific dialect mapping.
        """
        # Normalize driver name by removing common prefixes
        driver = self._driver_name
        if driver.startswith("adbc_driver_"):
            driver = driver[len("adbc_driver_") :]

        return DRIVER_DIALECT_MAP.get(driver) or ""

    @property
    def raw_connection(self) -> Any:
        """Get underlying ADBC connection."""
        return self.conn

    @classmethod
    def from_url(cls, url: str) -> "ADBCAdapter":
        """Create adapter from connection URL.

        Supports two URL formats:

        1. adbc:// scheme (recommended for YAML configs):
           - adbc://driver_name - for drivers that don't need a URI
           - adbc://driver_name/connection_uri - with URI as path
           - adbc://driver_name?uri=<uri> - with URI as query param
           - adbc://driver_name?param1=value1&param2=value2 - with db_kwargs

           Examples:
           - adbc://sqlite
           - adbc://postgresql/postgresql://localhost/mydb
           - adbc://postgresql?uri=postgresql://localhost/mydb
           - adbc://snowflake?account=myaccount&database=mydb

        2. Standard database URL schemes (auto-detected):
           - postgresql://localhost/mydb -> uses postgresql driver
           - snowflake://account/mydb -> uses snowflake driver

        Args:
            url: Connection URL (adbc:// or database-specific scheme)

        Returns:
            ADBCAdapter instance
        """
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()

        # Handle adbc:// scheme
        if scheme == "adbc":
            # Driver name is in the netloc (host) part
            raw_driver = parsed.netloc
            raw_path = parsed.path
            if not raw_driver and raw_path:
                # Reject path-only adbc:///path/to/lib.so or extract first segment
                stripped = raw_path.lstrip("/")
                if "/" in stripped:
                    raise ValueError(f"Unsupported or disallowed ADBC driver in URL: {redact_url(url)}")
                raw_driver = stripped
                raw_path = ""
            if not raw_driver:
                raise ValueError(
                    "adbc:// URL must specify a driver name. Example: adbc://postgresql?uri=postgresql://localhost/mydb"
                )

            driver, _ = _normalize_allowed_driver(raw_driver)

            # Parse query parameters
            params = parse_qs(parsed.query)

            # Extract uri: prefer query param, then fall back to path.
            # Supports both: adbc://driver?uri=... and adbc://driver/uri
            uri = params.pop("uri", [None])[0]
            if uri is None and raw_path:
                # Strip only the single path separator after the driver name so
                # absolute paths (adbc://sqlite//tmp/db.sqlite) keep their leading '/'.
                path_uri = raw_path[1:] if raw_path.startswith("/") else raw_path
                if path_uri:
                    # Preserve query string belonging to a nested URI
                    # (e.g. adbc://postgresql/postgresql://host/db?sslmode=require).
                    if "://" in path_uri and parsed.query:
                        uri = f"{path_uri}?{parsed.query}"
                        params = {}
                    else:
                        uri = path_uri

            # Block driver/entrypoint overrides from URL query parameters.
            for key in list(params):
                if key.lower() in _FORBIDDEN_URL_DB_KWARGS:
                    raise ValueError(f"ADBC URL parameter {key!r} is not allowed")

            # SQLite defaults to :memory: if no uri specified
            canonical_driver = driver[len("adbc_driver_") :] if driver.startswith("adbc_driver_") else driver
            if canonical_driver == "sqlite" and uri is None:
                uri = ":memory:"

            # Remaining params become db_kwargs (flatten single-value lists)
            db_kwargs = {k: v[0] if len(v) == 1 else v for k, v in params.items()} if params else None

            return cls(driver=driver, uri=uri, db_kwargs=db_kwargs)

        # Handle standard database URL schemes
        scheme_to_driver = {
            "postgresql": "postgresql",
            "postgres": "postgresql",
            "mysql": "mysql",
            "sqlite": "sqlite",
            "snowflake": "snowflake",
            "bigquery": "bigquery",
            "clickhouse": "clickhouse",
            "mssql": "mssql",
            "trino": "trino",
            "redshift": "redshift",
        }

        driver = scheme_to_driver.get(scheme)
        if not driver:
            raise ValueError(
                f"Unknown URL scheme: {scheme} (url: {redact_url(url)}). "
                f"Supported: adbc://, {', '.join(scheme_to_driver.keys())}"
            )

        # SQLite driver expects just the path, not a full URL
        if driver == "sqlite":
            raw_path = unquote(parsed.path or "")
            if parsed.netloc:
                uri = f"{unquote(parsed.netloc)}{raw_path}"
            elif raw_path in ("", "/", "/:memory:", ":memory:"):
                uri = ":memory:"
            elif raw_path.startswith("//"):
                uri = raw_path[1:]
            else:
                uri = raw_path
            return cls(driver=driver, uri=uri)

        return cls(driver=driver, uri=url)


def _ensure_trailing_newline(sql: str) -> str:
    # Some ADBC drivers wrap query SQL in another statement. If a generated
    # query ends with a line comment, a trailing newline keeps wrapper SQL out
    # of that comment.
    return sql if sql.endswith("\n") else f"{sql}\n"
