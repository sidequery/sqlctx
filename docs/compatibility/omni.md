# Omni native export and graph edits

Use `sqlctx convert path/to/project --from omni --to sqlctx --output models.yml` with the project directory so the importer can resolve joins and topics. A standalone `model.yaml` or `relationships.yaml` has no view definitions. Unresolved joins in those files produce an import diagnostic.

## Sources, keys and relationships

An explicit view `name` takes precedence over the `# Reference this view as` header, then the filename. For older projects without either declaration, the importer uses `schema__table_name` when relationships refer to that name and omit the filename stem. The physical source can have a separate catalog, schema and table name. With no explicit table name, the [physical table defaults to the filename](https://docs.omni.co/modeling/views/parameters/table-name).

An `id` dimension alone does not declare a key. The adapter reads ordered [compound key lists](https://docs.omni.co/modeling/views/parameters/custom-compound-primary-key-sql), including Snowflake's quoted column names, and multiple dimensions marked `primary_key`. The `custom_compound_primary_key_sql` list takes precedence over individual flags.

The adapter preserves the target role ([`join_to_view_as`](https://docs.omni.co/modeling/relationships/parameters/join-to-view-as)) separately from its target view, including the original `assumed_many_to_one` marker. Join predicates can reference either the role or the target name. For self joins, use the role for the target. A role must be distinct from other view names. The importer rejects source aliases and `where_sql` join filters. Export rejects inactive relationships, cross joins and joins through a junction model.

## Expressions and measures

Local `${field}` references use the calculated dimension once. For example, if `amount` doubles a raw column named `amount`, both `SUM(${amount})` and a rolling sum of that measure use the doubled value. In a derived aggregate, a bare physical column that a calculated dimension shadows is ambiguous and rejected.

Cross-view measure references keep their qualifiers. Dimensions that reference another view are retained for native export and produce an unsupported-feature diagnostic. To group or filter by a joined field, reference the joined view or role directly.

[Structured measure filters](https://docs.omni.co/modeling/measures/parameters/filters) use the dimension's SQL, including when a physical column shares its logical name. Equality filters accept lists of non-null values. Cross-view measure filters, unknown aggregation types and unsupported filter operators are rejected.

[`aggregate_type: percentile`](https://docs.omni.co/modeling/measures/parameters/aggregate-type) requires an explicit percentile between 0 and 100. Percentiles use continuous quantiles and lists use comma-separated aggregation. Check dialect support for these functions on your warehouse. Distinct-on measures retain their original metadata for native export and produce an unsupported-feature diagnostic because sqlctx cannot execute their key-based deduplication.

[Structured windows](https://docs.omni.co/modeling/measures/parameters/window) over simple local measures support partitions, ordering, null ordering, row and range offsets, and ranking functions. Include the window dimensions in the query's grouping. A nonzero range offset requires exactly one ordering field. The importer rejects unsupported window shapes, including compound expressions and references to filtered base measures. Unchanged window definitions round-trip through Omni. Editing the lowered SQL replaces the original window with the edited expression.

Graph-level ratios and arithmetic over qualified measures from one view are exported as measures on that view with the reserved tag `sqlctx_graph_metric`. Re-import reads the live formula as a graph-level derived metric. Cross-view formulas, unresolved or unqualified inputs, conflicting names, and graph-level modifiers such as filters block placement. Filters on the input measures still apply.

## Round trips

Omni imports retain view paths, model configuration and topic definitions for native export. Export restores native references only while they still produce the graph's SQL. For example, rebinding a dimension from `raw_amount` to `amount` leaves an already expanded sum over `raw_amount` intact.

Unchanged topics retain their original definitions. If a graph edit removes a topic's base view, joined view, or active relationship, export rejects the stale topic before writing. Update or remove the corresponding `graph.metadata['omni']['topics']` entry in an advanced Python workflow before exporting the changed graph.

Time dimensions retain their original `timeframes` while `granularity` and `supported_granularities` remain unchanged. Editing those properties rebuilds the exported timeframes; clearing both removes them. When both are set, the base granularity must appear in the supported list. Conflicting values and unsupported granularities are rejected instead of replaying the original timeframes.
