"""Ossie entry points shared with the native engine, without a Python SQL parser."""

import json

from sqlctx.rust_bridge import _call_semantic_entrypoint


class OssieWideQueryError(ValueError):
    """A normative Layer 3 error, with a machine-readable stable code."""

    def __init__(self, code: str, message: str, **details):
        self.code = code
        self.details = details
        super().__init__(f"{code}: {message}")


def bind_view(catalog, sql, graph=None):
    """Resolve non-CTE sources against a snapshot before persisting a recipe."""
    from sqlctx.semantic_handoff import graph_to_semantic_json

    native = catalog.native
    dialect = catalog.dialect
    payload = graph_to_semantic_json(graph, input_dialect=dialect) if graph is not None else None
    view_names = (
        {tuple(item["parts"]): item["name"] for item in graph.metadata["ossie_view_bindings"]}
        if graph is not None
        else {}
    )
    query = json.loads(_call_semantic_entrypoint(native, "ossie_bind_view", sql, dialect, [], payload))
    bindings = []
    for parts, semantic in query["sources"]:
        key = tuple(parts)
        if key in view_names:
            identity = catalog.identity(view_names[key])
        elif semantic:
            continue
        else:
            identity = catalog.resolve(key)
            if identity not in catalog.relations:
                continue
        bindings.append((parts, identity))
    if bindings:
        query = json.loads(_call_semantic_entrypoint(native, "ossie_bind_view", sql, dialect, bindings, payload))
    return query["sql"], query["relevant"]
