// CTE probe binding adapted from sidequery/yardstick (MIT), revision
// 2b1318402b6be22b6417de5c83523f4b558c621f, src/frontend_peg.cpp.
#include "sqlctx_aggregate_decorations.hpp"

#if SQLCTX_GRAMMAR_EXTENSION
#include "measures/measure_windows.hpp"
#include "measures/frontend_peg.hpp"
#include "duckdb/catalog/catalog.hpp"
#include "duckdb/catalog/entry_lookup_info.hpp"
#include "duckdb/common/string_util.hpp"
#include "duckdb/parser/expression/constant_expression.hpp"
#include "duckdb/parser/expression/function_expression.hpp"
#include "duckdb/parser/expression/columnref_expression.hpp"
#include "duckdb/parser/expression/subquery_expression.hpp"
#include "duckdb/parser/expression/window_expression.hpp"
#include "duckdb/parser/parsed_expression_iterator.hpp"
#include "duckdb/parser/query_node/select_node.hpp"
#include "duckdb/parser/tableref/subqueryref.hpp"
#include "duckdb/parser/tableref/table_function_ref.hpp"
#include "duckdb/parser/statement/select_statement.hpp"
#include "duckdb/parser/statement/create_statement.hpp"
#include "duckdb/parser/parsed_data/create_view_info.hpp"
#include "duckdb/planner/binder.hpp"
#include "duckdb/planner/table_binding.hpp"

namespace duckdb {
namespace {
thread_local ClientContext *active_context = nullptr;
thread_local const vector<unique_ptr<QueryNode>> *active_ctes = nullptr;
thread_local const vector<unique_ptr<QueryNode>> *active_sources = nullptr;
}

SqlctxMeasureBindScope::SqlctxMeasureBindScope(ClientContext &context) : previous(active_context) {
    active_context = &context;
}
SqlctxMeasureBindScope::~SqlctxMeasureBindScope() { active_context = previous; }
ClientContext *CurrentSqlctxMeasureContext() { return active_context; }
const vector<unique_ptr<QueryNode>> *CurrentSqlctxMeasureCtes() { return active_ctes; }

SqlctxMeasureCteBindScope::SqlctxMeasureCteBindScope(const vector<unique_ptr<QueryNode>> *context)
    : previous(active_ctes) { active_ctes = context; }
SqlctxMeasureCteBindScope::SqlctxMeasureCteBindScope(const vector<string> &queries, const ParserOptions &options)
    : previous(active_ctes) {
    for (auto &sql : queries) {
        Parser parser(options);
        parser.ParseQuery(sql);
        if (parser.statements.size() != 1 || parser.statements[0]->type != StatementType::SELECT_STATEMENT) {
            throw ParserException("Expected a SELECT carrying SQLCtx CTE definitions");
        }
        definitions.push_back(parser.statements[0]->Cast<SelectStatement>().node->Copy());
    }
    active_ctes = &definitions;
}
SqlctxMeasureCteBindScope::~SqlctxMeasureCteBindScope() { active_ctes = previous; }

SqlctxMeasureSourceBindScope::SqlctxMeasureSourceBindScope(
    const vector<pair<string, string>> &sources, const ParserOptions &options) : previous(active_sources) {
    for (auto &source : sources) {
        Parser parser(options);
        parser.ParseQuery(source.second);
        if (parser.statements.size() != 1) throw BinderException("Expected one measure source query");
        auto definition = make_uniq<CommonTableExpressionInfo>();
        auto &statement = *parser.statements[0];
        if (statement.type == StatementType::CREATE_STATEMENT) {
            auto &view = statement.Cast<CreateStatement>().info->Cast<CreateViewInfo>();
            definition->query_node = view.query->node->Copy();
            definition->aliases = view.aliases;
        } else {
            definition->query_node = statement.Cast<SelectStatement>().node->Copy();
        }
        auto scope = make_uniq<SelectNode>();
        scope->cte_map.map.insert(Identifier(source.first), std::move(definition));
        definitions.push_back(std::move(scope));
    }
    active_sources = &definitions;
}
SqlctxMeasureSourceBindScope::~SqlctxMeasureSourceBindScope() { active_sources = previous; }

BoundStatement BindSqlctxMeasureProbe(QueryNode &probe, const vector<QueryNode *> &local_scopes) {
    if (!active_context) throw BinderException("Measure binding requires the originating context");
    vector<unique_ptr<CommonTableExpressionInfo>> definitions;
    vector<shared_ptr<Binder>> binders {Binder::CreateBinder(*active_context)};
    auto add_scope = [&](QueryNode &scope) {
        for (auto &entry : scope.cte_map.map) {
            definitions.push_back(entry.second->Copy());
            auto &definition = *definitions.back();
            auto &parent = *binders.back();
            auto state = make_shared_ptr<CTEBindState>(parent, *definition.query_node, definition.aliases);
            auto child = Binder::CreateBinder(*active_context, parent);
            child->bind_context.AddCTEBinding(
                make_uniq<CTEBinding>(BindingAlias(entry.first), state, parent.GenerateTableIndex()));
            binders.push_back(std::move(child));
        }
    };
    if (active_sources) for (auto &scope : *active_sources) add_scope(*scope);
    if (active_ctes) for (auto &scope : *active_ctes) add_scope(*scope);
    for (auto *scope : local_scopes) add_scope(*scope);
    // Bind the SELECT itself rather than a materialized WITH wrapper, whose
    // BoundStatement omits the expanded original projection expressions.
    // CTEs remain available lazily through the same lexical parent binders.
    auto input = probe.Copy();
    add_scope(*input);
    input->cte_map.map.clear();
    return binders.back()->Bind(*input);
}

bool IsSqlctxMeasureAggregate(const string &name) {
    if (!active_context) throw BinderException("Aggregate classification requires the originating context");
    EntryLookupInfo lookup(CatalogType::AGGREGATE_FUNCTION_ENTRY, QualifiedName(Identifier(name)));
    auto entry = Catalog::GetEntry(*active_context, lookup, OnEntryNotFound::RETURN_NULL);
    return entry && entry->type == CatalogType::AGGREGATE_FUNCTION_ENTRY;
}

namespace {
bool IsDistinctState(const ParsedExpression &expression) {
    if (expression.GetExpressionClass() != ExpressionClass::FUNCTION) return false;
    auto &function = expression.Cast<FunctionExpression>();
    return function.Distinct() && function.ExportState() && function.FunctionName() != "aggregate";
}

unique_ptr<ParsedExpression> LowerDistinctState(FunctionExpression &function) {
    // Native states intentionally retain sufficient statistics, not a global
    // distinct-value set. Deduplicate within this input group before exporting
    // the ordinary aggregate state, so combining shards sums their statistics.
    auto sql = function.ToString();
    string alias = "__sqlctx_distinct_state";
    while (sql.find(alias) != string::npos) alias += "_";
    vector<string> fields;
    auto aggregate = function.Copy();
    auto &ordinary = aggregate->Cast<FunctionExpression>();
    ordinary.DistinctMutable() = false;
    ordinary.FilterMutable().reset();
    ordinary.ClearAlias();
    auto &arguments = ordinary.GetArgumentsMutable();
    for (idx_t i = 0; i < arguments.size(); i++) {
        auto field = "v" + std::to_string(i);
        fields.push_back(field + " := " + function.GetArguments()[i].GetExpression().ToString());
        auto replacement = ParseSqlctxMeasureExpressions(alias + ".value." + field);
        arguments[i] = FunctionArgument(std::move(replacement[0]));
    }
    if (ordinary.OrderBy()) {
        for (auto &order : ordinary.OrderByMutable()->orders) {
            bool found = false;
            for (idx_t i = 0; i < function.GetArguments().size(); i++) {
                if (order.expression->Equals(function.GetArguments()[i].GetExpression())) {
                    order.expression = arguments[i].GetExpression().Copy();
                    found = true;
                    break;
                }
            }
            if (!found) throw BinderException("In a DISTINCT aggregate, ORDER BY expressions must appear in the argument list");
        }
    }
    string rows = "list(DISTINCT struct_pack(" + StringUtil::Join(fields, ", ") + "))";
    if (function.Filter()) rows += " FILTER (WHERE " + function.Filter()->ToString() + ")";
    auto rewritten = "(SELECT " + ordinary.ToString() + " FROM unnest(" + rows + ") " + alias + "(value))";
    auto parsed = ParseSqlctxMeasureExpressions(rewritten);
    parsed[0]->SetAlias(function.GetAlias());
    return std::move(parsed[0]);
}

string PayloadString(const FunctionExpression &function, idx_t index) {
    auto &args = function.GetArguments();
    if (index >= args.size() || args[index].GetExpression().GetExpressionClass() != ExpressionClass::CONSTANT) {
        throw BinderException("Invalid SQLCtx measure payload");
    }
    auto &literal = args[index].GetExpression().Cast<ConstantExpression>().GetLiteral();
    if (literal.kind != LiteralKind::STRING) throw BinderException("SQLCtx measure payload must contain strings");
    return literal.text;
}

unique_ptr<QueryNode> LowerWindowPayload(FunctionExpression &function, const ParserOptions &options) {
    idx_t cursor = 0;
    auto next = [&]() { return PayloadString(function, cursor++); };
    auto count = [&]() -> idx_t {
        auto value = next();
        if (value.empty() || value.find_first_not_of("0123456789") != string::npos) {
            throw BinderException("Invalid SQLCtx measure payload count");
        }
        auto result = std::stoull(value);
        if (result > function.GetArguments().size()) throw BinderException("Invalid SQLCtx measure payload size");
        return result;
    };
    auto scope_sql = next();
    // Argument ORDER BY decoration resolves correlated subquery columns before
    // the window plan is built, so it already needs the consumer's WITH scope.
    vector<unique_ptr<QueryNode>> call_ctes;
    if (active_ctes) for (auto &scope : *active_ctes) call_ctes.push_back(scope->Copy());
    Parser scope_parser(options);
    scope_parser.ParseQuery(scope_sql);
    if (scope_parser.statements.size() != 1 ||
        scope_parser.statements[0]->type != StatementType::SELECT_STATEMENT) {
        throw BinderException("Expected a SELECT window scope");
    }
    call_ctes.push_back(scope_parser.statements[0]->Cast<SelectStatement>().node->Copy());
    SqlctxMeasureCteBindScope call_scope(&call_ctes);
    vector<MeasureWindowSource> sources;
    auto source_count = count();
    for (idx_t i = 0; i < source_count; i++) {
        MeasureWindowSource source;
        source.key = next();
        source.relation_name = next();
        source.alias = next();
        source.clean_select_sql = next();
        auto dimension_count = count();
        for (idx_t j = 0; j < dimension_count; j++) {
            auto name = next();
            source.dimensions.emplace_back(std::move(name), next());
        }
        sources.push_back(std::move(source));
    }
    vector<MeasureWindowCall> calls;
    auto call_count = count();
    for (idx_t i = 0; i < call_count; i++) {
        MeasureWindowCall call;
        call.marker_name = next();
        call.source_key = next();
        auto measure_sql = next();
        auto decoration_sql = next();
        auto parsed = ParseSqlctxMeasureExpressions(decoration_sql, options);
        if (parsed.size() != 1 || parsed[0]->GetExpressionClass() != ExpressionClass::FUNCTION) {
            throw BinderException("Expected one native measure aggregate call");
        }
        // FILTER selects frame occurrences, while DISTINCT/argument ordering
        // decorate the defining aggregate leaves. Applying FILTER twice would
        // corrupt AT expansion and joined/grouped consumer predicates.
        auto &decoration = parsed[0]->Cast<FunctionExpression>();
        decoration.FilterMutable().reset();
        auto source = std::find_if(sources.begin(), sources.end(), [&](const MeasureWindowSource &candidate) {
            return candidate.key == call.source_key;
        });
        if (source == sources.end()) throw BinderException("Missing SQLCtx window source");
        call.expression_sql = DecorateSqlctxMeasureExpression(measure_sql, decoration.ToString(), source->dimensions,
                                                            {source->relation_name, source->alias}, options, true);
        auto modifier_count = count();
        for (idx_t j = 0; j < modifier_count; j++) {
            auto kind = next();
            WindowContextModifier modifier;
            if (kind == "ALL") modifier.type = WindowContextType::ALL;
            else if (kind == "ALL_GLOBAL") modifier.type = WindowContextType::ALL_GLOBAL;
            else if (kind == "SET") modifier.type = WindowContextType::SET;
            else if (kind == "SET_IN") modifier.type = WindowContextType::SET_IN;
            else if (kind == "WHERE") modifier.type = WindowContextType::WHERE;
            else if (kind == "VISIBLE") modifier.type = WindowContextType::VISIBLE;
            else throw BinderException("Unknown SQLCtx window context modifier");
            modifier.dimension = next();
            modifier.value = next();
            call.modifiers.push_back(std::move(modifier));
        }
        calls.push_back(std::move(call));
    }
    if (cursor != function.GetArguments().size()) throw BinderException("Trailing SQLCtx window payload");
    vector<string> visible_ctes, binding_ctes;
    if (auto scopes = CurrentSqlctxMeasureCtes()) {
        for (auto &scope : *scopes) {
            binding_ctes.push_back(scope->ToString());
            for (auto &entry : scope->cte_map.map) visible_ctes.push_back(entry.first.GetIdentifierName());
        }
    }
    // Lower model-specific decorations with the consumer CTEs in scope, then
    // use the same frame, choice and CURRENT semantics as direct measure SQL.
    vector<pair<string, string>> probe_sources;
    for (auto &source : sources) probe_sources.emplace_back(source.relation_name, source.clean_select_sql);
    SqlctxMeasureSourceBindScope source_scope(probe_sources, options);
    auto &query = *scope_parser.statements[0]->Cast<SelectStatement>().node;
    LowerSqlctxAggregateDecorations(*active_context, query);
    NativeYardstickBindScope binding(*active_context);
    auto rewritten = RewriteNativeMeasureWindows(query.ToString(), sources, calls, visible_ctes, binding_ctes,
                                                 options, active_sources);
    Parser parser(options);
    parser.ParseQuery(rewritten);
    if (parser.statements.size() != 1 || parser.statements[0]->type != StatementType::SELECT_STATEMENT) {
        throw BinderException("SQLCtx window lowering did not produce a SELECT");
    }
    return std::move(parser.statements[0]->Cast<SelectStatement>().node);
}

// Rust owns recomputation populations; this final AST pass supplies DuckDB's
// aggregate decorations and EXPORT_STATE, preserving its exact state types.
class DecorationLowerer {
public:
    void Query(QueryNode &node) {
        vector<unique_ptr<QueryNode>> ctes;
        if (active_ctes) for (auto &scope : *active_ctes) ctes.push_back(scope->Copy());
        ctes.push_back(node.Copy());
        SqlctxMeasureCteBindScope scope(&ctes);
        if (node.type == QueryNodeType::SELECT_NODE) {
            auto &select = node.Cast<SelectNode>();
            if (select.from_table && select.from_table->type == TableReferenceType::TABLE_FUNCTION) {
                auto &table = select.from_table->Cast<TableFunctionRef>();
                if (table.function->GetExpressionClass() == ExpressionClass::FUNCTION) {
                    auto &function = table.function->Cast<FunctionExpression>();
                    if (function.FunctionName() == "__sqlctx_measure_windows") {
                        auto options = SqlctxBuiltinParserOptions();
                        options.context = *active_context;
                        auto lowered = LowerWindowPayload(function, options);
                        auto statement = make_uniq<SelectStatement>();
                        statement->node = std::move(lowered);
                        select.from_table = make_uniq<SubqueryRef>(std::move(statement), Identifier("__sqlctx_window_result"));
                    }
                }
            }
        }
        for (auto &entry : node.cte_map.map) Query(*entry.second->query_node);
        ParsedExpressionIterator::EnumerateQueryNodeChildren(node,
            [&](unique_ptr<ParsedExpression> &expression) { Expression(expression); },
            [&](TableRef &table) {
                if (table.type == TableReferenceType::SUBQUERY) {
                    Query(*table.Cast<SubqueryRef>().subquery->node);
                }
            });
    }

    void Expression(unique_ptr<ParsedExpression> &expression) {
        if (!expression) return;
        if (IsDistinctState(*expression)) {
            expression = LowerDistinctState(expression->Cast<FunctionExpression>());
            return;
        }
        if (expression->GetExpressionClass() == ExpressionClass::SUBQUERY) {
            auto &subquery = expression->Cast<SubqueryExpression>();
            Query(*subquery.SubqueryMutable()->node);
        }
        if (expression->GetExpressionClass() == ExpressionClass::FUNCTION) {
            auto &function = expression->Cast<FunctionExpression>();
            if (function.FunctionName() == "__sqlctx_visible_join") {
                if (function.GetArguments().size() < 2) throw BinderException("Invalid joined visibility payload");
                vector<string> excluded;
                for (idx_t i = 2; i < function.GetArguments().size(); i++) excluded.push_back(PayloadString(function, i));
                auto options = SqlctxBuiltinParserOptions();
                options.context = *active_context;
                auto lowered = LowerSqlctxVisibleJoin(PayloadString(function, 0), PayloadString(function, 1), excluded, options);
                lowered->SetAlias(expression->GetAlias());
                expression = std::move(lowered);
                Expression(expression);
                return;
            }
            if (function.FunctionName() == "__sqlctx_decorated_measure") {
                auto &args = function.GetArguments();
                if (args.size() < 4 || (args.size() - 4) % 2) throw BinderException("Invalid measure decoration payload");
                auto text = [&](idx_t index) {
                    auto &arg = args[index].GetExpression();
                    if (arg.GetExpressionClass() != ExpressionClass::CONSTANT) {
                        throw BinderException("Measure decoration payload must contain string literals");
                    }
                    auto &literal = arg.Cast<ConstantExpression>().GetLiteral();
                    if (literal.kind != LiteralKind::STRING) {
                        throw BinderException("Measure decoration payload must contain string literals");
                    }
                    return literal.text;
                };
                vector<pair<string, string>> dimensions;
                for (idx_t i = 4; i < args.size(); i += 2) dimensions.emplace_back(text(i), text(i + 1));
                auto options = SqlctxBuiltinParserOptions();
                options.context = *active_context;
                auto sql = DecorateSqlctxMeasureExpression(text(0), text(1), dimensions, {text(2), text(3)}, options);
                auto parsed = ParseSqlctxMeasureExpressions(sql, options);
                parsed[0]->SetAlias(expression->GetAlias());
                expression = std::move(parsed[0]);
                Expression(expression);
                return;
            }
        }
        ParsedExpressionIterator::EnumerateChildren(*expression,
            [&](unique_ptr<ParsedExpression> &child) { Expression(child); });
    }
};
}

void LowerSqlctxAggregateDecorations(ClientContext &context, QueryNode &query) {
    SqlctxMeasureBindScope binding(context);
    DecorationLowerer().Query(query);
}

bool RequiresSqlctxAggregateLowering(QueryNode &query) {
    bool required = false;
    std::function<void(unique_ptr<ParsedExpression> &)> inspect;
    inspect = [&](unique_ptr<ParsedExpression> &expression) {
        if (!expression) return;
        required |= IsDistinctState(*expression);
        if (expression->GetExpressionClass() == ExpressionClass::FUNCTION) {
            required |= expression->Cast<FunctionExpression>().FunctionName() == "__sqlctx_visible_join";
        }
        if (expression->GetExpressionClass() == ExpressionClass::SUBQUERY) {
            required |= RequiresSqlctxAggregateLowering(*expression->Cast<SubqueryExpression>().Subquery()->node);
        }
        ParsedExpressionIterator::EnumerateChildren(*expression, inspect);
    };
    ParsedExpressionIterator::EnumerateQueryNodeChildren(query, inspect);
    return required;
}
} // namespace duckdb
#else
namespace duckdb {
void LowerSqlctxAggregateDecorations(ClientContext &, QueryNode &) { }
bool RequiresSqlctxAggregateLowering(QueryNode &) { return false; }
}
#endif
