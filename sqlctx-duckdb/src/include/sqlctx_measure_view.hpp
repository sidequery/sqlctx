#pragma once

#include "sqlctx_parser.hpp"

namespace duckdb {

struct SqlctxMeasureTarget {
    string catalog;
    string schema;
    string name;
    bool temporary = false;
    bool replace = false;
    bool if_not_exists = false;
};

struct SqlctxMeasureDefinition {
    string content;
    string definition_sql;
    string visible_sql;
    vector<string> virtual_measures;
};

SqlctxMeasureTarget SqlctxMeasureViewTarget(const string &sql);
SqlctxMeasureDefinition LowerSqlctxMeasureView(ClientContext &context, const string &sql, const string &model_key);
unique_ptr<SqlctxParseData> ParseSqlctxStoredDefinition(const string &sql, const string &model_key,
                                                       const string &old_catalog = "", const string &new_catalog = "",
                                                       ClientContext *shared_context = nullptr);
ParserExtensionPlanResult PlanSqlctxMeasureView(ClientContext &context, const string &sql, bool batch_temporary = false,
                                                idx_t batch_remaining_queries = 1);

} // namespace duckdb
