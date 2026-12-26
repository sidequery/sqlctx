"""Configuration file format for sqlctx."""

import os
import re
import stat
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlencode

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from sqlctx.paths import is_within
from sqlctx.runtime import default_engine
from sqlctx.yaml_compat import safe_load as _yaml_safe_load


class DuckDBConnection(BaseModel):
    """DuckDB connection configuration."""

    type: Literal["duckdb"] = "duckdb"
    path: str = Field(..., description="Path to DuckDB database file or :memory:")
    config: dict[str, str | bool | int | float] | None = Field(
        default=None,
        description="DuckDB startup configuration passed to duckdb.connect",
    )
    init_sql: list[str] | None = Field(
        default=None,
        description="SQL statements to run after connecting (e.g., loading extensions, attaching catalogs)",
    )


class FilesConnection(BaseModel):
    """Raw data file connection (CSV/TSV/Parquet/JSON) served through DuckDB.

    Each file becomes a view named after its stem (data/orders.csv -> orders).
    Entries may be files or glob patterns, resolved relative to the config file.
    """

    type: Literal["files"] = "files"
    paths: list[str] = Field(..., description="Data files or glob patterns (CSV, TSV, Parquet, JSON)")


class PostgreSQLConnection(BaseModel):
    """PostgreSQL connection configuration."""

    type: Literal["postgres"] = "postgres"
    host: str = Field(..., description="PostgreSQL host")
    port: int = Field(default=5432, description="PostgreSQL port")
    database: str = Field(..., description="Database name")
    username: str = Field(..., description="Username")
    password: str | None = Field(
        default=None, repr=False, description="Inline password (prefer password_file in shared config)"
    )
    password_file: str | None = Field(default=None, description="Credential file containing the password")


class BigQueryConnection(BaseModel):
    """BigQuery connection configuration."""

    type: Literal["bigquery"] = "bigquery"
    project_id: str = Field(..., description="GCP project ID")
    dataset_id: str | None = Field(default=None, description="Default dataset ID (optional)")
    location: str = Field(default="US", description="BigQuery location")


class ClickHouseConnection(BaseModel):
    """ClickHouse connection configuration."""

    type: Literal["clickhouse"] = "clickhouse"
    host: str = Field(..., description="ClickHouse host")
    port: int = Field(default=8123, description="ClickHouse port")
    database: str = Field(default="default", description="Database name")
    username: str = Field(default="default", description="Username")
    password: str | None = Field(default=None, repr=False, description="Password (optional)")
    password_file: str | None = Field(default=None, description="Credential file containing the password")


class SnowflakeConnection(BaseModel):
    """Snowflake connection configuration."""

    model_config = ConfigDict(populate_by_name=True)

    type: Literal["snowflake"] = "snowflake"
    account: str = Field(..., description="Snowflake account identifier")
    username: str = Field(..., description="Username")
    password: str | None = Field(
        default=None, repr=False, description="Inline password (prefer password_file in shared config)"
    )
    password_file: str | None = Field(default=None, description="Credential file containing the password")
    database: str | None = Field(default=None, description="Database name (optional)")
    schema_name: str | None = Field(default=None, alias="schema", description="Schema name (optional)")
    warehouse: str | None = Field(default=None, description="Warehouse name (optional)")
    role: str | None = Field(default=None, description="Role name (optional)")


class SparkConnection(BaseModel):
    """Spark SQL connection configuration."""

    type: Literal["spark"] = "spark"
    host: str = Field(..., description="Spark host")
    port: int = Field(default=10000, description="Spark port")
    database: str = Field(default="default", description="Database name")
    username: str | None = Field(default=None, description="Username (optional)")
    password: str | None = Field(default=None, repr=False, description="Password (optional)")
    password_file: str | None = Field(default=None, description="Credential file containing the password")


class ADBCConnection(BaseModel):
    """ADBC (Arrow Database Connectivity) connection configuration.

    Uses dbc-installed drivers for efficient Arrow-native database access.
    Pass driver-specific parameters directly - they're passed through as-is.

    Prerequisites:
        pip install adbc-driver-manager
        dbc install <driver>  # e.g., dbc install snowflake

    Example (Snowflake with key-pair auth):
        connection:
          type: adbc
          driver: snowflake
          adbc.snowflake.sql.account: ORG-ACCOUNT
          adbc.snowflake.sql.db: MY_DATABASE
          adbc.snowflake.sql.warehouse: COMPUTE_WH
          adbc.snowflake.sql.auth_type: auth_jwt
          adbc.snowflake.sql.client_option.jwt_private_key: key.p8
          username: service_user
    """

    model_config = ConfigDict(extra="allow")

    type: Literal["adbc"] = "adbc"
    driver: str = Field(..., description="ADBC driver name (e.g., snowflake, postgresql, bigquery)")


class PostgresServerConfig(BaseModel):
    """PostgreSQL wire protocol server configuration (ALPHA).

    This feature is experimental and may change.
    """

    host: str = Field(default="127.0.0.1", description="Host/IP to bind to (use 0.0.0.0 for Docker)")
    port: int = Field(default=5433, description="Port to listen on")
    username: str | None = Field(default=None, description="Username for authentication (optional)")
    password_file: str | None = Field(default=None, description="Credential file containing the password")
    password: str | None = Field(
        default=None, repr=False, description="Inline password (prefer password_file in shared config)"
    )


class APIServerConfig(BaseModel):
    """HTTP API server configuration."""

    host: str = Field(default="127.0.0.1", description="Host/IP to bind to")
    port: int = Field(default=4400, description="Port to listen on")
    auth_token_file: str | None = Field(default=None, description="Credential file containing the bearer token")
    auth_token: str | None = Field(
        default=None, repr=False, description="Inline bearer token (prefer auth_token_file in shared config)"
    )
    cors_origins: list[str] = Field(default_factory=list, description="Allowed CORS origins")
    max_request_body_bytes: int = Field(default=1024 * 1024, description="Maximum request body size in bytes")
    result_cache_mb: int = Field(default=0, description="Result cache size in megabytes (0 disables the result cache)")
    result_cache_ttl: float = Field(default=60.0, description="Result cache entry TTL in seconds")


class RuntimeConfig(BaseModel):
    """Runtime engine selection."""

    engine: Literal["python", "rust", "auto"] = Field(default_factory=default_engine, description="Runtime engine")
    fallback: bool = Field(default=False, description="Allow Python fallback (enabled by default for auto)")

    @model_validator(mode="after")
    def default_auto_fallback(self):
        if self.engine == "auto" and "fallback" not in self.model_fields_set:
            self.fallback = True
        return self


class CLIConfig(BaseModel):
    """Project-level defaults for command-line presentation."""

    format: Literal["table", "csv", "json", "jsonl"] | None = Field(
        default=None, description="Default structured output format"
    )
    plain: bool = Field(default=False, description="Use stable undecorated tabular output")
    quiet: bool = Field(default=False, description="Suppress non-essential command status")
    verbose: bool = Field(default=False, description="Enable detailed command diagnostics")
    no_color: bool = Field(default=False, description="Disable terminal color")


Connection = (
    DuckDBConnection
    | FilesConnection
    | PostgreSQLConnection
    | BigQueryConnection
    | ClickHouseConnection
    | SnowflakeConnection
    | SparkConnection
    | ADBCConnection
)


def _connection_password(connection: BaseModel) -> str | None:
    """Resolve a connection password from its inline or file-based field."""

    password = getattr(connection, "password", None)
    password_file = getattr(connection, "password_file", None)
    if password is not None and password_file is not None:
        raise ValueError(f"{connection.type} connection sets both password and password_file; use exactly one")
    if password_file is None:
        return password
    path = Path(password_file)
    if not path.exists():
        raise ValueError(f"{connection.type} connection password_file not found: {path}")
    return path.read_text().strip()


class SqlctxConfig(BaseModel):
    """sqlctx configuration file format.

    Can be saved as sqlctx.yaml or sqlctx.json.

    Example YAML:
        models_dir: ./models
        connection:
          type: duckdb
          path: data/warehouse.db
        preagg_database: analytics
        preagg_schema: preagg
        pg_server:
          port: 5433
          username: admin
          password_file: .secrets/pg-password
        api_server:
          port: 4400
          auth_token_file: .secrets/api-token

    Example JSON:
        {
          "models_dir": "./models",
          "connection": {
            "type": "duckdb",
            "path": "data/warehouse.db"
          },
          "preagg_database": "analytics",
          "preagg_schema": "preagg",
          "pg_server": {
            "port": 5433,
            "username": "admin",
            "password_file": ".secrets/pg-password"
          },
          "api_server": {
            "port": 4400,
            "auth_token_file": ".secrets/api-token"
          }
        }
    """

    models_dir: str = Field(
        default=".", description="Directory containing semantic layer files (defaults to current dir)"
    )
    connection: Connection | None = Field(default=None, description="Database connection configuration")
    preagg_database: str | None = Field(default=None, description="Database for pre-aggregation tables (optional)")
    preagg_schema: str | None = Field(default=None, description="Schema for pre-aggregation tables (optional)")
    runtime: RuntimeConfig | None = Field(default=None, description="Runtime engine settings")
    cli: CLIConfig = Field(default_factory=CLIConfig, description="Command-line presentation defaults")
    pg_server: PostgresServerConfig = Field(
        default_factory=PostgresServerConfig, description="PostgreSQL server settings (ALPHA)"
    )
    api_server: APIServerConfig = Field(default_factory=APIServerConfig, description="HTTP API server settings")

    def resolve_paths(self, base_dir: Path | None = None) -> "SqlctxConfig":
        """Resolve relative paths to absolute paths.

        Args:
            base_dir: Base directory for resolving relative paths (defaults to cwd)

        Returns:
            New config with resolved paths
        """
        base = base_dir or Path.cwd()

        models_path = Path(self.models_dir)
        if not models_path.is_absolute():
            models_path = (base / models_path).resolve()

        # Resolve connection paths
        connection = self.connection
        if connection and isinstance(connection, DuckDBConnection) and connection.path != ":memory:":
            db_p = Path(connection.path)
            if not db_p.is_absolute():
                db_p = (base / db_p).resolve()
            connection = DuckDBConnection(
                type="duckdb",
                path=str(db_p),
                config=connection.config,
                init_sql=connection.init_sql,
            )
        elif connection and isinstance(connection, FilesConnection):
            connection = FilesConnection(type="files", paths=_expand_data_paths(connection.paths, base))
        elif connection is not None and getattr(connection, "password_file", None):
            credential_path = Path(connection.password_file)
            if not credential_path.is_absolute():
                credential_path = (base / credential_path).resolve()
            connection = connection.model_copy(update={"password_file": str(credential_path)})

        pg_server = self.pg_server.model_copy()
        if pg_server.password_file:
            password_file = Path(pg_server.password_file)
            if not password_file.is_absolute():
                password_file = (base / password_file).resolve()
            pg_server.password_file = str(password_file)

        api_server = self.api_server.model_copy()
        if api_server.auth_token_file:
            auth_token_file = Path(api_server.auth_token_file)
            if not auth_token_file.is_absolute():
                auth_token_file = (base / auth_token_file).resolve()
            api_server.auth_token_file = str(auth_token_file)

        return SqlctxConfig(
            models_dir=str(models_path),
            connection=connection,
            preagg_database=self.preagg_database,
            preagg_schema=self.preagg_schema,
            runtime=self.runtime,
            cli=self.cli,
            pg_server=pg_server,
            api_server=api_server,
        )


_SINGLE_PASS_ENV_RE = re.compile(r"\$\{([^}]+)\}|\$([A-Z_][A-Z0-9_]*)")
_SENSITIVE_CONFIG_KEYS = frozenset({"password", "auth_token", "token", "secret", "api_key", "private_key"})


def _collect_sensitive_values(value: object, out: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            key_lower = str(key).lower()
            if isinstance(item, str) and item and any(marker in key_lower for marker in _SENSITIVE_CONFIG_KEYS):
                out.add(item)
            else:
                _collect_sensitive_values(item, out)
    elif isinstance(value, list):
        for item in value:
            _collect_sensitive_values(item, out)


def _redact_config_error(message: str, data: object) -> str:
    secrets: set[str] = set()
    _collect_sensitive_values(data, secrets)
    redacted = message
    for secret in sorted(secrets, key=len, reverse=True):
        redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def _substitute_env_single_pass(text: str) -> str:
    """Substitute ${VAR}, ${VAR:-default}, and $VAR in one non-recursive pass."""

    def replace(match: re.Match[str]) -> str:
        braced = match.group(1)
        if braced is not None:
            if ":-" in braced:
                var_name, default = braced.split(":-", 1)
                return os.environ.get(var_name, default)
            value = os.environ.get(braced)
            return match.group(0) if value is None else value
        simple = match.group(2)
        value = os.environ.get(simple)
        return match.group(0) if value is None else value

    return _SINGLE_PASS_ENV_RE.sub(replace, text)


def load_config(config_path: Path) -> SqlctxConfig:
    """Load configuration from YAML or JSON file.

    Args:
        config_path: Path to config file (sqlctx.yaml or sqlctx.json)

    Returns:
        Loaded and validated configuration

    Raises:
        FileNotFoundError: If config file doesn't exist
        ValueError: If config file format is invalid
    """
    import json

    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    suffix = config_path.suffix.lower()

    if suffix in {".yaml", ".yml"}:
        data = _yaml_safe_load(config_path.read_text())
    elif suffix == ".json":
        data = json.loads(config_path.read_text())
    else:
        raise ValueError(f"Unsupported config format: {suffix}. Use .yaml, .yml, or .json")

    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"Config file {config_path} must contain a mapping")

    substituted = _substitute_config_env_values(data)
    try:
        config = SqlctxConfig(**substituted)
    except ValidationError as exc:
        raise ValueError(_redact_config_error(str(exc), substituted)) from None

    # Resolve relative paths relative to config file directory
    return config.resolve_paths(config_path.parent)


def _substitute_config_env_values(value):
    """Substitute environment placeholders after parsing YAML or JSON.

    Substituting parsed string scalars in a single pass keeps quotes,
    backslashes, newlines, and dollar signs in environment values from changing
    the surrounding serialization syntax or re-expanding other variables.
    """
    if isinstance(value, str):
        return _substitute_env_single_pass(value)
    if isinstance(value, list):
        return [_substitute_config_env_values(item) for item in value]
    if isinstance(value, dict):
        return {key: _substitute_config_env_values(item) for key, item in value.items()}
    return value


def _is_trusted_discovery_dir(directory: Path, *, expected_dev: int | None = None) -> bool:
    """Return True if a directory stays within the current user's mount and trust boundary."""
    try:
        st = directory.stat()
    except OSError:
        return False
    if expected_dev is not None and st.st_dev != expected_dev:
        return False
    if hasattr(os, "getuid"):
        if st.st_uid != os.getuid():
            return False
        if bool(st.st_mode & stat.S_IWOTH):
            return False
    return True


def find_config(start_dir: Path | None = None) -> Path | None:
    """Find config file by searching up the directory tree.

    Searches for sqlctx.yaml, sqlctx.yml, or sqlctx.json, stopping at UID,
    mount-point, and world-writable directory boundaries.

    Args:
        start_dir: Directory to start searching from (defaults to cwd)

    Returns:
        Path to config file if found, None otherwise
    """
    current = (start_dir or Path.cwd()).resolve()
    try:
        start_dev = current.stat().st_dev
    except OSError:
        return None

    # Search upward within trusted boundaries
    while True:
        if not _is_trusted_discovery_dir(current, expected_dev=start_dev):
            break

        for name in (
            "sqlctx.yaml",
            "sqlctx.yml",
            "sqlctx.json",
            "sidemantic.yaml",
            "sidemantic.yml",
            "sidemantic.json",
        ):
            config_path = current / name
            if config_path.is_file():
                return config_path

        parent = current.parent
        if parent == current:
            # Reached root
            break
        current = parent

    return None


def get_init_sql(config: SqlctxConfig) -> list[str] | None:
    """Get init_sql statements from config, if any.

    Args:
        config: sqlctx configuration

    Returns:
        List of SQL statements to run after connecting, or None
    """
    if config.connection and isinstance(config.connection, DuckDBConnection):
        return config.connection.init_sql
    if config.connection and isinstance(config.connection, FilesConnection):
        from sqlctx.datafiles import build_file_views

        return build_file_views([Path(path) for path in config.connection.paths])
    return None


def _expand_data_paths(entries: list[str], base: Path) -> list[str]:
    """Expand files-connection entries (paths or globs) relative to a base dir."""

    import glob as glob_module

    base_resolved = base.resolve()
    resolved: list[str] = []
    for entry in entries:
        expanded_entry = os.path.expanduser(entry)
        entry_path = Path(expanded_entry)
        is_relative = not entry_path.is_absolute()
        allows_parent_escape = (not is_relative) or (".." in entry_path.parts)
        if glob_module.has_magic(expanded_entry):
            if is_relative:
                pattern = os.path.join(glob_module.escape(str(base_resolved)), expanded_entry)
            else:
                pattern = expanded_entry
            raw_matches = sorted(Path(match) for match in glob_module.glob(pattern))
            matches: list[Path] = []
            for match in raw_matches:
                try:
                    resolved_match = match.resolve()
                except (RuntimeError, OSError):
                    continue
                if not allows_parent_escape and not is_within(resolved_match, base_resolved):
                    raise ValueError(f"files connection pattern match escapes config directory: {match}")
                if glob_module.has_magic(str(resolved_match)):
                    raise ValueError(f"files connection path contains glob metacharacters: {resolved_match}")
                matches.append(resolved_match)
            if not matches:
                raise ValueError(f"files connection pattern matched nothing: {entry}")
            resolved.extend(str(match) for match in matches)
        else:
            full_path = base_resolved / entry_path if is_relative else entry_path
            if not full_path.exists():
                raise ValueError(f"files connection path not found: {full_path}")
            resolved_path = full_path.resolve()
            if not allows_parent_escape and not is_within(resolved_path, base_resolved):
                raise ValueError(f"files connection path escapes config directory: {entry}")
            if glob_module.has_magic(str(resolved_path)):
                raise ValueError(f"files connection path contains glob metacharacters: {resolved_path}")
            resolved.append(str(resolved_path))
    return resolved


def _validate_uri_authority_component(value: str, label: str) -> str:
    """Reject URI authority/query/fragment delimiters in host/account/project/driver fields."""
    if not value or any(ch in value for ch in "/?#@\\") or any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise ValueError(f"Invalid {label} in connection config: {value!r}")
    return value


def build_connection_string(config: SqlctxConfig) -> str:
    """Build database connection string from config.

    Args:
        config: sqlctx configuration

    Returns:
        Connection string for SemanticLayer
    """
    if not config.connection:
        return "duckdb:///:memory:"

    if isinstance(config.connection, DuckDBConnection):
        if config.connection.path == ":memory:":
            encoded_path = ":memory:"
        else:
            encoded_path = quote(config.connection.path, safe="/:\\")
        connection = f"duckdb:///{encoded_path}"
        if config.connection.config:
            connection = f"{connection}?{urlencode(config.connection.config)}"
        return connection
    elif isinstance(config.connection, FilesConnection):
        return "duckdb:///:memory:"
    elif isinstance(config.connection, PostgreSQLConnection):
        host = _validate_uri_authority_component(config.connection.host, "postgres host")
        database = quote(config.connection.database, safe="")
        password = _connection_password(config.connection)
        password_part = f":{quote(password, safe='')}" if password else ""
        return (
            f"postgres://{quote(config.connection.username, safe='')}{password_part}@"
            f"{host}:{config.connection.port}/{database}"
        )
    elif isinstance(config.connection, BigQueryConnection):
        project_id = _validate_uri_authority_component(config.connection.project_id, "bigquery project_id")
        dataset_part = f"/{quote(config.connection.dataset_id, safe='')}" if config.connection.dataset_id else ""
        return f"bigquery://{project_id}{dataset_part}"
    elif isinstance(config.connection, ClickHouseConnection):
        host = _validate_uri_authority_component(config.connection.host, "clickhouse host")
        database = quote(config.connection.database, safe="")
        password = _connection_password(config.connection)
        password_part = f":{quote(password, safe='')}" if password else ""
        return (
            f"clickhouse://{quote(config.connection.username, safe='')}{password_part}@"
            f"{host}:{config.connection.port}/{database}"
        )
    elif isinstance(config.connection, SnowflakeConnection):
        account = _validate_uri_authority_component(config.connection.account, "snowflake account")
        path = ""
        if config.connection.database:
            path = f"/{quote(config.connection.database, safe='')}"
            if config.connection.schema_name:
                path = f"{path}/{quote(config.connection.schema_name, safe='')}"

        params: dict[str, str] = {}
        if config.connection.warehouse:
            params["warehouse"] = config.connection.warehouse
        if config.connection.role:
            params["role"] = config.connection.role
        query = f"?{urlencode(params)}" if params else ""

        password = _connection_password(config.connection)
        if password is None:
            raise ValueError("snowflake connection requires password or password_file")
        return f"snowflake://{quote(config.connection.username, safe='')}:{quote(password, safe='')}@{account}{path}{query}"
    elif isinstance(config.connection, SparkConnection):
        host = _validate_uri_authority_component(config.connection.host, "spark host")
        database = quote(config.connection.database, safe="")
        if config.connection.username:
            password = _connection_password(config.connection)
            password_part = f":{quote(password, safe='')}" if password else ""
            return (
                f"spark://{quote(config.connection.username, safe='')}{password_part}@"
                f"{host}:{config.connection.port}/{database}"
            )
        return f"spark://{host}:{config.connection.port}/{database}"
    elif isinstance(config.connection, ADBCConnection):
        conn = config.connection
        driver = _validate_uri_authority_component(conn.driver, "adbc driver")
        if ".." in driver:
            raise ValueError(f"Invalid adbc driver in connection config: {conn.driver!r}")
        # Pass through all fields except type and driver
        params_list = []
        for key, value in conn.model_dump(exclude={"type", "driver"}, exclude_none=True).items():
            params_list.append(f"{quote(key, safe='')}={quote(str(value), safe='')}")

        query = "&".join(params_list)
        return f"adbc://{driver}?{query}" if query else f"adbc://{driver}"
    else:
        raise ValueError(f"Unknown connection type: {type(config.connection)}")
