# Semantic compiler conformance

`fixtures/native/*.yml`, `fixtures/cube.yml`, and `fixtures/ossie.yml` are independently authored source
inputs. `fixtures/seed.sql` supplies deliberately small synthetic data; these are
not production datasets. `fixtures/cases.yml` specifies expected columns and
rows independently of either compiler. Its error cases require compile-time
rejection with a specific exception and diagnostic.

`test_reference.py` loads the source adapter into the semantic layer,
compiles the structured query, and executes generated SQL in DuckDB. It checks
the database's actual output column names as well as row values. Each case gets
a fresh layer and connection. `test_cli.py` checks the supported single-query
join rewrite through the CLI for both source formats and executes the output.
The Ossie case uses schema-validated source parsing and lowering, verifies the
complete aggregate expression survives the handoff, and checks its independent
result using the same compiler parameters.

Run with `uv run pytest --no-cov -q tests/semantic_conformance`.

## Application workloads

`test_workloads.py` discovers `fixtures/workloads/*.yml`. Both engines execute
each supplied structured request and semantic SQL statement with fallback
disabled. Each route gets a fresh layer. Within that route, named data changes
run in sequence on the same connection so repeated queries also exercise caches.
The dashboard contract checks the example's static TypeScript SQL literals and
chart queries for missing coverage. Ecommerce uses the example's mixed SQL/YAML
models. Activity combines computed identity with tenant and deletion filters.

To turn a workload into a lasting regression test, reduce it to a trusted model
directory, synthetic data and an independent answer. Keep credentials, customer
data and raw logs out of fixtures. Follow `fixtures/workloads/ecommerce.yml`.

- Point `models` at a repository-relative model directory. Use `states` for
  ordered DuckDB setup statements, starting with the schema and seed rows.
  Include changes that distinguish correct from plausible incorrect answers.
- Give each entry in `cases` a `query`, `sql`, or both, plus `reference_sql`
  over the physical tables. Write it independently of the compilers.
  Optional `user_attributes` apply to both routes.
- Columns must match. Rows use duplicate-preserving comparison. Set
  `ordered: true` for a deterministic total order or `order_keys` for a
  partial order with ties. Order the reference query accordingly.

Run `uv run pytest --no-cov -q tests/semantic_conformance/test_workloads.py`.
See [generated differential tests](differential/README.md) for CI shard
coverage, reproduction and minimized regression fixtures.

## Rejection and coverage

`test_error_parity.py` compares the ordered reference diagnostics, then
checks the public compile and execution paths. It traps calls to the adapter
so a late database error cannot satisfy a compiler rejection. Planner errors
must identify the same field or constraint. Engine-specific parser context
can differ. Valid boundary cases exercise zero limits and directed joins.

The [exception inventory](../../docs/rust-parity-exceptions.md) distinguishes
implementation checks from public behavior. Run
`uv run python scripts/audit_engine_exceptions.py --check-core` to refresh it
and fail on unreviewed exclusions. Use the inventory's collection instructions
to include parametrized cases.

## Performance comparison

With a release build of `sqlctx_rs` installed in the project environment, run
`uv run python -m scripts.benchmark_semantic_engines --rows 200000 --iterations 50`
from the repository root on Linux or macOS. Each compiler runs in a fresh
process. The JSON reports the baseline and peak process RSS in MiB, including
native allocations, before loading the benchmark tables. These are process
high-water marks, so their difference can understate allocations. The first
compile of each shape is separate from the warm median and p95. Compilation
includes request validation and the public Python bridge for Rust.
The second warm series changes the requested limit on every call and checks
that each compiled statement reflects that limit. Add `--require-faster` to
require a lower Rust median on every workload in both series. Run this on an
idle machine with a release build.

The Rust bridge reuses the decoded graph while its declarations remain
unchanged. It checks nested field assignments, collection contents and
inheritance overrides before reuse. Unknown metadata types disable reuse.
Each call validates references, renders policies and generates SQL again.

Both statements run against the same single-threaded in-memory DuckDB tables.
The benchmark verifies nonempty results, column names, row multiplicity and
rollup routing before timing execution and fetching all rows. Execution order
alternates. The synthetic workload covers grouping, filtered joins, fanout,
cumulative calculations, rollups and row policies. CI checks the measurements
and results without enforcing hardware-dependent speed thresholds.

## Source fixture acceptance

Both tests parameterize explicit `python` and `rust` engine selection. Rust cases
require the real extension; absence skips only the Rust parameters and is not
acceptance evidence. The final acceptance run must execute those parameters
with the versioned handoff implementation installed. `rust_unsupported` entries
require typed capability rejection instead of Python fallback. Independent
result assertions must never be replaced with one compiler's observed output.

`test_approximate_distinct.py` qualifies direct model `approx_count_distinct`
metrics on DuckDB with explicit source-row SQL expressions. Its synthetic
30,000-row population repeats 10,000 identifiers and compares results with an
independent DuckDB approximate query whose estimate differs from exact distinct.
It also covers metric filters, query filters, grouped NULL populations, and
empty grouped and scalar aggregate populations. Rust cases require the real extension.
Joined populations, derived and temporal calculations, cohort aggregates,
snapshots, stored rollup routing, metric-result filters, ungrouped queries, and
other output dialects have their own result or rejection cases in the suite.
Stored scalar estimates must never be summed or treated as mergeable sketches.

## Engine selection and acceptance

The main CI workflow runs the shared suite with the product default and
with `--test-engine python` on Python 3.11 through 3.14. A separate Python 3.12
job uses `--test-engine rust` with fallback disabled. Omit `--test-engine` and
unset `SQLCTX_ENGINE` to exercise the platform default locally. Security,
invariant, Malloy, and planner execution tests follow that selection. Python
optimizer rule names remain implementation tests; planner result comparisons
execute through the selected engine against an independent Python baseline.
The legacy shared-contract harness additionally forbids Python compilation
and checks Rust selection. Its direct Rust graph/compiler probes remain separate.

A successful shared run is not evidence that every optional test executed:

- PostgreSQL conformance cases require `SQLCTX_TEST_POSTGRES_DSN`; the native
  CI job supplies a PostgreSQL service and runs this suite with the built extension.
- Native binding and validation tests may skip their unused Python parameter.
  The Rust parameter must execute. Such skips are not missing Rust coverage.
- SQLite ADBC tests use an installed driver; CI provides `adbc-driver-sqlite`.
  Arrow tests execute when the optional Arrow dependency is present.
- Widget/workbench dependencies and online DAX/Yardstick services are separate
  host or external-service requirements, not semantic-compiler substitutions.
- The default `not integration` selection excludes database/CLI and online
  Power BI tests. The PostgreSQL, BigQuery emulator, fakesnow and ClickHouse
  jobs exercise the default and both explicit engines. ADBC probes run in
  all three modes but may skip if a driver or service is unavailable.
  Other live services require their documented environment and credentials.

Unsupported inputs must have explicit rejection assertions, not broad expected
failures. For example, MetricFlow millisecond dimensions and hourly
`grain_to_date` declarations are rejected during import. Retention grouping,
aggregate-result filters, and derived wrappers are not silently accepted as
working query shapes.
