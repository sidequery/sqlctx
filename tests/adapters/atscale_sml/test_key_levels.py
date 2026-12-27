import pytest
import yaml

from sqlctx import Dimension, Model
from sqlctx.adapters.atscale_sml import AtScaleSMLAdapter
from sqlctx.core.relationship import Relationship
from sqlctx.core.semantic_graph import SemanticGraph


def test_ordered_keys_and_reverse_fk_survive_export(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="customers",
            table="customers",
            primary_key="id",
            dimensions=[Dimension(name="id", type="numeric")],
            relationships=[
                Relationship(name="orders", type="one_to_many", foreign_key="customer_id", primary_key="id")
            ],
        )
    )
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            dimensions=[Dimension(name="id", type="numeric")],
            relationships=[
                Relationship(
                    name="customers",
                    type="many_to_one",
                    foreign_key=["tenant_id", "cust_id"],
                    primary_key=["tenant_id", "id"],
                )
            ],
        )
    )
    adapter = AtScaleSMLAdapter()
    adapter.export(graph, tmp_path)
    restored = adapter.parse(tmp_path)
    forward = restored.models["orders"].relationships[0]
    assert (forward.type, forward.foreign_key, forward.primary_key) == (
        "many_to_one",
        ["tenant_id", "cust_id"],
        ["tenant_id", "id"],
    )
    reverse = restored.models["customers"].relationships[0]
    assert (reverse.type, reverse.primary_key, reverse.foreign_key) == ("one_to_many", "id", "customer_id")
    assert restored.models["orders"].primary_key == restored.models["customers"].primary_key == "id"


def test_composite_key_level_does_not_reuse_same_named_dimension(tmp_path):
    graph = SemanticGraph()
    graph.add_model(
        Model(
            name="customers",
            table="customers",
            primary_key=["tenant", "id"],
            dimensions=[Dimension(name="tenant__id", sql="other", type="numeric")],
        )
    )
    graph.add_model(
        Model(
            name="orders",
            table="orders",
            primary_key="id",
            relationships=[Relationship(name="customers", type="many_to_one", foreign_key=["tenant", "buyer"])],
        )
    )
    adapter = AtScaleSMLAdapter()
    adapter.export(graph, tmp_path)
    restored = adapter.parse(tmp_path)
    assert restored.models["customers"].primary_key == ["tenant", "id"]
    assert restored.models["customers"].get_dimension("tenant__id").sql == "other"
    assert restored.models["orders"].relationships[0].primary_key == ["tenant", "id"]


@pytest.mark.parametrize("quantile", ["p0", "p100", "p999"])
def test_invalid_named_percentile_is_not_a_median(tmp_path, quantile):
    source = tmp_path / "metric.yml"
    source.write_text(
        yaml.safe_dump(
            {
                "object_type": "metric",
                "unique_name": "cutoff",
                "dataset": "orders",
                "column": "amount",
                "calculation_method": "percentile",
                "named_quantiles": quantile,
            }
        )
    )
    with pytest.raises(ValueError, match=f"Invalid AtScale named_quantiles '{quantile}'"):
        AtScaleSMLAdapter().parse(source)
