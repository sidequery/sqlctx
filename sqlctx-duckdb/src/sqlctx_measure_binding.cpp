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
#include "duckdb/parser/query_node/cte_node.hpp"
#include "duckdb/parser/query_node/recursive_cte_node.hpp"
#include "duckdb/parser/query_node/select_node.hpp"
#include "duckdb/parser/query_node/set_operation_node.hpp"
#include "duckdb/parser/tableref/joinref.hpp"
#include "duckdb/parser/tableref/pivotref.hpp"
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

SqlctxMeasureBindScope::SqlctxMeasureBindScope(ClientContext &context)
    : previous(active_context), previous_ctes(active_ctes), previous_sources(active_sources) {
    active_context = &context;
    // Isolate reentrant binds so an inner bind never inherits the outer query's CTE/source scopes.
    active_ctes = nullptr;
    active_sources = nullptr;
}
SqlctxMeasureBindScope::~SqlctxMeasureBindScope() {
    active_context = previous;
    active_ctes = previous_ctes;
    active_sources = previous_sources;
}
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

ParserOptions ActiveMeasureParserOptions() {
    auto options = SqlctxBuiltinParserOptions();
    if (active_context) options.context = *active_context;
    return options;
}

unique_ptr<ParsedExpression> LowerDistinctState(FunctionExpression &function, const ParserOptions &options) {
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
    bool has_row_arg = false;
    for (idx_t i = 0; i < arguments.size(); i++) {
        if (!arguments[i].HasName() &&
            arguments[i].GetExpression().GetExpressionClass() != ExpressionClass::CONSTANT) {
            has_row_arg = true;
            break;
        }
    }
    for (idx_t i = 0; i < arguments.size(); i++) {
        // Keep named parameters and auxiliary constant parameters (e.g. the
        // quantile fraction in quantile_disc(DISTINCT x, 0.5)) outside the
        // struct_pack so DuckDB still sees compile-time constants and names.
        if (arguments[i].HasName()) continue;
        if (has_row_arg && arguments[i].GetExpression().GetExpressionClass() == ExpressionClass::CONSTANT) continue;
        auto field = "v" + std::to_string(i);
        fields.push_back(field + " := " + function.GetArguments()[i].GetExpression().ToString());
        auto replacement = ParseSqlctxMeasureExpressions(alias + ".value." + field, options);
        arguments[i].GetExpressionMutable() = std::move(replacement[0]);
    }
    if (fields.empty() && !arguments.empty()) {
        auto field = "v0";
        fields.push_back(string(field) + " := " + function.GetArguments()[0].GetExpression().ToString());
        auto replacement = ParseSqlctxMeasureExpressions(alias + ".value." + field, options);
        arguments[0].GetExpressionMutable() = std::move(replacement[0]);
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
    string rows = "system.main.list(DISTINCT system.main.struct_pack(" + StringUtil::Join(fields, ", ") + "))";
    if (function.Filter()) rows += " FILTER (WHERE " + function.Filter()->ToString() + ")";
    auto rewritten = "(SELECT " + ordinary.ToString() + " FROM system.main.unnest(" + rows + ") " + alias + "(value))";
    auto parsed = ParseSqlctxMeasureExpressions(rewritten, options);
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

class DecorationLowerer;
unique_ptr<QueryNode> LowerWindowPayload(FunctionExpression &function, const ParserOptions &options);

// Rust owns recomputation populations; this final AST pass supplies DuckDB's
// aggregate decorations and EXPORT_STATE, preserving its exact state types.
class DecorationLowerer {
public:
    void Query(QueryNode &node) {
        vector<unique_ptr<QueryNode>> ctes;
        if (active_ctes) for (auto &scope : *active_ctes) ctes.push_back(scope->Copy());
        // Lower CTEs incrementally before snapshotting them into active_ctes so
        // later CTEs and the main body never probe unlowered placeholder calls.
        for (auto &entry : node.cte_map.map) {
            SqlctxMeasureCteBindScope cte_scope(&ctes);
            if (entry.second && entry.second->query_node) {
                Query(*entry.second->query_node);
                auto holder = make_uniq<SelectNode>();
                holder->cte_map.map.insert(entry.first, entry.second->Copy());
                ctes.push_back(std::move(holder));
            }
        }
        SqlctxMeasureCteBindScope scope(&ctes);
        if (node.type == QueryNodeType::SET_OPERATION_NODE) {
            for (auto &child : node.Cast<SetOperationNode>().children) {
                if (child) Query(*child);
            }
        } else if (node.type == QueryNodeType::RECURSIVE_CTE_NODE) {
            auto &recursive = node.Cast<RecursiveCTENode>();
            if (recursive.left) Query(*recursive.left);
            if (recursive.right) Query(*recursive.right);
        } else if (node.type == QueryNodeType::CTE_NODE) {
            auto &cte = node.Cast<CTENode>();
            if (cte.query) Query(*cte.query);
            if (cte.child) Query(*cte.child);
        } else if (node.type == QueryNodeType::SELECT_NODE) {
            auto &select = node.Cast<SelectNode>();
            if (select.from_table) Table(select.from_table);
            for (auto &expr : select.select_list) Expression(expr);
            for (auto &expr : select.groups.group_expressions) Expression(expr);
            Expression(select.where_clause);
            Expression(select.having);
            Expression(select.qualify);
        }
        ParsedExpressionIterator::EnumerateQueryNodeModifiers(node,
            [&](unique_ptr<ParsedExpression> &expression) { Expression(expression); });
    }

    void Table(unique_ptr<TableRef> &ref) {
        if (!ref) return;
        if (ref->type == TableReferenceType::TABLE_FUNCTION) {
            auto &table = ref->Cast<TableFunctionRef>();
            if (table.function && table.function->GetExpressionClass() == ExpressionClass::FUNCTION) {
                auto &function = table.function->Cast<FunctionExpression>();
                if (function.FunctionName() == "__sqlctx_measure_windows") {
                    auto options = ActiveMeasureParserOptions();
                    auto lowered = LowerWindowPayload(function, options);
                    auto statement = make_uniq<SelectStatement>();
                    statement->node = std::move(lowered);
                    auto alias = ref->alias.empty() ? Identifier("__sqlctx_window_result") : ref->alias;
                    auto replacement = make_uniq<SubqueryRef>(std::move(statement), std::move(alias));
                    replacement->column_name_alias = std::move(table.column_name_alias);
                    ref = std::move(replacement);
                    return;
                }
            }
            if (table.subquery && table.subquery->node) Query(*table.subquery->node);
            if (table.function) Expression(table.function);
            return;
        }
        if (ref->type == TableReferenceType::SUBQUERY) {
            auto &subquery = ref->Cast<SubqueryRef>();
            if (subquery.subquery && subquery.subquery->node) Query(*subquery.subquery->node);
            return;
        }
        if (ref->type == TableReferenceType::JOIN) {
            auto &join = ref->Cast<JoinRef>();
            Table(join.left);
            Table(join.right);
            if (join.condition) Expression(join.condition);
            return;
        }
        if (ref->type == TableReferenceType::PIVOT) {
            auto &pivot = ref->Cast<PivotRef>();
            Table(pivot.source);
            ParsedExpressionIterator::EnumerateTableRefChildren(*ref,
                [&](unique_ptr<ParsedExpression> &expr) { Expression(expr); });
            return;
        }
        ParsedExpressionIterator::EnumerateTableRefChildren(*ref,
            [&](unique_ptr<ParsedExpression> &expr) { Expression(expr); });
    }

    void Expression(unique_ptr<ParsedExpression> &expression) {
        if (!expression) return;
        if (expression->GetExpressionClass() == ExpressionClass::SUBQUERY) {
            auto &subquery = expression->Cast<SubqueryExpression>();
            if (subquery.SubqueryMutable() && subquery.SubqueryMutable()->node) {
                Query(*subquery.SubqueryMutable()->node);
            }
        }
        if (expression->GetExpressionClass() == ExpressionClass::FUNCTION) {
            auto &function = expression->Cast<FunctionExpression>();
            if (function.FunctionName() == "__sqlctx_visible_join") {
                if (function.GetArguments().size() < 2) throw BinderException("Invalid joined visibility payload");
                vector<string> excluded;
                for (idx_t i = 2; i < function.GetArguments().size(); i++) excluded.push_back(PayloadString(function, i));
                auto options = ActiveMeasureParserOptions();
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
                auto options = ActiveMeasureParserOptions();
                auto sql = DecorateSqlctxMeasureExpression(text(0), text(1), dimensions, {text(2), text(3)}, options);
                auto parsed = ParseSqlctxMeasureExpressions(sql, options);
                parsed[0]->SetAlias(expression->GetAlias());
                expression = std::move(parsed[0]);
                Expression(expression);
                return;
            }
        }
        // Lower children before LowerDistinctState so nested placeholders (e.g.
        // __sqlctx_visible_join inside FILTER or arguments) are lowered first.
        ParsedExpressionIterator::EnumerateChildren(*expression,
            [&](unique_ptr<ParsedExpression> &child) { Expression(child); });
        if (IsDistinctState(*expression)) {
            expression = LowerDistinctState(expression->Cast<FunctionExpression>(), ActiveMeasureParserOptions());
        }
    }
};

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
    DecorationLowerer().Query(query);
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
}

void LowerSqlctxAggregateDecorations(ClientContext &context, QueryNode &query) {
    SqlctxMeasureBindScope binding(context);
    DecorationLowerer().Query(query);
}

bool RequiresSqlctxAggregateLowering(QueryNode &query) {
    bool required = false;
    std::function<void(unique_ptr<ParsedExpression> &)> inspect;
    std::function<void(QueryNode &)> inspect_query;
    std::function<void(TableRef &)> inspect_table;
    inspect = [&](unique_ptr<ParsedExpression> &expression) {
        if (!expression || required) return;
        required |= IsDistinctState(*expression);
        if (expression->GetExpressionClass() == ExpressionClass::FUNCTION) {
            auto &name = expression->Cast<FunctionExpression>().FunctionName();
            required |= name == "__sqlctx_visible_join" || name == "__sqlctx_decorated_measure" ||
                        name == "__sqlctx_measure_windows";
        }
        if (expression->GetExpressionClass() == ExpressionClass::SUBQUERY) {
            auto &sub = expression->Cast<SubqueryExpression>().Subquery();
            if (sub && sub->node) inspect_query(*sub->node);
        }
        if (!required) ParsedExpressionIterator::EnumerateChildren(*expression, inspect);
    };
    inspect_table = [&](TableRef &table) {
        if (required) return;
        if (table.type == TableReferenceType::TABLE_FUNCTION) {
            auto &fn = table.Cast<TableFunctionRef>();
            if (fn.function) inspect(fn.function);
            if (fn.subquery && fn.subquery->node) inspect_query(*fn.subquery->node);
        } else if (table.type == TableReferenceType::SUBQUERY) {
            auto &sub = table.Cast<SubqueryRef>();
            if (sub.subquery && sub.subquery->node) inspect_query(*sub.subquery->node);
        } else if (table.type == TableReferenceType::JOIN) {
            auto &join = table.Cast<JoinRef>();
            if (join.left) inspect_table(*join.left);
            if (join.right) inspect_table(*join.right);
            if (join.condition) inspect(join.condition);
        } else if (table.type == TableReferenceType::PIVOT) {
            auto &pivot = table.Cast<PivotRef>();
            if (pivot.source) inspect_table(*pivot.source);
            ParsedExpressionIterator::EnumerateTableRefChildren(table, inspect);
        } else {
            ParsedExpressionIterator::EnumerateTableRefChildren(table, inspect);
        }
    };
    inspect_query = [&](QueryNode &node) {
        if (required) return;
        for (auto &entry : node.cte_map.map) {
            if (entry.second && entry.second->query_node) inspect_query(*entry.second->query_node);
        }
        ParsedExpressionIterator::EnumerateQueryNodeChildren(node, inspect, inspect_table);
    };
    inspect_query(query);
    return required;
}
} // namespace duckdb
#else
namespace duckdb {
void LowerSqlctxAggregateDecorations(ClientContext &, QueryNode &) { }
bool RequiresSqlctxAggregateLowering(QueryNode &) { return false; }
}
#endif
