"""Shared runtime defaults without importing the native extension."""

import os
import platform
import sys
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


def current_authoring_engine() -> str:
    """Resolve parser choice even when a definition precedes layer construction."""
    engine = _authoring_engine.get()
    if engine is not None:
        return engine
    from sqlctx.core.registry import get_current_layer

    layer = get_current_layer()
    return layer._authoring_engine if layer is not None else default_engine()


def native_authoring() -> bool:
    engine = current_authoring_engine()
    if engine == "auto":
        from sqlctx.rust_bridge import get_rust_module
        from sqlctx.semantic_handoff import RustBackendUnavailableError

        try:
            return callable(getattr(get_rust_module(), "infer_metric_aggregation", None))
        except RustBackendUnavailableError:
            return False

    if engine == "rust":
        return True
    if engine == "python":
        return False
    return find_spec("sqlglot") is None


def native_platform() -> bool:
    """Match the CPython wheel targets in the package dependency marker."""
    if sys.implementation.name != "cpython":
        return False
    machine = platform.machine()
    return (
        (sys.platform == "linux" and machine in {"x86_64", "aarch64"})
        or (sys.platform == "darwin" and machine in {"x86_64", "arm64"})
        or (sys.platform == "win32" and machine == "AMD64")
    )


def default_engine() -> Literal["python", "rust", "auto"]:
    """Prefer Rust where wheels ship. Explicit choices take precedence."""
    configured = os.environ.get("SQLCTX_ENGINE")
    if configured is None:
        return "auto" if native_platform() else "python"
    engine = configured.lower()
    if engine not in {"python", "rust", "auto"}:
        raise ValueError("SQLCTX_ENGINE must be one of: python, rust, auto")
    return cast(Literal["python", "rust", "auto"], engine)
