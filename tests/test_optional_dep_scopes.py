"""Explicitly model an installation with neither optional server package."""

import importlib
import sys

import pytest

import sqlctx
import sqlctx.server
from tests.optional_dep_stubs import scoped_fake_mcp, scoped_fake_riffq


@pytest.mark.parametrize(
    ("scope", "dependency", "package", "children"),
    [
        (scoped_fake_mcp, "mcp", sqlctx, ("mcp_server",)),
        (scoped_fake_riffq, "riffq", sqlctx.server, ("server", "connection")),
    ],
)
def test_optional_server_scope_clears_package_cache(monkeypatch, scope, dependency, package, children):
    for name in list(sys.modules):
        if name.startswith(dependency + "."):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, dependency, None)
    for child in children:
        monkeypatch.delitem(sys.modules, f"{package.__name__}.{child}", raising=False)
        monkeypatch.delattr(package, child, raising=False)
    with scope() as installed:
        assert installed
        for child in children:
            module = importlib.import_module(f"{package.__name__}.{child}")
            assert getattr(package, child) is module
    assert sys.modules[dependency] is None
    for child in children:
        assert child not in vars(package)
        assert f"{package.__name__}.{child}" not in sys.modules
        with pytest.raises(ImportError):
            importlib.import_module(f"{package.__name__}.{child}")
