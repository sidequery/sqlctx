#include "sqlctx_pivot.hpp"
#include "measures/frontend_peg.hpp"
#include "sqlctx_aggregate_decorations.hpp"
#include "sqlctx_measure_catalog.hpp"
#include "sqlctx_parser.hpp"
#include "sqlctx.h"

#if SQLCTX_GRAMMAR_EXTENSION
#include "duckdb/catalog/catalog.hpp"
#include "duckdb/catalog/entry_lookup_info.hpp"
#include "duckdb/parser/expression/columnref_expression.hpp"
#include "duckdb/parser/expression/function_expression.hpp"
#include "duckdb/parser/expression/star_expression.hpp"
#include "duckdb/parser/expression/subquery_expression.hpp"
#include "duckdb/parser/parsed_expression_iterator.hpp"
#include "duckdb/parser/query_node/cte_node.hpp"
#include "duckdb/parser/query_node/recursive_cte_node.hpp"
#include "duckdb/parser/query_node/set_operation_node.hpp"
#include "duckdb/parser/statement/select_statement.hpp"
#include "duckdb/parser/tableref/basetableref.hpp"
#include "duckdb/parser/tableref/joinref.hpp"
#include "duckdb/parser/tableref/pivotref.hpp"
#include "duckdb/parser/tableref/subqueryref.hpp"
#include "duckdb/parser/tableref/table_function_ref.hpp"
#include "duckdb/planner/bound_statement.hpp"
#include "duckdb/planner/logical_operator.hpp"

namespace duckdb {
namespace {
class PivotLowerer {
public:
    explicit PivotLowerer(const SqlctxCatalogSnapshot &snapshot) : snapshot(snapshot) {
        struct EntriesOwner {
            explicit EntriesOwner(SqlctxCatalogEntries entries) : entries(entries) {}
            ~EntriesOwner() { sqlctx_free_catalog_entries(entries); }
            EntriesOwner(const EntriesOwner &) = delete;
            EntriesOwner &operator=(const EntriesOwner &) = delete;
            SqlctxCatalogEntries entries;
        } owner(sqlctx_snapshot_catalog(snapshot.payload.c_str(), "metric", "", nullptr));
        if (owner.entries.error) {
            throw BinderException("sqlctx: %s", owner.entries.error);
        }
        for (idx_t i = 0; i < owner.entries.count; ++i) {
            auto &entry = owner.entries.entries[i];
            if (entry.model_name && entry.name) measures[entry.model_name].insert(entry.name);
        }
    }

    bool Query(QueryNode &query) {
        auto inherited_scopes = scopes.size();
        vector<unique_ptr<SelectNode>> declarations;
        bool changed = false;
        for (auto &entry : query.cte_map.map) {
            if (entry.second && entry.second->query_node) {
                changed |= Query(*entry.second->query_node);
                auto declaration = make_uniq<SelectNode>();
                declaration->cte_map.map.insert(entry.first, entry.second->Copy());
                scopes.push_back(declaration.get());
                declarations.push_back(std::move(declaration));
            }
        }
        if (query.type == QueryNodeType::SELECT_NODE) {
            auto &select = query.Cast<SelectNode>();
            if (select.from_table) changed |= Table(*select.from_table);
            for (auto &expr : select.select_list) if (expr) changed |= Expression(*expr);
            for (auto &expr : select.groups.group_expressions) if (expr) changed |= Expression(*expr);
            if (select.where_clause) changed |= Expression(*select.where_clause);
            if (select.having) changed |= Expression(*select.having);
            if (select.qualify) changed |= Expression(*select.qualify);
        } else if (query.type == QueryNodeType::SET_OPERATION_NODE) {
            for (auto &child : query.Cast<SetOperationNode>().children) {
                if (child) changed |= Query(*child);
            }
        } else if (query.type == QueryNodeType::RECURSIVE_CTE_NODE) {
            auto &recursive = query.Cast<RecursiveCTENode>();
            if (recursive.left) changed |= Query(*recursive.left);
            if (recursive.right) changed |= Query(*recursive.right);
        } else if (query.type == QueryNodeType::CTE_NODE) {
            auto &cte = query.Cast<CTENode>();
            if (cte.query) changed |= Query(*cte.query);
            if (cte.child) changed |= Query(*cte.child);
        }
        ParsedExpressionIterator::EnumerateQueryNodeModifiers(query, [&](unique_ptr<ParsedExpression> &expr) {
            if (expr) changed |= Expression(*expr);
        });
        scopes.resize(inherited_scopes);
        return changed;
    }

private:
    const SqlctxCatalogSnapshot &snapshot;
    case_insensitive_map_t<case_insensitive_set_t> measures;
    vector<QueryNode *> scopes;

    static bool IsQualifiedAggregate(const FunctionExpression &function) {
        auto *context = CurrentSqlctxMeasureContext();
        if (!context) return false;
        EntryLookupInfo lookup(CatalogType::AGGREGATE_FUNCTION_ENTRY, function.GetQualifiedName());
        auto entry = Catalog::GetEntry(*context, lookup, OnEntryNotFound::RETURN_NULL);
        return entry && entry->type == CatalogType::AGGREGATE_FUNCTION_ENTRY;
    }

    bool Expression(ParsedExpression &expr) {
        bool changed = false;
        if (expr.GetExpressionClass() == ExpressionClass::SUBQUERY) {
            auto &sub = expr.Cast<SubqueryExpression>();
            if (sub.GetChild()) changed |= Expression(*sub.GetChild());
            if (sub.SubqueryMutable() && sub.SubqueryMutable()->node) {
                changed |= Query(*sub.SubqueryMutable()->node);
            }
            return changed;
        }
        ParsedExpressionIterator::EnumerateChildren(expr, [&](ParsedExpression &child) {
            changed |= Expression(child);
        });
        return changed;
    }

    bool IsMeasure(const TableRef &source, const Identifier &column, idx_t scope_limit,
                   pair<string, Identifier> *origin = nullptr) {
        auto projection = [&](QueryNode &node, const vector<Identifier> &aliases, idx_t limit) {
            if (node.type != QueryNodeType::SELECT_NODE) return false;
            auto &select = node.Cast<SelectNode>();
            if (!select.from_table) return false;
            // Check explicit non-STAR projections first so a shadowing scalar alias
            // (e.g. SELECT *, 1 AS revenue) is never misclassified as a measure.
            for (idx_t i = 0; i < select.select_list.size(); ++i) {
                auto &expr = *select.select_list[i];
                if (expr.GetExpressionClass() == ExpressionClass::STAR) continue;
                auto name = i < aliases.size() ? aliases[i] : expr.GetName();
                if (name == column) {
                    if (expr.GetExpressionClass() == ExpressionClass::COLUMN_REF) {
                        return IsMeasure(*select.from_table, expr.Cast<ColumnRefExpression>().GetColumnName(), limit, origin);
                    }
                    return false;
                }
            }
            if (!aliases.empty()) return false;
            Identifier source_qualifier;
            if (!select.from_table->alias.empty()) {
                source_qualifier = select.from_table->alias;
            } else if (select.from_table->type == TableReferenceType::BASE_TABLE) {
                source_qualifier = select.from_table->Cast<BaseTableRef>().Table();
            }
            for (idx_t i = 0; i < select.select_list.size(); ++i) {
                auto &expr = *select.select_list[i];
                if (expr.GetExpressionClass() != ExpressionClass::STAR) continue;
                auto &star = expr.Cast<StarExpression>();
                if (star.IsColumns() || star.Expression()) continue;
                if (star.ExcludeList().count(QualifiedColumnName(Identifier(""), column)) ||
                    (!source_qualifier.empty() &&
                     star.ExcludeList().count(QualifiedColumnName(source_qualifier, column)))) {
                    continue;
                }
                auto replaced = star.ReplaceList().find(column);
                if (replaced != star.ReplaceList().end()) {
                    if (replaced->second && replaced->second->GetExpressionClass() == ExpressionClass::COLUMN_REF) {
                        return IsMeasure(*select.from_table,
                                         replaced->second->Cast<ColumnRefExpression>().GetColumnName(), limit, origin);
                    }
                    return false;
                }
                // Check STAR RENAME: if another column was renamed to `column`, resolve
                // that original column; if `column` itself was renamed away, skip it.
                bool renamed_away = false;
                for (auto &rename : star.RenameList()) {
                    if (rename.second == column) {
                        return IsMeasure(*select.from_table, rename.first.column, limit, origin);
                    }
                    if (rename.first.column == column && rename.second != column) {
                        renamed_away = true;
                    }
                }
                if (renamed_away) continue;
                if (IsMeasure(*select.from_table, column, limit, origin)) return true;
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
        if (table.type == TableReferenceType::SUBQUERY) {
            auto &sub = table.Cast<SubqueryRef>();
            return sub.subquery && sub.subquery->node && Query(*sub.subquery->node);
        }
        if (table.type == TableReferenceType::JOIN) {
            auto &join = table.Cast<JoinRef>();
            bool changed = join.left && Table(*join.left);
            if (join.right) changed |= Table(*join.right);
            if (join.condition) changed |= Expression(*join.condition);
            return changed;
        }
        if (table.type == TableReferenceType::TABLE_FUNCTION) {
            auto &fn = table.Cast<TableFunctionRef>();
            bool changed = fn.subquery && fn.subquery->node && Query(*fn.subquery->node);
            if (fn.function) changed |= Expression(*fn.function);
            return changed;
        }
        if (table.type != TableReferenceType::PIVOT) {
            bool changed = false;
            ParsedExpressionIterator::EnumerateTableRefChildren(table, [&](unique_ptr<ParsedExpression> &expr) {
                if (expr) changed |= Expression(*expr);
            });
            return changed;
        }
        auto &pivot = table.Cast<PivotRef>();
        bool changed = pivot.source && Table(*pivot.source);
        for (auto &aggregate : pivot.aggregates) if (aggregate) changed |= Expression(*aggregate);
        for (auto &column : pivot.pivots) {
            for (auto &expr : column.pivot_expressions) if (expr) changed |= Expression(*expr);
        }
        bool measure = false;
        // VisitExpressionClass stops at its first matching node. Measures can
        // occur below scalar arithmetic and AT function-shaped syntax nodes.
        std::function<void(const ParsedExpression &)> find_measure;
        find_measure = [&](const ParsedExpression &expr) {
            if (expr.GetExpressionClass() == ExpressionClass::FUNCTION) {
                auto &function = expr.Cast<FunctionExpression>();
                measure |= IsYardstickMeasureCall(function);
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
            auto original_alias = pivot.source->alias;
            auto input = make_uniq<SelectNode>();
            input->select_list.push_back(make_uniq<StarExpression>());
            input->from_table = pivot.source->Copy();
            CopyScopes(*input);
            auto query = make_uniq<SelectStatement>();
            query->node = CompileSqlctxPivotCells(*CurrentSqlctxMeasureContext(), std::move(input), snapshot);
            auto alias = original_alias.empty() ? Identifier("__sqlctx_pivot_input") : std::move(original_alias);
            pivot.source = make_uniq<SubqueryRef>(std::move(query), std::move(alias));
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
        auto original_alias = pivot.source->alias;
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
        bool has_export_state = false;
        std::function<void(const ParsedExpression &)> find_export_state;
        find_export_state = [&](const ParsedExpression &expr) {
            if (expr.GetExpressionClass() == ExpressionClass::FUNCTION &&
                expr.Cast<FunctionExpression>().ExportState()) {
                has_export_state = true;
            }
            ParsedExpressionIterator::EnumerateChildren(expr, find_export_state);
        };
        for (auto &expr : pivot.aggregates) if (expr) find_export_state(*expr);

        auto stage = make_uniq<SelectNode>();
        stage->from_table = pivot.source->Copy();
        if (stage->from_table->type == TableReferenceType::SUBQUERY && stage->from_table->alias.empty()) {
            stage->from_table->alias = Identifier(prefix + "input");
        }
        if (!has_export_state) {
            stage->modifiers.push_back(make_uniq<DistinctModifier>());
        }
        // Copy lexical CTE definitions into this independently compiled query.
        // Later scopes shadow earlier declarations, as they do in DuckDB.
        CopyScopes(*stage);
        vector<string> partitions;
        for (auto &group : pivot.groups) {
            stage->select_list.push_back(make_uniq<ColumnRefExpression>(group));
            if (has_export_state) {
                stage->groups.group_expressions.push_back(make_uniq<ColumnRefExpression>(group));
            }
            partitions.push_back(make_uniq<ColumnRefExpression>(group)->ToString());
        }
        idx_t key_index = 0;
        for (auto &column : pivot.pivots) {
            for (auto &expr : column.pivot_expressions) {
                auto key = Identifier(prefix + "key_" + to_string(key_index++));
                partitions.push_back(expr->ToString());
                if (has_export_state) {
                    stage->groups.group_expressions.push_back(expr->Copy());
                }
                auto projected = expr->Copy();
                projected->SetAlias(key);
                stage->select_list.push_back(std::move(projected));
                expr = make_uniq<ColumnRefExpression>(key);
            }
        }
        if (has_export_state) {
            // SelectNode::ToString renders GROUP BY through grouping_sets.
            GroupingSet keys;
            for (idx_t i = 0; i < stage->groups.group_expressions.size(); ++i) {
                keys.insert(ProjectionIndex(i));
            }
            stage->groups.grouping_sets.push_back(std::move(keys));
        }
        auto window = partitions.empty() ? " OVER ()" :
            " OVER (PARTITION BY " + StringUtil::Join(partitions, ", ") + ")";
        auto options = SqlctxContextParserOptions(*CurrentSqlctxMeasureContext());
        std::function<void(unique_ptr<ParsedExpression> &)> rewrite_aggregates;
        rewrite_aggregates = [&](unique_ptr<ParsedExpression> &expr) {
            if (expr->GetExpressionClass() == ExpressionClass::FUNCTION) {
                auto &function = expr->Cast<FunctionExpression>();
                auto name = function.FunctionName().GetIdentifierName();
                bool measure = IsYardstickMeasureCall(function);
                // AT is a parser node, not a registered aggregate. Its operand
                // becomes the window; the modifier stays outside that window.
                if (measure || (name != "__sqlctx_at" && IsQualifiedAggregate(function))) {
                    if (measure) {
                        auto &arg = function.GetArgumentsMutable()[0].GetExpressionMutable();
                        pair<string, Identifier> origin;
                        if (arg->GetExpressionClass() == ExpressionClass::COLUMN_REF &&
                            IsMeasure(*pivot.source, arg->Cast<ColumnRefExpression>().GetColumnName(), scopes.size(), &origin)) {
                            arg = make_uniq<ColumnRefExpression>(origin.second, Identifier(origin.first));
                        }
                    }
                    if (!has_export_state) {
                        auto parsed = ParseSqlctxMeasureExpressions(expr->ToString() + window, options);
                        expr = std::move(parsed[0]);
                    }
                    return;
                }
            }
            ParsedExpressionIterator::EnumerateChildren(*expr, rewrite_aggregates);
        };
        for (idx_t i = 0; i < pivot.aggregates.size(); ++i) {
            auto &expr = pivot.aggregates[i];
            bool named = expr->HasAlias() || pivot.aggregates.size() > 1;
            auto alias = expr->HasAlias() ? expr->GetAlias() : Identifier(expr->ToString());
            auto value = Identifier(prefix + "value_" + to_string(i));
            auto projected = expr->Copy();
            projected->ClearAlias();
            rewrite_aggregates(projected);
            if (has_export_state) {
                projected->SetAlias(value);
                stage->select_list.push_back(std::move(projected));
            } else {
                vector<unique_ptr<ParsedExpression>> cell_arguments;
                cell_arguments.push_back(std::move(projected));
                auto cell = make_uniq<FunctionExpression>(Identifier("__sqlctx_pivot_cell"), std::move(cell_arguments));
                cell->SetAlias(value);
                stage->select_list.push_back(std::move(cell));
            }
            vector<unique_ptr<ParsedExpression>> arguments;
            arguments.push_back(make_uniq<ColumnRefExpression>(value));
            expr = make_uniq<FunctionExpression>(
                QualifiedName(Identifier("system"), Identifier("main"), Identifier("first")), std::move(arguments));
            if (named) expr->SetAlias(alias);
        }
        auto query = make_uniq<SelectStatement>();
        query->node = CompileSqlctxPivotCells(*CurrentSqlctxMeasureContext(), std::move(stage), snapshot);
        auto alias = original_alias.empty() ? Identifier(prefix + "cells") : std::move(original_alias);
        pivot.source = make_uniq<SubqueryRef>(std::move(query), std::move(alias));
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
