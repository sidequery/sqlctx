#include "sqlctx_metric_explain.hpp"
#include "sqlctx_compat.hpp"

#include "duckdb/common/error_data.hpp"
#include "duckdb/common/tree_renderer.hpp"
#include "duckdb/main/client_context.hpp"
#include "duckdb/main/client_context_state.hpp"
#include "duckdb/main/profiler_extension.hpp"
#include "duckdb/main/query_profiler.hpp"
#include "duckdb/parser/parser.hpp"
#include "duckdb/planner/operator/logical_explain.hpp"
#include "duckdb/planner/planner_extension.hpp"

namespace duckdb {
namespace {

constexpr auto METRIC_EXPLAIN = "sqlctx_metric_explain";

// EXPLAIN renders the unoptimized plan at bind time and the remaining
// plans during physical planning. Keep the caller's renderer and annotation
// on this connection for the lifetime of just this statement.
struct MetricExplainState : ClientContextState {
    string body;
    string summary;
    ProfilerPrintFormat format;

    void StatementEnd(ClientContext &) override {
        body.clear();
        summary.clear();
        format = ProfilerPrintFormat::Default();
    }
};

class MetricExplainRenderer : public TreeRenderer {
public:
    MetricExplainRenderer(unique_ptr<TreeRenderer> original, string summary)
        : original(std::move(original)), summary(std::move(summary)) {}

    void ToStreamInternal(RenderTree &root, BaseTreeRenderer &output) override {
        original->ToStreamInternal(root, output);
        output << summary;
    }

private:
    unique_ptr<TreeRenderer> original;
    string summary;
};

void RememberExplainSource(PlannerExtensionInput &input, SQLStatement &statement) {
    // A stored measure can arrive as an extension statement. Both routes
    // retain the original per-statement SQL, including PEG context modifiers.
    if (statement.type != StatementType::EXPLAIN_STATEMENT &&
        statement.type != StatementType::EXTENSION_STATEMENT) return;
    auto body = SqlctxExplainSelectBody(statement.query);
    if (body.empty()) return;
    if (statement.type == StatementType::EXTENSION_STATEMENT) {
        // A deferred statement hides ANALYZE from DuckDB's initial profiler
        // setup. Decode only the options here, keeping the SELECT and its
        // transaction-visible TEMP bindings on their normal execution path.
        Parser parser(SqlctxBuiltinParserOptions());
        parser.ParseQuery(statement.query.substr(0, statement.query.size() - body.size()) + "SELECT true");
        auto &explain = parser.statements.at(0)->Cast<ExplainStatement>();
        if (explain.explain_type == ExplainType::EXPLAIN_ANALYZE) {
            QueryProfiler::Get(input.context).StartQuery(statement.query, true);
            return;
        }
    }
    auto state = input.context.registered_state->GetOrCreate<MetricExplainState>(METRIC_EXPLAIN);
    state->body = std::move(body);
}

void AnnotateMetricExplain(PlannerExtensionInput &input, BoundStatement &statement) {
    if (!statement.plan || statement.plan->type != LogicalOperatorType::LOGICAL_EXPLAIN) return;
    auto &explain = statement.plan->Cast<LogicalExplain>();
    if (explain.explain_type != ExplainType::EXPLAIN_STANDARD) return;
    const auto &format = explain.format.ToString();
    if (format != "default" && format != "text" && format != "shell_explain_printer" && format != "compact") return;
    auto state = input.context.registered_state->Get<MetricExplainState>(METRIC_EXPLAIN);
    if (!state || state->body.empty()) return;
    auto body = std::move(state->body);
    string summary;
    try {
        summary = SqlctxMetricFilterSummary(input.context, body);
    } catch (const std::exception &exception) {
        // The query already bound. Native-only syntax and unavailable semantic
        // metadata must not prevent inspection of an ordinary physical plan.
        auto type = ErrorData(exception).Type();
        if (type == ExceptionType::PARSER || type == ExceptionType::BINDER || type == ExceptionType::CATALOG ||
            type == ExceptionType::INVALID_INPUT || type == ExceptionType::NOT_IMPLEMENTED ||
            type == ExceptionType::PERMISSION || type == ExceptionType::IO) return;
        throw;
    }
    if (summary.empty()) return;
    state->summary = "\n" + summary + "\n";
    state->format = explain.format;
    explain.logical_plan_unopt += state->summary;
    explain.format = ProfilerPrintFormat(METRIC_EXPLAIN);
}

} // namespace

void RegisterSqlctxMetricExplain(DBConfig &config) {
    auto renderer = make_shared_ptr<ProfilerExtension>();
    renderer->create_renderer = [](ClientContext &context) -> unique_ptr<TreeRenderer> {
        auto state = context.registered_state->Get<MetricExplainState>(METRIC_EXPLAIN);
        if (!state) return TreeRenderer::CreateRenderer(context, ProfilerPrintFormat::Default());
        return make_uniq<MetricExplainRenderer>(TreeRenderer::CreateRenderer(context, state->format), state->summary);
    };
    ProfilerExtension::Register(config, METRIC_EXPLAIN, std::move(renderer));
    PlannerExtension planner;
    planner.pre_bind_function = RememberExplainSource;
    planner.post_bind_function = AnnotateMetricExplain;
    PlannerExtension::Register(config, std::move(planner));
}

} // namespace duckdb
