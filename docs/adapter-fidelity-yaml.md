# Hex, Holistics and Omni fidelity

Use an output directory when exporting multiple models. Hex `.yaml`/`.yml`
and Holistics `.aml` output files accept one model and reject multiple models
before writing. Holistics requires a model or dataset for each metric.
Hex and Omni can place some graph-level metrics automatically.

When a single-column primary key lacks a matching dimension, export adds a
hidden dimension (`unique` in Hex, `primary_key` in Holistics and Omni).
Hex and Holistics can infer a key from a declared `id` dimension. Omni requires
an explicit key declaration.

## Hex

Measures can refer to local fields such as `${amount}` and related dimensions
such as `${buyer.weight}`. A simple aggregate over a related dimension runs
after the join. Import rejects filters or semi-additivity on that aggregate
and filters on custom measures. Dimensions can refer to other local
dimensions. Unknown or cyclic local dimension references fail import.

Unchanged expressions retain their original SQL or calculation syntax and
result types on export. Edited dimension
and calculated measure expressions use `expr_sql` and `func_sql` respectively.
Simple aggregates bind their input with `of`. When converting from Ossie, Hex
uses display names as labels and maps hidden fields and metrics to
`visibility: internal`. These display hints do not change sqlctx permissions.

Hex can place an unfiltered graph-level aggregate that references qualified
dimensions on one model or on two models with exactly one active relationship.
For two models, the relationship must start at the metric's declared owner or,
if none is set, at the first model referenced in the expression.
For example, `SUM(orders.net * customers.weight)` can use the `buyer` relation
from orders to customers. If both `buyer` and `seller` lead to customers, export
rejects the ambiguous metric. Null filling, time offsets and non-additive
dimensions also prevent automatic placement. The exporter reports any suffix
it adds to avoid a name collision.

Separate aggregates such as `SUM(orders.net) - SUM(customers.credit)` must
each read their own rows. Hex export rejects placement when it would evaluate
both aggregates on a shared join and change either total.

The first `unique` dimension supplies the primary key. Additional unique
dimensions are separate candidate keys. Hex cannot represent a composite
key, so export reports it without marking its components individually unique.

Hex retains Boolean and timestamp types and exports median, standard deviation
and variance aggregates under their original aggregation names. An unknown
aggregation fails explicitly instead of becoming a count. Hex relationships
retain complete SQL predicates, including conjunctions and non-equality
comparisons, through the native custom-join representation. A legacy chained
join that references another relation's alias is retained for native export
with a fidelity note and omitted from the executable relationships.

## Holistics

Directory import reads AML as one project, including relationships declared
in separate files. Active named and inline equality relationships can have
multiple column pairs. The importer skips inactive relationships and rejects
join filters or pairs that refer to different sets of models.
Multiple dimensions marked `primary_key` form one compound key.
If two datasets need conflicting active relationships or different join keys
between the same models, import fails because the graph shares those joins.

Directory export writes separate `.model.aml` and `.dataset.aml` files.
Dataset dimensions keep their model assignments. A cross-model dataset
dimension such as `items.quantity * merchants.price` can be used inside an
aggregate. Grouping directly by that dimension fails validation.
An aggregate that combines dimensions with incompatible row grains also fails.
Unchanged dataset fields retain their AQL definitions. Export rejects changes
to their translated SQL. Edit the AQL in the source project and reimport it.
Model fields retain unchanged SQL interpolation such as
`{{ #SOURCE.raw_age }}`. A simple filtered aggregate exports as
`CASE WHEN <filter> THEN <value> END` inside the aggregation. Filters that
reference another model are rejected.

The importer supports aggregate AQL expressions and `sql_number` with a literal
function name. The target database must supply that function.
Table-shaping AQL functions (`filter`, `where`, `group`, `select`) and metric
scope modifiers (`of_all`, `exclude`, `keep_grains`, `relative_period`,
`period_to_date`, `running_total`) are rejected at import. Removing these
functions changes query results. Rewrite the definition as explicit SQL with
the required filtering, grouping or window behavior before importing it.
These scope changes also produce an import fidelity note when reporting
is enabled.

## Omni

Omni imports `.view`, `.topic`, and their YAML-suffixed forms recursively,
including views outside the conventional `views` directory. A nested directory
with its own `model.yaml` is treated as a separate project. The view name comes
from `name`, then the reference header, then the filename. Native export retains
source paths, model configuration and topics, and writes joins in `relationships.yaml`.
New views use `views/<name>.view.yaml`.
Edits to mapped fields take precedence over preserved vendor metadata, including
removal of filters, SQL expressions and primary-key flags.
Catalog, schema and table names are kept separate, including quoted components
that contain dots. Multiple `primary_key` flags or a list of distinct local
columns in `custom_compound_primary_key_sql` define a compound key.
Query views and extends-only views are rejected because their vendor query
semantics cannot be reduced to a base table. Replace `query` with a materialized
table or an explicit SQL source before importing.

Omni resolves calculated fields and measure filters against logical field
definitions. A filter on `status` uses `raw_status` when that is the dimension's
SQL binding. Unsupported filter operators fail import.

Omni can place graph-level ratios and arithmetic over qualified measures
from one view. For example, `orders.revenue / orders.order_count` becomes a
measure on `orders`. The reserved tag `sqlctx_graph_metric` restores graph
scope on import. Cross-view formulas and filters on the graph metric itself
block export. See the [Omni guide](compatibility/omni.md) for edit rules.

Omni supports windows over unfiltered, grouped measures.
For example, a rolling average can partition by region, order by sequence and
use row offsets `-1` and `0`. Include both region and sequence in the query's
grouping. The window expression must be a single SQL function.
Editing its SQL removes the original window configuration on export.

Directory import reads joins from `relationships.yaml` and `model.yaml`.
Each join requires an `on_sql` predicate.
Join aliases such as `join_to_view_as: buyer` identify the role of the related
view. Source aliases (`join_from_view_as`) are unsupported. When exporting a
native many-to-one join without an explicit target key, the adapter uses the
related view's primary key if available.
The importer treats `assumed_many_to_one` as many-to-one and preserves the
assumption for export. It rejects `where_sql` on a relationship. The
`reversible` property must be Boolean and is retained for native export.
Topic field curation does not restrict sqlctx queries. The import fidelity
report flags this limitation.
