# SQLCtx DuckDB extension reference

Start with the [DuckDB quick start](../README.md#quick-start-pure-sql) for an
executable model and measure queries. The [definition guide](../README.md#choose-a-definition)
covers models, measure views, reusable semantic views and ordinary DuckDB views.

| Task | Reference |
| --- | --- |
| Install or build the matching extension | [Installation](../README.md#installation) |
| Load SQL, native YAML, Cube or Ossie definitions | [Definition files](../README.md#alternative-definition-files) |
| Inspect measures, compatible dimensions and relationships | [Catalog discovery](../README.md#discover-and-manage-definitions) |
| Understand grouping and filter context | [Measures over rows](../README.md#define-measures-directly-on-rows) |
| Inspect a compiled query | [Explain and rewrite](../README.md#utility-functions) |
| Persist definitions, query attachments or use a BI client | [DuckDB guide](../../docs/duckdb-extension.md) |
| Submit a versioned query from an application | [SemanticInput](../README.md#versioned-semanticinput) |

## YAML Schema

### Native Format

```yaml
models:
  - name: string           # Required: model name
    table: string          # Physical table name
    sql: string            # Or SQL for derived tables
    primary_key: string    # Required: primary key column
    description: string    # Optional description

    dimensions:
      - name: string       # Required: dimension name
        type: string       # categorical, time, boolean, numeric
        sql: string        # SQL expression (defaults to name)
        granularity: string # For time: hour, day, week, month, quarter, year

    metrics:
      - name: string       # Required: metric name
        agg: string        # sum, count, count_distinct, avg, min, max, median
        sql: string        # SQL expression for aggregation
        type: string       # simple (default), derived, ratio
        numerator: string  # For ratio metrics
        denominator: string
        filters: [string]  # Auto-applied filters

    segments:
      - name: string       # Segment name
        sql: string        # Filter expression with {model} placeholder

    relationships:
      - name: string       # Target model name
        type: string       # many_to_one, one_to_many, one_to_one
        foreign_key: string # FK column (defaults to {name}_id)
        primary_key: string # PK in target (defaults to id)

metrics:  # Graph-level metrics
  - name: string
    type: derived
    sql: string            # Expression referencing model metrics
```

### Cube.js Format

```yaml
cubes:
  - name: string
    sql_table: string

    dimensions:
      - name: string
        sql: string        # Use ${CUBE} for table reference
        type: string       # string, number, time, boolean

    measures:
      - name: string
        sql: string
        type: string       # count, countDistinct, sum, avg, min, max

    segments:
      - name: string
        sql: string        # Use ${CUBE} for table reference
```
