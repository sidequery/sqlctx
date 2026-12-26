#pragma once

#include "frontend_peg.hpp"

#if SQLCTX_GRAMMAR_EXTENSION
#include "definition_store.hpp"
#include "sqlctx_measure_catalog.hpp"
#include "duckdb/catalog/catalog.hpp"
#include "duckdb/catalog/catalog_entry/view_catalog_entry.hpp"
#include "duckdb/catalog/entry_lookup_info.hpp"
#include "duckdb/parser/expression/columnref_expression.hpp"
#include "duckdb/parser/expression/function_expression.hpp"
#include "duckdb/parser/expression/window_expression.hpp"
#include "duckdb/parser/parsed_expression_iterator.hpp"
#include "duckdb/parser/query_node/select_node.hpp"
#include "duckdb/parser/statement/select_statement.hpp"
#include "duckdb/parser/tableref/basetableref.hpp"

namespace duckdb {
namespace measure_outputs {

inline SelectNode *Projection(SQLStatement &statement) {
    if (statement.type != StatementType::SELECT_STATEMENT) return nullptr;
    auto &select_stmt = statement.Cast<SelectStatement>();
    if (!select_stmt.node) return nullptr;
    auto &node = *select_stmt.node;
    return node.type == QueryNodeType::SELECT_NODE ? &node.Cast<SelectNode>() : nullptr;
}

inline string MeasureName(const ParsedExpression &expression) {
    const ParsedExpression *argument;
    if (expression.GetExpressionClass() == ExpressionClass::FUNCTION) {
        auto &call = expression.Cast<FunctionExpression>();
        if (call.GetArguments().size() != 1) return {};
        argument = &call.GetArguments()[0].GetExpression();
        if (call.FunctionName() == "__yardstick_at") return MeasureName(*argument);
        if (!IsYardstickMeasureCall(call)) return {};
    } else if (expression.GetExpressionClass() == ExpressionClass::WINDOW) {
        auto &call = expression.Cast<WindowExpression>();
        if (!IsYardstickMeasureCall(call)) return {};
        argument = &call.GetArguments()[0].GetExpression();
    } else {
        return {};
    }
    if (argument->GetExpressionClass() != ExpressionClass::COLUMN_REF) return {};
    return argument->Cast<ColumnRefExpression>().GetColumnName().GetIdentifierName();
}

// Keep explicit names, including names appearing later in the SELECT list.
// Rewriting a measure replaces its expression with a scalar subquery or a
// window helper, neither of which is a useful public column name.
inline vector<pair<idx_t, string>> OutputNames(SelectNode &input, SelectNode *output,
                                              const unordered_set<const ParsedExpression *> &implicit = {}) {
    case_insensitive_set_t reserved;
    vector<pair<idx_t, string>> unnamed;
    for (idx_t i = 0; i < input.select_list.size(); ++i) {
        auto &expr = *input.select_list[i];
        auto name = expr.HasAlias() ? string() : MeasureName(expr);
        if (!expr.HasAlias() && implicit.count(&expr)) name = expr.GetName().GetIdentifierName();
        if (!name.empty() && (!output || !expr.Equals(*output->select_list[i]))) {
            unnamed.emplace_back(i, std::move(name));
        } else if (expr.HasAlias() || expr.GetExpressionClass() == ExpressionClass::COLUMN_REF) {
            reserved.insert(expr.GetName().GetIdentifierName());
        }
    }
    for (auto &field : unnamed) {
        auto name = field.second;
        idx_t suffix = 2;
        while (!reserved.insert(name).second) name = field.second + "_" + to_string(suffix++);
        field.second = std::move(name);
    }
    return unnamed;
}

} // namespace measure_outputs

inline void ApplyMeasureOutputs(ClientContext &, SQLStatement &original, SQLStatement &lowered) {
    auto input = measure_outputs::Projection(original);
    auto output = measure_outputs::Projection(lowered);
    if (!input || !output || input->select_list.size() != output->select_list.size()) return;
    for (auto &field : measure_outputs::OutputNames(*input, output)) {
        output->select_list[field.first]->SetAlias(Identifier(field.second));
    }
}

// A direct catalog view gives us the complete public field list. Derived
// relations and joins have their own scopes, resolved by native lowering.
inline void NormalizeMeasureDimensions(ClientContext &context, string &sql, SQLStatement &original,
                                       const NativeAllDimensions &dimensions) {
    // Check qualified column references even without an AT modifier.
    auto select = measure_outputs::Projection(original);
    if (!select || !select->from_table || select->from_table->type != TableReferenceType::BASE_TABLE) return;
    auto &base = select->from_table->Cast<BaseTableRef>();
    auto &name = base.GetQualifiedName();
    if (name.Schema().empty() && select->cte_map.map.contains(name.Name())) return;
    auto entry = Catalog::GetEntry(context, EntryLookupInfo(CatalogType::TABLE_ENTRY, name),
                                   OnEntryNotFound::RETURN_NULL);
    if (!entry || !SqlctxIsNativeMeasureView(*entry)) return;
    auto &view = entry->Cast<ViewCatalogEntry>();
    auto columns = view.GetColumnInfo();
    if (!columns) return;
    auto source = YardstickStoredRelationName(base);
    if (source.empty()) source = base.Table().GetIdentifierName();
    vector<string> fields, available;
    case_insensitive_set_t known;
    for (idx_t i = 0; i < columns->names.size(); ++i) {
        auto &column = i < view.aliases.size() ? view.aliases[i] : columns->names[i];
        auto &field = i < base.column_name_alias.size() ? base.column_name_alias[i] : column;
        fields.push_back(field.GetIdentifierName());
        if (yardstick_is_measure_column(source.c_str(), column.c_str())) continue;
        available.push_back(fields.back());
        known.insert(fields.back());
    }
    auto &qualifier = base.alias.empty() ? base.Table() : base.alias;
    auto validate_qualified = [&](const ColumnRefExpression &ref) {
        auto &parts = ref.ColumnNames();
        if (parts.size() != 2 || parts.front() != qualifier) return;
        auto &field = parts.back().GetIdentifierName();
        for (auto &name : fields) if (StringUtil::CIEquals(name, field)) return;
        auto close = StringUtil::TopNLevenshtein(fields, field, 3);
        auto hint = close.empty() ? string() : " Did you mean " + StringUtil::Join(close, ", ") + "?";
        throw BinderException("sqlctx: measure view %s has no field '%s'.%s Fields: %s",
                              base.Table().GetIdentifierName(), field, hint, StringUtil::Join(fields, ", "));
    };
    for (auto &expr : select->select_list) {
        if (expr->GetExpressionClass() == ExpressionClass::COLUMN_REF) {
            validate_qualified(expr->Cast<ColumnRefExpression>());
        }
    }
    if (dimensions.empty()) return;
    case_insensitive_map_t<const ParsedExpression *> alias_exprs;
    for (auto &expr : select->select_list) {
        if (expr->HasAlias() && !expr->IsWindow() && !expr->HasSubquery() &&
            measure_outputs::MeasureName(*expr).empty()) {
            alias_exprs.emplace(expr->GetAlias().GetIdentifierName(), expr.get());
        }
    }
    auto expand_alias_expr = [&](const string &alias_name) -> string {
        case_insensitive_set_t visiting;
        std::function<unique_ptr<ParsedExpression>(const ParsedExpression &)> expand_node =
            [&](const ParsedExpression &node) -> unique_ptr<ParsedExpression> {
            if (node.GetExpressionClass() == ExpressionClass::SUBQUERY ||
                node.GetExpressionClass() == ExpressionClass::LAMBDA) {
                auto copy = node.Copy();
                copy->ClearAlias();
                return copy;
            }
            if (node.GetExpressionClass() == ExpressionClass::COLUMN_REF) {
                auto &col_parts = node.Cast<ColumnRefExpression>().ColumnNames();
                if (col_parts.size() == 1) {
                    auto &col_name = col_parts.front().GetIdentifierName();
                    if (!known.count(col_name) && !visiting.count(col_name)) {
                        auto it = alias_exprs.find(col_name);
                        if (it != alias_exprs.end()) {
                            visiting.insert(col_name);
                            auto expanded = expand_node(*it->second);
                            visiting.erase(col_name);
                            return expanded;
                        }
                    }
                }
                auto copy = node.Copy();
                copy->ClearAlias();
                return copy;
            }
            auto copy = node.Copy();
            copy->ClearAlias();
            ParsedExpressionIterator::EnumerateChildren(*copy, [&](unique_ptr<ParsedExpression> &child) {
                if (child) child = expand_node(*child);
            });
            return copy;
        };
        auto it = alias_exprs.find(alias_name);
        if (it == alias_exprs.end()) return {};
        visiting.insert(alias_name);
        auto expanded = expand_node(*it->second);
        visiting.erase(alias_name);
        if (!expanded) return {};
        expanded->ClearAlias();
        auto rendered = expanded->ToString();
        auto cls = expanded->GetExpressionClass();
        if (cls == ExpressionClass::COLUMN_REF || cls == ExpressionClass::CONSTANT) {
            return rendered;
        }
        return "(" + rendered + ")";
    };
    vector<pair<QueryLocation, string>> edits;
    std::function<void(const ParsedExpression &)> validate = [&](const ParsedExpression &expr) {
        if (expr.GetExpressionClass() == ExpressionClass::SUBQUERY ||
            expr.GetExpressionClass() == ExpressionClass::LAMBDA) return;
        if (expr.GetExpressionClass() != ExpressionClass::COLUMN_REF) {
            ParsedExpressionIterator::EnumerateChildren(expr, validate);
            return;
        }
        auto &parts = expr.Cast<ColumnRefExpression>().ColumnNames();
        if (parts.empty()) return;
        auto &field = parts.back().GetIdentifierName();
        if (known.count(field)) return;
        if (parts.size() == 1) {
            if (alias_exprs.count(field)) {
                auto location = expr.GetQueryLocation();
                if (location.IsValid() && location.End() <= sql.size()) {
                    edits.emplace_back(location, expand_alias_expr(field));
                }
                return;
            }
        } else if (parts.size() == 2 && parts[0] == qualifier) {
            validate_qualified(expr.Cast<ColumnRefExpression>());
        } else {
            return;
        }
        throw BinderException("Unknown dimension '%s' in AT ALL. Available dimensions: %s", field,
                              available.empty() ? "(none)" : StringUtil::Join(available, ", "));
    };
    std::function<void(const ParsedExpression &)> visit = [&](const ParsedExpression &expr) {
        if (expr.GetExpressionClass() == ExpressionClass::SUBQUERY) return;
        auto found = dimensions.find(&expr);
        if (found != dimensions.end()) {
            for (auto &target : found->second) validate(*target);
        }
        ParsedExpressionIterator::EnumerateChildren(expr, visit);
    };
    for (auto &expr : select->select_list) visit(*expr);
    if (select->having) visit(*select->having);
    if (select->qualify) visit(*select->qualify);
    ParsedExpressionIterator::EnumerateQueryNodeModifiers(*select, [&](unique_ptr<ParsedExpression> &expr) {
        visit(*expr);
    });
    std::sort(edits.begin(), edits.end(), [](auto &a, auto &b) { return a.first.Start() > b.first.Start(); });
    idx_t last_start = sql.size() + 1;
    for (auto &edit : edits) {
        if (edit.first.End() <= last_start && edit.first.End() <= sql.size()) {
            sql.replace(edit.first.Start(), edit.first.length, edit.second);
            last_start = edit.first.Start();
        }
    }
}

} // namespace duckdb
#endif
