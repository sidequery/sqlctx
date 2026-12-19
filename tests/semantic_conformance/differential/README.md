# Seeded compiler differential tests

`test_generated_differential.py` compiles every valid case through production
`SemanticLayer(engine="python", fallback=False)` and
`SemanticLayer(engine="rust", fallback=False)`, executes both SQL statements in
the same one-thread DuckDB database, and checks their public columns and rows.
Cases with an equivalent explicit SQL projection also run through the production
Python and Rust SQL rewriters. The SQL selects the structured dimensions and
metrics from `metrics`, applies row predicates in WHERE and aggregate predicates
in HAVING, and orders/pages either the direct query or an outer query over a CTE
whose alias shadows a model name. SQL spells out NULL placement to match the
structured request, including when the two interfaces have different defaults.
Cases with structured segments, implicit default-time grouping, or additional
cumulative dependency outputs keep their two structured routes. Version 1
fixtures without `rewrite_shape` keep their original structured replay.
The Rust layer also has a Python compiler tripwire, and both engine selections
must report the requested engine without a fallback reason. These tests require
the installed Rust extension built from the checkout being evaluated.

The local smoke campaign uses 78 paired inputs, 13 independent reference
inputs and 10 additional feature interactions with independent references.
The original thirteen rotating families generate base,
derived, nested derived, ratio, cumulative, filtered and graph-level metrics;
single-source, many-to-one, composite-key, one-to-many, double-fanout and
cross-source graphs; time grains; query and metric filters; segments; source
invariants; null defaults; empty populations; nulls (including time keys),
unmatched join keys, and ordered limits/offsets. Relational families also select
filtered, derived, ratio, nested and cumulative metrics, so joins/fanout interact
with metric semantics instead of being isolated feature buckets.
The default-time family selects only a graph-level calculation across sources.
It verifies that the model defaults do not introduce implicit time groups
and that the result stays scalar.
Definitions vary aggregation, arithmetic, SQL dimension expressions, source
types, window sizes, grouping, predicates and selections as well as data.
Each `(seed, index)` is independently reproducible.

## Independent checks

Both reference streams store a physical DuckDB `reference_sql` query in every
fixture. Both compilers must match its column names, row multiplicities and
requested order. All three streams have separate indices, so adding the
interaction cases preserves the original paired and reference reproducers.

| Families | Independent calculation |
| --- | --- |
| Cohort, conversion, retention | Per-entity grouping, event existence and period counts within the visible tenant |
| Tenant filters, joined policies | Direct restrictions on both source tables, physical filtered aggregates, invariants and required filters |
| Rolling windows, grain-to-date, time comparison, snapshot | Calendar range joins, aligned periods and per-account date selection including ties |
| Exact, reaggregated, filtered and fallback rollups | Query raw rows and separately assert the compiler selected the expected physical table |
| Scoped cohort, conversion and retention | Combine a required date bound, tenant policy and invariant with time-bucketed entity qualification, funnel entry or retention. Daily counts cannot recover these populations. |
| Daily rolling windows, grain-to-date and comparisons | Filter by a required region, reconstruct a filtered sum divided by total rows at the requested grain, then apply the calendar calculation. The SQL must read the daily rollup. |
| Scoped rolling windows, grain-to-date and comparisons | Apply the same calculation to tenant-visible raw rows. The unscoped rollup mixes tenants within a bucket and must be bypassed. |
| Scoped snapshot | Select the first or last qualifying date per account after tenant and region restrictions. Hidden extremes cannot move the snapshot or contribute to activity. |

The interaction tests also drop each required filter after a valid request
and require both engines to reject it before returning SQL. Corrupting the
daily totals must change eligible window results and leave tenant-scoped
results unchanged.

Reference cases keep the query and schema fixed during reduction. Rollup
failures retain the complete pair of raw rows and stored states, since deleting
rows independently would invalidate the comparison.

## CI coverage and reproduction

The nine shared-suite jobs take disjoint ranges using the GitHub run ID
as the seed. Retries of a run keep its seed. Each job generates 1,560 paired
inputs plus 260 original reference inputs and 200 interaction inputs, each
with three populations. This requests 54,540 comparisons across the nine jobs.
The conditional native job adds another 6,060 at seed
20261005. Every job requires Rust. Inputs can repeat across indices. The
report counts distinct compiler inputs separately.

Each 78-input cycle selects six metric shapes on each of five join families.
CI sets `SQLCTX_DIFFERENTIAL_MIN_CYCLES=20` to require all 20 cycles, at
least one nonempty matching result per combination, and both direct and CTE
rewrites. Each of the 23 reference families must also produce a nonempty result.
`SQLCTX_DIFFERENTIAL_REFERENCE_CYCLES` sets the number of cycles in both
reference streams. It defaults to the CI minimum, one cycle for the local smoke run,
and zero for an explicit custom case count without a CI minimum.
Small local campaigns may intentionally return only empty rows
for some combinations. The step summary counts populations where a single
result row contains facts, matching related values and a non-null metric.
Separate deterministic tests require such a row for each of the 30 pairs
and compare its values with an independent SQL query over the physical data.
The `differential-*` artifacts contain the report and any reduced examples.
Use the failed job's Python version, seed and start from its summary to
reproduce a shard, or replay the downloaded fixtures directly as shown below.

```sh
SQLCTX_DIFFERENTIAL_REQUIRE_RUST=1 \
SQLCTX_DIFFERENTIAL_SEED=20261005 SQLCTX_DIFFERENTIAL_START=0 \
SQLCTX_DIFFERENTIAL_CASES=1560 SQLCTX_DIFFERENTIAL_DATA_VARIANTS=3 \
SQLCTX_DIFFERENTIAL_MIN_CYCLES=20 \
uv run --no-sync pytest --no-cov -q tests/semantic_conformance/test_generated_differential.py
```

After fixing a mismatch, check its minimized `.case.json` into `fixtures/`
and add an independent result assertion or a [workload](../README.md#application-workloads)
that would fail even if both engines returned the same wrong answer.

Run the actual pytest campaign at higher volume:

```sh
SQLCTX_DIFFERENTIAL_REQUIRE_RUST=1 \
SQLCTX_DIFFERENTIAL_SEED=20261005 \
SQLCTX_DIFFERENTIAL_CASES=100000 \
SQLCTX_DIFFERENTIAL_OUTPUT=/tmp/sqlctx-differential \
uv run --no-sync pytest --no-cov -q tests/semantic_conformance/test_generated_differential.py
```

`SQLCTX_DIFFERENTIAL_START` selects the first index for a shard or a resumed
range. Use disjoint output directories for concurrent shards. A missing Rust
extension normally skips this module; `REQUIRE_RUST=1` makes it an error for
readiness gates. Compiler errors from either or both engines always fail the
campaign. Invalid generated definitions/data are separately counted failures,
never counted as successful parity cases.

For many data populations per compiler input, opt into compilation reuse:

```sh
SQLCTX_DIFFERENTIAL_REQUIRE_RUST=1 \
SQLCTX_DIFFERENTIAL_CASES=5000 \
SQLCTX_DIFFERENTIAL_DATA_VARIANTS=40 \
SQLCTX_DIFFERENTIAL_OUTPUT=/tmp/sqlctx-differential-populations \
uv run --no-sync pytest --no-cov -q tests/semantic_conformance/test_generated_differential.py
```

This requests **5,000 generated model/query inputs and 200,000 executed data
populations**, not 200,000 distinct compilations. The first population retains
the original generator data. Others independently seed rows using the model
seed, case index, and stored `data_variant`; exact duplicate populations within
an input are discarded and redrawn. Schemas and semantic definitions stay
unchanged while keys, fanout, nulls, empty sources and values vary. Every fixture
contains the complete actual population and replays without caching.

The cache reuses only successful compilation with the exact same canonical
model definitions, graph metrics, query, user attributes, rollup expectation,
and typed table schemas. Every actual
compile checks strict engine selection; reused SQL executes again against the
new population. Successful immutable definition validation is also reused for
that exact key; every population still checks row shape, non-null unique primary
keys, and actual DuckDB insertion/type validity. Only the latest key per route
and latest validated definition are retained. Default
`DATA_VARIANTS=1`, replay, and minimization always compile fresh. Reports expose
`unique_compiler_inputs`, per-route `actual_compile_attempts`,
`actual_successful_compilations`, `compilation_cache_hits`, and
`checked_populations`; engine-selection counts refer to actual compilations,
while successful-execution counts include all populations. Cache reuse measures
data-dependent correctness at lower compile cost; it does not expand compiler
input coverage.

The campaign continues after failures and records counts by failure class,
fingerprint, family and feature. It records compile/execution wall time per
route, successful execution and actual engine-selection counts, reduction time,
total elapsed time and checked/passed counts in
`report.json`, checkpointed every 100 cases and at exit. Counts describe generated
features, not proof that every defined feature was selected. The report path is
also a pytest/JUnit property. Fingerprints distinguish failure phase and exception
type/message, or result mismatches by family and public columns; they are
deduplication heuristics, not proof of distinct root causes.

Up to `SQLCTX_DIFFERENTIAL_EXAMPLES` (default 12) distinct fingerprints get an
original JSON case, minimized `.case.json`, and `.evidence.json` containing SQL,
results/errors and reducer accounting. Further failures remain counted. Set
`SQLCTX_DIFFERENTIAL_REDUCTIONS` (default 100) to limit attempts per example,
or zero to retain original cases without reducing them. A reducer accepts only
schema/reference-valid candidates with the original failure class and normalized
exception diagnostic (retaining referenced owner/column names); it removes
rows, query clauses, unused models/definitions, unused physical columns and their
cells, and simplifies non-key values.
Result mismatches additionally retain their kind (cardinality, ordering only,
or values), both public column lists, and a concrete differing-row witness.
Cardinality failures retain which engine has more rows. These conservative
constraints prevent swapping the defective metric or a hidden-group discrepancy
for another failure, at the cost of sometimes retaining otherwise removable
columns or data. Reduction is deterministic and budgeted, not a claim of a globally smallest
reproducer. Replay uses the saved definitions/data, not the current generator:

```sh
SQLCTX_DIFFERENTIAL_REQUIRE_RUST=1 \
SQLCTX_DIFFERENTIAL_REPLAY=/tmp/sqlctx-differential \
uv run --no-sync pytest --no-cov -q tests/semantic_conformance/test_generated_differential.py -k replay
```

`REPLAY` accepts a directory of `.case.json` files or one exact file. Without it,
replay discovers checked-in `differential/fixtures/*.case.json` regression cases.
Replay asserts parity, so a previously failing fixture becomes a permanent
regression contract after the production defect is fixed.

Unordered output uses duplicate-preserving bipartite multiset matching. Numeric
tolerance is `rel_tol=abs_tol=1e-9`; integer-to-integer comparisons stay exact.
Nulls, booleans, NaNs and infinities retain their own semantics. DATE and midnight
TIMESTAMP values are equivalent time buckets. Ordered output compares the actual
row sequence. Every grouping key is an explicit final tie breaker whenever order
is requested, and pagination is never generated without that deterministic order.

Cases without a reference query can miss identical compiler bugs. The generated
campaign executes DuckDB only and uses a bounded grammar. Remote databases,
adapter imports, timezones and additional policy and metric combinations have
separate tests.
Hundreds of thousands of cases are supported without keeping all cases/results
in memory; runtime is workload-dependent and no such volume is implied by the
local smoke campaign.
