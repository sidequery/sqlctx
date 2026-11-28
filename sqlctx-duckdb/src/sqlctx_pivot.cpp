#include "sqlctx_pivot.hpp"
#include "sqlctx_aggregate_decorations.hpp"
#include "sqlctx_measure_catalog.hpp"
#include "sqlctx.h"

#if SQLCTX_GRAMMAR_EXTENSION
#include "duckdb/parser/expression/columnref_expression.hpp"
#include "duckdb/parser/expression/function_expression.hpp"
#include "duckdb/parser/expression/star_expression.hpp"
#include "duckdb/parser/expression/subquery_expression.hpp"
#include "duckdb/parser/parsed_expression_iterator.hpp"
#include "duckdb/parser/query_node/set_operation_node.hpp"
#include "duckdb/parser/statement/select_statement.hpp"
#include "duckdb/parser/tableref/basetableref.hpp"
#include "duckdb/parser/tableref/joinref.hpp"
#include "duckdb/parser/tableref/pivotref.hpp"
#include "duckdb/parser/tableref/subqueryref.hpp"
#include "duckdb/planner/bound_statement.hpp"
#include "duckdb/planner/logical_operator.hpp"

namespace duckdb {
namespace {
class PivotLowerer {
public:
    explicit PivotLowerer(const SqlctxCatalogSnapshot &snapshot) : snapshot(snapshot) {
        auto entries = sqlctx_snapshot_catalog(snapshot.payload.c_str(), "metric", "", nullptr);
        if (entries.error) {
            string error(entries.error);
            sqlctx_free_catalog_entries(entries);
            throw BinderException("sqlctx: %s", error);
        }
        for (idx_t i = 0; i < entries.count; ++i) {
            auto &entry = entries.entries[i];
            if (entry.model_name && entry.name) measures[entry.model_name].insert(entry.name);
        }
        sqlctx_free_catalog_entries(entries);
    }

    bool Query(QueryNode &query) {
        auto inherited_scopes = scopes.size();
        vector<unique_ptr<SelectNode>> declarations;
        bool changed = false;
        for (auto &entry : query.cte_map.map) {
            changed |= Query(*entry.second->query_node);
            auto declaration = make_uniq<SelectNode>();
            declaration->cte_map.map.insert(entry.first, entry.second->Copy());
            scopes.push_back(declaration.get());
            declarations.push_back(std::move(declaration));
        }
        if (query.type == QueryNodeType::SELECT_NODE) {
            auto &select = query.Cast<SelectNode>();
            if (select.from_table) changed |= Table(*select.from_table);
        } else if (query.type == QueryNodeType::SET_OPERATION_NODE) {
            for (auto &child : query.Cast<SetOperationNode>().children) changed |= Query(*child);
        }
        scopes.resize(inherited_scopes);
        return changed;
    }

private:
    const SqlctxCatalogSnapshot &snapshot;
    case_insensitive_map_t<case_insensitive_set_t> measures;
    vector<QueryNode *> scopes;

    bool IsMeasure(const TableRef &source, const Identifier &column, idx_t scope_limit,
                   pair<string, Identifier> *origin = nullptr) {
        auto projection = [&](QueryNode &node, const vector<Identifier> &aliases, idx_t limit) {
            if (node.type != QueryNodeType::SELECT_NODE) return false;
            auto &select = node.Cast<SelectNode>();
            if (!select.from_table) return false;
            for (idx_t i = 0; i < select.select_list.size(); ++i) {
                auto &expr = *select.select_list[i];
                if (aliases.empty() && expr.GetExpressionClass() == ExpressionClass::STAR) {
                    if (IsMeasure(*select.from_table, column, limit, origin)) return true;
                }
                auto name = i < aliases.size() ? aliases[i] : expr.GetName();
                if (name == column && expr.GetExpressionClass() == ExpressionClass::COLUMN_REF) {
                    return IsMeasure(*select.from_table, expr.Cast<ColumnRefExpression>().GetColumnName(), limit, origin);
                }
            }
            return false;
        };
        if (source.type == TableReferenceType::SUBQUERY) {
            return projection(*source.Cast<SubqueryRef>().subquery->node, source.column_name_alias, scope_limit);
        }
        if (source.type != TableReferenceType::BASE_TABLE) return false;
        auto &base = source.Cast<BaseTableRef>();
        if (base.GetQualifiedName().Schema().empty()) {
            for (idx_t i = scope_limit; i > 0; --i) {
                auto found = scopes[i - 1]->cte_map.map.find(base.Table());
                if (found != scopes[i - 1]->cte_map.map.end()) {
                    return projection(*found->second->query_node, found->second->aliases, i - 1);
                }
            }
        }
        auto relation = make_uniq<BaseTableRef>();
        relation->SetQualifiedName(base.GetQualifiedName());
        auto key = ResolveSqlctxCatalogModel(*CurrentSqlctxMeasureContext(), snapshot, relation->ToString());
        auto found = measures.find(key);
        bool measure = found != measures.end() && found->second.count(column.GetIdentifierName());
        if (measure && origin) *origin = {key, column};
        return measure;
    }

    bool Table(TableRef &table) {
        if (table.type == TableReferenceType::SUBQUERY) return Query(*table.Cast<SubqueryRef>().subquery->node);
        if (table.type == TableReferenceType::JOIN) {
            auto &join = table.Cast<JoinRef>();
            bool changed = Table(*join.left);
            return Table(*join.right) || changed;
        }
        if (table.type != TableReferenceType::PIVOT) return false;
        auto &pivot = table.Cast<PivotRef>();
        bool changed = Table(*pivot.source);
        bool measure = false;
        // VisitExpressionClass stops at its first matching node. Measures can
        // occur below scalar arithmetic and AT function-shaped syntax nodes.
        std::function<void(const ParsedExpression &)> find_measure;
        find_measure = [&](const ParsedExpression &expr) {
            if (expr.GetExpressionClass() == ExpressionClass::FUNCTION) {
                auto &function = expr.Cast<FunctionExpression>();
                measure |= function.FunctionName() == "aggregate" && function.GetArguments().size() == 1;
            }
            ParsedExpressionIterator::EnumerateChildren(expr, find_measure);
        };
        for (auto &aggregate : pivot.aggregates) find_measure(*aggregate);
        if (!measure) {
            // An ordinary PIVOT may consume an explicitly evaluated measure
            // query. Compile that input before DuckDB binds SUM/FIRST over it.
            auto inspect = [&](unique_ptr<ParsedExpression> &expr) { find_measure(*expr); };
            ParsedExpressionIterator::EnumerateTableRefChildren(*pivot.source, inspect);
            for (auto *scope : scopes) ParsedExpressionIterator::EnumerateQueryNodeChildren(*scope, inspect);
            if (!measure) return changed;
            auto input = make_uniq<SelectNode>();
            input->select_list.push_back(make_uniq<StarExpression>());
            input->from_table = pivot.source->Copy();
            CopyScopes(*input);
            auto query = make_uniq<SelectStatement>();
            query->node = CompileSqlctxPivotCells(*CurrentSqlctxMeasureContext(), std::move(input), snapshot);
            pivot.source = make_uniq<SubqueryRef>(std::move(query), Identifier("__sqlctx_pivot_input"));
            return true;
        }
        Stage(pivot);
        return true;
    }

    void CopyScopes(QueryNode &query) {
        for (auto *scope : scopes) {
            for (auto &entry : scope->cte_map.map) {
                auto found = query.cte_map.map.find(entry.first);
                if (found == query.cte_map.map.end()) query.cte_map.map.insert(entry.first, entry.second->Copy());
                else found->second = entry.second->Copy();
            }
        }
    }

    void Stage(PivotRef &pivot) {
        auto probe = make_uniq<SelectNode>();
        probe->from_table = pivot.source->Copy();
        probe->select_list.push_back(make_uniq<StarExpression>());
        auto bound = BindSqlctxMeasureProbe(*probe, scopes);
        string prefix = "__sqlctx_pivot_";
        for (auto &name : bound.names) {
            while (StringUtil::StartsWith(name.GetIdentifierName(), prefix)) prefix += "_";
        }
        case_insensitive_set_t consumed;
        auto consume = [&](const ParsedExpression &expr) {
            ParsedExpressionIterator::VisitExpressionClass(expr, ExpressionClass::COLUMN_REF,
                [&](const ParsedExpression &child) {
                    consumed.insert(child.Cast<ColumnRefExpression>().GetColumnName().GetIdentifierName());
                });
        };
        for (auto &column : pivot.pivots) for (auto &expr : column.pivot_expressions) consume(*expr);
        for (auto &expr : pivot.aggregates) consume(*expr);
        if (pivot.groups.empty()) {
            for (auto &name : bound.names) {
                if (!consumed.count(name.GetIdentifierName()) && !IsMeasure(*pivot.source, name, scopes.size())) {
                    pivot.groups.push_back(name);
                }
            }
        }
        auto stage = make_uniq<SelectNode>();
        stage->from_table = pivot.source->Copy();
        if (stage->from_table->type == TableReferenceType::SUBQUERY && stage->from_table->alias.empty()) {
            stage->from_table->alias = Identifier(prefix + "input");
        }
        stage->modifiers.push_back(make_uniq<DistinctModifier>());
        // Copy lexical CTE definitions into this independently compiled query.
        // Later scopes shadow earlier declarations, as they do in DuckDB.
        CopyScopes(*stage);
        vector<string> partitions;
        for (auto &group : pivot.groups) {
            stage->select_list.push_back(make_uniq<ColumnRefExpression>(group));
            partitions.push_back(make_uniq<ColumnRefExpression>(group)->ToString());
        }
        idx_t key_index = 0;
        for (auto &column : pivot.pivots) {
            for (auto &expr : column.pivot_expressions) {
                auto key = Identifier(prefix + "key_" + to_string(key_index++));
                partitions.push_back(expr->ToString());
                auto projected = expr->Copy();
                projected->SetAlias(key);
                stage->select_list.push_back(std::move(projected));
                expr = make_uniq<ColumnRefExpression>(key);
            }
        }
        auto window = partitions.empty() ? " OVER ()" :
            " OVER (PARTITION BY " + StringUtil::Join(partitions, ", ") + ")";
        std::function<void(unique_ptr<ParsedExpression> &)> window_aggregates;
        window_aggregates = [&](unique_ptr<ParsedExpression> &expr) {
            if (expr->GetExpressionClass() == ExpressionClass::FUNCTION) {
                auto &function = expr->Cast<FunctionExpression>();
                auto name = function.FunctionName().GetIdentifierName();
                bool measure = StringUtil::CIEquals(name, "aggregate") && function.GetArguments().size() == 1;
                // AT is a parser node, not a registered aggregate. Its operand
                // becomes the window; the modifier stays outside that window.
                if (measure || (name != "__sqlctx_at" && IsSqlctxMeasureAggregate(name))) {
                    if (measure) {
                        auto &arg = function.GetArgumentsMutable()[0].GetExpressionMutable();
                        pair<string, Identifier> origin;
                        if (arg->GetExpressionClass() == ExpressionClass::COLUMN_REF &&
                            IsMeasure(*pivot.source, arg->Cast<ColumnRefExpression>().GetColumnName(), scopes.size(), &origin)) {
                            arg = make_uniq<ColumnRefExpression>(origin.second, Identifier(origin.first));
                        }
                    }
                    auto parsed = ParseSqlctxMeasureExpressions(expr->ToString() + window);
                    expr = std::move(parsed[0]);
                    return;
                }
            }
            ParsedExpressionIterator::EnumerateChildren(*expr, window_aggregates);
        };
        for (idx_t i = 0; i < pivot.aggregates.size(); ++i) {
            auto &expr = pivot.aggregates[i];
            bool named = expr->HasAlias() || pivot.aggregates.size() > 1;
            auto alias = expr->HasAlias() ? expr->GetAlias() : Identifier(expr->ToString());
            auto value = Identifier(prefix + "value_" + to_string(i));
            auto projected = expr->Copy();
            projected->ClearAlias();
            window_aggregates(projected);
            vector<unique_ptr<ParsedExpression>> cell_arguments;
            cell_arguments.push_back(std::move(projected));
            auto cell = make_uniq<FunctionExpression>(Identifier("__sqlctx_pivot_cell"), std::move(cell_arguments));
            cell->SetAlias(value);
            stage->select_list.push_back(std::move(cell));
            vector<unique_ptr<ParsedExpression>> arguments;
            arguments.push_back(make_uniq<ColumnRefExpression>(value));
            expr = make_uniq<FunctionExpression>(Identifier("first"), std::move(arguments));
            if (named) expr->SetAlias(alias);
        }
        auto query = make_uniq<SelectStatement>();
        query->node = CompileSqlctxPivotCells(*CurrentSqlctxMeasureContext(), std::move(stage), snapshot);
        pivot.source = make_uniq<SubqueryRef>(std::move(query), Identifier(prefix + "cells"));
    }
};
}

bool LowerSqlctxMeasurePivots(ClientContext &context, QueryNode &query, const SqlctxCatalogSnapshot &snapshot) {
    SqlctxMeasureBindScope scope(context);
    return PivotLowerer(snapshot).Query(query);
}
}
#else
namespace duckdb {
bool LowerSqlctxMeasurePivots(ClientContext &, QueryNode &, const SqlctxCatalogSnapshot &) { return false; }
}
#endif
