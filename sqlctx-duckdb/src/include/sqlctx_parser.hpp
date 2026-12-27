#pragma once

#include "sqlctx_compat.hpp"
#include "duckdb/parser/parser.hpp"
#include "duckdb/parser/statement/extension_statement.hpp"
#include "duckdb/planner/binder.hpp"
#include "duckdb/planner/operator_extension.hpp"

namespace duckdb {
class ExtensionLoader;
struct SqlctxDefinitionStore;
struct SqlctxCatalogSnapshot;

struct SqlctxParserInfo : ParserExtensionInfo {
    explicit SqlctxParserInfo(DatabaseInstance &database_p) : database(database_p) {}
    DatabaseInstance &database;
    shared_ptr<ParserExtensionInfo> measures;
};

struct SqlctxParseData : ParserExtensionParseData {
    // Definitions carry source only. Mutation is deferred until execution.
    string operation;
    string content;
    bool replace = false;
    bool explicit_semantic = false;
    bool batch_temporary = false;
    idx_t batch_remaining_queries = 1;
    unique_ptr<SQLStatement> statement;

    unique_ptr<ParserExtensionParseData> Copy() const override;
    string ToString() const override;
};

unique_ptr<SQLStatement> SqlctxStatement(unique_ptr<SqlctxParseData> data);
unique_ptr<SqlctxParseData> ParseSqlctxDefinition(const string &sql);
ParserOptions SqlctxContextParserOptions(ClientContext &context);
struct SqlctxPublicQueryPlan {
    string sql;
    string explanation;
};
// Public inspection uses the same caller catalog and semantic relation routing
// as execution, without executing queries or emitting runtime warnings.
SqlctxPublicQueryPlan PlanSqlctxPublicQuery(ClientContext &context, const string &sql, bool explain);
void CheckSqlctxMeasureScope(const string &sql);
void ApplySqlctxPrepareTypes(SQLStatement &statement, const string &type_list);
unique_ptr<SQLStatement> WrapSqlctxQuery(unique_ptr<SQLStatement> statement, bool explicit_semantic = false,
                                       const string &source_override = "", const ParserOptions *parser_options = nullptr);
#if SQLCTX_GRAMMAR_EXTENSION
void DeferSqlctxMeasureSelect(SelectStatement &query, const string &sql, const ParserOptions &options);
#endif

ParserOverrideResult sqlctx_parser_override(ParserExtensionInfo *, const string &, ParserOptions &);
#if SQLCTX_TOKEN_PARSE_FN
ParserExtensionParseResult sqlctx_parse(ParserExtensionInfo *, const vector<SimpleToken> &);
#else
ParserExtensionParseResult sqlctx_parse(ParserExtensionInfo *, const string &);
#endif
ParserExtensionPlanResult sqlctx_plan(ParserExtensionInfo *, ClientContext &,
                                         unique_ptr<ParserExtensionParseData>);
BoundStatement sqlctx_bind(ClientContext &, Binder &, OperatorExtensionInfo *, SQLStatement &);
unique_ptr<SQLStatement> CompileSqlctxModelStatement(ClientContext &context, SQLStatement &statement,
                                                   const string &source_sql = "", bool report_warnings = true,
                                                   bool explicit_semantic = false);
bool HasSqlctxModelSource(ClientContext &context, SQLStatement &statement,
                          SqlctxDefinitionStore *definitions = nullptr, bool explicit_semantic = false);
void QualifySqlctxPhysicalSources(ClientContext &context, QueryNode &query, const SqlctxCatalogSnapshot &snapshot,
                                  bool explicit_semantic);
unique_ptr<SQLStatement> ParseSqlctxModelStatement(ParserExtensionInfo *info, const string &sql,
                                                  const ParserOptions &options);
void RegisterSqlctxRouting(DatabaseInstance &db);
void RegisterSqlctxQueryCarrier(ExtensionLoader &loader);

struct SqlctxParserExtension : ParserExtension {
    SqlctxParserExtension() {
        parse_function = sqlctx_parse;
        plan_function = sqlctx_plan;
        parser_override = sqlctx_parser_override;
    }
};

struct SqlctxOperatorExtension : OperatorExtension {
    SqlctxOperatorExtension() { Bind = sqlctx_bind; }
    string GetName() override { return "sqlctx"; }
    unique_ptr<LogicalExtensionOperator> Deserialize(Deserializer &) override;
};

// On hosts with the native grammar API, LOAD registers a composable grammar.
// Parsing retains an explicitly selected caller grammar and never changes it.
shared_ptr<ParserExtensionInfo> RegisterSqlctxGrammar(DatabaseInstance &db);
shared_ptr<ParserExtensionInfo> RegisterMeasureSQL(ExtensionLoader &loader);
bool ParseSqlctxGrammar(ParserExtensionInfo *, const string &, const ParserOptions &,
                           vector<unique_ptr<SQLStatement>> &statements);

} // namespace duckdb
