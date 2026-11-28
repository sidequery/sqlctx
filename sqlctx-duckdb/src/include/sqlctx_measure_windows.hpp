// Adapted from sidequery/yardstick (MIT), revision 2b1318402b6be22b6417de5c83523f4b558c621f.
#pragma once

#include "sqlctx_compat.hpp"

#if SQLCTX_GRAMMAR_EXTENSION
#include "duckdb/common/common.hpp"
#include "duckdb/common/pair.hpp"
#include "duckdb/parser/parser_options.hpp"

namespace duckdb {

class SelectNode;
class QueryNode;

// Expand visible projection stars before adding hidden provenance columns.
void ExpandSqlctxMeasureProjectionStars(SelectNode &select, const vector<QueryNode *> &scopes = {});

enum class WindowContextType { ALL, ALL_GLOBAL, SET, WHERE, VISIBLE };

struct WindowContextModifier {
    WindowContextType type;
    string dimension;
    string value;
};

struct MeasureWindowSource {
    string key;
    string relation_name;
    string alias;
    string clean_select_sql;
    bool grouped = false;
    vector<pair<string, string>> dimensions;
};

struct MeasureWindowCall {
    string marker_name;
    string source_key;
    string expression_sql;
    vector<WindowContextModifier> modifiers;
};

// Windows select a set of original base-row identities. Repeated identities
// introduced by joins never multiply a measure, while identical original rows
// retain their independent identities.
string RewriteSqlctxMeasureWindows(const string &scope_sql, const vector<MeasureWindowSource> &sources,
                                   const vector<MeasureWindowCall> &calls, const vector<string> &visible_ctes,
                                   const vector<string> &binding_ctes, const ParserOptions &options);

} // namespace duckdb
#endif
