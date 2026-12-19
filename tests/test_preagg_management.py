import json
import multiprocessing
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
import yaml

from sqlctx import SemanticLayer, load_from_directory
from sqlctx.adapters.sqlctx import SqlctxAdapter
from sqlctx.core.pre_aggregation import PreAggregation, RefreshKey
from sqlctx.core.preagg_management import (
    PreAggregationTargetError,
    apply_recommendations_to_yaml,
    resolve_preaggregation_targets,
    resolve_refresh_mode,
)
from sqlctx.core.preagg_recommender import (
    PreAggRecommendation,
    PreAggregationRecommender,
    QueryPattern,
)


def _recommendation(model: str = "orders", name: str = "by_status") -> PreAggRecommendation:
    return PreAggRecommendation(
        pattern=QueryPattern(
            model=model,
            metrics=frozenset({f"{model}.revenue"}),
            dimensions=frozenset({f"{model}.status"}),
            granularities=frozenset(),
        ),
        suggested_name=name,
        query_count=20,
        estimated_benefit_score=0.8,
    )


def _write_model(path: Path, *, model: str = "orders", preaggregations: str = "") -> None:
    path.write_text(
        f"""models:
  - name: {model}
    table: {model}
    metrics:
      - name: revenue
        agg: sum
        sql: amount
    dimensions:
      - name: status
        type: categorical
{preaggregations}"""
    )


def test_auto_refresh_mode_uses_definition_strategy():
    full = PreAggregation(name="full", measures=["revenue"])
    incremental = PreAggregation(
        name="incremental",
        measures=["revenue"],
        refresh_key=RefreshKey(incremental=True),
    )

    assert resolve_refresh_mode(full, "auto") == "full"
    assert resolve_refresh_mode(incremental, "auto") == "incremental"
    assert resolve_refresh_mode(incremental, "merge") == "merge"


def test_preaggregation_refresh_accepts_auto():
    preagg = PreAggregation(name="rollup", measures=["revenue"])

    class Result:
        def fetchone(self):
            return (1,)

    class Connection:
        def __init__(self):
            self.statements = []

        def execute(self, sql):
            self.statements.append(sql)
            return Result()

    connection = Connection()

    result = preagg.refresh(connection, "SELECT 1", "rollup_table", mode="auto")

    assert result.mode == "full"
    assert connection.statements[:2] == [
        "DROP TABLE IF EXISTS rollup_table",
        "CREATE TABLE rollup_table AS SELECT 1",
    ]


def test_recommendation_application_is_idempotent_and_preserves_existing_definitions(tmp_path):
    model_file = tmp_path / "orders.yml"
    _write_model(
        model_file,
        preaggregations="""    pre_aggregations:
      - name: existing
        measures: [revenue]
""",
    )
    recommender = PreAggregationRecommender()

    first = apply_recommendations_to_yaml(tmp_path, [_recommendation()], recommender)
    second = apply_recommendations_to_yaml(tmp_path, [_recommendation()], recommender)

    assert first.added == 1
    assert second.added == 0
    assert second.skipped == 1
    contents = model_file.read_text()
    assert contents.count("name: by_status") == 1
    assert "name: existing" in contents


def test_recommendation_application_rejects_conflicting_name(tmp_path):
    _write_model(
        tmp_path / "orders.yml",
        preaggregations="""    pre_aggregations:
      - name: by_status
        measures: [revenue]
        dimensions: [different]
""",
    )

    with pytest.raises(PreAggregationTargetError, match="different definition"):
        apply_recommendations_to_yaml(
            tmp_path,
            [_recommendation()],
            PreAggregationRecommender(),
        )


def test_apply_rejects_edits_after_planning(tmp_path):
    path = tmp_path / "orders.yml"
    _write_model(path)
    edited = path.read_bytes().replace(b"sql: amount", b"sql: edited_amount")

    def recommendations():
        path.write_bytes(edited)
        yield _recommendation()

    with pytest.raises(PreAggregationTargetError, match="changed"):
        apply_recommendations_to_yaml(tmp_path, recommendations(), PreAggregationRecommender())
    assert path.read_bytes() == edited


def test_apply_rechecks_ambiguous_targets_after_planning(tmp_path):
    path = tmp_path / "orders.yml"
    _write_model(path)
    original = path.read_bytes()

    def recommendations():
        _write_model(tmp_path / "duplicate.yml")
        yield _recommendation()

    with pytest.raises(PreAggregationTargetError, match="changed"):
        apply_recommendations_to_yaml(tmp_path, recommendations(), PreAggregationRecommender())
    assert path.read_bytes() == original


def test_apply_ignores_conversion_stages_and_backups(tmp_path):
    from sqlctx.formats import _promotion_prefix

    directory = tmp_path / "models"
    directory.mkdir()
    _write_model(directory / "orders.yml")
    transaction = tmp_path / (_promotion_prefix(directory) + "interrupted")
    for folder in ("previous", "next"):
        (transaction / folder).mkdir(parents=True)
        _write_model(transaction / folder / "orders.yml")
    result = apply_recommendations_to_yaml(tmp_path, [_recommendation()], PreAggregationRecommender())
    assert result.changed_files == (directory / "orders.yml",)
    assert all("by_status" not in path.read_text() for path in transaction.rglob("*.yml"))


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory locks")
def test_apply_serializes_with_promotion_of_a_nested_parent(tmp_path, monkeypatch):
    import fcntl

    from sqlctx.core.preagg_management import _YamlWrite

    project = tmp_path / "group" / "project"
    folder = project / "nested" / "models"
    folder.mkdir(parents=True)
    _write_model(folder / "orders.yml")
    publish = _YamlWrite.publish

    def publish_while_protected(write):
        fd = os.open(project, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        publish(write)

    monkeypatch.setattr(_YamlWrite, "publish", publish_while_protected)
    assert apply_recommendations_to_yaml(tmp_path, [_recommendation()], PreAggregationRecommender()).added == 1


def test_apply_keeps_aliased_lists_on_other_models_unchanged(tmp_path):
    path = tmp_path / "models.yml"
    path.write_text(
        "models:\n  - name: orders\n    pre_aggregations: &shared []\n"
        "  - name: customers\n    pre_aggregations: *shared\n"
    )
    apply_recommendations_to_yaml(tmp_path, [_recommendation()], PreAggregationRecommender())
    orders, customers = yaml.safe_load(path.read_text())["models"]
    assert orders["pre_aggregations"][0]["name"] == "by_status"
    assert customers["pre_aggregations"] == []


def test_two_publishers_keep_both_recommendations_on_retry(tmp_path):
    path = tmp_path / "orders.yml"
    _write_model(path)
    planned = Barrier(2)

    def publish(name):
        def recommendations():
            planned.wait(timeout=5)
            yield _recommendation(name=name)

        try:
            apply_recommendations_to_yaml(tmp_path, recommendations(), PreAggregationRecommender())
        except PreAggregationTargetError as error:
            assert "changed" in str(error)
            apply_recommendations_to_yaml(tmp_path, [_recommendation(name=name)], PreAggregationRecommender())

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(publish, ["daily", "monthly"]))
    assert path.read_text().count("name: daily") == path.read_text().count("name: monthly") == 1


@pytest.mark.parametrize("fault", [OSError, KeyboardInterrupt])
@pytest.mark.parametrize("native", [False, True])
def test_apply_rolls_back_after_interrupted_second_publication(tmp_path, monkeypatch, fault, native):
    from sqlctx import _file_exchange

    paths = [tmp_path / "customers.yaml", tmp_path / "orders.yml"]
    for path in paths:
        _write_model(path, model=path.stem)
    before = [path.read_bytes() for path in paths]
    original_exchange = _file_exchange.exchange_paths
    original_replace = os.replace
    interrupted = False

    def interrupt_after_publish(source, target):
        nonlocal interrupted
        if native and not original_exchange(source, target):
            pytest.skip("native file exchange unavailable")
        if not native:
            original_replace(source, target)
        if target == paths[1] and not interrupted:
            interrupted = True
            raise fault("injected interruption")
        return True

    monkeypatch.setattr(_file_exchange, "exchange_paths", interrupt_after_publish if native else lambda *_: False)
    if not native:
        monkeypatch.setattr(os, "replace", interrupt_after_publish)
    with pytest.raises(fault, match="injected interruption"):
        apply_recommendations_to_yaml(tmp_path, [_recommendation(p.stem) for p in paths], PreAggregationRecommender())
    assert [path.read_bytes() for path in paths] == before
    assert not list(tmp_path.glob("*.tmp"))


def test_late_editor_save_survives_native_publication_race(tmp_path, monkeypatch):
    from sqlctx import _file_exchange

    path = tmp_path / "orders.yml"
    _write_model(path)
    edited = path.read_bytes().replace(b"sql: amount", b"sql: edited_amount")
    exchange = _file_exchange.exchange_paths

    def save_before_swap(source, target):
        monkeypatch.setattr(_file_exchange, "exchange_paths", exchange)
        path.write_bytes(edited)
        if not exchange(source, target):
            pytest.skip("native file exchange unavailable")
        return True

    monkeypatch.setattr(_file_exchange, "exchange_paths", save_before_swap)
    with pytest.raises(PreAggregationTargetError, match="changed"):
        apply_recommendations_to_yaml(tmp_path, [_recommendation()], PreAggregationRecommender())
    assert path.read_bytes() == edited


def test_editor_save_survives_native_rollback_race(tmp_path, monkeypatch):
    from sqlctx import _file_exchange

    path = tmp_path / "orders.yml"
    _write_model(path)
    edited = path.read_bytes().replace(b"sql: amount", b"sql: edited_amount")
    exchange = _file_exchange.exchange_paths
    calls = 0

    def interrupt_and_edit_during_rollback(source, target):
        nonlocal calls
        calls += 1
        if calls == 2:
            path.write_bytes(edited)
        if not exchange(source, target):
            pytest.skip("native file exchange unavailable")
        if calls == 1:
            raise OSError("publication interrupted")
        return True

    monkeypatch.setattr(_file_exchange, "exchange_paths", interrupt_and_edit_during_rollback)
    with pytest.raises(OSError, match="interrupted"):
        apply_recommendations_to_yaml(tmp_path, [_recommendation()], PreAggregationRecommender())
    assert path.read_bytes() == edited
    assert not list(tmp_path.glob("*.tmp"))


def test_apply_does_not_acknowledge_a_concurrent_overwrite(tmp_path, monkeypatch):
    from sqlctx.core.preagg_management import _YamlWrite

    path = tmp_path / "orders.yml"
    _write_model(path)
    edited = path.read_bytes().replace(b"sql: amount", b"sql: edited_amount")
    publish = _YamlWrite.publish

    def edit_after_publish(write):
        publish(write)
        path.write_bytes(edited)

    monkeypatch.setattr(_YamlWrite, "publish", edit_after_publish)
    with pytest.raises(PreAggregationTargetError, match="changed"):
        apply_recommendations_to_yaml(tmp_path, [_recommendation()], PreAggregationRecommender())
    assert path.read_bytes() == edited


def _exit_after_first_publication(directory, mode, published=None):
    from sqlctx import _file_exchange
    from sqlctx.core.preagg_management import _YamlWrite

    if mode == "fallback":
        _file_exchange.exchange_paths = lambda *_: False
    if mode == "late-edit":
        exchange = _file_exchange.exchange_paths

        def exit_after_exchange(source, target):
            target.write_bytes(target.read_bytes() + b"# late edit\n")
            os._exit(73 if exchange(source, target) else 74)

        _file_exchange.exchange_paths = exit_after_exchange

    publish = _YamlWrite.publish

    def publish_and_exit(write):
        publish(write)
        if published is not None:
            published.set()
            multiprocessing.Event().wait(timeout=30)
        os._exit(73)  # No context manager cleanup or exception handling.

    _YamlWrite.publish = publish_and_exit
    apply_recommendations_to_yaml(
        directory, [_recommendation("customers"), _recommendation()], PreAggregationRecommender()
    )


def _loaded_rollups(directory):
    layer = SemanticLayer(auto_register=False)
    try:
        load_from_directory(layer, directory)
        return {name: [agg.name for agg in model.pre_aggregations] for name, model in layer.graph.models.items()}
    finally:
        layer.adapter.close()


def test_snapshot_pins_both_files_if_apply_commits_during_parse(tmp_path, monkeypatch):
    for name in ("customers", "orders"):
        _write_model(tmp_path / f"{name}.yml", model=name)
    parse = SqlctxAdapter.parse

    def parse_and_commit(self, path):
        graph = parse(self, path)
        monkeypatch.setattr(SqlctxAdapter, "parse", parse)
        apply_recommendations_to_yaml(
            tmp_path, [_recommendation("customers"), _recommendation()], PreAggregationRecommender()
        )
        return graph

    monkeypatch.setattr(SqlctxAdapter, "parse", parse_and_commit)
    assert _loaded_rollups(tmp_path) == {"customers": [], "orders": []}
    assert _loaded_rollups(tmp_path) == {"customers": ["by_status"], "orders": ["by_status"]}


def test_invalid_journal_never_directs_recovery_writes(tmp_path):
    project = tmp_path / "models"
    project.mkdir()
    _write_model(project / "orders.yml")
    outside = tmp_path / "outside.yml"
    outside.write_text("preserve")
    files = [{"path": "../outside.yml", "original": "other", "rendered": "preserve"}]
    journal = project / ".sqlctx-apply.pending"
    journal.write_text(json.dumps({"version": 1, "files": files}))
    with pytest.raises(ValueError, match="Invalid recommendation journal"):
        _loaded_rollups(project)
    with pytest.raises(ValueError, match="Invalid recommendation journal"):
        apply_recommendations_to_yaml(project, [_recommendation()], PreAggregationRecommender())
    assert journal.exists()
    assert outside.read_text() == "preserve"


def test_killed_batch_hides_prefix_from_project_subtree_and_single_file_readers(tmp_path):
    for name in ("customers", "orders"):
        folder = tmp_path / name
        folder.mkdir()
        _write_model(folder / "model.yaml", model=name)
    first = tmp_path / "customers" / "model.yaml"
    context = multiprocessing.get_context("spawn")
    published = context.Event()
    child = context.Process(target=_exit_after_first_publication, args=(tmp_path, "normal", published))
    child.start()
    try:
        assert published.wait(timeout=20)
    finally:
        child.kill()
        child.join()
    assert b"by_status" in first.read_bytes()
    assert _loaded_rollups(tmp_path) == {"customers": [], "orders": []}
    assert _loaded_rollups(first.parent) == {"customers": []}
    assert not SqlctxAdapter().parse(first).models["customers"].pre_aggregations
    # Reads and dry runs leave the physical tree untouched.
    batch = [_recommendation("customers"), _recommendation()]
    assert apply_recommendations_to_yaml(tmp_path, batch, PreAggregationRecommender(), dry_run=True).added == 2
    assert b"by_status" in first.read_bytes()
    with pytest.raises(PreAggregationTargetError, match="interrupted"):
        apply_recommendations_to_yaml(tmp_path, batch[:1], PreAggregationRecommender())
    apply_recommendations_to_yaml(tmp_path, batch, PreAggregationRecommender())
    assert _loaded_rollups(tmp_path) == {"customers": ["by_status"], "orders": ["by_status"]}
    assert not (tmp_path / ".sqlctx-apply.pending").exists()


@pytest.mark.skipif(not os.getenv("SQLCTX_RUST_CLI"), reason="requires the freshly built Rust CLI")
def test_rust_reader_observes_python_commit_point(tmp_path):
    for model in ("customers", "orders"):
        _write_model(tmp_path / f"{model}.yml", model=model)
    child = multiprocessing.get_context("spawn").Process(
        target=_exit_after_first_publication, args=(tmp_path, "normal")
    )
    child.start()
    child.join(timeout=20)
    if child.is_alive():
        child.kill()
        child.join()
    assert child.exitcode == 73
    assert "by_status" in (tmp_path / "customers.yml").read_text()

    def materialize(model):
        return subprocess.run(
            [
                os.environ["SQLCTX_RUST_CLI"],
                "preagg",
                "materialize",
                "--models",
                str(tmp_path),
                "--model",
                model,
                "--name",
                "by_status",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )

    for model in ("customers", "orders"):
        result = materialize(model)
        assert result.returncode != 0 and "by_status" in result.stderr, result
    apply_recommendations_to_yaml(
        tmp_path, [_recommendation("customers"), _recommendation()], PreAggregationRecommender()
    )
    for model in ("customers", "orders"):
        result = materialize(model)
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("mode", ["normal", "fallback", "late-edit"])
def test_retry_after_first_file_published_preserves_intervening_edit(tmp_path, mode):
    for name in ("customers", "orders"):
        _write_model(tmp_path / f"{name}.yml", model=name)
    child = multiprocessing.get_context("spawn").Process(target=_exit_after_first_publication, args=(tmp_path, mode))
    child.start()
    child.join(timeout=20)
    if child.is_alive():
        child.kill()
        child.join()
    if child.exitcode == 74:
        pytest.skip("native file exchange unavailable")
    assert child.exitcode == 73
    first = tmp_path / "customers.yml"
    assert "by_status" in first.read_text()
    assert "by_status" not in (tmp_path / "orders.yml").read_text()
    if mode == "late-edit":
        with pytest.raises(PreAggregationTargetError, match="preserved file") as exc:
            apply_recommendations_to_yaml(tmp_path, [_recommendation("customers")], PreAggregationRecommender())
        saved = next(stage for stage in tmp_path.glob("*.tmp") if b"# late edit" in stage.read_bytes())
        assert str(saved) in str(exc.value)
        return
    edited = first.read_bytes().replace(b"sql: amount", b"sql: edited_amount")
    first.write_bytes(edited)
    with pytest.raises(ValueError, match="Interrupted recommendation"):
        _loaded_rollups(tmp_path)
    result = apply_recommendations_to_yaml(
        tmp_path, [_recommendation("customers"), _recommendation()], PreAggregationRecommender()
    )
    assert first.read_bytes() == edited
    assert result.added == result.skipped == 1
    assert result.changed_files == (tmp_path / "orders.yml",)
    assert not list(tmp_path.glob("*.tmp"))


def test_recommendation_application_rejects_duplicate_model_definitions(tmp_path):
    _write_model(tmp_path / "one.yml")
    _write_model(tmp_path / "two.yml")

    with pytest.raises(PreAggregationTargetError, match="defined more than once"):
        apply_recommendations_to_yaml(
            tmp_path,
            [_recommendation()],
            PreAggregationRecommender(),
        )


def test_target_resolution_requires_model_for_duplicate_preaggregation_names():
    class Model:
        def __init__(self):
            self.pre_aggregations = [PreAggregation(name="daily", measures=["count"])]

    with pytest.raises(PreAggregationTargetError, match="ambiguous"):
        resolve_preaggregation_targets({"orders": Model(), "users": Model()}, preagg_name="daily")

    targets = resolve_preaggregation_targets(
        {"orders": Model(), "users": Model()},
        model_name="orders",
        preagg_name="daily",
    )
    assert [(name, preagg.name) for name, _, preagg in targets] == [("orders", "daily")]
