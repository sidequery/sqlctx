#pragma once

#include "sqlctx_parser.hpp"

#if SQLCTX_GRAMMAR_EXTENSION
#include "duckdb/parser/expression/constant_expression.hpp"
#include "duckdb/parser/expression/function_expression.hpp"

namespace duckdb {

// A native syntax node, never an executable SQL function. DuckDB inserts the
// preceding expression as the first argument when processing an indirection.
// Modifier expressions remain ordinary children so catalog qualification and
// nested query traversal reach them before the shared compiler consumes SQL.
class SqlctxAtExpression final : public FunctionExpression {
public:
    SqlctxAtExpression(string layout, vector<unique_ptr<ParsedExpression>> modifiers)
        : FunctionExpression("__sqlctx_at", vector<unique_ptr<ParsedExpression>> {}), modifier_count(modifiers.size()) {
        GetArgumentsMutable().emplace_back(ConstantExpression::String(std::move(layout)));
        for (auto &modifier : modifiers) GetArgumentsMutable().emplace_back(std::move(modifier));
    }

    string ToString() const override {
        auto &arguments = GetArguments();
        if (arguments.size() != modifier_count + 2) throw InternalException("SQLCtx AT has no operand");
        auto &layout = arguments[1].GetExpression().Cast<ConstantExpression>().GetLiteral().text;
        string modifiers;
        idx_t start = 0;
        for (idx_t index = 0; index < modifier_count; ++index) {
            auto slot = layout.find('\x1f', start);
            if (slot == string::npos) throw InternalException("SQLCtx AT modifier layout is incomplete");
            modifiers += layout.substr(start, slot - start) + arguments[index + 2].GetExpression().ToString();
            start = slot + 1;
        }
        modifiers += layout.substr(start);
        return "(" + arguments[0].GetExpression().ToString() + ") AT (" + modifiers + ")";
    }

    unique_ptr<ParsedExpression> Copy() const override {
        auto &arguments = GetArguments();
        bool has_operand = arguments.size() == modifier_count + 2;
        idx_t layout_index = has_operand ? 1 : 0;
        auto &layout = arguments[layout_index].GetExpression().Cast<ConstantExpression>().GetLiteral().text;
        vector<unique_ptr<ParsedExpression>> modifiers;
        for (idx_t index = layout_index + 1; index < arguments.size(); ++index) {
            modifiers.push_back(arguments[index].GetExpression().Copy());
        }
        auto result = make_uniq<SqlctxAtExpression>(layout, std::move(modifiers));
        if (has_operand) {
            result->GetArgumentsMutable().insert(result->GetArgumentsMutable().begin(), arguments[0].Copy());
        }
        result->CopyBase(*this);
        return std::move(result);
    }
private:
    idx_t modifier_count;
};

} // namespace duckdb
#endif
