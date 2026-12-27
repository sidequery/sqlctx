"""Boundaries for automatically discovered inputs and generated output names."""

from pathlib import Path, PureWindowsPath


def _resolve_for_containment(path: Path) -> Path:
    # Python 3.13+ ignores symlink loops in non-strict resolve. Strict
    # resolution detects loops but must still allow a not-yet-created output.
    try:
        return path.resolve(strict=True)
    except FileNotFoundError:
        return path.resolve()


def is_within(path: Path, root: Path) -> bool:
    """Check resolved containment, including symlinks in parent directories."""
    try:
        return _resolve_for_containment(path).is_relative_to(_resolve_for_containment(root))
    except (RuntimeError, OSError):
        return False


def output_child(directory: Path, name: str) -> Path:
    """Resolve a generated single-component name without escaping its directory.

    The caller chooses the output directory explicitly; semantic names must not
    introduce paths or redirect a write through an existing symlink.
    """
    if not name or name in {".", ".."} or any(c in name for c in ("/", "\\", "\0")) or PureWindowsPath(name).drive:
        raise ValueError(f"Unsafe output filename: {name!r}")
    path = directory / name
    if not is_within(path, directory):
        raise ValueError(f"Output path escapes destination: {path}")
    return path


def duckdb_file_url(path: str | Path) -> str:
    """Encode a raw file path, including literal percent escapes, exactly once."""
    from urllib.parse import quote

    encoded = quote(str(path), safe="/:\\")
    return f"duckdb:///{encoded}"
