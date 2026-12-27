"""Tableau adapter for importing Tableau .tds/.twb/.tdsx/.twbx datasource definitions."""

import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from sqlctx.adapters.base import BaseAdapter, safe_is_within
from sqlctx.core.dimension import Dimension
from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.relationship import Relationship
from sqlctx.core.segment import Segment
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.fidelity import record_import_note

# Only metadata XML is consumed from packages; bundled extracts are never read.
_MAX_PACKAGE_MEMBERS = 10_000
_MAX_PACKAGE_XML_BYTES = 64 * 1024 * 1024
_MAX_PACKAGE_XML_RATIO = 1_000
_MAX_EXPANDED_FORMULA = 65_536
_MAX_CALCULATION_DEPTH = 64

# --- Type mapping ---
_DATATYPE_MAP: dict[str, str] = {
    "string": "categorical",
    "integer": "numeric",
    "real": "numeric",
    "date": "time",
    "datetime": "time",
    "boolean": "boolean",
    # Geospatial columns (Tableau's TABLEAU.TABGEOGRAPHY); treated as
    # categorical since they group/filter rather than aggregate numerically.
    "spatial": "categorical",
}

_DATATYPE_GRANULARITY: dict[str, str] = {
    "date": "day",
    "datetime": "hour",
}

# --- Aggregation mapping (case-insensitive via .lower()) ---
_AGGREGATION_MAP: dict[str, str] = {
    "sum": "sum",
    "avg": "avg",
    "count": "count",
    "countd": "count_distinct",
    "min": "min",
    "max": "max",
    "median": "median",
    "stdev": "stddev",
    "stdevp": "stddev_pop",
    "var": "variance",
    "varp": "variance_pop",
}

_PASSTHROUGH_AGGS: set[str] = {"attr", "none", "user"}

# --- Formula patterns ---
_FIELD_REF_RE = re.compile(r"\[([^\]]+)\]")
_LOD_RE = re.compile(r"\{")
_TABLE_CALC_FUNCS: set[str] = {
    "RUNNING_SUM",
    "RUNNING_AVG",
    "RUNNING_COUNT",
    "RUNNING_MIN",
    "RUNNING_MAX",
    "LOOKUP",
    "INDEX",
    "FIRST",
    "LAST",
    "SIZE",
    "TOTAL",
    "WINDOW_SUM",
    "WINDOW_AVG",
    "WINDOW_MIN",
    "WINDOW_MAX",
    "WINDOW_COUNT",
    "WINDOW_MEDIAN",
    "WINDOW_STDEV",
    "WINDOW_VAR",
    "PREVIOUS_VALUE",
    "RANK",
    "RANK_DENSE",
    "RANK_MODIFIED",
    "RANK_PERCENTILE",
    "RANK_UNIQUE",
}
_UNTRANSLATABLE_FUNC_PREFIXES: tuple[str, ...] = ("SCRIPT_", "MODEL_")
_ALLOWED_DATEADD_UNITS: frozenset[str] = frozenset(
    {"year", "quarter", "month", "week", "day", "hour", "minute", "second"}
)
_TABLEAU_DATE_LITERAL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TABLEAU_TIMESTAMP_LITERAL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$")

# Regex for function calls: FUNC_NAME(...)
_FUNC_CALL_RE = re.compile(r"\b([A-Z_][A-Z0-9_]*)\s*\(", re.IGNORECASE)

# --- Formula replacement patterns ---
# Each is (pattern, replacement_func_or_str)
_ZN_RE = re.compile(r"\bZN\s*\(", re.IGNORECASE)
_IFNULL_RE = re.compile(r"\bIFNULL\s*\(", re.IGNORECASE)
_IIF_RE = re.compile(r"\bIIF\s*\(", re.IGNORECASE)
_CONTAINS_RE = re.compile(r"\bCONTAINS\s*\(", re.IGNORECASE)
_DATETRUNC_RE = re.compile(r"\bDATETRUNC\s*\(", re.IGNORECASE)
_COUNTD_RE = re.compile(r"\bCOUNTD\s*\(", re.IGNORECASE)
_LEN_RE = re.compile(r"\bLEN\s*\(", re.IGNORECASE)
_ISNULL_RE = re.compile(r"\bISNULL\s*\(", re.IGNORECASE)
_COMMENT_RE = re.compile(r"//[^\n]*", re.MULTILINE)
_DATEADD_RE = re.compile(r"\bDATEADD\s*\(", re.IGNORECASE)
_MID_RE = re.compile(r"\bMID\s*\(", re.IGNORECASE)
_FIND_RE = re.compile(r"\bFIND\s*\(", re.IGNORECASE)
_SIMPLE_SQL_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DOUBLE_EQUALS_RE = re.compile(r"(?<![=!<>])==(?!=)")

# Simple function renames (Tableau name -> SQL name)
_SIMPLE_RENAMES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bSTDEV\s*\(", re.IGNORECASE), "STDDEV("),
    (re.compile(r"\bSTDEVP\s*\(", re.IGNORECASE), "STDDEV_POP("),
    (re.compile(r"\bVAR\s*\(", re.IGNORECASE), "VARIANCE("),
    (re.compile(r"\bVARP\s*\(", re.IGNORECASE), "VAR_POP("),
    (re.compile(r"\bMID\s*\(", re.IGNORECASE), "SUBSTRING("),
    (re.compile(r"\bFIND\s*\(", re.IGNORECASE), "STRPOS("),
    (re.compile(r"\bSTARTSWITH\s*\(", re.IGNORECASE), "STARTS_WITH("),
    (re.compile(r"\bENDSWITH\s*\(", re.IGNORECASE), "ENDS_WITH("),
    (re.compile(r"\bCHAR\s*\(", re.IGNORECASE), "CHR("),
    (re.compile(r"\bMAKEDATE\s*\(", re.IGNORECASE), "MAKE_DATE("),
    (re.compile(r"\bMAKETIME\s*\(", re.IGNORECASE), "MAKE_TIME("),
    (re.compile(r"\bMAKEDATETIME\s*\(", re.IGNORECASE), "MAKE_TIMESTAMP("),
]

# Tableau-specific functions that need balanced-paren-aware wrapping
_TABLEAU_CAST_FUNCS: dict[str, str] = {
    "INT": "CAST({arg} AS INTEGER)",
    "FLOAT": "CAST({arg} AS DOUBLE)",
    "STR": "CAST({arg} AS VARCHAR)",
}

# Regex to detect Tableau-only functions that have no SQL equivalent
_TABLEAU_ONLY_FUNCS: set[str] = {
    "ATTR",
    "ISMEMBEROF",
    "USERNAME",
    "USERDOMAIN",
    "FULLNAME",
    "ISFULLDATETIME",
    "RAWSQLAGG_REAL",
    "RAWSQLAGG_STR",
    "RAWSQL_REAL",
    "RAWSQL_STR",
    "RAWSQL_INT",
    "RAWSQL_BOOL",
    "RAWSQL_DATE",
    "RAWSQL_DATETIME",
}


def _has_lod_or_table_calc(formula: str) -> bool:
    """Check if formula contains LOD expressions or table calculations."""
    if _LOD_RE.search(formula):
        return True
    for match in _FUNC_CALL_RE.finditer(formula):
        func_name = match.group(1).upper()
        if (
            func_name in _TABLE_CALC_FUNCS
            or func_name in _TABLEAU_ONLY_FUNCS
            or func_name.startswith(_UNTRANSLATABLE_FUNC_PREFIXES)
        ):
            return True
    return False


def _protect_tableau_literals_and_strip_comments(
    formula: str, *, field_refs: list[tuple[str, int, int]] | None = None, field_names: dict[str, str] | None = None
) -> tuple[str, list[tuple[str, str, str | None]]]:
    """Protect Tableau strings, date literals, and field tokens, and remove ``//`` comments.

    Each replacement tuple is ``(sentinel, sql_replacement, raw_string_literal_or_none)``.
    """
    out: list[str] = []
    replacements: list[tuple[str, str, str | None]] = []
    used_sentinels: set[str] = set()
    i = 0
    while i < len(formula):
        if formula.startswith("//", i):
            end = formula.find("\n", i + 2)
            if end < 0:
                break
            out.append("\n")
            i = end + 1
            continue
        if formula[i] == "[":
            end = formula.find("]", i + 1)
            if end >= 0:
                field_name = formula[i + 1 : end]
                qualifier = ""
                if end + 2 < len(formula) and formula[end + 1 : end + 3] == ".[":
                    qualified_end = formula.find("]", end + 3)
                    if qualified_end >= 0:
                        qualifier = field_name + "."
                        field_name = formula[end + 3 : qualified_end]
                        end = qualified_end
                nonce = len(replacements)
                sentinel = f'"__sqlctx_tableau_field_{nonce}__"'
                while sentinel in formula or sentinel in used_sentinels:
                    nonce += 1
                    sentinel = f'"__sqlctx_tableau_field_{nonce}__"'
                used_sentinels.add(sentinel)
                normalized_field = _normalize_column_name(field_name)
                reference = qualifier + normalized_field
                resolved = (field_names or {}).get(reference, normalized_field)
                if field_refs is not None:
                    field_refs.append((reference, i, end + 1))
                replacements.append((sentinel, _quote_identifier_if_needed(resolved), None))
                out.append(sentinel)
                i = end + 1
                continue
        if formula[i] == "#":
            end = formula.find("#", i + 1)
            if end > i + 1:
                body = formula[i + 1 : end].strip()
                date_sql: str | None = None
                if _TABLEAU_DATE_LITERAL_RE.fullmatch(body):
                    date_sql = f"DATE '{body}'"
                elif _TABLEAU_TIMESTAMP_LITERAL_RE.fullmatch(body):
                    date_sql = f"TIMESTAMP '{body.replace('T', ' ')}'"
                if date_sql is not None:
                    nonce = len(replacements)
                    sentinel = f"__sqlctx_tableau_date_{nonce}__"
                    while sentinel in formula or sentinel in used_sentinels:
                        nonce += 1
                        sentinel = f"__sqlctx_tableau_date_{nonce}__"
                    used_sentinels.add(sentinel)
                    replacements.append((sentinel, date_sql, None))
                    out.append(sentinel)
                    i = end + 1
                    continue
        quote = formula[i]
        if quote not in ("'", '"'):
            out.append(quote)
            i += 1
            continue

        end = i + 1
        value: list[str] = []
        while end < len(formula):
            if formula[end] == quote:
                if end + 1 < len(formula) and formula[end + 1] == quote:
                    value.append(quote)
                    end += 2
                    continue
                end += 1
                break
            value.append(formula[end])
            end += 1

        raw_value = "".join(value)
        if quote == "'":
            normalized = formula[i:end]
        else:
            normalized = "'" + raw_value.replace("'", "''") + "'"
        nonce = len(replacements)
        sentinel = f"'__sqlctx_tableau_literal_{nonce}__'"
        while sentinel in formula or sentinel[1:-1] in formula or sentinel in used_sentinels:
            nonce += 1
            sentinel = f"'__sqlctx_tableau_literal_{nonce}__'"
        used_sentinels.add(sentinel)
        replacements.append((sentinel, normalized, raw_value))
        out.append(sentinel)
        i = end
    return "".join(out), replacements


def _expanded_calculations(columns: list[ET.Element], *, local_owners: set[str]) -> dict[str, str | None]:
    """Inline calculated fields before deciding their source table and aggregation grain."""
    calculations = {
        _normalize_column_name(column.get("name", "")): calc
        for column in columns
        if (calc := column.find("calculation")) is not None
    }
    expanded: dict[str, str | None] = {}

    def expand(name: str, depth: int) -> str | None:
        if name in expanded:
            return expanded[name]
        # A reference back to a pending field is a cycle. Bound both deep
        # dependency chains and repeated references that double at each step.
        if depth >= _MAX_CALCULATION_DEPTH:
            return None
        expanded[name] = None
        calc = calculations[name]
        formula = calc.get("formula")
        if not formula or calc.get("class", "tableau") != "tableau":
            return None
        refs: list[tuple[str, int, int]] = []
        _protect_tableau_literals_and_strip_comments(formula, field_refs=refs)
        for ref, start, end in reversed(refs):
            calc_name: str | None = None
            if ref in calculations:
                calc_name = ref
            elif "." in ref:
                qualifier, leaf = ref.rsplit(".", 1)
                if qualifier in local_owners and qualifier.casefold() != "parameters" and leaf in calculations:
                    calc_name = leaf
            if calc_name is None:
                continue
            child = expand(calc_name, depth + 1)
            if not child:
                return None
            # A trailing // comment must not swallow the enclosing expression.
            replacement = f"({child}\n)" if "//" in child else f"({child})"
            if len(formula) + len(replacement) - (end - start) > _MAX_EXPANDED_FORMULA:
                return None
            formula = formula[:start] + replacement + formula[end:]
        expanded[name] = formula
        return formula

    for name in calculations:
        expand(name, 0)
    return expanded


def _find_matching_paren(s: str, open_pos: int) -> int:
    """Find the position of the matching closing paren, handling nesting.

    Args:
        s: The string to search in
        open_pos: Position of the opening '('

    Returns:
        Position of the matching ')' or -1 if not found
    """
    depth = 0
    in_string = False
    string_char = None
    i = open_pos
    while i < len(s):
        c = s[i]
        if in_string:
            if c == string_char:
                # Check for doubled-quote escape ('' or "")
                if i + 1 < len(s) and s[i + 1] == string_char:
                    i += 2  # Skip the escaped pair
                    continue
                in_string = False
        elif c in ("'", '"'):
            in_string = True
            string_char = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _replace_func_balanced(text: str, func_re: re.Pattern, template: str) -> str:
    """Replace a function call using balanced-paren matching (iterative).

    template uses {arg} for the extracted argument.
    """
    result = text
    pos = 0
    while True:
        m = func_re.search(result, pos)
        if m is None:
            return result
        start = m.start()
        open_paren = m.end() - 1
        close_paren = _find_matching_paren(result, open_paren)
        if close_paren == -1:
            pos = m.end()
            continue
        arg = result[open_paren + 1 : close_paren].strip()
        replacement = template.format(arg=arg)
        result = result[:start] + replacement + result[close_paren + 1 :]
        pos = start


def _replace_field_refs(formula: str) -> str:
    """Replace [FieldName] references with quoted column names, skipping string literals.

    Handles Tableau's qualified names: [table].[column] -> column
    Skips brackets inside string literals (single or double quoted).
    """
    result = []
    i = 0
    in_string = False
    string_char = None

    while i < len(formula):
        c = formula[i]

        if in_string:
            if c == string_char:
                if i + 1 < len(formula) and formula[i + 1] == string_char:
                    # Doubled-quote escape: append both and skip
                    result.append(c)
                    result.append(formula[i + 1])
                    i += 2
                else:
                    result.append(c)
                    in_string = False
                    i += 1
            else:
                result.append(c)
                i += 1
            continue

        if c in ("'", '"'):
            in_string = True
            string_char = c
            result.append(c)
            i += 1
            continue

        if c == "[":
            # Find matching ]
            end = formula.find("]", i + 1)
            if end == -1:
                result.append(c)
                i += 1
                continue
            field_name = formula[i + 1 : end]

            # Check if next char starts another bracket reference (qualified name)
            # e.g. [table].[column]
            if end + 2 < len(formula) and formula[end + 1] == "." and formula[end + 2] == "[":
                end2 = formula.find("]", end + 3)
                if end2 != -1:
                    field_name = formula[end + 3 : end2]
                    i = end2 + 1
                else:
                    i = end + 1
            else:
                i = end + 1

            result.append(_quote_identifier_if_needed(_normalize_column_name(field_name)))
            continue

        result.append(c)
        i += 1

    return "".join(result)


def _convert_double_quotes(text: str) -> str:
    """Convert Tableau double-quoted string literals to SQL single quotes.

    Tableau uses "hello" for strings, SQL uses 'hello'. Double quotes in SQL
    mean identifiers. Must skip brackets (already processed) and single-quoted
    strings.
    """
    result = []
    i = 0
    while i < len(text):
        c = text[i]
        if c == "'":
            # Single-quoted string: pass through as-is
            result.append(c)
            i += 1
            while i < len(text):
                result.append(text[i])
                if text[i] == "'" and (i + 1 >= len(text) or text[i + 1] != "'"):
                    i += 1
                    break
                i += 1
        elif c == '"':
            # Double-quoted string: convert to single quotes
            # Escape any apostrophes inside, and preserve escaped "" as literal "
            result.append("'")
            i += 1
            while i < len(text):
                if text[i] == '"':
                    if i + 1 < len(text) and text[i + 1] == '"':
                        # Escaped double quote "" -> literal " in single-quoted string
                        result.append('"')
                        i += 2
                    else:
                        result.append("'")
                        i += 1
                        break
                elif text[i] == "'":
                    # Apostrophe inside string: escape for SQL single-quoted literal
                    result.append("''")
                    i += 1
                else:
                    result.append(text[i])
                    i += 1
        else:
            result.append(c)
            i += 1
    return "".join(result)


def _strip_comments(text: str) -> str:
    """Strip // line comments while preserving // inside string literals.

    E.g. '://' in a string is NOT a comment start.
    Handles doubled-quote escapes ('') inside string literals.
    """
    result = []
    i = 0
    while i < len(text):
        c = text[i]
        if c in ("'", '"'):
            # Inside a string literal: pass through until matching quote
            quote = c
            result.append(c)
            i += 1
            while i < len(text):
                if text[i] == quote:
                    if i + 1 < len(text) and text[i + 1] == quote:
                        # Doubled-quote escape: append both and skip
                        result.append(text[i])
                        result.append(text[i + 1])
                        i += 2
                    else:
                        # End of string
                        result.append(text[i])
                        i += 1
                        break
                else:
                    result.append(text[i])
                    i += 1
        elif c == "/" and i + 1 < len(text) and text[i + 1] == "/":
            # Skip until end of line
            while i < len(text) and text[i] != "\n":
                i += 1
        else:
            result.append(c)
            i += 1
    return "".join(result)


def _split_args_balanced(text: str) -> list[str]:
    """Split comma-separated arguments respecting parentheses and string literals."""
    args: list[str] = []
    depth = 0
    current: list[str] = []
    in_string = False
    string_char: str | None = None
    i = 0
    length = len(text)

    while i < length:
        c = text[i]
        if in_string:
            current.append(c)
            if c == string_char:
                if i + 1 < length and text[i + 1] == string_char:
                    current.append(text[i + 1])
                    i += 2
                    continue
                in_string = False
        elif c in ("'", '"'):
            in_string = True
            string_char = c
            current.append(c)
        elif c == "(":
            depth += 1
            current.append(c)
        elif c == ")":
            depth -= 1
            current.append(c)
        elif c == "," and depth == 0:
            args.append("".join(current).strip())
            current = []
        else:
            current.append(c)
        i += 1

    if current:
        args.append("".join(current).strip())

    return args


def _translate_iif(text: str) -> str:
    """Translate 3-arg and 4-arg IIF(cond, then, else[, unknown]) iteratively."""
    result = text
    pos = 0
    while True:
        m = _IIF_RE.search(result, pos)
        if m is None:
            return result
        start = m.start()
        open_paren = m.end() - 1
        close_paren = _find_matching_paren(result, open_paren)
        if close_paren == -1:
            pos = m.end()
            continue
        inner = result[open_paren + 1 : close_paren]
        args = _split_args_balanced(inner)
        if len(args) == 4:
            cond, then_val, else_val, unknown_val = args[0], args[1], args[2], args[3]
            replacement = f"CASE WHEN ({cond}) THEN {then_val} WHEN NOT ({cond}) THEN {else_val} ELSE {unknown_val} END"
            result = result[:start] + replacement + result[close_paren + 1 :]
            pos = start
        elif len(args) == 3:
            cond, then_val, else_val = args[0], args[1], args[2]
            replacement = f"CASE WHEN {cond} THEN {then_val} ELSE {else_val} END"
            result = result[:start] + replacement + result[close_paren + 1 :]
            pos = start
        else:
            pos = m.end()


def _translate_if_then(text: str) -> str:
    """Translate nested Tableau IF/THEN/ELSEIF/ELSE/END blocks to SQL CASE WHEN in O(N) time."""
    stack: list[dict] = []
    edits: list[tuple[int, int, str]] = []
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if ch in ("'", '"'):
            quote = ch
            i += 1
            while i < length:
                if text[i] == quote:
                    if i + 1 < length and text[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch.isalpha() or ch == "_":
            start = i
            i += 1
            while i < length and (text[i].isalnum() or text[i] == "_"):
                i += 1
            word = text[start:i].upper()
            if word == "CASE":
                stack.append({"kind": "CASE"})
            elif word == "IF":
                stack.append({"kind": "IF", "if_span": (start, i), "elseif_spans": [], "has_then": False})
            elif word == "THEN":
                if stack and stack[-1]["kind"] == "IF":
                    stack[-1]["has_then"] = True
            elif word == "ELSEIF":
                if stack and stack[-1]["kind"] == "IF":
                    stack[-1]["elseif_spans"].append((start, i))
            elif word == "END":
                if stack:
                    frame = stack.pop()
                    if frame["kind"] == "IF" and frame["has_then"]:
                        edits.append((frame["if_span"][0], frame["if_span"][1], "CASE WHEN"))
                        for es, ee in frame["elseif_spans"]:
                            edits.append((es, ee, "WHEN"))
            continue
        i += 1

    if not edits:
        return text
    edits.sort(key=lambda item: item[0], reverse=True)
    result = text
    for start, end, replacement in edits:
        result = result[:start] + replacement + result[end:]
    return result


def _translate_scalar_extrema(text: str) -> str:
    """Tableau's two-argument MIN/MAX compare values on one row, including NULLs."""
    for match in reversed(list(re.finditer(r"\b(MIN|MAX)\s*\(", text, re.I))):
        end = _find_matching_paren(text, match.end() - 1)
        if end == -1:
            continue
        args = _split_args_balanced(text[match.end() : end])
        if len(args) != 2:
            continue
        left, right = args
        function = "LEAST" if match.group(1).upper() == "MIN" else "GREATEST"
        # DuckDB's LEAST/GREATEST ignore NULL operands.
        comparison = f"CASE WHEN ({left}) IS NULL OR ({right}) IS NULL THEN NULL ELSE {function}({left}, {right}) END"
        text = text[: match.start()] + comparison + text[end + 1 :]
        if len(text) > _MAX_EXPANDED_FORMULA:
            raise ValueError("Tableau scalar comparison exceeds expanded formula limit")
    return text


_STRING_CAST_RE = re.compile(r"^CAST\s*\(.*\bAS\s+(?:VARCHAR|TEXT|STRING|CHAR)\s*\)$", re.IGNORECASE | re.DOTALL)
_STRING_FUNC_RE = re.compile(
    r"^(?:UPPER|LOWER|TRIM|LTRIM|RTRIM|LEFT|RIGHT|SUBSTRING|REPLACE|CHR|SPACE|SPLIT|REGEXP_REPLACE|REGEXP_EXTRACT|CONCAT)\s*\(",
    re.IGNORECASE,
)
_CONCAT_BOUNDARY_KEYWORDS: frozenset[str] = frozenset(
    {"CASE", "WHEN", "THEN", "ELSE", "END", "AND", "OR", "NOT", "IN", "IS", "LIKE", "ILIKE", "BETWEEN", "AS"}
)


def _has_top_level_pipes(expr: str) -> bool:
    depth = 0
    i = 0
    length = len(expr)
    while i < length:
        ch = expr[i]
        if ch in ("'", '"'):
            quote = ch
            i += 1
            while i < length:
                if expr[i] == quote:
                    if i + 1 < length and expr[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and ch == "|" and i + 1 < length and expr[i + 1] == "|":
            return True
        i += 1
    return False


def _is_string_producing_operand(operand: str) -> bool:
    stripped = operand.strip()
    if not stripped:
        return False
    if stripped.startswith("'") and stripped.endswith("'") and len(stripped) >= 2:
        return True
    if _has_top_level_pipes(stripped):
        return True
    if _STRING_CAST_RE.fullmatch(stripped):
        return True
    if _STRING_FUNC_RE.match(stripped):
        return True
    if stripped.startswith("(") and _find_matching_paren(stripped, 0) == len(stripped) - 1:
        return _is_string_producing_operand(stripped[1:-1])
    return False


def _convert_string_concat(text: str) -> str:
    """Convert Tableau's + string concatenation to SQL ||, including chained + expressions.

    Processes parenthesized sub-expressions recursively, then converts all ``+``
    operators within any maximal additive chain that contains at least one
    string-producing operand (string literal, VARCHAR cast, string function, or
    concatenated sub-expression).
    """
    # Step 1: recursively transform contents inside parentheses at top level.
    parts: list[str] = []
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if ch in ("'", '"'):
            start = i
            quote = ch
            i += 1
            while i < length:
                if text[i] == quote:
                    if i + 1 < length and text[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            parts.append(text[start:i])
            continue
        if ch == "(":
            close = _find_matching_paren(text, i)
            if close != -1:
                parts.append("(" + _convert_string_concat(text[i + 1 : close]) + ")")
                i = close + 1
                continue
        parts.append(ch)
        i += 1
    rewritten = "".join(parts)

    # Step 2: segment top-level expression at non-additive boundaries and convert
    # all '+' in any chain containing a string-producing operand.
    def rewrite_segment(segment: str) -> str:
        plus_positions: list[int] = []
        depth = 0
        j = 0
        seg_len = len(segment)
        while j < seg_len:
            c = segment[j]
            if c in ("'", '"'):
                quote = c
                j += 1
                while j < seg_len:
                    if segment[j] == quote:
                        if j + 1 < seg_len and segment[j + 1] == quote:
                            j += 2
                            continue
                        j += 1
                        break
                    j += 1
                continue
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            elif depth == 0 and c == "+":
                plus_positions.append(j)
            j += 1

        if not plus_positions:
            return segment

        operands: list[str] = []
        prev = 0
        for p in plus_positions:
            operands.append(segment[prev:p])
            prev = p + 1
        operands.append(segment[prev:])

        if not any(_is_string_producing_operand(op) for op in operands):
            return segment
        return "||".join(operands)

    out_segments: list[str] = []
    seg_start = 0
    depth = 0
    j = 0
    rw_len = len(rewritten)
    while j < rw_len:
        c = rewritten[j]
        if c in ("'", '"'):
            quote = c
            j += 1
            while j < rw_len:
                if rewritten[j] == quote:
                    if j + 1 < rw_len and rewritten[j + 1] == quote:
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            continue
        if c == "(":
            depth += 1
            j += 1
            continue
        if c == ")":
            depth -= 1
            j += 1
            continue
        if depth == 0:
            if c in (",", ";", "=", "<", ">", "!"):
                out_segments.append(rewrite_segment(rewritten[seg_start:j]))
                op_end = j + 1
                if c in ("<", ">", "!") and op_end < rw_len and rewritten[op_end] in ("=", ">"):
                    op_end += 1
                out_segments.append(rewritten[j:op_end])
                j = op_end
                seg_start = j
                continue
            if c.isalpha() or c == "_":
                w_start = j
                j += 1
                while j < rw_len and (rewritten[j].isalnum() or rewritten[j] == "_"):
                    j += 1
                if rewritten[w_start:j].upper() in _CONCAT_BOUNDARY_KEYWORDS:
                    out_segments.append(rewrite_segment(rewritten[seg_start:w_start]))
                    out_segments.append(rewritten[w_start:j])
                    seg_start = j
                continue
        j += 1

    out_segments.append(rewrite_segment(rewritten[seg_start:]))
    return "".join(out_segments)


def _translate_formula(formula: str | None, *, field_names: dict[str, str] | None = None) -> tuple[str | None, bool]:
    """Translate Tableau calc formula to SQL.

    Returns:
        (translated_sql, is_translatable) - if is_translatable is False,
        the raw formula is returned as-is and should be stored in metadata.
    """
    if formula is None:
        return (None, True)

    protected, protected_replacements = _protect_tableau_literals_and_strip_comments(formula, field_names=field_names)
    literal_values = {sentinel: raw_value for sentinel, _, raw_value in protected_replacements if raw_value is not None}

    # All syntax decisions share the same lexical boundary. Unsupported-looking
    # text inside a literal or comment is never visible to the checks below.
    if _has_lod_or_table_calc(protected):
        return (formula, False)

    result = _translate_scalar_extrema(protected.strip())

    # Replace [Field] references with quoted column names (string-literal-aware)
    result = _replace_field_refs(result)

    # Tableau '==' equality -> SQL '='
    result = _DOUBLE_EQUALS_RE.sub("=", result)

    # ZN(x) -> COALESCE(x, 0)
    result = _replace_func_balanced(result, _ZN_RE, "COALESCE({arg}, 0)")

    # IFNULL(x,y) -> COALESCE(x,y)
    result = _IFNULL_RE.sub("COALESCE(", result)

    # ISNULL(x) -> (x IS NULL)
    result = _replace_func_balanced(result, _ISNULL_RE, "({arg} IS NULL)")

    # IIF(c, t, f[, unknown]) -> CASE WHEN ... END (balanced-paren aware)
    result = _translate_iif(result)

    # IF c THEN t ELSEIF ... ELSE e END -> CASE WHEN ... END (O(N), nested-safe)
    result = _translate_if_then(result)

    # CONTAINS(s, sub) -> (STRPOS(s, sub) > 0) (balanced-paren aware)
    result = _translate_contains(result)

    # DATETRUNC('g', d) -> DATE_TRUNC('g', d)
    result = _DATETRUNC_RE.sub("DATE_TRUNC(", result)

    # COUNTD(x) -> COUNT(DISTINCT x)
    result = _replace_func_balanced(result, _COUNTD_RE, "COUNT(DISTINCT {arg})")

    # LEN(s) -> LENGTH(s)
    result = _LEN_RE.sub("LENGTH(", result)

    # INT/FLOAT/STR(x) -> CAST(x AS TYPE) with balanced parens
    for func_name, template in _TABLEAU_CAST_FUNCS.items():
        func_re = re.compile(rf"\b{func_name}\s*\(", re.IGNORECASE)
        result = _replace_func_balanced(result, func_re, template)

    # DATEADD('unit', n, date) -> date_add(date, INTERVAL (n) unit) (allowlisted units)
    result, dateadd_ok = _translate_dateadd(result, literal_values=literal_values)
    if not dateadd_ok:
        return (formula, False)

    # Simple function renames (MID->SUBSTRING, FIND->STRPOS, etc.)
    for pattern, replacement in _SIMPLE_RENAMES:
        result = pattern.sub(replacement, result)

    # Tableau uses + for string concatenation; SQL uses ||
    result = _convert_string_concat(result)

    for sentinel, replacement, _ in protected_replacements:
        result = result.replace(sentinel, replacement)
    return (result, True)


def _translate_contains(text: str) -> str:
    """Translate CONTAINS(s, sub) -> (STRPOS(s, sub) > 0) with balanced args."""
    result = text
    pos = 0
    while True:
        m = _CONTAINS_RE.search(result, pos)
        if m is None:
            return result
        start = m.start()
        open_paren = m.end() - 1
        close_paren = _find_matching_paren(result, open_paren)
        if close_paren == -1:
            pos = m.end()
            continue
        inner = result[open_paren + 1 : close_paren]
        args = _split_args_balanced(inner)
        if len(args) >= 2:
            s, sub = args[0], args[1]
            replacement = f"(STRPOS({s}, {sub}) > 0)"
            result = result[:start] + replacement + result[close_paren + 1 :]
            pos = start
        else:
            pos = m.end()


def _translate_dateadd(text: str, *, literal_values: dict[str, str] | None = None) -> tuple[str, bool]:
    """Translate DATEADD('unit', n, date) -> date_add(date, INTERVAL (n) unit) with allowlisted units."""
    result = text
    pos = 0
    while True:
        m = _DATEADD_RE.search(result, pos)
        if m is None:
            return (result, True)
        start = m.start()
        open_paren = m.end() - 1
        close_paren = _find_matching_paren(result, open_paren)
        if close_paren == -1:
            return (result, False)
        inner = result[open_paren + 1 : close_paren]
        args = _split_args_balanced(inner)
        if len(args) < 3:
            return (result, False)
        raw_unit_arg = args[0].strip()
        if literal_values is not None and raw_unit_arg in literal_values:
            unit = literal_values[raw_unit_arg].strip().lower()
        elif len(raw_unit_arg) >= 2 and raw_unit_arg[0] == raw_unit_arg[-1] and raw_unit_arg[0] in ("'", '"'):
            unit = raw_unit_arg[1:-1].strip().lower()
        else:
            return (result, False)
        if unit not in _ALLOWED_DATEADD_UNITS:
            return (result, False)
        amount = args[1].strip()
        date_expr = args[2].strip()
        replacement = f"date_add({date_expr}, INTERVAL ({amount}) {unit})"
        result = result[:start] + replacement + result[close_paren + 1 :]
        pos = start


def _strip_brackets(name: str) -> str:
    """Strip Tableau bracket notation: [public].[orders] -> public.orders"""
    return name.replace("[", "").replace("]", "")


def _normalize_column_name(name: str) -> str:
    """Normalize Tableau column name.

    [calc_revenue] -> calc_revenue
    [orders].[amount] -> amount (take last part for qualified names)
    [none:Column Name:nk] -> Column Name (extract from colon-qualified format)
    """
    stripped = _strip_brackets(name)
    # Handle Tableau colon-qualified format: aggregation:name:qualifier
    # e.g. "none:Burst Out Set list:nk"
    if ":" in stripped:
        parts = stripped.split(":")
        if len(parts) >= 2:
            # The column name is the middle part(s)
            return ":".join(parts[1:-1]) if len(parts) > 2 else parts[1]
    # For qualified names like orders.amount, take the last part
    if "." in stripped:
        return stripped.rsplit(".", 1)[-1]
    return stripped


# --- Relation type groupings ---
# Physical-layer set operations: members are stacked vertically.
# "union" is an explicit multi-table union; "batch-union" is a wildcard/pattern
# union over many same-shaped tables. Both expose the same nested-relation shape.
_SET_OPERATION_RELATIONS: set[str] = {"union", "batch-union"}

# Derived/wrapper relations that transform or wrap a single child relation
# (or raw SQL) rather than referencing a base table directly:
#   - pivot:           reshapes columns of its child relation (top-level pivots
#                      are emitted as synthesized UNPIVOT SQL; see
#                      _build_pivot_sql. Listed here so a pivot nested inside a
#                      join/union tree still resolves to its child's grain.)
#   - subquery:        wraps SQL as a derived subquery (like "text")
#   - stored-proc:     references a stored procedure as a relation
#   - project:         column projection over a child relation
#   - text-transform:  applies a text/parse transform over a child relation
_WRAPPER_RELATIONS: set[str] = {"pivot", "subquery", "stored-proc", "project", "text-transform"}


def _table_source(
    relation: ET.Element, connection: ET.Element, *, context: Literal["logical", "union", "join"] | None = None
) -> str | None:
    """Resolve warehouse catalogs without splitting bracketed names such as [jan.csv]."""
    table = relation.get("table")
    if not table:
        return None
    if "*" in table:
        raise ValueError("Tableau wildcard tables are unsupported")
    parts = _FIELD_REF_RE.findall(table) if table.startswith("[") else table.split(".")
    if not parts:
        raise ValueError("Invalid Tableau table reference")
    for named in connection.findall("named-connections/named-connection"):
        if named.get("name") == relation.get("connection"):
            warehouse = named.find("connection")
            if warehouse is not None:
                connection = warehouse
            break
    if len(parts) == 2 and connection.get("class") in ("bigquery", "snowflake"):
        catalog = connection.get("project") or connection.get("CATALOG") or connection.get("dbname")
        if catalog:
            parts.insert(0, catalog)
    from sqlglot.dialects import DuckDB

    reserved = DuckDB.generator_class.RESERVED_KEYWORDS
    sql = ".".join(
        part
        if context in (None, "union") and _SIMPLE_SQL_IDENTIFIER_RE.fullmatch(part) and part.lower() not in reserved
        else _quote_sql_identifier(part)
        for part in parts
    )
    if context == "join" and (name := relation.get("name")):
        sql += f" AS {_quote_sql_identifier(name)}"
    return sql


def _uses_parameter_sql(sql: str) -> bool:
    """Workbook placeholders in SQL comments or literals are ordinary text."""
    from sqlctx.sql.fragment import protected_sql_spans

    return any(
        not any(start <= match.start() < end for start, end, _ in protected_sql_spans(sql))
        for match in re.finditer(r"<\[Parameters\]\.\[[^\]]+\]>", sql, re.I)
    )


def _iter_child_relations(relation_elem: ET.Element) -> list[ET.Element]:
    """Return direct child <relation> elements, tolerating namespaced tags."""
    return [child for child in relation_elem if _is_relation_tag(child.tag)]


def _local_tag(tag: str) -> str:
    """Return the local part of a possibly namespace-prefixed XML tag."""
    local = tag
    for sep in ("}", ":"):
        if sep in local:
            local = local.rsplit(sep, 1)[-1]
    return local


def _extract_pivot_source_columns(relation_elem: ET.Element) -> list[str]:
    """Collect the wide source columns a <relation type="pivot"> unpivots.

    Tableau stores the source (wide) columns being unpivoted as ``<map source=.../>``
    children (either directly under the pivot relation or nested inside each
    ``<pivot-column>`` element). Returns the de-duplicated, normalized column
    names in document order. Returns an empty list when no source columns are
    declared (older / minimal datasources), in which case UNPIVOT SQL cannot be
    synthesized.
    """
    sources: list[str] = []
    seen: set[str] = set()
    for elem in relation_elem.iter():
        if _local_tag(elem.tag) != "map":
            continue
        source = elem.get("source")
        if not source:
            continue
        name = _normalize_column_name(source)
        if name and name not in seen:
            seen.add(name)
            sources.append(name)
    return sources


def _strip_derived_alias(expr: str) -> str:
    """Strip a trailing "AS <alias>" from a parenthesized derived-table expression.

    ``_parse_relation_tree`` returns subquery/custom-SQL/union sources wrapped as
    ``(<select>) AS <alias>``. When such an expression is stored on ``model.sql``,
    the SQL generator re-wraps it as ``(<model.sql>) AS t``, which would produce an
    invalid double-aliased derived table like ``((<select>) AS x) AS t``. Strip the
    outer alias so the generator supplies the single alias it expects.

    Only the outer ``(<body>) AS <alias>`` shape is unwrapped; any other expression
    is returned unchanged.
    """
    text = expr.strip()
    if not text.startswith("("):
        return expr
    # Find the parenthesis that closes the leading "(", skipping parentheses that
    # appear inside SQL string literals ('...') and quoted identifiers ("...").
    # Without this, a body like ``SELECT ')' AS amount`` would terminate the scan
    # early and leave the outer alias attached.
    depth = 0
    close_idx = -1
    quote: str | None = None
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if quote is not None:
            if ch == quote:
                # Two consecutive quote chars are an escaped quote, not a close.
                if i + 1 < length and text[i + 1] == quote:
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                close_idx = i
                break
        i += 1
    if close_idx == -1:
        return expr
    remainder = text[close_idx + 1 :].lstrip()
    if remainder[:3].upper() == "AS " or remainder.upper() == "AS":
        # "(<body>) AS <alias>" -> "(<body>)"; generator adds its own alias.
        return text[: close_idx + 1]
    return expr


# Namespace prefixes commonly used in Tableau XML files
_TABLEAU_NS_PREFIXES = [
    "user",
    "_.fcp.ObjectModelEncapsulateLegacy",
    "_.fcp.ObjectModelTableType",
    "_.fcp.SchemaViewerObjectModel",
]

# Regex to strip namespace-prefixed attributes (user:foo='bar' -> user_foo='bar')
# Applied only to attribute names inside XML start/empty tags (never element text or values).
_NS_ATTR_RE = re.compile(r"(?<=\s)(\w[\w.]*):([\w][\w-]*)(?=\s*=)")
_XML_ENCODING_DECL_RE = re.compile(
    r"""^(<\?xml\b[^>]*?\bencoding\s*=\s*)(["'])([^"']+)\2""",
    re.IGNORECASE,
)


def _decode_tableau_xml_bytes(content: bytes) -> str:
    """Decode XML bytes respecting UTF-16/UTF-8 BOMs and XML encoding declarations."""
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = content.decode("utf-16")
    elif content.startswith(b"\xef\xbb\xbf"):
        text = content.decode("utf-8-sig")
    else:
        head = content[:256].decode("ascii", errors="ignore")
        decl = _XML_ENCODING_DECL_RE.match(head.lstrip())
        encoding = decl.group(3) if decl else "utf-8"
        try:
            text = content.decode(encoding)
        except LookupError:
            text = content.decode("utf-8")
    # ET.fromstring(str) always re-encodes to UTF-8 internally; normalize encoding declaration
    # so a UTF-16 declaration does not conflict with UTF-8 re-encoding on retry.
    return _XML_ENCODING_DECL_RE.sub(r'\1"utf-8"', text, count=1)


def _normalize_unbound_xml_attrs(xml_text: str) -> str:
    """Replace unbound namespace prefixes on attribute names inside XML tags only."""
    out: list[str] = []
    i = 0
    length = len(xml_text)
    while i < length:
        lt = xml_text.find("<", i)
        if lt < 0:
            out.append(xml_text[i:])
            break
        out.append(xml_text[i:lt])
        if xml_text.startswith("<!--", lt):
            end = xml_text.find("-->", lt + 4)
            if end < 0:
                out.append(xml_text[lt:])
                break
            out.append(xml_text[lt : end + 3])
            i = end + 3
            continue
        if xml_text.startswith("<![CDATA[", lt):
            end = xml_text.find("]]>", lt + 9)
            if end < 0:
                out.append(xml_text[lt:])
                break
            out.append(xml_text[lt : end + 3])
            i = end + 3
            continue
        if xml_text.startswith(("<?", "</", "<!"), lt):
            end = xml_text.find(">", lt + 2)
            if end < 0:
                out.append(xml_text[lt:])
                break
            out.append(xml_text[lt : end + 1])
            i = end + 1
            continue

        # Inside a start or empty-element tag: walk attributes respecting quoted values.
        j = lt + 1
        tag_parts: list[str] = ["<"]
        seg_start = j
        while j < length:
            ch = xml_text[j]
            if ch in ("'", '"'):
                # Normalize any attribute names in the unquoted segment preceding this value.
                unquoted = xml_text[seg_start:j]
                unquoted = _NS_ATTR_RE.sub(
                    lambda m: m.group(0) if m.group(1) in ("xml", "xmlns") else f"{m.group(1)}_{m.group(2)}",
                    unquoted,
                )
                tag_parts.append(unquoted)
                q_end = xml_text.find(ch, j + 1)
                if q_end < 0:
                    tag_parts.append(xml_text[j:])
                    j = length
                    seg_start = length
                    break
                tag_parts.append(xml_text[j : q_end + 1])
                j = q_end + 1
                seg_start = j
                continue
            if ch == ">":
                unquoted = xml_text[seg_start : j + 1]
                unquoted = _NS_ATTR_RE.sub(
                    lambda m: m.group(0) if m.group(1) in ("xml", "xmlns") else f"{m.group(1)}_{m.group(2)}",
                    unquoted,
                )
                tag_parts.append(unquoted)
                j += 1
                seg_start = j
                break
            j += 1
        if seg_start < j:
            tag_parts.append(xml_text[seg_start:j])
        out.append("".join(tag_parts))
        i = j
    return "".join(out)


class _TableauTreeBuilder(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("Tableau XML must not contain DOCTYPE or ENTITY declarations")


def _parse_tableau_xml(content: bytes) -> ET.Element:
    """Parse Tableau XML, handling undeclared namespace prefixes and UTF-16 encodings.

    Tableau files use namespace-prefixed attributes (e.g. user:ui-builder)
    without always declaring them. This causes ET.parse to fail with
    "unbound prefix". Normalize those attributes inside XML start tags on retry.
    """
    try:
        return ET.fromstring(content, parser=ET.XMLParser(target=_TableauTreeBuilder()))
    except ET.ParseError:
        normalized = _normalize_unbound_xml_attrs(_decode_tableau_xml_bytes(content))
        return ET.fromstring(normalized, parser=ET.XMLParser(target=_TableauTreeBuilder()))


def _is_relation_tag(tag: str) -> bool:
    """Check if an XML tag name represents a relation element.

    Handles plain 'relation', namespace-URI format '{uri}relation',
    and Tableau's dotted format '_.fcp.ObjectModelEncapsulateLegacy.false...relation'.
    """
    if tag == "relation":
        return True
    if tag.endswith("}relation"):
        return True
    # Tableau uses ...relation suffix for legacy/modern variants
    if tag.endswith("relation") and ("." in tag or ":" in tag):
        return True
    return False


def _is_object_graph_tag(tag: str) -> bool:
    """Check if an XML tag name represents a Tableau object-graph element."""
    if tag == "object-graph":
        return True
    if tag.endswith("}object-graph"):
        return True
    return tag.endswith("object-graph") and ("." in tag or ":" in tag)


def _get_attr_local(elem: ET.Element, local_name: str) -> str | None:
    """Read an attribute by its local name, tolerating namespace prefixes.

    Tableau Semantics attributes (semantic-layer, is-legacy) may appear plain or
    with a namespace prefix that _parse_tableau_xml rewrites to an underscored
    form (e.g. "ns_is-legacy"). Match the plain name first, then any attribute
    whose local part (after '}', ':' or '_') equals ``local_name``.
    """
    value = elem.get(local_name)
    if value is not None:
        return value
    for key, val in elem.attrib.items():
        candidate = key
        for sep in ("}", ":"):
            if sep in candidate:
                candidate = candidate.rsplit(sep, 1)[-1]
        if candidate == local_name or candidate.endswith("_" + local_name):
            return val
    return None


def _find_relation_element(connection: ET.Element) -> ET.Element | None:
    """Find the <relation> element inside a connection, handling namespace prefixes.

    Tableau files may use namespace-prefixed relation tags like
    <_.fcp.ObjectModelEncapsulateLegacy.false...relation>. This function
    searches direct children first, preferring the '.false...' variant
    (legacy format), then falls back to any relation with a type attribute.
    """
    # Prefer logical-layer collections when both a physical fallback table and a
    # collection relation are present.
    for child in connection:
        if _is_relation_tag(child.tag) and child.get("type") == "collection":
            return child

    # Direct child first (most common case)
    rel = connection.find("relation")
    if rel is not None:
        return rel

    # Search direct children for namespaced relation elements
    # Prefer the .false... variant (legacy format, more complete)
    candidates = []
    for child in connection:
        if _is_relation_tag(child.tag) and child.get("type"):
            if ".false" in child.tag:
                return child  # Prefer legacy format
            candidates.append(child)

    if candidates:
        return candidates[0]

    return None


def _extract_join_columns(expr: ET.Element) -> list[tuple[str, str]]:
    """Extract all (left, right) column pairs from a join expression.

    Handles simple equality (op='='), compound conditions (op='AND'),
    and nested structures. Returns all predicates so multi-column joins
    are fully preserved.
    """
    op = expr.get("op", "")
    sub_exprs = expr.findall("expression")

    if op == "=" and len(sub_exprs) == 2 and not any(len(child) for child in sub_exprs):
        left = _strip_brackets(sub_exprs[0].get("op", ""))
        right = _strip_brackets(sub_exprs[1].get("op", ""))
        if left and right:
            return [(left, right)]
        return []

    if op.upper() == "AND" and sub_exprs:
        # Compound condition: collect ALL equality clauses
        pairs = []
        for child in sub_exprs:
            child_pairs = _extract_join_columns(child)
            if not child_pairs:
                raise ValueError("Unsupported Tableau compound join predicate")
            pairs.extend(child_pairs)
        return pairs

    return []


@dataclass
class _JoinInfo:
    """Internal representation of a parsed join."""

    right_table: str
    right_table_qualified: str
    join_type: str  # inner, left, right, full, cross
    column_pairs: list[tuple[str, str]]  # [(left_col, right_col), ...]
    nested: list["_JoinInfo"] = field(default_factory=list)


@dataclass
class _CollectionInfo:
    """Ordered table info for Tableau logical-layer collections."""

    tables: list[tuple[str, str]]

    @property
    def base_table_name(self) -> str | None:
        return self.tables[0][0] if self.tables else None

    @property
    def base_table_qualified(self) -> str | None:
        return self.tables[0][1] if self.tables else None


@dataclass
class _ObjectGraphJoin:
    """Join edge extracted from a Tableau object-graph."""

    first_table: str
    second_table: str
    column_pairs: list[tuple[str, str]]  # [(first_field, second_field), ...]


@dataclass
class _ObjectGraphInfo:
    """Structured object-graph output for logical-layer datasources."""

    relationships: list[Relationship]
    joins: list[_ObjectGraphJoin]
    objects: dict[str, str] = field(default_factory=dict)
    unique_keys: dict[str, list[list[str]]] = field(default_factory=dict)
    # Tableau Semantics-layer attributes read from the <object-graph> element:
    #   semantic_layer -> value of the "semantic-layer" attribute (e.g. "true")
    #   is_legacy      -> value of the "is-legacy" attribute (e.g. "false")
    # None when the attribute is absent (older / non-semantic datasources).
    semantic_layer: str | None = None
    is_legacy: str | None = None


def _quote_sql_identifier(identifier: str) -> str:
    """Quote a SQL identifier for generated Tableau-derived SQL."""
    return '"' + identifier.replace('"', '""') + '"'


def _quote_identifier_if_needed(identifier: str) -> str:
    """Quote a raw Tableau field name when it is not a simple SQL identifier."""
    if _SIMPLE_SQL_IDENTIFIER_RE.match(identifier):
        return identifier
    if "." in identifier:
        return _quote_column_reference(identifier)
    return _quote_sql_identifier(identifier)


def _quote_column_reference(column_name: str) -> str:
    """Quote a possibly-qualified column reference."""
    stripped = _strip_brackets(column_name)
    parts = stripped.split(".")
    return ".".join(_quote_identifier_if_needed(part) for part in parts if part)


def _normalize_parent_name(name: str | None) -> str | None:
    """Normalize a Tableau parent-name/table identifier to its logical table name."""
    if not name:
        return None
    stripped = _strip_brackets(name)
    return stripped.rsplit(".", 1)[-1]


def _unique_model_name(name: str, models: dict[str, Model]) -> str:
    candidate = name
    index = 1
    while candidate in models:
        index += 1
        candidate = f"{name}_{index}"
    if candidate != name:
        record_import_note(
            "tableau.duplicate_datasource", f"Renamed {name!r} to {candidate!r}", severity="approximated"
        )
    return candidate


def _logical_field_names(fields: dict[str, tuple[str, str]]) -> dict[str, str]:
    """Resolve local names and table-qualified physical names to projected columns."""
    names = {local: local for local in fields}
    # Several local fields may legitimately refer to the same physical column.
    for local, (owner, column) in fields.items():
        names.setdefault(f"{owner}.{column}", local)
    for local, (owner, _) in fields.items():
        names[f"{owner}.{local}"] = local
    return names


def _lower_logical_aggregates(model: Model) -> None:
    """Give the fanout planner a separate aggregate input for each term in e.g. SUM(x)/SUM(y)."""
    import sqlglot
    from sqlglot import exp

    occupied = {item.name for item in [*model.dimensions, *model.metrics]}
    inputs = {
        (item.agg, item.sql): item.name
        for item in model.metrics
        if item.agg and _SIMPLE_SQL_IDENTIFIER_RE.fullmatch(item.name)
    }
    for metric in list(model.metrics):
        if metric.agg or metric.type or not metric.sql:
            continue
        expression = sqlglot.parse_one(metric.sql, read="duckdb")
        aggregates = list(expression.find_all(exp.AggFunc))
        if not aggregates:
            continue
        for aggregate in aggregates:
            index = len(inputs)
            while (name := f"__tableau_agg_{index}") in occupied:
                index += 1
            operand = Metric(name=name, sql=aggregate.sql(dialect="duckdb"), public=False)
            if operand.agg is None or aggregate.find_ancestor(exp.AggFunc):
                raise ValueError(f"Unsupported Tableau logical aggregation in {metric.name}")
            key = operand.agg, operand.sql
            if key not in inputs:
                inputs[key] = name
                occupied.add(name)
                model.metrics.append(operand)
            aggregate.replace(exp.column(inputs[key]))
        metric.type = "derived"
        metric.sql = expression.sql(dialect="duckdb")


class TableauAdapter(BaseAdapter):
    """Adapter for importing Tableau .tds/.twb/.tdsx/.twbx datasource definitions.

    Transforms Tableau definitions into sqlctx format:
    - Data sources -> Models (one per logical table for collections)
    - Columns with role=dimension -> Dimensions
    - Columns with role=measure -> Metrics
    - Drill paths -> Dimension hierarchies
    - Joins -> Relationships
    - Groups -> Segments
    """

    def parse(self, source: str | Path) -> SemanticGraph:
        """Parse Tableau files into semantic graph.

        Args:
            source: Path to .tds/.twb/.tdsx/.twbx file or directory

        Returns:
            Semantic graph with imported models
        """
        graph = SemanticGraph()
        source_path = Path(source)

        if source_path.is_dir():
            paths = [p for p in sorted(source_path.rglob("*")) if not p.is_symlink() and safe_is_within(p, source_path)]
        else:
            paths = [source_path]
        for path in paths:
            if not path.is_file() and path != source_path:
                continue
            if path.suffix.lower() in (".tdsx", ".twbx"):
                self._unzip_and_parse(path, graph)
            elif path == source_path or path.suffix.lower() in (".tds", ".twb"):
                self._parse_xml(path.read_bytes(), graph)
        return graph

    def _parse_xml(self, content: bytes, graph: SemanticGraph) -> None:
        root = _parse_tableau_xml(content)
        if root.tag == "datasource":
            self._parse_datasource(root, graph)
        elif root.tag == "workbook":
            sources = root.findall("datasources/datasource")
            parameters = [
                ds
                for ds in sources
                if any(ds.get(attr, "").casefold() == "parameters" for attr in ("name", "formatted-name"))
            ]
            parameter_names = {ds.get("name") for ds in parameters}
            for worksheet in root.findall("worksheets/worksheet"):
                names = {ds.get("name", "") for ds in worksheet.findall(".//datasources/datasource")}
                if len({name for name in names - parameter_names if name and name.casefold() != "parameters"}) > 1:
                    record_import_note(
                        "tableau.blend", "Worksheet blending is not modeled", source=worksheet.get("name")
                    )
            for ds_elem in sources:
                if ds_elem not in parameters:
                    self._parse_datasource(ds_elem, graph)

    def _parse_datasource(self, ds_elem: ET.Element, graph: SemanticGraph) -> None:
        original = ds_elem.get("formatted-name") or ds_elem.get("name") or ds_elem.get("caption")
        if not original:
            return
        # Dots delimit model.field in query references. Tableau's generated
        # federated names often contain dots and may repeat across a workbook.
        name = original
        if "." in name:
            name = (ds_elem.get("caption") or original).replace(".", "_")
        name = _unique_model_name(name, graph.models)
        if any(_local_tag(child.tag).split("...")[-1] == "filter" for child in ds_elem.iter()):
            raise ValueError(f"{name}: Tableau datasource filters cannot be enforced")
        if any(
            _local_tag(child.tag).split("...")[-1] == "one-time-sql"
            or (_get_attr_local(child, "one-time-sql") or "").strip()
            for child in ds_elem.iter()
        ):
            raise ValueError(f"{name}: Tableau initial SQL cannot be applied")

        # Extract table reference and join info
        table = None
        sql = None
        metadata_lookup = self._build_metadata_lookup(ds_elem)
        fields = self._build_collection_field_sources(metadata_lookup)
        joins: list[_JoinInfo] = []
        physical_join_rels: list[Relationship] = []
        collection_info: _CollectionInfo | None = None
        single_owner = None
        connection = ds_elem.find("connection")
        if connection is not None:
            if len(ds_elem.findall("connection")) > 1 or len(connection.findall("relation")) > 1:
                raise ValueError(f"{name}: multiple independent Tableau relations require separate sources")
            relation = _find_relation_element(connection)
            if relation is not None:
                rel_type = relation.get("type")
                if rel_type == "table":
                    table = _table_source(relation, connection)
                    single_owner = relation.get("name") or _normalize_parent_name(relation.get("table"))
                elif rel_type == "text":
                    # Custom SQL
                    sql = relation.text or relation.get("table")
                    single_owner = relation.get("name")
                elif rel_type == "collection":
                    collection_info = self._parse_collection(relation, connection)
                    table = collection_info.base_table_qualified
                    if len(collection_info.tables) == 1:
                        single_owner = collection_info.base_table_name
                elif rel_type in _SET_OPERATION_RELATIONS:
                    # A single member is also derived SQL, never a table name.
                    sql = self._build_union_sql(relation, connection)
                elif rel_type == "pivot":
                    # Pivot reshapes wide source columns into "Pivot Field Names"/
                    # "Pivot Field Values" outputs. Synthesize UNPIVOT derived SQL
                    # so the model queries those output columns rather than the raw
                    # child table where they do not exist.
                    pivot_sql = self._build_pivot_sql(relation, connection)
                    if pivot_sql:
                        sql = pivot_sql
                    else:
                        # Source columns not declared: fall back to the wrapped
                        # child table (best effort for minimal datasources).
                        base_table, _ = self._parse_relation_tree(relation, connection)
                        table = base_table
                elif rel_type == "join" or rel_type in _WRAPPER_RELATIONS:
                    # subquery / stored-proc / project / text-transform:
                    # derived relations that wrap a child relation or raw SQL.
                    base_table, joins = self._parse_relation_tree(relation, connection)
                    if joins:
                        sql = self._build_join_sql(base_table, joins, fields)
                        physical_join_rels = self._extract_relationships(joins)
                    elif base_table is not None and base_table.startswith("("):
                        # Returned a subquery/derived expression -> use as SQL.
                        # Strip any outer "AS <alias>" so the generator's own
                        # "(<sql>) AS t" wrapping does not double-alias it.
                        sql = _strip_derived_alias(base_table)
                    else:
                        table = base_table

        # Bind each local field to its logical table before reading relationships.
        logical = collection_info is not None and len(collection_info.tables) > 1
        if joins or logical:
            # Both joined and logical sources project local field names. Resolve
            # expressions against that projection, including orphan dimensions.
            for raw, info in metadata_lookup.items():
                if (local := _normalize_column_name(raw)) in fields:
                    info["source_column_name"] = local
        columns = [col for col in ds_elem if col.tag == "column" or col.tag.endswith(".true...column")]
        field_names = _logical_field_names(fields)
        if not logical and not joins:
            physical = {
                _normalize_column_name(local): info["source_column_name"]
                for local, info in metadata_lookup.items()
                if info.get("source_column_name")
            }
            field_names = {ref: physical[local] for ref, local in field_names.items()}
            field_names.update(physical)
            if single_owner:
                for col in columns:
                    if col.find("calculation") is None:
                        local = _normalize_column_name(col.get("name", ""))
                        field_names.setdefault(f"{single_owner}.{local}", physical.get(local, local))
        if sql and _uses_parameter_sql(sql):
            record_import_note(
                "tableau.parameter_sql",
                "Custom SQL requires workbook parameters",
                severity="unsupported",
                location=name,
            )
            sql = None

        # Parse object-graph for relationships (Tableau 2020.2+ data model)
        # The object-graph is a sibling of <connection>, not inside it
        object_graph = self._parse_object_graph(ds_elem, fields, field_names if logical else {})

        # Parse columns
        dimensions: list[Dimension] = []
        metrics: list[Metric] = []
        seen_column_names: set[str] = set()

        count_tables: dict[str, str] = {}
        calculation_owners: dict[str, str | None] = {}
        # Resolve only qualifiers known to denote this datasource or its sole relation.
        # A blended source can define the same calculation with a different formula.
        calculations = _expanded_calculations(
            columns, local_owners={owner for owner in (ds_elem.get("name"), single_owner) if owner}
        )
        for col_elem in columns:
            raw_name = col_elem.get("name", "")
            if raw_name.startswith("[__tableau_internal_object_id__].["):
                object_id = raw_name.removeprefix("[__tableau_internal_object_id__].[").removesuffix("]")
                owner = object_graph.objects.get(object_id) or col_elem.get("caption")
                if not owner:
                    raise ValueError(f"{name}: unresolved Tableau table count")
                count_name = _get_attr_local(col_elem, "ossie-name") or re.sub(r"\W+", "_", owner) + "_Count"
                if count_name in count_tables:
                    raise ValueError(f"{name}: duplicate Tableau count metric {count_name}")
                count_tables[count_name] = owner
                metrics.append(
                    Metric(
                        name=count_name,
                        agg="count",
                        label=f"{owner} (Count)",
                        public=col_elem.get("hidden", "").lower() != "true",
                    )
                )
                continue
            result = self._parse_column(
                col_elem, metadata_lookup, field_names, fields if logical else None, calculation_owners, calculations
            )
            if result is None:
                continue
            seen_column_names.add(result.name)
            if isinstance(result, Dimension):
                dimensions.append(result)
            elif isinstance(result, Metric):
                metrics.append(result)

        # Import orphan columns from metadata-records (physical columns with no
        # explicit <column> element, i.e. never customized by the user in Tableau)
        self._import_orphan_metadata_columns(metadata_lookup, seen_column_names, dimensions, metrics)
        if count_tables.keys() & seen_column_names:
            raise ValueError(f"{name}: Tableau count metric conflicts with a field")

        # Apply drill-path hierarchies
        self._apply_drill_paths(ds_elem, dimensions)

        # Keep groups on the logical table that owns their source field.
        groups = self._parse_groups_as_segments(ds_elem)

        # Surface Tableau Semantics-layer attributes (semantic-layer / is-legacy)
        # from the object-graph as model metadata so downstream consumers can
        # distinguish modern semantic models from legacy object models.
        model_metadata: dict | None = None
        if object_graph.semantic_layer is not None or object_graph.is_legacy is not None:
            model_metadata = {}
            if object_graph.semantic_layer is not None:
                model_metadata["tableau_semantic_layer"] = object_graph.semantic_layer
            if object_graph.is_legacy is not None:
                model_metadata["tableau_is_legacy"] = object_graph.is_legacy

        if name != original:
            model_metadata = {**(model_metadata or {}), "tableau_source_name": original}
        if collection_info and logical:
            models = self._add_logical_models(graph, name, collection_info, object_graph, fields, model_metadata)
            self._assign_logical_fields(models, fields, dimensions, metrics, count_tables, calculation_owners)
            for level, segment in groups:
                owner = fields.get(level)
                target = models[owner[0]] if owner else graph.models[name]
                target.segments.append(segment)
            return
        if physical_join_rels:
            # Physical joins are already baked into model.sql; record them in metadata
            # instead of emitting dangling Relationship entries referencing non-existent models.
            model_metadata = {
                **(model_metadata or {}),
                "tableau_physical_joins": [
                    {
                        "name": rel.name,
                        "type": rel.type,
                        "foreign_key": rel.foreign_key,
                        "primary_key": rel.primary_key,
                    }
                    for rel in physical_join_rels
                ],
            }
        primary_key = self._infer_primary_key(
            dimensions,
            [metric for metric in metrics if metric.name not in count_tables],
            metadata_lookup,
            collection_info,
        )
        if not table and not sql:
            primary_key = None
            record_import_note("tableau.no_tables", f"{name} has no usable source", severity="unsupported")
        model = Model(
            name=name,
            table=table,
            sql=sql,
            primary_key=primary_key,
            dimensions=dimensions,
            metrics=metrics,
            relationships=[],
            segments=[segment for _, segment in groups],
            metadata=model_metadata,
        )

        graph.add_model(model)

    def _add_logical_models(
        self,
        graph: SemanticGraph,
        name: str,
        collection: _CollectionInfo,
        objects: _ObjectGraphInfo,
        fields: dict[str, tuple[str, str]],
        model_metadata: dict | None,
    ) -> dict[str, Model]:
        """Aggregate at the logical table's grain, before unrelated tables can fan out its rows."""
        models: dict[str, Model] = {}
        for table, source in collection.tables:
            if table in models:
                raise ValueError(f"{name}: duplicate logical table {table}")
            model_name = (
                name if not models else _unique_model_name(re.sub(r"\W+", "_", f"{name}_{table}"), graph.models)
            )
            projection = [
                f"{_quote_sql_identifier(column)} AS {_quote_sql_identifier(local)}"
                for local, (owner, column) in fields.items()
                if owner == table
            ]
            if not projection:
                raise ValueError(f"{name}: no column bindings for logical table {table}")
            # A per-scan row identity lets the planner deduplicate join fanout
            # without assuming a foreign key uniquely identifies a source row.
            # All inter-table joins use actual Tableau key columns.
            keys = objects.unique_keys.get(table, [])
            if not keys:
                if "__tableau_pk" in fields:
                    raise ValueError(f"{name}: reserved logical table column __tableau_pk")
                projection.insert(0, 'ROW_NUMBER() OVER () AS "__tableau_pk"')
            model = Model(
                name=model_name,
                sql=f"SELECT {', '.join(projection)} FROM {source}",
                primary_key=keys[0] if keys else "__tableau_pk",
                unique_keys=keys[1:] or None,
                metadata={**(model_metadata or {}), "tableau_logical_table": table},
            )
            graph.add_model(model)
            models[table] = model

        for join, rel in zip(objects.joins, objects.relationships, strict=True):
            if join.first_table not in models or join.second_table not in models:
                raise ValueError(f"{name}: unknown logical relationship endpoint")
            for left, right in join.column_pairs:
                if (
                    fields.get(left, (None,))[0] != join.first_table
                    or fields.get(right, (None,))[0] != join.second_table
                ):
                    raise ValueError(f"{name}: unresolved Tableau relationship columns {left}, {right}")
            rel.name = models[join.second_table].name
            models[join.first_table].relationships.append(rel)
        return models

    def _assign_logical_fields(
        self,
        models: dict[str, Model],
        fields: dict[str, tuple[str, str]],
        dimensions: list[Dimension],
        metrics: list[Metric],
        count_tables: dict[str, str],
        calculation_owners: dict[str, str | None],
    ) -> None:
        root = next(iter(models.values()))
        for item in [*dimensions, *metrics]:
            owner = count_tables.get(item.name)
            if item.name in calculation_owners:
                owner = calculation_owners[item.name]
            elif item.name in fields:
                owner = fields[item.name][0]
            elif owner is None:
                raise ValueError(f"{root.name}: unresolved Tableau logical field {item.name}")
            if owner is not None and owner not in models:
                raise ValueError(f"{root.name}: unknown logical table {owner} for {item.name}")
            target = models[owner] if owner else root
            if isinstance(item, Dimension):
                target.dimensions.append(item)
            else:
                target.metrics.append(item)
                # Preserve datasource-qualified metric references for simple
                # identifiers. Other measures remain on their logical table.
                if target is not root and _SIMPLE_SQL_IDENTIFIER_RE.fullmatch(item.name):
                    root.metrics.append(
                        Metric(
                            name=item.name,
                            type="derived",
                            sql="NULL" if item.sql == "NULL" else f"{target.name}.{item.name}",
                            label=item.label,
                            public=item.public,
                            metadata=item.metadata,
                        )
                    )
        for model in models.values():
            _lower_logical_aggregates(model)

    def _parse_column(
        self,
        col_elem: ET.Element,
        metadata_lookup: dict[str, dict],
        field_names: dict[str, str],
        logical_fields: dict[str, tuple[str, str]] | None,
        calculation_owners: dict[str, str | None],
        calculations: dict[str, str | None],
    ) -> Dimension | Metric | None:
        """Parse a single <column> element into a Dimension or Metric."""
        raw_name = col_elem.get("name")
        if not raw_name:
            return None

        col_name = _normalize_column_name(raw_name)
        role = col_elem.get("role")
        datatype = col_elem.get("datatype")
        caption = col_elem.get("caption")
        hidden = col_elem.get("hidden", "").lower() == "true"
        aggregation = col_elem.get("aggregation")

        # Check for calculated field
        calc_elem = col_elem.find("calculation")
        formula = calculations.get(col_name) if calc_elem is not None else None

        # Try metadata lookup for additional type info
        meta_info = metadata_lookup.get(raw_name, {})
        if not datatype:
            datatype = meta_info.get("local_type")
        if not aggregation:
            aggregation = meta_info.get("aggregation")

        # Translate formula if present
        sql_expr = None
        if not formula and meta_info.get("source_column_name"):
            sql_expr = _quote_identifier_if_needed(meta_info["source_column_name"])
        is_translatable = True
        metadata = None
        if calc_elem is not None and not formula:
            record_import_note(
                "tableau.calculation",
                "Unsupported calculation class, missing formula or unresolved calculation dependency",
                severity="unsupported",
                location=col_name,
            )
            metadata = {"tableau_calculation": ET.tostring(calc_elem, encoding="unicode")}
            if logical_fields is not None:
                source = _normalize_column_name(calc_elem.get("column", "") or calc_elem.get("formula", ""))
                calculation_owners[col_name] = logical_fields.get(source, (None,))[0]
            is_translatable = False
        if formula:
            spans: list[tuple[str, int, int]] = []
            protected, _ = _protect_tableau_literals_and_strip_comments(formula, field_refs=spans)
            refs = {ref for ref, _, _ in spans}
            if logical_fields is not None:
                owners = {logical_fields[field_names[ref]][0] for ref in refs if ref in field_names}
                if len(owners) > 1 or any(ref not in field_names for ref in refs):
                    record_import_note(
                        "tableau.logical_calculation",
                        "Calculation spans tables or unresolved fields",
                        severity="unsupported",
                        location=col_name,
                    )
                    is_translatable = False
                calculation_owners[col_name] = next(iter(owners)) if len(owners) == 1 else None
            elif any("." in ref and ref not in field_names for ref in refs):
                # Never turn a workbook parameter or a blended field into a
                # same-named physical column in the current datasource.
                is_translatable = False
            if re.search(
                r"\b(?:USERNAME|FULLNAME|ISMEMBEROF|ISUSERNAME|ISFULLNAME|USERATTRIBUTE|USERATTRIBUTEINCLUDES)\s*\(",
                protected,
                re.I,
            ):
                record_import_note(
                    "tableau.identity",
                    "Tableau identity functions cannot be evaluated",
                    severity="unsupported",
                    location=col_name,
                )
                is_translatable = False
            elif is_translatable:
                sql_expr, is_translatable = _translate_formula(formula, field_names=field_names)
            if not is_translatable:
                record_import_note(
                    "tableau.formula",
                    "Formula preserved as a hidden placeholder",
                    severity="unsupported",
                    location=col_name,
                )
                metadata = {"tableau_formula": calc_elem.get("formula")}

        # Untranslatable formulas (LOD, table calcs) produce non-queryable fields
        # with NULL sql to prevent raw Tableau syntax in generated SQL
        if not is_translatable:
            hidden = True
            sql_expr = "NULL"

        if role == "measure":
            # A row-level calculated measure is aggregated *after* evaluating
            # its expression. Without an agg the planner treats field references
            # as metrics and [price] * [quantity] becomes SUM(price) * SUM(quantity).
            aggregate_formula = (
                is_translatable
                and formula
                and any(
                    m.group(1).lower() in _AGGREGATION_MAP
                    for m in _FUNC_CALL_RE.finditer(_translate_scalar_extrema(protected))
                )
            )
            if aggregate_formula:
                aggregation = None
            elif is_translatable and not aggregation and (not formula or formula.strip() != "1"):
                aggregation = "sum" if datatype in ("real", "integer") else "count"
                record_import_note(
                    "tableau.default_aggregation", f"Inferred {aggregation} for {col_name}", severity="approximated"
                )
            return self._build_metric(
                col_name, aggregation, sql_expr, caption, hidden, is_translatable, formula, metadata
            )
        else:
            # Default to dimension
            return self._build_dimension(col_name, datatype, sql_expr, caption, hidden, metadata)

    def _build_dimension(
        self,
        name: str,
        datatype: str | None,
        sql: str | None,
        caption: str | None,
        hidden: bool,
        metadata: dict | None,
    ) -> Dimension:
        """Build a Dimension from parsed column attributes."""
        dim_type = _DATATYPE_MAP.get(datatype or "", "categorical")
        granularity = _DATATYPE_GRANULARITY.get(datatype or "")

        if sql is None:
            sql = _quote_identifier_if_needed(name)

        return Dimension(
            name=name,
            type=dim_type,
            sql=sql,
            granularity=granularity,
            label=caption,
            public=not hidden,
            metadata=metadata,
        )

    def _build_metric(
        self,
        name: str,
        aggregation: str | None,
        sql: str | None,
        caption: str | None,
        hidden: bool,
        is_translatable: bool,
        formula: str | None,
        metadata: dict | None,
    ) -> Metric:
        """Build a Metric from parsed column attributes."""
        agg_lower = (aggregation or "").lower()
        mapped_agg = _AGGREGATION_MAP.get(agg_lower)

        # Tableau's "Number of Records" pattern: formula='1' with no aggregation
        # This is equivalent to COUNT(*)
        if formula and formula.strip() == "1" and not mapped_agg and agg_lower not in _PASSTHROUGH_AGGS:
            return Metric(name=name, agg="count", sql=None, label=caption, public=not hidden)

        # For metrics without a formula, sql defaults to the column name.
        if sql is None and not formula:
            sql = _quote_identifier_if_needed(name)

        if agg_lower in _PASSTHROUGH_AGGS or not is_translatable:
            # Passthrough or untranslatable: make derived metric
            # Use NULL placeholder for untranslatable formulas to prevent
            # raw Tableau syntax from being emitted in SQL queries
            safe_sql = "NULL" if not is_translatable else (sql or name)
            return Metric(
                name=name,
                type="derived",
                sql=safe_sql,
                label=caption,
                public=not hidden,
                metadata=metadata,
            )

        return Metric(
            name=name,
            agg=mapped_agg,
            sql=sql,
            label=caption,
            public=not hidden,
            metadata=metadata,
        )

    def _build_metadata_lookup(self, ds_elem: ET.Element) -> dict[str, dict]:
        """Build lookup from <metadata-records> for type/agg fallback.

        In real Tableau files, <metadata-records> is typically a child of
        <connection>, not a direct child of <datasource>. Use recursive search.
        """
        lookup: dict[str, dict] = {}
        # Some published TDS files only have the local-to-physical <cols>
        # bindings. Metadata records, when present, add type and aggregation.
        for mapping in ds_elem.findall("connection/cols/map"):
            local = mapping.get("key")
            parts = _FIELD_REF_RE.findall(mapping.get("value", ""))
            if local and len(parts) == 2:
                lookup[local] = {"source_table_name": parts[0], "source_column_name": parts[1]}
        metadata_records = ds_elem.find(".//metadata-records")
        if metadata_records is None:
            return lookup

        for record in metadata_records.findall("metadata-record"):
            if record.get("class") != "column":
                continue
            local_name_elem = record.find("local-name")
            if local_name_elem is None or local_name_elem.text is None:
                continue
            local_name = local_name_elem.text

            info: dict[str, str] = lookup.get(local_name, {})
            local_type_elem = record.find("local-type")
            if local_type_elem is not None and local_type_elem.text:
                info["local_type"] = local_type_elem.text

            agg_elem = record.find("aggregation")
            if agg_elem is not None and agg_elem.text:
                info["aggregation"] = agg_elem.text

            remote_alias_elem = record.find("remote-alias")
            if remote_alias_elem is not None and remote_alias_elem.text:
                info["remote_alias"] = remote_alias_elem.text

            parent_name_elem = record.find("parent-name")
            if parent_name_elem is not None and parent_name_elem.text:
                info["parent_name"] = parent_name_elem.text
                normalized_parent = _normalize_parent_name(parent_name_elem.text)
                if normalized_parent:
                    info["source_table_name"] = normalized_parent

            source_column = (
                info.get("source_column_name")
                or record.findtext("remote-name")
                or info.get("remote_alias")
                or _normalize_column_name(local_name)
            )
            if source_column:
                info["source_column_name"] = source_column

            lookup[local_name] = info

        return lookup

    def _import_orphan_metadata_columns(
        self,
        metadata_lookup: dict[str, dict],
        seen_column_names: set[str],
        dimensions: list[Dimension],
        metrics: list[Metric],
    ) -> None:
        """Import physical columns that only exist in metadata-records.

        Tableau auto-discovers all columns from the database schema and stores
        them in <metadata-records>. Only columns the user customizes get explicit
        <column> elements. This method imports the uncustomized "orphan" columns
        so the semantic layer sees all available fields.
        """
        measure_aggs = {"sum", "avg", "min", "max", "median"}

        for local_name, info in metadata_lookup.items():
            col_name = _normalize_column_name(local_name)
            if col_name in seen_column_names:
                continue

            local_type = info.get("local_type")
            aggregation = info.get("aggregation", "")
            agg_lower = aggregation.lower() if aggregation else ""

            sql = _quote_identifier_if_needed(info.get("source_column_name") or col_name)

            # Role inference based on type and aggregation
            is_measure = agg_lower in measure_aggs and local_type in ("real", "integer")

            if is_measure:
                mapped_agg = _AGGREGATION_MAP.get(agg_lower)
                metrics.append(Metric(name=col_name, agg=mapped_agg, sql=sql))
            else:
                dim_type = _DATATYPE_MAP.get(local_type or "", "categorical")
                granularity = _DATATYPE_GRANULARITY.get(local_type or "")
                dimensions.append(Dimension(name=col_name, type=dim_type, sql=sql, granularity=granularity))

            seen_column_names.add(col_name)

    def _apply_drill_paths(self, ds_elem: ET.Element, dimensions: list[Dimension]) -> None:
        """Set parent attributes on dimensions based on <drill-paths>."""
        drill_paths = ds_elem.find("drill-paths")
        if drill_paths is None:
            return

        # Build name -> dimension lookup
        dim_by_name: dict[str, Dimension] = {d.name: d for d in dimensions}

        for drill_path in drill_paths.findall("drill-path"):
            fields = drill_path.findall("field")
            field_names = [_normalize_column_name(f.text or "") for f in fields if f.text]

            # Set parent chain: field[i+1].parent = field[i]
            for i in range(1, len(field_names)):
                child_name = field_names[i]
                parent_name = field_names[i - 1]
                if child_name in dim_by_name:
                    dim_by_name[child_name].parent = parent_name

    def _unzip_and_parse(self, zip_path: Path, graph: SemanticGraph) -> None:
        """Read all matching metadata members, bounded across the package."""
        with zipfile.ZipFile(zip_path, "r") as zf:
            members = zf.infolist()
            if len(members) > _MAX_PACKAGE_MEMBERS:
                raise ValueError("Tableau package exceeds member count limit")
            # A workbook can include copies of its embedded datasources.
            # Prefer workbook definitions there, and datasource definitions in TDSX.
            suffixes = (".twb", ".tds") if zip_path.suffix.lower() == ".twbx" else (".tds", ".twb")
            for suffix in suffixes:
                matches = [m for m in members if not m.is_dir() and Path(m.filename).suffix.lower() == suffix]
                if matches:
                    break
            remaining = _MAX_PACKAGE_XML_BYTES
            for member in sorted(matches, key=lambda item: item.filename):
                ratio_limit = max(1, member.compress_size) * _MAX_PACKAGE_XML_RATIO
                if member.file_size > remaining:
                    raise ValueError("Tableau package XML exceeds expanded size limit")
                if member.file_size > ratio_limit:
                    raise ValueError("Tableau package XML exceeds compression ratio limit")
                read_limit = min(remaining, ratio_limit)
                with zf.open(member) as source:
                    content = source.read(read_limit + 1)
                if len(content) > remaining:
                    raise ValueError("Tableau package XML exceeds expanded size limit")
                if len(content) > ratio_limit:
                    raise ValueError("Tableau package XML exceeds compression ratio limit")
                remaining -= len(content)
                self._parse_xml(content, graph)

    def _parse_collection(self, relation_elem: ET.Element, connection: ET.Element) -> _CollectionInfo:
        """Parse a <relation type="collection"> element (Tableau 2020.2+ data model)."""
        tables: list[tuple[str, str]] = []

        # Find all table relations inside the collection
        children = _iter_child_relations(relation_elem)
        for child in children:
            tbl_name = child.get("name")
            tbl_qualified = _table_source(child, connection, context="logical" if len(children) > 1 else None)
            if child.get("type") != "table" or not tbl_name or not tbl_qualified:
                raise ValueError("Unsupported Tableau logical table source")
            tables.append((tbl_name, tbl_qualified))

        return _CollectionInfo(tables=tables)

    def _parse_object_graph(
        self, ds_elem: ET.Element, fields: dict[str, tuple[str, str]], field_names: dict[str, str]
    ) -> _ObjectGraphInfo:
        """Parse object-graph elements for relationships (Tableau 2020.2+ data model).

        The object-graph defines relationships between tables in a collection.
        It contains <objects> (table definitions) and <relationships> (join conditions).
        """
        # Find object-graph element (may have namespace prefix in tag name)
        og_elem = None
        for child in ds_elem:
            if _is_object_graph_tag(child.tag):
                og_elem = child
                break

        if og_elem is None:
            return _ObjectGraphInfo(relationships=[], joins=[])

        # Read Tableau Semantics-layer attributes from the <object-graph> element.
        # Newer "Tableau Semantics" datasources tag the object-graph with
        # semantic-layer / is-legacy attributes describing the modeling layer.
        semantic_layer = _get_attr_local(og_elem, "semantic-layer")
        is_legacy = _get_attr_local(og_elem, "is-legacy")

        # Build object-id -> table-name map from <objects>
        obj_map: dict[str, str] = {}
        objects_elem = og_elem.find("objects")
        if objects_elem is not None:
            for obj in objects_elem.findall("object"):
                obj_id = obj.get("id", "")
                obj_caption = obj.get("caption", "")
                if obj_id:
                    relation = obj.find("properties/relation")
                    source = relation.get("name") if relation is not None else None
                    obj_map[obj_id] = source or obj_caption or obj_id

        # Parse <relationships>
        relationships: list[Relationship] = []
        joins: list[_ObjectGraphJoin] = []
        rels_elem = og_elem.find("relationships")
        if rels_elem is None:
            return _ObjectGraphInfo(
                relationships=[],
                joins=[],
                objects=obj_map,
                semantic_layer=semantic_layer,
                is_legacy=is_legacy,
            )

        unique_keys: dict[str, list[list[str]]] = {}
        for rel in rels_elem.findall("relationship"):
            # Extract join columns from expression
            expr = rel.find("expression")
            pairs: list[tuple[str, str]] = []
            if expr is not None:
                pairs = _extract_join_columns(expr)

            # Extract endpoint table names
            first_ep = rel.find("first-end-point")
            second_ep = rel.find("second-end-point")
            first_table = obj_map.get(first_ep.get("object-id", ""), "") if first_ep is not None else ""
            second_table = obj_map.get(second_ep.get("object-id", ""), "") if second_ep is not None else ""

            if first_table and second_table and pairs:
                field_pairs = [
                    (
                        field_names.get(lc, lc),
                        field_names.get(rc, rc),
                    )
                    for lc, rc in pairs
                ]
                field_pairs = [
                    (right, left)
                    if fields.get(left, (None,))[0] == second_table and fields.get(right, (None,))[0] == first_table
                    else (left, right)
                    for left, right in field_pairs
                ]
                joins.append(
                    _ObjectGraphJoin(
                        first_table=first_table,
                        second_table=second_table,
                        column_pairs=field_pairs,
                    )
                )
                left = [a for a, _ in field_pairs]
                right = [b for _, b in field_pairs]
                left_unique = _get_attr_local(first_ep, "unique-key")
                right_unique = _get_attr_local(second_ep, "unique-key")
                for endpoint, columns, unique in (
                    (first_table, left, left_unique),
                    (second_table, right, right_unique),
                ):
                    if unique == "true" and columns not in unique_keys.setdefault(endpoint, []):
                        unique_keys[endpoint].append(columns)
                if left_unique == "true":
                    # sqlctx stores the foreign key on the target for both types.
                    kind = "one_to_one" if right_unique == "true" else "one_to_many"
                    left, right = right, left
                elif right_unique == "true":
                    kind = "many_to_one"
                else:
                    kind = "many_to_many"
                    if left_unique is None or right_unique is None:
                        record_import_note(
                            "tableau.relationship_cardinality",
                            f"No unique endpoint for {first_table} and {second_table}; guard fanout on both sides",
                            severity="approximated",
                        )
                relationships.append(
                    Relationship(
                        name=second_table,
                        type=kind,
                        foreign_key=left[0] if len(left) == 1 else left,
                        primary_key=right[0] if len(right) == 1 else right,
                    )
                )
            else:
                raise ValueError("Unresolved Tableau logical relationship")

        return _ObjectGraphInfo(
            relationships=relationships,
            joins=joins,
            objects=obj_map,
            unique_keys=unique_keys,
            semantic_layer=semantic_layer,
            is_legacy=is_legacy,
        )

    def _build_collection_field_sources(self, metadata_lookup: dict[str, dict]) -> dict[str, tuple[str, str]]:
        """Map semantic field names to logical table + physical column sources."""
        sources: dict[str, tuple[str, str]] = {}
        for local_name, info in metadata_lookup.items():
            field_name = _normalize_column_name(local_name)
            table_name = info.get("source_table_name")
            column_name = info.get("source_column_name")
            if not field_name or not table_name or not column_name:
                continue
            sources.setdefault(field_name, (table_name, column_name))
        return sources

    def _infer_primary_key(
        self,
        dimensions: list[Dimension],
        metrics: list[Metric],
        metadata_lookup: dict[str, dict],
        collection_info: _CollectionInfo | None,
    ) -> str | None:
        """Infer a primary key from actual imported fields instead of hard-coding id."""
        fields: list[tuple[str, str | None]] = []
        field_sources = self._build_collection_field_sources(metadata_lookup)
        for dimension in dimensions:
            fields.append((dimension.name, field_sources.get(dimension.name, (None, None))[0]))
        for metric in metrics:
            fields.append((metric.name, field_sources.get(metric.name, (None, None))[0]))

        def rank(field_name: str) -> tuple[int, int]:
            lowered = field_name.lower()
            if lowered == "id":
                return (0, 0)
            if lowered in {"row id", "rowid"}:
                return (1, 0)
            if lowered.endswith("_id") or lowered.endswith(" id"):
                return (2, 0)
            if lowered.endswith("_key") or lowered.endswith(" key") or lowered.endswith("key"):
                return (3, 0)
            return (99, 0)

        preferred_table = collection_info.base_table_name if collection_info else None
        preferred_fields = [
            field_name
            for field_name, table_name in fields
            if preferred_table is not None and table_name == preferred_table
        ]
        scored_preferred = [field_name for field_name in preferred_fields if rank(field_name)[0] < 99]
        if scored_preferred:
            return min(scored_preferred, key=rank)

        scored_fields = [field_name for field_name, _ in fields if rank(field_name)[0] < 99]
        if scored_fields:
            return min(scored_fields, key=rank)

        if preferred_fields:
            return preferred_fields[0]
        if fields:
            return fields[0][0]
        return None

    # --- Phase 2: Multi-table joins ---

    def _parse_relation_tree(
        self, relation_elem: ET.Element, connection: ET.Element, *, context: Literal["union", "join"] | None = None
    ) -> tuple[str | None, list[_JoinInfo]]:
        """Recursively parse <relation> tree into base table + join list."""
        rel_type = relation_elem.get("type")

        if rel_type == "table":
            table_name = _table_source(relation_elem, connection, context=context)
            return (table_name, [])

        if rel_type in ("text", "subquery"):
            # Custom SQL / subquery: wrap as a derived subquery with quoted alias.
            name = relation_elem.get("name", "")
            sql_body = (relation_elem.text or "").strip()
            if not sql_body:
                raise ValueError("Missing Tableau custom SQL")
            alias = f" AS {_quote_sql_identifier(name)}" if name else ""
            return (f"({sql_body}){alias}", [])

        if rel_type == "stored-proc":
            # Stored procedure: cannot be joined/unioned. Reference its actual
            # name when available, otherwise fall back to the relation name.
            sp_name = relation_elem.get("stored-proc") or relation_elem.get("name")
            actual = relation_elem.find("actual-name")
            if actual is not None and actual.text:
                sp_name = actual.text
            return (_strip_brackets(sp_name) if sp_name else None, [])

        if rel_type in _SET_OPERATION_RELATIONS:
            # union / batch-union nested in a relation tree: build a subquery.
            union_sql = self._build_union_sql(relation_elem, connection)
            if union_sql:
                name = relation_elem.get("name", "")
                alias = f" AS {_quote_sql_identifier(name)}" if name else ""
                return (f"({union_sql}){alias}", [])
            return (None, [])

        if rel_type in _WRAPPER_RELATIONS:
            # pivot / project / text-transform wrap a single child relation.
            # The transform reshapes columns but keeps a single table grain, so
            # resolve to the wrapped child's base table/SQL.
            children = _iter_child_relations(relation_elem)
            if children:
                return self._parse_relation_tree(children[0], connection, context=context)
            # No nested relation: fall back to a referenced table if present.
            return (_table_source(relation_elem, connection, context=context), [])

        if rel_type != "join":
            return (None, [])

        join_type = relation_elem.get("join", "inner").lower()
        if join_type not in {"inner", "left", "right", "full", "cross"}:
            raise ValueError(f"Unsupported Tableau join type {join_type}")

        # Extract join columns from clause
        column_pairs: list[tuple[str, str]] = []
        clause = relation_elem.find("clause")
        if clause is not None:
            expr = clause.find("expression")
            if expr is not None:
                column_pairs = _extract_join_columns(expr)
        if (not column_pairs and join_type != "cross") or (clause is not None and join_type == "cross"):
            raise ValueError("Unsupported Tableau join predicate")

        # Parse child relations
        child_relations = _iter_child_relations(relation_elem)
        if len(child_relations) != 2:
            raise ValueError("Expected two Tableau join sources")

        # First child is left side, second is right side
        left_table, left_joins = self._parse_relation_tree(child_relations[0], connection, context="join")
        right_table, right_joins = self._parse_relation_tree(child_relations[1], connection, context="join")
        if not left_table or not right_table:
            raise ValueError("Unsupported Tableau join source")

        # The right side is being joined
        right_table_name = child_relations[1].get("name") or right_table.rsplit(".", 1)[-1].strip('"')
        left_joins.append(
            _JoinInfo(
                right_table=right_table_name,
                right_table_qualified=right_table,
                join_type=join_type,
                column_pairs=column_pairs,
                nested=right_joins,
            )
        )

        return (left_table, left_joins)

    def _build_join_sql(self, base_table: str, joins: list[_JoinInfo], fields: dict[str, tuple[str, str]]) -> str:
        """Bind each mapped column before a joined derived table can rename duplicates."""
        projection = [
            f"{_quote_sql_identifier(owner)}.{_quote_sql_identifier(column)} AS {_quote_sql_identifier(local)}"
            for local, (owner, column) in fields.items()
        ]
        # Partial metadata can omit physical columns still used by calculations.
        projection.append("*")
        return f"SELECT {', '.join(projection)} FROM {self._join_source_sql(base_table, joins)}"

    def _join_source_sql(self, base_table: str, joins: list[_JoinInfo]) -> str:
        parts = [base_table]
        for join in joins:
            right = join.right_table_qualified
            if join.nested:
                right = f"({self._join_source_sql(right, join.nested)})"
            parts.append(f"{join.join_type.upper()} JOIN {right}")
            if join.join_type == "cross":
                continue
            on_clauses = [
                f"{_quote_column_reference(lc)} = {_quote_column_reference(rc)}" for lc, rc in join.column_pairs
            ]
            parts.append(f"ON {' AND '.join(on_clauses)}")

        return "\n".join(parts)

    def _build_union_sql(self, relation_elem: ET.Element, connection: ET.Element) -> str | None:
        """Align declared columns by name and honor explicit UNION DISTINCT."""
        sources: list[tuple[str, list[str]]] = []
        for member in _iter_child_relations(relation_elem):
            source, joins = self._parse_relation_tree(member, connection, context="union")
            if not source or joins:
                raise ValueError("Unsupported Tableau union member")
            columns = [c.get("name") for c in member.findall("columns/column") if c.get("name")]
            if len(set(columns)) != len(columns):
                raise ValueError("Duplicate Tableau union column name")
            sources.append((source, columns))

        if not sources:
            return None
        all_columns = list(dict.fromkeys(name for _, columns in sources for name in columns))
        if all_columns and any(not columns for _, columns in sources):
            raise ValueError("Cannot align Tableau union with partially specified columns")
        selects = []
        for source, columns in sources:
            projection = [
                _quote_sql_identifier(name) if name in columns else f"NULL AS {_quote_sql_identifier(name)}"
                for name in all_columns
            ]
            selects.append(f"SELECT {', '.join(projection) or '*'} FROM {source}")
        operator = "UNION" if relation_elem.get("all", "true").lower() == "false" else "UNION ALL"
        return f"\n{operator}\n".join(selects)

    def _build_pivot_sql(self, relation_elem: ET.Element, connection: ET.Element) -> str | None:
        """Synthesize UNPIVOT SQL for a <relation type="pivot"> element.

        A Tableau pivot reshapes a set of wide source columns into two output
        columns: a name column (default "Pivot Field Names") and a value column
        (default "Pivot Field Values"). Resolving such a relation to its raw
        child table is wrong: the imported fields are the pivot outputs, which do
        not exist on the wide source table. We emit a DuckDB UNPIVOT derived
        query so the generated SQL selects the pivot output columns from a source
        that actually produces them.

        Returns ``None`` when the wrapped child table or the wide source columns
        cannot be determined, so the caller can fall back to its prior behavior.
        """
        children = _iter_child_relations(relation_elem)
        if not children:
            return None
        child_table, child_joins = self._parse_relation_tree(children[0], connection)
        # UNPIVOT needs a single concrete FROM source, not a joined/derived tree.
        if not child_table or child_joins or child_table.startswith("("):
            return None

        source_columns = _extract_pivot_source_columns(relation_elem)
        if not source_columns:
            return None

        # Default to Tableau's standard pivot output column names; override from
        # <pivot-column> declarations when present so a renamed pivot still maps.
        name_col = "Pivot Field Names"
        value_col = "Pivot Field Values"
        pivot_outputs = [
            _normalize_column_name(elem.get("name", ""))
            for elem in relation_elem
            if _local_tag(elem.tag) == "pivot-column" and elem.get("name")
        ]
        for output in pivot_outputs:
            lowered = output.lower()
            if "name" in lowered:
                name_col = output
            elif "value" in lowered:
                value_col = output

        on_cols = ", ".join(_quote_sql_identifier(col) for col in source_columns)
        return (
            f"SELECT * FROM (UNPIVOT {child_table} "
            f"ON {on_cols} "
            f"INTO NAME {_quote_sql_identifier(name_col)} VALUE {_quote_sql_identifier(value_col)})"
        )

    def _extract_relationships(self, joins: list[_JoinInfo]) -> list[Relationship]:
        """Extract Relationship objects from parsed joins."""
        relationships: list[Relationship] = []
        for join in joins:
            if join.nested:
                relationships.extend(self._extract_relationships(join.nested))
            if not join.column_pairs:
                continue

            left: list[str] = []
            right: list[str] = []
            for a, b in join.column_pairs:
                a_table = a.rsplit(".", 1)[0] if "." in a else None
                b_table = b.rsplit(".", 1)[0] if "." in b else None
                if a_table == join.right_table and b_table != join.right_table:
                    a, b = b, a
                left.append(a.rsplit(".", 1)[-1])
                right.append(b.rsplit(".", 1)[-1])

            rel_type = "many_to_one"
            if join.join_type == "full":
                rel_type = "many_to_many"

            relationships.append(
                Relationship(
                    name=join.right_table,
                    type=rel_type,
                    foreign_key=left[0] if len(left) == 1 else left,
                    primary_key=right[0] if len(right) == 1 else right,
                )
            )

        return relationships

    def _parse_groups_as_segments(self, ds_elem: ET.Element) -> list[tuple[str, Segment]]:
        """Convert groups to segments paired with their source field."""
        segments: list[tuple[str, Segment]] = []

        for group_elem in ds_elem.findall("group"):
            group_name = group_elem.get("name")
            if not group_name:
                continue

            # Collect member values from groupfilter elements
            members: list[str] = []
            level_col: str | None = None

            for gf in group_elem.iter("groupfilter"):
                if gf.get("function") == "member":
                    member = gf.get("member")
                    if member:
                        members.append(member)
                    if not level_col:
                        level = gf.get("level")
                        if level:
                            level_col = _normalize_column_name(level)

            if members and level_col:
                escaped = [m.replace("'", "''") for m in members]
                quoted_members = ", ".join(f"'{m}'" for m in escaped)
                sql = f"{_quote_identifier_if_needed(level_col)} IN ({quoted_members})"
                segments.append((level_col, Segment(name=group_name, sql=sql)))

        return segments
