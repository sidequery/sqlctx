#include "sqlctx_warnings.hpp"
#include "sqlctx_parser.hpp"
#include "sqlctx_compiler_api.hpp"

#include "duckdb/common/vector_operations/unary_executor.hpp"
#include "duckdb/execution/expression_executor_state.hpp"
#include "duckdb/function/scalar_function.hpp"
#include "duckdb/logging/logger.hpp"
#include "duckdb/main/extension/extension_loader.hpp"
#include "duckdb/parser/parsed_data/create_scalar_function_info.hpp"
#include "duckdb/parser/statement/select_statement.hpp"

namespace duckdb {

void HandleSqlctxWarnings(ClientContext &context, const string &warnings) {
    if (warnings.empty()) return;
    Value setting;
    if (context.TryGetCurrentSetting("warnings_as_errors", setting) && !setting.IsNull() && setting.GetValue<bool>()) {
        throw InvalidInputException("%s", warnings);
    }
    DUCKDB_LOG_WARNING(context, "%s", warnings.c_str());
}

string WrapSqlctxQueryWarnings(const string &query_sql, const string &warnings) {
    if (warnings.empty()) return query_sql;
    // This helper operates on the query inside a native statement container.
    // Let DuckDB remove trailing delimiters and validate that boundary.
    Parser parser(SqlctxBuiltinParserOptions());
    parser.ParseQuery(query_sql);
    if (parser.statements.size() != 1 || parser.statements[0]->type != StatementType::SELECT_STATEMENT) {
        throw BinderException("sqlctx warning wrapper expects one compiled SELECT query");
    }
    auto &node = *parser.statements[0]->Cast<SelectStatement>().node;
    auto query = node.ToString();
    bool has_order = false;
    for (auto &modifier : node.modifiers) {
        if (modifier && modifier->type == ResultModifierType::ORDER_MODIFIER) {
            has_order = true;
            break;
        }
    }
    string prefix = "__sqlctx_warning";
    auto lower_query = StringUtil::Lower(query);
    while (lower_query.find(prefix) != string::npos) prefix += "_";
    auto message = StringUtil::Replace(warnings, "'", "''");
    if (has_order) {
        return "WITH " + prefix + " AS MATERIALIZED (SELECT system.main.sqlctx_warning('" + message + "') AS ok), " +
               prefix + "_query AS MATERIALIZED (" + query + "), " +
               prefix + "_ordered AS (SELECT " + prefix + "_query.*, system.main.row_number() OVER () AS " +
               prefix + "_ord FROM " + prefix + "_query) SELECT " + prefix + "_ordered.* EXCLUDE (" + prefix +
               "_ord) FROM " + prefix + " CROSS JOIN " + prefix + "_ordered WHERE " + prefix +
               ".ok ORDER BY " + prefix + "_ordered." + prefix + "_ord";
    }
    return "WITH " + prefix + " AS MATERIALIZED (SELECT system.main.sqlctx_warning('" + message + "') AS ok), " +
           prefix + "_query AS MATERIALIZED (" + query + ") SELECT " + prefix + "_query.* FROM " +
           prefix + " CROSS JOIN " + prefix + "_query WHERE " + prefix + ".ok";
}

string CompileSqlctxWithWarnings(const SqlctxCatalogSnapshot &snapshot, const string &sql,
                                string *collected_warnings, bool wrap_runtime_warnings) {
    struct DiagnosticsResultOwner {
        explicit DiagnosticsResultOwner(SqlctxDiagnosticsResult result) : result(result) {}
        ~DiagnosticsResultOwner() { sqlctx_free_diagnostics_result(result); }
        DiagnosticsResultOwner(const DiagnosticsResultOwner &) = delete;
        DiagnosticsResultOwner &operator=(const DiagnosticsResultOwner &) = delete;
        SqlctxDiagnosticsResult result;
    } owner(RewriteSqlctxHostSnapshotWithWarnings(snapshot.payload.c_str(), sql.c_str()));
    string compiled = owner.result.sql ? owner.result.sql : "";
    string warnings = owner.result.warnings ? owner.result.warnings : "";
    string error = owner.result.error ? owner.result.error : "";
    if (!error.empty()) throw BinderException("sqlctx: %s", SqlctxErrorText(error));
    if (compiled.empty()) throw InternalException("sqlctx returned no rewritten SQL");
    if (collected_warnings) *collected_warnings = warnings;
    return wrap_runtime_warnings ? WrapSqlctxQueryWarnings(compiled, warnings) : compiled;
}

static void WarningFunction(DataChunk &args, ExpressionState &state, Vector &result) {
    UnaryExecutor::Execute<string_t, bool>(args.data[0], result, args.size(), [&](string_t message) {
        HandleSqlctxWarnings(state.GetContext(), message.GetString());
        return true;
    });
}

void RegisterSqlctxWarnings(ExtensionLoader &loader) {
    for (auto name : {"sqlctx_warning", "yardstick_warning"}) {
        ScalarFunction function(name, {LogicalType::VARCHAR}, LogicalType::BOOLEAN, WarningFunction);
        function.SetStability(FunctionStability::VOLATILE);
        function.SetFallible();
    #if SQLCTX_GRAMMAR_EXTENSION
        function.GetSignature().GetParameter(0).SetName(Identifier("message"));
    #endif
        CreateScalarFunctionInfo info(std::move(function));
        info.on_conflict = OnCreateConflict::ALTER_ON_CONFLICT;
        FunctionDescription description;
        description.parameter_names = {"message"};
        description.description = "Report a semantic rewrite warning and return true, or fail when warnings_as_errors is enabled.";
        description.examples = {string(name) + "('')"};
        description.categories = {"utility"};
        info.descriptions.push_back(std::move(description));
        loader.RegisterFunction(std::move(info));
    }
}

} // namespace duckdb
