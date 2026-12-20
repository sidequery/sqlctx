# dbt MetricFlow compatibility

The MetricFlow adapter reads dbt **source YAML** in both forms, legacy `semantic_models` and `metrics` or model-embedded declarations with folded simple metrics. It binds references across the selected files and exports legacy source YAML. A compiled `semantic_manifest.json` is rejected because its resolved `node_relation` cannot supply a source-model `ref()`.

## Source preservation and execution

| Construct | Import / execution | Export |
|---|---|---|
| Simple aggregates | Inline measures retain the owning model even for row counts and constant inputs. A metric can reference a measure of the same name. | Folded metrics become separate measures and simple references. Row counts use `expr: '1'`. |
| Boolean sums and percentiles | `sum_boolean` counts true values, including zero for an all-null group. Exact continuous and discrete percentiles use ordered-set SQL. | Original aggregate parameters survive unchanged round trips. Approximate percentiles and missing or invalid fractions produce a drop diagnostic on import. |
| Primary and unique entities | Foreign references resolve by entity name and backing column. An unambiguous pair of primary or unique owners yields a one-to-one join. The logical `primary_entity` can exist without a key column. | Entity names and expressions are retained. A native many-to-one role can add a matching unique entity to its target. Composite keys and composite foreign relationships are rejected. |
| Filters | Simple measures, ratio operands and derived inputs support local SQL predicates, `Dimension('entity__dimension')` and `Entity('entity')` templates. A filter on the enclosing ratio or derived metric applies to each simple input. | The original operand descriptors and templates are restored. Native row filters on model measures become conditional aggregate inputs. Unsupported nonlocal filters produce a blocking diagnostic. |
| Metadata and time | `config.meta` is retained. `fill_nulls_with` supplies a value for null aggregates. Per-metric time overrides and `join_to_timespine` produce unsupported diagnostics. | Source metadata, metric grain and time-spine settings are retained. No missing time buckets are generated. |
| Cumulative metrics | Base metric, window and grain-to-date are mapped | Retains input references, window, grain-to-date and period aggregation |
| Cumulative input filters/offsets and `period_agg` | Retained with an unsupported diagnostic; not executed | Source parameters retained |
| Derived aliases | Unmodified input aliases resolve to their native metric for execution | Original source expression and declared input descriptors retained |
| Ratio and derived input modifiers | Filtered simple inputs use private aggregates. Offsets, nested filtered calculations and unresolved templates produce unsupported diagnostics. With models present, offset calculations, filtered calculations without a unique simple input and their dependents stay in source metadata. | Aliases, offsets and filters are retained. Editing a bound helper, its source aggregate, the enclosing filter or the compiled expression requires reconciling the stored descriptors. |
| Conversion metrics | Source definitions stay in graph metadata without a queryable funnel metric. | Legacy definitions are restored. Lowering a simple metric combines its filters with the conversion input's filter. Unrepresentable inputs are rejected. |
| Saved queries | Retained as graph metadata with an unsupported execution diagnostic | Query parameters, exports and source configuration restored |
| Semi-additive measures | Window choice and groupings are mapped natively. Entity groupings use their backing columns. | Unchanged groupings retain source entity names. |
| Natural entities / SCD joins | Natural entities produce an unsupported diagnostic for SCD joins. | Source entities and time dimension validity parameters are retained. |

The adapter stores source-only definitions separately from executable graph fields. Preserving a property for a source roundtrip does not mean it is used by sqlctx's query engine. Fidelity reports distinguish retained but unsupported execution from native mappings.

Export is not a complete dbt project generator. It reports unsupported SQL-only models, relationship kinds without a foreign-entity mapping, and metrics that cannot become legacy measures. Warehouse qualification is lost when a table is lowered to `ref('model_name')`, and is reported as an approximation. Validate exported source in the destination dbt project, including its model refs, time spine and project configuration.
