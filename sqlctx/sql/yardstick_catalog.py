"""DuckDB catalog dependencies of replayed Yardstick joins."""

from __future__ import annotations

import re
from collections import defaultdict

from sqlctx.sql.native_rewrite import MEASURE_TABLE_FUNCTIONS, YardstickBindingError


def _tokens(sql: str, wrapped_queries: list[str] | None = None) -> list[str]:
    # DuckDB reports UTF-8 byte offsets and omits comments. Extract only
    # identifiers and punctuation, never names embedded in literal values.
    import duckdb

    data = sql.encode()
    result: list[str] = []
    for start, kind in duckdb.tokenize(sql):
        if kind.name in {"identifier", "keyword"}:
            match = _IDENTIFIER.match(data, start)
            token = match[0].decode() if match else ""
            result.append(token.removeprefix('"').removesuffix('"').replace('""', '"').lower())
        else:
            # A wrapper's first literal is SQL. Other string literals are
            # opaque, even if their contents look like a replayed join.
            if (
                wrapped_queries is not None
                and kind.name == "string_const"
                and len(result) >= 2
                and result[-2] in MEASURE_TABLE_FUNCTIONS
                and result[-1] == "("
            ):
                if literal := _QUERY_LITERAL.match(data, start):
                    quoted, _, raw = literal.groups()
                    wrapped_queries.append((quoted.replace(b"''", b"'") if quoted is not None else raw).decode())
            result.append(chr(data[start]) if kind.name == "operator" else "")
    return result


_IDENTIFIER = re.compile(rb'"(?:[^"]|"")*"|[a-zA-Z0-9_$\x80-\xff]+')
_QUERY_LITERAL = re.compile(rb"'((?:[^']|'')*)'|(\$\w*\$)(.*?)\2", re.DOTALL)


def _references(tokens: list[str], *, replay_only: bool = False) -> tuple[set[str], set[str], bool]:
    functions = set()
    relations = set()
    # Track [in_from_list, is_query_scope, replayed] per parenthesis depth so FROM
    # inside EXTRACT/TRIM/SUBSTRING or IS DISTINCT FROM never starts a FROM list,
    # and nested subqueries inside outer SELECT/HAVING/QUALIFY/ORDER BY still track
    # their own replayed FROM/JOIN clauses.
    scopes: list[list[bool]] = [[False, True, True]]
    joined = False
    for index, name in enumerate(tokens):
        if not name:
            continue
        prev = tokens[index - 1] if index else ""
        is_from_clause = name == "from" and prev != "distinct" and (len(scopes) == 1 or scopes[-1][1] or prev == "(")
        # Outer sorting and result projections are never part of a membership
        # probe. Inside a joined subquery those clauses can select its rows.
        if replay_only:
            if is_from_clause:
                scopes[-1][2] = True
            elif len(scopes) == 1 and name in {"group", "having", "qualify", "order", "limit", "union", "select"}:
                scopes[-1][2] = False
        if name == "(":
            scopes.append([False, False, scopes[-1][2]])
        elif name == ")" and len(scopes) > 1:
            scopes.pop()
        elif name == "select":
            scopes[-1][0] = False
            scopes[-1][1] = True
        elif is_from_clause:
            scopes[-1][0] = True
            scopes[-1][1] = True
        elif name in {"where", "group", "having", "qualify", "order", "limit", "union"}:
            scopes[-1][0] = False
        elif name == "join" or (name == "," and scopes[-1][0]):
            if scopes[-1][2]:
                joined = True
        if not scopes[-1][2]:
            continue
        if index + 1 < len(tokens) and tokens[index + 1] == "(":
            functions.add(name)
        if is_from_clause or name == "join" or (name == "," and scopes[-1][0]):
            first = index + 1
            while first < len(tokens) and tokens[first] in {"(", "lateral"}:
                first += 1
            while first + 2 < len(tokens) and tokens[first + 1] == ".":
                first += 2
            if first < len(tokens) and tokens[first] != "select":
                relations.add(tokens[first])
    return functions, relations, joined


def validate_join_replay(adapter, graph, query: str) -> None:
    """Reject volatile calls hidden behind DuckDB views and macro overloads.

    A join can be evaluated again to recover the contributing facts. Consult
    the active transaction's catalog without binding or executing the join.
    The compiler also checks known volatile built-ins without a live catalog.
    """
    wrapped_queries: list[str] = []
    tokens = _tokens(query, wrapped_queries)
    for inner in wrapped_queries:
        validate_join_replay(adapter, graph, inner)
    if "from" not in tokens:
        return
    if "join" not in tokens and "," not in tokens:
        return
    models = {name.lower(): model for name, model in graph.models.items() if "yardstick" in (model.metadata or {})}
    functions, relations, joined = _references(tokens, replay_only=True)
    matched_models = relations.intersection(models)
    if not joined or not matched_models:
        return
    token_set = set(tokens)
    has_measure_ref = (
        "aggregate" in token_set
        or "visible" in token_set
        or any(metric.name.lower() in token_set for name in matched_models for metric in models[name].metrics)
    )
    if not has_measure_ref:
        return

    # Follow dependencies by name, including qualified and quoted references.
    # Consider every matching overload since a macro can shadow a built-in.
    views = defaultdict(list)
    macros = defaultdict(list)
    volatile = set()
    for name, sql in adapter.execute("select lower(view_name), sql from duckdb_views() where not internal").fetchall():
        views[name].append(sql)
    for name, sql, side_effects in adapter.execute(
        "select lower(function_name), macro_definition, has_side_effects from duckdb_functions() "
        "where has_side_effects or (not internal and macro_definition is not null)"
    ).fetchall():
        if side_effects:
            volatile.add(name)
        else:
            macros[name].append(sql)
    for name, model in models.items():
        views[name].append(model.sql or f"select * from {model.table}")

    if functions & volatile:
        raise YardstickBindingError("Cannot replay volatile or unproven join predicate")
    seen = set()
    while functions or relations:
        definitions = [sql for name in functions for sql in macros.get(name, ())]
        definitions.extend(sql for name in relations for sql in views.get(name, ()))
        functions, relations = set(), set()
        for sql in definitions:
            if not sql or sql in seen:
                continue
            seen.add(sql)
            calls, sources, _ = _references(_tokens(sql))
            if calls & volatile:
                raise YardstickBindingError("Cannot replay volatile or unproven join predicate")
            functions.update(calls)
            relations.update(sources)
