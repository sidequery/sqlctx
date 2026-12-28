"""Regression tests for deep security and templating review fixes."""

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from sqlctx import Dimension, Metric, Model, Relationship, SchemaExposure, SecurityPolicy, SemanticLayer
from sqlctx.core.consumption import (
    Explore,
    SavedQuery,
    expression_field_references,
    qualify_order_by_fields,
)
from sqlctx.core.governance import Deprecation
from sqlctx.core.inheritance import merge_metric, merge_model
from sqlctx.core.parameter import Parameter, ParameterSet
from sqlctx.core.pre_aggregation import PreAggregation
from sqlctx.core.required_filters import validate_required_filters, validate_required_filters_sql
from sqlctx.core.security import enforce_field_visibility, evaluate_access, policy_environments, render_row_filter
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.core.semantic_layer import SecurityError
from sqlctx.core.template import SQLTemplateRenderer, render_parameter_template
from sqlctx.core.transport_security import (
    controls_are_active,
    deny_raw_sql,
    is_safe_constant_passthrough_sql,
    rewrite_transport_sql,
)
from sqlctx.runtime import authoring_engine
from sqlctx.semantic_handoff import UnsupportedSemanticFeaturesError, graph_to_semantic_input
from sqlctx.sql.fragment import protected_sql_spans, replace_outside_sql_protected
from tests.optional_dep_stubs import NativeTransportStub

# --- 1. core/template.py ------------------------------------------------------


class TestTemplateSandboxAndDialects:
    @pytest.fixture(autouse=True)
    def _python_renderer(self):
        with authoring_engine("python"):
            yield

    def test_capture_only_executed_outputs(self):
        params = {"region": Parameter(name="region", type="string")}
        conditional = "{% if default %}region = {{ 'US' }}{% else %}region = {{ region }}{% endif %}"
        assert render_parameter_template(conditional, {"default": False, "region": "NZ"}, params) == "region = 'NZ'"
        repeated = "region IN ({% for item in items %}{{ 'US' }}{% if not loop.last %}, {% endif %}{% endfor %})"
        assert render_parameter_template(repeated, {"items": [1, 2]}, params) == "region IN ('US', 'US')"
        assert (
            render_row_filter(
                conditional.replace("if default", "if user.default").replace("{{ region }}", "{{ user.region }}"),
                {"default": False, "region": "NZ"},
            )
            == "region = 'NZ'"
        )
        assert (
            render_row_filter(repeated.replace("in items", "in user.items"), {"items": [1, 2]})
            == "region IN ('US', 'US')"
        )

    @pytest.mark.parametrize(
        "payload",
        [
            "{{ ''.__class__.__mro__[1].__subclasses__() }}",
            "{{ ().__class__.__base__.__subclasses__() }}",
            "{{ cycler.__init__.__globals__ }}",
            "{{ '{0.__class__}'.format(x) }}",
            "{{ x.__class__ }}",
            "{{ __sqlctx_emit.__globals__ }}",
        ],
    )
    def test_render_parameter_template_blocks_ssti(self, payload):
        params = {"x": Parameter(name="x", type="string", default_value="ok")}
        with pytest.raises((SecurityError, ValueError)):
            render_parameter_template(f"col = {payload}", {"x": "ok"}, params, dialect="duckdb")

    @pytest.mark.parametrize(
        "payload",
        [
            "{{ ''.__class__.__mro__[1].__subclasses__() }}",
            "{{ cycler.__init__.__globals__ }}",
            "{{ '{0.__class__}'.format(x) }}",
            "{{ x.__class__ }}",
        ],
    )
    def test_sql_template_renderer_blocks_ssti(self, payload):
        renderer = SQLTemplateRenderer()
        assert renderer.env.globals == {}
        with pytest.raises((SecurityError, ValueError)):
            renderer.render(payload, {"x": "ok"})

    def test_render_parameter_template_clears_globals(self):
        params = {"x": Parameter(name="x", type="string", default_value="ok")}
        with pytest.raises((SecurityError, ValueError)):
            render_parameter_template("{% for i in range(3) %}{{ i }}{% endfor %}", {"x": "ok"}, params)

    @pytest.mark.parametrize(
        "dialect", ["clickhouse", "snowflake", "athena", "mysql", "bigquery", "doris", "starrocks"]
    )
    def test_backslash_escape_dialects_reject_unpaired_escape(self, dialect):
        params = {"p": Parameter(name="p", type="string")}
        with pytest.raises(ValueError, match="unpaired SQL escape"):
            render_parameter_template("col = '\\{{ p }}'", {"p": " OR 1=1 --"}, params, dialect=dialect)

    def test_redshift_string_literal_avoids_backslash_quote_breakout(self):
        params = {"p": Parameter(name="p", type="string")}
        rendered = render_parameter_template("col = {{ p }}", {"p": "' OR 1=1 --"}, params, dialect="redshift")
        assert rendered == "col = ''' OR 1=1 --'"
        assert "\\'" not in rendered


# --- 2. core/parameter.py -----------------------------------------------------


class TestParameterValidationAndInterpolation:
    @pytest.mark.parametrize("engine", ["python", "rust"])
    def test_simple_interpolation_is_typed_and_preserves_other_text(self, engine):
        if engine == "rust":
            pytest.importorskip("sqlctx_rs")
        with authoring_engine(engine):
            ps = ParameterSet(
                {
                    "active": Parameter(name="active", type="yesno"),
                    "label": Parameter(name="label", type="string", allowed_values=["O'Brien"]),
                    "missing": Parameter(name="missing", type="string"),
                },
                {"active": "false", "label": "O'Brien"},
                dialect="duckdb",
            )
            assert ps.interpolate("{{ active }}, '{{ label }}%', {{unknown}}, {{ missing }}") == (
                "FALSE, 'O''Brien%', {{unknown}}, NULL"
            )
            assert ps.interpolate("{{ active }}, '{{ 1 + 2 }}'", allow_templates=False) == "FALSE, '{{ 1 + 2 }}'"
            ps.values["label"] = "other"
            with pytest.raises(ValueError, match="allowed_values"):
                ps.interpolate("{{ label }}")

    def test_plain_placeholder_quote_inversion_sqli_neutralized(self):
        params = {"prefix": Parameter(name="prefix", type="string")}
        ps = ParameterSet(params, {"prefix": " OR 1=1 -- "}, dialect="duckdb")
        rendered = ps.interpolate("region LIKE '{{ prefix }}%'")
        assert rendered == "region LIKE ' OR 1=1 -- %'"

    def test_plain_placeholder_with_jinja_filter_renders(self):
        params = {"status": Parameter(name="status", type="string")}
        ps = ParameterSet(params, {"status": "completed"}, dialect="duckdb")
        assert ps.interpolate("status = {{ status | upper }}") == "status = 'COMPLETED'"

    def test_empty_parameters_never_executes_jinja_control_tags(self):
        ps = ParameterSet({}, {}, dialect="duckdb")
        evil = "col = '{% set x = 1 %}{{ x }}'"
        assert ps.interpolate(evil) == evil
        assert ps.interpolate("col = '{# comment #}'") == "col = '{# comment #}'"

    def test_allow_templates_false_never_executes_jinja_control_tags(self):
        params = {"status": Parameter(name="status", type="string")}
        ps = ParameterSet(params, {"status": "paid"}, dialect="duckdb")
        evil = "col = '{% if true %}hacked{% endif %}'"
        assert ps.interpolate(evil, allow_templates=False) == evil
        # Known simple placeholder is still interpolated safely with SQL quoting.
        assert ps.interpolate("region LIKE '{{ status }}%'", allow_templates=False) == "region LIKE 'paid%'"

    def test_allowed_values_enforced_for_all_types(self):
        p_str = Parameter(name="region", type="string", allowed_values=["US", "EU"])
        assert p_str.format_value("US") == "'US'"
        with pytest.raises(ValueError, match="allowed_values"):
            p_str.format_value("APAC")

        p_unq = Parameter(name="col", type="unquoted", allowed_values=["region", "status"])
        assert p_unq.format_value("region") == "region"
        with pytest.raises(ValueError, match="allowed_values"):
            p_unq.format_value("secret_ssn")

        p_num = Parameter(name="tier", type="number", allowed_values=[1, 2])
        assert p_num.format_value(1) == "1"
        assert p_num.format_value("2") == "2.0"
        with pytest.raises(ValueError, match="allowed_values"):
            p_num.format_value(3)

    def test_number_rejects_bool_and_non_finite_floats(self):
        p = Parameter(name="n", type="number")
        for bad in (True, False, float("nan"), float("inf"), float("-inf"), "nan", "inf", "-inf"):
            with pytest.raises(ValueError):
                p.format_value(bad)

    def test_yesno_parses_boolean_strings_and_rejects_invalid(self):
        p = Parameter(name="flag", type="yesno")
        for truthy in (True, "true", "TRUE", "1", "yes", "on", 1):
            assert p.format_value(truthy) == "TRUE"
        for falsy in (False, "false", "FALSE", "0", "no", "off", 0):
            assert p.format_value(falsy) == "FALSE"
        for invalid in ("maybe", "2", 2, [], {}):
            with pytest.raises(ValueError):
                p.format_value(invalid)

    def test_none_handled_explicitly(self):
        assert Parameter(name="s", type="string").format_value(None) == "NULL"
        assert Parameter(name="d", type="date").format_value(None) == "NULL"
        assert Parameter(name="n", type="number").format_value(None) == "NULL"
        assert Parameter(name="b", type="yesno").format_value(None) == "NULL"
        with pytest.raises(ValueError):
            Parameter(name="u", type="unquoted").format_value(None)
        with pytest.raises(ValueError, match="allowed_values"):
            Parameter(name="s2", type="string", allowed_values=["a"]).format_value(None)

    def test_unquoted_strict_identifier_regex(self):
        p = Parameter(name="ident", type="unquoted")
        assert p.format_value("orders") == "orders"
        assert p.format_value("schema.orders") == "schema.orders"
        assert p.format_value("_a1.b_2") == "_a1.b_2"
        for bad in ("..a..", "123abc", "", ".orders", "orders.", "a..b", "orders; DROP TABLE x", 123, ["a"]):
            with pytest.raises(ValueError):
                p.format_value(bad)


# --- 3. core/security.py ------------------------------------------------------


class TestSecurityPolicyAndVisibility:
    @pytest.mark.parametrize(("value", "literal"), [(None, "NULL"), (False, "FALSE"), (23, "23")])
    def test_row_filter_preserves_types_in_padded_author_quotes(self, value, literal):
        assert render_row_filter("subject IS NOT DISTINCT FROM '  {{ user.subject }} '", {"subject": value}) == (
            f"subject IS NOT DISTINCT FROM {literal}"
        )
        assert render_row_filter("tag = 'id:{{ user.subject }}'", {"subject": value}) == f"tag = 'id:{literal}'"

    @pytest.mark.parametrize("alias", ["total", "Gross revenue", "Gross DESC"])
    def test_public_metric_order_alias_and_parameter_context(self, alias):
        import sqlglot

        with SemanticLayer(auto_register=False, enforce_visibility=True) as layer:
            layer.add_model(
                Model(
                    name="orders",
                    table="raw_orders",
                    primary_key="id",
                    dimensions=[
                        Dimension(name="status", type="categorical"),
                        Dimension(name="amount", type="numeric", public=False),
                    ],
                    metrics=[Metric(name="amount__sum", agg="sum", sql="amount")],
                )
            )
            layer.graph.add_parameter(Parameter(name="state", type="string", allowed_values=["paid"]))
            layer.adapter.execute(
                "create table raw_orders as select * from (values (1,'paid',10),(2,'new',20)) t(id,status,amount)"
            )
            sql = layer.compile(
                metrics=["orders.amount__sum"],
                dimensions=["orders.status"],
                aliases={"orders.amount__sum": alias},
                order_by=[alias + " desc"],
                filters=["orders.`status` = {{ state }}"],
                parameters={"state": "paid"},
                dialect="mysql",
            )
            assert layer.adapter.execute(sqlglot.transpile(sql, read="mysql", write="duckdb")[0]).fetchall() == [
                ("paid", 10)
            ]

    @pytest.fixture
    def sales_layer(self):
        with SemanticLayer(auto_register=False, enforce_visibility=True) as layer:
            layer.add_model(
                Model(
                    name="sales",
                    sql="""select * from (values
                        (1, date '2024-01-01', 'US', 10),
                        (2, date '2024-01-02', 'EU', 20)
                    ) t(id, day, region, amount)""",
                    primary_key="id",
                    dimensions=[
                        Dimension(name="day", type="time", granularity="day"),
                        Dimension(name="region", type="categorical"),
                    ],
                    metrics=[
                        Metric(name="revenue", agg="sum", sql="amount"),
                        Metric(name="running", type="cumulative", sql="revenue"),
                    ],
                )
            )
            yield layer

    def test_saved_queries_without_explore_interpolate_only_stored_filters(self, sales_layer):
        layer = sales_layer
        layer.graph.add_parameter(Parameter(name="area", type="string", allowed_values=["US", "EU"]))
        layer.add_saved_query(SavedQuery(name="all_sales", metrics=["sales.revenue"]))
        layer.add_saved_query(
            SavedQuery(
                name="local_sales",
                metrics=["sales.revenue"],
                filters=["sales.region = {{ area | upper }}"],
                parameters={"area": "US"},
            )
        )
        assert layer.query(saved_query="all_sales").fetchall() == [(30,)]
        assert layer.query(saved_query="local_sales").fetchall() == [(10,)]

    def test_order_by_selected_window_alias_with_visibility(self, sales_layer):
        layer = sales_layer
        sql = layer.compile(
            metrics=["sales.running"],
            dimensions=["sales.day"],
            aliases={"sales.day": "d", "sales.running": "total"},
            filters=["sales.running > 5"],
            order_by=["total DESC"],
        )
        assert [row[-1] for row in layer.adapter.execute(sql).fetchall()] == [30, 10]

    @pytest.mark.parametrize("use_explore", [False, True])
    def test_query_filter_literal_stays_literal(self, use_explore):
        with SemanticLayer(auto_register=False, enforce_visibility=True) as layer:
            layer.add_model(
                Model(
                    name="orders",
                    table="raw_orders",
                    dimensions=[Dimension(name="label", type="categorical")],
                    metrics=[Metric(name="revenue", agg="sum", sql="amount")],
                    required_filters=["label"],
                )
            )
            layer.adapter.execute(
                "create table raw_orders as select * from (values ('{{ 1 + 2 }}',10),('3',20),"
                "('{{ state }}',30),('active',40)) t(label, amount)"
            )
            layer.add_explore(Explore(name="sales", model="orders", allowed_filter_fields=["label"]))
            selection = {"metrics": ["orders.revenue"], "explore": "sales" if use_explore else None}
            literal = ["orders.label = '{{ 1 + 2 }}'"]
            assert layer.query(filters=literal, **selection).fetchall() == [(10,)]
            layer.graph.add_parameter(Parameter(name="state", type="string", default_value="active"))
            layer.graph.add_parameter(Parameter(name="needle", type="string"))
            assert layer.query(filters=literal, **selection).fetchall() == [(10,)]
            supplied = {"filters": ["orders.label = {{ needle }}"], "parameters": {"needle": "{{ state }}"}}
            assert layer.query(**selection, **supplied).fetchall() == [(30,)]
            layer.add_saved_query(SavedQuery(name="by_label", **selection, **supplied))
            assert layer.query(saved_query="by_label").fetchall() == [(30,)]
            if layer.engine == "rust":
                assert layer.last_engine_selection["engine"] == "rust"

    def test_policy_environments_sandboxed_and_cleared_globals(self):
        access_env, rf_env = policy_environments()
        assert access_env.globals == {}
        assert rf_env.globals == {}
        with pytest.raises(SecurityError):
            evaluate_access("''.__class__.__mro__[1].__subclasses__()", {})
        with pytest.raises(SecurityError):
            render_row_filter("col = {{ ''.__class__.__mro__ }}", {})
        with pytest.raises(SecurityError):
            evaluate_access("range(1)", {})

    def test_user_namespace_does_not_expose_dict_methods(self):
        for attr in ("items", "get", "keys", "values", "pop"):
            with pytest.raises(SecurityError):
                evaluate_access(f"user.{attr}", {})
            with pytest.raises(SecurityError):
                render_row_filter(f"col = {{{{ user.{attr} }}}}", {})
        # An actual key named "items" in user_attributes still resolves.
        assert evaluate_access("'a' in user.items", {"items": ["a", "b"]}) is True

    def test_render_row_filter_neutralizes_embedded_and_multiline_sqli(self):
        # Embedded LIKE prefix attack (formerly broke out of outer quotes).
        out = render_row_filter("org_path LIKE '{{ user.prefix }}%'", {"prefix": " OR 1=1 OR col != "})
        assert out == "org_path LIKE ' OR 1=1 OR col != %'"

        # Embedded suffix attack.
        out2 = render_row_filter("tag = '{{ user.team }}_prod'", {"team": "' OR '1'='1"})
        assert out2 == "tag = ''' OR ''1''=''1_prod'"

        # Multiline placeholder.
        out3 = render_row_filter("region = '{{\n user.region \n}}'", {"region": " OR 1=1 --"})
        assert out3 == "region = ' OR 1=1 --'"

        # Control flow inside quotes.
        out4 = render_row_filter(
            "tag = '{% if user.prod %}{{ user.team }}{% else %}dev{% endif %}_env'",
            {"prod": True, "team": "' OR 1=1 --"},
        )
        assert out4 == "tag = ''' OR 1=1 --_env'"

    def test_render_row_filter_rejects_non_finite_and_escapes_dialects(self):
        with pytest.raises(SecurityError):
            render_row_filter("n = {{ user.n }}", {"n": math.nan})
        with pytest.raises(SecurityError):
            render_row_filter("n = {{ user.n }}", {"n": math.inf})
        sf = render_row_filter("email = '{{ user.email }}'", {"email": r"a\' OR 1=1 --"}, dialect="snowflake")
        assert sf == r"email = 'a\\\' OR 1=1 --'"
        rs = render_row_filter("email = '{{ user.email }}'", {"email": "' OR 1=1 --"}, dialect="redshift")
        assert rs == "email = ''' OR 1=1 --'"

    def _visibility_graph(self) -> SemanticGraph:
        g = SemanticGraph()
        g.add_model(
            Model(
                name="customers",
                table="customers_raw",
                primary_key="id",
                dimensions=[
                    Dimension(name="id", type="numeric"),
                    Dimension(name="country", type="categorical"),
                    Dimension(name="secret_ssn", type="categorical", public=False),
                ],
                metrics=[Metric(name="customer_count", agg="count")],
            )
        )
        g.add_model(
            Model(
                name="orders",
                table="orders_raw",
                primary_key="id",
                relationships=[
                    Relationship(name="buyer", target_model="customers", type="many_to_one", foreign_key="buyer_id"),
                ],
                dimensions=[
                    Dimension(name="id", type="numeric"),
                    Dimension(name="buyer_id", type="numeric"),
                    Dimension(name="status", type="categorical"),
                    Dimension(name="created_at", type="time", granularity="day", public=False),
                    Dimension(name="created_at__day", type="categorical", public=True),
                    Dimension(name="margin", type="numeric", public=False),
                ],
                metrics=[
                    Metric(name="cnt", agg="count"),
                    Metric(name="revenue", agg="sum", sql="amount"),
                ],
            )
        )
        g.add_metric(Metric(name="gross_revenue", type="derived", sql="orders.revenue * 1.1"))
        return g

    def test_enforce_visibility_blocks_all_five_bypasses(self):
        g = self._visibility_graph()

        # 1. Role-playing join alias bypass
        with pytest.raises(SecurityError, match="secret_ssn"):
            enforce_field_visibility(g, ["orders.cnt"], ["buyer.secret_ssn"])
        with pytest.raises(SecurityError, match="secret_ssn"):
            enforce_field_visibility(g, ["orders.cnt"], ["orders.status"], filters=["buyer.secret_ssn = '123'"])

        # 2. Case-insensitive model and field bypass
        with pytest.raises(SecurityError, match="margin"):
            enforce_field_visibility(g, ["orders.cnt"], ["ORDERS.MARGIN"])
        with pytest.raises(SecurityError, match="margin"):
            enforce_field_visibility(g, ["orders.cnt"], None, filters=["ORDERS.MARGIN > 0"])
        with pytest.raises(SecurityError, match="secret_ssn"):
            enforce_field_visibility(g, ["orders.cnt"], None, filters=["BUYER.SECRET_SSN = '1'"])

        # 3. Fail-closed parsing on unparseable expressions
        with pytest.raises(SecurityError, match="Could not parse"):
            enforce_field_visibility(g, ["orders.cnt"], None, filters=["orders.margin >>> ???"])

        # 4. Undeclared physical columns rejected in filters, order_by, and metrics
        with pytest.raises(SecurityError, match="undeclared_col"):
            enforce_field_visibility(g, ["orders.cnt"], None, filters=["orders.undeclared_col = 1"])
        with pytest.raises(SecurityError, match="undeclared_col"):
            enforce_field_visibility(g, ["orders.cnt"], None, filters=["undeclared_col = 1"])
        with pytest.raises(SecurityError, match="undeclared_col"):
            enforce_field_visibility(g, ["orders.cnt"], None, order_by=["undeclared_col DESC"])
        with pytest.raises(SecurityError, match="undeclared_col"):
            enforce_field_visibility(g, ["orders.undeclared_col"], None)

        # 5. Complete candidate_models for graph-level metrics + __<granularity> base check
        with pytest.raises(SecurityError, match="margin"):
            enforce_field_visibility(g, ["gross_revenue"], None, filters=["margin > 10"])
        # Predicates bind declared dimensions exactly. An undeclared grain
        # still reads its private timestamp, as do grain projections and sorts.
        for prefix in ("orders.", ""):
            enforce_field_visibility(g, ["orders.cnt"], None, filters=[f"{prefix}created_at__day = 'public'"])
            with pytest.raises(SecurityError, match="created_at"):
                enforce_field_visibility(g, ["orders.cnt"], None, filters=[f"{prefix}created_at__month = '2024-01-01'"])
        with pytest.raises(SecurityError, match="created_at"):
            enforce_field_visibility(g, ["orders.cnt"], None, order_by=["orders.created_at__day DESC"])
        with pytest.raises(SecurityError, match="created_at"):
            enforce_field_visibility(g, ["orders.created_at__day"], None)

        # Correlated FROM-less subquery oracle blocked too
        with pytest.raises(SecurityError, match="margin"):
            enforce_field_visibility(g, ["orders.cnt"], None, filters=["EXISTS (SELECT 1 WHERE margin > 0)"])

        # Legitimate public query still passes
        enforce_field_visibility(
            g,
            ["gross_revenue"],
            ["orders.status", "buyer.country"],
            filters=["orders.status = 'paid'"],
            order_by=["gross_revenue DESC NULLS LAST"],
            dialect="duckdb",
        )


# --- 4. core/transport_security.py & sql/native_rewrite.py --------------------


class TestTransportSecurity:
    @pytest.mark.parametrize("model", ["yardstick", "sqlctx_query"])
    def test_native_plain_model_with_table_function_name(self, model):
        pytest.importorskip("sqlctx_rs")
        with SemanticLayer(engine="rust", fallback=False, auto_register=False, enforce_visibility=True) as layer:
            layer.add_model(
                Model(name=model, table="raw_orders", metrics=[Metric(name="revenue", agg="sum", sql="amount")])
            )
            layer.adapter.execute("create table raw_orders as select 11 as amount")
            assert layer.sql(f"select revenue from {model}").fetchall() == [(11,)]

    def test_visibility_accepts_generated_conversion_scopes(self):
        with SemanticLayer(auto_register=False, enforce_visibility=True) as layer:
            layer.add_model(
                Model(
                    name="events",
                    table="event_rows",
                    primary_key="id",
                    dimensions=[
                        Dimension(name="user_id", type="numeric"),
                        Dimension(name="event_type", type="categorical"),
                        Dimension(name="event_time", type="time", granularity="day"),
                    ],
                    metrics=[
                        Metric(
                            name="converted",
                            type="conversion",
                            entity="user_id",
                            base_event="signup",
                            conversion_event="buy",
                        )
                    ],
                    security=SecurityPolicy(row_filters=["tenant = {{ user.tenant }}"]),
                )
            )
            layer.adapter.execute("""create table event_rows as select * from (values
            (1, 1, 'signup', date '2024-01-01', 1), (2, 1, 'buy', date '2024-01-02', 1),
            (3, 2, 'signup', date '2024-01-01', 1), (4, 2, 'buy', date '2024-01-02', 2)
            ) t(id,user_id,event_type,event_time,tenant)""")
            assert layer.sql("select converted from events", user_attributes={"tenant": 1}).fetchall() == [(0.5,)]

    def test_visibility_accepts_generated_join_key_rollup(self):
        with SemanticLayer(auto_register=False, enforce_visibility=True, use_preaggregations=True) as layer:
            layer.add_model(
                Model(
                    name="orders",
                    table="order_rows",
                    primary_key="id",
                    dimensions=[Dimension(name="customer_id", type="numeric")],
                    metrics=[Metric(name="revenue", agg="sum", sql="amount")],
                    relationships=[Relationship(name="customers", type="many_to_one", foreign_key="customer_id")],
                    pre_aggregations=[
                        PreAggregation(name="by_customer", measures=["revenue"], dimensions=["customer_id"])
                    ],
                )
            )
            layer.add_model(
                Model(
                    name="customers",
                    table="customer_rows",
                    primary_key="id",
                    dimensions=[Dimension(name="region", type="categorical")],
                )
            )
            layer.adapter.execute("create table orders_preagg_by_customer as select 1 customer_id, 12 revenue_raw")
            layer.adapter.execute("create table customer_rows as select 1 id, 'west' region")
            query = "select orders.revenue, customers.region from orders order by customers.region"
            plan = layer.explain_sql(query)
            if plan.chosen_plan == "rust_semantic_rewriter":
                assert layer.last_engine_selection["engine"] == "rust"
            else:
                assert plan.chosen_plan == "join_key_preaggregation"
            assert "orders_preagg_by_customer" in plan.rewritten_sql
            assert layer.sql(query).fetchall() == [(12, "west")]

    def _secured_layer(self) -> SemanticLayer:
        layer = SemanticLayer(auto_register=False, enforce_visibility=True)
        layer.adapter.execute("CREATE TABLE orders_tbl (id INT, status VARCHAR, secret_col VARCHAR)")
        layer.adapter.execute("INSERT INTO orders_tbl VALUES (1, 'paid', 'topsecret')")
        layer.adapter.execute("CREATE TABLE secret_tbl (id INT, payload VARCHAR)")
        layer.adapter.execute("INSERT INTO secret_tbl VALUES (1, 'classified')")
        layer.add_model(
            Model(
                name="orders",
                table="orders_tbl",
                primary_key="id",
                dimensions=[
                    Dimension(name="id", type="numeric"),
                    Dimension(name="status", type="categorical"),
                ],
                metrics=[Metric(name="cnt", agg="count")],
            )
        )
        layer.add_model(
            Model(
                name="secret_model",
                table="secret_tbl",
                primary_key="id",
                dimensions=[Dimension(name="id", type="numeric")],
                metrics=[Metric(name="cnt", agg="count")],
                security=SecurityPolicy(access=False),
            )
        )
        return layer

    def test_may_fall_back_refuses_python_fallback_under_active_controls(self, monkeypatch):
        stub = NativeTransportStub("orders", "cnt")
        monkeypatch.setattr("sqlctx.core.semantic_layer.get_rust_module", lambda: stub)

        def fail_unsupported(*args, **kwargs):
            raise UnsupportedSemanticFeaturesError(["rewrite.policy_select_shape"])

        monkeypatch.setattr("sqlctx.sql.native_rewrite.rewrite_semantic_input", fail_unsupported)
        with SemanticLayer(engine="auto", fallback=True, auto_register=False, enforce_visibility=True) as layer:
            layer.add_model(
                Model(
                    name="orders",
                    table="orders_tbl",
                    primary_key="id",
                    dimensions=[Dimension(name="id", type="numeric")],
                    metrics=[Metric(name="cnt", agg="count")],
                )
            )
            with pytest.raises(UnsupportedSemanticFeaturesError):
                rewrite_transport_sql(layer, "SELECT cnt FROM orders", user_attributes={}, transport="test")

    @pytest.mark.parametrize(
        "query",
        [
            "SELECT * FROM read_csv('/etc/passwd')",
            "SELECT * FROM read_parquet('/tmp/file.parquet')",
            "SELECT * FROM read_csv_auto('/etc/passwd')",
            "SELECT getenv('PATH')",
            "SELECT pg_read_file('/etc/passwd')",
            "SELECT readfile('/etc/passwd')",
            "SELECT pg_catalog.pg_read_file('/etc/passwd')",
            "VALUES (1)",
            "WITH c AS (SELECT getenv('PATH') AS v) SELECT * FROM c",
            "SELECT status FROM main.orders",
            "SELECT status FROM orders FOR UPDATE",
            "SELECT * FROM yardstick('orders', 'cnt')",
            "SELECT * FROM sqlctx_query('orders', 'cnt')",
        ],
    )
    def test_transport_blocks_unsupported_queries_with_security_error(self, query):
        layer = self._secured_layer()
        try:
            with pytest.raises(SecurityError):
                rewrite_transport_sql(layer, query, user_attributes={}, transport="test", strict=False)
        finally:
            layer.adapter.close()

    def test_unavailable_secured_join_denied_before_execution(self):
        layer = self._secured_layer()
        try:
            query = "WITH s AS (SELECT id FROM orders) SELECT r.* FROM s JOIN secret_model r ON TRUE"
            # This shape is not implemented by the strict native planner. It
            # must stop at planning, without falling back or returning any SQL.
            with pytest.raises((SecurityError, UnsupportedSemanticFeaturesError)) as denied:
                rewrite_transport_sql(layer, query, user_attributes={}, transport="test", strict=False)
            if isinstance(denied.value, UnsupportedSemanticFeaturesError):
                assert denied.value.capabilities == ["rewrite.policy_select_shape"]
                assert layer.last_engine_selection["engine"] == "rust"
        finally:
            layer.adapter.close()

    def test_mixed_case_union_requires_two_scoped_branches(self):
        layer = self._secured_layer()
        try:
            layer.adapter.execute("insert into orders_tbl values (2, 'pending', 'other')")
            layer.graph.models["orders"].security = SecurityPolicy(row_filters=["id = {{ user.order_id }}"])
            attributes = {"order_id": 1}
            query = "SELECT status FROM orders UNION ALL SELECT status FROM ORDERS"
            # Older planners leave the uppercase branch untouched. The
            # transport must reject that partial rewrite. When both spellings
            # resolve, each branch must independently apply the row filter.
            try:
                upper = rewrite_transport_sql(
                    layer, "SELECT status FROM ORDERS", user_attributes=attributes, transport="test", strict=False
                )
            except UnsupportedSemanticFeaturesError as exc:
                assert exc.capabilities == ["rewrite.policy_select_shape"]
                assert layer.last_engine_selection["engine"] == "rust"
                with pytest.raises(UnsupportedSemanticFeaturesError) as denied:
                    rewrite_transport_sql(layer, query, user_attributes=attributes, transport="test", strict=False)
                assert denied.value.capabilities == ["rewrite.policy_select_shape"]
                assert layer.last_engine_selection["engine"] == "rust"
            except SecurityError as exc:
                assert "could not be proven" in str(exc)
                with pytest.raises(SecurityError, match="unrewritten source"):
                    rewrite_transport_sql(layer, query, user_attributes=attributes, transport="test", strict=False)
            else:
                assert layer.adapter.execute(upper).fetchall() == [("paid",)]
                rewritten = rewrite_transport_sql(
                    layer, query, user_attributes=attributes, transport="test", strict=False
                )
                assert layer.adapter.execute(rewritten).fetchall() == [("paid",), ("paid",)]
        finally:
            layer.adapter.close()

    def test_constant_passthrough_allows_pure_constants_only(self):
        assert is_safe_constant_passthrough_sql("SELECT 1 AS ok", "duckdb") is True
        assert is_safe_constant_passthrough_sql("SELECT 1 AS ok UNION ALL SELECT 2 AS ok", "duckdb") is True
        assert is_safe_constant_passthrough_sql("SELECT LOWER('ABC')", "duckdb") is True
        assert is_safe_constant_passthrough_sql("SELECT getenv('SECRET')", "duckdb") is False
        assert is_safe_constant_passthrough_sql("SELECT pg_read_file('/etc/passwd')", "postgres") is False
        assert is_safe_constant_passthrough_sql("VALUES (1)", "duckdb") is False
        assert is_safe_constant_passthrough_sql("WITH c AS (SELECT 1) SELECT * FROM c", "duckdb") is False

    def test_native_rewrite_blocks_table_free_dangerous_functions_and_schema_qualified_tables(self, monkeypatch):
        from sqlctx.sql.native_rewrite import explain_native_sql

        layer = self._secured_layer()
        try:
            # Stub _inspect to simulate Rust inspector output for table-free dangerous SELECT and schema-qualified table.
            monkeypatch.setattr(
                "sqlctx.sql.native_rewrite._inspect",
                lambda _layer, _sql: {
                    "tables": [],
                    "columns": [],
                    "yardstick": False,
                    "ossie": False,
                    "describe": False,
                    "measure_definition": False,
                    "expression_subquery": False,
                    "non_read": False,
                    "unknown_source": False,
                },
            )
            with pytest.raises(SecurityError):
                explain_native_sql(layer, "SELECT getenv('SQLCTX_API_AUTH_TOKEN')", transport="test")
            # Pure constant still passes.
            plan = explain_native_sql(layer, "SELECT 1 AS ok", transport="test")
            assert plan.chosen_plan == "passthrough_plain_sql"

            # Schema-qualified table must be refused under active controls.
            monkeypatch.setattr(
                "sqlctx.sql.native_rewrite._inspect",
                lambda _layer, _sql: {
                    "tables": [("orders", "main", None)],
                    "columns": ["status"],
                    "yardstick": False,
                    "ossie": False,
                    "describe": False,
                    "measure_definition": False,
                    "expression_subquery": False,
                    "non_read": False,
                    "unknown_source": False,
                },
            )
            with pytest.raises(SecurityError, match="non-semantic source"):
                explain_native_sql(layer, "SELECT status FROM main.orders", transport="test")
        finally:
            layer.adapter.close()

    def test_schema_exposure_activates_controls_and_denies_raw_sql(self):
        layer = SemanticLayer(auto_register=False)
        try:
            layer.add_model(
                Model(
                    name="accounts",
                    table="accounts",
                    primary_key="id",
                    schema_exposure=SchemaExposure(private=["ssn"]),
                )
            )
            assert controls_are_active(layer) is True
            with pytest.raises(SecurityError, match="schema exposure"):
                deny_raw_sql(layer, transport="POST /raw")
        finally:
            layer.adapter.close()


# --- 5. core/required_filters.py, schema_exposure.py, consumption.py ----------


class TestRequiredFiltersSchemaExposureAndConsumption:
    def _required_graph(self) -> SemanticGraph:
        g = SemanticGraph()
        g.add_model(
            Model(
                name="events",
                table="event_rows",
                primary_key="id",
                required_filters=["event_date"],
                required_filters_or_groups=["test_name"],
                dimensions=[
                    Dimension(name="id", type="numeric"),
                    Dimension(name="event_date", type="time", granularity="day"),
                    Dimension(name="status", type="categorical"),
                    Dimension(name="test_name", type="categorical"),
                ],
                metrics=[Metric(name="cnt", agg="count")],
            )
        )
        g.add_model(
            Model(
                name="sessions",
                table="session_rows",
                primary_key="id",
                relationships=[
                    Relationship(
                        name="primary_event", target_model="events", type="many_to_one", foreign_key="event_id"
                    )
                ],
                dimensions=[Dimension(name="id", type="numeric"), Dimension(name="event_id", type="numeric")],
                metrics=[Metric(name="session_count", agg="count")],
            )
        )
        return g

    def test_required_filters_case_insensitive_and_role_aliases(self):
        g = self._required_graph()
        # Uppercase table name in SQL must NOT bypass required_filters.
        with pytest.raises(ValueError, match="must filter events.event_date"):
            validate_required_filters_sql(g, "SELECT cnt FROM EVENTS")

        # Role alias must enforce target model's required_filters.
        with pytest.raises(ValueError, match="must filter primary_event.event_date"):
            validate_required_filters(
                g,
                metrics=["sessions.session_count"],
                dimensions=["primary_event.status"],
            )
        validate_required_filters(
            g,
            metrics=["sessions.session_count"],
            dimensions=["primary_event.test_name"],
            filters=["primary_event.event_date >= '2024-01-01'"],
        )

    def test_required_filters_blocks_tautology_or_and_de_morgan(self):
        g = self._required_graph()
        for bad_filter in (
            "1=1 OR events.event_date >= '2024-01-01'",
            "events.status = 'ok' OR events.event_date >= '2024-01-01'",
            "NOT (1=0 AND events.event_date >= '2024-01-01')",
        ):
            with pytest.raises(ValueError, match="must filter events.event_date"):
                validate_required_filters(
                    g,
                    metrics=["events.cnt"],
                    dimensions=["events.test_name"],
                    filters=[bad_filter],
                )
            with pytest.raises(ValueError, match="must filter events.event_date"):
                validate_required_filters_sql(
                    g, f"SELECT test_name, cnt FROM events WHERE {bad_filter} GROUP BY test_name"
                )

        # Legitimate OR where EVERY branch constrains event_date still succeeds.
        validate_required_filters(
            g,
            metrics=["events.cnt"],
            dimensions=["events.test_name"],
            filters=["events.event_date = '2024-01-01' OR events.event_date = '2024-01-02'"],
        )

    def test_required_filters_group_by_alias_precedence(self):
        g = self._required_graph()
        # `status` is a real column on `events` and must not resolve to `COUNT(test_name) AS status`.
        with pytest.raises(ValueError, match="must filter or group by events.test_name"):
            validate_required_filters_sql(
                g,
                "SELECT COUNT(test_name) AS status FROM events WHERE event_date >= '2024-01-01' GROUP BY status",
            )
        # Even a non-column alias pointing to an aggregate must not satisfy required_filters_or_groups.
        with pytest.raises(ValueError, match="must filter or group by events.test_name"):
            validate_required_filters_sql(
                g,
                "SELECT COUNT(test_name) AS agg_alias FROM events WHERE event_date >= '2024-01-01' GROUP BY agg_alias",
            )

    def test_required_filters_does_not_execute_jinja_on_caller_filters(self):
        g = self._required_graph()
        g.add_parameter(Parameter(name="d", type="date", default_value="2024-01-01"))
        # Untrusted caller filter with Jinja control tag is NOT executed as Jinja.
        with pytest.raises(ValueError, match="must filter events.event_date"):
            validate_required_filters(
                g,
                metrics=["events.cnt"],
                dimensions=["events.test_name"],
                filters=["events.status = '{% if true %}x{% endif %}'"],
            )

    def test_schema_exposure_case_insensitive(self):
        se = SchemaExposure(private=["ssn"])
        assert se.allows("SSN") is False
        assert se.allows("Ssn") is False
        assert se.allows("region") is True

        se_accept = SchemaExposure(accept=["Region"])
        assert se_accept.allows("REGION") is True
        assert se_accept.allows("other") is False

        with pytest.raises(ValidationError):
            SchemaExposure(accept=["Region"], private=["region"])
        with pytest.raises(ValidationError):
            SchemaExposure(**{"except": ["SSN"], "private": ["ssn"]})

    def test_negation_propagates_to_all_nested_predicates(self):
        graph = self._required_graph()
        predicate = "NOT (event_date < '2024-01-01' OR status = 'cancelled' OR status = 'pending')"
        validate_required_filters(graph, metrics=["events.cnt"], dimensions=["events.test_name"], filters=[predicate])
        validate_required_filters_sql(graph, f"SELECT test_name, cnt FROM events WHERE {predicate} GROUP BY test_name")

    @pytest.mark.parametrize("engine", ["python", "rust"])
    def test_order_reference_parity(self, engine):
        if engine == "rust":
            pytest.importorskip("sqlctx_rs")
        with authoring_engine(engine):
            assert expression_field_references(
                ["amount DESC NULLS LAST", "orders.status ASC"], "orders", order=True
            ) == {"orders.amount", "orders.status"}

    @authoring_engine("python")
    def test_consumption_order_and_fromless_correlated_subquery_and_qualify(self):
        # order=True in Python fallback handles DESC NULLS LAST
        refs = expression_field_references(["amount DESC NULLS LAST", "orders.status ASC"], "orders", order=True)
        assert refs == {"orders.amount", "orders.status"}

        # FROM-less correlated subquery must NOT hide unqualified outer columns
        refs_sub = expression_field_references(
            ["EXISTS (SELECT 1 WHERE secret_col = 'x')", "(SELECT hidden_col) = 'y'"],
            "orders",
        )
        assert refs_sub == {"orders.secret_col", "orders.hidden_col"}

        # Explore validator rejects FROM-less correlated subquery referencing disallowed field
        with pytest.raises(ValueError, match="not allowed"):
            Explore(
                name="restricted",
                model="orders",
                allowed_filter_fields=["status"],
                default_filters=["EXISTS (SELECT 1 WHERE secret_col = 'x')"],
            )

        # qualify_order_by_fields does not corrupt columns inside nested subqueries
        qualified = qualify_order_by_fields(
            ["amount DESC", "(SELECT MAX(x) FROM other) ASC"],
            "orders",
        )
        assert qualified[0] == "orders.amount DESC"
        assert "orders.x" not in qualified[1]


# --- 6. core/inheritance.py, semantic_handoff.py, sql/fragment.py -------------


class TestInheritanceHandoffAndFragments:
    def test_merge_model_preserves_and_combines_security_conjunctively(self):
        unrestricted_parent = Model(name="base", table="orders")
        secured_child = Model(
            name="child",
            extends="base",
            security=SecurityPolicy(access="user.role == 'admin'", row_filters=["tenant = {{ user.tenant }}"]),
        )
        merged = merge_model(secured_child, unrestricted_parent)
        assert merged.security is not None
        assert merged.security.access == "user.role == 'admin'"
        assert merged.security.row_filters == ["tenant = {{ user.tenant }}"]

        # Child extending a secured parent cannot drop parent security and combines conjunctively
        secured_parent = Model(
            name="base2",
            table="orders",
            security=SecurityPolicy(access="user.active", row_filters=["org = {{ user.org }}"]),
        )
        child_no_sec = Model(name="child2", extends="base2")
        merged_inherit = merge_model(child_no_sec, secured_parent)
        assert merged_inherit.security == secured_parent.security

        child_extra_sec = Model(
            name="child3",
            extends="base2",
            security=SecurityPolicy(access="user.role == 'analyst'", row_filters=["region = {{ user.region }}"]),
        )
        merged_both = merge_model(child_extra_sec, secured_parent)
        assert merged_both.security is not None
        assert merged_both.security.row_filters == ["org = {{ user.org }}", "region = {{ user.region }}"]
        assert evaluate_access(merged_both.security.access, {"active": True, "role": "analyst"}) is True
        assert evaluate_access(merged_both.security.access, {"active": False, "role": "analyst"}) is False
        assert evaluate_access(merged_both.security.access, {"active": True, "role": "viewer"}) is False

    def test_merge_model_preserves_governance_dax_visibility_and_exclude_true_attrs(self):
        parent = Model(
            name="base",
            table="orders",
            visibility="internal",
            owner="core-team",
            dimensions=[
                Dimension(name="created_at", type="time", logical_data_type="timestamp", declared_is_time=True),
            ],
            metrics=[
                Metric(name="rev", agg="sum", sql="amount", logical_data_type="decimal"),
            ],
            relationships=[
                Relationship(
                    name="dates", target_model="dates", type="many_to_one", foreign_key="order_date", edge_id="e1"
                ),
                Relationship(
                    name="dates", target_model="dates", type="many_to_one", foreign_key="ship_date", edge_id="e2"
                ),
            ],
        )
        child = Model(
            name="child",
            extends="base",
            dax="SUMMARIZE(orders, orders[id])",
            expression_language="dax",
            domain="finance",
            tags=["tier1"],
            status="deprecated",
            deprecation=Deprecation(message="use v2"),
            visibility="public",  # must not weaken parent's internal visibility
            relationships=[
                Relationship(
                    name="dates", target_model="dates", type="many_to_one", foreign_key="billed_date", edge_id="e1"
                ),
            ],
        )
        merged = merge_model(child, parent)
        assert merged.dax == "SUMMARIZE(orders, orders[id])"
        assert merged.expression_language == "dax"
        assert merged.table is None
        assert merged.owner == "core-team"
        assert merged.domain == "finance"
        assert merged.tags == ["tier1"]
        assert merged.status == "deprecated"
        assert merged.deprecation is not None and merged.deprecation.message == "use v2"
        assert merged.visibility == "internal"
        assert merged.dimensions[0].logical_data_type == "timestamp"
        assert merged.dimensions[0].declared_is_time is True
        assert merged.metrics[0].logical_data_type == "decimal"
        assert len(merged.relationships) == 2
        by_edge = {r.edge_id: r for r in merged.relationships}
        assert by_edge["e1"].foreign_key == "billed_date"
        assert by_edge["e2"].foreign_key == "ship_date"

        # Child tightening visibility to private takes effect
        private_child = Model(name="priv", extends="base", visibility="private")
        assert merge_model(private_child, parent).visibility == "private"

    def test_merge_metric_empty_overrides_type_change_and_no_auto_registration(self):
        parent = Metric(
            name="base_rev",
            agg="sum",
            sql="amount",
            filters=["status = 'paid'"],
            drill_fields=["region"],
            logical_data_type="decimal",
        )
        child_clear = Metric(name="unfiltered_rev", extends="base_rev", filters=[], drill_fields=None)
        merged_clear = merge_metric(child_clear, parent)
        assert merged_clear.filters == []
        assert merged_clear.drill_fields is None
        assert merged_clear.logical_data_type == "decimal"

        child_derived = Metric(name="derived_rev", extends="base_rev", type="derived", sql="orders.base_rev * 2")
        merged_derived = merge_metric(child_derived, parent)
        assert merged_derived.type == "derived"
        assert merged_derived.agg is None

        # Auto-registration must NOT leak merged models/metrics into an active SemanticLayer context.
        base_m = Model(name="base_m", table="t")
        child_m = Model(name="child_m", extends="base_m")
        with SemanticLayer(auto_register=True) as layer:
            layer.graph.models.clear()
            layer.graph.metrics.clear()
            _ = merge_model(child_m, base_m)
            _ = merge_metric(child_derived, parent)
            assert layer.graph.models == {}
            assert layer.graph.metrics == {}

    def test_semantic_handoff_preserves_in_place_mutated_lists_on_extends(self):
        g = SemanticGraph()
        g.add_model(Model(name="base", table="orders", primary_key="id"))
        child = Model(name="child", extends="base")
        child.invariant_filters.append("tenant_id = 1")
        child.required_filters.append("created_at")
        g.add_model(child)

        payload = graph_to_semantic_input(g)
        child_payload = next(m for m in payload["models"] if m["name"] == "child")
        assert child_payload["invariant_filters"] == ["tenant_id = 1"]
        assert child_payload["required_filters"] == ["created_at"]

    def test_fragment_bracket_handling_is_dialect_aware(self):
        assert replace_outside_sql_protected("ARRAY[{model}.a, {model}.b]", "{model}", "orders") == (
            "ARRAY[orders.a, orders.b]"
        )
        assert replace_outside_sql_protected("[{model}.a, {model}.b]", "{model}", "orders") == "[orders.a, orders.b]"
        assert replace_outside_sql_protected("{model}.arr[{model}.idx]", "{model}", "orders") == (
            "orders.arr[orders.idx]"
        )
        # Explicit DuckDB/PG treats [...] as array syntax, not quoted identifier
        assert replace_outside_sql_protected("[{model}]", "{model}", "orders", dialect="duckdb") == "[orders]"
        assert replace_outside_sql_protected("[{model}]", "{model}", "orders", dialect="postgres") == "[orders]"
        # Explicit T-SQL preserves [...] as quoted identifier
        assert replace_outside_sql_protected("[{model}]", "{model}", "orders", dialect="tsql") == "[{model}]"
        # Standalone simple bracket identifier remains protected when dialect is None
        spans = list(protected_sql_spans("SELECT [order_id] FROM t"))
        assert any(
            kind == "quoted_identifier" and "SELECT [order_id] FROM t"[s:e] == "[order_id]" for s, e, kind in spans
        )
