"""Regression tests for DB/ADBC connector security, deadlines, Arrow conversion, and URL parsing."""

from __future__ import annotations

import sys
import threading
import time
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pyarrow as pa
import pytest

from sqlctx.db._deadline import cancel_after
from sqlctx.db.base import (
    _MaterializedResult,
    redact_url,
    rows_to_arrow_reader,
    validate_identifier,
)

# ---------------------------------------------------------------------------
# 1. base.py & _deadline.py
# ---------------------------------------------------------------------------


def test_validate_identifier_rejects_trailing_newline():
    assert validate_identifier("orders_2026") == "orders_2026"
    with pytest.raises(ValueError, match="Invalid"):
        validate_identifier("orders\n")
    with pytest.raises(ValueError, match="Invalid"):
        validate_identifier("orders\r\n")


def test_redact_url_strips_passwords_and_sensitive_query_params():
    redacted = redact_url("postgresql://alice:s3cr3t@db.example.com:5432/prod?token=abc&sslmode=require")
    assert "s3cr3t" not in redacted
    assert "abc" not in redacted
    assert "sslmode=require" in redacted

    md = redact_url("md:analytics?motherduck_token=eyJhbGciOiJIUzI1NiJ9")
    assert "eyJhbGciOiJIUzI1NiJ9" not in md


def test_cancel_after_retries_until_finished_and_bounds_join():
    attempts = []

    def flaky_cancel():
        attempts.append(time.monotonic())
        if len(attempts) == 1:
            raise RuntimeError("not ready yet")

    with cancel_after(0.01, flaky_cancel, retry_interval=0.01):
        time.sleep(0.06)

    assert len(attempts) >= 2

    # Stalled cancel RPC must not block teardown indefinitely
    block = threading.Event()
    started = threading.Event()

    def hanging_cancel():
        started.set()
        block.wait(5)

    t0 = time.monotonic()
    try:
        with cancel_after(0.01, hanging_cancel, join_timeout=0.05):
            assert started.wait(1)
    finally:
        block.set()
    assert time.monotonic() - t0 < 1.0


def test_rows_to_arrow_reader_and_materialized_result_preserve_duplicates_and_exotic_types():
    u = uuid.uuid4()
    desc = [("id", None), ("id", None), ("uid", None), ("dec", None)]
    rows = [(1, 10, u, Decimal("NaN")), (2, 20, None, Decimal("1.5"))]

    reader = rows_to_arrow_reader(rows, desc)
    table = reader.read_all()
    assert table.column_names == ["id", "id", "uid", "dec"]
    assert table.column(0).to_pylist() == [1, 2]
    assert table.column(1).to_pylist() == [10, 20]

    # Empty result & description=None
    assert rows_to_arrow_reader([], None).read_all().num_columns == 0
    empty_with_desc = rows_to_arrow_reader([], [("a", None), ("a", None)]).read_all()
    assert empty_with_desc.column_names == ["a", "a"]
    assert empty_with_desc.num_rows == 0

    # _MaterializedResult reads duplicate columns positionally
    mat = _MaterializedResult(table)
    assert mat.fetchone()[:2] == (1, 10)
    assert mat.fetchall()[0][:2] == (2, 20)
    mat.close()


# ---------------------------------------------------------------------------
# 2. postgres.py
# ---------------------------------------------------------------------------


def test_postgres_uses_keyword_args_unquotes_db_redacts_errors_and_cancels(monkeypatch):
    from contextlib import nullcontext

    from sqlctx.db.postgres import PostgreSQLAdapter, PostgresResult

    captured = {}

    class FakeConn:
        def __init__(self):
            self.cancelled = threading.Event()

        def cancel(self):
            self.cancelled.set()

        def transaction(self):
            return nullcontext()

        def cursor(self):
            conn = self

            class Cur:
                description = [("id",), ("id",)]

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    self.close()
                    return False

                def execute(self, sql, params=None):
                    if "statement_timeout" in sql:
                        return
                    assert conn.cancelled.wait(1)
                    raise RuntimeError("cancelled")

                def fetchone(self):
                    return (0,)

                def close(self):
                    pass

            return Cur()

        def close(self):
            pass

    fake_conn = FakeConn()

    def fake_connect(**kwargs):
        captured.update(kwargs)
        return fake_conn

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=fake_connect))

    adapter = PostgreSQLAdapter.from_url("postgresql://user:p%40ss%20'quote'@pg.host:5433/my%20db")
    assert captured["host"] == "pg.host"
    assert captured["port"] == 5433
    assert captured["dbname"] == "my db"
    assert captured["user"] == "user"
    assert captured["password"] == "p@ss 'quote'"

    with pytest.raises(ValueError) as exc:
        PostgreSQLAdapter.from_url("mysql://u:topsecret@host/db")
    assert "topsecret" not in str(exc.value)

    with pytest.raises(RuntimeError, match="cancelled"):
        with adapter.bounded_execution("SELECT 1", timeout_seconds=0.02):
            pass
    assert fake_conn.cancelled.is_set()

    # Duplicate columns preserved in PostgresResult.fetch_record_batch
    cur = SimpleNamespace(description=[("a",), ("a",)], fetchall=lambda: [(1, 2)], close=lambda: None)
    res = PostgresResult(cur)
    tbl = res.fetch_record_batch().read_all()
    assert tbl.column_names == ["a", "a"]
    assert tbl.column(0).to_pylist() == [1]
    assert tbl.column(1).to_pylist() == [2]
    res.close()


# ---------------------------------------------------------------------------
# 3. bigquery.py
# ---------------------------------------------------------------------------


def test_bigquery_validates_ids_emulator_url_and_result_timeout(monkeypatch):
    from sqlctx.db.bigquery import BigQueryAdapter

    with pytest.raises(ValueError, match="project_id"):
        BigQueryAdapter(project_id="proj; DROP TABLE x")
    with pytest.raises(ValueError, match="location"):
        BigQueryAdapter(project_id="my-proj", location="US; DROP TABLE x")
    with pytest.raises(ValueError) as exc:
        BigQueryAdapter.from_url("postgres://u:secretpass@host/db")
    assert "secretpass" not in str(exc.value)

    # Emulator host with http:// prefix must NOT double-prefix and must keep caller credentials
    captured = {}

    class FakeClientOptions:
        def __init__(self, *, api_endpoint=None):
            self.api_endpoint = api_endpoint

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.project = kwargs.get("project")

    fake_bq = SimpleNamespace(Client=FakeClient)
    monkeypatch.setitem(sys.modules, "google", SimpleNamespace(cloud=SimpleNamespace(bigquery=fake_bq)))
    monkeypatch.setitem(sys.modules, "google.cloud", SimpleNamespace(bigquery=fake_bq))
    monkeypatch.setitem(sys.modules, "google.cloud.bigquery", fake_bq)
    monkeypatch.setitem(sys.modules, "google.api_core.client_options", SimpleNamespace(ClientOptions=FakeClientOptions))
    monkeypatch.setitem(sys.modules, "google.auth.credentials", SimpleNamespace(AnonymousCredentials=lambda: "ANON"))
    monkeypatch.setenv("BIGQUERY_EMULATOR_HOST", "http://127.0.0.1:9050")

    custom_creds = object()
    BigQueryAdapter(project_id="my-proj", credentials=custom_creds)
    assert captured["client_options"].api_endpoint == "http://127.0.0.1:9050"
    assert captured["credentials"] is custom_creds

    # bounded_execution passes remaining timeout to query_job.result(timeout=...)
    seen_timeouts = []

    class FakeRowIter:
        schema = []

        def __iter__(self):
            return iter([])

    class FakeJob:
        def result(self, timeout=None):
            seen_timeouts.append(timeout)
            return FakeRowIter()

        def cancel(self):
            pass

    adapter = BigQueryAdapter.__new__(BigQueryAdapter)
    adapter.client = SimpleNamespace(query=lambda sql, timeout=None: FakeJob())
    with adapter.bounded_execution("SELECT 1", timeout_seconds=5.0):
        pass
    assert seen_timeouts and 0 < seen_timeouts[0] <= 5.0


# ---------------------------------------------------------------------------
# 4. duckdb.py
# ---------------------------------------------------------------------------


def test_duckdb_hardening_external_access_config_allowlist_and_session_capture(tmp_path):
    from sqlctx.db.duckdb import DuckDBAdapter

    # Disallowed URL config key rejected
    with pytest.raises(ValueError, match="Disallowed DuckDB URL configuration option"):
        DuckDBAdapter.from_url("duckdb:///:memory:?allow_unsigned_extensions=true")

    # enable_external_access=False blocks filesystem reads
    secret_file = tmp_path / "secret.csv"
    secret_file.write_text("a\n1\n")
    adapter = DuckDBAdapter(":memory:", enable_external_access=False)
    try:
        with pytest.raises(Exception):
            adapter.execute(f"SELECT * FROM read_csv_auto('{secret_file}')")
    finally:
        adapter.close()

    # Close conn if init_sql fails
    with pytest.raises(Exception):
        DuckDBAdapter(":memory:", init_sql=["THIS IS INVALID SQL"])

    # _capture_session handles temp tables with generated columns & non-main schema
    adapter2 = DuckDBAdapter(
        ":memory:",
        init_sql=[
            "CREATE TEMP TABLE gen_tbl (a INT, b INT GENERATED ALWAYS AS (a * 2) VIRTUAL)",
            "INSERT INTO gen_tbl (a) VALUES (7)",
            "CREATE SCHEMA aux",
            "CREATE TABLE aux.base_tbl (id INT)",
        ],
    )
    try:
        cur = adapter2.cursor()
        try:
            assert cur.execute("SELECT a, b FROM gen_tbl").fetchone() == (7, 14)
        finally:
            cur.close()
        cols = adapter2.get_columns("base_tbl", schema="aux")
        assert cols == [{"column_name": "id", "data_type": "INTEGER"}]
    finally:
        adapter2.close()


# ---------------------------------------------------------------------------
# 5. motherduck.py
# ---------------------------------------------------------------------------


def test_motherduck_passes_token_via_config_strips_query_and_uses_schema_name(monkeypatch):
    import duckdb

    from sqlctx.db.motherduck import MotherDuckAdapter

    captured = {}

    class FakeConn:
        def __init__(self):
            self.queries = []

        def execute(self, sql, params=None):
            self.queries.append((sql, params))
            return SimpleNamespace(fetchall=lambda: [("id", "INTEGER")])

        def close(self):
            pass

    fake_conn = FakeConn()

    def fake_connect(conn_str, config=None):
        captured["conn_str"] = conn_str
        captured["config"] = config
        return fake_conn

    monkeypatch.setattr(duckdb, "connect", fake_connect)

    adapter = MotherDuckAdapter.from_url("duckdb://md:analytics?motherduck_token=tok_secret_123&attach_mode=single")
    assert adapter.database == "analytics"
    assert captured["conn_str"] == "md:analytics?attach_mode=single"
    assert "tok_secret_123" not in captured["conn_str"]
    assert captured["config"] == {"motherduck_token": "tok_secret_123"}

    cols = adapter.get_columns("orders", schema="sales")
    assert cols == [{"column_name": "id", "data_type": "INTEGER"}]
    sql, params = fake_conn.queries[-1]
    assert "schema_name" in sql
    assert "table_schema" not in sql
    assert params == ["orders", "sales"]

    with pytest.raises(ValueError) as exc:
        MotherDuckAdapter.from_url("postgres://u:secret@host/db")
    assert "secret" not in str(exc.value)


# ---------------------------------------------------------------------------
# 6. snowflake.py, clickhouse.py, databricks.py, spark.py
# ---------------------------------------------------------------------------


def test_snowflake_narrow_arrow_fallback_ceil_timeout_and_redacted_url():
    from sqlctx.db.snowflake import SnowflakeAdapter, SnowflakeResult

    # Non-AttributeError exception during native Arrow fetch must propagate (not silently fall back)
    bad_cursor = SimpleNamespace(
        description=[("a", None)],
        fetch_arrow_all=lambda: (_ for _ in ()).throw(RuntimeError("network drop")),
        fetchall=lambda: pytest.fail("Must not fall back on network errors"),
    )
    with pytest.raises(RuntimeError, match="network drop"):
        SnowflakeResult(bad_cursor).fetch_record_batch()

    # Empty native Arrow table preserves original int64 type (not pa.string())
    empty_tbl = pa.table({"id": pa.array([], type=pa.int64())})
    ok_cursor = SimpleNamespace(description=[("id", None)], fetch_arrow_all=lambda: empty_tbl)
    out = SnowflakeResult(ok_cursor).fetch_record_batch().read_all()
    assert out.schema.field("id").type == pa.int64()

    # Sub-second timeout rounds up to >= 1 instead of truncating to 0
    seen = []
    cur = SimpleNamespace(
        description=[("n", None)],
        execute=lambda sql, timeout=None: seen.append(timeout),
        close=lambda: None,
    )
    adapter = SnowflakeAdapter.__new__(SnowflakeAdapter)
    adapter.conn = SimpleNamespace(cursor=lambda: cur)
    with adapter.bounded_execution("SELECT 1", timeout_seconds=0.25):
        pass
    assert seen == [1]

    with pytest.raises(ValueError) as exc:
        SnowflakeAdapter.from_url("postgres://u:sf_secret@acct/db")
    assert "sf_secret" not in str(exc.value)


def test_clickhouse_duplicate_columns_ceil_timeout_and_duplicate_secure_param(monkeypatch):
    from sqlctx.db.clickhouse import ClickHouseAdapter, ClickHouseResult

    # Duplicate columns preserved in Arrow fetchone and fetchall
    dup_tbl = pa.Table.from_arrays([pa.array([1, 2]), pa.array([10, 20])], names=["id", "id"])
    res = ClickHouseResult(result=None, arrow_table=dup_tbl)
    assert res.fetchone() == (1, 10)
    assert res.fetchall() == [(2, 20)]

    # Duplicate ?secure= does not crash
    captured = {}
    monkeypatch.setattr(ClickHouseAdapter, "__init__", lambda self, **kw: captured.update(kw))
    ClickHouseAdapter.from_url("clickhouse://u:p@host/db?secure=true&secure=false")
    assert captured["secure"] is False

    # Sub-second timeout rounds up to integer 1
    seen = []
    adapter = ClickHouseAdapter.__new__(ClickHouseAdapter)
    adapter.client = SimpleNamespace(
        params={},
        query=lambda sql, settings=None: (
            seen.append(settings["max_execution_time"])
            or SimpleNamespace(result_rows=[(1,)], column_names=["a"], row_count=1)
        ),
    )
    with adapter.bounded_execution("SELECT 1", timeout_seconds=0.2):
        pass
    assert seen == [1]


def test_databricks_describe_filtering_unity_catalog_tables_and_password_token(monkeypatch):
    from sqlctx.db.databricks import DatabricksAdapter, DatabricksResult

    # Narrow Arrow fallback propagates RuntimeError
    bad_cursor = SimpleNamespace(
        description=[("a", None)],
        fetchall_arrow=lambda: (_ for _ in ()).throw(RuntimeError("oom")),
        fetchall=lambda: pytest.fail("Must not fall back on OOM"),
    )
    with pytest.raises(RuntimeError, match="oom"):
        DatabricksResult(bad_cursor).fetch_record_batch()

    # DESCRIBE stops at # Partition Information separator
    executed = []

    class Cur:
        description = [("col_name", None), ("data_type", None)]

        def execute(self, sql):
            executed.append(sql)

        def fetchall(self):
            return [
                ("id", "bigint", ""),
                ("dt", "date", ""),
                ("# Partition Information", "", ""),
                ("# col_name", "data_type", "comment"),
                ("dt", "date", ""),
            ]

        def close(self):
            pass

    adapter = DatabricksAdapter.__new__(DatabricksAdapter)
    adapter.conn = SimpleNamespace(cursor=lambda: Cur())
    adapter.catalog = "main"
    adapter.schema = "sales"

    cols = adapter.get_columns("orders")
    assert cols == [{"column_name": "id", "data_type": "bigint"}, {"column_name": "dt", "data_type": "date"}]
    assert executed[-1] == "DESCRIBE main.sales.orders"

    # Unity Catalog get_tables with catalog + schema vs catalog only
    adapter.get_tables()
    assert executed[-1] == "SHOW TABLES IN main.sales"

    adapter.schema = None
    adapter.get_tables()
    assert "main.information_schema.tables" in executed[-1]

    # Password token support in from_url
    captured = {}
    monkeypatch.setattr(DatabricksAdapter, "__init__", lambda self, **kw: captured.update(kw))
    DatabricksAdapter.from_url("databricks://token:dapi_secret_tok@host/sql/1.0/warehouses/1")
    assert captured["access_token"] == "dapi_secret_tok"


def test_spark_describe_filtering_and_cancel_on_poll_error(monkeypatch):
    from sqlctx.db.spark import SparkAdapter

    running = SimpleNamespace(INITIALIZED_STATE=0, PENDING_STATE=1, RUNNING_STATE=2, FINISHED_STATE=3)
    monkeypatch.setitem(sys.modules, "TCLIService.ttypes", SimpleNamespace(TOperationState=running))

    cancelled = False

    class PollFailCursor:
        def execute(self, sql, async_=False):
            pass

        def poll(self):
            raise RuntimeError("transport hiccup")

        def cancel(self):
            nonlocal cancelled
            cancelled = True

        def close(self):
            pass

    adapter = SparkAdapter.__new__(SparkAdapter)
    adapter.conn = SimpleNamespace(cursor=lambda: PollFailCursor())
    with pytest.raises(RuntimeError, match="transport hiccup"):
        with adapter.bounded_execution("SELECT 1", timeout_seconds=5.0):
            pass
    assert cancelled is True

    # DESCRIBE stops at # Partition Information
    cur = SimpleNamespace(
        description=[("col_name", None), ("data_type", None)],
        execute=lambda sql: None,
        fetchall=lambda: [("id", "int"), ("", "", ""), ("# Partition Information", "", ""), ("p", "string")],
        close=lambda: None,
    )
    adapter.conn = SimpleNamespace(cursor=lambda: cur)
    adapter.database = "default"
    assert adapter.get_columns("events") == [{"column_name": "id", "data_type": "int"}]


# ---------------------------------------------------------------------------
# 7. adbc.py
# ---------------------------------------------------------------------------


def test_adbc_driver_allowlist_url_parsing_db_schema_filter_and_dialect(monkeypatch):
    from sqlctx.db.adbc import ADBCAdapter

    # Disallowed shared library paths & arbitrary python modules rejected
    for bad_url in (
        "adbc:///tmp/evil.so",
        "adbc://../evil.so",
        "adbc://adbc_driver_evil",
        "adbc://os",
        "adbc://sqlite?entrypoint=system",
        "adbc://sqlite?driver=/tmp/evil.so",
        "adbc://sqlite?additional_search_paths=/tmp",
    ):
        with pytest.raises(ValueError):
            ADBCAdapter.from_url(bad_url)

    with pytest.raises(ValueError):
        ADBCAdapter(driver="/tmp/evil.so")
    with pytest.raises(ValueError):
        ADBCAdapter(driver="sqlite", entrypoint="evil_sym")

    # sqlite:///abs/path preserves leading '/' and nested URI query params are preserved
    captured = []
    monkeypatch.setattr(
        ADBCAdapter, "__init__", lambda self, driver, uri=None, **kw: captured.append((driver, uri, kw))
    )
    ADBCAdapter.from_url("sqlite:///tmp/test.db")
    assert captured[-1][:2] == ("sqlite", "/tmp/test.db")
    ADBCAdapter.from_url("sqlite:////tmp/test.db")
    assert captured[-1][:2] == ("sqlite", "/tmp/test.db")
    ADBCAdapter.from_url("sqlite:///:memory:")
    assert captured[-1][:2] == ("sqlite", ":memory:")
    ADBCAdapter.from_url("adbc://postgresql/postgresql://host/db?sslmode=require&connect_timeout=5")
    assert captured[-1][:2] == ("postgresql", "postgresql://host/db?sslmode=require&connect_timeout=5")
    assert captured[-1][2].get("db_kwargs") is None

    # get_columns passes db_schema_filter (not db_schema)
    seen_kwargs = {}

    def fake_table_schema(**kwargs):
        seen_kwargs.update(kwargs)
        return pa.schema([("id", pa.int64())])

    adapter = ADBCAdapter.__new__(ADBCAdapter)
    adapter._driver_name = "postgresql"
    adapter.conn = SimpleNamespace(adbc_get_table_schema=fake_table_schema)
    cols = adapter.get_columns("orders", schema="public")
    assert cols == [{"column_name": "id", "data_type": "int64"}]
    assert seen_kwargs == {"table_name": "orders", "db_schema_filter": "public"}

    # dialect always returns str (even for flightsql)
    adapter._driver_name = "flightsql"
    assert adapter.dialect == ""
    assert isinstance(adapter.dialect, str)


def test_motherduck_serialized_reads_keep_connection_open():
    import duckdb

    from sqlctx.db.motherduck import MotherDuckAdapter

    adapter = MotherDuckAdapter.__new__(MotherDuckAdapter)
    with duckdb.connect() as adapter.conn:
        assert adapter.cursor().execute("select 1").fetchone() == (1,)
        assert adapter.cursor().execute_bounded("select 2").fetchone() == (2,)
        assert adapter.execute("select 3").fetchone() == (3,)


def test_explicit_duckdb_config_reaches_layer_without_url_privileges(tmp_path):
    from sqlctx import SemanticLayer
    from sqlctx.project import ProjectContext

    (tmp_path / "sqlctx.yaml").write_text("""
connection:
  type: duckdb
  path: ":memory:"
  config:
    allow_unsigned_extensions: false
    threads: 2
  init_sql:
    - create temporary table ready as select 42 as answer
""")
    project = ProjectContext.discover(tmp_path)
    resolved = project.resolve_connection(required=True)
    with SemanticLayer(connection=resolved.for_layer()) as layer:
        assert layer.conn.execute("select answer, current_setting('threads') from ready").fetchone() == (42, 2)

    override = project.resolve_connection(connection="duckdb:///:memory:?allow_unsigned_extensions=false")
    with pytest.raises(ValueError, match="Disallowed DuckDB URL"):
        SemanticLayer(connection=override.for_layer())


def test_project_and_db_option_preserve_literal_path_escapes(tmp_path):
    import duckdb

    from sqlctx import SemanticLayer
    from sqlctx.project import ProjectContext

    for name, number in (("sales%20data.duckdb", 1), ("sales data.duckdb", 2)):
        with duckdb.connect(str(tmp_path / name)) as db:
            db.execute("create table marker as select ? as n", [number])
    (tmp_path / "sqlctx.yaml").write_text("connection:\n  type: duckdb\n  path: sales%20data.duckdb\n")
    project = ProjectContext.discover(tmp_path)
    for resolved in (
        project.resolve_connection(required=True),
        project.resolve_connection(database="sales%20data.duckdb"),
    ):
        with SemanticLayer(connection=resolved.for_layer()) as layer:
            assert layer.conn.execute("select n from marker").fetchone() == (1,)


@pytest.mark.parametrize("adapter_kind", ["duckdb", "motherduck"])
def test_duckdb_discovery_honors_catalog_and_temp_shadowing(adapter_kind):
    from sqlctx import Model, SemanticLayer
    from sqlctx.db.duckdb import DuckDBAdapter
    from sqlctx.db.motherduck import MotherDuckAdapter

    db = DuckDBAdapter(
        init_sql=[
            "create table orders(local_id integer)",
            "attach ':memory:' as analytics",
            "create table analytics.main.orders(remote_id integer)",
            "create temp table orders(temp_id integer)",
        ]
    )
    adapter = db
    if adapter_kind == "motherduck":
        adapter = MotherDuckAdapter.__new__(MotherDuckAdapter)
        adapter.conn = db.conn
    with SemanticLayer(connection=adapter, auto_register=False) as layer:
        assert {"table_name": "orders", "schema": "analytics.main"} in adapter.get_tables()
        assert {"table_name": "orders", "schema": "temp.main"} in adapter.get_tables()
        for table, column in (
            ("orders", "temp_id"),
            ("analytics.main.orders", "remote_id"),
            ("memory.main.orders", "local_id"),
        ):
            model = Model(name=column, table=table, auto_dimensions=True)
            layer.add_model(model)
            assert [dim.name for dim in model.dimensions] == [column]


@pytest.mark.parametrize("configured", [0.2, 1.25])
def test_clickhouse_keeps_fractional_client_timeout(configured):
    from sqlctx.db.clickhouse import ClickHouseAdapter

    submitted = []
    adapter = ClickHouseAdapter.__new__(ClickHouseAdapter)

    def query(sql, *, settings):
        submitted.append(settings["max_execution_time"])
        return SimpleNamespace(result_rows=[(1,)], column_names=["n"], row_count=1)

    adapter.client = SimpleNamespace(params={"max_execution_time": str(configured)}, query=query)
    with adapter.bounded_execution("select 1", 5.0):
        pass
    assert submitted == [configured]


@pytest.mark.parametrize("kind", ["spark", "databricks"])
def test_describe_hash_prefixed_columns(kind):
    from sqlctx.db.databricks import DatabricksAdapter
    from sqlctx.db.spark import SparkAdapter

    adapter_type = SparkAdapter if kind == "spark" else DatabricksAdapter
    adapter = adapter_type.__new__(adapter_type)
    adapter.schema = adapter.database = "sales"
    rows = [
        ("# orders", "int"),
        ("# Partition Information", "string"),
        ("region", "string"),
        ("# Partition Information", ""),
        ("# col_name", "data_type"),
        ("region", "string"),
    ]
    adapter.conn = SimpleNamespace(
        cursor=lambda: SimpleNamespace(
            execute=lambda sql: None,
            description=[("col_name",), ("data_type",)],
            fetchall=lambda: rows,
            close=lambda: None,
        )
    )
    assert [item["column_name"] for item in adapter.get_columns("orders")] == [
        "# orders",
        "# Partition Information",
        "region",
    ]
