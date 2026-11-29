#pragma once

#include "sqlctx_catalog.hpp"

namespace duckdb {
class ExtensionLoader;

// Keep diagnostics in execution expressions: binding and nonexecuting EXPLAIN
// must never log warnings or add another statement/result to the caller.
void HandleSqlctxWarnings(ClientContext &context, const string &warnings);
string WrapSqlctxQueryWarnings(const string &query_sql, const string &warnings);
string CompileSqlctxWithWarnings(const SqlctxCatalogSnapshot &snapshot, const string &sql,
                                string *collected_warnings = nullptr, bool wrap_runtime_warnings = true);
void RegisterSqlctxWarnings(ExtensionLoader &loader);
} // namespace duckdb
