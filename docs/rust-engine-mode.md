# Rust Engine Mode

Rust engine mode is the explicit product surface for opting into the native Rust runtime from Python-facing workflows.

## Modes

| Mode | Behavior |
|---|---|
| `python` | Use Python validation, compilation, and rewrite paths. |
| `rust` | Use the versioned Rust semantic-input path; reject unavailable or unsupported requirements unless fallback is enabled. |
| `auto` | Select Rust when supported; permit Python fallback for typed unavailable or unsupported requirements. |

The current supported boundary and conformance evidence are documented in
[Semantic input contract](semantic-input.md). Invalid definitions and unexpected
compiler failures remain errors in every mode. Automatic fallback does not hide
those failures. Fallback diagnostics are written to stderr; SQL and data remain
on stdout.

## CLI

Install the CLI with the Rust extra from PyPI:

```bash
uv tool install "sqlctx[rust]"
```

For a project environment, use `uv add "sqlctx[rust]"` and run the commands below
with `uv run`. Python is the default engine. Select Rust explicitly for each command.

Validation:

```bash
sqlctx validate ./models --engine rust
```

Semantic SQL dry run:

```bash
sqlctx query "select orders.total_revenue from metrics" --models ./models --engine rust --dry-run
```

Semantic SQL rewrite without execution:

```bash
sqlctx rewrite "select orders.total_revenue from metrics" --models ./models --engine rust
```

Fallback:

```bash
sqlctx query "select orders.total_revenue from metrics" --models ./models --engine rust --fallback
```

## Config

```yaml
runtime:
  engine: rust
  fallback: false
```

CLI `--engine` and `--fallback/--no-fallback` override config values for the command invocation.

## Python API

```python
layer = SemanticLayer(engine="rust")
```

This enables:

- Rust-backed query reference validation.
- Rust-backed structured query compilation.
- No Python SQL string verification, because Rust and Python SQL do not need byte-for-byte parity.

```python
layer = SemanticLayer(engine="rust", fallback=True)
```

This permits Python fallback when the Rust extension's versioned entrypoints are
unavailable or a required capability is unsupported. Other compiler errors
propagate. `layer.last_engine_selection` reports the selected engine and reason.

## Running without SQLGlot

With a matching native extension, `--engine rust --no-fallback` can load native
YAML and SQL models, validate, compile, explain, rewrite and execute queries
with both `sqlglot` and `sqlglotc` absent. Polyglot parses the SQL in Rust.
Python still handles configuration, database connections and result delivery.
The Python engine remains the default, so a normal package install still
includes SQLGlot. Keep it installed for Python fallback, older extension
compatibility and external format adapters that use it.

To reproduce the isolated CI environment in a fresh checkout, run

```bash
uv sync --python 3.13 --frozen --no-default-groups --extra rust --extra dev --extra postgres \
  --no-install-package sqlglot --no-install-package sqlglotc
.venv/bin/sqlctx query --engine rust --no-fallback --models examples/ecommerce/models \
  --connection duckdb:///:memory: --metric orders.revenue --dry-run
SQLCTX_ENGINE=rust .venv/bin/python -m pytest --noconftest -o addopts= -q tests/sqlglot_free
```

Use the environment's executables directly so a dependency sync cannot
reinstall the omitted packages. Set `SQLCTX_ENGINE=rust` before creating
standalone definitions in Python, or construct them inside a Rust layer's
context manager. This selects the native parser even when both parsers are
installed.

## Legacy Env Vars

The older environment variables still work for CI and migration tests:

- `SQLCTX_RS_SQL_GENERATOR`
- `SQLCTX_RS_QUERY_VALIDATION`
- `SQLCTX_RS_REWRITER`
- `SQLCTX_RS_SQL_GENERATOR_VERIFY`
- `SQLCTX_RS_NO_FALLBACK`

They should not be the primary documented user interface.
