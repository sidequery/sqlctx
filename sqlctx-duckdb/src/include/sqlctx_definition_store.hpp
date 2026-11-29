#pragma once

#include "duckdb/main/client_context.hpp"
#include "duckdb/parser/parser_extension.hpp"
#include "duckdb/planner/bound_statement.hpp"

namespace duckdb {

class Binder;
struct DBConfig;

struct SqlctxStoredView {
    string catalog;
    string schema;
    string name;
    string definition_sql;
    // Query-local compiler name; the durable identity is the three fields above.
    string key;
};

struct SqlctxDefinitionStore {
    string table;
    string catalog;
    bool exists = false;
    string guard_token;
    vector<SqlctxStoredView> views;
};

string SqlctxDefinitionTable(const ClientContext &context);
string SqlctxViewModelKey(const string &catalog, const string &schema, const string &name);
bool SqlctxDefinitionStoreBypassed();
void RegisterSqlctxDefinitionStore(DBConfig &config);
SqlctxDefinitionStore ReadSqlctxDefinitionStore(ClientContext &context);
optional_ptr<SqlctxStoredView> FindSqlctxStoredView(ClientContext &context, SqlctxDefinitionStore &store,
                                                  const string &catalog, const string &schema, const string &name);

// The caller validates the declaration and chooses its canonical identity.
// Store writes run at execution, under the caller's transaction and guard.
BoundStatement BindSqlctxDefinitionWrite(ClientContext &context, Binder &binder, const SqlctxDefinitionStore &store,
                                         const SqlctxStoredView &view, bool drop = false);
ParserExtensionPlanResult PlanSqlctxDefinitionWrite(ClientContext &context, const SqlctxDefinitionStore &store,
                                                     const SqlctxStoredView &view, bool drop = false);
unique_ptr<SQLStatement> RewriteSqlctxStoredDDL(ClientContext &context, SQLStatement &statement);
ParserExtensionPlanResult PlanSqlctxStoredDDL(ClientContext &context, const string &sql);

} // namespace duckdb
