#pragma once

#include "sqlctx_compat.hpp"

namespace duckdb {
class ExtensionLoader;

// Compatibility functions preserve native DuckDB aggregate-state types and
// compound formulas through SQLCtx recomputation, storage and combination.
void RegisterSqlctxAggregateStateFunctions(ExtensionLoader &loader);
} // namespace duckdb
