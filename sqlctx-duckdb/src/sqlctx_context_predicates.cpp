// Predicate projection adapted from sidequery/yardstick (MIT), revision
// 2b1318402b6be22b6417de5c83523f4b558c621f, src/yardstick_parser_ffi.cpp.
#include "sqlctx_aggregate_decorations.hpp"
#if SQLCTX_GRAMMAR_EXTENSION
#include "duckdb/catalog/catalog.hpp"
#include "duckdb/catalog/catalog_entry/scalar_function_catalog_entry.hpp"
#include "duckdb/common/string_util.hpp"
#include "duckdb/parser/expression/columnref_expression.hpp"
#include "duckdb/parser/expression/conjunction_expression.hpp"
#include "duckdb/parser/expression/constant_expression.hpp"
#include "duckdb/parser/expression/function_expression.hpp"
#include "duckdb/parser/expression/operator_expression.hpp"
#include "duckdb/parser/expression/star_expression.hpp"
#include "duckdb/parser/expression/subquery_expression.hpp"
#include "duckdb/parser/parsed_expression_iterator.hpp"
#include "duckdb/parser/query_node/select_node.hpp"
#include "duckdb/parser/statement/select_statement.hpp"
#include "duckdb/parser/tableref/basetableref.hpp"
#include "duckdb/parser/tableref/joinref.hpp"
#include "duckdb/planner/bound_statement.hpp"
#include "duckdb/planner/logical_operator.hpp"
namespace duckdb {
// De Morgan, distributivity, idempotence, and absorption hold for SQL's
// three-valued AND/OR/NOT. Normalize before separating dimension predicates so
// equivalent NOT and factorable OR forms retain the same independent filters.
static unique_ptr<ParsedExpression> ContextNegationNormalForm(const ParsedExpression &expression, bool negate = false) {
    auto type = expression.GetExpressionType();
    if (type == ExpressionType::OPERATOR_NOT) {
        auto &children = expression.Cast<OperatorExpression>().GetChildren();
        if (children.size() == 1) return ContextNegationNormalForm(*children[0], !negate);
    }
    if (type == ExpressionType::CONJUNCTION_AND || type == ExpressionType::CONJUNCTION_OR) {
        if (negate) type = type == ExpressionType::CONJUNCTION_AND
            ? ExpressionType::CONJUNCTION_OR : ExpressionType::CONJUNCTION_AND;
        vector<unique_ptr<ParsedExpression>> children;
        for (auto &child : expression.Cast<ConjunctionExpression>().GetChildren()) {
            children.push_back(ContextNegationNormalForm(*child, negate));
        }
        return make_uniq<ConjunctionExpression>(type, std::move(children));
    }
    auto result = expression.Copy();
    if (!negate) return result;
    return make_uniq<OperatorExpression>(ExpressionType::OPERATOR_NOT, std::move(result));
}

using ContextClause = vector<unique_ptr<ParsedExpression>>;
using ContextConjunction = vector<ContextClause>;

bool SqlctxContextExpressionCanRepeat(const ParsedExpression &expression) {
    if (expression.GetExpressionClass() == ExpressionClass::SUBQUERY) return false;
    if (expression.GetExpressionClass() == ExpressionClass::FUNCTION) {
#if SQLCTX_GRAMMAR_EXTENSION
        auto *context = CurrentSqlctxMeasureContext();
        if (!context) return false;
        try {
            auto &function = expression.Cast<FunctionExpression>();
            auto entry = Catalog::GetEntry<ScalarFunctionCatalogEntry>(
                *context, function.GetQualifiedName(), OnEntryNotFound::RETURN_NULL);
            if (!entry || entry->functions.functions.empty()) return false;
            for (auto &overload : entry->functions.functions) {
                if (overload->GetStability() == FunctionStability::VOLATILE) return false;
            }
        } catch (const std::exception &) {
            return false; // No catalog proof permits no evaluation-changing rewrite.
        }
#else
        return false; // No bind context, so no catalog proof that the call is stable.
#endif
    }
    bool repeatable = true;
    ParsedExpressionIterator::EnumerateChildren(expression, [&](const ParsedExpression &child) {
        repeatable &= SqlctxContextExpressionCanRepeat(child);
    });
    return repeatable;
}

static ContextConjunction ContextConjunctiveNormalForm(const ParsedExpression &expression) {
    constexpr idx_t MAX_CONTEXT_CLAUSES = 128;
    auto type = expression.GetExpressionType();
    if (type != ExpressionType::CONJUNCTION_AND && type != ExpressionType::CONJUNCTION_OR) {
        ContextClause clause;
        clause.push_back(expression.Copy());
        ContextConjunction result;
        result.push_back(std::move(clause));
        return result;
    }
    ContextConjunction result;
    for (auto &child : expression.Cast<ConjunctionExpression>().GetChildren()) {
        auto next = ContextConjunctiveNormalForm(*child);
        if (result.empty()) {
            result = std::move(next);
        } else if (type == ExpressionType::CONJUNCTION_AND) {
            for (auto &clause : next) result.push_back(std::move(clause));
        } else {
            if (next.size() > MAX_CONTEXT_CLAUSES / result.size()) {
                throw ParserException("AT dimension replacement requires a simpler predicate; use an explicit AT WHERE predicate");
            }
            ContextConjunction product;
            for (auto &left : result) {
                for (auto &right : next) {
                    ContextClause clause;
                    for (auto &atom : left) clause.push_back(atom->Copy());
                    for (auto &atom : right) clause.push_back(atom->Copy());
                    product.push_back(std::move(clause));
                }
            }
            result = std::move(product);
        }
        if (result.size() > MAX_CONTEXT_CLAUSES) {
            throw ParserException("AT dimension replacement requires a simpler predicate; use an explicit AT WHERE predicate");
        }
    }
    return result;
}

static unique_ptr<ParsedExpression> ContextDimensionReference(const ParsedExpression &expression,
                                                             const string &source_alias) {
    auto result = expression.Copy();
    ParsedExpressionIterator::VisitExpressionClassMutable(*result, ExpressionClass::COLUMN_REF,
        [&](ParsedExpression &column) {
            auto &names = column.Cast<ColumnRefExpression>().ColumnNamesMutable();
            if (names.size() == 1) {
                names.insert(names.begin(), Identifier("_inner"));
            } else if (names.size() >= 2 && StringUtil::CIEquals(names[0].GetIdentifierName(), source_alias)) {
                names[0] = Identifier("_inner");
            }
        });
    return result;
}

static bool SubqueryBodyReferencesSource(const QueryNode &node, const string &source_alias) {
    bool referenced = false;
    std::function<void(const ParsedExpression &)> inspect_expr;
    inspect_expr = [&](const ParsedExpression &expr) {
        if (referenced) return;
        if (expr.GetExpressionClass() == ExpressionClass::COLUMN_REF) {
            auto &names = expr.Cast<ColumnRefExpression>().ColumnNames();
            if (names.size() >= 2 &&
                (StringUtil::CIEquals(names[0].GetIdentifierName(), source_alias) ||
                 StringUtil::CIEquals(names[0].GetIdentifierName(), "_inner"))) {
                referenced = true;
                return;
            }
        } else if (expr.GetExpressionClass() == ExpressionClass::SUBQUERY) {
            auto &sub = expr.Cast<SubqueryExpression>();
            if (sub.GetChild()) inspect_expr(*sub.GetChild());
            if (sub.Subquery() && sub.Subquery()->node) {
                referenced |= SubqueryBodyReferencesSource(*sub.Subquery()->node, source_alias);
            }
            return;
        }
        ParsedExpressionIterator::EnumerateChildren(expr, inspect_expr);
    };
    auto copy = node.Copy();
    ParsedExpressionIterator::EnumerateQueryNodeChildren(*copy,
        [&](unique_ptr<ParsedExpression> &expr) {
            if (expr) inspect_expr(*expr);
        });
    return referenced;
}

static bool ContextReferencesDimension(const ParsedExpression &expression,
                                       const vector<unique_ptr<ParsedExpression>> &dimensions,
                                       const string &source_alias) {
    auto canonical = ContextDimensionReference(expression, source_alias);
    for (auto &dimension : dimensions) {
        if (canonical->Equals(*dimension)) return true;
    }
    if (expression.GetExpressionClass() == ExpressionClass::SUBQUERY) {
        auto &subquery = expression.Cast<SubqueryExpression>();
        if (subquery.GetChild() && ContextReferencesDimension(*subquery.GetChild(), dimensions, source_alias)) {
            return true;
        }
        if (subquery.Subquery() && subquery.Subquery()->node &&
            SubqueryBodyReferencesSource(*subquery.Subquery()->node, source_alias)) {
            // Check whether a correlated subquery body explicitly references an excluded source dimension.
            bool correlated_dim = false;
            auto copy = subquery.Subquery()->node->Copy();
            ParsedExpressionIterator::EnumerateQueryNodeChildren(*copy,
                [&](unique_ptr<ParsedExpression> &expr) {
                    if (!expr || correlated_dim) return;
                    ParsedExpressionIterator::VisitExpressionClass(*expr, ExpressionClass::COLUMN_REF,
                        [&](const ParsedExpression &col) {
                            auto &names = col.Cast<ColumnRefExpression>().ColumnNames();
                            if (names.size() >= 2 &&
                                (StringUtil::CIEquals(names[0].GetIdentifierName(), source_alias) ||
                                 StringUtil::CIEquals(names[0].GetIdentifierName(), "_inner"))) {
                                auto canon = ContextDimensionReference(col, source_alias);
                                for (auto &dim : dimensions) correlated_dim |= canon->Equals(*dim);
                            }
                        });
                });
            return correlated_dim;
        }
        return false;
    }
    bool found = false;
    ParsedExpressionIterator::EnumerateChildren(expression, [&](const ParsedExpression &child) {
        found |= ContextReferencesDimension(child, dimensions, source_alias);
    });
    return found;
}

static void DropContextDimensions(unique_ptr<ParsedExpression> &expression,
                                  const vector<unique_ptr<ParsedExpression>> &excluded,
                                  const string &source_alias = string(),
                                  bool preserve_join_edges = false) {
    if (!expression || excluded.empty()) return;
    // Unrelated subtrees are already valid context terms. Keep their original
    // shape and repeated evaluations, including separate volatile OR calls.
    if (!ContextReferencesDimension(*expression, excluded, source_alias)) return;
    if (!SqlctxContextExpressionCanRepeat(*expression)) {
        if (expression->GetExpressionType() == ExpressionType::CONJUNCTION_AND) {
            ParsedExpressionIterator::EnumerateChildren(*expression, [&](unique_ptr<ParsedExpression> &child) {
                DropContextDimensions(child, excluded, source_alias, preserve_join_edges);
            });
            return;
        }
        bool boolean_reassociation = false;
        ParsedExpressionIterator::VisitExpressionClass(*expression, ExpressionClass::CONJUNCTION,
            [&](const ParsedExpression &) { boolean_reassociation = true; });
        if (boolean_reassociation) {
            throw ParserException("AT dimension replacement cannot safely normalize a volatile or unproven predicate; "
                                  "use an explicit AT WHERE predicate");
        }
    }
    auto normalized = ContextNegationNormalForm(*expression);
    auto clauses = ContextConjunctiveNormalForm(*normalized);
    // Deduplicate disjuncts, then absorb clauses containing a smaller clause.
    // For example (year=A AND region=N) OR (year=B AND region=N)
    // reduces to (year=A OR year=B) AND region=N before removing year.
    for (auto &clause : clauses) {
        for (idx_t i = 0; i < clause.size(); i++) {
            for (idx_t j = i + 1; j < clause.size();) {
                if (clause[i]->Equals(*clause[j])) clause.erase(clause.begin() + j);
                else j++;
            }
        }
    }
    vector<bool> absorbed(clauses.size(), false);
    for (idx_t i = 0; i < clauses.size(); i++) {
        for (idx_t j = 0; j < clauses.size(); j++) {
            if (i == j || clauses[i].size() > clauses[j].size() ||
                (clauses[i].size() == clauses[j].size() && i > j)) continue;
            bool subset = true;
            for (auto &atom : clauses[i]) {
                bool present = false;
                for (auto &candidate : clauses[j]) present |= atom->Equals(*candidate);
                subset &= present;
            }
            if (subset) absorbed[j] = true;
        }
    }
    std::function<void(const ParsedExpression &, bool &, bool &, bool &)> dependencies;
    dependencies = [&](const ParsedExpression &term, bool &overridden, bool &other, bool &foreign_dimension) {
        if (preserve_join_edges && term.GetExpressionClass() == ExpressionClass::COLUMN_REF) {
            auto &names = term.Cast<ColumnRefExpression>().ColumnNames();
            foreign_dimension |= names.size() > 1 &&
                !StringUtil::CIEquals(names[0].GetIdentifierName(), source_alias) &&
                !StringUtil::CIEquals(names[0].GetIdentifierName(), "_inner");
        }
        auto canonical = ContextDimensionReference(term, source_alias);
        for (auto &dimension : excluded) {
            if (canonical->Equals(*dimension)) {
                overridden = true;
                return;
            }
        }
        if (term.GetExpressionClass() == ExpressionClass::COLUMN_REF) {
            other = true;
            return;
        }
        if (term.GetExpressionClass() == ExpressionClass::SUBQUERY) {
            auto &subquery = term.Cast<SubqueryExpression>();
            if (subquery.GetChild()) {
                dependencies(*subquery.GetChild(), overridden, other, foreign_dimension);
            }
            if (subquery.Subquery() && subquery.Subquery()->node &&
                SubqueryBodyReferencesSource(*subquery.Subquery()->node, source_alias)) {
                overridden |= ContextReferencesDimension(term, excluded, source_alias);
                other = true;
            } else if (!subquery.GetChild()) {
                other = true;
            }
            return;
        }
        ParsedExpressionIterator::EnumerateChildren(term, [&](const ParsedExpression &child) {
            dependencies(child, overridden, other, foreign_dimension);
        });
    };
    vector<unique_ptr<ParsedExpression>> remaining;
    for (idx_t i = 0; i < clauses.size(); i++) {
        if (absorbed[i]) continue;
        bool overridden = false, other = false;
        for (auto &atom : clauses[i]) {
            bool atom_overridden = false, atom_other = false, foreign_dimension = false;
            dependencies(*atom, atom_overridden, atom_other, foreign_dimension);
            // WHERE can supply the same join edge as ON. A call-level
            // foreign FILTER still needs that edge after SET or ALL.
            if (foreign_dimension) {
                atom_overridden = false;
                atom_other = true;
            } else if (atom_overridden && atom_other && atom->GetExpressionClass() == ExpressionClass::COMPARISON) {
                // A join equality such as source.year = allowed.year constrains
                // the source year using an external value. It is a year term;
                // the external operand is not another source dimension. Reject
                // mixed comparisons involving subqueries or 3+ part struct paths
                // on the source relation.
                bool other_source_dimension = false;
                ParsedExpressionIterator::VisitExpressionClass(*atom, ExpressionClass::SUBQUERY,
                    [&](const ParsedExpression &) { other_source_dimension = true; });
                ParsedExpressionIterator::VisitExpressionClass(*atom, ExpressionClass::COLUMN_REF,
                    [&](const ParsedExpression &column) {
                        auto canonical = ContextDimensionReference(column, source_alias);
                        bool removed = false;
                        for (auto &dimension : excluded) removed |= canonical->Equals(*dimension);
                        if (removed) return;
                        auto &names = column.Cast<ColumnRefExpression>().ColumnNames();
                        other_source_dimension |= names.size() == 1 ||
                            (names.size() >= 2 &&
                             (StringUtil::CIEquals(names[0].GetIdentifierName(), source_alias) ||
                              StringUtil::CIEquals(names[0].GetIdentifierName(), "_inner")));
                    });
                if (!other_source_dimension) atom_other = false;
            }
            overridden |= atom_overridden;
            other |= atom_other;
        }
        if (overridden && other) {
            throw ParserException("AT dimension replacement cannot separate a mixed VISIBLE predicate; "
                                  "use an explicit AT WHERE predicate");
        }
        if (overridden) continue;
        if (clauses[i].size() == 1) remaining.push_back(std::move(clauses[i][0]));
        else remaining.push_back(make_uniq<ConjunctionExpression>(ExpressionType::CONJUNCTION_OR, std::move(clauses[i])));
    }
    if (remaining.empty()) expression = ConstantExpression::Boolean(true);
    else if (remaining.size() == 1) expression = std::move(remaining[0]);
    else expression = make_uniq<ConjunctionExpression>(ExpressionType::CONJUNCTION_AND, std::move(remaining));
}

#if SQLCTX_GRAMMAR_EXTENSION
unique_ptr<ParsedExpression> LowerSqlctxVisibleJoin(const string &source_alias, const string &query_sql,
                                                  const vector<string> &excluded_dimensions,
                                                  const ParserOptions &options) {
    auto parsed = ParseSqlctxMeasureExpressions("EXISTS (" + query_sql + ")", options);
    if (parsed.size() != 1 || parsed[0]->GetExpressionClass() != ExpressionClass::SUBQUERY) {
        throw ParserException("Expected a joined visibility SELECT");
    }
    auto &query = *parsed[0]->Cast<SubqueryExpression>().SubqueryMutable()->node;
    if (query.type != QueryNodeType::SELECT_NODE) throw ParserException("Expected a joined visibility SELECT");
    auto &select = query.Cast<SelectNode>();
    vector<unique_ptr<ParsedExpression>> excluded;
    for (auto &sql : excluded_dimensions) {
        auto dimensions = ParseSqlctxMeasureExpressions(sql, options);
        if (dimensions.size() != 1) throw ParserException("Expected one excluded context dimension");
        excluded.push_back(ContextDimensionReference(*dimensions[0], source_alias));
    }
    // Joining does not itself restrict a measure's population. Preserve its
    // source rows, then apply the consumer's WHERE against the joined values.
    bool has_join = false;
    std::function<bool(TableRef &)> preserve_source = [&](TableRef &table) {
        if (table.type != TableReferenceType::JOIN) {
            if (!table.alias.empty()) return StringUtil::CIEquals(table.alias.GetIdentifierName(), source_alias);
            return table.type == TableReferenceType::BASE_TABLE &&
                StringUtil::CIEquals(table.Cast<BaseTableRef>().Table().GetIdentifierName(), source_alias);
        }
        has_join = true;
        auto &join = table.Cast<JoinRef>();
        bool left = preserve_source(*join.left);
        bool right = !left && preserve_source(*join.right);
        if (!left && !right) return false;
        if (join.ref_type == JoinRefType::CROSS) {
            join.ref_type = JoinRefType::REGULAR;
            join.type = JoinType::INNER;
            join.condition = ConstantExpression::Boolean(true);
        }
        if (join.type == JoinType::INNER &&
            (join.ref_type == JoinRefType::REGULAR || join.ref_type == JoinRefType::NATURAL)) {
            join.type = left ? JoinType::LEFT : JoinType::RIGHT;
        }
        return true;
    };
    if (select.from_table) preserve_source(*select.from_table);
    DropContextDimensions(select.where_clause, excluded, source_alias, has_join);
    auto probe_columns = [](TableRef &table) -> vector<Identifier> {
        auto probe = make_uniq<SelectNode>();
        probe->select_list.push_back(make_uniq<StarExpression>());
        probe->from_table = table.Copy();
        return BindSqlctxMeasureProbe(*probe).names;
    };
    std::function<void(TableRef &)> prune_joins = [&](TableRef &table) {
        if (table.type != TableReferenceType::JOIN) return;
        auto &join = table.Cast<JoinRef>();
        if (join.ref_type == JoinRefType::NATURAL && !excluded.empty()) {
            if (!CurrentSqlctxMeasureContext()) {
                throw ParserException("AT dimension replacement on NATURAL JOIN requires bind context");
            }
            auto left_cols = probe_columns(*join.left);
            auto right_cols = probe_columns(*join.right);
            case_insensitive_set_t right_set;
            for (auto &col : right_cols) right_set.insert(col.GetIdentifierName());
            vector<Identifier> kept_using;
            bool removed_natural = false;
            for (auto &col : left_cols) {
                if (!right_set.count(col.GetIdentifierName())) continue;
                auto column = make_uniq<ColumnRefExpression>(col);
                auto canonical = ContextDimensionReference(*column, source_alias);
                bool removed = false;
                for (auto &dimension : excluded) removed |= canonical->Equals(*dimension);
                if (removed) removed_natural = true;
                else kept_using.push_back(col);
            }
            if (removed_natural) {
                join.ref_type = JoinRefType::REGULAR;
                join.using_columns = std::move(kept_using);
                if (join.using_columns.empty() && !join.condition) {
                    join.condition = ConstantExpression::Boolean(true);
                }
            }
        }
        DropContextDimensions(join.condition, excluded, source_alias);
        bool removed_using = false;
        for (idx_t i = 0; i < join.using_columns.size();) {
            auto column = make_uniq<ColumnRefExpression>(join.using_columns[i]);
            auto canonical = ContextDimensionReference(*column, source_alias);
            bool removed = false;
            for (auto &dimension : excluded) removed |= canonical->Equals(*dimension);
            if (removed) {
                join.using_columns.erase(join.using_columns.begin() + i);
                removed_using = true;
            } else i++;
        }
        if (removed_using && join.using_columns.empty() && !join.condition) {
            join.condition = ConstantExpression::Boolean(true);
        }
        prune_joins(*join.left);
        prune_joins(*join.right);
    };
    if (select.from_table) prune_joins(*select.from_table);
    return std::move(parsed[0]);
}
#endif

} // namespace duckdb
#endif
