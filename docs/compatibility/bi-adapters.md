# Power BI, ThoughtSpot, GoodData and Tableau conversion boundaries

These adapters read native model files. Preserving a native property for export does not make it executable in SQL or portable to another vendor.

Power BI, ThoughtSpot and GoodData exports require each metric to belong to a model. A graph registry alias for a model-owned metric does not create a second metric. Tableau supports import only.

## Power BI TMDL

TMDL import and export support individual scripts and split `definition/` directories. To import a local Power BI project, pass its `.pbip` file with `--from tmdl`. The manifest must identify one report whose `definition.pbir` points to a TMDL model through `datasetReference.byPath.path` inside the project. PBIP manifests are input only. Remote connections and BIM/TMSL JSON are unsupported.

Import can bind a single entity partition, a single SQL query or direct Power Query `Sql.Database` table navigation. For more complex partitions, sqlctx warns and expects a materialized table with the model's name. Private tables, generated date tables and calculation groups carry visibility information and import warnings.

The adapter retains partition definitions and table permissions for native export. Export rejects changes to a table's SQL or physical source that conflict with its preserved partition. **SQL queries do not enforce Power BI roles.** Table permissions block `sqlctx convert`.

Calculated columns written as `column Tax = Sales[Amount] * 0.2` retain their DAX on export. Editing a physical column binding updates `sourceColumn`. Renaming the display column alone keeps the original binding even when the source omitted `sourceColumn`. Physical names such as `unit price` use the target SQL dialect's identifier quotes. To change a calculated column, supply the new DAX explicitly. The exporter cannot turn arbitrary column SQL into DAX.

Imported measures retain their DAX while the metric's SQL, aggregation, type and expression language are unchanged. After an edit, update `dax` explicitly or clear it to request SQL-to-DAX conversion.

With `sqlctx[dax]`, import also translates some same-table expressions over typed physical columns. These include `SUMX` over a product, two-argument `DIVIDE` over numeric aggregates, `CALCULATE` with a numeric `KEEPFILTERS` comparison, and concatenation of text minima or maxima. Expressions that require replacing filter context or formatting numbers as localized text remain untranslated.

SQL-to-DAX export supports single-column SUM, AVG, MIN, MAX, MEDIAN, sample standard deviation and variance, COUNT and COUNT DISTINCT, plus row counts. A column must resolve to exactly one exported dimension. The emitted DAX uses that dimension's display name.

SQL counts use `COALESCE` with `COUNTA`, `COUNTROWS` or `DISTINCTCOUNTNOBLANK` to return zero on empty input. In the other direction, translated native `COUNT`, `COUNTA` and `COUNTROWS` preserve BLANK when nothing is counted. `COUNT` on a Boolean or untyped column stays untranslated. Native `DISTINCTCOUNT` includes BLANK as a distinct value.

For fewer than two nonblank values, unguarded DAX [STDEV.S](https://learn.microsoft.com/en-us/dax/stdev-s-function-dax) and [VAR.S](https://learn.microsoft.com/en-us/dax/var-s-function-dax) raise an error. DuckDB returns `NULL`. Import reports this difference as `sample_size` and preserves the original DAX for native export. For sample statistics authored in SQL, export guards the calculation with `IF(COUNT(Sales[Quantity]) >= 2, STDEV.S(Sales[Quantity]), BLANK())` or the corresponding `VAR.S` expression. Use a numeric dimension for the input column.

Derived SQL, aggregates over arithmetic or foreign-table references, unknown columns, unsupported aggregations, filters, null filling, semi-additivity and advanced metric modifiers are rejected before writing the project. Supply an explicit DAX expression for an otherwise unsupported expression. This does not bypass rejection of independent metric modifiers.

Regression tests parse exported DAX and execute reimported SQL against Boolean, NULL and empty inputs. They do not replace Power BI engine validation.

## ThoughtSpot TML

In a Model that joins tables at different grains, a single row can appear
more than once. The importer uses declared join cardinalities to identify
which tables can repeat. Without a cardinality, either side may repeat.
Measures and formulas at risk of double counting stay in the native TML but
are excluded from SQL queries. The resulting `join_fanout` diagnostic blocks
`sqlctx convert`. Simple minima, maxima and distinct counts can still execute.

The Model keeps its original joins for native export. A separate query against
the underlying tables can reuse a join only when its keys, cardinality and
predicates preserve the same rows. Otherwise the importer marks the relationship
inactive and reports why. A self-join needs distinct roles. Mixed outer joins
must identify an unambiguous join tree.

Import a directory containing a Model and its Table and SQL View documents together. The importer resolves named `referencing_join` entries against the source documents, including composite joins and physical column aliases. An unresolved named join fails import. SQL Views require a name, a single query in `sql_query` and named `sql_view_columns`. Legacy Worksheets remain supported. A document with nonempty `rls_rules` is rejected because sqlctx cannot enforce those restrictions.

Model formulas can reference other formulas by name or ID. The importer translates `unique count` to SQL `COUNT(DISTINCT …)`. A formula using `query_groups()` stays in the native Model document and is omitted from the queryable fields with an import fidelity note.

Unchanged imported Models and SQL Views export in their original document kinds. Edits to their mapped fields fail export, as does removing or changing a source document the Model depends on. Newly authored models export as Tables or Worksheets. Native Tables retain connection metadata, original data types (including `db_column_properties`) and `joins_with`. The exporter rejects edits to native joins and cannot turn a Table into a SQL View.

Native Table exports preserve unchanged source column names, including spaces, punctuation and Unicode. Edited field SQL must be a simple column binding. Dimension or metric expressions that need formulas are rejected before writing.

A generated Table measure aggregates one column and has no filter. A row count exports as a COUNT of the model's single-column primary key. A filtered metric would need a conditional formula (`sum_if`), which this exporter cannot generate. TML lacks a primary-key property. Table import infers a key from an `id` dimension. Export reports other keys for review. A generated many-to-one join without an explicit target key uses the related model's primary key. Worksheets with joins import as derived tables with queryable column aliases.

A destination file accepts one model. Use an output directory for multiple models. Rejected native exports are checked before writing any document in the set.

## GoodData LDM

Compound Cloud LDM grains retain every physical key column. Each `references.sources` entry resolves its target attribute in source order, independently of the target grain's order. Export maps edited physical key pairs back to attribute IDs. Unresolved target attributes, unequal key counts and composite references to an external dataset fail export. A single-column external reference can use the legacy `sourceColumns` form with a fidelity note. Export rejects a relationship role that differs from the target dataset name.

For attributes originally imported without labels, edits to the dimension SQL, native key source column or corresponding model primary-key column update the shared attribute and generated-label binding. Conflicting edits are rejected. Attributes with native labels retain their separate key and display-column bindings.

Import accepts Cloud and legacy shapes, SQL datasets, date instances and aggregated facts. Export writes Cloud LDM and preserves source types, label types, sort metadata and edits to qualified table paths. A Cloud dataset without a grain stays keyless. An ordinary fact with neither type nor aggregation stays unaggregated. For a numeric fact without an explicit aggregation, sqlctx assumes SUM.

Export accepts an ordinary fact only if it binds one physical column and would reimport with the same aggregation. A new numeric fact therefore requires an unfiltered SUM. Imported explicit aggregations can round-trip. MAQL analytical-model metrics are unsupported. SQL queries do **not** enforce preserved workspace filter metadata.

## Tableau

Import reads `.tds` and `.twb` files and their packaged `.tdsx` and `.twbx` forms. In a multi-table logical collection, each logical table becomes a separate model at its own grain. Queries join the tables they need through the declared relationships. This keeps a count of orders independent of how many line items each order has.

For multi-table logical collections, the importer uses declared unique keys, including compound keys. Without one, it generates a row number for the current scan. This number is unsuitable as a persistent identifier. For a single table, the importer infers a key from the field names or falls back to the first field. Check its uniqueness before relying on it. Physical unions with declared column lists align by name and fill missing columns with `NULL`.

The first logical table uses the datasource name. Additional models use `<datasource>_<logical table>` with runs of punctuation and spaces replaced by underscores. For example, query `Sample - Superstore.Sales` with `Sample_Superstore_People.Regional Manager`. For dotted datasource names the importer prefers the caption and replaces remaining dots with underscores. Duplicate names get suffixes such as `_2`. Check the imported model names before updating queries that previously referenced every dimension through the datasource.

Datasource filters and initial SQL fail import. Worksheet blends are reported but cannot be reproduced in SQL. For unsupported formulas, including identity functions and calculations spanning logical tables, the adapter keeps the formula text in metadata and hides the field behind a `NULL` placeholder. These unsupported formulas block `sqlctx convert`.
