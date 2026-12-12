#include "sqlctx_semantic_input.hpp"
#include "sqlctx_catalog.hpp"
#include "sqlctx_compat.hpp"
#include "sqlctx_function_metadata.hpp"
#include "sqlctx.h"

#include "duckdb/common/vector_operations/binary_executor.hpp"
#include "duckdb/common/vector_operations/ternary_executor.hpp"
#include "duckdb/function/scalar_function.hpp"
#include "duckdb/function/table_function.hpp"
#include "duckdb/main/external_dependencies.hpp"
#include "duckdb/parser/expression/constant_expression.hpp"
#include "duckdb/parser/expression/function_expression.hpp"
#include "duckdb/parser/parser.hpp"
#include "duckdb/parser/query_node/select_node.hpp"
#include "duckdb/parser/statement/select_statement.hpp"
#include "duckdb/parser/tableref/subqueryref.hpp"
#include "duckdb/parser/tableref/table_function_ref.hpp"
#include "duckdb/planner/binder.hpp"

namespace duckdb {
namespace {

// Stateless SemanticInput entrypoints retain policies in the canonical input.
// Reject NULs before crossing the C string boundary instead of truncating input.
static string SemanticInputArgument(const string &text) {
    if (text.find('\0') != string::npos) {
        throw InvalidInputException("SemanticInput argument contains a NUL byte");
    }
    return text;
}

static string SemanticInputSQL(SqlctxRewriteResult compiled) {
    if (compiled.error) {
        string message(compiled.error);
        sqlctx_free_result(compiled);
        throw InvalidInputException("SemanticInput failed: %s", SqlctxErrorText(message));
    }
    if (!compiled.sql) {
        sqlctx_free_result(compiled);
        throw InvalidInputException("SemanticInput returned no SQL");
    }
    string sql(compiled.sql);
    sqlctx_free_result(compiled);
    return sql;
}

static void SqlctxCompileSemanticInputFunction(DataChunk &args, ExpressionState &, Vector &result) {
    BinaryExecutor::Execute<string_t, string_t, string_t>(
        args.data[0], args.data[1], result, args.size(), [&](string_t input, string_t query) {
            auto input_json = SemanticInputArgument(input.GetString());
            auto query_json = SemanticInputArgument(query.GetString());
            return StringVector::AddString(result, SemanticInputSQL(
                sqlctx_compile_semantic_input(input_json.c_str(), query_json.c_str())));
        });
}

static void SqlctxRewriteSemanticInputFunction(DataChunk &args, ExpressionState &, Vector &result) {
    TernaryExecutor::Execute<string_t, string_t, string_t, string_t>(
        args.data[0], args.data[1], args.data[2], result, args.size(),
        [&](string_t input, string_t sql, string_t context) {
            auto input_json = SemanticInputArgument(input.GetString());
            auto sql_text = SemanticInputArgument(sql.GetString());
            auto context_json = SemanticInputArgument(context.GetString());
            return StringVector::AddString(result, SemanticInputSQL(sqlctx_rewrite_semantic_input(
                input_json.c_str(), sql_text.c_str(), context_json.c_str())));
        });
}

static unique_ptr<TableRef> CompiledRelation(const string &sql) {
    // Let DuckDB's query() binder expand the generated SELECT in the caller's
    // scope and transaction. It also owns the host's prepared-parameter checks.
    // No separate connection, execution, or result materialization is involved.
    vector<unique_ptr<ParsedExpression>> arguments;
#if SQLCTX_LITERAL_API
    arguments.push_back(ConstantExpression::String(sql));
#else
    arguments.push_back(make_uniq<ConstantExpression>(Value(sql)));
#endif
    auto relation = make_uniq<TableFunctionRef>();
    relation->function = make_uniq<FunctionExpression>(SqlctxIdentifier("query"), std::move(arguments));
    return std::move(relation);
}

static unique_ptr<TableRef> SqlctxQuerySemanticInputBindReplace(ClientContext &, TableFunctionBindInput &input) {
    if (input.inputs[0].IsNull() || input.inputs[1].IsNull()) {
        throw InvalidInputException("SemanticInput relation arguments cannot be NULL");
    }
    auto input_json = SemanticInputArgument(input.inputs[0].GetValue<string>());
    auto query_json = SemanticInputArgument(input.inputs[1].GetValue<string>());
    return CompiledRelation(SemanticInputSQL(sqlctx_compile_semantic_input(input_json.c_str(), query_json.c_str())));
}

static unique_ptr<TableRef> SqlctxOssieQueryBindReplace(ClientContext &context, TableFunctionBindInput &input) {
    if (input.inputs[0].IsNull() || input.inputs[1].IsNull()) {
        throw InvalidInputException("E_INVALID_QUERY: Ossie model name and query cannot be NULL");
    }
    auto model = SemanticInputArgument(input.inputs[0].GetValue<string>());
    auto query = SemanticInputArgument(input.inputs[1].GetValue<string>());
    auto snapshot = ReadSqlctxCatalog(context);
    if (input.binder) RegisterSqlctxCatalogRead(context, input.binder->GetStatementProperties());
    auto sql = SemanticInputSQL(sqlctx_snapshot_ossie_query(snapshot.payload.c_str(), model.c_str(), query.c_str()));
    if (!input.ref.external_dependency || !input.ref.external_dependency->GetDependency(OSSIE_POSITIONAL_OUTPUT)) {
        return CompiledRelation(sql);
    }
    Parser parser(SqlctxBuiltinParserOptions());
    parser.ParseQuery(sql);
    if (parser.statements.size() != 1 || parser.statements[0]->type != StatementType::SELECT_STATEMENT) {
        throw InvalidInputException("E_INVALID_QUERY: expected one Ossie SELECT");
    }
    auto statement = unique_ptr_cast<SQLStatement, SelectStatement>(std::move(parser.statements[0]));
    auto &output = statement->node->Cast<SelectNode>().select_list;
    for (idx_t i = 0; i < output.size(); ++i) {
        output[i]->SetAlias(SqlctxIdentifier("__sqlctx_column_" + to_string(i) + "_" + SqlctxName(output[i]->GetAlias())));
    }
    return make_uniq<SubqueryRef>(std::move(statement));
}

} // namespace

void RegisterSqlctxSemanticInput(ExtensionLoader &loader) {
    TableFunction ossie_query("sqlctx_ossie_query", {LogicalType::VARCHAR, LogicalType::VARCHAR}, nullptr, nullptr);
    ossie_query.bind_replace = SqlctxOssieQueryBindReplace;
    RegisterSqlctxFunction<CreateTableFunctionInfo>(loader, std::move(ossie_query), {"model_name", "query_json"},
        "Query a loaded Ossie model using the Layer 3 wide-table JSON representation.",
        "sqlctx_ossie_query('retail_model', '{\"metrics\":[\"orders.total_revenue\"]}')");
    auto compile_input = ScalarFunction("sqlctx_compile_semantic_input",
        {LogicalType::VARCHAR, LogicalType::VARCHAR}, LogicalType::VARCHAR, SqlctxCompileSemanticInputFunction);
    compile_input.SetFallible();
    RegisterSqlctxFunction<CreateScalarFunctionInfo>(loader, std::move(compile_input), {"input_json", "query_json"},
        "Compile a SemanticInput JSON model and semantic query JSON into SQL while retaining input policies.",
        "sqlctx_compile_semantic_input(input_json, query_json)");
    auto rewrite_input = ScalarFunction("sqlctx_rewrite_semantic_input",
        {LogicalType::VARCHAR, LogicalType::VARCHAR, LogicalType::VARCHAR}, LogicalType::VARCHAR,
        SqlctxRewriteSemanticInputFunction);
    rewrite_input.SetFallible();
    RegisterSqlctxFunction<CreateScalarFunctionInfo>(loader, std::move(rewrite_input), {"input_json", "sql", "context_json"},
        "Rewrite SQL against SemanticInput JSON with an explicit query context, retaining input policies.",
        "sqlctx_rewrite_semantic_input(input_json, 'select revenue from sales', context_json)");
    TableFunction query_input("sqlctx_query_semantic_input", {LogicalType::VARCHAR, LogicalType::VARCHAR},
                              nullptr, nullptr);
    query_input.bind_replace = SqlctxQuerySemanticInputBindReplace;
    RegisterSqlctxFunction<CreateTableFunctionInfo>(loader, std::move(query_input), {"input_json", "query_json"},
        "Execute a compiled SemanticInput query as a relation in the caller's transaction, retaining input policies.",
        "sqlctx_query_semantic_input(input_json, query_json)");
}

} // namespace duckdb
