"""External CLI contracts, semantic refusal, and optional real offline bridges."""

import copy
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from sqlctx import Dimension, Metric, Model, SemanticLayer
from sqlctx.adapters.official import LightdashAdapter, OfficialConverterError, SigmaAdapter
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import capture_export_report
from sqlctx.interchange.ossie import OssieSynthesisError

LIGHTDASH = {
    "type": "model",
    "name": "orders",
    "sql_from": "orders",
    "primary_key": "id",
    "dimensions": [
        {"name": "id", "type": "number", "sql": "${TABLE}.id"},
        {"name": "region", "type": "string", "sql": "${TABLE}.region"},
        {"name": "amount", "type": "number", "sql": "${TABLE}.amount", "metrics": {"revenue": {"type": "sum"}}},
    ],
}
SIGMA = {
    "kind": "data-model",
    "name": "sales",
    "schemaVersion": 1,
    "pages": [
        {
            "id": "p",
            "name": "Sales",
            "elements": [
                {
                    "id": "orders",
                    "kind": "table",
                    "name": "orders",
                    "source": {"kind": "warehouse-table", "connectionId": "local", "path": ["orders"]},
                    "columns": [
                        {"id": "id", "name": "id", "formula": "[id]"},
                        {"id": "region", "name": "region", "formula": "[region]"},
                        {"id": "amount", "name": "amount", "formula": "[amount]", "format": {"kind": "number"}},
                    ],
                    "uniqueKeys": ["id"],
                    "metrics": [{"id": "revenue", "name": "revenue", "formula": "Sum([amount])"}],
                }
            ],
        }
    ],
}
OSSIE = {
    "version": "0.2.0.dev0",
    "name": "sales",
    "datasets": [
        {
            "name": "orders",
            "source": "orders",
            "primary_key": ["id"],
            "fields": [
                {
                    "name": name,
                    "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": name}]},
                    "dimension": {"is_time": False},
                }
                for name in ("id", "region", "amount")
            ],
        }
    ],
    "metrics": [
        {"name": "revenue", "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "SUM(orders.amount)"}]}}
    ],
}


def write_native(tmp_path, vendor, document=None):
    path = tmp_path / ("model.json" if vendor == "sigma" else "model.yml")
    document = document if document is not None else (SIGMA if vendor == "sigma" else LIGHTDASH)
    path.write_text(json.dumps(document) if vendor == "sigma" else yaml.safe_dump(document))
    return path


def graph():
    result = SemanticGraph()
    result.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[
                Dimension(name="id", type="numeric"),
                Dimension(name="region", type="categorical"),
                Dimension(name="amount", type="numeric"),
            ],
            metrics=[Metric(name="revenue", agg="sum", sql="amount")],
        )
    )
    return result


def mock_cli(monkeypatch, *, document=OSSIE, stderr="", returncode=0):
    calls = []
    monkeypatch.setattr("sqlctx.adapters.official.shutil.which", lambda _: "/mock/official-cli")

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        output = Path(argv[argv.index("-o") + 1])
        output.write_text(yaml.safe_dump(document))
        return subprocess.CompletedProcess(argv, returncode, "", stderr)

    monkeypatch.setattr("sqlctx.adapters.official.subprocess.run", run)
    return calls


def test_external_prerequisite_is_explicit_and_never_installed(tmp_path, monkeypatch):
    path = write_native(tmp_path, "sigma")
    monkeypatch.setattr("sqlctx.adapters.official.shutil.which", lambda _: None)
    with pytest.raises(OfficialConverterError, match="does not install it automatically"):
        SigmaAdapter().parse(path)


def test_subprocess_is_argv_staged_and_bounded(tmp_path, monkeypatch):
    path = write_native(tmp_path, "sigma")
    calls = mock_cli(monkeypatch)
    result = SigmaAdapter(timeout=7).parse(path)
    assert len(result.models) == 1
    assert len(result.models["orders"].dimensions) == 3
    argv, kwargs = calls[0]
    assert argv[0] == "/mock/official-cli"
    assert argv[1] == "sigma-to-ossie"
    assert str(path) not in argv
    assert not kwargs.get("shell")
    assert kwargs["timeout"] == 7
    assert not Path(argv[argv.index("-i") + 1]).exists()


@pytest.mark.parametrize(
    "vendor,key",
    [
        ("sigma", "columnSecurities"),
        ("sigma", "filters"),
        ("lightdash", "sql_filter"),
        ("lightdash", "required_filters"),
        ("lightdash", "access"),
    ],
)
def test_native_filters_security_and_unknown_state_rejected_before_cli(tmp_path, monkeypatch, vendor, key):
    document = copy.deepcopy(SIGMA if vendor == "sigma" else LIGHTDASH)
    host = document["pages"][0]["elements"][0] if vendor == "sigma" else document
    host[key] = ["restricted"]
    path = write_native(tmp_path, vendor, document)
    calls = mock_cli(monkeypatch)
    adapter = SigmaAdapter() if vendor == "sigma" else LightdashAdapter(expression_dialect="ANSI_SQL")
    with pytest.raises(OfficialConverterError, match=key):
        adapter.parse(path)
    assert not calls


def test_lightdash_metric_filters_and_runtime_parameters_rejected(tmp_path, monkeypatch):
    document = copy.deepcopy(LIGHTDASH)
    document["dimensions"][2]["metrics"]["revenue"]["filters"] = [{"status": "active"}]
    calls = mock_cli(monkeypatch)
    with pytest.raises(OfficialConverterError, match="filters"):
        LightdashAdapter(expression_dialect="ANSI_SQL").parse(write_native(tmp_path, "lightdash", document))
    document = copy.deepcopy(LIGHTDASH)
    document["dimensions"][0]["sql"] = "${ld.user.id}"
    with pytest.raises(OfficialConverterError, match="user attributes"):
        LightdashAdapter(expression_dialect="ANSI_SQL").parse(write_native(tmp_path, "lightdash", document))
    assert not calls


def test_derived_sigma_source_is_rejected(tmp_path, monkeypatch):
    document = copy.deepcopy(SIGMA)
    document["pages"][0]["elements"][0]["source"]["kind"] = "sql"
    calls = mock_cli(monkeypatch)
    with pytest.raises(OfficialConverterError, match="warehouse-table"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma", document))
    assert not calls


@pytest.mark.parametrize(
    "stderr", ["[WARNING] EXPRESSION_NOT_TRANSLATABLE: revenue — omitted", "[WARNING] NEW_LOSS: orders — missing"]
)
def test_upstream_semantic_warnings_fail_even_with_success_exit(tmp_path, monkeypatch, stderr):
    calls = mock_cli(monkeypatch, stderr=stderr)
    with pytest.warns(UserWarning, match="WARNING"), pytest.raises(OfficialConverterError, match="conversion issues"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma"))
    assert len(calls) == 1


def test_lightdash_issue_contract_is_checked(tmp_path, monkeypatch):
    mock_cli(monkeypatch, stderr="ROW_FILTER_NOT_PORTABLE  (1 element)\n  Unsafe filter\n  orders\n1 issue(s)")
    with pytest.warns(UserWarning), pytest.raises(OfficialConverterError, match="ROW_FILTER_NOT_PORTABLE"):
        LightdashAdapter(expression_dialect="ANSI_SQL").parse(write_native(tmp_path, "lightdash"))


@pytest.mark.parametrize("document", [{}, {"version": "0.2.0.dev0", "datasets": []}])
def test_empty_upstream_success_is_rejected(tmp_path, monkeypatch, document):
    mock_cli(monkeypatch, document=document)
    with pytest.raises(OfficialConverterError, match="no executable datasets"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma"))


def test_silent_member_loss_is_rejected(tmp_path, monkeypatch):
    document = copy.deepcopy(OSSIE)
    document["metrics"] = []
    mock_cli(monkeypatch, document=document)
    with pytest.raises(OfficialConverterError, match="member counts"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma"))


def test_runtime_extension_output_is_rejected(tmp_path, monkeypatch):
    document = copy.deepcopy(OSSIE)
    document["custom_extensions"] = [{"vendor_name": "SQLCTX", "data": "{}"}]
    mock_cli(monkeypatch, document=document)
    with pytest.raises(OfficialConverterError, match="runtime extensions"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma"))


def test_timeout_and_process_failure_are_actionable(tmp_path, monkeypatch):
    source = write_native(tmp_path, "sigma")
    mock_cli(monkeypatch, returncode=2, stderr="bad syntax")
    with pytest.warns(UserWarning), pytest.raises(OfficialConverterError, match="exit 2.*bad syntax"):
        SigmaAdapter().parse(source)

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr("sqlctx.adapters.official.subprocess.run", timeout)
    with pytest.raises(OfficialConverterError, match="60s timeout"):
        SigmaAdapter().parse(source)


def test_export_requires_explicit_actual_dialect(tmp_path):
    with pytest.raises(OfficialConverterError, match="expression-dialect"):
        SigmaAdapter().export(graph(), tmp_path / "result.json")
    with pytest.raises(OfficialConverterError, match="does not relabel"):
        SigmaAdapter(expression_dialect="SNOWFLAKE").export(graph(), tmp_path / "result.json")


@pytest.mark.parametrize("adapter_type", [SigmaAdapter, LightdashAdapter])
@pytest.mark.parametrize("version,revision", [("0.3.0.dev0", "172a3e5"), ("0.2.0.dev0", "aaa49bc")])
def test_export_rejects_mismatched_schema_revision_before_cli(tmp_path, monkeypatch, adapter_type, version, revision):
    calls = mock_cli(monkeypatch)
    adapter = adapter_type(expression_dialect="ANSI_SQL", schema_version=version, schema_revision=revision)
    with capture_export_report() as report, pytest.raises(ValueError, match="schema revision"):
        adapter.export(graph(), tmp_path / "result")
    assert report.readiness == "blocked"
    assert not calls
    assert not (tmp_path / "result").exists()


def test_runtime_only_graph_refused_without_touching_destination(tmp_path, monkeypatch):
    source = graph()
    source.models["orders"].invariant_filters = ["region = 'private'"]
    calls = mock_cli(monkeypatch)
    destination = tmp_path / "result.json"
    destination.write_text("keep me")
    with capture_export_report() as report, pytest.raises(OssieSynthesisError):
        SigmaAdapter(expression_dialect="ANSI_SQL").export(source, destination)
    assert report.readiness == "blocked"
    assert destination.read_text() == "keep me"
    assert not calls


@pytest.mark.parametrize("vendor,adapter_type", [("lightdash", LightdashAdapter), ("sigma", SigmaAdapter)])
def test_real_offline_cli_import_export_and_query(tmp_path, vendor, adapter_type):
    executable = os.environ.get(f"SQLCTX_TEST_{vendor.upper()}_CLI") or shutil.which(f"ossie-{vendor}")
    if not executable:
        pytest.skip(f"Install official ossie-{vendor} or set SQLCTX_TEST_{vendor.upper()}_CLI")
    adapter = adapter_type(executable=executable, expression_dialect="ANSI_SQL")
    imported = adapter.parse(write_native(tmp_path, vendor))
    assert len(imported.models) == 1
    assert len(imported.models["orders"].dimensions) == 3
    assert len(imported.models["orders"].metrics) + len(imported.metrics) == 1
    layer = SemanticLayer()
    for model in imported.models.values():
        layer.add_model(model)
    for metric in imported.metrics.values():
        layer.add_metric(metric)
    layer.adapter.execute("CREATE TABLE orders (id INTEGER, region VARCHAR, amount DECIMAL(12,2))")
    layer.adapter.execute("INSERT INTO orders VALUES (1, 'west', 10), (2, 'west', 25), (3, 'east', 7)")
    metric_name = next(iter(imported.metrics), None)
    if metric_name is None:
        metric_name = "orders." + imported.models["orders"].metrics[0].name
    rows = layer.query(metrics=[metric_name], dimensions=["orders.region"]).fetchall()
    assert sorted((row[0], float(row[1])) for row in rows) == [("east", 7), ("west", 35)]
    for label, source_graph in (("native", imported), ("sqlctx", graph())):
        destination = tmp_path / (f"{label}.json" if vendor == "sigma" else label)
        with capture_export_report() as report:
            adapter.export(source_graph, destination)
        assert report.readiness != "blocked"
        exported_graph = adapter.parse(destination)
        assert len(exported_graph.models) == 1
        assert len(exported_graph.models["orders"].dimensions) == 3
        assert len(exported_graph.models["orders"].metrics) + len(exported_graph.metrics) == 1
        exported_layer = SemanticLayer()
        for model in exported_graph.models.values():
            exported_layer.add_model(model)
        for metric in exported_graph.metrics.values():
            exported_layer.add_metric(metric)
        exported_layer.adapter.execute("CREATE TABLE orders (id INTEGER, region VARCHAR, amount DECIMAL(12,2))")
        exported_layer.adapter.execute("INSERT INTO orders VALUES (1, 'west', 10), (2, 'west', 25), (3, 'east', 7)")
        exported_metric = next(iter(exported_graph.metrics), None)
        if exported_metric is None:
            exported_metric = "orders." + exported_graph.models["orders"].metrics[0].name
        exported_rows = exported_layer.query(metrics=[exported_metric], dimensions=["orders.region"]).fetchall()
        assert sorted((row[0], float(row[1])) for row in exported_rows) == [("east", 7), ("west", 35)]


def test_missing_output_file_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr("sqlctx.adapters.official.shutil.which", lambda _: "/mock/official-cli")
    monkeypatch.setattr(
        "sqlctx.adapters.official.subprocess.run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, "", ""),
    )
    with pytest.raises(OfficialConverterError, match="no nonempty output"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma"))


def test_export_warning_does_not_replace_existing_output(tmp_path, monkeypatch):
    mock_cli(monkeypatch, stderr="[WARNING] CROSS_DATASET_METRIC_DROPPED: revenue — dropped")
    destination = tmp_path / "existing.json"
    destination.write_text("original")
    with (
        capture_export_report() as report,
        pytest.warns(UserWarning),
        pytest.raises(OfficialConverterError, match="CROSS_DATASET"),
    ):
        SigmaAdapter(expression_dialect="ANSI_SQL").export(graph(), destination)
    assert report.readiness == "blocked"
    assert destination.read_text() == "original"


@pytest.mark.parametrize("version,key", [("0.2.0.dev0", "dialects"), ("0.3.0.dev0", "nonportable_dialects")])
def test_sigma_logical_binding_preserves_physical_sql_and_string_literals(version, key):
    document = copy.deepcopy(OSSIE)
    document["version"] = version
    for member in document["datasets"][0]["fields"] + document["metrics"]:
        member["expression"][key] = member["expression"].pop("dialects")
    document["datasets"][0]["fields"][2]["expression"][key][0]["expression"] = '"physicalAmount"'
    document["metrics"][0]["expression"][key][0]["expression"] = (
        """SUM(CASE WHEN "orders"."region" = 'orders.amount' THEN "orders"."amount" ELSE 0 END)"""
    )
    SigmaAdapter._bind_sigma_metric_references(document)
    metric = document["metrics"][0]["expression"][key][0]["expression"]
    assert '"ORDERS"."AMOUNT"' in metric
    assert "'orders.amount'" in metric
    assert document["datasets"][0]["fields"][2]["expression"][key][0]["expression"] == '"physicalAmount"'


def sigma_with_join():
    document = copy.deepcopy(SIGMA)
    source = document["pages"][0]["elements"][0]
    target = copy.deepcopy(source)
    target.update(id="customers", name="customers", metrics=[], uniqueKeys=["id", "amount"])
    target["source"]["path"] = ["customers"]
    source["relationships"] = [
        {
            "id": "join",
            "name": "orders_customers",
            "targetElementId": "customers",
            "relationshipType": "N:1",
            "keys": [
                {"sourceColumnId": "id", "targetColumnId": "id"},
                {"sourceColumnId": "amount", "targetColumnId": "amount"},
            ],
        }
    ]
    document["pages"][0]["elements"].append(target)
    return document


@pytest.mark.parametrize(
    "key,value", [("targetColumnId", None), ("sourceColumnId", ""), ("sourceColumnId", "inode-x/raw")]
)
def test_sigma_composite_join_requires_every_modeled_key_before_cli(tmp_path, monkeypatch, key, value):
    document = sigma_with_join()
    pair = document["pages"][0]["elements"][0]["relationships"][0]["keys"][1]
    if value is None:
        pair.pop(key)
    else:
        pair[key] = value
    calls = mock_cli(monkeypatch)
    with pytest.raises(OfficialConverterError, match=key):
        SigmaAdapter().parse(write_native(tmp_path, "sigma", document))
    assert not calls


@pytest.mark.parametrize("changed_targets", [["id"], ["amount", "id"]])
def test_sigma_silent_composite_join_change_is_rejected(tmp_path, monkeypatch, changed_targets):
    document = copy.deepcopy(OSSIE)
    target = copy.deepcopy(document["datasets"][0])
    target.update(name="customers", source="customers", primary_key=["id", "amount"])
    document["datasets"].append(target)
    document["relationships"] = [
        {
            "name": "orders_customers",
            "from": "orders",
            "to": "customers",
            "from_columns": ["id", "amount"][: len(changed_targets)],
            "to_columns": changed_targets,
        }
    ]
    mock_cli(monkeypatch, document=document)
    with pytest.raises(OfficialConverterError, match="ordered key pairs"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma", sigma_with_join()))


def test_sigma_separate_connections_are_not_flattened(tmp_path, monkeypatch):
    document = sigma_with_join()
    document["pages"][0]["elements"][1]["source"]["connectionId"] = "other-warehouse"
    calls = mock_cli(monkeypatch)
    with pytest.raises(OfficialConverterError, match="connectionId"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma", document))
    assert not calls


def test_malformed_warning_is_not_hidden_by_safe_warning(tmp_path, monkeypatch):
    mock_cli(monkeypatch, stderr="[WARNING] OPAQUE_DATATYPE: id — type unknown\n[WARNING] NEW-CODE: semantic loss")
    with pytest.warns(UserWarning), pytest.raises(OfficialConverterError, match="UNRECOGNIZED_WARNING"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma"))


def test_lightdash_extra_join_predicate_is_rejected_before_cli(tmp_path, monkeypatch):
    document = copy.deepcopy(LIGHTDASH)
    document["joins"] = [{"join": "customers", "sql_on": "${orders.id} = ${customers.id} AND ${orders.amount} > 0"}]
    calls = mock_cli(monkeypatch)
    with pytest.raises(OfficialConverterError, match="direct equality join pairs"):
        LightdashAdapter(expression_dialect="ANSI_SQL").parse(write_native(tmp_path, "lightdash", document))
    assert not calls


def test_lightdash_stages_authored_models_only(tmp_path, monkeypatch):
    models = tmp_path / "lightdash" / "models"
    models.mkdir(parents=True)
    write_native(models, "lightdash")
    for folder in ("target", "dbt_packages", ".venv", "node_modules", "lightdash/logs"):
        generated = tmp_path / folder
        generated.mkdir(parents=True)
        (generated / "example.yaml").write_text("models: []")
    mock_cli(monkeypatch)
    adapter = LightdashAdapter(expression_dialect="ANSI_SQL")
    assert list(adapter.parse(tmp_path).models) == ["orders"]
    with pytest.raises(OfficialConverterError, match="models"):
        adapter.parse(tmp_path / "target" / "example.yaml")


@pytest.mark.parametrize("intervals", [0, True, ["DAY", "MONTH"]])
def test_lightdash_rejects_invalid_or_custom_intervals(tmp_path, monkeypatch, intervals):
    source = copy.deepcopy(LIGHTDASH)
    source["dimensions"][0]["time_intervals"] = intervals
    calls = mock_cli(monkeypatch)
    with pytest.raises(OfficialConverterError, match="time_intervals"):
        LightdashAdapter(expression_dialect="ANSI_SQL").parse(write_native(tmp_path, "lightdash", source))
    assert not calls


def test_lightdash_rejects_nonboolean_metric_visibility(tmp_path, monkeypatch):
    source = copy.deepcopy(LIGHTDASH)
    source["dimensions"][2]["metrics"]["revenue"]["hidden"] = "false"
    calls = mock_cli(monkeypatch)
    with pytest.raises(OfficialConverterError, match="hidden"):
        LightdashAdapter(expression_dialect="ANSI_SQL").parse(write_native(tmp_path, "lightdash", source))
    assert not calls


def test_lightdash_rejects_unsupported_cardinality_before_conversion(tmp_path, monkeypatch):
    source = copy.deepcopy(LIGHTDASH)
    source["joins"] = [
        {"join": "customers", "relationship": "many-to-many", "sql_on": "${orders.id} = ${customers.id}"}
    ]
    calls = mock_cli(monkeypatch)
    with pytest.raises(OfficialConverterError, match="cardinality"):
        LightdashAdapter(expression_dialect="ANSI_SQL").parse(write_native(tmp_path, "lightdash", source))
    assert not calls


def test_lightdash_rejects_silent_cardinality_change(tmp_path, monkeypatch):
    source = copy.deepcopy(LIGHTDASH)
    source["joins"] = [{"join": "customers", "relationship": "one-to-one", "sql_on": "${orders.id} = ${customers.id}"}]
    write_native(tmp_path, "lightdash", source)
    customers = dict(LIGHTDASH, name="customers", sql_from="customers", dimensions=LIGHTDASH["dimensions"][:1])
    (tmp_path / "customers.yml").write_text(yaml.safe_dump(customers))
    document = copy.deepcopy(OSSIE)
    orders = document["datasets"][0]
    document["datasets"].append(dict(orders, name="customers", source="customers", fields=orders["fields"][:1]))
    document["relationships"] = [
        {"name": "link", "from": "orders", "to": "customers", "from_columns": ["id"], "to_columns": ["id"]}
    ]
    mock_cli(monkeypatch, document=document)
    with pytest.raises(OfficialConverterError, match="changed relationship"):
        LightdashAdapter(expression_dialect="ANSI_SQL").parse(tmp_path)


@pytest.mark.parametrize("key", [False, 0, [], ["id", "id"], ["id", 0]])
def test_lightdash_malformed_key_cannot_disappear(tmp_path, monkeypatch, key):
    calls = mock_cli(monkeypatch)
    native = dict(LIGHTDASH, primary_key=key)
    with pytest.raises(OfficialConverterError, match="primary_key"):
        LightdashAdapter(expression_dialect="ANSI_SQL").parse(write_native(tmp_path, "lightdash", native))
    assert not calls


@pytest.mark.parametrize("scope", ["dimension", "metric"])
def test_lightdash_invalid_sql_does_not_fall_back_to_implicit_column(tmp_path, monkeypatch, scope):
    calls = mock_cli(monkeypatch)
    native = copy.deepcopy(LIGHTDASH)
    dimension = native["dimensions"][2]
    member = dimension if scope == "dimension" else dimension["metrics"]["revenue"]
    member["sql"] = False
    with pytest.raises(OfficialConverterError, match=f"nonempty {scope} SQL"):
        LightdashAdapter(expression_dialect="ANSI_SQL").parse(write_native(tmp_path, "lightdash", native))
    assert not calls


@pytest.mark.parametrize("change", [{"source": "other_table"}, {"primary_key": ["amount"]}])
def test_lightdash_silent_source_or_key_change_is_rejected(tmp_path, monkeypatch, change):
    document = copy.deepcopy(OSSIE)
    document["datasets"][0].update(change)
    mock_cli(monkeypatch, document=document)
    with pytest.raises(OfficialConverterError, match="Lightdash converter changed"):
        LightdashAdapter(expression_dialect="ANSI_SQL").parse(write_native(tmp_path, "lightdash"))


def test_export_invalid_target_key_ids_never_publish(tmp_path, monkeypatch):
    from sqlctx.core.relationship import Relationship

    source_graph = graph()
    target = source_graph.models["orders"].model_copy(deep=True)
    target.name = "customers"
    target.table = "customers"
    target.metrics = []
    target.primary_key = ["id", "amount"]
    source_graph.add_model(target)
    source_graph.models["orders"].relationships = [
        Relationship(
            name="customers",
            edge_id="orders_customers",
            type="many_to_one",
            foreign_key=["id", "amount"],
            primary_key=["id", "amount"],
        )
    ]
    native = sigma_with_join()
    for column in native["pages"][0]["elements"][1]["columns"]:
        column["id"] = "target_" + column["id"]
    # Older converter builds reused the source field IDs for the target.
    monkeypatch.setattr("sqlctx.adapters.official.shutil.which", lambda _: "/mock/official-cli")

    def run(argv, **kwargs):
        Path(argv[argv.index("-o") + 1]).write_text(json.dumps(native))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("sqlctx.adapters.official.subprocess.run", run)
    destination = tmp_path / "native.json"
    destination.write_text("original")
    with pytest.raises(OfficialConverterError, match="targetColumnId"):
        SigmaAdapter(expression_dialect="ANSI_SQL").export(source_graph, destination)
    assert destination.read_text() == "original"


def real_adapter(vendor):
    executable = os.environ.get(f"SQLCTX_TEST_{vendor.upper()}_CLI") or shutil.which(f"ossie-{vendor}")
    if not executable:
        pytest.skip(f"Install official ossie-{vendor} or set SQLCTX_TEST_{vendor.upper()}_CLI")
    adapter_type = SigmaAdapter if vendor == "sigma" else LightdashAdapter
    return adapter_type(executable=executable, expression_dialect="ANSI_SQL")


def test_real_lightdash_time_role_and_visibility_roundtrip(tmp_path):
    source = tmp_path / "orders.yml"
    source.write_text(
        """type: model
name: orders
sql_from: orders
dimensions:
  - name: created_on
    type: date
    time_intervals: OFF
  - name: archived_on
    type: date
    time_intervals: OFF
    hidden: true
  - name: region
    type: string
  - name: amount
    type: number
    hidden: true
    metrics:
      revenue:
        type: sum
        hidden: true
"""
    )
    adapter = real_adapter("lightdash")
    graph = adapter.parse(source)
    created_on = graph.models["orders"].get_dimension("created_on")
    assert created_on.type == "categorical"
    assert created_on.declared_is_time is False
    assert graph.models["orders"].get_dimension("archived_on").declared_is_time is False
    assert graph.metrics["orders_revenue"].metadata["ossie_extended_metadata"]["hidden"] is True
    destination = tmp_path / "project"
    adapter.export(graph, destination)
    exported = yaml.safe_load((destination / "lightdash/models/orders.yml").read_text())
    dimensions = {item["name"]: item for item in exported["dimensions"]}
    assert dimensions["created_on"]["time_intervals"] == "OFF"
    assert dimensions["archived_on"]["time_intervals"] == "OFF"
    assert dimensions["archived_on"]["hidden"] is True
    assert not dimensions["region"].get("hidden", False)
    assert dimensions["amount"]["hidden"] is True
    assert dimensions["amount"]["metrics"]["revenue"]["hidden"] is True


@pytest.mark.parametrize("dialect", ["OSSIE_SQL_2026", "DUCKDB", "BIGQUERY"])
def test_real_lightdash_portable_and_warehouse_dialects(tmp_path, dialect):
    adapter = real_adapter("lightdash")
    adapter.expression_dialect = dialect
    project = tmp_path / "project"
    adapter.export(graph(), project)
    imported = adapter.parse(project)
    assert imported.metrics["orders_revenue"].metadata["ossie_expression_dialect"] == dialect


@pytest.mark.parametrize("nested", [False, True])
def test_real_lightdash_raw_metric_stays_distinct_from_renamed_dimension(tmp_path, nested):
    adapter = real_adapter("lightdash")
    source = copy.deepcopy(LIGHTDASH)
    source["dimensions"][2]["sql"] = "${TABLE}.raw_amount"
    owner = source["dimensions"][2] if nested else source
    owner.setdefault("metrics", {})["raw_revenue"] = {"type": "sum", "sql": "${TABLE}.amount", "hidden": True}
    imported = adapter.parse(write_native(tmp_path, "lightdash", source))
    destination = tmp_path / "export"
    adapter.export(imported, destination)
    for graph in (imported, adapter.parse(destination)):
        layer = SemanticLayer()
        layer.add_model(graph.models["orders"])
        for metric in graph.metrics.values():
            layer.add_metric(metric)
        layer.adapter.execute("create table orders(id int, region varchar, amount int, raw_amount int)")
        layer.adapter.execute("insert into orders values (1, 'west', 100, 20)")
        raw = next(key for key in graph.metrics if key.endswith("orders_raw_revenue"))
        assert graph.metrics[raw].metadata["ossie_extended_metadata"]["hidden"] is True
        assert layer.query(metrics=["orders_revenue", raw]).fetchall() == [(20, 100)]


def test_real_lightdash_logical_and_bare_physical_metric_inputs_roundtrip(tmp_path):
    adapter = real_adapter("lightdash")
    source = copy.deepcopy(LIGHTDASH)
    source["dimensions"][2]["sql"] = "${TABLE}.raw_amount"
    source["metrics"] = {
        "logical": {"type": "sum", "sql": "${amount} * 2"},
        "physical": {"type": "sum", "sql": "amount * 2"},
    }
    imported = adapter.parse(write_native(tmp_path, "lightdash", source))
    destination = tmp_path / "export"
    adapter.export(imported, destination)
    for graph in (imported, adapter.parse(destination)):
        layer = SemanticLayer()
        layer.add_model(graph.models["orders"])
        for metric in graph.metrics.values():
            layer.add_metric(metric)
        layer.adapter.execute("create table orders as select 1 id, 'west' region, 100 amount, 10 raw_amount")
        physical = next(name for name in graph.metrics if name.endswith("orders_physical"))
        assert layer.query(metrics=["orders_logical", physical]).fetchall() == [(20, 200)]


def test_lightdash_legacy_metric_shadowing_is_rejected(tmp_path, monkeypatch):
    source = copy.deepcopy(LIGHTDASH)
    source["dimensions"][2]["sql"] = "${TABLE}.raw_amount"
    source["dimensions"][2]["metrics"]["revenue"]["sql"] = "${TABLE}.amount"
    document = copy.deepcopy(OSSIE)
    document["datasets"][0]["fields"][2]["expression"]["dialects"][0]["expression"] = "orders.raw_amount"
    mock_cli(monkeypatch, document=document)
    with pytest.raises(OfficialConverterError, match="physical metric SQL"):
        LightdashAdapter(expression_dialect="ANSI_SQL").parse(write_native(tmp_path, "lightdash", source))


@pytest.mark.parametrize("cardinality", ["many-to-one", "one-to-many", "one-to-one"])
def test_real_lightdash_composite_join_cardinality_roundtrip(tmp_path, cardinality):
    adapter = real_adapter("lightdash")
    source = tmp_path / "source"
    source.mkdir()
    orders = copy.deepcopy(LIGHTDASH)
    orders["primary_key"] = "id" if cardinality == "many-to-one" else ["region", "amount"]
    orders["joins"] = [
        {
            "join": "customers",
            "sql_on": "${orders.region} = ${customers.zone} AND ${customers.code} = ${orders.amount}",
            "relationship": cardinality,
        }
    ]
    customers = {
        "type": "model",
        "name": "customers",
        "sql_from": "customers",
        "primary_key": "id" if cardinality == "one-to-many" else ["zone", "code"],
        "dimensions": [
            {"name": "zone", "type": "string"},
            {"name": "code", "type": "number"},
            {"name": "id", "type": "number"},
        ],
    }
    write_native(source, "lightdash", orders)
    (source / "customers.yml").write_text(yaml.safe_dump(customers))
    graph = adapter.parse(source)
    edge = graph.models["orders"].relationships[0]
    assert edge.type == cardinality.replace("-", "_")
    assert edge.foreign_key_columns == (["region", "amount"] if cardinality == "many-to-one" else ["zone", "code"])
    result = tmp_path / "project"
    adapter.export(graph, result)
    exported = yaml.safe_load((result / "lightdash/models/orders.yml").read_text())
    assert exported["joins"] == [
        {
            "join": "customers",
            "sql_on": "${orders.region} = ${customers.zone} AND ${orders.amount} = ${customers.code}",
            "relationship": cardinality,
        }
    ]


@pytest.mark.parametrize("vendor", ["lightdash", "sigma"])
def test_real_calculated_field_reference_cannot_bind_to_physical_collision(tmp_path, vendor):
    # In native semantics revenue is 20 for raw_amount=10. An unexpanded
    # sibling reference would instead read amount=100, producing 200.
    if vendor == "lightdash":
        native = {
            "type": "model",
            "name": "orders",
            "sql_from": "orders",
            "dimensions": [
                {"name": "amount", "type": "number", "sql": "${TABLE}.raw_amount"},
                {
                    "name": "doubled",
                    "type": "number",
                    "sql": "${amount} * 2",
                    "metrics": {"revenue": {"type": "sum"}},
                },
            ],
        }
        with pytest.raises(OfficialConverterError, match="calculated-field references"):
            real_adapter(vendor).parse(write_native(tmp_path, vendor, native))
        return
    native = copy.deepcopy(SIGMA)
    element = native["pages"][0]["elements"][0]
    element["columns"] = [
        {"id": "id", "name": "id", "formula": "[id]"},
        {"id": "amount", "name": "amount", "formula": "[orders/raw_amount]"},
        {"id": "alias", "name": "alias", "formula": "[amount]"},
        {"id": "doubled", "name": "doubled", "formula": "[alias] * 2"},
    ]
    element["metrics"][0]["formula"] = "Sum([doubled])"
    adapter = real_adapter(vendor)
    imported = adapter.parse(write_native(tmp_path, vendor, native))
    destination = tmp_path / "calculated.json"
    adapter.export(imported, destination)
    for model in (imported, adapter.parse(destination)):
        layer = SemanticLayer()
        layer.add_model(model.models["orders"])
        for metric in model.metrics.values():
            layer.add_metric(metric)
        layer.adapter.execute("CREATE TABLE orders AS SELECT 1 AS id, 10 AS raw_amount, 100 AS amount, 1000 AS alias")
        assert layer.query(metrics=list(model.metrics)).fetchall() == [(20,)]


@pytest.mark.parametrize("vendor", ["lightdash", "sigma"])
def test_real_explicit_physical_reference_preserves_renamed_column(tmp_path, vendor):
    native = copy.deepcopy(SIGMA if vendor == "sigma" else LIGHTDASH)
    if vendor == "sigma":
        native["pages"][0]["elements"][0]["columns"][2]["formula"] = "[raw_amount]"
    else:
        native["dimensions"][2]["sql"] = "${TABLE}.raw_amount * 2"
    imported = real_adapter(vendor).parse(write_native(tmp_path, vendor, native))
    layer = SemanticLayer()
    for model in imported.models.values():
        layer.add_model(model)
    for metric in imported.metrics.values():
        layer.add_metric(metric)
    layer.adapter.execute("CREATE TABLE orders(id INT, region VARCHAR, raw_amount INT, amount INT)")
    layer.adapter.execute("INSERT INTO orders VALUES(1, 'west', 10, 100)")
    assert layer.query(metrics=list(imported.metrics)).fetchall() == [(10 if vendor == "sigma" else 20,)]


def test_sigma_legacy_converter_unexpanded_sibling_reference_is_rejected(tmp_path, monkeypatch):
    native = copy.deepcopy(SIGMA)
    element = native["pages"][0]["elements"][0]
    element["columns"][2]["formula"] = "[raw_amount]"
    element["columns"].append({"id": "alias", "name": "alias", "formula": "[amount]"})
    document = copy.deepcopy(OSSIE)
    fields = document["datasets"][0]["fields"]
    fields[2]["expression"]["dialects"][0]["expression"] = "raw_amount"
    fields.append({"name": "alias", "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "amount"}]}})
    mock_cli(monkeypatch, document=document)
    with pytest.raises(OfficialConverterError, match="changed physical references for orders.alias"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma", native))


def test_sigma_legacy_converter_cannot_omit_calculation_even_with_same_physical_inputs(tmp_path, monkeypatch):
    native = copy.deepcopy(SIGMA)
    element = native["pages"][0]["elements"][0]
    element["columns"][2]["formula"] = "[orders/amount] * 2"
    element["columns"].append({"id": "alias", "name": "alias", "formula": "[amount]"})
    document = copy.deepcopy(OSSIE)
    fields = document["datasets"][0]["fields"]
    fields[2]["expression"]["dialects"][0]["expression"] = "amount * 2"
    fields.append({"name": "alias", "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "amount"}]}})
    mock_cli(monkeypatch, document=document)
    with pytest.raises(OfficialConverterError, match="sibling references require"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma", native))


@pytest.mark.parametrize("formula", ["Sum([orders/amount])", "Sum([other/amount])", "Sum([raw_amount])"])
def test_sigma_metric_cannot_rebind_source_names_as_modeled_columns(tmp_path, monkeypatch, formula):
    native = copy.deepcopy(SIGMA)
    element = native["pages"][0]["elements"][0]
    element["columns"][2]["formula"] = "[orders/raw_amount]"
    element["metrics"][0]["formula"] = formula
    calls = mock_cli(monkeypatch)
    with pytest.raises(OfficialConverterError, match="unqualified modeled column"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma", native))
    assert not calls


@pytest.mark.parametrize(
    "predicate", ['Contains([region], "_")', 'StartsWith([region], "%")', "EndsWith([region], [region])"]
)
@pytest.mark.parametrize("kind", ["columns", "metrics"])
def test_real_sigma_literal_search_does_not_become_pattern_matching(tmp_path, kind, predicate):
    native = copy.deepcopy(SIGMA)
    element = native["pages"][0]["elements"][0]
    formula = f"If({predicate}, 1, 0)"
    element[kind][-1]["formula"] = f"Sum({formula})" if kind == "metrics" else formula
    with pytest.raises(OfficialConverterError, match="SQL LIKE"):
        real_adapter("sigma").parse(write_native(tmp_path, "sigma", native))


@pytest.mark.parametrize(
    "formula,reason",
    [
        ('StartsWith([region], "%" & "b")', "SQL LIKE"),
        ('EndsWith([region], "b" & "%")', "SQL LIKE"),
        ("Right([region], 1 + 1)", "SUBSTRING"),
    ],
)
def test_sigma_rejects_unsafe_substring_arguments_before_conversion(tmp_path, monkeypatch, formula, reason):
    native = copy.deepcopy(SIGMA)
    native["pages"][0]["elements"][0]["columns"][-1]["formula"] = formula
    calls = mock_cli(monkeypatch)
    with pytest.raises(OfficialConverterError, match=reason):
        SigmaAdapter().parse(write_native(tmp_path, "sigma", native))
    assert not calls


@pytest.mark.parametrize(
    "column,metric,expected",
    [
        ("[orders/amount] / [id]", "Sum([amount])", None),
        ("[orders/amount]", "Sum([amount]) / Sum([id])", None),
        ('If(IsNull([region] = "west" AND [id] = 0), 1, 0)', "Sum([amount])", 1),
        ('If(IsNotNull([region] = "west" AND [id] = 0), 1, 0)', "Sum([amount])", 0),
    ],
)
def test_real_sigma_null_semantics_roundtrip(tmp_path, column, metric, expected):
    adapter = real_adapter("sigma")
    native = copy.deepcopy(SIGMA)
    element = native["pages"][0]["elements"][0]
    element["columns"][-1]["formula"] = column
    element["metrics"][0]["formula"] = metric
    imported = adapter.parse(write_native(tmp_path, "sigma", native))
    destination = tmp_path / "export.json"
    adapter.export(imported, destination)
    for graph in (imported, adapter.parse(destination)):
        layer = SemanticLayer()
        layer.add_model(graph.models["orders"])
        for measure in graph.metrics.values():
            layer.add_metric(measure)
        layer.adapter.execute("create table orders as select 0 id, NULL::varchar region, 10 amount")
        assert layer.query(metrics=list(graph.metrics)).fetchall() == [(expected,)]


def test_sigma_metric_division_preserves_nonzero_rows_and_skips_zero_divisors(tmp_path, monkeypatch):
    native = copy.deepcopy(SIGMA)
    element = native["pages"][0]["elements"][0]
    element["metrics"][0]["formula"] = "Sum([amount] / [id])"
    document = copy.deepcopy(OSSIE)
    document["metrics"][0]["expression"]["dialects"][0]["expression"] = "SUM(orders.amount / orders.id)"
    mock_cli(monkeypatch, document=document)
    graph = SigmaAdapter().parse(write_native(tmp_path, "sigma", native))
    layer = SemanticLayer()
    layer.add_model(graph.models["orders"])
    for metric in graph.metrics.values():
        layer.add_metric(metric)
    layer.adapter.execute("create table orders as select * from (values (0, 10), (2, 9)) t(id, amount)")
    assert layer.query(metrics=list(graph.metrics)).fetchall() == [(4.5,)]


def test_real_sigma_simple_substring_search_executes(tmp_path):
    native = copy.deepcopy(SIGMA)
    element = native["pages"][0]["elements"][0]
    element["columns"][-1]["formula"] = 'If(Contains([region], "es"), 1, 0)'
    graph = real_adapter("sigma").parse(write_native(tmp_path, "sigma", native))
    layer = SemanticLayer()
    layer.add_model(graph.models["orders"])
    for metric in graph.metrics.values():
        layer.add_metric(metric)
    layer.adapter.execute("create table orders as select * from (values (1, 'west'), (2, 'east')) t(id, region)")
    assert layer.query(metrics=list(graph.metrics)).fetchall() == [(1,)]


@pytest.mark.parametrize("formula", ['DateDiff([start], [end], "day")', 'DateAdd([start], 1, "day")'])
def test_real_sigma_non_native_date_argument_order_is_rejected(tmp_path, formula):
    native = copy.deepcopy(SIGMA)
    native["pages"][0]["elements"][0]["columns"][-1]["formula"] = formula
    with pytest.raises(OfficialConverterError, match="DateAdd and DateDiff"):
        real_adapter("sigma").parse(write_native(tmp_path, "sigma", native))


@pytest.mark.parametrize("formula", ["[other/amount]", "IfNull([other/amount], 0)", "[orders/other/amount]"])
def test_sigma_columns_cannot_read_other_tables(tmp_path, monkeypatch, formula):
    native = copy.deepcopy(SIGMA)
    native["pages"][0]["elements"][0]["columns"][2]["formula"] = formula
    calls = mock_cli(monkeypatch)
    with pytest.raises(OfficialConverterError, match="own source table"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma", native))
    assert not calls


def test_sigma_cycles_are_rejected_before_conversion(tmp_path, monkeypatch):
    native = copy.deepcopy(SIGMA)
    columns = native["pages"][0]["elements"][0]["columns"]
    columns[2]["formula"] = "[alias] + 2"
    columns.append({"id": "alias", "name": "alias", "formula": "[amount]"})
    calls = mock_cli(monkeypatch)
    with pytest.raises(OfficialConverterError, match="cyclic Sigma"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma", native))
    assert not calls


def test_sigma_changed_cardinality_is_rejected(tmp_path, monkeypatch):
    native = sigma_with_join()
    native["pages"][0]["elements"][0]["relationships"][0]["relationshipType"] = "1:1"
    document = copy.deepcopy(OSSIE)
    document["datasets"].append(dict(document["datasets"][0], name="customers", source="customers"))
    document["relationships"] = [
        {
            "name": "orders_customers",
            "from": "orders",
            "to": "customers",
            "from_columns": ["id", "amount"],
            "to_columns": ["id", "amount"],
        }
    ]
    mock_cli(monkeypatch, document=document)
    with pytest.raises(OfficialConverterError, match="cardinality"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma", native))


def test_sigma_truncated_primary_key_is_rejected(tmp_path, monkeypatch):
    native = copy.deepcopy(SIGMA)
    native["pages"][0]["elements"][0]["uniqueKeys"] = ["id", "amount"]
    mock_cli(monkeypatch)
    with pytest.raises(OfficialConverterError, match="changed primary key"):
        SigmaAdapter().parse(write_native(tmp_path, "sigma", native))


def test_real_sigma_display_hints_and_literal_brackets_do_not_change_inputs(tmp_path):
    native = copy.deepcopy(SIGMA)
    element = native["pages"][0]["elements"][0]
    element.update(folders=[{"id": "f", "name": "Sales", "items": ["amount"]}], order=["f"], visibleAsSource=True)
    element["columns"][0]["hidden"] = True
    element["columns"][2]["formula"] = 'If([region] = "[other/amount]", [orders/amount], 0)'
    element["metrics"][0]["isHighlighted"] = True
    imported = real_adapter("sigma").parse(write_native(tmp_path, "sigma", native))
    layer = SemanticLayer()
    layer.add_model(imported.models["orders"])
    for metric in imported.metrics.values():
        layer.add_metric(metric)
    layer.adapter.execute("CREATE TABLE orders(id INT, region VARCHAR, amount INT)")
    layer.adapter.execute("INSERT INTO orders VALUES(1, '[other/amount]', 10), (2, 'west', 90)")
    assert layer.query(metrics=list(imported.metrics)).fetchall() == [(10,)]


def test_real_sigma_aggregate_column_is_not_a_row_expression(tmp_path):
    native = copy.deepcopy(SIGMA)
    native["pages"][0]["elements"][0]["columns"][2]["formula"] = "Sum([orders/amount])"
    with pytest.raises(OfficialConverterError, match="row-level expression"):
        real_adapter("sigma").parse(write_native(tmp_path, "sigma", native))


@pytest.mark.parametrize("cardinality,kind", [("N:1", "many_to_one"), ("1:N", "one_to_many"), ("1:1", "one_to_one")])
def test_real_sigma_composite_relationships(tmp_path, cardinality, kind):
    native = sigma_with_join()
    orders, customers = native["pages"][0]["elements"]
    orders["relationships"][0]["relationshipType"] = cardinality
    if cardinality != "N:1":
        orders["uniqueKeys"] = ["id", "amount"]
    if cardinality == "1:N":
        customers["uniqueKeys"] = ["id"]
    adapter = real_adapter("sigma")
    graph = adapter.parse(write_native(tmp_path, "sigma", native))
    assert graph.models["orders"].relationships[0].type == kind
    destination = tmp_path / "joined.json"
    adapter.export(graph, destination)
    source, target = json.loads(destination.read_text())["pages"][0]["elements"]
    rel = source["relationships"][0]
    assert rel["targetElementId"] == target["id"]
    assert rel["relationshipType"] == cardinality
    assert rel["keys"] == [
        {"sourceColumnId": source["columns"][i]["id"], "targetColumnId": target["columns"][i]["id"]} for i in (0, 2)
    ]
    assert adapter.parse(destination).models["orders"].relationships[0].type == kind


@pytest.mark.parametrize("path", [["a.b"], ["schema", "a.b"], ["My Orders"], ['"orders"'], [1], [""]])
def test_real_sigma_import_refuses_ambiguous_source_components(tmp_path, path):
    native = copy.deepcopy(SIGMA)
    native["pages"][0]["elements"][0]["source"]["path"] = path
    # ["a.b"] previously executed schema a/table b, not the table named "a.b".
    with pytest.raises(OfficialConverterError, match="source path components"):
        real_adapter("sigma").parse(write_native(tmp_path, "sigma", native))


@pytest.mark.parametrize("table", ['"a.b"', 'schema."a.b"', '"My Orders"', '"orders"'])
def test_real_sigma_export_refuses_corrupted_source_paths_without_publication(tmp_path, table):
    source = graph()
    source.models["orders"].table = table
    destination = tmp_path / "native.json"
    destination.write_text("original")
    with pytest.raises(OfficialConverterError, match="source path components"):
        real_adapter("sigma").export(source, destination)
    assert destination.read_text() == "original"


def test_real_sigma_simple_source_path_roundtrip(tmp_path):
    native = copy.deepcopy(SIGMA)
    native["pages"][0]["elements"][0]["source"]["path"] = ["warehouse", "sales", "orders"]
    adapter = real_adapter("sigma")
    imported = adapter.parse(write_native(tmp_path, "sigma", native))
    assert imported.models["orders"].table == "warehouse.sales.orders"
    destination = tmp_path / "roundtrip.json"
    adapter.export(imported, destination)
    exported = json.loads(destination.read_text())
    assert exported["pages"][0]["elements"][0]["source"]["path"] == ["warehouse", "sales", "orders"]
