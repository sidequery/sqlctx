#pragma once

#include "sqlctx_compat.hpp"
#include "duckdb/parser/parser.hpp"

namespace duckdb {
class QueryNode;
class ClientContext;

void LowerSqlctxAggregateDecorations(ClientContext &context, QueryNode &query);
bool RequiresSqlctxAggregateLowering(QueryNode &query);

#if SQLCTX_GRAMMAR_EXTENSION
struct BoundStatement;

// Schema inspection shares the caller's transaction and lexical CTE scopes.
// These bind-only plans are never executed or inserted into runtime SQL.
class SqlctxMeasureBindScope {
public:
    explicit SqlctxMeasureBindScope(ClientContext &context);
    ~SqlctxMeasureBindScope();
private:
    ClientContext *previous;
};
ClientContext *CurrentSqlctxMeasureContext();

class SqlctxMeasureCteBindScope {
public:
    explicit SqlctxMeasureCteBindScope(const vector<unique_ptr<QueryNode>> *context);
    SqlctxMeasureCteBindScope(const vector<string> &queries, const ParserOptions &options);
    ~SqlctxMeasureCteBindScope();
private:
    vector<unique_ptr<QueryNode>> definitions;
    const vector<unique_ptr<QueryNode>> *previous;
};
const vector<unique_ptr<QueryNode>> *CurrentSqlctxMeasureCtes();
// Canonical model keys are schema-only CTEs during window probes. They need
// not correspond to physical DuckDB views (external definitions do not).
class SqlctxMeasureSourceBindScope {
public:
    SqlctxMeasureSourceBindScope(const vector<pair<string, string>> &sources, const ParserOptions &options);
    ~SqlctxMeasureSourceBindScope();
private:
    vector<unique_ptr<QueryNode>> definitions;
    const vector<unique_ptr<QueryNode>> *previous;
};
BoundStatement BindSqlctxMeasureProbe(QueryNode &probe, const vector<QueryNode *> &local_scopes = {});

inline vector<unique_ptr<ParsedExpression>> ParseSqlctxMeasureExpressions(
    const string &sql, const ParserOptions &options = SqlctxBuiltinParserOptions()) {
    Parser parser(options);
    return parser.ParseExpressionList(sql);
}

bool IsSqlctxMeasureAggregate(const string &name);
void RemoveSqlctxContextDimensions(unique_ptr<ParsedExpression> &expression,
                                  const vector<unique_ptr<ParsedExpression>> &dimensions,
                                  const string &source_alias);
unique_ptr<ParsedExpression> LowerSqlctxVisibleJoin(const string &source_alias, const string &query_sql,
                                                  const vector<string> &excluded_dimensions,
                                                  const ParserOptions &options);
string DecorateSqlctxMeasureExpression(const string &measure_expression, const string &call_sql,
                                      const vector<pair<string, string>> &dimensions,
                                      const vector<string> &qualifiers, const ParserOptions &options,
                                      bool preserve_dimension_qualifiers = false);
#endif
} // namespace duckdb
