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
It also verifies the checksums of both upstream Ossie TPC-DS examples. The
0.1.1 example must fail validation because its keys reference an undeclared
field. The test adds that field to a temporary copy and loads the 0.3.0.dev0
example unchanged. It queries both models against seeded physical tables and
repeats the queries after a read-only reopen. Provenance and licenses live beside the
fixtures under `tests/ossie-fixtures/upstream/{faf5810,d27a6be}`; CI needs no network.

`test_prepared_catalog_host.py` checks rebinding of prepared reads and writes
across active model changes and rollback. Its two-connection snapshot test
requires the Python `duckdb` wheel matching the extension version.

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

## Lake definition-store transactions

The DuckDB 2.0.1 host tests use independent CLI processes for a private
write, a competing commit and a fresh read. They check guard rollback,
visibility of staged changes, stale snapshots, and simultaneous first writes.
DuckLake uses SQLite WAL metadata with both inline and Parquet storage.
CI also sets `SQLCTX_DUCKLAKE_POSTGRES_TEST=1` to repeat the same checks
with PostgreSQL metadata. This starts a disposable PostgreSQL 17 Docker
container on a random loopback port and creates one database per case.
The tests check the actual storage mode through `ducklake_list_files`.
Set `SQLCTX_DUCKDB_BINARY` and `SQLCTX_DUCKDB_EXTENSION` to the matching build.

```sh
"$SQLCTX_DUCKDB_BINARY" -no-init -bail :memory: -c 'install sqlite_scanner; install postgres_scanner; install ducklake;'
SQLCTX_DUCKLAKE_POSTGRES_TEST=1 uv run --no-project --python 3.12 --with pytest pytest -q -o addopts= \
  sqlctx-duckdb/test/test_ducklake_definition_host.py
```

The Iceberg tests also exercise [bootstrap recovery](../../formal/DefinitionBootstrap.tla).
An interrupted first writer can leave a visible empty table without a guard.
A new view write on that empty table stages the guard and definition in the
same Iceberg transaction. The REST catalog must reject a commit if the
expected branch snapshot changed, including when another transaction
created the first snapshot. These tests cover both commit orders with a
live creator or two recovery writers, rollback and process loss. Manual
guard insertion from a stale observation can still corrupt the table.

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

DuckDB 2.0.1 CI runs the entire [Yardstick measure suite](https://github.com/sidequery/yardstick/tree/d81ac62cbf101b2dffb025279ffdeec5edea3764/test)
against the same extension build used for semantic models. The 125 SQLLogicTest
files contain 2,200 statements and 2,245 queries. Two Python modules add 19
unittest cases. CI reads the checkout revision from [the inventory](yardstick_upstream.json),
which pins each artifact's SHA-256 hash, including the grammar helper,
differential runner and replay guide.
Missing, modified, additional, or skipped tests fail the gate.

`scripts/yardstick_upstream.py prepare` verifies both checkouts, then changes only
DuckDB's native SQLLogicTest runner to resolve `require yardstick` to `sqlctx`.
All SQL and expected results remain byte-identical. Each file runs in a separate
process. DuckDB handles sorting, errors, hashes and connection lifetimes.
A failure in one file does not prevent later files from running. Native
events supply pass, failure and skip counts.

The Python cases use the matching DuckDB CLI with `YARDSTICK_EXTENSION`
pointing to the SQLCtx binary. Fifteen cases exercise cross-process persistence,
read-only attachments, transactions, prepared parameters, EXPLAIN, temporary
and schema shadowing, CTE source binding, schema changes and writer guards.
Four more exercise seeded comparisons with ordinary DuckDB SQL, replay,
failure reduction and batch isolation. The SQL and Python definition-store
tests use a real DuckLake extension.
The combined-grammar test also loads the upstream test-only grammar helper.

To reproduce, check out the pinned revision of `sidequery/yardstick` at
`/path/to/pinned-yardstick`. Run these commands from the project root.

```sh
duckdb_dir=$(sqlctx-duckdb/scripts/build_dir.sh)
DUCKDB_VERSION=v2.0.1 make -C sqlctx-duckdb deps
uv run --no-project sqlctx-duckdb/scripts/yardstick_upstream.py prepare \
  --upstream /path/to/pinned-yardstick --duckdb-source "$duckdb_dir/duckdb"
SQLCTX_YARDSTICK_FIXTURES=/path/to/pinned-yardstick \
  EXTRA_EXTENSION_CONFIGS="$PWD/sqlctx-duckdb/test/yardstick_grammar/extension_config.cmake" \
  DUCKDB_VERSION=v2.0.1 make -C sqlctx-duckdb
uv run --no-project sqlctx-duckdb/scripts/yardstick_upstream.py run \
  --upstream /path/to/pinned-yardstick \
  --runner "$duckdb_dir/build/release/test/unittest" \
  --runner-repository "$duckdb_dir/build/release/repository" \
  --binary "$duckdb_dir/build/release/duckdb" \
  --extension "$duckdb_dir/build/release/extension/sqlctx/sqlctx.duckdb_extension" \
  --grammar-extension "$duckdb_dir/build/release/extension/yardstick_test_grammar/yardstick_test_grammar.duckdb_extension" \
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
