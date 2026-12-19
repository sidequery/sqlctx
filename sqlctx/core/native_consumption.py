"""Bind Explore expressions using the same AST as the Rust catalog."""

import json
import re

from sqlctx import rust_bridge
from sqlctx.semantic_handoff import graph_to_semantic_json


def selected_models(graph, metrics, dimensions, segments, parameters):
    request = {
        "metrics": metrics,
        "dimensions": dimensions,
        "segments": segments or [],
        "parameter_values": parameters or {},
    }
    result = rust_bridge._call_semantic_entrypoint(
        rust_bridge.get_rust_module(),
        "catalog_models",
        graph_to_semantic_json(graph),
        json.dumps(request, allow_nan=False),
    )
    return sorted(result)


def bind_fields(expressions, base_model, graph_metrics=(), graph_models=(), *, order=False):
    if not expressions:
        return [], set()
    return rust_bridge._call_semantic_entrypoint(
        rust_bridge.get_rust_module(),
        "bind_catalog_fields",
        list(expressions),
        base_model,
        set(graph_metrics),
        set(graph_models),
        order,
        not bool(re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", base_model)),
    )
