"""Fast safe YAML loading with a pure-Python fallback."""

from __future__ import annotations

import re
from typing import IO, Any

import yaml

_SQL_FRONTMATTER_RE = re.compile(
    r"\A\ufeff?(?:[ \t]*\r?\n)*(?P<indent>[ \t]*)---[ \t]*\r?\n(?:(?P<header>.*?)\r?\n)?(?P=indent)---[ \t]*(?:\r?\n|\Z)",
    re.DOTALL,
)


def split_sql_frontmatter(content: str) -> tuple[str | None, str]:
    """Split line-anchored YAML frontmatter from a `.sql` file.

    Returns ``(header_text, sql_body)``. When the file does not start with a
    standalone ``---`` fence line (for example, a ``--- comment`` SQL header),
    returns ``(None, content)``.
    """
    match = _SQL_FRONTMATTER_RE.match(content)
    if match is None:
        return None, content
    return match.group("header") or "", content[match.end() :]


try:  # pragma: no cover - depends on how PyYAML was built
    from yaml import CSafeLoader as _SafeLoader
except ImportError:  # pragma: no cover - Pyodide does not ship libyaml
    from yaml import SafeLoader as _SafeLoader


def safe_load(stream: str | bytes | IO) -> Any:
    """Load one YAML document using libyaml when it is available."""
    return yaml.load(stream, Loader=_SafeLoader)


def safe_load_all(stream: str | bytes | IO) -> Any:
    """Load all YAML documents using libyaml when it is available."""
    return yaml.load_all(stream, Loader=_SafeLoader)
