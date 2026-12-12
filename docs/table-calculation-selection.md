# Selecting result calculations

Declare table calculations in your native model file, then select names with the CLI:

```bash
sqlctx query --explore revenue_overview --order-by 'orders.revenue DESC' \
  --table-calculation running --table-calculation share \
  --models ./models --db data.duckdb
```

Repeat `--table-calculation` in dependency order. Add `--dry-run` to inspect the
SQL, or use `--saved-query` instead of `--explore` for a saved selection.

For Python automation, use
`SemanticLayer.compile(..., table_calculations=["running", "share"])` or
`SemanticLayer.query(...)`. The canonical structured query accepts the same
`table_calculations` array in native Rust and WASM. Unselected declarations are
inert. The SQL rewrite route does not accept calculation selection.

Calculations operate on the finalized semantic result, after security filters,
aggregation, ordering, limit, and offset. Names resolve to result column names;
a calculation can reference an earlier selected calculation. Hidden dependencies
are not injected. Unknown references, duplicate selections, and names colliding
with output columns are rejected. Calculations precede `post_process`.

The supported numeric calculations are formula, percent of total, percent of
previous (percentage change), percent of column total, running total, rank,
row number, percentile, and moving average. Formula syntax supports numeric
constants, `${column}` references, parentheses, unary signs, and `+`, `-`, `*`,
`/`. Exponentiation, modulo, floor division, calls, and bare identifiers are
rejected. Expressions are limited to 8192 UTF-8 bytes and 64 recursive parser
levels. Division by zero produces NULL. Numeric fields must be usable with the
database's arithmetic operators; selection checks names, not runtime value types
or overflow. Database numeric precision and range still apply.

Running total, percent of previous, moving average, row number, and rank require
an `order_by` on the calculation or the query. A calculation's own order takes
precedence and leaves the displayed rows in query order. Each entry names a
result column, optionally followed by ASC/DESC and NULLS FIRST/LAST. Ascending
order defaults to NULLs first and descending order defaults to NULLs last.
Include a unique tie breaker when row order matters. Every calculation except
formula accepts `partition_by` to restart the calculation for each group.

For example, this calculation accumulates revenue by month within each region
even when the report displays the newest month first.

```yaml
table_calculations:
  - name: running
    type: running_total
    field: revenue
    partition_by: [region]
    order_by: [created_at__month ASC]
```

With its own `order_by`, rank assigns the same SQL rank to rows tied on all
ordering columns. Otherwise it ranks its `field` in descending order, treating
NULL as zero for sorting while distinguishing NULL from zero for ties.

NULL becomes zero for formula references, sums, and moving averages; moving
average includes NULL rows in its denominator. Percentage totals return zero
when their denominator is zero. Percent of previous returns NULL when the prior
value is NULL or zero. Percentile ignores NULL and interpolates linearly.
Totals and percentiles use the full partition. Totals, percentiles and formulas
reject calculation-level `order_by`.

DuckDB and PostgreSQL SQL are supported. Empty results retain the selected
calculation column names, unlike the standalone Python row processor, which
returns only the original column names when no rows exist. The standalone
processor ignores calculation-level ordering and only partitions percent of
column total. The semantic conformance suite checks shared behavior against
that processor and checks additional windows against explicit expected rows.
The WASM host executes the shared fixture's expected values.
