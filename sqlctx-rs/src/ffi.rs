//! C FFI bindings for sqlctx-rs
//!
//! Exposes the query rewriter to C/C++ consumers like the DuckDB extension.
//!
//! Safety: These functions are `extern "C"` and expect valid C strings.
//! Callers must ensure pointers are valid. Documented in header.
#![allow(clippy::not_unsafe_ptr_arg_deref)]

use std::collections::{HashMap, HashSet};
use std::ffi::{CStr, CString};
use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::os::raw::c_char;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::path::{Path, PathBuf};
use std::ptr;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use once_cell::sync::Lazy;

use crate::config::{
    load_from_directory_with_metadata, load_from_file_with_metadata,
    load_from_sql_string_with_metadata, load_literal_yaml_with_metadata, parse_sql_model,
    LoadedGraphMetadata,
};
use crate::core::SemanticGraph;
use crate::sql::QueryRewriter;

mod catalog;

const DEFAULT_CONTEXT_KEY: &str = "__sqlctx_default_context__";
const DEFINITIONS_LOCK_TIMEOUT: Duration = Duration::from_secs(10);
static TEMP_FILE_COUNTER: AtomicU64 = AtomicU64::new(0);

#[derive(Default, Clone)]
struct FfiState {
    graph: SemanticGraph,
    active_model: Option<String>,
}

/// Semantic graph state keyed by DuckDB database/session context.
static FFI_STATES: Lazy<Mutex<HashMap<String, Arc<FfiState>>>> =
    Lazy::new(|| Mutex::new(HashMap::new()));

fn lock_ffi_states() -> MutexGuard<'static, HashMap<String, Arc<FfiState>>> {
    FFI_STATES
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn ffi_guard_error_ptr(operation: impl FnOnce() -> *mut c_char) -> *mut c_char {
    catch_unwind(AssertUnwindSafe(operation))
        .unwrap_or_else(|_| semantic_error("internal panic in sqlctx FFI"))
}

fn ffi_guard_rewrite(operation: impl FnOnce() -> SqlctxRewriteResult) -> SqlctxRewriteResult {
    catch_unwind(AssertUnwindSafe(operation)).unwrap_or_else(|_| SqlctxRewriteResult {
        sql: ptr::null_mut(),
        error: semantic_error("internal panic in sqlctx FFI"),
        was_rewritten: false,
    })
}

fn ffi_guard_bool(operation: impl FnOnce() -> bool) -> bool {
    catch_unwind(AssertUnwindSafe(operation)).unwrap_or(false)
}

fn ffi_guard_void(operation: impl FnOnce()) {
    let _ = catch_unwind(AssertUnwindSafe(operation));
}

/// Result from rewrite operation
#[repr(C)]
pub struct SqlctxRewriteResult {
    /// Rewritten SQL (null if error)
    pub sql: *mut c_char,
    /// Error message (null if success)
    pub error: *mut c_char,
    /// Whether the query was rewritten (false = passthrough)
    pub was_rewritten: bool,
}

fn c_string_arg_str(ptr: *const c_char, name: &str) -> Result<String, String> {
    if ptr.is_null() {
        return Err(format!("null {name} pointer"));
    }

    unsafe {
        CStr::from_ptr(ptr)
            .to_str()
            .map(str::to_string)
            .map_err(|e| format!("invalid UTF-8: {e}"))
    }
}

fn c_string_arg(ptr: *const c_char, name: &str) -> std::result::Result<String, *mut c_char> {
    c_string_arg_str(ptr, name).map_err(semantic_error)
}

fn context_key_str(context: *const c_char) -> Result<String, String> {
    if context.is_null() {
        return Ok(DEFAULT_CONTEXT_KEY.to_string());
    }

    let raw = unsafe {
        CStr::from_ptr(context)
            .to_str()
            .map_err(|e| format!("invalid UTF-8: {e}"))?
    };
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        Ok(DEFAULT_CONTEXT_KEY.to_string())
    } else {
        Ok(trimmed.to_string())
    }
}

fn context_key(context: *const c_char) -> std::result::Result<String, *mut c_char> {
    context_key_str(context).map_err(semantic_error)
}

fn active_model_for_loaded_models(model_order: &[String]) -> Option<String> {
    if model_order.len() == 1 {
        model_order.first().cloned()
    } else {
        None
    }
}

fn merge_loaded_models(key: String, metadata: LoadedGraphMetadata) -> *mut c_char {
    let mut states = lock_ffi_states();
    let state = states.entry(key).or_default();
    // A valid input graph can still conflict with existing relationship
    // roles. Publish only after the complete merge succeeds.
    let mut candidate = state.as_ref().clone();
    for model in metadata.graph.models() {
        if let Err(e) = candidate.graph.replace_model(model.clone()) {
            return semantic_error(format!("adding model: {e}"));
        }
    }
    candidate.active_model = active_model_for_loaded_models(&metadata.model_order);
    *state = Arc::new(candidate);
    ptr::null_mut()
}

/// Load semantic models from literal YAML supplied by SQL callers.
/// Environment substitution is reserved for trusted file configuration.
///
/// Returns null on success, error message on failure.
/// Caller must free the returned string with `sqlctx_free`.
#[no_mangle]
pub extern "C" fn sqlctx_load_yaml(yaml: *const c_char) -> *mut c_char {
    sqlctx_load_yaml_for_context(ptr::null(), yaml)
}

/// Load literal YAML into a context-keyed graph without environment substitution.
#[no_mangle]
pub extern "C" fn sqlctx_load_yaml_for_context(
    context: *const c_char,
    yaml: *const c_char,
) -> *mut c_char {
    ffi_guard_error_ptr(|| {
        let key = match context_key(context) {
            Ok(key) => key,
            Err(error) => return error,
        };
        let yaml_str = match c_string_arg(yaml, "yaml") {
            Ok(value) => value,
            Err(error) => return error,
        };

        match load_literal_yaml_with_metadata(&yaml_str) {
            Ok(metadata) => merge_loaded_models(key, metadata),
            Err(e) => semantic_error(e),
        }
    })
}

/// Load semantic models from a file or directory path
///
/// Returns null on success, error message on failure.
/// Caller must free the returned string with `sqlctx_free`.
#[no_mangle]
pub extern "C" fn sqlctx_load_file(path: *const c_char) -> *mut c_char {
    sqlctx_load_file_for_context(ptr::null(), path)
}

/// Load semantic models from a file or directory into a context-keyed graph.
#[no_mangle]
pub extern "C" fn sqlctx_load_file_for_context(
    context: *const c_char,
    path: *const c_char,
) -> *mut c_char {
    ffi_guard_error_ptr(|| {
        let key = match context_key(context) {
            Ok(key) => key,
            Err(error) => return error,
        };
        let path_str = match c_string_arg(path, "path") {
            Ok(value) => value,
            Err(error) => return error,
        };

        let path = Path::new(&path_str);

        // Check if path exists
        if !path.exists() {
            return semantic_error(format!("path does not exist: {path_str}"));
        }

        let result = if path.is_dir() {
            load_from_directory_with_metadata(path)
        } else {
            load_from_file_with_metadata(path)
        };

        match result {
            Ok(metadata) => merge_loaded_models(key, metadata),
            Err(e) => semantic_error(e),
        }
    })
}

/// Clear all loaded semantic models
#[no_mangle]
pub extern "C" fn sqlctx_clear() {
    sqlctx_clear_for_context(ptr::null());
}

/// Clear all loaded semantic models for one context.
#[no_mangle]
pub extern "C" fn sqlctx_clear_for_context(context: *const c_char) {
    ffi_guard_void(|| {
        let Ok(key) = context_key_str(context) else {
            return;
        };
        let mut states = lock_ffi_states();
        states.insert(key, Arc::default());
    });
}

/// Define a semantic model from SQL definition format
///
/// Parses the definition, saves to file, and loads into current session.
/// If `replace` is true, removes any existing model with the same name from the file.
///
/// Returns null on success, error message on failure.
/// Caller must free the returned string with `sqlctx_free`.
#[no_mangle]
pub extern "C" fn sqlctx_define(
    definition_sql: *const c_char,
    db_path: *const c_char,
    replace: bool,
) -> *mut c_char {
    sqlctx_define_for_context(ptr::null(), definition_sql, db_path, replace)
}

/// Define a semantic model in a context-keyed graph.
#[no_mangle]
pub extern "C" fn sqlctx_define_for_context(
    context: *const c_char,
    definition_sql: *const c_char,
    db_path: *const c_char,
    replace: bool,
) -> *mut c_char {
    ffi_guard_error_ptr(|| {
        let key = match context_key(context) {
            Ok(key) => key,
            Err(error) => return error,
        };
        let sql_str = match c_string_arg(definition_sql, "definition_sql") {
            Ok(value) => value,
            Err(error) => return error,
        };

        // Parse the definition to validate and get model name
        let model = match parse_sql_model(&sql_str) {
            Ok(m) => m,
            Err(e) => return semantic_error(format!("parsing definition: {e}")),
        };

        let model_name = model.name.clone();

        let definitions_path = match get_definitions_path(db_path) {
            Ok(path) => path,
            Err(e) => return semantic_error(e),
        };
        // Never wait on a different process while holding the registry mutex.
        let _lock = match definitions_path
            .as_deref()
            .map(lock_definitions_file)
            .transpose()
        {
            Ok(lock) => lock,
            Err(e) => return semantic_error(format!("locking definitions file: {e}")),
        };

        // Stage all in-memory work before updating the sidecar.
        let mut states = lock_ffi_states();
        let state = states.entry(key).or_default();
        let mut candidate_state = state.as_ref().clone();
        let result = if replace {
            candidate_state.graph.replace_model(model)
        } else {
            candidate_state.graph.add_model(model)
        };
        if let Err(e) = result {
            return semantic_error(format!("adding model to session: {e}"));
        }
        candidate_state.active_model = Some(model_name.clone());

        if let Some(definitions_path) = definitions_path.as_ref() {
            let content = match read_definitions_file(definitions_path) {
                Ok(content) => content,
                Err(e) => return semantic_error(format!("reading definitions file: {e}")),
            };
            let content = if replace {
                remove_model_from_content(&content, &model_name)
            } else {
                content
            };
            let candidate_content = append_definition_to_content(&content, &sql_str);
            if let Err(e) = validate_definitions_content(&candidate_content) {
                return semantic_error(format!("validating definitions file: {e}"));
            }
            if let Err(e) = write_definitions_file_atomic(definitions_path, &candidate_content) {
                return semantic_error(format!("writing to definitions file: {e}"));
            }
        }

        *state = Arc::new(candidate_state);

        ptr::null_mut() // Success
    })
}

/// Get the definitions file path based on database path.
/// Returns `Err` on invalid UTF-8 rather than silently treating the DB as `:memory:`.
fn get_definitions_path(db_path: *const c_char) -> Result<Option<PathBuf>, String> {
    if db_path.is_null() {
        return Ok(None);
    }

    let path_str = unsafe {
        CStr::from_ptr(db_path)
            .to_str()
            .map(str::trim)
            .map_err(|e| format!("invalid UTF-8 in db_path: {e}"))?
    };

    if path_str.is_empty() || path_str == ":memory:" {
        return Ok(None);
    }

    // Replace .duckdb extension with .sqlctx.sql
    let db_path = Path::new(path_str);
    let stem = db_path.file_stem().unwrap_or_default();
    let parent = db_path.parent().unwrap_or(Path::new("."));
    Ok(Some(
        parent.join(format!("{}.sqlctx.sql", stem.to_string_lossy())),
    ))
}

/// Remove a model definition from the file by name
#[cfg(test)]
fn remove_model_from_file(path: &Path, model_name: &str) -> std::io::Result<()> {
    let _definitions_lock = lock_definitions_file(path)?;
    let content = read_definitions_file(path)?;
    let result = remove_model_from_content(&content, model_name);
    write_definitions_file_atomic(path, &result)
}

fn remove_model_from_content(content: &str, model_name: &str) -> String {
    let mut result = String::new();

    let mut cursor = 0;
    for (start, end) in model_definition_ranges(content) {
        result.push_str(&content[cursor..start]);

        let block = &content[start..end];
        let should_remove = parse_sql_model(block)
            .map(|model| model.name == model_name)
            .unwrap_or(false);

        if !should_remove {
            result.push_str(block);
        }

        cursor = end;
    }
    result.push_str(&content[cursor..]);

    result.trim_end().to_string()
}

fn content_has_model_block(content: &str, model_name: &str) -> bool {
    model_definition_ranges(content)
        .into_iter()
        .filter_map(|(start, end)| parse_sql_model(&content[start..end]).ok())
        .any(|model| model.name == model_name)
}

fn model_definition_ranges(content: &str) -> Vec<(usize, usize)> {
    let mut ranges = Vec::new();
    let mut current_start = None;
    let mut current_end = None;

    for (start, end) in statement_ranges(content) {
        let statement = &content[start..end];
        if starts_with_definition_keyword(statement, "MODEL") {
            if let (Some(block_start), Some(block_end)) = (current_start, current_end) {
                ranges.push((block_start, block_end));
            }
            current_start = Some(start);
        }
        if current_start.is_some() {
            current_end = Some(end);
        }
    }

    if let (Some(block_start), Some(block_end)) = (current_start, current_end) {
        ranges.push((block_start, block_end));
    }

    ranges
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum DefinitionKind {
    Metric,
    Dimension,
    Segment,
}

fn definition_kind(sql: &str) -> Option<DefinitionKind> {
    if starts_with_definition_keyword(sql, "METRIC") {
        Some(DefinitionKind::Metric)
    } else if starts_with_definition_keyword(sql, "DIMENSION") {
        Some(DefinitionKind::Dimension)
    } else if starts_with_definition_keyword(sql, "SEGMENT") {
        Some(DefinitionKind::Segment)
    } else {
        None
    }
}

fn trim_leading_sql_trivia(mut sql: &str) -> &str {
    loop {
        sql = sql.trim_start();
        if let Some(rest) = sql.strip_prefix("--") {
            match rest.find('\n') {
                Some(pos) => sql = &rest[pos + 1..],
                None => return "",
            }
        } else if let Some(rest) = sql.strip_prefix("/*") {
            match rest.find("*/") {
                Some(pos) => sql = &rest[pos + 2..],
                None => return "",
            }
        } else {
            return sql;
        }
    }
}

fn starts_with_definition_keyword(sql: &str, keyword: &str) -> bool {
    let trimmed = trim_leading_sql_trivia(sql);
    let Some(prefix) = trimmed.as_bytes().get(..keyword.len()) else {
        return false;
    };
    if !prefix.eq_ignore_ascii_case(keyword.as_bytes()) {
        return false;
    }

    // Safe: `prefix` matched ASCII `keyword`, so `keyword.len()` is a UTF-8 boundary.
    trimmed[keyword.len()..]
        .chars()
        .next()
        .map(|ch| ch.is_whitespace() || ch == '(')
        .unwrap_or(true)
}

const DEFINITION_KEYWORDS: &[&str] = &[
    "MODEL",
    "METRIC",
    "DIMENSION",
    "SEGMENT",
    "RELATIONSHIP",
    "PARAMETER",
    "PRE_AGGREGATION",
];

fn definition_keyword_at_line_start(bytes: &[u8], idx: usize) -> bool {
    let Some(byte) = bytes.get(idx) else {
        return false;
    };
    if !byte.is_ascii_alphabetic() {
        return false;
    }

    let line_start = bytes[..idx]
        .iter()
        .rposition(|byte| *byte == b'\n' || *byte == b'\r')
        .map(|pos| pos + 1)
        .unwrap_or(0);
    if !bytes[line_start..idx]
        .iter()
        .all(|byte| byte.is_ascii_whitespace())
    {
        return false;
    }

    DEFINITION_KEYWORDS
        .iter()
        .any(|keyword| keyword_matches_at(bytes, idx, keyword.as_bytes()))
}

fn keyword_matches_at(bytes: &[u8], idx: usize, keyword: &[u8]) -> bool {
    let Some(candidate) = bytes.get(idx..idx + keyword.len()) else {
        return false;
    };
    if !candidate.eq_ignore_ascii_case(keyword) {
        return false;
    }

    bytes
        .get(idx + keyword.len())
        .map(|byte| byte.is_ascii_whitespace() || *byte == b'(')
        .unwrap_or(true)
}

fn statement_ranges(block: &str) -> Vec<(usize, usize)> {
    let mut ranges = Vec::new();
    let mut start = None;
    let mut in_single_quote = false;
    let mut in_double_quote = false;
    let mut in_line_comment = false;
    let mut in_block_comment = false;
    let mut paren_depth = 0usize;
    let bytes = block.as_bytes();
    let mut idx = 0;

    while idx < bytes.len() {
        let byte = bytes[idx];

        if in_line_comment {
            if byte == b'\n' {
                in_line_comment = false;
            }
            idx += 1;
            continue;
        }
        if in_block_comment {
            if byte == b'*' && bytes.get(idx + 1) == Some(&b'/') {
                in_block_comment = false;
                idx += 2;
            } else {
                idx += 1;
            }
            continue;
        }
        if in_single_quote {
            if byte == b'\'' && bytes.get(idx + 1) == Some(&b'\'') {
                idx += 2;
                continue;
            }
            if byte == b'\'' {
                in_single_quote = false;
            }
            idx += 1;
            continue;
        }
        if in_double_quote {
            if byte == b'"' && bytes.get(idx + 1) == Some(&b'"') {
                idx += 2;
                continue;
            }
            if byte == b'"' {
                in_double_quote = false;
            }
            idx += 1;
            continue;
        }

        if start.is_none() {
            if byte.is_ascii_whitespace() {
                idx += 1;
                continue;
            }
            if byte == b'-' && bytes.get(idx + 1) == Some(&b'-') {
                in_line_comment = true;
                idx += 2;
                continue;
            }
            if byte == b'/' && bytes.get(idx + 1) == Some(&b'*') {
                in_block_comment = true;
                idx += 2;
                continue;
            }
            start = Some(idx);
        }

        if let Some(statement_start) = start {
            if paren_depth == 0
                && idx != statement_start
                && definition_keyword_at_line_start(bytes, idx)
            {
                ranges.push((statement_start, idx));
                start = Some(idx);
            }
        }

        if byte == b'-' && bytes.get(idx + 1) == Some(&b'-') {
            in_line_comment = true;
            idx += 2;
            continue;
        }
        if byte == b'/' && bytes.get(idx + 1) == Some(&b'*') {
            in_block_comment = true;
            idx += 2;
            continue;
        }

        match byte {
            b'\'' => in_single_quote = true,
            b'"' => in_double_quote = true,
            b'(' => paren_depth = paren_depth.saturating_add(1),
            b')' => paren_depth = paren_depth.saturating_sub(1),
            b';' => {
                if let Some(statement_start) = start.take() {
                    ranges.push((statement_start, idx + 1));
                }
                paren_depth = 0;
            }
            _ => {}
        }
        idx += 1;
    }

    if let Some(statement_start) = start {
        if !block[statement_start..].trim().is_empty() {
            ranges.push((statement_start, block.len()));
        }
    }

    ranges
}

fn persist_model_item_definition_to_content(
    content: &str,
    model_name: &str,
    kind: DefinitionKind,
    item_names: &[String],
    definition: &str,
    is_replace: bool,
) -> String {
    if content.trim().is_empty() {
        return append_definition_to_content(content, definition);
    }

    let item_names: HashSet<&str> = item_names.iter().map(String::as_str).collect();
    let (_, adjusted_definition) = extract_model_prefix(definition.trim());
    let mut result = String::new();
    let mut cursor = 0;
    let mut inserted = false;

    for (start, end) in model_definition_ranges(content) {
        result.push_str(&content[cursor..start]);

        let block = &content[start..end];
        let block_model_name = parse_sql_model(block).ok().map(|model| model.name);
        let cleaned = if is_replace {
            remove_item_definitions_from_block(
                block,
                block_model_name.as_deref(),
                model_name,
                kind,
                &item_names,
            )
        } else {
            block.to_string()
        };

        if block_model_name.as_deref() == Some(model_name) {
            result.push_str(&insert_definition_at_block_end(
                &cleaned,
                &adjusted_definition,
            ));
            inserted = true;
        } else {
            result.push_str(&cleaned);
        }

        cursor = end;
    }
    result.push_str(&content[cursor..]);

    if !inserted {
        result = append_definition_to_content(&result, definition);
    }

    result
}

fn remove_item_definitions_from_block(
    block: &str,
    block_model_name: Option<&str>,
    target_model_name: &str,
    kind: DefinitionKind,
    item_names: &HashSet<&str>,
) -> String {
    if item_names.is_empty() {
        return block.to_string();
    }

    let mut result = String::new();
    let mut cursor = 0;

    for (start, end) in statement_ranges(block) {
        result.push_str(&block[cursor..start]);
        let statement = &block[start..end];
        if !should_remove_item_statement(
            statement,
            block_model_name,
            target_model_name,
            kind,
            item_names,
        ) {
            result.push_str(statement);
        }
        cursor = end;
    }
    result.push_str(&block[cursor..]);

    result
}

fn should_remove_item_statement(
    statement: &str,
    block_model_name: Option<&str>,
    target_model_name: &str,
    kind: DefinitionKind,
    item_names: &HashSet<&str>,
) -> bool {
    if definition_kind(statement) != Some(kind) {
        return false;
    }

    let (explicit_model, adjusted_statement) = extract_model_prefix(statement.trim());
    // The legacy session graph uses exact keys for models and fields. Match
    // insertion and replacement here so a sibling block survives autoload.
    let belongs_to_target =
        explicit_model.as_deref().or(block_model_name) == Some(target_model_name);
    if !belongs_to_target {
        return false;
    }

    let dummy_sql = format!("MODEL (name __definition, table dummy);\n{adjusted_statement}");
    let Ok(parsed) = parse_sql_model(&dummy_sql) else {
        return false;
    };

    match kind {
        DefinitionKind::Metric => parsed
            .metrics
            .iter()
            .any(|m| item_names.contains(m.name.as_str())),
        DefinitionKind::Dimension => parsed
            .dimensions
            .iter()
            .any(|d| item_names.contains(d.name.as_str())),
        DefinitionKind::Segment => parsed
            .segments
            .iter()
            .any(|s| item_names.contains(s.name.as_str())),
    }
}

fn insert_definition_at_block_end(block: &str, definition: &str) -> String {
    let trimmed_len = block.trim_end().len();
    let (body, trailing) = block.split_at(trimmed_len);
    let terminated_definition = terminate_definition(definition);
    if terminated_definition.is_empty() {
        return block.to_string();
    }

    if body.is_empty() {
        return format!("{terminated_definition}{trailing}");
    }

    format!("{body}\n\n{terminated_definition}{trailing}")
}

fn append_definition_to_content(content: &str, definition: &str) -> String {
    let terminated_definition = terminate_definition(definition);
    if terminated_definition.is_empty() {
        return content.trim_end().to_string();
    }

    let mut result = content.trim_end().to_string();
    if !result.is_empty() {
        result.push_str("\n\n");
    }
    result.push_str(&terminated_definition);
    result.push('\n');
    result
}

fn terminate_definition(definition: &str) -> String {
    let trimmed_definition = definition.trim();
    if trimmed_definition.is_empty() || trimmed_definition.ends_with(';') {
        trimmed_definition.to_string()
    } else {
        format!("{trimmed_definition};")
    }
}

#[cfg(windows)]
fn is_windows_sharing_error(error: &io::Error) -> bool {
    matches!(error.raw_os_error(), Some(5 | 32 | 33))
}

fn read_to_string_retry(path: &Path) -> io::Result<String> {
    #[cfg(windows)]
    {
        for attempt in 0..20 {
            match fs::read_to_string(path) {
                Ok(content) => return Ok(content),
                Err(error) if is_windows_sharing_error(&error) && attempt < 19 => {
                    std::thread::sleep(Duration::from_millis(10));
                }
                Err(error) => return Err(error),
            }
        }
    }
    fs::read_to_string(path)
}

fn read_definitions_file(path: &Path) -> io::Result<String> {
    match read_to_string_retry(path) {
        Ok(content) => Ok(content),
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            // An existing sidecar can seed the new file on the next write.
            let legacy = path.with_extension("").with_extension("sidemantic.sql");
            match read_to_string_retry(&legacy) {
                Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(String::new()),
                result => result,
            }
        }
        Err(error) => Err(error),
    }
}

fn validate_definitions_content(content: &str) -> Result<(), String> {
    if content.trim().is_empty() {
        return Ok(());
    }
    load_from_sql_string_with_metadata(content)
        .map(|_| ())
        .map_err(|error| error.to_string())
}

fn definitions_lock_path(path: &Path) -> PathBuf {
    let parent = path.parent().unwrap_or_else(|| Path::new("."));
    let name = path
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or("definitions.sql");
    parent.join(format!(".{name}.lck"))
}

struct DefinitionsFileLock {
    _file: fs::File,
    legacy_path: PathBuf,
}

impl Drop for DefinitionsFileLock {
    fn drop(&mut self) {
        // The advisory lock is still held here. A crash can leave the directory
        // behind, in which case the next advisory lock owner can reuse it.
        let _ = fs::remove_dir(&self.legacy_path);
    }
}

#[cfg(unix)]
fn open_lock_file_nofollow(lock_path: &Path) -> io::Result<fs::File> {
    use std::os::unix::fs::OpenOptionsExt;

    #[cfg(all(target_os = "linux", any(target_arch = "aarch64", target_arch = "arm")))]
    const O_NOFOLLOW: i32 = 0x10000;
    #[cfg(all(
        target_os = "linux",
        not(any(target_arch = "aarch64", target_arch = "arm"))
    ))]
    const O_NOFOLLOW: i32 = 0x20000;
    #[cfg(any(
        target_os = "macos",
        target_os = "freebsd",
        target_os = "openbsd",
        target_os = "netbsd",
        target_os = "dragonfly",
        target_os = "ios"
    ))]
    const O_NOFOLLOW: i32 = 0x0100;
    #[cfg(not(any(
        target_os = "linux",
        target_os = "macos",
        target_os = "freebsd",
        target_os = "openbsd",
        target_os = "netbsd",
        target_os = "dragonfly",
        target_os = "ios"
    )))]
    const O_NOFOLLOW: i32 = 0;

    #[cfg(target_os = "linux")]
    const O_NONBLOCK: i32 = 0x800;
    #[cfg(any(
        target_os = "macos",
        target_os = "freebsd",
        target_os = "openbsd",
        target_os = "netbsd",
        target_os = "dragonfly",
        target_os = "ios"
    ))]
    const O_NONBLOCK: i32 = 0x0004;
    #[cfg(not(any(
        target_os = "linux",
        target_os = "macos",
        target_os = "freebsd",
        target_os = "openbsd",
        target_os = "netbsd",
        target_os = "dragonfly",
        target_os = "ios"
    )))]
    const O_NONBLOCK: i32 = 0;

    if let Ok(meta) = fs::symlink_metadata(lock_path) {
        if meta.file_type().is_symlink() || !meta.file_type().is_file() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                format!(
                    "refusing to open non-regular lock file {}",
                    lock_path.display()
                ),
            ));
        }
    }

    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .custom_flags(O_NOFOLLOW | O_NONBLOCK)
        .open(lock_path)?;

    let meta = file.metadata()?;
    if !meta.file_type().is_file() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("refusing to lock non-regular file {}", lock_path.display()),
        ));
    }
    Ok(file)
}

#[cfg(unix)]
fn verify_lock_file_inode(file: &fs::File, lock_path: &Path) -> io::Result<bool> {
    use std::os::unix::fs::MetadataExt;
    let fd_meta = file.metadata()?;
    let path_meta = match fs::symlink_metadata(lock_path) {
        Ok(meta) => meta,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(error) => return Err(error),
    };
    Ok(path_meta.file_type().is_file()
        && fd_meta.dev() == path_meta.dev()
        && fd_meta.ino() == path_meta.ino())
}

#[cfg(not(unix))]
fn open_lock_file_nofollow(lock_path: &Path) -> io::Result<fs::File> {
    if let Ok(meta) = fs::symlink_metadata(lock_path) {
        if meta.file_type().is_symlink() || !meta.file_type().is_file() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                format!(
                    "refusing to open non-regular lock file {}",
                    lock_path.display()
                ),
            ));
        }
    }
    OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(lock_path)
}

#[cfg(not(unix))]
fn verify_lock_file_inode(_file: &fs::File, lock_path: &Path) -> io::Result<bool> {
    match fs::symlink_metadata(lock_path) {
        Ok(meta) => Ok(meta.file_type().is_file()),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error),
    }
}

// A paused writer still owns its handle, and a process exit releases it.
// Never unlink the lock inode: an already-open waiter must contend with new
// arrivals on the very same file, even across sidecar renames.
fn lock_definitions_file(path: &Path) -> io::Result<DefinitionsFileLock> {
    lock_definitions_file_until(path, Instant::now() + DEFINITIONS_LOCK_TIMEOUT)
}

fn lock_definitions_file_until(path: &Path, deadline: Instant) -> io::Result<DefinitionsFileLock> {
    let lock_path = definitions_lock_path(path);
    let file = loop {
        let file = open_lock_file_nofollow(&lock_path)?;
        loop {
            match file.try_lock() {
                Ok(()) => break,
                Err(fs::TryLockError::Error(error)) => return Err(error),
                Err(fs::TryLockError::WouldBlock) => {
                    if Instant::now() >= deadline {
                        return Err(io::Error::new(
                            io::ErrorKind::TimedOut,
                            format!("timed out waiting for {}", lock_path.display()),
                        ));
                    }
                    std::thread::sleep(Duration::from_millis(50));
                }
            }
        }
        // Verify the locked file descriptor still matches the path's inode so
        // an unlinked or replaced .lck file cannot break mutual exclusion.
        if verify_lock_file_inode(&file, &lock_path)? {
            break file;
        }
        if Instant::now() >= deadline {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                format!("timed out verifying lock inode for {}", lock_path.display()),
            ));
        }
        std::thread::sleep(Duration::from_millis(10));
    };

    // Older versions use create_new on .lock and can unlink files older
    // than five minutes. A directory occupies that name without being
    // subject to stale-file reclamation. Never reclaim a legacy *file*:
    // the writer may merely be paused.
    let legacy_path = lock_path.with_extension("lock");
    loop {
        match fs::create_dir(&legacy_path) {
            Ok(()) => break,
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {
                match fs::symlink_metadata(&legacy_path) {
                    Ok(metadata) if metadata.file_type().is_symlink() => {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidInput,
                            format!("refusing symlink at legacy lock {}", legacy_path.display()),
                        ));
                    }
                    Ok(metadata) if metadata.is_dir() => break,
                    Err(error) if error.kind() == io::ErrorKind::NotFound => {}
                    Err(error) => return Err(error),
                    _ => {}
                }
                if Instant::now() >= deadline {
                    return Err(io::Error::new(
                        io::ErrorKind::TimedOut,
                        format!(
                            "timed out waiting for legacy writer at {}",
                            legacy_path.display()
                        ),
                    ));
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            Err(e) => return Err(e),
        }
    }
    Ok(DefinitionsFileLock {
        _file: file,
        legacy_path,
    })
}

#[cfg(not(windows))]
fn replace_file_atomic(temp_path: &Path, path: &Path) -> io::Result<()> {
    fs::rename(temp_path, path)
}

#[cfg(windows)]
fn replace_file_atomic(temp_path: &Path, path: &Path) -> io::Result<()> {
    use std::os::windows::ffi::OsStrExt;
    use windows_sys::Win32::Storage::FileSystem::{
        MoveFileExW, MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH,
    };

    fn wide_path(path: &Path) -> Vec<u16> {
        path.as_os_str().encode_wide().chain(Some(0)).collect()
    }

    let temp_wide = wide_path(temp_path);
    let path_wide = wide_path(path);
    for attempt in 0..20 {
        let result = unsafe {
            MoveFileExW(
                temp_wide.as_ptr(),
                path_wide.as_ptr(),
                MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
            )
        };
        if result != 0 {
            return Ok(());
        }
        let error = io::Error::last_os_error();
        if is_windows_sharing_error(&error) && attempt < 19 {
            std::thread::sleep(Duration::from_millis(10));
            continue;
        }
        return Err(error);
    }
    Err(io::Error::last_os_error())
}

fn write_definitions_file_atomic(path: &Path, content: &str) -> std::io::Result<()> {
    let parent = path.parent().unwrap_or_else(|| Path::new("."));
    let file_name = path
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or("definitions.sql");

    let (temp_path, mut file) = {
        let mut created = None;
        for _ in 0..64 {
            let unique = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|duration| duration.as_nanos())
                .unwrap_or_default();
            let seq = TEMP_FILE_COUNTER.fetch_add(1, Ordering::Relaxed);
            let candidate = parent.join(format!(
                ".{file_name}.{}.{}.{}.tmp",
                std::process::id(),
                unique,
                seq
            ));
            match OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&candidate)
            {
                Ok(file) => {
                    created = Some((candidate, file));
                    break;
                }
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => continue,
                Err(error) => return Err(error),
            }
        }
        created.ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::AlreadyExists,
                "failed to allocate unique temporary definitions file",
            )
        })?
    };

    let written = file
        .write_all(content.as_bytes())
        .and_then(|_| file.sync_all());
    drop(file);
    if let Err(error) = written.and_then(|_| replace_file_atomic(&temp_path, path)) {
        let _ = fs::remove_file(&temp_path);
        return Err(error);
    }

    Ok(())
}

/// Load definitions from file if it exists (for auto-load on extension start)
///
/// Returns null on success (including when file doesn't exist), error message on failure.
/// Caller must free the returned string with `sqlctx_free`.
#[no_mangle]
pub extern "C" fn sqlctx_autoload(db_path: *const c_char) -> *mut c_char {
    sqlctx_autoload_for_context(ptr::null(), db_path)
}

/// Load persisted definitions into a context-keyed graph if they exist.
#[no_mangle]
pub extern "C" fn sqlctx_autoload_for_context(
    context: *const c_char,
    db_path: *const c_char,
) -> *mut c_char {
    ffi_guard_error_ptr(|| {
        let key = match context_key(context) {
            Ok(key) => key,
            Err(error) => return error,
        };
        let definitions_path = match get_definitions_path(db_path) {
            Ok(path) => path,
            Err(error) => return semantic_error(error),
        };
        autoload_context(key, || match definitions_path {
            Some(path) => read_definitions_file(&path),
            None => Ok(String::new()),
        })
    })
}

fn autoload_context(key: String, read: impl FnOnce() -> io::Result<String>) -> *mut c_char {
    // Pin the old allocation across I/O. Writers use Arc::make_mut or replace
    // the Arc, including when clearing an already-empty graph. This avoids
    // holding the global mutex during parsing or comparing graph contents.
    let observed = lock_ffi_states().entry(key.clone()).or_default().clone();
    let content = match read() {
        Ok(content) => content,
        Err(e) => return to_c_string_sanitized(&format!("Error reading definitions file: {e}")),
    };
    let loaded = if content.trim().is_empty() {
        Ok(FfiState::default())
    } else {
        load_from_sql_string_with_metadata(&content).map(|metadata| FfiState {
            active_model: active_model_for_loaded_models(&metadata.model_order),
            graph: metadata.graph,
        })
    };

    let mut states = lock_ffi_states();
    if !states
        .get(&key)
        .is_some_and(|current| Arc::ptr_eq(current, &observed))
    {
        return semantic_error("context changed during autoload; retry with a fresh read");
    }
    match loaded {
        Ok(state) => {
            states.insert(key, Arc::new(state));
            ptr::null_mut()
        }
        Err(e) => {
            states.insert(key, Arc::default());
            to_c_string_sanitized(&format!("Error loading definitions file: {e}"))
        }
    }
}

/// Split content into individual model definitions
#[cfg(test)]
fn split_definitions(content: &str) -> Vec<&str> {
    model_definition_ranges(content)
        .into_iter()
        .map(|(start, end)| &content[start..end])
        .collect()
}

/// Add a metric/dimension/segment to the most recently created model
///
/// definition_sql: The definition in nom format (e.g., "METRIC (name revenue, agg sum, sql amount)")
/// db_path: Path to database file for persistence (null for in-memory)
/// is_replace: If true, replace existing metric/dimension/segment with the same name
///
/// Supports syntaxes:
/// - `METRIC (name foo, ...)` - adds to active model
/// - `METRIC model.foo (...)` - adds to specified model
/// - `METRIC foo AS SUM(x)` - adds to active model
/// - `METRIC model.foo AS SUM(x)` - adds to specified model
///
/// Returns null on success, error message on failure.
#[no_mangle]
pub extern "C" fn sqlctx_add_definition(
    definition_sql: *const c_char,
    db_path: *const c_char,
    is_replace: bool,
) -> *mut c_char {
    sqlctx_add_definition_for_context(ptr::null(), definition_sql, db_path, is_replace)
}

/// Add a metric/dimension/segment in a context-keyed graph.
#[no_mangle]
pub extern "C" fn sqlctx_add_definition_for_context(
    context: *const c_char,
    definition_sql: *const c_char,
    db_path: *const c_char,
    is_replace: bool,
) -> *mut c_char {
    ffi_guard_error_ptr(|| {
        let key = match context_key(context) {
            Ok(key) => key,
            Err(error) => return error,
        };
        let sql_str = match c_string_arg(definition_sql, "definition_sql") {
            Ok(value) => value,
            Err(error) => return error,
        };

        let definitions_path = match get_definitions_path(db_path) {
            Ok(path) => path,
            Err(error) => return semantic_error(error),
        };
        let _lock = match definitions_path
            .as_deref()
            .map(lock_definitions_file)
            .transpose()
        {
            Ok(lock) => lock,
            Err(e) => return semantic_error(format!("locking definitions file: {e}")),
        };
        let mut states = lock_ffi_states();
        let state = states.entry(key).or_default();
        let mut candidate_state = state.as_ref().clone();
        let change = match add_item_definition(&mut candidate_state, &sql_str, is_replace) {
            Ok(change) => change,
            Err(error) => return semantic_error(error),
        };

        // Persist the definition with the owning model so autoload sees the same graph.
        if let Some(definitions_path) = definitions_path {
            let content = match read_definitions_file(&definitions_path) {
                Ok(content) => content,
                Err(e) => return semantic_error(format!("reading definitions file: {e}")),
            };
            if !content_has_model_block(&content, &change.model_name) {
                return semantic_error(format!(
                    "model '{}' is not present in the persisted definitions file",
                    change.model_name
                ));
            }
            let candidate_content = if let Some(kind) = change.kind {
                persist_model_item_definition_to_content(
                    &content,
                    &change.model_name,
                    kind,
                    &change.item_names,
                    &sql_str,
                    is_replace,
                )
            } else {
                append_definition_to_content(&content, &sql_str)
            };

            if let Err(e) = validate_definitions_content(&candidate_content) {
                return semantic_error(format!("validating definitions file: {e}"));
            }
            if let Err(e) = write_definitions_file_atomic(&definitions_path, &candidate_content) {
                return semantic_error(format!("writing to definitions file: {e}"));
            }
        }

        *state = Arc::new(candidate_state);
        ptr::null_mut()
    })
}

struct ItemDefinitionChange {
    model_name: String,
    kind: Option<DefinitionKind>,
    item_names: Vec<String>,
}

// Shared by the legacy sidecar API and the stateless DuckDB catalog API. Neither
// caller publishes its candidate state until all validation/persistence succeeds.
fn add_item_definition(
    state: &mut FfiState,
    sql: &str,
    is_replace: bool,
) -> Result<ItemDefinitionChange, String> {
    let sql_trimmed = trim_leading_sql_trivia(sql);

    // Check for model.name syntax: "METRIC model.name (...)" or "DIMENSION model.name (...)"
    // Extract model name if present, otherwise use ACTIVE_MODEL
    let (target_model_name, adjusted_sql) = extract_model_prefix(sql_trimmed);

    let model_name = if let Some(explicit_model) = target_model_name {
        // Verify the model exists
        if state.graph.get_model(&explicit_model).is_none() {
            return Err(format!("model '{explicit_model}' not found"));
        }
        explicit_model
    } else {
        // Use ACTIVE_MODEL. Multi-model loads intentionally require an explicit target.
        if let Some(ref name) = state.active_model {
            name.clone()
        } else {
            return Err("no active model. Create a model first with CREATE MODEL, select one with MODEL <model>, or use METRIC/DIMENSION/SEGMENT model.name syntax.".into());
        }
    };

    // Get the model to modify
    let model = match state.graph.get_model(&model_name) {
        Some(m) => m.clone(),
        None => return Err(format!("could not find model '{model_name}'")),
    };

    // Parse the definition using a dummy model wrapper
    // The wrapper is only a parser container. Do not interpolate a model name
    // loaded from YAML (it may contain punctuation or spaces) into SQL syntax.
    let dummy_sql = format!("MODEL (name __definition, table dummy);\n{adjusted_sql}");
    let parsed = match parse_sql_model(&dummy_sql) {
        Ok(m) => m,
        Err(e) => return Err(format!("parsing definition: {e}")),
    };

    // Extract what was added and update the model
    let mut updated_model = model;

    let persisted_kind = definition_kind(sql_trimmed);
    let mut persisted_item_names = Vec::new();

    match persisted_kind {
        Some(DefinitionKind::Metric) => {
            for metric in parsed.metrics {
                if is_replace {
                    updated_model.metrics.retain(|m| m.name != metric.name);
                }
                persisted_item_names.push(metric.name.clone());
                updated_model.metrics.push(metric);
            }
        }
        Some(DefinitionKind::Dimension) => {
            for dim in parsed.dimensions {
                if is_replace {
                    updated_model.dimensions.retain(|d| d.name != dim.name);
                }
                persisted_item_names.push(dim.name.clone());
                updated_model.dimensions.push(dim);
            }
        }
        Some(DefinitionKind::Segment) => {
            for seg in parsed.segments {
                if is_replace {
                    updated_model.segments.retain(|s| s.name != seg.name);
                }
                persisted_item_names.push(seg.name.clone());
                updated_model.segments.push(seg);
            }
        }
        None => {}
    }

    state
        .graph
        .replace_model(updated_model)
        .map_err(|e| format!("updating model: {e}"))?;
    Ok(ItemDefinitionChange {
        model_name,
        kind: persisted_kind,
        item_names: persisted_item_names,
    })
}

/// Extract model prefix from "METRIC model.name (...)" or "METRIC model.name AS expr" syntax
/// Returns (Some(model), adjusted_sql) if prefix found, (None, original_sql) otherwise
fn extract_model_prefix(sql: &str) -> (Option<String>, String) {
    let trimmed = trim_leading_sql_trivia(sql);

    // Find the keyword (METRIC, DIMENSION, SEGMENT) using ASCII byte slices so
    // non-ASCII characters whose uppercase changes UTF-8 byte length cannot panic.
    let keyword = if starts_with_definition_keyword(trimmed, "METRIC") {
        "METRIC"
    } else if starts_with_definition_keyword(trimmed, "DIMENSION") {
        "DIMENSION"
    } else if starts_with_definition_keyword(trimmed, "SEGMENT") {
        "SEGMENT"
    } else {
        return (None, sql.to_string());
    };

    // Safe: `keyword` is ASCII and matched the leading bytes of `trimmed`.
    let rest = trimmed[keyword.len()..].trim_start();

    // Check for model.name pattern - could be followed by ( or AS
    // Look for a dot in the first identifier
    let first_space_or_paren = rest
        .find(|c: char| c.is_whitespace() || c == '(')
        .unwrap_or(rest.len());
    let first_token = &rest[..first_space_or_paren];

    if let Some(dot_pos) = first_token.find('.') {
        let model_name = first_token[..dot_pos].trim();
        let field_name = first_token[dot_pos + 1..].trim();
        let after_token = rest[first_space_or_paren..].trim_start();

        // Check what follows: ( for paren syntax, or AS + whitespace for simple syntax
        if let Some(stripped) = after_token.strip_prefix('(') {
            let inner = stripped.trim_start();
            let adjusted = format!("{keyword} (name {field_name}, {inner}");
            return (Some(model_name.to_string()), adjusted);
        } else if after_token
            .as_bytes()
            .get(..2)
            .is_some_and(|prefix| prefix.eq_ignore_ascii_case(b"AS"))
            && after_token[2..]
                .chars()
                .next()
                .is_some_and(char::is_whitespace)
        {
            // Safe: first two bytes are ASCII "AS".
            let after_as = after_token[2..].trim_start();
            let adjusted = format!("{keyword} {field_name} AS {after_as}");
            return (Some(model_name.to_string()), adjusted);
        }
    }

    (None, sql.to_string())
}

/// Set the active model for subsequent METRIC/DIMENSION/SEGMENT additions
///
/// Returns null on success, error message on failure.
#[no_mangle]
pub extern "C" fn sqlctx_use(model_name: *const c_char) -> *mut c_char {
    sqlctx_use_for_context(ptr::null(), model_name)
}

/// Set the active model for one context.
#[no_mangle]
pub extern "C" fn sqlctx_use_for_context(
    context: *const c_char,
    model_name: *const c_char,
) -> *mut c_char {
    ffi_guard_error_ptr(|| {
        let key = match context_key(context) {
            Ok(key) => key,
            Err(error) => return error,
        };
        let name_str = match c_string_arg(model_name, "model_name") {
            Ok(value) => value,
            Err(error) => return error,
        };

        let name = name_str.trim();
        if name.is_empty() {
            return semantic_error("model name cannot be empty");
        }

        // Verify the model exists
        let mut states = lock_ffi_states();
        let state = states.entry(key).or_default();
        if state.graph.get_model(name).is_none() {
            let available: Vec<&str> = state.graph.models().map(|m| m.name.as_str()).collect();
            return semantic_error(format!(
                "model '{}' not found. Available models: {}",
                name,
                if available.is_empty() {
                    "(none)".to_string()
                } else {
                    available.join(", ")
                }
            ));
        }

        // Set active model
        Arc::make_mut(state).active_model = Some(name.to_string());

        ptr::null_mut() // Success
    })
}

/// Check if a table name is a registered semantic model
#[no_mangle]
pub extern "C" fn sqlctx_is_model(table_name: *const c_char) -> bool {
    sqlctx_is_model_for_context(ptr::null(), table_name)
}

/// Check if a table name is a registered semantic model in one context.
#[no_mangle]
pub extern "C" fn sqlctx_is_model_for_context(
    context: *const c_char,
    table_name: *const c_char,
) -> bool {
    ffi_guard_bool(|| {
        let Ok(key) = context_key_str(context) else {
            return false;
        };
        let Ok(name) = c_string_arg_str(table_name, "table_name") else {
            return false;
        };

        let states = lock_ffi_states();
        states
            .get(&key)
            .map(|state| state.graph.get_model(&name).is_some())
            .unwrap_or(false)
    })
}

/// Get list of registered model names (comma-separated)
///
/// Caller must free the returned string with `sqlctx_free`.
#[no_mangle]
pub extern "C" fn sqlctx_list_models() -> *mut c_char {
    sqlctx_list_models_for_context(ptr::null())
}

/// Get list of registered model names for one context.
#[no_mangle]
pub extern "C" fn sqlctx_list_models_for_context(context: *const c_char) -> *mut c_char {
    ffi_guard_error_ptr(|| {
        let key = match context_key(context) {
            Ok(key) => key,
            Err(error) => return error,
        };
        let states = lock_ffi_states();
        let names: Vec<&str> = states
            .get(&key)
            .map(|state| state.graph.models().map(|m| m.name.as_str()).collect())
            .unwrap_or_default();
        to_c_string_sanitized(&names.join(","))
    })
}

/// Rewrite a SQL query using semantic definitions
///
/// Returns a SqlctxRewriteResult struct. Caller must free with `sqlctx_free_result`.
#[no_mangle]
pub extern "C" fn sqlctx_rewrite(sql: *const c_char) -> SqlctxRewriteResult {
    sqlctx_rewrite_for_context(ptr::null(), sql)
}

fn passthrough_result(sql: &str) -> SqlctxRewriteResult {
    match CString::new(sql) {
        Ok(cs) => SqlctxRewriteResult {
            sql: cs.into_raw(),
            error: ptr::null_mut(),
            was_rewritten: false,
        },
        Err(_) => SqlctxRewriteResult {
            sql: ptr::null_mut(),
            error: semantic_error("SQL contains a NUL byte"),
            was_rewritten: false,
        },
    }
}

/// Rewrite a SQL query using semantic definitions from one context.
#[no_mangle]
pub extern "C" fn sqlctx_rewrite_for_context(
    context: *const c_char,
    sql: *const c_char,
) -> SqlctxRewriteResult {
    ffi_guard_rewrite(|| {
        let key = match context_key(context) {
            Ok(key) => key,
            Err(error) => {
                return SqlctxRewriteResult {
                    sql: ptr::null_mut(),
                    error,
                    was_rewritten: false,
                }
            }
        };

        let sql_str = match c_string_arg(sql, "sql") {
            Ok(value) => value,
            Err(error) => {
                return SqlctxRewriteResult {
                    sql: ptr::null_mut(),
                    error,
                    was_rewritten: false,
                }
            }
        };

        // A rewrite owns its graph snapshot: concurrent loads/clears cannot invalidate
        // it, and parsing does not hold the process-wide context registry lock.
        let Some(graph) = graph_snapshot(&key) else {
            return passthrough_result(&sql_str);
        };

        // Check if query references any semantic models
        if !query_references_models(&sql_str, &graph) {
            // Passthrough - not a semantic query
            return passthrough_result(&sql_str);
        }

        // Rewrite the query
        let rewriter = QueryRewriter::new(&graph);
        semantic_result(rewriter.rewrite(&sql_str).map_err(semantic_error))
    })
}

fn graph_snapshot(key: &str) -> Option<SemanticGraph> {
    lock_ffi_states().get(key).map(|state| state.graph.clone())
}

fn semantic_result(result: std::result::Result<String, *mut c_char>) -> SqlctxRewriteResult {
    let result = result.and_then(|sql| {
        CString::new(sql).map_err(|_| semantic_error("generated SQL contains a NUL byte"))
    });
    match result {
        Ok(sql) => SqlctxRewriteResult {
            sql: sql.into_raw(),
            error: ptr::null_mut(),
            was_rewritten: true,
        },
        Err(error) => SqlctxRewriteResult {
            sql: ptr::null_mut(),
            error,
            was_rewritten: false,
        },
    }
}

fn semantic_error(error: impl std::fmt::Display) -> *mut c_char {
    // Error text can include user input; retain an error even for embedded NULs.
    to_c_string_sanitized(&format!("Error: {error}"))
}

/// Compile a versioned SemanticInput without changing the legacy session graph.
/// Caller must free the result with `sqlctx_free_result`.
#[no_mangle]
pub extern "C" fn sqlctx_compile_semantic_input(
    input_json: *const c_char,
    query_json: *const c_char,
) -> SqlctxRewriteResult {
    ffi_guard_rewrite(|| {
        semantic_result((|| {
            let input = c_string_arg(input_json, "input_json")?;
            let query = c_string_arg(query_json, "query_json")?;
            crate::semantic_input::compile_with_default_dialect(&input, &query, Some("duckdb"))
                .map_err(semantic_error)
        })())
    })
}

/// Rewrite using a versioned SemanticInput and caller policy context.
/// Caller must free the result with `sqlctx_free_result`.
#[no_mangle]
pub extern "C" fn sqlctx_rewrite_semantic_input(
    input_json: *const c_char,
    sql: *const c_char,
    context_json: *const c_char,
) -> SqlctxRewriteResult {
    ffi_guard_rewrite(|| {
        semantic_result((|| {
            let input = c_string_arg(input_json, "input_json")?;
            let sql = c_string_arg(sql, "sql")?;
            let context = c_string_arg(context_json, "context_json")?;
            crate::semantic_input::rewrite_with_default_dialect(
                &input,
                &sql,
                &context,
                Some("duckdb"),
            )
            .map_err(semantic_error)
        })())
    })
}

/// Free a string returned by sqlctx functions
#[no_mangle]
pub extern "C" fn sqlctx_free(ptr: *mut c_char) {
    ffi_guard_void(|| {
        if !ptr.is_null() {
            unsafe {
                drop(CString::from_raw(ptr));
            }
        }
    });
}

/// Free a SqlctxRewriteResult
#[no_mangle]
pub extern "C" fn sqlctx_free_result(result: SqlctxRewriteResult) {
    ffi_guard_void(|| {
        sqlctx_free(result.sql);
        sqlctx_free(result.error);
    });
}

// Helper: convert Rust string to C string, replacing interior NULs so error/list
// strings can never silently collapse to NULL.
fn to_c_string_sanitized(s: &str) -> *mut c_char {
    let sanitized = if s.contains('\0') {
        s.replace('\0', "\\0")
    } else {
        s.to_owned()
    };
    CString::new(sanitized)
        .unwrap_or_else(|_| CString::new("Error").expect("static string has no NUL"))
        .into_raw()
}

// Helper: check if SQL references any registered models using AST/lexer analysis
// (ignores string literals and comments, handles arbitrary whitespace, quotes,
// comma joins, `semantic.<model>`, and virtual `metrics` table).
fn query_references_models(sql: &str, graph: &SemanticGraph) -> bool {
    let model_names: HashSet<String> = graph
        .models()
        .map(|model| model.name.to_ascii_lowercase())
        .collect();
    let has_graph_metrics = graph.graph_metrics().next().is_some();
    if model_names.is_empty() && !has_graph_metrics {
        return false;
    }

    let matches_relation = |name: &str| {
        let lower = name.to_ascii_lowercase();
        model_names.contains(&lower) || lower == "metrics"
    };

    if let Ok(ast) = crate::semantic_input::dialects::parse(sql, polyglot_sql::DialectType::DuckDB)
    {
        if let Ok(value) = serde_json::to_value(&ast) {
            fn visit_ast(
                node: &serde_json::Value,
                model_names: &HashSet<String>,
                matches_relation: &impl Fn(&str) -> bool,
            ) -> bool {
                match node {
                    serde_json::Value::Array(items) => items
                        .iter()
                        .any(|item| visit_ast(item, model_names, matches_relation)),
                    serde_json::Value::Object(map) => {
                        if let Some(table) = map.get("table").and_then(|v| v.as_object()) {
                            let name = table
                                .get("name")
                                .and_then(|v| v.get("name"))
                                .and_then(|v| v.as_str())
                                .unwrap_or("");
                            let catalog_is_null = table.get("catalog").is_none_or(|v| v.is_null());
                            let schema_matches = match table.get("schema") {
                                None | Some(serde_json::Value::Null) => true,
                                Some(schema) => schema
                                    .get("name")
                                    .and_then(|v| v.as_str())
                                    .is_some_and(|s| s.eq_ignore_ascii_case("semantic")),
                            };
                            if catalog_is_null && schema_matches && matches_relation(name) {
                                return true;
                            }
                        }
                        if let Some(column) = map.get("column").and_then(|v| v.as_object()) {
                            if let Some(table_name) = column
                                .get("table")
                                .and_then(|v| v.get("name"))
                                .and_then(|v| v.as_str())
                            {
                                if model_names.contains(&table_name.to_ascii_lowercase()) {
                                    return true;
                                }
                            }
                        }
                        map.values()
                            .any(|child| visit_ast(child, model_names, matches_relation))
                    }
                    _ => false,
                }
            }
            return visit_ast(&value, &model_names, &matches_relation);
        }
    }

    // Fallback for DuckDB/Yardstick/Ossie extensions that polyglot cannot parse:
    // tokenize with DuckDB dialect so strings and comments are excluded.
    use polyglot_sql::tokens::TokenType;
    let Ok(tokens) = polyglot_sql::Dialect::get(polyglot_sql::DialectType::DuckDB).tokenize(sql)
    else {
        return false;
    };
    let is_name_token = |token_type: TokenType| {
        !matches!(
            token_type,
            TokenType::String
                | TokenType::Number
                | TokenType::Dot
                | TokenType::Comma
                | TokenType::LParen
                | TokenType::RParen
                | TokenType::Semicolon
                | TokenType::Star
                | TokenType::Eq
                | TokenType::Neq
                | TokenType::Lt
                | TokenType::Lte
                | TokenType::Gt
                | TokenType::Gte
                | TokenType::Plus
                | TokenType::Dash
                | TokenType::Slash
        )
    };
    let mut in_from_clause = false;
    let mut paren_depth = 0usize;
    let mut from_paren_depth = 0usize;
    for (idx, token) in tokens.iter().enumerate() {
        match token.token_type {
            TokenType::LParen => {
                paren_depth += 1;
                continue;
            }
            TokenType::RParen => {
                paren_depth = paren_depth.saturating_sub(1);
                if in_from_clause && paren_depth < from_paren_depth {
                    in_from_clause = false;
                }
                continue;
            }
            TokenType::From => {
                in_from_clause = true;
                from_paren_depth = paren_depth;
                continue;
            }
            TokenType::Where
            | TokenType::GroupBy
            | TokenType::Having
            | TokenType::OrderBy
            | TokenType::Limit
            | TokenType::Offset
            | TokenType::Qualify
            | TokenType::Union
            | TokenType::Intersect
            | TokenType::Except
            | TokenType::Semicolon => {
                if paren_depth == from_paren_depth {
                    in_from_clause = false;
                }
                continue;
            }
            _ => {}
        }

        if idx == 0 && token.text.eq_ignore_ascii_case("semantic") {
            return true;
        }

        if !is_name_token(token.token_type) {
            continue;
        }

        let prev = idx.checked_sub(1).and_then(|i| tokens.get(i));
        let next = tokens.get(idx + 1);

        // `model.column` reference
        if next.is_some_and(|t| t.token_type == TokenType::Dot)
            && model_names.contains(&token.text.to_ascii_lowercase())
        {
            return true;
        }

        // `FROM model`, `JOIN model`, `FROM a, model`, `FROM semantic.model`
        let preceded_by_source_intro = prev.is_some_and(|p| {
            matches!(p.token_type, TokenType::From | TokenType::Join)
                || (p.token_type == TokenType::Comma
                    && in_from_clause
                    && paren_depth == from_paren_depth)
                || (p.token_type == TokenType::Dot
                    && idx >= 2
                    && tokens[idx - 2].text.eq_ignore_ascii_case("semantic"))
        });
        if preceded_by_source_intro && matches_relation(&token.text) {
            return true;
        }
    }

    false
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ffi::CString;
    use std::sync::{Mutex, MutexGuard};
    use std::time::{SystemTime, UNIX_EPOCH};

    static TEST_MUTEX: Lazy<Mutex<()>> = Lazy::new(|| Mutex::new(()));

    #[test]
    fn semantic_input_ffi_compiles_and_rewrites_with_context() {
        let input = CString::new(include_str!("../tests/fixtures/semantic_host.json")).unwrap();
        let query = CString::new(
            r#"{"metrics":["orders.revenue"],"user_attributes":{"tenant":"a"},"enforce_visibility":true}"#,
        ).unwrap();
        let sql = CString::new("select orders.revenue from metrics").unwrap();
        let context =
            CString::new(r#"{"user_attributes":{"tenant":"a"},"enforce_visibility":true}"#)
                .unwrap();
        for result in [
            sqlctx_compile_semantic_input(input.as_ptr(), query.as_ptr()),
            sqlctx_rewrite_semantic_input(input.as_ptr(), sql.as_ptr(), context.as_ptr()),
        ] {
            assert!(result.error.is_null());
            assert!(!result.sql.is_null());
            assert!(result.was_rewritten);
            let generated = unsafe { CStr::from_ptr(result.sql).to_str().unwrap() };
            assert!(generated.contains("tenant"));
            assert!(generated.contains("deleted"));
            sqlctx_free_result(result);
        }
    }

    #[test]
    fn semantic_input_ffi_rejects_invalid_arguments_and_denied_queries() {
        let input = CString::new(include_str!("../tests/fixtures/semantic_host.json")).unwrap();
        let denied_query = CString::new(r#"{"metrics":["orders.revenue"]}"#).unwrap();
        let sql = CString::new("select orders.revenue from metrics").unwrap();
        let empty_context = CString::new("{}").unwrap();
        let invalid_utf8 = [0xff_u8, 0];
        for result in [
            sqlctx_compile_semantic_input(ptr::null(), denied_query.as_ptr()),
            sqlctx_compile_semantic_input(input.as_ptr(), ptr::null()),
            sqlctx_compile_semantic_input(invalid_utf8.as_ptr().cast(), denied_query.as_ptr()),
            sqlctx_compile_semantic_input(input.as_ptr(), denied_query.as_ptr()),
            sqlctx_rewrite_semantic_input(input.as_ptr(), sql.as_ptr(), ptr::null()),
            sqlctx_rewrite_semantic_input(input.as_ptr(), sql.as_ptr(), empty_context.as_ptr()),
            semantic_result(Ok("select '\0'".to_owned())),
            semantic_result(Err(semantic_error("bad\0input"))),
        ] {
            assert!(result.sql.is_null());
            assert!(!result.error.is_null());
            assert!(!result.was_rewritten);
            sqlctx_free_result(result);
        }
    }

    fn test_lock() -> MutexGuard<'static, ()> {
        TEST_MUTEX
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    fn assert_success(result: *mut c_char) {
        if result.is_null() {
            return;
        }

        let message = unsafe { CStr::from_ptr(result).to_string_lossy().into_owned() };
        sqlctx_free(result);
        panic!("{message}");
    }

    fn take_error(result: *mut c_char) -> String {
        assert!(!result.is_null());
        let message = unsafe { CStr::from_ptr(result).to_string_lossy().into_owned() };
        sqlctx_free(result);
        message
    }

    fn take_rewrite_sql(result: SqlctxRewriteResult) -> String {
        assert!(result.error.is_null());
        let sql = unsafe { CStr::from_ptr(result.sql).to_string_lossy().into_owned() };
        sqlctx_free_result(result);
        sql
    }

    fn take_rewrite_error(result: SqlctxRewriteResult) -> String {
        assert!(!result.error.is_null());
        let message = unsafe { CStr::from_ptr(result.error).to_string_lossy().into_owned() };
        sqlctx_free_result(result);
        message
    }

    fn unique_db_path(name: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        std::env::temp_dir().join(format!("sqlctx_{name}_{nanos}.duckdb"))
    }

    fn remove_definitions_file(db_path: &CString) {
        if let Ok(Some(definitions_path)) = get_definitions_path(db_path.as_ptr()) {
            let _ = fs::remove_file(definitions_lock_path(&definitions_path));
            let _ = fs::remove_file(definitions_path);
        }
    }

    #[test]
    fn test_inline_yaml_does_not_expand_environment() {
        let _guard = test_lock();
        let context = CString::new("literal_yaml_security_test").unwrap();
        let variable = "SQLCTX_TEST_INLINE_YAML_SECRET";
        std::env::set_var(variable, "private_model_name");
        for name in [
            "$SQLCTX_TEST_INLINE_YAML_SECRET",
            "${SQLCTX_TEST_INLINE_YAML_SECRET}",
            "${SQLCTX_TEST_INLINE_YAML_SECRET:-fallback}",
        ] {
            let yaml = format!("models:\n  - name: '{name}'\n    table: orders\n");
            let value = CString::new(yaml.clone()).unwrap();
            assert_success(sqlctx_load_yaml_for_context(
                context.as_ptr(),
                value.as_ptr(),
            ));
            let key = context_key(context.as_ptr()).unwrap();
            {
                let states = FFI_STATES.lock().unwrap();
                assert!(states[&key].graph.get_model(name).is_some());
                assert!(states[&key].graph.get_model("private_model_name").is_none());
            }
            let trusted = crate::config::load_from_string_with_metadata(&yaml).unwrap();
            assert!(trusted.graph.get_model("private_model_name").is_some());
        }
        std::env::remove_var(variable);
        let key = context_key(context.as_ptr()).unwrap();
        FFI_STATES.lock().unwrap().remove(&key);
    }

    #[test]
    fn test_load_and_rewrite() {
        let _guard = test_lock();
        // Clear any existing state
        sqlctx_clear();

        // Load a model
        let yaml = CString::new(
            r#"
models:
  - name: orders
    table: orders
    primary_key: order_id
    dimensions:
      - name: status
        type: categorical
    metrics:
      - name: revenue
        agg: sum
        sql: amount
"#,
        )
        .unwrap();

        let result = sqlctx_load_yaml(yaml.as_ptr());
        assert!(result.is_null()); // Success

        // Check model is registered
        let name = CString::new("orders").unwrap();
        assert!(sqlctx_is_model(name.as_ptr()));

        // Rewrite a query
        let sql = CString::new("SELECT orders.revenue, orders.status FROM orders").unwrap();
        let result = sqlctx_rewrite(sql.as_ptr());

        assert!(result.error.is_null());
        assert!(result.was_rewritten);

        let rewritten = unsafe { CStr::from_ptr(result.sql).to_str().unwrap() };
        assert!(rewritten.contains("SUM"));

        sqlctx_free_result(result);
    }

    #[test]
    fn test_passthrough() {
        let _guard = test_lock();
        sqlctx_clear();

        // Query without semantic models should pass through
        let sql = CString::new("SELECT * FROM some_table").unwrap();
        let result = sqlctx_rewrite(sql.as_ptr());

        assert!(result.error.is_null());
        assert!(!result.was_rewritten);

        sqlctx_free_result(result);
    }

    #[test]
    fn test_define_replace_updates_in_memory_graph() {
        let _guard = test_lock();
        sqlctx_clear();

        let db_path = unique_db_path("define_replace");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        remove_definitions_file(&db_path);

        let first =
            CString::new("MODEL (name orders, table orders, primary_key order_id);").unwrap();
        assert_success(sqlctx_define(first.as_ptr(), db_path.as_ptr(), false));

        let replacement = CString::new(
            "MODEL (name orders, table orders_v2, primary_key order_id);\nMETRIC (name order_count, agg count);",
        )
        .unwrap();
        assert_success(sqlctx_define(replacement.as_ptr(), db_path.as_ptr(), true));

        let result = sqlctx_rewrite(
            CString::new("SELECT orders.order_count FROM orders")
                .unwrap()
                .as_ptr(),
        );
        assert!(result.error.is_null());
        assert!(result.was_rewritten);

        let rewritten = unsafe { CStr::from_ptr(result.sql).to_string_lossy().into_owned() };
        assert!(rewritten.contains("orders_v2"), "{rewritten}");
        sqlctx_free_result(result);

        remove_definitions_file(&db_path);
    }

    #[test]
    fn test_define_duplicate_does_not_append_sidecar() {
        let _guard = test_lock();
        sqlctx_clear();

        let db_path = unique_db_path("define_duplicate_atomic");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        remove_definitions_file(&db_path);
        let definitions_path = get_definitions_path(db_path.as_ptr()).unwrap().unwrap();

        let model =
            CString::new("MODEL (name orders, table orders, primary_key order_id);").unwrap();
        assert_success(sqlctx_define(model.as_ptr(), db_path.as_ptr(), false));

        let error = take_error(sqlctx_define(model.as_ptr(), db_path.as_ptr(), false));
        assert!(error.contains("already exists"), "{error}");

        let content = fs::read_to_string(&definitions_path).unwrap();
        assert_eq!(split_definitions(&content).len(), 1, "{content}");
        assert_eq!(
            content.matches("MODEL (name orders").count(),
            1,
            "{content}"
        );

        remove_definitions_file(&db_path);
    }

    #[test]
    fn test_define_replace_invalid_rolls_back_sidecar_and_memory() {
        let _guard = test_lock();
        sqlctx_clear();

        let db_path = unique_db_path("define_replace_invalid_atomic");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        remove_definitions_file(&db_path);
        let definitions_path = get_definitions_path(db_path.as_ptr()).unwrap().unwrap();

        let first = CString::new(
            "MODEL (name orders, table orders, primary_key order_id);\nMETRIC revenue AS SUM(amount);",
        )
        .unwrap();
        assert_success(sqlctx_define(first.as_ptr(), db_path.as_ptr(), false));
        let before = fs::read_to_string(&definitions_path).unwrap();

        let invalid = CString::new(
            "MODEL (name orders, table orders_v2, primary_key order_id);\nMETRIC revenue AS SUM(amount);\nMETRIC revenue AS SUM(net_amount);",
        )
        .unwrap();
        let error = take_error(sqlctx_define(invalid.as_ptr(), db_path.as_ptr(), true));
        assert!(error.contains("duplicate metric"), "{error}");

        let after = fs::read_to_string(&definitions_path).unwrap();
        assert_eq!(after, before);

        let rewritten = take_rewrite_sql(sqlctx_rewrite(
            CString::new("SELECT orders.revenue FROM orders")
                .unwrap()
                .as_ptr(),
        ));
        assert!(rewritten.contains("amount"), "{rewritten}");
        assert!(!rewritten.contains("net_amount"), "{rewritten}");
        assert!(!rewritten.contains("orders_v2"), "{rewritten}");

        remove_definitions_file(&db_path);
    }

    #[test]
    fn test_add_definition_updates_existing_model() {
        let _guard = test_lock();
        sqlctx_clear();

        let db_path = unique_db_path("add_definition");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        remove_definitions_file(&db_path);

        let model =
            CString::new("MODEL (name orders, table orders, primary_key order_id);").unwrap();
        assert_success(sqlctx_define(model.as_ptr(), db_path.as_ptr(), false));

        let metric = CString::new("METRIC (name revenue, agg sum, sql amount);").unwrap();
        assert_success(sqlctx_add_definition(
            metric.as_ptr(),
            db_path.as_ptr(),
            false,
        ));

        let result = sqlctx_rewrite(
            CString::new("SELECT orders.revenue FROM orders")
                .unwrap()
                .as_ptr(),
        );
        assert!(result.error.is_null());
        assert!(result.was_rewritten);

        let rewritten = unsafe { CStr::from_ptr(result.sql).to_string_lossy().into_owned() };
        assert!(rewritten.contains("SUM"), "{rewritten}");
        sqlctx_free_result(result);

        remove_definitions_file(&db_path);
    }

    #[test]
    fn test_add_definition_accepts_simple_segment_syntax() {
        let _guard = test_lock();
        sqlctx_clear();

        let db_path = unique_db_path("add_segment_simple");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        remove_definitions_file(&db_path);
        let definitions_path = get_definitions_path(db_path.as_ptr()).unwrap().unwrap();

        let model =
            CString::new("MODEL (name orders, table orders, primary_key order_id);").unwrap();
        assert_success(sqlctx_define(model.as_ptr(), db_path.as_ptr(), false));

        let segment = CString::new("SEGMENT completed AS status = 'completed';").unwrap();
        assert_success(sqlctx_add_definition(
            segment.as_ptr(),
            db_path.as_ptr(),
            false,
        ));

        let content = fs::read_to_string(&definitions_path).unwrap();
        let model = parse_sql_model(&content).unwrap();
        let completed = model.get_segment("completed").unwrap();
        assert_eq!(completed.sql, "status = 'completed'");

        remove_definitions_file(&db_path);
    }

    #[test]
    fn test_add_definition_persistence_failure_rolls_back_memory() {
        let _guard = test_lock();
        sqlctx_clear();

        let model =
            CString::new("MODEL (name orders, table orders, primary_key order_id);").unwrap();
        assert_success(sqlctx_define(model.as_ptr(), ptr::null(), false));

        let db_path = unique_db_path("add_definition_missing_sidecar");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        remove_definitions_file(&db_path);

        let metric = CString::new("METRIC (name revenue, agg sum, sql amount);").unwrap();
        let error = take_error(sqlctx_add_definition(
            metric.as_ptr(),
            db_path.as_ptr(),
            false,
        ));
        assert!(
            error.contains("not present in the persisted definitions file"),
            "{error}"
        );

        let rewrite_error = take_rewrite_error(sqlctx_rewrite(
            CString::new("SELECT orders.revenue FROM orders")
                .unwrap()
                .as_ptr(),
        ));
        assert!(rewrite_error.contains("revenue"), "{rewrite_error}");

        remove_definitions_file(&db_path);
    }

    #[test]
    fn replace_preserves_case_distinct_sidecar_models_and_fields() {
        let _guard = test_lock();
        sqlctx_clear();
        let path = unique_db_path("case_distinct_sidecar");
        let db = CString::new(path.to_str().unwrap()).unwrap();
        for sql in [
            "MODEL (name Orders, table first_orders); METRIC total AS SUM(first_amount);",
            "MODEL (name orders, table second_orders); METRIC Total AS SUM(other_amount); METRIC total AS SUM(old_amount);",
        ] {
            let definition = CString::new(sql).unwrap();
            assert_success(sqlctx_define(definition.as_ptr(), db.as_ptr(), false));
        }
        let replacement = CString::new("METRIC orders.total AS SUM(new_amount);").unwrap();
        assert_success(sqlctx_add_definition(
            replacement.as_ptr(),
            db.as_ptr(),
            true,
        ));
        let verify = || {
            let graph = graph_snapshot(DEFAULT_CONTEXT_KEY).unwrap();
            for (model, metric, sql) in [
                ("Orders", "total", "first_amount"),
                ("orders", "Total", "other_amount"),
                ("orders", "total", "new_amount"),
            ] {
                let metric = graph.get_model(model).unwrap().get_metric(metric).unwrap();
                assert!(metric.sql_expr().contains(sql), "{metric:?}");
            }
        };
        verify();
        sqlctx_clear();
        assert_success(sqlctx_autoload(db.as_ptr()));
        verify();
        sqlctx_clear();
        remove_definitions_file(&db);
    }

    #[test]
    fn test_replace_metric_dimension_and_segment_updates_persisted_definitions() {
        let _guard = test_lock();
        sqlctx_clear();

        let db_path = unique_db_path("replace_item_persistence");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        remove_definitions_file(&db_path);
        let definitions_path = get_definitions_path(db_path.as_ptr()).unwrap().unwrap();

        let model =
            CString::new("MODEL (name orders, table orders, primary_key order_id);").unwrap();
        assert_success(sqlctx_define(model.as_ptr(), db_path.as_ptr(), false));

        let old_metric = CString::new("METRIC revenue AS SUM(gross_amount);").unwrap();
        assert_success(sqlctx_add_definition(
            old_metric.as_ptr(),
            db_path.as_ptr(),
            false,
        ));
        let new_metric = CString::new("METRIC revenue AS SUM(net_amount);").unwrap();
        assert_success(sqlctx_add_definition(
            new_metric.as_ptr(),
            db_path.as_ptr(),
            true,
        ));

        let old_dimension = CString::new("DIMENSION status AS raw_status;").unwrap();
        assert_success(sqlctx_add_definition(
            old_dimension.as_ptr(),
            db_path.as_ptr(),
            false,
        ));
        let new_dimension = CString::new("DIMENSION status AS clean_status;").unwrap();
        assert_success(sqlctx_add_definition(
            new_dimension.as_ptr(),
            db_path.as_ptr(),
            true,
        ));

        let old_segment =
            CString::new("SEGMENT (name target_segment, sql old_flag = true);").unwrap();
        assert_success(sqlctx_add_definition(
            old_segment.as_ptr(),
            db_path.as_ptr(),
            false,
        ));
        let new_segment =
            CString::new("SEGMENT (name target_segment, sql new_flag = true);").unwrap();
        assert_success(sqlctx_add_definition(
            new_segment.as_ptr(),
            db_path.as_ptr(),
            true,
        ));

        let content = fs::read_to_string(&definitions_path).unwrap();
        assert!(!content.contains("gross_amount"), "{content}");
        assert!(!content.contains("raw_status"), "{content}");
        assert!(!content.contains("old_flag"), "{content}");
        assert!(content.contains("net_amount"), "{content}");
        assert!(content.contains("clean_status"), "{content}");
        assert!(content.contains("new_flag"), "{content}");
        assert_eq!(content.matches("METRIC revenue").count(), 1, "{content}");
        assert_eq!(content.matches("DIMENSION status").count(), 1, "{content}");
        assert_eq!(
            content.matches("SEGMENT (name target_segment").count(),
            1,
            "{content}"
        );

        let persisted_model = parse_sql_model(&content).unwrap();
        assert_eq!(
            persisted_model.metrics[0].sql.as_deref(),
            Some("net_amount")
        );
        assert_eq!(
            persisted_model.dimensions[0].sql.as_deref(),
            Some("clean_status")
        );
        assert_eq!(persisted_model.segments[0].sql, "new_flag = true");

        sqlctx_clear();
        assert_success(sqlctx_autoload(db_path.as_ptr()));

        let metric_sql = take_rewrite_sql(sqlctx_rewrite(
            CString::new("SELECT orders.revenue FROM orders")
                .unwrap()
                .as_ptr(),
        ));
        assert!(metric_sql.contains("net_amount"), "{metric_sql}");
        assert!(!metric_sql.contains("gross_amount"), "{metric_sql}");

        let dimension_sql = take_rewrite_sql(sqlctx_rewrite(
            CString::new("SELECT orders.status FROM orders")
                .unwrap()
                .as_ptr(),
        ));
        assert!(dimension_sql.contains("clean_status"), "{dimension_sql}");
        assert!(!dimension_sql.contains("raw_status"), "{dimension_sql}");

        remove_definitions_file(&db_path);
    }

    #[test]
    fn test_compact_parenthesized_definitions_are_detected_for_persistence_updates() {
        let _guard = test_lock();
        sqlctx_clear();

        let db_path = unique_db_path("compact_parenthesized_persistence");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        remove_definitions_file(&db_path);
        let definitions_path = get_definitions_path(db_path.as_ptr()).unwrap().unwrap();

        let model = CString::new("MODEL(name orders, table orders, primary_key order_id)").unwrap();
        assert_success(sqlctx_define(model.as_ptr(), db_path.as_ptr(), false));

        let old_metric = CString::new("METRIC(name revenue, agg sum, sql gross_amount)").unwrap();
        assert_success(sqlctx_add_definition(
            old_metric.as_ptr(),
            db_path.as_ptr(),
            false,
        ));

        let new_metric = CString::new("METRIC(name revenue, agg sum, sql net_amount)").unwrap();
        assert_success(sqlctx_add_definition(
            new_metric.as_ptr(),
            db_path.as_ptr(),
            true,
        ));

        let content = fs::read_to_string(&definitions_path).unwrap();
        assert_eq!(
            content.matches("METRIC(name revenue").count(),
            1,
            "{content}"
        );
        assert!(!content.contains("gross_amount"), "{content}");
        assert!(content.contains("net_amount"), "{content}");

        sqlctx_clear();
        assert_success(sqlctx_autoload(db_path.as_ptr()));

        let rewritten = take_rewrite_sql(sqlctx_rewrite(
            CString::new("SELECT orders.revenue FROM orders")
                .unwrap()
                .as_ptr(),
        ));
        assert!(rewritten.contains("net_amount"), "{rewritten}");
        assert!(!rewritten.contains("gross_amount"), "{rewritten}");

        remove_definitions_file(&db_path);
    }

    #[test]
    fn test_prefixed_definition_persists_under_target_model_block() {
        let _guard = test_lock();
        sqlctx_clear();

        let db_path = unique_db_path("prefixed_item_persistence");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        remove_definitions_file(&db_path);
        let definitions_path = get_definitions_path(db_path.as_ptr()).unwrap().unwrap();

        let orders =
            CString::new("MODEL (name orders, table orders, primary_key order_id);").unwrap();
        let customers =
            CString::new("MODEL (name customers, table customers, primary_key customer_id);")
                .unwrap();
        assert_success(sqlctx_define(orders.as_ptr(), db_path.as_ptr(), false));
        assert_success(sqlctx_define(customers.as_ptr(), db_path.as_ptr(), false));

        let metric = CString::new("METRIC orders.revenue AS SUM(amount);").unwrap();
        assert_success(sqlctx_add_definition(
            metric.as_ptr(),
            db_path.as_ptr(),
            false,
        ));

        let content = fs::read_to_string(&definitions_path).unwrap();
        let blocks = split_definitions(&content);
        let orders_model = blocks
            .iter()
            .find_map(|block| {
                let model = parse_sql_model(block).ok()?;
                (model.name == "orders").then_some(model)
            })
            .unwrap();
        let customers_model = blocks
            .iter()
            .find_map(|block| {
                let model = parse_sql_model(block).ok()?;
                (model.name == "customers").then_some(model)
            })
            .unwrap();

        assert_eq!(orders_model.metrics.len(), 1);
        assert_eq!(orders_model.metrics[0].name, "revenue");
        assert!(customers_model.metrics.is_empty());
        assert!(!content.contains("orders.revenue"), "{content}");

        sqlctx_clear();
        assert_success(sqlctx_autoload(db_path.as_ptr()));

        let rewritten = take_rewrite_sql(sqlctx_rewrite(
            CString::new("SELECT orders.revenue FROM orders")
                .unwrap()
                .as_ptr(),
        ));
        assert!(rewritten.contains("SUM"), "{rewritten}");
        assert!(rewritten.contains("amount"), "{rewritten}");

        remove_definitions_file(&db_path);
    }

    #[test]
    fn test_semicolonless_persisted_model_blocks_stay_separate_for_updates() {
        let _guard = test_lock();
        sqlctx_clear();

        let db_path = unique_db_path("semicolonless_model_blocks");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        remove_definitions_file(&db_path);
        let definitions_path = get_definitions_path(db_path.as_ptr()).unwrap().unwrap();

        let orders =
            CString::new("MODEL (name orders, table orders, primary_key order_id)").unwrap();
        let customers =
            CString::new("MODEL (name customers, table customers, primary_key customer_id)")
                .unwrap();
        assert_success(sqlctx_define(orders.as_ptr(), db_path.as_ptr(), false));
        assert_success(sqlctx_define(customers.as_ptr(), db_path.as_ptr(), false));

        let initial = fs::read_to_string(&definitions_path).unwrap();
        assert_eq!(split_definitions(&initial).len(), 2, "{initial}");

        let metric = CString::new("METRIC customers.customer_count AS COUNT(*)").unwrap();
        assert_success(sqlctx_add_definition(
            metric.as_ptr(),
            db_path.as_ptr(),
            false,
        ));

        let replacement =
            CString::new("MODEL (name orders, table orders_v2, primary_key order_id)").unwrap();
        assert_success(sqlctx_define(replacement.as_ptr(), db_path.as_ptr(), true));

        let updated = fs::read_to_string(&definitions_path).unwrap();
        let blocks = split_definitions(&updated);
        assert_eq!(blocks.len(), 2, "{updated}");
        assert!(updated.contains("orders_v2"), "{updated}");
        assert!(updated.contains("customer_count"), "{updated}");

        let orders_model = blocks
            .iter()
            .find_map(|block| {
                let model = parse_sql_model(block).ok()?;
                (model.name == "orders").then_some(model)
            })
            .unwrap();
        let customers_model = blocks
            .iter()
            .find_map(|block| {
                let model = parse_sql_model(block).ok()?;
                (model.name == "customers").then_some(model)
            })
            .unwrap();

        assert_eq!(orders_model.table.as_deref(), Some("orders_v2"));
        assert_eq!(customers_model.metrics.len(), 1);
        assert_eq!(customers_model.metrics[0].name, "customer_count");

        remove_definitions_file(&db_path);
    }

    #[test]
    fn test_semicolonless_simple_as_definition_is_terminated_before_append() {
        let _guard = test_lock();
        sqlctx_clear();

        let db_path = unique_db_path("semicolonless_simple_as_append");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        remove_definitions_file(&db_path);
        let definitions_path = get_definitions_path(db_path.as_ptr()).unwrap().unwrap();

        let orders =
            CString::new("MODEL (name orders, table orders, primary_key order_id)").unwrap();
        assert_success(sqlctx_define(orders.as_ptr(), db_path.as_ptr(), false));

        let metric = CString::new("METRIC revenue AS SUM(amount)").unwrap();
        assert_success(sqlctx_add_definition(
            metric.as_ptr(),
            db_path.as_ptr(),
            false,
        ));

        let customers =
            CString::new("MODEL (name customers, table customers, primary_key customer_id)")
                .unwrap();
        assert_success(sqlctx_define(customers.as_ptr(), db_path.as_ptr(), false));

        let content = fs::read_to_string(&definitions_path).unwrap();
        assert!(
            content.contains("METRIC revenue AS SUM(amount);\n\nMODEL (name customers"),
            "{content}"
        );

        sqlctx_clear();
        assert_success(sqlctx_autoload(db_path.as_ptr()));

        let customers_name = CString::new("customers").unwrap();
        assert!(sqlctx_is_model(customers_name.as_ptr()));

        let rewritten = take_rewrite_sql(sqlctx_rewrite(
            CString::new("SELECT orders.revenue FROM orders")
                .unwrap()
                .as_ptr(),
        ));
        assert!(rewritten.contains("SUM"), "{rewritten}");
        assert!(rewritten.contains("amount"), "{rewritten}");
        assert!(!rewritten.contains("MODEL (name customers"), "{rewritten}");

        remove_definitions_file(&db_path);
    }

    #[test]
    fn test_clear_resets_active_model() {
        let _guard = test_lock();
        sqlctx_clear();

        let db_path = unique_db_path("clear_active");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        remove_definitions_file(&db_path);

        let model =
            CString::new("MODEL (name orders, table orders, primary_key order_id);").unwrap();
        assert_success(sqlctx_define(model.as_ptr(), db_path.as_ptr(), false));

        sqlctx_clear();

        let metric = CString::new("METRIC (name revenue, agg sum, sql amount);").unwrap();
        let error = take_error(sqlctx_add_definition(
            metric.as_ptr(),
            db_path.as_ptr(),
            false,
        ));

        assert!(error.contains("no active model"), "{error}");

        remove_definitions_file(&db_path);
    }

    #[test]
    fn rewrite_snapshot_survives_context_clear_and_replacement() {
        let _guard = test_lock();
        let context = CString::new("duckdb:snapshot").unwrap();
        let yaml = CString::new(
            "models:\n  - name: orders\n    table: original_orders\n    primary_key: id\n    metrics:\n      - name: revenue\n        agg: sum\n        sql: amount\n",
        )
        .unwrap();
        assert_success(sqlctx_load_yaml_for_context(
            context.as_ptr(),
            yaml.as_ptr(),
        ));
        let graph = graph_snapshot("duckdb:snapshot").unwrap();
        // This context mutation would deadlock if a snapshot retained the lock.
        std::thread::spawn(|| {
            let context = CString::new("duckdb:snapshot").unwrap();
            sqlctx_clear_for_context(context.as_ptr());
            let yaml = CString::new(
                "models:\n  - name: orders\n    table: replacement_orders\n    primary_key: id\n",
            )
            .unwrap();
            assert_success(sqlctx_load_yaml_for_context(
                context.as_ptr(),
                yaml.as_ptr(),
            ));
        })
        .join()
        .unwrap();
        let rewritten = QueryRewriter::new(&graph)
            .rewrite("SELECT orders.revenue FROM orders")
            .unwrap();
        assert!(rewritten.contains("original_orders"), "{rewritten}");
        assert!(!rewritten.contains("replacement_orders"), "{rewritten}");
        assert_eq!(
            graph_snapshot("duckdb:snapshot")
                .unwrap()
                .get_model("orders")
                .unwrap()
                .table
                .as_deref(),
            Some("replacement_orders")
        );
        sqlctx_clear_for_context(context.as_ptr());
    }

    #[test]
    fn test_context_keyed_state_isolates_models_and_active_model() {
        let _guard = test_lock();

        let context_a = CString::new("duckdb:a").unwrap();
        let context_b = CString::new("duckdb:b").unwrap();
        sqlctx_clear_for_context(context_a.as_ptr());
        sqlctx_clear_for_context(context_b.as_ptr());

        let db_path_a = unique_db_path("context_a");
        let db_path_a = CString::new(db_path_a.to_string_lossy().to_string()).unwrap();
        let db_path_b = unique_db_path("context_b");
        let db_path_b = CString::new(db_path_b.to_string_lossy().to_string()).unwrap();
        remove_definitions_file(&db_path_a);
        remove_definitions_file(&db_path_b);

        let model_a =
            CString::new("MODEL (name orders, table orders_a, primary_key order_id);").unwrap();
        let model_b =
            CString::new("MODEL (name orders, table orders_b, primary_key order_id);").unwrap();

        assert_success(sqlctx_define_for_context(
            context_a.as_ptr(),
            model_a.as_ptr(),
            db_path_a.as_ptr(),
            false,
        ));
        assert_success(sqlctx_define_for_context(
            context_b.as_ptr(),
            model_b.as_ptr(),
            db_path_b.as_ptr(),
            false,
        ));

        let metric_a = CString::new("METRIC (name revenue, agg sum, sql amount);").unwrap();
        let metric_b = CString::new("METRIC (name order_count, agg count);").unwrap();
        assert_success(sqlctx_add_definition_for_context(
            context_a.as_ptr(),
            metric_a.as_ptr(),
            db_path_a.as_ptr(),
            false,
        ));
        assert_success(sqlctx_add_definition_for_context(
            context_b.as_ptr(),
            metric_b.as_ptr(),
            db_path_b.as_ptr(),
            false,
        ));

        let sql_a = CString::new("SELECT orders.revenue FROM orders").unwrap();
        let rewritten_a = take_rewrite_sql(sqlctx_rewrite_for_context(
            context_a.as_ptr(),
            sql_a.as_ptr(),
        ));
        assert!(rewritten_a.contains("orders_a"), "{rewritten_a}");
        assert!(rewritten_a.contains("SUM"), "{rewritten_a}");

        let sql_b = CString::new("SELECT orders.order_count FROM orders").unwrap();
        let rewritten_b = take_rewrite_sql(sqlctx_rewrite_for_context(
            context_b.as_ptr(),
            sql_b.as_ptr(),
        ));
        assert!(rewritten_b.contains("orders_b"), "{rewritten_b}");
        assert!(rewritten_b.contains("COUNT"), "{rewritten_b}");

        sqlctx_clear_for_context(context_a.as_ptr());

        let passthrough = sqlctx_rewrite_for_context(context_a.as_ptr(), sql_a.as_ptr());
        assert!(passthrough.error.is_null());
        assert!(!passthrough.was_rewritten);
        sqlctx_free_result(passthrough);

        let still_rewritten = sqlctx_rewrite_for_context(context_b.as_ptr(), sql_b.as_ptr());
        assert!(still_rewritten.error.is_null());
        assert!(still_rewritten.was_rewritten);
        sqlctx_free_result(still_rewritten);

        remove_definitions_file(&db_path_a);
        remove_definitions_file(&db_path_b);
    }

    #[test]
    fn test_load_yaml_replaces_same_name_model_in_context() {
        let _guard = test_lock();

        let context = CString::new("duckdb:replace-load").unwrap();
        sqlctx_clear_for_context(context.as_ptr());

        let first = CString::new(
            r#"
models:
  - name: orders
    table: orders_v1
    primary_key: order_id
    metrics:
      - name: order_count
        agg: count
"#,
        )
        .unwrap();
        assert_success(sqlctx_load_yaml_for_context(
            context.as_ptr(),
            first.as_ptr(),
        ));

        let second = CString::new(
            r#"
models:
  - name: orders
    table: orders_v2
    primary_key: order_id
    metrics:
      - name: order_count
        agg: count
"#,
        )
        .unwrap();
        assert_success(sqlctx_load_yaml_for_context(
            context.as_ptr(),
            second.as_ptr(),
        ));

        let sql = CString::new("SELECT orders.order_count FROM orders").unwrap();
        let rewritten =
            take_rewrite_sql(sqlctx_rewrite_for_context(context.as_ptr(), sql.as_ptr()));
        assert!(rewritten.contains("orders_v2"), "{rewritten}");
        assert!(rewritten.contains("COUNT"), "{rewritten}");

        sqlctx_clear_for_context(context.as_ptr());
    }

    #[test]
    fn test_failed_multi_model_merge_preserves_entire_context() {
        let _guard = test_lock();
        let context = CString::new("duckdb:merge-rollback").unwrap();
        let initial =
            CString::new("models:\n  - name: billing\n    table: billing\n    primary_key: id")
                .unwrap();
        assert_success(sqlctx_load_yaml_for_context(
            context.as_ptr(),
            initial.as_ptr(),
        ));
        // Only once both models are present does the role name collide
        // with the existing model. Either insertion order must roll back.
        let incoming = CString::new(
            r#"
models:
  - name: orders
    table: orders
    primary_key: id
    relationships:
      - name: billing
        target_model: customers
        foreign_key: billing_id
  - name: customers
    table: customers
    primary_key: id
"#,
        )
        .unwrap();
        let error = take_error(sqlctx_load_yaml_for_context(
            context.as_ptr(),
            incoming.as_ptr(),
        ));
        assert!(error.contains("collides"), "{error}");
        let names = sqlctx_list_models_for_context(context.as_ptr());
        assert_eq!(unsafe { CStr::from_ptr(names) }.to_bytes(), b"billing");
        sqlctx_free(names);
        sqlctx_clear_for_context(context.as_ptr());
    }

    #[test]
    fn test_load_single_model_yaml_sets_active_model() {
        let _guard = test_lock();

        let context = CString::new("duckdb:single-load-active").unwrap();
        sqlctx_clear_for_context(context.as_ptr());

        let yaml = CString::new(
            r#"
models:
  - name: orders
    table: orders
    primary_key: order_id
"#,
        )
        .unwrap();
        assert_success(sqlctx_load_yaml_for_context(
            context.as_ptr(),
            yaml.as_ptr(),
        ));

        let metric = CString::new("METRIC revenue AS SUM(amount);").unwrap();
        assert_success(sqlctx_add_definition_for_context(
            context.as_ptr(),
            metric.as_ptr(),
            ptr::null(),
            false,
        ));

        let rewritten = take_rewrite_sql(sqlctx_rewrite_for_context(
            context.as_ptr(),
            CString::new("SELECT orders.revenue FROM orders")
                .unwrap()
                .as_ptr(),
        ));
        assert!(rewritten.contains("SUM"), "{rewritten}");
        assert!(rewritten.contains("amount"), "{rewritten}");

        sqlctx_clear_for_context(context.as_ptr());
    }

    #[test]
    fn test_load_multi_model_yaml_requires_explicit_active_model() {
        let _guard = test_lock();

        let context = CString::new("duckdb:multi-load-active").unwrap();
        sqlctx_clear_for_context(context.as_ptr());

        let yaml = CString::new(
            r#"
models:
  - name: orders
    table: orders
    primary_key: order_id
  - name: customers
    table: customers
    primary_key: customer_id
"#,
        )
        .unwrap();
        assert_success(sqlctx_load_yaml_for_context(
            context.as_ptr(),
            yaml.as_ptr(),
        ));

        let metric = CString::new("METRIC revenue AS SUM(amount);").unwrap();
        let error = take_error(sqlctx_add_definition_for_context(
            context.as_ptr(),
            metric.as_ptr(),
            ptr::null(),
            false,
        ));
        assert!(error.contains("no active model"), "{error}");

        let explicit_metric = CString::new("METRIC orders.revenue AS SUM(amount);").unwrap();
        assert_success(sqlctx_add_definition_for_context(
            context.as_ptr(),
            explicit_metric.as_ptr(),
            ptr::null(),
            false,
        ));

        let rewritten = take_rewrite_sql(sqlctx_rewrite_for_context(
            context.as_ptr(),
            CString::new("SELECT orders.revenue FROM orders")
                .unwrap()
                .as_ptr(),
        ));
        assert!(rewritten.contains("SUM"), "{rewritten}");

        sqlctx_clear_for_context(context.as_ptr());
    }

    #[test]
    fn test_autoload_sets_active_model_for_single_loaded_model() {
        let _guard = test_lock();

        let context = CString::new("duckdb:autoload-active").unwrap();
        sqlctx_clear_for_context(context.as_ptr());

        let db_path = unique_db_path("autoload_active");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        let definitions_path = get_definitions_path(db_path.as_ptr()).unwrap().unwrap();
        fs::write(
            &definitions_path,
            "MODEL (name orders, table orders, primary_key order_id);",
        )
        .unwrap();

        assert_success(sqlctx_autoload_for_context(
            context.as_ptr(),
            db_path.as_ptr(),
        ));

        let metric = CString::new("METRIC (name revenue, agg sum, sql amount);").unwrap();
        assert_success(sqlctx_add_definition_for_context(
            context.as_ptr(),
            metric.as_ptr(),
            db_path.as_ptr(),
            false,
        ));

        let sql = CString::new("SELECT orders.revenue FROM orders").unwrap();
        let rewritten =
            take_rewrite_sql(sqlctx_rewrite_for_context(context.as_ptr(), sql.as_ptr()));
        assert!(rewritten.contains("SUM"), "{rewritten}");

        sqlctx_clear_for_context(context.as_ptr());
        remove_definitions_file(&db_path);
    }

    #[test]
    fn test_autoload_loads_all_persisted_models() {
        let _guard = test_lock();

        let context = CString::new("duckdb:autoload-all-models").unwrap();
        sqlctx_clear_for_context(context.as_ptr());

        let db_path = unique_db_path("autoload_all_models");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        let definitions_path = get_definitions_path(db_path.as_ptr()).unwrap().unwrap();
        fs::write(
            &definitions_path,
            "MODEL (name orders, table orders, primary_key order_id);\nMETRIC revenue AS SUM(amount);\n\nMODEL (name customers, table customers, primary_key customer_id);\nMETRIC customer_count AS COUNT(*);",
        )
        .unwrap();

        assert_success(sqlctx_autoload_for_context(
            context.as_ptr(),
            db_path.as_ptr(),
        ));

        let orders_sql = CString::new("SELECT orders.revenue FROM orders").unwrap();
        let orders_rewrite = take_rewrite_sql(sqlctx_rewrite_for_context(
            context.as_ptr(),
            orders_sql.as_ptr(),
        ));
        assert!(orders_rewrite.contains("amount"), "{orders_rewrite}");

        let customers_sql = CString::new("SELECT customers.customer_count FROM customers").unwrap();
        let customers_rewrite = take_rewrite_sql(sqlctx_rewrite_for_context(
            context.as_ptr(),
            customers_sql.as_ptr(),
        ));
        assert!(customers_rewrite.contains("COUNT"), "{customers_rewrite}");

        sqlctx_clear_for_context(context.as_ptr());
        let _ = fs::remove_file(definitions_path);
    }

    #[test]
    fn test_autoload_invalid_definition_clears_context_and_returns_error() {
        let _guard = test_lock();

        let context = CString::new("duckdb:autoload-invalid-clears").unwrap();
        sqlctx_clear_for_context(context.as_ptr());

        let db_path = unique_db_path("autoload_invalid_clears");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        let definitions_path = get_definitions_path(db_path.as_ptr()).unwrap().unwrap();

        fs::write(
            &definitions_path,
            "MODEL (name events, table events, primary_key event_id);\nMETRIC event_count AS COUNT(*);",
        )
        .unwrap();

        assert_success(sqlctx_autoload_for_context(
            context.as_ptr(),
            db_path.as_ptr(),
        ));

        let loaded = take_rewrite_sql(sqlctx_rewrite_for_context(
            context.as_ptr(),
            CString::new("SELECT events.event_count FROM events")
                .unwrap()
                .as_ptr(),
        ));
        assert!(loaded.contains("COUNT"), "{loaded}");

        fs::write(&definitions_path, "MODEL (").unwrap();
        let error = take_error(sqlctx_autoload_for_context(
            context.as_ptr(),
            db_path.as_ptr(),
        ));
        assert!(error.contains("Error loading definitions file"), "{error}");

        let passthrough = sqlctx_rewrite_for_context(
            context.as_ptr(),
            CString::new("SELECT events.event_count FROM events")
                .unwrap()
                .as_ptr(),
        );
        assert!(passthrough.error.is_null());
        assert!(!passthrough.was_rewritten);
        sqlctx_free_result(passthrough);

        sqlctx_clear_for_context(context.as_ptr());
        let _ = fs::remove_file(definitions_path);
    }

    #[test]
    fn test_autoload_missing_sidecar_clears_existing_context() {
        let _guard = test_lock();

        let context = CString::new("duckdb:autoload-missing-clears").unwrap();
        sqlctx_clear_for_context(context.as_ptr());

        let db_path = unique_db_path("autoload_missing_clears");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        let definitions_path = get_definitions_path(db_path.as_ptr()).unwrap().unwrap();
        fs::write(
            &definitions_path,
            "MODEL (name orders, table orders, primary_key order_id);\nMETRIC order_count AS COUNT(*);",
        )
        .unwrap();

        assert_success(sqlctx_autoload_for_context(
            context.as_ptr(),
            db_path.as_ptr(),
        ));

        let loaded = take_rewrite_sql(sqlctx_rewrite_for_context(
            context.as_ptr(),
            CString::new("SELECT orders.order_count FROM orders")
                .unwrap()
                .as_ptr(),
        ));
        assert!(loaded.contains("COUNT"), "{loaded}");

        fs::remove_file(&definitions_path).unwrap();
        assert_success(sqlctx_autoload_for_context(
            context.as_ptr(),
            db_path.as_ptr(),
        ));

        let passthrough = sqlctx_rewrite_for_context(
            context.as_ptr(),
            CString::new("SELECT orders.order_count FROM orders")
                .unwrap()
                .as_ptr(),
        );
        assert!(passthrough.error.is_null());
        assert!(!passthrough.was_rewritten);
        sqlctx_free_result(passthrough);

        sqlctx_clear_for_context(context.as_ptr());
    }

    #[test]
    fn test_autoload_memory_context_clears_existing_context() {
        let _guard = test_lock();

        let context = CString::new("duckdb:autoload-memory-clears").unwrap();
        sqlctx_clear_for_context(context.as_ptr());

        let yaml = CString::new(
            r#"
models:
  - name: temp_orders
    table: temp_orders
    primary_key: order_id
    metrics:
      - name: order_count
        agg: count
"#,
        )
        .unwrap();

        assert_success(sqlctx_load_yaml_for_context(
            context.as_ptr(),
            yaml.as_ptr(),
        ));
        let loaded = take_rewrite_sql(sqlctx_rewrite_for_context(
            context.as_ptr(),
            CString::new("SELECT temp_orders.order_count FROM temp_orders")
                .unwrap()
                .as_ptr(),
        ));
        assert!(loaded.contains("COUNT"), "{loaded}");

        assert_success(sqlctx_autoload_for_context(context.as_ptr(), ptr::null()));

        let passthrough = sqlctx_rewrite_for_context(
            context.as_ptr(),
            CString::new("SELECT temp_orders.order_count FROM temp_orders")
                .unwrap()
                .as_ptr(),
        );
        assert!(passthrough.error.is_null());
        assert!(!passthrough.was_rewritten);
        sqlctx_free_result(passthrough);

        sqlctx_clear_for_context(context.as_ptr());
    }

    #[test]
    fn test_lock_survives_age_and_replacement_until_handle_closes() {
        let path = unique_db_path("atomic_replace");
        let owner = lock_definitions_file(&path).unwrap();
        owner
            ._file
            .set_modified(UNIX_EPOCH + Duration::from_secs(600000000))
            .unwrap();
        let lock = definitions_lock_path(&path);
        let waiter = OpenOptions::new()
            .read(true)
            .write(true)
            .open(&lock)
            .unwrap();
        write_definitions_file_atomic(&path, "first").unwrap();
        assert!(matches!(
            waiter.try_lock(),
            Err(fs::TryLockError::WouldBlock)
        ));
        drop(owner);
        waiter.try_lock().unwrap();
        let newcomer = OpenOptions::new()
            .read(true)
            .write(true)
            .open(&lock)
            .unwrap();
        assert!(matches!(
            newcomer.try_lock(),
            Err(fs::TryLockError::WouldBlock)
        ));
        drop(waiter);
        drop(newcomer);
        let next = lock_definitions_file(&path).unwrap();
        write_definitions_file_atomic(&path, "second").unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), "second");
        drop(next);
        fs::remove_file(path).unwrap();
        fs::remove_file(lock).unwrap();
    }

    #[test]
    fn test_legacy_lock_file_cannot_be_bypassed_or_reclaimed_by_age() {
        let path = unique_db_path("legacy_lock");
        let lock = definitions_lock_path(&path);
        let legacy = lock.with_extension("lock");
        let mut previous = fs::File::create_new(&legacy).unwrap();
        writeln!(previous, "old owner").unwrap();
        previous
            .set_modified(UNIX_EPOCH + Duration::from_secs(600000000))
            .unwrap();
        assert!(matches!(
            lock_definitions_file_until(&path, Instant::now()),
            Err(e) if e.kind() == io::ErrorKind::TimedOut
        ));
        assert_eq!(fs::read_to_string(&legacy).unwrap(), "old owner\n");
        drop(previous);
        fs::remove_file(&legacy).unwrap();

        let owner = lock_definitions_file(&path).unwrap();
        assert!(legacy.is_dir());
        assert!(fs::File::create_new(&legacy).is_err());
        assert!(fs::read_to_string(&legacy).is_err());
        assert!(fs::remove_file(&legacy).is_err());
        drop(owner);
        drop(fs::File::create_new(&legacy).unwrap());
        fs::remove_file(legacy).unwrap();
        fs::remove_file(lock).unwrap();
    }

    #[test]
    fn test_process_exit_releases_definitions_lock() {
        const CHILD_PATH: &str = "SQLCTX_TEST_LOCK_CHILD_PATH";
        if let Some(path) = std::env::var_os(CHILD_PATH) {
            let _owner = lock_definitions_file(Path::new(&path)).unwrap();
            std::process::exit(73); // Skip destructors, leaving the lock file in place.
        }

        let path = unique_db_path("process_exit");
        let child = std::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "ffi::tests::test_process_exit_releases_definitions_lock",
            ])
            .env(CHILD_PATH, &path)
            .status()
            .unwrap();
        assert_eq!(child.code(), Some(73));
        let lock = definitions_lock_path(&path);
        assert!(lock.exists());
        assert!(lock.with_extension("lock").is_dir());
        drop(lock_definitions_file(&path).unwrap());
        assert!(!lock.with_extension("lock").exists());
        fs::remove_file(lock).unwrap();
    }

    #[test]
    fn test_delayed_autoload_cannot_overwrite_define_or_clear() {
        let _guard = test_lock();
        let context = CString::new("delayed_load").unwrap();
        let key = context_key(context.as_ptr()).unwrap();
        let db = CString::new(unique_db_path("delayed_load").to_str().unwrap()).unwrap();
        let model = CString::new("MODEL (name orders, table orders, primary_key id);").unwrap();
        let name = CString::new("orders").unwrap();
        let path = get_definitions_path(db.as_ptr()).unwrap().unwrap();
        let conflict = autoload_context(key.clone(), || {
            let stale = read_definitions_file(&path);
            assert_success(sqlctx_define_for_context(
                context.as_ptr(),
                model.as_ptr(),
                db.as_ptr(),
                false,
            ));
            stale
        });
        assert!(take_error(conflict).contains("retry"));
        assert!(sqlctx_is_model_for_context(context.as_ptr(), name.as_ptr()));
        sqlctx_clear_for_context(context.as_ptr());
        let conflict = autoload_context(key, || {
            let stale = read_definitions_file(&path);
            sqlctx_clear_for_context(context.as_ptr());
            stale
        });
        assert!(take_error(conflict).contains("retry"));
        assert!(!sqlctx_is_model_for_context(
            context.as_ptr(),
            name.as_ptr()
        ));
        assert_success(sqlctx_autoload_for_context(context.as_ptr(), db.as_ptr()));
        assert!(sqlctx_is_model_for_context(context.as_ptr(), name.as_ptr()));
        sqlctx_clear_for_context(context.as_ptr());
        remove_definitions_file(&db);
    }

    #[test]
    fn test_remove_model_from_file_handles_multiline_models() {
        let _guard = test_lock();
        let db_path = unique_db_path("remove_multiline");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        let definitions_path = get_definitions_path(db_path.as_ptr()).unwrap().unwrap();
        let content = r#"
MODEL (
  name orders,
  table orders,
  primary_key order_id
);
METRIC (name revenue, agg sum, sql amount);

MODEL (name customers, table customers, primary_key customer_id);
"#;
        fs::write(&definitions_path, content).unwrap();

        remove_model_from_file(&definitions_path, "orders").unwrap();

        let updated = fs::read_to_string(&definitions_path).unwrap();
        assert!(!updated.contains("name orders"), "{updated}");
        assert!(!updated.contains("name revenue"), "{updated}");
        assert!(updated.contains("name customers"), "{updated}");

        remove_definitions_file(&db_path);
    }

    #[test]
    fn test_model_block_splitting_ignores_model_keyword_in_sql_string_and_comments() {
        let _guard = test_lock();
        let db_path = unique_db_path("remove_model_keyword_string");
        let db_path = CString::new(db_path.to_string_lossy().to_string()).unwrap();
        let definitions_path = get_definitions_path(db_path.as_ptr()).unwrap().unwrap();
        let content = r#"
-- MODEL (name ignored, table ignored);
MODEL (name orders, table orders, primary_key order_id);
METRIC suspicious AS SUM(CASE WHEN note = 'MODEL (' THEN amount ELSE 0 END);

MODEL (name customers, table customers, primary_key customer_id);
METRIC customer_count AS COUNT(*);
"#;
        fs::write(&definitions_path, content).unwrap();

        let original = fs::read_to_string(&definitions_path).unwrap();
        assert_eq!(split_definitions(&original).len(), 2, "{original}");

        remove_model_from_file(&definitions_path, "customers").unwrap();

        let updated = fs::read_to_string(&definitions_path).unwrap();
        assert!(updated.contains("name orders"), "{updated}");
        assert!(updated.contains("'MODEL ('"), "{updated}");
        assert!(updated.contains("suspicious"), "{updated}");
        assert!(!updated.contains("name customers"), "{updated}");
        assert!(!updated.contains("customer_count"), "{updated}");

        let loaded = load_from_sql_string_with_metadata(&updated).unwrap();
        assert_eq!(loaded.model_order, vec!["orders"]);

        remove_definitions_file(&db_path);
    }

    #[test]
    fn test_multibyte_utf8_definitions_and_invalid_utf8_db_path_do_not_panic_or_wipe() {
        let _guard = test_lock();
        let context = CString::new("duckdb:utf8-safety").unwrap();
        sqlctx_clear_for_context(context.as_ptr());

        let model_def =
            CString::new("MODEL (name orders, table raw_orders, primary_key order_id);").unwrap();
        assert_success(sqlctx_define_for_context(
            context.as_ptr(),
            model_def.as_ptr(),
            ptr::null(),
            false,
        ));

        // Multibyte UTF-8 and Latin small letter long s ('ſ', uppercases 2B -> 1B) must return
        // errors cleanly without panicking across FFI or poisoning FFI_STATES.
        let bad_model = CString::new("\u{00e9}\u{00e9}\u{00e9};").unwrap();
        let err = take_error(sqlctx_define_for_context(
            context.as_ptr(),
            bad_model.as_ptr(),
            ptr::null(),
            false,
        ));
        assert!(!err.is_empty());

        let long_s_metric = CString::new("METRIC orders.x a\u{017f} 1").unwrap();
        let err = take_error(sqlctx_add_definition_for_context(
            context.as_ptr(),
            long_s_metric.as_ptr(),
            ptr::null(),
            false,
        ));
        assert!(!err.is_empty());

        // Invalid UTF-8 db_path must return an error without wiping existing in-memory models.
        let invalid_utf8: [u8; 3] = [0xff, 0xfe, 0x00];
        let err = take_error(sqlctx_autoload_for_context(
            context.as_ptr(),
            invalid_utf8.as_ptr().cast::<c_char>(),
        ));
        assert!(!err.is_empty());
        assert!(sqlctx_is_model_for_context(
            context.as_ptr(),
            CString::new("orders").unwrap().as_ptr()
        ));

        sqlctx_clear_for_context(context.as_ptr());
    }
}
