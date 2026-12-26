"""Omni adapter for importing/exporting Omni Analytics semantic models."""

import re
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from sqlglot import exp, parse_one

from sqlctx.adapters.base import BaseAdapter, graph_only_metric_names, reject_unsupported_export, strip_model_qualifier
from sqlctx.core.dimension import Dimension
from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.relationship import Relationship
from sqlctx.core.security import SecurityPolicy
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import record_export_feature, record_import_feature, record_import_note
from sqlctx.paths import output_child
from sqlctx.sql.fragment import parse_sql_fragment, protected_sql_spans, rewrite_sql_column_spans
from sqlctx.yaml_compat import safe_load as _yaml_safe_load

_FRAMELESS = {"ROW_NUMBER", "RANK", "DENSE_RANK", "NTILE", "PERCENT_RANK", "CUME_DIST", "LAG", "LEAD"}
_DISTINCT_ON = {"sum_distinct_on", "average_distinct_on", "median_distinct_on", "percentile_distinct_on"}
_GRAPH_TAG = "sqlctx_graph_metric"


def validate_omni_dimensions(
    graph: SemanticGraph, dimensions: list[str], filters: list[str] | None, order_by: list[str] | None
) -> None:
    """Catch retained cross-view dimensions before either engine emits row-level SQL."""
    from sqlctx.validation import QueryValidationError

    fields = set(dimensions)
    for sql in [*(filters or []), *(f"SELECT 1 ORDER BY {item}" for item in order_by or [])]:
        expr = parse_sql_fragment(sql)
        if expr is not None:
            fields.update(f"{column.table}.{column.name}" for column in expr.find_all(exp.Column) if column.table)
    for ref in sorted(fields):
        owner, _, name = ref.partition(".")
        try:
            model = graph.get_model(owner)
        except KeyError:
            continue
        dim = model.get_dimension(name) or model.get_dimension(name.rsplit("__", 1)[0])
        metadata = (dim.metadata or {}) if dim else {}
        if metadata.get("omni_cross_view_dimension") and dim.sql == metadata.get("omni_lowered_sql"):
            raise QueryValidationError(f"Omni cross-view dimension {ref} is retained for native export only")


def _rewrite_references(sql: str, replace: Callable[[str], str] | None = None) -> str:
    """Translate Omni references on import or sqlctx's model placeholder on export."""
    result = []
    cursor = 0
    for start, end, kind in protected_sql_spans(sql):
        if kind != "placeholder":
            continue
        if replace and sql[start] == "$":
            replacement = replace(sql[start + 2 : end - 1].strip())
        elif not replace and sql[start:end] == "{model}":
            replacement = "${TABLE}"
        else:
            continue
        result.extend((sql[cursor:start], replacement))
        cursor = end
    return "".join((*result, sql[cursor:]))


def _is_graph_measure(definition: dict) -> bool:
    tags = definition.get("tags")
    return isinstance(tags, list) and _GRAPH_TAG in tags


def _compound_columns(compound: Any, owner: str, dimensions: dict) -> list[str]:
    """Resolve Omni field lists including Snowflake's double-quoted keys."""
    if not isinstance(compound, list) or not compound or not all(isinstance(key, str) for key in compound):
        raise ValueError(f"Invalid Omni compound primary key in {owner}")
    keys = []
    for item in compound:
        key = _lower_sql(item, owner, {}).strip()
        if re.fullmatch(r'"\w+"', key):
            key = key[1:-1]
            matching = [name for name in dimensions if name.casefold() == key.casefold()]
            if key not in dimensions and len(matching) == 1:
                key = matching[0]
        if not re.fullmatch(r"\w+", key) or key in keys:
            raise ValueError(f"Omni compound primary key in {owner} requires distinct local columns")
        keys.append(key)
    return keys


def _graph_measure(metric: Metric, models: dict[str, Model], owner: str | None) -> tuple[str, dict] | None:
    """Place plain arithmetic over qualified measures on their one owning view."""
    supported = {"name", "type", "label", "format", "description"}
    if metric.type == "ratio":
        supported.update({"numerator", "denominator"})
        sql = f"{metric.numerator} / NULLIF({metric.denominator}, 0)"
    elif metric.type in (None, "derived") and metric.sql:
        supported.add("sql")
        sql = metric.sql
    else:
        return None
    if not re.fullmatch(r"[A-Za-z_]\w*", metric.name) or metric.model_dump(exclude_defaults=True, exclude=supported):
        return None
    parsed = parse_sql_fragment(sql)
    arithmetic = (
        exp.Add,
        exp.Sub,
        exp.Mul,
        exp.Div,
        exp.Neg,
        exp.Paren,
        exp.Nullif,
        exp.Column,
        exp.Identifier,
        exp.Literal,
    )
    if not parsed or any(not isinstance(node, arithmetic) for node in parsed.walk()):
        return None
    columns = list(parsed.find_all(exp.Column))
    if not columns:
        return None
    owner = owner or columns[0].table
    model = models.get(owner)
    if not model or model.get_dimension(metric.name) or model.get_metric(metric.name):
        return None
    for column in columns:
        if (
            len(column.parts) != 2
            or column.table != owner
            or not model.get_metric(column.name)
            or any(part.quoted for part in column.parts)
        ):
            return None
    expression = rewrite_sql_column_spans(sql, lambda column, source: f"${{{column.table}.{column.name}}}")
    if expression is None:
        return None
    definition = {"sql": expression, "tags": [_GRAPH_TAG]}
    definition.update(metric.model_dump(include={"description", "format", "label"}, exclude_none=True))
    return owner, definition


def _lower_sql(
    sql: str,
    owner: str,
    dimensions: dict,
    *,
    stack: tuple[str, ...] = (),
    remote: set[str] | None = None,
) -> str:
    """Expand local calculated fields and retain other views' qualifiers."""

    def replace(ref: str) -> str:
        if ref == "TABLE":
            return "{model}"
        if not re.fullmatch(r"\w+(?:\.\w+)?", ref):
            raise ValueError(f"Unsupported Omni field reference {ref!r}")
        field = ref.removeprefix(f"{owner}.")
        if "." in field:
            if remote is not None:
                remote.add(field)
            return field
        definition = dimensions.get(field) or {}
        expr = definition.get("sql")
        if not expr or expr == field or expr == "${TABLE}." + field:
            return field
        if field in stack:
            raise ValueError(f"Circular Omni dimension reference {owner}.{field}")
        value = _lower_sql(expr, owner, dimensions, stack=(*stack, field), remote=remote)
        return value if re.fullmatch(r'\w+|"(?:""|[^"])*"', value) else f"({value})"

    return _rewrite_references(sql, replace)


def _projected_sql(sql: str, owner: str, dimensions: dict) -> str:
    """Aggregate expressions see projected dimensions, unlike row-level operands."""
    # A bare column or ${TABLE}.column denotes a physical input. A same-named
    # calculated dimension would shadow that input in the projected relation.
    raw = _rewrite_references(sql, lambda ref: owner if ref == "TABLE" else "0")
    expression = parse_sql_fragment(raw)
    if expression is not None:
        for column in expression.find_all(exp.Column):
            if column.table not in ("", owner):
                continue
            definition = dimensions.get(column.name) or {}
            if definition.get("sql") not in (None, column.name, "${TABLE}." + column.name):
                raise ValueError(f"Omni calculated dimension shadows physical input {owner}.{column.name}")

    def projected(ref: str) -> str:
        # A local dimension containing a remote field cannot be projected in
        # the source CTE. Inline it into the joined aggregate instead.
        remote = set()
        reference = "${" + ref + "}"
        expanded = _lower_sql(reference, owner, dimensions, remote=remote)
        return expanded if remote else _lower_sql(reference, owner, {})

    return _rewrite_references(sql, projected)


def _window_sql(metric: Metric, definitions: dict, owner: str, measures: dict[str, Metric], dimensions: dict) -> str:
    """Render a window over grouped measures, including the measures' inner aggregates."""
    definition = definitions[metric.name]
    window = definition["window"]
    if not isinstance(window, dict) or set(window) - {
        "partition_by",
        "order_by",
        "offset_start",
        "offset_end",
        "offset_type",
    }:
        raise ValueError(f"Unsupported Omni window for {metric.name}")

    def field_sql(ref: str) -> str:
        if not isinstance(ref, str):
            raise ValueError("Omni window field must be a string")
        ref = ref.strip()
        if ref.startswith("${") and ref.endswith("}"):
            ref = ref[2:-1].strip()
        field = ref.removeprefix(f"{owner}.")
        if not re.fullmatch(r"\w+", field):
            raise ValueError(f"Unsupported Omni window field {ref!r}")
        base = measures.get(field)
        if not base:
            if field in dimensions:
                remote = set()
                _lower_sql("${" + field + "}", owner, dimensions, remote=remote)
                if remote:
                    raise ValueError(f"Unsupported Omni cross-view window dimension {field!r}")
            return field
        if not base.agg or base.filters or (not base.sql and base.agg != "count"):
            raise ValueError(f"Unsupported Omni window measure reference {field!r}")
        operand = base.sql or "*"
        original = (definitions.get(field) or {}).get("sql")
        if original and _lower_sql(original, owner, dimensions) == operand:
            # The inner aggregate runs over the dimension already projected
            # into the CTE. Expanding its SQL again applies calculations twice.
            operand = _projected_sql(original, owner, dimensions)
        if base.agg == "count_distinct":
            return f"COUNT(DISTINCT {operand})"
        return f"{base.agg.upper()}({operand})"

    body = _rewrite_references(definition.get("sql") or "", field_sql)
    expr = parse_sql_fragment(body, mask_kinds={"placeholder"}) if body else None
    if metric.agg or metric.filters or not isinstance(expr, (exp.AggFunc, exp.RowNumber)):
        raise ValueError(f"Omni window {metric.name} requires a single SQL function")

    def bound(value: int) -> str:
        if type(value) is not int:
            raise ValueError("Omni window offsets must be integers")
        if not value:
            return "CURRENT ROW"
        return f"{abs(value)} {'PRECEDING' if value < 0 else 'FOLLOWING'}"

    parts = []
    partition = window.get("partition_by", [])
    order = window.get("order_by", [])
    if not isinstance(partition, list) or not isinstance(order, list):
        raise ValueError("Omni window partition_by and order_by must be lists")
    if partition:
        parts.append("PARTITION BY " + ", ".join(field_sql(field) for field in partition))
    ordering = []
    for item in order:
        if isinstance(item, str):
            item = {"field": item}
        if (
            not isinstance(item, dict)
            or set(item) - {"field", "desc", "null_sort"}
            or not isinstance(item.get("desc", False), bool)
        ):
            raise ValueError("Invalid Omni window order_by entry")
        rendered = field_sql(item.get("field"))
        if item.get("desc"):
            rendered += " DESC"
        nulls = item.get("null_sort")
        if nulls is not None:
            if nulls not in ("nulls_first", "nulls_last"):
                raise ValueError("Invalid Omni window null_sort")
            rendered += " " + nulls.replace("_", " ").upper()
        ordering.append(rendered)
    if ordering:
        parts.append("ORDER BY " + ", ".join(ordering))
    start, end = window.get("offset_start"), window.get("offset_end")
    unit = window.get("offset_type", "rows")
    if unit not in ("rows", "range"):
        raise ValueError("Invalid Omni window offset_type")
    if expr.sql_name() not in _FRAMELESS and (start is not None or end is not None or "offset_type" in window):
        if unit == "range" and (start or end) and len(order) != 1:
            raise ValueError("An Omni range offset requires a single order_by field")
        lower = bound(start) if start is not None else "UNBOUNDED PRECEDING"
        upper = bound(end) if end is not None else ("CURRENT ROW" if order else "UNBOUNDED FOLLOWING")
        if start is not None and (end is not None or order) and start > (end or 0):
            raise ValueError("Reversed Omni window offsets")
        parts.append(f"{unit.upper()} BETWEEN {lower} AND {upper}")
    return f"{body} OVER ({' '.join(parts)})"


class OmniAdapter(BaseAdapter):
    """Adapter for importing/exporting Omni Analytics view definitions.

    Transforms Omni definitions into sqlctx format:
    - Views → Models
    - Dimensions → Dimensions
    - Measures → Metrics
    - Relationships (from model file) → Relationships
    """

    def parse(self, source: str | Path) -> SemanticGraph:
        """Parse Omni view files into semantic graph.

        Args:
            source: Path to view .yaml file, views directory, or model directory

        Returns:
            Semantic graph with imported models

        The Omni export layout this handles:

        - ``views/*.view.yaml`` (current Omni) or ``views/*.yaml`` (older exports)
          define views (models). When ``views/`` is absent, view files are
          discovered recursively.
        - ``topics/*.topic.yaml`` define topics (a base view + nested joins). Topics
          are recorded on ``graph.topics`` and their joins are realized as
          relationships.
        - ``relationships.yaml``/``relationships.yml`` is a bare top-level *list* of
          joins (current Omni). A nested ``relationships:`` key inside
          ``model.yaml`` is also still supported (older exports).
        """
        source_path = Path(source)

        # Collect view, topic and relationship files.
        view_files: list[Path] = []
        topic_files: list[Path] = []
        relationships_files: list[Path] = []
        model_files: list[Path] = []

        if source_path.is_dir():
            candidate_views = sorted(
                path
                for path in source_path.rglob("*")
                if path.is_file()
                and path.suffix in {".yaml", ".yml", ".view"}
                and self._belongs_to_project(path, source_path)
            )
            topic_files = self._glob_topics(source_path)

            # Relationships and model files live at the project root.
            for candidate in ("relationships.yaml", "relationships.yml"):
                candidate_path = source_path / candidate
                if candidate_path.exists():
                    relationships_files.append(candidate_path)
            for candidate in ("model.yaml", "model.yml"):
                candidate_path = source_path / candidate
                if candidate_path.exists():
                    model_files.append(candidate_path)

            topic_set = {p.resolve() for p in topic_files}
            rel_set = {p.resolve() for p in relationships_files}
            model_set = {p.resolve() for p in model_files}
            for candidate in candidate_views:
                resolved = candidate.resolve()
                if resolved in topic_set or resolved in rel_set or resolved in model_set:
                    continue
                if self._is_model_or_relationships_file(candidate):
                    continue
                view_files.append(candidate)
        else:
            # Single file - dispatch by suffix.
            if self._is_topic_file(source_path):
                topic_files = [source_path]
            elif source_path.name in ("relationships.yaml", "relationships.yml"):
                relationships_files = [source_path]
            elif source_path.name in ("model.yaml", "model.yml"):
                model_files = [source_path]
            else:
                view_files = [source_path]

        return self.parse_files(source_path, view_files, relationships_files, model_files, topic_files)

    def parse_files(
        self,
        source_path: Path,
        view_files: list[Path],
        relationships_files: list[Path],
        model_files: list[Path],
        topic_files: list[Path],
    ) -> SemanticGraph:
        """Resolve a discovered Omni project without re-scanning unrelated files."""
        graph = SemanticGraph()
        graph.topics = []
        project = graph.metadata.setdefault("omni", {"view_paths": {}, "topics": {}})
        # Older exports refer to schema__table in relationships even when
        # the view file has neither a reference header nor an explicit name.
        relationships = [item for path in relationships_files for item in self._load_relationships_list(path)]
        for model_file in model_files:
            with model_file.open() as handle:
                project["model"] = _yaml_safe_load(handle) or {}
            relationships.extend(project["model"].get("relationships") or [])
        referenced = {
            rel[key]
            for rel in relationships
            if isinstance(rel, dict)
            for key in ("join_from_view", "join_to_view")
            if isinstance(rel.get(key), str)
        }
        # Parse all views first so relationships/topics can attach to them.
        for view_file in view_files:
            model = self._parse_view(view_file, referenced)
            if model:
                if model.name in graph.models:
                    raise ValueError(f"Duplicate Omni view name {model.name!r}")
                model._source_file = str(view_file)
                for local_metric in model.metrics:
                    local_metric._source_file = str(view_file)
                graph.add_model(model)
                # A tag carries only the placement. Re-read the live expression
                # so editing an exported measure cannot replay stale graph SQL.
                for key, measure in ((model.metadata or {})["omni_view"].get("measures") or {}).items():
                    if not _is_graph_measure(measure or {}):
                        continue
                    if set(measure) - {"sql", "tags", "description", "format", "label"} or not measure.get("sql"):
                        raise ValueError(f"Unsupported properties on Omni graph metric {key!r}")
                    sql = _rewrite_references(measure["sql"], lambda ref: ref)
                    metric = Metric(
                        name=key,
                        type="derived",
                        sql=sql,
                        label=measure.get("label"),
                        description=measure.get("description"),
                        format=measure.get("format"),
                    )
                    if _graph_measure(metric, graph.models, model.name) is None:
                        raise ValueError(f"Invalid Omni graph metric {key!r} on {model.name!r}")
                    metric._source_file = str(view_file)
                    graph.add_metric(metric)
                project["view_paths"][model.name] = (
                    str(view_file.relative_to(source_path)) if source_path.is_dir() else view_file.name
                )

        self._parse_relationships_list(relationships, graph)

        # Parse topics (base view + nested joins).
        for topic_file in topic_files:
            topic_path = str(topic_file.relative_to(source_path)) if source_path.is_dir() else topic_file.name
            with topic_file.open() as handle:
                project["topics"][topic_path] = _yaml_safe_load(handle)
            self._parse_topic(topic_file, graph)
            record_import_note(
                "topic_configuration",
                "Omni topic configuration is retained for native export; query curation is not enforced.",
                severity="approximated",
                source="omni",
                location=topic_path,
            )

        # Fail closed if the Omni project model.yaml defines access_grants/access_filters/always_where_sql
        # that sqlctx cannot faithfully evaluate across models.
        project_model = project.get("model") or {}
        if isinstance(project_model, dict):
            model_sec_keys = [
                k for k in ("access_filters", "required_access_grants", "access_grants", "always_where_sql")
                if project_model.get(k)
            ]
            if model_sec_keys:
                detail = (
                    f"Omni model configuration defines security controls ({', '.join(model_sec_keys)}) "
                    "that sqlctx cannot enforce; failing closed (access=False)"
                )
                record_import_feature("access_control", "rejected", source="omni", detail=detail)
                for m in graph.models.values():
                    m.security = SecurityPolicy(
                        access=False,
                        row_filters=list(m.security.row_filters) if m.security else [],
                    )

        return graph

    @staticmethod
    def _belongs_to_project(path: Path, root: Path) -> bool:
        """A nested directory with its own model config is a separate project."""
        return not any(
            (parent / "model.yaml").exists() or (parent / "model.yml").exists()
            for parent in path.parents
            if parent != root and root in parent.parents
        )

    @staticmethod
    def _is_topic_file(path: Path) -> bool:
        """Whether a path is an Omni topic file (``*.topic.yaml``/``*.topic.yml``)."""
        name = path.name.lower()
        return name.endswith((".topic.yaml", ".topic.yml", ".topic"))

    @classmethod
    def _glob_topics(cls, directory: Path) -> list[Path]:
        """Find all topic files under a directory."""
        return sorted(
            path
            for path in directory.rglob("*")
            if path.is_file() and cls._is_topic_file(path) and cls._belongs_to_project(path, directory)
        )

    @classmethod
    def _is_model_or_relationships_file(cls, path: Path) -> bool:
        """Whether a candidate view file is actually a model/relationships file."""
        name = path.name.lower()
        if name in ("model.yaml", "model.yml", "relationships.yaml", "relationships.yml"):
            return True
        # Topic files are handled separately; never treat them as views.
        return cls._is_topic_file(path)

    @staticmethod
    def _load_relationships_list(relationships_file: Path) -> list[dict[str, Any]]:
        """Load a bare top-level list of joins from a relationships file."""
        with open(relationships_file) as f:
            data = _yaml_safe_load(f)

        if data is None:
            return []
        # Current Omni: bare list. Be tolerant of a wrapping ``relationships:`` key.
        if isinstance(data, dict):
            data = data.get("relationships") or []
        if not isinstance(data, list):
            return []
        return [rel for rel in data if isinstance(rel, dict)]

    def _parse_view(self, file_path: Path, referenced: set[str]) -> Model | None:
        """Parse Omni view YAML into sqlctx model.

        Args:
            file_path: Path to view YAML file

        Returns:
            Model instance or None
        """
        text = file_path.read_text()
        view = _yaml_safe_load(text)

        if not view or not isinstance(view, dict):
            return None

        if "query" in view or ("extends" in view and not any(view.get(key) for key in ("sql", "table", "table_name"))):
            detail = "Omni query and extends-only views require vendor query semantics; materialize the view or provide explicit SQL"
            record_import_note("query_view", detail, severity="unsupported", source="omni", location=str(file_path))
            raise ValueError(detail)

        # Logical references use the header or filename, independently of
        # the physical catalog, schema and table_name.
        stem = re.sub(r"\.view(?:\.ya?ml)?$|\.ya?ml$", "", file_path.name, flags=re.IGNORECASE)
        header = re.search(r"^\s*#\s*Reference this view as\s+[`\"']?([\w]+)", text, re.MULTILINE)
        schema = view.get("schema")
        table_name = view.get("table_name") or view.get("table")
        legacy = f"{schema}__{table_name}" if schema and table_name else None
        fallback = legacy if legacy and legacy in referenced and stem not in referenced else stem
        name = view.get("name") or (header.group(1) if header else fallback)
        sql = view.get("sql")
        table = None
        if not sql:
            if view.get("catalog") and not schema:
                raise ValueError(f"Omni catalog requires a schema in {name}")
            if not schema and not view.get("table_name") and view.get("table"):
                # The legacy table shorthand can be a qualified SQL source.
                table = view["table"]
            else:
                parts = (view.get("catalog"), schema, table_name or stem)
                table = ".".join(exp.to_identifier(part).sql() for part in parts if part)

        # Parse dimensions
        dimensions = []
        keys = []
        fields = view.get("dimensions") or {}

        for dim_name, dim_def in fields.items():
            if dim_def is None:
                dim_def = {}

            dim = self._parse_dimension(dim_name, dim_def, name, fields)
            if dim:
                dimensions.append(dim)

                # Check for primary key
                if dim_def.get("primary_key") is True:
                    keys.append(dim.name)

        compound = view.get("custom_compound_primary_key_sql")
        if compound is not None:
            keys = _compound_columns(compound, name, fields)
        primary_key = keys[0] if len(keys) == 1 else keys or None

        # Parse measures
        metrics = []
        for measure_name, measure_def in (view.get("measures") or {}).items():
            if measure_def is None:
                measure_def = {}
            if _is_graph_measure(measure_def):
                continue

            metric = self._parse_measure(measure_name, measure_def, name, fields)
            if metric:
                metrics.append(metric)

        by_name = {metric.name: metric for metric in metrics}
        for metric in metrics:
            definition = view["measures"][metric.name] or {}
            if "window" in definition:
                metric.sql = _window_sql(metric, view["measures"], name, by_name, fields)
            if definition.get("sql") != metric.sql:
                metric.metadata = {**(metric.metadata or {}), "omni_lowered_sql": metric.sql}

        # Enforce view/field-level access controls and always_where_sql (fail closed).
        security: SecurityPolicy | None = None
        invariant_filters: list[str] = []
        sec_controls: list[str] = [
            key
            for key in ("access_filters", "required_access_grants", "access_grants")
            if view.get(key)
        ]
        for section_name, section in (("dimensions", fields), ("measures", view.get("measures") or {})):
            if not isinstance(section, dict):
                continue
            for member_name, member_def in section.items():
                if isinstance(member_def, dict):
                    for key in ("access_filters", "required_access_grants", "access_grants"):
                        if member_def.get(key):
                            sec_controls.append(f"{section_name}.{member_name}.{key}")

        always_where = view.get("always_where_sql")
        if always_where is not None and always_where != "":
            if isinstance(always_where, str) and "{{" not in always_where and "{%" not in always_where:
                try:
                    remote: set[str] = set()
                    lowered_where = _lower_sql(always_where, name, fields, remote=remote)
                    if remote or not lowered_where.strip():
                        sec_controls.append("always_where_sql")
                    else:
                        invariant_filters.append(lowered_where)
                except Exception:
                    sec_controls.append("always_where_sql")
            else:
                sec_controls.append("always_where_sql")

        if sec_controls:
            security = SecurityPolicy(access=False)
            record_import_feature(
                "access_control",
                "rejected",
                source="omni",
                location=name,
                detail=(
                    f"Omni view '{name}' defines security controls ({', '.join(sec_controls)}) "
                    "that sqlctx cannot enforce; failing closed (access=False)"
                ),
            )

        # Use description if available, otherwise use label
        description = view.get("description")
        if not description:
            description = view.get("label")

        return Model(
            name=name,
            table=table,
            sql=sql,
            description=description,
            primary_key=primary_key,
            dimensions=dimensions,
            metrics=metrics,
            invariant_filters=invariant_filters,
            security=security,
            metadata={"omni_view": deepcopy(view)},
        )

    def _parse_dimension(self, name: str, dim_def: dict[str, Any], owner: str, fields: dict) -> Dimension | None:
        """Parse Omni dimension definition.

        Args:
            name: Dimension name
            dim_def: Dimension definition dict

        Returns:
            Dimension instance or None
        """
        # Map Omni types to sqlctx types
        dim_type_str = dim_def.get("type", "timestamp" if "timeframes" in dim_def else "string")
        type_mapping = {
            "string": "categorical",
            "number": "numeric",
            "date": "time",
            "timestamp": "time",
            "yesno": "boolean",
        }

        dim_type = type_mapping.get(dim_type_str, "categorical")

        sql = dim_def.get("sql", name)
        remote = set()
        if sql:
            sql = _lower_sql(sql, owner, fields, stack=(name,), remote=remote)
            if remote:
                record_import_note(
                    "cross_view_dimension",
                    f"{owner}.{name} references another view and is retained for Omni export only.",
                    severity="unsupported",
                    source="omni",
                )

        # Handle timeframes for time dimensions. Omni allows multiple timeframes per
        # time dimension; map the first to the base granularity and keep the full
        # list as supported_granularities.
        timeframe_mapping = {
            "date": "day",
            "day": "day",
            "week": "week",
            "month": "month",
            "quarter": "quarter",
            "year": "year",
            "hour": "hour",
            "minute": "minute",
            "second": "second",
        }
        timeframes = dim_def.get("timeframes")
        granularity = None
        supported_granularities = None
        if dim_type == "time" and timeframes:
            if not isinstance(timeframes, list):
                timeframes = [timeframes]
            mapped = [timeframe_mapping[tf] for tf in timeframes if tf in timeframe_mapping]
            if mapped:
                granularity = mapped[0]
                # De-duplicate while preserving order.
                supported_granularities = list(dict.fromkeys(mapped))

        # Preserve Omni-specific dimension metadata that has no first-class field.
        metadata: dict[str, Any] = {}
        if remote:
            metadata["omni_cross_view_dimension"] = True
        if dim_def.get("sql") and sql != dim_def["sql"]:
            metadata["omni_lowered_sql"] = sql
        for key in ("synonyms", "all_values", "sample_values", "suggestion_list", "bin_boundaries"):
            if key in dim_def and dim_def[key] is not None:
                metadata[key] = dim_def[key]
        if dim_def.get("order_by_field") is not None:
            metadata["order_by_field"] = dim_def["order_by_field"]
        if timeframes:
            metadata["timeframes"] = timeframes
            metadata["omni_timeframes"] = {
                "source": deepcopy(dim_def["timeframes"]),
                "granularity": granularity,
                "supported_granularities": deepcopy(supported_granularities),
            }

        return Dimension(
            name=name,
            type=dim_type,
            sql=sql,
            label=dim_def.get("label"),
            granularity=granularity,
            supported_granularities=supported_granularities,
            description=dim_def.get("description"),
            format=dim_def.get("format"),
            public=not bool(dim_def.get("hidden", False)),
            metadata=metadata or None,
        )

    def _parse_measure(self, name: str, measure_def: dict[str, Any], owner: str, fields: dict) -> Metric | None:
        """Parse Omni measure definition.

        Args:
            name: Measure name
            measure_def: Measure definition dict

        Returns:
            Metric instance or None
        """
        measure_public = not bool(measure_def.get("hidden", False))
        # Check for time comparison pattern first (date_offset_from_query + cancel_query_filter)
        filter_defs = measure_def.get("filters", {})
        if filter_defs:
            if not isinstance(filter_defs, dict):
                raise ValueError(f"Unsupported Omni filters in {owner}.{name}")
            for field, conditions in filter_defs.items():
                if isinstance(conditions, dict):
                    has_offset = "date_offset_from_query" in conditions
                    has_cancel = conditions.get("cancel_query_filter") is True

                    if has_offset and has_cancel:
                        if len(filter_defs) != 1 or len(conditions) != 2:
                            raise ValueError(f"Unsupported Omni filter on time comparison {owner}.{name}")
                        # This is a time comparison measure
                        offset_str = conditions["date_offset_from_query"]

                        # Parse offset to determine comparison type
                        # e.g., "2 years" -> yoy, "1 month" -> mom, "1 week" -> wow
                        comparison_type = self._parse_time_offset_to_comparison(offset_str)

                        # Extract base measure name - typically the measure name minus suffix
                        # e.g., "count_signups_same_time_two_years_previously" -> "count_signups"
                        base_metric = self._extract_base_metric_name(name)

                        return Metric(
                            name=name,
                            type="time_comparison",
                            base_metric=base_metric,
                            comparison_type=comparison_type,
                            time_offset=offset_str,
                            calculation="difference",  # Omni defaults to difference
                            label=measure_def.get("label"),
                            description=measure_def.get("description"),
                            public=measure_public,
                            metadata={
                                "omni_time_comparison": {
                                    "definition": deepcopy(measure_def),
                                    "time_offset": offset_str,
                                    "comparison_type": comparison_type,
                                    "base_metric": base_metric,
                                }
                            },
                        )

        # Only map aggregations with the same native semantics.
        agg_type_str = measure_def.get("aggregate_type", "")
        type_mapping = {
            "count": "count",
            "count_distinct": "count_distinct",
            "sum": "sum",
            "average": "avg",
            "avg": "avg",
            "min": "min",
            "max": "max",
            "median": "median",
            "stddev": "stddev",
            "stddev_pop": "stddev_pop",
            "variance": "variance",
            "variance_pop": "variance_pop",
            # Omni percentile/list and the *_distinct_on variants have no direct
            # sqlctx aggregation. The distinct-on measures deduplicate rows by a
            # custom primary key before aggregating; collapsing them to a plain
            # sum/avg/median would silently drop the dedup and overcount whenever the
            # source rows fan out. Leave agg unset so they parse as derived/custom-SQL
            # measures (with the original aggregate_type and custom_primary_key_sql in
            # metadata) rather than mislabeling the aggregation.
        }

        if not isinstance(agg_type_str, str):
            raise ValueError(f"Invalid Omni aggregate_type in {owner}.{name}")
        agg = type_mapping.get(agg_type_str)
        sql = measure_def.get("sql")
        if agg and agg != "count" and not sql:
            raise ValueError(f"Missing SQL for Omni aggregate_type {agg_type_str!r} in {owner}.{name}")
        remote = set()
        if sql:
            sql = _lower_sql(sql, owner, fields, remote=remote)
        # A simple aggregate's operand is projected before joins. Keep
        # remote fields inside a full derived expression at the joined grain.
        if remote and filter_defs:
            raise ValueError(f"Unsupported Omni filter on cross-view aggregate {owner}.{name}")
        if sql and (remote or (not agg and not filter_defs and agg_type_str not in _DISTINCT_ON)):
            sql = _projected_sql(measure_def["sql"], owner, fields)
        if agg and sql and remote:
            sql = f"COUNT(DISTINCT {sql})" if agg == "count_distinct" else f"{agg.upper()}({sql})"
            agg = None
        elif agg_type_str and not agg:
            if agg_type_str in _DISTINCT_ON:
                record_import_note(
                    "aggregate_type",
                    f"{owner}.{name} retains {agg_type_str} for Omni export only. Its key-based deduplication is unsupported.",
                    severity="unsupported",
                    source="omni",
                )
            elif agg_type_str == "percentile" and sql:
                percentile = measure_def.get("percentile")
                if type(percentile) not in (int, float) or not 0 <= percentile <= 100:
                    raise ValueError(f"Invalid Omni percentile in {owner}.{name}")
                sql = f"QUANTILE_CONT({sql}, {percentile / 100})"
            elif agg_type_str == "list" and sql:
                sql = f"LISTAGG({sql}, ', ')"
            else:
                raise ValueError(f"Unknown Omni aggregate_type or missing SQL for {agg_type_str!r} in {owner}.{name}")

        # Parse regular filters
        filters = []
        if filter_defs:
            for field, conditions in filter_defs.items():
                if isinstance(field, str) and isinstance(conditions, dict) and conditions:
                    reference = field if field.startswith("${") else "${" + field + "}"
                    if not re.fullmatch(r"\$\{\s*\w+(?:\.\w+)?\s*\}", reference):
                        raise ValueError(f"Unsupported Omni filter field {field!r} in {owner}.{name}")
                    field_sql = _lower_sql(reference, owner, fields, remote=remote)
                    if remote:
                        raise ValueError(f"Unsupported Omni cross-view filter {field!r} in {owner}.{name}")
                    for operator, value in conditions.items():
                        rendered = self._render_filter(field_sql, operator, value)
                        if not rendered:
                            raise ValueError(f"Unsupported Omni filter {field}.{operator} in {owner}.{name}")
                        filters.append(rendered)
                else:
                    raise ValueError(f"Unsupported Omni filter for {field} in {owner}.{name}")

        # Preserve Omni-specific measure metadata that has no first-class field.
        metadata: dict[str, Any] = {}
        if agg_type_str:
            metadata["aggregate_type"] = agg_type_str
        if agg_type_str and not agg:
            metadata["omni_wrapped_aggregate"] = True
        if filter_defs:
            metadata["omni_filters"] = {"source": deepcopy(filter_defs), "lowered": filters or None}
        if measure_def.get("synonyms") is not None:
            metadata["synonyms"] = measure_def["synonyms"]
        if measure_def.get("percentile") is not None:
            metadata["percentile"] = measure_def["percentile"]
        if measure_def.get("custom_primary_key_sql") is not None:
            metadata["custom_primary_key_sql"] = measure_def["custom_primary_key_sql"]

        # Determine metric type
        metric_type = None
        if not agg and sql and not filters:
            # Custom SQL without standard aggregation
            metric_type = "derived"

        # Let Metric split a plain SQL aggregate into its function and
        # operand when a filter has to run before aggregation. Derived
        # expressions would otherwise silently ignore the filter.
        metric = Metric(
            name=name,
            type=metric_type,
            agg=agg,
            sql=sql,
            filters=filters if filters else None,
            label=measure_def.get("label"),
            description=measure_def.get("description"),
            format=measure_def.get("format"),
            public=measure_public,
            metadata=metadata or None,
        )
        if filters and not agg:
            if not metric.agg or agg_type_str:
                raise ValueError(f"Unsupported Omni filter on derived measure {owner}.{name}")
            metric.metadata = {**metadata, "omni_inferred_aggregate": metric.agg}
        return metric

    @staticmethod
    def _render_filter(field: str, operator: str, value: Any) -> str | None:
        """Render an Omni filter condition into a SQL WHERE fragment.

        Return ``None`` for an unknown operator so the caller can reject it.
        """

        def quote(val: Any) -> str:
            # Numbers and booleans are emitted bare; everything else is quoted.
            if isinstance(val, bool):
                return "TRUE" if val else "FALSE"
            if isinstance(val, (int, float)):
                return str(val)
            return "'" + str(val).replace("'", "''") + "'"

        if isinstance(value, (list, tuple)):
            if not value or any(isinstance(item, (list, dict)) or item is None for item in value):
                return None
            if operator == "between" and len(value) == 2:
                return f"{field} BETWEEN {quote(value[0])} AND {quote(value[1])}"
            if operator in ("is", "is_not", "not"):
                op = "IN" if operator == "is" else "NOT IN"
                return f"{field} {op} ({', '.join(map(quote, value))})"
            return None
        if isinstance(value, dict):
            return None
        if operator == "is":
            return f"{field} IS NULL" if value is None else f"{field} = {quote(value)}"
        if operator in ("is_not", "not"):
            return f"{field} IS NOT NULL" if value is None else f"{field} != {quote(value)}"
        if value is None:
            return None
        if operator == "greater_than":
            return f"{field} > {quote(value)}"
        if operator == "greater_than_or_equal_to":
            return f"{field} >= {quote(value)}"
        if operator == "less_than":
            return f"{field} < {quote(value)}"
        if operator == "less_than_or_equal_to":
            return f"{field} <= {quote(value)}"
        if operator in ("contains", "starts_with", "ends_with"):
            escaped = str(value).replace("!", "!!").replace("%", "!%").replace("_", "!_")
            pattern = ("" if operator == "starts_with" else "%") + escaped + ("" if operator == "ends_with" else "%")
            return f"{field} LIKE {quote(pattern)}" + (" ESCAPE '!'" if escaped != str(value) else "")
        return None

    def _parse_time_offset_to_comparison(self, offset: str) -> str:
        """Parse Omni time offset string to comparison_type.

        Args:
            offset: Offset string like "2 years", "1 month", "1 week"

        Returns:
            Comparison type: yoy, mom, wow, dod, qoq, or prior_period
        """
        offset_lower = offset.lower().strip()

        # Check for common patterns
        if "year" in offset_lower:
            return "yoy"
        elif "month" in offset_lower:
            return "mom"
        elif "week" in offset_lower:
            return "wow"
        elif "day" in offset_lower:
            return "dod"
        elif "quarter" in offset_lower:
            return "qoq"
        else:
            # Default to prior_period for custom offsets
            return "prior_period"

    def _extract_base_metric_name(self, comparison_name: str) -> str:
        """Extract base metric name from time comparison metric name.

        Args:
            comparison_name: Name like "revenue_yoy" or "count_signups_same_time_two_years_previously"

        Returns:
            Base metric name (best guess)
        """
        # Common suffixes to remove
        suffixes = [
            "_yoy",
            "_mom",
            "_wow",
            "_dod",
            "_qoq",
            "_same_time_two_years_previously",
            "_same_time_one_year_previously",
            "_same_time_last_month",
            "_same_time_last_week",
            "_previous_period",
            "_prior_period",
        ]

        name = comparison_name
        for suffix in suffixes:
            if name.endswith(suffix):
                return name[: -len(suffix)]

        # If no known suffix, return as-is and let user fix it
        return comparison_name

    def _parse_relationships_list(self, relationships_list: list[dict[str, Any]], graph: SemanticGraph) -> None:
        """Parse a list of Omni join definitions into relationships.

        Args:
            relationships_list: List of join dicts (``join_from_view``,
                ``join_to_view``, ``relationship_type``, ``on_sql``, ...).
            graph: Semantic graph to add relationships to
        """
        # Omni cardinalities mapped to sqlctx relationship types.
        # ``assumed_many_to_one`` is Omni's auto-inferred variant of many_to_one.
        type_mapping = {
            "one_to_one": "one_to_one",
            "many_to_one": "many_to_one",
            "assumed_many_to_one": "many_to_one",
            "one_to_many": "one_to_many",
            "many_to_many": "many_to_many",
        }

        for rel_def in relationships_list:
            if not isinstance(rel_def, dict):
                continue

            from_view = rel_def.get("join_from_view")
            to_view = rel_def.get("join_to_view")

            if not graph.models:
                # A standalone relationships.yaml or model.yaml contains no
                # view definitions. The project directory supplies both ends.
                record_import_note(
                    "relationship",
                    f"Load the Omni project directory to resolve the join from {from_view!r} to {to_view!r}.",
                    severity="unsupported",
                    source="omni",
                )
                continue
            if not from_view or not to_view:
                raise ValueError("Omni relationship requires join_from_view and join_to_view")
            if rel_def.get("where_sql"):
                raise ValueError("Omni where_sql cannot be discarded or folded into a join predicate")
            if rel_def.get("join_from_view_as"):
                raise ValueError("Omni join_from_view_as requires a source role")
            role = rel_def.get("join_to_view_as") or to_view
            if role == from_view or (role != to_view and role in graph.models):
                raise ValueError(f"Omni relationship role {role!r} conflicts with an existing view")

            rel_type_str = rel_def.get("relationship_type", "many_to_one")
            if rel_type_str not in type_mapping:
                raise ValueError(f"Unsupported Omni relationship_type {rel_type_str!r}")
            rel_type = type_mapping[rel_type_str]

            # Preserve Omni join metadata with no first-class field.
            metadata: dict[str, Any] = {}
            if rel_def.get("join_type") is not None:
                metadata["omni_join_type"] = rel_def["join_type"]
                join_types = {
                    "always_left": "left",
                    "left": "left",
                    "inner": "inner",
                    "full_outer": "full",
                    "right": "right",
                }
                if rel_def["join_type"] not in join_types:
                    raise ValueError(f"Unsupported Omni join_type {rel_def['join_type']!r}")
                metadata["bsl_how"] = join_types[rel_def["join_type"]]
            if rel_def.get("reversible") is not None:
                if not isinstance(rel_def["reversible"], bool):
                    raise ValueError("Omni relationship reversible must be a boolean")
                metadata["reversible"] = rel_def["reversible"]
            if rel_type_str == "assumed_many_to_one":
                metadata["assumed"] = True
            for key in ("id", "join_to_view_as", "join_to_view_as_label"):
                if key in rel_def:
                    metadata[key] = rel_def[key]
            if from_view not in graph.models:
                raise ValueError(f"Unknown Omni relationship source {from_view!r}")
            if to_view not in graph.models:
                # Partial projects may declare joins to a separately loaded model.
                record_import_note(
                    "relationship",
                    f"Omni relationship {from_view}.{role} references unloaded view {to_view!r}",
                    severity="unsupported",
                    source="omni",
                )
            on_sql = rel_def.get("on_sql")
            if not on_sql:
                raise ValueError(f"Missing Omni on_sql for {from_view!r} -> {to_view!r}")
            if "{{" in on_sql:
                raise ValueError("Templated Omni join predicates cannot be imported as executable SQL")
            predicate = parse_sql_fragment(_rewrite_references(on_sql, lambda ref: ref))
            if predicate is None:
                raise ValueError(f"Invalid Omni on_sql: {on_sql}")
            # Omni accepts the alias and the original view in the same predicate.
            # On a self join, the unaliased name always denotes the source.
            if to_view != from_view and role != to_view:
                for column in predicate.find_all(exp.Column):
                    if column.table == to_view:
                        column.set("table", exp.to_identifier(role))
            foreign_key, primary_key = self._join_keys(predicate, from_view, role, rel_type)
            if rel_type == "many_to_many" and not foreign_key:
                raise ValueError("Omni many-to-many relationships require equality keys")
            join_sql = None
            if not foreign_key:
                sources = {from_view: graph.models[from_view], role: graph.models.get(to_view)}
                join_sql = self._join_sql(predicate, from_view, role, sources)
                if join_sql != self._join_sql(predicate, from_view, role):
                    metadata["omni_join_predicate"] = predicate.sql()
            relationship = Relationship(
                name=role,
                target_model=to_view if role != to_view else None,
                type=rel_type,
                foreign_key=foreign_key,
                primary_key=primary_key,
                sql=join_sql,
                metadata=metadata or None,
            )
            graph.models[from_view].relationships.append(relationship)

    @staticmethod
    def _join_keys(
        predicate: exp.Expression, from_view: str, to_view: str, rel_type: str
    ) -> tuple[str | list[str] | None, str | list[str] | None]:
        """Extract ``(foreign_key, primary_key)`` from an Omni ``on_sql`` join.

        The relationship is always attached to ``from_view`` with ``name=to_view``,
        but sqlctx's interpretation of ``foreign_key``/``primary_key`` depends on
        the cardinality (see ``Relationship``):

        - ``many_to_one`` (from_view holds the FK): ``foreign_key`` is the from_view
          column and ``primary_key`` is the to_view column.
        - ``one_to_many`` / ``one_to_one`` (to_view holds the FK): ``foreign_key`` is
          the to_view column (the FK in the related model) and ``primary_key`` is the
          from_view column (the local key). Assigning these the other way around
          reverses the join and produces invalid SQL.
        """
        source_keys, target_keys = [], []
        predicate = predicate.unnest()
        for pair in predicate.flatten() if isinstance(predicate, exp.And) else [predicate]:
            if not isinstance(pair, exp.EQ) or not all(
                isinstance(side, exp.Column) and len(side.parts) == 2 for side in (pair.left, pair.right)
            ):
                return None, None
            columns = {side.table: side.name for side in (pair.left, pair.right)}
            if set(columns) != {from_view, to_view}:
                return None, None
            source_keys.append(columns[from_view])
            target_keys.append(columns[to_view])
        if rel_type in ("one_to_many", "one_to_one"):
            source_keys, target_keys = target_keys, source_keys
        if len(source_keys) == 1:
            return source_keys[0], target_keys[0]
        return source_keys, target_keys

    @staticmethod
    def _join_sql(
        predicate: exp.Expression, from_view: str, to_view: str, sources: dict[str, Model | None] | None = None
    ) -> str:
        """Translate the full predicate, including non-equi and compound joins."""

        def calculated(model: Model | None, name: str) -> str | None:
            dim = model.get_dimension(name) if model else None
            if dim and (sql := strip_model_qualifier(dim.sql_expr)) != name:
                return sql
            return None

        def rewrite(node):
            if isinstance(node, exp.Column):
                if len(node.parts) != 2 or node.table not in (from_view, to_view):
                    raise ValueError(f"Unsupported Omni join reference {node.sql()!r}")
                side = "{from}" if node.table == from_view else "{to}"
                # Custom join predicates read physical inputs in the native
                # engine. Translate each calculated field on its own side.
                model = sources.get(node.table) if sources else None
                if sql := calculated(model, node.name):
                    expression = parse_sql_fragment(sql)
                    if expression is None:
                        raise ValueError(f"Invalid Omni join dimension {node.sql()!r}")
                    for column in expression.find_all(exp.Column):
                        if column.table or calculated(model, column.name):
                            raise ValueError(f"Ambiguous physical input in Omni join dimension {node.sql()!r}")
                        column.set("table", exp.Var(this=side))
                    return expression if isinstance(expression, exp.Column) else exp.Paren(this=expression)
                return exp.Var(this=f"{side}.{node.this.sql()}")
            return node

        return predicate.transform(rewrite).sql()

    @staticmethod
    def _project_path(directory: Path, relative: str) -> Path:
        """Restore nested source paths without accepting traversal or symlink escapes."""
        parts = Path(relative).parts
        if not parts or Path(relative).is_absolute():
            raise ValueError(f"Unsafe Omni output path: {relative!r}")
        path = directory
        for part in parts:
            path = output_child(path, part)
        return path

    def _parse_topic(self, topic_file: Path, graph: SemanticGraph) -> None:
        """Parse an Omni topic file (base view + nested joins).

        Topics are recorded on ``graph.topics`` and their joins are realized as
        ``many_to_one`` relationships from each parent view to its joined views
        (mirroring how Omni traverses joins from a base view).

        Args:
            topic_file: Path to ``*.topic.yaml`` file
            graph: Semantic graph to add topic + relationships to
        """
        with open(topic_file) as f:
            topic_def = _yaml_safe_load(f)

        if not topic_def or not isinstance(topic_def, dict):
            return

        base_view = topic_def.get("base_view")
        if not base_view:
            return

        # Flatten the nested joins map into (parent_view, joined_view) edges.
        joins = topic_def.get("joins") or {}
        joined_views: list[str] = []
        edges: list[tuple[str, str]] = []

        def walk(parent: str, joins_map: Any) -> None:
            if not isinstance(joins_map, dict):
                return
            for joined_view, nested in joins_map.items():
                joined_views.append(joined_view)
                edges.append((parent, joined_view))
                parent_model = graph.models.get(parent)
                relation = (
                    next((rel for rel in parent_model.relationships if rel.name == joined_view), None)
                    if parent_model
                    else None
                )
                walk(relation.related_model if relation else joined_view, nested)

        walk(base_view, joins)

        topic_record = {
            "name": re.sub(r"\.topic(?:\.ya?ml)?$", "", topic_file.name, flags=re.IGNORECASE).lower(),
            "label": topic_def.get("label"),
            "description": topic_def.get("description"),
            "base_view": base_view,
            "joined_views": joined_views,
        }
        graph.topics.append(topic_record)

        # Realize the join graph as relationships (skip duplicates already present).
        for parent, joined_view in edges:
            parent_model = graph.models.get(parent)
            if parent_model is None:
                continue
            if any(joined_view in (rel.name, rel.related_model) for rel in parent_model.relationships):
                continue
            parent_model.relationships.append(
                Relationship(
                    name=joined_view,
                    type="many_to_one",
                    metadata={"source": "topic", "topic": topic_record["name"]},
                )
            )

        topic_sec_keys = [
            key
            for key in ("access_filters", "required_access_grants", "access_grants", "always_where_sql")
            if topic_def.get(key)
        ]
        if topic_sec_keys:
            base_model = graph.models.get(base_view)
            if base_model is not None:
                base_model.security = SecurityPolicy(
                    access=False,
                    row_filters=list(base_model.security.row_filters) if base_model.security else [],
                )
            record_import_feature(
                "access_control",
                "rejected",
                source="omni",
                location=topic_record["name"],
                detail=(
                    f"Omni topic '{topic_record['name']}' defines security controls ({', '.join(topic_sec_keys)}) "
                    "that sqlctx cannot enforce; failing closed (access=False)"
                ),
            )

    def export(self, graph: SemanticGraph, output_path: str | Path) -> None:
        """Export semantic graph to Omni view format.

        Args:
            graph: Semantic graph to export
            output_path: Path to output directory
        """
        output_path = Path(output_path)

        # Resolve inheritance first
        from sqlctx.core.inheritance import resolve_model_inheritance

        resolved_models = resolve_model_inheritance(graph.models)

        security_problems = [
            (
                "security",
                model_name,
                f"Model '{model_name}' defines security policies that Omni export cannot preserve",
            )
            for model_name, model in resolved_models.items()
            if model.security is not None
        ]
        reject_unsupported_export("omni", security_problems)

        placed: dict[str, dict] = {}
        rejected = []
        for name in graph_only_metric_names(graph, resolved_models):
            metric = graph.metrics[name]
            result = _graph_measure(metric, resolved_models, graph.metric_owners.get(name))
            if result is None:
                rejected.append(name)
            else:
                owner, definition = result
                placed.setdefault(owner, {})[name] = definition
        if rejected:
            detail = "Graph-level metrics have no omni model placement: " + ", ".join(rejected)
            record_export_feature("graph_metrics", "rejected", source="omni", detail=detail)
            raise ValueError(detail)

        project = graph.metadata.get("omni", {})
        self._validate_topics(project.get("topics", {}), resolved_models)
        for model in resolved_models.values():
            for rel in model.relationships:
                if not rel.active or rel.type == "cross" or rel.through:
                    raise ValueError(f"Unsupported Omni relationship {model.name}.{rel.name}")
                if rel.name != rel.related_model and (
                    rel.related_model not in resolved_models
                    or rel.name in resolved_models
                    or not re.fullmatch(r"[A-Za-z_]\w*", rel.name)
                ):
                    raise ValueError(
                        f"Omni export cannot represent relationship role {rel.name!r} "
                        f"with target view {rel.related_model!r}"
                    )

        # Reject invalid view definitions before creating a partial project.
        views = {model.name: self._export_view(model) for model in resolved_models.values()}
        output_path.mkdir(parents=True, exist_ok=True)

        # Create views directory
        views_dir = output_child(output_path, "views")
        views_dir.mkdir(exist_ok=True)

        # Export each model as a view file
        for model in resolved_models.values():
            view = views[model.name]
            if model.name in placed:
                view.setdefault("measures", {}).update(placed[model.name])
            relative = project.get("view_paths", {}).get(model.name)
            file_path = (
                self._project_path(output_path, relative)
                if relative
                else output_child(views_dir, f"{model.name}.view.yaml")
            )
            file_path.parent.mkdir(parents=True, exist_ok=True)
            with open(file_path, "w") as f:
                # Omni's git layout resolves view identity from the header,
                # independently of the optional name in the YAML mapping.
                if relative and re.fullmatch(r"[A-Za-z_]\w*", model.name):
                    f.write(f"# Reference this view as {model.name}\n")
                yaml.dump(view, f, default_flow_style=False, sort_keys=False)

        # Keep model-wide configuration and topics independent of join definitions.
        model_config = deepcopy(project.get("model", {}))
        model_config.pop("relationships", None)
        # An imported legacy model may contain only relationships. Still replace
        # that file after moving its joins, otherwise in-place export leaves the
        # original definitions behind and import reads both versions.
        if model_config or "model" in project:
            output_child(output_path, "model.yaml").write_text(yaml.safe_dump(model_config, sort_keys=False))
        legacy_model_file = output_child(output_path, "model.yml")
        if legacy_model_file.exists():
            legacy_config = _yaml_safe_load(legacy_model_file.read_text()) or {}
            if isinstance(legacy_config, dict) and "relationships" in legacy_config:
                legacy_config.pop("relationships")
                legacy_model_file.write_text(yaml.safe_dump(legacy_config, sort_keys=False))
        for relative, topic in project.get("topics", {}).items():
            topic_path = self._project_path(output_path, relative)
            topic_path.parent.mkdir(parents=True, exist_ok=True)
            topic_path.write_text(yaml.safe_dump(topic, sort_keys=False))
        self._export_relationships(resolved_models, output_path)

    @staticmethod
    def _validate_topics(topics: dict, models: dict[str, Model]) -> None:
        """Do not replay topic references that conflict with edited graph topology."""

        def reject(path: str, detail: str) -> None:
            message = f"Omni topic {path!r} {detail}; update or remove retained topic metadata before exporting"
            record_export_feature("topic_configuration", "rejected", source="omni", detail=message)
            raise ValueError(message)

        def walk(path: str, parent: str, joins: Any) -> None:
            if not isinstance(joins, dict):
                return
            for target, nested in joins.items():
                relation = next(
                    (
                        rel
                        for rel in models[parent].relationships
                        if target in (rel.name, rel.related_model) and rel.active
                    ),
                    None,
                )
                if target not in models and (not relation or relation.related_model not in models):
                    reject(path, f"references missing view {target!r}")
                if not relation:
                    reject(path, f"references removed or inactive relationship {parent}.{target}")
                walk(path, relation.related_model, nested)

        for path, topic in topics.items():
            if not isinstance(topic, dict) or not topic.get("base_view"):
                continue
            base = topic["base_view"]
            if base not in models:
                reject(path, f"references missing base view {base!r}")
            walk(path, base, topic.get("joins"))

    def _export_view(self, model: Model) -> dict[str, Any]:
        """Export model to Omni view definition.

        Args:
            model: Model to export

        Returns:
            View definition dictionary
        """
        view: dict[str, Any] = deepcopy((model.metadata or {}).get("omni_view", {}))
        view["name"] = model.name
        original_dimensions = view.pop("dimensions", {}) or {}
        original_measures = view.pop("measures", {}) or {}
        original_compound = view.get("custom_compound_primary_key_sql")

        if model.description:
            if "description" in view:
                view["description"] = model.description
            elif "label" not in view:
                view["label"] = model.description

        for key in ("schema", "catalog", "table_name", "table", "sql", "custom_compound_primary_key_sql"):
            view.pop(key, None)
        if not model.description:
            view.pop("description", None)
            view.pop("label", None)

        if model.table:
            source = parse_one(model.table, into=exp.Table)
            if not 1 <= len(source.parts) <= 3 or not all(isinstance(part, exp.Identifier) for part in source.parts):
                raise ValueError(f"Unsupported Omni table {model.table!r}")
            view.update(
                zip(("catalog", "schema", "table_name")[-len(source.parts) :], (part.name for part in source.parts))
            )

        if model.sql:
            view["sql"] = model.sql

        # Don't add separate description field since we used it for label

        # Export dimensions
        dimensions: dict[str, Any] = {}
        # A reference can change meaning even if its own SQL was not edited.
        # Compare with the live, already expanded dimension SQL independently
        # of declaration order before restoring native field references.
        current = {dim.name: {"sql": _rewrite_references(dim.sql)} if dim.sql else {} for dim in model.dimensions}

        def unchanged(sql: str) -> bool:
            return _lower_sql(sql, model.name, original_dimensions) == _lower_sql(sql, model.name, current)

        for dim in model.dimensions:
            dim_def: dict[str, Any] = deepcopy(original_dimensions.get(dim.name) or {})
            for key in ("type", "sql", "label", "description", "format", "primary_key", "timeframes"):
                dim_def.pop(key, None)

            # Map sqlctx types to Omni types
            type_mapping = {
                "categorical": "string",
                "numeric": "number",
                "time": "timestamp",
                "boolean": "yesno",
            }
            original_dim = original_dimensions.get(dim.name) or {}
            if dim.type == "time" and original_dim.get("type") == "date":
                dim_def["type"] = "date"
            elif dim.type in type_mapping:
                dim_def["type"] = type_mapping[dim.type]

            # Add SQL - convert {model} to ${TABLE}
            if (
                dim.sql
                and dim.sql == (dim.metadata or {}).get("omni_lowered_sql")
                and original_dim.get("sql")
                and unchanged(original_dim["sql"])
            ):
                dim_def["sql"] = original_dim["sql"]
            elif dim.sql and dim.sql != dim.name:
                dim_def["sql"] = current[dim.name]["sql"]

            if dim.label:
                dim_def["label"] = dim.label

            if dim.description:
                dim_def["description"] = dim.description
            if dim.format:
                dim_def["format"] = dim.format
            for key in (
                "synonyms",
                "all_values",
                "sample_values",
                "suggestion_list",
                "bin_boundaries",
                "order_by_field",
            ):
                if key in (dim.metadata or {}):
                    dim_def[key] = deepcopy(dim.metadata[key])

            # Only replay source timeframes while the native time properties match.
            if dim.type == "time":
                granularity_mapping = {
                    "second": "second",
                    "minute": "minute",
                    "hour": "hour",
                    "day": "date",
                    "week": "week",
                    "month": "month",
                    "quarter": "quarter",
                    "year": "year",
                }
                original = (dim.metadata or {}).get("omni_timeframes")
                if original and all(
                    original[key] == getattr(dim, key) for key in ("granularity", "supported_granularities")
                ):
                    dim_def["timeframes"] = deepcopy(original["source"])
                else:
                    grains = list(dim.supported_granularities or [])
                    if dim.granularity:
                        if grains and dim.granularity not in grains:
                            raise ValueError(
                                f"Omni dimension {model.name}.{dim.name} granularity must be included in supported_granularities"
                            )
                        grains = [dim.granularity, *(grain for grain in grains if grain != dim.granularity)]
                    unsupported = set(grains) - granularity_mapping.keys()
                    if unsupported:
                        raise ValueError(f"Unsupported Omni time granularities: {sorted(unsupported)!r}")
                    if grains:
                        dim_def["timeframes"] = [granularity_mapping[grain] for grain in grains]
                if "timeframes" in dim_def and "timeframes" in original_dim and "type" not in original_dim:
                    dim_def.pop("type", None)

            # Mark primary key
            if model.primary_key_columns == [dim.name]:
                dim_def["primary_key"] = True

            dimensions[dim.name] = dim_def

        # Omni marks the key on a dimension. Declare a key column that is not
        # already a dimension so the key survives re-import.
        if len(model.primary_key_columns) == 1 and model.primary_key_columns[0] not in dimensions:
            dimensions[model.primary_key_columns[0]] = {"hidden": True, "primary_key": True}
        if len(model.primary_key_columns) > 1:
            for key in model.primary_key_columns:
                dimensions.setdefault(key, {"hidden": True})
            compound = model.primary_key_columns
            if original_compound and _compound_columns(original_compound, model.name, dimensions) == compound:
                compound = original_compound
            view["custom_compound_primary_key_sql"] = compound

        if dimensions:
            view["dimensions"] = dimensions

        # Export measures
        measures: dict[str, Any] = {}
        by_name = {metric.name: metric for metric in model.metrics}
        for metric in model.metrics:
            measure_def: dict[str, Any] = deepcopy(original_measures.get(metric.name) or {})
            for key in ("aggregate_type", "sql", "label", "description", "format", "filters", "window"):
                measure_def.pop(key, None)

            # Handle time_comparison metrics specially
            if metric.type == "time_comparison":
                original = (metric.metadata or {}).get("omni_time_comparison")
                if original and all(
                    original[key] == getattr(metric, key) for key in ("time_offset", "comparison_type", "base_metric")
                ):
                    measure_def.update(deepcopy(original["definition"]))
                    measure_def.pop("label", None)
                    measure_def.pop("description", None)
                else:
                    base = model.get_metric((metric.base_metric or "").split(".")[-1])
                    if base is None or base.agg is None:
                        raise ValueError(f"Omni time comparison {metric.name!r} requires a local aggregate base metric")
                    measure_def["aggregate_type"] = "average" if base.agg == "avg" else base.agg
                    if base.sql:
                        measure_def["sql"] = _rewrite_references(base.sql)
                    time_offset = metric.time_offset or self._comparison_type_to_offset(metric.comparison_type)
                    time_field = model.default_time_dimension or "created_at"
                    measure_def["filters"] = {
                        time_field: {"date_offset_from_query": time_offset, "cancel_query_filter": True}
                    }

                if metric.label:
                    measure_def["label"] = metric.label

                if metric.description:
                    measure_def["description"] = metric.description

                measures[metric.name] = measure_def
                continue

            # Map aggregation type
            if metric.agg:
                type_mapping = {
                    "count": "count",
                    "count_distinct": "count_distinct",
                    "sum": "sum",
                    "avg": "average",
                    "min": "min",
                    "max": "max",
                    "median": "median",
                    "stddev": "stddev",
                    "stddev_pop": "stddev_pop",
                    "variance": "variance",
                    "variance_pop": "variance_pop",
                }
                if metric.agg not in type_mapping:
                    raise ValueError(f"Unsupported Omni aggregation {metric.agg!r}")
                measure_def["aggregate_type"] = type_mapping[metric.agg]

            elif (metric.metadata or {}).get("aggregate_type") in _DISTINCT_ON:
                measure_def["aggregate_type"] = metric.metadata["aggregate_type"]

            original = original_measures.get(metric.name) or {}
            inferred = (metric.metadata or {}).get("omni_inferred_aggregate")
            if metric.type == "ratio":
                inputs = [(ref or "").removeprefix(model.name + ".") for ref in (metric.numerator, metric.denominator)]
                if metric.filters or any(ref not in by_name or ref == metric.name for ref in inputs):
                    raise ValueError(f"Unsupported Omni ratio {model.name}.{metric.name}")
                numerator, denominator = (f"${{{model.name}.{ref}}}" for ref in inputs)
                measure_def["sql"] = f"{numerator} / NULLIF({denominator}, 0)"
            elif (
                metric.sql
                and metric.sql == (metric.metadata or {}).get("omni_lowered_sql")
                and original.get("sql")
                and (not inferred or inferred == metric.agg)
                and unchanged(original["sql"])
                and (
                    "window" not in original
                    or metric.sql == _window_sql(metric, original_measures, model.name, by_name, current)
                )
            ):
                measure_def["sql"] = original["sql"]
                if inferred:
                    measure_def.pop("aggregate_type", None)
                if not metric.agg and (metric.metadata or {}).get("omni_wrapped_aggregate"):
                    measure_def["aggregate_type"] = original["aggregate_type"]
                if not metric.agg and "window" in original:
                    measure_def["window"] = original["window"]
            elif metric.sql:
                sql = metric.sql
                if (
                    metric.type == "derived"
                    and not metric.agg
                    and measure_def.get("aggregate_type") not in _DISTINCT_ON
                ):
                    # Edited derived expressions run over projected fields.
                    # Restore their logical references, even if the original
                    # structured window is no longer valid after a base edit.
                    def projected_ref(column, source):
                        if not column.table and column.name in current and not column.this.quoted:
                            return "${" + column.name + "}"
                        return None

                    sql = rewrite_sql_column_spans(sql, projected_ref, mask_kinds={"placeholder"}) or sql
                measure_def["sql"] = _rewrite_references(sql)

            if metric.label:
                measure_def["label"] = metric.label

            if metric.description:
                measure_def["description"] = metric.description

            if metric.format:
                measure_def["format"] = metric.format
            for key in ("synonyms", "percentile", "custom_primary_key_sql"):
                if key in (metric.metadata or {}):
                    measure_def[key] = deepcopy(metric.metadata[key])
            if measure_def.get("aggregate_type") not in ("percentile", "percentile_distinct_on"):
                measure_def.pop("percentile", None)

            # Preserve the original structured filters for an unedited imported measure.
            original_filters = (metric.metadata or {}).get("omni_filters")
            if (
                original_filters
                and metric.filters == original_filters["lowered"]
                and all(
                    unchanged(field if field.startswith("${") else "${" + field + "}")
                    for field in original_filters["source"]
                )
            ):
                measure_def["filters"] = deepcopy(original_filters["source"])
            # Export filters
            elif metric.filters:
                filters_dict = {}
                operators = {
                    exp.EQ: "is",
                    exp.NEQ: "is_not",
                    exp.GT: "greater_than",
                    exp.GTE: "greater_than_or_equal_to",
                    exp.LT: "less_than",
                    exp.LTE: "less_than_or_equal_to",
                }
                for filter_str in metric.filters:
                    normalized = strip_model_qualifier(filter_str)
                    predicate = parse_sql_fragment(normalized)
                    if type(predicate) not in operators or not isinstance(predicate.left, exp.Column):
                        raise ValueError(f"Unsupported Omni metric filter {filter_str!r}")
                    value = predicate.right
                    if isinstance(value, exp.Boolean):
                        value = value.this
                    elif isinstance(value, exp.Literal):
                        value = (
                            value.this
                            if value.is_string
                            else float(value.this)
                            if "." in value.this
                            else int(value.this)
                        )
                    elif (
                        isinstance(value, exp.Neg) and isinstance(value.this, exp.Literal) and not value.this.is_string
                    ):
                        value = -float(value.this.this)
                    else:
                        raise ValueError(f"Unsupported Omni metric filter value in {filter_str!r}")
                    field = predicate.left.sql().removeprefix(model.name + ".")
                    if _lower_sql("${" + field + "}", model.name, current) != field:
                        raise ValueError(f"Omni dimension changes the meaning of metric filter {filter_str!r}")
                    operator = operators[type(predicate)]
                    if operator in filters_dict.get(field, {}):
                        raise ValueError(f"Repeated Omni metric filter operator for {field!r}")
                    filters_dict.setdefault(field, {})[operator] = value
                measure_def["filters"] = filters_dict

            measures[metric.name] = measure_def

        if measures:
            view["measures"] = measures

        return view

    def _comparison_type_to_offset(self, comparison_type: str | None) -> str:
        """Convert comparison_type to Omni time offset string.

        Args:
            comparison_type: Comparison type (yoy, mom, wow, etc.)

        Returns:
            Offset string like "1 year", "1 month", etc.
        """
        if not comparison_type:
            return "1 year"

        mapping = {
            "yoy": "1 year",
            "mom": "1 month",
            "wow": "1 week",
            "dod": "1 day",
            "qoq": "1 quarter",
        }
        return mapping.get(comparison_type, "1 year")

    def _export_relationships(self, models: dict[str, Model], output_dir: Path) -> None:
        """Export relationships to relationships.yaml, clearing removed joins.

        Args:
            models: Dictionary of resolved models
            output_dir: Output directory path
        """
        relationships = []

        for model in models.values():
            for rel in model.relationships:
                metadata = rel.metadata or {}
                join_type = metadata.get("omni_join_type", "always_left")
                runtime_type = metadata.get("bsl_how") or metadata.get("join_type")
                if runtime_type is not None:
                    join_types = {
                        "left": "always_left",
                        "left_outer": "always_left",
                        "inner": "inner",
                        "full": "full_outer",
                        "outer": "full_outer",
                        "full_outer": "full_outer",
                        "right": "right",
                    }
                    if runtime_type not in join_types:
                        raise ValueError(f"Unsupported Omni join type {runtime_type!r}")
                    mapped_type = join_types[runtime_type]
                    if not (join_type == "left" and mapped_type == "always_left"):
                        join_type = mapped_type
                rel_def = {
                    "join_from_view": model.name,
                    "join_to_view": rel.related_model,
                    "join_type": join_type,
                }

                if (rel.metadata or {}).get("source") == "topic" and not rel.sql and not rel.foreign_key:
                    # Topic curation supplies no join predicate; do not invent one.
                    continue
                if "reversible" in (rel.metadata or {}):
                    rel_def["reversible"] = rel.metadata["reversible"]
                if rel.name != rel.related_model:
                    rel_def["join_to_view_as"] = rel.name
                    if "join_to_view_as_label" in metadata:
                        rel_def["join_to_view_as_label"] = metadata["join_to_view_as_label"]
                if "id" in metadata:
                    rel_def["id"] = metadata["id"]

                # Map relationship type
                type_mapping = {
                    "one_to_one": "one_to_one",
                    "many_to_one": "many_to_one",
                    "one_to_many": "one_to_many",
                    "many_to_many": "many_to_many",
                }
                rel_def["relationship_type"] = type_mapping.get(rel.type, "many_to_one")
                if rel.type == "many_to_one" and metadata.get("assumed"):
                    rel_def["relationship_type"] = "assumed_many_to_one"

                # Build on_sql. Which side holds the foreign vs. primary key
                # depends on cardinality (see Relationship): for many_to_one the
                # from_view holds the FK; for one_to_many / one_to_one the to_view
                # (related model) holds the FK and the from_view contributes its key.
                # A relationship without its own key joins on the declared
                # primary key of the model on that side.
                target = models.get(rel.related_model)
                if rel.type in ("one_to_many", "one_to_one"):
                    from_key = rel.primary_key or model.primary_key or "id"
                    to_key = rel.foreign_key or f"{model.name}_id"
                else:
                    from_key = rel.foreign_key or f"{rel.name}_id"
                    to_key = rel.primary_key or (target.primary_key if target else None) or "id"
                if rel.sql:
                    join_sql = rel.sql
                    if "omni_join_predicate" in metadata:
                        original = parse_sql_fragment(metadata["omni_join_predicate"])
                        sources = {model.name: model, rel.name: target}
                        if original is not None and self._join_sql(original, model.name, rel.name, sources) == join_sql:
                            join_sql = self._join_sql(original, model.name, rel.name)
                    normalized = re.sub(
                        r"('(?:''|[^'])*')|\{(from|to)\}",
                        lambda match: match[0] if match[1] else f"__omni_{match[2]}",
                        join_sql,
                    )
                    predicate = parse_sql_fragment(normalized)
                    if predicate is None:
                        raise ValueError(f"Invalid Omni relationship SQL on {rel.name!r}")

                    def rewrite(node):
                        if isinstance(node, exp.Column):
                            names = {"__omni_from": model.name, "__omni_to": rel.name}
                            if node.table not in names:
                                raise ValueError(f"Unsupported Omni join reference {node.sql()!r}")
                            return exp.Var(this=f"${{{names[node.table]}.{node.name}}}")
                        return node

                    rel_def["on_sql"] = predicate.transform(rewrite).sql()
                else:
                    from_keys = from_key if isinstance(from_key, list) else [from_key]
                    to_keys = to_key if isinstance(to_key, list) else [to_key]
                    if len(from_keys) != len(to_keys):
                        raise ValueError(f"Mismatched Omni join key counts on {rel.name!r}")
                    rel_def["on_sql"] = " AND ".join(
                        f"${{{model.name}.{left}}} = ${{{rel.name}.{right}}}" for left, right in zip(from_keys, to_keys)
                    )

                relationships.append(rel_def)

        model_file = output_child(output_dir, "relationships.yaml")
        if relationships or model_file.exists():
            with open(model_file, "w") as f:
                yaml.safe_dump(relationships, f, default_flow_style=False, sort_keys=False)
        # The importer accepts both suffixes; old .yml joins must not coexist
        # with the authoritative .yaml output after an in-place export.
        alternate_file = output_child(output_dir, "relationships.yml")
        if alternate_file.exists():
            alternate_file.write_text("[]\n")
