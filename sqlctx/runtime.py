"""Shared runtime defaults without importing the native extension."""

import os
from contextlib import contextmanager
from contextvars import ContextVar
from importlib.util import find_spec
from typing import Literal, cast

_authoring_engine: ContextVar[str | None] = ContextVar("sqlctx_authoring_engine", default=None)


@contextmanager
def authoring_engine(engine: str | None):
    """Use the owning layer's parser when constructing or validating definitions."""
    token = _authoring_engine.set(engine)
    try:
        yield
    finally:
        _authoring_engine.reset(token)


def native_authoring() -> bool:
    """Resolve parser choice even when a definition precedes layer construction."""
    engine = _authoring_engine.get()
    if engine is None:
        from sqlctx.core.registry import get_current_layer

        layer = get_current_layer()
        engine = layer._authoring_engine if layer is not None else os.environ.get("SQLCTX_ENGINE", "").lower()
    if engine == "rust":
        return True
    return find_spec("sqlglot") is None


def default_engine() -> Literal["python", "rust", "auto"]:
    """Keep Python as the default; allow explicit Rust or auto selection."""
    engine = os.environ.get("SQLCTX_ENGINE", "python").lower()
    if engine not in {"python", "rust", "auto"}:
        raise ValueError("SQLCTX_ENGINE must be one of: python, rust, auto")
    return cast(Literal["python", "rust", "auto"], engine)
