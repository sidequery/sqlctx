#pragma once

#include "sqlctx_catalog.hpp"

namespace duckdb {
// Compile each measure cell at its final grouping grain before DuckDB rotates
// it into output columns. Returns true when a measure cell or an explicitly
// precomputed measure input was lowered.
bool LowerSqlctxMeasurePivots(ClientContext &context, QueryNode &query, const SqlctxCatalogSnapshot &snapshot);

// Pivot staging queries use the same catalog and CTE resolution as ordinary
// SELECTs before their cells reach the shared model compiler.
unique_ptr<QueryNode> CompileSqlctxPivotCells(ClientContext &context, unique_ptr<QueryNode> query,
                                            const SqlctxCatalogSnapshot &snapshot);
}
