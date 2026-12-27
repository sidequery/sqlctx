"""Regression tests for TMDL deep-review fixes."""

from __future__ import annotations

import pytest

from sqlctx import Model, SecurityPolicy
from sqlctx.adapters.tmdl import (
    TMDLAdapter,
    _format_column_ref,
    _is_simple_identifier,
    _match_single_function,
    _parse_dax_column_ref,
)
from sqlctx.core.semantic_graph import SemanticGraph


def test_bare_boolean_properties_terminate_multiline_dax_blocks(tmp_path):
    """Bare isHidden / isKey after a multi-line DAX block must be parsed as properties, not DAX."""
    tmdl_file = tmp_path / "Sales.tmdl"
    tmdl_file.write_text(
        "table Sales\n"
        "    column Id\n"
        "        dataType: int64\n"
        "        sourceColumn: id\n"
        "        isKey\n"
        "    column Amount\n"
        "        dataType: double\n"
        "        sourceColumn: amount\n"
        "    measure 'Hidden Total' =\n"
        "        SUM(\n"
        "            Sales[Amount]\n"
        "        )\n"
        "        isHidden\n"
        "        formatString: #,0\n"
    )
    graph = TMDLAdapter().parse(tmdl_file)
    sales = graph.get_model("Sales")
    metric = sales.get_metric("Hidden Total")
    assert metric is not None
    assert metric.public is False
    assert "isHidden" not in (metric.dax or "")


def test_tmdl_column_ref_formatting_parsing_and_helpers():
    """Column refs use unquoted brackets with ]] escape, quote-aware function match, and non-digit simple ids."""
    assert _format_column_ref("Orders", "Customer ID") == "Orders[Customer ID]"
    assert _format_column_ref("Sales Data", "Margin [%]") == "'Sales Data'[Margin [%]]]"
    assert _parse_dax_column_ref("'Sales Data'[Margin [%]]]") == ("Sales Data", "Margin [%]")
    assert _match_single_function("SUM('Sales ) 1'[Amount])") == ("SUM", "'Sales ) 1'[Amount]")
    assert _is_simple_identifier("2024_Sales") is False
    assert _is_simple_identifier("Sales_2024") is True


def test_tmdl_export_rejects_security_and_rglob_blocks_symlink_escape(tmp_path):
    """TMDL export rejects model.security and directory rglob skips symlinks escaping root."""
    g = SemanticGraph()
    g.add_model(
        Model(
            name="Sales",
            table="sales",
            primary_key="id",
            security=SecurityPolicy(row_filters=["tenant = 'a'"]),
        )
    )
    with pytest.raises(ValueError, match="security"):
        TMDLAdapter().export(g, tmp_path / "out.tmdl")

    outside = tmp_path / "secret.tmdl"
    outside.write_text("table Secret\n    column Id\n        dataType: int64\n        sourceColumn: id\n")
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "Sales.tmdl").write_text("table Sales\n    column Id\n        dataType: int64\n        sourceColumn: id\n")
    (proj / "Escape.tmdl").symlink_to(outside)

    parsed = TMDLAdapter().parse(proj)
    assert "Sales" in parsed.models
    assert "Secret" not in parsed.models


def test_boolean_property_name_can_be_returned_variable(tmp_path):
    source = tmp_path / "sales.tmdl"
    source.write_text(
        "table Sales\n"
        "    column Id\n        dataType: int64\n"
        "    measure Visible =\n"
        "        VAR isHidden = TRUE()\n"
        "        RETURN // property-shaped value\n"
        "        isHidden\n"
        "    measure Hidden =\n"
        "        VAR isActive = TRUE()\n"
        "        RETURN\n"
        "        isActive\n"
        "        isHidden\n"
    )
    sales = TMDLAdapter().parse(source).get_model("Sales")
    assert sales.get_metric("Visible").public
    assert sales.get_metric("Visible").dax.rstrip().endswith("isHidden")
    assert not sales.get_metric("Hidden").public
    assert sales.get_metric("Hidden").dax.rstrip().endswith("isActive")
