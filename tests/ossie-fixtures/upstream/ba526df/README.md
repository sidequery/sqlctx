# Apache Ossie query compliance fixtures

The [Apache Ossie snapshot at ba526df64bb16ef8e18f72e4f60b20366a0f7572](https://github.com/apache/ossie/tree/ba526df64bb16ef8e18f72e4f60b20366a0f7572)
supplies the unmodified `compliance/query` and `compliance/wide_table` directories,
`LICENSE` and `NOTICE`. Their SHA-256 digests are recorded in
[`compliance/SHA256SUMS`](compliance/SHA256SUMS). Verify the snapshot offline
from this directory with `shasum -a 256 -c compliance/SHA256SUMS`.

[`test_ossie_upstream_host.py`](../../../../sqlctx-duckdb/test/test_ossie_upstream_host.py)
loads the physical data and models in DuckDB and runs every assertion through
the loaded SQLCtx extension. It submits 55 Layer 2 statements with the authored
model qualifiers and 53 Layer 3 requests with the original JSON. The SQL
expansions in the answer blocks are illustrative. The test compares the
recorded result tables and checks semantic errors, including Layer 3 error
precedence. All four scripts marked `skip` for Apache's reference expander
are exercised here.

Set `SQLCTX_DUCKDB_EXTENSION` to the built extension. From the repository root
with a matching DuckDB Python wheel and pytest, run
`uv run pytest -o addopts= sqlctx-duckdb/test/test_ossie_upstream_host.py`.
The tests use only local files.

When updating the pin, copy both trees and the license files from the same
revision. Recompute the manifest, update its digest and review the script
commands and expected counts in the host test.
