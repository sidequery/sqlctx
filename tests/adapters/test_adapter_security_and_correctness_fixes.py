"""Regression tests for adapter security hardening and correctness fixes."""

from __future__ import annotations

import math

import pytest
import yaml

from sqlctx.adapters.atscale_sml import AtScaleSMLAdapter, _parse_named_quantile
from sqlctx.adapters.base import BaseAdapter
from sqlctx.adapters.bsl import BSLAdapter
from sqlctx.adapters.bsl_expr import bsl_filter_to_sql, parse_bsl_expr
from sqlctx.adapters.cube import CubeAdapter, _escape_jinja_literal, _sql_literal
from sqlctx.adapters.gooddata import GoodDataAdapter
from sqlctx.adapters.graphene import GrapheneAdapter, _remove_gsql_comments
from sqlctx.adapters.hex import HexAdapter
from sqlctx.adapters.metricflow import MetricFlowAdapter
from sqlctx.adapters.official import (
    LightdashAdapter,
    OfficialConverterError,
    SigmaAdapter,
    _is_ossie_03,
    _no_templates,
    _sigma_sql_tree,
)
from sqlctx.adapters.omni import OmniAdapter
from sqlctx.adapters.osi import LegacyOSIAdapter
from sqlctx.adapters.rill import RillAdapter
from sqlctx.adapters.snowflake import SnowflakeAdapter
from sqlctx.adapters.sqlctx import SqlctxAdapter, _split_sql_frontmatter, substitute_env_vars
from sqlctx.adapters.superset import SupersetAdapter
from sqlctx.adapters.thoughtspot import ThoughtSpotAdapter
from sqlctx.adapters.yardstick import YardstickAdapter, _strip_measure_tokens
from sqlctx.core.dimension import Dimension
from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.relationship import Relationship
from sqlctx.core.security import SecurityPolicy
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import capture_import_report


def _secured_graph() -> SemanticGraph:
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="public.orders",
            primary_key="id",
            dimensions=[Dimension(name="id", type="categorical", sql="id")],
            metrics=[Metric(name="revenue", agg="sum", sql="amount")],
            security=SecurityPolicy(row_filters=["tenant_id = 'acme'"]),
        )
    )
    return graph


# ---------------------------------------------------------------------------
# sqlctx.py: env var substitution & .sql frontmatter
# ---------------------------------------------------------------------------


def test_substitute_env_vars_single_pass_and_empty_default(monkeypatch):
    monkeypatch.setenv("OUTER_VAL", "${INNER_VAL}")
    monkeypatch.setenv("INNER_VAL", "INJECTED")
    monkeypatch.setenv("EMPTY_VAR", "")

    assert substitute_env_vars("${OUTER_VAL}") == "${INNER_VAL}"
    assert substitute_env_vars("${EMPTY_VAR:-fallback}") == "fallback"
    assert substitute_env_vars("$BODY$") == "$BODY$"


def test_sqlctx_yaml_env_expansion_post_parse_prevents_yaml_injection_and_blocks_secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("MY_DESC", "safe\nsecurity: null")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "super-secret-value")

    yaml_file = tmp_path / "orders.yaml"
    yaml_file.write_text(
        """
models:
  - name: orders
    table: public.orders
    description: "${MY_DESC}"
    primary_key: id
    dimensions:
      - name: id
        type: categorical
        sql: id
    metrics:
      - name: rev
        agg: sum
        sql: amount
    security:
      row_filters:
        - "tenant = '${MY_DESC}'"
"""
    )
    graph = SqlctxAdapter().parse(yaml_file)
    model = graph.models["orders"]
    assert model.description == "safe\nsecurity: null"
    # security subtree is NOT expanded with env vars
    assert model.security is not None
    assert model.security.row_filters == ["tenant = '${MY_DESC}'"]

    # Secret env var names are NOT expanded in model fields by default
    secret_yaml = tmp_path / "secret.yaml"
    secret_yaml.write_text(
        """
models:
  - name: secret_orders
    table: public.orders
    description: "${AWS_SECRET_ACCESS_KEY}"
    primary_key: id
"""
    )
    secret_graph = SqlctxAdapter().parse(secret_yaml)
    assert secret_graph.models["secret_orders"].description == "${AWS_SECRET_ACCESS_KEY}"


def test_sqlctx_sql_frontmatter_line_anchored_and_parameters(tmp_path):
    # Inline --- comment should NOT be misclassified as YAML frontmatter
    header, body = _split_sql_frontmatter("--- just a SQL comment\nSELECT 1 AS id, 10 AS amount\n")
    assert header is None
    assert "SELECT 1 AS id" in body

    # Non-dict frontmatter rejected
    bad_fm = tmp_path / "bad.sql"
    bad_fm.write_text("---\n- not_a_dict\n---\nSELECT 1\n")
    with pytest.raises(ValueError, match="mapping"):
        SqlctxAdapter().parse(bad_fm)

    # Root-level models & parameters in .sql frontmatter
    fm_sql = tmp_path / "fm.sql"
    fm_sql.write_text(
        """---
parameters:
  - name: min_amt
    type: number
    default_value: 10
models:
  - name: orders
    table: public.orders
    primary_key: id
    metrics:
      - name: revenue
        agg: sum
        sql: amount
---
"""
    )
    graph = SqlctxAdapter().parse(fm_sql)
    assert "orders" in graph.models
    assert "min_amt" in graph.parameters


# ---------------------------------------------------------------------------
# official.py: symlinks, Sigma 0.3, Lightdash templates, timeout, env
# ---------------------------------------------------------------------------


def test_official_hardening(tmp_path):
    with pytest.raises(OfficialConverterError):
        _no_templates("Hello {{ user }}", "field")
    with pytest.raises(OfficialConverterError):
        _no_templates("Hello {% IF x %}", "field")
    assert _is_ossie_03({"version": "0.3.0.dev0"}) is True
    assert _is_ossie_03({"version": "0.3.1"}) is True
    assert _is_ossie_03({"version": "0.2.0.dev0"}) is False

    # ILIKE with unescaped wildcard % in operand must be rejected just like LIKE
    with pytest.raises(OfficialConverterError, match="LIKE"):
        _sigma_sql_tree("name ILIKE '%' || 'a%b' || '%'", "field")
    # Safe Sigma substring ILIKE '%' || 'foo' || '%' passes
    assert _sigma_sql_tree("name ILIKE '%' || 'foo' || '%'", "field") is not None

    # Sigma 0.3 dataset.metrics & portable expression.sql
    doc = {
        "version": "0.3.0.dev0",
        "name": "m",
        "datasets": [
            {
                "name": "orders",
                "source": "public.orders",
                "fields": [{"name": "Amount", "expression": {"sql": "amount"}}],
                "metrics": [{"name": "rev", "expression": {"sql": 'SUM("Amount")'}}],
            }
        ],
        "metrics": [{"name": "top_rev", "expression": {"sql": 'SUM("orders"."Amount")'}}],
    }
    SigmaAdapter._bind_sigma_metric_references(doc)
    assert '"AMOUNT"' in doc["datasets"][0]["metrics"][0]["expression"]["sql"]
    assert '"ORDERS"."AMOUNT"' in doc["metrics"][0]["expression"]["sql"]

    with pytest.raises(ValueError, match="finite positive"):
        LightdashAdapter(timeout=float("nan"))
    with pytest.raises(ValueError, match="finite positive"):
        SigmaAdapter(timeout=-1.0)
    with pytest.raises(ValueError, match="Unsupported expression_dialect"):
        SigmaAdapter(expression_dialect="evil;rm -rf /")

    # Symlink rejection in Lightdash source files
    target = tmp_path / "outside.yml"
    target.write_text("version: 2\nmodels: []\n")
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "evil.yml").symlink_to(target)
    with pytest.raises(OfficialConverterError, match="(?i)symlink"):
        LightdashAdapter().parse(proj)


# ---------------------------------------------------------------------------
# Cube, Rill, Omni, GoodData, ThoughtSpot, AtScale, Hex, Snowflake, etc.
# ---------------------------------------------------------------------------


def test_cube_fail_closed_and_escaping(tmp_path):
    cube_file = tmp_path / "orders.yml"
    cube_file.write_text(
        """
cubes:
  - name: orders
    sqlTable: public.orders
    dimensions:
      - name: id
        sql: id
        type: number
        primaryKey: true
    measures:
      - name: distinct_users
        sql: user_id
        type: countDistinct
      - name: amount_sd
        sql: amount
        type: stddev
    segments:
      - name: high_val
        sql: "{CUBE}.amount > 100"
    access_policy:
      - role: analyst
        member_level:
          includes: [id]
"""
    )
    with capture_import_report() as report:
        graph = CubeAdapter().parse(cube_file)
    model = graph.models["orders"]
    assert model.security is not None
    assert model.security.access is False
    assert model.primary_key == "id"
    assert model.get_metric("distinct_users").agg == "count_distinct"
    assert model.get_metric("amount_sd").agg == "stddev"
    assert (model.metadata or {}).get("cube", {}).get("physical_segments") is True
    assert any(entry.feature == "access_policy" and entry.status == "rejected" for entry in report.features)

    # _sql_literal returns None for None/NaN/Inf so callers fail closed instead of stringifying
    assert _sql_literal(None) is None
    assert _sql_literal(float("nan")) is None
    assert _sql_literal(math.inf) is None
    assert "{% raw %}" in _escape_jinja_literal("{{ dangerous }}")


def test_rill_adapter_security_and_user_refs(tmp_path):
    assert isinstance(RillAdapter(), BaseAdapter)
    assert RillAdapter._translate_user_refs("tbl.user.id = 1") == "tbl.user.id = 1"
    assert RillAdapter._translate_user_refs("region = '{{ .user.region }}'") == "region = '{{ user.region }}'"

    # List YAML does not crash
    list_yaml = tmp_path / "list.yaml"
    list_yaml.write_text("- item1\n- item2\n")
    assert isinstance(RillAdapter().parse(list_yaml), SemanticGraph)

    # Unsupported security.rules fails closed
    secured = tmp_path / "metrics.yaml"
    secured.write_text(
        """
type: metrics_view
model: orders
dimensions:
  - column: id
measures:
  - name: rev
    expression: SUM(amount)
security:
  rules:
    - type: field_access
      action: deny
      fields: [rev]
"""
    )
    graph = RillAdapter().parse(secured)
    assert graph.models["metrics"].security is not None
    assert graph.models["metrics"].security.access is False


def test_omni_fail_closed_and_hidden(tmp_path):
    view_file = tmp_path / "orders.view"
    view_file.write_text(
        """
schema: public
table_name: orders
always_where_sql: status = 'active'
access_filters:
  - field: tenant_id
    user_attribute: tenant
dimensions:
  id:
    sql: id
    primary_key: true
  secret_col:
    sql: secret_col
    hidden: true
measures:
  revenue:
    aggregate_type: sum
    sql: amount
"""
    )
    graph = OmniAdapter().parse(view_file)
    model = graph.models["orders"]
    assert model.security is not None
    assert model.security.access is False
    assert model.invariant_filters == ["status = 'active'"]
    assert model.get_dimension("secret_col").public is False


def test_gooddata_wdf_fails_closed(tmp_path):
    ldm_file = tmp_path / "ldm.json"
    ldm_file.write_text(
        """
{
  "ldm": {
    "datasets": [
      {
        "id": "orders",
        "title": "Orders",
        "dataSourceTableId": {"id": "orders", "type": "dataSource"},
        "grain": [{"id": "order_id", "type": "attribute"}],
        "attributes": [{"id": "order_id", "title": "Order ID", "sourceColumn": "order_id"}],
        "facts": [{"id": "amount", "title": "Amount", "sourceColumn": "amount"}],
        "workspaceDataFilterColumns": [{"name": "tenant_id", "dataType": "STRING"}]
      }
    ]
  }
}
"""
    )
    graph = GoodDataAdapter().parse(ldm_file)
    model = graph.models["orders"]
    assert model.security is not None
    assert model.security.access is False


def test_thoughtspot_security_and_worksheet_formulas(tmp_path):
    # column_security_rules rejected
    col_sec = tmp_path / "sec.table.tml"
    col_sec.write_text(
        """
table:
  name: orders
  db_table: orders
  columns:
    - name: id
      db_column_name: id
      properties:
        column_type: ATTRIBUTE
  column_security_rules:
    - name: hide_ssn
"""
    )
    with pytest.raises(ValueError, match="column_security_rules"):
        ThoughtSpotAdapter().parse(col_sec)

    # Mandatory worksheet filter rejected
    ws_filter = tmp_path / "filtered.worksheet.tml"
    ws_filter.write_text(
        """
worksheet:
  name: filtered_ws
  tables:
    - name: orders
  filters:
    - column: [orders::region]
      oper: in
      values: [US]
  worksheet_columns:
    - name: region
      column_id: orders::region
"""
    )
    with pytest.raises(ValueError, match="filters"):
        ThoughtSpotAdapter().parse(ws_filter)


def test_snowflake_non_additive_private_access_and_segments(tmp_path):
    sf_file = tmp_path / "model.yaml"
    sf_file.write_text(
        """
name: finance
tables:
  - name: balances
    base_table:
      database: DB
      schema: PUBLIC
      table: BALANCES
    primary_key:
      columns: [id]
    dimensions:
      - name: id
        expr: id
        access_modifier: PRIVATE_ACCESS
      - name: account_id
        expr: account_id
    time_dimensions:
      - name: as_of_date
        expr: as_of_date
    facts:
      - name: balance_amt
        expr: amount
    metrics:
      - name: ending_balance
        expr: SUM(balance_amt)
        non_additive_dimensions:
          - name: as_of_date
            window_choice: MIN
            window_groupings: [account_id]
    filters:
      - name: active_accounts
        expr: account_id IS NOT NULL
"""
    )
    graph = SnowflakeAdapter().parse(sf_file)
    model = graph.models["balances"]
    assert model.get_dimension("id").public is False
    metric = model.get_metric("ending_balance")
    assert metric.non_additive_dimension == "as_of_date"
    assert metric.non_additive_window == "min"
    assert metric.non_additive_window_groupings == ["account_id"]


def test_hex_semi_additive_min_groupings_and_private_visibility(tmp_path):
    hex_file = tmp_path / "balances.yml"
    hex_file.write_text(
        """
id: balances
base_sql_table: public.balances
visibility: private
dimensions:
  - id: id
    type: number
    unique: true
  - id: account_id
    type: number
  - id: as_of_date
    type: timestamp_tz
measures:
  - id: opening_balance
    expr_sql: amount
    agg_type: sum
    semi_additive:
      over:
        - dimension: as_of_date
          pick: min
      groupings: [account_id]
"""
    )
    graph = HexAdapter().parse(hex_file)
    model = graph.models["balances"]
    assert model.security is not None
    assert model.security.access is False
    assert model.get_dimension("id").public is False
    metric = model.get_metric("opening_balance")
    assert metric.non_additive_dimension == "as_of_date"
    assert metric.non_additive_window == "min"
    assert metric.non_additive_window_groupings == ["account_id"]

    out_dir = tmp_path / "hex_out"
    HexAdapter().export(graph, out_dir)
    exported = yaml.safe_load((out_dir / "balances.yml").read_text())
    sa = exported["measures"][0]["semi_additive"]
    assert sa["over"][0]["pick"] == "min"
    assert sa["groupings"] == ["account_id"]


def test_graphene_correctness(tmp_path):
    # Single-quote only escaping in _remove_gsql_comments
    assert "'foo\\'" in _remove_gsql_comments("SELECT 'foo\\' -- comment\n")

    gsql = tmp_path / "orders.gsql"
    gsql.write_text(
        """
table orders (
  price FLOAT64
  tax FLOAT64
  gross: price + tax
  double_gross: gross * 2
  running_total: sum(price) over (order by price)
  total_price: sum(price)
)
"""
    )
    graph = GrapheneAdapter().parse(gsql)
    model = graph.models["orders"]
    assert "(price + tax) * 2" in model.get_dimension("double_gross").sql
    assert model.get_dimension("running_total") is not None


def test_atscale_sml_quantiles_relationships_and_hierarchies(tmp_path):
    assert _parse_named_quantile("p0") is None
    assert _parse_named_quantile("p100") is None
    assert _parse_named_quantile("p999") is None
    assert _parse_named_quantile("p95") == 0.95

    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="public.orders",
            primary_key="id",
            dimensions=[
                Dimension(name="id", type="categorical", sql="id"),
                Dimension(name="region", type="categorical", sql="region"),
            ],
            metrics=[Metric(name="sd_amount", agg="stddev", sql="amount")],
            relationships=[
                Relationship(
                    name="customers",
                    type="many_to_one",
                    foreign_key=["tenant_id", "cust_id"],
                    primary_key=["tenant_id", "id"],
                )
            ],
        )
    )
    graph.add_model(
        Model(
            name="customers",
            table="public.customers",
            primary_key="id",
            dimensions=[Dimension(name="id", type="categorical", sql="id")],
        )
    )
    out = tmp_path / "sml_out"
    AtScaleSMLAdapter().export(graph, out)

    # Flat dimensions must NOT export fake hierarchies
    dim_doc = yaml.safe_load((out / "dimensions" / "orders.yml").read_text())
    assert "hierarchies" not in dim_doc

    # stddev exports as stddev_samp (not coerced to sum)
    metric_doc = yaml.safe_load((out / "metrics" / "sd_amount.yml").read_text())
    assert metric_doc["calculation_method"] == "stddev_samp"

    # Composite FK is flat list, not nested [[...]]
    model_doc = yaml.safe_load((out / "models" / "orders.yml").read_text())
    assert model_doc["relationships"][0]["from"]["join_columns"] == ["tenant_id", "cust_id"]


def test_superset_sqlglot_metrics_types_and_main_dttm(tmp_path):
    # Non-dict YAML does not crash
    list_yaml = tmp_path / "list.yaml"
    list_yaml.write_text("- a\n- b\n")
    assert isinstance(SupersetAdapter().parse(list_yaml), SemanticGraph)

    ds_file = tmp_path / "dataset.yaml"
    ds_file.write_text(
        """
table_name: orders
main_dttm_col: created_at
columns:
  - column_name: created_at
    type: TIMESTAMP
    is_dttm: true
  - column_name: amount
    type: decimal(10, 2)
  - column_name: loc
    type: POINT
metrics:
  - metric_name: ratio_expr
    metric_type: sum
    expression: SUM(a) / COUNT(b)
  - metric_name: plus_one
    metric_type: sum
    expression: SUM(a) + 1
  - metric_name: multiline_sum
    metric_type: sum
    expression: |
      SUM(a +
          b)
"""
    )
    graph = SupersetAdapter().parse(ds_file)
    model = graph.models["orders"]
    assert model.default_time_dimension == "created_at"
    assert model.get_dimension("amount").type == "numeric"
    assert model.get_dimension("loc").type == "categorical"
    assert model.get_metric("ratio_expr").agg is None
    assert "SUM(a)" in model.get_metric("ratio_expr").sql and "COUNT(b)" in model.get_metric("ratio_expr").sql
    assert model.get_metric("plus_one").agg is None
    assert model.get_metric("multiline_sum").agg == "sum"
    assert model.get_metric("multiline_sum").sql == "a + b"


def test_bsl_filters_compound_measures_and_export_validation(tmp_path):
    assert bsl_filter_to_sql("_.temp.between(-10, 10)") == "temp BETWEEN -10 AND 10"
    assert bsl_filter_to_sql("_.name.like('%foo%')") == "name LIKE '%foo%'"
    assert bsl_filter_to_sql("_.name.ilike('%foo%')") == "name ILIKE '%foo%'"
    assert bsl_filter_to_sql("_.active == True") == "active = TRUE"
    assert bsl_filter_to_sql("_.status.isin([])") == "1 = 0"

    parsed = parse_bsl_expr("_.a.sum() / _.b.sum()")
    assert parsed.column == "SUM(a) / SUM(b)"
    assert parsed.is_complete_sql is True

    # List YAML does not crash
    list_yaml = tmp_path / "list.yml"
    list_yaml.write_text("- foo\n- bar\n")
    assert isinstance(BSLAdapter().parse(list_yaml), SemanticGraph)

    # Stale bsl_expr is not replayed on export
    src = tmp_path / "orders.yml"
    src.write_text("orders:\n  table: orders\n  measures:\n    rev: _.amount.sum()\n")
    graph = BSLAdapter().parse(src)
    graph.models["orders"].metrics[0].sql = "net_amount"
    out = tmp_path / "exported.yml"
    BSLAdapter().export(graph, out)
    exported = yaml.safe_load(out.read_text())
    assert exported["orders"]["measures"]["rev"] == "_.net_amount.sum()"

    # SQL-only model without table is rejected on export
    sql_only = SemanticGraph()
    sql_only.add_model(Model(name="m", sql="SELECT 1 AS id", primary_key="id"))
    with pytest.raises(ValueError, match="table"):
        BSLAdapter().export(sql_only, tmp_path / "sql_only.yml")


def test_yardstick_measure_shadowing_at_qualifiers_and_distinct_on(tmp_path):
    # Physical column sharing a measure's name must not be treated as a sibling measure ref
    sql_file = tmp_path / "v.sql"
    sql_file.write_text(
        """
CREATE VIEW sales_view AS
SELECT
  region,
  SUM(revenue) AS MEASURE revenue,
  AVG(revenue) AS MEASURE avg_revenue
FROM sales;
"""
    )
    graph = YardstickAdapter().parse(sql_file)
    model = graph.models["sales_view"]
    avg_rev = model.get_metric("avg_revenue")
    assert avg_rev.agg == "avg"
    assert avg_rev.sql == "revenue"

    # AT (ALL a.region) on joined view rewrites table qualifiers
    join_file = tmp_path / "j.sql"
    join_file.write_text(
        """
CREATE VIEW joined_view AS
SELECT
  a.region,
  SUM(a.amount) AT (ALL a.region) AS MEASURE total_all_region
FROM a
JOIN b ON a.id = b.id;
"""
    )
    jgraph = YardstickAdapter().parse(join_file)
    jmetric = jgraph.models["joined_view"].get_metric("total_all_region")
    assert "a.region" not in (jmetric.sql or "")
    assert "a.amount" not in (jmetric.sql or "")

    # DISTINCT ON (...) handled cleanly in _strip_measure_tokens
    _, measures = _strip_measure_tokens(
        "SELECT DISTINCT ON (region) SUM(amount) AT (ALL region) AS MEASURE total FROM sales"
    )
    formula = next(iter(measures.values()))[1]
    assert formula.startswith("SUM(amount)")
    assert not formula.upper().startswith("ON")


def test_metricflow_cumulative_filter_binding_and_unbound_simple(tmp_path):
    mf_file = tmp_path / "mf.yaml"
    mf_file.write_text(
        """
semantic_models:
  - name: orders
    model: ref('orders')
    defaults:
      agg_time_dimension: order_date
    entities:
      - name: order_id
        type: primary
    dimensions:
      - name: order_date
        type: time
        type_params:
          time_granularity: day
      - name: status
        type: categorical
    measures:
      - name: amount
        agg: sum
metrics:
  - name: local_cum
    type: cumulative
    filter: "{{ Dimension('order_id__status') }} = 'complete'"
    type_params:
      measure: amount
      window: 7 days
  - name: bad_simple
    type: simple
    filter: "{{ Dimension('other__region') }} = 'US'"
    type_params:
      measure: amount
"""
    )
    graph = MetricFlowAdapter().parse(mf_file)
    cum = graph.get_metric("local_cum")
    assert cum.filters == ["(status) = 'complete'"]
    assert "bad_simple" not in graph.metrics
    assert "bad_simple" in graph.metadata["metricflow_unbound_metrics"]


def test_osi_deduplicates_model_owned_metrics(tmp_path):
    graph = SemanticGraph()
    metric = Metric(name="rev", agg="sum", sql="amount")
    graph.add_model(
        Model(
            name="orders",
            table="public.orders",
            primary_key="id",
            dimensions=[Dimension(name="id", type="categorical", sql="id")],
            metrics=[metric],
        )
    )
    graph.add_metric(metric.model_copy(), model_name="orders")
    out_file = tmp_path / "osi.yaml"
    LegacyOSIAdapter().export(graph, out_file)
    doc = yaml.safe_load(out_file.read_text())
    metric_names = [m["name"] for m in doc["semantic_model"][0].get("metrics", [])]
    assert metric_names.count("rev") == 1


@pytest.mark.parametrize(
    "adapter_cls,out_name",
    [
        (AtScaleSMLAdapter, "sml_out"),
        (BSLAdapter, "bsl_out.yml"),
        (CubeAdapter, "cube_out"),
        (GoodDataAdapter, "gd_out.json"),
        (HexAdapter, "hex_out"),
        (MetricFlowAdapter, "mf_out.yaml"),
        (OmniAdapter, "omni_out"),
        (LegacyOSIAdapter, "osi_out.yaml"),
        (RillAdapter, "rill_out"),
        (SnowflakeAdapter, "sf_out.yaml"),
        (SupersetAdapter, "superset_out.yaml"),
        (ThoughtSpotAdapter, "ts_out"),
    ],
)
def test_non_sqlctx_exporters_refuse_silently_stripping_security(tmp_path, adapter_cls, out_name):
    graph = _secured_graph()
    with pytest.raises(ValueError, match="security"):
        adapter_cls().export(graph, tmp_path / out_name)


@pytest.mark.parametrize("header", ["", "metadata: {owner: team}\n"])
def test_frontmatter_preserves_sql_model_body(tmp_path, header):
    path = tmp_path / "sales.sql"
    path.write_text(f"""---
{header}---
model orders from orders (
  primary key (id)
  region
  join one stores on store_id = stores.id
  sum(amount) as revenue
)
model stores from stores (
  primary key (id)
  city
)
""")
    graph = SqlctxAdapter().parse(path)
    assert set(graph.models) == {"orders", "stores"}
    orders = graph.models["orders"]
    assert orders.get_dimension("region")
    assert orders.get_metric("revenue").agg == "sum"
    assert orders.relationships[0].name == "stores"
    if header:
        assert graph.metadata["owner"] == "team"


def test_native_yaml_snapshot_connection_and_version(tmp_path, monkeypatch):
    from sqlctx import SemanticLayer

    path = tmp_path / "orders.yaml"
    monkeypatch.delenv("MODEL_VERSION", raising=False)
    monkeypatch.setenv("ORDER_NOTE", "Sales: online\nfrom checkout")
    monkeypatch.setenv("DB_URL", "duckdb:///:memory:")
    path.write_text("""version: ${MODEL_VERSION:-1}
connection: ${DB_URL}
models:
  - name: orders
    table: orders
    description: ${ORDER_NOTE}
""")
    assert SqlctxAdapter().parse(path).models["orders"].description == "Sales: online\nfrom checkout"
    with SemanticLayer.from_yaml(path) as layer:
        assert layer.graph.models["orders"].description == "Sales: online\nfrom checkout"
        assert layer.adapter.execute("select 1").fetchone() == (1,)
    monkeypatch.setenv("MODEL_VERSION", "2")
    with pytest.raises(ValueError, match="Unsupported native sqlctx format version 2"):
        SemanticLayer.from_yaml(path)


def test_cube_quoted_join_keeps_raw_shadowed_key_and_statistics(tmp_path):
    from sqlctx import SemanticLayer

    path = tmp_path / "sales.yml"
    path.write_text("""
cubes:
  - name: orders
    sql_table: orders
    dimensions:
      - {name: id, type: number, sql: id, primary_key: true}
      - {name: buyer_fk, type: number, sql: fake_fk}
    measures:
      - {name: revenue, type: sum, sql: amount}
      - {name: sd, type: stddev, sql: amount}
      - {name: sd_pop, type: stddevPop, sql: amount}
      - {name: variance_sample, type: varSamp, sql: amount}
      - {name: variance_population, type: varPop, sql: amount}
    joins:
      - name: customers
        relationship: many_to_one
        sql: '{CUBE}."buyer_fk" = {customers}."id"'
  - name: customers
    sql_table: customers
    dimensions:
      - {name: id, type: number, sql: id, primary_key: true}
      - {name: city, type: string, sql: city}
""")
    adapter = CubeAdapter()
    adapter.export(adapter.parse(path), path)
    graph = adapter.parse(path)
    assert [m.agg for m in graph.models["orders"].metrics] == [
        "sum",
        "stddev",
        "stddev_pop",
        "variance",
        "variance_pop",
    ]
    layer = SemanticLayer(auto_register=False)
    layer.graph = graph
    try:
        layer.adapter.execute("create table orders as select 1 id, 1 buyer_fk, 2 fake_fk, 42 amount")
        layer.adapter.execute("create table customers as select * from (values (1,'Paris'),(2,'Rome')) t(id, city)")
        assert layer.query(metrics=["orders.revenue"], dimensions=["customers.city"]).fetchall() == [("Paris", 42)]
    finally:
        layer.adapter.close()


@pytest.mark.parametrize("owner", [None, "orders"])
def test_legacy_osi_rejects_distinct_graph_metric_collision(tmp_path, owner):
    graph = SemanticGraph()
    graph.add_model(Model(name="orders", table="orders", metrics=[Metric(name="rev", agg="sum", sql="amount")]))
    graph.add_metric(Metric(name="rev", type="derived", sql="SUM(orders.amount) * 2"), model_name=owner)
    with pytest.raises(ValueError, match="Conflicting OSI metric name 'rev'"):
        LegacyOSIAdapter().export(graph, tmp_path / "conflict.yml")
    assert not (tmp_path / "conflict.yml").exists()


@pytest.mark.parametrize("alias", ["region", "sales_region"])
def test_yardstick_joined_at_removes_visible_region_and_preserves_inner_scope(tmp_path, alias):
    from sqlctx import SemanticLayer

    path = tmp_path / "sales.sql"
    path.write_text(f"""
create view joined_view as
select a.region as {alias},
       sum(a.amount) as measure revenue,
       aggregate(revenue) at (all a.region) as measure grand,
       aggregate(revenue) at (all a.region) * (select max(a.rate) from rates a) as measure converted
from orders a join shops b on a.shop = b.id
""")
    with SemanticLayer(auto_register=False) as layer:
        layer.graph = YardstickAdapter().parse(path)
        layer.adapter.execute(
            "create table orders as select * from (values ('East', 2, 1), ('West', 3, 1)) t(region, amount, shop)"
        )
        layer.adapter.execute("create table shops as select 1 id")
        layer.adapter.execute("create table rates as select 4 rate")
        rows = layer.sql(
            f"semantic select {alias}, aggregate(grand) as total, aggregate(converted) as adjusted "
            f"from joined_view group by {alias} order by {alias}"
        )
        assert rows.fetchall() == [("East", 5, 20), ("West", 5, 20)]


@pytest.mark.parametrize(("agg", "expr"), [("sum", "amount"), ("count", "*")])
def test_unbound_folded_metricflow_metrics_export_legacy_measures(tmp_path, agg, expr):
    source = tmp_path / "orders.yml"
    predicate = "{{ Dimension('other__region') }} = 'US'"
    source.write_text(
        yaml.safe_dump(
            {
                "models": [
                    {
                        "name": "orders",
                        "semantic_model": {"enabled": True, "primary_entity": "order"},
                        "metrics": [{"name": "filtered", "agg": agg, "expr": expr, "filter": predicate}],
                    }
                ]
            }
        )
    )
    adapter = MetricFlowAdapter()
    graph = adapter.parse(source)
    assert "filtered" not in graph.metrics
    out = tmp_path / "legacy.yml"
    adapter.export(graph, out)
    data = yaml.safe_load(out.read_text())
    (measure,) = data["semantic_models"][0]["measures"]
    (metric,) = data["metrics"]
    assert measure["expr"] == ("1" if expr == "*" else expr)
    assert measure["agg"] == agg
    assert metric["filter"] == predicate
    assert metric["type_params"]["measure"]["name"] == measure["name"]
    assert "agg" not in metric and "expr" not in metric
    assert "filtered" not in adapter.parse(out).metrics


@pytest.mark.parametrize("filters", [None, ["status = 'open'"]])
def test_metricflow_cumulative_edits_replace_input_predicate(tmp_path, filters):
    source = tmp_path / "orders.yml"
    source.write_text("""
semantic_models:
  - name: orders
    model: ref('orders')
    measures:
      - {name: amount, agg: sum}
metrics:
  - name: rolling
    type: cumulative
    type_params:
      measure: {name: amount, filter: "status = 'paid'"}
      window: 7 days
""")
    adapter = MetricFlowAdapter()
    graph = adapter.parse(source)
    assert graph.metrics["rolling"].filters == ["status = 'paid'"]
    graph.metrics["rolling"].filters = filters
    output = tmp_path / "edited.yml"
    adapter.export(graph, output)
    assert (adapter.parse(output).metrics["rolling"].filters or []) == (filters or [])
