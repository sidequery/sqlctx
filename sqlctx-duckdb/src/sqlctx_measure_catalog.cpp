#include "sqlctx_measure_catalog.hpp"
#include "sqlctx_definition_store.hpp"
#include "sqlctx_compiler.hpp"
#include "sqlctx_compat.hpp"
#include "sqlctx.h"
#if SQLCTX_GRAMMAR_EXTENSION
#include "measures/frontend_peg.hpp"
#include "duckdb/parser/expression/constant_expression.hpp"
#include "duckdb/parser/expression/function_expression.hpp"
#endif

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
#include "duckdb/parser/expression/cast_expression.hpp"
#include "duckdb/parser/expression/columnref_expression.hpp"
#include "duckdb/parser/expression/subquery_expression.hpp"
#include "duckdb/parser/parsed_expression_iterator.hpp"
#include "duckdb/parser/query_node/cte_node.hpp"
#include "duckdb/parser/query_node/recursive_cte_node.hpp"
#include "duckdb/parser/query_node/select_node.hpp"
#include "duckdb/parser/query_node/set_operation_node.hpp"
#include "duckdb/parser/statement/select_statement.hpp"
#include "duckdb/parser/tableref/basetableref.hpp"
#include "duckdb/parser/tableref/joinref.hpp"
#include "duckdb/parser/tableref/pivotref.hpp"
#include "duckdb/parser/tableref/subqueryref.hpp"
#include "duckdb/parser/tableref/table_function_ref.hpp"
#include "duckdb/planner/binder.hpp"
#include "duckdb/planner/operator/logical_create.hpp"
#include "duckdb/transaction/meta_transaction.hpp"

#include <algorithm>
#include <memory>

namespace duckdb {

namespace {

static constexpr const char *MEASURE_VIEW_TAG = "sqlctx_measure_view";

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
    struct SnapshotOwner {
        explicit SnapshotOwner(SqlctxSnapshotResult result) : result(result) {}
        ~SnapshotOwner() { sqlctx_free_snapshot_result(result); }
        SnapshotOwner(const SnapshotOwner &) = delete;
        SnapshotOwner &operator=(const SnapshotOwner &) = delete;
        SqlctxSnapshotResult result;
    } owner(sqlctx_snapshot_apply(snapshot.c_str(), "", "measure_view", content.c_str(), true));
    if (owner.result.error) throw InvalidInputException("sqlctx: %s", SqlctxErrorText(owner.result.error));
    return owner.result.snapshot ? string(owner.result.snapshot) : "";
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
                struct RewriteOwner {
                    explicit RewriteOwner(SqlctxRewriteResult result) : result(result) {}
                    ~RewriteOwner() { sqlctx_free_result(result); }
                    RewriteOwner(const RewriteOwner &) = delete;
                    RewriteOwner &operator=(const RewriteOwner &) = delete;
                    SqlctxRewriteResult result;
                } owner(compiler.Rewrite(sql));
                if (owner.result.error) throw BinderException("sqlctx: %s", SqlctxErrorText(owner.result.error));
                string compiled = owner.result.sql ? owner.result.sql : "";
                auto message = "SQLCtx measure '" + name + "' requires LOAD sqlctx before querying this view";
                // Bind the real metric expression to retain its type and source
                // dependencies, but never evaluate it as a row-level value.
                projection = "CASE WHEN true THEN system.main.error('" + StringUtil::Replace(message, "'", "''") +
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

// Native replay binds the original row source, including its qualified
// functions and typed NULL measure slots. The unloaded-reader error() guard
// is volatile and must only appear in the persisted version of this SELECT.
class MeasureCatalogProjection final : public SelectNode {
public:
    explicit MeasureCatalogProjection(shared_ptr<QueryNode> guarded) : guarded(std::move(guarded)) {}

    unique_ptr<QueryNode> Copy() const override {
        auto result = make_uniq<MeasureCatalogProjection>(guarded);
        result->TakeSelect(SelectNode::Copy());
        // The catalog AST is shared by all connections. Retype only the
        // private copy that this binder will consume.
        auto types = std::atomic_load(&slot_types);
        if (types) result->RetypeSlots(*types);
        return std::move(result);
    }

    void PublishTypes(const vector<LogicalType> &types) {
        auto previous = std::atomic_load(&slot_types);
        if (previous && *previous == types) return;
        std::atomic_store(&slot_types, std::make_shared<const vector<LogicalType>>(types));
    }

    void RetypeSlots(const vector<LogicalType> &types) {
        for (idx_t i = 0; i < select_list.size() && i < types.size(); ++i) {
            auto &item = select_list[i];
            if (!item || item->GetExpressionClass() != ExpressionClass::CAST) continue;
            auto alias = item->GetAlias();
            auto &cast = item->Cast<CastExpression>();
#if SQLCTX_NEW_EXPRESSION_API
            auto inner = std::move(cast.ChildMutable());
#else
            auto inner = std::move(cast.child);
#endif
            if (types[i].id() != LogicalTypeId::SQLNULL) {
                item = make_uniq<CastExpression>(types[i], std::move(inner));
            } else {
                item = std::move(inner);
            }
            item->SetAlias(std::move(alias));
        }
    }

    void TakeSelect(unique_ptr<QueryNode> node) {
        auto &select = node->Cast<SelectNode>();
        from_table = std::move(select.from_table);
        select_list = std::move(select.select_list);
        where_clause = std::move(select.where_clause);
        groups = std::move(select.groups);
        having = std::move(select.having);
        qualify = std::move(select.qualify);
        sample = std::move(select.sample);
        aggregate_handling = select.aggregate_handling;
        modifiers = std::move(select.modifiers);
        cte_map = std::move(select.cte_map);
    }

    void Serialize(Serializer &serializer) const override {
        guarded->Serialize(serializer);
    }

    string ToString() const override {
        return guarded->ToString();
    }

    bool Equals(const QueryNode *other) const override {
        auto projection = dynamic_cast<const MeasureCatalogProjection *>(other);
        return guarded->Equals(projection ? projection->guarded.get() : other);
    }

    shared_ptr<QueryNode> guarded;

private:
    std::shared_ptr<const vector<LogicalType>> slot_types;
};

unique_ptr<SelectNode> TypedMeasureRows(const CreateViewInfo &view, unique_ptr<SelectStatement> query,
                                        const vector<idx_t> &placeholders) {
    auto rows = make_uniq<SubqueryRef>(std::move(query), SqlctxIdentifier("__sqlctx_native"));
    auto source = make_uniq<SelectNode>();
    for (idx_t i = 0; i < view.names.size(); ++i) {
        SqlctxIdentifier slot("__sqlctx_column_" + to_string(i));
        rows->column_name_alias.push_back(slot);
        unique_ptr<ParsedExpression> field = make_uniq<ColumnRefExpression>(slot);
        if (view.types[i].id() != LogicalTypeId::SQLNULL &&
            std::binary_search(placeholders.begin(), placeholders.end(), i)) {
            field = make_uniq<CastExpression>(view.types[i], std::move(field));
        }
        field->SetAlias(view.names[i]);
        source->select_list.push_back(std::move(field));
    }
    source->from_table = std::move(rows);
    return source;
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
        // Claim pending entries before mutating catalogs so an exception cannot
        // leave entries non-empty and brick every subsequent QueryBegin.
        auto pending = std::move(entries);
        entries.clear();
        remaining_queries = 0;
        deferred = false;
        bool own_transaction = !context.transaction.HasActiveTransaction();
        if (own_transaction) context.transaction.BeginTransaction();
        try {
            for (auto i = pending.rbegin(); i != pending.rend(); ++i) {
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

#if SQLCTX_GRAMMAR_EXTENSION
void PersistSqlctxMeasureProjection(BoundStatement &bound, const string &name, const string &declaration) {
    if (!bound.plan || bound.plan->type != LogicalOperatorType::LOGICAL_CREATE_VIEW) return;
    auto &create = bound.plan->Cast<LogicalCreate>();
    auto &view = create.info->Cast<CreateViewInfo>();
    if (view.temporary || !view.query || !create.schema || create.schema->catalog.GetCatalogType() != "duckdb") return;
    // DuckDB serializes the SELECT but not the MeasureQuery snapshot. Keep
    // the qualified source declaration alongside the view version. A plain
    // forwarding projection uses its SELECT directly, including predicates.
    auto catalog = SqlctxName(create.schema->catalog.GetName());
    view.tags.insert(SQLCTX_NATIVE_MEASURE, declaration);
    if (!view.tags.contains(SQLCTX_MEASURE_CATALOG_TAG)) view.tags.insert(SQLCTX_MEASURE_CATALOG_TAG, catalog);
    if (declaration.empty()) {
        // A catalog-less main.v can resolve a TEMP shadow. Retain the
        // qualified SELECT in memory and remap its catalog only on reopen.
        auto sql = StringUtil::Replace(view.query->node->ToString(), "'", "''");
        Parser parser(SqlctxBuiltinParserOptions());
        parser.ParseQuery("SELECT * FROM system.main.__sqlctx_saved_measure('" + sql + "', '" +
                          StringUtil::Replace(catalog, "'", "''") + "', true)");
        auto projection = make_uniq<MeasureCatalogProjection>(
            std::move(parser.statements[0]->Cast<SelectStatement>().node));
        projection->TakeSelect(std::move(view.query->node));
        view.query->node = std::move(projection);
        return;
    }
    if (view.tags.contains(MEASURE_VIEW_TAG)) return;
    // Inherited and inline declarations may have no model equivalent. Type
    // their virtual columns with the native binder and guard unloaded reads.
    vector<idx_t> placeholders;
    for (idx_t i = 0; i < view.names.size(); ++i) {
        auto &field = i < view.aliases.size() ? view.aliases[i] : view.names[i];
        if (view.types[i].id() == LogicalTypeId::SQLNULL &&
            yardstick_is_measure_column(name.c_str(), field.GetIdentifierName().c_str())) placeholders.push_back(i);
    }
    if (placeholders.empty()) return;
    try {
        auto types = ValidateStoredMeasureFormulas(view, name, true);
        if (types.size() == view.types.size()) {
            for (auto i : placeholders) view.types[i] = types[i];
        }
    } catch (const std::exception &exception) {
        // Keep the native declaration valid when its formulas require a
        // particular evaluation context. The guard still prevents NULL reads.
        auto type = ErrorData(exception).Type();
        if (type != ExceptionType::PARSER && type != ExceptionType::BINDER && type != ExceptionType::CATALOG &&
            type != ExceptionType::INVALID_INPUT && type != ExceptionType::NOT_IMPLEMENTED) throw;
    }
    auto source = TypedMeasureRows(view, std::move(view.query), placeholders);
    auto guarded = source->Copy();
    for (auto i : placeholders) {
        auto &field = i < view.aliases.size() ? view.aliases[i] : view.names[i];
        vector<unique_ptr<ParsedExpression>> args;
        args.push_back(ConstantExpression::String("SQLCtx measure '" + SqlctxName(field) +
                                                   "' requires LOAD sqlctx before querying this view"));
        unique_ptr<ParsedExpression> guard = make_uniq<FunctionExpression>(
            QualifiedName(Identifier("system"), Identifier("main"), Identifier("error")), std::move(args));
        if (view.types[i].id() != LogicalTypeId::SQLNULL) {
            guard = make_uniq<CastExpression>(view.types[i], std::move(guard));
        }
        guard->SetAlias(view.names[i]);
        guarded->Cast<SelectNode>().select_list[i] = std::move(guard);
    }
    auto projection = make_uniq<MeasureCatalogProjection>(std::move(guarded));
    projection->TakeSelect(std::move(source));
    view.query = make_uniq<SelectStatement>();
    view.query->node = std::move(projection);
}
#endif

void PersistSqlctxMeasureMetadata(ClientContext &context, BoundStatement &bound, const string &declaration) {
    if (declaration.empty() || !bound.plan || bound.plan->type != LogicalOperatorType::LOGICAL_CREATE_VIEW) return;
    auto &create = bound.plan->Cast<LogicalCreate>();
    auto &view = create.info->Cast<CreateViewInfo>();
    if (!view.query || view.names.empty() || !create.schema || create.schema->catalog.GetCatalogType() != "duckdb") return;

    // The in-memory measure snapshot survives plan copies but not catalog
    // serialization. Only publish a SQLCtx definition when its native view
    // can represent the same projection as the already-bound declaration.
    auto target = TargetFromInfo(view);
    auto key = SqlctxViewModelKey(target.catalog, target.schema, target.name);
    try {
        auto definition = LowerSqlctxMeasureView(context, declaration, key);
        if (definition.content.empty()) return;
        auto candidate = view.Copy();
        auto &stored = candidate->Cast<CreateViewInfo>();
        stored.query = NativeMeasureQuery(context, definition, key);
        RelocateSqlctxSources(*stored.query->node, target.catalog, "");
        Binder::CreateBinder(context)->BindCreateViewInfo(stored);
        if (stored.names.size() != view.names.size()) return;
        case_insensitive_set_t virtual_measures;
        for (auto &name : definition.virtual_measures) virtual_measures.insert(name);
        vector<idx_t> placeholders;
        for (idx_t i = 0; i < view.names.size(); ++i) {
            auto name = SqlctxName(i < view.aliases.size() ? view.aliases[i] : view.names[i]);
            if (!StringUtil::CIEquals(name, SqlctxName(stored.names[i]))) return;
            if (virtual_measures.count(name)) {
                if (view.types[i].id() != LogicalTypeId::SQLNULL) return;
                placeholders.push_back(i);
            } else if (view.types[i] != stored.types[i]) {
                // In particular, an ungrouped DISTINCT may be virtual in
                // Yardstick but materialized at a different grain in SQLCtx.
                return;
            }
        }
        stored.tags.insert(MEASURE_VIEW_TAG, definition.definition_sql);
        stored.tags.insert(SQLCTX_MEASURE_CATALOG_TAG, target.catalog);
        stored.sql = declaration;
        if (placeholders.empty()) {
            stored.query = std::move(view.query);
        } else {
            auto projection = make_uniq<MeasureCatalogProjection>(std::move(stored.query->node));
            auto rows = unique_ptr_cast<SQLStatement, SelectStatement>(view.query->Copy());
            projection->TakeSelect(TypedMeasureRows(stored, std::move(rows), placeholders));
            stored.query->node = std::move(projection);
        }
        create.info = std::move(candidate);
    } catch (const std::exception &exception) {
        // Some native formulas and inherited projections have no SQLCtx
        // model equivalent. Preserve their successful native binding.
        auto type = ErrorData(exception).Type();
        if (type != ExceptionType::PARSER && type != ExceptionType::BINDER && type != ExceptionType::CATALOG &&
            type != ExceptionType::INVALID_INPUT && type != ExceptionType::NOT_IMPLEMENTED) throw;
    }
}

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
        auto &view = entry->Cast<ViewCatalogEntry>();
        auto projection = dynamic_cast<MeasureCatalogProjection *>(view.query->node.get());
        if (projection) {
            // The guarded SELECT contains the actual aggregate expressions,
            // whose result types may have changed since the original bind.
            auto info = view.GetInfo();
            auto &stored = info->Cast<CreateViewInfo>();
            stored.query->node = projection->guarded->Copy();
            Binder::CreateBinder(context)->BindCreateViewInfo(stored);
            projection->PublishTypes(stored.types);
            view.UpdateBinding(stored.types, stored.names);
        } else {
            view.BindView(context, BindViewAction::FORCE_REBIND);
        }
    }
}

void AppendSqlctxNativeMeasureViews(ClientContext &context, SqlctxCatalogSnapshot &snapshot, bool temporary_only) {
    struct NativeDefinition {
        SqlctxStoredView view;
        string origin_catalog;
    };
    vector<NativeDefinition> views;
    auto collect = [&](Catalog &catalog) {
        // These declarations are stored on DuckDB's native view entries.
        // External catalogs own their metadata lifecycle and may be in the
        // middle of ATTACH while binding internal setup queries.
        if (catalog.GetCatalogType() != "duckdb") return;
        catalog.ScanSchemas(context, [&](SchemaCatalogEntry &schema) {
            schema.Scan(context, CatalogType::VIEW_ENTRY, [&](CatalogEntry &entry) {
                if (!SqlctxIsNativeMeasureView(entry)) return;
                auto origin = entry.tags.find(SQLCTX_MEASURE_CATALOG_TAG);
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
    // CatalogSet scans hold their locks while invoking the callback. Name
    // resolution and metadata parsing must happen after every scan unwinds.
    for (auto &stored : views) {
        auto &view = stored.view;
        view.key = SqlctxViewModelKey(view.catalog, view.schema, view.name);
        auto parsed = ParseSqlctxStoredDefinition(view.definition_sql, view.key, stored.origin_catalog, view.catalog);
        if (!parsed) throw InvalidInputException("Invalid SQLCtx measure metadata on view '%s'", view.name);
        snapshot.payload = ApplyMeasureDefinition(snapshot.payload, parsed->content);
        snapshot.measure_names[view.key] = DisplayName(context, view.catalog, view.schema, view.name, view.key);
    }
}

namespace {

struct RelocateScope {
    idx_t depth = 0;
    idx_t shadow_depth = 0;
    // The nearest scope containing an unaliased table from the original catalog.
    case_insensitive_map_t<idx_t> relocated_tables;
};

string RelocateTableKey(const string &schema, const string &table) {
    return schema + string(1, '\0') + table;
}

class SourceRelocator {
public:
    SourceRelocator(const string &old_catalog, const string &new_catalog)
        : old_catalog(old_catalog), new_catalog(new_catalog) {}

    void Query(QueryNode &node, const RelocateScope &outer) {
        auto scope = outer;
        ++scope.depth;
        for (auto &cte : node.cte_map.map) {
#if SQLCTX_NEW_IDENTIFIER_API
            Query(*cte.second->query_node, scope);
#else
            Query(*cte.second->query->node, scope);
#endif
        }
        if (node.type == QueryNodeType::SET_OPERATION_NODE) {
            for (auto &child : node.Cast<SetOperationNode>().children) Query(*child, scope);
        } else if (node.type == QueryNodeType::RECURSIVE_CTE_NODE) {
            auto &recursive = node.Cast<RecursiveCTENode>();
            Query(*recursive.left, scope);
            Query(*recursive.right, scope);
        } else if (node.type == QueryNodeType::CTE_NODE) {
            auto &cte = node.Cast<CTENode>();
            Query(*cte.query, scope);
            Query(*cte.child, scope);
        } else if (node.type == QueryNodeType::SELECT_NODE) {
            auto &select = node.Cast<SelectNode>();
            if (select.from_table) Table(*select.from_table, scope);
            for (auto &expr : select.select_list) if (expr) Expression(*expr, scope);
            for (auto &expr : select.groups.group_expressions) if (expr) Expression(*expr, scope);
            if (select.where_clause) Expression(*select.where_clause, scope);
            if (select.having) Expression(*select.having, scope);
            if (select.qualify) Expression(*select.qualify, scope);
        }
        ParsedExpressionIterator::EnumerateQueryNodeModifiers(node, [&](unique_ptr<ParsedExpression> &expr) {
            if (expr) Expression(*expr, scope);
        });
    }

private:
    const string &old_catalog;
    const string &new_catalog;

    void Table(TableRef &ref, RelocateScope &scope) {
        if (StringUtil::CIEquals(SqlctxName(ref.alias), old_catalog)) scope.shadow_depth = scope.depth;
        if (ref.type == TableReferenceType::BASE_TABLE) {
            auto &table = ref.Cast<BaseTableRef>();
            string catalog, schema, name;
#if SQLCTX_QUALIFIED_TABLE_API
            auto &qualified = table.GetQualifiedName();
            catalog = SqlctxName(qualified.Catalog());
            schema = SqlctxName(qualified.Schema());
            name = SqlctxName(qualified.Name());
            bool matched = StringUtil::CIEquals(catalog, old_catalog);
            if (matched) table.SetQualifiedName(Identifier(new_catalog), qualified.Schema(), qualified.Name());
#else
            catalog = table.catalog_name;
            schema = table.schema_name;
            name = table.table_name;
            bool matched = StringUtil::CIEquals(catalog, old_catalog);
            if (matched) table.catalog_name = new_catalog;
#endif
            if (ref.alias.empty() && StringUtil::CIEquals(name, old_catalog)) scope.shadow_depth = scope.depth;
            if (matched && ref.alias.empty() && !schema.empty() && !name.empty()) {
                scope.relocated_tables[RelocateTableKey(schema, name)] = scope.depth;
            }
        } else if (ref.type == TableReferenceType::SUBQUERY) {
            auto &sub = ref.Cast<SubqueryRef>();
            if (sub.subquery && sub.subquery->node) Query(*sub.subquery->node, scope);
        } else if (ref.type == TableReferenceType::JOIN) {
            auto &join = ref.Cast<JoinRef>();
            if (join.left) Table(*join.left, scope);
            if (join.right) Table(*join.right, scope);
            if (join.condition) Expression(*join.condition, scope);
        } else if (ref.type == TableReferenceType::PIVOT) {
            auto &pivot = ref.Cast<PivotRef>();
            if (pivot.source) Table(*pivot.source, scope);
            ParsedExpressionIterator::EnumerateTableRefChildren(ref, [&](unique_ptr<ParsedExpression> &expr) {
                if (expr) Expression(*expr, scope);
            });
        } else if (ref.type == TableReferenceType::TABLE_FUNCTION) {
            auto &fn = ref.Cast<TableFunctionRef>();
            if (fn.subquery && fn.subquery->node) Query(*fn.subquery->node, scope);
            if (fn.function) Expression(*fn.function, scope);
        } else {
            ParsedExpressionIterator::EnumerateTableRefChildren(ref, [&](unique_ptr<ParsedExpression> &expr) {
                if (expr) Expression(*expr, scope);
            });
        }
    }

    void Expression(ParsedExpression &value, const RelocateScope &scope) {
        if (value.GetExpressionClass() == ExpressionClass::COLUMN_REF) {
            auto &column = value.Cast<ColumnRefExpression>();
#if SQLCTX_NEW_EXPRESSION_API
            auto &parts = column.ColumnNamesMutable();
#else
            auto &parts = column.column_names;
#endif
            // DuckDB resolves the longest table qualification first. A
            // same-scope catalog.schema.table match beats alias.struct.field,
            // but an inner alias can shadow a table from an outer scope.
            if (parts.size() >= 4 && StringUtil::CIEquals(SqlctxName(parts[0]), old_catalog)) {
                auto match = scope.relocated_tables.find(RelocateTableKey(SqlctxName(parts[1]), SqlctxName(parts[2])));
                if (match == scope.relocated_tables.end() || match->second < scope.shadow_depth) return;
                if (new_catalog.empty()) parts.erase(parts.begin());
                else parts[0] = SqlctxIdentifier(new_catalog);
            }
        } else if (value.GetExpressionClass() == ExpressionClass::SUBQUERY) {
#if SQLCTX_NEW_EXPRESSION_API
            auto &sub = value.Cast<SubqueryExpression>().SubqueryMutable();
#else
            auto &sub = value.Cast<SubqueryExpression>().subquery;
#endif
            if (sub && sub->node) Query(*sub->node, scope);
        }
        ParsedExpressionIterator::EnumerateChildren(value, [&](ParsedExpression &child) { Expression(child, scope); });
    }
};

} // namespace

void RelocateSqlctxSources(QueryNode &query, const string &old_catalog, const string &new_catalog) {
    if (old_catalog.empty() || StringUtil::CIEquals(old_catalog, new_catalog)) return;
    RelocateScope root;
    SourceRelocator(old_catalog, new_catalog).Query(query, root);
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
    if (parser.statements.size() != 1 || parser.statements[0]->type != StatementType::SELECT_STATEMENT) {
        throw ParserException("Expected one semantic model name");
    }
    auto &select_stmt = parser.statements[0]->Cast<SelectStatement>();
    if (!select_stmt.node || select_stmt.node->type != QueryNodeType::SELECT_NODE ||
        !select_stmt.node->modifiers.empty() || !select_stmt.node->cte_map.map.empty()) {
        throw ParserException("Expected a semantic model name");
    }
    auto &select = select_stmt.node->Cast<SelectNode>();
    if (!select.from_table || select.from_table->type != TableReferenceType::BASE_TABLE ||
        select.where_clause || select.having || select.qualify) {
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
        struct ModelsOwner {
            explicit ModelsOwner(SqlctxModelList models) : models(models) {}
            ~ModelsOwner() { sqlctx_free_model_list(models); }
            ModelsOwner(const ModelsOwner &) = delete;
            ModelsOwner &operator=(const ModelsOwner &) = delete;
            SqlctxModelList models;
        } owner(sqlctx_snapshot_list_models(snapshot.payload.c_str()));
        if (owner.models.error) throw InvalidInputException("sqlctx: %s", SqlctxErrorText(owner.models.error));
        for (idx_t i = 0; i < owner.models.count; ++i) {
            if (StringUtil::CIEquals(owner.models.models[i].name, target.name) && !owner.models.models[i].is_measure_view) {
                throw CatalogException("'%s' is not a SQLCtx measure view; cannot replace the model", target.name);
            }
        }
    }
    auto definition = LowerSqlctxMeasureView(context, sql, key);
    info->query = NativeMeasureQuery(context, definition, key);
    // Resolve local sources through the view's catalog search path on reopen.
    // DuckDB 2 does this during CREATE binding; stable hosts also need it when
    // a database is later attached under a different name without SQLCtx.
    RelocateSqlctxSources(*info->query->node, target.catalog, "");
    binder->BindCreateViewInfo(*info);
    info->tags.insert(MEASURE_VIEW_TAG, definition.definition_sql);
    info->tags.insert(SQLCTX_MEASURE_CATALOG_TAG, target.catalog);
    info->sql = sql;
    return NativeMeasurePlan(context, std::move(info), batch_temporary, batch_remaining_queries);
}

} // namespace duckdb
