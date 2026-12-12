#include "sqlctx_parser.hpp"
#include "sqlctx_semantic_input.hpp"
#include "sqlctx_catalog.hpp"
#include "sqlctx_measure_view.hpp"
#include "sqlctx_measure_catalog.hpp"
#include "sqlctx_definition_store.hpp"
#include "sqlctx_api.hpp"
#include "sqlctx_compiler_api.hpp"
#include "sqlctx_aggregate_decorations.hpp"
#include "sqlctx_pivot.hpp"
#include "sqlctx_warnings.hpp"

#include "duckdb/catalog/catalog.hpp"
#include "duckdb/catalog/catalog_transaction.hpp"
#include "duckdb/catalog/catalog_entry/table_function_catalog_entry.hpp"
#include "duckdb/catalog/catalog_entry/schema_catalog_entry.hpp"
#include "duckdb/catalog/catalog_entry/view_catalog_entry.hpp"
#include "duckdb/common/error_data.hpp"
#include "duckdb/common/types/uuid.hpp"
#include "duckdb/main/config.hpp"
#if SQLCTX_NEW_IDENTIFIER_API
#include "duckdb/main/settings.hpp"
#include "duckdb/parser/peg/compiled_grammar.hpp"
#endif
#include "duckdb/main/connection_manager.hpp"
#include "duckdb/main/database_manager.hpp"
#include "duckdb/main/extension_manager.hpp"
#include "duckdb/main/prepared_statement_data.hpp"
#include "duckdb/main/query_result.hpp"
#include "duckdb/main/valid_checker.hpp"
#include "duckdb/parser/expression/columnref_expression.hpp"
#include "duckdb/parser/expression/constant_expression.hpp"
#include "duckdb/parser/expression/function_expression.hpp"
#include "duckdb/parser/expression/conjunction_expression.hpp"
#include "duckdb/parser/expression/subquery_expression.hpp"
#include "duckdb/parser/expression/window_expression.hpp"
#include "duckdb/parser/expression/star_expression.hpp"
#include "duckdb/parser/parsed_data/create_table_info.hpp"
#include "duckdb/parser/parsed_data/create_type_info.hpp"
#include "duckdb/parser/parsed_data/create_view_info.hpp"
#include "duckdb/parser/parsed_data/create_table_function_info.hpp"
#include "duckdb/parser/parsed_expression_iterator.hpp"
#include "duckdb/parser/query_node/select_node.hpp"
#include "duckdb/parser/query_node/set_operation_node.hpp"
#include "duckdb/parser/query_node/recursive_cte_node.hpp"
#include "duckdb/parser/query_node/cte_node.hpp"
#include "duckdb/parser/statement/explain_statement.hpp"
#include "duckdb/parser/statement/create_statement.hpp"
#include "duckdb/parser/statement/drop_statement.hpp"
#include "duckdb/parser/statement/copy_statement.hpp"
#if SQLCTX_NEW_IDENTIFIER_API
#include "duckdb/parser/statement/update_statement.hpp"
#include "duckdb/parser/statement/delete_statement.hpp"
#include "duckdb/parser/statement/multi_statement.hpp"
#include "duckdb/parser/query_node/update_query_node.hpp"
#include "duckdb/parser/query_node/delete_query_node.hpp"
#endif
#include "duckdb/parser/statement/insert_statement.hpp"
#include "duckdb/parser/statement/prepare_statement.hpp"
#include "duckdb/parser/statement/select_statement.hpp"
#include "duckdb/parser/tableref/basetableref.hpp"
#include "duckdb/parser/tableref/joinref.hpp"
#include "duckdb/parser/tableref/subqueryref.hpp"
#include "duckdb/parser/tableref/showref.hpp"
#include "duckdb/parser/tableref/table_function_ref.hpp"
#include "duckdb/main/extension/extension_loader.hpp"
#include "duckdb/function/table_function.hpp"
#include "duckdb/function/function_set.hpp"
#include "duckdb/planner/extension_callback.hpp"
#include "duckdb/planner/bound_parameter_map.hpp"
#include "duckdb/planner/planner_extension.hpp"
#include "duckdb/planner/operator/logical_extension_operator.hpp"
#include "duckdb/planner/operator/logical_projection.hpp"
#include "duckdb/planner/operator/logical_get.hpp"
#include "duckdb/planner/operator/logical_create.hpp"
#if SQLCTX_NEW_IDENTIFIER_API
#include "duckdb/planner/operator/logical_drop.hpp"
#else
#include "duckdb/planner/operator/logical_simple.hpp"
#endif
#include "duckdb/planner/expression/bound_columnref_expression.hpp"

namespace duckdb {
namespace {

struct SourceToken {
    string text;
    idx_t start;
    idx_t end;
};

void BlankComment(string *source, idx_t start, idx_t end) {
    if (!source) return;
    for (auto i = start; i < end; ++i) {
        if ((*source)[i] != '\n') (*source)[i] = ' ';
    }
}

// Use DuckDB's lexer for strings, quoted names and comments on both hosts.
// Offsets remain byte offsets into the original SQL, including UTF-8 text.
vector<SourceToken> Tokens(const string &sql, string *without_comments = nullptr) {
    auto tokens = Parser::Tokenize(sql);
    vector<SourceToken> result;
    if (without_comments) {
        *without_comments = sql;
    }
    for (idx_t i = 0; i < tokens.size(); ++i) {
        auto start = tokens[i].start;
        auto end = i + 1 < tokens.size() ? tokens[i + 1].start : sql.size();
        if (tokens[i].type == SimplifiedTokenType::SIMPLIFIED_TOKEN_COMMENT) {
            BlankComment(without_comments, start, end);
            continue;
        }
#if !SQLCTX_GRAMMAR_EXTENSION
        // The 1.x lexer gives token starts but omits comments entirely. A
        // keyword or punctuation span can therefore include a following
        // comment. Keep literals opaque and skip doubled quotes in identifiers.
        if (tokens[i].type != SimplifiedTokenType::SIMPLIFIED_TOKEN_STRING_CONSTANT) {
            idx_t cursor = start;
            if (sql[start] == '"') {
                while (++cursor < end) {
                    if (sql[cursor] != '"') continue;
                    ++cursor;
                    if (cursor == end || sql[cursor] != '"') break;
                }
            }
            for (; cursor + 1 < end; ++cursor) {
                if ((sql[cursor] == '/' && sql[cursor + 1] == '*') ||
                    (sql[cursor] == '-' && sql[cursor + 1] == '-')) {
                    BlankComment(without_comments, cursor, end);
                    end = cursor;
                    break;
                }
            }
        }
#endif
        while (end > start && StringUtil::CharacterIsSpace(sql[end - 1])) {
            --end;
        }
        if (end > start) {
            result.push_back({sql.substr(start, end - start), start, end});
        }
    }
    return result;
}

bool Keyword(const vector<SourceToken> &tokens, idx_t index, const char *keyword) {
    return index < tokens.size() && StringUtil::CIEquals(tokens[index].text, keyword);
}

string IdentifierText(const string &text) {
    if (text.size() >= 2 && (text.front() == '"' || text.front() == '\'') && text.back() == text.front()) {
        string quote(1, text.front());
        return StringUtil::Replace(text.substr(1, text.size() - 2), quote + quote, quote);
    }
    return text;
}

string SqlctxLiteral(const string &text) {
    return "'" + StringUtil::Replace(text, "'", "''") + "'";
}

string JsonString(const string &value) {
    string result = "\"";
    for (char character : value) {
        auto byte = static_cast<unsigned char>(character);
        if (character == '"' || character == '\\') result += '\\';
        if (byte < 0x20) {
            static const char hex[] = "0123456789abcdef";
            result += "\\u00";
            result += hex[byte >> 4];
            result += hex[byte & 15];
        } else result += character;
    }
    return result + '"';
}

string QualifiedNameJson(const vector<SourceToken> &tokens, idx_t pos, idx_t max_names) {
    string result = "[";
    idx_t count = 0;
    while (pos < tokens.size()) {
        auto token = tokens[pos++].text;
        if (token.empty() || token == "." || token == "(" || token == ")" || token == ",") {
            throw ParserException("Expected a semantic identifier");
        }
        if (count++) result += ",";
        result += JsonString(IdentifierText(token));
        if (pos == tokens.size()) break;
        if (tokens[pos++].text != "." || pos == tokens.size()) {
            throw ParserException("Expected one qualified semantic name");
        }
    }
    if (count == 0 || count > max_names) throw ParserException("Expected a model name or model.field");
    return result + "]";
}

class SqlctxSQLStatement : public ExtensionStatement {
public:
    explicit SqlctxSQLStatement(unique_ptr<ParserExtensionParseData> data)
        : ExtensionStatement(SqlctxParserExtension(), std::move(data)) {}

    unique_ptr<SQLStatement> Copy() const override {
        auto result = make_uniq<SqlctxSQLStatement>(parse_data->Copy());
        result->named_param_map = named_param_map;
        result->query = query;
        result->stmt_location = stmt_location;
#if SQLCTX_NEW_IDENTIFIER_API
        result->has_anonymous_parameters = has_anonymous_parameters;
#else
        result->stmt_length = stmt_length;
#endif
        return std::move(result);
    }
};

ParserOptions WithoutOverrides(const ParserOptions &options) {
    auto result = options;
    result.extensions = nullptr;
    return result;
}

// The compatibility frontend only recognizes sqlctx declarations. Ordinary
// SQL, including PREPARE/EXPLAIN syntax, is still parsed by DuckDB.
unique_ptr<SQLStatement> ParseCompatibilityStatement(const string &sql, const ParserOptions &options) {
    auto tokens = Tokens(sql);
    if (tokens.empty()) {
        return nullptr;
    }
    auto definition = ParseSqlctxDefinition(sql);
    if (definition) {
        return SqlctxStatement(std::move(definition));
    }
    bool explicit_semantic = Keyword(tokens, 0, "SEMANTIC");
    auto input = explicit_semantic ? sql.substr(tokens[0].end) : sql;
    if (Keyword(tokens, 0, "EXPLAIN") || Keyword(tokens, 0, "PREPARE")) {
        // Replace only the nested statement when it is custom syntax. Let the
        // native parser validate all surrounding options and parameter syntax.
        idx_t nested = 1;
        if (Keyword(tokens, 0, "PREPARE")) {
            int depth = 0;
            for (; nested < tokens.size(); ++nested) {
                if (tokens[nested].text == "(") ++depth;
                if (tokens[nested].text == ")") --depth;
                if (depth == 0 && Keyword(tokens, nested, "AS")) {
                    ++nested;
                    break;
                }
            }
        } else {
            if (Keyword(tokens, nested, "ANALYZE") || Keyword(tokens, nested, "ANALYSE")) ++nested;
            if (nested < tokens.size() && tokens[nested].text == "(") {
                int depth = 0;
                do {
                    if (tokens[nested].text == "(") ++depth;
                    if (tokens[nested].text == ")") --depth;
                    ++nested;
                } while (nested < tokens.size() && depth > 0);
            }
        }
        if (nested < tokens.size()) {
            auto nested_sql = sql.substr(tokens[nested].start);
            if (ParseSqlctxDefinition(nested_sql) || Keyword(tokens, nested, "SEMANTIC")) {
                auto child = ParseCompatibilityStatement(nested_sql, options);
                Parser parser(WithoutOverrides(options));
                parser.ParseQuery(sql.substr(0, tokens[nested].start) + "SELECT 1");
                auto statement = std::move(parser.statements.at(0));
                if (statement->type == StatementType::EXPLAIN_STATEMENT) {
                    statement->Cast<ExplainStatement>().stmt = std::move(child);
                } else {
                    statement->Cast<PrepareStatement>().statement = std::move(child);
                }
                return WrapSqlctxQuery(std::move(statement), false, "", &options);
            }
        }
    }
    Parser parser(WithoutOverrides(options));
    parser.ParseQuery(input);
    if (parser.statements.size() != 1) {
        throw ParserException("Expected one sqlctx statement");
    }
    return WrapSqlctxQuery(std::move(parser.statements[0]), explicit_semantic, "", &options);
}

void ParseCompatibility(const string &sql, const ParserOptions &options,
                        vector<unique_ptr<SQLStatement>> &statements) {
    auto tokens = Tokens(sql);
    idx_t start = 0;
    for (auto &token : tokens) {
        if (token.text != ";") continue;
        auto statement = ParseCompatibilityStatement(sql.substr(start, token.start - start), options);
        if (statement) statements.push_back(std::move(statement));
        start = token.end;
    }
    auto statement = ParseCompatibilityStatement(sql.substr(start), options);
    if (statement) statements.push_back(std::move(statement));
}

struct ModelListOwner {
    explicit ModelListOwner(const string &snapshot) : list(sqlctx_snapshot_list_models(snapshot.c_str())) {
        if (list.error) {
            string error(list.error);
            sqlctx_free_model_list(list);
            throw InvalidInputException("sqlctx catalog: %s", error);
        }
    }
    ~ModelListOwner() { sqlctx_free_model_list(list); }
    SqlctxModelList list;
};

// Fields are canonical model names; a time grain suffix applies to its base.
bool CanonicalField(const SqlctxModelInfo *model, string &name) {
    if (!model) return false;
    for (idx_t i = 0; i < model->field_count; ++i) {
        if (StringUtil::CIEquals(name, model->fields[i])) {
            name = model->fields[i];
            return true;
        }
    }
    auto field = name;
    auto suffix = field.rfind("__");
    string grain_suffix;
    if (suffix != string::npos) {
        auto grain = StringUtil::Lower(field.substr(suffix + 2));
        static const case_insensitive_set_t grains {"year", "quarter", "month", "week", "day", "hour", "minute", "second"};
        if (grains.count(grain)) {
            field.resize(suffix);
            grain_suffix = "__" + grain;
        }
    }
    for (idx_t i = 0; i < model->field_count; ++i) {
        if (StringUtil::CIEquals(field, model->fields[i])) {
            name = model->fields[i] + grain_suffix;
            return true;
        }
    }
    return false;
}

string UnknownFieldMessage(const SqlctxModelInfo &model, const string &field,
                           const case_insensitive_map_t<string> &public_names) {
    auto public_name = public_names.find(model.name);
    auto name = public_name == public_names.end() ? string(model.name) : public_name->second;
    vector<string> fields(model.fields, model.fields + model.field_count);
    auto suffix = field.rfind("__");
    if (suffix != string::npos) {
        for (auto &candidate : fields) {
            if (StringUtil::CIEquals(candidate, field.substr(0, suffix))) {
                return StringUtil::Format("sqlctx: unknown time grain '%s' in %s.%s. Valid grains: year, "
                                          "quarter, month, week, day, hour, minute, second",
                                          field.substr(suffix + 2), name, field);
            }
        }
    }
    auto message = StringUtil::Format("sqlctx: %s %s has no field '%s'.",
                                      model.is_measure_view ? "measure view" : "model", name, field);
    auto close = StringUtil::TopNLevenshtein(fields, field, 3);
    if (!close.empty()) message += " Did you mean " + StringUtil::Join(close, ", ") + "?";
    return message + " Fields: " + StringUtil::Join(fields, ", ");
}

// A same-name table or view and a semantic model. Each reference through the
// name is classified, so ordinary SQL against the table keeps its meaning.
struct RelationUse {
    BaseTableRef *table = nullptr;
    string model;
    SqlctxPhysicalRelation physical;
    string semantic_field; // first field only the model provides
    string physical_field; // first column only the table provides
};

// A null binding shadows a semantic model name (e.g. a CTE or a physical table
// aliased to that name). Each query has its own scope, including nested SELECTs.
struct ModelBinding {
    ModelBinding(const SqlctxModelInfo *model_p = nullptr, bool semantic_schema_p = false,
                 shared_ptr<RelationUse> use_p = nullptr)
        : model(model_p), semantic_schema(semantic_schema_p), use(std::move(use_p)) {
    }
    const SqlctxModelInfo *model;
    bool semantic_schema;
    shared_ptr<RelationUse> use;
};
using ModelScope = case_insensitive_map_t<ModelBinding>;
using CteNames = case_insensitive_set_t;

string StarRelation(ParsedExpression &expression);

class SemanticReferences {
public:
    bool ossie_dataset = false;

    SemanticReferences(ClientContext &context, const SqlctxModelList &list, const SqlctxCatalogSnapshot &snapshot,
                       bool explicit_semantic,
                       const unordered_set<const TableRef *> &compiled)
        : context(context), snapshot(snapshot), explicit_semantic(explicit_semantic), compiled(compiled) {
        for (idx_t i = 0; i < list.count; ++i) {
            models[list.models[i].name] = {&list.models[i], false};
            if (list.models[i].ossie_scope_name) ossie_scopes.insert(list.models[i].ossie_scope_name);
        }
    }

    bool Query(QueryNode &node, ModelScope inherited = {}, CteNames ctes = {}) {
        bool found = false;
        for (auto &cte : node.cte_map.map) {
#if SQLCTX_NEW_IDENTIFIER_API
            found |= Query(*cte.second->query_node, inherited, ctes);
#else
            found |= Query(*cte.second->query->node, inherited, ctes);
#endif
            ctes.insert(SqlctxName(cte.first));
        }
        if (node.type == QueryNodeType::SET_OPERATION_NODE) {
            for (auto &child : node.Cast<SetOperationNode>().children) found |= Query(*child, inherited, ctes);
            return found;
        }
        if (node.type == QueryNodeType::RECURSIVE_CTE_NODE) {
            auto &recursive = node.Cast<RecursiveCTENode>();
            ctes.insert(SqlctxName(recursive.ctename));
            return Query(*recursive.left, inherited, ctes) | Query(*recursive.right, inherited, ctes) | found;
        }
        if (node.type == QueryNodeType::CTE_NODE) {
            auto &cte = node.Cast<CTENode>();
            found |= Query(*cte.query, inherited, ctes);
            ctes.insert(SqlctxName(cte.ctename));
            return Query(*cte.child, inherited, ctes) | found;
        }
        if (node.type != QueryNodeType::SELECT_NODE) return found;
        auto &select = node.Cast<SelectNode>();
        auto scope = std::move(inherited);
        for (auto &name : ctes) scope[name] = {};
        vector<shared_ptr<RelationUse>> uses;
        vector<string> sources;
        if (select.from_table) CollectTables(*select.from_table, scope, ctes, found, uses, sources);
        if (ossie_dataset && select.from_table && select.from_table->type == TableReferenceType::JOIN) {
            // DuckDB 2 wraps a join in parentheses. With a derived left input,
            // the SQL parser reads ((SELECT ...) t NATURAL JOIN ...) as a
            // subquery instead. Only omit the outermost pair; the right
            // operand and the join's own NATURAL matching must stay intact.
            auto &join = select.from_table->Cast<JoinRef>();
            if (join.ref_type == JoinRefType::NATURAL && join.left->type == TableReferenceType::SUBQUERY) {
                join.is_implicit = true;
            }
        }
        // A lone model source owns unqualified names that are not output aliases.
        lone_model = nullptr;
        output_aliases.clear();
        if (sources.size() == 1) {
            auto &binding = scope[sources[0]];
            if (binding.model && !binding.use) lone_model = binding.model;
            for (auto &expression : select.select_list) {
                if (expression->HasAlias()) output_aliases.insert(SqlctxName(expression->GetAlias()));
            }
        }
        auto inspect = [&](unique_ptr<ParsedExpression> &expression) {
            found |= Expression(*expression, scope, ctes);
        };
        for (auto &expression : select.select_list) {
            if (expression->GetExpressionClass() == ExpressionClass::STAR) {
                auto qualifier = StarRelation(*expression);
                for (auto &source : sources) {
                    auto &binding = scope[source];
                    if ((qualifier.empty() || StringUtil::CIEquals(qualifier, source)) &&
                        binding.model && !binding.use) found = true;
                }
            }
            inspect(expression);
        }
        for (auto &expression : select.groups.group_expressions) inspect(expression);
        if (select.where_clause) inspect(select.where_clause);
        if (select.having) inspect(select.having);
        if (select.qualify) inspect(select.qualify);
        if (select.from_table && select.from_table->type == TableReferenceType::JOIN) {
            // A relationship key need not be a projected model field. The
            // semantic binder validates the complete ON or USING predicate.
            if (PrepareModelJoin(*select.from_table, scope)) {
                found = true;
            } else {
                found |= TableExpressions(*select.from_table, scope, ctes);
            }
        }
        ParsedExpressionIterator::EnumerateQueryNodeModifiers(node, inspect);
        lone_model = nullptr;
        for (auto &use : uses) ResolveShadowing(*use);
        return found;
    }

    // Unknown qualified fields are always errors. A bare unknown name could be
    // a lambda parameter or alias, so it is reported only for an otherwise
    // non-semantic query, which could not bind against a model natively either.
    void ThrowUnknownField(bool found) {
        if (qualified_unknown.model) {
            throw BinderException(UnknownFieldMessage(*qualified_unknown.model, qualified_unknown.field,
                                                     SqlctxMeasureModelNames(context, snapshot)));
        }
        if (!found && bare_unknown.model) {
            throw BinderException(UnknownFieldMessage(*bare_unknown.model, bare_unknown.field,
                                                     SqlctxMeasureModelNames(context, snapshot)));
        }
    }

private:
    ClientContext &context;
    const SqlctxCatalogSnapshot &snapshot;
    bool explicit_semantic;
    const unordered_set<const TableRef *> &compiled;
    ModelScope models;
    case_insensitive_set_t ossie_scopes;
    const SqlctxModelInfo *lone_model = nullptr;
    case_insensitive_set_t output_aliases;
    struct UnknownField {
        const SqlctxModelInfo *model = nullptr;
        string field;
    };
    UnknownField qualified_unknown;
    UnknownField bare_unknown;

    void Unknown(UnknownField &unknown, const SqlctxModelInfo &model, const string &field) {
        if (unknown.model) return;
        unknown.model = &model;
        unknown.field = field;
    }

    void ResolveShadowing(RelationUse &use) {
        if (!use.semantic_field.empty() && !use.physical_field.empty()) {
            throw BinderException("sqlctx: '%s' names both table %s.%s.%s and a semantic model. This query "
                                  "uses table column '%s' and model field '%s'. Query the model as semantic.%s "
                                  "or the table as %s.%s",
                                  use.model, use.physical.catalog, use.physical.schema, use.model,
                                  use.physical_field, use.semantic_field, use.model, use.physical.schema,
                                  use.model);
        }
        if (!use.semantic_field.empty() || explicit_semantic) return;
        // Every reference binds to the table, so the query keeps its native
        // meaning, including inside a statement that the compiler rewrites.
        QualifyPhysicalTable(*use.table, use.model, use.physical);
    }

    static void QualifyPhysicalTable(BaseTableRef &table, const string &name, const SqlctxPhysicalRelation &physical) {
#if SQLCTX_QUALIFIED_TABLE_API
        table.SetQualifiedName(Identifier(physical.catalog), Identifier(physical.schema), Identifier(name));
#else
        table.catalog_name = physical.catalog;
        table.schema_name = physical.schema;
#endif
    }

    void CollectTables(TableRef &ref, ModelScope &scope, const CteNames &ctes, bool &found,
                       vector<shared_ptr<RelationUse>> &uses, vector<string> &sources) {
        if (ref.type == TableReferenceType::JOIN) {
            auto &join = ref.Cast<JoinRef>();
            CollectTables(*join.left, scope, ctes, found, uses, sources);
            CollectTables(*join.right, scope, ctes, found, uses, sources);
            return;
        }
        // Semantic relations compiled ahead of this pass are ordinary SQL.
        if (ref.type == TableReferenceType::SUBQUERY && !compiled.count(&ref)) {
            found |= Query(*ref.Cast<SubqueryRef>().subquery->node, scope, ctes);
        }
        const SqlctxModelInfo *model = nullptr;
        bool virtual_relation = false;
        shared_ptr<RelationUse> use;
        string name;
        if (ref.type == TableReferenceType::BASE_TABLE) {
            auto &table = ref.Cast<BaseTableRef>();
#if SQLCTX_QUALIFIED_TABLE_API
            name = SqlctxName(table.Table());
            auto schema = SqlctxName(table.GetQualifiedName().Schema());
            auto catalog = SqlctxName(table.GetQualifiedName().Catalog());
#else
            name = table.table_name;
            auto schema = table.schema_name;
            auto catalog = table.catalog_name;
#endif
            bool qualified = !schema.empty() || !catalog.empty();
            bool semantic_schema = StringUtil::CIEquals(schema, "semantic") &&
                (catalog.empty() || StringUtil::CIEquals(catalog, SqlctxName(DatabaseManager::GetDefaultDatabase(context)))) &&
                !SqlctxPhysicalRelationExists(context, name);
            auto entry = models.find(name);
            if (((!qualified && !ctes.count(name)) || semantic_schema) && entry != models.end()) model = entry->second.model;
            // An Ossie model names a schema, not a relation. Match only its
            // own datasets, preserving DuckDB's physical schema and CTE shadowing.
            bool ossie_schema = false;
            if (catalog.empty() && !schema.empty() && entry != models.end() &&
                entry->second.model->ossie_scope_name &&
                StringUtil::CIEquals(schema, entry->second.model->ossie_scope_name)) {
#if SQLCTX_QUALIFIED_TABLE_API
                EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, table.GetQualifiedName());
                auto physical = Catalog::GetEntry(context, lookup, OnEntryNotFound::RETURN_NULL);
#else
                EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, name);
                auto physical = Catalog::GetEntry(context, catalog, schema, lookup, OnEntryNotFound::RETURN_NULL);
#endif
                if (!physical) {
                    model = entry->second.model;
                    ossie_schema = true;
                }
            }
            if (!model && !qualified && !ctes.count(name) && ossie_scopes.count(name)) {
                SqlctxPhysicalRelation physical;
                if (!SqlctxFindPhysicalRelation(context, name, physical)) {
                    throw BinderException("sqlctx: Ossie model '%s' is not a relation; select a dataset in that model", name);
                }
            }
            if (explicit_semantic && !model && !ctes.count(name) && !StringUtil::CIEquals(name, "metrics")) {
                // Preserve the host's missing-relation diagnostic before the
                // semantic compiler tries to resolve fields in that source.
#if SQLCTX_QUALIFIED_TABLE_API
                EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, table.GetQualifiedName());
                Catalog::GetEntry(context, lookup, OnEntryNotFound::THROW_EXCEPTION);
#else
                EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, name);
                Catalog::GetEntry(context, catalog, schema, lookup, OnEntryNotFound::THROW_EXCEPTION);
#endif
            }
            // FROM metrics is the global semantic namespace. A CTE or a real
            // table on the search path still owns its name in ordinary SQL.
            if (!model && !qualified && !ctes.count(name) && !models.empty() &&
                StringUtil::CIEquals(name, "metrics")) {
                SqlctxPhysicalRelation physical;
                if (!explicit_semantic && SqlctxFindPhysicalRelation(context, name, physical)) {
                    QualifyPhysicalTable(table, name, physical);
                } else {
                    found = true;
                }
            }
            if (model) {
                virtual_relation = semantic_schema || ossie_schema;
                name = model->name;
                SqlctxPhysicalRelation physical;
                if (!virtual_relation && SqlctxFindPhysicalRelation(context, name, physical)) {
                    use = make_shared_ptr<RelationUse>();
                    use->table = &table;
                    use->model = name;
                    use->physical = std::move(physical);
                    uses.push_back(use);
                }
                if (model->ossie_scope_name && !semantic_schema && !use) ossie_dataset = true;
#if SQLCTX_QUALIFIED_TABLE_API
                table.SetTable(Identifier(name));
#else
                table.table_name = name;
#endif
                found |= virtual_relation;
            }
        }
        auto alias = ref.alias.empty() ? name : SqlctxName(ref.alias);
        if (!alias.empty()) {
            scope[alias] = {model, virtual_relation, use};
            sources.push_back(alias);
        }
    }

    bool PrepareModelJoin(TableRef &ref, const ModelScope &scope) {
        if (ref.type == TableReferenceType::BASE_TABLE) {
            auto &table = ref.Cast<BaseTableRef>();
#if SQLCTX_QUALIFIED_TABLE_API
            auto name = SqlctxName(table.Table());
#else
            auto name = table.table_name;
#endif
            auto entry = scope.find(ref.alias.empty() ? name : SqlctxName(ref.alias));
            if (entry == scope.end()) return false;
            auto &binding = entry->second;
            return binding.model && !binding.model->is_measure_view && !binding.model->ossie_scope_name &&
                   (explicit_semantic || !binding.use || !binding.use->semantic_field.empty());
        }
        if (ref.type != TableReferenceType::JOIN || !ref.alias.empty()) return false;
        auto &join = ref.Cast<JoinRef>();
        // Only unwrap a left-deep chain of model tables. DuckDB prints an
        // explicit join as FROM (a JOIN b ...), a grouped table expression
        // that the semantic rewriter deliberately treats as relational SQL.
        if (join.ref_type != JoinRefType::REGULAR || join.right->type != TableReferenceType::BASE_TABLE ||
            !PrepareModelJoin(*join.right, scope) || !PrepareModelJoin(*join.left, scope)) return false;
        join.is_implicit = true;
        return true;
    }

    bool TableExpressions(TableRef &ref, const ModelScope &scope, const CteNames &ctes) {
        if (ref.type != TableReferenceType::JOIN) return false;
        auto &join = ref.Cast<JoinRef>();
        bool found = join.condition && Expression(*join.condition, scope, ctes);
        return TableExpressions(*join.left, scope, ctes) | TableExpressions(*join.right, scope, ctes) | found;
    }

    // Returns whether the reference can only mean a semantic field.
    bool Field(const SqlctxModelInfo *model, const shared_ptr<RelationUse> &use, string &field) {
        auto original = field;
        bool semantic = CanonicalField(model, field);
        bool physical = use && use->physical.HasColumn(original);
        if (use && semantic && !physical && use->semantic_field.empty()) use->semantic_field = field;
        if (use && physical && !semantic && use->physical_field.empty()) use->physical_field = original;
        return semantic && !physical;
    }

    bool Expression(ParsedExpression &expression, const ModelScope &scope, const CteNames &ctes) {
#if !SQLCTX_NEW_EXPRESSION_API
        // 1.5 prints EXTRACT as main.date_part. Ossie binds the portable
        // function name and would interpret "main" as a column reference.
        if (ossie_dataset && expression.GetExpressionClass() == ExpressionClass::FUNCTION) {
            auto &call = expression.Cast<FunctionExpression>();
            if (call.catalog.empty() && call.schema == "main" && call.function_name == "date_part") {
                call.schema.clear();
            }
        }
#endif
        if (expression.GetExpressionClass() == ExpressionClass::COLUMN_REF) {
            auto &column = expression.Cast<ColumnRefExpression>();
#if SQLCTX_NEW_EXPRESSION_API
            auto &names = column.ColumnNamesMutable();
#else
            auto &names = column.column_names;
#endif
            if (names.size() >= 3) {
                auto qualifier = SqlctxName(names[names.size() - 2]);
                auto local = scope.find(qualifier);
                auto schema = SqlctxName(names[names.size() - 3]);
                bool ossie_schema = names.size() == 3 && local != scope.end() && local->second.semantic_schema &&
                                    local->second.model && local->second.model->ossie_scope_name &&
                                    StringUtil::CIEquals(schema, local->second.model->ossie_scope_name);
                // Explicit physical qualifiers retain native resolution even
                // when the unqualified FROM name also names a semantic model.
                if (!ossie_schema && !StringUtil::CIEquals(schema, "semantic")) {
                    if (local != scope.end() && local->second.semantic_schema) {
                        throw BinderException("Column qualifier does not match the semantic relation");
                    }
                    return false;
                }
                bool semantic_model = local != scope.end() ? local->second.model != nullptr : models.count(qualifier) != 0;
                if (semantic_model) {
                    bool current_catalog = names.size() == 3 ||
                        (names.size() == 4 && StringUtil::CIEquals(SqlctxName(names[0]),
                            SqlctxName(DatabaseManager::GetDefaultDatabase(context))));
                    if (!current_catalog) {
                        throw BinderException("Semantic column qualifier must name the current database's semantic schema");
                    }
                    names.erase(names.begin(), names.end() - 2);
                }
            }
            if (names.size() == 2) {
                auto qualifier = SqlctxName(names[0]);
                auto local = scope.find(qualifier);
                const SqlctxModelInfo *model = nullptr;
                shared_ptr<RelationUse> use;
                if (local != scope.end()) {
                    model = local->second.model;
                    use = local->second.use;
                    qualifier = local->first;
                } else {
                    auto entry = models.find(qualifier);
                    if (entry != models.end()) {
                        model = entry->second.model;
                        qualifier = entry->first;
                    }
                }
                if (!model) return false;
                names[0] = SqlctxIdentifier(qualifier);
                auto field = SqlctxName(names[1]);
                bool semantic = Field(model, use, field);
                if (field != SqlctxName(names[1]) || semantic) {
                    names[1] = SqlctxIdentifier(field);
                } else if (!use || !use->physical.HasColumn(field)) {
                    Unknown(qualified_unknown, *model, field);
                }
                return semantic;
            }
            if (names.size() == 1) {
                auto original = SqlctxName(names[0]);
                for (auto &binding : scope) {
                    if (!binding.second.model) continue;
                    auto field = original;
                    bool semantic = Field(binding.second.model, binding.second.use, field);
                    if (field == original && !semantic &&
                        !(binding.second.use && binding.second.use->physical.HasColumn(original))) {
                        continue;
                    }
                    if (field != original || semantic) names[0] = SqlctxIdentifier(field);
                    return semantic;
                }
                if (lone_model && !output_aliases.count(original)) Unknown(bare_unknown, *lone_model, original);
            }
            return false;
        }
        bool found = false;
        if (expression.GetExpressionClass() == ExpressionClass::SUBQUERY) {
#if SQLCTX_NEW_EXPRESSION_API
            auto &query = expression.Cast<SubqueryExpression>().Subquery();
#else
            auto &query = expression.Cast<SubqueryExpression>().subquery;
#endif
            auto lone = lone_model;
            auto aliases = output_aliases;
            found |= Query(*query->node, scope, ctes);
            lone_model = lone;
            output_aliases = std::move(aliases);
        }
        ParsedExpressionIterator::EnumerateChildren(expression, [&](ParsedExpression &child) {
            found |= Expression(child, scope, ctes);
        });
        return found;
    }
};

struct FieldInfo {
    bool metric = false;
    string aggregation;
    string type;
    idx_t position = 0;
};

struct CatalogFieldsOwner {
    explicit CatalogFieldsOwner(const string &snapshot)
        : result(sqlctx_snapshot_catalog(snapshot.c_str(), "", "", nullptr)) {
        if (result.error) {
            string error(result.error);
            sqlctx_free_catalog_entries(result);
            throw InvalidInputException("sqlctx catalog: %s", error);
        }
    }
    ~CatalogFieldsOwner() { sqlctx_free_catalog_entries(result); }
    SqlctxCatalogEntries result;
};

bool IsAggregateFunction(const string &name) {
    static const case_insensitive_set_t aggregates {
        "sum", "count", "count_star", "avg", "mean", "min", "max", "any_value", "first", "last", "arbitrary",
        "median", "mode", "quantile", "quantile_cont", "quantile_disc", "approx_count_distinct",
        "approx_quantile", "stddev", "stddev_pop", "stddev_samp", "variance", "var_pop", "var_samp",
        "string_agg", "group_concat", "listagg", "list", "array_agg", "product", "bool_and", "bool_or",
        "fsum", "sumkahan", "kahan_sum", "favg", "arg_min", "arg_max", "argmin", "argmax", "min_by", "max_by",
        "histogram", "entropy", "kurtosis", "skewness", "geomean", "geometric_mean", "bit_and", "bit_or",
        "bit_xor", "count_if", "countif", "mad", "corr", "covar_pop", "covar_samp"};
    return aggregates.count(name);
}

string FunctionName(ParsedExpression &expression) {
    auto &function = expression.Cast<FunctionExpression>();
#if SQLCTX_NEW_EXPRESSION_API
    return StringUtil::Lower(SqlctxName(function.FunctionName()));
#else
    return StringUtil::Lower(function.function_name);
#endif
}

string StarRelation(ParsedExpression &expression) {
    auto &star = expression.Cast<StarExpression>();
#if SQLCTX_NEW_EXPRESSION_API
    return SqlctxName(star.RelationName());
#else
    return star.relation_name;
#endif
}

string QuoteName(const string &name) {
    return "\"" + StringUtil::Replace(name, "\"", "\"\"") + "\"";
}

string DiscoveryName(const vector<SourceToken> &tokens, idx_t pos, idx_t max_names) {
    QualifiedNameJson(tokens, pos, max_names); // Validate the same identifier grammar as mutation names.
    vector<string> parts;
    for (; pos < tokens.size(); pos += 2) parts.push_back(QuoteName(IdentifierText(tokens[pos].text)));
    return StringUtil::Join(parts, ".");
}

// Evaluate each referenced input in its original FROM scope. In particular,
// a.price and b.price in a join must remain distinct when a measure is later
// compiled against the model's row source at the caller's requested grain.
void ProjectMeasureInputs(unique_ptr<ParsedExpression> &expr, SelectNode &rows,
                          case_insensitive_set_t &names, unordered_map<string, string> &inputs,
                          const case_insensitive_map_t<string> &measures, bool inside_aggregate = false) {
    switch (expr->GetExpressionClass()) {
    case ExpressionClass::COLUMN_REF: {
        auto &column = expr->Cast<ColumnRefExpression>();
        auto derived = measures.find(SqlctxName(column.GetColumnName()));
        if (!inside_aggregate && !column.IsQualified() && derived != measures.end()) {
            // A formula such as revenue / order_count refers to declared
            // measures. Inside SUM(revenue), revenue is a source column.
            expr = make_uniq<ColumnRefExpression>(SqlctxIdentifier(derived->second));
            return;
        }
        // Physical columns and scalar subqueries both evaluate in the original
        // row scope. Keep the entire subquery there, including its correlations.
        [[fallthrough]];
    }
    case ExpressionClass::SUBQUERY: {
        auto key = expr->ToString();
        auto &name = inputs[key];
        if (name.empty()) {
            idx_t index = rows.select_list.size();
            do {
                name = "__sqlctx_measure_input_" + to_string(index++);
            } while (!names.insert(name).second);
            expr->SetAlias(SqlctxIdentifier(name));
            rows.select_list.push_back(std::move(expr));
        }
        expr = make_uniq<ColumnRefExpression>(SqlctxIdentifier(name));
        return;
    }
    case ExpressionClass::LAMBDA:
        throw ParserException("Place lambdas in the measure view's FROM source");
    default:
        if (expr->GetExpressionClass() == ExpressionClass::WINDOW ||
            (expr->GetExpressionClass() == ExpressionClass::FUNCTION && IsAggregateFunction(FunctionName(*expr)))) {
            inside_aggregate = true;
        }
        ParsedExpressionIterator::EnumerateChildren(*expr, [&](unique_ptr<ParsedExpression> &child) {
            ProjectMeasureInputs(child, rows, names, inputs, measures, inside_aggregate);
        });
    }
}

struct MeasureViewSyntax {
    idx_t body = 0;
    unordered_set<idx_t> measures;
};

bool IsMeasureAlias(const vector<SourceToken> &tokens, idx_t i) {
    if (!Keyword(tokens, i, "AS") || !Keyword(tokens, i + 1, "MEASURE") || i + 2 >= tokens.size()) return false;
    auto &alias = tokens[i + 2].text;
    if (alias == "," || alias == ")" || alias == ";" || Keyword(tokens, i + 2, "FROM")) return false;
    return i + 3 == tokens.size() || tokens[i + 3].text == "," || tokens[i + 3].text == ")" ||
           tokens[i + 3].text == ";" || Keyword(tokens, i + 3, "FROM");
}

MeasureViewSyntax FindMeasureFields(string &clean, const vector<SourceToken> &tokens) {
    MeasureViewSyntax syntax;
    // Erase only projection-level markers, leaving DuckDB to parse ordinary
    // expressions, aliases, source relations, filters and literal contents.
    idx_t field = 0;
    int depth = 0;
    bool projection = false;
    for (idx_t i = 0; i < tokens.size(); ++i) {
        auto &token = tokens[i].text;
        if (depth > 0 && IsMeasureAlias(tokens, i)) {
            throw ParserException("AS MEASURE declarations must be in the top-level CREATE VIEW projection");
        }
        if (token == "(" || token == "[" || token == "{") ++depth;
        else if (token == ")" || token == "]" || token == "}") --depth;
        else if (depth == 0) {
            if (!syntax.body && Keyword(tokens, i, "AS")) {
                syntax.body = i + 1;
                continue;
            }
            if (!projection) {
                projection = syntax.body && Keyword(tokens, i, "SELECT");
                continue;
            }
            if (Keyword(tokens, i, "FROM")) break;
            if (token == ",") ++field;
            if (IsMeasureAlias(tokens, i)) {
                syntax.measures.insert(field);
                auto &marker = tokens[i + 1];
                clean.replace(marker.start, marker.end - marker.start, marker.end - marker.start, ' ');
            }
        }
    }
    return syntax;
}

// The visible DuckDB view materializes order statistics and DISTINCT values
// at its declared grain. AGGREGATE can still recompute them from original rows.
bool MaterializedMeasure(const ParsedExpression &expression) {
    if (expression.GetExpressionClass() == ExpressionClass::SUBQUERY) return false;
    if (expression.GetExpressionClass() == ExpressionClass::FUNCTION) {
        auto &function = expression.Cast<FunctionExpression>();
#if SQLCTX_NEW_EXPRESSION_API
        auto name = SqlctxName(function.FunctionName());
        if (function.Distinct()) return true;
#else
        auto name = function.function_name;
        if (function.distinct) return true;
#endif
        static const case_insensitive_set_t ordered {
            "median", "mode", "quantile", "quantile_cont", "quantile_disc", "percentile_cont", "percentile_disc"};
        if (ordered.count(name)) return true;
    }
    bool materialized = false;
    ParsedExpressionIterator::EnumerateChildren(expression, [&](const ParsedExpression &child) {
        materialized |= MaterializedMeasure(child);
    });
    return materialized;
}

SqlctxMeasureDefinition BuildMeasureDefinition(ClientContext *context, const string &declaration,
                                              const string &model_key, const string &old_catalog = "",
                                              const string &new_catalog = "") {
    string clean;
    auto tokens = Tokens(declaration, &clean);
    while (!tokens.empty() && tokens.back().text == ";") tokens.pop_back();
    auto syntax = FindMeasureFields(clean, tokens);
    if (syntax.measures.empty()) return {};
    auto options = context ? SqlctxContextParserOptions(*context) : SqlctxBuiltinParserOptions();
    Parser parser(options);
    parser.ParseQuery(clean);
    auto &info = parser.statements.at(0)->Cast<CreateStatement>().info->Cast<CreateViewInfo>();
#if SQLCTX_NEW_IDENTIFIER_API
    const string public_name = SqlctxName(info.GetViewName());
#else
    const string public_name = info.view_name;
#endif
    auto &query = *info.query;
    if (query.node->type != QueryNodeType::SELECT_NODE) {
        throw ParserException("A measure view requires one SELECT over a row source");
    }
    auto &rows = query.node->Cast<SelectNode>();
    if (context) BindSqlctxSourceNames(*context, rows);
    else if (!old_catalog.empty() && old_catalog != new_catalog) RelocateSqlctxSources(rows, old_catalog, new_catalog);
    auto projections = std::move(rows.select_list);
    vector<unique_ptr<ParsedExpression>> fields;
    unordered_set<idx_t> measures;
    // Stored definitions freeze expanded column names so they can be restored
    // without binding the source. Preserve how those names were declared for
    // VISIBLE modifiers, which require listed dimensions in joined queries.
    static constexpr const char *wildcard_marker = " /* sqlctx: expanded wildcard projection */";
    bool wildcard_projection = !context && StringUtil::EndsWith(declaration, wildcard_marker);
    for (idx_t i = 0; i < projections.size(); ++i) {
        if (syntax.measures.count(i)) measures.insert(fields.size());
        if (projections[i]->GetExpressionClass() != ExpressionClass::STAR) {
            fields.push_back(std::move(projections[i]));
            continue;
        }
        if (!context) throw InvalidInputException("Stored measure view contains an unbound star");
        wildcard_projection = true;
        auto probe = rows.Copy();
        auto &selection = probe->Cast<SelectNode>();
        selection.select_list.push_back(std::move(projections[i]));
        auto bound = Binder::CreateBinder(*context)->Bind(*probe);
        // DuckDB retains the expanded parsed expressions with source qualifiers,
        // REPLACE expressions and RENAME aliases. Output names alone cannot
        // reconstruct these projections (and may be ambiguous across joins).
        for (auto &expression : bound.extra_info.original_expressions) {
            fields.push_back(std::move(expression));
        }
    }
    if (info.aliases.size() > fields.size()) throw BinderException("More VIEW aliases than columns in query result");
    case_insensitive_set_t names;
    case_insensitive_map_t<string> measure_names;
    vector<string> aliases, header, declared_projection, window_dimensions, window_measures, materialized_measures;
    vector<string> virtual_measures;
    bool renamed = false;
    auto visible_node = rows.Copy();
    auto &visible = visible_node->Cast<SelectNode>();
    unordered_set<idx_t> materialized;
    bool materialized_aggregate = false;
    for (auto index : measures) {
        if (MaterializedMeasure(*fields[index])) {
            materialized.insert(index);
            materialized_aggregate |= !fields[index]->IsWindow();
        }
    }
    if (materialized_aggregate && visible.groups.grouping_sets.empty()) {
        visible.aggregate_handling = AggregateHandling::FORCE_AGGREGATES;
    }
    const bool grouped = visible.having || !visible.groups.grouping_sets.empty() ||
                         visible.aggregate_handling == AggregateHandling::FORCE_AGGREGATES;
    bool limited = false;
    for (auto &modifier : rows.modifiers) {
        if (modifier->type == ResultModifierType::LIMIT_MODIFIER) limited = true;
    }
    const bool restrict_groups = rows.having || rows.qualify || limited;
    for (idx_t i = 0; i < fields.size(); ++i) {
        auto &expr = fields[i];
        auto declared = SqlctxName(expr->GetName());
        auto name = i < info.aliases.size() ? SqlctxName(info.aliases[i]) : declared;
        renamed |= name != declared;
        if (!names.insert(name).second) throw ParserException("Duplicate measure view field '%s'", name);
        if (measures.count(i)) measure_names[declared] = name;
        aliases.push_back(name);
        header.push_back(QuoteName(name));
        auto expression_sql = expr->ToString();
        bool measure = measures.count(i) != 0;
        declared_projection.push_back(expression_sql + (measure ? " AS MEASURE " : " AS ") + QuoteName(declared));
        bool materialize = measure && (materialized.count(i) || expr->IsWindow());
        if (materialize) materialized_measures.push_back(JsonString(name));
        if (measure && !materialize) virtual_measures.push_back(name);
        unique_ptr<ParsedExpression> projected;
        // HAVING and ORDER BY may themselves reference a virtual measure alias.
        if (!measure || materialize || (grouped && restrict_groups)) {
            projected = expr->Copy();
        } else {
#if SQLCTX_LITERAL_API
            projected = ConstantExpression::Null();
#else
            projected = make_uniq<ConstantExpression>(Value());
#endif
        }
        projected->SetAlias(SqlctxIdentifier(declared));
        visible.select_list.push_back(std::move(projected));
        (measure ? window_measures : window_dimensions).push_back(
            "{\"name\":" + JsonString(name) + ",\"sql\":" + JsonString(expression_sql) + "}");
    }
    // Let DuckDB render the complete relation, including its CTEs and result
    // modifiers. Substitute the one projection we supplied at this SELECT's
    // depth, leaving any identically named columns in nested queries alone.
    const string placeholder = "__sqlctx_declaration_projection";
    rows.select_list.push_back(make_uniq<ColumnRefExpression>(SqlctxIdentifier(placeholder)));
    auto skeleton = rows.ToString();
    rows.select_list.clear();
    idx_t projection_start = string::npos;
    int depth = 0;
    bool at_select = false;
    for (auto &token : Tokens(skeleton)) {
        if (token.text == "(") ++depth;
        else if (token.text == ")") --depth;
        else if (!depth && StringUtil::CIEquals(token.text, "SELECT")) at_select = true;
        else if (!depth && at_select && token.text == placeholder) {
            projection_start = token.start;
            break;
        }
    }
    if (projection_start == string::npos) throw InternalException("Cannot locate SQLCtx declaration projection");
    auto render_projection = [&](const vector<string> &projection) {
        string result = skeleton;
        result.replace(projection_start, placeholder.size(), StringUtil::Join(projection, ", "));
        return result;
    };
    // Outer rows retain the declaration's own grain and modifiers. The model
    // reads the underlying rows so distinct counts and averages can be
    // recomputed across grains, including groups with overlapping values.
    rows.groups = GroupByNode();
    rows.aggregate_handling = AggregateHandling::STANDARD_HANDLING;
    if (grouped || !limited) rows.modifiers.clear();
    rows.having.reset();
    if (grouped) rows.qualify.reset();
    vector<string> dimensions, metrics, projection_order;
    unordered_map<string, string> inputs;
    for (idx_t i = 0; i < fields.size(); ++i) {
        auto &expr = fields[i];
        auto &name = aliases[i];
        projection_order.push_back(JsonString(name));
        expr->ClearAlias();
        string sql;
        bool measure = measures.count(i);
        if (measure) {
            ProjectMeasureInputs(expr, rows, names, inputs, measure_names);
            sql = expr->ToString();
        } else {
            if (expr->IsAggregate() || expr->IsWindow()) {
                throw ParserException("Declare aggregate fields with AS MEASURE; put window expressions in the FROM source");
            }
            expr->SetAlias(SqlctxIdentifier(name));
            rows.select_list.push_back(std::move(expr));
            sql = QuoteName(name);
        }
        (measure ? metrics : dimensions).push_back("{\"name\":" + JsonString(name) + ",\"sql\":" + JsonString(sql) + "}");
    }
    // COUNT(*) needs the row cardinality even when no columns are projected.
    if (rows.select_list.empty()) {
#if SQLCTX_LITERAL_API
        rows.select_list.push_back(ConstantExpression::Integer(1));
#else
        rows.select_list.push_back(make_uniq<ConstantExpression>(Value::INTEGER(1)));
#endif
    }
    if (context) {
        auto source = rows.Copy();
        Binder::CreateBinder(*context)->Bind(*source);
        auto output = visible.Copy();
        Binder::CreateBinder(*context)->Bind(*output);
    }
    auto source_sql = rows.ToString();
    auto visible_sql = visible.ToString();
    auto column_list = "(" + StringUtil::Join(header, ", ") + ")";
    auto view_header = "CREATE VIEW " + QuoteName(public_name) + column_list + " AS ";
    SqlctxMeasureDefinition result;
    result.virtual_measures = std::move(virtual_measures);
    result.visible_sql = visible_sql;
    if (renamed) {
        // View headers rename by position. Polyglot's derived-table alias list
        // stores plain strings, so keep public identifiers in the projection
        // AST where quoting (including embedded quotes) survives generation.
        vector<string> slots, named_slots;
        for (idx_t i = 0; i < header.size(); ++i) {
            auto slot = "__sqlctx_column_" + to_string(i);
            slots.push_back(slot);
            named_slots.push_back(slot + " AS " + header[i]);
        }
        result.visible_sql = "SELECT " + StringUtil::Join(named_slots, ", ") + " FROM (" + visible_sql +
                             ") AS __sqlctx_visible(" + StringUtil::Join(slots, ", ") + ")";
    }
    if (grouped && restrict_groups) {
        // Keep every contributing row of each surviving group. A regular join
        // could multiply rows, and equality would discard the NULL group.
        if (visible.groups.grouping_sets.size() > 1) {
            throw BinderException("A restricted measure view requires a single grouping set");
        }
        auto groups = visible.Copy();
        auto &outputs = groups->Cast<SelectNode>().select_list;
        vector<string> keys;
        for (idx_t i = 0; i < aliases.size(); ++i) {
            if (!measures.count(i)) {
                keys.push_back("__rows." + QuoteName(aliases[i]) + " IS NOT DISTINCT FROM __groups." +
                               QuoteName(SqlctxName(outputs[i]->GetName())));
            }
        }
        // GROUP BY keys need not be in the public projection. Retain them
        // privately on both sides so a sibling group cannot reintroduce rows.
        for (auto &key : visible.groups.group_expressions) {
            if (key->GetExpressionClass() == ExpressionClass::CONSTANT) continue; // GROUP BY ordinal
            bool projected = false;
            for (idx_t i = 0; i < aliases.size(); ++i) {
                if (measures.count(i)) continue;
                projected |= key->ToString() == outputs[i]->ToString() ||
                             (key->GetExpressionClass() == ExpressionClass::COLUMN_REF &&
                              !key->Cast<ColumnRefExpression>().IsQualified() &&
                              StringUtil::CIEquals(SqlctxName(key->GetName()), SqlctxName(outputs[i]->GetName())));
            }
            if (projected) continue;
            auto name = "__sqlctx_group_key_" + to_string(outputs.size());
            while (!names.insert(name).second) name += "_";
            auto extra = key->Copy();
            extra->SetAlias(SqlctxIdentifier(name));
            rows.select_list.push_back(extra->Copy());
            outputs.push_back(std::move(extra));
            keys.push_back("__rows." + name + " IS NOT DISTINCT FROM __groups." + name);
        }
        source_sql = "SELECT __rows.* FROM (" + rows.ToString() + ") AS __rows WHERE EXISTS (SELECT 1 FROM (" +
                     groups->ToString() + ") AS __groups" +
                     (keys.empty() ? "" : " WHERE " + StringUtil::Join(keys, " AND ")) + ")";
    } else if (!grouped && restrict_groups) {
        // These modifiers apply to individual input rows before evaluation.
        source_sql = "SELECT * FROM (" + source_sql + ") AS __rows";
    }
    result.content = "{\"name\":" + JsonString(model_key) +
                      ",\"public_name\":" + JsonString(public_name) +
                      ",\"grouped\":" + (grouped ? "true" : "false") +
                      ",\"wildcard_projection\":" + (wildcard_projection ? "true" : "false") +
                      ",\"source_sql\":" + JsonString(source_sql) +
                      ",\"dimensions\":[" + StringUtil::Join(dimensions, ",") +
                      "],\"measures\":[" + StringUtil::Join(metrics, ",") +
                      "],\"projection_order\":[" + StringUtil::Join(projection_order, ",") +
                      "],\"materialized_measures\":[" + StringUtil::Join(materialized_measures, ",") +
                      "],\"visible_source_sql\":" + JsonString(result.visible_sql) +
                      ",\"window_source_sql\":" + JsonString(view_header + visible_sql) +
                      ",\"window_dimensions\":[" + StringUtil::Join(window_dimensions, ",") +
                      "],\"window_measures\":[" + StringUtil::Join(window_measures, ",") + "]}";
    result.definition_sql = view_header + render_projection(declared_projection);
    if (wildcard_projection) result.definition_sql += wildcard_marker;
    return result;
}

// semantic.<model> behaves like a view whose grain is the set of model
// dimensions the surrounding query uses. Each reference becomes a derived
// table; DuckDB keeps ownership of joins, outer aggregates and other SQL.
class SemanticRelations {
public:
    SemanticRelations(ClientContext &context, const SqlctxModelList &list, const SqlctxCatalogSnapshot &snapshot)
        : context(context) {
        auto current = SqlctxName(DatabaseManager::GetDefaultDatabase(context));
        auto catalog = make_uniq<RelationCatalog>();
        catalog->snapshot = snapshot;
        for (idx_t i = 0; i < list.count; ++i) catalog->models[list.models[i].name] = &list.models[i];
        catalogs[current] = std::move(catalog);
    }

    // Derived tables created for semantic relations, in creation order.
    struct CompiledRelation {
        reference<SubqueryRef> relation;
        const SqlctxCatalogSnapshot &snapshot;
        bool filter_source;
    };
    vector<CompiledRelation> relations;
    bool changed = false;
    bool measure_bindings = false;

    void RestoreFilterQueries(QueryNode &node) {
        if (filter_queries.empty()) return;
        std::function<void(unique_ptr<ParsedExpression> &)> visit = [&](unique_ptr<ParsedExpression> &expr) {
            if (expr->GetExpressionClass() == ExpressionClass::SUBQUERY) {
                auto &body = SubqueryBody(*expr);
                if (body->type == QueryNodeType::SELECT_NODE) {
                    auto &source = body->Cast<SelectNode>().from_table;
                    if (source && source->type == TableReferenceType::SUBQUERY) {
                        auto stored = filter_queries.find(SqlctxName(source->alias));
                        if (stored != filter_queries.end()) body = stored->second->Copy();
                    }
                }
                RestoreFilterQueries(*body);
            }
            ParsedExpressionIterator::EnumerateChildren(*expr, visit);
        };
        ParsedExpressionIterator::EnumerateQueryNodeChildren(node, visit);
    }

    void Query(QueryNode &node, CteNames ctes = {}) {
        for (auto &cte : node.cte_map.map) {
#if SQLCTX_NEW_IDENTIFIER_API
            Query(*cte.second->query_node, ctes);
#else
            Query(*cte.second->query->node, ctes);
#endif
            ctes.insert(SqlctxName(cte.first));
        }
        switch (node.type) {
        case QueryNodeType::SET_OPERATION_NODE:
            for (auto &child : node.Cast<SetOperationNode>().children) Query(*child, ctes);
            return;
        case QueryNodeType::RECURSIVE_CTE_NODE:
            ctes.insert(SqlctxName(node.Cast<RecursiveCTENode>().ctename));
            Query(*node.Cast<RecursiveCTENode>().left, ctes);
            Query(*node.Cast<RecursiveCTENode>().right, ctes);
            return;
        case QueryNodeType::CTE_NODE:
            Query(*node.Cast<CTENode>().query, ctes);
            ctes.insert(SqlctxName(node.Cast<CTENode>().ctename));
            Query(*node.Cast<CTENode>().child, ctes);
            return;
        case QueryNodeType::SELECT_NODE:
            Select(node.Cast<SelectNode>(), ctes);
            return;
        default:
            return;
        }
    }

private:
    struct RelationCatalog {
        SqlctxCatalogSnapshot snapshot;
        unique_ptr<ModelListOwner> list;
        case_insensitive_map_t<const SqlctxModelInfo *> models;
        unique_ptr<CatalogFieldsOwner> catalog;
        case_insensitive_map_t<case_insensitive_map_t<FieldInfo>> fields;
    };

    struct Relation {
        unique_ptr<TableRef> *slot;
        const SqlctxModelInfo *model;
        RelationCatalog *catalog;
        string alias;
        bool nullable;
        bool star = false;
        vector<string> fields;
        vector<unique_ptr<ParsedExpression>> filters;
    };

    struct StoredBinding {
        string catalog;
        string schema;
        string name;
        string alias;
    };

    ClientContext &context;
    case_insensitive_map_t<unique_ptr<RelationCatalog>> catalogs;
    case_insensitive_map_t<unique_ptr<QueryNode>> filter_queries;

    static unique_ptr<QueryNode> &SubqueryBody(ParsedExpression &expr) {
#if SQLCTX_NEW_EXPRESSION_API
        return expr.Cast<SubqueryExpression>().Subquery()->node;
#else
        return expr.Cast<SubqueryExpression>().subquery->node;
#endif
    }

    // The predicate belongs below aggregation, but its subquery is caller SQL.
    // Keep its AST across model compilation and source qualification so that
    // caller CTEs, temp tables and nested semantic queries retain their scope.
    void PreserveFilterQueries(ParsedExpression &expr, const CteNames &ctes) {
        if (expr.GetExpressionClass() == ExpressionClass::SUBQUERY) {
            auto &body = SubqueryBody(expr);
            auto key = "__sqlctx_filter_" + StringUtil::Replace(UUID::ToString(UUID::GenerateRandomUUID()), "-", "");
            auto inner = make_uniq<SelectStatement>();
            inner->node = body->Copy();
            auto wrapper = make_uniq<SelectNode>();
            wrapper->select_list.push_back(make_uniq<StarExpression>());
            wrapper->from_table = make_uniq<SubqueryRef>(std::move(inner), SqlctxIdentifier(key));
            auto start = relations.size();
            Query(*body, ctes);
            for (idx_t i = start; i < relations.size(); ++i) relations[i].filter_source = true;
            filter_queries[key] = std::move(body);
            body = std::move(wrapper);
        }
        ParsedExpressionIterator::EnumerateChildren(expr, [&](ParsedExpression &child) {
            PreserveFilterQueries(child, ctes);
        });
    }

    RelationCatalog &GetCatalog(string name) {
        if (name.empty()) name = SqlctxName(DatabaseManager::GetDefaultDatabase(context));
        auto entry = catalogs.find(name);
        if (entry != catalogs.end()) return *entry->second;
        auto catalog = make_uniq<RelationCatalog>();
        catalog->snapshot = ReadSqlctxCatalog(context, name);
        catalog->list = make_uniq<ModelListOwner>(catalog->snapshot.payload);
        for (idx_t i = 0; i < catalog->list->list.count; ++i) {
            auto &model = catalog->list->list.models[i];
            catalog->models[model.name] = &model;
        }
        auto &result = *catalog;
        catalogs[name] = std::move(catalog);
        return result;
    }

    // Selectable fields (dimensions and metrics), in SELECT * order.
    vector<string> Columns(const Relation &relation) {
        Info(relation, relation.model->name);
        vector<std::pair<idx_t, string>> ordered;
        for (auto &field : relation.catalog->fields[relation.model->name]) {
            if (field.second.position) ordered.emplace_back(field.second.position, field.first);
        }
        std::sort(ordered.begin(), ordered.end());
        vector<string> result;
        for (auto &field : ordered) result.push_back(field.second);
        return result;
    }

    const FieldInfo &Info(const Relation &relation, const string &field) {
        auto &catalog = relation.catalog->catalog;
        auto &fields = relation.catalog->fields;
        if (!catalog) {
            catalog = make_uniq<CatalogFieldsOwner>(relation.catalog->snapshot.payload);
            for (idx_t i = 0; i < catalog->result.count; ++i) {
                auto &entry = catalog->result.entries[i];
                string kind(entry.kind);
                if (!entry.model_name || (kind != "metric" && kind != "dimension")) continue;
                auto &info = fields[entry.model_name][entry.name];
                info.metric = kind == "metric";
                info.aggregation = entry.aggregation ? entry.aggregation : "";
                info.type = entry.semantic_type ? entry.semantic_type : "";
                info.position = entry.column_index;
            }
        }
        auto base = field;
        auto suffix = base.rfind("__");
        auto &model_fields = fields[relation.model->name];
        if (!model_fields.count(base) && suffix != string::npos) base.resize(suffix);
        return model_fields[base];
    }

    void Select(SelectNode &select, const CteNames &ctes) {
        vector<Relation> found;
        vector<StoredBinding> bindings;
        if (select.from_table) Collect(select.from_table, false, found, bindings, ctes);
        CheckOrdinaryViewMeasures(select, bindings, ctes);
        auto normalize = [&](unique_ptr<ParsedExpression> &expression) { StoredQualifiers(*expression, bindings); };
        Expressions(select, normalize);
        // Decide which predicates move into a model before lowering subqueries
        // inside them. Lowering records references to nodes in the caller AST.
        auto where = found.empty() ? nullptr : std::move(select.where_clause);
        auto nested = [&](unique_ptr<ParsedExpression> &expression) { Subqueries(*expression, ctes); };
        Expressions(select, nested);
        if (found.empty()) return;

        auto grain = [&](unique_ptr<ParsedExpression> &expression) { References(*expression, found, false); };
        Expressions(select, grain);
        if (select.from_table) UsingColumns(*select.from_table, found);
        for (auto &relation : found) {
            if (relation.star) {
                for (auto &field : Columns(relation)) AddField(relation, field);
            }
        }

        // Predicates on one relation's dimensions filter that relation before
        // grouping. They do not add to its grain.
        if (where) {
            vector<unique_ptr<ParsedExpression>> conjuncts;
            Conjuncts(std::move(where), conjuncts);
            vector<unique_ptr<ParsedExpression>> remaining;
            for (auto &conjunct : conjuncts) {
                auto target = FilterTarget(*conjunct, found, *select.from_table, ctes);
                if (target) {
                    if (conjunct->HasSubquery()) PreserveFilterQueries(*conjunct, ctes);
                    target->filters.push_back(std::move(conjunct));
                } else {
                    remaining.push_back(std::move(conjunct));
                }
            }
            for (auto &conjunct : remaining) {
                nested(conjunct);
                select.where_clause = select.where_clause
                    ? make_uniq<ConjunctionExpression>(ExpressionType::CONJUNCTION_AND, std::move(select.where_clause),
                                                       std::move(conjunct))
                    : std::move(conjunct);
            }
            if (select.where_clause) References(*select.where_clause, found, true);
        }
        for (auto &relation : found) {
            if (relation.fields.empty()) {
                throw BinderException("sqlctx: semantic.%s has no row grain. Select at least one of its "
                                      "dimensions or metrics, for example SELECT %s FROM semantic.%s",
                                      relation.model->name, Columns(relation).empty() ? "*" : Columns(relation)[0],
                                      relation.model->name);
            }
        }
        CheckReaggregation(select, found);
        for (auto &relation : found) Replace(relation);
    }

    void CheckOrdinaryViewMeasures(SelectNode &select, const vector<StoredBinding> &bindings, const CteNames &ctes) {
        // A native ordinary view exposes values, not a defining measure. Keep
        // this boundary explicit instead of letting DuckDB's unrelated list
        // aggregate overload report a type error for AGGREGATE(view_column).
        std::function<void(ParsedExpression &)> check = [&](ParsedExpression &expression) {
            if (expression.GetExpressionClass() == ExpressionClass::SUBQUERY ||
                expression.GetExpressionClass() == ExpressionClass::WINDOW) return;
            if (expression.GetExpressionClass() == ExpressionClass::FUNCTION && FunctionName(expression) == "aggregate") {
                auto &function = expression.Cast<FunctionExpression>();
#if SQLCTX_NEW_EXPRESSION_API
                auto &arguments = function.GetArguments();
                const ParsedExpression *argument = arguments.size() == 1 ? &arguments[0].GetExpression() : nullptr;
#else
                auto &arguments = function.children;
                const ParsedExpression *argument = arguments.size() == 1 ? arguments[0].get() : nullptr;
#endif
                if (argument && argument->GetExpressionClass() == ExpressionClass::COLUMN_REF) {
                    auto &column = argument->Cast<ColumnRefExpression>();
#if SQLCTX_NEW_EXPRESSION_API
                    auto &names = column.ColumnNames();
#else
                    auto &names = column.column_names;
#endif
                    auto field = SqlctxName(names.back());
                    auto qualifier = names.size() > 1 ? SqlctxName(names[names.size() - 2]) : string();
                    bool direct = false;
                    for (auto &binding : bindings) {
                        direct |= qualifier.empty() || StringUtil::CIEquals(qualifier, binding.alias);
                    }
                    if (!direct && select.from_table) {
                        std::function<void(TableRef &)> source = [&](TableRef &ref) {
                            if (ref.type == TableReferenceType::JOIN) {
                                auto &join = ref.Cast<JoinRef>();
                                source(*join.left);
                                source(*join.right);
                                return;
                            }
                            if (ref.type != TableReferenceType::BASE_TABLE) return;
                            auto &base = ref.Cast<BaseTableRef>();
#if SQLCTX_NEW_IDENTIFIER_API
                            auto &name = base.GetQualifiedName();
                            auto table = SqlctxName(name.Name());
                            if (name.Catalog().empty() && name.Schema().empty() && ctes.count(table)) return;
#else
                            auto table = base.table_name;
                            if (base.catalog_name.empty() && base.schema_name.empty() && ctes.count(table)) return;
#endif
                            auto alias = ref.alias.empty() ? table : SqlctxName(ref.alias);
                            if (!qualifier.empty() && !StringUtil::CIEquals(qualifier, alias)) return;
#if SQLCTX_NEW_IDENTIFIER_API
                            EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, name);
                            auto entry = Catalog::GetEntry(context, lookup, OnEntryNotFound::RETURN_NULL);
#else
                            EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, table);
                            auto entry = Catalog::GetEntry(context, base.catalog_name, base.schema_name, lookup,
                                                           OnEntryNotFound::RETURN_NULL);
#endif
                            if (!entry || entry->type != CatalogType::VIEW_ENTRY || SqlctxIsNativeMeasureView(*entry)) return;
                            auto &view = entry->Cast<ViewCatalogEntry>();
                            view.BindView(context);
                            auto columns = view.GetColumnInfo();
                            if (!columns) return;
                            for (auto &name : columns->names) {
                                if (StringUtil::CIEquals(field, SqlctxName(name))) {
                                    throw BinderException("Measure %s is read through %s, which does not define it", field, alias);
                                }
                            }
                        };
                        source(*select.from_table);
                    }
                }
            }
            ParsedExpressionIterator::EnumerateChildren(expression, [&](ParsedExpression &child) { check(child); });
        };
        auto visit = [&](unique_ptr<ParsedExpression> &expression) { check(*expression); };
        Expressions(select, visit);
    }

    template <class CALLBACK>
    void Expressions(SelectNode &select, CALLBACK &callback) {
        for (auto &expression : select.select_list) callback(expression);
        for (auto &expression : select.groups.group_expressions) callback(expression);
        if (select.where_clause) callback(select.where_clause);
        if (select.having) callback(select.having);
        if (select.qualify) callback(select.qualify);
        if (select.from_table) JoinConditions(*select.from_table, callback);
        ParsedExpressionIterator::EnumerateQueryNodeModifiers(select, callback);
    }

    template <class CALLBACK>
    void JoinConditions(TableRef &ref, CALLBACK &callback) {
        if (ref.type != TableReferenceType::JOIN) return;
        auto &join = ref.Cast<JoinRef>();
        if (join.condition) callback(join.condition);
        JoinConditions(*join.left, callback);
        JoinConditions(*join.right, callback);
    }

    void Subqueries(ParsedExpression &expression, const CteNames &ctes) {
        if (expression.GetExpressionClass() == ExpressionClass::SUBQUERY) {
#if SQLCTX_NEW_EXPRESSION_API
            Query(*expression.Cast<SubqueryExpression>().Subquery()->node, ctes);
#else
            Query(*expression.Cast<SubqueryExpression>().subquery->node, ctes);
#endif
        }
        ParsedExpressionIterator::EnumerateChildren(expression, [&](ParsedExpression &child) { Subqueries(child, ctes); });
    }

    void StoredQualifiers(ParsedExpression &expression, const vector<StoredBinding> &bindings) {
        if (expression.GetExpressionClass() == ExpressionClass::SUBQUERY) {
#if SQLCTX_NEW_EXPRESSION_API
            auto &query = *expression.Cast<SubqueryExpression>().Subquery()->node;
#else
            auto &query = *expression.Cast<SubqueryExpression>().subquery->node;
#endif
            StoredQueryQualifiers(query, bindings);
            return;
        }
        if (expression.GetExpressionClass() == ExpressionClass::COLUMN_REF) {
            auto &column = expression.Cast<ColumnRefExpression>();
#if SQLCTX_NEW_EXPRESSION_API
            auto &names = column.ColumnNamesMutable();
#else
            auto &names = column.column_names;
#endif
            if (names.size() == 3 || names.size() == 4) {
                for (auto &binding : bindings) {
                    if (!StringUtil::CIEquals(binding.alias, binding.name) ||
                        !StringUtil::CIEquals(SqlctxName(names[names.size() - 2]), binding.name) ||
                        !StringUtil::CIEquals(SqlctxName(names[names.size() - 3]), binding.schema) ||
                        (names.size() == 4 && !StringUtil::CIEquals(SqlctxName(names[0]), binding.catalog))) continue;
                    names.erase(names.begin(), names.end() - 2);
                    names[0] = SqlctxIdentifier(binding.alias);
                    break;
                }
            }
        }
        ParsedExpressionIterator::EnumerateChildren(expression, [&](ParsedExpression &child) { StoredQualifiers(child, bindings); });
    }

    void StoredQueryQualifiers(QueryNode &query, const vector<StoredBinding> &bindings) {
        // Qualified outer references retain their catalog identity across a
        // subquery boundary. Canonical model keys use the preserved SQL alias,
        // including correlations inside EXISTS and scalar SELECTs.
        ParsedExpressionIterator::EnumerateQueryNodeChildren(query,
            [&](unique_ptr<ParsedExpression> &expression) { StoredQualifiers(*expression, bindings); },
            [&](TableRef &table) {
                if (table.type == TableReferenceType::SUBQUERY) {
                    StoredQueryQualifiers(*table.Cast<SubqueryRef>().subquery->node, bindings);
                }
            });
    }

    void Collect(unique_ptr<TableRef> &slot, bool nullable, vector<Relation> &found,
                 vector<StoredBinding> &bindings, const CteNames &ctes) {
        auto &ref = *slot;
        switch (ref.type) {
        case TableReferenceType::JOIN: {
            auto &join = ref.Cast<JoinRef>();
            bool left_nullable = join.type == JoinType::RIGHT || join.type == JoinType::OUTER;
            bool right_nullable = join.type == JoinType::LEFT || join.type == JoinType::OUTER;
            Collect(join.left, nullable || left_nullable, found, bindings, ctes);
            Collect(join.right, nullable || right_nullable, found, bindings, ctes);
            return;
        }
        case TableReferenceType::SUBQUERY:
            Query(*ref.Cast<SubqueryRef>().subquery->node, ctes);
            return;
        case TableReferenceType::SHOW_REF: {
            auto &show = ref.Cast<ShowRef>();
            if (show.query) Query(*show.query, ctes);
            return;
        }
        case TableReferenceType::BASE_TABLE:
            break;
        default:
            return;
        }
        auto &table = ref.Cast<BaseTableRef>();
#if SQLCTX_QUALIFIED_TABLE_API
        auto name = SqlctxName(table.Table());
        auto schema = SqlctxName(table.GetQualifiedName().Schema());
        auto catalog_name = SqlctxName(table.GetQualifiedName().Catalog());
#else
        auto name = table.table_name;
        auto schema = table.schema_name;
        auto catalog_name = table.catalog_name;
#endif
        if (catalog_name.empty() && schema.empty() && ctes.count(name)) return;
        auto &current = GetCatalog("");
        string model_key;
        SqlctxMeasureTarget target;
        optional_ptr<SqlctxStoredView> stored;
        if (current.snapshot.definitions) {
            // Native objects, including temporary views, retain precedence.
            auto lookup_catalog = catalog_name;
            if (lookup_catalog.empty() && StringUtil::CIEquals(schema, DEFAULT_SCHEMA)) {
                lookup_catalog = SqlctxName(DatabaseManager::GetDefaultDatabase(context));
            }
#if SQLCTX_NEW_IDENTIFIER_API
            EntryLookupInfo lookup(CatalogType::TABLE_ENTRY,
                                  QualifiedName(Identifier(lookup_catalog), Identifier(schema), Identifier(name)));
            auto physical = Catalog::GetEntry(context, lookup, OnEntryNotFound::RETURN_NULL);
#else
            EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, name);
            auto physical = Catalog::GetEntry(context, lookup_catalog, schema, lookup, OnEntryNotFound::RETURN_NULL);
#endif
            if (physical && physical->temporary && SqlctxIsNativeMeasureView(*physical)) {
                ResolveSqlctxMeasureView(context, catalog_name, schema, name, target, model_key);
            } else if (!physical) {
                stored = FindSqlctxStoredView(context, *current.snapshot.definitions, catalog_name, schema, name);
            }
            if (stored) {
                target.catalog = stored->catalog;
                target.schema = stored->schema;
                target.name = stored->name;
                model_key = stored->key;
            }
        } else {
            ResolveSqlctxMeasureView(context, catalog_name, schema, name, target, model_key);
        }
        if (!model_key.empty()) {
            if (!stored) RefreshSqlctxNativeMeasureView(context, target);
            auto alias = ref.alias.empty() ? name : SqlctxName(ref.alias);
            bindings.push_back({target.catalog, target.schema, target.name, alias});
            if (!current.models.count(model_key)) {
                if (!stored) throw InternalException("Native measure view missing from compiler snapshot");
                Parser parser(SqlctxBuiltinParserOptions());
                parser.ParseQuery(stored->definition_sql);
                if (parser.statements.size() != 1 || parser.statements[0]->type != StatementType::CREATE_STATEMENT ||
                    parser.statements[0]->Cast<CreateStatement>().info->type != CatalogType::VIEW_ENTRY) {
                    throw InvalidInputException("Stored definition for '%s' must be one CREATE VIEW statement", stored->name);
                }
                auto &view = parser.statements.at(0)->Cast<CreateStatement>().info->Cast<CreateViewInfo>();
                auto replacement = make_uniq<SubqueryRef>(std::move(view.query), SqlctxIdentifier(alias));
                replacement->column_name_alias = view.aliases;
                Query(*replacement->subquery->node, ctes);
                slot = std::move(replacement);
            } else {
                measure_bindings = true;
#if SQLCTX_QUALIFIED_TABLE_API
                table.SetQualifiedName(Identifier(), Identifier(), Identifier(model_key));
#else
                table.catalog_name.clear();
                table.schema_name.clear();
                table.table_name = model_key;
#endif
                table.alias = SqlctxIdentifier(alias);
            }
            changed = true;
            return;
        }
        if (!StringUtil::CIEquals(schema, "semantic")) return;
        // A user-created semantic schema keeps its physical relations.
        if (SqlctxPhysicalRelationExists(context, name, catalog_name)) return;
        auto &catalog = GetCatalog(catalog_name);
        auto &models = catalog.models;
        auto entry = models.find(name);
        if (entry == models.end()) {
            vector<string> names;
            for (auto &model : models) names.push_back(model.first);
            auto close = StringUtil::TopNLevenshtein(names, name, 3);
            throw BinderException("sqlctx: no semantic model named '%s'%s", name,
                                  close.empty() ? "" : ". Did you mean " + StringUtil::Join(close, ", ") + "?");
        }
        // Measure views have query-scoped AGGREGATE semantics. Keep current-
        // catalog references intact for the whole-query compiler instead of
        // computing their metrics in a derived table below AGGREGATE.
        if (entry->second->is_measure_view && StringUtil::CIEquals(catalog.snapshot.catalog,
                SqlctxName(DatabaseManager::GetDefaultDatabase(context)))) return;
        Relation relation;
        relation.slot = &slot;
        relation.model = entry->second;
        relation.catalog = &catalog;
        relation.alias = ref.alias.empty() ? string(entry->second->name) : SqlctxName(ref.alias);
        relation.nullable = nullable;
        found.push_back(std::move(relation));
    }

    // Resolve a column reference to a relation field. Rewrites semantic.model.field
    // to alias.field and canonicalizes field names.
    Relation *Resolve(ColumnRefExpression &column, vector<Relation> &found, string &field) {
#if SQLCTX_NEW_EXPRESSION_API
        auto &names = column.ColumnNamesMutable();
#else
        auto &names = column.column_names;
#endif
        Relation *relation = nullptr;
        if (names.size() >= 3 && StringUtil::CIEquals(SqlctxName(names[names.size() - 3]), "semantic")) {
            for (auto &candidate : found) {
                if (StringUtil::CIEquals(candidate.model->name, SqlctxName(names[names.size() - 2])) &&
                    StringUtil::CIEquals(candidate.alias, candidate.model->name)) {
                    relation = &candidate;
                }
            }
            if (!relation) return nullptr;
            bool current_catalog = names.size() == 3 ||
                (names.size() == 4 && StringUtil::CIEquals(SqlctxName(names[0]),
                    relation->catalog->snapshot.catalog));
            if (!current_catalog) {
                throw BinderException("Semantic column qualifier must name the relation's database");
            }
            names.erase(names.begin(), names.end() - 2);
        } else if (names.size() >= 3) {
            for (auto &candidate : found) {
                if (StringUtil::CIEquals(candidate.alias, SqlctxName(names[names.size() - 2]))) {
                    throw BinderException("Column qualifier does not match the semantic relation");
                }
            }
            return nullptr;
        } else if (names.size() == 2) {
            for (auto &candidate : found) {
                if (StringUtil::CIEquals(candidate.alias, SqlctxName(names[0]))) relation = &candidate;
            }
            if (!relation) return nullptr;
        } else if (names.size() == 1) {
            for (auto &candidate : found) {
                auto name = SqlctxName(names[0]);
                if (!CanonicalField(candidate.model, name)) continue;
                if (relation) {
                    throw BinderException("sqlctx: field '%s' is ambiguous between semantic.%s and semantic.%s; "
                                          "qualify it", name, relation->model->name, candidate.model->name);
                }
                relation = &candidate;
            }
            if (!relation) {
                // An unknown grain on a field of exactly one relation is a
                // semantic reference, not a column of another source.
                auto name = SqlctxName(names[0]);
                auto suffix = name.rfind("__");
                for (auto &candidate : found) {
                    auto base = suffix == string::npos ? string() : name.substr(0, suffix);
                    if (!base.empty() && CanonicalField(candidate.model, base)) {
                        throw BinderException(UnknownFieldMessage(*candidate.model, name,
                            SqlctxMeasureModelNames(context, candidate.catalog->snapshot)));
                    }
                }
                return nullptr;
            }
        } else {
            return nullptr;
        }
        field = SqlctxName(names.back());
        if (!CanonicalField(relation->model, field)) {
            throw BinderException(UnknownFieldMessage(*relation->model, field,
                SqlctxMeasureModelNames(context, relation->catalog->snapshot)));
        }
        return relation;
    }

    // JOIN ... USING (name) reads that column from both sides. Relations
    // outside the join's operands do not join on it.
    void UsingColumns(TableRef &ref, vector<Relation> &found) {
        if (ref.type != TableReferenceType::JOIN) return;
        auto &join = ref.Cast<JoinRef>();
        for (auto &column : join.using_columns) {
            for (auto &relation : found) {
                auto field = SqlctxName(column);
                if (Contains(ref, relation) && CanonicalField(relation.model, field)) AddField(relation, field);
            }
        }
        UsingColumns(*join.left, found);
        UsingColumns(*join.right, found);
    }

    bool Contains(TableRef &ref, const Relation &relation) {
        if (relation.slot->get() == &ref) return true;
        if (ref.type != TableReferenceType::JOIN) return false;
        auto &join = ref.Cast<JoinRef>();
        return Contains(*join.left, relation) || Contains(*join.right, relation);
    }

    bool HasField(Relation &relation, const string &field) {
        for (auto &existing : relation.fields) {
            if (StringUtil::CIEquals(existing, field)) return true;
        }
        return false;
    }

    void AddField(Relation &relation, const string &field) {
        if (!HasField(relation, field)) relation.fields.push_back(field);
    }

    void LocalSources(TableRef &ref, case_insensitive_set_t &names) {
        if (!ref.alias.empty()) names.insert(SqlctxName(ref.alias));
        if (ref.type == TableReferenceType::JOIN) {
            auto &join = ref.Cast<JoinRef>();
            LocalSources(*join.left, names);
            LocalSources(*join.right, names);
        } else if (ref.type == TableReferenceType::BASE_TABLE && ref.alias.empty()) {
            auto &table = ref.Cast<BaseTableRef>();
#if SQLCTX_QUALIFIED_TABLE_API
            names.insert(SqlctxName(table.Table()));
#else
            names.insert(table.table_name);
#endif
        }
    }

    // Only qualified references not shadowed by a nearer FROM scope can
    // contribute to the outer grain. DuckDB resolves unqualified inner names.
    void Correlations(QueryNode &node, vector<Relation> &found, bool filter, case_insensitive_set_t local) {
        if (node.type == QueryNodeType::SET_OPERATION_NODE) {
            for (auto &child : node.Cast<SetOperationNode>().children) Correlations(*child, found, filter, local);
        } else if (node.type == QueryNodeType::SELECT_NODE) {
            auto &select = node.Cast<SelectNode>();
            if (select.from_table) LocalSources(*select.from_table, local);
            auto visit = [&](unique_ptr<ParsedExpression> &child) { References(*child, found, filter, &local); };
            Expressions(select, visit);
        }
    }

    void References(ParsedExpression &expression, vector<Relation> &found, bool filter,
                    const case_insensitive_set_t *local = nullptr) {
        if (expression.GetExpressionClass() == ExpressionClass::COLUMN_REF) {
            auto &column = expression.Cast<ColumnRefExpression>();
            if (local) {
#if SQLCTX_NEW_EXPRESSION_API
                auto &names = column.ColumnNames();
#else
                auto &names = column.column_names;
#endif
                if (names.size() < 2 || local->count(SqlctxName(names[names.size() - 2]))) return;
            }
            string field;
            auto relation = Resolve(column, found, field);
            if (!relation) return;
            if (filter && !HasField(*relation, field) && !Info(*relation, field).metric) {
                throw BinderException("sqlctx: WHERE cannot filter %s.%s without changing the query grain. "
                                      "Filter that model separately or group by the dimension", relation->alias, field);
            }
            AddField(*relation, field);
            return;
        }
        if (!local && expression.GetExpressionClass() == ExpressionClass::STAR) {
            auto name = StarRelation(expression);
            for (auto &relation : found) {
                if (name.empty() || StringUtil::CIEquals(name, relation.alias)) relation.star = true;
            }
        }
        if (expression.GetExpressionClass() == ExpressionClass::SUBQUERY) {
            Correlations(*SubqueryBody(expression), found, filter, local ? *local : case_insensitive_set_t {});
        }
        ParsedExpressionIterator::EnumerateChildren(expression, [&](ParsedExpression &child) {
            References(child, found, filter, local);
        });
    }

    void Conjuncts(unique_ptr<ParsedExpression> expression, vector<unique_ptr<ParsedExpression>> &result) {
        if (expression->GetExpressionType() != ExpressionType::CONJUNCTION_AND) {
            result.push_back(std::move(expression));
            return;
        }
        ParsedExpressionIterator::EnumerateChildren(*expression, [&](unique_ptr<ParsedExpression> &child) {
            Conjuncts(std::move(child), result);
        });
    }

    // Moving an unqualified predicate below a join would remove DuckDB's
    // ambiguity check. Only do that if the other sources cannot own the name.
    bool OtherSourceMayBind(TableRef &ref, vector<Relation> &found, const CteNames &ctes, const string &field) {
        if (ref.type == TableReferenceType::JOIN) {
            auto &join = ref.Cast<JoinRef>();
            return OtherSourceMayBind(*join.left, found, ctes, field) ||
                   OtherSourceMayBind(*join.right, found, ctes, field);
        }
        for (auto &relation : found) {
            if (relation.slot->get() == &ref) return false; // Resolve already checked semantic sources.
        }
        if (ref.type != TableReferenceType::BASE_TABLE || !ref.column_name_alias.empty()) return true;
        auto &table = ref.Cast<BaseTableRef>();
#if SQLCTX_QUALIFIED_TABLE_API
        auto name = SqlctxName(table.Table());
        if (!table.GetQualifiedName().Catalog().empty() || !table.GetQualifiedName().Schema().empty()) return true;
#else
        auto name = table.table_name;
        if (!table.catalog_name.empty() || !table.schema_name.empty()) return true;
#endif
        SqlctxPhysicalRelation physical;
        return ctes.count(name) || !SqlctxFindPhysicalRelation(context, name, physical) || physical.HasColumn(field);
    }

    bool IsAggregateCall(ParsedExpression &expression) {
        if (IsAggregateFunction(FunctionName(expression))) return true;
        auto &call = expression.Cast<FunctionExpression>();
#if SQLCTX_NEW_IDENTIFIER_API
        EntryLookupInfo lookup(CatalogType::AGGREGATE_FUNCTION_ENTRY, call.GetQualifiedName());
        auto entry = Catalog::GetEntry(context, lookup, OnEntryNotFound::RETURN_NULL);
#else
        EntryLookupInfo lookup(CatalogType::AGGREGATE_FUNCTION_ENTRY, call.function_name);
        auto entry = Catalog::GetEntry(context, call.catalog, call.schema, lookup, OnEntryNotFound::RETURN_NULL);
#endif
        return entry && entry->type == CatalogType::AGGREGATE_FUNCTION_ENTRY;
    }

    // Visit the outer argument of IN/ANY, leaving the nested query in its
    // own scope. The compiler validates correlations before moving the filter.
    Relation *FilterTarget(ParsedExpression &predicate, vector<Relation> &found, TableRef &from, const CteNames &ctes) {
        Relation *target = nullptr;
        bool pushable = true;
        bool needs_grain = false;
        std::function<void(ParsedExpression &)> visit = [&](ParsedExpression &expression) {
            if (!pushable) return;
            switch (expression.GetExpressionClass()) {
            case ExpressionClass::WINDOW:
            case ExpressionClass::STAR:
                pushable = false;
                return;
            case ExpressionClass::FUNCTION:
                if (IsAggregateCall(expression)) {
                    pushable = false;
                    return;
                }
                break;
            case ExpressionClass::COLUMN_REF: {
                string field;
                auto &column = expression.Cast<ColumnRefExpression>();
                auto relation = Resolve(column, found, field);
                if (!relation || relation->nullable || Info(*relation, field).metric ||
                    (target && target != relation)) {
                    pushable = false;
                } else if (!column.IsQualified() && from.type == TableReferenceType::JOIN &&
                           OtherSourceMayBind(from, found, ctes, field)) {
                    if (!HasField(*relation, field)) {
                        throw BinderException("sqlctx: WHERE field '%s' may be ambiguous in a join. Qualify it as %s.%s",
                                              field, relation->alias, field);
                    }
                    pushable = false;
                }
                if (relation && !HasField(*relation, field)) needs_grain = true;
                target = relation;
                return;
            }
            default:
                break;
            }
            ParsedExpressionIterator::EnumerateChildren(expression, visit);
        };
        visit(predicate);
        if (target && !needs_grain && predicate.HasSubquery()) return nullptr;
        return pushable ? target : nullptr;
    }

    bool Reaggregatable(const string &function, const FieldInfo &metric) {
        if (!metric.type.empty() && metric.type != "simple") return false;
        auto aggregation = StringUtil::Lower(metric.aggregation);
        if (function == "sum") return aggregation == "sum" || aggregation == "count";
        if (function == "min" || function == "max") return aggregation == function;
        return false;
    }

    // Aggregating a metric again is exact when each group holds one relation
    // row, or when the metric's own aggregation composes (SUM of SUM/COUNT,
    // MIN of MIN, MAX of MAX). Anything else silently computes a different number.
    void CheckReaggregation(SelectNode &select, vector<Relation> &found) {
        case_insensitive_map_t<case_insensitive_set_t> grouped;
        auto group = [&](ParsedExpression &expression) {
            auto target = &expression;
            if (target->GetExpressionClass() == ExpressionClass::CONSTANT) {
                auto &constant = target->Cast<ConstantExpression>();
                int64_t ordinal;
#if SQLCTX_LITERAL_API
                if (!constant.GetLiteral().TryGetInt64(ordinal)) return;
#else
                auto type = constant.value.type().id();
                if (constant.value.IsNull() || (type != LogicalTypeId::INTEGER && type != LogicalTypeId::BIGINT)) return;
                ordinal = constant.value.GetValue<int64_t>();
#endif
                if (ordinal < 1 || idx_t(ordinal) > select.select_list.size()) return;
                // A preceding star changes positions during binding. Leave that
                // proof to DuckDB rather than treating the unexpanded slot as a field.
                for (idx_t i = 0; i < idx_t(ordinal); ++i) {
                    if (select.select_list[i]->GetExpressionClass() == ExpressionClass::STAR) return;
                }
                target = select.select_list[idx_t(ordinal) - 1].get();
            }
            if (target->GetExpressionClass() != ExpressionClass::COLUMN_REF) return;
            string field;
            auto relation = Resolve(target->Cast<ColumnRefExpression>(), found, field);
            if (relation) grouped[relation->alias].insert(field);
        };
        bool group_all = select.aggregate_handling == AggregateHandling::FORCE_AGGREGATES;
        for (idx_t i = 0; i < select.groups.group_expressions.size(); ++i) {
            // A rollup or grouping set can remove dimensions: only fields
            // present in every set prove that each outer group holds one row.
            bool always_grouped = true;
            for (auto &set : select.groups.grouping_sets) {
                bool present = false;
                for (auto index : set) present |= idx_t(index) == i;
                if (!present) always_grouped = false;
            }
            if (always_grouped) group(*select.groups.group_expressions[i]);
        }
        if (group_all) {
            for (auto &expression : select.select_list) group(*expression);
        }
        std::function<void(ParsedExpression &, const string &)> visit = [&](ParsedExpression &expression,
                                                                               const string &aggregate) {
            switch (expression.GetExpressionClass()) {
            case ExpressionClass::WINDOW: {
                if (expression.GetExpressionType() != ExpressionType::WINDOW_AGGREGATE) break;
                // Only PARTITION BY fixes the grain for a window. ORDER BY
                // orders its rows, and integer partition keys are constants.
                auto &window = expression.Cast<WindowExpression>();
                auto outer_groups = std::move(grouped);
                grouped.clear();
#if SQLCTX_NEW_EXPRESSION_API
                for (auto &part : window.Partitions()) {
                    if (part->GetExpressionClass() == ExpressionClass::COLUMN_REF) group(*part);
                }
                auto name = StringUtil::Lower(SqlctxName(window.FunctionName()));
                for (auto &arg : window.GetArgumentsMutable()) visit(*arg.GetExpressionMutable(), name);
#else
                for (auto &part : window.partitions) {
                    if (part->GetExpressionClass() == ExpressionClass::COLUMN_REF) group(*part);
                }
                auto name = StringUtil::Lower(window.function_name);
                for (auto &arg : window.children) visit(*arg, name);
#endif
                grouped = std::move(outer_groups);
                return;
            }
            case ExpressionClass::SUBQUERY:
                return;
            case ExpressionClass::FUNCTION: {
                auto name = FunctionName(expression);
                if (aggregate.empty() && IsAggregateCall(expression)) {
                    ParsedExpressionIterator::EnumerateChildren(expression, [&](ParsedExpression &child) {
                        visit(child, name);
                    });
                    return;
                }
                break;
            }
            case ExpressionClass::COLUMN_REF: {
                if (aggregate.empty()) return;
                string field;
                auto relation = Resolve(expression.Cast<ColumnRefExpression>(), found, field);
                if (!relation || !Info(*relation, field).metric) return;
                bool single_row_groups = true;
                for (auto &dimension : relation->fields) {
                    if (!Info(*relation, dimension).metric && !grouped[relation->alias].count(dimension)) {
                        single_row_groups = false;
                    }
                }
                if (single_row_groups || Reaggregatable(aggregate, Info(*relation, field))) return;
                throw BinderException("sqlctx: %s(%s) re-aggregates metric %s.%s over the grain of semantic.%s, "
                                      "which gives a different result than the metric itself. Select %s directly "
                                      "and group by the dimensions you need",
                                      aggregate, field, relation->model->name, field, relation->model->name, field);
            }
            default:
                break;
            }
            ParsedExpressionIterator::EnumerateChildren(expression, [&](ParsedExpression &child) {
                visit(child, aggregate);
            });
        };
        for (auto &expression : select.select_list) visit(*expression, "");
        if (select.having) visit(*select.having, "");
        if (select.qualify) visit(*select.qualify, "");
        ParsedExpressionIterator::EnumerateQueryNodeModifiers(select, [&](unique_ptr<ParsedExpression> &child) {
            visit(*child, "");
        });
    }

    void Replace(Relation &relation) {
        string sql = "SELECT ";
        for (idx_t i = 0; i < relation.fields.size(); ++i) {
            if (i) sql += ", ";
            sql += QuoteName(relation.alias) + "." + QuoteName(relation.fields[i]) + " AS " +
                   QuoteName(relation.fields[i]);
        }
        // The compiler sees one catalog at a time. The host resolves the owner
        // first; only its semantic schema/model name belongs in compiler SQL.
        auto source = "semantic." + QuoteName(relation.model->name) + " AS " + QuoteName(relation.alias);
        sql += " FROM " + source;
        for (idx_t i = 0; i < relation.filters.size(); ++i) {
            sql += (i ? " AND (" : " WHERE (") + relation.filters[i]->ToString() + ")";
        }
        Parser parser(SqlctxBuiltinParserOptions());
        parser.ParseQuery("SELECT * FROM (" + sql + ") AS " + QuoteName(relation.alias));
        auto &wrapper = parser.statements.at(0)->Cast<SelectStatement>().node->Cast<SelectNode>();
        *relation.slot = std::move(wrapper.from_table);
        relations.push_back({(*relation.slot)->Cast<SubqueryRef>(), relation.catalog->snapshot, false});
    }
};

class SqlctxBindState : public ClientContextState {
public:
    explicit SqlctxBindState(unique_ptr<ParserExtensionParseData> data) : data(std::move(data)) {}
    void QueryEnd() override { data.reset(); }
    unique_ptr<ParserExtensionParseData> data;
};

// Keep the native container intact: DuckDB owns destination names, column
// mapping, RETURNING, write properties, transactions and view persistence.
SelectStatement *QueryInStatement(SQLStatement &statement, bool include_insert_ctes = false) {
    if (statement.type == StatementType::EXPLAIN_STATEMENT) {
        return QueryInStatement(*statement.Cast<ExplainStatement>().stmt, include_insert_ctes);
    }
    if (statement.type == StatementType::SELECT_STATEMENT) {
        return &statement.Cast<SelectStatement>();
    }
    if (statement.type == StatementType::CREATE_STATEMENT) {
        auto &info = *statement.Cast<CreateStatement>().info;
        if (info.type == CatalogType::VIEW_ENTRY) return info.Cast<CreateViewInfo>().query.get();
        if (info.type == CatalogType::TABLE_ENTRY) return info.Cast<CreateTableInfo>().query.get();
        if (info.type == CatalogType::TYPE_ENTRY && info.Cast<CreateTypeInfo>().query) {
            return QueryInStatement(*info.Cast<CreateTypeInfo>().query, include_insert_ctes);
        }
    }
    if (statement.type == StatementType::INSERT_STATEMENT) {
#if SQLCTX_INSERT_QUERY_NODE
        auto &insert = *statement.Cast<InsertStatement>().node;
#else
        auto &insert = statement.Cast<InsertStatement>();
#endif
        auto &query = insert.select_statement;
        if (query && include_insert_ctes && !insert.cte_map.map.empty()) {
            // WITH before INSERT is an outer scope. Preserve it around the
            // source SELECT instead of merging it with that SELECT's own WITH.
            auto wrapper = make_uniq<SelectNode>();
            wrapper->select_list.push_back(make_uniq<StarExpression>());
            wrapper->cte_map = std::move(insert.cte_map);
            auto inner = make_uniq<SelectStatement>();
            inner->node = std::move(query->node);
            wrapper->from_table = make_uniq<SubqueryRef>(std::move(inner), "__sqlctx_insert_source");
            query->node = std::move(wrapper);
        }
        return query.get();
    }
    return nullptr;
}

using SqlctxCompileCallback = std::function<string(const SqlctxCatalogSnapshot &, const string &)>;

unique_ptr<QueryNode> CompileSemanticSelect(ClientContext &context, const SqlctxCatalogSnapshot &snapshot, const string &sql,
                                           bool validate_view_warnings = false,
                                           const SqlctxCompileCallback *compile = nullptr) {
    string warnings;
    auto compile_query = [&](const SqlctxCatalogSnapshot &source) {
        return compile ? (*compile)(source, sql)
                       : CompileSqlctxWithWarnings(source, sql, &warnings, !validate_view_warnings);
    };
    string compiled;
    if (validate_view_warnings && !snapshot.view_payload.empty()) {
        // A DuckDB view would persist a caller's row-filter literals. Bind
        // without an identity so protected models fail closed at CREATE.
        auto definition = snapshot;
        definition.payload = snapshot.view_payload;
        compiled = compile_query(definition);
    } else {
        compiled = compile_query(snapshot);
    }
    if (validate_view_warnings && !warnings.empty()) {
        // Definition diagnostics belong to CREATE VIEW. Persist only the
        // compiled query so later reads cannot replay them under new settings.
        HandleSqlctxWarnings(context, warnings);
    }
    Parser parser(SqlctxContextParserOptions(context));
    parser.ParseQuery(compiled);
    if (parser.statements.size() != 1 || parser.statements[0]->type != StatementType::SELECT_STATEMENT) {
        throw BinderException("sqlctx rewrite must produce one SELECT statement");
    }
    auto node = std::move(parser.statements[0]->Cast<SelectStatement>().node);
    LowerSqlctxAggregateDecorations(context, *node);
    return node;
}

bool IsExecutingViewDefinition(SQLStatement &statement) {
    if (statement.type == StatementType::EXPLAIN_STATEMENT) {
        auto &explain = statement.Cast<ExplainStatement>();
        return explain.explain_type == ExplainType::EXPLAIN_ANALYZE && IsExecutingViewDefinition(*explain.stmt);
    }
    return statement.type == StatementType::CREATE_STATEMENT &&
           statement.Cast<CreateStatement>().info->type == CatalogType::VIEW_ENTRY;
}

void UpdateCompiledViewSQL(SQLStatement &statement) {
    if (statement.type == StatementType::EXPLAIN_STATEMENT) {
        UpdateCompiledViewSQL(*statement.Cast<ExplainStatement>().stmt);
    } else if (statement.type == StatementType::CREATE_STATEMENT) {
        auto &info = *statement.Cast<CreateStatement>().info;
        if (info.type == CatalogType::VIEW_ENTRY) {
            // The extension grammar does not populate DuckDB's original-SQL
            // field. Persist the SQL that agrees with the compiled view AST.
            info.sql = info.ToString();
        }
    }
}

unique_ptr<SQLStatement> CompileSemanticStatement(ClientContext &context, SQLStatement &statement,
                                                 const SqlctxCatalogSnapshot &snapshot,
                                                 bool explicit_semantic = false,
                                                 const SqlctxModelList *cached_models = nullptr,
                                                 const SqlctxCompileCallback *compile = nullptr) {
    auto rewritten = statement.Copy();
    auto query = QueryInStatement(*rewritten, true);
    if (!query) return nullptr;
    // A native VIEW validates but never executes its defining SELECT. Reject
    // strict warnings before publishing it; ordinary EXPLAIN remains inert.
    bool validate_view_warnings = IsExecutingViewDefinition(statement);
    bool pivot = LowerSqlctxMeasurePivots(context, *query->node, snapshot);
    unique_ptr<ModelListOwner> owned_models;
    if (!cached_models) owned_models = make_uniq<ModelListOwner>(snapshot.payload);
    auto &models = cached_models ? *cached_models : owned_models->list;
    // DuckDB represents DESCRIBE tbl as a SHOW_REF wrapping SELECT * FROM tbl.
    // Send its inner query to Ossie's discovery path, before the general SQL
    // rewrite would interpret a projected measure as a request to evaluate it.
    if (query->node->type == QueryNodeType::SELECT_NODE) {
        auto &table = query->node->Cast<SelectNode>().from_table;
        if (table && table->type == TableReferenceType::SHOW_REF) {
            auto &show = table->Cast<ShowRef>();
            if (show.query && show.show_type == ShowType::DESCRIBE) {
                unordered_set<const TableRef *> compiled;
                SemanticReferences refs(context, models, snapshot, false, compiled);
                refs.Query(*show.query);
                if (refs.ossie_dataset) {
                    query->node = CompileSemanticSelect(context, snapshot, "DESCRIBE " + show.query->ToString(),
                                                        validate_view_warnings, compile);
                    return rewritten;
                }
            }
        }
    }
    SemanticRelations relations(context, models, snapshot);
    relations.Query(*query->node);
    unordered_set<const TableRef *> derived;
    for (auto &relation : relations.relations) derived.insert(&relation.relation.get());
    SemanticReferences references(context, models, snapshot, explicit_semantic, derived);
    bool found = references.Query(*query->node) || explicit_semantic || relations.measure_bindings;
    references.ThrowUnknownField(found);
    for (auto &relation : relations.relations) {
        bool attached = !StringUtil::CIEquals(relation.snapshot.catalog,
                                              SqlctxName(DatabaseManager::GetDefaultDatabase(context)));
        // A whole-query rewrite already compiles current-catalog relations.
        // Compile attached relations separately before giving that compiler
        // their fully qualified physical SQL.
        if (found && !attached && !relation.filter_source) continue;
        auto &subquery = *relation.relation.get().subquery;
        subquery.node = CompileSemanticSelect(context, relation.snapshot, subquery.node->ToString(), validate_view_warnings,
                                             compile);
        // A caller CTE or temporary table must not become the model's row
        // source merely because USE made its catalog the current one.
        QualifySqlctxSources(context, *subquery.node, relation.snapshot.catalog);
    }
    if (!found) {
        if (relations.relations.empty() && !relations.changed && !pivot) return nullptr;
        // Only semantic relations: compile each derived table and leave the
        // rest of the statement, including DESCRIBE/SUMMARIZE, to DuckDB.
        relations.RestoreFilterQueries(*query->node);
        UpdateCompiledViewSQL(*rewritten);
        return rewritten;
    }
    query->node = CompileSemanticSelect(context, snapshot, query->ToString(), validate_view_warnings, compile);
    relations.RestoreFilterQueries(*query->node);
    UpdateCompiledViewSQL(*rewritten);
    return rewritten;
}

// Autocomplete can parse SHOW MODELS as a native SHOW/DESCRIBE reference before
// our parser sees it. Recognize that AST, without reparsing the current query.
unique_ptr<SQLStatement> SemanticShowStatement(SQLStatement &statement) {
    if (statement.type != StatementType::SELECT_STATEMENT) return nullptr;
    auto &node = *statement.Cast<SelectStatement>().node;
    if (node.type != QueryNodeType::SELECT_NODE) return nullptr;
    auto &select = node.Cast<SelectNode>();
    if (!select.from_table || select.from_table->type != TableReferenceType::SHOW_REF) return nullptr;
    auto &show = select.from_table->Cast<ShowRef>();
#if SQLCTX_NEW_IDENTIFIER_API
    if (show.show_type != ShowType::SHOW || !show.GetCatalogName().empty() || !show.GetSchemaName().empty()) {
        return nullptr;
    }
    auto name = SqlctxName(show.GetTableName());
#else
    // The stable AST represents SHOW name and DESCRIBE name identically.
    // Consult only this statement's preserved source to distinguish them.
    auto source = statement.query;
    if (statement.stmt_location < source.size()) {
        source = source.substr(statement.stmt_location, statement.stmt_length ? statement.stmt_length : string::npos);
    }
    auto tokens = Tokens(source);
    if (!Keyword(tokens, 0, "SHOW")) return nullptr;
    string name = show.table_name;
    if (show.query && show.query->type == QueryNodeType::SELECT_NODE) {
        auto &inner = show.query->Cast<SelectNode>();
        if (!inner.from_table || inner.from_table->type != TableReferenceType::BASE_TABLE) return nullptr;
        auto &table = inner.from_table->Cast<BaseTableRef>();
        if (!table.catalog_name.empty() || !table.schema_name.empty()) return nullptr;
        name = table.table_name;
    } else if (!show.catalog_name.empty() || !show.schema_name.empty()) return nullptr;
#endif
    for (auto plural : {"models", "metrics", "dimensions", "segments", "relationships"}) {
        if (!StringUtil::CIEquals(name, plural)) continue;
        auto data = make_uniq<SqlctxParseData>();
        data->operation = "show_" + string(plural);
        data->operation.pop_back();
        return SqlctxStatement(std::move(data));
    }
    return nullptr;
}

constexpr const char *ROUTING_STATE = "sqlctx_native_routing";
constexpr const char *QUERY_CARRIER = "__sqlctx_bind_query";
constexpr const char *ROUTING_PROBE = "sqlctx_pristine_show";

// A cheap AST scan bounds catalog work. Scope and shadowing remain the
// responsibility of SemanticReferences, after this candidate-name filter.
struct RoutingReferences {
    case_insensitive_set_t names;
    vector<BaseTableRef *> sources;
    bool semantic = false;
    bool aggregate = false;

    void Query(QueryNode &node) {
        auto expression = [&](unique_ptr<ParsedExpression> &expr) { Expression(*expr); };
        auto table = [&](TableRef &ref) {
#if !SQLCTX_NEW_IDENTIFIER_API
            // The stable host's generic iterator does not visit SHOW's query.
            if (ref.type == TableReferenceType::SHOW_REF) {
                auto &show = ref.Cast<ShowRef>();
                if (show.query) Query(*show.query);
                return;
            }
#endif
            if (ref.type != TableReferenceType::BASE_TABLE) return;
            auto &base = ref.Cast<BaseTableRef>();
            sources.push_back(&base);
#if SQLCTX_QUALIFIED_TABLE_API
            auto schema = SqlctxName(base.GetQualifiedName().Schema());
            auto catalog = SqlctxName(base.GetQualifiedName().Catalog());
            auto name = SqlctxName(base.Table());
#else
            auto schema = base.schema_name;
            auto catalog = base.catalog_name;
            auto name = base.table_name;
#endif
            if (StringUtil::CIEquals(schema, "semantic")) semantic = true;
            names.insert(name);
        };
        if (node.type == QueryNodeType::CTE_NODE) {
            auto &cte = node.Cast<CTENode>();
            Query(*cte.query);
            Query(*cte.child);
            return;
        }
        ParsedExpressionIterator::EnumerateQueryNodeChildren(node, expression, table);
    }

    void Expression(ParsedExpression &expr) {
        if (expr.GetExpressionClass() == ExpressionClass::FUNCTION && FunctionName(expr) == "aggregate") {
            aggregate = true;
        }
        if (expr.GetExpressionClass() == ExpressionClass::SUBQUERY) {
#if SQLCTX_NEW_EXPRESSION_API
            Query(*expr.Cast<SubqueryExpression>().Subquery()->node);
#else
            Query(*expr.Cast<SubqueryExpression>().subquery->node);
#endif
        }
        ParsedExpressionIterator::EnumerateChildren(expr, [&](ParsedExpression &child) { Expression(child); });
    }

    bool Possible() const { return semantic || !names.empty(); }
    bool OnlyNativeTables(ClientContext &context) const {
        if (sources.empty()) return false;
        for (auto source : sources) {
#if SQLCTX_QUALIFIED_TABLE_API
            EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, source->GetQualifiedName());
            auto entry = Catalog::GetEntry(context, lookup, OnEntryNotFound::RETURN_NULL);
#else
            EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, source->table_name);
            auto entry = Catalog::GetEntry(context, source->catalog_name, source->schema_name, lookup,
                                          OnEntryNotFound::RETURN_NULL);
#endif
            if (!entry || entry->type != CatalogType::TABLE_ENTRY) return false;
        }
        return true;
    }
    bool Matches(const SqlctxModelList &models) const {
        if (semantic || names.count("metrics")) return true;
        for (idx_t i = 0; i < models.count; ++i) {
            auto &model = models.models[i];
            if (names.count(model.name) || (model.ossie_scope_name && names.count(model.ossie_scope_name))) return true;
        }
        return false;
    }
};

struct QueryCarrierData : DependencyItem {
    explicit QueryCarrierData(unique_ptr<SQLStatement> query) : query(std::move(query)) {}
    unique_ptr<SQLStatement> query;
};

unique_ptr<SelectStatement> PrivateCarrierQuery(const TableFunctionRef &table) {
    if (!table.external_dependency) return nullptr;
    auto item = table.external_dependency->GetDependency(QUERY_CARRIER);
    if (!item) return nullptr;
    return unique_ptr_cast<SQLStatement, SelectStatement>(item->Cast<QueryCarrierData>().query->Copy());
}

string CarrierParserSettings(const ParserOptions &options) {
    string settings = options.integer_division ? "1:" : "0:";
#if SQLCTX_NEW_IDENTIFIER_API
    switch (options.identifier_case_mode) {
    case IdentifierCaseMode::PRESERVE_CASE: settings += "preserve:"; break;
    case IdentifierCaseMode::LOWERCASE: settings += "lower:"; break;
    case IdentifierCaseMode::UPPERCASE: settings += "upper:"; break;
    }
    settings += options.regex_match_operator_semantics == RegexMatchOperatorSemantics::FULL ? "full" : "partial";
#else
    settings += options.preserve_identifier_case ? "preserve:full" : "lower:full";
#endif
    return settings;
}

unique_ptr<SQLStatement> ParseCarrier(ClientContext &context, const string &sql, const string &settings,
                                      bool allow_discovery) {
    auto options = SqlctxContextParserOptions(context);
    if (!settings.empty()) {
        auto parts = StringUtil::Split(settings, ':');
        if (parts.size() != 3 || (parts[0] != "0" && parts[0] != "1") ||
            (parts[1] != "preserve" && parts[1] != "lower" && parts[1] != "upper") ||
            (parts[2] != "partial" && parts[2] != "full")) {
            throw InvalidInputException("Invalid sqlctx query carrier parser settings");
        }
        options.integer_division = parts[0] == "1";
#if SQLCTX_NEW_IDENTIFIER_API
        options.identifier_case_mode = parts[1] == "lower" ? IdentifierCaseMode::LOWERCASE :
            (parts[1] == "upper" ? IdentifierCaseMode::UPPERCASE : IdentifierCaseMode::PRESERVE_CASE);
        options.regex_match_operator_semantics = parts[2] == "full" ? RegexMatchOperatorSemantics::FULL :
                                                                                    RegexMatchOperatorSemantics::PARTIAL;
#else
        options.preserve_identifier_case = parts[1] == "preserve";
#endif
    }
    vector<unique_ptr<SQLStatement>> statements;
    for (auto &extension : DBConfig::GetConfig(context).GetCallbackManager().ParserExtensions()) {
        if (extension.plan_function == sqlctx_plan &&
            ParseSqlctxGrammar(extension.parser_info.get(), sql, options, statements)) break;
    }
    if (statements.empty()) {
        Parser parser(options);
        parser.ParseQuery(sql);
        statements = std::move(parser.statements);
    }
    if (statements.size() != 1) throw BinderException("sqlctx query carrier expects one query");
    auto statement = std::move(statements[0]);
    while (statement->type == StatementType::PREPARE_STATEMENT) {
        auto prepared = std::move(statement->Cast<PrepareStatement>().statement);
        statement = std::move(prepared);
    }
    if (allow_discovery && statement->type == StatementType::EXTENSION_STATEMENT) {
        auto &extension = statement->Cast<ExtensionStatement>();
        if (extension.extension.plan_function == sqlctx_plan &&
            StringUtil::StartsWith(static_cast<SqlctxParseData &>(*extension.parse_data).operation, "show_")) {
            return statement;
        }
    }
    auto query = QueryInStatement(*statement, true);
    if (!query) throw BinderException("sqlctx query carrier expects a SELECT query source");
    return unique_ptr_cast<SQLStatement, SelectStatement>(query->Copy());
}

// A table binding must have unique names. Restore the actual result labels
// by stripping the per-position prefix at the outermost projection.
unique_ptr<StarExpression> PositionalColumns() {
    auto columns = make_uniq<StarExpression>();
    const string pattern = "^__sqlctx_column_[0-9]+_([\\s\\S]*)$";
#if SQLCTX_NEW_EXPRESSION_API
    columns->IsColumnsMutable() = true;
    columns->ExpressionMutable() = ConstantExpression::String(pattern);
#else
    columns->columns = true;
    columns->expr = make_uniq<ConstantExpression>(Value(pattern));
#endif
    columns->SetAlias(SqlctxIdentifier("\\1"));
    return columns;
}

// Layer 3 permits repeated result labels. A plain SELECT * exposes the
// positional result directly. Relational consumers keep DuckDB's usual
// disambiguation so that named columns, aliases and predicates still work.
bool ProjectOssieResult(QueryNode &node) {
    if (node.type != QueryNodeType::SELECT_NODE) return false;
    auto &select = node.Cast<SelectNode>();
    if (!select.from_table || select.from_table->type != TableReferenceType::TABLE_FUNCTION) return false;
    auto &table = select.from_table->Cast<TableFunctionRef>();
    if (!table.function || table.function->GetExpressionClass() != ExpressionClass::FUNCTION ||
        FunctionName(*table.function) != "sqlctx_ossie_query" || !table.column_name_alias.empty() ||
        select.select_list.size() != 1 || select.select_list[0]->HasAlias() ||
        select.select_list[0]->ToString() != "*" || select.where_clause || select.having || select.qualify ||
        !select.groups.group_expressions.empty() || !select.modifiers.empty() || select.sample) return false;
    select.select_list[0] = PositionalColumns();
    if (!table.external_dependency) table.external_dependency = make_shared_ptr<ExternalDependency>();
    table.external_dependency->AddDependency(OSSIE_POSITIONAL_OUTPUT, make_shared_ptr<DependencyItem>());
    return true;
}

// con.sql and relational callers bind QueryNodes directly, bypassing Planner.
// Retain SELECT and defer catalog reads to their active binding transaction.
void WrapQueryCarrier(SelectStatement &query, const string &source, const ParserOptions &options) {
    if (source.empty()) return;
    if (ProjectOssieResult(*query.node)) return;
    RoutingReferences refs;
    refs.Query(*query.node);
    if (!refs.Possible() && !RequiresSqlctxAggregateLowering(*query.node)) return;
    auto relation = make_uniq<TableFunctionRef>();
    vector<unique_ptr<ParsedExpression>> arguments;
#if SQLCTX_LITERAL_API
    arguments.push_back(ConstantExpression::String(source));
    arguments.push_back(ConstantExpression::String(CarrierParserSettings(options)));
#else
    arguments.push_back(make_uniq<ConstantExpression>(Value(source)));
    arguments.push_back(make_uniq<ConstantExpression>(Value(CarrierParserSettings(options))));
#endif
    relation->function = make_uniq<FunctionExpression>(QUERY_CARRIER, std::move(arguments));
    // Native AST copies keep the private input. DuckDB omits external
    // dependencies from serialization; persisted views retain exact SQL source
    // and reconstruct it through the parser on reopen, never a binary decoder.
    relation->external_dependency = make_shared_ptr<ExternalDependency>();
    relation->external_dependency->AddDependency(QUERY_CARRIER, make_shared_ptr<QueryCarrierData>(query.Copy()));
    auto wrapper = make_uniq<SelectNode>();
    wrapper->select_list.push_back(PositionalColumns());
    wrapper->from_table = std::move(relation);
    query.node = std::move(wrapper);
}

unique_ptr<SelectStatement> UnwrapQueryCarrier(SelectStatement &query) {
    if (query.node->type != QueryNodeType::SELECT_NODE) return nullptr;
    auto &select = query.node->Cast<SelectNode>();
    if (!select.from_table || select.from_table->type != TableReferenceType::TABLE_FUNCTION) return nullptr;
    auto &table = select.from_table->Cast<TableFunctionRef>();
    if (FunctionName(*table.function) != QUERY_CARRIER) return nullptr;
    // Only our private, untouched carrier is eligible. A user's direct call
    // must keep its projections and predicates and receive normal validation.
    if (select.select_list.size() != 1 || select.select_list[0]->GetExpressionClass() != ExpressionClass::STAR ||
        select.where_clause || select.having || select.qualify || !select.groups.group_expressions.empty() ||
        !select.modifiers.empty() || !select.cte_map.map.empty() || select.sample) return nullptr;
    return PrivateCarrierQuery(table);
}

bool IsSqlctxQueryCarrier(TableFunctionCatalogEntry &entry);

vector<string> ViewWrapperWarnings(ClientContext &context, QueryNode &query, bool remove) {
    vector<string> warnings;
    auto expression = [&](unique_ptr<ParsedExpression> &) {};
    auto table = [&](TableRef &ref) {
        if (ref.type != TableReferenceType::TABLE_FUNCTION) return;
        auto &function = ref.Cast<TableFunctionRef>().function;
        if (!function || function->GetExpressionClass() != ExpressionClass::FUNCTION ||
            (FunctionName(*function) != "yardstick" && FunctionName(*function) != "sqlctx_query")) return;
        auto &call = function->Cast<FunctionExpression>();
#if SQLCTX_NEW_IDENTIFIER_API
        EntryLookupInfo lookup(CatalogType::TABLE_FUNCTION_ENTRY, call.GetQualifiedName());
        auto entry = Catalog::GetEntry(context, lookup, OnEntryNotFound::RETURN_NULL);
#else
        EntryLookupInfo lookup(CatalogType::TABLE_FUNCTION_ENTRY, call.function_name);
        auto entry = Catalog::GetEntry(context, call.catalog, call.schema, lookup, OnEntryNotFound::RETURN_NULL);
#endif
        if (!entry || !IsSqlctxQueryCarrier(entry->Cast<TableFunctionCatalogEntry>())) return;
#if SQLCTX_NEW_EXPRESSION_API
        auto &arguments = call.GetArgumentsMutable();
        if (arguments.size() != 2) return;
        auto &message = arguments[1].GetExpressionMutable();
#else
        auto &arguments = call.children;
        if (arguments.size() != 2) return;
        auto &message = arguments[1];
#endif
        if (message->GetExpressionClass() != ExpressionClass::CONSTANT) return;
#if SQLCTX_LITERAL_API
        auto value = message->Cast<ConstantExpression>().GetLiteral().ToValue();
#else
        auto value = message->Cast<ConstantExpression>().value;
#endif
        if (value.IsNull() || value.type().id() != LogicalTypeId::VARCHAR || value.GetValue<string>().empty()) return;
        warnings.push_back(value.GetValue<string>());
        if (remove) {
#if SQLCTX_LITERAL_API
            message = ConstantExpression::String("");
#else
            message = make_uniq<ConstantExpression>(Value(""));
#endif
        }
    };
    ParsedExpressionIterator::EnumerateQueryNodeChildren(query, expression, table);
    return warnings;
}

unique_ptr<SQLStatement> RewriteViewWrapperWarnings(ClientContext &context, SQLStatement &statement) {
    if (!IsExecutingViewDefinition(statement) ||
        ExtensionManager::Get(*context.db).ExtensionIsLoaded("yardstick")) return nullptr;
    auto rewritten = statement.Copy();
    auto query = QueryInStatement(*rewritten);
    if (!query) return nullptr;
    if (auto original = UnwrapQueryCarrier(*query)) query->node = std::move(original->node);
    auto warnings = ViewWrapperWarnings(context, *query->node, true);
    if (warnings.empty()) return nullptr;
    for (auto &warning : warnings) HandleSqlctxWarnings(context, warning);
    return rewritten;
}

bool MeasureViewNamespace(ClientContext &context, const string &catalog, const string &schema) {
    return (catalog.empty() || StringUtil::CIEquals(catalog, SqlctxName(DatabaseManager::GetDefaultDatabase(context)))) &&
           (schema.empty() || StringUtil::CIEquals(schema, "main") || StringUtil::CIEquals(schema, "semantic"));
}

unique_ptr<SQLStatement> MeasureViewDrop(ClientContext &context, const DropInfo &info) {
    if (info.type != CatalogType::VIEW_ENTRY) return nullptr;
#if SQLCTX_NEW_IDENTIFIER_API
    auto catalog = SqlctxName(info.GetQualifiedName().Catalog());
    auto schema = SqlctxName(info.GetQualifiedName().Schema());
    auto name = SqlctxName(info.GetQualifiedName().Name());
    EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, info.GetQualifiedName());
    auto physical = Catalog::GetEntry(context, lookup, OnEntryNotFound::RETURN_NULL);
#else
    auto &catalog = info.catalog;
    auto &schema = info.schema;
    auto &name = info.name;
    EntryLookupInfo lookup(CatalogType::TABLE_ENTRY, name);
    auto physical = Catalog::GetEntry(context, catalog, schema, lookup, OnEntryNotFound::RETURN_NULL);
#endif
    if (catalog.empty() && StringUtil::CIEquals(schema, DEFAULT_SCHEMA)) {
        SqlctxMeasureTarget target;
        string key;
        if (ResolveSqlctxMeasureView(context, catalog, schema, name, target, key)) {
            auto statement = make_uniq<DropStatement>();
            statement->info = info.Copy();
#if SQLCTX_NEW_IDENTIFIER_API
            statement->info->SetQualifiedName(Identifier(target.catalog), Identifier(target.schema), Identifier(target.name));
#else
            statement->info->catalog = target.catalog;
            statement->info->schema = target.schema;
            statement->info->name = target.name;
#endif
            return std::move(statement);
        }
    }
    if (physical || !MeasureViewNamespace(context, catalog, schema)) return nullptr;
    if (SqlctxIsSemanticView(context, name)) {
        throw BinderException("'%s' is a semantic view. Use DROP SEMANTIC VIEW %s", name, QuoteName(name));
    }
    if (!SqlctxIsMeasureView(context, name)) return nullptr;
    if (info.cascade) throw BinderException("DROP VIEW CASCADE is not supported for SQLCtx measure views");
    auto data = make_uniq<SqlctxParseData>();
    data->operation = "drop_measure_view";
    data->content = "[" + JsonString(name) + "]";
    data->replace = info.if_not_found == OnEntryNotFound::RETURN_NULL;
    return SqlctxStatement(std::move(data));
}

void CheckNativeViewCollision(ClientContext &context, const CreateInfo &info, StatementProperties &properties) {
    if (info.type != CatalogType::VIEW_ENTRY) return;
#if SQLCTX_NEW_IDENTIFIER_API
    auto catalog = SqlctxName(info.GetQualifiedName().Catalog());
    auto schema = SqlctxName(info.GetQualifiedName().Schema());
    auto name = SqlctxName(info.GetQualifiedName().Name());
#else
    auto &catalog = info.catalog;
    auto &schema = info.schema;
    auto &name = info.Cast<CreateViewInfo>().view_name;
#endif
    if (!MeasureViewNamespace(context, catalog, schema)) return;
    RegisterSqlctxCatalogRead(context, properties);
    if (SqlctxIsMeasureView(context, name)) {
        throw CatalogException("Cannot create ordinary view '%s': a SQLCtx measure view already exists; DROP VIEW first", name);
    }
}

class SqlctxRoutingState : public ClientContextState {
public:
    explicit SqlctxRoutingState(ClientContext &context) : context(context) {}

    bool CanRequestRebind() override {
        candidate.reset();
        probing = !SQLCTX_PRE_BIND;
        probe_error = false;
        // Compatibility recovery for ASTs supplied by other parsers. Normal
        // SQL and relational calls use the carrier without exception probes.
        return !SQLCTX_PRE_BIND && context.transaction.HasActiveTransaction() &&
               !ValidChecker::IsInvalidated(context.ActiveTransaction());
    }

    RebindQueryInfo OnPlanningError(ClientContext &, SQLStatement &statement, ErrorData &error) override {
        bool own_probe = probe_error && error.ExtraInfo().count(ROUTING_PROBE);
        probing = false;
        probe_error = false;
        if (own_probe) {
            candidate = error.ExtraInfo().at(ROUTING_PROBE) == "measure" ? Candidate(statement) : SemanticShowStatement(statement);
            // Discovery probes also see ordinary DESCRIBE statements. When
            // there is no semantic candidate, retry their untouched AST once.
            return RebindQueryInfo::ATTEMPT_TO_REBIND;
        }
        if (error.Type() != ExceptionType::BINDER && error.Type() != ExceptionType::CATALOG) {
            return RebindQueryInfo::DO_NOT_REBIND;
        }
        candidate = Candidate(statement);
        return candidate ? RebindQueryInfo::ATTEMPT_TO_REBIND : RebindQueryInfo::DO_NOT_REBIND;
    }

    RebindQueryInfo OnRebindPreparedStatement(ClientContext &, BindPreparedStatementCallbackInfo &info,
                                             RebindQueryInfo) override {
        // On 1.5 a preceding parser may supply an unwrapped SELECT. SQL
        // EXECUTE creates a nested Planner without the client error callback.
        if (SQLCTX_PRE_BIND || !info.prepared_statement.unbound_statement) return RebindQueryInfo::DO_NOT_REBIND;
        candidate = Candidate(*info.prepared_statement.unbound_statement);
        return candidate ? RebindQueryInfo::ATTEMPT_TO_REBIND : RebindQueryInfo::DO_NOT_REBIND;
    }

    RebindQueryInfo OnFinalizePrepare(ClientContext &, PreparedStatementData &, PreparedStatementMode) override {
        probing = false;
        probe_error = false;
        return RebindQueryInfo::DO_NOT_REBIND;
    }

    void QueryEnd() override {
        candidate.reset();
        probing = false;
        probe_error = false;
    }

    unique_ptr<SQLStatement> Candidate(SQLStatement &statement) {
        if (SqlctxDefinitionStoreBypassed()) return nullptr;
        if (auto view = RewriteViewWrapperWarnings(context, statement)) {
            auto compiled = Candidate(*view);
            return compiled ? std::move(compiled) : std::move(view);
        }
        if (auto stored = RewriteSqlctxStoredDDL(context, statement)) return stored;
        if (statement.type == StatementType::PREPARE_STATEMENT) {
            return Candidate(*statement.Cast<PrepareStatement>().statement);
        }
        if (statement.type == StatementType::DROP_STATEMENT) {
            return MeasureViewDrop(context, *statement.Cast<DropStatement>().info);
        }
        if (auto show = SemanticShowStatement(statement)) return show;
        auto query = QueryInStatement(statement);
        if (!query) {
            auto rewritten = statement.Copy();
            bool changed = RewriteAuxiliaryQueries(*rewritten);
            return changed ? std::move(rewritten) : nullptr;
        }
        RoutingReferences refs;
        refs.Query(*query->node);
        if (!refs.Possible()) return nullptr;
        SqlctxCatalogSnapshot snapshot;
        try {
            // A physical table shadows a stored view, but may also expose
            // metrics from a same-name MODEL. Skip only the store scan.
            bool durable_only = !SqlctxDefinitionTable(context).empty() && refs.OnlyNativeTables(context);
            snapshot = ReadSqlctxCatalog(context, "", durable_only);
        } catch (const std::exception &exception) {
            ErrorData error(exception);
            if (refs.semantic || (error.Type() != ExceptionType::INVALID_INPUT &&
                error.Type() != ExceptionType::PARSER && error.Type() != ExceptionType::IO &&
                error.Type() != ExceptionType::PERMISSION)) throw;
            // A malformed legacy sidecar must not disable ordinary tables.
            // Keep the catalog diagnostic for references that need semantics.
            for (auto &name : refs.names) {
                SqlctxPhysicalRelation physical;
                if (!SqlctxFindPhysicalRelation(context, name, physical)) throw;
            }
            return nullptr;
        }
        if (!models || snapshot.payload != model_snapshot) {
            auto replacement = make_uniq<ModelListOwner>(snapshot.payload);
            model_snapshot = snapshot.payload;
            models = std::move(replacement);
        }
        bool measure_views = false;
        for (idx_t i = 0; i < models->list.count; ++i) measure_views |= models->list.models[i].is_measure_view;
        if (!refs.Matches(models->list) && !measure_views && !snapshot.definitions) return nullptr;
        return CompileSemanticStatement(context, statement, snapshot, false, &models->list);
    }

    BoundStatement BindCandidate(Binder &binder) {
        auto statement = std::move(candidate);
        if (auto parameters = binder.GetParameters()) {
            parameters->GetParametersPtr()->clear();
            parameters->rebind = false;
        }
        binder.GetStatementProperties() = StatementProperties();
        RegisterSqlctxCatalogRead(context, binder.GetStatementProperties());
        auto child = Binder::CreateBinder(context, &binder);
        return child->Bind(*statement);
    }

    unique_ptr<SQLStatement> candidate;
    bool probing = false;
    bool probe_error = false;
private:
    bool RewriteAuxiliaryQueries(SQLStatement &statement) {
        if (statement.type == StatementType::EXPLAIN_STATEMENT) {
            return RewriteAuxiliaryQueries(*statement.Cast<ExplainStatement>().stmt);
        }
        auto rewrite = [&](SelectStatement &query) {
            auto compiled = Candidate(query);
            if (!compiled) return false;
            query.node = std::move(compiled->Cast<SelectStatement>().node);
            return true;
        };
        if (statement.type == StatementType::COPY_STATEMENT) {
            auto &node = statement.Cast<CopyStatement>().info->select_statement;
            if (!node) return false;
            SelectStatement query;
            query.node = std::move(node);
            bool changed = rewrite(query);
            node = std::move(query.node);
            return changed;
        }
#if SQLCTX_NEW_IDENTIFIER_API
        QueryNode *node = nullptr;
        if (statement.type == StatementType::UPDATE_STATEMENT) node = statement.Cast<UpdateStatement>().node.get();
        if (statement.type == StatementType::DELETE_STATEMENT) node = statement.Cast<DeleteStatement>().node.get();
        if (!node) return false;
        bool changed = false;
        for (auto &entry : node->cte_map.map) {
            SelectStatement query;
            query.node = std::move(entry.second->query_node);
            changed |= rewrite(query);
            entry.second->query_node = std::move(query.node);
        }
        std::function<void(unique_ptr<ParsedExpression> &)> expression = [&](unique_ptr<ParsedExpression> &expr) {
            if (expr->GetExpressionClass() == ExpressionClass::SUBQUERY) {
                changed |= rewrite(*expr->Cast<SubqueryExpression>().SubqueryMutable());
                return;
            }
            ParsedExpressionIterator::EnumerateChildren(*expr, expression);
        };
        auto table = [&](TableRef &ref) {
            if (ref.type == TableReferenceType::SUBQUERY) changed |= rewrite(*ref.Cast<SubqueryRef>().subquery);
        };
        ParsedExpressionIterator::EnumerateQueryNodeChildren(*node, expression, table);
        return changed;
#else
        return false;
#endif
    }

    ClientContext &context;
    string model_snapshot;
    unique_ptr<ModelListOwner> models;
};

unique_ptr<LogicalOperator> BindQueryCarrier(ClientContext &context, TableFunctionBindInput &input,
#if SQLCTX_NEW_IDENTIFIER_API
                                           TableIndex bind_index,
#else
                                           idx_t bind_index,
#endif
                                           vector<SqlctxIdentifier> &names) {
    if (input.inputs[0].IsNull()) throw InvalidInputException("sqlctx query carrier cannot be NULL");
    auto function_name = FunctionName(*input.ref.function);
    bool compatibility = function_name == "yardstick" || function_name == "yardstick_scoped" ||
                         function_name == "sqlctx_query" || function_name == "sqlctx_query_scoped";
    unique_ptr<SQLStatement> statement = PrivateCarrierQuery(input.ref);
    if (!statement) {
        if (input.inputs.size() > 1 && input.inputs[1].IsNull()) {
            throw InvalidInputException("sqlctx query carrier parser settings cannot be NULL");
        }
        statement = ParseCarrier(context, input.inputs[0].GetValue<string>(), compatibility
            ? CarrierParserSettings(SqlctxContextParserOptions(context))
            : (input.inputs.size() > 1 ? input.inputs[1].GetValue<string>() : ""), !compatibility);
    }
    auto state = context.registered_state->GetOrCreate<SqlctxRoutingState>(ROUTING_STATE, context);
    if (auto query = QueryInStatement(*statement)) {
        if (RequiresSqlctxAggregateLowering(*query->node)) LowerSqlctxAggregateDecorations(context, *query->node);
    }
    auto compiled = state->Candidate(*statement);
    if (compiled) {
        statement = std::move(compiled);
        if (input.binder) RegisterSqlctxCatalogRead(context, input.binder->GetStatementProperties());
    }
    if (compatibility && input.inputs.size() > 1 && !input.inputs[1].GetValue<string>().empty()) {
        Parser parser(SqlctxContextParserOptions(context));
        parser.ParseQuery(WrapSqlctxQueryWarnings(statement->ToString(), input.inputs[1].GetValue<string>()));
        statement = std::move(parser.statements[0]);
    }
    if (!input.binder) throw InternalException("sqlctx query carrier requires a binder");
    auto child = Binder::CreateBinder(context, input.binder.get());
    child->SetCanContainNulls(true);
    auto bound = child->Bind(*statement);
    if (compatibility) QueryResult::DeduplicateColumns(bound.names);
    input.binder->MergeCorrelatedColumns(child->correlated_columns);
    auto bindings = bound.plan->GetColumnBindings();
    vector<unique_ptr<Expression>> expressions;
    for (idx_t i = 0; i < bound.names.size(); ++i) {
        names.emplace_back(compatibility ? SqlctxName(bound.names[i]) :
                           "__sqlctx_column_" + to_string(i) + "_" + SqlctxName(bound.names[i]));
        expressions.push_back(make_uniq<BoundColumnRefExpression>(bound.types[i], bindings[i]));
    }
    auto projection = make_uniq<LogicalProjection>(bind_index, std::move(expressions));
    projection->children.push_back(std::move(bound.plan));
    return std::move(projection);
}

bool IsSqlctxQueryCarrier(TableFunctionCatalogEntry &entry) {
#if SQLCTX_NEW_IDENTIFIER_API
    return StringUtil::CIEquals(SqlctxName(entry.extension_name), "sqlctx");
#else
    if (entry.functions.functions.empty()) return false;
    for (auto &overload : entry.functions.functions) {
        if (overload.bind_operator != BindQueryCarrier) return false;
    }
    return true;
#endif
}

void CheckPeerMeasureQuery(ClientContext &context, const string &sql) {
    auto snapshot = ReadSqlctxCatalog(context);
    ModelListOwner models(snapshot.payload);
    vector<SqlctxModelInfo> measures;
    for (idx_t i = 0; i < models.list.count; ++i) {
        if (models.list.models[i].is_measure_view) measures.push_back(models.list.models[i]);
    }
    if (!measures.empty()) {
        SqlctxModelList measure_models {measures.data(), measures.size(), nullptr};
        Parser parser(SqlctxBuiltinParserOptions());
        parser.ParseQuery(sql);
        for (auto &statement : parser.statements) {
            auto query = QueryInStatement(*statement);
            if (!query) continue;
            SemanticRelations relations(context, measure_models, snapshot);
            relations.Query(*query->node);
            unordered_set<const TableRef *> compiled;
            SemanticReferences references(context, measure_models, snapshot, false, compiled);
            if (relations.measure_bindings || references.Query(*query->node)) {
                // Yardstick's parser may already have replaced the
                // original AGGREGATE with ordinary SQL. Its private
                // catalog cannot evaluate a SQLCtx-owned measure view;
                // do not guess which aggregate the caller intended.
                // INVALID is the host's terminal planning diagnostic:
                // other operator extensions must not retry the already
                // bound statement after its AST has been consumed.
                throw Exception(ExceptionType::INVALID,
                                "Yardstick cannot evaluate SQLCtx measure views; select the measure "
                                "directly (for example SELECT aov FROM sales) without AGGREGATE");
            }
        }
    }
}

#if SQLCTX_PRE_BIND
void CheckPeerMeasureCarriers(ClientContext &context, QueryNode &query) {
    auto expression = [&](unique_ptr<ParsedExpression> &) {};
    auto table = [&](TableRef &ref) {
        if (ref.type != TableReferenceType::TABLE_FUNCTION) return;
        auto &function = ref.Cast<TableFunctionRef>().function;
        if (!function || function->GetExpressionClass() != ExpressionClass::FUNCTION) return;
        auto name = FunctionName(*function);
        if (name != "yardstick" && name != "yardstick_scoped") return;
        auto &arguments = function->Cast<FunctionExpression>().GetArgumentsMutable();
        if (arguments.empty()) return;
        auto &query_sql = arguments[0].GetExpressionMutable();
        if (query_sql->GetExpressionClass() != ExpressionClass::CONSTANT) return;
        auto value = query_sql->Cast<ConstantExpression>().GetLiteral().ToValue();
        if (!value.IsNull() && value.type().id() == LogicalTypeId::VARCHAR) {
            CheckPeerMeasureQuery(context, value.GetValue<string>());
        }
    };
    ParsedExpressionIterator::EnumerateQueryNodeChildren(query, expression, table);
}
#endif

#if SQLCTX_PRE_BIND
void SqlctxPreBind(PlannerExtensionInput &input, SQLStatement &statement) {
    auto query = QueryInStatement(statement);
    if (query) {
        // Reject a peer's rewritten carrier before its binder can wrap our
        // diagnostic and retry a consumed AST through operator extensions.
        if (ExtensionManager::Get(*input.context.db).ExtensionIsLoaded("yardstick")) {
            CheckPeerMeasureCarriers(input.context, *query->node);
        }
        if (auto original = UnwrapQueryCarrier(*query)) query->node = std::move(original->node);
        if (RequiresSqlctxAggregateLowering(*query->node)) LowerSqlctxAggregateDecorations(input.context, *query->node);
    }
    auto state = input.context.registered_state->GetOrCreate<SqlctxRoutingState>(ROUTING_STATE, input.context);
    auto compiled = state->Candidate(statement);
    if (!compiled) return;
    if (compiled->type != statement.type || !query) {
        state->candidate = std::move(compiled);
        return;
    }
    auto rewritten = QueryInStatement(*compiled);
    if (!rewritten) {
        state->candidate = std::move(compiled);
        return;
    }
    query->node = std::move(rewritten->node);
    RegisterSqlctxCatalogRead(input.context, input.binder.GetStatementProperties());
}
#endif

void CheckPeerMeasureEvaluation(ClientContext &context, LogicalOperator &plan) {
    if (plan.type == LogicalOperatorType::LOGICAL_GET) {
        auto &get = plan.Cast<LogicalGet>();
#if SQLCTX_NEW_IDENTIFIER_API
        auto name = SqlctxName(get.function.GetName());
#else
        auto &name = get.function.name;
#endif
        if ((name == "yardstick" || name == "yardstick_scoped") && !get.parameters.empty() &&
            get.parameters[0].type().id() == LogicalTypeId::VARCHAR && !get.parameters[0].IsNull()) {
            CheckPeerMeasureQuery(context, get.parameters[0].GetValue<string>());
        }
    }
    for (auto &child : plan.children) CheckPeerMeasureEvaluation(context, *child);
}

void SqlctxPostBind(PlannerExtensionInput &input, BoundStatement &bound) {
    if (bound.plan && ExtensionManager::Get(*input.context.db).ExtensionIsLoaded("yardstick")) {
        CheckPeerMeasureEvaluation(input.context, *bound.plan);
    }
    auto state = input.context.registered_state->Get<SqlctxRoutingState>(ROUTING_STATE);
    if (!state) return;
    if (state->candidate) {
        bound = state->BindCandidate(input.binder);
        return;
    }
#if !SQLCTX_PRE_BIND
    if (state->probing && !state->probe_error) {
        auto has_measure = [&](Binder &binder) {
            for (auto &binding : binder.bind_context.GetBindingsList()) {
                auto entry = binding->GetStandardEntry();
                if (entry && SqlctxIsNativeMeasureView(*entry)) return true;
            }
            return false;
        };
        std::function<bool(BoundStatement &)> child_measure = [&](BoundStatement &statement) {
            for (auto &binder : statement.extra_info.child_binders) if (has_measure(*binder)) return true;
            for (auto &child : statement.extra_info.bound_children) if (child_measure(child)) return true;
            return false;
        };
        bool measure_definition = false;
        if (bound.plan && bound.plan->type == LogicalOperatorType::LOGICAL_CREATE_VIEW) {
            auto &view = bound.plan->Cast<LogicalCreate>().info->Cast<CreateViewInfo>();
            measure_definition = !ViewWrapperWarnings(input.context, *view.query->node, false).empty();
            RoutingReferences references;
            references.Query(*view.query->node);
            for (auto source : references.sources) {
                SqlctxMeasureTarget target;
                string key;
                if (ResolveSqlctxMeasureView(input.context, source->catalog_name, source->schema_name,
                                            source->table_name, target, key)) measure_definition = true;
            }
        }
        if (measure_definition || has_measure(input.binder) || child_measure(bound)) {
            // Legacy hosts can bind a physical measure view successfully, but
            // have no pre-bind hook. Retry only these tagged catalog bindings
            // using the pristine caller AST supplied by OnPlanningError.
            state->probe_error = true;
            throw Exception(unordered_map<string, string> {{ROUTING_PROBE, "measure"}}, ExceptionType::INVALID,
                            "sqlctx requires the pristine measure-view query");
        }
    }
#endif
    if (bound.plan && bound.plan->type == LogicalOperatorType::LOGICAL_CREATE_VIEW) {
        CheckNativeViewCollision(input.context, *bound.plan->Cast<LogicalCreate>().info,
                                 input.binder.GetStatementProperties());
    }
    if (bound.plan && bound.plan->type == LogicalOperatorType::LOGICAL_DROP) {
#if SQLCTX_NEW_IDENTIFIER_API
        auto &info = *bound.plan->Cast<LogicalDrop>().info;
#else
        auto &info = bound.plan->Cast<LogicalSimple>().info->Cast<DropInfo>();
        if (state->probing && !state->probe_error && info.type == CatalogType::VIEW_ENTRY) {
            SqlctxMeasureTarget target;
            string key;
            if (ResolveSqlctxMeasureView(input.context, info.catalog, info.schema, info.name, target, key)) {
                // The legacy binder has already filled in the resolved catalog,
                // losing the distinction between main.name and an unqualified
                // temporary shadow. Recover the authored DROP before routing it.
                state->probe_error = true;
                throw Exception(unordered_map<string, string> {{ROUTING_PROBE, "measure"}}, ExceptionType::INVALID,
                                "sqlctx requires the pristine measure-view DROP");
            }
        }
#endif
        state->candidate = MeasureViewDrop(input.context, info);
        if (state->candidate) {
            bound = state->BindCandidate(input.binder);
            return;
        }
    }
    // Only legacy SHOW needs the pristine client AST after a successful bind:
    // another parser can interpret SHOW MODELS as DESCRIBE a physical table.
    if (!state->probing || state->probe_error || bound.names.size() < 2 ||
        bound.names[0] != "column_name" || bound.names[1] != "column_type") return;
    state->probe_error = true;
    throw Exception(unordered_map<string, string> {{ROUTING_PROBE, "true"}}, ExceptionType::INVALID,
                    "sqlctx requires the pristine SHOW statement");
}

class SqlctxConnectionCallback : public ExtensionCallback {
public:
    void OnConnectionOpened(ClientContext &context) override {
        context.registered_state->GetOrCreate<SqlctxRoutingState>(ROUTING_STATE, context);
    }

    void OnBeginExtensionLoad(DatabaseInstance &db, const string &name) override {
        if (name != "yardstick") return;
        auto &catalog = Catalog::GetSystemCatalog(db);
        auto transaction = CatalogTransaction::GetSystemTransaction(db);
        auto &schema = catalog.GetSchema(transaction, SqlctxIdentifier(DEFAULT_SCHEMA));
        for (const string alias : {"yardstick", "yardstick_scoped"}) {
#if SQLCTX_NEW_IDENTIFIER_API
            EntryLookupInfo lookup(CatalogType::TABLE_FUNCTION_ENTRY, QualifiedName(Identifier(alias)));
#else
            EntryLookupInfo lookup(CatalogType::TABLE_FUNCTION_ENTRY, alias);
#endif
            auto entry = schema.LookupEntry(transaction, lookup);
            if (!entry) continue;
            auto &function = entry->Cast<TableFunctionCatalogEntry>();
            if (!IsSqlctxQueryCarrier(function)) continue;
            auto restore = make_uniq<CreateTableFunctionInfo>(function.functions);
            restore->descriptions = function.descriptions;
#if SQLCTX_NEW_IDENTIFIER_API
            restore->extension_name = SqlctxIdentifier("sqlctx");
#endif
            restore->internal = function.internal;
            restore->on_conflict = OnCreateConflict::IGNORE_ON_CONFLICT;
            // These aliases are SQLCtx-owned compatibility entries. Release
            // them before the explicitly loaded implementation registers its
            // own signatures; unrelated user functions retain their owner.
            if (entry->set->DropEntry(transaction, SqlctxIdentifier(alias), false, true)) {
                released.push_back(std::move(restore));
            }
        }
    }

    void OnExtensionLoaded(DatabaseInstance &, const string &name) override {
        if (name == "yardstick") released.clear();
    }

    void OnExtensionLoadFail(DatabaseInstance &db, const string &name, const ErrorData &) override {
        if (name != "yardstick") return;
        auto &catalog = Catalog::GetSystemCatalog(db);
        auto transaction = CatalogTransaction::GetSystemTransaction(db);
        for (auto &info : released) catalog.CreateFunction(transaction, *info);
        released.clear();
    }
private:
    vector<unique_ptr<CreateTableFunctionInfo>> released;
};

} // namespace

unique_ptr<QueryNode> CompileSqlctxPivotCells(ClientContext &context, unique_ptr<QueryNode> query,
                                            const SqlctxCatalogSnapshot &snapshot) {
    SelectStatement statement;
    statement.node = std::move(query);
    auto compiled = CompileSemanticStatement(context, statement, snapshot);
    return compiled ? std::move(compiled->Cast<SelectStatement>().node) : std::move(statement.node);
}

ParserOptions SqlctxContextParserOptions(ClientContext &context) {
#if SQLCTX_NEW_IDENTIFIER_API
    auto options = SqlctxBuiltinParserOptions();
    options.identifier_case_mode = Settings::Get<PreserveIdentifierCaseSetting>(context);
    options.integer_division = Settings::Get<IntegerDivisionSetting>(context);
    options.regex_match_operator_semantics = Settings::Get<RegexMatchOperatorSemanticsSetting>(context);
    options.max_expression_depth = Settings::Get<MaxExpressionDepthSetting>(context);
    options.parser_override_setting = Settings::Get<AllowParserOverrideExtensionSetting>(context);
    options.compiled_grammar = CompiledGrammar::Get(context);
    options.context = context;
    return options;
#else
    return WithoutOverrides(context.GetParserOptions());
#endif
}

SqlctxPublicQueryPlan PlanSqlctxPublicQuery(ClientContext &context, const string &sql, bool explain) {
    if (sql.find('\0') != string::npos) throw InvalidInputException("sqlctx SQL contains a NUL byte");
    auto tokens = Tokens(sql);
    bool explicit_semantic = Keyword(tokens, 0, "SEMANTIC");
    Parser parser(SqlctxContextParserOptions(context));
    parser.ParseQuery(explicit_semantic ? sql.substr(tokens[0].end) : sql);
    if (parser.statements.size() != 1 || parser.statements[0]->type != StatementType::SELECT_STATEMENT) {
        throw InvalidInputException("sqlctx query inspection expects one SELECT statement");
    }
    vector<string> reports;
    SqlctxCompileCallback compile = [&](const SqlctxCatalogSnapshot &snapshot, const string &query) {
        if (explain) {
            auto result = ExplainSqlctxHostSnapshot(snapshot.payload.c_str(), query.c_str());
            string error = result.error ? result.error : "";
            string compiled = result.sql ? result.sql : "";
            if (result.report) reports.emplace_back(result.report);
            sqlctx_free_plan_explanation(result);
            if (!error.empty()) throw InvalidInputException("sqlctx: %s", SqlctxErrorText(error));
            if (compiled.empty()) throw InternalException("sqlctx returned no explained SQL");
            return compiled;
        }
        auto result = RewriteSqlctxHostSnapshot(snapshot.payload.c_str(), query.c_str());
        string error = result.error ? result.error : "";
        string compiled = result.sql ? result.sql : "";
        sqlctx_free_result(result);
        if (!error.empty()) throw InvalidInputException("sqlctx: %s", SqlctxErrorText(error));
        if (compiled.empty()) throw InternalException("sqlctx returned no rewritten SQL");
        return compiled;
    };
    auto snapshot = ReadSqlctxCatalog(context);
    auto rewritten = CompileSemanticStatement(context, *parser.statements[0], snapshot, explicit_semantic, nullptr,
                                               &compile);
    SqlctxPublicQueryPlan result;
    result.sql = (rewritten ? *rewritten : *parser.statements[0]).ToString();
    if (explain) {
        auto combined = sqlctx_combine_plan_explanations(result.sql.c_str(),
            ("[" + StringUtil::Join(reports, ",") + "]").c_str());
        string error = combined.error ? combined.error : "";
        if (combined.sql) result.explanation = combined.sql;
        sqlctx_free_result(combined);
        if (!error.empty()) throw InvalidInputException("sqlctx: %s", SqlctxErrorText(error));
        if (result.explanation.empty()) throw InternalException("sqlctx returned no explanation");
    }
    return result;
}

SqlctxMeasureTarget SqlctxMeasureViewTarget(const string &sql) {
    auto clean = sql;
    auto tokens = Tokens(sql);
    auto syntax = FindMeasureFields(clean, tokens);
    if (!syntax.body || syntax.body >= tokens.size()) throw ParserException("Expected a view definition");
    // Parse the header independently: IF NOT EXISTS must not probe or bind
    // the replacement body when DuckDB already has the requested view.
    Parser parser(SqlctxBuiltinParserOptions());
    parser.ParseQuery(sql.substr(0, tokens[syntax.body].start) + "SELECT 1");
    auto &info = parser.statements.at(0)->Cast<CreateStatement>().info->Cast<CreateViewInfo>();
    SqlctxMeasureTarget target;
#if SQLCTX_NEW_IDENTIFIER_API
    target.catalog = SqlctxName(info.GetQualifiedName().Catalog());
    target.schema = SqlctxName(info.GetQualifiedName().Schema());
    target.name = SqlctxName(info.GetViewName());
#else
    target.catalog = info.catalog;
    target.schema = info.schema;
    target.name = info.view_name;
#endif
    target.temporary = info.temporary;
    target.replace = info.on_conflict == OnCreateConflict::REPLACE_ON_CONFLICT;
    target.if_not_exists = info.on_conflict == OnCreateConflict::IGNORE_ON_CONFLICT;
    return target;
}

void CheckSqlctxMeasureScope(const string &sql) {
    auto clean = sql;
    auto tokens = Tokens(sql);
    idx_t i = 0;
    if (!Keyword(tokens, i++, "CREATE")) return;
    if (Keyword(tokens, i, "OR") && Keyword(tokens, i + 1, "REPLACE")) i += 2;
    if (Keyword(tokens, i, "TEMP") || Keyword(tokens, i, "TEMPORARY")) ++i;
    if (Keyword(tokens, i, "VIEW")) FindMeasureFields(clean, tokens);
}

SqlctxMeasureDefinition LowerSqlctxMeasureView(ClientContext &context, const string &sql, const string &model_key) {
    return BuildMeasureDefinition(&context, sql, model_key);
}

unique_ptr<SqlctxParseData> ParseSqlctxStoredDefinition(const string &sql, const string &model_key,
                                                       const string &old_catalog, const string &new_catalog) {
    auto declaration = BuildMeasureDefinition(nullptr, sql, model_key, old_catalog, new_catalog);
    if (declaration.content.empty()) return nullptr;
    auto result = make_uniq<SqlctxParseData>();
    result->operation = "measure_view";
    result->content = std::move(declaration.content);
    return result;
}

void RegisterSqlctxRouting(DatabaseInstance &db) {
    auto &config = DBConfig::GetConfig(db);
    auto callback = make_shared_ptr<SqlctxConnectionCallback>();
    ExtensionCallback::Register(config, callback);
    // Register future connections before visiting existing ones. GetOrCreate
    // makes connections opened concurrently with LOAD harmless duplicates.
    for (auto &context : ConnectionManager::Get(db).GetConnectionList()) callback->OnConnectionOpened(*context);
    PlannerExtension planner;
#if SQLCTX_PRE_BIND
    planner.pre_bind_function = SqlctxPreBind;
#endif
    planner.post_bind_function = SqlctxPostBind;
    PlannerExtension::Register(config, planner);
}

void RegisterSqlctxQueryCarrier(ExtensionLoader &loader) {
    TableFunctionSet carriers {SqlctxIdentifier(QUERY_CARRIER)};
    for (idx_t count = 1; count <= 2; ++count) {
        TableFunction carrier(QUERY_CARRIER, vector<LogicalType>(count, LogicalType::VARCHAR), nullptr, nullptr);
        carrier.bind_operator = BindQueryCarrier;
        carriers.AddFunction(carrier);
    }
    loader.RegisterFunction(carriers);
    {
        bool peer_loaded = ExtensionManager::Get(loader.GetDatabaseInstance()).ExtensionIsLoaded("yardstick");
        for (auto name : {"sqlctx_query", "sqlctx_query_scoped", "yardstick", "yardstick_scoped"}) {
            if (peer_loaded && (string(name) == "yardstick" || string(name) == "yardstick_scoped")) continue;
            TableFunctionSet functions {SqlctxIdentifier(name)};
            vector<FunctionDescription> descriptions;
            for (idx_t count = 1; count <= ((string(name) == "yardstick" || string(name) == "sqlctx_query") ? 2 : 1); ++count) {
                TableFunction function(name, vector<LogicalType>(count, LogicalType::VARCHAR), nullptr, nullptr);
                function.bind_operator = BindQueryCarrier;
#if SQLCTX_GRAMMAR_EXTENSION
                function.GetSignature().GetParameter(0).SetName(Identifier("sql"));
                if (count == 2) function.GetSignature().GetParameter(1).SetName(Identifier("warnings"));
#endif
                functions.AddFunction(function);
                FunctionDescription description;
                description.parameter_types = vector<LogicalType>(count, LogicalType::VARCHAR);
                description.parameter_names = count == 1 ? vector<string> {"sql"} : vector<string> {"sql", "warnings"};
                description.description = "Compile a measure-aware SELECT in the caller's transaction and session.";
                description.examples = {string("SELECT * FROM ") + name + "('SELECT 1 AS value')"};
                descriptions.push_back(std::move(description));
            }
            CreateTableFunctionInfo info(std::move(functions));
            info.descriptions = std::move(descriptions);
            loader.RegisterFunction(std::move(info));
        }
    }
}

unique_ptr<ParserExtensionParseData> SqlctxParseData::Copy() const {
    auto copy = make_uniq<SqlctxParseData>();
    copy->operation = operation;
    copy->content = content;
    copy->replace = replace;
    copy->explicit_semantic = explicit_semantic;
    copy->batch_temporary = batch_temporary;
    copy->batch_remaining_queries = batch_remaining_queries;
    if (statement) copy->statement = statement->Copy();
    return std::move(copy);
}

string SqlctxParseData::ToString() const {
    return statement ? statement->ToString() : content;
}

unique_ptr<SQLStatement> SqlctxStatement(unique_ptr<SqlctxParseData> data) {
    auto result = make_uniq<SqlctxSQLStatement>(std::move(data));
    auto &parsed = static_cast<SqlctxParseData &>(*result->parse_data);
    if (parsed.statement) {
        result->named_param_map = parsed.statement->named_param_map;
        result->query = parsed.statement->query;
        result->stmt_location = parsed.statement->stmt_location;
#if SQLCTX_NEW_IDENTIFIER_API
        result->has_anonymous_parameters = parsed.statement->has_anonymous_parameters;
#else
        result->stmt_length = parsed.statement->stmt_length;
#endif
    }
    return std::move(result);
}

unique_ptr<SqlctxParseData> ParseSqlctxDefinition(const string &sql) {
    string clean;
    auto tokens = Tokens(sql, &clean);
    while (!tokens.empty() && tokens.back().text == ";") tokens.pop_back();
    idx_t pos = Keyword(tokens, 0, "SEMANTIC") ? 1 : 0;
    if (Keyword(tokens, pos, "SHOW")) {
        ++pos;
        bool semantic = Keyword(tokens, pos, "SEMANTIC");
        if (semantic) ++pos;
        string kind;
        for (auto name : {"MODELS", "METRICS", "DIMENSIONS", "SEGMENTS", "RELATIONSHIPS"}) {
            if (Keyword(tokens, pos, name)) kind = StringUtil::Lower(name);
        }
        if (semantic && Keyword(tokens, pos, "VIEWS")) kind = "views";
        if (kind.empty()) return nullptr;
        kind.pop_back();
        ++pos;
        auto result = make_uniq<SqlctxParseData>();
        result->operation = "show_" + kind;
        if (Keyword(tokens, pos, "FOR") && kind == "dimension") {
            result->operation = "show_compatible_dimensions";
            result->content = DiscoveryName(tokens, pos + 1, 4);
        } else if (pos < tokens.size()) {
            if (!Keyword(tokens, pos, "FROM")) {
                throw ParserException("SHOW semantic definitions expects FROM model or DIMENSIONS FOR model.metric");
            }
            result->content = DiscoveryName(tokens, pos + 1, 3);
        }
        return result;
    }
    if ((Keyword(tokens, pos, "DESCRIBE") || Keyword(tokens, pos, "DESC")) && Keyword(tokens, pos + 1, "MODEL")) {
        auto result = make_uniq<SqlctxParseData>();
        result->operation = "show_";
        result->content = DiscoveryName(tokens, pos + 2, 3);
        return result;
    }
    if ((Keyword(tokens, pos, "EXPORT") || Keyword(tokens, pos, "IMPORT")) &&
        Keyword(tokens, pos + 1, "SEMANTIC") && Keyword(tokens, pos + 2, "CATALOG")) {
        bool importing = Keyword(tokens, pos, "IMPORT");
        auto result = make_uniq<SqlctxParseData>();
        result->operation = importing ? "import" : "export";
        if (importing) {
            if (pos + 4 != tokens.size() || tokens[pos + 3].text.front() != '\'') {
                throw ParserException("IMPORT SEMANTIC CATALOG expects a quoted catalog snapshot");
            }
            result->content = IdentifierText(tokens[pos + 3].text);
        } else if (pos + 3 != tokens.size()) {
            throw ParserException("EXPORT SEMANTIC CATALOG takes no arguments");
        }
        return result;
    }
    if (Keyword(tokens, pos, "DROP")) {
        ++pos;
        bool view = Keyword(tokens, pos, "SEMANTIC") && Keyword(tokens, pos + 1, "VIEW");
        if (view) ++pos;
        if (!(Keyword(tokens, pos, "MODEL") || Keyword(tokens, pos, "METRIC") ||
              Keyword(tokens, pos, "DIMENSION") || Keyword(tokens, pos, "SEGMENT") || view)) return nullptr;
        auto result = make_uniq<SqlctxParseData>();
        result->operation = "drop_" + StringUtil::Lower(tokens[pos++].text);
        if (Keyword(tokens, pos, "IF") && Keyword(tokens, pos + 1, "EXISTS")) {
            result->replace = true;
            pos += 2;
        }
        result->content = QualifiedNameJson(tokens, pos, view || result->operation == "drop_model" ? 1 : 2);
        return result;
    }
    bool create = Keyword(tokens, pos, "CREATE");
    bool replace = false;
    if (create) {
        ++pos;
        if (Keyword(tokens, pos, "OR") && Keyword(tokens, pos + 1, "REPLACE")) {
            pos += 2;
            replace = true;
        }
    }
    if (pos >= tokens.size()) return nullptr;
    if (create && (Keyword(tokens, pos, "TEMP") || Keyword(tokens, pos, "TEMPORARY"))) ++pos;
    if (create && Keyword(tokens, pos, "VIEW")) {
        auto syntax = FindMeasureFields(clean, tokens);
        if (syntax.measures.empty()) return nullptr;
        auto result = make_uniq<SqlctxParseData>();
        result->operation = "declare_measure_view";
        result->content = Keyword(tokens, 0, "SEMANTIC") ? sql.substr(tokens[1].start) : sql;
        return result;
    }
    if (create && Keyword(tokens, pos, "SEMANTIC") && Keyword(tokens, pos + 1, "VIEW")) {
        pos += 2;
        if (pos + 2 >= tokens.size() || !Keyword(tokens, pos + 1, "AS")) {
            throw ParserException("CREATE SEMANTIC VIEW expects name AS SELECT dimensions and metrics FROM model");
        }
        auto result = make_uniq<SqlctxParseData>();
        result->replace = replace;
        result->operation = "view";
        result->content = clean.substr(tokens[pos].start, tokens.back().end - tokens[pos].start);
        return result;
    }
    bool model = Keyword(tokens, pos, "MODEL");
    bool item = Keyword(tokens, pos, "METRIC") || Keyword(tokens, pos, "DIMENSION") || Keyword(tokens, pos, "SEGMENT");
    if (!model && !item) return nullptr;
    auto result = make_uniq<SqlctxParseData>();
    result->replace = replace;
    result->operation = model ? "model" : "item";
    result->content = clean.substr(tokens[pos].start, tokens.back().end - tokens[pos].start);
    if (model && !create && pos + 2 == tokens.size() && tokens[pos + 1].text != "(") {
        result->operation = "use";
        result->content = IdentifierText(tokens[pos + 1].text);
    } else if (model && create && pos + 2 < tokens.size() && tokens[pos + 2].text == "(") {
        auto name = IdentifierText(tokens[pos + 1].text);
        int depth = 0;
        bool has_name = false;
        bool property_start = false;
        for (idx_t i = pos + 2; i < tokens.size(); ++i) {
            auto &token = tokens[i].text;
            if (token == "(" || token == "[" || token == "{") {
                ++depth;
                property_start = i == pos + 2;
                continue;
            }
            if (token == ")" || token == "]" || token == "}") --depth;
            if (depth == 1 && property_start && Keyword(tokens, i, "NAME") && i + 1 < tokens.size()) {
                auto value = i + 1;
                if (tokens[value].text == ":" || tokens[value].text == "=") ++value;
                if (value >= tokens.size()) {
                    throw ParserException("CREATE MODEL name '%s' is missing a body name", name);
                }
                auto body_name = IdentifierText(tokens[value].text);
                if (body_name != name) {
                    throw ParserException("CREATE MODEL name '%s' does not match body name '%s'", name, body_name);
                }
                has_name = true;
                break;
            }
            property_start = depth == 1 && token == ",";
        }
        auto open = tokens[pos + 2].start;
        if (has_name) {
            result->content = "MODEL " + clean.substr(open, tokens.back().end - open);
        } else {
            auto rest = clean.substr(tokens[pos + 2].end, tokens.back().end - tokens[pos + 2].end);
            auto separator = pos + 3 < tokens.size() && tokens[pos + 3].text == ")" ? "" : ", ";
            result->content = "MODEL (name " + SqlctxLiteral(name) + separator + rest;
        }
    } else if (model && create) {
        result->content = "MODEL " + clean.substr(tokens[pos].end, tokens.back().end - tokens[pos].end);
    }
    return result;
}

unique_ptr<SQLStatement> WrapSqlctxQuery(unique_ptr<SQLStatement> statement, bool explicit_semantic,
                                       const string &source_override, const ParserOptions *parser_options) {
    auto source = source_override.empty() ? statement->query : source_override;
#if !SQLCTX_NEW_IDENTIFIER_API
    if (source_override.empty() && statement->stmt_location < source.size()) {
        source = source.substr(statement->stmt_location, statement->stmt_length ? statement->stmt_length : string::npos);
    }
#endif
    if (statement->type == StatementType::EXPLAIN_STATEMENT) {
        auto &explain = statement->Cast<ExplainStatement>();
        if (explain.stmt->type == StatementType::EXTENSION_STATEMENT) {
            auto &extension = explain.stmt->Cast<ExtensionStatement>();
            if (extension.extension.plan_function == sqlctx_plan) {
                auto &data = static_cast<SqlctxParseData &>(*extension.parse_data);
                if (data.statement) {
                    explicit_semantic |= data.explicit_semantic;
                    auto inner = std::move(data.statement);
                    explain.stmt = std::move(inner);
                }
            }
        }
    } else if (statement->type == StatementType::PREPARE_STATEMENT) {
        auto &prepare = statement->Cast<PrepareStatement>();
        prepare.statement = WrapSqlctxQuery(std::move(prepare.statement), explicit_semantic, source, parser_options);
        return statement;
    }
    // Ordinary queries retain their native statement type. Routing happens
    // after parsing, including when another parser extension accepted them.
    if (!explicit_semantic) {
        if (auto query = QueryInStatement(*statement, true)) {
            auto options = parser_options ? *parser_options : SqlctxBuiltinParserOptions();
            WrapQueryCarrier(*query, source, options);
        }
        return statement;
    }
    if (QueryInStatement(*statement)) {
        auto data = make_uniq<SqlctxParseData>();
        data->statement = std::move(statement);
        data->explicit_semantic = explicit_semantic;
        return SqlctxStatement(std::move(data));
    } else if (statement->type == StatementType::DROP_STATEMENT &&
               statement->Cast<DropStatement>().info->type == CatalogType::VIEW_ENTRY) {
        // The ordinary DROP path resolves native and stored measure views in
        // the caller's transaction, including earlier declarations in a batch.
        return statement;
    } else if (explicit_semantic && statement->type != StatementType::EXTENSION_STATEMENT) {
        throw ParserException("SEMANTIC expects SELECT, CREATE VIEW, CREATE TABLE AS, INSERT SELECT or a semantic definition");
    }
    return statement;
}

static bool YardstickOwnsSyntax(ParserExtensionInfo *info, const string &query) {
    auto parser_info = dynamic_cast<SqlctxParserInfo *>(info);
    if (!parser_info || !ExtensionManager::Get(parser_info->database).ExtensionIsLoaded("yardstick")) return false;
    auto tokens = Tokens(query);
    // SQLCtx declarations and explicit semantic queries remain ours, even if a
    // definition contains an expression whose function is named aggregate.
    if (Keyword(tokens, 0, "SEMANTIC") || Keyword(tokens, 0, "MODEL") || Keyword(tokens, 0, "METRIC") ||
        Keyword(tokens, 0, "DIMENSION") || Keyword(tokens, 0, "SEGMENT")) return false;
    idx_t create_kind = Keyword(tokens, 1, "OR") && Keyword(tokens, 2, "REPLACE") ? 3 : 1;
    if (Keyword(tokens, 0, "CREATE") && Keyword(tokens, create_kind, "SEMANTIC")) return false;
    for (idx_t i = 0; i + 1 < tokens.size(); ++i) {
        if (Keyword(tokens, i, "AS") && Keyword(tokens, i + 1, "MEASURE")) return true;
        if (!Keyword(tokens, i, "AGGREGATE") || tokens[i + 1].text != "(") continue;
        // DuckDB's aggregate(list, name, ...) is ordinary SQL. A measure call
        // has one argument; commas inside nested expressions are not arguments.
        idx_t depth = 1;
        bool multiple_arguments = false;
        for (idx_t argument = i + 2; argument < tokens.size(); ++argument) {
            auto &token = tokens[argument].text;
            if (token == "(" || token == "[" || token == "{") ++depth;
            else if (token == ")" || token == "]" || token == "}") {
                if (--depth == 0) {
                    if (!multiple_arguments) return true;
                    break;
                }
            } else if (token == "," && depth == 1) multiple_arguments = true;
        }
    }
    return false;
}

#if SQLCTX_NEW_IDENTIFIER_API
static void FlattenBatchStatements(vector<unique_ptr<SQLStatement>> &statements) {
    vector<unique_ptr<SQLStatement>> flat;
    std::function<void(unique_ptr<SQLStatement>)> append = [&](unique_ptr<SQLStatement> statement) {
        if (statement->type == StatementType::MULTI_STATEMENT) {
            for (auto &child : statement->Cast<MultiStatement>().statements) append(std::move(child));
        } else flat.push_back(std::move(statement));
    };
    for (auto &statement : statements) append(std::move(statement));
    statements = std::move(flat);
}
#endif

static SQLStatement &BatchStatement(SQLStatement &statement) {
    if (statement.type == StatementType::EXTENSION_STATEMENT) {
        auto &extension = statement.Cast<ExtensionStatement>();
        if (extension.extension.plan_function == sqlctx_plan) {
            auto &data = static_cast<SqlctxParseData &>(*extension.parse_data);
            if (data.statement) return BatchStatement(*data.statement);
        }
    }
    return statement;
}

static bool BatchDropsTemporary(SQLStatement &statement, const string &name) {
    auto &native = BatchStatement(statement);
    if (native.type != StatementType::DROP_STATEMENT) return false;
    auto &drop = *native.Cast<DropStatement>().info;
#if SQLCTX_NEW_IDENTIFIER_API
    auto &target = drop.GetQualifiedName();
    auto target_name = SqlctxName(target.Name());
    auto catalog = SqlctxName(target.Catalog());
    auto schema = SqlctxName(target.Schema());
#else
    auto &target_name = drop.name;
    auto &catalog = drop.catalog;
    auto &schema = drop.schema;
#endif
    return drop.type == CatalogType::VIEW_ENTRY &&
           StringUtil::CIEquals(target_name, name) &&
           (catalog.empty() || StringUtil::CIEquals(catalog, "temp")) &&
           (schema.empty() || StringUtil::CIEquals(schema, "temp"));
}

static bool BatchReadsTemporary(SQLStatement &statement, const string &name) {
    auto &native = BatchStatement(statement);
#if SQLCTX_NEW_IDENTIFIER_API
    if (native.type == StatementType::MULTI_STATEMENT) {
        bool found = false;
        for (auto &child : native.Cast<MultiStatement>().statements) found |= BatchReadsTemporary(*child, name);
        return found;
    }
#endif
    auto query = QueryInStatement(native, true);
    if (!query) return false;
    auto original = UnwrapQueryCarrier(*query);
    if (original) query = original.get();
    RoutingReferences references;
    references.Query(*query->node);
    if (!references.aggregate) return false;
    bool found = false;
    for (auto source : references.sources) {
#if SQLCTX_NEW_IDENTIFIER_API
        auto &target = source->GetQualifiedName();
        if (StringUtil::CIEquals(SqlctxName(target.Name()), name) && target.Catalog().empty() &&
            target.Schema().empty()) found = true;
#else
        if (StringUtil::CIEquals(source->table_name, name) && source->catalog_name.empty() &&
            source->schema_name.empty()) found = true;
#endif
    }
    if (found && native.type == StatementType::SELECT_STATEMENT) {
        throw ParserException("TEMPORARY AS MEASURE views cannot be returned directly from a statement batch");
    }
    return found;
}

static bool PrepareTemporaryMeasureBatch(vector<unique_ptr<SQLStatement>> &statements,
                                         const ParserOptions &options) {
    bool batch_temporary = false;
    for (idx_t index = 0; index < statements.size(); ++index) {
        auto &statement = *statements[index];
        if (statement.type != StatementType::EXTENSION_STATEMENT) continue;
        auto &extension = statement.Cast<ExtensionStatement>();
        if (extension.extension.plan_function != sqlctx_plan) continue;
        auto &data = static_cast<SqlctxParseData &>(*extension.parse_data);
        if (data.operation != "declare_measure_view") continue;
        auto target = SqlctxMeasureViewTarget(data.content);
        if (!target.temporary) continue;
        // Header aliases require live schema binding and define session-local
        // views. Simple declarations retain the upstream statement-batch scope.
        auto tokens = Tokens(data.content);
        auto clean = data.content;
        auto syntax = FindMeasureFields(clean, tokens);
        Parser header(WithoutOverrides(options));
        header.ParseQuery(clean.substr(0, tokens.at(syntax.body).start) + "SELECT 1");
        auto &view = header.statements.at(0)->Cast<CreateStatement>().info->Cast<CreateViewInfo>();
        if (!view.aliases.empty()) continue;
        bool used = false;
        for (idx_t consumer = index + 1; consumer < statements.size(); ++consumer) {
            if (BatchDropsTemporary(*statements[consumer], target.name)) {
                used = true;
                break;
            }
            used |= BatchReadsTemporary(*statements[consumer], target.name);
        }
        if (!used) {
            throw ParserException("TEMPORARY AS MEASURE views must be used in the same statement batch as AGGREGATE()");
        }
        data.batch_temporary = true;
#if !SQLCTX_NEW_IDENTIFIER_API
        data.batch_remaining_queries = statements.size() - index;
#endif
        batch_temporary = true;
    }
    return batch_temporary;
}

ParserOverrideResult sqlctx_parser_override(ParserExtensionInfo *info, const string &query, ParserOptions &options) {
    auto tokens = Tokens(query);
    if (Keyword(tokens, 0, "SET") && Keyword(tokens, 1, "active_grammar_extensions")) {
        for (auto &token : tokens) {
            if (!token.text.empty() && token.text.front() == '\'' &&
                StringUtil::CIEquals(IdentifierText(token.text), "yardstick")) EnsureSqlctxGrammarAlias(info);
        }
    }
    // A composed PEG grammar shares syntax, not another extension's private
    // transformer state. Let Yardstick establish its capture scope for measure
    // syntax before parsing it. The lexer excludes comments and quoted text.
    if (YardstickOwnsSyntax(info, query)) return ParserOverrideResult();
    vector<unique_ptr<SQLStatement>> statements;
    if (ParseSqlctxGrammar(info, query, options, statements)) {
#if SQLCTX_NEW_IDENTIFIER_API
        FlattenBatchStatements(statements);
        bool batch_temporary = PrepareTemporaryMeasureBatch(statements, options);
#endif
        for (auto &statement : statements) statement = WrapSqlctxQuery(std::move(statement), false, "", &options);
#if SQLCTX_NEW_IDENTIFIER_API
        if (batch_temporary) {
            // Native expansion preserves statement order, while its query-end
            // callback restores batch-local views on success and on failure.
            auto batch = make_uniq<MultiStatement>();
            batch->query = query;
            batch->statements = std::move(statements);
            statements.push_back(std::move(batch));
        }
#endif
    } else {
        ParseCompatibility(query, options, statements);
        PrepareTemporaryMeasureBatch(statements, options);
    }
    return ParserOverrideResult(std::move(statements));
}

#if SQLCTX_TOKEN_PARSE_FN
ParserExtensionParseResult sqlctx_parse(ParserExtensionInfo *, const vector<SimpleToken> &) {
    // All custom forms, including SEMANTIC, are handled by the full-source
    // override. Never reconstruct source from a post-failure token tail.
    return ParserExtensionParseResult();
}
#else
ParserExtensionParseResult sqlctx_parse(ParserExtensionInfo *, const string &query) {
    auto definition = ParseSqlctxDefinition(query);
    if (definition) return ParserExtensionParseResult(std::move(definition));
    return ParserExtensionParseResult();
}
#endif

ParserExtensionPlanResult sqlctx_plan(ParserExtensionInfo *, ClientContext &context,
                                         unique_ptr<ParserExtensionParseData> parsed) {
    auto &data = static_cast<SqlctxParseData &>(*parsed);
    if (data.operation == "stored_ddl") return PlanSqlctxStoredDDL(context, data.content);
    if (data.operation == "declare_measure_view") {
        return PlanSqlctxMeasureView(context, data.content, data.batch_temporary, data.batch_remaining_queries);
    }
    if (data.operation == "export") return PlanSqlctxCatalog("export", "", "");
    if (data.operation == "show_compatible_dimensions") return PlanSqlctxCatalog("dimension", "", data.content);
    if (StringUtil::StartsWith(data.operation, "show_")) {
        return PlanSqlctxCatalog(data.operation.substr(5), data.content, "");
    }
    if (!data.operation.empty()) {
        return PlanSqlctxMutation(context, data.operation, data.content, data.replace);
    }
    context.registered_state->Remove("sqlctx_bind");
    context.registered_state->Insert("sqlctx_bind", make_shared_ptr<SqlctxBindState>(std::move(parsed)));
    // DuckDB's operator extension binds the original or rewritten AST using the
    // same ClientContext, preserving temporary tables, parameters and snapshots.
    throw BinderException("Use sqlctx_bind instead");
}

BoundStatement sqlctx_bind(ClientContext &context, Binder &binder, OperatorExtensionInfo *, SQLStatement &statement) {
    auto routing = context.registered_state->Get<SqlctxRoutingState>(ROUTING_STATE);
    if (routing && routing->probe_error) return {};
    if (routing && routing->candidate) return routing->BindCandidate(binder);
    if (statement.type != StatementType::EXTENSION_STATEMENT) return {};
    auto &extension = statement.Cast<ExtensionStatement>();
    if (extension.extension.plan_function != sqlctx_plan) return {};
    auto state = context.registered_state->Get<SqlctxBindState>("sqlctx_bind");
    // Definition and discovery statements bind directly through their plan
    // function. Only query wrappers leave deferred bind data; preserve any
    // genuine planning error from the other statement forms.
    if (!state || !state->data) return {};
    // Take ownership before a nested bind can replace the registered state.
    auto parsed = std::move(state->data);
    auto &data = static_cast<SqlctxParseData &>(*parsed);
    if (!data.statement) throw InternalException("sqlctx query statement is missing");
    RegisterSqlctxCatalogRead(context, binder.GetStatementProperties());
    auto snapshot = ReadSqlctxCatalog(context);
    auto original = CompileSemanticStatement(context, *data.statement, snapshot, data.explicit_semantic);
    if (!original) original = data.statement->Copy();
    auto child_binder = Binder::CreateBinder(context, &binder);
    return child_binder->Bind(*original);
}

unique_ptr<LogicalExtensionOperator> SqlctxOperatorExtension::Deserialize(Deserializer &) {
    throw InternalException("sqlctx operator should not be serialized");
}

} // namespace duckdb
