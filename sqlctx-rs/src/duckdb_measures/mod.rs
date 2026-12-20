//! Yardstick measures for DuckDB, adapted from <https://github.com/sidequery/yardstick>.
//! See the accompanying LICENSE for the MIT notice and
//! sqlctx-duckdb/src/measures/README.md for the integration details.
//!
//! Implementation of "Measures in SQL" by Julian Hyde and John Fremlin (arXiv:2406.00251).

pub mod error;
pub mod ffi;
pub mod parser_ffi;
pub mod sql;

pub use error::{Result, YardstickError};
