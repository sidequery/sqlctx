#include "sqlctx_explain.hpp"
#include "sqlctx_catalog.hpp"
#include "sqlctx_parser.hpp"
#include "sqlctx_function_metadata.hpp"
#include "sqlctx.h"
#include "duckdb/common/vector_operations/unary_executor.hpp"
#include "duckdb/function/scalar_function.hpp"
#include "duckdb/execution/expression_executor_state.hpp"

namespace duckdb {

static void ExplainFunction(DataChunk &args, ExpressionState &state, Vector &result) {
    UnaryExecutor::Execute<string_t, string_t>(args.data[0], result, args.size(), [&](string_t input) {
        auto plan = PlanSqlctxPublicQuery(state.GetContext(), input.GetString(), true);
        return StringVector::AddString(result, plan.explanation);
    });
}

void RegisterSqlctxExplain(ExtensionLoader &loader) {
    auto explain = ScalarFunction("sqlctx_explain", {LogicalType::VARCHAR}, LogicalType::VARCHAR, ExplainFunction);
    explain.SetStability(FunctionStability::VOLATILE);
    explain.SetFallible();
    RegisterSqlctxFunction<CreateScalarFunctionInfo>(loader, std::move(explain), {"sql"},
        "Return a JSON report containing compiled SQL, warnings, and compiler observations for one SELECT in the caller's catalog scope; no query is executed.",
        "sqlctx_explain('select region, aggregate(revenue) from sales')");
}

} // namespace duckdb
