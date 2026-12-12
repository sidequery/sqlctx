#pragma once

#include "duckdb/main/client_context.hpp"
#include "duckdb/parser/parser_extension.hpp"

namespace duckdb {

class QueryNode;
struct SqlctxDefinitionStore;

struct SqlctxCatalogSnapshot {
    string payload;
    string active_model;
    string catalog;
    shared_ptr<SqlctxDefinitionStore> definitions;
    // Public discovery names for compiler-only measure-view identities.
    case_insensitive_map_t<string> measure_names;
    // Ordinary CREATE VIEW stores compiled SQL. Do not specialize it to the
    // caller's attributes. Empty for sessions without attributes.
    string view_payload;
};

// Resolve definitions against the caller's current catalog transaction. Legacy
// sidecars are read only when no native snapshot exists and are never modified.
// Only the durable snapshot can be exported or used as a mutation base. The
// query snapshot can also contain private models for DuckDB and shared views.
SqlctxCatalogSnapshot ReadSqlctxDurableCatalog(ClientContext &context, const string &catalog = "");
SqlctxCatalogSnapshot ReadSqlctxCatalog(ClientContext &context, const string &catalog = "", bool durable_only = false);
vector<string> SqlctxCatalogNames(ClientContext &context);
bool SqlctxIsMeasureView(ClientContext &context, const string &name, const string &catalog = "");
bool SqlctxIsSemanticView(ClientContext &context, const string &name, const string &catalog = "");

// Physical sources compiled from a model belong to its catalog, even when the
// caller selected it through an attachment from a different current database.
void QualifySqlctxSources(ClientContext &context, QueryNode &node, const string &catalog);
void BindSqlctxSourceNames(ClientContext &context, QueryNode &node);

// Virtual semantic relations are exposed through the host's standard catalogs.
bool SqlctxPhysicalRelationExists(ClientContext &context, const string &model, const string &catalog = "");

struct SqlctxPhysicalRelation {
    string catalog;
    string schema;
    case_insensitive_set_t columns;
    // Columns are unknown (e.g. an unbound view); treat every name as physical.
    bool all_columns = false;

    bool HasColumn(const string &name) const { return all_columns || columns.count(name); }
};

// Rust errors arrive as "Error: [context: ]Validation error: ..."; drop the labels.
string SqlctxErrorText(string error);

// The result type of one semantic field, bound against the current database.
LogicalType SqlctxFieldType(ClientContext &context, const string &snapshot, const string &model,
                                const string &field, const string &catalog = "");

// The table or view an unqualified name binds to natively, if any.
bool SqlctxFindPhysicalRelation(ClientContext &context, const string &name, SqlctxPhysicalRelation &relation);
void RegisterSqlctxDiscovery(DatabaseInstance &db);

void RegisterSqlctxCatalogRead(ClientContext &context, StatementProperties &properties, const string &catalog = "");
void RegisterSqlctxCatalogWrite(ClientContext &context, StatementProperties &properties);

// Supported operations: model, item, use, yaml, file. Returns a summary of
// the definitions it created, replaced or dropped.
string ExecuteSqlctxMutation(ClientContext &context, const string &operation,
                                 const string &content, bool replace);

ParserExtensionPlanResult PlanSqlctxMutation(ClientContext &context, const string &operation,
                                                const string &content, bool replace);

} // namespace duckdb
