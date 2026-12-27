/*
 * sqlctx C API
 *
 * FFI bindings for the sqlctx semantic layer library.
 */

#ifndef SQLCTX_H
#define SQLCTX_H

#include <stdbool.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Result from rewrite operation */
typedef struct {
    char *sql;          /* Rewritten SQL (NULL if error) */
    char *error;        /* Error message (NULL if success) */
    bool was_rewritten; /* Whether the query was rewritten (false = passthrough) */
} SqlctxRewriteResult;

/* Stateless catalog operations. Snapshot and active_model may be NULL or empty.
 * All other inputs must be NUL-terminated UTF-8 strings. Operations are model,
 * item, use, yaml, file, and legacy_sql. No context registry or sidecar is changed.
 * Publish a successful snapshot in the host transaction; active_model belongs to
 * the calling session. Free every result with sqlctx_free_snapshot_result.
 */
typedef struct {
    char *snapshot;
    char *active_model;
    char *error;
} SqlctxSnapshotResult;

SqlctxSnapshotResult sqlctx_snapshot_apply(const char *snapshot, const char *active_model,
                                                  const char *operation, const char *content, bool replace);
void sqlctx_free_snapshot_result(SqlctxSnapshotResult result);

/* Import host-authorized UTF-8 contents without accessing files or environment.
 * Directory imports retain cross-file inheritance and relationship inference.
 * Inputs are borrowed for the call; free the returned snapshot normally.
 */
typedef struct {
    const char *path;
    const char *content;
} SqlctxSource;

SqlctxSnapshotResult sqlctx_snapshot_load_sources(const char *snapshot, const SqlctxSource *sources,
                                                         size_t count, bool directory);

/* Direct rewrite after the host has identified semantic field references.
 * Returns compiler errors instead of falling back to ordinary SQL.
 */
SqlctxRewriteResult sqlctx_snapshot_rewrite(const char *snapshot, const char *sql);

/* Return a MODEL as one SELECT with inline AS MEASURE fields, without an
 * enclosing subquery or caller alias. NULL sql and error mean no applicable
 * translation. When all_fields is true, project all public fields (while still
 * checking fields for segments, grains, or private references). When
 * prefer_rollups is true, decline models that define pre-aggregations so the
 * MODEL compiler can route to rollups. Release with sqlctx_free_result. */
SqlctxRewriteResult sqlctx_snapshot_measure_source(const char *snapshot, const char *model,
                                                  const char *const *fields, size_t count,
                                                  bool all_fields, bool prefer_rollups);

/* Immutable decoded snapshot for repeated compilation. The host owns its
 * lifetime and must replace the handle when its transactional payload changes.
 * On failure create returns NULL and sets *error (free with sqlctx_free).
 * On success *error is NULL. No physical database types/results are cached.
 * Calls borrow the handle; do not free it while a call is in progress.
 */
typedef struct SqlctxCompiler SqlctxCompiler;
SqlctxCompiler *sqlctx_compiler_create(const char *snapshot, char **error);
SqlctxRewriteResult sqlctx_compiler_rewrite(const SqlctxCompiler *compiler, const char *sql);
SqlctxRewriteResult sqlctx_compiler_explain(const SqlctxCompiler *compiler, const char *sql);
/* Warnings are newline-separated compiler diagnostics, never emitted at bind time.
 * Free all three owned strings with sqlctx_free_diagnostics_result. */
typedef struct {
    char *sql;
    char *warnings;
    char *error;
} SqlctxDiagnosticsResult;
SqlctxDiagnosticsResult sqlctx_snapshot_rewrite_with_warnings(const char *snapshot, const char *sql);
SqlctxDiagnosticsResult sqlctx_compiler_rewrite_with_warnings(const SqlctxCompiler *compiler, const char *sql);
void sqlctx_free_diagnostics_result(SqlctxDiagnosticsResult result);
void sqlctx_compiler_free(SqlctxCompiler *compiler);
/* Returns a JSON compiler report in result.sql; free with sqlctx_free_result. */
SqlctxRewriteResult sqlctx_snapshot_explain(const char *snapshot, const char *sql);

/* Host routing can compile multiple catalog-scoped parts of one query. Retain
 * their real compiler reports while returning SQL for the host AST lowering.
 * Free all owned strings with sqlctx_free_plan_explanation. */
typedef struct {
    char *sql;
    char *report;
    char *error;
} SqlctxPlanExplanation;
SqlctxPlanExplanation sqlctx_snapshot_plan_explanation(const char *snapshot, const char *sql);
void sqlctx_free_plan_explanation(SqlctxPlanExplanation result);

/* Explicit capability opt-in for DuckDB hosts implementing the native measure
 * window, aggregate-decoration and joined-visibility AST lowerers. These calls
 * may return internal __sqlctx_* payloads, not standalone executable SQL.
 * Original entrypoints reject unsupported native operations. A native compiler
 * retains this capability for rewrite, diagnostics and explanation calls.
 * Ownership and error handling are identical to the original entrypoints. */
SqlctxCompiler *sqlctx_compiler_create_native(const char *snapshot, char **error);
SqlctxRewriteResult sqlctx_snapshot_rewrite_native(const char *snapshot, const char *sql);
SqlctxDiagnosticsResult sqlctx_snapshot_rewrite_with_warnings_native(const char *snapshot, const char *sql);
SqlctxPlanExplanation sqlctx_snapshot_plan_explanation_native(const char *snapshot, const char *sql);

/* reports is a JSON array of the reports returned above. result.sql contains
 * one JSON report with final host SQL and the collected compiler observations. */
SqlctxRewriteResult sqlctx_combine_plan_explanations(const char *sql, const char *reports);

typedef struct {
    char *name;
    char **fields;
    size_t field_count;
    bool is_measure_view;
} SqlctxModelInfo;

typedef struct {
    SqlctxModelInfo *models;
    size_t count;
    char *error;
} SqlctxModelList;

/* Model names and semantic fields, sorted and owned by the returned result.
 * When count == 0, models is NULL; when field_count == 0, fields is NULL.
 * Always release with sqlctx_free_model_list(). */
SqlctxModelList sqlctx_snapshot_list_models(const char *snapshot);
void sqlctx_free_model_list(SqlctxModelList result);

/* Rich catalog metadata. Optional strings are NULL when not declared. The
 * semantic_type describes a metric/dimension; data_type is an authored logical
 * type, not a guess about the physical result. definition is complete JSON.
 */
typedef struct {
    char *kind;
    char *model_name;
    char *name;
    char *qualified_name;
    char *label;
    char *description;
    char *semantic_type;
    char *data_type;
    char *sql;
    char *aggregation;
    char *target_model;
    char *relationship_type;
    char *granularity;
    bool is_public;
    char *definition;
    /* One-based SELECT * position for model dimensions/metrics; zero otherwise. */
    size_t column_index;
} SqlctxCatalogEntry;

typedef struct {
    SqlctxCatalogEntry *entries;
    size_t count;
    char *error;
} SqlctxCatalogEntries;

/* Empty kind/model selects all. Non-NULL metric is a JSON array of model and
 * metric identifiers and selects compatible dimensions. When count == 0,
 * entries is NULL. Results own all memory; free with sqlctx_free_catalog_entries().
 */
SqlctxCatalogEntries sqlctx_snapshot_catalog(const char *snapshot, const char *kind,
                                                     const char *model, const char *metric);
void sqlctx_free_catalog_entries(SqlctxCatalogEntries result);

/* Export returns a lossless versioned snapshot for the 'import' operation. Free
 * the text result
 * with sqlctx_free_result(); the text is in the result's sql member.
 */
SqlctxRewriteResult sqlctx_snapshot_export(const char *snapshot);

/*
 * Load semantic models from YAML string.
 *
 * Returns NULL on success, non-NULL error message on failure.
 * Caller must free the returned string with sqlctx_free().
 */
char *sqlctx_load_yaml(const char *yaml);
char *sqlctx_load_yaml_for_context(const char *context, const char *yaml);

/*
 * Load semantic models from a file or directory path.
 *
 * If path is a directory, loads all .yaml/.yml files in it.
 * Returns NULL on success, non-NULL error message on failure.
 * Caller must free the returned string with sqlctx_free().
 */
char *sqlctx_load_file(const char *path);
char *sqlctx_load_file_for_context(const char *context, const char *path);

/*
 * Clear all loaded semantic models.
 */
void sqlctx_clear(void);
void sqlctx_clear_for_context(const char *context);

/*
 * Define a semantic model from SQL definition format.
 *
 * Parses the definition, saves to file, and loads into current session.
 * If `replace` is true, removes any existing model with the same name from the file.
 *
 * db_path: Path to the database file (NULL for in-memory/session-local).
 *   - Must be valid UTF-8 if non-NULL; invalid UTF-8 returns an error.
 *   - If db_path is "foo.duckdb", definitions are saved to "foo.sqlctx.sql"
 *   - If db_path is NULL or ":memory:", definitions are not persisted
 *   - Leave the hidden .lck file in place between writes. Symlinks and
 *     non-regular files at .lck/.lock are rejected. During upgrades
 *     a temporary .lock directory excludes a legacy writer. Two legacy
 *     writers can still race each other. After a crash, retry with a new
 *     writer. Remove a legacy lock file only after excluding all writers.
 *
 * Returns NULL on success, non-NULL error message on failure.
 * Caller must free the returned string with sqlctx_free().
 */
char *sqlctx_define(const char *definition_sql, const char *db_path, bool replace);
char *sqlctx_define_for_context(const char *context, const char *definition_sql, const char *db_path, bool replace);

/*
 * Auto-load definitions from file if it exists.
 *
 * Called on extension load to restore previously saved definitions.
 * Looks for the definitions file based on db_path (same logic as sqlctx_define;
 * invalid UTF-8 db_path returns an error without clearing the context).
 * If the context changes while reading, the newer state is preserved and
 * the caller can retry from a fresh snapshot.
 *
 * Returns NULL on success (including when file doesn't exist), non-NULL error
 * message on failure. Caller must free the returned string with sqlctx_free().
 */
char *sqlctx_autoload(const char *db_path);
char *sqlctx_autoload_for_context(const char *context, const char *db_path);

/*
 * Add a metric/dimension/segment to a model.
 *
 * Supports syntaxes:
 *   - "METRIC (name foo, ...)" - adds to active model
 *   - "METRIC model.foo (...)" - adds to specified model
 *   - "METRIC foo AS SUM(x)" - adds to active model
 *   - "METRIC model.foo AS SUM(x)" - adds to specified model
 *
 * definition_sql: The definition (e.g., "METRIC revenue AS SUM(amount)")
 * db_path: Path to database file for persistence (NULL for in-memory)
 * is_replace: If true, replace existing metric/dimension with same name
 *
 * Returns NULL on success, error message on failure.
 * Caller must free the returned string with sqlctx_free().
 */
char *sqlctx_add_definition(const char *definition_sql, const char *db_path, bool is_replace);
char *sqlctx_add_definition_for_context(const char *context, const char *definition_sql, const char *db_path, bool is_replace);

/*
 * Set the active model for subsequent METRIC/DIMENSION/SEGMENT additions.
 *
 * model_name: Name of an existing model to use as the active model.
 *
 * Returns NULL on success, error message on failure.
 * Caller must free the returned string with sqlctx_free().
 */
char *sqlctx_use(const char *model_name);
char *sqlctx_use_for_context(const char *context, const char *model_name);

/*
 * Check if a table name is a registered semantic model.
 */
bool sqlctx_is_model(const char *table_name);
bool sqlctx_is_model_for_context(const char *context, const char *table_name);

/*
 * Get list of registered model names (comma-separated).
 *
 * Caller must free the returned string with sqlctx_free().
 */
char *sqlctx_list_models(void);
char *sqlctx_list_models_for_context(const char *context);

/*
 * Rewrite a SQL query using semantic definitions.
 *
 * Returns a SqlctxRewriteResult struct.
 * Caller must free with sqlctx_free_result().
 */
SqlctxRewriteResult sqlctx_rewrite(const char *sql);
SqlctxRewriteResult sqlctx_rewrite_for_context(const char *context, const char *sql);

/*
 * Stateless, policy-aware SemanticInput v1 entrypoints. All arguments must be
 * non-NULL, NUL-terminated UTF-8 strings. Context is query context JSON (use
 * "{}" for no caller attributes). A missing input_dialect defaults to "duckdb".
 * Neither function changes loaded YAML models.
 * Free every returned result with sqlctx_free_result(). On success sql is
 * non-NULL and was_rewritten is true; on failure error is non-NULL.
 */
SqlctxRewriteResult sqlctx_compile_semantic_input(const char *input_json, const char *query_json);
SqlctxRewriteResult sqlctx_rewrite_semantic_input(const char *input_json, const char *sql, const char *context_json);

/*
 * Free a string returned by sqlctx functions.
 */
void sqlctx_free(char *ptr);

/*
 * Free a SqlctxRewriteResult.
 */
void sqlctx_free_result(SqlctxRewriteResult result);

#ifdef __cplusplus
}
#endif

#endif /* SQLCTX_H */
