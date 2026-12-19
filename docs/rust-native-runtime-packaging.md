# Rust runtime packaging

On supported CPython platforms the Python package requires the matching Rust
binding. The CLI defaults to [`auto` mode](rust-engine-mode.md) and tries Rust first.
The standalone Rust CLI, browser module, and DuckDB extension have their own
release paths.

| Artifact | Metadata | Release workflow | Qualification |
|---|---|---|---|
| Python `sqlctx` | Root `pyproject.toml` | `publish.yml` | Full suite, built wheel and DAX smoke; separate Pyodide CI |
| Python `sqlctx-rs` (`sqlctx_rs` import) | `sqlctx-rs/pyproject.toml` | `publish.yml`, separate `sqlctx-rs-wheels.yml` | Install and smoke each actual native wheel, plus sdist creation |
| Rust `sqlctx` crate and base CLI | `sqlctx-rs/Cargo.toml` | `rust-runtime-release.yml` | Crate package/dry-run, packaged CLI compilation smoke |
| Rust CLI and companion binaries | `sqlctx-rs/Cargo.toml` | `release-rust-binaries.yml` | Explicit existing release tag, matching crate version, binary smoke |
| Browser `sqlctx-wasm` | `sqlctx-wasm/package.json` | `wasm-package-release.yml` | WASM and consumer smoke tests |
| DuckDB extension | `sqlctx-duckdb/Makefile` | `duckdb-extension-release.yml` | Pinned DuckDB build and sqllogictests |

Workflow files live in `.github/workflows/`. The Python `sqlctx` and
`sqlctx-rs` packages share a version. The Rust crate and WASM package have
independent versions. The DuckDB extension is tied to the DuckDB build version, currently
`v2.0.1` or `v1.5.6`. Select the artifact matching the host version and platform.

## Install from a checkout

From the repository root, use the local binding pinned by the project.
Building from source requires a Rust toolchain on native targets.

```bash
uv sync --locked
uv run sqlctx validate examples/ecommerce/models --engine rust --no-fallback
```

To test the binding alone in an existing consumer project at `../consumer`,
run the following from the sqlctx checkout.

```bash
uv add ./sqlctx-rs --project ../consumer
```

The release wheel enables the `python` feature. The Python CLI runs generated
SQL through its database adapters. Native ADBC execution requires a separate
source build with `python-adbc` and a database driver. Pyodide uses the
[Python core](pyodide.md) without native wheels.

To build the standalone Rust CLI, run

```bash
cargo install --path sqlctx-rs --locked
sqlctx compile --models ./models --metric orders.revenue
```

The Rust and Python CLIs both use the executable name `sqlctx`; choose an
isolated installation or invoke the desired binary by its full path. The base
Rust release uses default features and is a compiler/rewriter. It does not include
ADBC execution or the optional server, MCP, LSP, and workbench binaries. The
`release-rust-binaries.yml` workflow attaches a separate companion-binary bundle
to an explicitly selected existing release. Its service features still do not
enable ADBC. Neither artifact silently substitutes the Python CLI.

Rust directly accepts native YAML/SQL, Cube YAML, and OSI YAML. Other source
formats continue through the Python import and migration path. See
[rust-engine-mode.md](rust-engine-mode.md) for the graph handoff and engine contract.

For DuckDB build/load instructions, use [duckdb-extension.md](duckdb-extension.md).
The release workflow currently produces Linux amd64 artifacts only. Community
registry publication, signing, and additional platforms remain separate work;
`INSTALL sqlctx FROM community` is not an established installation path here.

## Release checks and publication boundaries

`publish.yml` checks for a source distribution and seven `cp311-abi3` wheels
for the runtime before uploading the Python packages. It publishes
`sqlctx-rs` before `sqlctx` so installers can resolve the exact pin.
Private package mirrors must also carry the matching binding on those targets.

The Rust crate/CLI, wheel, and DuckDB workflows support manual qualification with
publication inputs left false. Changes to those workflows also run qualification
on pull requests. The wheel workflow tests the Python package with the matching
native wheel on manylinux and macOS (x86-64 and ARM64) and Windows (x86-64).
It checks engine selection, then removes the native binding to exercise
runtime fallback. On musllinux (x86-64 and ARM64), Alpine checks the
standalone binding only. Installing the full CLI there also requires a
compatible DuckDB build. The CLI smoke compiles a model from a temporary
directory using the packaged executable. Production release jobs do not restore
or publish compiler caches.

Publishing remains an explicit operational action. Existing tag triggers can
attach GitHub assets or publish the WASM package; manual publish/release flags
must not be enabled for qualification. Some workflows skip publishing when their
registry token is absent, so a green build alone does not prove publication.
Verify registry and release assets separately after any authorized release.
