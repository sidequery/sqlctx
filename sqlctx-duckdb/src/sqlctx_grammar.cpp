#include "sqlctx_parser.hpp"
#include "sqlctx_query_syntax.hpp"

#if SQLCTX_GRAMMAR_EXTENSION
#include "duckdb/main/connection.hpp"
#include "duckdb/main/database.hpp"
#include "duckdb/main/config.hpp"
#include "duckdb/main/extension_manager.hpp"
#if SQLCTX_SHELL_GRAMMAR_CONTEXT
#include "duckdb/main/client_config.hpp"
#endif
#include "duckdb/parser/grammar_extension.hpp"
#include "duckdb/parser/peg/compiled_grammar.hpp"
#include "duckdb/parser/peg/transformer/peg_transformer.hpp"
#include "duckdb/parser/statement/prepare_statement.hpp"
#include "duckdb/parser/statement/select_statement.hpp"

namespace duckdb {
namespace {

// The native grammar owns statement structure, quoting, comments and balanced
// definition bodies. Rust remains the shared authority for model properties.
class DefinitionAtomMatcher final : public AtomicMatcher {
public:
    DefinitionAtomMatcher() : AtomicMatcher(MatcherType::CUSTOM) {}
    MatcherResult MatchAtomic(MatchState &state) const override {
        auto token = state.token_iterator.Current();
        if (!token || token->type == TokenType::END_OF_INPUT || token->type == TokenType::TOKEN_ERROR ||
            token->text == ";" || token->text == "(" || token->text == ")" || token->text == "[" ||
            token->text == "]" || token->text == "{" || token->text == "}") {
            return MatcherResult::Failure();
        }
        auto result = state.AllocateParseResult<KeywordParseResult>(token->text, token->offset, token->length);
        state.token_iterator.Advance();
        state.UpdateMaxTokenIndex();
        return result;
    }
    SuggestionType AddSuggestionInternal(MatchState &) const override { return SuggestionType::OPTIONAL; }
    string ToString() const override { return "semantic definition property"; }
};

// Yardstick installs its own AS MEASURE transformer when present. Keep the
// standalone declaration local to SQLCtx without changing AliasedExpression.
class StandaloneMeasureMatcher final : public AtomicMatcher {
public:
    explicit StandaloneMeasureMatcher(DatabaseInstance &db) : AtomicMatcher(MatcherType::CUSTOM), db(db) {}
    MatcherResult MatchAtomic(MatchState &state) const override {
        auto token = state.token_iterator.Current();
        if (!token || !StringUtil::CIEquals(token->text, "MEASURE") ||
            ExtensionManager::Get(db).ExtensionIsLoaded("yardstick")) return MatcherResult::Failure();
        auto result = state.AllocateParseResult<KeywordParseResult>(token->text, token->offset, token->length);
        state.token_iterator.Advance();
        state.UpdateMaxTokenIndex();
        return result;
    }
    SuggestionType AddSuggestionInternal(MatchState &) const override { return SuggestionType::OPTIONAL; }
    string ToString() const override { return "MEASURE"; }
private:
    DatabaseInstance &db;
};

// CURRENT is a normal identifier in SQL. Its prefix form belongs only to the
// value side of an enclosing AT clause, and never to a nested query's scope.
class ContextCurrentMatcher final : public AtomicMatcher {
public:
    ContextCurrentMatcher() : AtomicMatcher(MatcherType::CUSTOM) {}
    MatcherResult MatchAtomic(MatchState &state) const override {
        auto token = state.token_iterator.Current();
        if (!token || !StringUtil::CIEquals(token->text, "CURRENT")) return MatcherResult::Failure();
        struct Scope { bool context = false; bool query = false; bool assignment = false; bool value = false; };
        vector<Scope> scopes(1);
        string previous;
        for (idx_t i = 0; i < state.token_iterator.Size(); ++i) {
            auto &part = state.token_iterator.GetToken(i);
            if (part.offset >= token->offset) break;
            if (part.type == TokenType::COMMENT) continue;
            auto word = StringUtil::Upper(part.text);
            if (word == "(") {
                Scope scope;
                scope.context = previous == "AT";
                scopes.push_back(scope);
            } else if (word == ")") {
                if (scopes.size() > 1) scopes.pop_back();
            } else if (word == "SELECT" || word == "VALUES" || word == "WITH" || word == "FROM" ||
                       word == "TABLE" || word == "PIVOT" || word == "UNPIVOT") {
                scopes.back().query = true;
            } else if (scopes.back().context) {
                auto &scope = scopes.back();
                if (word == "SET") { scope.assignment = true; scope.value = false; }
                else if (word == "WHERE") { scope.assignment = false; scope.value = true; }
                else if (word == "=" && scope.assignment) scope.value = true;
                else if (word == "ALL" || word == "VISIBLE") { scope.assignment = false; scope.value = false; }
            }
            previous = word;
        }
        bool allowed = false;
        for (auto scope = scopes.rbegin(); scope != scopes.rend(); ++scope) {
            if (scope->query) break;
            if (scope->context) { allowed = scope->value; break; }
        }
        if (!allowed) return MatcherResult::Failure();
        auto result = state.AllocateParseResult<KeywordParseResult>(token->text, token->offset, token->length);
        state.token_iterator.Advance();
        state.UpdateMaxTokenIndex();
        return result;
    }
    SuggestionType AddSuggestionInternal(MatchState &) const override { return SuggestionType::OPTIONAL; }
    string ToString() const override { return "CURRENT in an AT value"; }
};

// Released DuckDB 2.0 owns transform results and processes in its parser arena.
static auto StatementResult(PEGTransformer &transformer, unique_ptr<SQLStatement> statement) {
#if SQLCTX_ARENA_TRANSFORM
    return transformer.MakeResult<unique_ptr<SQLStatement>>(std::move(statement));
#else
    unique_ptr<TransformResultValue> result =
        make_uniq<TypedTransformResult<unique_ptr<SQLStatement>>>(std::move(statement));
    return result;
#endif
}

template <typename Finalizer>
static auto StartFinalizer(PEGTransformer &transformer, ParseResult &result, Finalizer finalize) {
#if SQLCTX_ARENA_TRANSFORM
    return transformer.MakeProcess<FinalizeTransformProcess>(transformer, result, finalize);
#else
    return make_uniq<FinalizeTransformProcess>(transformer, result, finalize);
#endif
}

static void RequireCompatibilityOverride(PEGTransformer &transformer) {
    if (transformer.grammar.GetRule("SqlctxYardstickCompatibility") &&
        transformer.options.parser_override_setting == AllowParserOverride::DEFAULT_OVERRIDE) {
        throw ParserException("Yardstick syntax must be processed by the Yardstick parser override");
    }
}

static auto TransformDefinition(PEGTransformer &transformer, ParseResult &result) {
    auto location = result.GetLocation();
    string source(location.length, ' ');
    // Preserve token positions and quoted source; comments are intentionally
    // omitted before passing the definition to the shared configuration parser.
    for (idx_t i = 0; i < transformer.token_iterator.Size(); ++i) {
        auto &token = transformer.token_iterator.GetToken(i);
        if (token.offset < location.offset || token.offset >= location.End() || token.type == TokenType::COMMENT) continue;
        if (token.preceded_by_newline && token.offset > location.offset) {
            // Compact model declarations use line breaks to separate fields.
            source[token.offset - location.offset - 1] = '\n';
        }
        source.replace(token.offset - location.offset, token.length, token.text);
    }
    auto definition = ParseSqlctxDefinition(source);
    if (!definition || definition->operation == "declare_measure_view") {
        RequireCompatibilityOverride(transformer);
        if (!definition) throw ParserException("AS MEASURE declarations must be in the top-level CREATE VIEW projection");
    }
    return StatementResult(transformer, SqlctxStatement(std::move(definition)));
}

static auto StartDefinition(PEGTransformer &transformer, ParseResult &result) {
    return StartFinalizer(transformer, result, TransformDefinition);
}

static ParseResult &UnwrapQuerySyntax(ParseResult &result) {
    auto *node = &result;
    while (true) {
        if (node->type == ParseResultType::CHOICE) {
            node = &node->Cast<ChoiceParseResult>().GetResult();
        } else if (node->type == ParseResultType::LIST && node->Cast<ListParseResult>().GetChildren().size() == 1) {
            node = &node->Cast<ListParseResult>().GetChild(0);
        } else return *node;
    }
}

static string ContextExpression(PEGTransformer &transformer, ParseResult &result,
                                vector<unique_ptr<ParsedExpression>> &expressions) {
    expressions.push_back(transformer.Transform<unique_ptr<ParsedExpression>>(result));
    return "\x1f";
}

static string ContextClauseSQL(PEGTransformer &transformer, ParseResult &result,
                              vector<unique_ptr<ParsedExpression>> &expressions) {
    auto &node = UnwrapQuerySyntax(result);
    if (node.type == ParseResultType::KEYWORD) return node.Cast<KeywordParseResult>().keyword;
    auto &list = node.Cast<ListParseResult>();
    auto keyword = StringUtil::Upper(UnwrapQuerySyntax(list.GetChild(0)).Cast<KeywordParseResult>().keyword);
    if (keyword == "WHERE") return "WHERE " + ContextExpression(transformer, list.GetChild(1), expressions);
    if (keyword == "SET") {
        auto dimension = ContextExpression(transformer, list.GetChild(1), expressions);
        auto value = ContextExpression(transformer, list.GetChild(3), expressions);
        return "SET " + dimension + " = " + value;
    }
    string sql = "ALL";
    auto &optional = list.Child<OptionalParseResult>(1);
    auto *tail = optional.HasResult() ? &optional.GetResult() : nullptr;
    while (tail) {
        auto &item = UnwrapQuerySyntax(*tail);
        auto &head = item.type == ParseResultType::LIST ?
            UnwrapQuerySyntax(item.Cast<ListParseResult>().GetChild(0)) : item;
        auto keyword = head.type == ParseResultType::KEYWORD ?
            StringUtil::Upper(head.Cast<KeywordParseResult>().keyword) : string();
        if (keyword == "ALL" || keyword == "SET" || keyword == "WHERE" || keyword == "VISIBLE") {
            sql += " " + ContextClauseSQL(transformer, item, expressions);
            break;
        }
        auto &dimension = item.Cast<ListParseResult>();
        sql += " " + ContextExpression(transformer, dimension.GetChild(0), expressions);
        auto &next = dimension.Child<OptionalParseResult>(1);
        tail = next.HasResult() ? &next.GetResult() : nullptr;
    }
    return sql;
}

static auto TransformContext(PEGTransformer &transformer, ParseResult &result) {
    RequireCompatibilityOverride(transformer);
    auto &clauses = result.Cast<ListParseResult>().Child<RepeatParseResult>(2);
    vector<string> modifiers;
    vector<unique_ptr<ParsedExpression>> expressions;
    for (auto &clause : clauses.GetChildren()) {
        modifiers.push_back(ContextClauseSQL(transformer, clause.get(), expressions));
    }
    unique_ptr<ParsedExpression> expression =
        make_uniq<SqlctxAtExpression>(StringUtil::Join(modifiers, " "), std::move(expressions));
    return transformer.MakeResult<unique_ptr<ParsedExpression>>(std::move(expression));
}

static auto StartContext(PEGTransformer &transformer, ParseResult &result) {
    return StartFinalizer(transformer, result, TransformContext);
}

static auto TransformCurrent(PEGTransformer &transformer, ParseResult &result) {
    vector<unique_ptr<ParsedExpression>> arguments;
    arguments.push_back(transformer.Transform<unique_ptr<ParsedExpression>>(result.Cast<ListParseResult>().GetChild(1)));
    unique_ptr<ParsedExpression> expression = make_uniq<FunctionExpression>("current", std::move(arguments));
    return transformer.MakeResult<unique_ptr<ParsedExpression>>(std::move(expression));
}

static auto StartCurrent(PEGTransformer &transformer, ParseResult &result) {
    return StartFinalizer(transformer, result, TransformCurrent);
}

static auto TransformSemanticQuery(PEGTransformer &transformer, ParseResult &result) {
    auto &list = result.Cast<ListParseResult>();
    auto &choice = list.Child<ListParseResult>(1).Child<ChoiceParseResult>(0);
    auto statement = transformer.Transform<unique_ptr<SQLStatement>>(choice.GetResult());
    return StatementResult(transformer, WrapSqlctxQuery(std::move(statement), true));
}

static auto StartSemanticQuery(PEGTransformer &transformer, ParseResult &result) {
    return StartFinalizer(transformer, result, TransformSemanticQuery);
}

static unique_ptr<SQLStatement> TransformPreparable(PEGTransformer &transformer, ParseResult &result) {
    auto &choice = result.Cast<ListParseResult>().Child<ChoiceParseResult>(0);
    return transformer.Transform<unique_ptr<SQLStatement>>(choice.GetResult());
}

static auto TransformPrepare(PEGTransformer &transformer, ParseResult &result) {
    auto &list = result.Cast<ListParseResult>();
    auto statement = make_uniq<PrepareStatement>();
    statement->name = transformer.Transform<Identifier>(list.GetChild(1));
    statement->statement = TransformPreparable(transformer, list.GetChild(3));
    statement->statement->named_param_map = transformer.named_parameter_map;
    statement->statement->has_anonymous_parameters = transformer.has_anonymous_parameters;
    transformer.ClearParameters();
    unique_ptr<SQLStatement> prepared = std::move(statement);
    return StatementResult(transformer, std::move(prepared));
}

static auto StartPrepare(PEGTransformer &transformer, ParseResult &result) {
    return StartFinalizer(transformer, result, TransformPrepare);
}

static auto TransformExplain(PEGTransformer &transformer, ParseResult &result) {
    auto &list = result.Cast<ListParseResult>();
    optional<Identifier> analyze;
    auto &analyze_result = list.Child<OptionalParseResult>(1);
    if (analyze_result.HasResult()) analyze = transformer.Transform<Identifier>(analyze_result.GetResult());
    optional<vector<GenericCopyOption>> options;
    auto &options_result = list.Child<OptionalParseResult>(2);
    if (options_result.HasResult()) {
        options = transformer.Transform<vector<GenericCopyOption>>(options_result.GetResult());
    }
    auto inner = TransformPreparable(transformer, list.GetChild(3));
    auto statement = PEGTransformerFactory::TransformExplainStatement(transformer, analyze, options, std::move(inner));
    return StatementResult(transformer, WrapSqlctxQuery(std::move(statement)));
}

static auto StartExplain(PEGTransformer &transformer, ParseResult &result) {
    return StartFinalizer(transformer, result, TransformExplain);
}

class SqlctxGrammar final : public GrammarExtension {
public:
    explicit SqlctxGrammar(DatabaseInstance &db, bool compatibility = false)
        : GrammarExtension(compatibility ? "yardstick" : "sqlctx", "Semantic models, metrics, dimensions, segments and queries"),
          db(db), compatibility(compatibility) {}
    vector<GrammarChange> GetChanges() const override {
        vector<GrammarChange> changes {
            GrammarChange::AddRule("SqlctxAtom <- Identifier"),
            GrammarChange::AddTerminalRuleOverride("SqlctxAtom", [](const PEGKeywordHelper &) {
                return make_uniq<DefinitionAtomMatcher>();
            }),
            GrammarChange::AddRule("SqlctxBody <- SqlctxBlock / SqlctxList / SqlctxObject / SqlctxAtom"),
            GrammarChange::AddRule("SqlctxBlock <- '(' SqlctxBody* ')'"),
            GrammarChange::AddRule("SqlctxList <- '[' SqlctxBody* ']'"),
            GrammarChange::AddRule("SqlctxObject <- '{' SqlctxBody* '}'"),
            GrammarChange::AddRule("SqlctxSource <- ColIdOrString ('.' ColIdOrString)*"),
            GrammarChange::AddRule("SqlctxModel <- 'MODEL' (SqlctxBlock / ColIdOrString ('FROM' (SqlctxSource / SqlctxBlock) SqlctxBlock / SqlctxBlock)?)"),
            GrammarChange::AddRule("SqlctxItem <- ('METRIC' / 'DIMENSION' / 'SEGMENT') (SqlctxBlock / SqlctxSource ('AS' Expression / SqlctxBlock))"),
            GrammarChange::AddRule("SqlctxDefinition <- 'SEMANTIC'? ('CREATE' ('OR' 'REPLACE')?)? (SqlctxModel / SqlctxItem)", StartDefinition),
            GrammarChange::AddRule("SqlctxView <- 'CREATE' ('OR' 'REPLACE')? 'SEMANTIC' 'VIEW' ColIdOrString 'AS' SelectStatement", StartDefinition),
            GrammarChange::AddRule("SqlctxMeasureKeyword <- Identifier"),
            GrammarChange::AddTerminalRuleOverride("SqlctxMeasureKeyword", [this](const PEGKeywordHelper &) {
                return make_uniq<StandaloneMeasureMatcher>(db);
            }),
            GrammarChange::AddRule("SqlctxMeasuredField <- Expression 'AS' SqlctxMeasureKeyword ColIdOrString"),
            GrammarChange::AddRule("SqlctxMeasureSelect <- WithClause? 'SELECT' (AliasedExpression ',')* SqlctxMeasuredField (',' (SqlctxMeasuredField / AliasedExpression))* ','? ('FROM' SqlctxBody+)?"),
            GrammarChange::AddRule("SqlctxMeasureView <- 'SEMANTIC'? 'CREATE' ('OR' 'REPLACE')? ('TEMPORARY' / 'TEMP')? 'VIEW' ('IF' 'NOT' 'EXISTS')? SqlctxSource ColumnAliases? 'AS' SqlctxMeasureSelect", StartDefinition),
            GrammarChange::AddRule("SqlctxDropView <- 'DROP' 'SEMANTIC' 'VIEW' ('IF' 'EXISTS')? ColIdOrString", StartDefinition),
            GrammarChange::AddRule("SqlctxDrop <- 'SEMANTIC'? 'DROP' ('MODEL' / 'METRIC' / 'DIMENSION' / 'SEGMENT') ('IF' 'EXISTS')? SqlctxSource", StartDefinition),
            GrammarChange::AddRule("SqlctxShow <- 'SHOW' (('SEMANTIC' 'VIEWS') / ('SEMANTIC'? ('MODELS' / 'METRICS' / 'DIMENSIONS' / 'SEGMENTS' / 'RELATIONSHIPS'))) (('FROM' SqlctxSource) / ('FOR' SqlctxSource))?", StartDefinition),
            GrammarChange::AddRule("SqlctxDescribe <- ('DESCRIBE' / 'DESC') 'MODEL' SqlctxSource", StartDefinition),
            GrammarChange::AddRule("SqlctxExport <- 'EXPORT' 'SEMANTIC' 'CATALOG'", StartDefinition),
            GrammarChange::AddRule("SqlctxImport <- 'IMPORT' 'SEMANTIC' 'CATALOG' ColIdOrString", StartDefinition),
            GrammarChange::AddRule("SqlctxQuery <- 'SEMANTIC' (SelectStatement / CreateStatement / InsertStatement / DropStatement)", StartSemanticQuery),
            GrammarChange::AddRule("SqlctxCurrentKeyword <- 'CURRENT'"),
            GrammarChange::AddTerminalRuleOverride("SqlctxCurrentKeyword", [](const PEGKeywordHelper &) {
                return make_uniq<ContextCurrentMatcher>();
            }),
            GrammarChange::AddRule("SqlctxCurrent <- SqlctxCurrentKeyword ColumnReference", StartCurrent),
            GrammarChange::PrependChoice("SingleExpression", "SqlctxCurrent"),
            GrammarChange::AddRule("SqlctxContext <- 'AT' '(' SqlctxContextClause+ ')'", StartContext),
            GrammarChange::AddRule("SqlctxContextClause <- SqlctxContextAll / SqlctxContextSet / SqlctxContextWhere / 'VISIBLE'"),
            GrammarChange::AddRule("SqlctxContextAll <- 'ALL' SqlctxContextAllTail?"),
            GrammarChange::AddRule("SqlctxContextAllTail <- SqlctxContextClause / BaseExpression SqlctxContextAllTail?"),
            GrammarChange::AddRule("SqlctxContextSet <- 'SET' BaseExpression '=' Expression"),
            GrammarChange::AddRule("SqlctxContextWhere <- 'WHERE' Expression"),
            GrammarChange::PrependChoice("Indirection", "SqlctxContext"),
            GrammarChange::AddRule("SqlctxPreparable <- SqlctxShow / SqlctxDescribe / SqlctxExport / SqlctxImport / SqlctxDropView / SqlctxDrop / SqlctxView / SqlctxMeasureView / SqlctxDefinition / SqlctxQuery"),
            GrammarChange::AddRule("SqlctxPrepare <- 'PREPARE' ColIdOrString 'AS' SqlctxPreparable", StartPrepare),
            GrammarChange::AddRule("SqlctxExplain <- 'EXPLAIN' AnalyzeKeyword? ExplainOptionList? SqlctxPreparable", StartExplain),
            GrammarChange::PrependChoice("Statement", "SqlctxDefinition"),
            GrammarChange::PrependChoice("Statement", "SqlctxView"),
            GrammarChange::PrependChoice("Statement", "SqlctxDropView"),
            GrammarChange::PrependChoice("Statement", "SqlctxDrop"),
            GrammarChange::PrependChoice("Statement", "SqlctxShow"),
            GrammarChange::PrependChoice("Statement", "SqlctxDescribe"),
            GrammarChange::PrependChoice("Statement", "SqlctxExport"),
            GrammarChange::PrependChoice("Statement", "SqlctxImport"),
            GrammarChange::PrependChoice("Statement", "SqlctxQuery"),
            // The generic SEMANTIC CREATE branch can accept "AS measure" as
            // an ordinary alias before reaching the measure's public name.
            GrammarChange::PrependChoice("Statement", "SqlctxMeasureView"),
            GrammarChange::PrependChoice("Statement", "SqlctxPrepare"),
            GrammarChange::PrependChoice("Statement", "SqlctxExplain"),
        };
        if (compatibility) {
            changes.push_back(GrammarChange::AddRule("SqlctxYardstickCompatibility <- 'SQLCTX_YARDSTICK_COMPATIBILITY'"));
            changes.push_back(GrammarChange::AddRule("SqlctxMisplacedMeasure <- SqlctxMeasureSelect", StartDefinition));
            changes.push_back(GrammarChange::PrependChoice("Statement", "SqlctxMisplacedMeasure"));
        }
        return changes;
    }
private:
    DatabaseInstance &db;
    bool compatibility;
};

struct SqlctxGrammarInfo : public SqlctxParserInfo {
    explicit SqlctxGrammarInfo(DatabaseInstance &database) : SqlctxParserInfo(database) {}
    shared_ptr<CompiledGrammar> default_grammar;
    shared_ptr<CompiledGrammar> grammar;
    mutex alias_lock;
};

} // namespace

void EnsureSqlctxGrammarAlias(ParserExtensionInfo *info) {
    auto native = dynamic_cast<SqlctxGrammarInfo *>(info);
    if (!native || ExtensionManager::Get(native->database).ExtensionIsLoaded("yardstick")) return;
    lock_guard<mutex> guard(native->alias_lock);
    auto &callbacks = DBConfig::GetConfig(native->database).GetCallbackManager();
    if (!callbacks.FindGrammarExtension("yardstick")) {
        GrammarExtension::Register(native->database, make_shared_ptr<SqlctxGrammar>(native->database, true));
    }
}

shared_ptr<ParserExtensionInfo> RegisterSqlctxGrammar(DatabaseInstance &db) {
    auto extension = make_shared_ptr<SqlctxGrammar>(db);
    GrammarExtension::Register(db, extension);
    auto info = make_shared_ptr<SqlctxGrammarInfo>(db);
    info->default_grammar = db.GetParserCache().GetMatcher();
#if SQLCTX_GRAMMAR_EXTENSION_LIST
    info->grammar = CompiledGrammar::Create(vector<reference<GrammarExtension>> {*extension});
#else
    // Earlier 2.0 builds compile registered grammars by name for a client.
    Connection connection(db);
    info->grammar = CompiledGrammar::Create(*connection.context, case_insensitive_set_t {"sqlctx"});
#endif
    return info;
}

bool ParseSqlctxGrammar(ParserExtensionInfo *info, const string &sql, const ParserOptions &options,
                           vector<unique_ptr<SQLStatement>> &statements) {
    auto grammar_info = dynamic_cast<SqlctxGrammarInfo *>(info);
    if (!grammar_info) return false;
    auto native = options;
    native.extensions = nullptr;
    // Respect explicitly composed grammars. Callers may opt in with
    // SET active_grammar_extensions = ['sqlctx', ...].
    // Use the database's cached default: statically linked loadable extensions
    // can have a different DefaultGrammar() singleton from the host DuckDB.
    if (!native.compiled_grammar || native.compiled_grammar == grammar_info->default_grammar) {
        native.compiled_grammar = grammar_info->grammar;
    }
#if SQLCTX_SHELL_GRAMMAR_CONTEXT
    else if (native.context) {
        auto &config = ClientConfig::GetConfig(*native.context);
        // The 2.0 CLI enables its expression grammar by default. Compose the
        // two grammars for this parse so bare shell expressions keep working.
        if (!config.current_dialect && !config.connected_grammar &&
            config.active_grammar_extensions == vector<string> {"shell"}) {
            native.compiled_grammar = CompiledGrammar::Create(*native.context, vector<string> {"shell", "sqlctx"});
        }
    }
#endif
    Parser parser(native);
    try {
        parser.ParseQuery(sql);
    } catch (const ParserException &) {
        CheckSqlctxMeasureScope(sql);
        throw;
    }
    statements = std::move(parser.statements);
    return true;
}

} // namespace duckdb
#else
namespace duckdb {
void EnsureSqlctxGrammarAlias(ParserExtensionInfo *) {}
shared_ptr<ParserExtensionInfo> RegisterSqlctxGrammar(DatabaseInstance &db) {
    return make_shared_ptr<SqlctxParserInfo>(db);
}
bool ParseSqlctxGrammar(ParserExtensionInfo *, const string &, const ParserOptions &,
                           vector<unique_ptr<SQLStatement>> &) { return false; }
} // namespace duckdb
#endif
