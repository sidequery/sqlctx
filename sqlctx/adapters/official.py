"""Opt-in bridges to installed Apache Ossie converter CLIs.

These adapters accept a deliberately narrow native subset. They never install
packages or call a vendor API. Install ``ossie-lightdash`` or ``ossie-sigma`` in
an isolated environment and put its entry point on PATH (or supply executable).
Only selected presentation hints survive projection to the executable graph.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import warnings
from pathlib import Path
from typing import Any

import yaml

from sqlctx.adapters.base import BaseAdapter
from sqlctx.adapters.ossie import OssieAdapter
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import (
    record_export_feature,
    record_export_note,
    record_import_feature,
    record_import_note,
)
from sqlctx.paths import is_within


class OfficialConverterError(ValueError):
    """The installed converter cannot safely complete this conversion."""


_ALLOWED_EXPRESSION_DIALECTS = frozenset(
    {
        "ANSI_SQL",
        "OSSIE_SQL_2026",
        "DUCKDB",
        "SNOWFLAKE",
        "BIGQUERY",
        "DATABRICKS",
        "POSTGRES",
        "POSTGRESQL",
        "TRINO",
        "PRESTO",
        "REDSHIFT",
        "TSQL",
        "MYSQL",
        "CLICKHOUSE",
        "SPARK",
        "SQLITE",
    }
)

_SAFE_CHILD_ENV_KEYS = (
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "SYSTEMROOT",
    "WINDIR",
    "PATHEXT",
    "COMSPEC",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "PYTHONUTF8",
    "PYTHONIOENCODING",
    "NODE_ENV",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
)


def _is_ossie_03(document: dict) -> bool:
    return str(document.get("version") or "").startswith("0.3.")


def _sanitized_path_env(raw_path: str | None = None) -> str:
    value = os.environ.get("PATH", "") if raw_path is None else raw_path
    clean_entries = []
    for entry in value.split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        clean_entries.append(entry)
    return os.pathsep.join(clean_entries)


def _sanitized_child_env() -> dict[str, str]:
    env = {key: os.environ[key] for key in _SAFE_CHILD_ENV_KEYS if key in os.environ}
    env["PATH"] = _sanitized_path_env()
    return env


def _object(value: Any, allowed: set[str], location: str) -> dict:
    if not isinstance(value, dict):
        raise OfficialConverterError(f"{location}: expected an object")
    unknown = set(value) - allowed
    if unknown:
        raise OfficialConverterError(
            f"{location}: unsupported native properties {', '.join(sorted(map(str, unknown)))}; "
            "the official bridge cannot preserve their execution or access semantics"
        )
    return value


def _items(value: Any, location: str, *, nonempty: bool = False) -> list:
    if not isinstance(value, list) or (nonempty and not value):
        raise OfficialConverterError(f"{location}: expected {'a nonempty' if nonempty else 'a'} list")
    return value


def _no_templates(value: Any, location: str) -> None:
    if isinstance(value, str):
        lowered = value.lower()
        if any(token in lowered for token in ("{{", "{%", "${ld.", "${lightdash.")):
            raise OfficialConverterError(f"{location}: templates, parameters and user attributes are unsupported")
    elif isinstance(value, dict):
        for key, child in value.items():
            _no_templates(child, f"{location}/{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _no_templates(child, f"{location}/{index}")


_LIGHTDASH_CARDINALITIES = {
    "many-to-one": "ManyToOne",
    "one-to-many": "OneToMany",
    "one-to-one": "OneToOne",
}


def _lightdash_files(source: Path) -> list[Path]:
    if source.is_symlink():
        raise OfficialConverterError(f"Symlinked Lightdash source path is not allowed: {source}")
    if source.is_file():
        return [source]
    # Match the official project walk before flattening files into the staging directory.
    generated = {
        "target",
        "dbt_packages",
        "logs",
        ".git",
        "node_modules",
        "env",
        "venv",
        ".venv",
        "site-packages",
        "__pycache__",
    }
    files = []
    for root, directories, names in os.walk(source, followlinks=False):
        kept_dirs = []
        for name in directories:
            if name in generated:
                continue
            dir_path = Path(root) / name
            if dir_path.is_symlink() or not is_within(dir_path, source):
                continue
            kept_dirs.append(name)
        directories[:] = kept_dirs
        for name in names:
            path = Path(root) / name
            if path.suffix not in {".yaml", ".yml"}:
                continue
            if path.is_symlink():
                raise OfficialConverterError(f"Symlinked Lightdash file is not allowed: {path}")
            if not is_within(path, source):
                raise OfficialConverterError(f"Lightdash file escapes source directory: {path}")
            if path.is_file():
                files.append(path)
    return sorted(files)


def _preserve_lightdash_visibility(document: dict) -> None:
    """Promote Lightdash visibility hints into Ossie 0.3 presentation metadata."""
    metrics = list(document.get("metrics", []))
    for dataset in document["datasets"]:
        metrics.extend(dataset.get("metrics", []))
        for field in dataset.get("fields", []):
            # The native importer represents hidden dimensions as measure-only fields.
            if field.get("dimension") is None:
                field.setdefault("extended_metadata", {})["hidden"] = True
                # For hidden fields the CLI leaves OFF in the vendor extension.
                # Restore the role independently of the visibility hint.
                for extension in field.get("nonportable_extensions", []):
                    data = extension.get("data")
                    if extension.get("vendor_name") == "LIGHTDASH" and isinstance(data, dict):
                        intervals = data.get("time_intervals")
                        if intervals is False or intervals == "OFF":
                            field["dimension"] = {"is_time": False}
    for metric in metrics:
        for extension in metric.get("nonportable_extensions", []):
            if extension.get("vendor_name") != "LIGHTDASH":
                continue
            data = extension.get("data")
            if isinstance(data, dict) and isinstance(data.get("hidden"), bool):
                metric.setdefault("extended_metadata", {})["hidden"] = data["hidden"]


def _lightdash_calculated_fields(model: dict) -> dict[str, str]:
    return {
        field["name"].casefold(): field["name"]
        for field in model["dimensions"]
        if field.get("sql") and field["sql"] not in (field["name"], "${TABLE}." + field["name"])
    }


def _bind_lightdash_metrics(model: dict, *, exported_dataset: dict | None = None) -> bool:
    """Keep physical and logical column references distinct on both sides of conversion."""
    from sqlglot import exp

    from sqlctx.sql.fragment import parse_sql_fragment

    calculated = _lightdash_calculated_fields(model)
    if not calculated:
        return False
    changed = False
    # Dataset metrics use source.x for physical inputs. Only scope metrics
    # have exclusively logical references. The CLI strips a dataset prefix.
    prefix = model["name"] + "_"
    physical = {item["name"].removeprefix(prefix) for item in (exported_dataset or {}).get("metrics", [])}
    for owner in [model, *model["dimensions"]]:
        for name, metric in owner.get("metrics", {}).items():
            sql = metric.get("sql")
            if not sql or name in physical:
                continue
            tree = parse_sql_fragment(sql, mask_kinds={"placeholder"})
            if tree is None:
                raise OfficialConverterError(f"Cannot resolve calculated column bindings for {model['name']}.{name}")
            edits = []
            for column in tree.find_all(exp.Column):
                field = calculated.get(column.name.casefold())
                if not field:
                    continue
                start = column.this.meta.get("start")
                if start is None or sql.startswith("${", start):
                    continue
                if exported_dataset is None:
                    # A bare input in native SQL reads a warehouse column.
                    if not column.table:
                        edits.append((start, start, "${TABLE}."))
                elif column.table:
                    # The exporter emits ${TABLE}.x even for a logical x
                    # inside e.g. SUM(orders.x * 2). Restore its native name.
                    qualifier = column.args["table"].meta.get("start")
                    if qualifier is not None and sql.startswith("${TABLE}", qualifier):
                        reference = "${" + model["name"] + "." + field + "}"
                        edits.append((qualifier, column.this.meta["end"] + 1, reference))
            for start, end, replacement in sorted(edits, reverse=True):
                sql = sql[:start] + replacement + sql[end:]
            if edits:
                metric["sql"] = sql
                changed = True
    return changed


def _stage_lightdash_metrics(model: dict) -> None:
    _bind_lightdash_metrics(model)
    # The converter only disambiguates ${TABLE}.x from a calculated dimension
    # named x for model metrics. Explicit physical SQL overrides a dimension
    # metric's implicit input, so it is safe to move that definition up.
    for dimension in model["dimensions"]:
        metrics = dimension.get("metrics", {})
        for name, metric in list(metrics.items()):
            sql = metric.get("sql")
            if isinstance(sql, str) and "${TABLE}" in sql.upper():
                model_metrics = model.setdefault("metrics", {})
                if name in model_metrics:
                    raise OfficialConverterError(f"Duplicate Lightdash metric {model['name']}.{name}")
                model_metrics[name] = metrics.pop(name)


def _check_lightdash_conversion(models: list[dict], document: dict) -> None:
    datasets = {item["name"]: item for item in document["datasets"]}
    for model in models:
        name = model["name"]
        dataset = datasets.get(name)
        if not dataset or dataset.get("source") != model["sql_from"].strip():
            raise OfficialConverterError(f"Lightdash converter changed dataset or source for {name}")
        keys = model.get("primary_key", [])
        if isinstance(keys, str):
            keys = [keys]
        if keys != (dataset.get("primary_key") or []):
            raise OfficialConverterError(f"Lightdash converter changed primary key for {name}")
        if document.get("version") == "0.2.0.dev0":
            # Older CLIs always use the logical namespace for ${TABLE} in
            # metrics. In a model with calculated fields that is ambiguous.
            if _lightdash_calculated_fields(model) and any(
                "${TABLE}" in metric.get("sql", "").upper()
                for owner in [model, *model["dimensions"]]
                for metric in owner.get("metrics", {}).values()
            ):
                raise OfficialConverterError(
                    f"Lightdash physical metric SQL on calculated models requires an Ossie 0.3 converter for {name}"
                )


def _check_lightdash(document: Any, location: str) -> None:
    model = _object(
        document,
        {
            "type",
            "name",
            "description",
            "sql_from",
            "primary_key",
            "dimensions",
            "metrics",
            "joins",
            "label",
            "ai_hint",
        },
        location,
    )
    if model.get("type") not in ("model", "model/v1", "model/v1beta"):
        raise OfficialConverterError(f"{location}: only native Lightdash model files are supported, not dbt schemas")
    if not isinstance(model.get("sql_from"), str) or not model["sql_from"].strip():
        raise OfficialConverterError(f"{location}: native model requires sql_from")
    if not isinstance(model.get("name"), str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", model["name"]):
        raise OfficialConverterError(f"{location}: invalid Lightdash model name")
    if "primary_key" in model:
        key = model["primary_key"]
        keys = [key] if isinstance(key, str) else _items(key, f"{location}/primary_key", nonempty=True)
        if any(not isinstance(part, str) or not part.strip() for part in keys) or len(set(keys)) != len(keys):
            raise OfficialConverterError(f"{location}: primary_key requires distinct nonempty column names")
    _no_templates(model, location)

    raw_dimensions = _items(model.get("dimensions"), f"{location}/dimensions", nonempty=True)
    allowed_metric_refs: set[str] = {"TABLE"}
    model_name = model["name"]
    for dimension in raw_dimensions:
        if isinstance(dimension, dict) and isinstance(dimension.get("name"), str) and dimension["name"].strip():
            dim_name = dimension["name"]
            allowed_metric_refs.add(dim_name)
            allowed_metric_refs.add(f"{model_name}.{dim_name}")
            if isinstance(dimension.get("metrics"), dict):
                for metric_name in dimension["metrics"]:
                    allowed_metric_refs.add(metric_name)
                    allowed_metric_refs.add(f"{model_name}.{metric_name}")
    if isinstance(model.get("metrics"), dict):
        for metric_name in model["metrics"]:
            allowed_metric_refs.add(metric_name)
            allowed_metric_refs.add(f"{model_name}.{metric_name}")

    def metrics(value: Any, where: str) -> None:
        if not isinstance(value, dict):
            raise OfficialConverterError(f"{where}: expected named metrics")
        for name, metric in value.items():
            _object(
                metric, {"type", "sql", "description", "label", "ai_hint", "percentile", "hidden"}, f"{where}/{name}"
            )
            if "sql" in metric:
                metric_sql = metric["sql"]
                if not isinstance(metric_sql, str) or not metric_sql.strip():
                    raise OfficialConverterError(f"{where}/{name}: expected nonempty metric SQL")
                for reference in re.findall(r"\$\{([^}]+)\}", metric_sql):
                    if reference not in allowed_metric_refs:
                        raise OfficialConverterError(
                            f"{where}/{name}: unsupported Lightdash reference ${{{reference}}}"
                        )
            if "hidden" in metric and not isinstance(metric["hidden"], bool):
                raise OfficialConverterError(f"{where}/{name}: hidden must be a boolean")

    for index, dimension in enumerate(raw_dimensions):
        field = _object(
            dimension,
            {
                "name",
                "type",
                "sql",
                "description",
                "label",
                "ai_hint",
                "time_intervals",
                "metrics",
                "hidden",
            },
            f"{location}/dimensions/{index}",
        )
        if not isinstance(field.get("name"), str) or not field["name"].strip():
            raise OfficialConverterError(f"{location}/dimensions/{index}: expected a nonempty dimension name")
        # Hidden measure-only dimensions are an official export representation;
        # they are a visibility hint, not a security restriction.
        if "hidden" in field and not isinstance(field["hidden"], bool):
            raise OfficialConverterError(f"{location}/dimensions/{index}: hidden must be a boolean")
        # PyYAML reads an unquoted OFF as False. Reject 0 even though it compares equal.
        intervals = field.get("time_intervals")
        if intervals is not False and intervals not in (None, "OFF"):
            raise OfficialConverterError(f"{location}: custom time_intervals are unsupported")
        # The converter emits dimension references as physical columns instead
        # of expanding the referenced dimension's SQL. Keep physical expressions
        # explicit so a renamed/calculated dimension cannot bind to another
        # warehouse column with the same name.
        sql = field.get("sql", "")
        if "sql" in field and (not isinstance(sql, str) or not sql.strip()):
            raise OfficialConverterError(f"{location}/dimensions/{index}: expected nonempty dimension SQL")
        if any(reference != "TABLE" for reference in re.findall(r"\$\{([^}]+)\}", sql)):
            raise OfficialConverterError(
                f"{location}/dimensions/{index}: calculated-field references are unsupported; "
                "dimension SQL may reference physical columns through ${TABLE} only"
            )
        if "metrics" in field:
            metrics(field["metrics"], f"{location}/dimensions/{index}/metrics")
    if "metrics" in model:
        metrics(model["metrics"], f"{location}/metrics")
    for index, join in enumerate(_items(model.get("joins", []), f"{location}/joins")):
        edge = _object(join, {"join", "sql_on", "relationship"}, f"{location}/joins/{index}")
        if not isinstance(edge.get("join"), str) or not isinstance(edge.get("sql_on"), str):
            raise OfficialConverterError(f"{location}/joins/{index}: join and sql_on must be strings")
        cardinality = edge.get("relationship", "many-to-one")
        if not isinstance(cardinality, str) or cardinality not in _LIGHTDASH_CARDINALITIES:
            raise OfficialConverterError(f"{location}/joins/{index}: unsupported Lightdash join cardinality")


_SIGMA_CARDINALITIES = {"N:1": "ManyToOne", "1:N": "OneToMany", "1:1": "OneToOne"}


def _stage_sigma_formula(formula: str, where: str) -> str:
    """Check native arguments before the converter flattens nested expressions."""
    # Skip strings and field names, including any commas and parentheses inside.
    tokens = r'"(?:[^"]|"")*"|\[[^\[\]]+\]|(?:(\w+)\s*)?\(|[),]'
    calls = []
    last_ifnull = None
    edits = []
    for token in re.finditer(tokens, formula):
        if token[0].endswith("("):
            name = (token[1] or "").casefold()
            if name == "right":
                # The converter computes LENGTH(text) - n + 1 without
                # grouping n, and negative starts count from the end in DuckDB.
                raise OfficialConverterError(f"Sigma Right cannot safely translate to SUBSTRING for {where}")
            calls.append((name, token.start(), token.end()))
        elif calls and token[0] == ",":
            name, _, _ = calls[-1]
            if name in {"contains", "startswith", "endswith"}:
                # A concatenated "%" can be mistaken for a converter-added
                # wildcard once it has been rendered as a SQL LIKE pattern.
                if not re.match(r'\s*"(?:[^"]|"")*"\s*\)', formula[token.end() :]):
                    raise OfficialConverterError(f"Sigma substring search for {where} cannot safely use SQL LIKE")
        elif calls and token[0] == ")":
            name, call_start, start = calls.pop()
            if name == "ifnull":
                last_ifnull = formula[call_start : token.end()]
            if name in {"isnull", "isnotnull"} and formula[start : token.start()].strip() != last_ifnull:
                # Give the argument a function boundary, even if a sibling
                # later expands to a predicate. Otherwise IsNull(a AND b)
                # becomes a AND (b IS NULL). IfNull(x, Null()) is an identity.
                # Reuse an existing IfNull boundary on a round trip.
                edits.extend([(start, "IfNull("), (token.start(), ", Null())")])
    for index, value in sorted(edits, reverse=True):
        formula = formula[:index] + value + formula[index:]
    return formula


def _sigma_references(formula: str) -> list[str]:
    # Sigma strings are double quoted with doubled quote escapes. Brackets
    # inside a literal are text, even when they spell a real field name.
    return [ref for ref in re.findall(r'"(?:[^"]|"")*"|\[([^\[\]]+)\]', formula) if ref]


def _sigma_field_name(column: dict) -> str:
    if column.get("name"):
        return column["name"]
    match = re.fullmatch(r"\[([^\[\]]+)\]", column["formula"].strip())
    return match[1].rsplit("/", 1)[-1] if match else column["id"]


def _sigma_field_sources(element: dict, where: str, *, legacy: bool = False) -> dict[str, set[str]]:
    """Resolve the physical inputs independently of the converter's sibling expansion."""
    from graphlib import CycleError, TopologicalSorter

    columns = element["columns"]
    names = {name.casefold(): name for name in map(_sigma_field_name, columns)}
    if len(names) != len(columns):
        raise OfficialConverterError(f"{where}: ambiguous Sigma column names")
    table = element["source"]["path"][-1]
    inputs: dict[str, set[str]] = {}
    dependencies: dict[str, set[str]] = {}
    for column in columns:
        name = _sigma_field_name(column)
        inputs[name] = set()
        dependencies[name] = set()
        for ref in _sigma_references(column["formula"]):
            qualifier, _, field = ref.rpartition("/")
            if "/" in ref:
                if qualifier != table or not field:
                    raise OfficialConverterError(f"{where}: Sigma reference [{ref}] must name its own source table")
                inputs[name].add(field)
            elif field.casefold() in names and names[field.casefold()] != field:
                raise OfficialConverterError(f"{where}: ambiguous Sigma sibling reference [{field}]")
            elif field.casefold() in names and field != name:
                if legacy:
                    # A v0.2 converter can emit [amount] instead of expanding
                    # [orders/amount] * 2. Both have the same physical inputs.
                    raise OfficialConverterError(
                        f"Legacy Sigma converter may have changed physical references for {where}.{name}; "
                        "sibling references require an Ossie 0.3 converter"
                    )
                dependencies[name].add(field)
            else:
                inputs[name].add(field)
    try:
        for name in TopologicalSorter(dependencies).static_order():
            for dependency in dependencies[name]:
                inputs[name].update(inputs[dependency])
    except CycleError as exc:
        raise OfficialConverterError(f"{where}: cyclic Sigma column references") from exc
    return inputs


def _sigma_sql_tree(sql: str, where: str):
    import sqlglot
    from sqlglot import exp

    try:
        tree = sqlglot.parse_one(sql)
    except sqlglot.errors.SqlglotError as exc:
        raise OfficialConverterError(f"Invalid translated Sigma SQL for {where}: {exc}") from exc
    # The pinned converter expects the date unit last, while Sigma's native
    # functions put it first. The resulting SQL is not a portable translation.
    if tree.find(exp.DateAdd, exp.DateDiff):
        raise OfficialConverterError(f"Sigma DateAdd and DateDiff are unsupported for {where}")
    for like in tree.find_all((exp.Like, exp.ILike)):
        # Contains, StartsWith and EndsWith use literal substring matching.
        # The converter concatenates % onto an unescaped SQL pattern.
        pattern = like.expression
        parts = list(pattern.flatten()) if isinstance(pattern, exp.DPipe) else []
        if parts and parts[0].is_string and parts[0].this == "%":
            parts.pop(0)
        if parts and parts[-1].is_string and parts[-1].this == "%":
            parts.pop()
        if len(parts) != 1 or not parts[0].is_string or re.search(r"[%_\\]", parts[0].this):
            raise OfficialConverterError(f"Sigma substring search for {where} cannot safely use SQL LIKE")
    return tree


def _guard_sigma_division(tree) -> bool:
    """Sigma returns NULL for a zero divisor. DuckDB returns infinity or NaN."""
    from sqlglot import exp

    changed = False
    for division in tree.find_all(exp.Div):
        divisor = division.expression
        if isinstance(divisor, exp.Nullif) and divisor.expression == exp.Literal.number(0):
            continue
        division.set("expression", exp.Nullif(this=divisor, expression=exp.Literal.number(0)))
        changed = True
    return changed


def _check_sigma_conversion(native: dict, document: dict, *, importing: bool = False) -> None:
    """Check physical field bindings, including for older CLIs that did not inline siblings."""
    from sqlglot import exp

    datasets = {dataset["name"]: dataset for dataset in document["datasets"]}
    dialects = "nonportable_dialects" if _is_ossie_03(document) else "dialects"
    for element in (item for page in native["pages"] for item in page["elements"]):
        name = element.get("name") or element["id"]
        dataset = datasets.get(name)
        if not dataset or dataset.get("source") != ".".join(element["source"]["path"]):
            raise OfficialConverterError(f"Sigma converter changed dataset or source for {name}")
        names = {column["id"]: _sigma_field_name(column) for column in element["columns"]}
        unique_keys = [names.get(key) for key in element.get("uniqueKeys", [])]
        if unique_keys != (dataset.get("primary_key") or []):
            raise OfficialConverterError(f"Sigma converter changed primary key for {name}")
        fields = {field["name"]: field["expression"] for field in dataset["fields"]}
        for field, expected in _sigma_field_sources(element, name, legacy=dialects == "dialects").items():
            expression = fields.get(field, {})
            ansi = next((entry for entry in expression.get(dialects, []) if entry["dialect"] == "ANSI_SQL"), {})
            sql = expression.get("sql") or ansi.get("expression")
            if not sql:
                raise OfficialConverterError(f"No portable or ANSI SQL for Sigma column {name}.{field}")
            tree = _sigma_sql_tree(sql, f"{name}.{field}")
            if importing and _guard_sigma_division(tree):
                if expression.get("sql"):
                    expression["sql"] = tree.sql()
                else:
                    ansi["expression"] = tree.sql()
            if tree.find(exp.AggFunc, exp.Window, exp.Query):
                raise OfficialConverterError(f"Sigma column {name}.{field} requires a row-level expression")
            actual = {column.name for column in tree.find_all(exp.Column)}
            if actual != expected:
                raise OfficialConverterError(
                    f"Sigma converter changed physical references for {name}.{field}: "
                    f"expected {sorted(expected)}, got {sorted(actual)}"
                )


def _check_sigma(document: Any, location: str) -> None:
    model = _object(
        document,
        {
            "kind",
            "name",
            "description",
            "pages",
            "schemaVersion",
            "dataModelId",
            "folderId",
            "documentVersion",
            "latestDocumentVersion",
            "createdAt",
            "createdBy",
            "updatedAt",
            "updatedBy",
            "ownerId",
            "url",
        },
        location,
    )
    if model.get("kind") != "data-model":
        raise OfficialConverterError(f"{location}: expected a Sigma data-model code representation")
    elements = []
    for index, page in enumerate(_items(model.get("pages"), f"{location}/pages", nonempty=True)):
        node = _object(page, {"id", "name", "elements"}, f"{location}/pages/{index}")
        elements.extend(_items(node.get("elements"), f"{location}/pages/{index}/elements"))
    if not elements:
        raise OfficialConverterError(f"{location}: no Sigma table elements")
    if not all(isinstance(item, dict) and isinstance(item.get("source"), dict) for item in elements):
        raise OfficialConverterError(f"{location}: Sigma tables require a source object")
    connections = [element["source"].get("connectionId") for element in elements]
    if (
        not all(value is None or (isinstance(value, str) and value) for value in connections)
        or len(set(connections)) != 1
    ):
        raise OfficialConverterError(
            f"{location}: Sigma tables cannot mix connectionId values; explicit source mapping is required"
        )
    if any(not isinstance(item.get("id"), str) or not item["id"] for item in elements):
        raise OfficialConverterError(f"{location}: Sigma tables require unique nonempty IDs")
    elements_by_id = {element["id"]: element for element in elements}
    if len(elements_by_id) != len(elements):
        raise OfficialConverterError(f"{location}: Sigma tables require unique nonempty IDs")
    for index, element in enumerate(elements):
        where = f"{location}/elements/{index}"
        node = _object(
            element,
            {
                "id",
                "kind",
                "name",
                "description",
                "source",
                "columns",
                "metrics",
                "relationships",
                "uniqueKeys",
                "folders",
                "order",
                "sort",
                "summary",
                "visibleAsSource",
            },
            where,
        )
        if node.get("kind") != "table":
            raise OfficialConverterError(f"{where}: only table elements are supported")
        if "name" in node and not isinstance(node["name"], str):
            raise OfficialConverterError(f"{where}: Sigma table name must be a string")
        if "visibleAsSource" in node and not isinstance(node["visibleAsSource"], bool):
            raise OfficialConverterError(f"{where}: visibleAsSource must be a boolean")
        source = _object(node.get("source"), {"kind", "connectionId", "path"}, f"{where}/source")
        if source.get("kind") != "warehouse-table":
            raise OfficialConverterError(f"{where}: only warehouse-table sources are supported")
        path = _items(source.get("path"), f"{where}/source/path", nonempty=True)
        if any(not isinstance(part, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part) for part in path):
            raise OfficialConverterError(
                f"{where}/source/path: Sigma source path components must be simple unquoted identifiers; "
                "the official converter cannot preserve quoted names or component boundaries containing dots"
            )
        for kind, hint in (("columns", "hidden"), ("metrics", "isHighlighted")):
            identifiers = set()
            for item_index, item in enumerate(
                _items(node.get(kind, []), f"{where}/{kind}", nonempty=kind == "columns")
            ):
                member = f"{where}/{kind}/{item_index}"
                _object(item, {"id", "name", "formula", "description", "format", hint}, member)
                identifier = item.get("id")
                if not isinstance(identifier, str) or not identifier or identifier in identifiers:
                    raise OfficialConverterError(f"{member}: Sigma members require unique nonempty IDs")
                identifiers.add(identifier)
                if not isinstance(item.get("formula"), str) or not item["formula"].strip():
                    raise OfficialConverterError(f"{member}: Sigma members require a formula")
                if "name" in item and not isinstance(item["name"], str):
                    raise OfficialConverterError(f"{member}: Sigma member name must be a string")
                if hint in item and not isinstance(item[hint], bool):
                    raise OfficialConverterError(f"{member}: {hint} must be a boolean")
        field_names = _sigma_field_sources(node, where)
        for metric in node.get("metrics", []):
            for reference in _sigma_references(metric["formula"]):
                if "/" in reference or reference not in field_names:
                    raise OfficialConverterError(
                        f"{where}: Sigma metric reference [{reference}] must name an unqualified modeled column"
                    )
        column_ids = {column["id"] for column in node["columns"]}
        keys = _items(node.get("uniqueKeys", []), f"{where}/uniqueKeys")
        if any(not isinstance(key, str) or key not in column_ids for key in keys) or len(set(keys)) != len(keys):
            raise OfficialConverterError(f"{where}: Sigma uniqueKeys require distinct modeled column IDs")
        for item_index, item in enumerate(_items(node.get("relationships", []), f"{where}/relationships")):
            rel = _object(
                item,
                {
                    "id",
                    "name",
                    "description",
                    "targetElementId",
                    "relationshipType",
                    "keys",
                },
                f"{where}/relationships/{item_index}",
            )
            cardinality = rel.get("relationshipType", "N:1")
            if not isinstance(cardinality, str) or cardinality not in _SIGMA_CARDINALITIES:
                raise OfficialConverterError(f"{where}: unsupported Sigma relationship cardinality")
            for pair in _items(rel.get("keys"), f"{where}/relationships/{item_index}/keys", nonempty=True):
                _object(pair, {"sourceColumnId", "targetColumnId"}, f"{where}/relationship/key")
                target_id = rel.get("targetElementId")
                target = elements_by_id.get(target_id) if isinstance(target_id, str) else None
                if target is None:
                    raise OfficialConverterError(f"{where}: relationship target must be a modeled table")
                for key, owner in (("sourceColumnId", node), ("targetColumnId", target)):
                    identifier = pair.get(key)
                    columns = _items(owner.get("columns"), f"{where}/relationship/columns")
                    matches = [
                        column for column in columns if isinstance(column, dict) and column.get("id") == identifier
                    ]
                    if not isinstance(identifier, str) or not identifier or len(matches) != 1:
                        raise OfficialConverterError(
                            f"{where}: every relationship key requires {key} naming exactly one modeled column"
                        )


class _OfficialAdapter(BaseAdapter):
    vendor: str
    command: str

    def __init__(
        self,
        *,
        target_dialect: str = "duckdb",
        expression_dialect: str | None = None,
        export_scope_name: str = "sqlctx",
        schema_version: str | None = None,
        schema_revision: str | None = None,
        executable: str | Path | None = None,
        timeout: float = 60,
    ) -> None:
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout must be a finite positive number")
        normalized_dialect = expression_dialect.strip().upper() if expression_dialect else None
        if normalized_dialect is not None and normalized_dialect not in _ALLOWED_EXPRESSION_DIALECTS:
            raise OfficialConverterError(
                f"Unsupported expression_dialect {expression_dialect!r}; expected one of: "
                + ", ".join(sorted(_ALLOWED_EXPRESSION_DIALECTS))
            )
        self.target_dialect = target_dialect
        self.expression_dialect = normalized_dialect
        self.export_scope_name = export_scope_name
        self.schema_version = schema_version
        self.schema_revision = schema_revision
        self.executable = str(executable) if executable is not None else self.command
        self.timeout = float(timeout)

    def _resolve_executable(self) -> str | None:
        if os.path.sep in self.executable or (os.path.altsep and os.path.altsep in self.executable):
            return shutil.which(self.executable)
        clean_path = _sanitized_path_env()
        try:
            return shutil.which(self.executable, path=clean_path)
        except TypeError:
            return shutil.which(self.executable)

    def _run(self, arguments: list[str], *, exporting: bool = False) -> None:
        executable = self._resolve_executable()
        if executable is None:
            raise OfficialConverterError(
                f"{self.command} is required: install the official Apache Ossie {self.vendor} converter "
                "in a separate environment and put its executable on PATH. sqlctx does not install it automatically."
            )
        try:
            result = subprocess.run(
                [executable, *arguments],
                capture_output=True,
                text=True,
                timeout=self.timeout,
                env=_sanitized_child_env(),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise OfficialConverterError(f"{self.command} exceeded its {self.timeout:g}s timeout") from exc
        except OSError as exc:
            raise OfficialConverterError(f"Cannot execute {self.command}: {exc}") from exc
        stderr_text = (result.stderr or "").strip()
        stdout_text = (result.stdout or "").strip()
        combined_parts = [part for part in (stderr_text, stdout_text) if part]
        diagnostics = "\n".join(combined_parts)
        if stderr_text:
            warnings.warn(f"{self.command}:\n{stderr_text}", UserWarning, stacklevel=3)
        if result.returncode:
            raise OfficialConverterError(
                f"{self.command} failed (exit {result.returncode}): {stderr_text or stdout_text}"
            )
        # Both supported CLI contracts have stable issue headers. Reject unknown
        # issues too, so upgrading a converter cannot silently broaden semantics.
        if self.vendor == "sigma":
            warning_headers = re.findall(r"(?m)^\[WARNING\]([^\n]*)", diagnostics)
            issues = []
            for header in warning_headers:
                match = re.match(r"\s+([A-Z][A-Z_]+):", header)
                issues.append(match[1] if match else "UNRECOGNIZED_WARNING")
            safe = {"OPAQUE_DATATYPE"}
        else:
            issues = re.findall(r"(?m)^(\S+)\s+\(\d+ elements?\)", diagnostics)
            safe = {"SOURCE_UNQUALIFIED", "METRIC_REFERENCE_INLINED", "DIMENSION_TYPE_DEFAULTED"}
        note = record_export_note if exporting else record_import_note
        feature = record_export_feature if exporting else record_import_feature
        for issue in issues:
            note("official_converter_issue", f"{self.command}: {issue}\n{diagnostics}", severity="approximated")
        rejected = set(issues) - safe
        if rejected:
            feature("official_converter_semantics", "rejected", detail=", ".join(sorted(rejected)))
        if (
            rejected
            or (self.vendor == "sigma" and diagnostics.count("[WARNING]") != len(issues))
            or re.search(r"(?mi)^Skipped ", diagnostics)
        ):
            raise OfficialConverterError(
                f"{self.command} reported unsupported conversion issues: {', '.join(sorted(rejected)) or diagnostics}"
            )

    @staticmethod
    def _read(path: Path, *, root: Path | None = None) -> Any:
        if path.is_symlink():
            raise OfficialConverterError(f"Symlinked converter path is not allowed: {path}")
        if root is not None and not is_within(path, root):
            raise OfficialConverterError(f"Converter path escapes working directory: {path}")
        if not path.is_file() or not path.stat().st_size:
            raise OfficialConverterError(f"Converter produced no nonempty output: {path}")
        try:
            return json.loads(path.read_text()) if path.suffix == ".json" else yaml.safe_load(path.read_text())
        except (ValueError, yaml.YAMLError) as exc:
            raise OfficialConverterError(f"Invalid converter output {path}: {exc}") from exc

    def _arguments(self, exporting: bool, source: Path, output: Path) -> list[str]:
        if self.vendor == "sigma":
            return ["ossie-to-sigma" if exporting else "sigma-to-ossie", "-i", str(source), "-o", str(output)]
        if self.expression_dialect is None:
            raise OfficialConverterError(
                "Lightdash conversion requires an explicit expression_dialect (--ossie-expression-dialect)"
            )
        if self.expression_dialect not in _ALLOWED_EXPRESSION_DIALECTS:
            raise OfficialConverterError(f"Unsupported expression_dialect {self.expression_dialect!r}")
        arguments = ["export" if exporting else "import", "-i", str(source), "-o", str(output)]
        # The CLI accepts OSSIE_SQL_2026 only on import. On export the portable
        # expression already occupies the top-level sql slot, with no dialect to select.
        if not exporting or self.expression_dialect != "OSSIE_SQL_2026":
            arguments.extend(["--dialect", self.expression_dialect])
        return [*arguments, "--verbose"]

    def _stage_native(self, source: Path, directory: Path) -> Path:
        if source.is_symlink():
            raise OfficialConverterError(f"Symlinked source path is not allowed: {source}")
        if not source.exists():
            raise FileNotFoundError(source)
        if self.vendor == "sigma":
            if not source.is_file():
                raise OfficialConverterError("Sigma requires one native JSON file")
            document = self._read(source)
            _check_sigma(document, str(source))
            for page in document["pages"]:
                for element in page["elements"]:
                    for item in [*element["columns"], *element.get("metrics", [])]:
                        item["formula"] = _stage_sigma_formula(item["formula"], item["id"])
            staged = directory / "source.json"
            staged.write_text(json.dumps(document))
            return staged
        staged = directory / "source"
        staged.mkdir()
        count = 0
        for path in _lightdash_files(source):
            document = self._read(path, root=source if source.is_dir() else None)
            if path.name == "lightdash.config.yml":
                # Only the generated connection-free project envelope is accepted.
                config = _object(document, {"name", "version", "warehouse"}, str(path))
                _object(config.get("warehouse", {}), {"type"}, f"{path}/warehouse")
                continue
            _check_lightdash(document, str(path))
            _stage_lightdash_metrics(document)
            (staged / f"model_{count}.yml").write_text(yaml.safe_dump(document, sort_keys=False))
            count += 1
        if not count:
            raise OfficialConverterError("No native Lightdash model files found")
        return staged

    def parse(self, source: str | Path) -> SemanticGraph:
        try:
            return self._parse(source)
        except ValueError as exc:
            record_import_feature("official_converter_semantics", "rejected", detail=str(exc))
            raise

    def _parse(self, source: str | Path) -> SemanticGraph:
        with tempfile.TemporaryDirectory(prefix="sqlctx-official-") as temporary:
            directory = Path(temporary)
            staged = self._stage_native(Path(source), directory)
            native_relationships = self._native_relationships(staged)
            output = directory / "model.ossie.yaml"
            self._run(self._arguments(False, staged, output))
            document = self._read(output, root=directory)
            if not isinstance(document, dict) or not document.get("datasets"):
                raise OfficialConverterError("Official converter returned no executable datasets")
            self._reject_runtime(document)
            if self.vendor == "sigma":
                self._bind_sigma_metric_references(document)
            elif self.vendor == "lightdash" and _is_ossie_03(document):
                _preserve_lightdash_visibility(document)
                output.write_text(yaml.safe_dump(document, sort_keys=False))
            self._check_counts(self._native_counts(staged), self._ossie_counts(document))
            self._check_relationships(native_relationships, self._ossie_relationships(document))
            if self.vendor == "sigma":
                _check_sigma_conversion(self._read(staged, root=directory), document, importing=True)
                output.write_text(yaml.safe_dump(document, sort_keys=False))
            else:
                _check_lightdash_conversion(
                    [self._read(file, root=directory) for file in staged.glob("*.yml")], document
                )
            record_import_note(
                "native_presentation",
                "The official bridge imports executable core semantics. Native IDs and some presentation metadata are omitted.",
                severity="approximated",
            )
            source_dialect = self.expression_dialect if self.vendor == "lightdash" else None
            if source_dialect in {"ANSI_SQL", "OSSIE_SQL_2026"}:
                # These are expression labels, not warehouse source grammars.
                source_dialect = None
            graph = OssieAdapter(
                target_dialect=self.target_dialect,
                source_dialect=source_dialect.lower() if source_dialect else None,
            ).parse(output)
            if not graph.models:
                raise OfficialConverterError("Official converter returned an empty graph")
            return graph

    @staticmethod
    def _bind_sigma_metric_references(document: dict) -> None:
        """Bind Sigma's quoted display names to Ossie's logical declarations.

        The official converter quotes every Sigma metric identifier verbatim,
        but writes declaration names unquoted. Ossie folds those declarations
        to uppercase. Bind exact native names before lowering; never change the
        physical SQL expressions on dataset fields or guess unresolved names.
        """
        from sqlglot import exp

        from sqlctx.interchange.ossie.identifier import normalize_identifier

        datasets = {dataset["name"]: dataset for dataset in document["datasets"]}
        is_03 = _is_ossie_03(document)
        dialect_keys = ("nonportable_dialects", "dialects") if is_03 else ("dialects",)

        def _rewrite_sql(sql: str, metric_name: str, owner_dataset: dict | None = None) -> str:
            tree = _sigma_sql_tree(sql, metric_name)
            _guard_sigma_division(tree)
            for column in tree.find_all(exp.Column):
                if column.table:
                    if column.table not in datasets:
                        continue
                    dataset = datasets[column.table]
                    names = {field["name"] for field in dataset.get("fields", [])}
                    if column.name not in names:
                        continue
                    column.set("table", exp.to_identifier(normalize_identifier(dataset["name"]), quoted=True))
                    column.set("this", exp.to_identifier(normalize_identifier(column.name), quoted=True))
                elif owner_dataset is not None:
                    names = {field["name"] for field in owner_dataset.get("fields", [])}
                    if column.name in names:
                        column.set("this", exp.to_identifier(normalize_identifier(column.name), quoted=True))
            return tree.sql()

        all_metrics: list[tuple[dict, dict | None]] = [(m, None) for m in document.get("metrics", [])]
        for dataset in document.get("datasets", []):
            for metric in dataset.get("metrics", []):
                all_metrics.append((metric, dataset))

        for metric, owner_dataset in all_metrics:
            expression = metric.get("expression")
            if not isinstance(expression, dict):
                continue
            portable_sql = expression.get("sql")
            if isinstance(portable_sql, str) and portable_sql.strip():
                expression["sql"] = _rewrite_sql(portable_sql, metric["name"], owner_dataset)
            for key in dialect_keys:
                for entry in expression.get(key, []):
                    if not isinstance(entry, dict) or entry.get("dialect") != "ANSI_SQL":
                        continue
                    raw_expr = entry.get("expression")
                    if isinstance(raw_expr, str) and raw_expr.strip():
                        entry["expression"] = _rewrite_sql(raw_expr, metric["name"], owner_dataset)

    @staticmethod
    def _reject_runtime(value: Any) -> None:
        if isinstance(value, dict):
            if str(value.get("vendor_name", "")).upper() in {"SQLCTX", "SIDEMANTIC"}:
                raise OfficialConverterError("Official converters cannot execute sqlctx runtime extensions")
            for item in value.values():
                _OfficialAdapter._reject_runtime(item)
        elif isinstance(value, list):
            for item in value:
                _OfficialAdapter._reject_runtime(item)

    @staticmethod
    def _ossie_counts(document: dict) -> tuple[int, int, int, int]:
        datasets = document.get("datasets", [])
        return (
            len(datasets),
            sum(len(item.get("fields", [])) for item in datasets),
            len(document.get("metrics", [])) + sum(len(item.get("metrics", [])) for item in datasets),
            len(document.get("relationships", [])),
        )

    def _native_counts(self, path: Path) -> tuple[int, int, int, int]:
        if self.vendor == "sigma":
            document = self._read(path)
            items = [item for page in document["pages"] for item in page["elements"]]
            return (
                len(items),
                sum(len(item["columns"]) for item in items),
                sum(len(item.get("metrics", [])) for item in items),
                sum(len(item.get("relationships", [])) for item in items),
            )
        files = [path] if path.is_file() else sorted(path.rglob("*.yml"))
        models = [
            self._read(file, root=path if path.is_dir() else None)
            for file in files
            if file.name != "lightdash.config.yml"
        ]
        return (
            len(models),
            sum(len(item["dimensions"]) for item in models),
            sum(
                len(item.get("metrics", {})) + sum(len(dim.get("metrics", {})) for dim in item["dimensions"])
                for item in models
            ),
            sum(len(item.get("joins", [])) for item in models),
        )

    @staticmethod
    def _ossie_relationships(document: dict) -> list[tuple]:
        result = []
        for relationship in document.get("relationships", []):
            left, right = relationship.get("from_columns", []), relationship.get("to_columns", [])
            if len(left) != len(right):
                raise OfficialConverterError("Official converter produced unequal relationship key lengths")
            result.append(
                (
                    relationship["from"],
                    relationship["to"],
                    tuple(zip(left, right)),
                    relationship.get("cardinality") or "ManyToOne",
                )
            )
        return sorted(result)

    def _native_relationships(self, path: Path) -> list[tuple]:
        result = []
        if self.vendor == "sigma":
            document = self._read(path)
            elements = {item["id"]: item for page in document["pages"] for item in page["elements"]}

            fields = {
                element["id"]: {column["id"]: _sigma_field_name(column) for column in element["columns"]}
                for element in elements.values()
            }
            for element in elements.values():
                for relationship in element.get("relationships", []):
                    target = elements[relationship["targetElementId"]]
                    pairs = tuple(
                        (fields[element["id"]][pair["sourceColumnId"]], fields[target["id"]][pair["targetColumnId"]])
                        for pair in relationship["keys"]
                    )
                    cardinality = _SIGMA_CARDINALITIES[relationship.get("relationshipType", "N:1")]
                    result.append(
                        (element.get("name") or element["id"], target.get("name") or target["id"], pairs, cardinality)
                    )
        else:
            files = [path] if path.is_file() else sorted(path.rglob("*.yml"))
            for file in files:
                if file.name == "lightdash.config.yml":
                    continue
                model = self._read(file, root=path if path.is_dir() else None)
                for relationship in model.get("joins", []):
                    source, target = model["name"], relationship.get("join")
                    pairs = []
                    for predicate in re.split(r"\s+AND\s+", relationship.get("sql_on", ""), flags=re.IGNORECASE):
                        match = re.fullmatch(
                            r"\s*\$\{([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\}\s*=\s*"
                            r"\$\{([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\}\s*",
                            predicate,
                        )
                        if not match or {match[1], match[3]} != {source, target} or source == target:
                            raise OfficialConverterError(
                                "Lightdash bridge supports only direct equality join pairs joined by AND"
                            )
                        pairs.append((match[2], match[4]) if match[1] == source else (match[4], match[2]))
                    cardinality = _LIGHTDASH_CARDINALITIES[relationship.get("relationship", "many-to-one")]
                    result.append((source, target, tuple(pairs), cardinality))
        return sorted(result)

    @staticmethod
    def _check_relationships(expected: list[tuple], actual: list[tuple]) -> None:
        if expected != actual:
            raise OfficialConverterError(
                "Official converter changed relationship identity, cardinality or ordered key pairs; "
                f"expected {expected!r}, got {actual!r}"
            )

    @staticmethod
    def _check_counts(expected: tuple[int, int, int, int], actual: tuple[int, int, int, int]) -> None:
        if expected != actual or not actual[0] or not actual[1]:
            raise OfficialConverterError(
                "Official converter changed semantic member counts (models, fields, metrics, relationships): "
                f"expected {expected}, got {actual}"
            )

    @staticmethod
    def _copy_validated_lightdash_output(output: Path, destination: Path, model_files: list[Path]) -> None:
        """Copy only validated Lightdash output files without following symlinks."""
        expected_files: list[Path] = []
        config_path = output / "lightdash.config.yml"
        if config_path.is_symlink():
            raise OfficialConverterError(f"Converter produced symlinked output: {config_path}")
        if not is_within(config_path, output) or not config_path.is_file():
            raise OfficialConverterError(f"Converter produced invalid Lightdash config path: {config_path}")
        expected_files.append(config_path)

        for model_file in model_files:
            if model_file.is_symlink():
                raise OfficialConverterError(f"Converter produced symlinked output: {model_file}")
            if not is_within(model_file, output) or not model_file.is_file():
                raise OfficialConverterError(f"Converter produced invalid Lightdash model path: {model_file}")
            expected_files.append(model_file)

        # Reject any symlink or unexpected extra file anywhere in the converter output tree.
        expected_rel = {file.relative_to(output) for file in expected_files}
        for root, dirs, files in os.walk(output, followlinks=False):
            for name in dirs:
                dpath = Path(root) / name
                if dpath.is_symlink() or not is_within(dpath, output):
                    raise OfficialConverterError(f"Converter produced unsafe output directory: {dpath}")
            for name in files:
                fpath = Path(root) / name
                if fpath.is_symlink() or not is_within(fpath, output):
                    raise OfficialConverterError(f"Converter produced unsafe output file: {fpath}")
                if fpath.relative_to(output) not in expected_rel:
                    raise OfficialConverterError(
                        f"Converter produced unexpected output file: {fpath.relative_to(output)}"
                    )

        if destination.is_symlink():
            raise OfficialConverterError(f"Symlinked destination path is not allowed: {destination}")
        destination.mkdir(parents=True, exist_ok=True)
        for src in expected_files:
            rel = src.relative_to(output)
            dst = destination / rel
            if dst.is_symlink():
                raise OfficialConverterError(f"Symlinked destination file is not allowed: {dst}")
            if not is_within(dst, destination):
                raise OfficialConverterError(f"Destination path escapes target directory: {dst}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.parent.is_symlink():
                raise OfficialConverterError(f"Symlinked destination directory is not allowed: {dst.parent}")
            dst.write_bytes(src.read_bytes())

    def export(self, graph: SemanticGraph, output_path: str | Path) -> None:
        try:
            self._export(graph, output_path)
        except ValueError as exc:
            record_export_feature("official_converter_semantics", "rejected", detail=str(exc))
            raise

    def _export(self, graph: SemanticGraph, output_path: str | Path) -> None:
        if self.expression_dialect is None:
            raise OfficialConverterError(
                "Official converter export requires --ossie-expression-dialect (the graph SQL dialect)"
            )
        if self.vendor == "sigma" and self.expression_dialect != "ANSI_SQL":
            raise OfficialConverterError(
                "Sigma export requires ANSI_SQL; this bridge does not relabel other SQL dialects"
            )
        if not graph.models:
            raise OfficialConverterError("Cannot export an empty semantic graph")
        for model_name, model in graph.models.items():
            if model.security is not None:
                raise OfficialConverterError(
                    f"Official {self.vendor} export cannot preserve security policy on model {model_name!r}"
                )
        destination = Path(output_path)
        if destination.is_symlink():
            raise OfficialConverterError(f"Symlinked destination path is not allowed: {destination}")
        if (
            self.vendor == "lightdash"
            and destination.exists()
            and (not destination.is_dir() or any(destination.iterdir()))
        ):
            raise OfficialConverterError("Lightdash export requires a new or empty destination directory")
        with tempfile.TemporaryDirectory(prefix="sqlctx-official-") as temporary:
            directory = Path(temporary)
            source = directory / "model.ossie.yaml"
            OssieAdapter().export(
                graph,
                source,
                scope_name=self.export_scope_name,
                expression_dialect=self.expression_dialect,
                schema_version=self.schema_version,
                schema_revision=self.schema_revision,
                portable_only=True,
                official_compatible=True,
            )
            document = self._read(source, root=directory)
            self._reject_runtime(document)
            output = directory / ("native.json" if self.vendor == "sigma" else "project")
            self._run(self._arguments(True, source, output), exporting=True)
            if self.vendor == "sigma":
                native = self._read(output, root=directory)
                _check_sigma(native, str(output))
                self._check_counts(self._ossie_counts(document), self._native_counts(output))
                self._check_relationships(self._ossie_relationships(document), self._native_relationships(output))
                _check_sigma_conversion(native, document)
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.is_symlink():
                    raise OfficialConverterError(f"Symlinked destination path is not allowed: {destination}")
                destination.write_bytes(output.read_bytes())
            else:
                if output.is_symlink() or not is_within(output, directory):
                    raise OfficialConverterError(f"Converter produced unsafe output directory: {output}")
                models = sorted((output / "lightdash" / "models").glob("*.yml"))
                if not models:
                    raise OfficialConverterError("Official converter produced no Lightdash model files")
                native_models = [self._read(file, root=output) for file in models]
                for file, model in zip(models, native_models):
                    _check_lightdash(model, str(file))
                self._read(output / "lightdash.config.yml", root=output)
                self._check_counts(self._ossie_counts(document), self._native_counts(output))
                self._check_relationships(self._ossie_relationships(document), self._native_relationships(output))
                _check_lightdash_conversion(native_models, document)
                datasets = {item["name"]: item for item in document["datasets"]}
                for file, model in zip(models, native_models):
                    if _bind_lightdash_metrics(model, exported_dataset=datasets[model["name"]]):
                        file.write_text(yaml.safe_dump(model, sort_keys=False))
                self._copy_validated_lightdash_output(output, destination, models)
            record_export_feature(
                "official_converter_delivery",
                "exact",
                detail="Offline native files only; connection settings and deployment have not been verified with the vendor.",
            )


class LightdashAdapter(_OfficialAdapter):
    """Native Lightdash model files through the separately installed official CLI."""

    vendor = "lightdash"
    command = "ossie-lightdash"


class SigmaAdapter(_OfficialAdapter):
    """Warehouse-table Sigma code representations through the official CLI."""

    vendor = "sigma"
    command = "ossie-sigma"
