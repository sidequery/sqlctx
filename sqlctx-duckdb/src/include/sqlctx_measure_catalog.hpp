#pragma once

#include "sqlctx_catalog.hpp"
#include "sqlctx_measure_view.hpp"

namespace duckdb {

class CatalogEntry;

// Only views carrying SQLCtx's declaration metadata are semantic relations.
// All other tables/views retain DuckDB's ordinary namespace precedence.
bool SqlctxIsNativeMeasureView(const CatalogEntry &entry);
bool ResolveSqlctxMeasureView(ClientContext &context, const string &catalog, const string &schema,
                              const string &name, SqlctxMeasureTarget &target, string &key);
void RefreshSqlctxNativeMeasureView(ClientContext &context, const SqlctxMeasureTarget &target);
void AppendSqlctxNativeMeasureViews(ClientContext &context, SqlctxCatalogSnapshot &snapshot, bool temporary_only = false);
case_insensitive_map_t<string> SqlctxMeasureModelNames(ClientContext &context, const SqlctxCatalogSnapshot &snapshot);
string ResolveSqlctxCatalogModel(ClientContext &context, const SqlctxCatalogSnapshot &snapshot, const string &name);
void RelocateSqlctxSources(QueryNode &query, const string &old_catalog, const string &new_catalog);

} // namespace duckdb
