#include "sqlctx_api.hpp"
#include "sqlctx_metric_explain.hpp"
#include "sqlctx_catalog.hpp"
#include "sqlctx_compiler.hpp"
#include "sqlctx_measure_catalog.hpp"
#include "sqlctx_compat.hpp"
#include "sqlctx.h"

#include "duckdb/common/error_data.hpp"
#include "duckdb/function/table_function.hpp"
#include "duckdb/parser/expression/columnref_expression.hpp"
#include "duckdb/parser/query_node/select_node.hpp"
#include "duckdb/parser/statement/select_statement.hpp"
#include "duckdb/planner/binder.hpp"

namespace duckdb {
namespace {

struct CatalogBindData : TableFunctionData {
    string kind;
    string model;
    string metric;
};

struct CatalogState : GlobalTableFunctionState {
    vector<vector<Value>> rows;
    idx_t offset = 0;
};

string JsonName(const string &name) {
    string quoted = "\"";
    static constexpr const char *hex = "0123456789abcdef";
    for (unsigned char character : name) {
        if (character < 0x20) {
            quoted += "\\u00";
            quoted += hex[character >> 4];
            quoted += hex[character & 15];
        } else {
            if (character == '"' || character == '\\') quoted += '\\';
            quoted += static_cast<char>(character);
        }
    }
    return quoted + '"';
}

string CatalogMetric(ClientContext &context, const SqlctxCatalogSnapshot &snapshot, const string &name) {
    if (name.empty()) return name;
    Parser parser(SqlctxBuiltinParserOptions());
    parser.ParseQuery("SELECT " + name);
    if (parser.statements.size() != 1 || parser.statements[0]->type != StatementType::SELECT_STATEMENT) {
        throw ParserException("SHOW DIMENSIONS FOR expects model.metric");
    }
    auto &select_stmt = parser.statements[0]->Cast<SelectStatement>();
    if (!select_stmt.node || select_stmt.node->type != QueryNodeType::SELECT_NODE) {
        throw ParserException("SHOW DIMENSIONS FOR expects model.metric");
    }
    auto &fields = select_stmt.node->Cast<SelectNode>().select_list;
    if (fields.size() != 1 || fields[0]->GetExpressionClass() != ExpressionClass::COLUMN_REF) {
        throw ParserException("SHOW DIMENSIONS FOR expects model.metric");
    }
    auto &column = fields[0]->Cast<ColumnRefExpression>();
#if SQLCTX_NEW_EXPRESSION_API
    auto &parts = column.ColumnNames();
#else
    auto &parts = column.column_names;
#endif
    if (parts.size() < 2 || parts.size() > 4) throw ParserException("SHOW DIMENSIONS FOR expects model.metric");
    string model;
    for (idx_t i = 0; i + 1 < parts.size(); ++i) {
        if (i) model += '.';
        model += "\"" + StringUtil::Replace(SqlctxName(parts[i]), "\"", "\"\"") + "\"";
    }
    auto key = ResolveSqlctxCatalogModel(context, snapshot, model);
    return "[" + JsonName(key) + "," + JsonName(SqlctxName(parts.back())) + "]";
}

static unique_ptr<FunctionData> CatalogBind(ClientContext &context, TableFunctionBindInput &input,
                                          vector<LogicalType> &types, vector<SqlctxIdentifier> &names) {
    if (input.binder) RegisterSqlctxCatalogRead(context, input.binder->GetStatementProperties());
    if (input.inputs.size() < 3 || input.inputs[0].IsNull() || input.inputs[1].IsNull() || input.inputs[2].IsNull()) {
        throw InvalidInputException("sqlctx catalog arguments cannot be NULL");
    }
    auto data = make_uniq<CatalogBindData>();
    data->kind = input.inputs[0].GetValue<string>();
    data->model = input.inputs[1].GetValue<string>();
    data->metric = input.inputs[2].GetValue<string>();
    if (data->kind == "export") {
        names.emplace_back("definition");
        types.emplace_back(LogicalType::VARCHAR);
        return std::move(data);
    }
    for (auto name : {"kind", "model_name", "name", "qualified_name", "label", "description", "type", "data_type",
                      "sql", "aggregation", "target_model", "relationship_type", "granularity"}) {
        names.emplace_back(name);
        types.emplace_back(LogicalType::VARCHAR);
    }
    names.emplace_back("is_public");
    types.emplace_back(LogicalType::BOOLEAN);
    names.emplace_back("definition");
    types.emplace_back(LogicalType::VARCHAR);
    if (data->kind == "metric") {
        names.emplace_back("bare_filter_context");
        names.emplace_back("aggregate_filter_context");
        types.emplace_back(LogicalType::VARCHAR);
        types.emplace_back(LogicalType::VARCHAR);
    }
    return std::move(data);
}

static unique_ptr<GlobalTableFunctionState> CatalogInit(ClientContext &context, TableFunctionInitInput &input) {
    auto &data = input.bind_data->Cast<CatalogBindData>();
    auto snapshot = ReadSqlctxCatalog(context);
    auto state = make_uniq<CatalogState>();
    if (data.kind == "export") {
        struct ExportResultOwner {
            explicit ExportResultOwner(SqlctxRewriteResult result) : result(result) {}
            ~ExportResultOwner() { sqlctx_free_result(result); }
            ExportResultOwner(const ExportResultOwner &) = delete;
            ExportResultOwner &operator=(const ExportResultOwner &) = delete;
            SqlctxRewriteResult result;
        } owner(sqlctx_snapshot_export(snapshot.payload.c_str()));
        if (owner.result.error) {
            throw InvalidInputException("sqlctx: %s", SqlctxErrorText(owner.result.error));
        }
        if (!owner.result.sql) {
            throw InternalException("sqlctx export returned no definition");
        }
        state->rows.push_back({Value(string(owner.result.sql))});
        return std::move(state);
    }
    auto model = ResolveSqlctxCatalogModel(context, snapshot, data.model);
    auto metric = CatalogMetric(context, snapshot, data.metric);
    auto public_names = SqlctxMeasureModelNames(context, snapshot);
    struct CatalogResult {
        explicit CatalogResult(SqlctxCatalogEntries result) : result(result) {}
        ~CatalogResult() { sqlctx_free_catalog_entries(result); }
        CatalogResult(const CatalogResult &) = delete;
        CatalogResult &operator=(const CatalogResult &) = delete;
        SqlctxCatalogEntries result;
    } result(sqlctx_snapshot_catalog(snapshot.payload.c_str(), data.kind.c_str(), model.c_str(),
                                     metric.empty() ? nullptr : metric.c_str()));
    if (result.result.error) throw InvalidInputException("sqlctx: %s", SqlctxErrorText(result.result.error));
    unique_ptr<SqlctxCompilerOwner> compiler;
    for (idx_t i = 0; i < result.result.count; ++i) {
        auto &entry = result.result.entries[i];
        vector<Value> row;
        for (auto value : {entry.kind, entry.model_name, entry.name, entry.qualified_name, entry.label,
                          entry.description, entry.semantic_type, entry.data_type, entry.sql, entry.aggregation,
                          entry.target_model, entry.relationship_type, entry.granularity}) {
            row.push_back(value ? Value(value) : Value(LogicalType::VARCHAR));
        }
        // Bind against the live caller transaction on every execution, after
        // selecting the requested model/kind. Retain only the decoded graph.
        string kind = entry.kind ? entry.kind : "";
        string entry_name = entry.name ? entry.name : "";
        auto public_model = public_names.find(kind == "model" ? entry_name : (entry.model_name ? entry.model_name : ""));
        if (public_model != public_names.end()) {
            row[1] = Value(public_model->second);
            if (kind == "model") row[2] = Value(public_model->second);
            row[3] = Value(kind == "model" ? public_model->second : public_model->second + "." + entry_name);
        }
        if (!entry.data_type && entry.model_name && !entry_name.empty() && (kind == "dimension" || kind == "metric")) {
            if (!compiler) compiler = make_uniq<SqlctxCompilerOwner>(snapshot.payload);
            try {
                row[7] = Value(SqlctxFieldType(context, *compiler, entry.model_name, entry_name, snapshot.catalog).ToString());
            } catch (const std::exception &exception) {
                auto error = ErrorData(exception);
                if (error.Type() == ExceptionType::INTERRUPT || error.Type() == ExceptionType::INTERNAL ||
                    error.Type() == ExceptionType::FATAL) throw;
            }
        }
        row.push_back(Value::BOOLEAN(entry.is_public));
        row.push_back(entry.definition ? Value(entry.definition) : Value(LogicalType::VARCHAR));
        if (data.kind == "metric") {
            // Use the catalog identity before display-name remapping. A
            // measure view and a MODEL can share the same public name.
            bool measure_view = entry.model_name && snapshot.measure_names.count(entry.model_name);
            row.emplace_back(SqlctxFilterContext(measure_view, false));
            row.emplace_back(SqlctxFilterContext(measure_view, true));
        }
        state->rows.push_back(std::move(row));
    }
    return std::move(state);
}

static void CatalogFunction(ClientContext &, TableFunctionInput &input, DataChunk &output) {
    auto &state = input.global_state->Cast<CatalogState>();
    auto count = MinValue<idx_t>(STANDARD_VECTOR_SIZE, state.rows.size() - state.offset);
    for (idx_t row = 0; row < count; ++row) {
        auto &values = state.rows[state.offset + row];
        for (idx_t column = 0; column < values.size(); ++column) {
#if SQLCTX_VECTOR_APPEND
            output.data[column].Append(values[column]);
#else
            output.SetValue(column, row, values[column]);
#endif
        }
    }
    state.offset += count;
#if SQLCTX_VECTOR_APPEND
    output.CheckCardinality(count);
#else
    output.SetCardinality(count);
#endif
}

} // namespace

ParserExtensionPlanResult PlanSqlctxCatalog(const string &kind, const string &model, const string &metric) {
    // Parser-owned lowering only: these functions are never registered in the
    // SQL function catalog. Users inspect definitions with SHOW and DESCRIBE.
    ParserExtensionPlanResult result;
    result.function = TableFunction("sqlctx_catalog_scan",
                                   {LogicalType::VARCHAR, LogicalType::VARCHAR, LogicalType::VARCHAR},
                                   CatalogFunction, CatalogBind, CatalogInit);
    result.parameters = {Value(kind), Value(model), Value(metric)};
    result.return_type = StatementReturnType::QUERY_RESULT;
    return result;
}

} // namespace duckdb
