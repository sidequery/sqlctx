#include "sqlctx_catalog.hpp"
#include "sqlctx_definition_store.hpp"
#include "sqlctx_parser.hpp"
#include "sqlctx_measure_view.hpp"
#include "sqlctx_measure_catalog.hpp"
#include "sqlctx_compat.hpp"
#if SQLCTX_GRAMMAR_EXTENSION
#include "measures/definition_store.hpp"
#endif
#include "sqlctx.h"

#include "duckdb/catalog/catalog.hpp"
#include "duckdb/catalog/catalog_entry/scalar_macro_catalog_entry.hpp"
#include "duckdb/catalog/catalog_entry/schema_catalog_entry.hpp"
#include "duckdb/catalog/catalog_search_path.hpp"
#include "duckdb/common/file_system.hpp"
#include <mutex>
#include "duckdb/function/scalar_macro_function.hpp"
#include "duckdb/common/types/uuid.hpp"
#include "duckdb/execution/executor.hpp"
#include "duckdb/execution/physical_plan_generator.hpp"
#include "duckdb/main/client_data.hpp"
#include "duckdb/main/config.hpp"
#include "duckdb/main/query_profiler.hpp"
#include "duckdb/main/attached_database.hpp"
#include "duckdb/main/client_context_state.hpp"
#include "duckdb/main/database_manager.hpp"
#include "duckdb/parser/expression/columnref_expression.hpp"
#include "duckdb/parser/expression/constant_expression.hpp"
#include "duckdb/parser/expression/subquery_expression.hpp"
#include "duckdb/parser/parsed_expression_iterator.hpp"
#include "duckdb/parser/parsed_data/create_macro_info.hpp"
#include "duckdb/parser/parsed_data/create_table_info.hpp"
#include "duckdb/parser/parsed_data/create_view_info.hpp"
#include "duckdb/parser/parsed_data/drop_info.hpp"
#include "duckdb/parser/query_node/select_node.hpp"
#include "duckdb/parser/query_node/set_operation_node.hpp"
#include "duckdb/parser/query_node/recursive_cte_node.hpp"
#include "duckdb/parser/query_node/cte_node.hpp"
#include "duckdb/parser/tableref/basetableref.hpp"
#include "duckdb/parser/tableref/joinref.hpp"
#include "duckdb/parser/tableref/pivotref.hpp"
#include "duckdb/parser/tableref/subqueryref.hpp"
#include "duckdb/parser/tableref/table_function_ref.hpp"
#include "duckdb/parser/statement/create_statement.hpp"
#include "duckdb/parser/statement/drop_statement.hpp"
#include "duckdb/parser/statement/explain_statement.hpp"
#include "duckdb/parser/statement/select_statement.hpp"
#include "duckdb/planner/binder.hpp"
#include "duckdb/planner/operator/logical_extension_operator.hpp"
#include "duckdb/storage/storage_manager.hpp"
#include <algorithm>
#include <map>

namespace duckdb {

static constexpr const char *CATALOG_MACRO = "__sqlctx_catalog";
static constexpr const char *LEGACY_CATALOG_MACRO = "__sidemantic_catalog";
static constexpr const char *SESSION_STATE = "sqlctx_catalog_session";

// Only session preferences live outside DuckDB's catalog. Capture their values
// lazily: the first semantic statement may arrive after BEGIN already ran.
class SqlctxCatalogSession : public ClientContextState {
public:
    unordered_map<idx_t, string> active_models;
    unordered_map<idx_t, string> previous_active_models;
    unordered_set<idx_t> previously_unset;

    void SetActive(idx_t catalog_oid, string model) {
        if (!previous_active_models.count(catalog_oid) && !previously_unset.count(catalog_oid)) {
            auto current = active_models.find(catalog_oid);
            if (current == active_models.end()) {
                previously_unset.insert(catalog_oid);
            } else {
                previous_active_models.emplace(catalog_oid, current->second);
            }
        }
        active_models[catalog_oid] = std::move(model);
    }

    void TransactionCommit(MetaTransaction &, ClientContext &) override {
        previous_active_models.clear();
        previously_unset.clear();
    }

    void TransactionRollback(MetaTransaction &, ClientContext &) override {
        for (auto &entry : previous_active_models) {
            active_models[entry.first] = std::move(entry.second);
        }
        for (auto oid : previously_unset) {
            active_models.erase(oid);
        }
        previous_active_models.clear();
        previously_unset.clear();
    }
};

static Catalog &SemanticCatalog(ClientContext &context, const string &name = "") {
    if (name.empty()) return Catalog::GetCatalog(context, DatabaseManager::GetDefaultDatabase(context));
#if SQLCTX_NEW_IDENTIFIER_API
    return Catalog::GetCatalog(context, Identifier(name));
#else
    return Catalog::GetCatalog(context, name);
#endif
}

static shared_ptr<SqlctxCatalogSession> Session(ClientContext &context) {
    return context.registered_state->GetOrCreate<SqlctxCatalogSession>(SESSION_STATE);
}

string SqlctxErrorText(string error) {
    if (StringUtil::StartsWith(error, "Error: ")) error = error.substr(strlen("Error: "));
    return StringUtil::Replace(error, "Validation error: ", "");
}

struct SnapshotResultOwner {
    explicit SnapshotResultOwner(SqlctxSnapshotResult result) : result(result) {
    }
    ~SnapshotResultOwner() {
        sqlctx_free_snapshot_result(result);
    }
    SnapshotResultOwner(const SnapshotResultOwner &) = delete;
    SnapshotResultOwner &operator=(const SnapshotResultOwner &) = delete;
    SqlctxSnapshotResult result;

    SqlctxCatalogSnapshot Get() const {
        if (result.error) {
            throw InvalidInputException("sqlctx: %s", SqlctxErrorText(result.error));
        }
        if (!result.snapshot) {
            throw InternalException("sqlctx returned no catalog snapshot");
        }
        return {result.snapshot, result.active_model ? result.active_model : ""};
    }
};

static string ReadDefinitionFile(FileSystem &fs, const string &path) {
    auto file = fs.OpenFile(path, FileFlags::FILE_FLAGS_READ);
    auto size = file->GetFileSize();
    if (size < 0 || file->GetType() != FileType::FILE_TYPE_REGULAR) {
        throw InvalidInputException("sqlctx definitions require a regular file: %s", path);
    }
    string content(size, '\0');
    if (!content.empty()) file->Read(&content[0], content.size(), 0);
    if (content.find('\0') != string::npos) {
        throw InvalidInputException("sqlctx definitions contain a NUL byte: %s", path);
    }
    return content;
}

static void CollectDefinitionFiles(FileSystem &fs, const string &directory, vector<string> &paths, idx_t depth = 0) {
    // Bound recursive traversal, including directory symlink cycles.
    static constexpr idx_t MAX_DIRECTORY_DEPTH = 64;
    if (depth >= MAX_DIRECTORY_DEPTH) {
        throw InvalidInputException("sqlctx model directory exceeds maximum nesting depth: %s", directory);
    }
    if (!fs.ListFiles(directory, [&](const string &name, bool is_directory) {
        auto path = fs.JoinPath(directory, name);
        if (is_directory) {
            CollectDefinitionFiles(fs, path, paths, depth + 1);
        } else {
            auto lower = StringUtil::Lower(name);
            if (StringUtil::EndsWith(lower, ".yml") || StringUtil::EndsWith(lower, ".yaml") ||
                StringUtil::EndsWith(lower, ".sql")) paths.push_back(std::move(path));
        }
    })) {
        throw IOException("Could not list sqlctx model directory: %s", directory);
    }
}

static SqlctxSnapshotResult ImportDefinitionFiles(ClientContext &context, const string &snapshot,
                                                     const string &path) {
    // The context filesystem enforces enable_external_access, allowed paths
    // and disabled filesystems for every listing and open. Rust receives only
    // captured bytes and cannot bypass the host's file or environment boundary.
    auto &fs = FileSystem::GetFileSystem(context);
    bool directory = fs.DirectoryExists(path);
    vector<string> paths;
    if (directory) {
        CollectDefinitionFiles(fs, path, paths);
        std::sort(paths.begin(), paths.end());
    } else {
        paths.push_back(path);
    }
    vector<string> contents;
    for (auto &source : paths) contents.push_back(ReadDefinitionFile(fs, source));
    vector<SqlctxSource> sources;
    for (idx_t i = 0; i < paths.size(); ++i) {
        sources.push_back({paths[i].c_str(), contents[i].c_str()});
    }
    return sqlctx_snapshot_load_sources(snapshot.c_str(), sources.data(), sources.size(), directory);
}

static SqlctxCatalogSnapshot ReadLegacySnapshot(ClientContext &context, Catalog &catalog) {
    auto &database = catalog.GetAttached();
    if (!database.HasStorageManager() || catalog.InMemory()) {
        return {};
    }
    auto path = database.GetStorageManager().GetDBPath();
    if (path.empty() || path == ":memory:") {
        return {};
    }

    // Match the historical Rust sidecar path: replace the database filename's
    // final extension, leaving directory names (including dots) untouched.
    auto separator = path.find_last_of("/\\");
    auto filename_start = separator == string::npos ? 0 : separator + 1;
    auto extension = path.find_last_of('.');
    if (extension != string::npos && extension > filename_start) {
        path.resize(extension);
    }
    // The context filesystem supplies its opener and access checks itself.
    auto &fs = FileSystem::GetFileSystem(context);
    for (auto suffix : {".sqlctx.sql", ".sidemantic.sql"}) {
        auto sidecar = path + suffix;
        if (fs.FileExists(sidecar)) {
            auto content = ReadDefinitionFile(fs, sidecar);
            SnapshotResultOwner imported(sqlctx_snapshot_apply(nullptr, nullptr, "legacy_sql", content.c_str(), false));
            return imported.Get();
        }
    }
    return {};
}

static optional_ptr<CatalogEntry> FindCatalogMacro(ClientContext &context, Catalog &catalog, const string &macro_name) {
#if SQLCTX_NEW_IDENTIFIER_API
    const QualifiedName qualified_name(catalog.GetName(), Identifier::DefaultSchema(), Identifier(macro_name));
    EntryLookupInfo lookup(CatalogType::MACRO_ENTRY, qualified_name);
    return Catalog::GetEntry(context, lookup, OnEntryNotFound::RETURN_NULL);
#else
    EntryLookupInfo lookup(CatalogType::MACRO_ENTRY, macro_name);
    return Catalog::GetEntry(context, catalog.GetName(), DEFAULT_SCHEMA, lookup, OnEntryNotFound::RETURN_NULL);
#endif
}

SqlctxCatalogSnapshot ReadSqlctxCatalog(ClientContext &context, const string &catalog_name) {
    auto &catalog = SemanticCatalog(context, catalog_name);
    auto state = Session(context);
    auto entry = FindCatalogMacro(context, catalog, CATALOG_MACRO);
    if (!entry) {
        entry = FindCatalogMacro(context, catalog, LEGACY_CATALOG_MACRO);
    }
    SqlctxCatalogSnapshot snapshot;
    if (entry) {
        if (entry->type != CatalogType::MACRO_ENTRY) {
            throw InvalidInputException("Invalid sqlctx catalog entry type");
        }
        auto &macro_entry = entry->Cast<ScalarMacroCatalogEntry>();
        if (macro_entry.macros.size() != 1 || macro_entry.macros[0]->type != MacroType::SCALAR_MACRO) {
            throw InvalidInputException("Invalid sqlctx catalog snapshot macro");
        }
        auto &macro = macro_entry.macros[0]->Cast<ScalarMacroFunction>();
        if (!macro.expression || macro.expression->GetExpressionClass() != ExpressionClass::CONSTANT) {
            throw InvalidInputException("Invalid sqlctx catalog snapshot expression");
        }
        auto &constant = macro.expression->Cast<ConstantExpression>();
#if SQLCTX_LITERAL_API
        auto &literal = constant.GetLiteral();
        if (literal.kind != LiteralKind::STRING) {
            throw InvalidInputException("Invalid sqlctx catalog snapshot value");
        }
        snapshot.payload = literal.text;
#else
        auto &value = constant.value;
        if (value.IsNull() || value.type() != LogicalType::VARCHAR) {
            throw InvalidInputException("Invalid sqlctx catalog snapshot value");
        }
        snapshot.payload = value.GetValue<string>();
#endif
    } else {
        snapshot = ReadLegacySnapshot(context, catalog);
    }
    if (snapshot.payload.find('\0') != string::npos) {
        throw InvalidInputException("sqlctx catalog snapshot contains a NUL byte");
    }
    auto active = state->active_models.find(catalog.GetOid());
    if (active != state->active_models.end()) {
        snapshot.active_model = active->second;
    }
    snapshot.catalog = SqlctxName(catalog.GetName());
    if (!catalog_name.empty() || SqlctxDefinitionStoreBypassed()) return snapshot;

    // Selecting a shared store changes the source of permanent measure views.
    // MODEL definitions and the active model still belong to this catalog.
    if (!SqlctxDefinitionTable(context).empty()) {
        snapshot.definitions = make_shared_ptr<SqlctxDefinitionStore>(ReadSqlctxDefinitionStore(context));
        for (auto &view : snapshot.definitions->views) {
            try {
                auto declaration = ParseSqlctxStoredDefinition(view.definition_sql, view.key, "", "", &context);
                if (!declaration) continue;
                SnapshotResultOwner applied(sqlctx_snapshot_apply(snapshot.payload.c_str(), "", declaration->operation.c_str(),
                                                                   declaration->content.c_str(), false));
                snapshot.payload = applied.Get().payload;
                snapshot.measure_names[view.key] = view.name;
            } catch (const std::exception &exception) {
#if SQLCTX_GRAMMAR_EXTENSION
                // As for native view tags, an inline or inherited measure may
                // only be representable by Yardstick. Bind it on direct use
                // without disabling discovery of unrelated models.
                auto type = ErrorData(exception).Type();
                if (type == ExceptionType::PARSER || type == ExceptionType::BINDER || type == ExceptionType::CATALOG ||
                    type == ExceptionType::INVALID_INPUT || type == ExceptionType::NOT_IMPLEMENTED) continue;
#endif
                throw;
            }
        }
    }
    AppendSqlctxNativeMeasureViews(context, snapshot, snapshot.definitions != nullptr);
    return snapshot;
}

vector<string> SqlctxCatalogNames(ClientContext &context) {
    vector<string> names;
    for (auto &database : DatabaseManager::Get(context).GetDatabases(context)) {
        if (database->IsSystem()) continue;
        names.push_back(SqlctxName(database->GetName()));
    }
    std::sort(names.begin(), names.end());
    return names;
}

// Walk lexical CTE scopes rather than treating every base reference as a
// physical table. Compiled semantic SQL uses CTEs for aggregation and joins.
class SqlctxSourceQualifier {
public:
    SqlctxSourceQualifier(ClientContext &context, string catalog, string schema)
        : catalog(std::move(catalog)), default_schema(std::move(schema)), context(&context), bind_live(false) {}
    explicit SqlctxSourceQualifier(ClientContext &context) : context(&context), bind_live(true) {}

    void Query(QueryNode &node, case_insensitive_set_t ctes = {}) {
        for (auto &cte : node.cte_map.map) {
#if SQLCTX_NEW_IDENTIFIER_API
            Query(*cte.second->query_node, ctes);
#else
            Query(*cte.second->query->node, ctes);
#endif
            ctes.insert(SqlctxName(cte.first));
        }
        if (node.type == QueryNodeType::SET_OPERATION_NODE) {
            for (auto &child : node.Cast<SetOperationNode>().children) Query(*child, ctes);
        } else if (node.type == QueryNodeType::RECURSIVE_CTE_NODE) {
            auto &recursive = node.Cast<RecursiveCTENode>();
            ctes.insert(SqlctxName(recursive.ctename));
            Query(*recursive.left, ctes);
            Query(*recursive.right, ctes);
        } else if (node.type == QueryNodeType::CTE_NODE) {
            auto &cte = node.Cast<CTENode>();
            Query(*cte.query, ctes);
            ctes.insert(SqlctxName(cte.ctename));
            Query(*cte.child, ctes);
        } else if (node.type == QueryNodeType::SELECT_NODE) {
            auto &select = node.Cast<SelectNode>();
            for (auto &expression : select.select_list) Expression(*expression, ctes);
            for (auto &expression : select.groups.group_expressions) Expression(*expression, ctes);
            if (select.where_clause) Expression(*select.where_clause, ctes);
            if (select.having) Expression(*select.having, ctes);
            if (select.qualify) Expression(*select.qualify, ctes);
            if (select.from_table) Table(*select.from_table, ctes);
        }
        ParsedExpressionIterator::EnumerateQueryNodeModifiers(node, [&](unique_ptr<ParsedExpression> &expression) {
            Expression(*expression, ctes);
        });
    }

private:
    string catalog;
    string default_schema;
    optional_ptr<ClientContext> context;
    bool bind_live = false;
    unique_ptr<SqlctxDefinitionStore> definitions;

    optional_ptr<SqlctxStoredView> StoredSource(const string &schema, const string &name) {
        if (!context || SqlctxDefinitionTable(*context).empty()) return nullptr;
        if (!definitions) definitions = make_uniq<SqlctxDefinitionStore>(ReadSqlctxDefinitionStore(*context));
        return FindSqlctxStoredView(*context, *definitions, "", schema, name);
    }

    bool IsCrossCatalogQualifier(const string &qualifier) {
        if (qualifier.empty() || !context) return false;
        if (StringUtil::CIEquals(qualifier, catalog)) return false;
        auto &target_catalog = SemanticCatalog(*context, catalog);
        for (auto &schema_ref : Catalog::GetAllSchemas(*context)) {
            if (&schema_ref.get().catalog == &target_catalog &&
                StringUtil::CIEquals(SqlctxName(schema_ref.get().name), qualifier)) {
                return false;
            }
        }
        if (StringUtil::CIEquals(qualifier, "temp") || StringUtil::CIEquals(qualifier, "system")) {
            return true;
        }
        for (auto &database : DatabaseManager::Get(*context).GetDatabases(*context)) {
            if (StringUtil::CIEquals(SqlctxName(database->GetName()), qualifier)) return true;
        }
        return false;
    }

    void Expression(ParsedExpression &expression, const case_insensitive_set_t &ctes) {
        if (expression.GetExpressionClass() == ExpressionClass::SUBQUERY) {
#if SQLCTX_NEW_EXPRESSION_API
            Query(*expression.Cast<SubqueryExpression>().Subquery()->node, ctes);
#else
            Query(*expression.Cast<SubqueryExpression>().subquery->node, ctes);
#endif
        }
        ParsedExpressionIterator::EnumerateChildren(expression, [&](ParsedExpression &child) { Expression(child, ctes); });
    }

    void Table(TableRef &ref, const case_insensitive_set_t &ctes) {
        if (ref.type == TableReferenceType::BASE_TABLE) {
            auto &table = ref.Cast<BaseTableRef>();
#if SQLCTX_QUALIFIED_TABLE_API
            auto name = SqlctxName(table.Table());
            auto schema = SqlctxName(table.GetQualifiedName().Schema());
            if (!table.GetQualifiedName().Catalog().empty()) return;
            if (schema.empty() && ctes.count(name)) return;
            if (bind_live) {
                EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, table.GetQualifiedName());
                auto entry = Catalog::GetEntry(*context, lookup, OnEntryNotFound::RETURN_NULL);
                if (entry) table.SetQualifiedName(entry->ParentCatalog().GetName(), entry->ParentSchema().name, Identifier(name));
                else if (auto stored = StoredSource(schema, name)) {
                    table.SetQualifiedName(Identifier(stored->catalog), Identifier(stored->schema), Identifier(stored->name));
                }
            } else {
                if (IsCrossCatalogQualifier(schema)) return;
                table.SetQualifiedName(Identifier(catalog), Identifier(schema.empty() ? default_schema : schema), Identifier(name));
            }
#else
            if (!table.catalog_name.empty()) return;
            if (table.schema_name.empty() && ctes.count(table.table_name)) return;
            if (bind_live) {
                EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, table.table_name);
                auto entry = Catalog::GetEntry(*context, table.catalog_name, table.schema_name, lookup,
                                               OnEntryNotFound::RETURN_NULL);
                if (entry) {
                    table.catalog_name = entry->ParentCatalog().GetName();
                    table.schema_name = entry->ParentSchema().name;
                } else if (auto stored = StoredSource(table.schema_name, table.table_name)) {
                    table.catalog_name = stored->catalog;
                    table.schema_name = stored->schema;
                    table.table_name = stored->name;
                }
            } else {
                if (IsCrossCatalogQualifier(table.schema_name)) return;
                table.catalog_name = catalog;
                if (table.schema_name.empty()) table.schema_name = default_schema;
            }
#endif
        } else if (ref.type == TableReferenceType::SUBQUERY) {
            Query(*ref.Cast<SubqueryRef>().subquery->node, ctes);
        } else if (ref.type == TableReferenceType::JOIN) {
            auto &join = ref.Cast<JoinRef>();
            Table(*join.left, ctes);
            Table(*join.right, ctes);
            if (join.condition) Expression(*join.condition, ctes);
        } else if (ref.type == TableReferenceType::PIVOT) {
            auto &pivot = ref.Cast<PivotRef>();
            if (pivot.source) Table(*pivot.source, ctes);
            ParsedExpressionIterator::EnumerateTableRefChildren(ref, [&](unique_ptr<ParsedExpression> &expression) {
                if (expression) Expression(*expression, ctes);
            });
        } else if (ref.type == TableReferenceType::TABLE_FUNCTION) {
            auto &function = ref.Cast<TableFunctionRef>();
            if (function.subquery) Query(*function.subquery->node, ctes);
            if (function.function) Expression(*function.function, ctes);
        } else {
            ParsedExpressionIterator::EnumerateTableRefChildren(ref, [&](unique_ptr<ParsedExpression> &expression) {
                Expression(*expression, ctes);
            });
        }
    }
};

void BindSqlctxSourceNames(ClientContext &context, QueryNode &node) {
    SqlctxSourceQualifier(context).Query(node);
}

void QualifySqlctxSources(ClientContext &context, QueryNode &node, const string &catalog) {
    if (catalog.empty()) return;
    auto schema = SemanticCatalog(context, catalog).GetDefaultSchema();
#if SQLCTX_NEW_IDENTIFIER_API
    auto default_schema = schema ? SqlctxName(*schema) : string(DEFAULT_SCHEMA);
#else
    auto default_schema = schema.empty() ? string(DEFAULT_SCHEMA) : schema;
#endif
    SqlctxSourceQualifier(context, catalog, default_schema).Query(node);
}

void RegisterSqlctxCatalogRead(ClientContext &context, StatementProperties &properties, const string &catalog_name) {
    properties.RegisterDBRead(SemanticCatalog(context, catalog_name), context);
    // A prepared semantic query must also observe connection-local MODEL changes.
    properties.always_require_rebind = true;
}

void RegisterSqlctxCatalogWrite(ClientContext &context, StatementProperties &properties) {
    properties.RegisterDBModify(SemanticCatalog(context), context, DatabaseModificationType::CREATE_CATALOG_ENTRY);
    properties.always_require_rebind = true;
}

// Definitions by "kind qualified_name", with their full JSON.
std::map<string, string> CatalogDefinitions(const string &payload) {
    std::map<string, string> result;
    if (payload.empty()) return result;
    struct EntriesOwner {
        explicit EntriesOwner(SqlctxCatalogEntries entries) : entries(entries) {}
        ~EntriesOwner() { sqlctx_free_catalog_entries(entries); }
        EntriesOwner(const EntriesOwner &) = delete;
        EntriesOwner &operator=(const EntriesOwner &) = delete;
        SqlctxCatalogEntries entries;
    } owner(sqlctx_snapshot_catalog(payload.c_str(), "", "", nullptr));
    for (idx_t i = 0; !owner.entries.error && i < owner.entries.count; ++i) {
        auto &entry = owner.entries.entries[i];
        result[string(entry.kind) + " " + entry.qualified_name] = entry.definition ? entry.definition : "";
    }
    return result;
}

// Summarize a mutation, e.g. "Created model orders; Replaced metric orders.revenue".
// Fields of a created or dropped model are implied by the model itself.
string DescribeCatalogChange(const string &before_payload, const string &after_payload) {
    auto before = CatalogDefinitions(before_payload);
    auto after = CatalogDefinitions(after_payload);
    vector<string> created, replaced, dropped;
    case_insensitive_set_t created_models, dropped_models, changed_models, replaced_views;
    auto relation_name = [](const string &key) {
        if (StringUtil::StartsWith(key, "model ")) return key.substr(6);
        if (StringUtil::StartsWith(key, "view ")) return key.substr(5);
        return string();
    };
    auto model_of = [](const string &key) {
        if (StringUtil::StartsWith(key, "model ") || StringUtil::StartsWith(key, "view ")) return string();
        auto name = key.substr(key.find(' ') + 1);
        auto dot = name.find('.');
        return dot == string::npos ? string() : name.substr(0, dot);
    };
    for (auto &entry : after) {
        auto name = relation_name(entry.first);
        if (!name.empty() && !before.count(entry.first)) created_models.insert(name);
        if (StringUtil::StartsWith(entry.first, "view ") && before.count(entry.first) &&
            before.at(entry.first) != entry.second) replaced_views.insert(name);
    }
    for (auto &entry : before) {
        auto name = relation_name(entry.first);
        if (!name.empty() && !after.count(entry.first)) dropped_models.insert(name);
    }
    for (auto &entry : after) {
        auto previous = before.find(entry.first);
        if (previous != before.end() && previous->second == entry.second) continue;
        auto model = model_of(entry.first);
        if (created_models.count(model) || replaced_views.count(model)) continue;
        if (!model.empty()) changed_models.insert(model);
        (previous == before.end() ? created : replaced).push_back(entry.first);
    }
    for (auto &entry : before) {
        if (after.count(entry.first)) continue;
        auto model = model_of(entry.first);
        if (dropped_models.count(model) || replaced_views.count(model)) continue;
        if (!model.empty()) changed_models.insert(model);
        dropped.push_back(entry.first);
    }
    // A model's definition embeds its fields; report the fields instead.
    replaced.erase(std::remove_if(replaced.begin(), replaced.end(), [&](const string &key) {
        return StringUtil::StartsWith(key, "model ") && changed_models.count(key.substr(6));
    }), replaced.end());
    vector<string> parts;
    for (auto &group : {std::make_pair("Created", &created), std::make_pair("Replaced", &replaced),
                        std::make_pair("Dropped", &dropped)}) {
        for (auto &definition : *group.second) {
            if (StringUtil::StartsWith(definition, "view ")) definition = "semantic " + definition;
        }
        if (!group.second->empty()) parts.push_back(string(group.first) + " " + StringUtil::Join(*group.second, ", "));
    }
    return parts.empty() ? "No semantic definitions changed" : StringUtil::Join(parts, "; ");
}

bool SqlctxIsSemanticView(ClientContext &context, const string &name, const string &catalog) {
    auto snapshot = ReadSqlctxCatalog(context, catalog);
    if (snapshot.payload.empty()) return false;
    struct EntriesOwner {
        explicit EntriesOwner(SqlctxCatalogEntries entries) : entries(entries) {}
        ~EntriesOwner() { sqlctx_free_catalog_entries(entries); }
        EntriesOwner(const EntriesOwner &) = delete;
        EntriesOwner &operator=(const EntriesOwner &) = delete;
        SqlctxCatalogEntries entries;
    } owner(sqlctx_snapshot_catalog(snapshot.payload.c_str(), "view", "", nullptr));
    if (owner.entries.error) {
        throw InvalidInputException("sqlctx: %s", SqlctxErrorText(owner.entries.error));
    }
    for (idx_t i = 0; i < owner.entries.count; ++i) {
        if (StringUtil::CIEquals(owner.entries.entries[i].name, name)) {
            return true;
        }
    }
    return false;
}

bool SqlctxIsMeasureView(ClientContext &context, const string &name, const string &catalog) {
    auto snapshot = ReadSqlctxCatalog(context, catalog);
    if (snapshot.payload.empty()) return false;
    struct ModelsOwner {
        explicit ModelsOwner(SqlctxModelList models) : models(models) {}
        ~ModelsOwner() { sqlctx_free_model_list(models); }
        ModelsOwner(const ModelsOwner &) = delete;
        ModelsOwner &operator=(const ModelsOwner &) = delete;
        SqlctxModelList models;
    } owner(sqlctx_snapshot_list_models(snapshot.payload.c_str()));
    if (owner.models.error) {
        throw InvalidInputException("sqlctx: %s", SqlctxErrorText(owner.models.error));
    }
    for (idx_t i = 0; i < owner.models.count; ++i) {
        if (StringUtil::CIEquals(owner.models.models[i].name, name)) {
            return owner.models.models[i].is_measure_view;
        }
    }
    return false;
}

string ExecuteSqlctxMutation(ClientContext &context, const string &operation,
                                 const string &content, bool replace) {
    if (content.find('\0') != string::npos) {
        throw InvalidInputException("sqlctx definition contains a NUL byte");
    }
    auto &catalog = SemanticCatalog(context);
    // Compiler snapshots also contain query-local native/store view models.
    // Only the owning macro's durable definitions belong in a MODEL mutation.
    auto snapshot = ReadSqlctxCatalog(context, SqlctxName(catalog.GetName()));
    SnapshotResultOwner applied(operation == "file"
        ? ImportDefinitionFiles(context, snapshot.payload, content)
        : sqlctx_snapshot_apply(snapshot.payload.c_str(), snapshot.active_model.c_str(),
                                    operation.c_str(), content.c_str(), replace));
    auto candidate = applied.Get();
    if (operation == "measure_view") {
        SqlctxPhysicalRelation physical;
        if (SqlctxFindPhysicalRelation(context, candidate.active_model, physical) ||
            SqlctxPhysicalRelationExists(context, candidate.active_model)) {
            throw CatalogException("Cannot create measure view '%s': a physical table or view already exists",
                                   candidate.active_model);
        }
    }
    if (operation != "use") {
        CreateMacroInfo info(CatalogType::MACRO_ENTRY);
#if SQLCTX_NEW_IDENTIFIER_API
        info.SetQualifiedName(QualifiedName(catalog.GetName(), Identifier::DefaultSchema(), Identifier(CATALOG_MACRO)));
#else
        info.catalog = catalog.GetName();
        info.schema = DEFAULT_SCHEMA;
        info.name = CATALOG_MACRO;
#endif
        info.on_conflict = OnCreateConflict::REPLACE_ON_CONFLICT;
        // Not internal: internal catalog entries are omitted from checkpoints.
#if SQLCTX_LITERAL_API
        auto expression = ConstantExpression::String(candidate.payload);
#else
        auto expression = make_uniq<ConstantExpression>(Value(candidate.payload));
#endif
        info.macros.push_back(make_uniq<ScalarMacroFunction>(std::move(expression)));
        catalog.CreateFunction(context, info);
    }
    // Publish the session preference only after the catalog write succeeds.
    auto active_model = candidate.active_model;
    Session(context)->SetActive(catalog.GetOid(), std::move(candidate.active_model));
    if (operation == "use") return "Using model " + active_model;
    return DescribeCatalogChange(snapshot.payload, candidate.payload);
}

struct MutationBindData : public TableFunctionData {
    string operation;
    string content;
    bool replace;
};

struct MutationGlobalState : public GlobalTableFunctionState {
    bool done = false;
};

static unique_ptr<FunctionData> BindMutation(ClientContext &context, TableFunctionBindInput &input,
                                            vector<LogicalType> &return_types,
                                            vector<SqlctxIdentifier> &names) {
    if (input.inputs.size() < 3 || input.inputs[0].IsNull() || input.inputs[1].IsNull() || input.inputs[2].IsNull()) {
        throw InvalidInputException("sqlctx mutation arguments cannot be NULL");
    }
    auto data = make_uniq<MutationBindData>();
    data->operation = input.inputs[0].GetValue<string>();
    data->content = input.inputs[1].GetValue<string>();
    data->replace = input.inputs[2].GetValue<bool>();
    return_types.emplace_back(LogicalType::VARCHAR);
    names.emplace_back("result");
    if (input.binder) {
        auto &properties = input.binder->GetStatementProperties();
        RegisterSqlctxCatalogRead(context, properties);
        if (data->operation != "use") {
            RegisterSqlctxCatalogWrite(context, properties);
        }
    }
    return std::move(data);
}

static unique_ptr<GlobalTableFunctionState> InitMutation(ClientContext &, TableFunctionInitInput &) {
    return make_uniq<MutationGlobalState>();
}

static void RunMutation(ClientContext &context, TableFunctionInput &input, DataChunk &output) {
    auto &state = input.global_state->Cast<MutationGlobalState>();
    if (state.done) {
        return;
    }
    auto &data = input.bind_data->Cast<MutationBindData>();
    auto summary = ExecuteSqlctxMutation(context, data.operation, data.content, data.replace);
    state.done = true;
#if SQLCTX_VECTOR_APPEND
    output.data[0].Append(Value(summary));
    output.CheckCardinality(1);
#else
    output.SetCardinality(1);
    output.SetValue(0, 0, Value(summary));
#endif
}

ParserExtensionPlanResult PlanSqlctxMutation(ClientContext &context, const string &operation,
                                                const string &content, bool replace) {
    ParserExtensionPlanResult result;
    result.function = TableFunction("sqlctx_definition",
                                   {LogicalType::VARCHAR, LogicalType::VARCHAR, LogicalType::BOOLEAN},
                                   RunMutation, BindMutation, InitMutation);
    result.parameters = {Value(operation), Value(content), Value::BOOLEAN(replace)};
    result.return_type = StatementReturnType::QUERY_RESULT;
    if (operation != "use") {
        StatementProperties properties;
        RegisterSqlctxCatalogWrite(context, properties);
        result.modified_databases = std::move(properties.modified_databases);
    }
    return result;
}

namespace {

constexpr const char *DEFINITION_TABLE_SETTING = "yardstick_definition_table";
constexpr const char *DEFINITION_GUARD_PREFIX = "yardstick_guard_v1:";
constexpr const char *DEFINITION_GUARD_PREDICATE = "view_catalog = '' AND view_schema = '' AND view_name = ''";
thread_local idx_t definition_store_bypass = 0;
thread_local idx_t definition_worker_depth = 0;

struct DefinitionStoreBypass {
    DefinitionStoreBypass() { ++definition_store_bypass; }
    ~DefinitionStoreBypass() { --definition_store_bypass; }
};

struct DefinitionWorkerScope {
    DefinitionWorkerScope() { ++definition_worker_depth; }
    ~DefinitionWorkerScope() { --definition_worker_depth; }
};

string StoreIdentifier(const string &value) {
    return "\"" + StringUtil::Replace(value, "\"", "\"\"") + "\"";
}

string StoreLiteral(const string &value) {
    if (value.find('\0') != string::npos) {
        throw InvalidInputException("Yardstick definition value contains a NUL byte");
    }
    return "'" + StringUtil::Replace(value, "'", "''") + "'";
}

SqlctxStoredView StoreTableName(const string &table) {
    if (table.find('\0') != string::npos) {
        throw InvalidInputException("yardstick_definition_table contains a NUL byte");
    }
    Parser parser(SqlctxBuiltinParserOptions());
    parser.ParseQuery("SELECT " + table);
    if (parser.statements.size() != 1 || parser.statements[0]->type != StatementType::SELECT_STATEMENT) {
        throw InvalidInputException("yardstick_definition_table must be a catalog.schema.table name");
    }
    auto &select_stmt = parser.statements[0]->Cast<SelectStatement>();
    if (!select_stmt.node || select_stmt.node->type != QueryNodeType::SELECT_NODE ||
        !select_stmt.node->modifiers.empty() || !select_stmt.node->cte_map.map.empty()) {
        throw InvalidInputException("yardstick_definition_table must be a catalog.schema.table name");
    }
    auto &select = select_stmt.node->Cast<SelectNode>();
    if (select.select_list.size() != 1 || select.select_list[0]->GetExpressionClass() != ExpressionClass::COLUMN_REF ||
        select.select_list[0]->HasAlias() ||
        (select.from_table && select.from_table->type != TableReferenceType::EMPTY_FROM) ||
        select.where_clause || select.having ||
        select.qualify || select.sample || !select.groups.group_expressions.empty()) {
        throw InvalidInputException("yardstick_definition_table must be a catalog.schema.table name");
    }
    auto &column = select.select_list[0]->Cast<ColumnRefExpression>();
#if SQLCTX_NEW_EXPRESSION_API
    auto &parts = column.ColumnNames();
#else
    auto &parts = column.column_names;
#endif
    if (parts.size() != 3) {
        throw InvalidInputException("yardstick_definition_table must be catalog.schema.table");
    }
    auto catalog = SqlctxName(parts[0]);
    auto schema = SqlctxName(parts[1]);
    auto name = SqlctxName(parts[2]);
    if (catalog.empty() || schema.empty() || name.empty()) {
        throw InvalidInputException("yardstick_definition_table must be catalog.schema.table");
    }
    return {std::move(catalog), std::move(schema), std::move(name), "", ""};
}

optional_ptr<CatalogEntry> StoreNativeEntry(ClientContext &context, const SqlctxStoredView &name) {
    auto catalog = name.catalog;
    if (catalog.empty() && StringUtil::CIEquals(name.schema, DEFAULT_SCHEMA)) {
        catalog = SqlctxName(DatabaseManager::GetDefaultDatabase(context));
    }
#if SQLCTX_NEW_IDENTIFIER_API
    EntryLookupInfo lookup(CatalogType::TABLE_ENTRY,
                          QualifiedName(Identifier(catalog), Identifier(name.schema), Identifier(name.name)));
    return Catalog::GetEntry(context, lookup, OnEntryNotFound::RETURN_NULL);
#else
    EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, name.name);
    return Catalog::GetEntry(context, catalog, name.schema, lookup, OnEntryNotFound::RETURN_NULL);
#endif
}

// Execute a small internal scan/DML plan in the caller's transaction. Opening
// another connection would lose uncommitted changes and transaction snapshots.
class DefinitionRowsSink : public PhysicalOperator {
public:
    DefinitionRowsSink(PhysicalPlan &plan, PhysicalOperator &input, vector<vector<Value>> &rows)
        : PhysicalOperator(plan, PhysicalOperatorType::EXTENSION, {LogicalType::BOOLEAN}, 1), rows(rows) {
        children.push_back(input);
    }
    vector<vector<Value>> &rows;
    mutable std::mutex rows_lock;
    bool IsSink() const override { return true; }
    bool IsSource() const override { return true; }
    SinkResultType Sink(ExecutionContext &, DataChunk &chunk, OperatorSinkInput &) const override {
        std::lock_guard<std::mutex> guard(rows_lock);
        for (idx_t row = 0; row < chunk.size(); ++row) {
            vector<Value> values;
            for (idx_t column = 0; column < chunk.ColumnCount(); ++column) values.push_back(chunk.GetValue(column, row));
            rows.push_back(std::move(values));
        }
        return SinkResultType::NEED_MORE_INPUT;
    }
    SourceResultType GetDataInternal(ExecutionContext &, DataChunk &, OperatorSourceInput &) const override {
        return SourceResultType::FINISHED;
    }
};

struct DefinitionProfilerScope {
    explicit DefinitionProfilerScope(ClientContext &context)
        : data(ClientData::Get(context)), swapped(definition_worker_depth == 0) {
        // Never mutate ClientData::profiler (a non-atomic shared_ptr) from
        // pipeline worker threads while the client thread may read it concurrently.
        if (swapped) {
            previous = data.profiler;
            data.profiler = make_shared_ptr<QueryProfiler>(context);
        }
    }
    ~DefinitionProfilerScope() {
        if (swapped) data.profiler = std::move(previous);
    }
    ClientData &data;
    shared_ptr<QueryProfiler> previous;
    bool swapped = false;
};

vector<vector<Value>> ExecuteDefinitionSQL(ClientContext &context, const string &sql) {
    DefinitionStoreBypass bypass;
    DefinitionProfilerScope profiler(context);
    Parser parser(SqlctxBuiltinParserOptions());
    parser.ParseQuery(sql);
    if (parser.statements.size() != 1) throw InternalException("Expected one definition-store operation");
    auto binder = Binder::CreateBinder(context);
    auto bound = binder->Bind(*parser.statements[0]);
    PhysicalPlanGenerator generator(context);
    auto plan = generator.Plan(std::move(bound.plan));
    vector<vector<Value>> rows;
    auto &sink = plan->Make<DefinitionRowsSink>(plan->Root(), rows);
    Executor executor(context);
    try {
        executor.Initialize(sink);
        while (!executor.ExecutionIsFinished()) {
            executor.ExecuteTask();
            if (!executor.ExecutionIsFinished()) executor.WaitForTask();
        }
        if (executor.HasError()) executor.ThrowException();
    } catch (...) {
        executor.CancelTasks();
        throw;
    }
    // Workers may still be releasing their pipeline state after completion.
    executor.CancelTasks();
    return rows;
}

bool SameStoredName(const SqlctxStoredView &left, const SqlctxStoredView &right) {
    return StringUtil::CIEquals(left.catalog, right.catalog) && StringUtil::CIEquals(left.schema, right.schema) &&
           StringUtil::CIEquals(left.name, right.name);
}

string StoredKeyPredicate(const SqlctxStoredView &view) {
    // Use the exact spelling selected by DuckDB's identifier lookup. SQL
    // collation and Unicode lowercasing can match unrelated catalog keys.
    auto matches = [](const string &column, const string &value) {
        return "system.main.encode(" + column + ") = system.main.encode(" + StoreLiteral(value) + ")";
    };
    return matches("view_catalog", view.catalog) + " AND " + matches("view_schema", view.schema) +
           " AND " + matches("view_name", view.name);
}

void SetSqlctxDefinitionTable(ClientContext &, SetScope scope, Value &value) {
    if (scope == SetScope::GLOBAL) throw InvalidInputException("yardstick_definition_table is a session setting");
    if (value.IsNull() || value.GetValue<string>().empty()) return;
    auto name = StoreTableName(value.GetValue<string>());
    value = Value(StoreIdentifier(name.catalog) + "." + StoreIdentifier(name.schema) + "." + StoreIdentifier(name.name));
}

struct DefinitionWriteData : TableFunctionData {
    SqlctxDefinitionStore store;
    SqlctxStoredView view;
    bool drop = false;
};

struct DefinitionWriteInfo : TableFunctionInfo {
    SqlctxStoredView view;
    bool drop = false;
};

void RegisterDefinitionWrite(ClientContext &context, StatementProperties &properties, const SqlctxDefinitionStore &store,
                             bool drop = false) {
    auto &catalog = SemanticCatalog(context, store.catalog);
    if (!store.exists) {
        properties.RegisterDBModify(catalog, context, DatabaseModificationType::CREATE_CATALOG_ENTRY);
    }
    properties.RegisterDBModify(catalog, context, DatabaseModificationType::UPDATE_DATA);
    properties.RegisterDBModify(catalog, context, DatabaseModificationType::INSERT_DATA);
    if (drop) {
        properties.RegisterDBModify(catalog, context, DatabaseModificationType::DELETE_DATA);
    }
    properties.always_require_rebind = true;
}

void ExecuteDefinitionWrite(ClientContext &context, const SqlctxDefinitionStore &store,
                            const SqlctxStoredView &view, bool drop) {
    string guard = store.guard_token;
    if (!store.exists) {
        auto name = StoreTableName(store.table);
        auto create = StringUtil::CIEquals(name.catalog, "temp") ? "CREATE TEMP TABLE " : "CREATE TABLE ";
        ExecuteDefinitionSQL(context, create + store.table +
            " AS SELECT ''::VARCHAR AS view_catalog, ''::VARCHAR AS view_schema, ''::VARCHAR AS view_name, " +
            StoreLiteral(DEFINITION_GUARD_PREFIX + UUID::ToString(UUID::GenerateRandomUUID())) + "::VARCHAR AS definition_sql");
        auto rows = ExecuteDefinitionSQL(context, "SELECT definition_sql FROM " + store.table + " WHERE " + DEFINITION_GUARD_PREDICATE);
        if (rows.size() != 1 || rows[0].empty() || rows[0][0].IsNull()) {
            throw TransactionException("Conflict: concurrent Yardstick definition change; retry in a fresh transaction");
        }
        guard = rows[0][0].GetValue<string>();
    } else if (guard.empty() && store.views.empty() && SemanticCatalog(context, store.catalog).GetCatalogType() == "iceberg") {
        // Without staged creation, Iceberg can expose the physical table
        // before its first snapshot commits. Recover *in this transaction*,
        // even if the creator is still live. Iceberg checks the original
        // branch snapshot at commit, including an absent main branch. The
        // guard update below and the view must win or lose together. Other
        // catalogs may merge concurrent appends into an empty table.
        guard = DEFINITION_GUARD_PREFIX + UUID::ToString(UUID::GenerateRandomUUID());
        ExecuteDefinitionSQL(context, "INSERT INTO " + store.table +
            " (view_catalog, view_schema, view_name, definition_sql) SELECT '', '', '', " +
            StoreLiteral(guard) + " WHERE NOT EXISTS (SELECT 1 FROM " + store.table + ")");
    }
    if (guard.empty()) {
        throw InvalidInputException("Yardstick definitions table %s has no concurrency guard. With exclusive writer access, "
                                    "insert an empty-key row with a yardstick_guard_v1: UUID token", store.table);
    }
    auto token = DEFINITION_GUARD_PREFIX + UUID::ToString(UUID::GenerateRandomUUID());
    ExecuteDefinitionSQL(context, "UPDATE " + store.table + " SET definition_sql = " + StoreLiteral(token) +
        " WHERE " + DEFINITION_GUARD_PREDICATE + " AND definition_sql = " + StoreLiteral(guard));
    // Rebind after acquiring the guard: lake catalogs can replace their
    // transaction-local files and row identities during UPDATE.
    auto rows = ExecuteDefinitionSQL(context,
        "SELECT definition_sql FROM " + store.table + " WHERE " + DEFINITION_GUARD_PREDICATE);
    if (rows.size() != 1 || rows[0].empty() || rows[0][0].IsNull() || rows[0][0].GetValue<string>() != token) {
        throw TransactionException("Conflict: concurrent Yardstick definition change; retry in a fresh transaction");
    }
    if (drop) {
        ExecuteDefinitionSQL(context, "DELETE FROM " + store.table + " WHERE " + StoredKeyPredicate(view));
        return;
    }
    for (auto &entry : store.views) {
        if (!SameStoredName(entry, view)) continue;
        ExecuteDefinitionSQL(context, "UPDATE " + store.table + " SET definition_sql = " +
            StoreLiteral(view.definition_sql) + " WHERE " + StoredKeyPredicate(entry));
        return;
    }
    ExecuteDefinitionSQL(context, "INSERT INTO " + store.table +
        " (view_catalog, view_schema, view_name, definition_sql) VALUES (" + StoreLiteral(view.catalog) + ", " +
        StoreLiteral(view.schema) + ", " + StoreLiteral(view.name) + ", " + StoreLiteral(view.definition_sql) + ")");
}

unique_ptr<FunctionData> BindDefinitionWriteFunction(ClientContext &context, TableFunctionBindInput &input,
                                                     vector<LogicalType> &types, vector<SqlctxIdentifier> &names) {
    auto data = make_uniq<DefinitionWriteData>();
    auto &info = input.info->Cast<DefinitionWriteInfo>();
    // Re-read the store snapshot in the live transaction on every bind/rebind
    // rather than reusing a frozen guard_token/exists/views snapshot from PREPARE.
    data->store = ReadSqlctxDefinitionStore(context);
    if (data->store.table.empty()) {
        throw InvalidInputException("yardstick_definition_table is not configured");
    }
    data->view = info.view;
    data->drop = info.drop;
    types.push_back(LogicalType::BOOLEAN);
    names.emplace_back("Success");
    if (input.binder) RegisterDefinitionWrite(context, input.binder->GetStatementProperties(), data->store, data->drop);
    return std::move(data);
}

void RunDefinitionWriteFunction(ClientContext &context, TableFunctionInput &input, DataChunk &) {
    auto &state = input.global_state->Cast<MutationGlobalState>();
    if (state.done) return;
    state.done = true;
    DefinitionWorkerScope worker;
    auto &data = input.bind_data->Cast<DefinitionWriteData>();
    ExecuteDefinitionWrite(context, data.store, data.view, data.drop);
}

struct DefinitionWriteSourceState : GlobalSourceState { bool done = false; };

class DefinitionWriteSource : public PhysicalOperator {
public:
    DefinitionWriteSource(PhysicalPlan &plan, SqlctxDefinitionStore store, SqlctxStoredView view, bool drop)
        : PhysicalOperator(plan, PhysicalOperatorType::EXTENSION, {LogicalType::BOOLEAN}, 1),
          store(std::move(store)), view(std::move(view)), drop(drop) {}
    SqlctxDefinitionStore store;
    SqlctxStoredView view;
    bool drop;
    bool IsSource() const override { return true; }
    unique_ptr<GlobalSourceState> GetGlobalSourceState(ClientContext &) const override {
        return make_uniq<DefinitionWriteSourceState>();
    }
    SourceResultType GetDataInternal(ExecutionContext &context, DataChunk &, OperatorSourceInput &input) const override {
        auto &state = input.global_state.Cast<DefinitionWriteSourceState>();
        if (!state.done) {
            state.done = true;
            DefinitionWorkerScope worker;
            ExecuteDefinitionWrite(context.client, store, view, drop);
        }
        return SourceResultType::FINISHED;
    }
};

class LogicalDefinitionWrite : public LogicalExtensionOperator {
public:
    LogicalDefinitionWrite(SqlctxDefinitionStore store, SqlctxStoredView view, bool drop)
        : store(std::move(store)), view(std::move(view)), drop(drop) { ResolveTypes(); }
    SqlctxDefinitionStore store;
    SqlctxStoredView view;
    bool drop;
    string GetExtensionName() const override { return "sqlctx"; }
    bool SupportSerialization() const override { return false; }
    vector<ColumnBinding> GetColumnBindings() override {
#if SQLCTX_NEW_IDENTIFIER_API
        return {ColumnBinding(TableIndex(0), ProjectionIndex(0))};
#else
        return {ColumnBinding(0, 0)};
#endif
    }
    void ResolveTypes() override { types = {LogicalType::BOOLEAN}; }
    PhysicalOperator &CreatePlan(ClientContext &, PhysicalPlanGenerator &planner) override {
        return planner.Make<DefinitionWriteSource>(store, view, drop);
    }
};

} // namespace

string SqlctxDefinitionTable(const ClientContext &context) {
#if SQLCTX_GRAMMAR_EXTENSION
    if (!YardstickDefinitionStoreConfigured(context)) return "";
#endif
    Value value;
    if (!context.TryGetCurrentSetting(DEFINITION_TABLE_SETTING, value) || value.IsNull()) return "";
    return value.GetValue<string>();
}

string SqlctxViewModelKey(const string &catalog, const string &schema, const string &name) {
    string key = "__sqlctx_view";
    for (auto &part : {catalog, schema, name}) {
        auto lowered = StringUtil::Lower(part);
        key += "_" + to_string(lowered.size()) + "_" + lowered;
    }
    return key;
}

bool SqlctxDefinitionStoreBypassed() { return definition_store_bypass != 0; }

void RegisterSqlctxDefinitionStore(DBConfig &config) {
    config.AddExtensionOption(DEFINITION_TABLE_SETTING, "Fully qualified table holding semantic view definitions",
                              LogicalType::VARCHAR, Value(""), SetSqlctxDefinitionTable);
}

SqlctxDefinitionStore ReadSqlctxDefinitionStore(ClientContext &context) {
    SqlctxDefinitionStore store;
    store.table = SqlctxDefinitionTable(context);
    if (store.table.empty()) return store;
    auto name = StoreTableName(store.table);
    store.catalog = name.catalog;
    store.exists = StoreNativeEntry(context, name) != nullptr;
    if (!store.exists) return store;
    auto rows = ExecuteDefinitionSQL(context,
        "SELECT view_catalog, view_schema, view_name, definition_sql FROM " + store.table +
        " ORDER BY system.main.lower(view_catalog), system.main.lower(view_schema), system.main.lower(view_name)");
    for (auto &row : rows) {
        if (row.size() != 4) {
            throw InvalidInputException("Yardstick definitions table %s must have 4 columns", store.table);
        }
        for (auto &value : row) {
            if (value.IsNull() || value.type().id() != LogicalTypeId::VARCHAR) {
                throw InvalidInputException("Yardstick definitions require non-NULL VARCHAR columns");
            }
            if (value.GetValue<string>().find('\0') != string::npos) {
                throw InvalidInputException("Yardstick definitions contain a NUL byte");
            }
        }
        SqlctxStoredView view {row[0].GetValue<string>(), row[1].GetValue<string>(), row[2].GetValue<string>(),
                              row[3].GetValue<string>(), ""};
        if (view.catalog.empty() && view.schema.empty() && view.name.empty()) {
            if (!store.guard_token.empty() || !StringUtil::StartsWith(view.definition_sql, DEFINITION_GUARD_PREFIX)) {
                throw InvalidInputException("Invalid or duplicate Yardstick concurrency guard in %s", store.table);
            }
            store.guard_token = std::move(view.definition_sql);
        } else {
            view.key = SqlctxViewModelKey(view.catalog, view.schema, view.name);
            for (auto &existing : store.views) {
                if (SameStoredName(existing, view)) throw InvalidInputException("Duplicate Yardstick definition for %s", view.name);
            }
            store.views.push_back(std::move(view));
        }
    }
    return store;
}

optional_ptr<SqlctxStoredView> FindSqlctxStoredView(ClientContext &context, SqlctxDefinitionStore &store,
                                                  const string &input_catalog, const string &input_schema,
                                                  const string &name) {
    auto catalog = input_catalog;
    auto schema = input_schema;
    if (catalog.empty() && !schema.empty()) {
#if SQLCTX_NEW_IDENTIFIER_API
        Identifier catalog_id, schema_id(schema);
        Binder::BindSchemaOrCatalog(context, catalog_id, schema_id);
        catalog = SqlctxName(catalog_id);
        schema = SqlctxName(schema_id);
#else
        Binder::BindSchemaOrCatalog(context, catalog, schema);
#endif
    }
    auto &path = *ClientData::Get(context).catalog_search_path;
    vector<SqlctxStoredView> candidates;
    if (!catalog.empty() && !schema.empty()) candidates.push_back({catalog, schema, name, "", ""});
    else if (!catalog.empty()) candidates.push_back({catalog, SqlctxName(path.GetDefaultSchema(SqlctxIdentifier(catalog))), name, "", ""});
    else if (!schema.empty()) {
        for (auto &entry : path.GetCatalogsForSchema(SqlctxIdentifier(schema))) {
            candidates.push_back({SqlctxName(entry), schema, name, "", ""});
        }
        if (candidates.empty()) candidates.push_back({SqlctxName(DatabaseManager::GetDefaultDatabase(context)), schema, name, "", ""});
    } else {
        auto add = [&](const CatalogSearchEntry &entry) {
#if SQLCTX_NEW_IDENTIFIER_API
            candidates.push_back({SqlctxName(entry.GetCatalog()), SqlctxName(entry.GetSchema()), name, "", ""});
#else
            candidates.push_back({entry.catalog, entry.schema, name, "", ""});
#endif
        };
        add(path.GetDefault());
        for (auto &entry : path.GetSetPaths()) add(entry);
    }
    for (auto &candidate : candidates) {
        if (candidate.catalog.empty()) candidate.catalog = SqlctxName(DatabaseManager::GetDefaultDatabase(context));
        if (candidate.schema.empty()) candidate.schema = DEFAULT_SCHEMA;
        for (auto &view : store.views) if (SameStoredName(candidate, view)) return &view;
    }
    return nullptr;
}

BoundStatement BindSqlctxDefinitionWrite(ClientContext &context, Binder &binder, const SqlctxDefinitionStore &store,
                                         const SqlctxStoredView &view, bool drop) {
    RegisterDefinitionWrite(context, binder.GetStatementProperties(), store, drop);
    binder.GetStatementProperties().return_type = StatementReturnType::NOTHING;
    BoundStatement bound;
    bound.plan = make_uniq<LogicalDefinitionWrite>(store, view, drop);
    bound.names = {"Success"};
    bound.types = {LogicalType::BOOLEAN};
    return bound;
}

ParserExtensionPlanResult PlanSqlctxDefinitionWrite(ClientContext &context, const SqlctxDefinitionStore &store,
                                                     const SqlctxStoredView &view, bool drop) {
    ParserExtensionPlanResult result;
    auto info = make_shared_ptr<DefinitionWriteInfo>();
    info->view = view;
    info->drop = drop;
    result.function = TableFunction("sqlctx_definition_store_write", {}, RunDefinitionWriteFunction,
                                   BindDefinitionWriteFunction, InitMutation);
    result.function.function_info = std::move(info);
    result.return_type = StatementReturnType::NOTHING;
    StatementProperties properties;
    RegisterDefinitionWrite(context, properties, store, drop);
    result.modified_databases = std::move(properties.modified_databases);
    return result;
}

namespace {

SqlctxStoredView StoredTarget(const CreateViewInfo &view) {
#if SQLCTX_NEW_IDENTIFIER_API
    auto &name = view.GetQualifiedName();
    return {SqlctxName(name.Catalog()), SqlctxName(name.Schema()), SqlctxName(name.Name()), "", ""};
#else
    return {view.catalog, view.schema, view.view_name, "", ""};
#endif
}

SqlctxStoredView StoredTarget(const DropInfo &drop) {
#if SQLCTX_NEW_IDENTIFIER_API
    auto &name = drop.GetQualifiedName();
    return {SqlctxName(name.Catalog()), SqlctxName(name.Schema()), SqlctxName(name.Name()), "", ""};
#else
    return {drop.catalog, drop.schema, drop.name, "", ""};
#endif
}

void RunStoredNoop(ClientContext &, TableFunctionInput &, DataChunk &) {}

ParserExtensionPlanResult StoredNoop() {
    ParserExtensionPlanResult result;
    result.function = TableFunction("sqlctx_stored_view_noop", {}, RunStoredNoop,
        [](ClientContext &, TableFunctionBindInput &input, vector<LogicalType> &types, vector<SqlctxIdentifier> &names)
            -> unique_ptr<FunctionData> {
            // Prepared CREATE/DROP VIEW IF [NOT] EXISTS must rebind on EXECUTE
            // so a no-op from PREPARE time is never stuck across catalog changes.
            if (input.binder) {
                input.binder->GetStatementProperties().always_require_rebind = true;
            }
            types.push_back(LogicalType::BOOLEAN);
            names.emplace_back("Success");
            return nullptr;
        });
    result.return_type = StatementReturnType::NOTHING;
    return result;
}

} // namespace

unique_ptr<SQLStatement> RewriteSqlctxStoredDDL(ClientContext &context, SQLStatement &statement) {
    if (SqlctxDefinitionStoreBypassed() || SqlctxDefinitionTable(context).empty()) return nullptr;
    if (statement.type == StatementType::EXPLAIN_STATEMENT) {
        auto &explanation = statement.Cast<ExplainStatement>();
        auto child = RewriteSqlctxStoredDDL(context, *explanation.stmt);
        if (!child) return nullptr;
        auto rewritten = statement.Copy();
        rewritten->Cast<ExplainStatement>().stmt = std::move(child);
        return rewritten;
    }
    SqlctxStoredView target;
    string sql;
    if (statement.type == StatementType::CREATE_STATEMENT) {
        auto &create = statement.Cast<CreateStatement>();
        if (create.info->type != CatalogType::VIEW_ENTRY || create.info->temporary) return nullptr;
        auto info = create.info->Copy();
        auto &view = info->Cast<CreateViewInfo>();
        Binder::CreateBinder(context)->SearchSchema(view);
        target = StoredTarget(view);
        sql = view.ToString();
    } else if (statement.type == StatementType::DROP_STATEMENT) {
        auto &drop = *statement.Cast<DropStatement>().info;
        if (drop.type != CatalogType::VIEW_ENTRY) return nullptr;
        target = StoredTarget(drop);
        sql = statement.ToString();
    } else return nullptr;
    // Respect native objects, particularly temporary views shadowing a stored
    // permanent view. Explicit catalog qualification still selects its row.
    if (StoreNativeEntry(context, target)) return nullptr;
    auto store = ReadSqlctxDefinitionStore(context);
    if (!FindSqlctxStoredView(context, store, target.catalog, target.schema, target.name)) return nullptr;
    auto data = make_uniq<SqlctxParseData>();
    data->operation = "stored_ddl";
    data->content = std::move(sql);
    return SqlctxStatement(std::move(data));
}

ParserExtensionPlanResult PlanSqlctxStoredDDL(ClientContext &context, const string &sql) {
    Parser parser(SqlctxBuiltinParserOptions());
    parser.ParseQuery(sql);
    if (parser.statements.size() != 1) throw BinderException("Expected one stored view declaration");
    auto &statement = *parser.statements[0];
    auto store = ReadSqlctxDefinitionStore(context);
    if (statement.type == StatementType::DROP_STATEMENT) {
        auto &drop = *statement.Cast<DropStatement>().info;
        auto target = StoredTarget(drop);
        auto existing = FindSqlctxStoredView(context, store, target.catalog, target.schema, target.name);
        if (!existing) {
            if (drop.if_not_found == OnEntryNotFound::RETURN_NULL) return StoredNoop();
            throw CatalogException("View '%s' does not exist", target.name);
        }
        return PlanSqlctxDefinitionWrite(context, store, *existing, true);
    }
    if (statement.type != StatementType::CREATE_STATEMENT ||
        statement.Cast<CreateStatement>().info->type != CatalogType::VIEW_ENTRY) {
        throw BinderException("Expected CREATE VIEW or DROP VIEW for a stored definition");
    }
    auto &view = statement.Cast<CreateStatement>().info->Cast<CreateViewInfo>();
    auto binder = Binder::CreateBinder(context);
    binder->SearchSchema(view);
    auto target = StoredTarget(view);
    auto existing = FindSqlctxStoredView(context, store, target.catalog, target.schema, target.name);
    if (existing && view.on_conflict == OnCreateConflict::IGNORE_ON_CONFLICT) return StoredNoop();
    if (existing && view.on_conflict != OnCreateConflict::REPLACE_ON_CONFLICT) {
        throw CatalogException("View '%s' already exists", target.name);
    }
    // Persist the resolved source before DuckDB's native view validator strips
    // same-catalog qualifiers for its separate native view search-path rules.
    BindSqlctxSourceNames(context, *view.query->node);
    target.definition_sql = view.ToString();
    target.key = SqlctxViewModelKey(target.catalog, target.schema, target.name);
    auto validation = view.Copy();
    binder->BindCreateViewInfo(validation->Cast<CreateViewInfo>());
    return PlanSqlctxDefinitionWrite(context, store, target);
}

} // namespace duckdb
