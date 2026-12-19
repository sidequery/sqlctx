#pragma once

#include "sqlctx_catalog.hpp"
#include "sqlctx_measure_view.hpp"

namespace duckdb {

class CatalogEntry;
struct CreateViewInfo;
inline constexpr const char *SQLCTX_MEASURE_CATALOG_TAG = "sqlctx_measure_catalog";
#if SQLCTX_GRAMMAR_EXTENSION
inline constexpr const char *SQLCTX_NATIVE_MEASURE = "sqlctx_native_measure";
void PersistSqlctxMeasureProjection(BoundStatement &bound, const string &name, const string &declaration);
#endif

void PersistSqlctxMeasureMetadata(ClientContext &context, BoundStatement &bound, const string &declaration);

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
