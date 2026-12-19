# Lightdash compatibility

`--from lightdash` and `--to lightdash` use the separately installed official
`ossie-lightdash` executable. sqlctx never installs it, downloads dependencies,
or calls Lightdash automatically. Install it in a separate environment and expose
its executable on `PATH`; the converter requires Python 3.11+. See the
[upstream installation instructions](https://github.com/apache/ossie-converters/blob/20af762ca6d1dc73a4691d020b24df2729cd12b7/lightdash/README.md#installation).

The bridge was tested against `apache/ossie-converters` commit
`20af762ca6d1dc73a4691d020b24df2729cd12b7`, with its `apache/ossie` submodule at
`aaa49bc0b9aeef121d537ec2d83dcc623db1a49b` (Ossie `0.3.0.dev0`). Use
`--ossie-schema-version 0.2.0.dev0` for export to legacy converters that
require the older schema. The older schema cannot carry the new cardinalities.
An optional `--ossie-schema-revision` must match the selected version.
Incompatible pins fail before invoking the exporter.

## CLI

```sh
sqlctx convert lightdash/models --from lightdash --to sqlctx \
  --ossie-expression-dialect ANSI_SQL --output models.yml

sqlctx convert models.yml --from sqlctx --to lightdash \
  --ossie-expression-dialect ANSI_SQL --ossie-scope commerce \
  --output lightdash-project
```

Select the format explicitly. Both directions require
`--ossie-expression-dialect` to describe the actual input SQL; this flag does not
relabel arbitrary warehouse SQL safely. Import lowers through Ossie to DuckDB by
default; `--ossie-target-dialect` selects another supported execution dialect.
`--ossie-scope` optionally names the export's intermediate semantic model
(default `sqlctx`). The bridge applies official-compatible, portable Ossie
export internally; do not pass `--ossie-official-compatible`, which is reserved
for `--to ossie`.

For SQL authored in the portable Ossie language, pass
`--ossie-expression-dialect OSSIE_SQL_2026`. The bridge uses the top-level
`sql` expression for this case. Warehouse-specific expressions stay tagged
with their actual dialect in `nonportable_dialects`.

Export creates a directory containing `lightdash/models/*.yml` and
`lightdash.config.yml`. With `ANSI_SQL`, the upstream CLI writes
`warehouse.type: CHANGE_ME`; configure it before using Lightdash. Known warehouse
dialects such as `SNOWFLAKE`, `BIGQUERY`, and `DATABRICKS` let the upstream CLI
populate that type. No credentials, warehouse connection, compilation, or
deployment are verified. Use `--force` only when replacing an existing output.

## Supported native subset

Import accepts one native model YAML file or a directory of native model files.
It does **not** accept dbt schema metadata or arbitrary dbt projects. The supported
native model types are `model`, `model/v1`, and `model/v1beta`. Directory imports
skip generated and tooling directories such as `target`, `dbt_packages`,
`node_modules`, and `.venv`, following the upstream project loader.

| Construct | Bridge contract |
|---|---|
| Model | Identifier-like `name`, nonempty `sql_from`, optional `description`, `primary_key`, `label`, and `ai_hint`. A primary key names one column or a nonempty list of distinct columns. Models require `dimensions` and may declare `metrics` and `joins`. |
| Dimension | `name`, `type`, `sql`, `description`, `label`, `ai_hint`, `metrics`, and boolean `hidden`. SQL may use `${TABLE}` for physical columns, but references to other dimensions or metrics are rejected. `time_intervals` may be absent, `OFF` (quoted or unquoted), or `false`. |
| Metric | Named metric mappings on models or dimensions accept `type`, `sql`, `description`, `label`, `ai_hint`, `percentile`, and boolean `hidden`. Expressions must survive official conversion and strict Ossie lowering. |
| Join | `join`, `sql_on`, and optional `relationship` of `many-to-one` (default), `one-to-many`, or `one-to-one`. When a unique side declares a primary key, the join must cover it. Only direct `${source.field} = ${target.field}` pairs joined by `AND` are supported. Use simple identifiers without aliases, chained joins, self-joins, or extra predicates. |
| Project config | An optional `lightdash.config.yml` containing only `name`, `version`, and `warehouse.type`. It is not used to infer the SQL dialect or establish a connection. |

The `hidden` flag is a presentation hint. The Ossie 0.3 bridge preserves
hidden dimensions and metrics on re-export, including `time_intervals: OFF`
on a hidden date. It does not restrict access in sqlctx.
Unknown native properties are rejected. This includes model/metric filters,
required filters, access controls, additional dimensions, and unsupported project
configuration. Jinja templates, `${ld.*}` user attributes, and
`${lightdash.*}` parameters are rejected. This subset is deliberately narrower
than the official converter's preservation capabilities.

Dimension references such as `${amount} * 2` are outside the bridge subset:
the pinned converter can turn them into physical column references without
expanding the referenced dimension's SQL. This could return a different value
when a logical dimension has been renamed or calculated. Use explicit physical
SQL such as `${TABLE}.raw_amount * 2` instead.

For metrics, `${TABLE}.amount` and bare SQL `amount` read the physical column
even when a dimension named `amount` reads `${TABLE}.raw_amount`. Use
`${amount}` to read the modeled dimension. The bridge stages physical SQL at
model level, including metrics defined under a dimension. On export it
keeps logical references in expressions such as `${orders.amount} * 2`.
Older Ossie 0.2 converters cannot distinguish these bindings on calculated models, so
the bridge rejects that combination. A metric that the converter maps to
an undeclared logical field also fails import.

## Fidelity and checks

The bridge stages conversion through validated Ossie, rejects empty outputs,
and checks model, field, metric, and relationship counts. It compares model
names, sources, ordered primary keys, and join
endpoints, cardinality, and ordered field pairs. A model rename that changes
those identities can therefore be refused. Export rejects semantics requiring sqlctx's runtime
extension, including invariant filters, instead of sending an empty sentinel to
Lightdash.

Upstream stderr is surfaced. Conversion issues fail the operation except the
explicitly reported `SOURCE_UNQUALIFIED`, `METRIC_REFERENCE_INLINED`, and
`DIMENSION_TYPE_DEFAULTED` cases. Defaulted types require review. The executable
graph omits other native presentation metadata, so keep the original project.

Offline tests exercised native and sqlctx-origin exports, reimports,
DuckDB aggregation results, and a two-column join. Those checks do not guarantee
all Lightdash features or live deployment compatibility. See
[conversion fidelity and Ossie interoperability](conversion.md) for separate
import/export reports and output publication rules.
