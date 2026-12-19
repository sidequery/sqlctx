"""Run direct graph contracts on the engine selected by the shared pytest lane."""

import os

from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.rust_bridge import compile_semantic_input
from sqlctx.sql.generator import SQLGenerator
from sqlctx.sql.query_rewriter import QueryRewriter


def compile_graph(graph: SemanticGraph, *, dialect="duckdb", base_model=None, **query) -> str:
    """Use the graph handoff directly, without a layer or optional fallback."""
    if os.environ["SQLCTX_ENGINE"] == "rust":
        if "parameters" in query:
            query["parameter_values"] = query.pop("parameters")
        return compile_semantic_input(graph, {**query, "dialect": dialect, "consumption_base_model": base_model})
    return SQLGenerator(graph, dialect=dialect, base_model=base_model).generate(**query)


def query_rewriter(graph: SemanticGraph, *, dialect="duckdb") -> QueryRewriter:
    return QueryRewriter(
        graph,
        dialect=dialect,
        use_rust_rewriter=os.environ["SQLCTX_ENGINE"] == "rust",
        rust_no_fallback=True,
    )
