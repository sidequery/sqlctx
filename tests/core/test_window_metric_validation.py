"""Unaggregated SQL window metrics must pass the same validation in each engine."""

import pytest

from sqlctx import Metric, Model, SemanticLayer
from sqlctx.validation import ModelValidationError


@pytest.mark.parametrize("engine", ["python", "rust", "auto"])
@pytest.mark.parametrize(
    ("function", "expected"),
    [
        ("rank()", [1, 2]),
        ("dense_rank()", [1, 2]),
        ("percent_rank()", [0, 1]),
        ("cume_dist()", [0.5, 1]),
        ("ntile(2)", [1, 2]),
        ("lag(amount, 1, 0)", [0, 1]),
        ("lead(amount, 1, 0)", [0, 2]),
        ("first_value(amount)", [1, 1]),
        ("last_value(amount)", [1, 2]),
        ("nth_value(amount, 1)", [1, 1]),
    ],
)
def test_inline_window_metric(engine, function, expected):
    if engine != "python":
        pytest.importorskip("sqlctx_rs")
    with SemanticLayer(engine=engine, auto_register=False) as layer:
        Model(
            name="orders",
            sql="select * from (values (1, 1.0), (2, 2.0)) t(id, amount)",
            primary_key="id",
            metrics=[Metric(name="total", sql=f"{function} over (order by amount)")],
        )
        query = layer.compile(metrics=["orders.total"])
        assert layer.last_engine_selection == {"engine": "rust" if engine == "auto" else engine, "reason": None}
        assert sorted(value for (value,) in layer.adapter.execute(query).fetchall()) == expected


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_over_clause_does_not_make_a_scalar_function_a_measure(engine):
    if engine == "rust":
        pytest.importorskip("sqlctx_rs")
    with SemanticLayer(engine=engine, auto_register=False):
        with pytest.raises(ModelValidationError, match="invalid aggregation"):
            Model(
                name="orders",
                table="orders",
                primary_key="id",
                metrics=[Metric(name="total", sql="abs(amount) over (order by amount)")],
            )
