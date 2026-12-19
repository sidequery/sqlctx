#pragma once

#include "duckdb/common/string.hpp"

namespace duckdb {
class ClientContext;
struct DBConfig;

inline const char *SqlctxFilterContext(bool measure_view, bool aggregate) {
    return measure_view && !aggregate ? "declared" : "caller";
}

string SqlctxMetricFilterSummary(ClientContext &context, const string &sql);
string SqlctxExplainSelectBody(const string &sql);
void RegisterSqlctxMetricExplain(DBConfig &config);
} // namespace duckdb
