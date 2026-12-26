"""Semantic format registry and conversion helpers.

This module describes the import/export capabilities already implemented by the
adapter package.  It deliberately keeps adapter imports lazy so listing formats
does not pull optional parser dependencies into core sqlctx imports.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlctx.core.semantic_graph import SemanticGraph


class SourceKind(str, Enum):
    """Filesystem shapes accepted by a format parser."""

    FILE = "file"
    DIRECTORY = "directory"
    FILE_OR_DIRECTORY = "file_or_directory"


class OutputKind(str, Enum):
    """Filesystem shapes emitted by a format exporter."""

    FILE = "file"
    DIRECTORY = "directory"
    FILE_OR_DIRECTORY = "file_or_directory"


@dataclass(frozen=True)
class SemanticFormat:
    """One semantic-model interchange format and its adapter capabilities."""

    name: str
    adapter_module: str
    adapter_class: str
    aliases: tuple[str, ...] = ()
    extensions: tuple[str, ...] = ()
    source_kind: SourceKind = SourceKind.FILE_OR_DIRECTORY
    output_kind: OutputKind | None = None

    @property
    def supports_import(self) -> bool:
        return True

    @property
    def supports_export(self) -> bool:
        return self.output_kind is not None

    def create_adapter(self, **options: object) -> Any:
        """Construct this format's adapter without eagerly importing others."""
        module = import_module(self.adapter_module)
        adapter_type = getattr(module, self.adapter_class)
        return adapter_type(**options)


class UnknownFormatError(ValueError):
    """Raised when a format name or alias is not registered."""


class UnsupportedFormatOperationError(ValueError):
    """Raised when a registered format cannot perform an operation."""


_FORMATS = (
    SemanticFormat(
        "atscale-sml",
        "sqlctx.adapters.atscale_sml",
        "AtScaleSMLAdapter",
        aliases=("atscale", "sml"),
        extensions=(".yml", ".yaml"),
        output_kind=OutputKind.DIRECTORY,
    ),
    SemanticFormat(
        "bsl",
        "sqlctx.adapters.bsl",
        "BSLAdapter",
        extensions=(".yml", ".yaml"),
        output_kind=OutputKind.FILE_OR_DIRECTORY,
    ),
    SemanticFormat(
        "cube",
        "sqlctx.adapters.cube",
        "CubeAdapter",
        aliases=("cubejs", "cube-js"),
        extensions=(".yml", ".yaml"),
        output_kind=OutputKind.FILE,
    ),
    SemanticFormat(
        "gooddata",
        "sqlctx.adapters.gooddata",
        "GoodDataAdapter",
        aliases=("good-data",),
        extensions=(".json",),
        output_kind=OutputKind.FILE,
    ),
    SemanticFormat(
        "graphene",
        "sqlctx.adapters.graphene",
        "GrapheneAdapter",
        aliases=("gsql",),
        extensions=(".gsql",),
    ),
    SemanticFormat(
        "hex",
        "sqlctx.adapters.hex",
        "HexAdapter",
        extensions=(".yml", ".yaml"),
        output_kind=OutputKind.FILE_OR_DIRECTORY,
    ),
    SemanticFormat(
        "holistics",
        "sqlctx.adapters.holistics",
        "HolisticsAdapter",
        aliases=("aml",),
        extensions=(".aml",),
        output_kind=OutputKind.FILE_OR_DIRECTORY,
    ),
    SemanticFormat(
        "lightdash",
        "sqlctx.adapters.official",
        "LightdashAdapter",
        extensions=(".yml", ".yaml"),
        output_kind=OutputKind.DIRECTORY,
    ),
    SemanticFormat(
        "lookml",
        "sqlctx.adapters.lookml",
        "LookMLAdapter",
        aliases=("looker",),
        extensions=(".lkml",),
        output_kind=OutputKind.FILE,
    ),
    SemanticFormat(
        "malloy",
        "sqlctx.adapters.malloy",
        "MalloyAdapter",
        extensions=(".malloy",),
        output_kind=OutputKind.FILE,
    ),
    SemanticFormat(
        "metricflow",
        "sqlctx.adapters.metricflow",
        "MetricFlowAdapter",
        aliases=("dbt", "dbt-semantic-layer"),
        extensions=(".yml", ".yaml"),
        output_kind=OutputKind.FILE,
    ),
    SemanticFormat(
        "omni",
        "sqlctx.adapters.omni",
        "OmniAdapter",
        extensions=(".yml", ".yaml"),
        output_kind=OutputKind.DIRECTORY,
    ),
    SemanticFormat(
        "ossie",
        "sqlctx.adapters.ossie",
        "OssieAdapter",
        aliases=("apache-ossie", "osi", "open-semantic-interchange"),
        extensions=(".yml", ".yaml", ".json"),
        output_kind=OutputKind.FILE,
    ),
    SemanticFormat(
        "rill",
        "sqlctx.adapters.rill",
        "RillAdapter",
        extensions=(".yml", ".yaml"),
        output_kind=OutputKind.DIRECTORY,
    ),
    SemanticFormat(
        "sigma",
        "sqlctx.adapters.official",
        "SigmaAdapter",
        extensions=(".json",),
        source_kind=SourceKind.FILE,
        output_kind=OutputKind.FILE,
    ),
    SemanticFormat(
        "snowflake",
        "sqlctx.adapters.snowflake",
        "SnowflakeAdapter",
        aliases=("cortex", "snowflake-cortex"),
        extensions=(".yml", ".yaml"),
        output_kind=OutputKind.FILE,
    ),
    SemanticFormat(
        "sqlctx",
        "sqlctx.adapters.sqlctx",
        "SqlctxAdapter",
        aliases=("native",),
        extensions=(".yml", ".yaml", ".sql"),
        source_kind=SourceKind.FILE,
        output_kind=OutputKind.FILE,
    ),
    SemanticFormat(
        "superset",
        "sqlctx.adapters.superset",
        "SupersetAdapter",
        extensions=(".yml", ".yaml"),
        output_kind=OutputKind.FILE_OR_DIRECTORY,
    ),
    SemanticFormat(
        "tableau",
        "sqlctx.adapters.tableau",
        "TableauAdapter",
        extensions=(".tds", ".twb", ".tdsx", ".twbx"),
    ),
    SemanticFormat(
        "thoughtspot",
        "sqlctx.adapters.thoughtspot",
        "ThoughtSpotAdapter",
        aliases=("thought-spot", "tml"),
        extensions=(".tml", ".yml", ".yaml"),
        output_kind=OutputKind.FILE_OR_DIRECTORY,
    ),
    SemanticFormat(
        "tmdl",
        "sqlctx.adapters.tmdl",
        "TMDLAdapter",
        aliases=("powerbi", "power-bi"),
        extensions=(".tmdl", ".pbip"),
        output_kind=OutputKind.FILE_OR_DIRECTORY,
    ),
    SemanticFormat(
        "yardstick",
        "sqlctx.adapters.yardstick",
        "YardstickAdapter",
        aliases=("yardstick-sql",),
        extensions=(".sql",),
    ),
)


def semantic_formats() -> tuple[SemanticFormat, ...]:
    """Return registered formats in stable display order."""
    return _FORMATS


def get_semantic_format(name: str, *, operation: str | None = None) -> SemanticFormat:
    """Resolve a canonical format name or alias.

    ``operation`` may be ``"import"`` or ``"export"`` and produces a focused
    error when a known format does not support that direction.
    """
    normalized = name.strip().lower().replace("_", "-")
    spec = next(
        (candidate for candidate in _FORMATS if normalized == candidate.name or normalized in candidate.aliases),
        None,
    )
    if spec is None:
        known = ", ".join(candidate.name for candidate in _FORMATS)
        raise UnknownFormatError(f"Unknown semantic format '{name}'. Available formats: {known}")

    if operation == "export" and not spec.supports_export:
        raise UnsupportedFormatOperationError(f"Format '{spec.name}' supports import but not export")
    if operation not in (None, "import", "export"):
        raise ValueError(f"Unknown format operation '{operation}'")
    return spec


def load_semantic_source(
    source: str | Path,
    *,
    source_format: str = "auto",
    adapter_options: Mapping[str, object] | None = None,
) -> SemanticGraph:
    """Load one semantic source using auto-discovery or an explicit adapter.

    File inputs are always exact: auto-discovery parses only the named file and
    never scans its siblings. Directory inputs retain the existing project-wide
    discovery behavior. In auto mode, adapter options apply only to detected
    Ossie sources; other format options require an explicit source format.
    """
    source_path = Path(source)
    if not source_path.exists():
        raise FileNotFoundError(f"Semantic source does not exist: {source_path}")

    if source_format.strip().lower() == "auto":
        from sqlctx.core.semantic_layer import SemanticLayer
        from sqlctx.loaders import load_from_directory, load_from_file

        layer = SemanticLayer()
        if source_path.is_file():
            load_from_file(layer, source_path, ossie_adapter_options=adapter_options)
        else:
            load_from_directory(layer, source_path, ossie_adapter_options=adapter_options)
        return layer.graph

    spec = get_semantic_format(source_format, operation="import")
    _validate_source_kind(source_path, spec)
    from sqlctx.loaders import parse_with_adapter

    return parse_with_adapter(spec.create_adapter(**dict(adapter_options or {})), source_path)


def export_semantic_graph(
    graph: SemanticGraph,
    output: str | Path,
    *,
    target_format: str = "sqlctx",
    adapter_options: Mapping[str, object] | None = None,
    export_options: Mapping[str, object] | None = None,
) -> None:
    """Export a graph through a registered format adapter."""
    import tempfile

    from sqlctx.fidelity import ConversionFidelityError, capture_export_report, record_export_feature

    spec = get_semantic_format(target_format, operation="export")
    destination = Path(output)
    output_is_directory = prepare_conversion_destination(destination)
    with capture_export_report() as report, tempfile.TemporaryDirectory(prefix="sqlctx-export-") as temp:
        if not graph.models:
            record_export_feature(
                "empty_graph", "unsupported", detail="No models were imported; refusing empty export."
            )
            raise ConversionFidelityError("export", report)
        staged = Path(temp) / destination.name
        # Some adapters select file or directory output from the existing path,
        # including directories whose names have a suffix (for example data.v1).
        if output_is_directory:
            staged.mkdir(exist_ok=True)
        try:
            spec.create_adapter(**dict(adapter_options or {})).export(graph, staged, **dict(export_options or {}))
        except Exception as exc:
            if report.is_blocked:
                raise ConversionFidelityError("export", report) from exc
            raise
        if report.is_blocked:
            raise ConversionFidelityError("export", report)
        validate_conversion_output(staged, target_format=spec.name)
        promote_converted_output(staged, destination)


def convert_semantic_source(
    source: str | Path,
    output: str | Path,
    *,
    source_format: str = "auto",
    target_format: str = "sqlctx",
    source_adapter_options: Mapping[str, object] | None = None,
    target_adapter_options: Mapping[str, object] | None = None,
    target_export_options: Mapping[str, object] | None = None,
) -> SemanticGraph:
    """Load an exact source, export it, and return the intermediate graph."""
    from sqlctx.fidelity import ConversionFidelityError, capture_import_report

    # A previously interrupted in-place export may hold the only copy of
    # the source in its recovery directory.
    if not Path(source).exists():
        prepare_conversion_destination(Path(output))
    with capture_import_report() as report:
        graph = load_semantic_source(source, source_format=source_format, adapter_options=source_adapter_options)
    if report.is_blocked:
        raise ConversionFidelityError("import", report)
    export_semantic_graph(
        graph,
        output,
        target_format=target_format,
        adapter_options=target_adapter_options,
        export_options=target_export_options,
    )
    return graph


def _validate_source_kind(source: Path, spec: SemanticFormat) -> None:
    if source.is_file() and spec.source_kind == SourceKind.DIRECTORY:
        raise ValueError(f"Format '{spec.name}' requires a directory source")
    if source.is_dir() and spec.source_kind == SourceKind.FILE:
        raise ValueError(f"Format '{spec.name}' requires a file source")


def validate_conversion_output(output: Path, *, target_format: str | None = None) -> None:
    """Reject missing or structurally empty output before replacing a destination.

    This is a minimum content gate, not vendor compilation or SQL equivalence.
    """
    import yaml

    # The CLI's historical default filename ends in .yml for every format.
    # Native source languages remain text even when the caller chooses that
    # suffix; only structured exporters may use the YAML/JSON content gate.
    native_text = target_format is not None and get_semantic_format(target_format).name in {
        "holistics",
        "lookml",
        "malloy",
        "tmdl",
    }
    files = [output] if output.is_file() else sorted(output.rglob("*")) if output.is_dir() else []
    for path in files:
        if not path.is_file() or not path.read_bytes().strip():
            continue
        if not native_text and path.suffix.lower() in {".yaml", ".yml", ".json"}:
            data = yaml.safe_load(path.read_text())
            if not data:
                continue
            if isinstance(data, dict):
                containers = {"models", "cubes", "views", "datasets", "semantic_models", "semantic_model"} & data.keys()
                if containers and not any(data[key] for key in containers):
                    continue
        return
    raise ValueError("Export produced no non-empty model output; destination was not changed")


def _promotion_prefix(output: Path) -> str:
    import hashlib
    import os

    # The destination name is also used as the staging name inside a
    # temporary directory. Never let that path escape the staging root.
    if not output.name or output.name == "..":
        raise ValueError("Conversion destination must name a file or directory")
    key = hashlib.sha256(os.fsencode(os.path.normcase(output.name))).hexdigest()
    return f".sqlctx-promote-{key}-"


def prepare_conversion_destination(output: Path, *, overwrite: bool = True) -> bool:
    """Recover interrupted publication and check the destination shape under lock."""
    from sqlctx._file_exchange import entry_exists
    from sqlctx._file_transactions import directory_lock

    prefix = _promotion_prefix(output)
    if not output.parent.is_dir():
        return False
    with directory_lock(output.parent):
        _recover_promotion(output, prefix)
        if not overwrite and entry_exists(output):
            raise ValueError(f"Destination already exists: {output}; pass --force to replace it")
        return output.is_dir()


def _recover_promotion(output: Path, prefix: str) -> None:
    """A previous tree alongside an unpublished next tree means the writer died mid-swap."""
    import os
    import shutil
    import stat

    from sqlctx._file_exchange import entry_exists, rename_exclusive

    current_uid = os.getuid() if hasattr(os, "getuid") else None
    for transaction in output.parent.glob(prefix + "*"):
        try:
            tx_stat = transaction.lstat()
        except OSError:
            continue
        if not stat.S_ISDIR(tx_stat.st_mode):
            continue
        if current_uid is not None and tx_stat.st_uid != current_uid:
            continue
        next_dir = transaction / "next"
        previous = transaction / "previous"
        try:
            next_stat = next_dir.lstat()
            prev_stat = previous.lstat()
        except OSError:
            continue
        if not stat.S_ISDIR(next_stat.st_mode) or stat.S_ISLNK(prev_stat.st_mode):
            continue
        if current_uid is not None and prev_stat.st_uid != current_uid:
            continue
        if not entry_exists(previous):
            continue
        try:
            rename_exclusive(previous, output)
        except OSError as exc:
            raise RuntimeError(f"Directory recovery failed, previous output is preserved at {previous}") from exc
        shutil.rmtree(transaction, ignore_errors=True)


def promote_converted_output(staged: Path, output: Path, *, overwrite: bool = True) -> None:
    """Publish a fidelity-approved staged conversion to its destination."""
    import os
    import shutil
    import tempfile
    from contextlib import ExitStack

    from sqlctx._file_exchange import entry_exists, exchange_paths, rename_exclusive
    from sqlctx._file_transactions import directory_lock

    # Stage on the destination filesystem. A target-specific prefix lets a
    # later writer recover a fallback rename interrupted by process death.
    prefix = _promotion_prefix(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    transaction = Path(tempfile.mkdtemp(prefix=prefix, dir=output.parent))
    prepared = transaction / "next"
    previous = transaction / "previous"
    cleanup = True
    try:
        directory = staged.is_dir()
        if directory:
            shutil.copytree(staged, prepared)
        else:
            shutil.copy2(staged, prepared)

        with directory_lock(output.parent), ExitStack() as locks:
            _recover_promotion(output, prefix)
            # The destination may have appeared while the adapter was exporting.
            if not overwrite or not entry_exists(output):
                try:
                    rename_exclusive(prepared, output)
                except FileExistsError as exc:
                    raise ValueError(f"Destination already exists: {output}; pass --force to replace it") from exc
            elif not directory:
                if output.is_dir():
                    raise ValueError(f"Cannot replace directory destination with file output: {output}")
                prepared.replace(output)
            else:
                if not output.is_dir():
                    raise ValueError(f"Cannot replace file destination with directory output: {output}")
                # Also serialize against writers operating inside this tree.
                # Windows locks a file inside the tree, which would prevent
                # the rename itself. Do not follow a symlink into another tree.
                if os.name == "posix" and not output.is_symlink():
                    locks.enter_context(directory_lock(output))
                if exchange_paths(prepared, output):
                    return
                # Without atomic exchange readers can observe a gap. Both
                # renames must be inside the cancellation handler.
                cleanup = False
                try:
                    output.replace(previous)
                    rename_exclusive(prepared, output)
                except BaseException:
                    try:
                        if entry_exists(previous) and entry_exists(prepared):
                            rename_exclusive(previous, output)
                    except OSError as exc:
                        raise RuntimeError(
                            f"Directory rollback failed, previous output is preserved at {previous}"
                        ) from exc
                    cleanup = True
                    raise
                cleanup = True
    finally:
        # Keep the backup if rollback itself was interrupted or could not
        # establish whether the new tree was published.
        if cleanup:
            shutil.rmtree(transaction, ignore_errors=True)
