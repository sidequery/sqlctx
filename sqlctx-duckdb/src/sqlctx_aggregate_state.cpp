// Aggregate state encoding from sidequery/yardstick, MIT. See measures/README.md.
#include "sqlctx_aggregate_state.hpp"
#include "measures/yardstick_parser_compat.hpp"

#if SQLCTX_GRAMMAR_EXTENSION
#include "duckdb/common/exception.hpp"
#include "duckdb/common/extension_type_info.hpp"
#include "duckdb/common/string_util.hpp"
#include "duckdb/execution/expression_executor.hpp"
#include "duckdb/function/function_binder.hpp"
#include "duckdb/function/scalar_function.hpp"
#include "duckdb/main/extension/extension_loader.hpp"
#include "duckdb/parser/expression/columnref_expression.hpp"
#include "duckdb/parser/parser.hpp"
#include "duckdb/parser/parsed_data/create_scalar_function_info.hpp"
#include "duckdb/planner/binder.hpp"
#include "duckdb/planner/expression/bound_case_expression.hpp"
#include "duckdb/planner/expression/bound_cast_expression.hpp"
#include "duckdb/planner/expression/bound_constant_expression.hpp"
#include "duckdb/planner/expression/bound_function_expression.hpp"
#include "duckdb/planner/expression/bound_operator_expression.hpp"
#include "duckdb/planner/expression/bound_reference_expression.hpp"
#include "duckdb/planner/expression_binder/constant_binder.hpp"

namespace duckdb {
namespace {

constexpr const char *LEGACY_STATE_PREFIX = "yardstick_state_v1:";
constexpr const char *STATE_ALIAS_PREFIX = "yardstick_state_v2:";

// DuckDB can coerce two aliased STRUCTs to the same type before our helpers
// bind. Put the identity in the layout too. Distinct formulas must have no
// common field, even under case-insensitive identifier comparison.
Identifier FormulaField(const string &formula, const LogicalType &leaves) {
	constexpr char hex[] = "0123456789abcdef";
	string key = "formula_";
	auto append = [&](const string &component) {
		for (unsigned char ch : component) {
			key += hex[ch >> 4];
			key += hex[ch & 15];
		}
		key += '_';
	};
	append(formula);
	// The same scalar expression can finalize different native aggregates.
	// DuckDB displays all of these as AGGREGATE_STATE. Preserve the native
	// signature, including constant parameters and ordering, in field order.
	for (auto &leaf : StructType::GetChildTypes(leaves)) {
		auto info = leaf.second.GetExtensionInfo();
		if (!info) throw BinderException("Missing aggregate state signature");
		append(leaf.second.WithAlias("").ToString());
		for (auto name : {"function_name", "parameters", "order_bys"}) {
			auto entry = info->properties.find(name);
			append(entry == info->properties.end() ? "" : entry->second.ToSQLString());
		}
	}
	return Identifier(key);
}

struct StateExpressionData : FunctionData {
	explicit StateExpressionData(unique_ptr<Expression> expression_p) : expression(std::move(expression_p)) {
	}
	unique_ptr<Expression> expression;

	unique_ptr<FunctionData> Copy() const override {
		return make_uniq<StateExpressionData>(expression->Copy());
	}
	bool Equals(const FunctionData &other) const override {
		return expression->Equals(*other.Cast<StateExpressionData>().expression);
	}
};

unique_ptr<Expression> BindNative(ClientContext &context, const Identifier &name,
	                               vector<unique_ptr<Expression>> arguments) {
	FunctionBinder binder(context);
	ErrorData error;
	auto result = binder.BindScalarFunction(Identifier::DefaultSchema(), name, std::move(arguments), error);
	if (!result) {
		error.Throw();
	}
	return result;
}

unique_ptr<Expression> ExtractState(ClientContext &context, const Expression &state, const Identifier &name) {
	vector<unique_ptr<Expression>> arguments;
	// DuckDB does not implicitly cast an aliased STRUCT to struct_extract's STRUCT parameter.
	// Remove only the outer alias: native aggregate-state aliases on the fields must survive.
	auto struct_type = state.GetReturnType().WithAlias("");
	arguments.push_back(BoundCastExpression::AddCastToType(context, state.Copy(), struct_type));
	arguments.push_back(make_uniq<BoundConstantExpression>(Value(name.GetIdentifierName())));
	return BindNative(context, "struct_extract", std::move(arguments));
}

bool IsCompositeState(const LogicalType &type) {
	return type.id() == LogicalTypeId::STRUCT && type.HasAlias() &&
	       (StringUtil::StartsWith(type.GetAlias(), STATE_ALIAS_PREFIX) ||
	        StringUtil::StartsWith(type.GetAlias(), LEGACY_STATE_PREFIX));
}

void ValidateFields(const LogicalType &type) {
	if (type.id() != LogicalTypeId::STRUCT || StructType::GetChildTypes(type).empty()) {
		throw BinderException("yardstick_state requires a nonempty STRUCT of native aggregate states");
	}
	auto &fields = StructType::GetChildTypes(type);
	for (idx_t i = 0; i < fields.size(); i++) {
		if (fields[i].first != "s" + std::to_string(i) || !fields[i].second.IsAggregateState()) {
			throw BinderException("yardstick_state fields must be native aggregate states named s0, s1, ... in order");
		}
	}
}

unique_ptr<Expression> StateFields(ClientContext &context, const Expression &state, string &formula) {
	auto &type = state.GetReturnType();
	auto alias = type.GetAlias();
	if (StringUtil::StartsWith(alias, LEGACY_STATE_PREFIX)) {
		formula = alias.substr(string(LEGACY_STATE_PREFIX).size());
		ValidateFields(type);
		return state.Copy();
	}
	formula = alias.substr(string(STATE_ALIAS_PREFIX).size());
	auto &fields = StructType::GetChildTypes(type);
	if (fields.size() != 1) {
		throw BinderException("yardstick_state requires matching state formulas");
	}
	ValidateFields(fields[0].second);
	auto key = FormulaField(formula, fields[0].second);
	if (fields[0].first != key) {
		throw BinderException("yardstick_state requires matching state formulas and aggregate types");
	}
	return ExtractState(context, state, key);
}

unique_ptr<Expression> PackState(ClientContext &context, unique_ptr<Expression> fields, const string &formula) {
	fields->SetAlias(FormulaField(formula, fields->GetReturnType()));
	vector<unique_ptr<Expression>> arguments;
	arguments.push_back(std::move(fields));
	auto packed = BindNative(context, "struct_pack", std::move(arguments));
	auto type = packed->GetReturnType().WithAlias(string(STATE_ALIAS_PREFIX) + formula);
	return BoundCastExpression::AddCastToType(context, std::move(packed), type);
}

class StateFormulaBinder : public ConstantBinder {
public:
	StateFormulaBinder(Binder &binder, ClientContext &context, const Expression &state_p)
	    : ConstantBinder(binder, context, "yardstick_state formula"), state(state_p) {
	}

protected:
	BindResult BindExpression(unique_ptr<ParsedExpression> &expression, idx_t depth, bool root_expression) override {
		if (expression->GetExpressionClass() != ExpressionClass::COLUMN_REF) {
			return ConstantBinder::BindExpression(expression, depth, root_expression);
		}
		auto &reference = expression->Cast<ColumnRefExpression>();
		if (!reference.IsQualified()) {
			for (auto &field : StructType::GetChildTypes(state.GetReturnType())) {
				if (reference.GetColumnName() == field.first) {
					vector<unique_ptr<Expression>> arguments;
					arguments.push_back(ExtractState(context, state, field.first));
					return BindResult(BindNative(context, "finalize", std::move(arguments)));
				}
			}
		}
		throw BinderException("yardstick_state formula references unknown state field %s", reference.ToString());
	}

private:
	const Expression &state;
};

unique_ptr<ParsedExpression> ParseFormula(const string &formula) {
	auto expressions = YardstickParseExpressionList(formula);
	if (expressions.size() != 1 || !expressions[0]->GetAlias().empty()) {
		throw BinderException("yardstick_state requires exactly one scalar finalization expression");
	}
	return std::move(expressions[0]);
}

unique_ptr<Expression> BindFormula(BindScalarFunctionInput &input, const Expression &state,
	                                unique_ptr<ParsedExpression> formula, bool validate_only = false) {
	auto &context = input.GetClientContext();
	// A finalizer owns a separate name scope, but any catalog reads or
	// sequence writes in its formula belong to the executing statement.
	auto parent = !validate_only && input.HasBinder() ? &input.GetBinder() : nullptr;
	auto binder = Binder::CreateBinder(context, parent, BinderType::VIEW_BINDER);
	StateFormulaBinder expression_binder(*binder, context, state);
	auto result = expression_binder.Bind(formula);
	if (!validate_only && !parent && !binder->GetStatementProperties().IsReadOnly()) {
		throw BinderException("A state formula that modifies a database requires a statement binder");
	}
	return result;
}

unique_ptr<Expression> IfNull(const Expression &input, unique_ptr<Expression> when_null,
	                           unique_ptr<Expression> otherwise) {
	auto condition = make_uniq<BoundOperatorExpression>(ExpressionType::OPERATOR_IS_NULL, LogicalType::BOOLEAN);
	condition->GetChildrenMutable().push_back(input.Copy());
	return make_uniq<BoundCaseExpression>(std::move(condition), std::move(when_null), std::move(otherwise));
}

unique_ptr<FunctionData> ReturnExpression(BindScalarFunctionInput &input, unique_ptr<Expression> expression) {
	input.GetBoundFunction().SetReturnType(expression->GetReturnType());
	if (expression->IsVolatile()) input.GetBoundFunction().SetStability(FunctionStability::VOLATILE);
	return make_uniq<StateExpressionData>(std::move(expression));
}

// Subquery plans cannot be copied into the null check and every aggregate
// leaf. Let DuckDB plan and evaluate these arguments in their original scope,
// then evaluate the state expression against the resulting argument vectors.
// This also keeps a volatile choice of state consistent across all its leaves.
bool EvaluateArgumentsOnce(const vector<unique_ptr<Expression>> &arguments) {
	for (auto &argument : arguments) {
		if (argument->HasSubquery() || argument->IsVolatile()) return true;
	}
	return false;
}

unique_ptr<Expression> StateOperand(BindScalarFunctionInput &input, idx_t index) {
	auto &arguments = input.GetArguments();
	if (EvaluateArgumentsOnce(arguments)) {
		return make_uniq<BoundReferenceExpression>(arguments[index]->GetReturnType(), index);
	}
	return arguments[index]->Copy();
}

unique_ptr<Expression> ReplaceStateExpression(FunctionBindExpressionInput &input) {
	if (EvaluateArgumentsOnce(input.children)) return nullptr;
	return input.bind_data->Cast<StateExpressionData>().expression->Copy();
}

void ExecuteStateExpression(DataChunk &arguments, ExpressionState &state, Vector &result) {
	auto &function = state.expr.Cast<BoundFunctionExpression>();
	auto &expression = function.BindInfo()->Cast<StateExpressionData>().expression;
	ExpressionExecutor executor(state.GetContext(), *expression);
	executor.ExecuteExpression(arguments, result);
}

unique_ptr<FunctionData> BindState(BindScalarFunctionInput &input) {
	auto operand = StateOperand(input, 1);
	auto &state = *operand;
	ValidateFields(state.GetReturnType());
	auto formula = ParseFormula(input.GetConstant(0, false).ToString());
	auto canonical_formula = formula->ToString();
	// Validate the complete formula now, rather than storing a state that only fails at finalization time.
	BindFormula(input, state, std::move(formula), true);
	auto result = PackState(input.GetClientContext(), state.Copy(), canonical_formula);
	auto null_value = make_uniq<BoundConstantExpression>(Value(result->GetReturnType()));
	result = IfNull(state, std::move(null_value), std::move(result));
	return ReturnExpression(input, std::move(result));
}

unique_ptr<FunctionData> BindFinalize(BindScalarFunctionInput &input) {
	auto operand = StateOperand(input, 0);
	auto &state = *operand;
	auto &type = state.GetReturnType();
	if (type.id() == LogicalTypeId::SQLNULL) {
		return ReturnExpression(input, state.Copy());
	}
	if (type.IsAggregateState()) {
		vector<unique_ptr<Expression>> arguments;
		arguments.push_back(state.Copy());
		return ReturnExpression(input, BindNative(input.GetClientContext(), "finalize", std::move(arguments)));
	}
	if (!IsCompositeState(type)) {
		throw BinderException("yardstick_finalize requires a native aggregate state or yardstick_state");
	}
	string formula;
	auto fields = StateFields(input.GetClientContext(), state, formula);
	auto result = BindFormula(input, *fields, ParseFormula(formula));
	auto null_value = make_uniq<BoundConstantExpression>(Value(result->GetReturnType()));
	return ReturnExpression(input, IfNull(state, std::move(null_value), std::move(result)));
}

unique_ptr<FunctionData> BindCombine(BindScalarFunctionInput &input) {
	auto lhs = StateOperand(input, 0);
	auto rhs = StateOperand(input, 1);
	auto &left = *lhs;
	auto &right = *rhs;
	auto &left_type = left.GetReturnType();
	auto &right_type = right.GetReturnType();
	if (left_type.id() == LogicalTypeId::SQLNULL && right_type.id() == LogicalTypeId::SQLNULL) {
		return ReturnExpression(input, left.Copy());
	}
	auto &type = left_type.id() == LogicalTypeId::SQLNULL ? right_type : left_type;
	if (!type.IsAggregateState() && !IsCompositeState(type)) {
		throw BinderException("yardstick_combine requires native aggregate states or yardstick_state values");
	}
	if (left_type.id() == LogicalTypeId::SQLNULL || right_type.id() == LogicalTypeId::SQLNULL) {
		return ReturnExpression(input, left_type.id() == LogicalTypeId::SQLNULL ? right.Copy() : left.Copy());
	}
	if (left_type != right_type) {
		throw BinderException("yardstick_combine requires matching state formulas and aggregate types");
	}
	if (type.IsAggregateState()) {
		vector<unique_ptr<Expression>> arguments;
		arguments.push_back(left.Copy());
		arguments.push_back(right.Copy());
		return ReturnExpression(input, BindNative(input.GetClientContext(), "combine", std::move(arguments)));
	}
	string formula;
	auto left_fields = StateFields(input.GetClientContext(), left, formula);
	auto right_fields = StateFields(input.GetClientContext(), right, formula);
	vector<unique_ptr<Expression>> fields;
	for (auto &field : StructType::GetChildTypes(left_fields->GetReturnType())) {
		vector<unique_ptr<Expression>> arguments;
		arguments.push_back(ExtractState(input.GetClientContext(), *left_fields, field.first));
		arguments.push_back(ExtractState(input.GetClientContext(), *right_fields, field.first));
		auto combined = BindNative(input.GetClientContext(), "combine", std::move(arguments));
		combined->SetAlias(field.first);
		fields.push_back(std::move(combined));
	}
	auto packed = BindNative(input.GetClientContext(), "struct_pack", std::move(fields));
	auto result = StringUtil::StartsWith(type.GetAlias(), LEGACY_STATE_PREFIX)
	                  ? BoundCastExpression::AddCastToType(input.GetClientContext(), std::move(packed), type)
	                  : PackState(input.GetClientContext(), std::move(packed), formula);
	result = IfNull(right, left.Copy(), std::move(result));
	result = IfNull(left, right.Copy(), std::move(result));
	return ReturnExpression(input, std::move(result));
}

} // namespace

void RegisterSqlctxAggregateStateFunctions(ExtensionLoader &loader) {
	auto register_function = [&](ScalarFunction function, vector<string> names, const string &description,
	                             const string &example) {
		function.SetFallible();
		for (idx_t index = 0; index < names.size(); index++) {
			function.GetSignature().GetParameter(index).SetName(Identifier(names[index]));
		}
		FunctionDescription documentation;
		documentation.parameter_names = std::move(names);
		documentation.description = description;
		documentation.examples = {example};
		documentation.categories = {"aggregate"};
		CreateScalarFunctionInfo info(std::move(function));
		info.on_conflict = OnCreateConflict::ALTER_ON_CONFLICT;
		info.descriptions.push_back(std::move(documentation));
		loader.RegisterFunction(std::move(info));
	};
	for (auto prefix : {"sqlctx_", "yardstick_"}) {
		string state_name = string(prefix) + "state";
		string finalize_name = string(prefix) + "finalize";
		string combine_name = string(prefix) + "combine";
		ScalarFunction state(Identifier(state_name), {LogicalType::VARCHAR, LogicalType::ANY}, LogicalType::ANY,
		                     ExecuteStateExpression, BindState);
		state.SetBindExpressionCallback(ReplaceStateExpression);
		state.SetNullHandling(FunctionNullHandling::SPECIAL_HANDLING);
		register_function(std::move(state), {"formula", "states"},
		                  "Attach a scalar finalization formula to a STRUCT of exported aggregate states named s0, s1, and so on.",
		                  "SELECT " + state_name + "('s0', struct_pack(s0 := sum(i) EXPORT_STATE)) FROM range(3) t(i);");
		ScalarFunction finalize(Identifier(finalize_name), {LogicalType::ANY}, LogicalType::ANY, ExecuteStateExpression,
		                        BindFinalize);
		finalize.SetBindExpressionCallback(ReplaceStateExpression);
		finalize.SetNullHandling(FunctionNullHandling::SPECIAL_HANDLING);
		register_function(std::move(finalize), {"state"},
		                  "Finalize a native aggregate state or evaluate a composite state's formula.",
		                  "SELECT " + finalize_name + "(avg(i) EXPORT_STATE) FROM range(6) t(i);");
		ScalarFunction combine(Identifier(combine_name), {LogicalType::ANY, LogicalType::ANY}, LogicalType::ANY,
		                       ExecuteStateExpression, BindCombine);
		combine.SetBindExpressionCallback(ReplaceStateExpression);
		combine.SetNullHandling(FunctionNullHandling::SPECIAL_HANDLING);
		register_function(std::move(combine), {"left_state", "right_state"},
		                  "Combine aggregate states with matching formulas and aggregate types for later finalization.",
		                  "WITH s AS (SELECT sum(i) EXPORT_STATE AS state FROM range(3) t(i)) SELECT " + finalize_name + "(" + combine_name + "(state, state)) FROM s;");
	}
}
} // namespace duckdb
#else
namespace duckdb {
void RegisterSqlctxAggregateStateFunctions(ExtensionLoader &) {
}
} // namespace duckdb
#endif
