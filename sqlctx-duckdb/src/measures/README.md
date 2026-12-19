# Yardstick measures in SQLCtx

This directory and [the Rust measure compiler](../../../sqlctx-rs/src/duckdb_measures)
adapt the C++ frontend and Rust implementation from
[sidequery/yardstick at afa1d9d](https://github.com/sidequery/yardstick/tree/afa1d9d2257e9d1132fcf3a68e9442b4897bc933).
The [upstream README](https://github.com/sidequery/yardstick/blob/afa1d9d2257e9d1132fcf3a68e9442b4897bc933/README.md#license)
identifies the license as MIT.

On DuckDB 2, SQLCtx registers one parser and routes measure statements to
this frontend. It shares the aggregate-state helpers and DuckDB catalog
with SQLCtx models. The `duckdb-measures` feature links the Rust implementation
into the same extension. DuckDB 1.5 uses SQLCtx's compatibility frontend.

When updating the imported code, update the [test inventory](../../test/yardstick_upstream.json)
and the vendored `measures.test` together. Run the [unchanged upstream suite](../../test/README.md#unchanged-upstream-yardstick-gate)
and SQLCtx's model and measure tests against the same binary.

## MIT License

Copyright (c) 2025–2026 Nico Ritschel

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
