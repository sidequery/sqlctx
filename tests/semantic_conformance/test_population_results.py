"""Result-level filters, ordering and live planning for specialized populations."""

import pytest

from sqlctx import Dimension, Model, Relationship, Segment
from tests.semantic_conformance import test_cohort_parity as cohort
from tests.semantic_conformance import test_conversion_parity as conversion
from tests.semantic_conformance import test_multistep_conversion_parity as multistep
from tests.semantic_conformance import test_retention_parity as retention
from tests.semantic_conformance import test_snapshot_parity as snapshot

cohort_layer = cohort.layer
conversion_layer = conversion.layer
multistep_layer = multistep.layer
retention_layer = retention.layer
snapshot_layer = snapshot.layer


@pytest.mark.parametrize(
    "filters,expected",
    [
        (["snapshots.closing > 90"], [("A", 170, 6)]),
        (["snapshots.activity > 10"], [("C", None, 13)]),
        (["snapshots.day < '2024-02-01'", "snapshots.closing > 100"], [("A", 150, 3)]),
        (["snapshots.day < '2024-02-01' AND snapshots.closing > 100"], [("A", 150, 3)]),
        (["snapshots.closing IS NULL"], [("C", None, 13), ("D", None, 8)]),
    ],
)
def test_snapshot_result_filters_follow_selection_and_aggregation(snapshot_layer, filters, expected):
    assert (
        snapshot.result(
            snapshot_layer,
            metrics=["snapshots.closing", "snapshots.activity"],
            dimensions=["snapshots.account"],
            filters=filters,
            order_by=["snapshots.account"],
        )
        == expected
    )


def test_snapshot_aliases_apply_after_partitioning_and_filtering(snapshot_layer):
    sql = snapshot_layer.compile(
        metrics=["snapshots.closing"],
        dimensions=["snapshots.account"],
        filters=["snapshots.closing > 70"],
        aliases={"snapshots.closing": "Balance", "snapshots.account": "Client"},
        order_by=["snapshots.account"],
        user_attributes={"tenant": 1},
    )
    cursor = snapshot_layer.adapter.execute(sql)
    assert [column[0] for column in cursor.description] == ["Client", "Balance"]
    assert cursor.fetchall() == [("A", 170), ("B", 80)]


def test_cohort_physical_grouping_and_qualified_entity(cohort_layer):
    metric = cohort.cohort_metric(cohort_layer)
    metric.entity = "events.user_id"
    metric.entity_dimensions = ["tenant"]
    assert cohort.result(cohort_layer, order_by=['"events"."qualified" DESC']) == (["tenant", "qualified"], [(1, 3)])


@pytest.mark.parametrize("name", ["usa", "events.usa"])
def test_cohort_named_filter_applies_segment_to_source_rows(cohort_layer, name):
    cohort_layer.graph.models["events"].segments = [Segment(name="usa", sql="region = 'US'")]
    assert cohort.result(cohort_layer, filters=[name]) == (["qualified"], [(1,)])


def test_conversion_window_without_unit_defaults_to_days(conversion_layer):
    conversion_layer.graph.models["events"].get_metric("converted").conversion_window = "1"
    assert conversion.result(conversion_layer, dimensions=["events.channel"], order_by=['"events"."channel" DESC']) == [
        ("b", 0.0),
        ("a", 0.25),
    ]


def test_conversion_grouping_binds_literal_dimension_name(conversion_layer):
    conversion_layer.graph.models["events"].dimensions.append(
        Dimension(name="Acquisition Channel", type="categorical", sql="channel")
    )
    sql = conversion_layer.compile(
        metrics=["events.converted"],
        dimensions=["events.Acquisition Channel"],
        order_by=['"events"."Acquisition Channel" DESC NULLS LAST'],
        user_attributes={"tenant": 1},
    )
    cursor = conversion_layer.adapter.execute(sql)
    assert [column[0] for column in cursor.description] == ["Acquisition Channel", "converted"]
    assert cursor.fetchall() == [("b", 0.5), ("a", 0.25)]


def test_multistep_quoted_order_preserves_null_placement(multistep_layer):
    assert multistep.result(
        multistep_layer, dimensions=["events.region"], order_by=['"events"."region" DESC NULLS FIRST'], limit=1
    ) == (["region", *multistep.COLUMNS], [(None, 1, 1, 1, 0, 0)])


def test_retention_orders_by_quoted_fixed_output(retention_layer):
    assert retention.result(retention_layer, order_by=['"events"."cohort_date" DESC'], limit=1) == (
        retention.DAY_COLUMNS,
        [("2024-01-02", 2, 1, 1, 100.0)],
    )


def test_snapshot_rollup_request_keeps_live_selection(snapshot_layer):
    snapshot_layer.graph.models["snapshots"].security = None
    assert snapshot.result(snapshot_layer, metrics=["snapshots.closing"], use_preaggregations=True) == [(1079,)]


@pytest.mark.parametrize("kind", ["one_to_one", "one_to_many"])
def test_snapshot_selection_uses_the_permitted_join_direction(snapshot_layer, kind):
    snapshot_layer.add_model(
        Model(
            name="annotations",
            table="marks",
            primary_key="id",
            dimensions=[Dimension(name="label", type="categorical")],
            relationships=[
                Relationship(
                    name="snapshots", type=kind, foreign_key="id", primary_key="id", metadata={"reversible": False}
                )
            ],
        )
    )
    snapshot_layer.adapter.execute(
        "create table marks as select id, 'tagged' as label from snapshot_rows where id in (1, 2, 4, 5)"
    )
    # Only A's January snapshots and both B snapshots are tagged. The directed
    # population excludes A's February balance before selecting each latest row.
    assert snapshot.result(snapshot_layer, metrics=["snapshots.closing"], dimensions=["annotations.label"]) == [
        ("tagged", 230)
    ]


def test_cohort_rollup_request_keeps_inner_population(cohort_layer):
    cohort_layer.graph.models["events"].security = None
    assert cohort.result(cohort_layer, use_preaggregations=True) == (["qualified"], [(5,)])


def test_conversion_rollup_request_keeps_individual_events(conversion_layer):
    conversion_layer.graph.models["events"].security = None
    assert conversion.result(conversion_layer, use_preaggregations=True)[0][0] == pytest.approx(4 / 7)


def test_multistep_rollup_request_keeps_individual_events(multistep_layer):
    multistep_layer.graph.models["events"].security = None
    assert multistep.result(multistep_layer, use_preaggregations=True) == (multistep.COLUMNS, [(7, 7, 5, 4, 4)])


def test_ungrouped_snapshots_project_all_authorized_source_rows(snapshot_layer):
    rows = snapshot.result(snapshot_layer, metrics=["snapshots.closing"], ungrouped=True)
    assert rows.count((None,)) == 1
    assert sorted(value for (value,) in rows if value is not None) == [30, 50, 80, 100, 150, 170, 900]


def test_ungrouped_cohort_retains_its_grouped_entity_contract(cohort_layer):
    assert cohort.result(cohort_layer, ungrouped=True) == (["qualified"], [(3,)])


def test_ungrouped_conversion_retains_its_distinct_entity_contract(conversion_layer):
    assert conversion.result(conversion_layer, ungrouped=True)[0][0] == pytest.approx(2 / 6)


def test_ungrouped_multistep_retains_its_sequential_entity_contract(multistep_layer):
    assert multistep.result(multistep_layer, ungrouped=True) == (multistep.COLUMNS, [(6, 6, 3, 2, 2)])


def test_ungrouped_retention_retains_its_fixed_projection(retention_layer):
    assert retention.result(retention_layer, ungrouped=True) == (retention.DAY_COLUMNS, retention.DAY_ROWS)
