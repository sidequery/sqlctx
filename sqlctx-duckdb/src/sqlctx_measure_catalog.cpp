#include "sqlctx_measure_catalog.hpp"
#include "sqlctx_definition_store.hpp"
#include "sqlctx_compiler.hpp"
#include "sqlctx_compat.hpp"
#include "sqlctx.h"

#include "duckdb/catalog/catalog.hpp"
#include "duckdb/catalog/catalog_entry/schema_catalog_entry.hpp"
#include "duckdb/catalog/catalog_entry/view_catalog_entry.hpp"
#include "duckdb/catalog/catalog_transaction.hpp"
#include "duckdb/function/table_function.hpp"
#include "duckdb/main/attached_database.hpp"
#include "duckdb/main/client_data.hpp"
#include "duckdb/main/client_context_state.hpp"
#include "duckdb/main/database_manager.hpp"
#include "duckdb/parser/parsed_data/create_view_info.hpp"
#include "duckdb/parser/parsed_data/drop_info.hpp"
#include "duckdb/parser/expression/columnref_expression.hpp"
#include "duckdb/parser/expression/subquery_expression.hpp"
#include "duckdb/parser/parsed_expression_iterator.hpp"
#include "duckdb/parser/query_node/select_node.hpp"
#include "duckdb/parser/statement/select_statement.hpp"
#include "duckdb/parser/tableref/basetableref.hpp"
#include "duckdb/planner/binder.hpp"
#include "duckdb/transaction/meta_transaction.hpp"

namespace duckdb {

namespace {

static constexpr const char *MEASURE_VIEW_TAG = "sqlctx_measure_view";
static constexpr const char *MEASURE_CATALOG_TAG = "sqlctx_measure_catalog";

struct NativeDefinition {
    SqlctxStoredView view;
    string origin_catalog;

    bool operator==(const NativeDefinition &other) const {
        return view.catalog == other.view.catalog && view.schema == other.view.schema &&
               view.name == other.view.name && view.definition_sql == other.view.definition_sql &&
               origin_catalog == other.origin_catalog;
    }
};

// Keep one immutable result per connection. Compare the actual transaction-visible
// declarations rather than a global catalog version: another reader can have a
// different snapshot and local DDL may still roll back. No bindings are cached.
struct NativeMeasureCache : public ClientContextState {
    mutex lock;
    string base;
    vector<NativeDefinition> declarations;
    string payload;
};

string QuotedName(const string &name) {
    return "\"" + StringUtil::Replace(name, "\"", "\"\"") + "\"";
}

string DisplayName(ClientContext &context, const string &catalog, const string &schema, const string &name,
                   const string &key) {
    SqlctxMeasureTarget visible;
    string visible_key;
    if (ResolveSqlctxMeasureView(context, "", "", name, visible, visible_key) && visible_key == key) return name;
    if (ResolveSqlctxMeasureView(context, "", schema, name, visible, visible_key) && visible_key == key) {
        return QuotedName(schema) + "." + QuotedName(name);
    }
    return QuotedName(catalog) + "." + QuotedName(schema) + "." + QuotedName(name);
}

optional_ptr<CatalogEntry> FindRelation(ClientContext &context, const string &catalog,
                                         const string &schema, const string &name) {
#if SQLCTX_NEW_IDENTIFIER_API
    EntryLookupInfo lookup(CatalogType::TABLE_ENTRY,
                          QualifiedName(Identifier(catalog), Identifier(schema), Identifier(name)));
    return Catalog::GetEntry(context, lookup, OnEntryNotFound::RETURN_NULL);
#else
    EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, name);
    return Catalog::GetEntry(context, catalog, schema, lookup, OnEntryNotFound::RETURN_NULL);
#endif
}

string ApplyMeasureDefinition(const string &snapshot, const string &content) {
    auto result = sqlctx_snapshot_apply(snapshot.c_str(), "", "measure_view", content.c_str(), true);
    string error = result.error ? result.error : "";
    string updated = result.snapshot ? result.snapshot : "";
    sqlctx_free_snapshot_result(result);
    if (!error.empty()) throw InvalidInputException("sqlctx: %s", SqlctxErrorText(error));
    return updated;
}

unique_ptr<SelectStatement> NativeMeasureQuery(ClientContext &context, const SqlctxMeasureDefinition &definition,
                                               const string &key) {
    // Validate the semantic model independently of its ordinary native VIEW.
    // The native entry preserves the declaration's public rows and columns;
    // semantic queries are compiled at the caller's requested grain.
    auto snapshot = ApplyMeasureDefinition("", definition.content);
    Parser parser(SqlctxBuiltinParserOptions());
    parser.ParseQuery(definition.visible_sql);
    if (parser.statements.size() != 1 || parser.statements[0]->type != StatementType::SELECT_STATEMENT) {
        throw InternalException("sqlctx measure view has no native SELECT");
    }
    if (!definition.virtual_measures.empty()) {
        auto probe = parser.statements[0]->Copy();
        auto columns = Binder::CreateBinder(context)->Bind(*probe);
        case_insensitive_set_t virtual_measures;
        for (auto &name : definition.virtual_measures) virtual_measures.insert(name);
        SqlctxCompilerOwner compiler(snapshot);
        vector<string> slots, projections;
        for (idx_t index = 0; index < columns.names.size(); ++index) {
            auto name = SqlctxName(columns.names[index]);
            auto slot = "__sqlctx_column_" + to_string(index);
            slots.push_back(slot);
            string projection = slot;
            if (virtual_measures.count(name)) {
                auto sql = "SELECT " + QuotedName(key) + "." + QuotedName(name) + " FROM " + QuotedName(key);
                auto result = compiler.Rewrite(sql);
                string compiled = result.sql ? result.sql : "";
                string error = result.error ? result.error : "";
                sqlctx_free_result(result);
                if (!error.empty()) throw BinderException("sqlctx: %s", SqlctxErrorText(error));
                auto message = "SQLCtx measure '" + name + "' requires LOAD sqlctx before querying this view";
                // Bind the real metric expression to retain its type and source
                // dependencies, but never evaluate it as a row-level value.
                projection = "CASE WHEN true THEN error('" + StringUtil::Replace(message, "'", "''") +
                             "') ELSE (" + compiled + ") END";
            }
            projections.push_back(projection + " AS " + QuotedName(name));
        }
        // The compiler's visible row source keeps its required NULL placeholders.
        // The persisted native view instead carries correctly typed guards, so
        // catalog metadata is accurate and an unloaded reader cannot silently
        // mistake an unevaluated virtual measure for missing data.
        parser.statements.clear();
        parser.ParseQuery("SELECT " + StringUtil::Join(projections, ", ") + " FROM (" + definition.visible_sql +
                          ") AS __sqlctx_native(" + StringUtil::Join(slots, ", ") + ")");
    }
    return unique_ptr_cast<SQLStatement, SelectStatement>(std::move(parser.statements[0]));
}

struct MeasureCreateInfo : public TableFunctionInfo {
    unique_ptr<CreateViewInfo> view;
    bool batch_temporary = false;
    idx_t batch_remaining_queries = 1;
};

struct MeasureCreateData : public TableFunctionData {
    unique_ptr<CreateViewInfo> view;
    bool batch_temporary = false;
    idx_t batch_remaining_queries = 1;
};

class BatchMeasureViews : public ClientContextState {
public:
    struct Entry {
        string catalog, schema, name, declaration;
        unique_ptr<CreateViewInfo> previous;
    };
    vector<Entry> entries;
    idx_t remaining_queries = 0;

    void Cleanup(ClientContext &context) {
        if (entries.empty()) return;
        if (context.transaction.HasActiveTransaction() &&
            ValidChecker::IsInvalidated(context.transaction.ActiveTransaction())) return;
        bool own_transaction = !context.transaction.HasActiveTransaction();
        if (own_transaction) context.transaction.BeginTransaction();
        try {
            for (auto i = entries.rbegin(); i != entries.rend(); ++i) {
                auto current = FindRelation(context, i->catalog, i->schema, i->name);
                // A failed batch may already have rolled back its creation.
                if (!current || !SqlctxIsNativeMeasureView(*current) ||
                    current->tags.at(MEASURE_VIEW_TAG) != i->declaration) continue;
                auto &catalog = current->ParentCatalog();
                if (i->previous) {
                    auto restored = i->previous->Copy();
                    restored->on_conflict = OnCreateConflict::REPLACE_ON_CONFLICT;
                    catalog.CreateView(context, restored->Cast<CreateViewInfo>());
                } else {
                    DropInfo drop;
                    drop.type = CatalogType::VIEW_ENTRY;
#if SQLCTX_NEW_IDENTIFIER_API
                    drop.SetQualifiedName(Identifier(i->catalog), Identifier(i->schema), Identifier(i->name));
#else
                    drop.catalog = i->catalog;
                    drop.schema = i->schema;
                    drop.name = i->name;
#endif
                    catalog.DropEntry(context, drop);
                }
            }
            if (own_transaction) context.transaction.Commit();
            entries.clear();
            remaining_queries = 0;
        } catch (...) {
            if (own_transaction && context.transaction.HasActiveTransaction()) context.transaction.Rollback(nullptr);
            throw;
        }
    }

    void QueryEnd(ClientContext &context, optional_ptr<ErrorData> error) override {
        if (!deferred && !error && remaining_queries > 1) {
            --remaining_queries;
            return;
        }
        Cleanup(context);
        deferred = !entries.empty();
    }
    void QueryBegin(ClientContext &context) override {
        // Only a failed, invalidated explicit transaction can defer cleanup.
        if (deferred) {
            Cleanup(context);
            deferred = !entries.empty();
        }
    }
    bool deferred = false;
};

static constexpr const char *BATCH_MEASURE_STATE = "sqlctx_batch_measure_views";

struct MeasureCreateState : public GlobalTableFunctionState {
    bool done = false;
};

unique_ptr<FunctionData> BindMeasureCreate(ClientContext &context, TableFunctionBindInput &input,
                                          vector<LogicalType> &types, vector<SqlctxIdentifier> &names) {
    auto &info = input.info->Cast<MeasureCreateInfo>();
    auto data = make_uniq<MeasureCreateData>();
    if (info.view) data->view = unique_ptr_cast<CreateInfo, CreateViewInfo>(info.view->Copy());
    data->batch_temporary = info.batch_temporary;
    data->batch_remaining_queries = info.batch_remaining_queries;
    types.push_back(LogicalType::BOOLEAN);
    names.emplace_back("Success");
    if (input.binder) {
        auto &properties = input.binder->GetStatementProperties();
        properties.always_require_rebind = true;
        if (data->view) {
            auto target_binder = Binder::CreateBinder(context);
            auto &schema = target_binder->BindSchema(*data->view);
            properties.RegisterDBModify(schema.catalog, context, DatabaseModificationType::CREATE_CATALOG_ENTRY);
        }
    }
    return std::move(data);
}

unique_ptr<GlobalTableFunctionState> InitMeasureCreate(ClientContext &, TableFunctionInitInput &) {
    return make_uniq<MeasureCreateState>();
}

void RunMeasureCreate(ClientContext &context, TableFunctionInput &input, DataChunk &) {
    auto &state = input.global_state->Cast<MeasureCreateState>();
    if (state.done) return;
    auto &data = input.bind_data->Cast<MeasureCreateData>();
    if (data.view) {
        // Native catalog creation owns conflicts and transactional replacement.
        // The declaration metadata lives on the same entry, so DROP, rollback
        // and replacement by an ordinary VIEW cannot leave stale definitions.
        auto copy = data.view->Copy();
        auto &view = copy->Cast<CreateViewInfo>();
        auto binder = Binder::CreateBinder(context);
        auto &schema = binder->BindSchema(view);
        unique_ptr<CreateViewInfo> previous;
        if (data.batch_temporary) {
            auto prior = FindRelation(context, SqlctxName(schema.catalog.GetName()), SqlctxName(schema.name),
#if SQLCTX_NEW_IDENTIFIER_API
                                      SqlctxName(view.GetViewName()));
#else
                                      view.view_name);
#endif
            if (prior && prior->type == CatalogType::VIEW_ENTRY) {
                previous = unique_ptr_cast<CreateInfo, CreateViewInfo>(prior->Cast<ViewCatalogEntry>().GetInfo());
            }
        }
        CatalogTransaction transaction(schema.catalog, context);
        schema.catalog.CreateView(transaction, schema, view);
        if (data.batch_temporary) {
            auto state = context.registered_state->GetOrCreate<BatchMeasureViews>(BATCH_MEASURE_STATE);
            state->remaining_queries = MaxValue(state->remaining_queries, data.batch_remaining_queries);
            state->entries.push_back({SqlctxName(schema.catalog.GetName()), SqlctxName(schema.name),
#if SQLCTX_NEW_IDENTIFIER_API
                                      SqlctxName(view.GetViewName()),
#else
                                      view.view_name,
#endif
                                      view.tags.at(MEASURE_VIEW_TAG), std::move(previous)});
        }
    }
    state.done = true;
}

ParserExtensionPlanResult NativeMeasurePlan(ClientContext &context, unique_ptr<CreateViewInfo> view,
                                             bool batch_temporary = false, idx_t batch_remaining_queries = 1) {
    ParserExtensionPlanResult result;
    auto info = make_shared_ptr<MeasureCreateInfo>();
    info->batch_temporary = batch_temporary;
    info->batch_remaining_queries = batch_remaining_queries;
    if (view) {
        auto binder = Binder::CreateBinder(context);
        auto &schema = binder->BindSchema(*view);
        StatementProperties properties;
        properties.RegisterDBModify(schema.catalog, context, DatabaseModificationType::CREATE_CATALOG_ENTRY);
        result.modified_databases = std::move(properties.modified_databases);
    }
    info->view = std::move(view);
    result.function = TableFunction("sqlctx_create_measure_view", {}, RunMeasureCreate,
                                   BindMeasureCreate, InitMeasureCreate);
    result.function.function_info = std::move(info);
    result.return_type = StatementReturnType::NOTHING;
    return result;
}

void SetTarget(CreateViewInfo &info, const SqlctxMeasureTarget &target) {
#if SQLCTX_NEW_IDENTIFIER_API
    info.SetQualifiedName(QualifiedName(Identifier(target.catalog), Identifier(target.schema), Identifier(target.name)));
#else
    info.catalog = target.catalog;
    info.schema = target.schema;
    info.view_name = target.name;
#endif
    info.temporary = target.temporary;
    info.on_conflict = target.replace ? OnCreateConflict::REPLACE_ON_CONFLICT
                                     : target.if_not_exists ? OnCreateConflict::IGNORE_ON_CONFLICT
                                                            : OnCreateConflict::ERROR_ON_CONFLICT;
}

SqlctxMeasureTarget TargetFromInfo(const CreateViewInfo &info) {
    SqlctxMeasureTarget target;
#if SQLCTX_NEW_IDENTIFIER_API
    target.catalog = SqlctxName(info.GetQualifiedName().Catalog());
    target.schema = SqlctxName(info.GetQualifiedName().Schema());
    target.name = SqlctxName(info.GetViewName());
#else
    target.catalog = info.catalog;
    target.schema = info.schema;
    target.name = info.view_name;
#endif
    target.temporary = info.temporary;
    target.replace = info.on_conflict == OnCreateConflict::REPLACE_ON_CONFLICT;
    target.if_not_exists = info.on_conflict == OnCreateConflict::IGNORE_ON_CONFLICT;
    return target;
}

} // namespace

bool SqlctxIsNativeMeasureView(const CatalogEntry &entry) {
    return entry.type == CatalogType::VIEW_ENTRY && entry.tags.contains(MEASURE_VIEW_TAG);
}

bool ResolveSqlctxMeasureView(ClientContext &context, const string &catalog, const string &schema,
                              const string &name, SqlctxMeasureTarget &target, string &key) {
    // An explicit main qualifier selects persistent measure metadata even
    // when a session-local view shadows the unqualified name.
    auto lookup_catalog = catalog.empty() && StringUtil::CIEquals(schema, DEFAULT_SCHEMA)
        ? SqlctxName(DatabaseManager::GetDefaultDatabase(context)) : catalog;
    auto entry = FindRelation(context, lookup_catalog, schema, name);
    // Preserve SQLCtx's explicit semantic.<name> spelling without masking a
    // real object in a user-created semantic schema.
    if (!entry && StringUtil::CIEquals(schema, "semantic")) entry = FindRelation(context, catalog, "", name);
    if (!entry || !SqlctxIsNativeMeasureView(*entry)) return false;
    target.catalog = SqlctxName(entry->ParentCatalog().GetName());
    target.schema = SqlctxName(entry->ParentSchema().name);
    target.name = SqlctxName(entry->name);
    target.temporary = entry->temporary;
    key = SqlctxViewModelKey(target.catalog, target.schema, target.name);
    return true;
}

void RefreshSqlctxNativeMeasureView(ClientContext &context, const SqlctxMeasureTarget &target) {
    auto entry = FindRelation(context, target.catalog, target.schema, target.name);
    if (entry && SqlctxIsNativeMeasureView(*entry)) {
        // Semantic routing replaces the native table reference before DuckDB
        // binds it. Preserve the normal native-view metadata refresh, including
        // source type changes that only become visible when a view is bound.
        entry->Cast<ViewCatalogEntry>().BindView(context, BindViewAction::FORCE_REBIND);
    }
}

void AppendSqlctxNativeMeasureViews(ClientContext &context, SqlctxCatalogSnapshot &snapshot, bool temporary_only) {
    vector<NativeDefinition> views;
    auto collect = [&](Catalog &catalog) {
        // These declarations are stored on DuckDB's native view entries.
        // External catalogs own their metadata lifecycle and may be in the
        // middle of ATTACH while binding internal setup queries.
        if (catalog.GetCatalogType() != "duckdb") return;
        catalog.ScanSchemas(context, [&](SchemaCatalogEntry &schema) {
            schema.Scan(context, CatalogType::VIEW_ENTRY, [&](CatalogEntry &entry) {
                if (!SqlctxIsNativeMeasureView(entry)) return;
                auto origin = entry.tags.find(MEASURE_CATALOG_TAG);
                views.push_back({{SqlctxName(catalog.GetName()), SqlctxName(schema.name), SqlctxName(entry.name),
                                  entry.tags.at(MEASURE_VIEW_TAG), ""},
                                 origin == entry.tags.end() ? SqlctxName(catalog.GetName()) : origin->second});
            });
        });
    };
    // DatabaseManager's attached databases do not include the session's temp
    // catalog. It must be read separately to preserve connection-local views.
    if (!temporary_only) {
        for (auto &database : DatabaseManager::Get(context).GetDatabases(context)) {
            if (!database->IsSystem() && !database->IsTemporary()) collect(database->GetCatalog());
        }
    }
    collect(ClientData::Get(context).temporary_objects->GetCatalog());
    if (views.empty()) return;
    // CatalogSet scans hold their locks while invoking the callback. Name
    // resolution and metadata parsing must happen after every scan unwinds.
    // Always recompute display names: search_path or ordinary shadowing tables
    // can change without any change to the measure declarations.
    for (auto &stored : views) {
        auto &view = stored.view;
        view.key = SqlctxViewModelKey(view.catalog, view.schema, view.name);
        snapshot.measure_names[view.key] = DisplayName(context, view.catalog, view.schema, view.name, view.key);
    }
    auto cache = context.registered_state->GetOrCreate<NativeMeasureCache>("sqlctx_native_measure_cache");
    {
        lock_guard<mutex> guard(cache->lock);
        if (cache->base == snapshot.payload && cache->declarations == views) {
            snapshot.payload = cache->payload;
            return;
        }
    }
    string base = snapshot.payload;
    for (auto &stored : views) {
        auto &view = stored.view;
        auto parsed = ParseSqlctxStoredDefinition(view.definition_sql, view.key, stored.origin_catalog, view.catalog);
        if (!parsed) throw InvalidInputException("Invalid SQLCtx measure metadata on view '%s'", view.name);
        snapshot.payload = ApplyMeasureDefinition(snapshot.payload, parsed->content);
    }
    lock_guard<mutex> guard(cache->lock);
    cache->base = std::move(base);
    cache->declarations = std::move(views);
    cache->payload = snapshot.payload;
}

void RelocateSqlctxSources(QueryNode &query, const string &old_catalog, const string &new_catalog) {
    if (old_catalog.empty() || StringUtil::CIEquals(old_catalog, new_catalog)) return;
    std::function<void(ParsedExpression &)> expression;
    expression = [&](ParsedExpression &value) {
        if (value.GetExpressionClass() == ExpressionClass::COLUMN_REF) {
            auto &column = value.Cast<ColumnRefExpression>();
#if SQLCTX_NEW_EXPRESSION_API
            auto &parts = column.ColumnNamesMutable();
#else
            auto &parts = column.column_names;
#endif
            if (parts.size() >= 4 && StringUtil::CIEquals(SqlctxName(parts[0]), old_catalog)) {
                if (new_catalog.empty()) parts.erase(parts.begin());
                else parts[0] = SqlctxIdentifier(new_catalog);
            }
        } else if (value.GetExpressionClass() == ExpressionClass::SUBQUERY) {
#if SQLCTX_NEW_EXPRESSION_API
            RelocateSqlctxSources(*value.Cast<SubqueryExpression>().Subquery()->node, old_catalog, new_catalog);
#else
            RelocateSqlctxSources(*value.Cast<SubqueryExpression>().subquery->node, old_catalog, new_catalog);
#endif
        }
        ParsedExpressionIterator::EnumerateChildren(value, [&](ParsedExpression &child) { expression(child); });
    };
    ParsedExpressionIterator::EnumerateQueryNodeChildren(query,
        [&](unique_ptr<ParsedExpression> &value) { expression(*value); },
        [&](TableRef &ref) {
            if (ref.type != TableReferenceType::BASE_TABLE) return;
            auto &table = ref.Cast<BaseTableRef>();
#if SQLCTX_QUALIFIED_TABLE_API
            auto &name = table.GetQualifiedName();
            if (StringUtil::CIEquals(SqlctxName(name.Catalog()), old_catalog)) {
                table.SetQualifiedName(Identifier(new_catalog), name.Schema(), name.Name());
            }
#else
            if (StringUtil::CIEquals(table.catalog_name, old_catalog)) table.catalog_name = new_catalog;
#endif
        });
}

case_insensitive_map_t<string> SqlctxMeasureModelNames(ClientContext &context, const SqlctxCatalogSnapshot &snapshot) {
    auto names = snapshot.measure_names;
    if (snapshot.definitions) {
        for (auto &view : snapshot.definitions->views) {
            auto visible = FindSqlctxStoredView(context, *snapshot.definitions, "", "", view.name);
            if (visible && visible->key == view.key && !FindRelation(context, "", "", view.name)) {
                names[view.key] = view.name;
            } else {
                names[view.key] = QuotedName(view.catalog) + "." + QuotedName(view.schema) + "." + QuotedName(view.name);
            }
        }
    }
    return names;
}

string ResolveSqlctxCatalogModel(ClientContext &context, const SqlctxCatalogSnapshot &snapshot, const string &name) {
    if (name.empty()) return name;
    Parser parser(SqlctxBuiltinParserOptions());
    parser.ParseQuery("SELECT * FROM " + name);
    if (parser.statements.size() != 1) throw ParserException("Expected one semantic model name");
    auto &select = parser.statements[0]->Cast<SelectStatement>().node->Cast<SelectNode>();
    if (!select.from_table || select.from_table->type != TableReferenceType::BASE_TABLE) {
        throw ParserException("Expected a semantic model name");
    }
    auto &table = select.from_table->Cast<BaseTableRef>();
#if SQLCTX_NEW_IDENTIFIER_API
    auto catalog = SqlctxName(table.GetQualifiedName().Catalog());
    auto schema = SqlctxName(table.GetQualifiedName().Schema());
    auto model = SqlctxName(table.Table());
#else
    auto catalog = table.catalog_name;
    auto schema = table.schema_name;
    auto model = table.table_name;
#endif
    SqlctxMeasureTarget target;
    string key;
    if (ResolveSqlctxMeasureView(context, catalog, schema, model, target, key) && snapshot.measure_names.count(key)) {
        return key;
    }
    if (snapshot.definitions) {
        auto entry = FindSqlctxStoredView(context, *snapshot.definitions, catalog, schema, model);
        if (entry) return entry->key;
    }
    if (catalog.empty() && (schema.empty() || StringUtil::CIEquals(schema, "semantic"))) return model;
    return name;
}

ParserExtensionPlanResult PlanSqlctxMeasureView(ClientContext &context, const string &sql, bool batch_temporary,
                                                idx_t batch_remaining_queries) {
    auto target = SqlctxMeasureViewTarget(sql);
    auto info = make_uniq<CreateViewInfo>();
    SetTarget(*info, target);
    auto binder = Binder::CreateBinder(context);
    auto &schema = binder->BindSchema(*info);
    target = TargetFromInfo(*info);
    if (schema.catalog.IsSystemCatalog()) throw BinderException("Cannot create view in system catalog");
    auto key = SqlctxViewModelKey(target.catalog, target.schema, target.name);

    if (!target.temporary && !SqlctxDefinitionTable(context).empty() && !SqlctxDefinitionStoreBypassed()) {
        auto physical = FindRelation(context, target.catalog, target.schema, target.name);
        if (physical) {
            if (target.if_not_exists && physical->type == CatalogType::VIEW_ENTRY) {
                return NativeMeasurePlan(context, nullptr);
            }
            throw CatalogException("Cannot create stored measure view '%s': a native table or view already exists",
                                   target.name);
        }
        auto store = ReadSqlctxDefinitionStore(context);
        auto existing = FindSqlctxStoredView(context, store, target.catalog, target.schema, target.name);
        if (existing && target.if_not_exists) return NativeMeasurePlan(context, nullptr);
        if (existing && !target.replace) throw CatalogException("View '%s' already exists", target.name);
        auto definition = LowerSqlctxMeasureView(context, sql, key);
        info->query = NativeMeasureQuery(context, definition, key);
        binder->BindCreateViewInfo(*info);
        SqlctxStoredView view {target.catalog, target.schema, target.name, definition.definition_sql, key};
        return PlanSqlctxDefinitionWrite(context, store, view);
    }

    auto existing = FindRelation(context, target.catalog, target.schema, target.name);
    if (existing) {
        if (existing->type != CatalogType::VIEW_ENTRY) {
            throw CatalogException("Cannot create measure view '%s': a physical table already exists", target.name);
        }
        if (target.if_not_exists) return NativeMeasurePlan(context, nullptr);
        if (!target.replace) throw CatalogException("View '%s' already exists", target.name);
    }
    // Keep ordinary MODEL definitions separate from native measure views.
    if (!target.temporary && StringUtil::CIEquals(target.schema, DEFAULT_SCHEMA)) {
        auto snapshot = ReadSqlctxCatalog(context, target.catalog);
        auto models = sqlctx_snapshot_list_models(snapshot.payload.c_str());
        string conflict;
        for (idx_t i = 0; !models.error && i < models.count; ++i) {
            if (StringUtil::CIEquals(models.models[i].name, target.name) && !models.models[i].is_measure_view) {
                conflict = target.name;
            }
        }
        string error = models.error ? models.error : "";
        sqlctx_free_model_list(models);
        if (!error.empty()) throw InvalidInputException("sqlctx: %s", SqlctxErrorText(error));
        if (!conflict.empty()) throw CatalogException("'%s' is not a SQLCtx measure view; cannot replace the model", conflict);
    }
    auto definition = LowerSqlctxMeasureView(context, sql, key);
    info->query = NativeMeasureQuery(context, definition, key);
    // Resolve local sources through the view's catalog search path on reopen.
    // DuckDB 2 does this during CREATE binding; stable hosts also need it when
    // a database is later attached under a different name without SQLCtx.
    RelocateSqlctxSources(*info->query->node, target.catalog, "");
    binder->BindCreateViewInfo(*info);
    info->tags.insert(MEASURE_VIEW_TAG, definition.definition_sql);
    info->tags.insert(MEASURE_CATALOG_TAG, target.catalog);
    info->sql = sql;
    return NativeMeasurePlan(context, std::move(info), batch_temporary, batch_remaining_queries);
}

} // namespace duckdb
