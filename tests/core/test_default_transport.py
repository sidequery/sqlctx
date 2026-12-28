"""Rust-first SQL transports and their typed Python fallback boundary."""

import sys
from pathlib import Path

import pytest

from sqlctx import Dimension, Metric, Model, SecurityPolicy, SemanticLayer
from sqlctx.core.semantic_layer import SecurityError
from sqlctx.runtime import native_platform
from sqlctx.semantic_handoff import RustBackendUnavailableError, UnsupportedSemanticFeaturesError
from sqlctx.server.common import bounded_sql, native_server_module, validate_filter_expression
from tests.optional_dep_stubs import NativeTransportStub

QUERY = "select revenue from orders"


def _load_orders(layer):
    layer.add_model(
        Model(
            name="orders",
            table="raw_orders",
            primary_key="id",
            dimensions=[Dimension(name="tenant", type="numeric")],
            metrics=[Metric(name="revenue", agg="sum", sql="amount")],
        )
    )
    layer.adapter.execute("create table raw_orders as select * from (values (1,1,42),(2,2,7)) t(id,tenant,amount)")


@pytest.mark.skipif(not native_platform(), reason="No native default on this platform")
def test_default_sql_and_server_checks_do_not_require_sqlglot(monkeypatch):
    native = pytest.importorskip("sqlctx_rs")
    monkeypatch.delenv("SQLCTX_ENGINE", raising=False)
    monkeypatch.setitem(sys.modules, "sqlglot", None)
    assert native_server_module(None) is native
    with SemanticLayer(auto_register=False) as layer:
        _load_orders(layer)
        assert native_server_module(layer) is native
        assert layer.explain_sql(QUERY).chosen_plan == "rust_semantic_rewriter"
        assert layer.sql(QUERY).fetchone() == (49,)
        assert layer.last_engine_selection == {"engine": "rust", "reason": None}
        validate_filter_expression("tenant = 1", layer=layer)
        with pytest.raises(ValueError, match="multi-statement"):
            validate_filter_expression("tenant = 1; select 2", layer=layer)
        bounded = bounded_sql("select 1 as n; -- comment", layer.dialect, layer=layer)
        assert layer.adapter.execute(bounded).fetchall() == [(1,)]


@pytest.fixture
def native_stub(monkeypatch):
    module = NativeTransportStub("orders", "revenue")
    monkeypatch.setattr("sqlctx.core.semantic_layer.get_rust_module", lambda: module)
    return module


@pytest.mark.parametrize("engine", ["auto", "rust"])
@pytest.mark.parametrize(
    "error", [RustBackendUnavailableError("backend missing"), UnsupportedSemanticFeaturesError(["test.shape"])]
)
def test_typed_fallback_preserves_controls_and_reason(monkeypatch, native_stub, engine, error):
    calls = []

    def unsupported(*args, **kwargs):
        calls.append(kwargs["user_attributes"])
        raise error

    monkeypatch.setattr("sqlctx.sql.native_rewrite.rewrite_semantic_input", unsupported)
    monkeypatch.setattr("sqlctx.sql.query_rewriter.rewrite_semantic_input", unsupported)
    with SemanticLayer(engine=engine, fallback=True, auto_register=False) as layer:
        _load_orders(layer)
        plan = layer.explain_sql(QUERY)
        assert layer.adapter.execute(plan.rewritten_sql).fetchone() == (49,)
        assert layer.last_engine_selection["engine"] == "python"
        assert str(error) in layer.last_engine_selection["reason"]
        layer.graph.models["orders"].security = SecurityPolicy(row_filters=["tenant = {{ user.tenant }}"])
        # Under active security controls, Rust backend/capability errors must fail closed
        # rather than silently falling back to Python.
        with pytest.raises(type(error)):
            layer.sql(QUERY, user_attributes={"tenant": 1})
        assert calls == [None, {"tenant": 1}]
        native_stub.statement = NativeTransportStub("raw_orders", "amount").statement
        with pytest.raises(SecurityError, match="non-semantic source"):
            layer.sql("select * from raw_orders")


@pytest.mark.parametrize("method", ["sql", "explain_sql"])
@pytest.mark.parametrize(
    ("fallback", "error"),
    [
        (True, ValueError("invalid input")),
        (True, SecurityError("policy denied")),
        (True, RuntimeError("compiler defect")),
        (False, UnsupportedSemanticFeaturesError(["test.shape"])),
        (False, RustBackendUnavailableError("backend missing")),
    ],
)
def test_transport_does_not_retry_errors(monkeypatch, native_stub, method, fallback, error):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr("sqlctx.sql.native_rewrite.rewrite_semantic_input", fail)
    with SemanticLayer(engine="auto", fallback=fallback, auto_register=False) as layer:
        _load_orders(layer)
        with pytest.raises(type(error)) as raised:
            getattr(layer, method)(QUERY)
        assert raised.value is error


def test_missing_backend_uses_python_without_retrying_import(monkeypatch):
    def unavailable():
        raise RustBackendUnavailableError("backend missing at startup")

    monkeypatch.setattr("sqlctx.core.semantic_layer.get_rust_module", unavailable)
    monkeypatch.setattr("sqlctx.rust_bridge.get_rust_module", unavailable)
    monkeypatch.setenv("SQLCTX_ENGINE", "auto")
    assert native_server_module(None) is None
    with SemanticLayer(engine="auto", auto_register=False) as layer:
        _load_orders(layer)
        assert native_server_module(layer) is None
        assert layer.sql(QUERY).fetchone() == (49,)
        assert layer.last_engine_selection == {"engine": "python", "reason": "backend missing at startup"}


@pytest.mark.parametrize("engine,fallback", [("python", None), ("auto", None), ("rust", True), ("rust", None)])
def test_python_rewrite_ignores_ambient_rust_layer(monkeypatch, engine, fallback):
    native = pytest.importorskip("sqlctx_rs")
    with SemanticLayer(engine=engine, fallback=fallback) as layer:
        Model(
            name="orders",
            table="raw_orders",
            metrics=[
                Metric(name="revenue", sql="SUM(amount) * 2"),
                Metric(name="other", type="derived", dax="SUM(x)", expression_language="dax"),
            ],
        )
        layer.conn.execute("create table raw_orders as select 21 as amount")

        def unexpected_native_parser(*args):
            pytest.fail("Python rewrite called the active Rust layer's aggregate parser")

        with SemanticLayer(engine="rust"):
            monkeypatch.setattr(native, "sql_has_aggregate", unexpected_native_parser)
            if engine == "rust" and fallback is None:
                for method in (layer.explain_sql, layer.sql):
                    with pytest.raises(UnsupportedSemanticFeaturesError, match="metric.dax"):
                        method(QUERY)
                return
            plan = layer.explain_sql(QUERY)
            assert layer.conn.execute(plan.rewritten_sql).fetchone() == (42,)
            assert layer.sql(QUERY).fetchone() == (42,)
            assert layer.last_engine_selection["engine"] == "python"
            if engine != "python":
                assert "metric.dax" in layer.last_engine_selection["reason"]


def test_non_strict_sql_does_not_pass_through_invalid_inspector_response(native_stub):
    native_stub.statement = "invalid JSON"
    with SemanticLayer(engine="auto", auto_register=False) as layer:
        with pytest.raises(TypeError, match="invalid JSON"):
            layer.explain_sql(QUERY, strict=False)


def test_ossie_ddl_falls_back_during_binding_only(monkeypatch):
    native = pytest.importorskip("sqlctx_rs")
    from sqlctx.interchange.ossie import lower_ossie_document, parse_ossie_document

    fixtures = Path(__file__).resolve().parents[1] / "ossie-fixtures/latest-query-172a3e5/scott"
    document = parse_ossie_document((fixtures / "scott_model.ossie.yaml").read_bytes())
    catalog = lower_ossie_document(document, target_dialect="duckdb").catalog
    with SemanticLayer.from_catalog(catalog, engine="auto", auto_register=False) as layer:
        layer.adapter.execute((fixtures / "scott.sql").read_text())
        with monkeypatch.context() as no_sqlglot:
            no_sqlglot.setitem(sys.modules, "sqlglot", None)
            layer.sql("create view salaries as select sum_sal as pay from scott_model.emp")
            assert layer.last_engine_selection == {"engine": "rust", "reason": None}

        def unsupported(*args):
            raise UnsupportedSemanticFeaturesError(["test.view_binding"])

        with monkeypatch.context() as missing_binder:
            missing_binder.setattr(native, "ossie_bind_view", unsupported)
            layer.sql("create view summary as select pay from salaries")
        assert layer.last_engine_selection["engine"] == "python"
        assert "test.view_binding" in layer.last_engine_selection["reason"]
        assert layer.sql("select agg(pay) from summary").fetchone() == (29025,)

        execute = layer.adapter.execute
        attempts = []

        def fail_drop(sql):
            if sql.lower().startswith("drop view"):
                attempts.append(sql)
                raise RustBackendUnavailableError("driver failed")
            return execute(sql)

        monkeypatch.setattr(layer.adapter, "execute", fail_drop)
        with pytest.raises(RustBackendUnavailableError, match="driver failed"):
            layer.sql("drop view summary")
        assert attempts == ["drop view summary"]
        assert len(layer.graph.metadata["ossie_views"]) == 2
