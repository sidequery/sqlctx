//! Yardstick measures for DuckDB. See sqlctx-duckdb/src/measures/README.md
//! for the source revision, integration details and MIT license.
//!
//! Implementation of Julian Hyde's "Measures in SQL" paper (arXiv:2406.00251).

pub mod error;
pub mod ffi;
pub mod parser_ffi;
pub mod sql;

pub use error::{Result, YardstickError};
