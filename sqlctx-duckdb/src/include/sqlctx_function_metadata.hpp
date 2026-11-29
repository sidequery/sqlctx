#pragma once

#include "sqlctx_compat.hpp"
#include "duckdb/main/extension/extension_loader.hpp"
#include "duckdb/parser/parsed_data/create_scalar_function_info.hpp"
#include "duckdb/parser/parsed_data/create_table_function_info.hpp"

namespace duckdb {

// New hosts read argument names from the signature; legacy hosts read the
// matching FunctionDescription. Populate both from one public contract.
template <class INFO, class FUNCTION>
void RegisterSqlctxFunction(ExtensionLoader &loader, FUNCTION function, vector<string> parameters,
                            string description, string example) {
#if SQLCTX_NEW_IDENTIFIER_API
    for (idx_t i = 0; i < parameters.size(); ++i) {
        function.GetSignature().GetParameter(i).SetName(Identifier(parameters[i]));
    }
#endif
    INFO info(std::move(function));
    FunctionDescription details;
    details.parameter_names = std::move(parameters);
    details.description = std::move(description);
    details.examples.push_back(std::move(example));
    details.categories = {"utility"};
    info.descriptions.push_back(std::move(details));
    loader.RegisterFunction(info);
}

} // namespace duckdb
