"""Run the registry example against the locally built SQLCtx binary."""

from decimal import Decimal
from pathlib import Path

import yaml
from test_catalog_host import execute


def test_registry_example_uses_one_extension_for_measures_and_models():
    template = Path(__file__).resolve().parents[1] / "community/description.yml.in"
    descriptor = yaml.safe_load(template.read_text().replace("@COMMIT@", "local"))
    # The host fixture loads this build instead of installing the public release.
    install, load, example = descriptor["docs"]["hello_world"].split(";", 2)
    assert install.strip() == "INSTALL sqlctx FROM community"
    assert load.strip() == "LOAD sqlctx"
    results = execute(example, setup="")
    assert [{"region": "EU", "aov": 450}, {"region": "US", "aov": 150}] in results
    assert [{"overall_aov": 250}] in results
    # The shell serializes DECIMAL values as JSON strings on DuckDB 2.
    sales = next(rows for rows in results if rows and "revenue" in rows[0])
    assert [(row["region"], Decimal(str(row["revenue"]))) for row in sales] == [("EU", 450), ("US", 300)]
