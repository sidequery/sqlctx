#pragma once

#include "sqlctx_compat.hpp"
#include "duckdb/parser/parser.hpp"

namespace duckdb {

inline ParserOptions YardstickBuiltinParserOptions() {
#if SQLCTX_BUILTIN_PARSER_OPTIONS
    return ParserOptions::Builtin();
#else
    return ParserOptions();
#endif
}

inline vector<unique_ptr<ParsedExpression>> YardstickParseExpressionList(
    const string &sql, const ParserOptions &options = YardstickBuiltinParserOptions()) {
#if SQLCTX_BUILTIN_PARSER_OPTIONS
    Parser parser(options);
    return parser.ParseExpressionList(sql);
#else
    return Parser::ParseExpressionList(sql, options);
#endif
}

} // namespace duckdb
