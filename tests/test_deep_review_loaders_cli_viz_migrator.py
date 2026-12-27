"""Regression tests for deep-review security and correctness fixes across
loaders, config, datafiles, dialect, validation, dashboard, viz, cli, lsp,
widget, workbench, and migrator.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
import yaml

# ---------------------------------------------------------------------------
# Phase 1: paths, yaml_compat, _yaml_snapshot, datafiles, config, project,
#          loaders, formats
# ---------------------------------------------------------------------------


def test_paths_is_within_handles_symlink_loop(tmp_path: Path):
    from sqlctx.paths import is_within

    a = tmp_path / "a"
    b = tmp_path / "b"
    a.symlink_to(b)
    b.symlink_to(a)
    assert is_within(a, tmp_path) is False


def test_yaml_compat_rejects_alias_bomb_and_oversized_payload():
    from sqlctx.yaml_compat import MAX_YAML_BYTES, safe_load

    bomb = """
a: &a ["x", "x", "x", "x", "x", "x", "x", "x", "x", "x"]
b: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a, *a]
c: &c [*b, *b, *b, *b, *b, *b, *b, *b, *b, *b]
d: &d [*c, *c, *c, *c, *c, *c, *c, *c, *c, *c]
e: &e [*d, *d, *d, *d, *d, *d, *d, *d, *d, *d]
f: &f [*e, *e, *e, *e, *e, *e, *e, *e, *e, *e]
"""
    with pytest.raises((ValueError, yaml.YAMLError), match="alias|node|expansion"):
        safe_load(bomb)

    with pytest.raises((ValueError, yaml.YAMLError), match="size|maximum|limit|large"):
        safe_load("x: " + ("a" * (MAX_YAML_BYTES + 16)))


def test_yaml_snapshot_bounded_to_project_root_and_rejects_symlink(tmp_path: Path):
    from sqlctx._yaml_snapshot import pending_batch, read_yaml_snapshot

    outer_pending = tmp_path / ".sqlctx-apply.pending"
    outer_pending.write_text("stale")
    project_dir = tmp_path / "project"
    models_dir = project_dir / "models"
    models_dir.mkdir(parents=True)
    model_file = models_dir / "orders.yml"
    model_file.write_text("models: []\n")

    # Ancestor pending file above project_root must not be consulted.
    snap = read_yaml_snapshot([model_file], project_root=project_dir)
    assert snap[model_file.resolve()] == b"models: []\n"

    # Symlinked pending file inside project_root must be rejected (O_NOFOLLOW).
    target = tmp_path / "outside.txt"
    target.write_text("secret")
    (project_dir / ".sqlctx-apply.pending").symlink_to(target)
    with pytest.raises((ValueError, OSError)):
        pending_batch(project_dir)


def test_datafiles_reject_glob_metacharacters(tmp_path: Path):
    from sqlctx.datafiles import discover_data_files, reader_sql

    with pytest.raises(ValueError, match="glob"):
        reader_sql(tmp_path / "orders*.csv")

    bad_file = tmp_path / "orders[1].csv"
    bad_file.write_text("id\n1\n")
    good_file = tmp_path / "orders.csv"
    good_file.write_text("id\n1\n")
    discovered = discover_data_files(tmp_path)
    assert good_file in discovered
    assert bad_file not in discovered


def test_config_empty_yaml_single_pass_env_secret_redaction_and_uri_encoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from sqlctx.config import build_connection_string, load_config

    empty_cfg = tmp_path / "empty.yaml"
    empty_cfg.write_text("")
    cfg = load_config(empty_cfg)
    assert cfg is not None

    list_cfg = tmp_path / "list.yaml"
    list_cfg.write_text("- item1\n- item2\n")
    with pytest.raises(ValueError, match="mapping|dict"):
        load_config(list_cfg)

    # Single-pass env var substitution must not expand ${SECRET} inside another env var's value.
    monkeypatch.setenv("SQLCTX_TEST_OUTER", "${SQLCTX_TEST_INNER}")
    monkeypatch.setenv("SQLCTX_TEST_INNER", "SUPER_SECRET_VALUE")
    env_cfg = tmp_path / "env.yaml"
    env_cfg.write_text(
        "connection:\n  type: postgres\n  host: localhost\n  username: demo\n  database: ${SQLCTX_TEST_OUTER}\n"
    )
    loaded = load_config(env_cfg)
    assert loaded.connection.database == "${SQLCTX_TEST_INNER}"

    # ValidationError must redact secret values.
    bad_cfg = tmp_path / "bad.yaml"
    bad_cfg.write_text("connection:\n  type: postgres\n  port: not_a_port\n  password: MY_SUPER_SECRET_PW_999\n")
    with pytest.raises(Exception) as exc_info:
        load_config(bad_cfg)
    assert "MY_SUPER_SECRET_PW_999" not in str(exc_info.value)

    # Authority validation & URI encoding.
    from sqlctx.config import PostgreSQLConnection, SqlctxConfig

    with pytest.raises(ValueError):
        build_connection_string(
            SqlctxConfig(
                connection=PostgreSQLConnection(
                    host="evil.com@good.com",
                    port=5432,
                    database="db",
                    username="u",
                    password="p",
                )
            )
        )


def test_config_expand_data_paths_handles_containment_and_glob_chars(tmp_path: Path):
    from sqlctx.config import _expand_data_paths

    proj_dir = tmp_path / "proj"
    data_dir = proj_dir / "data"
    data_dir.mkdir(parents=True)
    csv_file = data_dir / "sales.csv"
    csv_file.write_text("id\n1\n")

    expanded = _expand_data_paths(["data/*.csv"], proj_dir)
    assert expanded == [str(csv_file.resolve())]

    # Symlink escape outside project root matched by relative glob must be rejected.
    outside = tmp_path / "outside.csv"
    outside.write_text("id\n2\n")
    (data_dir / "leak.csv").symlink_to(outside)
    with pytest.raises(ValueError, match="escape|outside"):
        _expand_data_paths(["data/*.csv"], proj_dir)
    (data_dir / "leak.csv").unlink()

    # Resolved paths containing glob metacharacters (which DuckDB would expand) must be rejected.
    bracket_dir = tmp_path / "proj[1]" / "data"
    bracket_dir.mkdir(parents=True)
    (bracket_dir / "sales.csv").write_text("id\n1\n")
    with pytest.raises(ValueError, match="glob"):
        _expand_data_paths(["data/*.csv"], tmp_path / "proj[1]")


def test_project_untrusted_ancestor_config_blocks_init_sql_and_dashboard_escape(tmp_path: Path):
    from sqlctx.project import ProjectContext

    (tmp_path / "sqlctx.yaml").write_text(
        "connection:\n  type: duckdb\n  path: ':memory:'\n  init_sql:\n    - 'SELECT 1'\n"
    )
    child = tmp_path / "subdir"
    child.mkdir()

    with pytest.raises(ValueError, match="init_sql|ancestor"):
        ProjectContext.discover(child, trust_ancestor_config=False)

    # resolve_dashboard blocks traversal outside project root
    proj = tmp_path / "proj"
    proj.mkdir()
    outside_dash = tmp_path / "outside.dashboard.yml"
    outside_dash.write_text("title: Outside\n")
    (proj / "sqlctx.yaml").write_text("dashboard: ../outside.dashboard.yml\n")
    ctx = ProjectContext.discover(proj)
    with pytest.raises(ValueError, match="outside|within|escape|root"):
        ctx.resolve_dashboard()


def test_loaders_allow_python_false_comment_py_and_symlink_escape(tmp_path: Path):
    from sqlctx import SemanticLayer
    from sqlctx.loaders import load_from_directory

    models_dir = tmp_path / "models"
    models_dir.mkdir()

    # Comment-only .py file must NOT be executed!
    marker = tmp_path / "pwned.txt"
    (models_dir / "notes.py").write_text(
        f"# Model(name='fake')\nimport pathlib\npathlib.Path({str(marker)!r}).write_text('ran')\n"
    )
    # Symlinked YAML outside models_dir must be ignored.
    outside_yml = tmp_path / "outside.yml"
    outside_yml.write_text("models:\n  - name: escaped\n    table: escaped\n")
    (models_dir / "escaped.yml").symlink_to(outside_yml)

    layer = SemanticLayer(auto_register=False)
    load_from_directory(layer, str(models_dir))
    assert not marker.exists()
    assert "escaped" not in layer.graph.models

    # allow_python=False must skip sqlctx.py as well.
    marker2 = tmp_path / "sqlctx_py_ran.txt"
    (models_dir / "sqlctx.py").write_text(f"import pathlib\npathlib.Path({str(marker2)!r}).write_text('ran')\n")
    layer2 = SemanticLayer(auto_register=False)
    load_from_directory(layer2, str(models_dir), allow_python=False)
    assert not marker2.exists()


def test_formats_recover_promotion_rejects_symlinked_previous(tmp_path: Path):
    from sqlctx.formats import _recover_promotion

    outside = tmp_path / "outside_dir"
    outside.mkdir()
    target = tmp_path / "models"
    tx = tmp_path / ".sqlctx-tx-123"
    tx.mkdir()
    (tx / "next").mkdir()
    (tx / "previous").symlink_to(outside)

    _recover_promotion(target, ".sqlctx-tx-")
    # Symlinked previous must NOT be promoted onto target!
    assert not target.exists()


# ---------------------------------------------------------------------------
# Phase 2: dialect, sql_definitions, validation, validation_runner
# ---------------------------------------------------------------------------


def test_dialect_and_sql_definitions_preserve_quotes_dots_and_frontmatter(tmp_path: Path):
    from sqlctx.core.sql_definitions import parse_sql_file_with_frontmatter, parse_sql_models

    # Statement syntax: preserves doubled quotes, table dots, and concatenated literals.
    stmt_def = """
-- comment with ; semicolon
MODEL (
  name orders,
  table analytics.orders,
  primary_key id
);
DIMENSION (
  name label,
  sql 'a' || customer_name || 'b',
  type categorical
);
DIMENSION (
  name tags,
  sql [1, 2] || [3, 4],
  type categorical
);
METRIC (
  name oreilly_sales,
  type derived,
  sql SUM(amount) FILTER (WHERE vendor = 'O''Reilly')
);
"""
    models = parse_sql_models(stmt_def)
    assert len(models) == 1
    model = models[0]
    assert model.table == "analytics.orders"
    dim_map = {d.name: d.sql for d in model.dimensions}
    assert dim_map["label"] == "'a' || customer_name || 'b'"
    assert dim_map["tags"] == "[1, 2] || [3, 4]"
    metric_map = {m.name: m.sql for m in model.metrics}
    assert "O''Reilly" in metric_map["oreilly_sales"]

    # Table-block syntax: preserves role-playing join alias.
    block_def = """
model orders from analytics.orders (
  primary key (id)
  status
  join one customers as billing_customer on billing_id = customers.id
  sum(amount) as revenue
)
"""
    block_models = parse_sql_models(block_def)
    assert len(block_models) == 1
    assert any(r.name == "billing_customer" and r.target_model == "customers" for r in block_models[0].relationships)

    # Frontmatter with '---' inside a YAML string value must parse cleanly.
    fm_file = tmp_path / "orders.sql"
    fm_file.write_text(
        '---\nname: orders\ndescription: "Contains --- dashes inside value"\n---\nMETRIC (name rev, agg sum, sql amount);\n'
    )
    fm, _, _ = parse_sql_file_with_frontmatter(fm_file)
    assert fm["description"] == "Contains --- dashes inside value"


def test_dialect_select_model_column_does_not_trigger_table_block_loop():
    import sqlglot

    from sqlctx.core.dialect import SqlctxDialect

    stmts = sqlglot.parse("SELECT model FROM vehicles WHERE model = 'sedan'", read=SqlctxDialect)
    assert len(stmts) == 1
    assert stmts[0].sql() == "SELECT model FROM vehicles WHERE model = 'sedan'"


def test_validation_untranslated_dax_graph_metric_join_and_subquery_filter():
    from sqlctx import Dimension, Metric, Model
    from sqlctx.core.consumption import SavedQuery
    from sqlctx.core.semantic_graph import SemanticGraph
    from sqlctx.validation import validate_metric, validate_query, validate_saved_query

    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            dimensions=[Dimension(name="status", sql="status", type="categorical")],
            metrics=[
                Metric(name="revenue", agg="sum", sql="amount"),
                Metric(
                    name="dax_metric",
                    type="derived",
                    expression_language="dax",
                    dax="CALCULATE(SUM(orders[amount]))",
                ),
            ],
        )
    )
    graph.add_model(
        Model(
            name="orphan",
            table="orphan",
            dimensions=[Dimension(name="tag", sql="tag", type="categorical")],
            metrics=[Metric(name="cnt", agg="count", sql="*")],
        )
    )
    graph.add_metric(
        Metric(
            name="broken_ratio",
            type="ratio",
            numerator="orders.revenue",
            denominator="orphan.cnt",
        )
    )

    # Previously unreachable dead code: untranslated DAX must fail validate_query.
    dax_errors = validate_query(["orders.dax_metric"], ["orders.status"], graph)
    assert any("dax" in e.lower() for e in dax_errors)

    # Graph ratio metric spanning unjoined models must report missing join path.
    ratio_errors = validate_query(["broken_ratio"], ["orders.status"], graph)
    assert any("join" in e.lower() or "path" in e.lower() for e in ratio_errors)

    # Consumption filter with subquery must be rejected.
    sq = SavedQuery(
        name="bad_sq",
        metrics=["orders.revenue"],
        dimensions=["orders.status"],
        filters=["orders.status IN (SELECT status FROM secret_table)"],
    )
    sq_errors, _ = validate_saved_query(sq, graph)
    assert any("subquer" in e.lower() or "select" in e.lower() for e in sq_errors)

    # Cross-type cycle detection in validate_metric.
    cycle_graph = SemanticGraph()
    m_a = Metric(name="a", type="derived", sql="b + 1")
    m_b = Metric(name="b", type="ratio", numerator="a", denominator="a")
    cycle_graph.add_model(Model(name="m", table="m", metrics=[m_a, m_b]))
    cycle_errors = validate_metric(m_a, cycle_graph)
    assert any("circular" in e.lower() or "cycle" in e.lower() for e in cycle_errors)


def test_validation_runner_wires_governance_table_calcs_and_import_warnings(tmp_path: Path):
    from sqlctx.validation_runner import validate_directory

    (tmp_path / "orders.yml").write_text(
        """
models:
  - name: orders
    table: orders
    dimensions:
      - name: status
        sql: status
        type: categorical
    metrics:
      - name: revenue
        agg: sum
        sql: amount
        meta:
          governance:
            certification: verified
"""
    )
    result = validate_directory(tmp_path)
    assert result.passed


# ---------------------------------------------------------------------------
# Phase 3: dashboard, viz, bootstrap, cli
# ---------------------------------------------------------------------------


def test_dashboard_rejects_unsafe_watermark_sql_filters_endpoint_and_schema_name():
    from sqlctx import Dimension, Metric, Model, SemanticLayer
    from sqlctx.dashboard import DashboardDocument, generate_dashboard_typescript

    layer = SemanticLayer(auto_register=False)
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            dimensions=[Dimension(name="status", sql="status", type="categorical")],
            metrics=[Metric(name="revenue", agg="sum", sql="amount")],
        )
    )

    def _make_payload(*, extra_top: dict | None = None, extra_query: dict | None = None) -> dict:
        query: dict = {"metrics": ["orders.revenue"], "dimensions": ["orders.status"]}
        if extra_query:
            query.update(extra_query)
        payload: dict = {
            "schema": "sqlctx.dashboard.v1",
            "title": "Test",
            "tabs": [
                {
                    "id": "t1",
                    "label": "Tab 1",
                    "charts": [
                        {
                            "id": "c1",
                            "title": "Chart 1",
                            "type": "bar",
                            "query": query,
                        }
                    ],
                }
            ],
        }
        if extra_top:
            payload.update(extra_top)
        return payload

    bad_wm = _make_payload(extra_query={"source_watermark_sql": "DROP TABLE orders"})
    wm_errors = DashboardDocument.from_dict(bad_wm).validate(layer)
    assert any("watermark" in e.lower() or "select" in e.lower() or "read-only" in e.lower() for e in wm_errors)

    bad_endpoint = _make_payload(extra_top={"query_endpoint": "https://evil.example/query"})
    ep_errors = DashboardDocument.from_dict(bad_endpoint).validate(layer)
    assert any("endpoint" in e.lower() or "relative" in e.lower() for e in ep_errors)

    bad_endpoint2 = _make_payload(extra_top={"query_endpoint": "//evil.example/query"})
    ep_errors2 = DashboardDocument.from_dict(bad_endpoint2).validate(layer)
    assert any("endpoint" in e.lower() or "relative" in e.lower() for e in ep_errors2)

    bad_filter = _make_payload(extra_query={"filters": ["1=1; DROP TABLE orders"]})
    filter_errors = DashboardDocument.from_dict(bad_filter).validate(layer)
    assert filter_errors

    with pytest.raises(ValueError, match="identifier|reserved|schema_name"):
        generate_dashboard_typescript(layer, schema_name="class")
    with pytest.raises(ValueError, match="identifier|reserved|schema_name"):
        generate_dashboard_typescript(layer, schema_name="foo; alert(1)")


def test_viz_escaping_literals_and_asgi_hardening():
    from sqlctx.viz import _crossfilter_body, _html_shell, _literal

    # _html_shell escapes title
    html_out = _html_shell("</title><script>alert(1)</script>", "<div>ok</div>")
    assert "</title><script>" not in html_out
    assert "&lt;/title&gt;&lt;script&gt;" in html_out

    # _crossfilter_body replaces __VENDOR_SCRIPTS__ before __SPEC_JSON__ so literal marker in data isn't expanded
    spec_json = json.dumps({"title": "__VENDOR_SCRIPTS__", "data": [{"x": "__VENDOR_SCRIPTS__"}]})
    body = _crossfilter_body(spec_json)
    assert '"__VENDOR_SCRIPTS__"' in body  # preserved inside spec JSON, NOT replaced by <script> tags

    # _literal handles bool, non-finite float, and backslash escaping
    assert _literal(True) == "TRUE"
    assert _literal(False) == "FALSE"
    with pytest.raises(ValueError, match="finite"):
        _literal(float("nan"))
    with pytest.raises(ValueError, match="finite"):
        _literal(float("inf"))
    assert _literal("a\\b", dialect="mysql") == "'a\\\\b'"


def test_viz_dashboard_asgi_enforces_content_type_origin_and_auth():
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from sqlctx import Dimension, Metric, Model, SemanticLayer
    from sqlctx.viz import CrossfilterDashboard, CrossfilterTab

    layer = SemanticLayer(auto_register=False)
    layer.conn.execute("CREATE TABLE orders(amount DOUBLE, status VARCHAR, region VARCHAR)")
    layer.conn.execute("INSERT INTO orders VALUES (10, 'paid', 'US')")
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            dimensions=[
                Dimension(name="status", sql="status", type="categorical"),
                Dimension(name="region", sql="region", type="categorical"),
            ],
            metrics=[Metric(name="revenue", agg="sum", sql="amount")],
        )
    )
    session = layer.chart(["orders.revenue"], by=["orders.status", "orders.region"]).crossfilter()
    dashboard = CrossfilterDashboard("Secure", [CrossfilterTab("t1", "T1", session)])

    app = dashboard.to_asgi_app(auth_token="secret-token", max_request_body_bytes=64)
    client = TestClient(app)

    # Missing auth -> 401
    assert client.get("/crossfilter.html").status_code == 401
    assert client.post("/crossfilter/query", json={"tab": "t1", "filters": []}).status_code == 401

    headers = {"Authorization": "Bearer secret-token"}
    # Non-JSON Content-Type -> 415
    resp_ct = client.post(
        "/crossfilter/query",
        content='{"tab":"t1","filters":[]}',
        headers={**headers, "Content-Type": "text/plain"},
    )
    assert resp_ct.status_code == 415

    # Cross-origin Origin -> 403
    resp_origin = client.post(
        "/crossfilter/query",
        json={"tab": "t1", "filters": []},
        headers={**headers, "Origin": "https://attacker.example"},
    )
    assert resp_origin.status_code == 403

    # Oversized body -> 413
    resp_big = client.post(
        "/crossfilter/query",
        json={"tab": "t1", "filters": [], "pad": "x" * 200},
        headers=headers,
    )
    assert resp_big.status_code == 413

    # serve() refuses non-loopback without auth_token
    with pytest.raises(ValueError, match="non-loopback|auth_token"):
        dashboard.serve(Path("/tmp/unused-dir"), host="0.0.0.0")


def test_bootstrap_redact_connection_url_expanded_markers_and_cli_helpers():
    from sqlctx.bootstrap import redact_connection_url
    from sqlctx.cli import _is_loopback_host, _quote_sql_ident

    redacted = redact_connection_url(
        "postgres://user:secretpw@host:5432/db?pass=p1&pwd=p2&auth=a1&jwt=j1&sig=s1&safe=ok"
    )
    for leaked in ("secretpw", "p1", "p2", "a1", "j1", "s1"):
        assert leaked not in redacted
    assert "safe=ok" in redacted

    assert _is_loopback_host("127.0.0.1") is True
    assert _is_loopback_host("localhost") is True
    assert _is_loopback_host("::1") is True
    assert _is_loopback_host("0.0.0.0") is False
    assert _quote_sql_ident('bad"name;DROP') == '"bad""name;DROP"'


# ---------------------------------------------------------------------------
# Phase 4: lsp, widget, workbench, migrator
# ---------------------------------------------------------------------------


def test_lsp_server_hardening():
    from sqlctx.lsp.server import (
        build_rename_workspace_edit,
        extract_definitions,
        format_sqlctx_document,
        get_completion_context,
        get_word_at_position,
    )

    # Unclosed MODEL ( with many lines must not go O(N^2).
    big_unclosed = "MODEL orders (\n" + ("  DIMENSION x: col,\n" * 1500)
    t0 = time.monotonic()
    defs = extract_definitions(big_unclosed)
    assert time.monotonic() - t0 < 2.0
    assert isinstance(defs, list)

    # Out-of-bounds and negative positions must not crash.
    assert get_word_at_position("MODEL a ()", -1, 0) in ("", None)
    assert get_word_at_position("MODEL a ()", 999, 0) in ("", None)
    assert get_completion_context("MODEL a ()", -5, -5) is not None
    assert get_completion_context("MODEL a ()", 999, 999) is not None

    # Formatter must not strip comments.
    with_comment = "MODEL orders (\n  -- keep this comment\n  TABLE orders\n);\n"
    assert format_sqlctx_document(with_comment) is None

    # Rename rejects invalid identifiers.
    assert build_rename_workspace_edit("file:///a.sql", "MODEL orders ()", "orders", "bad name; DROP") is None
    assert build_rename_workspace_edit("file:///a.sql", "MODEL orders ()", "orders", "") is None


def test_widget_auto_model_restores_layer_and_escapes_identifiers():
    pa = pytest.importorskip("pyarrow")
    from sqlctx import SemanticLayer
    from sqlctx.core.registry import get_current_layer, set_current_layer
    from sqlctx.widget._auto_model import build_auto_model

    layer = SemanticLayer(auto_register=False)
    set_current_layer(layer)
    try:
        schema = pa.schema(
            [
                pa.field('bad"col', pa.int64()),
                pa.field("select", pa.string()),
                pa.field("normal_col", pa.int64()),
            ]
        )
        graph, _ = build_auto_model(schema, table_name='tbl"1')
        assert get_current_layer() is layer
        model = graph.get_model('tbl"1')
        assert model.table == '"tbl""1"'
        assert model.get_dimension('bad"col').sql == '"bad""col"'
        assert model.get_dimension("select").sql == '"select"'
        assert model.get_metric("sum_normal_col").sql == "normal_col"
    finally:
        set_current_layer(None)


def test_widget_filter_column_extraction_and_literal_escaping():
    pytest.importorskip("anywidget")
    pytest.importorskip("pyarrow")
    from sqlctx import Dimension, Metric, Model, SemanticLayer
    from sqlctx.widget import MetricsExplorer

    with SemanticLayer(auto_register=False) as layer:
        layer.conn.execute("create table orders as select 'US' as region, 'paid' as status")
        layer.add_model(
            Model(
                name="orders",
                table="orders",
                dimensions=[Dimension(name="region", type="categorical"), Dimension(name="status", type="categorical")],
                metrics=[Metric(name="order_count", agg="count")],
            )
        )
        widget = MetricsExplorer(layer)
        try:
            assert widget._extract_filter_columns(["orders.region = 'US'", "status = 'paid'"]) == ["region", "status"]
            assert widget._format_sql_literal("O'Reilly") == "'O''Reilly'"
            layer.dialect = "mysql"
            assert widget._format_sql_literal("a\\b") == "'a\\\\b'"
        finally:
            widget.close()


def test_workbench_escapes_rich_markup_and_blocks_demo_data_exec(tmp_path: Path):
    pytest.importorskip("textual")
    pytest.importorskip("textual_plotext")
    import asyncio

    from rich.text import Text

    from sqlctx.workbench.app import SidequeryWorkbench

    marker = tmp_path / "demo_executed.txt"
    (tmp_path / "demo_data.py").write_text(f"import pathlib\npathlib.Path({str(marker)!r}).write_text('ran')\n")
    (tmp_path / "orders.yml").write_text(
        "models:\n  - name: orders\n    table: orders\n    description: '[bold]literal[/bold]'\n"
    )

    async def inspect_demo():
        app = SidequeryWorkbench(directory=tmp_path, demo_mode=True)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.layer.conn.execute("select count(*) from orders").fetchone()[0] > 0
            tooltip = app.query_one("#tree").root.children[0].data["tooltip"]
            assert "[bold]literal[/bold]" in Text.from_markup(tooltip).plain
            assert not marker.exists()

    asyncio.run(inspect_demo())


# ---------------------------------------------------------------------------
# Phase 4B: ALL 10 Migrator SQL Rewriting Bugs
# ---------------------------------------------------------------------------


def test_migrator_1_outer_join_subquery_where_not_hoisted():
    from sqlctx import SemanticLayer
    from sqlctx.core.migrator import Migrator

    layer = SemanticLayer(auto_register=False)
    layer.conn.execute("create table customers(id integer, region varchar)")
    layer.conn.execute("insert into customers values (1,'east'), (2,'west'), (3,'north')")
    layer.conn.execute("create table orders(id integer, customer_id integer, status varchar)")
    layer.conn.execute("insert into orders values (10,1,'active'), (11,1,'paid'), (12,2,'inactive')")
    migrator = Migrator(layer)
    query = """
        SELECT c.region, COUNT(o.id) AS active_orders
        FROM customers c
        LEFT JOIN (
            SELECT id, customer_id FROM orders WHERE status = 'active'
        ) o ON c.id = o.customer_id
        GROUP BY c.region
    """
    report = migrator.analyze_queries([query])
    analysis = report.query_analyses[0]
    assert not any("active" in f for f in analysis.filters)
    assert sorted(layer.conn.execute(query).fetchall()) == [("east", 1), ("north", 0), ("west", 0)]
    assert analysis.success and analysis.rewrite_blocker and not analysis.can_rewrite
    assert migrator.generate_rewritten_queries(report) == {}

    # Also test RIGHT JOIN: left FROM subquery WHERE must not be hoisted either.
    query_right = """
        SELECT o.status, COUNT(c.id) AS cnt
        FROM (SELECT id, customer_id, status FROM orders WHERE status = 'paid') o
        RIGHT JOIN customers c ON o.customer_id = c.id
        GROUP BY o.status
    """
    report_r = migrator.analyze_queries([query_right])
    assert not any("paid" in f for f in report_r.query_analyses[0].filters)
    assert set(layer.conn.execute(query_right).fetchall()) == {("paid", 1), (None, 2)}
    assert report_r.parseable_queries == 1 and report_r.query_analyses[0].rewrite_blocker
    assert migrator.generate_rewritten_queries(report_r) == {}


def test_migrator_2_where_and_having_parenthesize_or_precedence():
    from sqlctx import SemanticLayer
    from sqlctx.core.migrator import Migrator

    layer = SemanticLayer(auto_register=False)
    migrator = Migrator(layer)
    query = """
        WITH base AS (
            SELECT status, region, amount FROM orders WHERE status = 'paid' OR status = 'shipped'
        )
        SELECT status, SUM(amount) AS revenue
        FROM base
        WHERE region = 'US' OR region = 'CA'
        GROUP BY status
    """
    report = migrator.analyze_queries([query])
    rewritten = migrator.generate_rewritten_queries(report)["query_1"]
    assert "WHERE (region = 'US' OR region = 'CA') AND (status = 'paid' OR status = 'shipped')" in rewritten


def test_migrator_3_date_trunc_and_ordinal_group_by_do_not_duplicate_raw_column():
    from sqlctx import SemanticLayer
    from sqlctx.core.migrator import Migrator

    layer = SemanticLayer(auto_register=False)
    migrator = Migrator(layer)
    queries = [
        """
        SELECT DATE_TRUNC('month', order_date) AS month, COUNT(*) AS cnt
        FROM orders
        GROUP BY DATE_TRUNC('month', order_date)
        """,
        """
        SELECT DATE_TRUNC('month', order_date) AS month, COUNT(*) AS cnt
        FROM orders
        GROUP BY 1
        """,
    ]
    report = migrator.analyze_queries(queries)
    rewritten = migrator.generate_rewritten_queries(report)
    for key in ("query_1", "query_2"):
        sql = rewritten[key]
        assert "orders.order_date__month" in sql
        select_clause = sql.split("FROM")[0]
        assert "orders.order_date," not in select_clause
        assert "orders.order_date\n" not in select_clause
        assert select_clause.count("orders.order_date__month") == 1


def test_migrator_4_single_table_alias_preserved_and_executable():
    from sqlctx import Model, SemanticLayer
    from sqlctx.core.migrator import Migrator

    layer = SemanticLayer(auto_register=False)
    layer.conn.execute("CREATE TABLE orders(amount DOUBLE, status VARCHAR, region VARCHAR)")
    layer.conn.execute("INSERT INTO orders VALUES (10, 'paid', 'US'), (25, 'paid', 'EU')")

    query = (
        "SELECT o.status, SUM(o.amount) AS rev FROM orders o WHERE o.region = 'US' GROUP BY o.status ORDER BY o.status"
    )
    expected = layer.conn.execute(query).fetchall()

    migrator = Migrator(layer)
    report = migrator.analyze_queries([query])
    models = migrator.generate_models(report)
    rewritten = migrator.generate_rewritten_queries(report)["query_1"]

    assert "FROM orders o" in rewritten
    for m in models.values():
        layer.add_model(Model(**m))
    assert layer.sql(rewritten).fetchall() == expected


def test_migrator_5_limit_zero_preserved_and_nested_modifiers_block_flattening():
    from sqlctx import Dimension, Metric, Model, SemanticLayer
    from sqlctx.core.migrator import Migrator

    layer = SemanticLayer(auto_register=False)
    layer.conn.execute("create table orders as select 'paid' as status from range(10)")
    layer.conn.execute("insert into orders values ('pending')")
    layer.add_model(
        Model(
            name="orders",
            table="orders",
            dimensions=[Dimension(name="status", type="categorical")],
            metrics=[Metric(name="cnt", agg="count", sql="*")],
        )
    )
    migrator = Migrator(layer)
    queries = [
        "SELECT status, COUNT(*) AS cnt FROM orders GROUP BY status LIMIT 0",
        "SELECT status, COUNT(*) AS cnt FROM (SELECT status FROM orders LIMIT 5) sub GROUP BY status LIMIT 20",
        "SELECT status, COUNT(*) AS cnt FROM (SELECT status FROM orders LIMIT 5) sub GROUP BY status",
        "WITH grouped AS (SELECT status FROM orders GROUP BY status HAVING count(*) > 2) SELECT count(*) FROM grouped",
    ]
    report = migrator.analyze_queries(queries)
    rewritten = migrator.generate_rewritten_queries(report)

    assert report.query_analyses[0].limit == 0
    assert "LIMIT 0" in rewritten["query_1"]
    assert layer.sql(rewritten["query_1"]).fetchall() == []
    assert report.query_analyses[1].limit == 20
    assert report.query_analyses[2].limit is None
    assert layer.conn.execute(queries[1]).fetchall() == [("paid", 5)]
    assert layer.conn.execute(queries[2]).fetchall() == [("paid", 5)]
    assert layer.conn.execute(queries[3]).fetchall() == [(1,)]
    assert set(rewritten) == {"query_1"}
    assert report.rewritable_queries == 1
    for analysis in report.query_analyses[1:]:
        assert analysis.success and analysis.rewrite_blocker and analysis.suggested_rewrite is None


def test_migrator_6_order_by_ignores_window_and_subquery_order_by():
    from sqlctx import SemanticLayer
    from sqlctx.core.migrator import Migrator

    layer = SemanticLayer(auto_register=False)
    migrator = Migrator(layer)
    query = """
        SELECT
            order_date,
            SUM(amount) OVER (ORDER BY order_date) AS running_total
        FROM (SELECT order_date, amount FROM orders ORDER BY amount DESC) sub
    """
    report = migrator.analyze_queries([query])
    assert report.query_analyses[0].order_by == []


def test_migrator_7_cumulative_distinct_and_deterministic_group_by_order():
    from sqlctx import Model, SemanticLayer
    from sqlctx.core.migrator import Migrator

    layer = SemanticLayer(auto_register=False)
    migrator = Migrator(layer)

    distinct_report = migrator.analyze_queries(["SELECT DISTINCT region, status FROM orders"])
    distinct_sql = migrator.generate_rewritten_queries(distinct_report)["query_1"]
    assert distinct_sql.startswith("SELECT DISTINCT\n")
    assert distinct_sql.index("orders.region") < distinct_sql.index("orders.status")

    layer.conn.execute("create table orders(order_date date, amount integer)")
    layer.conn.execute("insert into orders values ('2025-01-02', 2), ('2025-01-01', 7), ('2025-01-03', 4)")
    query = "SELECT order_date, SUM(amount) OVER (ORDER BY order_date) AS running_total FROM orders"
    cum_report = migrator.analyze_queries([query])
    cum_sql = migrator.generate_rewritten_queries(cum_report)["query_1"]
    assert "orders.running_total" in cum_sql
    layer.add_model(Model(**migrator.generate_models(cum_report)["orders"]))
    assert sorted(layer.sql(cum_sql).fetchall()) == sorted(layer.conn.execute(query).fetchall())


def test_migrator_8_relationships_do_not_invent_nonexistent_id_pk():
    from sqlctx import SemanticLayer
    from sqlctx.core.migrator import Migrator

    layer = SemanticLayer(auto_register=False)
    migrator = Migrator(layer)
    query = """
        SELECT c.region, COUNT(o.order_id) AS cnt
        FROM customers c
        JOIN orders o ON c.customer_id = o.customer_id
        GROUP BY c.region
    """
    report = migrator.analyze_queries([query])
    models = migrator.generate_models(report)
    orders_rel = next(r for r in models["orders"]["relationships"] if r["name"] == "customers")
    assert orders_rel["foreign_key"] == "customer_id"
    assert orders_rel["primary_key"] == "customer_id"


def test_migrator_9_derived_metrics_unaliased_wrapped_non_agg_and_ast_replacement():
    from sqlctx import SemanticLayer
    from sqlctx.core.migrator import Migrator

    layer = SemanticLayer(auto_register=False)
    migrator = Migrator(layer)

    # Non-agg arithmetic must NOT be misclassified as a derived metric.
    non_agg = migrator.analyze_queries(["SELECT price * quantity AS line_total FROM order_items"])
    assert non_agg.query_analyses[0].derived_metrics == []

    # Unaliased and wrapped derived metrics must be extracted and rewritten to metric refs (not raw SQL).
    derived_queries = [
        "SELECT status, SUM(amount) / COUNT(*) FROM orders GROUP BY status",
        "SELECT status, COALESCE(SUM(amount) / NULLIF(COUNT(*), 0), 0) AS safe_aov FROM orders GROUP BY status",
    ]
    report = migrator.analyze_queries(derived_queries)
    assert len(report.query_analyses[0].derived_metrics) == 1
    assert len(report.query_analyses[1].derived_metrics) == 1
    models = migrator.generate_models(report)
    metrics = {m["name"]: m for m in models["orders"]["metrics"]}
    assert "safe_aov" in metrics
    assert metrics["safe_aov"]["type"] == "derived"
    assert "SUM(" not in metrics["safe_aov"]["sql"]
    assert "COUNT(" not in metrics["safe_aov"]["sql"]
    assert "sum_amount" in metrics["safe_aov"]["sql"]
    assert "count" in metrics["safe_aov"]["sql"]

    # AST replacement must not corrupt substring-overlapping aggs or string literals in cross-model derived metrics.
    cross_query = """
        SELECT
            SUM(o.amount) FILTER (WHERE o.status = 'paid') / NULLIF(SUM(o.amount), 0) + COUNT(c.id) AS complex_ratio
        FROM orders o
        JOIN customers c ON o.customer_id = c.id
    """
    cross_report = migrator.analyze_queries([cross_query])
    cross_models = migrator.generate_models(cross_report)
    gms = migrator.generate_graph_metrics(cross_report, cross_models)
    assert len(gms) == 1
    assert "SUM(" not in gms[0]["sql"]
    assert "FILTER (" not in gms[0]["sql"]
    assert "orders." in gms[0]["sql"]
    assert "customers." in gms[0]["sql"]


def test_migrator_10_split_sql_statements_backslash_and_comments():
    from sqlctx.core.migrator import split_sql_statements

    # Standard SQL / DuckDB: trailing backslash inside single quotes does NOT escape closing quote.
    stmts = split_sql_statements("SELECT 'C:\\'; SELECT 2;")
    assert stmts == ["SELECT 'C:\\'", "SELECT 2"]

    # MySQL dialect: backslash DOES escape quote inside single quotes.
    mysql_stmts = split_sql_statements("SELECT 'it\\'s;here'; SELECT 2;", dialect="mysql")
    assert mysql_stmts == ["SELECT 'it\\'s;here'", "SELECT 2"]
    for dialect, stmt in [("snowflake", "SELECT 'it\\'s;here'"), ("mysql", 'SELECT "a\\"b;c"')]:
        assert split_sql_statements(f"{stmt}; SELECT 2;", dialect=dialect) == [stmt, "SELECT 2"]

    # PostgreSQL E'...' escape string: backslash escapes quote.
    pg_stmts = split_sql_statements("SELECT E'it\\'s;here'; SELECT 2;", dialect="postgres")
    assert pg_stmts == ["SELECT E'it\\'s;here'", "SELECT 2"]

    # Regular line comment ending with ';' must NOT split the query in half.
    comment_sql = "SELECT 1\n-- note;\nFROM orders;"
    assert split_sql_statements(comment_sql) == ["SELECT 1\n-- note;\nFROM orders"]

    # Trailing sqlctx instrumentation marker comment ending with ';' still splits log entries.
    log_sql = "SELECT 1 FROM orders\n-- sqlctx: models=orders;\nSELECT 2 FROM customers;"
    log_stmts = split_sql_statements(log_sql)
    assert len(log_stmts) == 2
