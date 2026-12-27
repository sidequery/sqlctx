"""Safe planning helpers for pre-aggregation management commands."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from sqlctx import _file_exchange
from sqlctx._file_transactions import directory_lock
from sqlctx._yaml_snapshot import JOURNAL, pending_batch, read_yaml_snapshot
from sqlctx.core.pre_aggregation import PreAggregation
from sqlctx.core.preagg_recommender import PreAggRecommendation, PreAggregationRecommender
from sqlctx.yaml_compat import safe_load as _yaml_safe_load

RefreshMode = Literal["full", "incremental", "merge", "engine"]


class PreAggregationTargetError(ValueError):
    """Raised when a model or pre-aggregation target is missing or ambiguous."""


@dataclass(frozen=True)
class ModelDefinitionLocation:
    """The unique YAML location of a model definition."""

    path: Path
    index: int


@dataclass(frozen=True)
class RecommendationApplyResult:
    """Summary of a recommendation application plan or write."""

    added: int
    skipped: int
    changed_files: tuple[Path, ...]


def resolve_refresh_mode(preagg: PreAggregation, requested: str | None = "auto") -> RefreshMode:
    """Resolve ``auto`` from the pre-aggregation's declared refresh strategy.

    A definition opts into incremental refresh through
    ``refresh_key.incremental``. Definitions without that opt-in receive a full
    refresh. Explicit modes always win.
    """

    normalized = (requested or "auto").lower()
    if normalized == "auto":
        return "incremental" if preagg.refresh_key and preagg.refresh_key.incremental else "full"
    if normalized not in {"full", "incremental", "merge", "engine"}:
        raise ValueError(f"Invalid refresh mode '{requested}'. Expected auto, full, incremental, merge, or engine.")
    return normalized  # type: ignore[return-value]


def resolve_preaggregation_targets(
    models: Mapping[str, Any],
    *,
    model_name: str | None = None,
    preagg_name: str | None = None,
) -> list[tuple[str, Any, PreAggregation]]:
    """Select refresh targets deterministically and reject ambiguous names."""

    if model_name and model_name not in models:
        available = ", ".join(sorted(models)) or "(none)"
        raise PreAggregationTargetError(f"Unknown model '{model_name}'. Available models: {available}")

    selected_models = [(model_name, models[model_name])] if model_name else sorted(models.items())
    targets: list[tuple[str, Any, PreAggregation]] = []
    for current_name, model in selected_models:
        for candidate in sorted(model.pre_aggregations, key=lambda item: item.name):
            if preagg_name is None or candidate.name == preagg_name:
                targets.append((current_name, model, candidate))

    if preagg_name and not targets:
        scope = f"model '{model_name}'" if model_name else "the loaded models"
        raise PreAggregationTargetError(f"Unknown pre-aggregation '{preagg_name}' in {scope}")

    if preagg_name and not model_name and len(targets) > 1:
        matches = ", ".join(f"{name}.{preagg.name}" for name, _, preagg in targets)
        raise PreAggregationTargetError(
            f"Pre-aggregation name '{preagg_name}' is ambiguous: {matches}. Pass --model to select one."
        )

    return targets


def apply_recommendations_to_yaml(
    directory: Path,
    recommendations: Iterable[PreAggRecommendation],
    recommender: PreAggregationRecommender,
    *,
    dry_run: bool = False,
) -> RecommendationApplyResult:
    """Publish recommendations as one snapshot for SQLCtx readers.

    Model names must resolve to exactly one YAML definition. An identical
    recommendation is skipped, while a name collision with different content is
    rejected instead of silently overwriting the user's definition.

    Unlinking the pending journal commits all replacements together. After
    process death, readers use the original documents until a matching retry
    completes publication. Conflicting editor saves require reconciliation.
    """

    documents, locations, originals = _load_model_documents(directory, retry=not dry_run)
    added = 0
    skipped = 0
    changed: set[Path] = set()
    targets: dict[str, ModelDefinitionLocation] = {}

    ordered = sorted(
        recommendations,
        key=lambda rec: (rec.pattern.model, rec.suggested_name, -rec.estimated_benefit_score),
    )
    for recommendation in ordered:
        model_name = recommendation.pattern.model
        model_locations = locations.get(model_name, [])
        if not model_locations:
            raise PreAggregationTargetError(f"Could not find YAML definition for model '{model_name}'")
        if len(model_locations) > 1:
            paths = ", ".join(str(location.path) for location in model_locations)
            raise PreAggregationTargetError(
                f"Model '{model_name}' is defined more than once ({paths}); refusing to choose a target"
            )

        location = model_locations[0]
        targets[model_name] = location
        model_definition = documents[location.path]["models"][location.index]
        existing = model_definition.get("pre_aggregations") or []
        payload = _recommendation_payload(recommender, recommendation)

        matches = [definition for definition in existing if definition.get("name") == payload["name"]]
        if matches:
            if any(_canonical_definition(definition) == _canonical_definition(payload) for definition in matches):
                skipped += 1
                continue
            raise PreAggregationTargetError(
                f"Pre-aggregation '{model_name}.{payload['name']}' already exists with a different definition; "
                "refusing to overwrite it"
            )

        # An anchor can share the same mapping or list with another model.
        documents[location.path]["models"][location.index] = {
            **model_definition,
            "pre_aggregations": [*existing, payload],
        }
        added += 1
        changed.add(location.path)

    changed_files = tuple(sorted(changed))
    if targets and not dry_run:
        _publish_yaml(directory, targets, changed_files, documents, originals)

    return RecommendationApplyResult(added=added, skipped=skipped, changed_files=changed_files)


def _load_model_documents(
    directory: Path, *, locked: bool = False, retry: bool = False
) -> tuple[dict[Path, dict[str, Any]], dict[str, list[ModelDefinitionLocation]], dict[Path, bytes]]:
    if not directory.exists():
        raise FileNotFoundError(f"Models directory does not exist: {directory}")
    if not directory.is_dir():
        raise NotADirectoryError(f"Models path is not a directory: {directory}")

    documents: dict[Path, dict[str, Any]] = {}
    originals: dict[Path, bytes] = {}
    locations: dict[str, list[ModelDefinitionLocation]] = {}
    yaml_files = [
        path
        for path in sorted({*directory.rglob("*.yml"), *directory.rglob("*.yaml")})
        if not any(part.startswith(".sqlctx-promote-") for part in path.relative_to(directory).parts[:-1])
    ]
    snapshot = None if locked else read_yaml_snapshot(yaml_files, retry_root=directory if retry else None)
    for path in yaml_files:
        source = path.read_bytes() if snapshot is None else snapshot[path]
        loaded = _yaml_safe_load(source)
        if loaded is None:
            continue
        if not isinstance(loaded, dict):
            continue
        documents[path] = loaded
        originals[path] = source
        models = loaded.get("models", [])
        if not isinstance(models, list):
            continue
        for index, definition in enumerate(models):
            if not isinstance(definition, dict) or not isinstance(definition.get("name"), str):
                continue
            locations.setdefault(definition["name"], []).append(ModelDefinitionLocation(path, index))

    return documents, locations, originals


def _recommendation_payload(
    recommender: PreAggregationRecommender, recommendation: PreAggRecommendation
) -> dict[str, Any]:
    definition = recommender.generate_preagg_definition(recommendation)
    return definition.model_dump(
        mode="json",
        exclude_none=True,
        exclude_defaults=True,
        exclude={"rollups", "union_with_source_data", "scheduled_refresh"},
    )


def _canonical_definition(definition: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize defaults so hand-written and generated definitions compare equally."""

    return PreAggregation.model_validate(definition).model_dump(mode="json", exclude_none=True)


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()[:32]


def _stage_prefix(path: Path) -> str:
    return f".sqlctx-apply-{_digest(os.fsencode(os.path.normcase(path.name)))}."


def _recover_stages(path: Path) -> None:
    # Called under the directory lock, including for additions already present
    # on retry. A crash may leave either side of an exchange at the stage path.
    # A third version can be an editor's save displaced just before the crash.
    prefix = _stage_prefix(path)
    for stage in path.parent.glob(prefix + "*.tmp"):
        fields = stage.name.removeprefix(prefix).split(".")
        if len(fields) != 4:
            continue
        if stage.is_symlink() or not stage.is_file() or _digest(stage.read_bytes()) not in fields[:2]:
            raise PreAggregationTargetError(f"Interrupted update of {path}. Review the preserved file at {stage}.")
        stage.unlink()


def _stage_yaml(path: Path, content: bytes, original: bytes) -> Path:
    prefix = f"{_stage_prefix(path)}{_digest(original)}.{_digest(content)}."
    descriptor, temporary_name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=path.parent)
    staged = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as temporary:
            temporary.write(content)
            staged.chmod(stat.S_IMODE(path.stat().st_mode))
            temporary.flush()
            os.fsync(temporary.fileno())
        return staged
    except BaseException:
        staged.unlink(missing_ok=True)
        raise


def _check_source(path: Path, expected: bytes) -> None:
    if not _matches_source(path, expected):
        raise PreAggregationTargetError(f"Model file changed or is a symlink: {path}. Review the file and retry.")


def _matches_source(path: Path, expected: bytes) -> bool:
    return not path.is_symlink() and path.is_file() and path.read_bytes() == expected


@dataclass
class _YamlWrite:
    path: Path
    original: bytes
    rendered: bytes
    staged: Path
    fallback: Path | None = None
    published: bool = False

    def publish(self) -> None:
        _check_source(self.path, self.original)
        self.published = True
        if _file_exchange.exchange_paths(self.staged, self.path):
            # Retain the displaced inode until the batch commits. This also
            # catches an editor saving between the check and the exchange.
            if not _matches_source(self.staged, self.original):
                raise PreAggregationTargetError(
                    f"Model file changed during publication: {self.path}. Review and retry."
                )
        else:
            # Portable fallback for filesystems without rename exchange.
            self.fallback = _stage_yaml(self.path, self.original, self.original)
            try:
                _check_source(self.path, self.original)
            except BaseException:
                self.published = False
                raise
            os.replace(self.staged, self.path)

    def rollback(self) -> None:
        # The exception may have arrived either side of the rename. Never
        # undo another writer's edit to an already published path.
        if not self.published:
            return
        if not _matches_source(self.path, self.rendered):
            if _matches_source(self.path, self.original) or _matches_source(self.staged, self.rendered):
                self.published = False
            return
        if self.fallback is not None:
            if not self.staged.exists():
                os.replace(self.fallback, self.path)
            self.published = False
            return
        if _matches_source(self.staged, self.rendered):
            self.published = False
            return  # The initial exchange never happened.
        displaced = self.staged.lstat()
        if not _file_exchange.exchange_paths(self.staged, self.path):
            raise OSError(f"Could not restore {self.path} from {self.staged}")
        # An edit can race the rollback's own check, just as it can race
        # publication. Return that edit to its path if our swap is current.
        if not _matches_source(self.staged, self.rendered) and os.path.samestat(displaced, self.path.lstat()):
            if not _file_exchange.exchange_paths(self.staged, self.path):
                raise OSError(f"Could not restore concurrent edit at {self.staged}")
            return
        if _matches_source(self.staged, self.rendered):
            self.published = False

    def cleanup(self) -> None:
        if self.fallback is not None:
            self.fallback.unlink(missing_ok=True)
        if self.staged.exists() or self.staged.is_symlink():
            if self.staged.is_symlink() or self.staged.read_bytes() not in (self.original, self.rendered):
                raise PreAggregationTargetError(f"Concurrent edit to {self.path} preserved at {self.staged}")
            self.staged.unlink()


def _install_journal(directory: Path, writes: list[_YamlWrite]) -> None:
    files = [
        {
            "path": write.path.relative_to(directory).as_posix(),
            "original": write.original.decode(),
            "rendered": write.rendered.decode(),
        }
        for write in writes
    ]
    descriptor, name = tempfile.mkstemp(prefix=".sqlctx-apply-journal-", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as journal:
            json.dump({"version": 1, "files": files}, journal)
            journal.flush()
            os.fsync(journal.fileno())
        _file_exchange.rename_exclusive(Path(name), directory / JOURNAL)
    finally:
        Path(name).unlink(missing_ok=True)


def _includes_additions(before: bytes, after: bytes, current: bytes) -> bool:
    """An intervening edit is compatible if it retains all intended additions."""

    def definitions(content: bytes) -> dict[tuple[str, str], dict]:
        result = {}
        for model in _yaml_safe_load(content)["models"]:
            for definition in model.get("pre_aggregations") or []:
                key = (model["name"], definition["name"])
                if key in result:
                    raise PreAggregationTargetError("Ambiguous pre-aggregations in interrupted apply")
                result[key] = definition
        return result

    old = definitions(before)
    new = definitions(after)
    actual = definitions(current)
    additions = {key: value for key, value in new.items() if old.get(key) != value}
    return bool(additions) and all(actual.get(key) == value for key, value in additions.items())


def _publish_yaml(
    directory: Path,
    targets: dict[str, ModelDefinitionLocation],
    paths: tuple[Path, ...],
    documents: dict[Path, dict[str, Any]],
    originals: dict[Path, bytes],
) -> None:
    files = {target.path for target in targets.values()}
    with ExitStack() as locks:
        # Cover nested directory promotions as well as overlapping model
        # trees. Always acquire ancestors before their descendants.
        folders = {(directory / parent).resolve() for path in files for parent in path.relative_to(directory).parents}
        for folder in sorted(folders):
            locks.enter_context(directory_lock(folder))
        # A second definition could have appeared in another file during planning.
        _, locations, _ = _load_model_documents(directory, locked=True)
        for model, location in targets.items():
            if locations.get(model) != [location]:
                raise PreAggregationTargetError(f"Definition location for model '{model}' changed. Review and retry.")
        # Even a skipped addition may have come from an in-progress batch
        # that subsequently rolled back.
        expected = {path: originals[path] for path in files}
        # A broader or narrower apply may have died between planning and
        # acquisition of the shared ancestor locks.
        resolved_files = {path.resolve() for path in files}
        for root in {parent for path in resolved_files for parent in path.parents} - {directory.resolve()}:
            if resolved_files.intersection(pending_batch(root)):
                raise PreAggregationTargetError(f"Retry the interrupted recommendation batch in {root} first.")
        for path, content in expected.items():
            _check_source(path, content)
            _recover_stages(path)

        journal = directory / JOURNAL
        previous = pending_batch(directory)
        if not previous.keys() <= files:
            raise PreAggregationTargetError(f"Retry the interrupted recommendation batch in {directory} first.")
        pending: list[_YamlWrite] = []
        started = False
        try:
            for path in paths:
                content = yaml.safe_dump(documents[path], sort_keys=False, default_flow_style=False).encode()
                pending.append(_YamlWrite(path, originals[path], content, _stage_yaml(path, content, originals[path])))
                expected[path] = content
            if previous:
                # Re-plan from current files; never write a journal's contents
                # into the project. An interrupted retry keeps the same marker.
                if any(
                    expected[path] != after and not _includes_additions(before, after, expected[path])
                    for path, (before, after) in previous.items()
                ) or any(path not in previous for path in paths):
                    raise PreAggregationTargetError(f"Retry the interrupted recommendation batch in {directory} first.")
            elif len(pending) > 1:
                _install_journal(directory, pending)
                started = True
            for write in pending:
                write.publish()
            for path, content in expected.items():
                _check_source(path, content)
        except BaseException as error:
            restored = True
            for write in reversed(pending):
                try:
                    write.rollback()
                except OSError as failed:
                    restored = False
                    error.add_note(
                        f"Rollback failed for {write.path}: {failed}. Original at {write.fallback or write.staged}"
                    )
                    continue
                try:
                    write.cleanup()
                except (OSError, PreAggregationTargetError) as failed:
                    restored = False
                    error.add_note(str(failed))
            # Match RecommendationApply.tla: clear the pending journal once
            # rollback succeeds and no file retains this batch's rendered output.
            if (
                started
                and restored
                and not any(write.published or _matches_source(write.path, write.rendered) for write in pending)
            ):
                journal.unlink()
            raise
        if started or previous:
            journal.unlink()
        for write in pending:
            write.cleanup()
