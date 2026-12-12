#pragma once

#include "duckdb/main/extension/extension_loader.hpp"

namespace duckdb {
constexpr const char *OSSIE_POSITIONAL_OUTPUT = "sqlctx_ossie_positional_output";
void RegisterSqlctxSemanticInput(ExtensionLoader &loader);
} // namespace duckdb
