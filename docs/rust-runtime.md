# Rust Native Runtime

The Python CLI and API default to `auto` on supported CPython platforms.
They try Rust first for semantic validation, query compilation, and SQL
rewriting. Other platforms, including Pyodide, default to Python. See
[engine selection and migration](rust-engine-mode.md) for platform coverage,
overrides, and fallback rules.

The CLI uses the [Python adapters](compatibility/index.md) to import external
formats and passes the resulting [semantic graph](semantic-input.md) to
the compiler. You can query imported models directly. To export a native
project for the standalone Rust CLI or another consumer, run

```bash
mkdir -p ./native-models
sqlctx convert ./adapter-project --to sqlctx --output ./native-models/sqlctx.yml
sqlctx validate ./native-models --engine rust
```

## Native project files

The [native format](native-format.md) supports the following inputs.

- Native YAML projects.
- Native SQL definition files.
- Mixed directories containing native YAML and native SQL files.

The current native format version is `1`. Missing `version` is treated as version `1` for compatibility, but new exports and docs should include `version: 1`.

Rust preserves `source_uri` as native metadata. To compile or rewrite a query,
the model must also provide a concrete `table` or `sql` source.

The standalone Rust runtime also has direct readers for a subset of external
formats, including Cube YAML and [Ossie](compatibility/ossie.md#rust-forward-import-status).
These have separate coverage from the Python adapters. See
[runtime packaging](rust-native-runtime-packaging.md) for the distinction
between the standalone binary and the Python extension.

## Compatibility Checks

Run the shared native fixture checks from the repository root.

```bash
uv run pytest tests/native_compat -v
cd sqlctx-rs && cargo test --test native_fixtures
```

CI runs these in the `Native Compatibility` job.

The shared fixture suite currently includes executable coverage for basic models, joins, fanout-safe symmetric aggregation, many-to-many joins, parameters in filters, embedded SQL definitions, SQL frontmatter definitions, default time dimensions, segments, derived/ratio metrics, table calculations, and pre-aggregation routing. `source_uri` is covered as a validation-only load fixture and query compilation rejects it until a concrete table or SQL source is provided.
