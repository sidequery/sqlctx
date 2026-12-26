"""BigQuery database adapter."""

import re
from contextlib import contextmanager
from time import monotonic
from typing import Any
from urllib.parse import unquote, urlparse

from sqlctx.db._deadline import cancel_after
from sqlctx.db.base import (
    BaseDatabaseAdapter,
    redact_url,
    validate_identifier,
    validate_query_history_params,
)

# GCP project IDs (including domain-scoped IDs like "example.com:my-project")
# and BigQuery regions/multi-regions (e.g. "us", "eu", "us-central1").
_BIGQUERY_PROJECT_RE = re.compile(r"\A[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}\Z")
_BIGQUERY_LOCATION_RE = re.compile(r"\A[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}\Z")


def _validate_bigquery_project_id(project_id: str | None) -> str:
    if not project_id or not _BIGQUERY_PROJECT_RE.match(project_id):
        raise ValueError(f"Invalid BigQuery project_id: {project_id!r}")
    return project_id


def _validate_bigquery_location(location: str) -> str:
    if not location or not _BIGQUERY_LOCATION_RE.match(location):
        raise ValueError(f"Invalid BigQuery location: {location!r}")
    return location


class BigQueryResult:
    """Wrapper for BigQuery query result to match DuckDB result API."""

    def __init__(self, query_job, *, timeout: float | None = None):
        """Initialize BigQuery result wrapper.

        Args:
            query_job: BigQuery query job result
            timeout: Optional remaining seconds to wait for job results
        """
        self.query_job = query_job
        self._timeout = timeout
        if timeout is not None:
            self._result = query_job.result(timeout=timeout)
        else:
            self._result = query_job.result()
        self._rows_iter = iter(self._result)

    def fetchone(self) -> tuple | None:
        """Fetch one row from the result."""
        try:
            row = next(self._rows_iter)
            return tuple(row.values())
        except StopIteration:
            return None

    def fetchall(self) -> list[tuple]:
        """Fetch all remaining rows."""
        return [tuple(row.values()) for row in self._rows_iter]

    def fetch_record_batch(self) -> Any:
        """Convert result to PyArrow RecordBatchReader."""
        import pyarrow as pa

        # BigQuery can return Arrow tables directly
        arrow_table = self._result.to_arrow()
        return pa.RecordBatchReader.from_batches(arrow_table.schema, arrow_table.to_batches())

    def close(self) -> None:
        """No-op for BigQuery RowIterator."""
        return None

    @property
    def description(self):
        """Get column descriptions."""
        return [(field.name, field.field_type) for field in self._result.schema]


class BigQueryAdapter(BaseDatabaseAdapter):
    """BigQuery database adapter.

    Example:
        >>> adapter = BigQueryAdapter(project_id="my-project", dataset_id="my_dataset")
        >>> result = adapter.execute("SELECT * FROM table")
    """

    def __init__(
        self,
        project_id: str | None = None,
        dataset_id: str | None = None,
        credentials: Any | None = None,
        location: str = "US",
        **kwargs,
    ):
        """Initialize BigQuery adapter.

        Args:
            project_id: GCP project ID (if None, uses default credentials project)
            dataset_id: Default dataset ID (optional)
            credentials: Google Cloud credentials (if None, uses default credentials)
            location: BigQuery location (default: US)
            **kwargs: Additional arguments passed to bigquery.Client
        """
        if project_id is not None:
            _validate_bigquery_project_id(project_id)
        if location is not None:
            _validate_bigquery_location(location)

        try:
            from google.cloud import bigquery
        except ImportError as e:
            raise ImportError(
                "BigQuery support requires google-cloud-bigquery. "
                "Install with: pip install 'sqlctx[bigquery] @ git+https://github.com/sidequery/sqlctx' or pip install google-cloud-bigquery"
            ) from e

        # Check if using emulator
        import os

        emulator_host = os.getenv("BIGQUERY_EMULATOR_HOST")
        if emulator_host:
            from google.api_core.client_options import ClientOptions
            from google.auth.credentials import AnonymousCredentials

            # Avoid double-prefixing http:// when BIGQUERY_EMULATOR_HOST already has a scheme.
            endpoint = (
                emulator_host if emulator_host.startswith(("http://", "https://")) else f"http://{emulator_host}"
            )
            client_options = kwargs.pop("client_options", None) or ClientOptions(api_endpoint=endpoint)
            # Only default to AnonymousCredentials if the caller did not supply credentials.
            effective_credentials = credentials if credentials is not None else AnonymousCredentials()
            self.client = bigquery.Client(
                project=project_id,
                credentials=effective_credentials,
                location=location,
                client_options=client_options,
                **kwargs,
            )
        else:
            self.client = bigquery.Client(project=project_id, credentials=credentials, location=location, **kwargs)
        self.project_id = project_id or self.client.project
        self.dataset_id = dataset_id

    def execute(self, sql: str) -> BigQueryResult:
        """Execute SQL query."""
        with self._connection_lock():
            query_job = self.client.query(sql)
            return BigQueryResult(query_job)

    @contextmanager
    def bounded_execution(self, sql: str, timeout_seconds: float):
        with self._connection_lock():
            deadline = monotonic() + timeout_seconds
            job = self.client.query(sql, timeout=timeout_seconds)
            remaining = max(0.0, deadline - monotonic())
            with cancel_after(remaining, job.cancel):
                yield BigQueryResult(job, timeout=max(0.0, deadline - monotonic()))

    def executemany(self, sql: str, params: list) -> Any:
        """Execute SQL with multiple parameter sets.

        Note: BigQuery doesn't have native executemany, so we run queries sequentially.
        """
        from google.cloud import bigquery

        results = []
        with self._connection_lock():
            for param_set in params:
                # BigQuery uses @param syntax with QueryJobConfig(query_parameters=...)
                job_config = bigquery.QueryJobConfig(query_parameters=param_set)
                query_job = self.client.query(sql, job_config=job_config)
                results.append(BigQueryResult(query_job))
        return results

    def fetchone(self, result: BigQueryResult) -> tuple | None:
        """Fetch one row from result."""
        return result.fetchone()

    def fetch_record_batch(self, result: BigQueryResult) -> Any:
        """Fetch result as PyArrow RecordBatchReader."""
        return result.fetch_record_batch()

    def get_tables(self) -> list[dict]:
        """List all tables in the dataset."""
        with self._connection_lock():
            if not self.dataset_id:
                # If no dataset specified, list tables from all datasets
                tables = []
                for dataset in self.client.list_datasets():
                    dataset_ref = self.client.dataset(dataset.dataset_id)
                    for table in self.client.list_tables(dataset_ref):
                        tables.append({"table_name": table.table_id, "schema": dataset.dataset_id})
                return tables

            # List tables in specific dataset
            dataset_ref = self.client.dataset(self.dataset_id)
            tables = []
            for table in self.client.list_tables(dataset_ref):
                tables.append({"table_name": table.table_id, "schema": self.dataset_id})
            return tables

    def get_columns(self, table_name: str, schema: str | None = None) -> list[dict]:
        """Get column information for a table."""
        # Validate identifiers for consistency and defense in depth
        # (BigQuery API handles these, but validation catches bad input early)
        validate_identifier(table_name, "table name")
        schema = schema or self.dataset_id
        if not schema:
            raise ValueError("schema (dataset_id) required for get_columns")
        validate_identifier(schema, "schema")

        with self._connection_lock():
            table_ref = self.client.dataset(schema).table(table_name)
            table = self.client.get_table(table_ref)

        columns = []
        for field in table.schema:
            columns.append(
                {
                    "column_name": field.name,
                    "data_type": field.field_type,
                    "is_nullable": field.mode != "REQUIRED",
                }
            )
        return columns

    def get_query_history(self, days_back: int = 7, limit: int = 1000, *, instrumented_only: bool = True) -> list[str]:
        """Fetch query history from BigQuery.

        Queries INFORMATION_SCHEMA.JOBS_BY_PROJECT to find queries with sqlctx instrumentation.

        Args:
            days_back: Number of days of history to fetch (default: 7)
            limit: Maximum number of queries to return (default: 1000)
            instrumented_only: Only return queries containing sqlctx instrumentation comments

        Returns:
            List of SQL query strings. By default only sqlctx-instrumented queries are returned.
        """
        days_back, limit = validate_query_history_params(days_back, limit)
        project_id = _validate_bigquery_project_id(self.project_id)
        # Region qualifiers are lowercase (`region-us`); Client.location is often "US".
        location = _validate_bigquery_location((self.client.location or "us").lower())
        instrumentation_filter = "AND query LIKE '%-- sqlctx:%'" if instrumented_only else ""
        sql = f"""
        SELECT query
        FROM `{project_id}.region-{location}.INFORMATION_SCHEMA.JOBS_BY_PROJECT`
        WHERE creation_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {days_back} DAY)
          AND job_type = 'QUERY'
          AND state = 'DONE'
          AND error_result IS NULL
          AND NOT REGEXP_CONTAINS(UPPER(query), r'INFORMATION_SCHEMA\\.JOBS_BY_PROJECT')
          {instrumentation_filter}
        ORDER BY creation_time DESC
        LIMIT {limit}
        """

        result = self.execute(sql)
        rows = result.fetchall()
        return [row[0] for row in rows if row[0]]

    def close(self) -> None:
        """Close the BigQuery client."""
        with self._connection_lock():
            self.client.close()

    @property
    def dialect(self) -> str:
        """Return SQL dialect."""
        return "bigquery"

    @property
    def raw_connection(self) -> Any:
        """Return raw BigQuery client."""
        return self.client

    @classmethod
    def from_url(cls, url: str) -> "BigQueryAdapter":
        """Create adapter from connection URL.

        URL format: bigquery://project_id/dataset_id
        or: bigquery://project_id  (no default dataset)

        Args:
            url: Connection URL

        Returns:
            BigQueryAdapter instance
        """
        if not url.startswith("bigquery://"):
            raise ValueError(f"Invalid BigQuery URL: {redact_url(url)}")

        parsed = urlparse(url)
        project_id = unquote(parsed.netloc)
        if not project_id:
            raise ValueError("BigQuery URL must include project_id: bigquery://project_id/dataset_id")
        _validate_bigquery_project_id(project_id)

        dataset_id: str | None = None
        if parsed.path:
            parts = parsed.path.lstrip("/").split("/")
            dataset_id = unquote(parts[0])

        return cls(project_id=project_id, dataset_id=dataset_id)
