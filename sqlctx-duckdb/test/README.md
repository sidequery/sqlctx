# Testing this extension

The `sql` directory contains executable DuckDB SQLLogicTests for semantic queries,
definitions, native contracts, routing, transactions, restart and legacy migration.

The root makefile contains targets to build and run all of these tests. To run the SQLLogicTests:
```bash
make test
```
or
```bash
make test_debug
```

For DuckDB 2.0.1, use `SQLCTX_NATIVE_PEG=1 make test`. Its native
grammar suite explicitly disables parser overrides before executing custom syntax.
The same suite is skipped on DuckDB 1.5.6.

Run `test_semantic_input_host.py` with `uv run` and set `SQLCTX_DUCKDB_BINARY`
and `SQLCTX_DUCKDB_EXTENSION` to the freshly built artifacts. These tests execute
returned SQL and check policy isolation and invalid arguments. See the main README
for the complete invocation.

`test_catalog_host.py` uses the same environment variables and verifies
SHOW/DESCRIBE metadata, compatible dimensions, native SELECT, prepared reads,
transaction rollback, and export/import across restart and read-only connections.
It also imports unchanged, checksum-pinned upstream Ossie 0.1.1 and 0.3.0.dev0
TPC-DS files, queries their metrics against seeded physical tables, and repeats
the results after a read-only reopen. Provenance and licenses live beside the
fixtures under `tests/ossie-fixtures/upstream/{faf5810,d27a6be}`; CI needs no network.

`test_ossie_upstream_host.py` verifies the checksums of the Apache `ba526df`
fixtures and executes the original Layer 2 SQL and Layer 3 JSON. Run it with
the matching DuckDB Python wheel and `SQLCTX_DUCKDB_EXTENSION` set to the
built binary. It checks the rows, column positions, duplicate names and
required errors, including four cases skipped by the upstream expander.

`test_native_fixtures_host.py` runs the shared native manifest through the
loaded extension. It checks 32 structured results and 30 corresponding
`SEMANTIC SELECT` queries. Retention and selected table calculations use
the structured interface. `test_native_population_host.py` and `test_temporal_host.py`
compare semantic results with independent SQL over the same source rows.

`test_client_routing_host.py` additionally requires the Python `duckdb` wheel
matching the built host version. It exercises `con.sql().show()` and fetches,
relation composition, parameters, physical-name collisions, transaction rollback,
persisted views with parser settings, duplicate output labels, and CLI agent mode.

`test_duckflight_host.py` runs the SQL through an authenticated DuckFlight
PostgreSQL listener using psycopg. Set `DUCKFLIGHT_EXTENSION` as well as the two
sqlctx host variables. It checks ordinary and prepared semantic SELECT,
bound predicates, result metadata, discovery, and definition transactions.

`test_release_workflow.py` exercises the release input allowlist without building
or publishing artifacts.

## Iceberg definition-store reopen

The SQLCtx-specific Iceberg reopen test runs independently of the upstream suite.
It starts an Apache Iceberg REST catalog with a disposable warehouse. One DuckDB
process writes the orders and measure definition to Iceberg and exits. A second
process loads SQLCtx, reattaches the catalog and checks the stored definition,
regional averages and overall average. The fixture uses a local warehouse with
`STAGE_CREATE_TABLES false` so the REST catalog creates the metadata directory
before DuckDB writes the first manifest.

From the repository root, with Docker available and `SQLCTX_DUCKDB_BINARY` and
`SQLCTX_DUCKDB_EXTENSION` pointing at the 2.0.1 build:

```sh
"$SQLCTX_DUCKDB_BINARY" -no-init -bail :memory: -c 'install httpfs; install avro; install iceberg;'
sqlctx-duckdb/test/iceberg/run-with-catalog.sh \
  uv run --no-project --python 3.12 --with pytest pytest -q -o addopts= \
    sqlctx-duckdb/test/test_iceberg_reopen_host.py
```

## Unchanged upstream Yardstick gate

DuckDB 2.0.1 CI also runs every test artifact from Yardstick commit
`2b1318402b6be22b6417de5c83523f4b558c621f`: 36 SQLLogicTest files with
1,681 statement/query records and one Python file with 12 unittest methods.
`yardstick_upstream.json` pins the complete file set and SHA-256 hashes, including
the upstream grammar helper source. Missing, modified, additional, or skipped
tests fail the gate.

`scripts/yardstick_upstream.py prepare` verifies that inventory and changes only
DuckDB's native SQLLogicTest runner's `REQUIRE yardstick` subject to `sqlctx`.
SQL, expected results, test settings, and fixture files remain byte-identical.
The runner still evaluates record types, sorting, errors, hashes and connection
lifetimes itself. Each file runs in a separate native invocation; a failed file
does not prevent later files from running. Native events supply actual pass,
failure and skip counts. Records after a failure are reported as not reached.

The Python file runs unchanged through unittest against the matching CLI with
`YARDSTICK_EXTENSION` bound to SQLCtx. Its twelve cases exercise cross-process
definition-store persistence, read-only attachments, transactions, prepared
parameters, EXPLAIN, temporary/schema shadowing, CTE source binding and writer
guards. Its final storage case loads real DuckLake. The combined-grammar SLT
loads the real upstream test-only grammar helper; neither case loads Yardstick's
measure implementation.

To reproduce, obtain the pinned upstream checkout, then prepare and build:

```sh
uv run --no-project sqlctx-duckdb/scripts/yardstick_upstream.py prepare \
  --upstream /path/to/pinned-yardstick --duckdb-source sqlctx-duckdb/duckdb
SQLCTX_YARDSTICK_FIXTURES=/path/to/pinned-yardstick \
  EXTRA_EXTENSION_CONFIGS="$PWD/sqlctx-duckdb/test/yardstick_grammar/extension_config.cmake" \
  DUCKDB_VERSION=v2.0.1 make -C sqlctx-duckdb
uv run --no-project sqlctx-duckdb/scripts/yardstick_upstream.py run \
  --upstream /path/to/pinned-yardstick \
  --runner sqlctx-duckdb/build/release/test/unittest \
  --runner-repository sqlctx-duckdb/build/release/repository \
  --binary sqlctx-duckdb/build/release/duckdb \
  --extension sqlctx-duckdb/build/release/extension/sqlctx/sqlctx.duckdb_extension \
  --grammar-extension sqlctx-duckdb/build/release/extension/yardstick_test_grammar/yardstick_test_grammar.duckdb_extension \
  --ducklake-extension /path/to/matching/ducklake.duckdb_extension \
  --output-dir /path/to/task-results
```

The output directory contains every native/unittest diagnostic log and
`summary.json`, including the exact first failing record and unexecuted count
for each SQLLogicTest. The gate passes only when every SQL record and Python
test passes with zero skips.

## Catalog benchmark

From the repository root, run the same DuckDB shell with each extension binary.
The benchmark checks result values, field names, types and ordering before timing.

```sh
uv run --no-project sqlctx-duckdb/scripts/benchmark_catalog.py --binary /path/to/duckdb --extension /path/to/sqlctx.duckdb_extension
```

On macOS ARM64 with DuckDB 2.0.1, 25 models shared a 1,000-row table. Each
model declared one dimension and eight decimal sum metrics. The table gives
median wall time across seven samples after two warmups. The baseline extension
had SHA-256 prefix `ca6127873395`.

| Query | Baseline | With deferred metadata binding |
|---|---:|---:|
| List 25 semantic views | 912 ms | 4 ms |
| Read one model's nine names and types | 860 ms | 19 ms |
| Read those column names alone | 844 ms | 5 ms |
| Show one model's eight metrics | 34 ms | 14 ms |
| Query one semantic metric | 4 ms | 5 ms |

For ordinary SQL with the extension loaded, median CPU time fell from 0.978
to 0.250 ms for `select 42` and from 1.096 to 0.336 ms for the physical
aggregate. The same shell without the extension used 0.067 and 0.116 ms
respectively in the latter run.
