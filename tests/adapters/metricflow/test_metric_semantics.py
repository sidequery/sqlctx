"""MetricFlow semantics shared by source dbt projects and Apache's MSI converter."""

import duckdb
import pytest
import yaml

from sqlctx import Dimension, Metric, Model
from sqlctx.adapters.metricflow import MetricFlowAdapter
from sqlctx.core.relationship import Relationship
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import capture_export_report, capture_import_report
from tests.engine_helpers import compile_graph


def _parse(tmp_path, document):
    source = tmp_path / "input.yml"
    source.write_text(yaml.safe_dump(document))
    return MetricFlowAdapter().parse(source)


def _export(tmp_path, graph):
    destination = tmp_path / "output.yml"
    MetricFlowAdapter().export(graph, destination)
    return yaml.safe_load(destination.read_text())


def _orders(metrics):
    return {
        "name": "orders",
        "semantic_model": {"enabled": True, "primary_entity": "order"},
        "columns": [{"name": "sales_region", "dimension": {"name": "region"}}],
        "metrics": metrics,
    }


def test_selected_files_bind_after_loading_and_retain_source_paths(tmp_path):
    calculations = tmp_path / "metrics.yml"
    inline = tmp_path / "orders.yaml"
    legacy = tmp_path / "people.yml"
    revenue = {"name": "revenue", "agg": "sum", "expr": "amount"}
    ratio = {
        "name": "share",
        "type": "ratio",
        "numerator": {"name": "revenue", "filter": "{{ Dimension('order__region') }} = 'EU'"},
        "denominator": "revenue",
    }
    calculations.write_text(yaml.safe_dump({"metrics": [ratio]}))
    inline.write_text(yaml.safe_dump({"models": [_orders([revenue])]}))
    legacy.write_text(yaml.safe_dump({"semantic_models": [{"name": "people", "model": "ref('people')"}]}))
    (tmp_path / "unrelated.yml").write_text("project_configuration: {}")

    adapter = MetricFlowAdapter()
    graph = adapter.parse_files(iter([calculations, inline, legacy]))
    assert graph.models["orders"]._source_file == str(inline)
    assert graph.models["people"]._source_file == str(legacy)
    assert graph.metrics["revenue"]._source_file == str(inline)
    assert graph.metrics["share"]._source_file == str(calculations)
    helper = graph.metrics["share"].numerator
    assert graph.metrics[helper]._source_file == str(calculations)
    assert graph.metric_owners[helper] == "orders"
    with duckdb.connect() as conn:
        conn.execute("create table orders as select * from (values ('EU',20), ('US',80)) t(sales_region,amount)")
        assert conn.execute(compile_graph(graph, metrics=["share"])).fetchone() == (0.2,)
    assert set(adapter.parse_files([inline]).metrics) == {"revenue"}


def test_local_filter_and_operand_filters_are_distinct(tmp_path):
    predicate = "{{ Dimension('order__region') }} = 'EU'"
    revenue = {"name": "revenue", "type": "simple", "agg": "sum", "expr": "amount"}
    numerator = {"name": "revenue", "alias": "eu_total", "filter": predicate}
    ratio = {"name": "eu_share", "type": "ratio", "numerator": numerator, "denominator": "revenue"}
    graph = _parse(
        tmp_path,
        {
            "models": [_orders([revenue, {**revenue, "name": "eu_revenue", "filter": predicate}])],
            "metrics": [ratio],
        },
    )
    exported = _export(tmp_path, graph)
    assert len(exported["metrics"]) == 3
    assert exported["metrics"][-1]["type_params"]["numerator"] == numerator
    assert exported["metrics"][1]["filter"] == predicate
    with duckdb.connect() as conn:
        conn.execute("create table orders as select * from (values ('EU',20), ('US',80)) t(sales_region,amount)")
        for candidate in (graph, _parse(tmp_path, exported)):
            sql = compile_graph(candidate, metrics=["eu_share", "eu_revenue", "revenue"])
            assert conn.execute(sql).fetchone() == (0.2, 20, 100)


def test_boolean_sum_and_keyless_constants(tmp_path):
    graph = _parse(
        tmp_path,
        {
            "models": [
                _orders(
                    [
                        {"name": "paid_rows", "agg": "sum_boolean", "expr": "paid"},
                        {"name": "total_rows", "agg": "count", "expr": "*"},
                        {"name": "sum_rows", "agg": "sum", "expr": "1"},
                    ]
                )
            ],
        },
    )
    with duckdb.connect() as conn:
        conn.execute("create table orders as select null::boolean as paid from range(2)")
        sql = compile_graph(graph, metrics=["paid_rows", "total_rows", "sum_rows"])
        assert conn.execute(sql).fetchone() == (0, 2, 2)
    model = _export(tmp_path, graph)["semantic_models"][0]
    assert model["primary_entity"] == "order" and model["entities"] == []
    assert [(m["agg"], m["expr"]) for m in model["measures"]] == [("sum_boolean", "paid"), ("count", "1"), ("sum", "1")]
    graph.metrics["paid_rows"].sql = "orders.qty"
    assert _export(tmp_path, graph)["semantic_models"][0]["measures"][0]["agg"] == "sum"


def test_derived_filters_aliases_and_operand_null_filling(tmp_path):
    revenue = {"name": "revenue", "agg": "sum", "expr": "amount", "fill_nulls_with": 0}
    metrics = [
        {
            "name": "twice_eu",
            "type": "derived",
            "expr": "revenue * 2",
            "filter": "sales_region = 'EU'",
            "input_metrics": ["revenue"],
        },
        {
            "name": "share",
            "type": "ratio",
            "numerator": {"name": "revenue", "filter": "sales_region = 'ZZ'"},
            "denominator": "revenue",
        },
        {
            "name": "literal",
            "type": "derived",
            "expr": "case when 'x' = 'revenue' then x else 0 end",
            "input_metrics": [{"name": "revenue", "alias": "x"}],
        },
    ]
    graph = _parse(tmp_path, {"models": [_orders([revenue])], "metrics": metrics})
    with duckdb.connect() as conn:
        conn.execute("create table orders as select * from (values ('EU',20), ('US',80)) t(sales_region,amount)")
        for candidate in (graph, _parse(tmp_path, _export(tmp_path, graph))):
            assert candidate.metrics["literal"].sql == "case when 'x' = 'revenue' then revenue else 0 end"
            sql = compile_graph(candidate, metrics=["twice_eu", "share", "literal"])
            assert conn.execute(sql).fetchone() == (40, 0, 0)
    graph.metrics[graph.metrics["share"].numerator].filters[0] = "paid"
    with pytest.raises(ValueError, match="Reconcile edited input"):
        _export(tmp_path, graph)


def test_exact_percentiles_and_self_references(tmp_path):
    metrics = [
        {
            "name": name,
            "agg": "percentile",
            "expr": "amount",
            "agg_params": {"percentile": 0.5, "use_discrete_percentile": discrete},
        }
        for name, discrete in [("continuous", False), ("discrete", True)]
    ]
    graph = _parse(tmp_path, {"models": [_orders(metrics)]})
    exported = _export(tmp_path, graph)
    measures = exported["semantic_models"][0]["measures"]
    assert [m["agg_params"] for m in measures] == [m["agg_params"] for m in metrics]
    for measure, metric in zip(measures, exported["metrics"], strict=True):
        metric["name"] = measure["name"]
    reloaded = _parse(tmp_path, exported)
    assert _export(tmp_path, reloaded)["metrics"] == exported["metrics"]
    with duckdb.connect() as conn:
        conn.execute("create table orders as select * from (values (10), (20)) t(amount)")
        for candidate in (graph, reloaded):
            sql = compile_graph(candidate, metrics=list(candidate.metrics))
            assert conn.execute(sql).fetchone() == (15, 10)


def test_unbound_filtered_calculation_does_not_run_unfiltered(tmp_path):
    revenue = {"name": "revenue", "agg": "sum", "expr": "amount"}
    total = {"name": "total", "type": "derived", "expr": "revenue + 10", "input_metrics": ["revenue"]}
    numerator = {"name": "total", "filter": "sales_region = 'EU'"}
    ratio = {"name": "share", "type": "ratio", "numerator": numerator, "denominator": "revenue"}
    with capture_import_report() as report:
        graph = _parse(tmp_path, {"models": [_orders([revenue])], "metrics": [total, ratio]})
    assert report.is_blocked
    assert "share" not in graph.metrics
    assert _export(tmp_path, graph)["metrics"][-1]["type_params"]["numerator"] == numerator


def test_measure_filter_time_modifiers_and_config_survive(tmp_path):
    config = {"meta": {"hidden": True, "group_label": "Finance"}}
    reference = {"name": "sales", "join_to_timespine": True, "fill_nulls_with": 0, "filter": "paid"}
    metric = {
        "name": "weekly_sales",
        "type": "simple",
        "time_granularity": "week",
        "config": config,
        "type_params": {"measure": reference},
    }
    model = {
        "name": "orders",
        "model": "ref('orders')",
        "primary_entity": "order",
        "config": config,
        "measures": [{"name": "sales", "agg": "sum", "expr": "amount", "config": config}],
    }
    with capture_import_report() as report:
        graph = _parse(tmp_path, {"semantic_models": [model], "metrics": [metric]})
    assert report.is_blocked
    assert {note.construct for note in report.notes} == {"join_to_timespine", "metric_time"}
    assert graph.metrics["weekly_sales"].fill_nulls_with == 0
    with duckdb.connect() as conn:
        conn.execute("create table orders as select * from (values (false, 7), (true, 4)) t(paid, amount)")
        sql = compile_graph(graph, metrics=["weekly_sales"])
        assert conn.execute(sql).fetchone() == (4,)
    output = _export(tmp_path, graph)
    assert output["metrics"] == [metric]
    assert output["semantic_models"][0]["config"] == config
    assert output["semantic_models"][0]["measures"][0]["config"] == config


def test_join_two_unique_sides_using_their_declared_expressions(tmp_path):
    graph = _parse(
        tmp_path,
        {
            "semantic_models": [
                {
                    "name": "buyers",
                    "model": "ref('buyers')",
                    "entities": [{"type": "primary", "name": "customer", "expr": "buyer_id"}],
                    "measures": [{"name": "amount", "agg": "sum"}],
                },
                {
                    "name": "contacts",
                    "model": "ref('contacts')",
                    "entities": [{"type": "unique", "name": "customer", "expr": "person_id"}],
                    "dimensions": [{"name": "region", "type": "categorical"}],
                },
            ]
        },
    )
    exported = _export(tmp_path, graph)
    assert [len(model["entities"]) for model in exported["semantic_models"]] == [1, 1]
    with duckdb.connect() as conn:
        conn.execute("create table buyers as select 1 as buyer_id, 42 as amount")
        conn.execute("create table contacts as select 1 as person_id, 'CA' as region")
        for candidate in (graph, _parse(tmp_path, exported)):
            assert candidate.models["buyers"].relationships[0].type == "one_to_one"
            sql = compile_graph(candidate, metrics=["buyers.amount"], dimensions=["contacts.region"])
            assert conn.execute(sql).fetchone() == ("CA", 42)


def test_export_rejects_composite_and_reports_unexecutable_filter(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="sales",
            table="sales",
            primary_key=["tenant", "id"],
            metrics=[Metric(name="amount", agg="sum", filters=["orders.paid"])],
        )
    )
    with pytest.raises(ValueError, match="composite primary key"):
        _export(tmp_path, graph)
    graph.models["sales"].primary_key = None
    with capture_export_report() as report:
        output = _export(tmp_path, graph)
    assert report.is_blocked
    assert output["semantic_models"][0]["entities"] == []
    assert output["semantic_models"][0]["measures"][0]["meta"]["filters"] == ["orders.paid"]


def test_filtered_percentile_and_private_percentile_inputs_survive_export(tmp_path):
    percentile = {"name": "p50", "agg": "percentile", "expr": "amount", "agg_params": {"percentile": 0.5}}
    predicate = "{{ Dimension('order__region') }} = 'EU'"
    operand = {"name": "p50", "filter": predicate}
    metrics = [
        {"name": "relative", "type": "ratio", "numerator": operand, "denominator": "p50"},
        {"name": "twice", "type": "derived", "expr": "x * 2", "input_metrics": [{**operand, "alias": "x"}]},
    ]
    model = _orders([percentile, {**percentile, "name": "eu_p50", "filter": predicate}])
    graph = _parse(tmp_path, {"models": [model], "metrics": metrics})
    exported = _export(tmp_path, graph)
    reloaded = _parse(tmp_path, exported)
    with duckdb.connect() as conn:
        conn.execute("create table orders as select * from (values ('EU',20), ('US',80)) t(sales_region,amount)")
        for candidate in (graph, reloaded):
            sql = compile_graph(candidate, metrics=["p50", "eu_p50", "relative", "twice"])
            assert conn.execute(sql).fetchone() == (50, 20, 0.4, 40)
    assert _export(tmp_path, reloaded)["metrics"] == exported["metrics"]


def test_export_detects_source_edits_that_would_change_a_bound_operand(tmp_path):
    revenue = {"name": "revenue", "agg": "sum", "expr": "amount"}
    numerator = {"name": "revenue", "filter": "sales_region = 'EU'"}
    ratio = {"name": "share", "type": "ratio", "numerator": numerator, "denominator": "revenue"}
    graph = _parse(tmp_path, {"models": [_orders([revenue])], "metrics": [ratio]})
    graph.metrics["revenue"].description = "Net sales"
    reloaded = _parse(tmp_path, _export(tmp_path, graph))
    graph.metrics["revenue"].sql = "orders.amount * 2"
    with pytest.raises(ValueError, match="Reconcile edited input 'revenue'"):
        _export(tmp_path, graph)
    reloaded.models["orders"].get_metric("revenue_measure").sql = "amount * 2"
    with pytest.raises(ValueError, match="Reconcile edited input 'orders.revenue_measure'"):
        _export(tmp_path, reloaded)


def test_offsets_do_not_resolve_to_current_values_or_discard_filters(tmp_path):
    revenue = {"name": "revenue", "agg": "sum", "expr": "amount"}
    prior = {"name": "revenue", "offset_window": "7 days"}
    numerator = {**prior, "filter": "sales_region = 'EU'"}
    metrics = [
        {"name": "relative", "type": "ratio", "numerator": numerator, "denominator": "revenue"},
        {"name": "prior", "type": "derived", "expr": "revenue * 2", "input_metrics": [prior]},
    ]
    with capture_import_report() as report:
        graph = _parse(tmp_path, {"models": [_orders([revenue])], "metrics": metrics})
    assert report.is_blocked
    assert set(graph.metrics) == {"revenue"}
    exported = _export(tmp_path, graph)
    params = {m["name"]: m["type_params"] for m in exported["metrics"]}
    assert params["relative"]["numerator"] == numerator
    assert params["prior"]["metrics"] == [prior]
    assert set(_parse(tmp_path, exported).metrics) == {"revenue"}


def test_enclosing_templates_apply_to_each_aggregate_and_roundtrip(tmp_path):
    predicate = "{{ Dimension('order__region') }} = 'EU'"
    revenue = {"name": "revenue", "agg": "sum", "expr": "amount"}
    count = {"name": "orders_count", "agg": "count"}
    ratio = {
        "name": "average_order",
        "type": "ratio",
        "numerator": "revenue",
        "denominator": "orders_count",
        "filter": predicate,
    }
    twice = {
        "name": "twice",
        "type": "derived",
        "expr": "revenue * 2",
        "input_metrics": ["revenue"],
        "filter": predicate,
    }
    graph = _parse(tmp_path, {"models": [_orders([revenue, count])], "metrics": [ratio, twice]})
    exported = _export(tmp_path, graph)
    assert [m["filter"] for m in exported["metrics"][-2:]] == [predicate, predicate]
    with duckdb.connect() as conn:
        conn.execute("create table orders as select * from (values ('EU',20), ('US',80)) t(sales_region,amount)")
        for candidate in (graph, _parse(tmp_path, exported)):
            sql = compile_graph(candidate, metrics=["average_order", "twice", "revenue"])
            assert conn.execute(sql).fetchone() == (20, 40, 100)
    for name in ("average_order", "twice"):
        graph.metrics[name].filters = ["sales_region = 'US'"]
        with pytest.raises(ValueError, match="Reconcile edited filters"):
            _export(tmp_path, graph)
        graph.metrics[name].filters = None


def test_offset_alias_collision_and_transitive_dependents_are_source_only(tmp_path):
    revenue = {"name": "revenue", "agg": "sum", "expr": "amount"}
    previous = {"name": "previous", "agg": "count"}
    offset = {"name": "revenue", "alias": "previous", "offset_window": "7 days"}
    metrics = [
        {"name": "rolling", "type": "cumulative", "input_metric": "share", "window": "7 days"},
        {"name": "share", "type": "ratio", "numerator": "growth", "denominator": "revenue"},
        {"name": "growth", "type": "derived", "expr": "revenue - previous", "input_metrics": ["revenue", offset]},
    ]
    graph = _parse(tmp_path, {"models": [_orders([revenue, previous])], "metrics": metrics})
    exported = _export(tmp_path, graph)
    with duckdb.connect() as conn:
        conn.execute("create table orders as select * from (values (20), (80)) t(amount)")
        for candidate in (graph, _parse(tmp_path, exported)):
            assert set(candidate.metrics) == {"revenue", "previous"}
            retained = candidate.metadata["metricflow_unbound_metrics"]
            assert set(retained) == {"growth", "share", "rolling"}
            assert retained["growth"]["type_params"]["metrics"][1] == offset
            assert conn.execute(compile_graph(candidate, metrics=["revenue", "previous"])).fetchone() == (100, 2)


def test_legacy_conversion_combines_input_filters_and_preserves_time_override(tmp_path):
    predicate = "{{ Dimension('order__region') }} = 'EU'"
    revenue = {"name": "revenue", "agg": "sum", "expr": "amount", "filter": predicate, "agg_time_dimension": "paid_at"}
    conversion = {
        "type": "conversion",
        "name": "purchase",
        "base_metric": "revenue",
        "conversion_metric": {"name": "revenue", "filter": "paid or refunded"},
        "entity": "order",
    }
    output = _export(tmp_path, _parse(tmp_path, {"models": [_orders([revenue])], "metrics": [conversion]}))
    params = output["metrics"][1]["type_params"]["conversion_type_params"]
    assert params["base_measure"] == {"name": "revenue_measure", "filter": predicate}
    assert params["conversion_measure"]["filter"] == f"({predicate}) AND (paid or refunded)"
    assert "agg_time_dimension" not in output["metrics"][0]
    assert output["semantic_models"][0]["measures"][0]["agg_time_dimension"] == "paid_at"
    with capture_import_report() as report:
        reloaded = _parse(tmp_path, output)
    assert any(note.construct == "metric_time" for note in report.notes)
    assert _export(tmp_path, reloaded)["metrics"] == output["metrics"]


def test_nonlocal_sql_filters_produce_blocking_diagnostics(tmp_path):
    revenue = {"name": "revenue", "agg": "sum", "expr": "amount", "filter": "customers.region = 'EU'"}
    with capture_import_report() as report:
        graph = _parse(tmp_path, {"models": [_orders([revenue])]})
    assert report.is_blocked
    assert any(note.construct == "metric_filter" for note in report.notes)
    assert _export(tmp_path, graph)["metrics"][0]["filter"] == revenue["filter"]


def test_scd_and_snapshot_source_names_survive_export(tmp_path):
    adapter = MetricFlowAdapter()
    scd = adapter.parse("tests/fixtures/metricflow/scd_type_ii.yml")
    start, end = _export(tmp_path, scd)["semantic_models"][0]["dimensions"][:2]
    assert start["type_params"]["validity_params"] == {"is_start": True}
    assert end["type_params"]["validity_params"] == {"is_end": True}

    accounts = adapter.parse("tests/fixtures/metricflow/accounts_source.yml")
    measure = accounts.models["accounts_source"].get_metric("current_account_balance_by_user")
    assert measure.non_additive_window_groupings == ["user_id"]
    output = _export(tmp_path, accounts)
    snapshot = next(m for m in output["semantic_models"][0]["measures"] if m["name"] == measure.name)
    assert snapshot["non_additive_dimension"]["window_groupings"] == ["user"]
    measure.non_additive_window_groupings = ["account_type"]
    edited = _export(tmp_path, accounts)
    snapshot = next(m for m in edited["semantic_models"][0]["measures"] if m["name"] == measure.name)
    assert snapshot["non_additive_dimension"]["window_groupings"] == ["account_type"]


def test_native_role_alias_and_alternate_target_key_survive_join(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="order_id",
            metrics=[Metric(name="amount", agg="sum")],
            relationships=[
                Relationship(
                    name="payer",
                    type="many_to_one",
                    target_model="people",
                    primary_key="person_code",
                    foreign_key="buyer_code",
                )
            ],
        )
    )
    graph.add_model(
        Model(
            name="people", table="people", primary_key="id", dimensions=[Dimension(name="region", type="categorical")]
        )
    )
    with capture_export_report() as report:
        exported = _export(tmp_path, graph)
    assert not report.is_blocked
    reloaded = _parse(tmp_path, exported)
    rel = reloaded.models["orders"].relationships[0]
    assert (rel.name, rel.related_model, rel.primary_key) == ("payer", "people", "person_code")
    with duckdb.connect() as conn:
        conn.execute("create table orders as select 1 as order_id, 2 as buyer_code, 42 as amount")
        conn.execute("create table people as select 3 as id, 2 as person_code, 'EU' as region")
        for candidate in (graph, reloaded):
            sql = compile_graph(candidate, metrics=["orders.amount"], dimensions=["payer.region"])
            assert conn.execute(sql).fetchone() == ("EU", 42)
    graph.add_model(Model(name="payer", table="unrelated", primary_key="id"))
    with capture_export_report() as report:
        _export(tmp_path, graph)
    assert report.is_blocked
    assert any(note.construct == "ambiguous_entity" for note in report.notes)


def test_owned_native_aggregate_uses_implicit_column_and_reports_unsupported_aggregation(tmp_path):
    graph = SemanticGraph()
    graph.add_model(Model(name="orders", table="orders"))
    graph.add_metric(Metric(name="amount", agg="sum"), model_name="orders")
    graph.add_metric(Metric(name="unsupported", agg="variance", sql="amount"), model_name="orders")
    with capture_export_report() as report:
        exported = _export(tmp_path, graph)
    assert report.is_blocked
    assert any(note.construct == "metric_aggregation" for note in report.notes)
    assert exported["semantic_models"][0]["measures"] == [{"name": "amount_measure", "agg": "sum", "expr": "amount"}]
