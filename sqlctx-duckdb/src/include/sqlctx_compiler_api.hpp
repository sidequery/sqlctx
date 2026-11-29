#pragma once

#include "sqlctx.h"
#include "sqlctx_compat.hpp"

namespace duckdb {

// Native measure payloads require all three AST lowerers. Legacy DuckDB builds
// compile no-op binding hooks, so retain the portable compiler contract there.
#if SQLCTX_GRAMMAR_EXTENSION
static constexpr auto CreateSqlctxHostCompiler = sqlctx_compiler_create_native;
static constexpr auto RewriteSqlctxHostSnapshot = sqlctx_snapshot_rewrite_native;
static constexpr auto RewriteSqlctxHostSnapshotWithWarnings = sqlctx_snapshot_rewrite_with_warnings_native;
static constexpr auto ExplainSqlctxHostSnapshot = sqlctx_snapshot_plan_explanation_native;
#else
static constexpr auto CreateSqlctxHostCompiler = sqlctx_compiler_create;
static constexpr auto RewriteSqlctxHostSnapshot = sqlctx_snapshot_rewrite;
static constexpr auto RewriteSqlctxHostSnapshotWithWarnings = sqlctx_snapshot_rewrite_with_warnings;
static constexpr auto ExplainSqlctxHostSnapshot = sqlctx_snapshot_plan_explanation;
#endif

} // namespace duckdb
