# Yardstick Compatibility

On DuckDB 2.0.1, [the SQLCtx extension](../../sqlctx-duckdb/README.md#define-measures-directly-on-rows) includes Yardstick. Load `sqlctx` once, declare a view with `AS MEASURE`, then query it directly with SQL such as `SELECT region, AGGREGATE(revenue) FROM sales GROUP BY region`.

This page covers the file adapter and standalone rewriters. The adapter parses `CREATE VIEW` statements using the `AS MEASURE` syntax from [*Measures in SQL*](https://arxiv.org/abs/2406.00251) by Julian Hyde and John Fremlin. It maps Yardstick concepts to sqlctx's semantic model (Model, Dimension, Metric).

Features are marked **supported**, **partial support**, or **unsupported**. Partial support entries include notes explaining the limitation.

---

## Schema Format

| Feature | Status |
|---------|--------|
| `.sql` files with `CREATE VIEW ... AS SELECT` | Supported |
| Directory parsing (recursive `.sql` discovery) | Supported |
| Multiple `CREATE VIEW` statements in one file | Supported |
| Empty SQL files | Supported (silently skipped) |
| `CREATE OR REPLACE VIEW` | Supported |
| Non-view statements (CREATE TABLE, INSERT, etc.) | Supported (silently skipped; not treated as models) |

The adapter only processes `CREATE VIEW` statements that contain at least one `AS MEASURE` alias. Views without any measures are skipped.

---

## Views (Models)

| Feature | Status |
|---------|--------|
| View name | Supported (becomes the Model name) |
| Simple `FROM table` (single table, no joins/WHERE) | Supported (stored as `Model.table`) |
| `FROM table WHERE condition` | Supported (base relation stored as `Model.sql`; `Model.table` is `None`) |
| `FROM table JOIN ... ON ...` | Supported (full base relation stored as `Model.sql`) |
| CTE-backed views (`WITH ... AS ... SELECT ...`) | Supported (CTEs included in `Model.sql`) |
| `FROM` with table alias | Supported (base relation preserved) |
| View column lists such as `CREATE VIEW sales_v(year, total) AS ...` | Supported for explicit projections. Combining a column list with `*` requires physical column binding and is unsupported by the file adapter. |
| `SELECT *` (star projections) | Supported (star columns are silently skipped; only explicitly aliased columns become dimensions) |
| Primary key inference | Supported (defaults to the first dimension's name; falls back to `"id"` if no dimensions) |

The adapter stores the parsed SELECT in `Model.metadata["yardstick"]["view_sql"]`. Measure declarations and their `AT` modifiers are represented separately on metrics. For a simple single-table source, the adapter stores the table name in `metadata["yardstick"]["base_table"]`. For complex base relations, it stores the reconstructed subquery SQL in `metadata["yardstick"]["base_relation_sql"]`.

---

## Dimensions

Non-measure projections in the SELECT list become dimensions. The adapter infers types from the sqlglot AST.

| Feature | Status |
|---------|--------|
| Column references (e.g., `year`, `region`) | Supported |
| Aliased expressions (e.g., `DATE_TRUNC('month', order_date) AS month`) | Supported |
| Star expressions (`*`) | Supported (silently skipped, not added as dimensions) |
| Complex SQL expressions | Supported (expression preserved verbatim via sqlglot DuckDB dialect) |

### Type Inference

| Inferred Type | Detection Rule |
|---------------|----------------|
| `time` (granularity `second`) | Column name contains `timestamp` or `time` |
| `time` (granularity `day`) | Column name contains `date` |
| `time` (granularity varies) | Expression is a time function: `date` -> `day`, `date_trunc` -> `day`, `year` -> `year`, `quarter` -> `quarter`, `month` -> `month`, `week` -> `week`, `day` -> `day`, `hour` -> `hour`, `minute` -> `minute` |
| `boolean` | Expression is a boolean literal |
| `numeric` | Expression is a numeric literal |
| `categorical` | Default fallback |

Not mapped: dimension descriptions, labels, format, visibility, or primary key annotations (Yardstick's SQL format has no syntax for these).

---

## Measures

Projections tagged with `AS MEASURE` become metrics. The adapter classifies measures into several categories based on the expression structure.

### Standard Aggregations

| Feature | Status |
|---------|--------|
| `SUM(expr) AS MEASURE name` | Supported (maps to `agg="sum"`) |
| `AVG(expr) AS MEASURE name` | Supported (maps to `agg="avg"`) |
| `MIN(expr) AS MEASURE name` | Supported (maps to `agg="min"`) |
| `MAX(expr) AS MEASURE name` | Supported (maps to `agg="max"`) |
| `COUNT(*) AS MEASURE name` | Supported (maps to `agg="count"`, `sql="*"`) |
| `COUNT(expr) AS MEASURE name` | Supported (maps to `agg="count"`) |
| `COUNT(DISTINCT expr) AS MEASURE name` | Supported (maps to `agg="count_distinct"`) |
| `MEDIAN(expr) AS MEASURE name` | Supported (maps to `agg="median"`) |
| `STDDEV(expr) AS MEASURE name` | Supported (maps to `agg="stddev"`) |
| `STDDEV_POP(expr) AS MEASURE name` | Supported (maps to `agg="stddev_pop"`) |
| `VARIANCE(expr) AS MEASURE name` | Supported (maps to `agg="variance"`) |
| `VARIANCE_POP(expr) AS MEASURE name` | Supported (maps to `agg="variance_pop"`) |

### Filtered Aggregations

| Feature | Status |
|---------|--------|
| `AGG(expr) FILTER (WHERE condition) AS MEASURE name` | Supported (filter condition extracted and stored in `Metric.filters`) |

The filter condition is extracted from the `FILTER (WHERE ...)` clause and stored as a string in `Metric.filters`. The aggregation type and inner expression are extracted normally.

### Derived Measures

| Feature | Status |
|---------|--------|
| Measure referencing other measures (e.g., `revenue - cost AS MEASURE profit`) | Supported (maps to `type="derived"`) |
| Forward references (measure defined after use) | Supported (all measure names collected before classification) |
| Arithmetic over measures (`revenue * 2`, `a / b`) | Supported |

Derived measure detection works by scanning the expression's column references against the full set of measure names in the view. If any other measure is referenced, the measure is classified as derived.

### Non-Standard Aggregations

| Feature | Status |
|---------|--------|
| `MODE(expr) AS MEASURE name` | Supported (stored as raw SQL expression metric with `agg=None`) |
| `PERCENTILE_CONT(n) WITHIN GROUP (ORDER BY expr) AS MEASURE name` | Supported (stored as raw SQL expression metric) |
| `CASE WHEN AGG(...) THEN ... END AS MEASURE name` | Supported (detected as having aggregate semantics; stored as raw SQL expression metric) |
| `PRODUCT(expr)`, `ENTROPY(expr)`, `KURTOSIS(expr)`, `SKEWNESS(expr)`, `LIST(expr)`, and related DuckDB aggregate functions | Supported (stored as raw SQL expression metrics with aggregate semantics) |
| Other aggregate functions not in the standard list | Supported when sqlglot identifies them as aggregates; otherwise preserved as raw SQL only when aggregate semantics can be detected |

When a measure expression contains aggregate functions (detected by walking the AST for `AggFunc` nodes or known anonymous aggregations like `mode`, `product`, and `entropy`) but doesn't match a simple aggregation pattern, the full expression is preserved as-is for query-time evaluation.

---

## Query Semantics

The Yardstick adapter works in tandem with sqlctx's query rewriter to support `SEMANTIC SELECT`, optional-prefix `AGGREGATE()`, and `AT` modifiers described in the Measures in SQL proposal.

### SEMANTIC Prefix

| Feature | Status |
|---------|--------|
| `SEMANTIC SELECT ...` | Supported (enables measure-aware query rewriting) |
| `SEMANTIC WITH ... SELECT ...` | Supported (CTEs within semantic queries) |
| `SELECT ... AGGREGATE(measure)` without `SEMANTIC` prefix | Supported |
| `CREATE TABLE ... AS SELECT ... AGGREGATE(...)` | Supported |
| `INSERT INTO ... SELECT ... AGGREGATE(...)` | Supported |
| Implicit measure detection without `SEMANTIC` prefix | Supported (queries containing `AGGREGATE()`, `AT` modifiers, or curly-brace measure references are auto-detected) |

### AGGREGATE() Function

| Feature | Status |
|---------|--------|
| `AGGREGATE(measure_name)` | Supported (evaluates the measure at the query's grouping level) |
| `schema.AGGREGATE(measure_name)` | Supported (schema-qualified function name) |
| `AGGREGATE(measure_name) AS alias` | Supported |
| Multiple `AGGREGATE()` calls in one query | Supported |
| `AGGREGATE()` in arithmetic expressions (`2 * AGGREGATE(revenue)`) | Supported |
| `AGGREGATE(measure) / AGGREGATE(measure) AT (...)` | Supported (each AGGREGATE evaluated independently) |
| Scalar `AGGREGATE()` without GROUP BY | Supported (produces a single grand-total row) |
| `AGGREGATE()` without `SEMANTIC` prefix and without `AT` | Supported |
| Native DuckDB `aggregate(list, 'function')` | Supported (falls through to DuckDB; not treated as Yardstick syntax) |

### Forms Evaluated by the Python Engine

On DuckDB, the Python engine also evaluates the forms below. The Rust engine does not. With the default `--engine auto`, SQLCtx runs these queries in Python and reports the reason in `--verbose` output. `--engine rust` without `--fallback` rejects most of them. It accepts `LATERAL` and struct-field queries but can return a total that ignores those grouping keys.

| Feature | Status |
|---------|--------|
| `AGGREGATE(measure) FILTER (WHERE ...)`, `AGGREGATE(DISTINCT measure)`, `AGGREGATE(measure ORDER BY ...)` | Supported. Each clause applies to the aggregates inside the measure. |
| `AGGREGATE(measure) OVER (...)` | Partial support. The measure is recomputed from the source rows in each frame, so ratios stay exact and joins do not multiply rows. Only `AT (ALL)` and `AT (VISIBLE)` can follow it. `ORDER BY` inside the call is unsupported for joined sources. |
| `PIVOT view ON column USING AGGREGATE(measure)` and `FROM view PIVOT (AGGREGATE(measure) FOR ...)` | Supported, including arithmetic between measures |
| `AS MEASURE` inside a query, subquery, or CTE | Supported for a single `SELECT` with a `FROM` clause |
| Measures read through a CTE or subquery that filters or renames a view | Supported. A relation that groups, limits, or deduplicates rows raises `YardstickBindingError`. |
| Grouping by a `LATERAL` join's output or a struct field | Supported |
| `AGGREGATE(measure) EXPORT_STATE` and the `yardstick_*` state functions | Unsupported. These require the DuckDB extension on DuckDB 2.0 or later. |

### Upstream Parity Tests

The default test suite replays a vendored Yardstick `measures.test` fixture for stable CI coverage. To check against the live upstream Yardstick repository without copying fixtures into sqlctx, run:

```bash
SQLCTX_YARDSTICK_UPSTREAM_TESTS=1 uv run pytest -q tests/queries/test_yardstick_measures_replay.py -m yardstick_upstream
```

The `Yardstick Upstream Parity` GitHub Actions workflow runs this check with both `--test-engine python` and `--test-engine rust`. It runs nightly and on pull requests that touch Yardstick-specific code or tests. Manual runs can override the Yardstick ref.

The replay defaults to the revision in the [shared inventory](../../sqlctx-duckdb/test/yardstick_upstream.json). At this revision, each standalone rewriter runs 681 statements and 623 queries in the 26 files whose `require-env` prerequisites are met without a native extension. The [DuckDB extension suite](../../sqlctx-duckdb/test/README.md#unchanged-upstream-yardstick-gate) runs all 125 SQL files and the upstream Python tests.

| Facet | Coverage |
|-------|----------|
| Model/metric definitions | Checks every parsed `CREATE VIEW ... AS MEASURE`, including definitions within batches, asserting model name, source table/base SQL, primary key, Yardstick metadata, dimension SQL/type/granularity, and metric `agg`/`sql`/`filters`/`type` |
| Query execution | Replays each eligible SQLLogicTest record and checks results and expected errors |

The live definition check covers the `CREATE VIEW ... AS MEASURE` definitions used by Yardstick's SQL tests. sqlctx's native SQL definition parser owns `MODEL(...)`, `METRIC(...)`, and `DIMENSION(...)` files separately from the Yardstick adapter; the live upstream replay does not treat Yardstick's top-level `yardstick_definitions.sql` helper file as part of the SQL-test corpus.

The replay preserves complete SQLLogicTest records, including regex error
expectations and statements after the final query. Its setup runner executes
batches transactionally, restores model metadata on rollback, manages permanent
and temporary measure views, and applies warning policy when prepared statements
execute. Query expansion uses sqlctx's production rewriter. This test setup
does not enable multi-statement execution on the public query API.

sqlctx emits `YardstickWarning` when `AT (ALL ...)` or `AT (SET ...)` drops an outer filter that
the remaining evaluation context does not preserve. Python callers can treat
that warning as an error using the standard `warnings` module. Repeated queries
observe the current warning policy. The literal `yardstick('SELECT ...')` or `yardstick($$SELECT ...$$)` table
wrapper uses the same read-only query rewriting and warning behavior.

Optional environment variables:

| Variable | Purpose |
|----------|---------|
| `YARDSTICK_UPSTREAM_PATH` | Use an existing local Yardstick checkout instead of fetching |
| `YARDSTICK_UPSTREAM_REPO` | Override the upstream Git URL |
| `YARDSTICK_UPSTREAM_REF` | Override the ref fetched from upstream |
| `YARDSTICK_UPSTREAM_CACHE_DIR` | Override the temporary checkout path |

### AT Modifiers

AT modifiers control the evaluation context of a measure, enabling semi-additive and comparative calculations.

| Feature | Status |
|---------|--------|
| `AT (ALL dimension)` | Supported (removes the named dimension from grouping, producing a subtotal) |
| `AT (ALL dim1 dim2)` | Supported (removes multiple dimensions in a single clause) |
| `AT (ALL)` | Supported (removes all dimensions, producing a grand total) |
| `AT (WHERE condition)` | Supported (filters the measure's evaluation context independently of the outer WHERE) |
| `AT (SET dim = value)` | Supported (pins a dimension to a constant value) |
| `AT (SET dim = dim - 1)` | Supported (pins a dimension to a computed expression, e.g., prior period) |
| `AT (SET dim = CURRENT dim - 1)` | Supported (`CURRENT` reads the effective context before this modifier) |
| `AT (SET dim IN (values))` | Supported (predicate-form SET, filters the dimension to a set of values) |
| `AT (VISIBLE)` | Supported (evaluates the measure considering the outer WHERE clause) |
| Compound AT: `AT (VISIBLE SET ...)` | Supported (parts apply left to right; SET keeps independently visible predicates) |
| Chained AT: `AT (...) AT (...)` | Supported (rightmost clause transforms the context first, then each clause to its left) |
| `AT (ALL expression)` with ad-hoc expressions (e.g., `AT (ALL MONTH(order_date))`) | Supported |
| `AT (SET expression = value)` with ad-hoc expressions | Supported |

### Wrapperless Measure References

| Feature | Status |
|---------|--------|
| `measure_name` as bare column reference (without `AGGREGATE()`) | Supported (auto-detected and rewritten when measure is known) |
| `measure_name AT (VISIBLE)` | Supported (measure reference with AT modifier, no AGGREGATE wrapper needed) |
| `{measure_name}` (curly-brace syntax) | Supported (explicit measure reference without AGGREGATE) |

In a non-SEMANTIC query, a bare measure retains the query's grouping keys and uses the filters from its declaration. For example, when grouping by region and filtering on year, `revenue` returns each region's total across the years in the view. Both `AGGREGATE(revenue)` and `revenue AT (VISIBLE)` also apply the caller's year filter.

### Multi-Fact Joins

| Feature | Status |
|---------|--------|
| `FROM view_a JOIN view_b ON ...` in SEMANTIC queries | Supported (measures from different views evaluated against their own base tables) |
| AT modifiers on joined measures | Supported |
| One leading Yardstick source joined to a projection-known non-semantic relation | An inner join excludes unmatched facts from `AGGREGATE`. Multiple matches do not multiply a contributing fact. Bare measures retain their declared population. |

### GROUP BY Variants

| Feature | Status |
|---------|--------|
| Explicit `GROUP BY col1, col2` | Supported |
| Positional `GROUP BY 1, 2` | Supported (ordinals resolved to SELECT dimensions) |
| `GROUP BY` with extra whitespace | Supported |
| `GROUP BY ROLLUP(...)`, `CUBE(...)`, or `GROUPING SETS (...)` | Supported on DuckDB. Measures evaluate at each grouping set’s grain; a subtotal is distinct from a grouped NULL value. |
| Omitted `GROUP BY` (grouping inferred from SELECT dimensions) | Supported |

---

## SQL Dialect

The adapter recognizes `AS MEASURE` using the selected sqlglot dialect’s tokenizer. The dialect defaults to DuckDB and can be set via the `dialect` parameter on `YardstickAdapter` or inherited from `SemanticLayer.dialect` when loaded via `load_from_directory`.

| Feature | Status |
|---------|--------|
| DuckDB SQL syntax | Supported (default dialect) |
| PostgreSQL SQL syntax | Supported (`dialect="postgres"`) |
| Snowflake SQL syntax | Supported (`dialect="snowflake"`) |
| BigQuery SQL syntax | Supported (`dialect="bigquery"`) |
| Other sqlglot dialects | Supported (any dialect recognized by sqlglot) |
| Custom `AS MEASURE` token parsing | Supported (uses token offsets to identify measure aliases after parsing) |
| Standard SQL expressions (CASE, subqueries, window functions) | Supported (parsed by sqlglot) |

The adapter serializes parsed expressions in the selected dialect. It preserves Yardstick `AT` formulas separately, applying view column aliases to references within the formula.

---

## Export (Roundtrip)

Unsupported. The Yardstick adapter is import-only. There is no export path back to Yardstick SQL format.

---

## Limitations

| Limitation | Detail |
|------------|--------|
| No export/roundtrip | Cannot generate Yardstick SQL from a semantic graph |
| No dimension metadata | Yardstick SQL has no syntax for descriptions, labels, formats, or visibility on dimensions or measures |
| No relationships/joins at model level | Joins are handled at query time via SEMANTIC queries, not stored as model-level Relationships |
| No segments | Yardstick SQL has no concept of named filters at the model level |
| Primary key is heuristic | First dimension is assumed to be the primary key; no explicit PK declaration syntax exists |
| Type inference is heuristic | Dimension types are inferred from column names and expression structure, not from declared types |
