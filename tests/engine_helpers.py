"""Run direct graph contracts on the engine selected by the shared pytest lane."""

from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.runtime import default_engine
from sqlctx.rust_bridge import compile_semantic_input, get_rust_module
from sqlctx.semantic_handoff import RustBackendUnavailableError
from sqlctx.sql.generator import SQLGenerator
from sqlctx.sql.query_rewriter import QueryRewriter


def _use_rust() -> bool:
    """Auto uses native graph contracts when installed. Compilation itself stays strict."""
    engine = default_engine()
    if engine != "auto":
        return engine == "rust"
    try:
        get_rust_module()
    except RustBackendUnavailableError:
        return False
    return True


def compile_graph(graph: SemanticGraph, *, dialect="duckdb", base_model=None, timezone=None, **query) -> str:
    """Use the graph handoff directly, without a layer or optional fallback."""
    if _use_rust():
        if "parameters" in query:
            query["parameter_values"] = query.pop("parameters")
        if timezone is not None:
            query["timezone"] = timezone
        return compile_semantic_input(graph, {**query, "dialect": dialect, "consumption_base_model": base_model})
    return SQLGenerator(graph, dialect=dialect, base_model=base_model, timezone=timezone).generate(**query)


def query_rewriter(graph: SemanticGraph, *, dialect="duckdb") -> QueryRewriter:
    return QueryRewriter(
        graph,
        dialect=dialect,
        use_rust_rewriter=_use_rust(),
        rust_no_fallback=True,
    )
