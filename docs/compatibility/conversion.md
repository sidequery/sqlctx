# Conversion fidelity and Ossie interoperability

`sqlctx convert` reports import and export fidelity separately. Partial mappings
require review. Unsupported or rejected mappings block publication.
A report with no recorded losses cannot guarantee vendor compilation or SQL
equivalence. Shared conversion APIs stage exports,
reject empty results, and replace the destination only after checks pass. The CLI
also protects existing destinations when `--force` is used.

## What each export target carries

The CLI distinguishes two kinds of reported losses.

- **Blocked.** The CLI reports the unsupported construct, exits 1 and leaves
  the destination unchanged.
- **Review required.** The CLI writes the files and reports the loss.
  Check whether omitted features, such as joins in a single-table format,
  affect the queries you need.

`Export readiness: ready (no reported losses)` refers only to the export.
Check the import report separately.

The table describes the orders and customers example in
[`test_export_roundtrip.py`](../../tests/adapters/test_export_roundtrip.py).
It uses single-column keys that are absent from the dimensions, one many-to-one
join, and two graph-level calculations over measures on `orders`.

| Target | Filtered measure | Row count / distinct count | Primary key | Joins | Graph-level metrics |
|---|---|---|---|---|---|
| `sqlctx`, `metricflow`, `snowflake`, `cube` | Carried | Carried | Carried | Carried | Carried |
| `ossie` | Extension | Extension | Extension | Extension | Extension |
| `bsl` | Carried (`where=`) | Carried | Carried | Carried | Blocked |
| `lookml`, `malloy` | Carried | Carried | Carried | Carried | Blocked |
| `omni` | Carried | Carried | Carried (hidden key dimension) | Carried | Carried |
| `hex`, `holistics` | Carried | Carried | Carried (hidden key dimension) | Carried | Blocked |
| `rill`, `superset` | Carried (folded into the expression) | Carried | Omitted (review) | Omitted (review) | Blocked |
| `thoughtspot` | Blocked | Carried (row count uses key) | Omitted (review) | Carried | Blocked |
| `atscale-sml` | Blocked | Carried (row count uses key) | Carried (unique-key level) | Carried | Blocked |
| `gooddata` | Blocked | Blocked | Carried | Carried | Blocked |
| `tmdl` | Blocked | Row count carried, distinct count blocked | Omitted (review) | Carried | Blocked |

In this example the time granularity and undeclared key fields require the
sqlctx runtime extension for the entire Ossie graph. Its use requires review.
The [Hex](../adapter-fidelity-yaml.md#hex) and [LookML](lookml.md) exporters
can place some graph-level aggregates over fields even though the example's
calculations over measures are blocked. [TMDL](bi-adapters.md#power-bi-tmdl)
can carry a key or distinct count when the column is an exported dimension.

`lightdash` and `sigma` accept only portable Ossie core. Time granularity, keys
that are not declared fields, and joins without an edge identity are refused
before the vendor converter runs.

Formats without a measure filter (`snowflake`, `holistics`, `rill`, `superset`)
receive a filtered aggregate as `AGG(CASE WHEN <filter> THEN <value> END)`, which
their importers read back as the same aggregate. A filter that reads another
model's columns cannot be folded and blocks the export. A model-owned ratio
whose operand belongs to another model (`refunds.revenue / orders.revenue`)
blocks `rill`, `superset`, `atscale-sml` and Snowflake table metrics. Those
formats name operands without a model, so the reference would bind to a
same-named metric of the exporting model. A new numeric [GoodData LDM fact](bi-adapters.md#gooddata-ldm)
binds one physical column and defaults to `SUM`. Imported facts with explicit
aggregations can retain them on export.

The test checks each target's diagnostics, removes blocked constructs and
compares surviving metric values grouped by categorical dimensions on DuckDB
after reimport through sqlctx. It checks only refusal for Lightdash and Sigma.
It does not compare time-dimension names or grains.

## Exporting for official Ossie converters

```sh
sqlctx convert models.yml --from sqlctx --to ossie \
  --ossie-scope commerce --ossie-expression-dialect ANSI_SQL \
  --ossie-official-compatible --output commerce.ossie.yaml
```

This targets the [Apache reference converters](https://github.com/apache/ossie-converters/tree/20af762ca6d1dc73a4691d020b24df2729cd12b7)
and their flat `0.3.0.dev0` logical model. Dataset metrics keep their scope.
The CLI refuses features that require sqlctx's runtime extension, including
invariant filters and directed joins. Each destination supports a different
subset of Ossie. The dialect flag must match the SQL in the graph. Use
`OSSIE_SQL_2026` for portable expressions and `ANSI_SQL` for ANSI variants.

For converters pinned to the older `011ea9f9` snapshot, also pass
`--ossie-schema-version 0.2.0.dev0`. That profile moves dataset metrics
to model scope with qualified field references and rejects collisions or
aggregates without a field binding. Legacy export accepts `ANSI_SQL`,
`BIGQUERY`, `DATABRICKS` and `SNOWFLAKE`.

Fields without `logical_data_type` are marked for review. Official exporters can
default an untyped numeric field to a string. Set the actual logical datatype
before relying on downstream type preservation. Compatibility mode does not
guess numeric precision.

Ordinary Ossie graph exports default to `0.2.0.dev0`. Use
`--ossie-schema-version 0.3.0.dev0` for the current logical model.
These exports can preserve unsupported native behavior in a sqlctx
runtime extension. The CLI marks this as partial export fidelity. Other consumers
see only an empty sentinel dataset. Use `--ossie-portable-only` to require core
output without changing metric placement, or `--ossie-official-compatible` for
the shared reference-converter subset.

## Preserving a document

Graph conversion reports losses of vendor extensions and AI annotations.
Use `--ossie-preserve-document` to retain the complete valid document.

```sh
sqlctx convert source.ossie.yaml --from ossie --to ossie \
  --ossie-preserve-document --output preserved.ossie.yaml
```

This route validates without lowering into a runtime graph. Matching serialization
reuses source bytes. Changing YAML to JSON preserves canonical data. It cannot be
combined with graph synthesis, scope selection, compatibility transformation, or
permissive parsing.

For physical source names with warehouse-specific quoting, supply both source and
execution dialects.

```sh
sqlctx convert source.ossie.yaml --from ossie --to sqlctx \
  --ossie-source-dialect bigquery --ossie-target-dialect bigquery \
  --output models.yml
```

## Optional reference-converter bridges

Lightdash and Sigma are explicitly selected formats backed by separately installed
`ossie-lightdash` and `ossie-sigma` executables. sqlctx does not download or
install them automatically. Lightdash requires native model YAML. Arbitrary dbt
schema metadata is unsupported. Sigma accepts native JSON. The bridge validates its supported
subset and rejects unsupported semantics before publishing output.

```sh
sqlctx convert models.yml --from sqlctx --to lightdash \
  --ossie-expression-dialect ANSI_SQL --output lightdash-project
sqlctx convert models.yml --from sqlctx --to sigma \
  --ossie-expression-dialect ANSI_SQL --output sigma.json
```

The expression dialect must be explicit for exports and Lightdash imports. Sigma
export requires `ANSI_SQL`. These file conversions run without live vendor
connections. Export diagnostics can also be captured from Python with
`capture_export_report`, alongside the existing `capture_import_report` API.

See [Lightdash](lightdash.md) and [Sigma](sigma.md) for supported subsets and known limits.
