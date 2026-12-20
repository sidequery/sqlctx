# Sigma compatibility

`--from sigma` and `--to sigma` use the separately installed official
`ossie-sigma` executable. sqlctx never installs it, downloads dependencies,
or calls Sigma automatically. Install it in a separate environment and expose
its executable on `PATH`; the converter requires Python 3.11+. See the
[upstream converter documentation](https://github.com/apache/ossie-converters/blob/20af762ca6d1dc73a4691d020b24df2729cd12b7/sigma/README.md).

The bridge was tested against `apache/ossie-converters` commit
`20af762ca6d1dc73a4691d020b24df2729cd12b7`, with its `apache/ossie` submodule at
`aaa49bc0b9aeef121d537ec2d83dcc623db1a49b`. Export uses Ossie `0.3.0.dev0` by
default. For an older converter that expects `0.2.0.dev0`, pass
`--ossie-schema-version 0.2.0.dev0` on export. Import detects the emitted profile.
An optional `--ossie-schema-revision` must match the selected version.
Incompatible pins fail before invoking the exporter.

## CLI

```sh
sqlctx convert data-model.json --from sigma --to sqlctx \
  --output models.yml

sqlctx convert models.yml --from sqlctx --to sigma \
  --ossie-expression-dialect ANSI_SQL --ossie-scope commerce \
  --output data-model.json
```

Select the format explicitly. Input is one Sigma Data Model code-representation
JSON file, the format used by `/v2/dataModels/{id}/spec`; output is one such JSON
file. Obtaining or applying that file through Sigma is a separate operation.

Import uses the official converter's translated ANSI SQL and lowers to DuckDB by
default. `--ossie-target-dialect` selects another supported execution dialect.
Export requires `--ossie-expression-dialect ANSI_SQL`: other dialect labels are
rejected, and the bridge does not relabel their SQL. `--ossie-scope` optionally
names the intermediate semantic model (default `sqlctx`). Official-compatible,
portable Ossie export is applied internally; `--ossie-official-compatible` itself
is reserved for `--to ossie`. Use `--force` only to replace an existing output.

## Supported native subset

| Construct | Bridge contract |
|---|---|
| Root | `kind: data-model`, `name`, optional `description`, `pages`, and ordinary model identity/version/audit fields (`schemaVersion`, `dataModelId`, `folderId`, `documentVersion`, `latestDocumentVersion`, `createdAt`, `createdBy`, `updatedAt`, `updatedBy`, `ownerId`, `url`). |
| Page | Only `id`, `name`, and `elements`; the document must contain table elements. |
| Element | `kind: table`, unique nonempty `id`, optional `name`/`description`, `source`, nonempty `columns`, optional `metrics`, `relationships`, and `uniqueKeys`. Each key must identify a distinct modeled column. |
| Source | Only `kind: warehouse-table`, `path`, and optional `connectionId`; `path` must be nonempty and contain only simple unquoted identifiers (`[A-Za-z_][A-Za-z0-9_]*`). SQL, join, union, and other derived source kinds are rejected. |
| Column/metric | Unique nonempty `id` and `formula`, optional `name`, `description`, and `format`. Columns support direct physical references and translatable row-level formulas. Metrics may use supported formulas with a faithful official SQL translation. |
| Relationship | `id`, `name`, `description`, `targetElementId`, `keys`, and optional `relationshipType` (`N:1` by default, `1:N`, or `1:1`). Every key needs both column IDs, each resolving to exactly one modeled column on its respective element. Raw `inode-...` physical references are outside this subset. |

All tables must share the same `connectionId`, or all must leave it unspecified.
Mixed connections are rejected because the executable graph cannot preserve
separate connection identities. Export may omit connection IDs; configure them
before applying the file to Sigma. No connection mapping, credentials, or live
API validation are provided.

The pinned converter joins source path components with dots on import and splits
SQL source names at dots on export. Names containing dots, spaces, or SQL quotes
are therefore rejected in both directions, before output is published. For
example, `path: ["a.b"]` cannot be treated as `path: ["a", "b"]`.

Columns can reference their physical source directly, as in `[orders/raw_amount]`
for a path ending in `orders`. Unqualified names can reference other modeled
columns in the same table. If `amount = [raw_amount]`, a second column
`doubled = [amount] * 2` must read `raw_amount`. The bridge checks the physical
inputs of the translated SQL against the dependencies in the Sigma formulas.
It rejects mismatched inputs, cycles, ambiguous names, cross-table column
references, and aggregate or window expressions used as row-level columns.
Sibling references require an Ossie 0.3 converter. Earlier converters may omit
the sibling's calculation even when the physical column names stay the same.

Metric formulas must reference modeled columns by their unqualified names.
For example, `Sum([amount])` aggregates the modeled value. A reference such as
`Sum([orders/amount])` could bind a raw value to a calculated column.
The bridge rejects such references.

On import the bridge guards division by zero with SQL `NULLIF` in both
columns and metrics. It preserves the grouping of compound predicates inside
`IsNull` and `IsNotNull`, including references to calculated siblings.

The pinned converter implements [substring searches](https://help.sigmacomputing.com/docs/contains)
using SQL `LIKE`. The bridge rejects dynamic search strings and literals
containing `%`, `_`, or backslashes, which can change the match. It rejects
`Right` because the converter's computed substring offset can change the
result for short strings and calculated lengths. It also
rejects [DateAdd](https://help.sigmacomputing.com/docs/dateadd) and
[DateDiff](https://help.sigmacomputing.com/docs/datediff) because the
converter expects a different argument order from Sigma.

The graph omits display hints (`folders`, `order`, `sort`, `summary`,
`visibleAsSource`, column `hidden`, and metric `isHighlighted`). Import reports
this projection. Filters, column security, grouping, metric timeline settings,
and unknown properties are rejected. Unsupported user-dependent or parameterized formulas fail translation
or strict Ossie lowering. The native IDs and presentation metadata accepted by
the file reader are not retained by the executable graph; generated IDs must not
be treated as a faithful update to existing Sigma objects.

## Relationship export

The current converter resolves source and target IDs separately. Older builds
could reuse a source ID on the target element. sqlctx checks both endpoints,
the ordered column pairs, and the cardinality before publishing. Offline tests
cover composite-key import, export, and reimport for all three cardinalities.

## Fidelity and checks

The bridge stages conversion through validated Ossie, rejects empty output,
checks model/field/metric/relationship counts, and compares relationship
endpoints, cardinalities, primary keys, and ordered key pairs. It binds the official converter's quoted
metric references to their exact logical declarations without changing physical
field SQL. Export rejects features requiring sqlctx runtime extensions.

Upstream stderr is surfaced. Every upstream warning is checked; only the
reported `OPAQUE_DATATYPE` approximation is allowed. Unknown warnings, dropped
metrics, untranslatable expressions, and unresolved relationships fail the
conversion. Existing destinations remain unchanged when conversion is rejected.

Offline tests exercised native and sqlctx-origin exports, reimports,
DuckDB aggregation results, composite-key import, and rejection of incorrect
exported keys. They provide no blanket Sigma feature or deployment guarantee.
See [conversion fidelity and Ossie interoperability](conversion.md) for the
separate import/export reports and publication rules.
