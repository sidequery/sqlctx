#define DUCKDB_EXTENSION_MAIN

#include "sqlctx_extension.hpp"
#include "sqlctx_aggregate_state.hpp"
#include "sqlctx_explain.hpp"
#include "sqlctx_warnings.hpp"
#include "sqlctx_parser.hpp"
#include "sqlctx_catalog.hpp"
#include "sqlctx_definition_store.hpp"
#include "sqlctx_measure_catalog.hpp"
#include "sqlctx_semantic_input.hpp"
#include "sqlctx_function_metadata.hpp"
#include "sqlctx.h"
#include "duckdb/function/table_function.hpp"
#include "duckdb/main/config.hpp"
#include "duckdb/common/vector_operations/unary_executor.hpp"

namespace duckdb {

struct LoadData : public TableFunctionData {
    string operation;
    string content;
};

struct LoadState : public GlobalTableFunctionState {
    bool done = false;
};

template <bool FROM_FILE>
static unique_ptr<FunctionData> LoadBind(ClientContext &context, TableFunctionBindInput &input,
                                       vector<LogicalType> &types, vector<SqlctxIdentifier> &names) {
    auto data = make_uniq<LoadData>();
    data->operation = FROM_FILE ? "file" : "yaml";
    if (input.inputs[0].IsNull()) throw InvalidInputException("sqlctx load argument cannot be NULL");
    data->content = input.inputs[0].GetValue<string>();
    types.push_back(LogicalType::VARCHAR);
    names.emplace_back("result");
    if (input.binder) RegisterSqlctxCatalogWrite(context, input.binder->GetStatementProperties());
    return std::move(data);
}

static unique_ptr<GlobalTableFunctionState> LoadInit(ClientContext &, TableFunctionInitInput &) {
    return make_uniq<LoadState>();
}

static void LoadFunction(ClientContext &context, TableFunctionInput &input, DataChunk &output) {
    auto &state = input.global_state->Cast<LoadState>();
    if (state.done) return;
    auto &data = input.bind_data->Cast<LoadData>();
    auto summary = ExecuteSqlctxMutation(context, data.operation, data.content, false);
    state.done = true;
    output.SetCardinality(1);
    output.SetValue(0, 0, Value(summary));
}

struct ModelsState : public GlobalTableFunctionState {
    vector<string> names;
    idx_t offset = 0;
};

static unique_ptr<FunctionData> ModelsBind(ClientContext &context, TableFunctionBindInput &input,
                                         vector<LogicalType> &types, vector<SqlctxIdentifier> &names) {
    types.push_back(LogicalType::VARCHAR);
    names.emplace_back("model_name");
    if (input.binder) RegisterSqlctxCatalogRead(context, input.binder->GetStatementProperties());
    return nullptr;
}

static unique_ptr<GlobalTableFunctionState> ModelsInit(ClientContext &context, TableFunctionInitInput &) {
    auto state = make_uniq<ModelsState>();
    auto snapshot = ReadSqlctxCatalog(context);
    auto models = sqlctx_snapshot_catalog(snapshot.payload.c_str(), "model", "", nullptr);
    if (models.error) {
        string error(models.error);
        sqlctx_free_catalog_entries(models);
        throw InvalidInputException("sqlctx: %s", SqlctxErrorText(error));
    }
    auto public_names = SqlctxMeasureModelNames(context, snapshot);
    for (idx_t i = 0; i < models.count; ++i) {
        auto named = public_names.find(models.entries[i].name);
        state->names.emplace_back(named == public_names.end() ? models.entries[i].name : named->second);
    }
    sqlctx_free_catalog_entries(models);
    std::sort(state->names.begin(), state->names.end());
    return std::move(state);
}

static void ModelsFunction(ClientContext &, TableFunctionInput &input, DataChunk &output) {
    auto &state = input.global_state->Cast<ModelsState>();
    auto count = MinValue<idx_t>(STANDARD_VECTOR_SIZE, state.names.size() - state.offset);
    for (idx_t i = 0; i < count; ++i) {
#if SQLCTX_VECTOR_APPEND
        output.data[0].Append(Value(state.names[state.offset + i]));
#else
        output.SetValue(0, i, Value(state.names[state.offset + i]));
#endif
    }
    state.offset += count;
#if SQLCTX_VECTOR_APPEND
    output.CheckCardinality(count);
#else
    output.SetCardinality(count);
#endif
}

static void RewriteFunction(DataChunk &args, ExpressionState &state, Vector &result) {
    UnaryExecutor::Execute<string_t, string_t>(args.data[0], result, args.size(), [&](string_t input) {
        auto plan = PlanSqlctxPublicQuery(state.GetContext(), input.GetString(), false);
        return StringVector::AddString(result, plan.sql);
    });
}

static void SetSqlctxPolicyOption(ClientContext &, SetScope scope, Value &value) {
    if (scope == SetScope::GLOBAL) throw InvalidInputException("sqlctx policy settings are session-only");
    if (value.IsNull() || value.type() != LogicalType::VARCHAR) return;
    auto attributes = value.GetValue<string>();
    if (attributes.find('\0') != string::npos) throw InvalidInputException("Invalid sqlctx_user_attributes");
    auto result = sqlctx_snapshot_with_session("", attributes.c_str(), false);
    string error = result.error ? result.error : "";
    sqlctx_free_result(result);
    if (!error.empty()) throw InvalidInputException("%s", error);
}

static void LoadInternal(ExtensionLoader &loader) {
    auto &db = loader.GetDatabaseInstance();
    auto &config = DBConfig::GetConfig(db);
    RegisterSqlctxDefinitionStore(config);
    config.AddExtensionOption("sqlctx_user_attributes", "JSON object used by semantic model security policies",
                              LogicalType::VARCHAR, Value(""), SetSqlctxPolicyOption);
    config.AddExtensionOption("sqlctx_enforce_visibility", "Restrict semantic requests and discovery to public fields",
                              LogicalType::BOOLEAN, Value(false), SetSqlctxPolicyOption);
    config.SetOptionByName("allow_parser_override_extension", Value("fallback"));
    SqlctxParserExtension parser;
    parser.parser_info = RegisterSqlctxGrammar(db);
    ParserExtension::Register(config, parser);
    OperatorExtension::Register(config, make_shared_ptr<SqlctxOperatorExtension>());
    RegisterSqlctxRouting(db);
    RegisterSqlctxQueryCarrier(loader);
    RegisterSqlctxDiscovery(db);
    RegisterSqlctxExplain(loader);
    RegisterSqlctxWarnings(loader);
    RegisterSqlctxAggregateStateFunctions(loader);

    RegisterSqlctxFunction<CreateTableFunctionInfo>(loader,
        TableFunction("sqlctx_load", {LogicalType::VARCHAR}, LoadFunction, LoadBind<false>, LoadInit), {"yaml"},
        "Load YAML semantic models into the current catalog transaction and return a summary.",
        "sqlctx_load('models: [{name: sales, table: raw_sales, primary_key: id}]')");
    RegisterSqlctxFunction<CreateTableFunctionInfo>(loader,
        TableFunction("sqlctx_load_file", {LogicalType::VARCHAR}, LoadFunction, LoadBind<true>, LoadInit), {"path"},
        "Load semantic definitions from a file or directory into the current catalog transaction.",
        "sqlctx_load_file('models.yaml')");
    RegisterSqlctxFunction<CreateTableFunctionInfo>(loader,
        TableFunction("sqlctx_models", {}, ModelsFunction, ModelsBind, ModelsInit), {},
        "List public semantic model and selection names visible in the current catalog transaction.",
        "sqlctx_models()");

    auto rewrite = ScalarFunction("sqlctx_rewrite_sql", {LogicalType::VARCHAR}, LogicalType::VARCHAR, RewriteFunction);
    rewrite.SetStability(FunctionStability::VOLATILE);
    rewrite.SetFallible();
    RegisterSqlctxFunction<CreateScalarFunctionInfo>(loader, std::move(rewrite), {"sql"},
        "Compile one semantic SELECT using the caller's catalog, schemas, aliases, and physical name precedence; return SQL without executing it.",
        "sqlctx_rewrite_sql('select region, revenue from sales')");
    RegisterSqlctxSemanticInput(loader);
}

void SqlctxExtension::Load(ExtensionLoader &loader) { LoadInternal(loader); }

std::string SqlctxExtension::Version() const {
    return EXT_VERSION_SQLCTX;
}

} // namespace duckdb

extern "C" {
DUCKDB_CPP_EXTENSION_ENTRY(sqlctx, loader) { duckdb::LoadInternal(loader); }
}
