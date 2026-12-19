"""Run every independent physical SQL family with only the native engine."""

import pytest

from sqlctx import SemanticLayer
from sqlctx.runtime import authoring_engine
from tests.semantic_conformance.differential.generator import (
    INTERACTION_FAMILIES,
    REFERENCE_FAMILIES,
    generate_interaction_case,
    generate_reference_case,
)
from tests.semantic_conformance.differential.harness import DifferentialRunner, make_graph, rows_equal

pytest.importorskip("sqlctx_rs")


@pytest.mark.parametrize("family", REFERENCE_FAMILIES + INTERACTION_FAMILIES)
def test_native_against_physical_sql(family):
    if family in INTERACTION_FAMILIES:
        case = generate_interaction_case(20261226, INTERACTION_FAMILIES.index(family))
    else:
        case = generate_reference_case(20261226, REFERENCE_FAMILIES.index(family))
    runner = DifferentialRunner()
    try:
        runner._load(case)
        layer = SemanticLayer(connection=runner.adapter, engine="rust", fallback=False, auto_register=False)
        with authoring_engine("rust"):
            layer.graph = make_graph(case)
        reference = runner.adapter.execute(case.reference_sql)
        columns = [entry[0] for entry in reference.description]
        rows = reference.fetchall()
        result = layer.query(**case.query, user_attributes=case.user_attributes)
        assert layer.last_engine_selection == {"engine": "rust", "reason": None}
        assert [entry[0] for entry in result.description] == columns
        assert rows_equal(result.fetchall(), rows, ordered=case.ordered)
    finally:
        runner.close()
