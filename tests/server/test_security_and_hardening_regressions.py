"""Regression tests for Python server security, TLA+ invariants, apps XSS, and PG wire hardening."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from sqlctx import Dimension, Metric, Model, Relationship, SecurityPolicy, Segment, SemanticLayer
from sqlctx.api_server import create_app
from sqlctx.server import common


def _make_secure_layer(*, enforce_visibility: bool = True) -> SemanticLayer:
    layer = SemanticLayer(enforce_visibility=enforce_visibility)
    layer.adapter.execute(
        "CREATE TABLE orders (id INT, tenant_id INT, status VARCHAR, amount DOUBLE, secret_col VARCHAR, secret_ts TIMESTAMP)"
    )
    layer.adapter.execute(
        "INSERT INTO orders VALUES (1, 1, 'paid', 100.0, 's1', TIMESTAMP '2026-01-01 00:00:00'), "
        "(2, 2, 'open', 50.0, 's2', TIMESTAMP '2026-01-02 00:00:00')"
    )
    layer.adapter.execute("CREATE TABLE customers (id INT, tenant_id INT, name VARCHAR, ssn VARCHAR)")
    layer.adapter.execute("INSERT INTO customers VALUES (1, 1, 'Alice', '111-11'), (2, 2, 'Bob', '222-22')")
    layer.adapter.execute("CREATE TABLE secret_table (id INT, val INT)")
    layer.adapter.execute("INSERT INTO secret_table VALUES (1, 999)")

    orders = Model(
        name="orders",
        table="orders",
        primary_key="id",
        default_time_dimension="secret_ts",
        dimensions=[
            Dimension(name="id", sql="id", type="categorical", public=False),
            Dimension(name="status", sql="status", type="categorical", public=True),
            Dimension(name="secret_col", sql="secret_col", type="categorical", public=False),
            Dimension(name="secret_ts", sql="secret_ts", type="time", granularity="day", public=False),
        ],
        metrics=[
            Metric(
                name="revenue",
                agg="sum",
                sql="amount",
                public=True,
                filters=["secret_col = 's1'"],
                drill_fields=["status", "secret_col"],
            ),
            Metric(name="hidden_base", agg="count", public=False),
            Metric(
                name="derived_from_hidden",
                type="derived",
                base_metric="hidden_base",
                expr="hidden_base * 2",
                public=True,
            ),
        ],
        segments=[
            Segment(name="paid_only", sql="status = 'paid'", public=True),
            Segment(name="secret_seg", sql="secret_col = 's1'", public=False),
            Segment(name="public_seg_on_hidden", sql="secret_col = 's1'", public=True),
        ],
        relationships=[
            Relationship(name="customer", to="customers", sql="orders.id = customers.id", type="many_to_one"),
            Relationship(name="secret_rel", to="secret_model", sql="orders.id = secret_model.id", type="many_to_one"),
        ],
        security=SecurityPolicy(
            access="{{ user.role == 'analyst' }}",
            row_filters=["tenant_id = {{ user.tenant_id }}"],
        ),
    )
    orders._source_file = "/srv/host/private/models/orders.yml"

    customers = Model(
        name="customers",
        table="customers",
        primary_key="id",
        dimensions=[
            Dimension(name="id", sql="id", type="categorical", public=True),
            Dimension(name="name", sql="name", type="categorical", public=True),
            Dimension(name="ssn", sql="ssn", type="categorical", public=False),
        ],
        metrics=[Metric(name="customer_count", agg="count", public=True)],
        security=SecurityPolicy(access=True),
    )
    customers._source_file = "/srv/host/private/models/customers.yml"

    secret_model = Model(
        name="secret_model",
        table="secret_table",
        primary_key="id",
        dimensions=[Dimension(name="id", sql="id", type="categorical", public=True)],
        metrics=[Metric(name="secret_total", agg="sum", sql="val", public=True)],
        security=SecurityPolicy(access="{{ user.role == 'admin' }}"),
    )
    secret_model._source_file = "/srv/host/private/models/secret.yml"

    layer.add_model(orders)
    layer.add_model(customers)
    layer.add_model(secret_model)
    return layer


# ---------------------------------------------------------------------------
# 1. HTTP API Server Security & Middleware Hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_token", ["", "   ", "\t\n"])
def test_api_rejects_empty_or_whitespace_auth_token(bad_token):
    with pytest.raises(ValueError, match="auth_token"):
        create_app(SemanticLayer(), auth_token=bad_token)


def test_api_auth_gates_openapi_docs_and_redoc():
    app = create_app(SemanticLayer(), auth_token="top-secret")
    client = TestClient(app)

    for path in ("/openapi.json", "/docs", "/redoc"):
        assert client.get(path).status_code == 401
        res = client.get(path, headers={"Authorization": "Bearer top-secret"})
        assert res.status_code == 200


def test_api_max_request_body_middleware_invalid_content_length_and_delete():
    app = create_app(SemanticLayer(), max_request_body_bytes=32)
    client = TestClient(app)

    # Non-integer or negative Content-Length -> HTTP 400 (not 500)
    for bad_cl in ("not-a-number", "-5"):
        res = client.post("/raw", content=b"{}", headers={"Content-Length": bad_cl, "Content-Type": "application/json"})
        assert res.status_code == 400

    # Oversized DELETE body -> HTTP 413
    res = client.request("DELETE", "/models", content=b"x" * 100)
    assert res.status_code == 413


def test_api_cors_wildcard_never_sets_allow_credentials():
    app = create_app(SemanticLayer(), cors_origins=["*"])
    client = TestClient(app)
    res = client.options(
        "/models",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert res.headers.get("access-control-allow-credentials") != "true"
    assert res.headers.get("access-control-allow-origin") == "*"


def test_api_secure_cookies_attribute():
    app = create_app(SemanticLayer(), auth_token="secret-pw", secure_cookies=True)
    client = TestClient(app, base_url="http://localhost:4400")
    login = client.post("/auth/session", headers={"Authorization": "Bearer secret-pw"})
    assert login.status_code == 200
    assert "secure" in login.headers.get("set-cookie", "").lower()

    logout = client.delete("/auth/session")
    assert logout.status_code == 204
    assert "secure" in logout.headers.get("set-cookie", "").lower()


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * INTO new_tbl FROM range(2)",
        "MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN UPDATE SET a = 1",
        "COPY (SELECT 1) TO '/tmp/out.csv'",
        "TRUNCATE TABLE orders",
        "   ;   ",
    ],
)
def test_api_raw_rejects_dml_ddl_into_merge_copy_truncate(sql):
    app = create_app(SemanticLayer())
    client = TestClient(app)
    res = client.post("/raw", json={"query": sql})
    assert res.status_code == 400


def test_http_catalog_endpoints_enforce_access_visibility_and_strip_source_file():
    layer = _make_secure_layer(enforce_visibility=True)
    app = create_app(
        layer,
        auth_token="tok",
        trust_user_header=True,
        enforce_visibility=True,
    )
    client = TestClient(app)
    analyst_headers = {
        "Authorization": "Bearer tok",
        "X-sqlctx-User": '{"role": "analyst", "tenant_id": 1}',
    }

    # /models: secret_model must be excluded; orders hidden dims/metrics/segments/keys redacted
    models_res = client.get("/models", headers=analyst_headers)
    assert models_res.status_code == 200
    raw_models_list = models_res.json()
    models_by_name = {m["name"]: m for m in raw_models_list}
    assert "secret_model" not in models_by_name
    assert "orders" in models_by_name
    orders_data = models_by_name["orders"]
    assert orders_data.get("primary_key") is None  # id is public=False
    assert orders_data.get("default_time_dimension") is None  # secret_ts is public=False
    dim_names = [d["name"] if isinstance(d, dict) else d for d in orders_data["dimensions"]]
    metric_names = [m["name"] if isinstance(m, dict) else m for m in orders_data["metrics"]]
    assert dim_names == ["status"]
    assert metric_names == ["revenue", "derived_from_hidden"]
    assert "secret_col" not in str(orders_data)
    assert "hidden_base" not in str(orders_data)
    assert "secret_seg" not in str(orders_data)
    assert "secret_model" not in str(orders_data)

    # /graph: respects access and strips hidden fields
    graph_res = client.get("/graph", headers=analyst_headers)
    assert graph_res.status_code == 200
    graph_json = graph_res.json()
    raw_models = graph_json.get("models", [])
    graph_models = raw_models if isinstance(raw_models, dict) else {m["name"]: m for m in raw_models}
    assert "secret_model" not in graph_models
    assert "orders" in graph_models
    assert "source_file" not in graph_models["orders"]
    assert "secret_col" not in str(graph_json)

    # /describe: enforces access, redacts filters/drill_fields/segments/keys, and strips host _source_file
    describe_res = client.get("/describe", headers=analyst_headers)
    assert describe_res.status_code == 200
    desc = describe_res.json()
    desc_models = desc["models"] if isinstance(desc["models"], dict) else {m["name"]: m for m in desc["models"]}
    assert "secret_model" not in desc_models
    assert "/srv/host/private" not in str(desc)
    assert "source_file" not in desc_models["orders"]
    assert "secret_col" not in str(desc_models["orders"])
    assert "hidden_base" not in str(desc_models["orders"])
    assert "secret_seg" not in str(desc_models["orders"])


def test_api_cache_isolation_on_generation_change_during_compile_and_fallback(monkeypatch):
    from sqlctx.core.result_cache import ResultCache

    layer = SemanticLayer()
    layer.result_cache = ResultCache(max_bytes=1024 * 1024)
    layer.adapter.execute("CREATE TABLE items (id INT, val INT)")
    layer.adapter.execute("INSERT INTO items VALUES (1, 10)")
    layer.add_model(
        Model(
            name="items",
            table="items",
            primary_key="id",
            dimensions=[Dimension(name="id", sql="id", type="categorical")],
            metrics=[Metric(name="total", agg="sum", sql="val")],
        )
    )
    app = create_app(layer)
    client = TestClient(app)

    # Bump result_generation mid-compile on /query -> must NOT insert into cache
    original_compile = layer.compile

    def compile_with_bump(*args, **kwargs):
        res = original_compile(*args, **kwargs)
        layer._generation += 1
        return res

    monkeypatch.setattr(layer, "compile", compile_with_bump)
    resp = client.post("/query", json={"metrics": ["items.total"], "dimensions": ["items.id"]})
    assert resp.status_code == 200
    assert resp.json()["rows"] == [{"id": 1, "total": 10}]
    assert len(layer.result_cache._store) == 0


# ---------------------------------------------------------------------------
# 2. MCP Server Security, Bounds, and TLA+ Invariants
# ---------------------------------------------------------------------------


def test_mcp_catalog_tools_enforce_access_visibility_bounds_and_strip_source_file(monkeypatch):
    from tests.optional_dep_stubs import ensure_fake_mcp

    ensure_fake_mcp()
    import sqlctx.mcp_server as mcp_mod

    layer = _make_secure_layer(enforce_visibility=True)
    monkeypatch.setattr(mcp_mod, "_layer", layer)
    monkeypatch.setattr(mcp_mod, "_user_attributes", {"role": "analyst", "tenant_id": 1})

    # search_semantic_catalog hides secret_model and hidden fields
    search = mcp_mod.search_semantic_catalog("secret")
    assert "secret_model" not in str(search)
    assert "secret_col" not in str(search)

    # Query length bound
    with pytest.raises(ValueError, match="maximum length"):
        mcp_mod.search_semantic_catalog("a" * 2000)

    # explain_metric rejects inaccessible model & hidden metric
    with pytest.raises(Exception):
        mcp_mod.explain_metric("secret_model.secret_total")
    with pytest.raises(Exception):
        mcp_mod.explain_metric("orders.hidden_base")
    visible_metric = mcp_mod.explain_metric("orders.revenue")
    assert visible_metric["metric"] in ("revenue", "orders.revenue")
    assert not visible_metric.get("filters")
    assert "secret_col" not in str(visible_metric)

    # get_models bounds model_names count & strips source_file in HTTP context
    with pytest.raises(ValueError, match="model_names"):
        mcp_mod.get_models(model_names=[f"m{i}" for i in range(250)])

    token = mcp_mod._request_context.set((layer, {"role": "analyst", "tenant_id": 1}))
    try:
        models_out = mcp_mod.get_models(model_names=["orders", "customers", "secret_model"])
        returned_models = models_out["models"] if isinstance(models_out["models"], dict) else {m["name"]: m for m in models_out["models"]}
        assert "secret_model" not in returned_models
        assert "orders" in returned_models
        assert "/srv/host/private" not in str(models_out)
        assert "secret_col" not in str(models_out)

        explained_http = mcp_mod.explain_metric("orders.revenue")
        assert "source_file" not in explained_http

        graph_out = mcp_mod.get_semantic_graph()
        graph_models = (
            graph_out["models"] if isinstance(graph_out["models"], dict) else {m["name"]: m for m in graph_out["models"]}
        )
        assert "secret_model" not in graph_models
        assert "/srv/host/private" not in str(graph_out)

        from sqlctx.core.semantic_layer import SecurityError

        with pytest.raises(SecurityError, match="Access denied"):
            mcp_mod.validate_query(metrics=["secret_model.secret_total"])

        catalog_str = mcp_mod.catalog_resource()
        assert "secret_model" not in catalog_str
        assert "secret_col" not in catalog_str
    finally:
        mcp_mod._request_context.reset(token)


def test_mcp_worker_tool_routes_through_run_query_in_worker(monkeypatch):
    from tests.optional_dep_stubs import ensure_fake_mcp

    ensure_fake_mcp()
    import sqlctx.mcp_server as mcp_mod

    called = []
    registered = []

    async def fake_run_query_in_worker(fn, *args, **kwargs):
        called.append(getattr(fn, "__name__", repr(fn)))
        return fn(*args, **kwargs)

    def capture_tool(**options):
        def _dec(fn):
            registered.append(fn)
            return fn

        return _dec

    monkeypatch.setattr(mcp_mod, "run_query_in_worker", fake_run_query_in_worker)
    monkeypatch.setattr(mcp_mod.mcp, "tool", capture_tool)

    def sample_tool():
        return {"ok": True}

    mcp_mod._worker_tool()(sample_tool)
    assert registered
    result = asyncio.run(registered[0]())
    assert result == {"ok": True}
    assert called == ["sample_tool"]


def test_mcp_run_sql_normalizes_and_uses_preagg_fallback(monkeypatch):
    from tests.optional_dep_stubs import ensure_fake_mcp

    ensure_fake_mcp()
    import sqlctx.mcp_server as mcp_mod

    layer = SemanticLayer()
    layer.adapter.execute("CREATE TABLE orders (id INT, amount DOUBLE)")
    layer.adapter.execute("INSERT INTO orders VALUES (1, 10.0)")
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[Dimension(name="id", sql="id", type="categorical")],
            metrics=[Metric(name="total", agg="sum", sql="amount")],
        )
    )
    monkeypatch.setattr(mcp_mod, "_layer", layer)
    monkeypatch.setattr(mcp_mod, "_user_attributes", None)

    # Multi-statement rejected even when controls inactive
    with pytest.raises(ValueError, match="Multiple SQL statements"):
        mcp_mod.run_sql("SELECT 1; SELECT 2")

    # Verify _execute_with_preagg_fallback is invoked
    fallback_called = []
    orig_fallback = layer._execute_with_preagg_fallback

    def spy_fallback(*args, **kwargs):
        fallback_called.append(True)
        return orig_fallback(*args, **kwargs)

    monkeypatch.setattr(layer, "_execute_with_preagg_fallback", spy_fallback)
    ok = mcp_mod.run_sql("SELECT total FROM orders")
    assert "rows" in ok
    assert fallback_called == [True]


def test_mcp_create_chart_png_uses_run_bounded_task(monkeypatch):
    from tests.optional_dep_stubs import ensure_fake_mcp

    ensure_fake_mcp()
    import sqlctx.mcp_server as mcp_mod

    layer = SemanticLayer()
    layer.adapter.execute("CREATE TABLE sales (region VARCHAR, amount DOUBLE)")
    layer.adapter.execute("INSERT INTO sales VALUES ('US', 42.0)")
    layer.add_model(
        Model(
            name="sales",
            table="sales",
            primary_key="region",
            dimensions=[Dimension(name="region", sql="region", type="categorical")],
            metrics=[Metric(name="total", agg="sum", sql="amount")],
        )
    )
    monkeypatch.setattr(mcp_mod, "_layer", layer)
    monkeypatch.setattr(mcp_mod, "_user_attributes", None)

    bounded_calls = []

    def fake_bounded(fn, *args, **kwargs):
        bounded_calls.append(fn)
        return {"mark": "bar"}, "ZmFrZXBuZw=="

    monkeypatch.setattr(mcp_mod, "run_bounded_task", fake_bounded)
    res = mcp_mod.create_chart(
        metrics=["sales.total"],
        dimensions=["sales.region"],
        chart_type="bar",
    )
    assert bounded_calls, "PNG rendering must execute inside run_bounded_task"
    assert res["png_base64"] == "ZmFrZXBuZw=="


# ---------------------------------------------------------------------------
# 3. Apps XSS & Template Injection
# ---------------------------------------------------------------------------


def test_apps_build_chart_html_prevents_vendor_placeholder_injection():
    from sqlctx.apps import build_chart_html

    # Attacker-controlled title/data contains {{VEGA_VENDOR_JS}} marker
    spec = {
        "title": "Injected {{VEGA_VENDOR_JS}} title",
        "data": {"values": [{"x": "{{VEGA_VENDOR_JS}}", "y": 1}]},
        "mark": "bar",
    }
    html = build_chart_html(spec)
    # Placeholder must remain literal inside the JSON spec, NOT replaced with vendor JS
    assert "Injected {{VEGA_VENDOR_JS}} title" in html


def test_apps_chart_sources_have_no_innerhtml_and_enable_vega_ast():
    root = Path(__file__).resolve().parents[2] / "sqlctx" / "apps"
    widget_html = (root / "chart_widget.html").read_text(encoding="utf-8")
    chart_ts = (root / "web" / "chart-app.ts").read_text(encoding="utf-8")

    assert ".innerHTML" not in widget_html
    assert "textContent" in widget_html
    assert "replaceChildren" in widget_html
    assert "ast: true" in widget_html

    assert ".innerHTML" not in chart_ts
    assert "textContent" in chart_ts
    assert "replaceChildren" in chart_ts


# ---------------------------------------------------------------------------
# 4. server/common.py, connection.py, pg_catalog.py, server.py Hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_sql",
    [
        "WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d",
        "SELECT * INTO new_orders FROM orders",
        "COPY orders TO '/tmp/a.csv'",
        "TRUNCATE TABLE orders",
        "SELECT 1; SELECT 2",
    ],
)
def test_common_bounded_sql_rejects_dml_into_copy_truncate_and_multistmt(bad_sql):
    with pytest.raises(ValueError):
        common.bounded_sql(bad_sql, "duckdb")


@pytest.mark.parametrize(
    "sql,dialect",
    [
        ("SELECT * FROM t LIMIT 5 PERCENT", "duckdb"),
        ("SELECT TOP 5 WITH TIES * FROM t ORDER BY id", "tsql"),
        ("SELECT * FROM t ORDER BY id FETCH FIRST 5 ROWS WITH TIES", "postgres"),
        ("SELECT * FROM t LIMIT 2 BY id", "clickhouse"),
        ("SELECT 1 AS a UNION ALL SELECT 2 AS a LIMIT 10", "clickhouse"),
    ],
)
def test_common_bounded_sql_wraps_special_limits_and_clickhouse_set_ops(sql, dialect):
    bounded = common.bounded_sql(sql, dialect)
    assert "_sqlctx_result" in bounded


def test_pg_connection_cursor_closed_on_success_and_error_and_respects_limits():
    from tests.optional_dep_stubs import ensure_fake_riffq

    ensure_fake_riffq()
    from sqlctx.server.connection import SemanticLayerConnection

    layer = SemanticLayer()
    layer.adapter.execute("CREATE TABLE nums (n INT)")
    layer.adapter.execute("INSERT INTO nums SELECT range FROM range(20)")

    closed_count = 0
    orig_cursor = layer.adapter.cursor

    class _TrackingCursor:
        def __init__(self, inner):
            self._inner = inner

        def close(self):
            nonlocal closed_count
            closed_count += 1
            return self._inner.close()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    layer.adapter.cursor = lambda: _TrackingCursor(orig_cursor())
    conn = SemanticLayerConnection(1, None, layer, server_limits=common.ServerLimits(max_rows=5))

    captured = []
    conn._handle_query("SELECT n FROM nums ORDER BY n LIMIT 3", lambda batch, **kw: captured.append(batch))
    assert closed_count >= 1
    assert len(captured) == 1

    # Row cap enforced on PG wire query
    prev = closed_count
    with pytest.raises(ValueError, match="limit"):
        conn._handle_query("SELECT n FROM nums", lambda batch, **kw: None)
    assert closed_count > prev


def test_pg_connection_parameter_inlining_dialect_fail_closed_and_nonfinite_decimal():
    from tests.optional_dep_stubs import ensure_fake_riffq

    ensure_fake_riffq()
    from sqlctx.server.connection import ParameterError, inline_parameters

    # Target-dialect ClickHouse tokenization works
    assert inline_parameters("SELECT $1", [42], dialect="clickhouse", native=None) == "SELECT 42"

    # Unterminated string fails closed instead of silently splicing raw text
    with pytest.raises(ParameterError):
        inline_parameters("SELECT 'unterminated $1", [1], dialect="postgres", native=None)

    # Non-finite Decimal renders safely as CAST(... AS DOUBLE) without InvalidOperation or bare NaN/sNaN
    assert "CAST('NAN' AS DOUBLE" in inline_parameters("SELECT $1", [Decimal("NaN")], dialect="postgres", native=None).upper()
    assert "CAST('NAN' AS DOUBLE" in inline_parameters("SELECT $1", [Decimal("sNaN")], dialect="postgres", native=None).upper()
    assert "CAST('INFINITY' AS DOUBLE" in inline_parameters("SELECT $1", [Decimal("Infinity")], dialect="postgres", native=None).upper()
    assert "CAST('-INFINITY' AS DOUBLE" in inline_parameters("SELECT $1", [Decimal("-Infinity")], dialect="postgres", native=None).upper()


def test_pg_connection_auth_constant_time_and_defers_session_user():
    from tests.optional_dep_stubs import ensure_fake_riffq

    ensure_fake_riffq()
    from sqlctx.server.connection import SemanticLayerConnection

    conn = SemanticLayerConnection(1, None, SemanticLayer(), username="alice", password="secret123")
    outcomes = []
    assert conn.session_user is None
    conn.handle_auth("alice", "wrong", "127.0.0.1", callback=outcomes.append)
    assert outcomes[-1] is False
    assert conn.session_user is None
    conn.handle_auth("alice", "secret123", "127.0.0.1", callback=outcomes.append)
    assert outcomes[-1] is True
    assert conn.session_user == "alice"


def test_pg_connection_show_restricted_and_visible_models_catches_security_error():
    from tests.optional_dep_stubs import ensure_fake_riffq

    ensure_fake_riffq()
    from sqlctx.server.connection import ReadOnlyError, SemanticLayerConnection, require_read_only

    # Safe SHOW targets allowed; arbitrary SHOW targets rejected
    require_read_only("SHOW server_version", "postgres", native=None)
    with pytest.raises(ReadOnlyError):
        require_read_only("SHOW SECRETS", "duckdb", native=None)

    # _visible_model_names catches per-model SecurityError without failing whole catalog
    layer = SemanticLayer()
    layer.add_model(
        Model(
            name="ok_model",
            table="ok_tbl",
            dimensions=[Dimension(name="id", sql="id", type="categorical")],
            security=SecurityPolicy(access=True),
        )
    )
    layer.add_model(
        Model(
            name="broken_access_model",
            table="bad_tbl",
            dimensions=[Dimension(name="id", sql="id", type="categorical")],
            security=SecurityPolicy(access="{{ user.missing_attr.nested }}"),
        )
    )
    conn = SemanticLayerConnection(1, None, layer, user_attrs_map={"analyst": {"role": "analyst"}})
    conn.session_user = "analyst"
    visible = conn._visible_model_names()
    assert "ok_model" in visible
    assert "broken_access_model" not in visible


def test_pg_catalog_disables_external_access_allowlists_types_and_keys_by_generation():
    from sqlctx.server.pg_catalog import PgCatalog

    layer = SemanticLayer()
    layer.adapter.execute("CREATE TABLE t1 (id INT)")
    layer.add_model(
        Model(
            name="m1",
            table="t1",
            dimensions=[
                Dimension(name="id", sql="id", type="categorical", data_type="INT); CREATE TABLE pwn (x INT); --"),
            ],
        )
    )

    catalog = PgCatalog(layer)
    # Query must succeed with malicious data_type sanitized to VARCHAR and no SQL injection
    table = catalog.query(
        "SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_name = 'm1'",
        visible_models=frozenset({"m1"}),
        include_sources=False,
    )
    rows = table.to_pylist()
    assert rows
    assert all("pwn" not in str(r) for r in rows)

    # External access is disabled inside the catalog DuckDB connection
    with pytest.raises(Exception):
        catalog.query(
            "SELECT * FROM read_csv_auto('/etc/passwd')",
            visible_models=frozenset({"m1"}),
            include_sources=False,
        )

    # Cache key includes result_generation
    keys_before = set(catalog._databases.keys())
    layer._generation += 1
    catalog.query("SELECT 1", visible_models=frozenset({"m1"}), include_sources=False)
    keys_after = set(catalog._databases.keys())
    assert keys_after != keys_before
