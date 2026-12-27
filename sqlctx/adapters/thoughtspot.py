"""ThoughtSpot TML adapter for importing/exporting semantic models."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

from sqlctx.adapters.base import BaseAdapter, embeddable_query, reject_unsupported_export
from sqlctx.core.dimension import Dimension
from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.relationship import Relationship
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import record_export_feature, record_export_note, record_import_feature, record_import_note
from sqlctx.paths import output_child
from sqlctx.yaml_compat import safe_load as _yaml_safe_load

_BUCKET_MAP = {
    "HOURLY": "hour",
    "DAILY": "day",
    "WEEKLY": "week",
    "MONTHLY": "month",
    "QUARTERLY": "quarter",
    "YEARLY": "year",
}

_NUMERIC_TYPES = {"DOUBLE", "FLOAT", "INT32", "INT64", "DECIMAL", "NUMBER"}
_TIME_TYPES = {"DATE", "TIME", "DATETIME", "TIMESTAMP"}
_BOOL_TYPES = {"BOOL", "BOOLEAN"}

_CARDINALITY_MAP = {
    "MANY_TO_ONE": "many_to_one",
    "ONE_TO_ONE": "one_to_one",
    "ONE_TO_MANY": "one_to_many",
    "MANY_TO_MANY": "many_to_many",
}

_JOIN_KEYWORDS = {
    "LEFT_OUTER": "LEFT",
    "RIGHT_OUTER": "RIGHT",
    "OUTER": "FULL OUTER",
    "FULL_OUTER": "FULL OUTER",
    "INNER": "INNER",
}

_AGGREGATION_MAP = {
    "SUM": "sum",
    "COUNT": "count",
    "COUNT_DISTINCT": "count_distinct",
    "AVERAGE": "avg",
    "AVG": "avg",
    "MIN": "min",
    "MAX": "max",
    "MEDIAN": "median",
}

_UNSUPPORTED_AGG_FUNCS = {
    "STD_DEVIATION": "STDDEV",
    "VARIANCE": "VARIANCE",
}

_SIMPLE_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_TML_REF = re.compile(r"\[([^\]]+)\]")
_TML_DOT_REF = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\b")
# A bare identifier that is NOT part of a `table.column` qualifier and is NOT a
# function call: not preceded by `.`/word char, not followed by `.` or `(`.
_BARE_IDENTIFIER = re.compile(r"(?<![\w.])([A-Za-z_][A-Za-z0-9_]*)(?![\w.])(?!\s*\()")
# A quoted string literal (single or double quoted, with doubled-quote escapes).
_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")
# A plain `=` equality operator (not part of `<=`, `>=`, `!=`, `<>`, or `==`).
_EQUALITY_OP = re.compile(r"(?<![<>=!])=(?![=])")


def _reject_security_rules(value: Any, source: Path, *, _parent_key: str | None = None) -> None:
    """A retained policy blob would not enforce its restrictions in SQL queries."""
    if isinstance(value, dict):
        for key, child in value.items():
            if key in ("rls_rules", "column_security_rules") and child:
                feature = "row_level_security" if key == "rls_rules" else "column_level_security"
                record_import_feature(feature, "rejected", source=str(source))
                raise ValueError(
                    f"ThoughtSpot {source}: {key} cannot be enforced by this adapter; "
                    "import rejected to avoid unrestricted queries"
                )
            if key == "filters" and _parent_key in ("worksheet", "model") and child:
                record_import_feature("mandatory_filters", "rejected", source=str(source))
                raise ValueError(
                    f"ThoughtSpot {source}: mandatory {_parent_key} filters cannot be enforced by this adapter; "
                    "import rejected to avoid unrestricted queries"
                )
            _reject_security_rules(child, source, _parent_key=key)
    elif isinstance(value, list):
        for child in value:
            _reject_security_rules(child, source, _parent_key=_parent_key)


def _normalize_join_keys(value: Any) -> None:
    if isinstance(value, dict):
        if True in value and "on" not in value:
            value["on"] = value.pop(True)
        for child in value.values():
            _normalize_join_keys(child)
    elif isinstance(value, list):
        for child in value:
            _normalize_join_keys(child)


def _physical_identifier(name: str) -> str:
    """Physical column names are literal identifiers, not TML expressions."""
    from sqlglot import exp
    from sqlglot.tokens import Tokenizer

    if name.isascii() and name.isidentifier() and name.upper() not in Tokenizer.KEYWORDS:
        return name
    return exp.to_identifier(name, quoted=True).sql()


def _column_type_metadata(column: dict[str, Any]) -> dict[str, Any]:
    source_column = column.get("db_column_name") or column.get("name")
    return {
        "thoughtspot": {
            "data_type": column.get("data_type"),
            "db_column_properties": deepcopy(column.get("db_column_properties")),
            "source_column": source_column,
            "source_sql": _physical_identifier(source_column),
        }
    }


def _preserved_column_binding(field: Dimension | Metric) -> str | None:
    native = (field.metadata or {}).get("thoughtspot", {})
    if field.sql == native.get("source_sql"):
        return native.get("source_column")
    return None


def _worksheet_sql(field: Dimension | Metric) -> str | None:
    """SQL to export for a worksheet column.

    A joined worksheet's columns are imported under derived-table aliases. While
    such a column is unedited, export writes its original ``table.column`` form.
    """
    native = (field.metadata or {}).get("thoughtspot", {})
    if native.get("exposed_sql") is not None and field.sql == native["exposed_sql"]:
        return native["worksheet_sql"]
    return field.sql


def _restore_column_type(
    column: dict[str, Any], metadata: dict[str, Any] | None, dimension_type: str | None = None
) -> None:
    native = (metadata or {}).get("thoughtspot", {})
    raw_type = native.get("data_type") or (native.get("db_column_properties") or {}).get("data_type")
    if dimension_type is not None and _map_dimension_type(raw_type, None)[0] != dimension_type:
        return
    if native.get("data_type"):
        column["data_type"] = native["data_type"]
    properties = native.get("db_column_properties")
    if isinstance(properties, dict):
        column["db_column_properties"] = deepcopy(properties)
        if not native.get("data_type") and properties.get("data_type"):
            column.pop("data_type", None)


def _sub_outside_strings(pattern: re.Pattern[str], repl: Any, text: str) -> str:
    """Apply ``pattern.sub(repl, ...)`` only to regions outside quoted literals.

    Column-reference rewriting must not touch string literals, otherwise a
    formula like ``[status] = 'status'`` would rewrite the literal too and change
    the predicate's meaning.
    """
    result: list[str] = []
    last = 0
    for m in _STRING_LITERAL.finditer(text):
        result.append(pattern.sub(repl, text[last : m.start()]))
        result.append(m.group(0))
        last = m.end()
    result.append(pattern.sub(repl, text[last:]))
    return "".join(result)


def _normalize(value: Any) -> str | None:
    if value is None:
        return None
    return str(value).strip().upper()


def _map_bucket(bucket: str | None) -> str | None:
    return _BUCKET_MAP.get(_normalize(bucket) or "")


def _map_dimension_type(data_type: str | None, bucket: str | None) -> tuple[str, str | None]:
    if bucket:
        return "time", bucket

    dtype = (_normalize(data_type) or "").split("(", 1)[0]
    if dtype in _TIME_TYPES:
        granularity = "day" if dtype == "DATE" else "hour"
        return "time", granularity
    if dtype in _BOOL_TYPES:
        return "boolean", None
    if dtype in _NUMERIC_TYPES:
        return "numeric", None
    return "categorical", None


def _map_aggregation(aggregation: str | None) -> tuple[str | None, str | None]:
    if not aggregation:
        return None, None
    agg = _normalize(aggregation)
    if agg in ("NONE", "NO_AGGREGATION"):
        return None, None
    if agg in _UNSUPPORTED_AGG_FUNCS:
        return None, _UNSUPPORTED_AGG_FUNCS[agg]
    return _AGGREGATION_MAP.get(agg), None


def _quote_tml_identifier(name: str) -> str:
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        return name
    if len(name) >= 2 and name[0] == '"' and name[-1] == '"':
        return name
    return '"' + name.replace('"', '""') + '"'


def _convert_tml_expr(expr: str | None, table_path_lookup: dict[str, str] | None = None) -> str | None:
    if not expr:
        return expr

    def _replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if "::" in token:
            table, column = token.split("::", 1)
            if table_path_lookup and table in table_path_lookup:
                table = table_path_lookup[table]
            quoted_table = ".".join(_quote_tml_identifier(part) for part in table.split("."))
            return f"{quoted_table}.{_quote_tml_identifier(column)}"
        return _quote_tml_identifier(token)

    return _sub_outside_strings(_TML_REF, _replace, expr)


def _inline_formula_refs(
    expr: str | None,
    formula_expr_by_name: dict[str, str],
    _seen: frozenset[str] = frozenset(),
) -> str | None:
    """Recursively inline ``[formula_name]`` references in a TML formula.

    A formula that references another formula by name (e.g. ``margin`` defined as
    ``[net_revenue] / [gross_revenue]`` where ``net_revenue`` is itself a formula)
    must have the nested formula expanded inline; otherwise the bare reference is
    left unresolved and points at a column the derived subquery never projects.
    Reject cycles instead of emitting an unbound or unrelated physical column.
    """
    if not expr or not formula_expr_by_name:
        return expr

    def _replace(match: re.Match[str]) -> str:
        token = match.group(1)
        # Only inline unqualified references to a known formula name.
        if "::" not in token and token in formula_expr_by_name:
            if token in _seen:
                raise ValueError(f"ThoughtSpot: cyclic formula reference {token!r}")
            inner = _inline_formula_refs(formula_expr_by_name[token], formula_expr_by_name, _seen | {token})
            return f"({inner})"
        return match.group(0)

    return _sub_outside_strings(_TML_REF, _replace, expr)


def _parse_ref_token(token: str) -> tuple[str | None, str]:
    if "::" in token:
        table, column = token.split("::", 1)
        return table, column
    if "." in token:
        table, column = token.split(".", 1)
        return table, column
    return None, token


def _extract_join_refs(
    expr: str | None, table_path_lookup: dict[str, str] | None = None
) -> tuple[tuple[str | None, str] | None, tuple[str | None, str] | None]:
    if not expr:
        return None, None

    tokens = _TML_REF.findall(expr)
    if len(tokens) < 2:
        tokens = [f"{t[0]}.{t[1]}" for t in _TML_DOT_REF.findall(expr)]

    if len(tokens) < 2:
        return None, None

    left = _parse_ref_token(tokens[0])
    right = _parse_ref_token(tokens[1])

    if table_path_lookup:
        if left[0] in table_path_lookup:
            left = (table_path_lookup[left[0]], left[1])
        if right[0] in table_path_lookup:
            right = (table_path_lookup[right[0]], right[1])
    return left, right


def _extract_all_join_refs(
    expr: str | None, table_path_lookup: dict[str, str] | None = None
) -> list[tuple[tuple[str | None, str], tuple[str | None, str]]]:
    """Extract every ``left = right`` key pair from a (possibly composite) join.

    A composite ON clause like ``[a::x] = [b::y] AND [a::p] = [b::q]`` yields all
    equality pairs, so composite-key relationships keep both columns instead of
    silently dropping all but the first pair. Only a plain equality between two
    bare column references is a key pair; range/non-equi predicates (e.g.
    ``[a::date] BETWEEN [b::start] AND [b::end]``) and wrapped expressions (e.g.
    ``LOWER([a::email]) = LOWER([b::email])``) are skipped so they are not
    mistaken for equality keys.
    """
    if not expr:
        return []

    def _bare_ref(side: str) -> tuple[str | None, str] | None:
        """Parse ``side`` only if it is exactly one bare ref, not a wrapped expr."""
        # Harmless surrounding parentheses/whitespace (e.g. `([a::x] = [b::y])`
        # splits into `([a::x]` / `[b::y])`) are stripped; a bare ref never
        # contains parentheses, so this does not admit function-wrapped exprs.
        side = side.strip().strip("()").strip()
        bracketed = _TML_REF.fullmatch(side)
        if bracketed:
            return _parse_ref_token(bracketed.group(1))
        if _TML_DOT_REF.fullmatch(side) or _SIMPLE_IDENTIFIER.match(side):
            return _parse_ref_token(side)
        return None

    pairs: list[tuple[tuple[str | None, str], tuple[str | None, str]]] = []
    for conjunct in _split_join_conjunctions(expr):
        # A plain equality has exactly one `=` (not part of `<=`/`>=`/`!=`).
        equalities = _EQUALITY_OP.findall(conjunct)
        if len(equalities) != 1:
            continue
        left_side, right_side = _EQUALITY_OP.split(conjunct, maxsplit=1)
        left = _bare_ref(left_side)
        right = _bare_ref(right_side)
        if not left or not right:
            continue

        if table_path_lookup:
            if left[0] in table_path_lookup:
                left = (table_path_lookup[left[0]], left[1])
            if right[0] in table_path_lookup:
                right = (table_path_lookup[right[0]], right[1])
        pairs.append((left, right))
    return pairs


def _split_join_conjunctions(expr: str) -> list[str]:
    """Split top-level AND tokens while respecting TML identifiers and literals."""
    text = _strip_join_outer_parentheses(_strip_join_comments(expr).strip())

    result: list[str] = []
    start = 0
    depth = 0
    quote: str | None = None
    in_brackets = False
    i = 0
    while i < len(text):
        char = text[i]
        if quote is not None:
            if char == quote:
                if i + 1 < len(text) and text[i + 1] == quote:
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if in_brackets:
            if char == "]":
                if i + 1 < len(text) and text[i + 1] == "]":
                    i += 2
                    continue
                in_brackets = False
            i += 1
            continue
        if char in ("'", '"'):
            quote = char
            i += 1
            continue
        if char == "[":
            in_brackets = True
            i += 1
            continue
        if char == "(":
            depth += 1
            i += 1
            continue
        if char == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if (
            depth == 0
            and text[i : i + 3].upper() == "AND"
            and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_"))
            and (i + 3 == len(text) or not (text[i + 3].isalnum() or text[i + 3] == "_"))
        ):
            result.append(text[start:i].strip())
            start = i + 3
            i += 3
            continue
        i += 1
    result.append(text[start:].strip())

    flattened: list[str] = []
    for item in result:
        stripped = _strip_join_outer_parentheses(item)
        if stripped != item:
            flattened.extend(_split_join_conjunctions(stripped))
        else:
            flattened.append(item)
    return flattened


def _strip_join_comments(expr: str) -> str:
    """Remove SQL comments without interpreting markers inside TML refs or strings."""
    out: list[str] = []
    i = 0
    quote: str | None = None
    in_brackets = False
    while i < len(expr):
        char = expr[i]
        if quote is not None:
            out.append(char)
            if char == quote:
                if i + 1 < len(expr) and expr[i + 1] == quote:
                    out.append(expr[i + 1])
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if in_brackets:
            out.append(char)
            if char == "]":
                if i + 1 < len(expr) and expr[i + 1] == "]":
                    out.append(expr[i + 1])
                    i += 2
                    continue
                in_brackets = False
            i += 1
            continue
        if char in ("'", '"'):
            quote = char
            out.append(char)
            i += 1
            continue
        if char == "[":
            in_brackets = True
            out.append(char)
            i += 1
            continue
        if expr.startswith("--", i):
            end = expr.find("\n", i + 2)
            if end < 0:
                break
            out.append(" ")
            i = end
            continue
        if expr.startswith("/*", i):
            depth = 1
            i += 2
            while i < len(expr) and depth:
                if expr.startswith("/*", i):
                    depth += 1
                    i += 2
                elif expr.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            out.append(" ")
            continue
        out.append(char)
        i += 1
    return "".join(out)


def _strip_join_outer_parentheses(text: str) -> str:
    """Remove only balanced parentheses that enclose an entire TML predicate."""
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        encloses_all = True
        quote: str | None = None
        in_brackets = False
        index = 0
        while index < len(text):
            char = text[index]
            if quote is not None:
                if char == quote:
                    if index + 1 < len(text) and text[index + 1] == quote:
                        index += 2
                        continue
                    quote = None
                index += 1
                continue
            if in_brackets:
                if char == "]":
                    if index + 1 < len(text) and text[index + 1] == "]":
                        index += 2
                        continue
                    in_brackets = False
                index += 1
                continue
            if char in ("'", '"'):
                quote = char
                index += 1
                continue
            if char == "[":
                in_brackets = True
                index += 1
                continue
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0 and index != len(text) - 1:
                    encloses_all = False
                    break
            index += 1
        if not encloses_all or depth != 0:
            break
        text = text[1:-1].strip()
    return text


def _split_sql_identifier(sql: str | None) -> tuple[str | None, str | None]:
    if not sql or not _SIMPLE_IDENTIFIER.match(sql):
        return None, None
    if "." in sql:
        table, column = sql.split(".", 1)
        return table, column
    return None, sql


def _sql_to_tml_expr(expr: str | None, base_table: str, tables: set[str]) -> str | None:
    if not expr:
        return expr

    expr = expr.replace("{model}.", f"{base_table}.")

    def _replace(match: re.Match[str]) -> str:
        table = match.group(1)
        column = match.group(2)
        if table in tables:
            return f"[{table}::{column}]"
        return match.group(0)

    return _sub_outside_strings(_TML_DOT_REF, _replace, expr)


def _split_table_name(table: str | None) -> tuple[str | None, str | None, str | None]:
    if not table:
        return None, None, None

    parts = table.split(".")
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    if len(parts) == 2:
        return None, parts[0], parts[1]
    return None, None, parts[0]


def _simple_column(sql: str | None, fallback: str | None) -> str | None:
    if not sql:
        return fallback
    if _SIMPLE_IDENTIFIER.match(sql):
        return sql
    return fallback


def _simple_table_column(sql: str | None, tables: set[str]) -> tuple[str, str] | None:
    """Return the ``(table, column)`` pair if ``sql`` is exactly ``table.column``.

    Only matches when ``table`` is one of the joined ``tables`` so the reference
    corresponds to a column projected by the derived subquery.
    """
    if not sql:
        return None
    match = _TML_DOT_REF.fullmatch(sql.strip())
    if not match:
        return None
    table, column = match.group(1), match.group(2)
    if table in tables:
        return (table, column)
    return None


def _expose_joined_columns(
    sql: str | None,
    tables: set[str],
    dimensions: list[Dimension],
    metrics: list[Metric],
    base_table: str | None = None,
    primary_key: str | None = None,
    foreign_keys: dict[str, tuple[str, str]] | None = None,
) -> str | None:
    """Rewrite a joined model's derived SQL so its columns are queryable.

    A joined Model TML becomes a derived table (``FROM (<sql>) AS t``) whose
    column expressions still carry inner table qualifiers like ``sales.amount``.
    Those qualifiers are out of scope once the join is wrapped in a subquery, so
    a normal query (e.g. ``SELECT sales.amount FROM (...) AS t``) fails with
    "table sales not found". This replaces the ``SELECT *`` projection with an
    explicit list that aliases each referenced ``table.column`` to a stable,
    unqualified output name, then rewrites the dimension/metric SQL to use those
    aliases so the outer query stays in scope.

    The model's ``primary_key`` is also passed through by the SQL generator as a
    bare column, so the base table's primary key is exposed under that name when
    no model column already projects it.

    ``foreign_keys`` maps each relationship join key (the bare column name the
    SQL generator selects when this model participates in a cross-model join) to
    the ``(table, column)`` that backs it. Each one is projected under its bare
    name when no model column already exposes it, so the derived subquery stays
    joinable.
    """
    if not sql or "SELECT * FROM " not in sql:
        return sql

    # Collect every distinct `table.column` referenced by the model's columns
    # where `table` is one of the joined tables. Preserve first-seen order so
    # the generated projection is deterministic.
    projection: dict[tuple[str, str], str] = {}

    def _collect(expr: str | None) -> None:
        if not expr:
            return
        for table, column in _TML_DOT_REF.findall(_STRING_LITERAL.sub("", expr)):
            if table in tables:
                projection.setdefault((table, column), f"{table}__{column}")

    for dim in dimensions:
        _collect(dim.sql)
    for metric in metrics:
        _collect(metric.sql)

    if not projection and not foreign_keys:
        return sql

    # ThoughtSpot formulas also use unqualified references (e.g.
    # `[gross_revenue] - [sales::discount]`), which convert to bare identifiers
    # like `gross_revenue`. Map each such column name to its projected alias when
    # exactly one joined table projects that column, so the rewritten expression
    # uses the in-scope output alias instead of an out-of-scope bare column.
    def _build_map(pairs: list[tuple[str, str]]) -> dict[str, str]:
        """Map name -> alias, dropping names that map to conflicting aliases."""
        mapping: dict[str, str] = {}
        ambiguous: set[str] = set()
        for name, alias in pairs:
            if name in mapping and mapping[name] != alias:
                ambiguous.add(name)
            else:
                mapping[name] = alias
        for name in ambiguous:
            mapping.pop(name, None)
        return mapping

    # Physical DB column names map to their projected aliases.
    physical_map = _build_map([(column, alias) for (_table, column), alias in projection.items()])

    # Formulas can also reference another TML column by its model name even when
    # that name differs from the backing DB column (e.g. a column `gross_revenue`
    # mapped to `column_id: sales::gross_amt`, with formula `[gross_revenue] -
    # [discount]`). Build a separate field-name map and let it take precedence:
    # a formula's `[amount]` refers to the TML field `amount`, which may resolve
    # to a different physical column than one literally named `amount`.
    field_map = _build_map(
        [
            (field.name, projection[ref])
            for field in (*dimensions, *metrics)
            if (ref := _simple_table_column(field.sql, tables))
        ]
    )

    bare_to_alias = {**physical_map, **field_map}

    def _rewrite(expr: str | None) -> str | None:
        if not expr:
            return expr

        def _replace(match: re.Match[str]) -> str:
            table = match.group(1)
            column = match.group(2)
            alias = projection.get((table, column))
            return alias if alias else match.group(0)

        def _replace_bare(match: re.Match[str]) -> str:
            return bare_to_alias.get(match.group(1), match.group(0))

        # Rewrite column references only outside quoted string literals so a
        # literal that happens to match a column name is left untouched.
        rewritten = _sub_outside_strings(_TML_DOT_REF, _replace, expr)
        return _sub_outside_strings(_BARE_IDENTIFIER, _replace_bare, rewritten)

    for dim in dimensions:
        dim.sql = _rewrite(dim.sql)
    for metric in metrics:
        metric.sql = _rewrite(metric.sql)

    select_parts = [f"{table}.{column} AS {alias}" for (table, column), alias in projection.items()]

    # Track which bare output names already exist so pass-through keys are not
    # projected twice.
    exposed: set[str] = set(projection.values())

    # The SQL generator passes through `model.primary_key` as a bare column when
    # querying derived models. Expose `<base_table>.<primary_key>` under that
    # name so the key resolves instead of referencing an out-of-scope column.
    if base_table and primary_key and primary_key not in exposed:
        select_parts.append(f"{base_table}.{primary_key} AS {primary_key}")
        exposed.add(primary_key)

    # Relationship foreign keys are also passed through as bare columns when this
    # model is joined to a separately loaded related model. A foreign key that is
    # not already projected by a dimension/metric (or the primary key) would be
    # missing from the subquery, so expose it from its backing table.
    for fk, (fk_table, fk_column) in sorted((foreign_keys or {}).items()):
        if fk and fk not in exposed and fk_table in tables:
            select_parts.append(f"{fk_table}.{fk_column} AS {fk}")
            exposed.add(fk)

    if not projection:
        # Formula-only Models (e.g. COUNT(*)) still need to expose the
        # correct side of a join when both inputs contain an "id" column.
        select_parts.append("*")
    select_list = ", ".join(select_parts)
    return sql.replace("SELECT * FROM ", f"SELECT {select_list} FROM ", 1)


def _resolve_bare_refs_to_db_columns(dimensions: list[Dimension], metrics: list[Metric]) -> None:
    """Rewrite formula bare model-name refs to their backing DB columns in place.

    For a join-less model the SQL generator queries the base table directly, so a
    formula that references another TML column by its model name only works when
    that name equals the backing DB column. Build a map of model name -> DB column
    from the non-formula fields (whose SQL is a plain ``column`` or
    ``table.column``) and rewrite each formula's bare references so they target
    the real column. Only names that differ from their DB column are rewritten;
    string literals are left untouched.
    """
    name_to_db_col: dict[str, str] = {}
    for field in (*dimensions, *metrics):
        sql = field.sql
        if not sql:
            continue
        _table, column = _split_sql_identifier(sql)
        if column and column != field.name:
            name_to_db_col[field.name] = column

    if not name_to_db_col:
        return

    def _replace_bare(match: re.Match[str]) -> str:
        return name_to_db_col.get(match.group(1), match.group(0))

    for field in (*dimensions, *metrics):
        if field.sql:
            field.sql = _sub_outside_strings(_BARE_IDENTIFIER, _replace_bare, field.sql)


def _native_state(model: Model) -> dict:
    """Compare the executable model with the one derived from a native document."""
    return model.model_dump(mode="json", exclude={"metadata"}, exclude_defaults=True)


def _document_id(document: dict) -> str:
    """Identify a specific source revision, even if a replacement has the same name."""
    payload = json.dumps(document, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def _remember_document(model: Model, data: dict) -> None:
    native = model.metadata["thoughtspot"]
    native.update(document=data, document_id=_document_id(data), state=_native_state(model))


def _unchanged_source(model: Model | None, expected_id: str) -> bool:
    if not model:
        return False
    native = (model.metadata or {}).get("thoughtspot", {})
    if native.get("document_id") != expected_id or native.get("state") != _native_state(model):
        return False
    if native["kind"] == "table":
        table = native["document"]["table"]
        return all(native.get(key) == table.get(key) for key in ("connection", "connection_name"))
    return True


def _bind_source_keys(model: Model, sources: dict[str, Model]) -> None:
    """Resolve numeric join keys exported as measures, which have no dimension binding."""

    def bind(source: Model | None, names: list[str]) -> str | list[str]:
        result = []
        for name in names:
            metric = source.get_metric(name) if source else None
            result.append(metric.metadata["thoughtspot"]["source_column"] if metric else name)
        return result[0] if len(result) == 1 else result

    for relationship in model.relationships:
        local, related = model, sources.get(relationship.related_model)
        if relationship.type in ("one_to_many", "one_to_one"):
            local, related = related, local
        if relationship.foreign_key:
            relationship.foreign_key = bind(local, relationship.foreign_key_columns)
        if relationship.primary_key:
            relationship.primary_key = bind(related, relationship.primary_key_columns)


def _fanout_roles(joins: list[dict]) -> set[str]:
    """A row can repeat unless it determines every role in the flattened join."""
    to_one: dict[str, set[str]] = {}
    for join in joins:
        if not join.get("on"):
            continue
        source, destination = join["source"], join["destination"]
        # With no declared cardinality neither direction proves uniqueness.
        cardinality = _normalize(join.get("cardinality"))
        to_one.setdefault(source, set())
        to_one.setdefault(destination, set())
        if cardinality in {"ONE_TO_ONE", "MANY_TO_ONE"}:
            to_one[source].add(destination)
        if cardinality in {"ONE_TO_ONE", "ONE_TO_MANY"}:
            to_one[destination].add(source)

    repeated = set()
    for role in to_one:
        reached = {role}
        pending = [role]
        while pending:
            new = to_one[pending.pop()] - reached
            pending.extend(new)
            reached.update(new)
        if len(reached) != len(to_one):
            repeated.add(role)
    return repeated


def _outer_join_tree(
    roles: set[str], joins: list[dict], paths: dict[str, str], relation_sql: Callable[[str], str]
) -> tuple[str, str]:
    """Group a nullable branch before attaching it to its preserved parent.

    A LEFT B, B INNER C is A LEFT (B INNER C). A flat sequence drops
    unmatched A rows when the file happens to declare A first.
    """
    children = {role: [] for role in roles}
    targets = set()
    for join in joins:
        source, target = join["source"], join["destination"]
        kind = _normalize(join.get("type")) or "INNER"
        if kind == "RIGHT_OUTER":
            source, target, kind = target, source, "LEFT_OUTER"
        if kind not in _JOIN_KEYWORDS:
            raise ValueError(f"ThoughtSpot: unsupported join type {kind!r}")
        targets.add(target)
        predicate = _convert_tml_expr(join["on"], paths)
        children[source].append((target, kind, predicate))
        if kind == "INNER":
            children[target].append((source, kind, predicate))

    # Inner edges are reversible. Prefer a declared source as the root,
    # but only when all outer edges can be traversed in their own direction.
    if len(joins) != len(roles) - 1:
        raise ValueError("ThoughtSpot: ambiguous outer join graph")
    for root in sorted(roles, key=lambda role: (role in targets, role)):
        reached = {root}
        pending = [root]
        while pending:
            for child, _, _ in children[pending.pop()]:
                if child not in reached:
                    pending.append(child)
                    reached.add(child)
        if reached == roles:
            break
    else:
        raise ValueError("ThoughtSpot: disconnected or ambiguous outer join graph")

    def render(role: str, parent: str | None = None) -> str:
        sql = relation_sql(role)
        for child, kind, condition in children[role]:
            if child != parent:
                sql += f"\n{_JOIN_KEYWORDS[kind]} JOIN {render(child, role)} ON {condition}"
        if parent and any(child != parent for child, _, _ in children[role]):
            return f"({sql})"
        return sql

    return "SELECT * FROM " + render(root), root


def _measure_can_repeat(expr: str | None, agg: str | None, repeated: set[str], column_roles: dict[str, str]) -> bool:
    """Check the source roles before aliases are replaced by projected column names."""
    if not repeated or agg in {"min", "max", "count_distinct"}:
        return False
    from sqlglot import exp, parse_one
    from sqlglot.errors import SqlglotError

    try:
        expression = parse_one(expr or "", dialect="duckdb")
    except SqlglotError:
        return True
    expression = expression.unnest()
    if not agg and (
        isinstance(expression, (exp.Min, exp.Max))
        or (isinstance(expression, exp.Count) and isinstance(expression.this, exp.Distinct))
    ):
        return False
    roles = {column.table or column_roles.get(column.name) for column in expression.find_all(exp.Column)}
    return not roles or None in roles or bool(roles & repeated)


def _model_paths(tables: list[dict]) -> tuple[dict[str, str], dict[str, str]]:
    """Map roles to their backing tables and unambiguous path tokens to roles."""
    roles = {t.get("alias") or t.get("name") or t.get("id"): t.get("name") or t.get("id") for t in tables}
    if None in roles or len(roles) != len(tables):
        raise ValueError("ThoughtSpot: model_tables require distinct table names or aliases")
    paths = {}
    candidates: dict[str, set[str]] = {}
    for index, table in enumerate(tables):
        role = table.get("alias") or table.get("name") or table.get("id")
        original = role
        if _physical_identifier(role) != role:
            # TML display names can contain spaces. Use an internal SQL alias
            # so the same role can qualify formulas, projections and joins.
            role = f"__tml_role_{index}"
            while role in roles:
                role += "_"
            table["alias"] = role
            roles[role] = roles.pop(original)
        paths[original] = paths[role] = role
        for token in (table.get("name"), table.get("id")):
            if token:
                candidates.setdefault(token, set()).add(role)
    for token, matches in candidates.items():
        if len(matches) == 1:
            paths.setdefault(token, next(iter(matches)))
    return roles, paths


def _bind_model_sources(
    model: dict, sources: dict[str, Model], roles: dict[str, str], paths: dict[str, str]
) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    """Resolve a Model's named joins and display columns against sibling documents."""
    tables = model.get("model_tables") or []
    bindings = {}
    columns = {}
    input_aliases = {}
    for role, name in roles.items():
        if name not in sources:
            continue
        model_source = sources[name]
        columns[role] = {field.name: field for field in (*model_source.dimensions, *model_source.metrics)}
        if name in bindings:
            continue
        relation = (
            f"({model_source.sql})"
            if model_source.sql
            else ".".join(_physical_identifier(p) for p in model_source.table.split("."))
        )
        # Expose quoted source names under SQL-safe aliases before the joined
        # projection pass, which matches simple role.column references.
        raw_names = {field.metadata["thoughtspot"]["source_column"] for field in columns[role].values()}
        extras = []
        for raw in sorted(raw_names):
            quoted = _physical_identifier(raw)
            if quoted == raw:
                continue
            alias = f"__tml_column_{len(extras)}"
            while alias in raw_names:
                alias += "_"
            input_aliases[name, raw] = alias
            extras.append(f"{quoted} AS {alias}")
        bindings[name] = f"(SELECT *, {', '.join(extras)} FROM {relation} AS src)" if extras else relation

    def physical(token: str) -> str:
        path, sep, column = token.partition("::")
        if not sep:
            return token
        if path not in paths and tables:
            raise ValueError(f"ThoughtSpot: unknown or ambiguous table role {path!r}")
        field = columns.get(paths.get(path, path), {}).get(column)
        # A measure's SQL may already wrap its input in an aggregate (e.g.
        # STDDEV). The Model binds to the raw input, never the aggregate.
        if not field:
            return token
        raw = field.metadata["thoughtspot"]["source_column"]
        source = roles[paths[path]]
        return f"{path}::{input_aliases.get((source, raw), raw)}"

    for column in model.get("columns") or []:
        if token := column.get("column_id"):
            path, _, name = token.partition("::")
            column["column_id"] = physical(token)
            field = columns.get(paths.get(path, path), {}).get(name)
            if field:
                column.setdefault("name", name)
                native = field.metadata["thoughtspot"]
                if not column.get("db_column_properties"):
                    column.setdefault(
                        "data_type",
                        native.get("data_type") or (native.get("db_column_properties") or {}).get("data_type"),
                    )
    for formula in model.get("formulas") or []:
        if expr := formula.get("expr"):
            formula["expr"] = _sub_outside_strings(_TML_REF, lambda m: f"[{physical(m[1])}]", expr)

    for table in tables:
        source = table.get("name") or table.get("id")
        for join in table.get("joins") or []:
            if ref := join.get("referencing_join"):
                native = (sources[source].metadata or {}).get("thoughtspot", {}) if source in sources else {}
                matches = [j for j in native.get("joins_with") or [] if j.get("name") == ref]
                if len(matches) != 1:
                    raise ValueError(f"ThoughtSpot: cannot resolve referencing_join {ref!r} on {source!r}")
                definition = matches[0]
                destination = definition.get("destination")
                target = destination.get("name") if isinstance(destination, dict) else destination
                role = paths.get(join.get("with"), join.get("with"))
                if not target or roles.get(role) != target:
                    raise ValueError(f"ThoughtSpot: referencing_join {ref!r} has a mismatched destination")
                for key in ("on", "type", "cardinality"):
                    if key in definition:
                        join.setdefault(key, definition[key])
                if definition.get("is_one_to_one"):
                    join.setdefault("cardinality", "ONE_TO_ONE")
                if not join.get("on"):
                    raise ValueError(f"ThoughtSpot: referencing_join {ref!r} has no predicate")

                # Several aliases can share the same underlying table.
                def qualify(match: re.Match[str]) -> str:
                    name, sep, column = match[1].partition("::")
                    if sep and name == source:
                        name = table.get("alias") or source
                    elif sep and (name == target or name.startswith(f"{target} (")):
                        name = role
                    return f"[{name}{sep}{column}]"

                join["on"] = _sub_outside_strings(_TML_REF, qualify, join["on"])
                if source == target:
                    # The target must be distinguishable (e.g. a qualified
                    # object identifier). Otherwise both sides bind to the
                    # declaring role and the other role is cross joined.
                    refs = _TML_REF.findall(_STRING_LITERAL.sub("", join["on"]))
                    qualifiers = {token.partition("::")[0] for token in refs if "::" in token}
                    if not {table.get("alias") or source, role} <= qualifiers:
                        raise ValueError(f"ThoughtSpot: ambiguous self-join {ref!r} on {source!r}")
            if expr := join.get("on"):
                join["on"] = _sub_outside_strings(_TML_REF, lambda m: f"[{physical(m[1])}]", expr)
            else:
                raise ValueError(f"ThoughtSpot: missing join predicate on {source!r}")
    return bindings, {(source, alias): raw for (source, raw), alias in input_aliases.items()}


class ThoughtSpotAdapter(BaseAdapter):
    """Adapter for ThoughtSpot TML Tables, SQL Views, Models and legacy Worksheets."""

    def parse(self, source: str | Path) -> SemanticGraph:
        """Parse ThoughtSpot TML files into semantic graph."""
        source_path = Path(source)
        if not source_path.exists():
            raise FileNotFoundError(f"Path does not exist: {source_path}")

        tml_files: list[Path] = []
        if source_path.is_dir():
            tml_files = (
                list(source_path.rglob("*.tml")) + list(source_path.rglob("*.yml")) + list(source_path.rglob("*.yaml"))
            )
        else:
            tml_files = [source_path]

        def documents() -> Iterable[tuple[Path, object]]:
            for tml_file in tml_files:
                with open(tml_file) as f:
                    yield tml_file, _yaml_safe_load(f)

        return self.parse_documents(documents())

    def parse_documents(self, documents: Iterable[tuple[Path, object]]) -> SemanticGraph:
        """Resolve physical sources before Models, regardless of input order."""
        graph = SemanticGraph()
        pending_models = []
        source_documents = {}
        for tml_file, data in documents:
            if not isinstance(data, dict):
                continue
            _reject_security_rules(data, tml_file)
            data = deepcopy(data)
            _normalize_join_keys(data)
            if "model" in data:
                pending_models.append((tml_file, data))
                continue
            if "table" in data:
                model = self._parse_table(data["table"], data)
            elif "sql_view" in data:
                model = self._parse_sql_view(data["sql_view"])
            elif "worksheet" in data:
                model = self._parse_worksheet(data["worksheet"], data)
            else:
                continue
            if model:
                model._source_file = str(tml_file)
                if "table" in data or "sql_view" in data:
                    source_documents[model.name] = data
                graph.add_model(model)

        sources = {name: graph.models[name] for name in source_documents}
        for name, model in sources.items():
            _bind_source_keys(model, sources)
            if model.metadata["thoughtspot"]["kind"] == "table":
                model.metadata["thoughtspot"]["relationships"] = [rel.model_dump() for rel in model.relationships]
            _remember_document(model, source_documents[name])

        for tml_file, data in pending_models:
            definition = data["model"]
            if isinstance(definition, dict) and ("model_tables" in definition or "columns" in definition):
                model = self._parse_model(deepcopy(definition), sources)
                if model:
                    dependencies = [t.get("name") or t.get("id") for t in definition.get("model_tables") or []]
                    model.metadata = {
                        "thoughtspot": {
                            "kind": "model",
                            "sources": {
                                name: sources[name].metadata["thoughtspot"]["document_id"]
                                for name in dependencies
                                if name in sources
                            },
                        }
                    }
                    _remember_document(model, data)
            else:
                # Legacy documents wrap Worksheet content in a model key.
                model = self._parse_worksheet(definition, data)
            if model:
                model._source_file = str(tml_file)
                graph.add_model(model)
        return graph

    def _parse_sql_view(self, view: dict) -> Model:
        if not isinstance(view, dict):
            raise ValueError("ThoughtSpot sql_view requires name, sql_query and sql_view_columns")
        query = view.get("sql_query")
        columns = view.get("sql_view_columns")
        if not view.get("name") or not isinstance(query, str) or not isinstance(columns, list) or not columns:
            raise ValueError("ThoughtSpot sql_view requires name, sql_query and sql_view_columns")
        if any(not isinstance(c, dict) or not c.get("name") for c in columns):
            raise ValueError("ThoughtSpot sql_view_columns require a name")
        sql = embeddable_query(query)
        if sql is None:
            raise ValueError("ThoughtSpot sql_query must be a single query")
        table = {**view, "columns": [{**c, "db_column_name": c.get("sql_output_column") or c["name"]} for c in columns]}
        model = self._parse_table(table, view)
        assert model is not None
        model.table = None
        model.sql = sql
        model.metadata = {
            "thoughtspot": {
                "kind": "sql_view",
                "joins_with": deepcopy(view.get("joins_with", [])),
            }
        }
        return model

    def _parse_table(self, table_def: dict[str, Any] | None, full_def: dict[str, Any]) -> Model | None:
        if not table_def:
            return None

        name = table_def.get("name") or table_def.get("id")
        if not name:
            return None

        db = table_def.get("db")
        schema = table_def.get("schema")
        db_table = table_def.get("db_table") or name

        table_name = ".".join([part for part in [db, schema, db_table] if part]) if db_table else None

        dimensions: list[Dimension] = []
        metrics: list[Metric] = []

        for col_def in table_def.get("columns") or []:
            col_name = col_def.get("name")
            if not col_name:
                continue

            properties = col_def.get("properties") or {}
            column_type = _normalize(properties.get("column_type")) or "ATTRIBUTE"
            bucket = _map_bucket(properties.get("default_date_bucket"))
            data_type = col_def.get("data_type") or (col_def.get("db_column_properties") or {}).get("data_type")
            label = col_def.get("custom_name") or col_def.get("display_name")
            description = col_def.get("description")
            format_pattern = properties.get("format_pattern")
            sql = col_def.get("db_column_name") or col_name

            if column_type == "MEASURE":
                agg, unsupported_func = _map_aggregation(properties.get("aggregation"))
                metric_sql = _physical_identifier(sql)
                if agg:
                    metric = Metric(
                        name=col_name,
                        agg=agg,
                        sql=metric_sql,
                        label=label,
                        description=description,
                        format=format_pattern,
                    )
                else:
                    if unsupported_func:
                        metric_sql = f"{unsupported_func}({metric_sql})" if metric_sql else unsupported_func
                    metric = Metric(
                        name=col_name,
                        type="derived",
                        sql=metric_sql,
                        label=label,
                        description=description,
                        format=format_pattern,
                    )
                metric.metadata = _column_type_metadata(col_def)
                metrics.append(metric)
            else:
                dim_type, granularity = _map_dimension_type(data_type, bucket)
                dim = Dimension(
                    name=col_name,
                    type=dim_type,
                    sql=_physical_identifier(sql),
                    granularity=granularity,
                    label=label,
                    description=description,
                    format=format_pattern,
                )
                dim.metadata = _column_type_metadata(col_def)
                dimensions.append(dim)

        default_time_dimension = None
        default_grain = None
        for dim in dimensions:
            if dim.type == "time":
                default_time_dimension = dim.name
                default_grain = dim.granularity
                break

        # TML has no primary-key property. Assume the conventional ``id`` only
        # when that column is declared; never invent one.
        primary_key = None
        if any(d.name.lower() == "id" for d in dimensions):
            primary_key = next(d.name for d in dimensions if d.name.lower() == "id")

        relationships = self._parse_table_relationships(name, table_def.get("joins_with") or [])

        model = Model(
            name=name,
            table=table_name,
            description=table_def.get("description"),
            primary_key=primary_key,
            dimensions=dimensions,
            metrics=metrics,
            relationships=relationships,
            default_time_dimension=default_time_dimension,
            default_grain=default_grain,
            metadata={
                "thoughtspot": {
                    "kind": "table",
                    "name": name,
                    **{
                        key: deepcopy(table_def[key])
                        for key in ("connection", "connection_name", "joins_with")
                        if key in table_def
                    },
                }
            },
        )
        setattr(model, "_source_tml_type", "table")
        return model

    def _parse_worksheet(self, worksheet_def: dict[str, Any] | None, full_def: dict[str, Any]) -> Model | None:
        if not worksheet_def:
            return None

        name = worksheet_def.get("name")
        if not name:
            return None

        description = worksheet_def.get("description")
        tables = worksheet_def.get("tables") or []
        joins = worksheet_def.get("joins") or []
        table_paths = worksheet_def.get("table_paths") or []

        table_name_lookup = self._table_name_lookup(tables)
        table_path_lookup = {
            tp.get("id"): table_name_lookup.get(tp.get("table"), tp.get("table")) for tp in table_paths if tp.get("id")
        }

        sql, base_table = self._build_join_sql(tables, joins, table_path_lookup, table_name_lookup)
        relationships = self._parse_join_relationships(joins, table_path_lookup, table_name_lookup)

        formulas = worksheet_def.get("formulas") or []
        formula_by_id = {f.get("id"): f for f in formulas if f.get("id")}
        formula_by_name = {f.get("name"): f for f in formulas if f.get("name")}
        formula_expr_by_name = {
            f["name"]: f["expr"] for f in formulas if isinstance(f, dict) and f.get("name") and f.get("expr")
        }
        for f in formulas:
            if isinstance(f, dict) and f.get("id") and f.get("expr"):
                formula_expr_by_name.setdefault(f["id"], f["expr"])

        dimensions: list[Dimension] = []
        metrics: list[Metric] = []

        for col_def in worksheet_def.get("worksheet_columns") or []:
            col_name = col_def.get("name")
            column_id = col_def.get("column_id")
            formula_id = col_def.get("formula_id")
            if not col_name:
                if formula_id and formula_id in formula_by_id:
                    col_name = formula_by_id[formula_id].get("name")
                elif column_id:
                    col_name = column_id.split("::")[-1]

            if not col_name:
                continue

            properties = col_def.get("properties") or {}
            column_type = _normalize(properties.get("column_type")) or "ATTRIBUTE"
            bucket = _map_bucket(properties.get("default_date_bucket"))
            label = col_def.get("custom_name") or col_def.get("display_name")
            description = col_def.get("description")
            format_pattern = properties.get("format_pattern")

            sql_expr = None
            if formula_id and formula_id in formula_by_id:
                sql_expr = formula_by_id[formula_id].get("expr")
            elif formula_id and formula_id in formula_by_name:
                sql_expr = formula_by_name[formula_id].get("expr")
            elif col_name in formula_by_name:
                sql_expr = formula_by_name[col_name].get("expr")

            if sql_expr and formula_expr_by_name:
                seen_self = frozenset(name for name in (col_name, formula_id) if name)
                sql_expr = _inline_formula_refs(sql_expr, formula_expr_by_name, seen_self)

            if not sql_expr and column_id:
                if "::" in column_id:
                    path_id, col_ref = column_id.split("::", 1)
                    table_name = table_path_lookup.get(path_id) or table_name_lookup.get(path_id)
                    if table_name:
                        sql_expr = f"{table_name}.{col_ref}"
                    else:
                        sql_expr = col_ref
                else:
                    sql_expr = column_id

            sql_expr = _convert_tml_expr(sql_expr, table_path_lookup)

            if column_type == "MEASURE":
                agg, unsupported_func = _map_aggregation(properties.get("aggregation"))
                metric_sql = sql_expr
                if agg:
                    metric = Metric(
                        name=col_name,
                        agg=agg,
                        sql=metric_sql,
                        label=label,
                        description=description,
                        format=format_pattern,
                    )
                else:
                    if unsupported_func:
                        metric_sql = f"{unsupported_func}({metric_sql})" if metric_sql else unsupported_func
                    metric = Metric(
                        name=col_name,
                        type="derived",
                        sql=metric_sql,
                        label=label,
                        description=description,
                        format=format_pattern,
                    )
                metrics.append(metric)
            else:
                data_type = col_def.get("data_type") or (col_def.get("db_column_properties") or {}).get("data_type")
                dim_type, granularity = _map_dimension_type(data_type, bucket)
                dim = Dimension(
                    name=col_name,
                    type=dim_type,
                    sql=sql_expr,
                    granularity=granularity,
                    label=label,
                    description=description,
                    format=format_pattern,
                )
                dimensions.append(dim)

        default_time_dimension = None
        default_grain = None
        for dim in dimensions:
            if dim.type == "time":
                default_time_dimension = dim.name
                default_grain = dim.granularity
                break

        # TML has no primary-key property. Assume the conventional ``id`` only
        # when that column is declared; never invent one.
        primary_key = None
        if any(d.name.lower() == "id" for d in dimensions):
            primary_key = next(d.name for d in dimensions if d.name.lower() == "id")

        if sql:
            # A joined worksheet becomes a derived table, so its `table.column`
            # references and relationship join keys must be projected under
            # names that stay in scope (same handling as joined Model TML).
            known_tables = set(table_name_lookup.values()) | set(table_path_lookup.values())
            key_names = {column for rel in relationships for column in rel.foreign_key_columns}
            key_refs: dict[str, tuple[str, str]] = {}
            for join_def in joins:
                for left, right in _extract_all_join_refs(join_def.get("on"), table_path_lookup or table_name_lookup):
                    for ref in (left, right):
                        if ref and ref[1] in key_names and ref[0] in known_tables:
                            key_refs.setdefault(ref[1], ref)
            worksheet_sql = {id(field): field.sql for field in [*dimensions, *metrics]}
            sql = _expose_joined_columns(sql, known_tables, dimensions, metrics, base_table, primary_key, key_refs)
            for field in [*dimensions, *metrics]:
                if field.sql != worksheet_sql[id(field)]:
                    field.metadata = {
                        **(field.metadata or {}),
                        "thoughtspot": {"worksheet_sql": worksheet_sql[id(field)], "exposed_sql": field.sql},
                    }

        model = Model(
            name=name,
            table=base_table if not sql else None,
            sql=sql,
            description=description,
            primary_key=primary_key,
            dimensions=dimensions,
            metrics=metrics,
            relationships=relationships,
            default_time_dimension=default_time_dimension,
            default_grain=default_grain,
        )

        if base_table:
            setattr(model, "_worksheet_base_table", base_table)
        setattr(model, "_source_tml_type", "worksheet")

        return model

    def _parse_model(self, model_def: dict[str, Any] | None, sources: dict[str, Model]) -> Model | None:
        """Parse a TML Model object (export_schema_version v2).

        Model TML differs from the legacy Worksheet TML:
        - tables live under `model_tables:` (vs worksheet `tables:`)
        - joins are nested inside each `model_tables` entry under `joins:`,
          using `with:`/`on:`/`type:`/`cardinality:` (vs top-level worksheet
          `joins:` with `source`/`destination`/`is_one_to_one`)
        - fields live under model-level `columns:` (vs `worksheet_columns:`)
        """
        if not model_def:
            return None

        name = model_def.get("name")
        if not name:
            return None

        description = model_def.get("description")
        model_tables = model_def.get("model_tables") or []

        alias_to_table, path_lookup = _model_paths(model_tables)
        roles = set(alias_to_table)
        bindings, physical_names = _bind_model_sources(model_def, sources, alias_to_table, path_lookup)

        # Flatten nested joins (one per model_tables entry) into the same shape
        # the worksheet join helpers consume. When a table carries an `alias`,
        # its `column_id`/`on` qualifiers use the alias (e.g. `o::id`), so the
        # join `source` must be the alias too (not the backing table name) for
        # the join-direction logic and SQL relation name to stay consistent.
        flat_joins: list[dict[str, Any]] = []
        for table in model_tables:
            source = table.get("alias") or table.get("name") or table.get("id")
            for join_def in table.get("joins") or []:
                destination = join_def.get("with")
                if not source or not destination:
                    raise ValueError("ThoughtSpot: Model join requires a source and destination")
                resolved_dest = path_lookup.get(destination)
                if resolved_dest not in roles or resolved_dest == source:
                    raise ValueError(f"ThoughtSpot: invalid join destination {destination!r} for {source!r}")
                flat_joins.append(
                    {
                        "source": source,
                        "destination": resolved_dest,
                        "type": join_def.get("type"),
                        "on": join_def["on"],
                        "cardinality": join_def.get("cardinality"),
                    }
                )

        if len(roles) > 1 and roles != {j[end] for j in flat_joins for end in ("source", "destination")}:
            raise ValueError("ThoughtSpot: disconnected join graph")
        sql, base_table = self._build_join_sql(
            model_tables, flat_joins, path_lookup, alias_to_table=alias_to_table, bindings=bindings
        )
        edges = self._parse_model_relationships(flat_joins, path_lookup, flattened=True)
        relationships = [rel for _, rel in edges]
        for relationship in relationships:
            target = alias_to_table.get(relationship.name)
            if target and target != relationship.name and target in sources:
                relationship.target_model = target
            # A cross-model join sees the target's real columns, outside the
            # subquery that introduced aliases for quoted names.
            if physical_names:
                remote_fk = relationship.type in ("one_to_many", "one_to_one")
                keys = relationship.foreign_key_columns if remote_fk else relationship.primary_key_columns
                raw_keys = [physical_names.get((target, key), key) for key in keys]
                if raw_keys != keys:
                    key = raw_keys[0] if len(raw_keys) == 1 else raw_keys
                    if remote_fk:
                        relationship.foreign_key = key
                    else:
                        relationship.primary_key = key
        repeated = _fanout_roles(flat_joins)
        column_roles = {}
        column_paths = {}
        for column in model_def.get("columns") or []:
            path, sep, physical_name = (column.get("column_id") or "").partition("::")
            if sep and path in path_lookup:
                field_name = column.get("name") or physical_name
                column_roles[field_name] = path_lookup[path]
                column_paths[field_name] = column["column_id"]

        formulas = model_def.get("formulas") or []
        formula_by_id = {f.get("id"): f for f in formulas if f.get("id")}
        formula_by_name = {f.get("name"): f for f in formulas if f.get("name")}
        # Map formula name -> expression so nested formula references can be
        # inlined before the expression is converted/aliased.
        formula_expr_by_name = {f.get("name"): f.get("expr") for f in formulas if f.get("name") and f.get("expr")}
        formula_expr_by_name.update({k: f["expr"] for k, f in formula_by_id.items() if f.get("expr")})
        for column in model_def.get("columns") or []:
            formula_id = column.get("formula_id")
            if formula_id and not (formula_by_id.get(formula_id) or formula_by_name.get(formula_id) or {}).get("expr"):
                raise ValueError(f"ThoughtSpot: unresolved formula_id {formula_id!r} in {name!r}")
            if formula_id and column.get("name"):
                formula_expr_by_name[column["name"]] = formula_expr_by_name[formula_id]

        dimensions: list[Dimension] = []
        metrics: list[Metric] = []

        for col_def in model_def.get("columns") or []:
            col_name = col_def.get("name")
            column_id = col_def.get("column_id")
            formula_id = col_def.get("formula_id")
            if not col_name:
                if formula_id and formula_id in formula_by_id:
                    col_name = formula_by_id[formula_id].get("name")
                elif formula_id and formula_id in formula_by_name:
                    col_name = formula_id
                elif column_id:
                    col_name = column_id.split("::")[-1]

            if not col_name:
                continue

            properties = col_def.get("properties") or {}
            column_type = _normalize(properties.get("column_type")) or "ATTRIBUTE"
            bucket = _map_bucket(properties.get("default_date_bucket"))
            label = col_def.get("custom_name") or col_def.get("display_name")
            col_description = col_def.get("description")
            format_pattern = properties.get("format_pattern")

            sql_expr = None
            is_formula = False
            if formula_id and formula_id in formula_by_id:
                sql_expr = formula_by_id[formula_id].get("expr")
                is_formula = True
            elif formula_id and formula_id in formula_by_name:
                sql_expr = formula_by_name[formula_id].get("expr")
                is_formula = True
            elif not column_id and col_name in formula_by_name:
                sql_expr = formula_by_name[col_name].get("expr")
                is_formula = True

            # Inline references to other formulas so nested formula expressions
            # resolve to physical columns instead of unprojected formula names.
            if is_formula:
                sql_expr = _inline_formula_refs(sql_expr, formula_expr_by_name)
                # Resolve display names before fanout-sensitive measures are
                # omitted. Safe operations such as COUNT(DISTINCT [price])
                # still need the underlying column in the derived projection.
                if sql_expr and sql:
                    sql_expr = _sub_outside_strings(_TML_REF, lambda m: f"[{column_paths.get(m[1], m[1])}]", sql_expr)
                if sql_expr and re.search(r"\bquery_groups\s*\(", _STRING_LITERAL.sub("", sql_expr), re.I):
                    record_import_note(
                        "formula",
                        "ThoughtSpot query_groups requires native evaluation; preserved in Model TML only",
                        location=f"{name}.{col_name}",
                    )
                    continue
                if sql_expr:
                    sql_expr = _sub_outside_strings(
                        re.compile(r"\bunique\s+count\s*\(", re.I), lambda _: "COUNT(DISTINCT ", sql_expr
                    )

            if not sql_expr and column_id:
                if "::" in column_id:
                    path_id, col_ref = column_id.split("::", 1)
                    table_name = path_lookup.get(path_id)
                    if table_name:
                        sql_expr = f"{table_name}.{col_ref}"
                    else:
                        sql_expr = col_ref
                else:
                    sql_expr = column_id

            sql_expr = _convert_tml_expr(sql_expr, path_lookup)

            if column_type == "MEASURE":
                agg, unsupported_func = _map_aggregation(properties.get("aggregation"))
                if _measure_can_repeat(sql_expr, agg, repeated, column_roles):
                    record_import_feature(
                        "join_fanout",
                        "unsupported",
                        location=f"{name}.{col_name}",
                        detail="Flattened joins can duplicate rows for "
                        + ", ".join(sorted(repeated))
                        + ". Measure preserved in native TML only.",
                    )
                    continue
                metric_sql = sql_expr
                if agg:
                    metric = Metric(
                        name=col_name,
                        agg=agg,
                        sql=metric_sql,
                        label=label,
                        description=col_description,
                        format=format_pattern,
                    )
                else:
                    if unsupported_func:
                        metric_sql = f"{unsupported_func}({metric_sql})" if metric_sql else unsupported_func
                    metric = Metric(
                        name=col_name,
                        type="derived",
                        sql=metric_sql,
                        label=label,
                        description=col_description,
                        format=format_pattern,
                    )
                metrics.append(metric)
            else:
                data_type = col_def.get("data_type") or (col_def.get("db_column_properties") or {}).get("data_type")
                dim_type, granularity = _map_dimension_type(data_type, bucket)
                dim = Dimension(
                    name=col_name,
                    type=dim_type,
                    sql=sql_expr,
                    granularity=granularity,
                    label=label,
                    description=col_description,
                    format=format_pattern,
                )
                dimensions.append(dim)

        # The SQL generator always selects `model.primary_key` from derived models
        # as a bare column, so it must name a column that exists on the base
        # table. Prefer a dimension named `id`; otherwise infer the key from a
        # base-table column so a model whose key is not literally `id` (e.g.
        # `order_key`) does not project a non-existent `id` column.
        # A repeated base row cannot identify a row of the flattened Model.
        primary_key = None if base_table in repeated else self._infer_model_primary_key(dimensions, metrics, base_table)
        base_source = sources.get(alias_to_table.get(base_table, base_table))
        if base_source and primary_key not in {
            f.metadata["thoughtspot"]["source_column"] for f in (*base_source.dimensions, *base_source.metrics)
        }:
            primary_key = None

        # A joined model is exported as derived SQL (FROM (<sql>) AS t); rewrite
        # its `SELECT *` into explicit aliased columns and update the dimension/
        # metric SQL so the inner table qualifiers stay in scope when queried.
        if sql:
            # Project each local key from its declaring role. The SQL generator
            # expects the foreign key (many_to_one) or the local primary key
            # (one_to_one/one_to_many) as bare columns of the derived table.
            fk_refs: dict[str, tuple[str, str]] = {}
            occupied = {d.name: _simple_table_column(d.sql, roles) for d in dimensions}
            if primary_key:
                occupied.setdefault(primary_key, (base_table, primary_key))
            for source, rel in edges:
                local_pk = rel.type in ("one_to_many", "one_to_one")
                keys = rel.primary_key_columns if local_pk else rel.foreign_key_columns
                projected = []
                for key in keys:
                    # A chained join's local "id" may be buyers.id, even
                    # though the flattened Model's id names orders.id.
                    ref = (source, key)
                    alias = key
                    if alias in occupied and occupied[alias] != ref:
                        alias = f"__tml_key_{len(fk_refs)}"
                        while alias in occupied:
                            alias += "_"
                    occupied[alias] = fk_refs[alias] = ref
                    projected.append(alias)
                if projected != keys:
                    key = projected[0] if len(projected) == 1 else projected
                    if local_pk:
                        rel.primary_key = key
                    else:
                        rel.foreign_key = key

            sql = _expose_joined_columns(sql, roles, dimensions, metrics, base_table, primary_key, fk_refs)
        else:
            # Single-table (join-less) model: no derived subquery wraps it, so the
            # `_expose_joined_columns` rewrite never runs. A formula that refers to
            # another TML column by its model name (e.g. column `gross_revenue`
            # mapped from `sales::gross_amt`, formula `[gross_revenue] -
            # [discount]`) keeps the bare model name, which is not a real column on
            # the base table. Rewrite those bare refs to the backing DB column so
            # the query stays valid.
            _resolve_bare_refs_to_db_columns(dimensions, metrics)

        default_time_dimension = None
        default_grain = None
        for dim in dimensions:
            if dim.type == "time":
                default_time_dimension = dim.name
                default_grain = dim.granularity
                break

        model = Model(
            name=name,
            table=base_table if not sql else None,
            sql=sql,
            description=description,
            primary_key=primary_key,
            dimensions=dimensions,
            metrics=metrics,
            relationships=relationships,
            default_time_dimension=default_time_dimension,
            default_grain=default_grain,
        )

        if base_table:
            setattr(model, "_worksheet_base_table", base_table)
        setattr(model, "_source_tml_type", "model")

        return model

    def _infer_model_primary_key(
        self,
        dimensions: list[Dimension],
        metrics: list[Metric],
        base_table: str | None,
    ) -> str | None:
        """Infer a queryable primary key column for a TML Model.

        Prefer a field named ``id`` but resolve it to its backing physical column
        (a column named ``id`` may map to a differently named DB column, e.g.
        ``column_id: orders::order_key``). Only accept it when its SQL is
        unqualified or belongs to the base table; a joined-table ``id`` (e.g.
        ``customers::id``) is not the base model's key. Otherwise, if the base
        table is known, keep ``id`` when a base-table column actually resolves to
        ``id``; failing that, use the first base-table column so the key
        references a real column. ThoughtSpot often exports numeric key columns as
        measures, so dimensions are scanned first but metrics are considered too.
        Leave the key unset when there is no base column to project.
        """
        fields: list[Dimension | Metric] = [*dimensions, *metrics]
        for field in fields:
            if field.name.lower() == "id":
                table, column = _split_sql_identifier(field.sql)
                if column and (table is None or base_table is None or table == base_table):
                    return column
                break

        if base_table:
            base_columns: list[str] = []
            for field in fields:
                table, column = _split_sql_identifier(field.sql)
                if column and (table is None or table == base_table):
                    base_columns.append(column)
            if "id" in base_columns:
                return "id"
            if base_columns:
                return base_columns[0]

        return None

    def _parse_model_relationships(
        self,
        joins: list[dict[str, Any]],
        table_path_lookup: dict[str, str] | None = None,
        *,
        flattened: bool = False,
    ) -> list[tuple[str, Relationship]]:
        """Build relationships paired with the role owning their local keys.

        Model joins carry `cardinality:` directly (MANY_TO_ONE/ONE_TO_ONE/
        ONE_TO_MANY/MANY_TO_MANY), unlike worksheet joins which only flag
        `is_one_to_one`.
        """
        relationships = []

        for join_def in joins:
            source = join_def.get("source")
            destination = join_def.get("destination")
            if not source or not destination:
                continue

            join_type = _normalize(join_def.get("type")) or "INNER"
            on_value = join_def.get("on")
            # Composite predicates carry more than one key pair; keep all of them
            # so cross-model joins do not silently drop part of the key.
            ref_pairs = _extract_all_join_refs(on_value, table_path_lookup)

            # A join with no equality keys (e.g. a pure range predicate) has no
            # usable cross-model relationship key. Emitting a relationship with
            # unset keys makes sqlctx default to `<name>_id`/`id`, which do not
            # exist; skip it. The predicate stays in the derived join SQL.
            if not ref_pairs:
                continue

            foreign_keys: list[str] = []
            primary_keys: list[str] = []
            for left, right in ref_pairs:
                left_table, left_col = left
                right_table, right_col = right

                if left_table == source and right_table == destination:
                    foreign_keys.append(left_col)
                    primary_keys.append(right_col)
                elif left_table == destination and right_table == source:
                    foreign_keys.append(right_col)
                    primary_keys.append(left_col)
                elif left_table is None and right_table is None:
                    foreign_keys.append(left_col)
                    primary_keys.append(right_col)

            if not foreign_keys:
                continue
            foreign_key = foreign_keys[0] if len(foreign_keys) == 1 else foreign_keys
            primary_key = primary_keys[0] if len(primary_keys) == 1 else primary_keys

            cardinality = _normalize(join_def.get("cardinality"))
            rel_type = _CARDINALITY_MAP.get(cardinality or "", "many_to_one")
            if join_type in {"RIGHT_OUTER", "FULL_OUTER", "OUTER"} and cardinality not in _CARDINALITY_MAP:
                rel_type = "many_to_many"

            # The keys above follow the `many_to_one` convention: `foreign_key` on
            # the source (local) side, `primary_key` on the destination (related)
            # side. sqlctx treats `one_to_many` and `one_to_one` as edges
            # where the related model owns the `foreign_key` and the local model
            # owns the `primary_key`, so swap them to match that key direction.
            if rel_type in ("one_to_many", "one_to_one"):
                foreign_key, primary_key = primary_key, foreign_key

            # Keep the native key information for export, but only expose a
            # query path when the keys capture the entire join. In particular,
            # joining a flattened Model back to a child on the parent's key
            # pairs each detail row with *all* its siblings.
            reason = None
            if len(foreign_keys) != len(_split_join_conjunctions(on_value)):
                reason = "the join predicate contains conditions beyond the equality keys"
            elif cardinality not in _CARDINALITY_MAP:
                reason = "the join cardinality is unknown"
            elif flattened and rel_type in ("one_to_many", "many_to_many"):
                reason = "the flattened Model already includes the child rows"
            if reason:
                record_import_note(
                    "relationship",
                    f"Disabled cross-model relationship because {reason}. The native join is preserved.",
                    location=f"{source}.{destination}",
                )
            relationships.append(
                (
                    source,
                    Relationship(
                        name=destination,
                        type=rel_type,
                        foreign_key=foreign_key,
                        primary_key=primary_key,
                        active=reason is None,
                    ),
                )
            )

        return relationships

    def _build_join_sql(
        self,
        tables: list[dict[str, Any]],
        joins: list[dict[str, Any]],
        table_path_lookup: dict[str, str] | None = None,
        table_name_lookup: dict[str, str] | None = None,
        alias_to_table: dict[str, str] | None = None,
        bindings: dict[str, str] | None = None,
    ) -> tuple[str | None, str | None]:
        base_table = None
        base_alias = None
        if tables:
            base_table = tables[0].get("name") or tables[0].get("id")
            base_alias = tables[0].get("alias")

        # When the base table is aliased, its `column_id`/`on` qualifiers use the
        # alias (e.g. `o::id`), so the relation in scope is the alias. Emit
        # `FROM <table> AS <alias>` and key the join tracking on the alias so the
        # alias resolves instead of failing with "table o not found".
        base_relation = base_alias if (base_alias and base_alias != base_table) else base_table

        joined: set[str] = set()
        if base_relation:
            joined.add(base_relation)

        clauses: list[str] = []

        def relation_sql(role: str) -> str:
            table = (alias_to_table or {}).get(role, role)
            if bindings and table in bindings:
                return f"{bindings[table]} AS {role}"
            if table != role:
                return ".".join(_physical_identifier(p) for p in table.split(".")) + f" AS {role}"
            return role

        if alias_to_table and len(joins) > 1 and any((_normalize(j.get("type")) or "INNER") != "INNER" for j in joins):
            return _outer_join_tree(set(alias_to_table), joins, table_path_lookup or {}, relation_sql)

        if base_relation:
            clauses.append(relation_sql(base_relation))

        extra_predicates = []
        # Legacy Worksheets may declare named relationships without predicates.
        pending = [j for j in joins if j.get("on") or j.get(True)]
        while pending:
            # Joins are grouped by their declaring table, not traversal order.
            # An edge may depend on a table introduced by a later declaration.
            for index, join_def in enumerate(pending):
                if not joined or any(
                    (table_name_lookup or {}).get(join_def.get(end), join_def.get(end)) in joined
                    for end in ("source", "destination")
                ):
                    break
            else:
                raise ValueError("ThoughtSpot: disconnected join graph")
            pending.pop(index)
            source = join_def.get("source")
            destination = join_def.get("destination")
            join_type = _normalize(join_def.get("type")) or "INNER"
            on_value = join_def.get("on")
            if on_value is None and True in join_def:
                on_value = join_def.get(True)
            on_expr = _convert_tml_expr(on_value, table_path_lookup or table_name_lookup)

            if not source or not destination or not on_expr:
                continue

            if table_name_lookup:
                source = table_name_lookup.get(source, source)
                destination = table_name_lookup.get(destination, destination)

            if not base_relation:
                base_table = source
                base_relation = source
                clauses.append(base_relation)
                joined.add(base_relation)

            if source in joined and destination in joined:
                if join_type != "INNER":
                    raise ValueError("ThoughtSpot cannot flatten an outer join between already joined tables")
                extra_predicates.append(f"({on_expr})")
                continue
            if source in joined:
                right = destination
            else:
                right = source
                join_type = {"LEFT_OUTER": "RIGHT_OUTER", "RIGHT_OUTER": "LEFT_OUTER"}.get(join_type, join_type)

            join_keyword = _JOIN_KEYWORDS.get(join_type, "INNER")

            # Role-playing joins keep the alias as the relation name; emit
            # `<table> AS <alias>` so two roles backed by the same table do not
            # produce an ambiguous, duplicated join.
            right_clause = relation_sql(right)
            clauses.append(f"{join_keyword} JOIN {right_clause} ON {on_expr}")
            joined.add(right)

        if not clauses:
            return None, None

        if len(clauses) == 1:
            if base_relation != base_table or (bindings and base_table in bindings):
                # Single but aliased base table (e.g. `name: orders, alias: o`
                # with `column_id: o::amount`): the fields reference `o.*`, so the
                # alias must be in scope. Emit `SELECT * FROM orders AS o`, which
                # `_expose_joined_columns` rewrites into queryable output aliases.
                return f"SELECT * FROM {clauses[0]}", base_relation
            # Single, unaliased base table: `model.table` is the real table name
            # (no subquery wraps it, so there is nothing to alias).
            return None, base_table

        sql = "SELECT * FROM " + clauses[0]
        for clause in clauses[1:]:
            sql += f"\n{clause}"
        if extra_predicates:
            sql += "\nWHERE " + " AND ".join(extra_predicates)

        return sql, base_relation

    def _parse_join_relationships(
        self,
        joins: list[dict[str, Any]],
        table_path_lookup: dict[str, str] | None = None,
        table_name_lookup: dict[str, str] | None = None,
    ) -> list[Relationship]:
        relationships: list[Relationship] = []

        for join_def in joins:
            source = join_def.get("source")
            destination = join_def.get("destination")
            if not source or not destination:
                continue

            join_type = _normalize(join_def.get("type")) or "INNER"
            on_value = join_def.get("on")
            if on_value is None and True in join_def:
                on_value = join_def.get(True)
            lookup = table_path_lookup or table_name_lookup
            left, right = _extract_join_refs(on_value, lookup)

            if table_name_lookup:
                source = table_name_lookup.get(source, source)
                destination = table_name_lookup.get(destination, destination)

            foreign_key = None
            primary_key = None

            if left and right:
                left_table, left_col = left
                right_table, right_col = right

                if left_table == source and right_table == destination:
                    foreign_key = left_col
                    primary_key = right_col
                elif left_table == destination and right_table == source:
                    foreign_key = right_col
                    primary_key = left_col
                else:
                    if left_table == source:
                        foreign_key = left_col
                    if right_table == destination:
                        primary_key = right_col

            rel_type = "one_to_one" if join_def.get("is_one_to_one") else "many_to_one"
            if join_type in {"RIGHT_OUTER", "FULL_OUTER", "OUTER"}:
                rel_type = "many_to_many"

            relationships.append(
                Relationship(
                    name=destination,
                    type=rel_type,
                    foreign_key=foreign_key,
                    primary_key=primary_key,
                )
            )

        return relationships

    def _parse_table_relationships(self, source: str, joins_with: list[dict[str, Any]]) -> list[Relationship]:
        joins = []
        lookup = {}
        for join_def in joins_with:
            destination_def = join_def.get("destination") or {}
            destination = destination_def.get("name") if isinstance(destination_def, dict) else destination_def
            if not destination:
                continue

            join = {**join_def, "source": source, "destination": destination}
            if join_def.get("is_one_to_one"):
                join.setdefault("cardinality", "ONE_TO_ONE")
            # Table TML can append a qualified object identifier to the target.
            for pair in _extract_all_join_refs(join.get("on")):
                for table, _ in pair:
                    if table and table.startswith(f"{destination} ("):
                        lookup[table] = destination
            joins.append(join)
        return [rel for _, rel in self._parse_model_relationships(joins, lookup)]

    def _table_name_lookup(self, tables: list[dict[str, Any]]) -> dict[str, str]:
        lookup: dict[str, str] = {}
        for table in tables:
            table_id = table.get("id") or table.get("name")
            table_name = table.get("name") or table.get("id")
            if table_id and table_name:
                lookup[table_id] = table_name
        # Model `column_id`s reference a table by its `name` even when an `id`
        # is present (e.g. `column_id: orders::amount` for a table with
        # `id: orders_tbl`). Map `name -> name` too so those qualifiers resolve
        # instead of being dropped, which would emit ambiguous unqualified
        # columns in joined models. `id -> name` mappings take precedence.
        for table in tables:
            table_name = table.get("name")
            if table_name and table_name not in lookup:
                lookup[table_name] = table_name
        return lookup

    def export(self, graph: SemanticGraph, output_path: str | Path) -> None:
        """Export semantic graph to ThoughtSpot table TML files."""
        owned_metrics = [metric for model in graph.models.values() for metric in model.metrics]
        if any(not any(metric is owned for owned in owned_metrics) for metric in graph.metrics.values()):
            unplaced = ", ".join(
                name for name, metric in graph.metrics.items() if not any(metric is owned for owned in owned_metrics)
            )
            record_export_feature(
                "graph_metrics", "rejected", detail=f"ThoughtSpot formulas require an owning model: {unplaced}"
            )
            raise ValueError(
                "ThoughtSpot export cannot place graph-level metrics; model formulas require an owning model"
            )
        output_path = Path(output_path)

        from sqlctx.core.inheritance import resolve_model_inheritance

        resolved_models = resolve_model_inheritance(graph.models)
        reject_unsupported_export("thoughtspot", self._unsupported_constructs(resolved_models))
        for model in resolved_models.values():
            key = model.primary_key_columns
            if key and not (len(key) == 1 and key[0].lower() == "id" and model.get_dimension(key[0])):
                record_export_note(
                    "primary_key",
                    f"TML has no primary-key property; key {', '.join(key)} of '{model.name}' is not exported",
                    source="thoughtspot",
                )

        if output_path.suffix and not output_path.is_dir() and len(resolved_models) > 1:
            record_export_feature(
                "multiple_models", "rejected", detail="A single TML file cannot contain multiple models"
            )
            raise ValueError("ThoughtSpot export needs an output directory for multiple models")
        # Prepare all documents before creating output; a rejected edit must not
        # leave a partially written document set.
        documents = [(model.name, self._export_model(model, resolved_models)) for model in resolved_models.values()]

        if output_path.is_dir() or not output_path.suffix:
            output_path.mkdir(parents=True, exist_ok=True)
            for name, tml in documents:
                file_path = output_child(output_path, f"{name}.{tml['__type']}.tml")
                with open(file_path, "w") as f:
                    yaml.safe_dump(tml["data"], f, sort_keys=False)
        else:
            if documents:
                _, tml = documents[0]
                output_path.parent.mkdir(parents=True, exist_ok=True)
                with open(output_path, "w") as f:
                    yaml.safe_dump(tml["data"], f, sort_keys=False)

    def _unsupported_constructs(self, models: dict[str, Model]) -> list[tuple[str, str, str]]:
        """Constructs TML columns cannot carry, as ``(feature, location, detail)``."""
        problems: list[tuple[str, str, str]] = []
        for model in models.values():
            if model.security is not None:
                problems.append(
                    (
                        "security",
                        model.name,
                        f"Model '{model.name}' defines security policies that ThoughtSpot TML export cannot preserve",
                    )
                )
            if (model.metadata or {}).get("thoughtspot", {}).get("kind") in ("model", "sql_view"):
                # _export_model checks that the native state is still current.
                continue
            native_table = (model.metadata or {}).get("thoughtspot", {}).get("kind") == "table"
            for metric in model.metrics:
                location = f"{model.name}.{metric.name}"
                if metric.filters:
                    problems.append(
                        (
                            "metric_filter",
                            location,
                            f"Filter on '{location}' needs a conditional formula (sum_if/count_if), "
                            "which this exporter does not write",
                        )
                    )
                elif (
                    metric.agg == "count"
                    and not metric.sql
                    and not native_table
                    and len(model.primary_key_columns) != 1
                ):
                    problems.append(
                        (
                            "metric_aggregation",
                            location,
                            f"Row count '{location}' needs a column to count; declare a single-column primary key",
                        )
                    )
            for rel in model.relationships:
                target = models.get(rel.related_model)
                if not native_table and not self._join_keys(model, rel, target):
                    problems.append(
                        (
                            "relationship",
                            f"{model.name}.{rel.name}",
                            f"Relationship '{model.name}.{rel.name}' has no resolvable join keys",
                        )
                    )
        return problems

    @staticmethod
    def _join_keys(model: Model, rel: Relationship, target: Model | None) -> list[tuple[str, str]]:
        """``(base column, related column)`` pairs of a join; empty when they cannot be resolved.

        A relationship without its own key joins on the primary key of the model
        on that side.
        """
        if rel.type in {"one_to_many", "one_to_one"}:
            base_columns = rel.primary_key_columns or model.primary_key_columns
            related_columns = rel.foreign_key_columns
        else:
            base_columns = rel.foreign_key_columns
            related_columns = rel.primary_key_columns or (target.primary_key_columns if target else [])
        if len(base_columns) != len(related_columns):
            return []
        return list(zip(base_columns, related_columns))

    def _export_model(self, model: Model, models: dict[str, Model] | None = None) -> dict[str, Any]:
        native = (model.metadata or {}).get("thoughtspot", {})
        kind = native.get("kind")
        if "document_id" in native:
            document = native.get("document", {})
            if native["document_id"] != _document_id(document):
                record_export_feature(kind, "rejected", location=model.name)
                raise ValueError(f"ThoughtSpot: edited native {kind} document for {model.name!r}")
            if kind in {"table", "sql_view"} and native.get("joins_with", []) != document[kind].get("joins_with", []):
                record_export_feature("native_joins", "rejected", location=model.name)
                raise ValueError(f"ThoughtSpot: edited native joins_with for {model.name!r}")
            if kind == "table" and _unchanged_source(model, native["document_id"]):
                return {"__type": "table", "data": document}
        if kind in ("model", "sql_view"):
            if native.get("state") != _native_state(model):
                record_export_feature(kind, "rejected", location=model.name)
                raise ValueError(f"ThoughtSpot: edited native {kind} {model.name!r} cannot be exported faithfully")
            for name, expected in native.get("sources", {}).items():
                if not _unchanged_source((models or {}).get(name), expected):
                    record_export_feature("model_source", "rejected", location=model.name)
                    raise ValueError(f"ThoughtSpot: missing or edited native source {name!r} in {model.name!r}")
            return {"__type": kind, "data": native["document"]}
        if self._should_export_worksheet(model):
            return {"__type": "worksheet", "data": self._export_worksheet(model, models or {})}
        return {"__type": "table", "data": self._export_table(model)}

    def _should_export_worksheet(self, model: Model) -> bool:
        if (model.metadata or {}).get("thoughtspot", {}).get("kind") == "table":
            if model.sql is not None:
                record_export_feature("sql_view", "rejected", location=model.name)
                raise ValueError(
                    f"ThoughtSpot table '{model.name}': SQL source edits require unsupported sql_view export"
                )
            return False
        if getattr(model, "_source_tml_type", None) == "worksheet":
            return True
        if model.sql is not None:
            return True
        if model.relationships:
            return True
        return False

    def _export_table(self, model: Model) -> dict[str, Any]:
        db, schema, table = _split_table_name(model.table)

        table_def: dict[str, Any] = {
            "name": model.name,
            "description": model.description,
        }
        native = (model.metadata or {}).get("thoughtspot", {})
        if native.get("kind") == "table":
            for field in [*model.dimensions, *model.metrics]:
                if (
                    field.sql
                    and _preserved_column_binding(field) is None
                    and not _SIMPLE_IDENTIFIER.fullmatch(field.sql)
                ):
                    record_export_feature("table_field_expression", "rejected", location=f"{model.name}.{field.name}")
                    raise ValueError(
                        f"ThoughtSpot table '{model.name}': field '{field.name}' has a SQL expression "
                        "that cannot be represented as a native table column"
                    )
            if native.get("relationships", []) != [rel.model_dump() for rel in model.relationships] or (
                native.get("joins_with") and native.get("name") != model.name
            ):
                record_export_feature("native_joins", "rejected", location=model.name)
                raise ValueError(
                    f"ThoughtSpot table '{model.name}': edited native joins_with cannot be exported faithfully"
                )
            if "joins_with" in native:
                table_def["joins_with"] = deepcopy(native["joins_with"])
        for key in ("connection", "connection_name"):
            if key in native:
                table_def[key] = deepcopy(native[key])

        if db:
            table_def["db"] = db
        if schema:
            table_def["schema"] = schema
        if table:
            table_def["db_table"] = table

        columns: list[dict[str, Any]] = []

        for dim in model.dimensions:
            data_type = "VARCHAR"
            if dim.type == "numeric":
                data_type = "DOUBLE"
            elif dim.type == "boolean":
                data_type = "BOOL"
            elif dim.type == "time":
                data_type = "DATETIME" if dim.granularity in {"hour", "minute", "second"} else "DATE"

            col_def: dict[str, Any] = {
                "name": dim.name,
                "db_column_name": _preserved_column_binding(dim) or _simple_column(dim.sql, dim.name),
                "data_type": data_type,
                "properties": {
                    "column_type": "ATTRIBUTE",
                },
            }

            if dim.description:
                col_def["description"] = dim.description
            if dim.label:
                col_def["custom_name"] = dim.label
            if dim.format:
                col_def["properties"]["format_pattern"] = dim.format
            if dim.type == "time" and dim.granularity:
                bucket = {v: k for k, v in _BUCKET_MAP.items()}.get(dim.granularity)
                if bucket:
                    col_def["properties"]["default_date_bucket"] = bucket

            _restore_column_type(col_def, dim.metadata, dim.type)

            columns.append(col_def)

        for metric in model.metrics:
            data_type = "DOUBLE"
            # TML counts a column, not rows; the non-null key counts every row.
            row_count_column = (
                model.primary_key_columns[0]
                if metric.agg == "count" and not metric.sql and len(model.primary_key_columns) == 1
                else None
            )
            col_def: dict[str, Any] = {
                "name": metric.name,
                "db_column_name": _preserved_column_binding(metric)
                or row_count_column
                or _simple_column(metric.sql, metric.name),
                "data_type": data_type,
                "properties": {
                    "column_type": "MEASURE",
                },
            }

            if metric.description:
                col_def["description"] = metric.description
            if metric.label:
                col_def["custom_name"] = metric.label
            if metric.format:
                col_def["properties"]["format_pattern"] = metric.format

            if metric.agg:
                agg_map = {
                    "sum": "SUM",
                    "count": "COUNT",
                    "count_distinct": "COUNT_DISTINCT",
                    "avg": "AVERAGE",
                    "min": "MIN",
                    "max": "MAX",
                    "median": "MEDIAN",
                }
                col_def["properties"]["aggregation"] = agg_map.get(metric.agg, "NONE")
            else:
                col_def["properties"]["aggregation"] = "NONE"

            _restore_column_type(col_def, metric.metadata)
            columns.append(col_def)

        if columns:
            table_def["columns"] = columns

        return {
            "table": table_def,
        }

    def _export_worksheet(self, model: Model, models: dict[str, Model] | None = None) -> dict[str, Any]:
        base_table = getattr(model, "_worksheet_base_table", None)
        if not base_table:
            base_table = model.table or model.name

        tables = [{"name": base_table}]
        joins: list[dict[str, Any]] = []
        table_paths: list[dict[str, Any]] = [{"id": base_table, "table": base_table}]

        for rel in model.relationships:
            tables.append({"name": rel.related_model})
            join_name = f"{base_table}_{rel.name}"
            join_type = "LEFT_OUTER" if rel.type in {"many_to_one", "one_to_one"} else "OUTER"
            # export() has already refused relationships without resolvable keys.
            keys = self._join_keys(model, rel, (models or {}).get(rel.related_model))
            if rel.type in {"one_to_many", "one_to_one"}:
                pairs = [(rel.related_model, related, base_table, base) for base, related in keys]
            else:
                pairs = [(base_table, base, rel.related_model, related) for base, related in keys]
            on_expr = " AND ".join(
                f"[{left_table}::{left_key}] = [{right_table}::{right_key}]"
                for left_table, left_key, right_table, right_key in pairs
            )
            joins.append(
                {
                    "name": join_name,
                    "source": base_table,
                    "destination": rel.related_model,
                    "type": join_type,
                    "on": on_expr,
                    "is_one_to_one": rel.type == "one_to_one",
                }
            )
            table_paths.append(
                {
                    "id": rel.name,
                    "table": rel.related_model,
                    "join_path": [{"join": [join_name]}],
                }
            )

        tables_set = {t["name"] for t in tables}

        formulas: list[dict[str, Any]] = []
        worksheet_columns: list[dict[str, Any]] = []
        formula_counter = 0

        def add_formula(name: str, expr: str | None) -> str:
            nonlocal formula_counter
            formula_counter += 1
            formula_id = f"formula_{formula_counter}"
            formulas.append(
                {
                    "name": name,
                    "expr": expr,
                    "id": formula_id,
                }
            )
            return formula_id

        for dim in model.dimensions:
            dim_sql = _worksheet_sql(dim) or dim.name
            table_ref, col_ref = _split_sql_identifier(dim_sql)
            if not table_ref and col_ref:
                table_ref = base_table
            if table_ref in tables_set and col_ref:
                column_id = f"{table_ref}::{col_ref}"
                formula_id = None
            else:
                formula_id = add_formula(dim.name, _sql_to_tml_expr(dim_sql, base_table, tables_set))
                column_id = None

            props: dict[str, Any] = {"column_type": "ATTRIBUTE"}
            if dim.type == "time" and dim.granularity:
                bucket = {v: k for k, v in _BUCKET_MAP.items()}.get(dim.granularity)
                if bucket:
                    props["default_date_bucket"] = bucket
            if dim.format:
                props["format_pattern"] = dim.format

            col_def: dict[str, Any] = {
                "name": dim.name,
                "properties": props,
            }

            if dim.label:
                col_def["custom_name"] = dim.label
            if dim.description:
                col_def["description"] = dim.description
            if column_id:
                col_def["column_id"] = column_id
            if formula_id:
                col_def["formula_id"] = formula_id

            worksheet_columns.append(col_def)

        for metric in model.metrics:
            metric_sql = _worksheet_sql(metric) or metric.name
            # TML counts a column, not rows; the non-null key counts every row.
            if metric.agg == "count" and not metric.sql and len(model.primary_key_columns) == 1:
                metric_sql = model.primary_key_columns[0]
            table_ref, col_ref = _split_sql_identifier(metric_sql)
            if not table_ref and col_ref:
                table_ref = base_table
            if table_ref in tables_set and col_ref:
                column_id = f"{table_ref}::{col_ref}"
                formula_id = None
            else:
                formula_id = add_formula(metric.name, _sql_to_tml_expr(metric_sql, base_table, tables_set))
                column_id = None

            props: dict[str, Any] = {"column_type": "MEASURE"}
            if metric.format:
                props["format_pattern"] = metric.format

            if metric.agg:
                agg_map = {
                    "sum": "SUM",
                    "count": "COUNT",
                    "count_distinct": "COUNT_DISTINCT",
                    "avg": "AVERAGE",
                    "min": "MIN",
                    "max": "MAX",
                    "median": "MEDIAN",
                }
                props["aggregation"] = agg_map.get(metric.agg, "NONE")
            else:
                props["aggregation"] = "NONE"

            col_def: dict[str, Any] = {
                "name": metric.name,
                "properties": props,
            }

            if metric.label:
                col_def["custom_name"] = metric.label
            if metric.description:
                col_def["description"] = metric.description
            if column_id:
                col_def["column_id"] = column_id
            if formula_id:
                col_def["formula_id"] = formula_id

            worksheet_columns.append(col_def)

        worksheet_def: dict[str, Any] = {
            "name": model.name,
            "description": model.description,
            "tables": tables,
        }

        if joins:
            worksheet_def["joins"] = joins
        if table_paths:
            worksheet_def["table_paths"] = table_paths
        if formulas:
            worksheet_def["formulas"] = formulas
        if worksheet_columns:
            worksheet_def["worksheet_columns"] = worksheet_columns

        return {
            "worksheet": worksheet_def,
        }
