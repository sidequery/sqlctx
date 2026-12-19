# Engine selection and migration

Install the CLI with `uv tool install sqlctx`, or use `uv add sqlctx` and
prefix commands with `uv run` in a project. Normal installs select the
engine by platform.

| Environment | Default | Native dependency |
|---|---|---|
| CPython 3.11+ on Linux or macOS, x86-64 or ARM64 | `auto` | Matching `sqlctx-rs` |
| CPython 3.11+ on Windows, x86-64 | `auto` | Matching `sqlctx-rs` |
| Other platforms and interpreters, including [Pyodide](pyodide.md) | `python` | None required |

The published `cp311-abi3` wheels require a GIL-enabled CPython build.
Free-threaded CPython 3.13 and 3.14 on the listed platforms still request
`sqlctx-rs` and require a source build with a Rust toolchain.

`auto` tries Rust first for semantic validation, query compilation, and SQL
rewriting. The CLI still uses Python for external format adapters, configuration,
database connections, and results. Imported models reach the compiler through
the same [semantic input](semantic-input.md) as native projects.

## Check which engine ran

With the [quickstart model](../README.md#60-second-quickstart), run

```bash
sqlctx validate ./models
sqlctx --verbose query --models ./models --metric orders.revenue --dry-run
sqlctx rewrite "select orders.revenue from orders" --models ./models --engine rust
```

The dry run writes SQL to stdout and engine diagnostics to stderr. Use
`--verbose` to see a successful selection. A fallback includes the reason.
`--quiet` suppresses these diagnostics.

| Option | Behavior |
|---|---|
| `--engine auto` | Try Rust and allow Python fallback. Use `--no-fallback` to require Rust. |
| `--engine rust` | Require Rust. Use `--fallback` to explicitly allow Python fallback. |
| `--engine python` | Use Python throughout the semantic compiler. |

Fallback is limited to a backend reported as unavailable
(`RustBackendUnavailableError`) or an explicitly unsupported capability
(`UnsupportedSemanticFeaturesError`). Invalid definitions, bad references,
access denials, and unexpected compiler failures remain errors. A database
error never causes a retry with the other compiler.

## Upgrading and overriding the default

Existing `sqlctx[rust]` and `sqlctx[full]` requirements still request the
matching binding outside Emscripten, including on platforms where it must
build from source. Where Python is the default, select `--engine rust` to use it.

Refresh your project's lockfile when upgrading so the resolver includes the
matching native version. The CLI resolves overrides in the following order
before using the platform default.

1. Command-line `--engine`.
2. The CLI project's `runtime.engine` in `sqlctx.yaml`.
3. The process environment variable `SQLCTX_ENGINE`.

To retain Python for a project, set

```yaml
runtime:
  engine: python
```

For a single process, set `SQLCTX_ENGINE=python` before starting sqlctx.
To require Rust in CI even when a project normally permits fallback, run
`sqlctx validate ./models --engine rust --no-fallback`. For a project-wide
fallback policy, set `runtime.fallback` to `true` or `false` alongside
`engine: rust` or `engine: auto`. That policy applies when the selected
engine matches the configured engine. `--fallback` and `--no-fallback`
override it for the command.

When comparing engines, check the returned columns and rows. Generated
SQL can differ in formatting, quoting, and query structure.

## Troubleshooting

- **Installation fails while resolving or building `sqlctx-rs`.** Engine flags
  apply only after installation. Check that the package index or private mirror
  has the exact matching release and a compatible wheel. A source build
  requires Rust. On Alpine, also check DuckDB availability. See
  [packaging](rust-native-runtime-packaging.md).
- **A query uses Python unexpectedly.** Check the project and environment
  overrides. Repeat the dry run with `--engine rust --no-fallback` to expose
  the native error. In a checkout, `uv sync --locked` builds the matching
  extension for supported platforms. Run the CLI with `uv run sqlctx` there.
- **An external format fails to load.** Install its Python adapter dependencies.
  Changing the compiler does not change the importer.

## Python API

`SemanticLayer()` follows the same platform and environment defaults.
`SemanticLayer(engine="python")` forces Python. To require Rust and inspect
the outcome after compilation, use

```python
from sqlctx import SemanticLayer, load_from_directory

layer = SemanticLayer(engine="rust")
load_from_directory(layer, "./models")
sql = layer.compile(metrics=["orders.revenue"])
print(layer.last_engine_selection)
```

Set `fallback=True` to allow the same two fallback conditions as the CLI.
`last_engine_selection` reports the engine and any fallback reason.

## Running without SQLGlot

With a matching native extension, `--engine rust --no-fallback` can load native
YAML and SQL models, validate, compile, explain, rewrite and execute queries
with both `sqlglot` and `sqlglotc` absent. Polyglot parses the SQL in Rust.
Normal installations retain SQLGlot for Python fallback, compatibility with
older extensions, and external format adapters that use it.

To reproduce the isolated CI environment in a fresh checkout, run

```bash
uv sync --python 3.13 --frozen --no-default-groups --extra dev --extra postgres \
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

## Legacy environment variables

CI and migration tests can still exercise legacy Python API routing with
the following controls when no engine or `SQLCTX_ENGINE` is set.

- `SQLCTX_RS_SQL_GENERATOR`
- `SQLCTX_RS_QUERY_VALIDATION`
- `SQLCTX_RS_REWRITER`
- `SQLCTX_RS_SQL_GENERATOR_VERIFY`
- `SQLCTX_RS_NO_FALLBACK`

Use `SQLCTX_ENGINE` for new deployments.
