#include "definition_store.hpp"
#include "sqlctx_measure_catalog.hpp"
#include "sqlctx_metric_explain.hpp"
#include "sqlctx_definition_store.hpp"
#include "sqlctx_parser.hpp"
#include "frontend_peg.hpp"
#include "measure_windows.hpp"
#include "yardstick_ffi.h"
#include "yardstick_parser_compat.hpp"

#include "duckdb/catalog/catalog.hpp"
#include "duckdb/catalog/catalog_entry/table_catalog_entry.hpp"
#include "duckdb/catalog/catalog_entry/view_catalog_entry.hpp"
#include "duckdb/catalog/catalog_entry/schema_catalog_entry.hpp"
#include "duckdb/catalog/catalog_search_path.hpp"
#if SQLCTX_GRAMMAR_EXTENSION
#include "aggregate_decorations.hpp"
#include "measure_outputs.hpp"
#include "sqlctx.h"
#include "duckdb/catalog/catalog_entry_retriever.hpp"
#include "duckdb/catalog/catalog_entry/scalar_function_catalog_entry.hpp"
#include "duckdb/catalog/catalog_entry/scalar_macro_catalog_entry.hpp"
#include "duckdb/catalog/catalog_entry/table_macro_catalog_entry.hpp"
#include "duckdb/function/scalar_macro_function.hpp"
#include "duckdb/function/table_macro_function.hpp"
#include "duckdb/parser/parsed_data/create_macro_info.hpp"
#include "duckdb/parser/expression/constant_expression.hpp"
#include "duckdb/parser/expression/function_expression.hpp"
#include "duckdb/parser/expression/lambda_expression.hpp"
#include "duckdb/parser/expression/window_expression.hpp"
#include "duckdb/parser/query_node/merge_query_node.hpp"
#include "duckdb/parser/query_node/update_query_node.hpp"
#include "duckdb/parser/statement/alter_statement.hpp"
#include "duckdb/parser/statement/copy_statement.hpp"
#include "duckdb/parser/statement/delete_statement.hpp"
#include "duckdb/parser/statement/merge_into_statement.hpp"
#include "duckdb/parser/tableref/showref.hpp"
#endif
#include "duckdb/catalog/entry_lookup_info.hpp"
#include "duckdb/common/string_util.hpp"
#include "duckdb/function/replacement_scan.hpp"
#include "duckdb/main/client_data.hpp"
#include "duckdb/main/client_context.hpp"
#include "duckdb/main/config.hpp"
#include "duckdb/main/database_manager.hpp"
#include "duckdb/main/client_context_state.hpp"
#include "duckdb/parser/parsed_data/create_table_info.hpp"
#include "duckdb/parser/parsed_data/create_view_info.hpp"
#include "duckdb/parser/parsed_data/drop_info.hpp"
#include "duckdb/parser/parsed_expression_iterator.hpp"
#include "duckdb/parser/expression/columnref_expression.hpp"
#include "duckdb/parser/expression/subquery_expression.hpp"
#include "duckdb/parser/expression/star_expression.hpp"
#include "duckdb/parser/query_node/select_node.hpp"
#include "duckdb/parser/query_node/recursive_cte_node.hpp"
#include "duckdb/parser/query_node/set_operation_node.hpp"
#include "duckdb/parser/statement/create_statement.hpp"
#include "duckdb/parser/statement/drop_statement.hpp"
#include "duckdb/parser/statement/explain_statement.hpp"
#include "duckdb/parser/statement/insert_statement.hpp"
#include "duckdb/parser/statement/select_statement.hpp"
#include "duckdb/parser/tableref/basetableref.hpp"
#include "duckdb/parser/tableref/list.hpp"
#include "duckdb/parser/tableref/subqueryref.hpp"
#include "duckdb/planner/binder.hpp"
#include "duckdb/planner/operator/logical_explain.hpp"
#include "duckdb/planner/planner_extension.hpp"
#include "duckdb/planner/operator/logical_create.hpp"
#if !SQLCTX_GRAMMAR_EXTENSION
#include "duckdb/planner/operator/logical_simple.hpp"
#endif

#include <algorithm>
#include <atomic>
#include <cctype>
#include <map>
#include <set>
#include <type_traits>
#include <mutex>
#include <unordered_map>

extern "C" {
void *yardstick_snapshot_measure_view(const char *);
void yardstick_free_measure_view_snapshot(void *);
YardstickCreateViewResult yardstick_process_create_view(const char *sql);
void yardstick_free_create_view_result(YardstickCreateViewResult result);
YardstickAggregateResult yardstick_expand_aggregate(const char *sql);
void yardstick_free_aggregate_result(YardstickAggregateResult result);
void yardstick_free(char *ptr);
}

namespace duckdb {
namespace {
constexpr const char *DEFINITION_SETTING = "yardstick_definition_table";
std::mutex routing_lock;
std::unordered_map<const void *, idx_t> routing_sessions;
thread_local idx_t parsing_bypass = 0;
using StoredIdentifier = std::decay<decltype(std::declval<BaseTableRef>().alias)>::type;

struct ParsingBypass {
    ParsingBypass() { parsing_bypass++; }
    ~ParsingBypass() { parsing_bypass--; }
};

string QuoteIdentifier(const string &name) {
    return "\"" + StringUtil::Replace(name, "\"", "\"\"") + "\"";
}

template <class T> string NameString(const T &name) {
#if SQLCTX_NEW_EXPRESSION_API
    return name.GetIdentifierName();
#else
    return name;
#endif
}

struct ViewName {
    string catalog;
    string schema;
    string name;

    string SQL() const {
        return QuoteIdentifier(catalog) + "." + QuoteIdentifier(schema) + "." + QuoteIdentifier(name);
    }
    bool Equals(const ViewName &other) const {
        return StringUtil::CIEquals(catalog, other.catalog) && StringUtil::CIEquals(schema, other.schema) &&
               StringUtil::CIEquals(name, other.name);
    }
};

ViewName GetName(const CreateInfo &info) {
#if SQLCTX_NEW_EXPRESSION_API
    auto &name = info.GetQualifiedName();
    return {NameString(name.Catalog()), NameString(name.Schema()), NameString(name.Name())};
#else
    auto &view = info.Cast<CreateViewInfo>();
    return {view.catalog, view.schema, view.view_name};
#endif
}

ViewName GetName(const BaseTableRef &ref) {
#if SQLCTX_NEW_EXPRESSION_API
    auto &name = ref.GetQualifiedName();
    return {NameString(name.Catalog()), NameString(name.Schema()), NameString(name.Name())};
#else
    return {ref.catalog_name, ref.schema_name, ref.table_name};
#endif
}

ViewName GetName(const DropInfo &info) {
#if SQLCTX_NEW_EXPRESSION_API
    auto &name = info.GetQualifiedName();
    return {NameString(name.Catalog()), NameString(name.Schema()), NameString(name.Name())};
#else
    return {info.catalog, info.schema, info.name};
#endif
}

QueryNode &SubqueryNode(SubqueryExpression &expression) {
#if SQLCTX_NEW_EXPRESSION_API
    return *expression.Subquery()->node;
#else
    return *expression.subquery->node;
#endif
}

optional_ptr<CatalogEntry> FindNativeEntry(ClientContext &context, ViewName name) {
    if (name.catalog.empty() && !name.schema.empty()) {
#if SQLCTX_NEW_EXPRESSION_API
        Identifier catalog, schema(name.schema);
        Binder::BindSchemaOrCatalog(context, catalog, schema);
        name.catalog = NameString(catalog);
        name.schema = NameString(schema);
#else
        Binder::BindSchemaOrCatalog(context, name.catalog, name.schema);
#endif
    }
#if SQLCTX_NEW_EXPRESSION_API
    EntryLookupInfo lookup(CatalogType::TABLE_ENTRY,
        QualifiedName(Identifier(name.catalog), Identifier(name.schema), Identifier(name.name)));
    return Catalog::GetEntry(context, lookup, OnEntryNotFound::RETURN_NULL);
#else
    EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, name.name);
    return Catalog::GetEntry(context, name.catalog, name.schema, lookup, OnEntryNotFound::RETURN_NULL);
#endif
}

string SearchCatalog(const CatalogSearchEntry &entry) {
#if SQLCTX_NEW_EXPRESSION_API
    return NameString(entry.GetCatalog());
#else
    return entry.catalog;
#endif
}

string SearchSchema(const CatalogSearchEntry &entry) {
#if SQLCTX_NEW_EXPRESSION_API
    return NameString(entry.GetSchema());
#else
    return entry.schema;
#endif
}

vector<unique_ptr<SQLStatement>> Parse(const string &sql, const ParserOptions &options) {
    ParsingBypass bypass;
    auto internal_options = options;
#if SQLCTX_GRAMMAR_EXTENSION
    if (auto current = CurrentNativeYardstickParserOptions()) internal_options = *current;
#endif
    internal_options.extensions = nullptr;
    Parser parser(internal_options);
    parser.ParseQuery(sql);
    return std::move(parser.statements);
}

ParserOptions DefinitionParserOptions(ClientContext &context) {
#if SQLCTX_GRAMMAR_EXTENSION
    return YardstickContextParserOptions(context);
#else
    return context.GetParserOptions();
#endif
}

struct Definition {
    ViewName name;
    string sql;
    string key;
    string clean_sql;
    bool declares_measures = false;
};

class DefinitionScope;
thread_local DefinitionScope *active_definitions = nullptr;

class DefinitionScope {
public:
    DefinitionScope(ClientContext &context, const ParserOptions &options)
        : context(context), options(options), store(ReadSqlctxDefinitionStore(context)), previous(active_definitions) {
        for (auto &view : store.views) {
            definitions.push_back({{view.catalog, view.schema, view.name}, view.definition_sql,
                                   "__yardstick_definition_" + std::to_string(definitions.size()), ""});
        }
        yardstick_push_measure_view_namespace();
        active_definitions = this;
    }
    ~DefinitionScope() {
        active_definitions = previous;
        yardstick_pop_measure_view_namespace();
    }

    ClientContext &context;
    ParserOptions options;
    SqlctxDefinitionStore store;
    vector<Definition> definitions;
    DefinitionScope *previous;
    string validation_catalog;

    optional_ptr<Definition> Find(const ViewName &input) {
        // Internal keys identify formulas in the current Rust namespace.
        // A SQL identifier, even one with the same spelling, is a public name.
        auto &path = *ClientData::Get(context).catalog_search_path;
        auto catalog = input.catalog;
        auto schema = input.schema;
        if (!schema.empty() && catalog.empty()) {
#if SQLCTX_NEW_EXPRESSION_API
            Identifier catalog_id, schema_id(schema);
            Binder::BindSchemaOrCatalog(context, catalog_id, schema_id);
            catalog = NameString(catalog_id);
            schema = NameString(schema_id);
#else
            Binder::BindSchemaOrCatalog(context, catalog, schema);
#endif
        }
        vector<ViewName> candidates;
        if (!catalog.empty() && !schema.empty()) {
            candidates.push_back({catalog, schema, input.name});
        } else if (!catalog.empty()) {
            candidates.push_back({catalog, NameString(path.GetDefaultSchema(StoredIdentifier(catalog))), input.name});
        } else if (!schema.empty()) {
            for (auto &entry : path.GetCatalogsForSchema(StoredIdentifier(schema))) candidates.push_back({NameString(entry), schema, input.name});
            if (candidates.empty()) candidates.push_back({NameString(DatabaseManager::GetDefaultDatabase(context)), schema, input.name});
        } else {
            auto &entry = path.GetDefault();
            candidates.push_back({SearchCatalog(entry), SearchSchema(entry), input.name});
            for (auto &entry : path.GetSetPaths()) {
                candidates.push_back({SearchCatalog(entry), SearchSchema(entry), input.name});
            }
        }
        for (auto &candidate : candidates) {
            if (candidate.catalog.empty()) candidate.catalog = NameString(DatabaseManager::GetDefaultDatabase(context));
            if (candidate.schema.empty()) candidate.schema = DEFAULT_SCHEMA;
            for (auto &definition : definitions) {
                if (definition.name.Equals(candidate)) return &definition;
            }
        }
        return nullptr;
    }

    vector<Definition *> DependencyOrder(Definition &root);
    void Hydrate(Definition &root, bool dependencies_only = false);
    std::set<Definition *> hydrated;
    std::set<Definition *> hydrating;
};

// Some earlier parser extensions (notably the 1.5 CLI's autocomplete parser)
// accept ordinary SQL before Yardstick's parser override is reached. Track
// only routing and rebind requirements here; TLS-bearing namespaces must stay
// lexical so Prepare/ExtractPlan and cross-thread clients cannot retain them.
class DefinitionSessionState : public ClientContextState {
public:
    const void *parser_registry = nullptr;
    bool used_binding = false;

    ~DefinitionSessionState() override { SetRouting(nullptr); }

    void SetRouting(const void *registry) {
        if (parser_registry == registry) return;
        std::lock_guard<std::mutex> lock(routing_lock);
        if (parser_registry && --routing_sessions[parser_registry] == 0) routing_sessions.erase(parser_registry);
        parser_registry = registry;
        if (parser_registry) routing_sessions[parser_registry]++;
    }

    void QueryEnd() override { used_binding = false; }
};

string DefinitionTable(const ClientContext &context) {
    Value value;
    if (!context.TryGetCurrentSetting(DEFINITION_SETTING, value) || value.IsNull()) return "";
    auto table = value.GetValue<string>();
    if (table.empty()) return "";
    // DuckLake can inherit a setting in its own metadata connection. Only
    // the session that ran SET should route through this store: reading the
    // definitions again while committing their metadata can self-deadlock.
    if (!context.registered_state->Get<DefinitionSessionState>("yardstick_definition_binding")) return "";
    return table;
}

unique_ptr<TableRef> ReplaceDefinition(ClientContext &context, ReplacementScanInput &input,
                                     optional_ptr<ReplacementScanData>) {
    if (SqlctxDefinitionStoreBypassed() || DefinitionTable(context).empty()) return nullptr;
    auto parser_options = DefinitionParserOptions(context);
#if SQLCTX_GRAMMAR_EXTENSION
    unique_ptr<NativeYardstickParseScope> local_parse_scope;
    if (!CurrentNativeYardstickParserOptions()) {
        local_parse_scope = make_uniq<NativeYardstickParseScope>(nullptr, parser_options);
    }
#endif
    unique_ptr<DefinitionScope> local_definitions;
    if (!active_definitions || &active_definitions->context != &context) {
        local_definitions = make_uniq<DefinitionScope>(context, parser_options);
    }
    ViewName name {input.catalog_name, input.schema_name, input.table_name};
    // BindCreateViewInfo removes references to the target's own catalog.
    // A replacement scan is outside DuckDB's native view search path, so
    // restore that qualification when binding the already resolved body.
    if (name.catalog.empty() && !name.schema.empty()) name.catalog = active_definitions->validation_catalog;
    auto definition = active_definitions->Find(name);
    if (!definition) return nullptr;
    active_definitions->Hydrate(*definition);
    context.registered_state->GetOrCreate<DefinitionSessionState>("yardstick_definition_binding")->used_binding = true;
    auto statements = Parse(definition->clean_sql, YardstickBuiltinParserOptions());
    if (statements.size() != 1 || statements[0]->type != StatementType::CREATE_STATEMENT ||
        !statements[0]->Cast<CreateStatement>().info ||
        statements[0]->Cast<CreateStatement>().info->type != CatalogType::VIEW_ENTRY) {
        throw BinderException("Stored Yardstick view %s has invalid definition SQL", definition->name.SQL());
    }
    auto &create = statements[0]->Cast<CreateStatement>().info->Cast<CreateViewInfo>();
    if (!create.query) {
        throw BinderException("Stored Yardstick view %s has empty query", definition->name.SQL());
    }
    auto result = make_uniq<SubqueryRef>(std::move(create.query));
    if (!create.aliases.empty()) {
        // Replacement scans overwrite their outer column aliases with the
        // caller's list. Keep the declaration's header on an inner relation.
        result->column_name_alias = create.aliases;
        result->alias = "__yardstick_view_body";
        auto select = make_uniq<SelectNode>();
        select->select_list.push_back(make_uniq<StarExpression>());
        select->from_table = std::move(result);
        auto query = make_uniq<SelectStatement>();
        query->node = std::move(select);
        result = make_uniq<SubqueryRef>(std::move(query));
    }
    result->alias = StoredIdentifier(definition->name.name);
    return std::move(result);
}

void SetDefinitionTable(ClientContext &context, SetScope scope, Value &value) {
    if (scope == SetScope::GLOBAL) throw InvalidInputException("yardstick_definition_table is a session setting");
    auto state = context.registered_state->GetOrCreate<DefinitionSessionState>("yardstick_definition_binding");
    if (value.IsNull() || value.GetValue<string>().empty()) {
        state->SetRouting(nullptr);
        return;
    }
    auto sql = "CREATE TABLE " + value.GetValue<string>() + " (view_catalog VARCHAR)";
    auto statements = Parse(sql, YardstickBuiltinParserOptions());
    if (statements.size() != 1 || statements[0]->type != StatementType::CREATE_STATEMENT ||
        statements[0]->Cast<CreateStatement>().info->type != CatalogType::TABLE_ENTRY) {
        throw InvalidInputException("yardstick_definition_table must be a catalog.schema.table name");
    }
    auto &info = statements[0]->Cast<CreateStatement>().info->Cast<CreateTableInfo>();
#if SQLCTX_NEW_EXPRESSION_API
    auto &name = info.GetQualifiedName();
    if (name.Path().size() != 3) throw InvalidInputException("yardstick_definition_table must be catalog.schema.table");
    value = Value(QuoteIdentifier(NameString(name.Catalog())) + "." + QuoteIdentifier(NameString(name.Schema())) + "." +
                  QuoteIdentifier(NameString(name.Name())));
#else
    if (info.catalog.empty() || info.schema.empty()) throw InvalidInputException("yardstick_definition_table must be catalog.schema.table");
    value = Value(QuoteIdentifier(info.catalog) + "." + QuoteIdentifier(info.schema) + "." + QuoteIdentifier(info.table));
#endif
    state->SetRouting(DefinitionParserOptions(context).extensions.get());
}

BoundStatement BindSQL(ClientContext &context, Binder &parent, const string &sql, const ParserOptions &options) {
    auto statements = Parse(sql, options);
    if (statements.size() != 1) throw BinderException("Expected one Yardstick statement");
    QualifyPermanentViewReferences(context, *statements[0]);
    auto binder = Binder::CreateBinder(context, &parent);
    return binder->Bind(*statements[0]);
}

string FirstKeyword(const string &sql);

string MaskMeasureDeclarations(const string &sql) {
    auto result = sql;
    auto tokens = Parser::Tokenize(sql);
    string previous;
    vector<pair<idx_t, idx_t>> modifiers;
    idx_t depth = 0;
    for (idx_t index = 0; index < tokens.size(); index++) {
        auto &token = tokens[index];
        if (token.type == SimplifiedTokenType::SIMPLIFIED_TOKEN_COMMENT) continue;
        auto end = token.start;
        while (end < sql.size() && (std::isalnum(static_cast<unsigned char>(sql[end])) || sql[end] == '_')) end++;
        auto word = StringUtil::Upper(sql.substr(token.start, end - token.start));
        auto next = index + 1;
        while (next < tokens.size() && tokens[next].type == SimplifiedTokenType::SIMPLIFIED_TOKEN_COMMENT) next++;
        // DuckDB's DDL probe binds the original aggregate arguments and
        // aliases, but only Yardstick can parse a declaration's AT suffix.
        // Keep positions intact for source qualification, and preserve AT
        // syntax on ordinary projections (including table time travel).
        if (sql[token.start] == '(') depth++;
        if (sql[token.start] == ')' && depth) depth--;
        if (!depth && (sql[token.start] == ',' || word == "FROM")) modifiers.clear();
        if (word == "AT" && next < tokens.size() && sql[tokens[next].start] == '(') {
            auto keyword = FirstKeyword(sql.substr(tokens[next].start + 1));
            if (keyword == "ALL" || keyword == "WHERE" || keyword == "VISIBLE" || keyword == "SET") {
                idx_t nested = 1;
                for (idx_t j = next + 1; j < tokens.size(); j++) {
                    auto pos = tokens[j].start;
                    if (sql[pos] == '(') nested++;
                    if (sql[pos] == ')' && --nested == 0) {
                        modifiers.emplace_back(token.start, pos + 1);
                        index = j;
                        break;
                    }
                }
            }
        }
        if (previous == "AS" && word == "MEASURE" && next < tokens.size()) {
            // DuckDB also accepts unreserved keywords such as cost and
            // years as aliases. Keep a plain "AS measure <clause>" intact
            // (e.g. FROM, WHERE, GROUP, HAVING, QUALIFY, WINDOW, ORDER, LIMIT, UNION).
            auto type = tokens[next].type;
            auto is_clause_keyword = [&](const string &kw) {
                static const std::unordered_set<string> CLAUSE_KEYWORDS = {
                    "FROM", "WHERE", "GROUP", "HAVING", "QUALIFY", "WINDOW", "ORDER", "LIMIT",
                    "OFFSET", "FETCH", "UNION", "INTERSECT", "EXCEPT", "INTO", "ON", "USING",
                    "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "NATURAL", "SEMI", "ANTI",
                    "POSITIONAL", "ASOF", "LATERAL", "FOR", "RETURNING", "SET", "VALUES"
                };
                return CLAUSE_KEYWORDS.count(kw) != 0;
            };
            if (type == SimplifiedTokenType::SIMPLIFIED_TOKEN_IDENTIFIER ||
                type == SimplifiedTokenType::SIMPLIFIED_TOKEN_STRING_CONSTANT ||
                (type == SimplifiedTokenType::SIMPLIFIED_TOKEN_KEYWORD &&
                 !is_clause_keyword(FirstKeyword(sql.substr(tokens[next].start))))) {
                std::fill(result.begin() + token.start, result.begin() + end, ' ');
                for (auto &range : modifiers) {
                    std::fill(result.begin() + range.first, result.begin() + range.second, ' ');
                }
                modifiers.clear();
            }
        }
        previous = std::move(word);
    }
    return result;
}

// The inspection pass needs original source offsets, including inside AT
// expressions. Leave these clauses to the grammar's syntax capture until the
// actual binding pass, when the input measures have been registered.
vector<unique_ptr<SQLStatement>> ParseDefinition(const string &sql, const ParserOptions &options,
                                                 bool inspect_sources = false) {
#if SQLCTX_GRAMMAR_EXTENSION
    if (auto current = CurrentNativeYardstickParserOptions()) {
        Parser parser(*current);
        if (inspect_sources && ParseNativeDefinitionSources(sql, parser)) return std::move(parser.statements);
        if (ParseNativeYardstickQuery(MaskMeasureDeclarations(sql), parser)) return std::move(parser.statements);
    }
#endif
    return Parse(MaskMeasureDeclarations(sql), options);
}

string FirstKeyword(const string &sql) {
    for (auto &token : Parser::Tokenize(sql)) {
        if (token.type == SimplifiedTokenType::SIMPLIFIED_TOKEN_COMMENT) continue;
        auto end = token.start;
        while (end < sql.size() && std::isalpha(static_cast<unsigned char>(sql[end]))) end++;
        return StringUtil::Upper(sql.substr(token.start, end - token.start));
    }
    return "";
}

idx_t ExplainBodyOffset(const string &sql) {
#if SQLCTX_GRAMMAR_EXTENSION
    auto query = SqlctxExplainBody(sql);
    if (!query.empty()) return sql.size() - query.size();
#else
    idx_t depth = 0;
    for (auto &token : Parser::Tokenize(sql)) {
        if (token.type == SimplifiedTokenType::SIMPLIFIED_TOKEN_COMMENT ||
            token.type == SimplifiedTokenType::SIMPLIFIED_TOKEN_STRING_CONSTANT) continue;
        if (sql[token.start] == '(') { depth++; continue; }
        if (sql[token.start] == ')') { if (depth) depth--; continue; }
        if (depth) continue;
        auto end = token.start;
        while (end < sql.size() && std::isalpha(static_cast<unsigned char>(sql[end]))) end++;
        auto keyword = StringUtil::Upper(sql.substr(token.start, end - token.start));
        for (auto body : {"SELECT", "WITH", "VALUES", "CREATE", "DROP", "INSERT", "UPDATE", "DELETE", "COPY",
                          "EXECUTE", "CALL"}) {
            if (keyword == body) return token.start;
        }
    }
#endif
    throw ParserException("Expected a statement after EXPLAIN");
}

// Walk query boundaries explicitly: the engine's general iterator recursively
// flattens nested queries and CTE bodies, losing lexical CTE visibility.
class DefinitionSourceVisitor {
public:
    using CteNames = std::set<string>;
    using Callback = std::function<void(BaseTableRef &, const CteNames &)>;

    explicit DefinitionSourceVisitor(Callback callback) : callback(std::move(callback)) {}
#if SQLCTX_GRAMMAR_EXTENSION
    std::function<void(FunctionExpression &, TableFunctionRef *, const CteNames &)> visit_function;
    std::function<void(ColumnRefExpression &)> visit_column;
    std::function<void(ParsedExpression &)> visit_projection;
    std::function<void(SelectNode &, const CteNames &)> visit_select;
#endif

    void Query(QueryNode &node, CteNames visible = {}) {
        for (auto &entry : node.cte_map.map) {
#if SQLCTX_NEW_EXPRESSION_API
            Query(*entry.second->query_node, visible);
#else
            Query(*entry.second->query->node, visible);
#endif
            // A nonrecursive CTE sees preceding CTEs, not itself. The main
            // query and later CTEs can see this declaration.
            visible.insert(StringUtil::Lower(NameString(entry.first)));
        }
        switch (node.type) {
        case QueryNodeType::SELECT_NODE: {
            auto &select = node.Cast<SelectNode>();
#if SQLCTX_GRAMMAR_EXTENSION
            if (visit_select) visit_select(select, visible);
#endif
            for (auto &expression : select.select_list) {
                Expression(expression, visible);
#if SQLCTX_GRAMMAR_EXTENSION
                if (visit_projection) visit_projection(*expression);
#endif
            }
            for (auto &expression : select.groups.group_expressions) Expression(expression, visible);
            Expression(select.where_clause, visible);
            Expression(select.having, visible);
            Expression(select.qualify, visible);
            if (select.from_table) Table(*select.from_table, visible);
            break;
        }
        case QueryNodeType::SET_OPERATION_NODE:
            for (auto &child : node.Cast<SetOperationNode>().children) Query(*child, visible);
            break;
#if SQLCTX_GRAMMAR_EXTENSION
        case QueryNodeType::INSERT_QUERY_NODE: {
            auto &insert = node.Cast<InsertQueryNode>();
            if (insert.select_statement) Query(*insert.select_statement->node, visible);
            for (auto &expr : insert.returning_list) Expression(expr, visible);
            break;
        }
        case QueryNodeType::UPDATE_QUERY_NODE: {
            auto &update = node.Cast<UpdateQueryNode>();
            if (update.from_table) Table(*update.from_table, visible);
            if (update.set_info) {
                Expression(update.set_info->condition, visible);
                for (auto &expr : update.set_info->expressions) Expression(expr, visible);
            }
            for (auto &expr : update.returning_list) Expression(expr, visible);
            break;
        }
        case QueryNodeType::DELETE_QUERY_NODE: {
            auto &del = node.Cast<DeleteQueryNode>();
            for (auto &ref : del.using_clauses) Table(*ref, visible);
            Expression(del.condition, visible);
            for (auto &expr : del.returning_list) Expression(expr, visible);
            break;
        }
        case QueryNodeType::MERGE_QUERY_NODE: {
            auto &merge = node.Cast<MergeQueryNode>();
            Table(*merge.source, visible);
            Expression(merge.join_condition, visible);
            for (auto &entry : merge.actions) {
                for (auto &action : entry.second) {
                    Expression(action->condition, visible);
                    if (action->update_info) {
                        Expression(action->update_info->condition, visible);
                        for (auto &expr : action->update_info->expressions) Expression(expr, visible);
                    }
                    for (auto &expr : action->expressions) Expression(expr, visible);
                }
            }
            for (auto &expr : merge.returning_list) Expression(expr, visible);
            break;
        }
#endif
        case QueryNodeType::RECURSIVE_CTE_NODE: {
            auto &recursive = node.Cast<RecursiveCTENode>();
            Query(*recursive.left, visible);
            visible.insert(StringUtil::Lower(NameString(recursive.ctename)));
            Query(*recursive.right, visible);
            for (auto &expression : recursive.key_targets) Expression(expression, visible);
            break;
        }
        default:
            throw NotImplementedException("Unsupported query in Yardstick definition");
        }
        ParsedExpressionIterator::EnumerateQueryNodeModifiers(node,
            [&](unique_ptr<ParsedExpression> &expression) { Expression(expression, visible); });
    }

private:
    Callback callback;

    void Expression(unique_ptr<ParsedExpression> &expression, const CteNames &visible,
                    TableFunctionRef *table_function = nullptr) {
        if (!expression) return;
#if SQLCTX_GRAMMAR_EXTENSION
        if (visit_function && expression->GetExpressionClass() == ExpressionClass::FUNCTION) {
            visit_function(expression->Cast<FunctionExpression>(), table_function, visible);
        }
        if (visit_column && expression->GetExpressionClass() == ExpressionClass::COLUMN_REF) {
            visit_column(expression->Cast<ColumnRefExpression>());
        }
#endif
        if (expression->GetExpressionClass() == ExpressionClass::SUBQUERY) {
            Query(SubqueryNode(expression->Cast<SubqueryExpression>()), visible);
        }
        ParsedExpressionIterator::EnumerateChildren(*expression,
            [&](unique_ptr<ParsedExpression> &child) { Expression(child, visible); });
    }

    void Table(TableRef &ref, const CteNames &visible) {
        switch (ref.type) {
        case TableReferenceType::BASE_TABLE:
            callback(ref.Cast<BaseTableRef>(), visible);
            break;
        case TableReferenceType::SUBQUERY:
            Query(*ref.Cast<SubqueryRef>().subquery->node, visible);
            break;
#if SQLCTX_GRAMMAR_EXTENSION
        case TableReferenceType::SHOW_REF: {
            auto &show = ref.Cast<ShowRef>();
            if (show.query) Query(*show.query, visible);
            else if (show.show_type == ShowType::SUMMARY || show.show_type == ShowType::DESCRIBE) {
                BaseTableRef source;
                source.SetQualifiedName(show.qualified_name);
                callback(source, visible);
            }
            break;
        }
#endif
        case TableReferenceType::JOIN: {
            auto &join = ref.Cast<JoinRef>();
            Table(*join.left, visible);
            Table(*join.right, visible);
            Expression(join.condition, visible);
            break;
        }
        case TableReferenceType::PIVOT: {
            auto &pivot = ref.Cast<PivotRef>();
            Table(*pivot.source, visible);
            for (auto &aggregate : pivot.aggregates) Expression(aggregate, visible);
            break;
        }
        case TableReferenceType::EXPRESSION_LIST:
            for (auto &row : ref.Cast<ExpressionListRef>().values)
                for (auto &expression : row) Expression(expression, visible);
            break;
        case TableReferenceType::TABLE_FUNCTION: {
            auto &function = ref.Cast<TableFunctionRef>();
            Expression(function.function, visible, &function);
            if (function.subquery) Query(*function.subquery->node, visible);
            break;
        }
        case TableReferenceType::EMPTY_FROM:
            break;
        default:
            throw NotImplementedException("Unsupported table reference in Yardstick definition");
        }
    }
};

// The physical order of the definition table can change on any write.
// Resolve lexical references before expanding a single inherited formula.
vector<Definition *> DefinitionScope::DependencyOrder(Definition &root) {
    vector<Definition *> order;
    std::set<Definition *> visiting, done;
    std::function<void(Definition &)> visit = [&](Definition &definition) {
        if (done.count(&definition)) return;
        if (!visiting.insert(&definition).second) {
            throw BinderException("Cyclic Yardstick view dependency at %s", definition.name.SQL());
        }
        auto parsed = ParseDefinition(definition.sql, options, true);
        if (parsed.size() != 1 || parsed[0]->type != StatementType::CREATE_STATEMENT ||
            parsed[0]->Cast<CreateStatement>().info->type != CatalogType::VIEW_ENTRY) {
            throw BinderException("Invalid stored Yardstick definition for %s", definition.name.SQL());
        }
        auto &view = parsed[0]->Cast<CreateStatement>().info->Cast<CreateViewInfo>();
        DefinitionSourceVisitor sources([&](BaseTableRef &ref, const DefinitionSourceVisitor::CteNames &ctes) {
            auto input = GetName(ref);
            if (input.schema.empty() && ctes.count(StringUtil::Lower(input.name))) return;
            if (root.name.Equals(input)) {
                visit(root);
            } else if (auto dependency = Find(input)) {
                visit(*dependency);
            }
        });
        sources.Query(*view.query->node);
        visiting.erase(&definition);
        done.insert(&definition);
        order.push_back(&definition);
    };
    visit(root);
    return order;
}

string ExpandAggregates(ClientContext &context, const string &sql, bool report_warnings = true) {
    auto expanded = yardstick_expand_aggregate(sql.c_str());
    string error = expanded.error ? expanded.error : "";
    string query = expanded.expanded_sql ? expanded.expanded_sql : sql;
    string warnings = expanded.warnings ? expanded.warnings : "";
    yardstick_free_aggregate_result(expanded);
    if (!error.empty()) throw BinderException(error);
    if (report_warnings) HandleAggregateWarnings(context, warnings);
    return query;
}

string LowerStatement(ClientContext &context, const string &sql, bool report_warnings = true) {
#if SQLCTX_GRAMMAR_EXTENSION
    return ExpandAggregates(context, LowerNativeMeasureStatement(sql), report_warnings);
#else
    // The compatibility parser cannot enumerate sources until AT syntax
    // has been lowered, so resolve FROM and JOIN inputs before expansion.
    ImportLegacyMeasureSources(sql);
    return ExpandAggregates(context, sql, report_warnings);
#endif
}

// Keep the original qualified SQL for the next binding. Private inline
// relation keys are valid only while lowering the current definition.
bool RegisterDefinition(ClientContext &context, Definition &definition, string &lowered, const ParserOptions &options,
                        bool creating = false) {
    lowered = definition.sql;
#if SQLCTX_GRAMMAR_EXTENSION
    lowered = LowerInlineMeasureDeclarations(definition.sql);
#endif
    // The parser registers a CREATE under its original final identifier,
    // even after ALTER RENAME or for two views in different schemas. Keep
    // any input already bound under that spelling while moving to our key.
    std::unique_ptr<char, decltype(&yardstick_free)> original(yardstick_extract_view_name(lowered.c_str()),
                                                              yardstick_free);
    std::unique_ptr<void, decltype(&yardstick_free_measure_view_snapshot)> previous(
        original && !StringUtil::CIEquals(original.get(), definition.key)
            ? yardstick_snapshot_measure_view(original.get()) : nullptr, yardstick_free_measure_view_snapshot);
    auto result = yardstick_process_create_view(lowered.c_str());
    string error = result.error ? result.error : "";
    bool measure = result.is_measure_view;
    definition.declares_measures = measure;
    if (result.clean_sql) definition.clean_sql = result.clean_sql;
    if (result.view_name) {
        yardstick_rename_measure_view(result.view_name, definition.key.c_str());
        if (previous) yardstick_import_measure_view(original.get(), previous.get());
    }
    yardstick_free_create_view_result(result);
    if (!error.empty()) throw BinderException(error);
#if SQLCTX_GRAMMAR_EXTENSION
    if (!measure) {
        // A forwarding view need not declare any new measure. Its projected
        // columns still carry the input's lineage. A consuming view instead
        // stores the original call and expands it anew on every hydration.
        bool semantic = lowered != definition.sql;
        if (!semantic) {
            auto parsed = ParseDefinition(lowered, options);
            auto &view = parsed[0]->Cast<CreateStatement>().info->Cast<CreateViewInfo>();
            if (!NeedsYardstickBinding(context, *view.query)) {
                definition.clean_sql = lowered;
                return false;
            }
        }
        if (yardstick_has_aggregate(lowered.c_str())) {
            auto expanded = ExpandAggregates(context, lowered, creating);
            semantic |= expanded != lowered;
            lowered = std::move(expanded);
        }
        definition.clean_sql = lowered;
        auto parsed = Parse(definition.clean_sql, options);
        auto &view = parsed[0]->Cast<CreateStatement>().info->Cast<CreateViewInfo>();
        SubqueryRef relation(std::move(view.query));
        relation.column_name_alias = view.aliases;
        auto source = ProjectedMeasureSource(relation);
        if (!source.empty()) {
            std::unique_ptr<void, decltype(&yardstick_free_measure_view_snapshot)> snapshot(
                yardstick_snapshot_measure_view(source.c_str()), yardstick_free_measure_view_snapshot);
            yardstick_import_measure_view(definition.key.c_str(), snapshot.get());
            return true;
        }
        return semantic;
    }
#endif
    return measure;
}

// A missing input may invalidate one definition without invalidating its
// siblings. Only hydrate referenced views. DROP needs just the store key,
// and CREATE OR REPLACE must be able to repair an unbindable old body.
void DefinitionScope::Hydrate(Definition &root, bool dependencies_only) {
    if (hydrated.count(&root)) return;
    for (auto *definition : DependencyOrder(root)) {
        if (hydrated.count(definition) || (dependencies_only && definition == &root)) continue;
        if (!hydrating.insert(definition).second) {
            throw BinderException("Cyclic Yardstick view dependency at %s", definition->name.SQL());
        }
        try {
#if SQLCTX_GRAMMAR_EXTENSION
            NativeYardstickBindScope bind_scope(context);
            unique_ptr<NativeYardstickParseScope> local_parse_scope;
            if (!CurrentNativeYardstickParserOptions()) {
                local_parse_scope = make_uniq<NativeYardstickParseScope>(nullptr, options);
            }
            NativeYardstickCteBindScope clear_ctes(nullptr);
#endif
            string lowered;
            RegisterDefinition(context, *definition, lowered, options);
            hydrated.insert(definition);
        } catch (...) {
            hydrating.erase(definition);
            throw;
        }
        hydrating.erase(definition);
    }
}

idx_t IdentifierEnd(const string &sql, idx_t start) {
    if (sql[start] == '"') {
        auto end = start + 1;
        while (end < sql.size()) {
            if (sql[end++] != '"') continue;
            if (end < sql.size() && sql[end] == '"') { end++; continue; }
            break;
        }
        return end;
    }
    auto end = start;
    while (end < sql.size()) {
        auto c = static_cast<unsigned char>(sql[end]);
        if (!std::isalnum(c) && c != '_' && c != '$' && c < 128) break;
        end++;
    }
    return end;
}

// The table reference can include a prefix alias ("src: main.m"), and
// whitespace or comments can separate the qualified identifier components.
pair<idx_t, idx_t> BaseTableSpan(const string &sql, const vector<SimplifiedToken> &tokens,
                                const BaseTableRef &ref) {
#if SQLCTX_NEW_EXPRESSION_API
    auto start = ref.query_location.Start();
#else
    auto start = ref.query_location.GetIndex();
#endif
    auto name = GetName(ref);
    auto end = IdentifierEnd(sql, start);
    auto token = std::lower_bound(tokens.begin(), tokens.end(), end,
        [](const SimplifiedToken &candidate, idx_t offset) { return candidate.start < offset; });
    auto skip_trivia = [&]() {
        while (token != tokens.end() && token->type == SimplifiedTokenType::SIMPLIFIED_TOKEN_COMMENT) ++token;
    };
    skip_trivia();
    if (!ref.alias.empty() && token != tokens.end() && sql[token->start] == ':') {
        ++token;
        skip_trivia();
        if (token == tokens.end()) throw ParserException("Expected a table after prefix alias");
        start = token->start;
        end = IdentifierEnd(sql, start);
        ++token;
    }
    idx_t remaining = !name.schema.empty() + !name.catalog.empty();
    while (remaining && token != tokens.end()) {
        if (token->type != SimplifiedTokenType::SIMPLIFIED_TOKEN_COMMENT && sql[token->start] != '.') {
            end = IdentifierEnd(sql, token->start);
            --remaining;
        }
        ++token;
    }
    return {start, end};
}

optional_ptr<CatalogEntry> PermanentMeasure(ClientContext &context, ViewName name);

// A shared definition has no native catalog entry. Under a TEMP shadow,
// resolve main.v against the same permanent key as discovery and DROP.
bool StoredMainView(ClientContext &context, ViewName name) {
    if (!name.catalog.empty() || !StringUtil::CIEquals(name.schema, DEFAULT_SCHEMA) ||
        SqlctxDefinitionStoreBypassed() || DefinitionTable(context).empty()) return false;
    name.catalog = NameString(DatabaseManager::GetDefaultDatabase(context));
    if (FindNativeEntry(context, name)) return false;
    if (active_definitions && &active_definitions->context == &context) {
        return active_definitions->Find(name) != nullptr;
    }
    // NeedsYardstickBinding can run before the statement's definition scope.
    auto store = ReadSqlctxDefinitionStore(context);
    return FindSqlctxStoredView(context, store, name.catalog, name.schema, name.name) != nullptr;
}

optional_ptr<CatalogEntry> ViewSource(ClientContext &context, const ViewName &name) {
    if (auto permanent = PermanentMeasure(context, name)) return permanent;
    auto entry = FindNativeEntry(context, name);
    if (entry && entry->temporary && StoredMainView(context, name)) return nullptr;
    return entry;
}

// Persist resolved source names, so USE/search_path changes in a later session
// cannot redirect a stored measure to an unrelated table. Keep declaration SQL
// intact, including AS MEASURE, comments, and header column aliases.
string QualifyDefinitionSources(ClientContext &context, optional_ptr<DefinitionScope> definitions, const string &sql,
                                SelectStatement &query, string *temporary_dependency = nullptr, bool tables_only = false) {
    vector<std::pair<idx_t, std::pair<idx_t, string>>> replacements;
    auto tokens = Parser::Tokenize(sql);
    DefinitionSourceVisitor visitor([&](BaseTableRef &ref, const DefinitionSourceVisitor::CteNames &cte_names) {
        if (!ref.query_location.IsValid()) return;
        auto input = GetName(ref);
        if (input.catalog.empty() && input.schema.empty() && cte_names.count(StringUtil::Lower(input.name))) return;
        ViewName resolved;
        if (auto entry = ViewSource(context, input)) {
            if (entry->temporary && temporary_dependency) {
                *temporary_dependency = "table " + input.name;
            }
            resolved = {NameString(entry->ParentCatalog().GetName()), NameString(entry->ParentSchema().name), NameString(entry->name)};
        } else {
            if (!definitions) return;
            auto definition = definitions->Find(input);
            if (!definition) return; // Leave replacement scans (including file paths) to DuckDB.
            resolved = definition->name;
        }
        auto span = BaseTableSpan(sql, tokens, ref);
        replacements.push_back({span.first, {span.second, resolved.SQL()}});
    });
#if SQLCTX_GRAMMAR_EXTENSION
    // Replayed expressions resolve outside the defining search path. Pin
    // built-ins too, since an identically named user macro can shadow them.
    std::set<const FunctionExpression *> qualified_calls;
    vector<pair<QueryLocation, string>> standard_calls;
    visitor.visit_function = [&](FunctionExpression &function, TableFunctionRef *table_function, const auto &) {
        if (tables_only) return;
        auto &name = function.GetQualifiedName();
        auto location = table_function ? table_function->query_location : function.GetQueryLocation();
        if (function.IsOperator() || !location.IsValid() || IsYardstickMeasureCall(function)) return;
        auto type = table_function ? CatalogType::TABLE_FUNCTION_ENTRY : CatalogType::SCALAR_FUNCTION_ENTRY;
        auto lookup = name;
        Binder::BindSchemaOrCatalog(context, lookup);
        auto entry = Catalog::GetEntry(context, EntryLookupInfo(type, lookup), OnEntryNotFound::RETURN_NULL);
        // DuckDB tries a qualified function first. With no such function,
        // x.method(a) denotes method(x, a) where x is a column/field path.
        bool method = !entry && !table_function && !name.Schema().empty();
        if (method) {
            entry = Catalog::GetEntry(context, EntryLookupInfo(type, QualifiedName(name.Name())), OnEntryNotFound::RETURN_NULL);
        }
        if (!entry) return;
        if (!entry->internal && entry->temporary && temporary_dependency) {
            *temporary_dependency = "macro " + NameString(entry->name);
        }
        if (!method && !name.Catalog().empty()) return;
        QualifiedName resolved(entry->ParentCatalog().GetName(), entry->ParentSchema().name, name.Name());
        auto prefix = resolved.QualificationToString();
        auto start = location.Start();
        auto token = std::lower_bound(tokens.begin(), tokens.end(), start,
            [](const SimplifiedToken &candidate, idx_t offset) { return candidate.start < offset; });
        if (table_function) {
            // The table reference's span may begin with LATERAL or a prefix
            // alias. Walk back from the argument list to the qualified name.
            while (token != tokens.end() && sql[token->start] != '(') ++token;
            if (token == tokens.end()) return;
            idx_t components = name.Schema().empty() ? 1 : 2;
            while (components && token != tokens.begin()) {
                --token;
                if (token->type != SimplifiedTokenType::SIMPLIFIED_TOKEN_COMMENT && sql[token->start] != '.') {
                    start = token->start;
                    --components;
                }
            }
        }
        auto open = std::find_if(token, tokens.end(), [&](const auto &item) { return sql[item.start] == '('; });
        if (open == tokens.end() || open == tokens.begin() || open->start >= location.End()) return;
        auto callee = open - 1;
        while (callee != tokens.begin() && callee->type == SimplifiedTokenType::SIMPLIFIED_TOKEN_COMMENT) --callee;
        auto end = IdentifierEnd(sql, callee->start);
        auto spelling = sql.substr(callee->start, end - callee->start);
        // Qualified calls accept ordinary argument syntax. DuckDB's AST
        // already places SQL-standard operands in function order, including
        // the reversed arguments of POSITION(needle IN text) and TRIM.
        auto keyword = StringUtil::Upper(spelling);
        if (keyword == "EXTRACT" || keyword == "POSITION" || keyword == "TRIM" || keyword == "SUBSTRING") {
            bool contains_semantic = false;
            std::function<void(const ParsedExpression &)> check_semantic = [&](const ParsedExpression &node) {
                if (contains_semantic) return;
                if (node.GetExpressionClass() == ExpressionClass::FUNCTION) {
                    auto &call = node.Cast<FunctionExpression>();
                    if (call.FunctionName() == "__yardstick_at" || IsYardstickMeasureCall(call)) {
                        contains_semantic = true;
                        return;
                    }
                }
                ParsedExpressionIterator::EnumerateChildren(node, check_semantic);
            };
            check_semantic(function);
            idx_t depth = 0;
            for (auto it = open; it != tokens.end() && it->start < location.End(); ++it) {
                if (sql[it->start] == '(') depth++;
                if (sql[it->start] == ')' && --depth == 0) break;
                if (depth != 1 || it->type != SimplifiedTokenType::SIMPLIFIED_TOKEN_KEYWORD) continue;
                auto word = StringUtil::Upper(sql.substr(it->start, IdentifierEnd(sql, it->start) - it->start));
                if (word == "FROM" || (keyword == "SUBSTRING" && word == "FOR") ||
                    (keyword == "POSITION" && word == "IN")) {
                    if (!contains_semantic) {
                        standard_calls.emplace_back(location, function.ToString());
                    }
                    return;
                }
            }
        }
        // Subscripts and other operators can produce synthetic functions.
        // COUNT(*) is a named call that DuckDB represents as count_star().
        if (!StringUtil::CIEquals(spelling, NameString(name.Name())) &&
            !StringUtil::CIEquals(spelling, QuoteIdentifier(NameString(name.Name()))) &&
            !(keyword == "COUNT" && name.Name() == "count_star")) return;
        qualified_calls.insert(&function);
        if (!table_function && token != tokens.begin() && sql[(token - 1)->start] == '.') {
            // DuckDB already moved a parenthesized or chained receiver into
            // the first argument. Retain edits inside that receiver too.
            auto &args = function.GetArguments();
            if (args.empty()) return;
            auto receiver = NativeProjectionSpan(args.front().GetExpression(), sql);
            if (!receiver.IsValid()) return;
            replacements.push_back({receiver.Start(), {receiver.Start(), prefix + spelling + "("}});
            replacements.push_back({(token - 1)->start, {open->start + 1, args.size() > 1 ? ", " : ""}});
        } else if (method) {
            prefix += spelling + "(" + name.Parent().ToString();
            if (!function.GetArguments().empty()) prefix += ", ";
            replacements.push_back({start, {open->start + 1, std::move(prefix)}});
        } else {
            replacements.push_back({start, {callee->start, std::move(prefix)}});
        }
    };
    visitor.visit_projection = [&](ParsedExpression &expression) {
        if (expression.HasAlias() || expression.GetExpressionClass() == ExpressionClass::STAR ||
            qualified_calls.empty()) return;
        // DuckDB derives an unaliased expression's public name from its
        // original rendering. A qualified function must not rename the slot.
        bool changed = false, semantic = false;
        std::function<void(const ParsedExpression &)> inspect = [&](const ParsedExpression &node) {
            if (node.GetExpressionClass() == ExpressionClass::FUNCTION) {
                auto &call = node.Cast<FunctionExpression>();
                changed |= qualified_calls.count(&call) != 0;
                semantic |= call.FunctionName() == "__yardstick_at" || IsYardstickMeasureCall(call);
            }
            ParsedExpressionIterator::EnumerateChildren(node, inspect);
        };
        inspect(expression);
        if (!changed || semantic) return;
        auto span = NativeProjectionSpan(expression, sql);
        if (!span.IsValid()) return;
        replacements.push_back({span.End(), {span.End(), " AS " + QuoteIdentifier(NameString(expression.GetName()))}});
    };
#endif
    visitor.Query(*query.node);
    auto result = sql;
#if SQLCTX_GRAMMAR_EXTENSION
    if (!standard_calls.empty()) {
        // Reparse once after converting the outermost calls. Their children
        // have moved, so all source spans must come from the new SQL.
        std::sort(standard_calls.begin(), standard_calls.end(),
                  [](const auto &a, const auto &b) { return a.first.Start() < b.first.Start(); });
        result.clear();
        idx_t cursor = 0;
        for (auto &call : standard_calls) {
            if (call.first.Start() < cursor) continue;
            result += sql.substr(cursor, call.first.Start() - cursor) + call.second;
            cursor = call.first.End();
        }
        result += sql.substr(cursor);
        if (result != sql) {
            auto parsed = ParseDefinition(result, DefinitionParserOptions(context), true);
            auto &view = parsed[0]->Cast<CreateStatement>().info->Cast<CreateViewInfo>();
            return QualifyDefinitionSources(context, definitions, result, *view.query, temporary_dependency);
        }
    }
#endif
    // A chained method and its receiver can start at the same byte. Apply
    // the receiver first, then wrap it in the outer call.
    std::reverse(replacements.begin(), replacements.end());
    std::stable_sort(replacements.begin(), replacements.end(),
                     [](const auto &a, const auto &b) { return a.first > b.first; });
    for (auto &replacement : replacements) {
        result.replace(replacement.first, replacement.second.first - replacement.first, replacement.second.second);
    }
    return result;
}
} // namespace

string QualifyNativeMeasureSources(ClientContext &context, const string &sql, const ParserOptions &options) {
    // Mask only declaration markers. Keeping byte offsets intact lets us
    // replace table references in the original SQL without losing aliases,
    // star projections or the caller's grammar-specific expressions.
    vector<unique_ptr<SQLStatement>> statements;
#if SQLCTX_GRAMMAR_EXTENSION
    auto current = CurrentNativeYardstickParserOptions();
    Parser parser(current ? *current : options);
    if (ParseNativeDefinitionSources(sql, parser)) {
        statements = std::move(parser.statements);
    } else
#endif
    {
        statements = Parse(MaskMeasureDeclarations(sql), options);
    }
    if (statements.size() != 1 || statements[0]->type != StatementType::CREATE_STATEMENT) return sql;
    auto &info = statements[0]->Cast<CreateStatement>().info;
    if (!info || info->type != CatalogType::VIEW_ENTRY) return sql;
    auto &view = info->Cast<CreateViewInfo>();
    if (view.on_conflict == OnCreateConflict::IGNORE_ON_CONFLICT) {
        auto binder = Binder::CreateBinder(context);
        binder->SearchSchema(view);
        if (FindNativeEntry(context, GetName(view))) return sql;
    }
    // Native views use DuckDB's own dependency rules. Only persistent
    // table-backed definitions prohibit temporary sources here.
    return QualifyDefinitionSources(context, nullptr, sql, *view.query);
}

bool RouteYardstickDefinitionStatements(const string &query, const ParserOptions &options) {
    if (parsing_bypass) return false;
    if (StringUtil::Contains(StringUtil::Lower(query), DEFINITION_SETTING)) return true;
#if SQLCTX_GRAMMAR_EXTENSION
    return options.context && !DefinitionTable(*options.context).empty();
#else
    std::lock_guard<std::mutex> lock(routing_lock);
    return routing_sessions.count(options.extensions.get()) != 0;
#endif
}
bool YardstickDefinitionParsingBypassed() { return parsing_bypass != 0; }
bool YardstickDefinitionStoreConfigured(const ClientContext &context) { return !DefinitionTable(context).empty(); }

#if SQLCTX_GRAMMAR_EXTENSION
static QueryNode *StatementQuery(SQLStatement &statement);
static bool IsMeasureQuery(const SelectStatement *query);

// MODEL is an alternative way to declare the input of a measure query. Give
// the native compiler inline declarations so it sees the complete join before
// any side has been grouped. In particular it owns membership, AT and fanout.
unique_ptr<SQLStatement> CompileModelMeasureQuery(ClientContext &context, const string &sql,
                                                  bool explicit_semantic, bool report_warnings) {
    if (MaskMeasureDeclarations(sql) != sql) return nullptr;
    bool aggregate = yardstick_has_aggregate(sql.c_str());
    bool has_at = yardstick_has_at_syntax(sql.c_str());
    auto options = CurrentNativeYardstickParserOptions();
    if (!options) return nullptr;
    unique_ptr<DefinitionScope> definitions;
    if (!active_definitions && YardstickDefinitionStoreConfigured(context)) {
        definitions = make_uniq<DefinitionScope>(context, *options);
    }
    Parser parser(*options);
    if (!ParseNativeYardstickQuery(sql, parser) || parser.statements.size() != 1) return nullptr;
    auto &original = *parser.statements[0];
    auto query = StatementQuery(original);
    if (!query) return nullptr;

    auto snapshot = ReadSqlctxCatalog(context, NameString(DatabaseManager::GetDefaultDatabase(context)));
    if (snapshot.payload.empty()) return nullptr;
    unordered_set<const ParsedExpression *> semantic_columns;
    bool measure_view = false;
    DefinitionSourceVisitor qualifiers([&](BaseTableRef &ref, const auto &ctes) {
        if (measure_view) return;
        auto input = GetName(ref);
        if (input.catalog.empty() && input.schema.empty() && ctes.count(StringUtil::Lower(input.name))) return;
        SqlctxMeasureTarget target;
        string key;
        measure_view = (active_definitions && active_definitions->Find(input)) ||
                       ResolveSqlctxMeasureView(context, input.catalog, input.schema, input.name, target, key);
        if (!measure_view) {
            if (auto entry = ViewSource(context, input); entry && entry->type == CatalogType::VIEW_ENTRY) {
                auto &view = entry->Cast<ViewCatalogEntry>();
                measure_view = IsMeasureQuery(view.query.get()) || view.tags.contains(SQLCTX_NATIVE_MEASURE);
            }
        }
    });
    qualifiers.visit_column = [&](ColumnRefExpression &column) {
        auto &parts = column.ColumnNames();
        if (parts.size() >= 3 && StringUtil::CIEquals(NameString(parts[parts.size() - 3]), "semantic")) {
            semantic_columns.insert(&column);
        }
    };
    qualifiers.Query(*query);
    if (!aggregate && !measure_view) return nullptr;
    if (query->type == QueryNodeType::INSERT_QUERY_NODE) {
        auto &insert = query->Cast<InsertQueryNode>();
        if (!insert.select_statement) return nullptr;
        QualifySqlctxPhysicalSources(context, *insert.select_statement->node, snapshot, explicit_semantic);
    } else {
        QualifySqlctxPhysicalSources(context, *query, snapshot, explicit_semantic);
    }
    struct Edit {
        idx_t start, end;
        string replacement;
    };
    vector<Edit> edits;
    auto tokens = Parser::Tokenize(sql);
    case_insensitive_map_t<case_insensitive_set_t> metrics;
    auto fields = sqlctx_snapshot_catalog(snapshot.payload.c_str(), "", nullptr, nullptr);
    if (fields.error) {
        string message(fields.error);
        sqlctx_free_catalog_entries(fields);
        throw BinderException("sqlctx: %s", SqlctxErrorText(message));
    }
    for (idx_t i = 0; i < fields.count; ++i) {
        auto &field = fields.entries[i];
        // A dimensions-only MODEL is still a semantic relation. Its join
        // keys and filters must use its declared projection and source.
        if (string(field.kind) == "model") metrics.try_emplace(field.name);
        if (field.model_name && string(field.kind) == "metric") metrics[field.model_name].insert(field.name);
    }
    sqlctx_free_catalog_entries(fields);

    // Each SELECT owns a distinct set of aliases, even when it appears in a
    // CTE, set operation, subquery, CREATE or INSERT. Keep the complete caller
    // SQL (including PEG-only AT clauses) for one native lowering pass.
    bool translated_model = false;
    string unsupported;
    DefinitionSourceVisitor scopes([](BaseTableRef &, const auto &) {});
    scopes.visit_select = [&](SelectNode &select, const auto &ctes) {
        if (!select.from_table) return;
        if (!aggregate && select.from_table->type != TableReferenceType::JOIN) return;
        case_insensitive_map_t<string> models;
        case_insensitive_set_t aliases, semantic_views, from_aliases;
        for (auto &item : select.select_list) {
            if (item->HasAlias()) aliases.insert(NameString(item->GetAlias()));
        }
        struct Reference {
            ColumnRefExpression &column;
            bool bare;
        };
        vector<Reference> columns;
        vector<string> using_columns;
        bool star = false;
        bool decorated_measure = false;
        std::function<void(ParsedExpression &, bool)> collect = [&](ParsedExpression &expr, bool bare) {
            auto kind = expr.GetExpressionClass();
            if (kind == ExpressionClass::SUBQUERY || kind == ExpressionClass::LAMBDA) return;
            if (kind == ExpressionClass::STAR) star = true;
            if (kind == ExpressionClass::COLUMN_REF) {
                columns.push_back({expr.Cast<ColumnRefExpression>(), bare});
                return;
            }
            if (kind == ExpressionClass::WINDOW) {
                if (IsYardstickMeasureCall(expr.Cast<WindowExpression>())) decorated_measure = true;
                bare = false;
            } else if (kind == ExpressionClass::FUNCTION && IsYardstickMeasureCall(expr.Cast<FunctionExpression>())) {
                auto &fn = expr.Cast<FunctionExpression>();
                if (fn.Distinct() || fn.Filter() || fn.ExportState() ||
                    (fn.OrderBy() && !fn.OrderBy()->orders.empty())) {
                    decorated_measure = true;
                }
                bare = false;
            }
            ParsedExpressionIterator::EnumerateChildren(expr, [&](ParsedExpression &child) { collect(child, bare); });
        };
        for (auto &item : select.select_list) {
            star |= item->GetExpressionClass() == ExpressionClass::STAR;
            collect(*item, true);
        }
        auto projections = columns.size();
        if (select.having) collect(*select.having, true);
        if (select.qualify) collect(*select.qualify, true);
        ParsedExpressionIterator::EnumerateQueryNodeModifiers(select,
            [&](unique_ptr<ParsedExpression> &expr) { collect(*expr, true); });
        if (select.where_clause) collect(*select.where_clause, false);
        for (auto &item : select.groups.group_expressions) collect(*item, false);
        std::function<void(TableRef &)> collect_from = [&](TableRef &ref) {
            if (ref.type == TableReferenceType::JOIN) {
                auto &join = ref.Cast<JoinRef>();
                if (join.condition) collect(*join.condition, false);
                for (auto &column : join.using_columns) using_columns.push_back(NameString(column));
                collect_from(*join.left);
                collect_from(*join.right);
                return;
            }
            if (ref.type == TableReferenceType::BASE_TABLE) {
                auto input = GetName(ref.Cast<BaseTableRef>());
                from_aliases.insert(ref.alias.empty() ? input.name : NameString(ref.alias));
            } else if (!ref.alias.empty()) {
                from_aliases.insert(NameString(ref.alias));
            }
        };
        collect_from(*select.from_table);
        std::function<void(TableRef &)> translate = [&](TableRef &ref) {
            if (ref.type == TableReferenceType::JOIN) {
                auto &join = ref.Cast<JoinRef>();
                translate(*join.left);
                translate(*join.right);
                return;
            }
            if (ref.type != TableReferenceType::BASE_TABLE) return;
            auto &base = ref.Cast<BaseTableRef>();
            auto input = GetName(base);
            bool semantic = StringUtil::CIEquals(input.schema, "semantic");
            if ((!input.catalog.empty() && !(semantic && StringUtil::CIEquals(input.catalog, snapshot.catalog))) ||
                (!input.schema.empty() && !semantic) ||
                (!semantic && ctes.count(StringUtil::Lower(input.name)))) return;
            if (!explicit_semantic && !semantic && active_definitions && active_definitions->Find(input)) return;
            if (semantic) {
                if (FindNativeEntry(context, input)) return;
                SqlctxMeasureTarget target;
                string key;
                ViewName ordinary {"", "", input.name};
                if (ResolveSqlctxMeasureView(context, input.catalog, input.schema, input.name, target, key)) {
                    ordinary = {target.catalog, target.schema, target.name};
                } else if (active_definitions && !metrics.count(input.name)) {
                    if (auto stored = active_definitions->Find(ordinary)) ordinary = stored->name;
                }
                if (!ordinary.catalog.empty()) {
                    auto span = BaseTableSpan(sql, tokens, base);
                    edits.push_back({span.first, span.second, ordinary.SQL()});
                    semantic_views.insert(input.name);
                    return;
                }
            }
            if (!metrics.count(input.name)) return;
            auto alias = ref.alias.empty() ? input.name : NameString(ref.alias);
            std::unordered_set<string> from_aliases;
            std::function<void(const TableRef &)> collect_aliases = [&](const TableRef &tref) {
                if (!tref.alias.empty()) {
                    from_aliases.insert(StringUtil::Lower(NameString(tref.alias)));
                } else if (tref.type == TableReferenceType::BASE_TABLE) {
                    from_aliases.insert(StringUtil::Lower(NameString(tref.Cast<BaseTableRef>().Table())));
                }
                if (tref.type == TableReferenceType::JOIN) {
                    auto &join = tref.Cast<JoinRef>();
                    if (join.left) collect_aliases(*join.left);
                    if (join.right) collect_aliases(*join.right);
                }
            };
            if (select.from_table) collect_aliases(*select.from_table);
            vector<const char *> requested;
            for (auto &column : columns) {
                auto &parts = column.column.ColumnNames();
                if (parts.empty()) continue;
                if (parts.size() == 1) {
                    requested.push_back(parts[0].GetIdentifierName().c_str());
                } else if (parts.size() >= 3 && semantic_columns.count(&column.column) &&
                           StringUtil::CIEquals(NameString(parts[1]), alias)) {
                    requested.push_back(parts[2].GetIdentifierName().c_str());
                } else if (StringUtil::CIEquals(NameString(parts[0]), alias)) {
                    requested.push_back(parts[1].GetIdentifierName().c_str());
                } else if (!from_aliases.count(StringUtil::Lower(NameString(parts[0])))) {
                    // Unqualified struct column reference (e.g. `meta.country`): request root struct column.
                    requested.push_back(parts[0].GetIdentifierName().c_str());
                }
            }
            for (auto &column : using_columns) requested.push_back(column.c_str());
            bool prefer_rollups =
                !measure_view && !has_at && !decorated_measure && select.from_table->type == TableReferenceType::BASE_TABLE;
            auto result = sqlctx_snapshot_measure_source(snapshot.payload.c_str(), input.name.c_str(),
                                                         requested.data(), requested.size(), star, prefer_rollups);
            string source = result.sql ? result.sql : "";
            string error = result.error ? result.error : "";
            sqlctx_free_result(result);
            if (!error.empty()) throw BinderException("sqlctx: %s", SqlctxErrorText(error));
            if (source.empty() || !ref.query_location.IsValid() || base.at_clause || !base.column_name_alias.empty()) {
                unsupported = input.name;
                if (measure_view && select.from_table->type == TableReferenceType::JOIN) {
                    throw BinderException("sqlctx: MODEL %s cannot be evaluated over input rows in a measure join", unsupported);
                }
                return;
            }
            // Resolve backing tables outside the caller's CTE scope. A CTE
            // named like a model's physical table must never replace its data.
            auto parsed = ParseDefinition(source, *options);
            if (parsed.size() != 1 || parsed[0]->type != StatementType::SELECT_STATEMENT) {
                throw BinderException("Expected one MODEL source projection");
            }
            source = QualifyDefinitionSources(context, nullptr, source, parsed[0]->Cast<SelectStatement>(), nullptr, true);
            auto span = BaseTableSpan(sql, tokens, base);
            string replacement = "(" + source + ")";
            if (ref.alias.empty()) replacement += " AS " + QuoteIdentifier(alias);
            edits.push_back({span.first, span.second, std::move(replacement)});
            models[alias] = input.name;
            translated_model = true;
        };
        translate(*select.from_table);
        // Implicit relationship joins reference another semantic MODEL without
        // naming it in FROM. Let the MODEL compiler handle those queries.
        if (!models.empty() && !measure_view) {
            for (auto &column : columns) {
                auto &parts = column.column.ColumnNames();
                if (parts.size() < 2) continue;
                auto qualifier = NameString(parts[parts.size() - 2]);
                if (!from_aliases.count(qualifier) && metrics.count(qualifier)) {
                    unsupported = qualifier;
                    return;
                }
            }
        }
        unordered_set<const ParsedExpression *> implicit;
        // Bare MODEL metrics use caller context, including in HAVING. Leave
        // unqualified references unqualified for DuckDB's ambiguity checks.
        for (idx_t i = 0; i < columns.size(); ++i) {
            auto &ref = columns[i].column;
            auto &parts = ref.ColumnNames();
            auto span = ref.GetQueryLocation();
            if (!span.IsValid() || !span.length) continue;
            auto field = NameString(parts.back());
            if (i >= projections && parts.size() == 1 && aliases.count(field)) continue;
            bool wrap = false;
            for (auto &model : models) {
                if (parts.size() > 1) {
                    bool alias_match = (parts.size() == 2 && StringUtil::CIEquals(NameString(parts[0]), model.first)) ||
                                       (parts.size() == 3 && semantic_columns.count(&ref) &&
                                        StringUtil::CIEquals(NameString(parts[1]), model.first));
                    if (!alias_match) continue;
                }
                // Compact MODEL declarations retain quotes on field aliases.
                auto &names = metrics.at(model.second);
                wrap |= columns[i].bare && (names.count(field) || names.count(QuoteIdentifier(field)));
            }
            // SemanticReferences normalized semantic.model.field to model.field
            // in the AST. Carry that resolution into the caller's source text.
            bool qualified = semantic_columns.count(&ref) &&
                             (parts.size() == 2 || semantic_views.count(NameString(parts[parts.size() - 2])));
            if (!wrap && !qualified) continue;
            auto text = qualified ? ColumnRefExpression(parts.back(), parts[parts.size() - 2]).ToString()
                                  : sql.substr(span.Start(), span.length);
            if (wrap) {
                implicit.insert(&ref);
                text = "AGGREGATE(" + text + ")";
            }
            edits.push_back({span.Start(), span.End(), std::move(text)});
        }
        // Name the fields before lowering so enclosing scopes can bind them.
        if (&select != measure_outputs::Projection(original)) {
            for (auto &field : measure_outputs::OutputNames(select, nullptr, implicit)) {
                auto span = NativeProjectionSpan(*select.select_list[field.first], sql);
                if (span.IsValid()) edits.push_back({span.End(), span.End(), " AS " + QuoteIdentifier(field.second)});
            }
        }
    };
    scopes.Query(*query);
    // The ordinary model compiler must see the entire statement if any
    // model needs advanced planning. Never submit a partially edited join.
    if (!translated_model || (!unsupported.empty() && !measure_view)) return nullptr;
    if (!unsupported.empty()) throw BinderException("sqlctx: cannot combine MODEL %s with inline measures", unsupported);
    std::sort(edits.begin(), edits.end(), [](const Edit &a, const Edit &b) { return a.start > b.start; });
    auto translated = sql;
    for (auto &edit : edits) translated.replace(edit.start, edit.end - edit.start, edit.replacement);
    auto statements = Parse(LowerStatement(context, translated, report_warnings), *options);
    if (statements.size() != 1 || statements[0]->type != original.type) {
        throw BinderException("Expected one compiled measure statement");
    }
    QualifyPermanentViewReferences(context, *statements[0]);
    Parser projected(*options);
    if (ParseNativeYardstickQuery(translated, projected) && projected.statements.size() == 1) {
        ApplyMeasureOutputs(context, *projected.statements[0], *statements[0]);
    }
    return std::move(statements[0]);
}
#endif

unique_ptr<TableRef> YardstickDefinitionQueryRef(ClientContext &context, const string &sql,
                                                const ParserOptions &options, ParserExtensionInfo *parser_info,
                                                bool report_warnings, bool explicit_semantic) {
    if (DefinitionTable(context).empty()) return nullptr;
    ParsingBypass bypass;
#if SQLCTX_GRAMMAR_EXTENSION
    NativeYardstickBindScope bind_scope(context);
    NativeYardstickParseScope parse_scope(parser_info, options);
#endif
    unique_ptr<SQLStatement> original;
    if (!NeedsYardstickBinding(context, sql, options, original) && !explicit_semantic) {
        // A parameterized SELECT can come through this bind-replace path
        // even when all of its inputs are ordinary native tables.
        auto statements = Parse(sql, options);
        if (statements.size() != 1 || statements[0]->type != StatementType::SELECT_STATEMENT) {
            throw BinderException("yardstick() requires one SELECT statement");
        }
        return make_uniq<SubqueryRef>(unique_ptr_cast<SQLStatement, SelectStatement>(std::move(statements[0])));
    }
    unique_ptr<DefinitionScope> local_definitions;
    if (!active_definitions || &active_definitions->context != &context) {
        local_definitions = make_uniq<DefinitionScope>(context, options);
    }
    if (original && original->type == StatementType::SELECT_STATEMENT &&
        HasSqlctxModelSource(context, *original, &active_definitions->store, explicit_semantic)) {
        if (auto model = CompileSqlctxModelStatement(context, *original, sql, report_warnings, explicit_semantic)) {
            return make_uniq<SubqueryRef>(unique_ptr_cast<SQLStatement, SelectStatement>(std::move(model)));
        }
    }
    auto query = LowerStatement(context, sql, report_warnings);
    auto statements = Parse(query, options);
    if (statements.size() != 1 || statements[0]->type != StatementType::SELECT_STATEMENT) {
        throw BinderException("yardstick() requires one SELECT statement");
    }
    QualifyPermanentViewReferences(context, *statements[0]);
    return make_uniq<SubqueryRef>(unique_ptr_cast<SQLStatement, SelectStatement>(std::move(statements[0])));
}

namespace {
thread_local ClientContext *catalog_context = nullptr;

// A parser can run before a transaction begins. At that point we only
// know whether a measure view could exist. Resolve names at bind time.
std::atomic<idx_t> live_measure_queries {0};

// DuckDB moves the query into its MVCC catalog entry. Copy() preserves the
// metadata through ALTER and plan copies. A reopened database reconstructs
// the snapshot from the qualified declaration on the same catalog version.
class MeasureQuery final : public SelectStatement {
public:
    MeasureQuery(SelectStatement &source, std::shared_ptr<void> definition, string declaration)
        : definition(std::move(definition)), declaration(std::move(declaration)) {
        node = std::move(source.node);
        query = std::move(source.query);
        named_param_map = std::move(source.named_param_map);
        stmt_location = source.stmt_location;
#if SQLCTX_NEW_EXPRESSION_API
        has_anonymous_parameters = source.has_anonymous_parameters;
#else
        stmt_length = source.stmt_length;
#endif
        ++live_measure_queries;
    }
    ~MeasureQuery() override {
        --live_measure_queries;
    }
    unique_ptr<SQLStatement> Copy() const override {
        auto copy = SelectStatement::Copy();
        return make_uniq<MeasureQuery>(copy->Cast<SelectStatement>(), definition, declaration);
    }
    std::shared_ptr<void> definition;
    // Re-evaluate inherited formulas against the transaction-visible input.
    string declaration;
};

// main.v explicitly selects the permanent measure view even if a TEMP
// object shadows it. Ordinary views retain DuckDB's own lookup rules.
optional_ptr<CatalogEntry> PermanentMeasure(ClientContext &context, ViewName name) {
    if (!name.catalog.empty() || !StringUtil::CIEquals(name.schema, "main")) return nullptr;
    name.catalog = NameString(DatabaseManager::GetDefaultDatabase(context));
    auto entry = FindNativeEntry(context, name);
    if (!entry || entry->type != CatalogType::VIEW_ENTRY ||
        (!SqlctxIsNativeMeasureView(*entry) &&
#if SQLCTX_GRAMMAR_EXTENSION
         !entry->tags.contains(SQLCTX_NATIVE_MEASURE) &&
#endif
         !dynamic_cast<const MeasureQuery *>(entry->Cast<ViewCatalogEntry>().query.get()))) return nullptr;
    return entry;
}
} // namespace

#if SQLCTX_GRAMMAR_EXTENSION
static bool IsMeasureQuery(const SelectStatement *query) {
    return dynamic_cast<const MeasureQuery *>(query) != nullptr;
}
#endif

bool HasCatalogReference(const string &sql) {
    if (!live_measure_queries.load()) return false;
    // ALTER VIEW can change the exposed name without updating the query.
    // Even a dimension-only projection must resolve the same catalog entry
    // as a star, including when an identically named TEMP object exists.
    auto lower = StringUtil::Lower(sql);
#if SQLCTX_GRAMMAR_EXTENSION
    // A scalar macro can read a measure without a FROM at the call site.
    if (lower.find('(') != string::npos && FirstKeyword(sql) == "SELECT") return true;
#endif
    return StringUtil::Contains(lower, "from") || StringUtil::Contains(lower, "pivot") ||
           StringUtil::Contains(lower, "table") || StringUtil::Contains(lower, "merge") ||
           StringUtil::Contains(lower, "summarize") || StringUtil::Contains(lower, "desc") ||
           StringUtil::Contains(lower, "copy") || FirstKeyword(sql) == "ALTER";
}

static QueryNode *StatementQuery(SQLStatement &statement) {
    if (statement.type == StatementType::EXPLAIN_STATEMENT) {
        return StatementQuery(*statement.Cast<ExplainStatement>().stmt);
    }
    QueryNode *query = nullptr;
    if (statement.type == StatementType::SELECT_STATEMENT) {
        query = statement.Cast<SelectStatement>().node.get();
    } else if (statement.type == StatementType::CREATE_STATEMENT) {
        auto &info = *statement.Cast<CreateStatement>().info;
        if (info.type == CatalogType::TABLE_ENTRY && info.Cast<CreateTableInfo>().query) {
            query = info.Cast<CreateTableInfo>().query->node.get();
        } else if (info.type == CatalogType::VIEW_ENTRY && info.Cast<CreateViewInfo>().query) {
            query = info.Cast<CreateViewInfo>().query->node.get();
        }
#if SQLCTX_GRAMMAR_EXTENSION
    } else if (statement.type == StatementType::COPY_STATEMENT) {
        query = statement.Cast<CopyStatement>().info->select_statement.get();
    } else if (statement.type == StatementType::UPDATE_STATEMENT) {
        query = statement.Cast<UpdateStatement>().node.get();
    } else if (statement.type == StatementType::DELETE_STATEMENT) {
        query = statement.Cast<DeleteStatement>().node.get();
    } else if (statement.type == StatementType::MERGE_INTO_STATEMENT) {
        query = statement.Cast<MergeIntoStatement>().node.get();
#endif
    } else if (statement.type == StatementType::INSERT_STATEMENT) {
        auto &insert = statement.Cast<InsertStatement>();
#if SQLCTX_NEW_EXPRESSION_API
        query = insert.node.get();
#else
        if (insert.select_statement) query = insert.select_statement->node.get();
#endif
    }
    return query;
}

#if SQLCTX_GRAMMAR_EXTENSION
static string NormalizeCopyOut(const string &sql, CopyInfo &copy) {
    if (copy.is_from || copy.select_statement) return sql;
    auto table = make_uniq<BaseTableRef>();
    table->SetQualifiedName(copy.GetQualifiedName());
    SelectStatement source;
    auto select = make_uniq<SelectNode>();
    select->from_table = std::move(table);
    source.node = std::move(select);
    if (!NeedsYardstickBinding(*CurrentNativeYardstickClientContext(), source)) return sql;
    vector<string> columns;
    for (auto &column : copy.select_list) columns.push_back(QuoteIdentifier(NameString(column)));
    auto projection = columns.empty() ? "*" : StringUtil::Join(columns, ", ");
    // Preserve the caller's file expression and COPY options byte for byte.
    idx_t start = 0;
    for (auto &token : Parser::Tokenize(sql)) {
        if (token.type != SimplifiedTokenType::SIMPLIFIED_TOKEN_KEYWORD) continue;
        auto pos = token.start;
        if (!start && StringUtil::CIEquals(sql.substr(pos, 4), "COPY")) start = pos + 4;
        if (start && StringUtil::CIEquals(sql.substr(pos, IdentifierEnd(sql, pos) - pos), "TO")) {
            return sql.substr(0, start) + " (SELECT " + projection + " FROM " +
                   copy.GetQualifiedName().ToString() + ") " + sql.substr(pos);
        }
    }
    throw BinderException("Could not locate the measure input in COPY TO");
}

// A write's source is terminal. Project its referenced dimensions and
// measures, so dimension-only writes retain duplicate rows and an unrelated
// measure never contributes an extra group key or side effect.
string NormalizeNativeDmlInputs(const string &sql, SQLStatement &statement) {
    if (statement.type == StatementType::EXPLAIN_STATEMENT) {
        return NormalizeNativeDmlInputs(sql, *statement.Cast<ExplainStatement>().stmt);
    }
    if (statement.type == StatementType::COPY_STATEMENT) {
        return NormalizeCopyOut(sql, *statement.Cast<CopyStatement>().info);
    }
    auto query = StatementQuery(statement);
    if (!query) return sql;
    vector<TableRef *> inputs;
    TableRef *target;
    vector<unique_ptr<ParsedExpression> *> expressions;
    std::unordered_map<TableRef *, identifier_set_t> join_keys;
    bool all_columns = false;
    auto inspect = [&](unique_ptr<ParsedExpression> &expr) {
        if (expr) expressions.push_back(&expr);
    };
    if (query->type == QueryNodeType::UPDATE_QUERY_NODE) {
        auto &update = query->Cast<UpdateQueryNode>();
        target = update.table.get();
        if (update.from_table) inputs.push_back(update.from_table.get());
        if (update.set_info) {
            inspect(update.set_info->condition);
            for (auto &value : update.set_info->expressions) inspect(value);
        }
        for (auto &ret : update.returning_list) inspect(ret);
    } else if (query->type == QueryNodeType::DELETE_QUERY_NODE) {
        auto &del = query->Cast<DeleteQueryNode>();
        target = del.table.get();
        for (auto &ref : del.using_clauses) inputs.push_back(ref.get());
        inspect(del.condition);
        for (auto &ret : del.returning_list) inspect(ret);
    } else if (query->type == QueryNodeType::MERGE_QUERY_NODE) {
        auto &merge = query->Cast<MergeQueryNode>();
        target = merge.target.get();
        inputs.push_back(merge.source.get());
        inspect(merge.join_condition);
        join_keys[merge.source.get()].insert(merge.using_columns.begin(), merge.using_columns.end());
        for (auto &entry : merge.actions) {
            for (auto &action : entry.second) {
                inspect(action->condition);
                if (action->update_info) {
                    for (auto &value : action->update_info->expressions) inspect(value);
                } else if (action->action_type == MergeActionType::MERGE_UPDATE ||
                           (action->action_type == MergeActionType::MERGE_INSERT &&
                            !action->default_values && action->expressions.empty())) {
                    all_columns = true; // implicit INSERT or UPDATE by name/position
                }
                for (auto &value : action->expressions) inspect(value);
            }
        }
        for (auto &ret : merge.returning_list) inspect(ret);
    } else {
        return sql;
    }
    std::map<idx_t, pair<idx_t, string>, std::greater<idx_t>> edits;
    auto tokens = Parser::Tokenize(sql);
    auto layout = [&](TableRef &ref, bool original = false, Identifier qualifier = Identifier()) {
        SelectNode probe;
        probe.from_table = ref.Copy();
        if (original) probe.from_table->column_name_alias.clear();
        probe.select_list.push_back(make_uniq<StarExpression>(qualifier));
        return BindNativeYardstickProbe(probe, {query}).names;
    };
    auto roots = inputs;
    roots.push_back(target);
    auto qualified = [&](const Identifier &relation, const Identifier &name) {
        for (auto *root : roots) {
            if (!HasNativeQualifier(*root, relation)) continue;
            auto columns = layout(*root, false, relation);
            if (std::find(columns.begin(), columns.end(), name) != columns.end()) return true;
        }
        return false;
    };
    for (idx_t i = 0; i < inputs.size(); ++i) {
        auto &ref = *inputs[i];
        if (ref.type == TableReferenceType::JOIN) {
            auto &join = ref.Cast<JoinRef>();
            inputs.push_back(join.left.get());
            inputs.push_back(join.right.get());
            inspect(join.condition);
            auto keys = join_keys[&ref];
            keys.insert(join.using_columns.begin(), join.using_columns.end());
            if (join.ref_type == JoinRefType::NATURAL) {
                auto left = layout(*join.left);
                for (auto &key : layout(*join.right)) {
                    if (std::find(left.begin(), left.end(), key) != left.end()) keys.insert(key);
                }
            }
            join_keys[join.left.get()] = keys;
            join_keys[join.right.get()] = std::move(keys);
        }
    }
    // A scalar or lateral subquery can capture a source column, but names supplied
    // by its own FROM and lambda parameters must never change write grain.
    struct Reference {
        const ColumnRefExpression *column;
        string field;
    };
    vector<Reference> references;
    bool inspected = false;
    for (auto *input : inputs) {
        auto &ref = *input;
        if (ref.type != TableReferenceType::BASE_TABLE) continue;
        auto &base = ref.Cast<BaseTableRef>();
        auto name = GetName(base);
        if (!name.schema.empty() || !query->cte_map.map.contains(base.Table())) {
            SelectStatement source;
            auto select = make_uniq<SelectNode>();
            select->from_table = ref.Copy();
            source.node = std::move(select);
            if (!NeedsYardstickBinding(*CurrentNativeYardstickClientContext(), source)) continue;
        }
        if (!ref.query_location.IsValid() || base.at_clause) {
            throw BinderException("Use an explicit SELECT to evaluate this measure input in DML");
        }
        auto alias = ref.alias.empty() ? base.Table() : ref.alias;
        if (!inspected) {
            auto collect = [&](const ColumnRefExpression &column, const string &field) {
                references.push_back({&column, field});
            };
            for (auto *expr : expressions) VisitNativeFreeColumns(*expr, *query, collect);
            // Visit leaves separately so the join's left input remains visible
            // as a dependency of a lateral right input.
            for (auto *leaf : inputs) {
                if (leaf->type == TableReferenceType::SUBQUERY || leaf->type == TableReferenceType::TABLE_FUNCTION ||
                    leaf->type == TableReferenceType::EXPRESSION_LIST) {
                    VisitNativeFreeColumns(*leaf, *query, collect);
                }
            }
            inspected = true;
        }
        auto names = layout(ref, true);
        auto exposed = names;
        for (idx_t i = 0; i < exposed.size() && i < ref.column_name_alias.size(); ++i) {
            exposed[i] = ref.column_name_alias[i];
        }
        auto wanted = join_keys[input];
        bool whole = all_columns;
        for (auto &reference : references) {
            auto column = reference.column;
            auto &path = column->ColumnNames();
            if (path.size() == 1) {
                if (path.front() == alias && !reference.field.empty()) {
                    wanted.insert(Identifier(reference.field));
                } else {
                    wanted.insert(path.front());
                    whole |= path.front() == alias;
                }
                continue;
            }
            idx_t prefix = 0;
            if (ref.alias.empty() && !name.schema.empty()) {
                if (path.size() >= 3 && path[0] == base.GetQualifiedName().Schema() && path[1] == alias) prefix = 1;
                if (path.size() >= 4 && path[0] == base.GetQualifiedName().Catalog() &&
                    path[1] == base.GetQualifiedName().Schema() && path[2] == alias) prefix = 2;
            }
            if (!prefix && std::find(exposed.begin(), exposed.end(), path[0]) != exposed.end() &&
                !qualified(path[0], path[1])) {
                // detail.n can name a field of a struct column. DuckDB prefers
                // a relation called detail only if it supplies n.
                wanted.insert(path[0]);
                continue;
            }
            if (path[prefix] != alias) continue;
            wanted.insert(path[prefix + 1]);
            if (prefix) {
                // A derived relation retains just the table alias.
                auto location = column->GetQueryLocation();
                if (!location.IsValid()) throw BinderException("Use an alias for the qualified DML input");
                vector<string> names;
                for (idx_t i = prefix; i < path.size(); ++i) names.push_back(QuoteIdentifier(NameString(path[i])));
                edits[location.Start()] = {location.End(), StringUtil::Join(names, ".")};
            }
        }
        vector<string> projection;
        for (idx_t i = 0; i < names.size(); ++i) {
            if (whole || wanted.count(exposed[i])) projection.push_back(QuoteIdentifier(NameString(names[i])));
            else if (i < ref.column_name_alias.size()) projection.push_back("NULL"); // preserve alias positions
        }
        if (projection.empty()) continue;
        auto span = BaseTableSpan(sql, tokens, base);
        edits[span.first] = {span.first, "(SELECT " + StringUtil::Join(projection, ", ") + " FROM "};
        edits[span.second] = {span.second, ref.alias.empty() ? ") AS " + QuoteIdentifier(name.name) : ")"};
    }
    auto result = sql;
    for (auto &edit : edits) result.replace(edit.first, edit.second.first - edit.first, edit.second.second);
    return result;
}
#endif

// Yardstick treats main.v as the permanent view under a TEMP shadow. Pin
// the row source to the same catalog used for its measure expressions.
void QualifyPermanentViewReferences(ClientContext &context, SQLStatement &statement) {
#if SQLCTX_GRAMMAR_EXTENSION
    if (statement.type == StatementType::ALTER_STATEMENT) {
        auto &alter = *statement.Cast<AlterStatement>().info;
        if (alter.type != AlterType::ALTER_VIEW) return;
        auto &name = alter.GetQualifiedName();
        if (PermanentMeasure(context, {NameString(name.Catalog()), NameString(name.Schema()), NameString(name.Name())})) {
            alter.SetQualifiedName(DatabaseManager::GetDefaultDatabase(context), DEFAULT_SCHEMA, name.Name());
        }
        return;
    }
#endif
    if (statement.type == StatementType::DROP_STATEMENT) {
        auto &drop = *statement.Cast<DropStatement>().info;
        auto name = GetName(drop);
        if (drop.type == CatalogType::VIEW_ENTRY && PermanentMeasure(context, name)) {
#if SQLCTX_NEW_EXPRESSION_API
            drop.SetQualifiedName(QualifiedName(DatabaseManager::GetDefaultDatabase(context), DEFAULT_SCHEMA,
                                                Identifier(name.name)));
#else
            drop.catalog = DatabaseManager::GetDefaultDatabase(context);
#endif
        }
        return;
    }
    auto query = StatementQuery(statement);
    if (!query) return;
    DefinitionSourceVisitor visitor([&](BaseTableRef &ref, const DefinitionSourceVisitor::CteNames &) {
        auto name = GetName(ref);
        if (!name.catalog.empty() || !StringUtil::CIEquals(name.schema, DEFAULT_SCHEMA)) return;
        if (!FindNativeEntry(context, {"temp", "main", name.name})) return;
        if (!PermanentMeasure(context, name) && !StoredMainView(context, name)) return;
        name.catalog = NameString(DatabaseManager::GetDefaultDatabase(context));
#if SQLCTX_NEW_EXPRESSION_API
        ref.SetQualifiedName(Identifier(name.catalog), DEFAULT_SCHEMA, Identifier(name.name));
#else
        ref.catalog_name = name.catalog;
#endif
    });
    visitor.Query(*query);
}

void AttachMeasureDefinition(BoundStatement &bound, const string &name, const string &projection,
                             const string &declaration) {
    if (bound.plan->type != LogicalOperatorType::LOGICAL_CREATE_VIEW) return;
    auto &view = bound.plan->Cast<LogicalCreate>().info->Cast<CreateViewInfo>();
    if (!view.query) return;
    // A plain projection must resolve its input again if the underlying
    // view is replaced.
    std::shared_ptr<void> snapshot;
    if (projection.empty() || !declaration.empty()) {
        // A view that both forwards a measure and consumes another must
        // reconstruct the projected formulas and the row query together.
        const auto &source = projection.empty() ? name : projection;
        snapshot = std::shared_ptr<void>(yardstick_snapshot_measure_view(source.c_str()),
                                         yardstick_free_measure_view_snapshot);
    }
    view.query = make_uniq<MeasureQuery>(*view.query, std::move(snapshot), declaration);
}

NativeCatalogBinding::NativeCatalogBinding(ClientContext &context)
    : previous(catalog_context), active(!active_definitions) {
    if (active) {
        yardstick_push_measure_view_namespace();
        catalog_context = &context;
    }
}

NativeCatalogBinding::~NativeCatalogBinding() {
    if (active) {
        catalog_context = previous;
        yardstick_pop_measure_view_namespace();
    }
}

#if !SQLCTX_GRAMMAR_EXTENSION
ClientContext *LegacyYardstickBindingContext() {
    return active_definitions ? &active_definitions->context : catalog_context;
}
#endif

#if SQLCTX_GRAMMAR_EXTENSION
// The built-ins parse SQL in their bind-replace callbacks. Keep this
// parse inside the same grammar scope as the caller, without invoking the
// parser override a second time or evaluating a parameter to discover SQL.
static unique_ptr<SelectStatement> StaticQuerySource(optional_ptr<CatalogEntryRetriever> retriever,
                                                     const FunctionExpression &function,
                                                     bool require_static, string *source = nullptr) {
    auto &name = function.FunctionName();
    if (name != "query" && name != "query_table") return nullptr;
    if (retriever) {
        EntryLookupInfo lookup(CatalogType::TABLE_FUNCTION_ENTRY, function.GetQualifiedName());
        auto entry = retriever->GetEntry(lookup, OnEntryNotFound::RETURN_NULL);
        if (!entry || !entry->internal || entry->type != CatalogType::TABLE_FUNCTION_ENTRY) return nullptr;
    }
    auto &args = function.GetArguments();
    for (auto &arg : args) {
        if (arg.HasName()) throw BinderException("Invalid named parameter \"%s\" for function %s", arg.GetName(), name);
    }
    auto literal = [](const ParsedExpression &expr, LiteralKind kind) -> const Literal * {
        if (expr.GetExpressionClass() != ExpressionClass::CONSTANT) return nullptr;
        auto &value = expr.Cast<ConstantExpression>().GetLiteral();
        return value.kind == kind ? &value : nullptr;
    };
    auto opaque = [&]() -> unique_ptr<SelectStatement> {
        if (require_static) throw BinderException("Yardstick requires literal inputs to %s() for replay", name);
        return nullptr;
    };
    if (args.empty() || args.size() > (name == "query" ? 1 : 2)) return opaque();
    auto &first = args[0].GetExpression();
    string sql;
    if (name == "query") {
        auto text = literal(first, LiteralKind::STRING);
        if (!text) return opaque();
        sql = text->text;
    } else {
        bool by_name = false;
        if (args.size() == 2) {
            auto value = literal(args[1].GetExpression(), LiteralKind::BOOLEAN);
            if (!value) return opaque();
            by_name = value->text == "true";
        }
        vector<string> tables;
        auto add_table = [&](const ParsedExpression &expr) {
            auto value = literal(expr, LiteralKind::STRING);
            if (!value) return false;
            QualifiedName table;
            string error;
            if (!QualifiedName::TryParse(value->text, table, error)) return false;
            tables.push_back("SELECT * FROM " + table.ToString());
            return true;
        };
        if (first.GetExpressionClass() == ExpressionClass::FUNCTION &&
            first.Cast<FunctionExpression>().FunctionName() == "list_value") {
            EntryLookupInfo list_lookup(CatalogType::SCALAR_FUNCTION_ENTRY,
                                        first.Cast<FunctionExpression>().GetQualifiedName());
            if (retriever) {
                auto list = retriever->GetEntry(list_lookup, OnEntryNotFound::RETURN_NULL);
                if (!list || list->type != CatalogType::SCALAR_FUNCTION_ENTRY || !list->internal) return opaque();
            }
            for (auto &arg : first.Cast<FunctionExpression>().GetArguments()) {
                if (!add_table(arg.GetExpression())) return opaque();
            }
        } else if (!add_table(first)) return opaque();
        if (tables.empty()) return opaque();
        sql = StringUtil::Join(tables, by_name ? " UNION ALL BY NAME " : " UNION ALL ");
    }
    auto *parser_options = CurrentNativeYardstickParserOptions();
    if (!parser_options) return opaque();
    Parser parser(*parser_options);
    if (!ParseNativeDefinitionSources(sql, parser) || parser.statements.size() != 1 ||
        parser.statements[0]->type != StatementType::SELECT_STATEMENT ||
        !parser.statements[0]->named_param_map.empty()) return opaque();
    if (source) {
        // Preserve AT suffixes and declaration syntax that ToString omits.
        // Only a statement terminator outside strings/comments can be cut.
        for (auto &token : Parser::Tokenize(sql)) {
            if (sql[token.start] == ';') {
                sql.resize(token.start);
                break;
            }
        }
        *source = std::move(sql);
    }
    return unique_ptr_cast<SQLStatement, SelectStatement>(std::move(parser.statements[0]));
}

static bool SemanticMacroSource(CatalogEntryRetriever &retriever, FunctionExpression &function, bool table,
                                bool saved, string *source = nullptr);

bool BatchReadsTemporaryView(SQLStatement &statement, const Identifier &name) {
    bool found = false;
    DefinitionSourceVisitor sources([&](BaseTableRef &table, const DefinitionSourceVisitor::CteNames &visible) {
        if (table.Table() != name) return;
        auto &target = table.GetQualifiedName();
        if (!target.Catalog().empty()) {
            found |= target.Catalog() == "temp";
        } else if (target.Schema().empty()) {
            found |= !visible.count(StringUtil::Lower(name.GetIdentifierName()));
        } else {
            found |= target.Schema() == "temp" || target.Schema() == "temporary" || target.Schema() == "pg_temp";
        }
    });
    if (auto query = StatementQuery(statement)) sources.Query(*query);
    if (statement.type != StatementType::CREATE_STATEMENT) return found;
    auto &info = *statement.Cast<CreateStatement>().info;
    if (info.type == CatalogType::MACRO_ENTRY || info.type == CatalogType::TABLE_MACRO_ENTRY) {
        // Macro bodies aren't statement queries. Inspect literal sources in
        // them without binding or executing the newly defined macro.
        sources.visit_function = [&](FunctionExpression &function, TableFunctionRef *table, const auto &visible) {
            if (!table) return;
            if (auto nested = StaticQuerySource(nullptr, function, false)) sources.Query(*nested->node, visible);
        };
        for (auto &macro : info.Cast<CreateMacroInfo>().macros) {
            if (info.type == CatalogType::TABLE_MACRO_ENTRY) {
                sources.Query(*macro->Cast<TableMacroFunction>().query_node);
            } else {
                SelectNode body;
                body.select_list.push_back(macro->Cast<ScalarMacroFunction>().expression->Copy());
                sources.Query(body);
            }
        }
    } else if (info.type != CatalogType::VIEW_ENTRY) {
        return found;
    }
    // A saved definition would outlive the batch and could later resolve
    // the same name against a different object. Require a materialized read.
    if (found) throw ParserException("A view or macro cannot retain a batch-local TEMPORARY AS MEASURE view");
    return false;
}

string ExpandStaticQuerySources(const string &sql, bool preflight) {
    if (sql.find('(') == string::npos) return sql;
    auto *parser_options = CurrentNativeYardstickParserOptions();
    if (!parser_options) return sql;
    Parser parser(*parser_options);
    if (!ParseNativeDefinitionSources(sql, parser) || parser.statements.size() != 1) return sql;
    auto query = StatementQuery(*parser.statements[0]);
    if (!query) return sql;
    bool saved = parser.statements[0]->type == StatementType::CREATE_STATEMENT &&
                 parser.statements[0]->Cast<CreateStatement>().info &&
                 parser.statements[0]->Cast<CreateStatement>().info->type == CatalogType::VIEW_ENTRY;
    // Batch TEMP checks run before there is a transaction or catalog lookup.
    unique_ptr<CatalogEntryRetriever> retriever;
    if (!preflight) {
        auto *client_ctx = CurrentNativeYardstickClientContext();
        if (client_ctx) retriever = make_uniq<CatalogEntryRetriever>(*client_ctx);
    }
    auto tokens = Parser::Tokenize(sql);
    vector<std::pair<idx_t, std::pair<idx_t, string>>> edits;
    std::set<const ParsedExpression *> scalar_macros;
    DefinitionSourceVisitor visitor([](BaseTableRef &, const DefinitionSourceVisitor::CteNames &) {});
    visitor.visit_function = [&](FunctionExpression &function, TableFunctionRef *table, const auto &) {
        string nested;
        if (!(table && StaticQuerySource(retriever.get(), function, !preflight, &nested)) &&
            (!retriever || !SemanticMacroSource(*retriever, function, table != nullptr, saved, &nested))) return;
        auto location = table ? table->query_location : function.GetQueryLocation();
        if (!location.IsValid() || (table && table->with_ordinality == OrdinalityType::WITH_ORDINALITY)) {
            throw BinderException("Yardstick cannot preserve this dynamic query source");
        }
        // A TableFunctionRef includes its aliases and optional LATERAL.
        // Replace only the qualified function call, retaining both aliases.
        // For method-chained scalar macros like `(a+b).m()` or `x.m()`, the
        // receiver precedes `.m(...)` inside `location`: match the call's
        // callee token rather than stopping at the receiver's own `(`.
        auto token = std::lower_bound(tokens.begin(), tokens.end(), location.Start(),
            [](const SimplifiedToken &candidate, idx_t offset) { return candidate.start < offset; });
        idx_t edit_start = 0;
        idx_t edit_end = 0;
        bool located = false;
        if (!table && location.length > 0 && location.End() <= sql.size()) {
            // Find the closing ')' at the end of `location` and its matching '('.
            auto loc_end_it = std::lower_bound(tokens.begin(), tokens.end(), location.End(),
                [](const SimplifiedToken &candidate, idx_t offset) { return candidate.start < offset; });
            auto close_it = loc_end_it;
            while (close_it != token) {
                --close_it;
                if (close_it->type != SimplifiedTokenType::SIMPLIFIED_TOKEN_COMMENT) break;
            }
            if (close_it != tokens.end() && sql[close_it->start] == ')') {
                idx_t depth = 1;
                auto open_it = close_it;
                while (open_it != token && depth > 0) {
                    --open_it;
                    if (sql[open_it->start] == ')') depth++;
                    else if (sql[open_it->start] == '(') depth--;
                }
                if (depth == 0 && sql[open_it->start] == '(') {
                    auto callee_it = open_it;
                    while (callee_it != token) {
                        --callee_it;
                        if (callee_it->type != SimplifiedTokenType::SIMPLIFIED_TOKEN_COMMENT) break;
                    }
                    auto dot_it = callee_it;
                    while (dot_it != token) {
                        --dot_it;
                        if (dot_it->type != SimplifiedTokenType::SIMPLIFIED_TOKEN_COMMENT) break;
                    }
                    if (dot_it != callee_it && sql[dot_it->start] == '.') {
                        // Method-chained macro: `(a+b).m()` / `x.m()`. The entire
                        // receiver + `.m(...)` is replaced by the expanded body.
                        edit_start = location.Start();
                        edit_end = close_it->start + 1;
                        located = true;
                    }
                }
            }
        }
        if (!located) {
            while (token != tokens.end() && sql[token->start] != '(') ++token;
            auto start = token;
            auto components = function.GetQualifiedName().Path().size();
            while (components && start != tokens.begin()) {
                --start;
                if (start->type != SimplifiedTokenType::SIMPLIFIED_TOKEN_COMMENT && sql[start->start] != '.') --components;
            }
            idx_t depth = 0;
            for (; token != tokens.end(); ++token) {
                if (sql[token->start] == '(') depth++;
                if (sql[token->start] == ')' && --depth == 0) break;
            }
            if (components || token == tokens.end()) throw BinderException("Could not locate dynamic query source");
            edit_start = start->start;
            edit_end = token->start + 1;
        }
        string replacement;
        if (table) {
            replacement = "(" + ExpandStaticQuerySources(nested, preflight) + "\n)";
        } else {
            scalar_macros.insert(&function);
            // Parse the scalar in a SELECT so nested SQL and macro inputs
            // use the same source expansion as a table macro.
            replacement = "(" + ExpandStaticQuerySources("SELECT " + nested, preflight).substr(7) + ")";
        }
        // DuckDB exposes an unaliased bind-replace subquery under this
        // name. Keep that binding explicit through forwarding projections.
        if (table && table->alias.empty()) replacement += " AS unnamed_subquery";
        edits.push_back({edit_start, {edit_end, std::move(replacement)}});
    };
    visitor.visit_projection = [&](ParsedExpression &expression) {
        if (expression.HasAlias() || !scalar_macros.count(&expression)) return;
        auto span = NativeProjectionSpan(expression, sql);
        if (span.IsValid()) {
            edits.push_back({span.End(), {span.End(), " AS " + QuoteIdentifier(NameString(expression.GetName()))}});
        }
    };
    visitor.Query(*query);
    if (edits.empty()) return sql;
    std::sort(edits.begin(), edits.end(), [](const auto &a, const auto &b) { return a.first < b.first; });
    // A substituted argument can itself contain a macro. It is already
    // expanded in the enclosing body's recursive pass.
    idx_t end = 0;
    string result;
    for (auto &edit : edits) {
        if (edit.first < end) continue;
        result.append(sql, end, edit.first - end);
        result += edit.second.second;
        end = edit.second.first;
    }
    result.append(sql, end);
    return result;
}

static void SetViewSearchPath(CatalogEntryRetriever &retriever, ViewCatalogEntry &view) {
    // Match the view binder's search path even for ordinary views that
    // predate Yardstick. A caller's search path must not reinterpret an
    // unqualified table in a saved query as a different measure view.
    auto &catalog = view.ParentCatalog().GetName();
    retriever.SetSearchPath({CatalogSearchEntry(catalog, view.ParentSchema().name),
                             CatalogSearchEntry(catalog, INVALID_SCHEMA, true)});
}

// Unfold a copy without binding arguments. DuckDB's macro overload resolution
// can itself bind arguments, so inspect every arity-compatible body and
// leave type selection to the authoritative bind.
static unique_ptr<SelectStatement> ProbeMacroBody(const MacroFunction &macro, const FunctionExpression &call) {
    identifier_map_t<const ParsedExpression *> values;
    idx_t positional = 0;
    for (auto &arg : call.GetArguments()) {
        auto &expression = arg.GetExpression();
        if (arg.HasName() || expression.HasAlias()) {
            auto &name = arg.HasName() ? arg.GetName() : expression.GetAlias();
            if (!values.emplace(name, &expression).second) return nullptr;
        } else {
            if (positional >= macro.parameters.size()) return nullptr;
            auto &parameter = macro.parameters[positional++]->Cast<ColumnRefExpression>();
            values[parameter.GetColumnName()] = &expression;
        }
    }
    for (auto &value : macro.default_parameters) values.emplace(value.first, value.second.get());
    for (auto &parameter : macro.parameters) {
        if (!values.count(parameter->Cast<ColumnRefExpression>().GetColumnName())) return nullptr;
    }
    if (values.size() != macro.parameters.size()) return nullptr;
    auto body = make_uniq<SelectStatement>();
    if (macro.type == MacroType::TABLE_MACRO) {
        body->node = macro.Cast<TableMacroFunction>().query_node->Copy();
    } else {
        auto select = make_uniq<SelectNode>();
        select->select_list.push_back(macro.Cast<ScalarMacroFunction>().expression->Copy());
        body->node = std::move(select);
    }
    std::function<void(unique_ptr<ParsedExpression> &, const std::unordered_set<string> &)> substitute =
        [&](unique_ptr<ParsedExpression> &expr, const std::unordered_set<string> &shadowed) {
        if (!expr) return;
        if (expr->GetExpressionClass() == ExpressionClass::COLUMN_REF) {
            auto &column = expr->Cast<ColumnRefExpression>();
            if (!column.IsQualified()) {
                auto lower = StringUtil::Lower(column.GetColumnName().GetIdentifierName());
                if (!shadowed.count(lower)) {
                    auto value = values.find(column.GetColumnName());
                    if (value != values.end()) expr = value->second->Copy();
                }
            }
            return;
        }
        if (expr->GetExpressionClass() == ExpressionClass::LAMBDA) {
            auto &lambda = expr->Cast<LambdaExpression>();
            auto inner_shadowed = shadowed;
            if (AddYardstickLambdaBindings(lambda, inner_shadowed)) {
                substitute(lambda.RightMutable(), inner_shadowed);
                return;
            }
        }
        if (expr->GetExpressionClass() == ExpressionClass::SUBQUERY) {
            auto &sub = expr->Cast<SubqueryExpression>();
            if (sub.Subquery() && sub.Subquery()->node) {
                ParsedExpressionIterator::EnumerateQueryNodeChildren(
                    *sub.Subquery()->node,
                    [&](unique_ptr<ParsedExpression> &child) { substitute(child, shadowed); });
            }
        }
        ParsedExpressionIterator::EnumerateChildren(
            *expr, [&](unique_ptr<ParsedExpression> &child) { substitute(child, shadowed); });
    };
    std::unordered_set<string> root_shadowed;
    ParsedExpressionIterator::EnumerateQueryNodeChildren(
        *body->node, [&](unique_ptr<ParsedExpression> &child) { substitute(child, root_shadowed); });
    return body;
}

static bool SemanticMacroSource(CatalogEntryRetriever &retriever, FunctionExpression &function, bool table,
                                bool saved, string *source) {
    if (function.IsOperator()) return false;
    auto type = table ? CatalogType::TABLE_FUNCTION_ENTRY : CatalogType::SCALAR_FUNCTION_ENTRY;
    auto entry = retriever.GetEntry(EntryLookupInfo(type, function.GetQualifiedName()), OnEntryNotFound::RETURN_NULL);
    if (!entry || entry->internal || entry->type != (table ? CatalogType::TABLE_MACRO_ENTRY : CatalogType::MACRO_ENTRY)) {
        return false;
    }
    auto &macros = table ? entry->Cast<TableMacroCatalogEntry>().macros : entry->Cast<ScalarMacroCatalogEntry>().macros;
    // Keep DuckDB's native expansion for ordinary macros. Only a macro
    // reading semantic inputs needs to expose its body to the rewriter.
    static thread_local std::set<CatalogEntry *> active;
    if (!active.insert(entry.get()).second) return false;
    struct Scope {
        CatalogEntry *entry;
        ~Scope() { active.erase(entry); }
    } scope {entry.get()};
    for (auto &macro : macros) {
        auto body = ProbeMacroBody(*macro, function);
        if (!body || !NeedsYardstickBinding(retriever.GetContext(), *body, saved)) continue;
        if (macros.size() != 1) throw BinderException("Cannot resolve an overloaded macro over a Yardstick measure");
        if (source) {
            *source = table ? body->node->ToString() : body->node->Cast<SelectNode>().select_list[0]->ToString();
        }
        return true;
    }
    return false;
}

// Table function arguments have already been evaluated by the time a
// bound plan can report volatility. Inspect catalog bodies and all possible
// overloads without running the binder to select one.
void ValidateNativeProbeInputs(QueryNode &query) {
    auto &context = *CurrentNativeYardstickClientContext();
    std::set<CatalogEntry *> visited;
    std::set<CatalogEntry *> checked_arguments;
    using CteNames = DefinitionSourceVisitor::CteNames;
    std::function<void(QueryNode &, CatalogEntryRetriever &, const CteNames &)> check =
        [&](QueryNode &node, CatalogEntryRetriever &retriever, const CteNames &outer) {
        DefinitionSourceVisitor sources([&](BaseTableRef &source, const CteNames &ctes) {
            auto name = GetName(source);
            if (name.schema.empty() && ctes.count(StringUtil::Lower(name.name))) return;
            EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, Binder::BindTableName(retriever, source.GetQualifiedName()));
            auto entry = retriever.GetEntry(lookup, OnEntryNotFound::RETURN_NULL);
            if (!entry || entry->type != CatalogType::VIEW_ENTRY || !visited.insert(entry.get()).second) return;
            auto &view = entry->Cast<ViewCatalogEntry>();
            CatalogEntryRetriever local(context);
            SetViewSearchPath(local, view);
            if (view.query) check(*view.query->node, local, {});
        });
        std::function<void(const ParsedExpression &)> argument = [&](const ParsedExpression &expr) {
            auto reject = []() {
                throw ParserException("Yardstick cannot probe a volatile or unproven table function argument");
            };
            if (expr.GetExpressionClass() == ExpressionClass::SUBQUERY) reject();
            if (expr.GetExpressionClass() == ExpressionClass::FUNCTION) {
                auto &call = expr.Cast<FunctionExpression>();
                EntryLookupInfo lookup(CatalogType::SCALAR_FUNCTION_ENTRY, call.GetQualifiedName());
                auto entry = retriever.GetEntry(lookup, OnEntryNotFound::RETURN_NULL);
                if (entry && entry->type == CatalogType::SCALAR_FUNCTION_ENTRY) {
                    for (auto &overload : entry->Cast<ScalarFunctionCatalogEntry>().functions.functions) {
                        if (overload->GetStability() == FunctionStability::VOLATILE) reject();
                    }
                } else if (entry && entry->type == CatalogType::MACRO_ENTRY) {
                    if (checked_arguments.insert(entry.get()).second) {
                        for (auto &macro : entry->Cast<ScalarMacroCatalogEntry>().macros) {
                            for (auto &value : macro->default_parameters) argument(*value.second);
                            argument(*macro->Cast<ScalarMacroFunction>().expression);
                        }
                    }
                } else {
                    reject();
                }
            }
            ParsedExpressionIterator::EnumerateChildren(expr, argument);
        };
        sources.visit_function = [&](FunctionExpression &function, TableFunctionRef *table, const CteNames &visible) {
            if (!table) {
                // A scalar macro in ON or WHERE may itself read from a
                // table function. Its ordinary expressions still get the
                // same bound volatility check as the original predicate.
                EntryLookupInfo lookup(CatalogType::SCALAR_FUNCTION_ENTRY, function.GetQualifiedName());
                auto entry = retriever.GetEntry(lookup, OnEntryNotFound::RETURN_NULL);
                if (!entry || entry->type != CatalogType::MACRO_ENTRY || !visited.insert(entry.get()).second) return;
                for (auto &macro : entry->Cast<ScalarMacroCatalogEntry>().macros) {
                    auto expanded = ProbeMacroBody(*macro, function);
                    if (expanded) check(*expanded->node, retriever, visible);
                }
                // A later invocation may supply different arguments.
                visited.erase(entry.get());
                return;
            }
            for (auto &arg : function.GetArguments()) argument(arg.GetExpression());
            if (auto nested = StaticQuerySource(retriever, function, true)) {
                check(*nested->node, retriever, visible);
                return;
            }
            EntryLookupInfo lookup(CatalogType::TABLE_FUNCTION_ENTRY, function.GetQualifiedName());
            auto entry = retriever.GetEntry(lookup, OnEntryNotFound::RETURN_NULL);
            if (!entry || entry->type != CatalogType::TABLE_MACRO_ENTRY || !visited.insert(entry.get()).second) return;
            for (auto &macro : entry->Cast<TableMacroCatalogEntry>().macros) {
                for (auto &value : macro->default_parameters) argument(*value.second);
                auto expanded = ProbeMacroBody(*macro, function);
                if (expanded) check(*expanded->node, retriever, visible);
            }
            visited.erase(entry.get());
        };
        sources.Query(node, outer);
    };
    CteNames ctes;
    if (auto bindings = CurrentNativeYardstickCteBindings()) {
        for (auto &scope : *bindings) {
            for (auto &entry : scope->cte_map.map) ctes.insert(StringUtil::Lower(NameString(entry.first)));
        }
    }
    CatalogEntryRetriever retriever(context);
    check(query, retriever, ctes);
}

void ValidateNativeProbeInputs(SQLStatement &statement) {
    if (auto query = StatementQuery(statement)) ValidateNativeProbeInputs(*query);
}
#endif

static void VisitViewSources(ClientContext &context, ViewCatalogEntry &view, QueryNode &query,
                             const std::function<void(BaseTableRef &, CatalogEntry &)> &visit) {
#if SQLCTX_GRAMMAR_EXTENSION
    CatalogEntryRetriever retriever(context);
    SetViewSearchPath(retriever, view);
#endif
    DefinitionSourceVisitor sources([&](BaseTableRef &source, const DefinitionSourceVisitor::CteNames &ctes) {
        auto name = GetName(source);
        if (name.schema.empty() && ctes.count(StringUtil::Lower(name.name))) return;
#if SQLCTX_GRAMMAR_EXTENSION
        EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, Binder::BindTableName(retriever, source.GetQualifiedName()));
        auto input = retriever.GetEntry(lookup, OnEntryNotFound::RETURN_NULL);
#else
        auto input = ViewSource(context, name);
#endif
        if (input) visit(source, *input);
    });
    sources.Query(query);
}

static bool ReferencesReopenedMeasure(ClientContext &context, SQLStatement &statement, bool native) {
    auto query = StatementQuery(statement);
    if (!query) return false;
    bool found = false;
    DefinitionSourceVisitor sources([&](BaseTableRef &source, const DefinitionSourceVisitor::CteNames &ctes) {
        if (found) return;
        auto name = GetName(source);
        if (name.schema.empty() && ctes.count(StringUtil::Lower(name.name))) return;
        auto entry = ViewSource(context, name);
        // DuckDB serializes the guarded SELECT and declaration tags, not
        // the process-local MeasureQuery and its native formula snapshot.
        if (!entry || entry->type != CatalogType::VIEW_ENTRY ||
            dynamic_cast<const MeasureQuery *>(entry->Cast<ViewCatalogEntry>().query.get())) return;
#if SQLCTX_GRAMMAR_EXTENSION
        if (entry->tags.contains(SQLCTX_NATIVE_MEASURE)) {
            found = native;
            return;
        }
#endif
        found = !native && SqlctxIsNativeMeasureView(*entry);
    });
    sources.Query(*query);
    return found;
}

bool ReferencesReopenedSqlctxMeasure(ClientContext &context, SQLStatement &statement) {
    return ReferencesReopenedMeasure(context, statement, false);
}

#if SQLCTX_GRAMMAR_EXTENSION
bool ReferencesReopenedNativeMeasure(ClientContext &context, SQLStatement &statement) {
    return !CurrentNativeYardstickClientContext() && ReferencesReopenedMeasure(context, statement, true);
}
#endif

// A parse-time candidate might refer to a view created earlier in the same
// batch. Only the binding transaction can decide whether it reaches a measure.
// Follow catalog entries and lexical CTEs without binding table functions.
bool NeedsYardstickBinding(ClientContext &context, SQLStatement &statement, bool saved_macro) {
    auto query = StatementQuery(statement);
    if (!query) return true;
    bool semantic = false;
    vector<ViewCatalogEntry *> views;
    auto enqueue = [&](CatalogEntry &entry) {
        if (entry.type != CatalogType::VIEW_ENTRY) return;
        auto &view = entry.Cast<ViewCatalogEntry>();
        if (saved_macro || dynamic_cast<const MeasureQuery *>(view.query.get())
#if SQLCTX_GRAMMAR_EXTENSION
            || view.tags.contains(SQLCTX_NATIVE_MEASURE)
#endif
        ) semantic = true;
        else if (view.query) views.push_back(&view);
    };
    DefinitionSourceVisitor sources([&](BaseTableRef &source, const DefinitionSourceVisitor::CteNames &ctes) {
        if (semantic) return;
        auto name = GetName(source);
        if (name.schema.empty() && ctes.count(StringUtil::Lower(name.name))) return;
        if (auto entry = ViewSource(context, name)) enqueue(*entry);
        else semantic = YardstickDefinitionStoreConfigured(context);
    });
#if SQLCTX_GRAMMAR_EXTENSION
    CatalogEntryRetriever retriever(context);
    bool saved = saved_macro || (statement.type == StatementType::CREATE_STATEMENT &&
                                statement.Cast<CreateStatement>().info->type == CatalogType::VIEW_ENTRY);
    sources.visit_function = [&](FunctionExpression &function, TableFunctionRef *table, const auto &) {
        auto &name = function.FunctionName();
        semantic |= name == "__yardstick_measure" || name == "__yardstick_at" ||
                    IsYardstickMeasureCall(function);
        if (!semantic && SemanticMacroSource(retriever, function, table != nullptr, saved)) semantic = true;
        if (table && !semantic && (name == "query" || name == "query_table")) {
            // Without a visible name, a dynamic input may expose the
            // catalog view's NULL placeholders as ordinary columns.
            auto require_static = live_measure_queries.load() != 0 || YardstickDefinitionStoreConfigured(context);
            if (auto nested = StaticQuerySource(retriever, function, require_static)) {
                // Preserve the parsed relation in ordinary saved views too.
                // It may acquire measures when a dependency is replaced.
                semantic = saved || NeedsYardstickBinding(context, *nested);
            }
        }
    };
#endif
    sources.Query(*query);
    std::set<ViewCatalogEntry *> visited;
    while (!semantic && !views.empty()) {
        auto view = views.back();
        views.pop_back();
        if (!visited.insert(view).second) continue;
        VisitViewSources(context, *view, *view->query->node,
                         [&](BaseTableRef &, CatalogEntry &origin) { enqueue(origin); });
    }
    return semantic;
}

bool NeedsYardstickBinding(ClientContext &context, const string &sql, const ParserOptions &options,
                           unique_ptr<SQLStatement> &original) {
    vector<unique_ptr<SQLStatement>> statements;
    try {
#if SQLCTX_GRAMMAR_EXTENSION
        Parser parser(*CurrentNativeYardstickParserOptions());
        if (ParseNativeYardstickQuery(sql, parser)) statements = std::move(parser.statements);
        else
#endif
        statements = Parse(sql, options);
    } catch (const std::exception &error) {
        if (ErrorData(error).Type() != ExceptionType::PARSER) throw;
        return true; // Compatibility AT syntax is parsed after lowering.
    }
    if (statements.size() != 1) return true;
    original = std::move(statements.front());
    auto &statement = *original;
    // Replacing a stored view can remove the final measure from its body.
    if (statement.type == StatementType::CREATE_STATEMENT &&
        statement.Cast<CreateStatement>().info->type == CatalogType::VIEW_ENTRY) return true;
    return NeedsYardstickBinding(context, statement);
}

#if SQLCTX_GRAMMAR_EXTENSION
// ATTACH can change the database name. Replace only catalog identifiers in
// the saved source, leaving comments, string literals and AT syntax intact.
void RelocateNativeMeasureSQL(string &sql, const Identifier &old_catalog, const Identifier &catalog) {
    if (catalog.empty() || catalog == old_catalog) return;
    auto parsed = ParseDefinition(sql, *CurrentNativeYardstickParserOptions(), true);
    auto query = parsed.size() == 1 ? StatementQuery(*parsed[0]) : nullptr;
    if (!query) throw BinderException("Invalid saved measure query");
    auto tokens = Parser::Tokenize(sql);
    std::set<idx_t, std::greater<idx_t>> offsets;
    DefinitionSourceVisitor visitor([&](BaseTableRef &ref, const auto &) {
        if (ref.GetQualifiedName().Catalog() == old_catalog && ref.query_location.IsValid()) {
            offsets.insert(BaseTableSpan(sql, tokens, ref).first);
        }
    });
    visitor.visit_function = [&](FunctionExpression &fn, TableFunctionRef *, const auto &) {
        auto pos = fn.GetQueryLocation();
        if (fn.GetQualifiedName().Catalog() == old_catalog && pos.IsValid()) offsets.insert(pos.Start());
    };
    visitor.visit_column = [&](ColumnRefExpression &column) {
        auto pos = column.GetQueryLocation();
        auto &parts = column.ColumnNames();
        if (parts.size() >= 4 && parts[0] == old_catalog && pos.IsValid()) offsets.insert(pos.Start());
    };
    visitor.Query(*query);
    for (auto offset : offsets) {
        sql.replace(offset, IdentifierEnd(sql, offset) - offset, QuoteIdentifier(NameString(catalog)));
    }
}

unique_ptr<QueryNode> PlainMeasureInput(const BaseTableRef &ref, vector<Identifier> &aliases) {
    auto context = active_definitions ? &active_definitions->context : catalog_context;
    if (!context) return nullptr;
    auto entry = ViewSource(*context, GetName(ref));
    if (!entry || entry->type != CatalogType::VIEW_ENTRY) return nullptr;
    auto &view = entry->Cast<ViewCatalogEntry>();
    auto measure = dynamic_cast<const MeasureQuery *>(view.query.get());
    if (!view.query || (measure && measure->definition)) return nullptr;
    if (!measure && view.tags.contains(SQLCTX_NATIVE_MEASURE) && !view.tags.at(SQLCTX_NATIVE_MEASURE).empty()) {
        return nullptr;
    }
    // A caller's column list overrides only the corresponding leading
    // positions of the view header. Keep any remaining header aliases.
    if (aliases.size() < view.aliases.size()) {
        aliases.insert(aliases.end(), view.aliases.begin() + aliases.size(), view.aliases.end());
    }
    auto &node = *view.query->node;
    auto query = node.type == QueryNodeType::SELECT_NODE ? node.Cast<SelectNode>().SelectNode::Copy() : node.Copy();
    if (!measure && view.tags.contains(SQLCTX_NATIVE_MEASURE)) {
        // The persisted row query is wrapped to requalify its catalog when
        // the file is attached. Recover the same SELECT for lineage analysis.
        auto &from = query->Cast<SelectNode>().from_table->Cast<TableFunctionRef>();
        auto &args = from.function->Cast<FunctionExpression>().GetArguments();
        auto sql = args.at(0).GetExpression().Cast<ConstantExpression>().GetLiteral().text;
        RelocateNativeMeasureSQL(sql, Identifier(view.tags.at(SQLCTX_MEASURE_CATALOG_TAG)), view.ParentCatalog().GetName());
        auto parsed = Parse(sql, *CurrentNativeYardstickParserOptions());
        query = std::move(parsed.at(0)->Cast<SelectStatement>().node);
    }
    VisitViewSources(*context, view, *query, [](BaseTableRef &source, CatalogEntry &input) {
        source.SetQualifiedName(input.ParentCatalog().GetName(), input.ParentSchema().name, input.name);
    });
    return query;
}
#endif

string YardstickStoredRelationName(const BaseTableRef &ref) {
    auto name = GetName(ref);
    auto context = active_definitions ? &active_definitions->context : catalog_context;
    if (!context) return "";
    auto entry = ViewSource(*context, name);
    if (entry) {
        // Private keys are never SQL names, even for an unqualified input
        // whose spelling happens to match a key in the current namespace.
        bool qualified = !name.catalog.empty() || !name.schema.empty() ||
                         StringUtil::StartsWith(StringUtil::Lower(name.name), "__yardstick_");
        // Returning an empty key instructs the parser to use the bare SQL
        // name. A qualified ordinary input may share it with a measure view
        // already imported under that spelling in the same statement.
        auto ordinary_key = qualified ? "__yardstick_table_" + std::to_string(entry->oid) : "";
        if (entry->type != CatalogType::VIEW_ENTRY) return ordinary_key;
        auto &statement = entry->Cast<ViewCatalogEntry>().query;
        auto query = dynamic_cast<const MeasureQuery *>(statement.get());
        auto key = qualified ? "__yardstick_view_" + std::to_string(entry->oid) : name.name;
#if SQLCTX_GRAMMAR_EXTENSION
        auto declaration = query ? &query->declaration :
            entry->tags.contains(SQLCTX_NATIVE_MEASURE) ? &entry->tags.at(SQLCTX_NATIVE_MEASURE) : nullptr;
        auto cache = NativeMeasureProjections();
        if (declaration && !declaration->empty() && cache && CurrentNativeYardstickParserOptions()) {
            auto stamp = "view:" + key;
            auto inserted = cache->emplace(stamp, "");
            if (inserted.second) {
                struct PendingProjectionGuard {
                    std::unordered_map<string, string> *map;
                    string key;
                    bool committed = false;
                    ~PendingProjectionGuard() {
                        if (!committed && map) map->erase(key);
                    }
                } guard {cache, stamp};
                NativeYardstickCteBindScope clear_ctes(nullptr);
                Definition definition {name, *declaration, key, ""};
                if (!query && entry->tags.contains(SQLCTX_MEASURE_CATALOG_TAG)) {
                    RelocateNativeMeasureSQL(definition.sql, Identifier(entry->tags.at(SQLCTX_MEASURE_CATALOG_TAG)),
                                             entry->ParentCatalog().GetName());
                }
                string lowered;
                RegisterDefinition(*context, definition, lowered, *CurrentNativeYardstickParserOptions());
                (*cache)[stamp] = key;
                guard.committed = true;
            } else if (inserted.first->second.empty()) {
                throw BinderException("Cyclic Yardstick view dependency at %s", name.name);
            }
            return qualified ? key : "";
        }
#endif
        if (!query || !query->definition) {
            // A plain view can project a measure placeholder. Expose the
            // defining view under a private key so grouped resolution can
            // reject recomputation through an opaque (possibly filtered) view.
            std::set<ViewCatalogEntry *> visited;
            vector<ViewCatalogEntry *> pending;
            if (statement) pending.push_back(&entry->Cast<ViewCatalogEntry>());
            while (!pending.empty()) {
                auto current = pending.back();
                pending.pop_back();
                if (!visited.insert(current).second) continue;
                VisitViewSources(*context, *current, *current->query->node, [&](BaseTableRef &, CatalogEntry &origin) {
                    if (origin.type != CatalogType::VIEW_ENTRY) return;
                    auto &child_view = origin.Cast<ViewCatalogEntry>();
                    auto child = child_view.query.get();
                    auto original = dynamic_cast<const MeasureQuery *>(child);
                    if (!original || !original->definition) {
                        if (child) pending.push_back(&child_view);
                        return;
                    }
                    auto key = "__yardstick_origin_" + std::to_string(origin.oid);
                    yardstick_import_measure_view(key.c_str(), original->definition.get());
                });
            }
            return ordinary_key;
        }
        yardstick_import_measure_view(key.c_str(), query->definition.get());
#if !SQLCTX_GRAMMAR_EXTENSION
        if (!ref.column_name_alias.empty()) {
            // The compatibility frontend only sees a direct view here.
            // Give each binding its own metadata, leaving the catalog intact.
            auto &view = entry->Cast<ViewCatalogEntry>();
            view.BindView(*context);
            auto columns = view.GetColumnInfo();
            if (!columns) throw BinderException("Missing view columns for %s", name.name);
            auto names = BindContext::AliasColumnNames(name.name, columns->names, view.aliases);
            auto aliases = BindContext::AliasColumnNames(name.name, names, ref.column_name_alias);
            auto binding = "__yardstick_alias_" + std::to_string(entry->oid);
            vector<const char *> inputs, outputs;
            for (idx_t i = 0; i < names.size(); i++) {
                binding += "_" + QuoteIdentifier(aliases[i]);
                inputs.push_back(names[i].c_str());
                outputs.push_back(aliases[i].c_str());
            }
            yardstick_alias_measure_view(key.c_str(), binding.c_str(), inputs.data(), outputs.data(), inputs.size());
            return binding;
        }
#endif
        return qualified ? key : "";
    }
    if (!active_definitions) return "";
    auto definition = active_definitions->Find(name);
    if (!definition) return "";
    active_definitions->Hydrate(*definition);
    return definition->key;
}

#if !SQLCTX_GRAMMAR_EXTENSION
bool LegacyMeasureQualifierMatches(const BaseTableRef &ref, const vector<string> &names) {
    auto context = active_definitions ? &active_definitions->context : catalog_context;
    if (!context || !ref.alias.empty() || names.size() < 3 || names.size() > 4) return false;
    auto entry = ViewSource(*context, GetName(ref));
    return entry && StringUtil::CIEquals(names[names.size() - 2], entry->name) &&
           StringUtil::CIEquals(names[names.size() - 3], entry->ParentSchema().name) &&
           (names.size() == 3 || StringUtil::CIEquals(names[0], entry->ParentCatalog().GetName()));
}

// The 1.5 autocomplete parser can accept a SELECT before Yardstick sees it.
// Recover only a single, ordinary projection of a known measure view. Never
// reinterpret a batch, a CTE shadow, or an explicit AGGREGATE statement.
static void BindLegacyProjection(PlannerExtensionInput &input, BoundStatement &statement) {
    auto &context = input.context;
    auto sql = context.GetCurrentQuery();
    if (!HasCatalogReference(sql) || FirstKeyword(sql) != "SELECT" || yardstick_has_aggregate(sql.c_str())) return;
    vector<unique_ptr<SQLStatement>> parsed;
    try {
        parsed = Parse(sql, context.GetParserOptions());
    } catch (const ParserException &) {
        return;
    }
    if (parsed.size() != 1 || parsed[0]->type != StatementType::SELECT_STATEMENT) return;
    auto &node = *parsed[0]->Cast<SelectStatement>().node;
    if (node.type != QueryNodeType::SELECT_NODE || !node.cte_map.map.empty()) return;
    auto &select = node.Cast<SelectNode>();
    if (!select.from_table || select.from_table->type != TableReferenceType::BASE_TABLE) return;
    auto &ref = select.from_table->Cast<BaseTableRef>();
    auto entry = FindNativeEntry(context, GetName(ref));
    if (!entry || entry->type != CatalogType::VIEW_ENTRY) return;
    auto &view = entry->Cast<ViewCatalogEntry>();
    if (!dynamic_cast<const MeasureQuery *>(view.query.get())) return;
    NativeCatalogBinding catalog(context);
    YardstickStoredRelationName(ref);
    if (select.select_list.size() == 1 && select.select_list[0]->GetExpressionClass() == ExpressionClass::STAR &&
        select.select_list[0]->ToString() == "*") {
        select.select_list.clear();
        for (auto &column : statement.names) select.select_list.push_back(make_uniq<ColumnRefExpression>(column));
    }
    sql = select.ToString();
    if (!yardstick_has_aggregate(sql.c_str())) return;
    statement = BindYardstickDefinitionStatement(context, input.binder,
        YardstickDefinitionParseData(sql, context.GetParserOptions()), nullptr);
}
#endif

void RegisterYardstickDefinitionStore(DBConfig &config) {
    config.AddExtensionOption(DEFINITION_SETTING,
        "Fully qualified table holding Yardstick view definitions; empty uses the legacy in-memory catalog",
        LogicalType::VARCHAR, Value(""), SetDefinitionTable);
    config.replacement_scans.emplace_back(ReplaceDefinition);
    PlannerExtension planner;
    planner.post_bind_function = [](PlannerExtensionInput &input, BoundStatement &statement) {
        auto state = input.context.registered_state->Get<DefinitionSessionState>("yardstick_definition_binding");
        if (state && state->used_binding) {
            input.binder.GetStatementProperties().always_require_rebind = true;
            state->used_binding = false;
        }
#if !SQLCTX_GRAMMAR_EXTENSION
        if (parsing_bypass) return;
        if (DefinitionTable(input.context).empty()) {
            BindLegacyProjection(input, statement);
            return;
        }
        input.binder.GetStatementProperties().always_require_rebind = true;
        string sql;
        ViewName name;
        auto target = statement.plan.get();
        optional_ptr<LogicalExplain> explanation;
        if (target->type == LogicalOperatorType::LOGICAL_EXPLAIN) {
            explanation = target->Cast<LogicalExplain>();
            target = explanation->children[0].get();
        }
        if (target->type == LogicalOperatorType::LOGICAL_CREATE_VIEW) {
            auto &view = target->Cast<LogicalCreate>().info->Cast<CreateViewInfo>();
            if (view.temporary) return;
            name = GetName(view);
            sql = view.ToString();
        } else if (target->type == LogicalOperatorType::LOGICAL_DROP) {
            auto &drop = target->Cast<LogicalSimple>().info->Cast<DropInfo>();
            if (drop.type != CatalogType::VIEW_ENTRY) return;
            name = GetName(drop);
            if (FindNativeEntry(input.context, name)) return;
            sql = drop.ToString();
        } else {
            return;
        }
        DefinitionScope definitions(input.context, input.context.GetParserOptions());
        if (!definitions.Find(name)) return;
        // The native binder planned a catalog write before discovering the
        // managed definition. Replace that write with the store's ordinary DML.
        input.binder.GetStatementProperties().modified_databases.clear();
        auto rewritten = BindYardstickDefinitionStatement(input.context, input.binder,
            YardstickDefinitionParseData(sql, input.context.GetParserOptions()), nullptr);
        if (explanation) {
            explanation->children[0] = std::move(rewritten.plan);
            explanation->logical_plan_unopt = explanation->children[0]->ToString(explanation->explain_format);
            input.binder.GetStatementProperties().return_type = StatementReturnType::QUERY_RESULT;
        } else {
            statement = std::move(rewritten);
        }
#endif
    };
    PlannerExtension::Register(config, std::move(planner));
}

BoundStatement BindYardstickDefinitionStatement(ClientContext &context, Binder &parent,
                                                const YardstickDefinitionParseData &data,
                                                ParserExtensionInfo *parser_info, bool plan_only) {
    ParsingBypass bypass;
    auto table = DefinitionTable(context);
    bool explain = FirstKeyword(data.sql) == "EXPLAIN";
    if (table.empty() && !explain) {
        parent.GetStatementProperties().always_require_rebind = true;
        return BindYardstickUnstoredStatement(context, parent, data.sql, data.options, plan_only);
    }
#if SQLCTX_GRAMMAR_EXTENSION
    NativeYardstickBindScope bind_scope(context, &parent);
    NativeYardstickParseScope parse_scope(parser_info, data.options);
#endif
    if (explain) {
        auto body = ExplainBodyOffset(data.sql);
        auto parsed = Parse(data.sql.substr(0, body) + " SELECT true", YardstickBuiltinParserOptions());
        if (parsed.size() != 1 || parsed[0]->type != StatementType::EXPLAIN_STATEMENT) {
            throw BinderException("Expected one EXPLAIN statement");
        }
        auto &explanation = parsed[0]->Cast<ExplainStatement>();
        auto child = BindYardstickDefinitionStatement(context, parent,
            YardstickDefinitionParseData(data.sql.substr(body), data.options), parser_info,
            explanation.explain_type != ExplainType::EXPLAIN_ANALYZE);
#if SQLCTX_NEW_EXPRESSION_API
        auto plan = make_uniq<LogicalExplain>(std::move(child.plan), explanation.explain_type, explanation.format);
        plan->logical_plan_unopt = plan->children[0]->ToString(context, explanation.format);
        if (explanation.explain_type == ExplainType::EXPLAIN_SQL) {
            plan->sql_output_names = std::move(child.names);
            plan->allow_unsupported_sql = explanation.allow_unsupported_sql;
        }
#else
        auto plan = make_uniq<LogicalExplain>(std::move(child.plan), explanation.explain_type, explanation.explain_format);
        plan->logical_plan_unopt = plan->children[0]->ToString(explanation.explain_format);
#endif
        BoundStatement bound;
        bound.plan = std::move(plan);
        bound.names = {"explain_key", "explain_value"};
        bound.types = {LogicalType::VARCHAR, LogicalType::VARCHAR};
        parent.GetStatementProperties().return_type = StatementReturnType::QUERY_RESULT;
        return bound;
    }
    unique_ptr<SQLStatement> original;
    string body;
    bool explicit_semantic = StartsWithSemantic(data.sql, body);
    const auto &sql = explicit_semantic ? body : data.sql;
    if (!NeedsYardstickBinding(context, sql, data.options, original)) {
        return BindSQL(context, parent, sql, data.options);
    }
    parent.GetStatementProperties().always_require_rebind = true;
    unique_ptr<DefinitionScope> local_definitions;
    if (!active_definitions || &active_definitions->context != &context) {
        local_definitions = make_uniq<DefinitionScope>(context, data.options);
    }
    auto &definitions = *active_definitions;
    // The configured store defers even plain MODEL queries. Resolve them
    // against the caller's current catalog after checking stored names.
    if (original && MaskMeasureDeclarations(sql) == sql &&
        HasSqlctxModelSource(context, *original, &definitions.store, explicit_semantic)) {
        if (auto model = CompileSqlctxModelStatement(context, *original, sql, true, explicit_semantic)) {
            return Binder::CreateBinder(context, &parent)->Bind(*model);
        }
    }
    // Context modifiers need semantic lowering before the builtin parser can
    // accept them. Only view DDL needs inspection before that lowering.
    auto keyword = FirstKeyword(sql);
    bool inspect_ddl = keyword == "CREATE" || keyword == "DROP";
    if (!inspect_ddl) {
        return BindSQL(context, parent, LowerStatement(context, sql), data.options);
    }
#if SQLCTX_GRAMMAR_EXTENSION
    // TABLE shorthand has no source span on its synthetic input. Normalize
    // it before resolving names so the stored SQL pins the input too.
    auto ddl_sql = NormalizeNativeMeasureShorthand(ExpandStaticQuerySources(sql));
#else
    const auto &ddl_sql = sql;
#endif
    auto statements = ParseDefinition(ddl_sql, data.options, true);
    if (statements.size() != 1) throw BinderException("Expected one Yardstick statement");
    auto &statement = *statements[0];
#if SQLCTX_GRAMMAR_EXTENSION
    parse_scope.CaptureMacroParameters(statement);
#endif
    struct ValidationCatalogGuard {
        string &slot;
        string previous;
        ValidationCatalogGuard(string &slot_p, const string &value) : slot(slot_p), previous(slot_p) {
            slot = value;
        }
        ~ValidationCatalogGuard() { slot = std::move(previous); }
    };
    if (statement.type == StatementType::CREATE_STATEMENT &&
        statement.Cast<CreateStatement>().info &&
        statement.Cast<CreateStatement>().info->type == CatalogType::VIEW_ENTRY) {
        auto &view = statement.Cast<CreateStatement>().info->Cast<CreateViewInfo>();
        if (view.temporary) return BindYardstickUnstoredStatement(context, parent, sql, data.options, plan_only);
        auto validator = Binder::CreateBinder(context);
        validator->SearchSchema(view);
        auto name = GetName(view);
        auto existing = definitions.Find(name);
        auto native = FindNativeEntry(context, name);
        if ((existing || native) && view.on_conflict == OnCreateConflict::IGNORE_ON_CONFLICT) {
            auto noop = BindSQL(context, parent, "SELECT true AS Success WHERE false", YardstickBuiltinParserOptions());
            parent.GetStatementProperties().return_type = StatementReturnType::NOTHING;
            return noop;
        }
        bool replace_plain_view = native && !existing && native->type == CatalogType::VIEW_ENTRY &&
            view.on_conflict == OnCreateConflict::REPLACE_ON_CONFLICT &&
            !dynamic_cast<const MeasureQuery *>(native->Cast<ViewCatalogEntry>().query.get());
        if (native && !replace_plain_view) {
            throw CatalogException("%s already exists outside the configured Yardstick definitions table", name.SQL());
        }
        if (existing && view.on_conflict != OnCreateConflict::REPLACE_ON_CONFLICT) {
            throw CatalogException("Yardstick view %s already exists", name.SQL());
        }
        bool temporary_store = StringUtil::StartsWith(StringUtil::Lower(table), "\"temp\".");
        // Only a managed definition must outlive its temporary inputs.
        // Record them while resolving names, then check after classification.
        string temporary_dependency;
        auto definition_sql = QualifyDefinitionSources(context, definitions, ddl_sql, *view.query,
                                                        temporary_store ? nullptr : &temporary_dependency);
        Definition candidate {name, definition_sql, "__yardstick_candidate", ""};
        definitions.Hydrate(candidate, true);
        string lowered;
        bool is_measure = RegisterDefinition(context, candidate, lowered, data.options, !plan_only);
        if (!is_measure && !existing) {
            if (definitions.hydrated.empty()) {
                return BindYardstickUnstoredStatement(context, parent, sql, data.options, plan_only);
            }
            // A dimension-only projection belongs to DuckDB. Its binder
            // strips the view's own catalog, but replacement scans resolve
            // outside the view's search path. Preserve both qualifiers.
            BoundStatement bound;
            {
                ValidationCatalogGuard catalog_guard(definitions.validation_catalog, name.catalog);
                bound = BindYardstickUnstoredStatement(context, parent, definition_sql, data.options, plan_only);
            }
            if (bound.plan && bound.plan->type == LogicalOperatorType::LOGICAL_CREATE_VIEW &&
                !yardstick_has_aggregate(definition_sql.c_str())) {
                auto parsed = Parse(definition_sql, data.options);
                if (parsed.size() != 1 || parsed[0]->type != StatementType::CREATE_STATEMENT ||
                    !parsed[0]->Cast<CreateStatement>().info ||
                    parsed[0]->Cast<CreateStatement>().info->type != CatalogType::VIEW_ENTRY) {
                    throw BinderException("Failed to reparse qualified Yardstick view definition");
                }
                auto &saved = parsed[0]->Cast<CreateStatement>().info->Cast<CreateViewInfo>();
                bound.plan->Cast<LogicalCreate>().info->Cast<CreateViewInfo>().query = std::move(saved.query);
            }
            return bound;
        }
        if (native) throw CatalogException("%s already exists outside the configured Yardstick definitions table", name.SQL());
        if (!temporary_dependency.empty()) {
            throw BinderException("A persistent Yardstick definition cannot reference temporary %s", temporary_dependency);
        }
#if SQLCTX_GRAMMAR_EXTENSION
        if (candidate.declares_measures) lowered = candidate.clean_sql;
#else
        bool declares_measures = is_measure && yardstick_has_as_measure(lowered.c_str());
#endif
        if (is_measure || lowered != ddl_sql) {
            // Validate the identical catalog-qualified sources used on read.
            // A two-part reference can otherwise be reinterpreted under the
            // target view's own catalog while the validator binds the body.
            auto parsed = ParseDefinition(lowered, data.options);
            if (parsed.size() != 1 || parsed[0]->type != StatementType::CREATE_STATEMENT ||
                !parsed[0]->Cast<CreateStatement>().info ||
                parsed[0]->Cast<CreateStatement>().info->type != CatalogType::VIEW_ENTRY) {
                throw BinderException("Failed to parse lowered Yardstick view definition");
            }
            auto &actual = parsed[0]->Cast<CreateStatement>().info->Cast<CreateViewInfo>();
            view.query = std::move(actual.query);
        }
#if SQLCTX_GRAMMAR_EXTENSION
        if (candidate.declares_measures) ValidateStoredMeasureFormulas(view, candidate.key);
#else
        // Validate the actual expressions, not the NULL placeholders emitted
        // for decomposable measures. Ordinary aggregates require the implicit
        // GROUP BY that AS MEASURE supplies.
        if (declares_measures && view.query && view.query->node &&
            view.query->node->type == QueryNodeType::SELECT_NODE) {
            auto &select = view.query->node->Cast<SelectNode>();
            bool has_window = false;
            std::function<void(unique_ptr<ParsedExpression> &)> inspect_expression;
            inspect_expression = [&](unique_ptr<ParsedExpression> &expression) {
                has_window |= expression->GetExpressionClass() == ExpressionClass::WINDOW;
                ParsedExpressionIterator::EnumerateChildren(*expression, inspect_expression);
            };
            for (auto &expression : select.select_list) inspect_expression(expression);
            if (select.groups.group_expressions.empty() && !has_window) {
                select.aggregate_handling = AggregateHandling::FORCE_AGGREGATES;
            }
        }
#endif
        {
            ValidationCatalogGuard catalog_guard(definitions.validation_catalog, name.catalog);
            validator->BindCreateViewInfo(view);
        }
        // Keep one transaction and bootstrap protocol for both frontends.
        // Use the spelling resolved by DuckDB for a case-insensitive replacement.
        auto &target = existing ? existing->name : name;
        return BindSqlctxDefinitionWrite(context, parent, definitions.store,
            {target.catalog, target.schema, target.name, definition_sql, ""});
    }
    if (statement.type == StatementType::DROP_STATEMENT && statement.Cast<DropStatement>().info) {
        auto &drop = *statement.Cast<DropStatement>().info;
        if (drop.type == CatalogType::VIEW_ENTRY) {
            auto name = GetName(drop);
            // A native temporary view can shadow a stored permanent view.
            // Match DuckDB's target precedence before deleting a durable row.
            if (ViewSource(context, name)) {
                return BindYardstickUnstoredStatement(context, parent, sql, data.options, plan_only);
            }
            auto definition = definitions.Find(name);
            if (definition) {
                auto &target = definition->name;
                return BindSqlctxDefinitionWrite(context, parent, definitions.store,
                    {target.catalog, target.schema, target.name, definition->sql, ""}, true);
            }
            return BindYardstickUnstoredStatement(context, parent, sql, data.options, plan_only);
        }
    }
    auto lowered = LowerStatement(context, sql);
    auto bound = BindSQL(context, parent, lowered, data.options);
#if SQLCTX_GRAMMAR_EXTENSION
    if (lowered != sql) RetainSemanticMacro(bound, statement, sql);
#endif
    return bound;
}
} // namespace duckdb
