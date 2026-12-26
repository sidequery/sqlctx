"""Helpers to stub optional dependencies in unit tests."""

from __future__ import annotations

import json
import sys
import types
from collections.abc import Iterator
from contextlib import contextmanager


class NativeTransportStub:
    """A single-table SELECT supplied by dispatch tests without the Rust extension."""

    def __init__(self, table, column, *, yardstick=False):
        self.statement = json.dumps(
            {
                "tables": [[table, None, None]],
                "columns": [column],
                "selects": 1,
                "root_select": True,
                "non_read": False,
                "expression_subquery": False,
                "unknown_source": False,
                "yardstick": yardstick,
                "ossie": False,
                "measure_definition": False,
                "describe": False,
            }
        )

    def inspect_transport_sql(self, sql, dialect):
        return self.statement


def _build_fake_mcp_modules() -> dict[str, types.ModuleType]:
    mcp_module = types.ModuleType("mcp")
    server_module = types.ModuleType("mcp.server")
    fastmcp_module = types.ModuleType("mcp.server.fastmcp")

    class FastMCP:
        def __init__(self, *_args, **_kwargs):
            self.settings = types.SimpleNamespace(port=None)

        def tool(self, *args, **kwargs):
            def decorator(fn):
                return fn

            return decorator

        def resource(self, *args, **kwargs):
            def decorator(fn):
                return fn

            return decorator

        def run(self, *args, **kwargs):
            return None

    fastmcp_module.FastMCP = FastMCP
    server_module.fastmcp = fastmcp_module
    mcp_module.server = server_module
    for mod in (mcp_module, server_module, fastmcp_module):
        mod._sqlctx_stub = True  # type: ignore[attr-defined]
    return {
        "mcp": mcp_module,
        "mcp.server": server_module,
        "mcp.server.fastmcp": fastmcp_module,
    }


def _build_fake_riffq_modules() -> dict[str, types.ModuleType]:
    riffq_module = types.ModuleType("riffq")

    class BaseConnection:
        def __init__(self, connection_id, executor):
            self.connection_id = connection_id
            self.executor = executor

        def send_reader(self, reader, callback):
            callback(True)

    class _InnerServer:
        def register_database(self, *args, **kwargs):
            return None

        def register_schema(self, *args, **kwargs):
            return None

        def register_table(self, *args, **kwargs):
            return None

    class RiffqServer:
        def __init__(self, *args, **kwargs):
            self._server = _InnerServer()

        def start(self, **kwargs):
            return None

    riffq_module.BaseConnection = BaseConnection
    riffq_module.RiffqServer = RiffqServer
    riffq_module._sqlctx_stub = True  # type: ignore[attr-defined]
    return {"riffq": riffq_module}


def _has_real_module(import_target: str) -> bool:
    existing = sys.modules.get(import_target)
    if existing is not None:
        return not getattr(existing, "_sqlctx_stub", False)
    try:
        __import__(import_target)
        return not getattr(sys.modules.get(import_target), "_sqlctx_stub", False)
    except Exception:
        return False


def ensure_fake_mcp(monkeypatch=None) -> bool:
    """Install a tiny MCP stub when the optional dependency is unavailable.

    When ``monkeypatch`` is supplied, entries are installed via ``monkeypatch.setitem``
    so ``sys.modules`` is automatically restored after the test finishes.
    Returns ``True`` if the stub was installed, ``False`` if real ``mcp`` is present.
    """
    if _has_real_module("mcp.server.fastmcp"):
        return False

    modules = _build_fake_mcp_modules()
    for name, mod in modules.items():
        if monkeypatch is not None:
            monkeypatch.setitem(sys.modules, name, mod)
        else:
            sys.modules.setdefault(name, mod)
    return True


def ensure_fake_riffq(monkeypatch=None) -> bool:
    """Install a tiny riffq stub when the optional dependency is unavailable.

    When ``monkeypatch`` is supplied, entries are installed via ``monkeypatch.setitem``
    so ``sys.modules`` is automatically restored after the test finishes.
    Returns ``True`` if the stub was installed, ``False`` if real ``riffq`` is present.
    """
    if _has_real_module("riffq"):
        return False

    modules = _build_fake_riffq_modules()
    for name, mod in modules.items():
        if monkeypatch is not None:
            monkeypatch.setitem(sys.modules, name, mod)
        else:
            sys.modules.setdefault(name, mod)
    return True


@contextmanager
def scoped_fake_mcp() -> Iterator[bool]:
    """Temporarily install fake ``mcp`` modules and restore ``sys.modules`` on exit."""
    if _has_real_module("mcp.server.fastmcp"):
        yield False
        return

    modules = _build_fake_mcp_modules()
    dependent_prefixes = ("sqlctx.mcp_server",)
    previous = {name: sys.modules.get(name) for name in modules}
    had_dependents = {name for name in sys.modules if name in dependent_prefixes}
    for name, mod in modules.items():
        sys.modules[name] = mod
    try:
        yield True
    finally:
        for name, old in previous.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
        for name in dependent_prefixes:
            if name not in had_dependents:
                sys.modules.pop(name, None)


@contextmanager
def scoped_fake_riffq() -> Iterator[bool]:
    """Temporarily install a fake ``riffq`` module and restore ``sys.modules`` on exit."""
    if _has_real_module("riffq"):
        yield False
        return

    modules = _build_fake_riffq_modules()
    dependent_modules = ("sqlctx.server.connection", "sqlctx.server.server")
    previous = {name: sys.modules.get(name) for name in modules}
    had_dependents = {name for name in sys.modules if name in dependent_modules}
    for name, mod in modules.items():
        sys.modules[name] = mod
    try:
        yield True
    finally:
        for name, old in previous.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
        for name in dependent_modules:
            if name not in had_dependents:
                sys.modules.pop(name, None)
