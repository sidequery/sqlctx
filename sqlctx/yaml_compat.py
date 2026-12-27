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

MAX_YAML_BYTES = 32 * 1024 * 1024
MAX_YAML_NODES = 500_000
MAX_YAML_EXPANDED_NODES = 200_000


class _GuardedSafeLoader(yaml.SafeLoader):
    """SafeLoader that caps total nodes and expanded alias weight against YAML bombs."""

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._node_count = 0
        self._expanded_weight = 0
        self._anchor_weights: dict[str, int] = {}

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            event = self.get_event()
            anchor = event.anchor
            if anchor not in self.anchors:
                raise yaml.composer.ComposerError(None, None, f"found undefined alias {anchor!r}", event.start_mark)
            weight = self._anchor_weights.get(anchor, 1)
            self._expanded_weight += weight
            if self._expanded_weight > MAX_YAML_EXPANDED_NODES:
                raise yaml.YAMLError("YAML alias expansion limit exceeded")
            return self.anchors[anchor]

        self._node_count += 1
        if self._node_count > MAX_YAML_NODES:
            raise yaml.YAMLError("YAML node count limit exceeded")
        self._expanded_weight += 1
        if self._expanded_weight > MAX_YAML_EXPANDED_NODES:
            raise yaml.YAMLError("YAML alias expansion limit exceeded")

        event = self.peek_event()
        anchor = getattr(event, "anchor", None)
        weight_before = self._expanded_weight - 1
        node = super().compose_node(parent, index)
        if anchor is not None:
            self._anchor_weights[anchor] = max(1, self._expanded_weight - weight_before)
        return node


def _read_bounded_stream(stream: str | bytes | IO) -> str | bytes:
    if isinstance(stream, bytes):
        if len(stream) > MAX_YAML_BYTES:
            raise yaml.YAMLError(f"YAML input exceeds maximum size of {MAX_YAML_BYTES} bytes")
        return stream
    if isinstance(stream, str):
        if len(stream.encode("utf-8")) > MAX_YAML_BYTES:
            raise yaml.YAMLError(f"YAML input exceeds maximum size of {MAX_YAML_BYTES} bytes")
        return stream
    data = stream.read(MAX_YAML_BYTES + 1)
    size = len(data) if isinstance(data, bytes) else len(data.encode("utf-8"))
    if size > MAX_YAML_BYTES:
        raise yaml.YAMLError(f"YAML input exceeds maximum size of {MAX_YAML_BYTES} bytes")
    return data


def _has_yaml_alias_markers(data: str | bytes) -> bool:
    if isinstance(data, bytes):
        return b"&" in data and b"*" in data
    return "&" in data and "*" in data


def safe_load(stream: str | bytes | IO) -> Any:
    """Load one YAML document using libyaml when safe, with size and alias guards."""
    data = _read_bounded_stream(stream)
    loader = _GuardedSafeLoader if _has_yaml_alias_markers(data) else _SafeLoader
    return yaml.load(data, Loader=loader)


def safe_load_all(stream: str | bytes | IO) -> Any:
    """Load all YAML documents using libyaml when safe, with size and alias guards."""
    data = _read_bounded_stream(stream)
    loader = _GuardedSafeLoader if _has_yaml_alias_markers(data) else _SafeLoader
    return list(yaml.load_all(data, Loader=loader))
