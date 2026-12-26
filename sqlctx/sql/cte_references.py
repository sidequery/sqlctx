"""Keep the names of user CTEs apart from semantic models and their sources."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.tokens import TokenType

from sqlctx.sql.parsing import parse_fragment

_CTE_REFERENCE = "sqlctx_cte_reference"


def _tables_with_visible_ctes(
    root: exp.Expression, visible: Collection[str] = ()
) -> Iterator[tuple[exp.Table, frozenset[str]]]:
    """Yield each table with the lowercase CTE names its scope can read.

    A CTE is visible to later siblings and to the query that declares it. Only
    ``WITH RECURSIVE`` lets it read itself.
    """
    pending: list[tuple[exp.Expression, frozenset[str]]] = [(root, frozenset(visible))]
    while pending:
        node, names = pending.pop()
        if isinstance(node, exp.Table):
            yield node, names
        with_clause = node.args.get("with_")
        if with_clause is not None:
            for cte in with_clause.expressions:
                name = cte.alias.lower()
                pending.append((cte.this, names | {name} if with_clause.args.get("recursive") else names))
                names = names | {name}
        pending.extend((child, names) for child in node.iter_expressions() if child is not with_clause)


def _is_unqualified(table: exp.Table) -> bool:
    return not table.args.get("db") and not table.args.get("catalog")


def mark_cte_references(root: exp.Expression, visible: Collection[str] = ()) -> exp.Expression:
    """Mark each table that reads a CTE instead of a catalog relation.

    The marks are node metadata, so they survive the copies and in-place
    replacements made while rewriting.
    """
    for table, names in _tables_with_visible_ctes(root, visible):
        if _is_unqualified(table) and table.name.lower() in names:
            table.meta[_CTE_REFERENCE] = True
    return root


def is_cte_reference(table: exp.Expression) -> bool:
    return bool(table.meta.get(_CTE_REFERENCE))


def catalog_table_names(root: exp.Expression) -> set[str]:
    """Return the unqualified tables a query reads from the catalog, in lowercase."""
    return {
        table.name.lower()
        for table, names in _tables_with_visible_ctes(root)
        if _is_unqualified(table) and table.name.lower() not in names
    }


def rename_captured_ctes(
    root: exp.Expression, is_model: Callable[[exp.Table], bool], source_names: Callable[[], set[str]]
) -> dict[str, str]:
    """Rename CTEs that would capture the source tables of an expanded model.

    ``root`` must already be marked. Column qualifiers keep working because each
    renamed reference retains its original name as an alias.
    """
    in_scope: set[str] = set()
    for table, names in _tables_with_visible_ctes(root):
        if names and not is_cte_reference(table) and is_model(table):
            in_scope |= names
    captured = in_scope & source_names() if in_scope else set()
    if not captured:
        return {}

    reserved = {identifier.name.lower() for identifier in root.find_all(exp.Identifier)}
    renames = {}
    for name in sorted(captured):
        replacement = f"__sqlctx_input_{name}"
        while replacement in reserved:
            replacement += "_"
        reserved.add(replacement)
        renames[name] = replacement
    for cte in root.find_all(exp.CTE):
        if replacement := renames.get(cte.alias.lower()):
            cte.args["alias"].set("this", exp.to_identifier(replacement, quoted=True))
    rename_references(root, renames)
    return renames


def rename_references(root: exp.Expression, renames: dict[str, str]) -> None:
    for table in root.find_all(exp.Table):
        replacement = renames.get(table.name.lower())
        if replacement is None or not is_cte_reference(table):
            continue
        if not table.alias:
            table.set("alias", exp.TableAlias(this=table.this.copy()))
        table.set("this", exp.to_identifier(replacement, quoted=True))


def _rename_outer_cte_references(root: exp.Expression, renames: dict[str, str]) -> None:
    """Rename unqualified table references to outer CTEs without hijacking inner shadowing CTEs."""
    initial = {k.lower(): v for k, v in renames.items()}
    pending: list[tuple[exp.Expression, dict[str, str]]] = [(root, initial)]
    while pending:
        node, active = pending.pop()
        if not active:
            continue
        if isinstance(node, exp.Table) and _is_unqualified(node):
            replacement = active.get(node.name.lower())
            if replacement is not None:
                if not node.alias:
                    node.set("alias", exp.TableAlias(this=node.this.copy()))
                node.set("this", exp.to_identifier(replacement, quoted=True))
        with_clause = node.args.get("with_")
        if with_clause is not None:
            is_recursive = bool(with_clause.args.get("recursive"))
            for cte in with_clause.expressions:
                cte_name = cte.alias.lower()
                if is_recursive:
                    active = {k: v for k, v in active.items() if k != cte_name}
                    pending.append((cte.this, active))
                else:
                    pending.append((cte.this, active))
                    active = {k: v for k, v in active.items() if k != cte_name}
        pending.extend((child, active) for child in node.iter_expressions() if child is not with_clause)


def rename_ctes_in_fragment(sql: str, renames: dict[str, str], dialect: str) -> str:
    """Apply CTE renames to the subqueries of a clause held as text."""
    if not renames:
        return sql

    def rename(query_sql: str) -> str:
        try:
            query = parse_fragment(query_sql, dialect)
        except SqlglotError:
            return query_sql
        _rename_outer_cte_references(query, renames)
        return query.sql(dialect=dialect)

    return rewrite_subqueries(sql, rename, dialect)


def rewrite_subqueries(sql: str, rewrite: Callable[[str], str], dialect: str) -> str:
    """Rewrite each outermost parenthesized query inside a clause held as text."""
    tokens = sqlglot.tokenize(sql, read=dialect)
    pieces: list[str] = []
    cursor = index = 0
    while index + 1 < len(tokens):
        opens_query = tokens[index].token_type == TokenType.L_PAREN and tokens[index + 1].token_type in {
            TokenType.SELECT,
            TokenType.WITH,
        }
        if not opens_query:
            index += 1
            continue
        depth, close = 1, index
        while depth:
            close += 1
            if close >= len(tokens):
                break
            depth += {TokenType.L_PAREN: 1, TokenType.R_PAREN: -1}.get(tokens[close].token_type, 0)
        if depth != 0:
            index += 1
            continue
        start, end = tokens[index].end + 1, tokens[close].start
        pieces += [sql[cursor:start], rewrite(sql[start:end])]
        cursor, index = end, close + 1
    return "".join([*pieces, sql[cursor:]])
